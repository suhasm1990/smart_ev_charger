"""Smart EV Charger daemon: solar-aware charging control loop."""
import signal
import threading
import time
from datetime import datetime

import requests
import schedule

from agent import check_alerts, check_recent_log_errors, run_daily_agent, start_telegram_bot
from agent.telegram_bot import send_monthly_telegram_report
from core import (
    cars,
    check_manual_mode,
    config,
    evaluate,
    get_session_minutes,
    get_tou_period,
    get_tou_rate,
    is_in_night_blackout,
    lifecycle,
    state,
)
from core import goal as charge_goal
from core.tou import is_cheapest_period
from dashboard import record_live, start_dashboard_server
from reporting import (
    energy_history,
    get_recent_sessions,
    log,
    log_chargepoint,
    log_decision,
    log_mode,
    log_netzero,
    log_to_csv,
    notify,
    odometer,
)
from services import (
    ChargePointStartError,
    get_charger_status,
    get_last_session_kwh,
    get_powerwall_stats,
    set_charger_amperage_limit,
    sheets_db,
    start_charger,
    stop_and_restore_defaults,
    stop_charger,
    tesla_fleet,
)

CYCLE_TIMEOUT_SECONDS = 150.0
GRID_DRAW_THRESHOLD_KW = 0.1
GRID_ALERT_THRESHOLD_KW = 1.0
API_FAILURE_ALERT_STREAK = 3
SESSION_DRIFT_SECONDS = 3600


def daily_reset():
    sessions, grid_draws = state.reset_daily()
    log.info(f"DAILY RESET | sessions_today={sessions} | grid_draw_events={grid_draws}")


def _alert_state(stats: dict, cp_status: dict) -> dict:
    """Flattens live telemetry into the field names custom alert rules use."""
    return {
        "battery_pct":     stats.get("battery_pct"),
        "solar_kw":        stats.get("solar_kw"),
        "home_kw":         stats.get("home_kw"),
        "surplus_kw":      stats.get("solar_surplus_kw"),
        "grid_export_kw":  stats.get("grid_export_kw"),
        "grid_kw":         stats.get("grid_kw"),
        "island_mode":     stats.get("island_mode"),
        "storm_mode":      stats.get("storm_mode"),
        "charging_status": cp_status.get("charging_status"),
        "is_plugged_in":   cp_status.get("is_plugged_in"),
        "is_connected":    cp_status.get("is_connected"),
        "log_errors":      check_recent_log_errors(interval_minutes=config.CHECK_INTERVAL_MINUTES + 5),
    }


def _evaluate_alerts(stats: dict, cp_status: dict):
    try:
        check_alerts(_alert_state(stats, cp_status))
    except Exception as e:
        log.warning(f"Error evaluating custom alerts: {e}")


def _sync_with_hardware(cp_status: dict, now: datetime):
    """Reconciles in-memory session state with what the charger is actually doing."""
    changed = state.sync_with_hardware(cp_status, now, drift_seconds=SESSION_DRIFT_SECONDS)
    if changed == "adopted":
        log.info("SYNC | Charger is physically charging. Adopting active session.")
    elif changed == "cleared":
        log.info("SYNC | Charger is physically idle. Clearing session state.")


def _stop_manual_charge(reason: str, message: str, stats: dict, now: datetime):
    """Ends a manual session, restores default amperage, and returns to auto."""
    stop_and_restore_defaults()
    state.end_session(reason)
    config.update(MANUAL_MODE_OVERRIDE="auto")
    state.clear_manual_guards()
    notify(message)
    log_to_csv(stats, "stop", reason, now)


def _manual_guard_breach(stats: dict, now: datetime, cp_status: dict) -> tuple[str, str] | None:
    """Returns (reason, notification) for the first tripped manual guardrail."""
    guard_stop_pct = state.manual_guard_stop_battery_pct
    battery = stats["battery_pct"]

    checks = [
        (not cp_status.get("is_plugged_in", True),
         "Car was unplugged during manual charge",
         "🔴 <b>Manual Charging Ended</b>\nCar was unplugged. Returned to <b>Auto mode</b>."),
        (stats.get("island_mode") == "off_grid",
         "Powerwall went off-grid during manual charge",
         "🔴 <b>Manual Charging Stopped</b>\nPowerwall went off-grid. Returned to <b>Auto mode</b>."),
        (bool(stats.get("storm_mode")),
         "Storm mode active during manual charge",
         "🔴 <b>Manual Charging Stopped</b>\nStorm Watch active. Returned to <b>Auto mode</b>."),
        (guard_stop_pct is not None and battery < guard_stop_pct,
         f"Manual stop guard triggered (Battery {battery}% < {guard_stop_pct}%)",
         f"🔴 <b>Manual Charging Stopped (Guardrail Triggered)</b>\nPowerwall battery dropped to <b>{battery}%</b>, "
         f"below your <b>{guard_stop_pct}%</b> stop limit.\nReturned to <b>Auto mode</b>."),
        (state.manual_guard_stop_time is not None and now >= state.manual_guard_stop_time,
         "Manual charging time limit reached",
         f"🔴 <b>Manual Charging Stopped (Time Limit Reached)</b>\nReached the scheduled stop time "
         f"(<b>{now:%H:%M}</b>).\nReturned to <b>Auto mode</b>."),
    ]
    return next(((reason, message) for tripped, reason, message in checks if tripped), None)


def _run_manual_cycle(stats: dict, cp_status: dict, now: datetime, tou: str):
    log_mode.debug(
        f"Manual mode | battery={stats['battery_pct']}% | solar={stats['solar_kw']}kW | "
        f"grid={stats['grid_kw']}kW | charger={state.charger_state} | tou={tou}"
    )
    _evaluate_alerts(stats, cp_status)

    is_charging = state.charger_state == state.State.CHARGING or cp_status.get("charging_status") == "CHARGING"
    if is_charging:
        breach = _manual_guard_breach(stats, now, cp_status)
        if breach:
            reason, message = breach
            log_decision.info(f"MANUAL GUARD | {reason}")
            _stop_manual_charge(reason, message, stats, now)
            return

    grid_kw = stats["grid_kw"]
    if grid_kw > GRID_DRAW_THRESHOLD_KW:
        log_mode.warning(f"GRID DRAW IN MANUAL MODE | grid={grid_kw}kW | rate=${get_tou_rate(now)}/kWh | tou={tou}")

    # Rate-limit the expensive-draw warning to once per clock hour.
    if grid_kw > GRID_ALERT_THRESHOLD_KW and tou in ("on_peak", "partial_peak"):
        hour_key = now.strftime("%Y-%m-%d-%H")
        if state.last_manual_grid_alert != hour_key:
            notify(
                f"⚠️ <b>High Grid Draw Alert (Manual Mode)</b>\n"
                f"Grid draw is <b>{grid_kw} kW</b> during {tou.upper()} rate (${get_tou_rate(now)}/kWh).\n"
                f"Consider switching to Auto mode or pausing heavy loads."
            )
            state.last_manual_grid_alert = hour_key

    log_to_csv(stats, "manual", "Manual override active — automation paused", now)


def _protective_stop(stats: dict, now: datetime) -> bool:
    """Stops charging while the Powerwall is off-grid or in storm mode. Returns True if tripped."""
    if stats.get("island_mode") == "off_grid":
        label, reason = "OFF-GRID DETECTED", "Powerwall off-grid — protecting home load"
    elif stats.get("storm_mode"):
        label, reason = "STORM MODE ACTIVE", "Storm mode active — preserving backup reserve"
    else:
        return False
    log.warning(f"{label} | Skipping cycle | battery={stats['battery_pct']}%")
    if state.charger_state == state.State.CHARGING:
        log.warning(f"{label} | Active session detected — stopping charger")
        stop_charger()
        state.end_session(reason)
        notify(f"🔴 Charging stopped\n{reason}")
    log_to_csv(stats, "skipped", reason, now)
    return True


def _session_summary(cp_status: dict, minutes: float) -> str:
    """Session line such as '95 min · 6.3 kWh · ~22 mi', from the charger's own meter.

    Shows only the minutes when the charger reported no energy.
    """
    kwh = cp_status.get("energy_kwh") or 0.0
    if not kwh:
        return f"{minutes:.0f} min"
    miles = cars.miles(cars.current_car(), kwh)
    return f"{minutes:.0f} min · {kwh:.1f} kWh · ~{miles:.0f} mi"


def _end_full_charge(cp_status: dict):
    """Closes a session the car ended by filling up, and reports it.

    The car stays plugged in, so no stop is sent: ChargePoint keeps the session
    as fully charged until unplugged, which also keeps auto mode from restarting.
    """
    if cars.current_car() == "Model Y":
        tesla_fleet.get_car(max_age_s=0)  # the final battery level, for a battery goal and the dashboard
    message = f"🔋 <b>{cars.current_car()} fully charged</b>\nSession: {_session_summary(cp_status, get_session_minutes())}"
    state.end_session("Car fully charged")
    if config.MANUAL_MODE_OVERRIDE == "manual":
        config.update(MANUAL_MODE_OVERRIDE="auto")
        state.clear_manual_guards()
        try:
            set_charger_amperage_limit(config.DEFAULT_CHARGER_AMPERAGE)
        except Exception as e:
            log_chargepoint.warning(f"Could not restore default amperage: {e}")
        message += "\nReturned to <b>Auto mode</b>."
    log_chargepoint.info(f"CAR FULLY CHARGED | {message}")
    notify(message)


def _ask_which_car(cp_status: dict, now: datetime):
    """On a new plug-in, works out which car it is from the Tesla, or asks when the Tesla can't be read.

    Either way the buttons correct it; unanswered, a question counts as the last car.

    A full car whose session is no longer full was swapped between two readings.
    """
    full = cp_status["charging_status"] == "FULLY_CHARGED"
    plug = "unplugged" if not cp_status["is_plugged_in"] else "full" if full else "plugged"
    last, state.last_plug = state.last_plug, plug
    if (last == "unplugged" and plug != "unplugged") or (last, plug) == ("full", "plugged"):
        ts, tesla = int(now.timestamp()), tesla_fleet.get_car(max_age_s=0)
        if tesla:
            odometer.record(tesla)
            car = "Model Y" if tesla["plugged_in"] else "Prologue"
            text = f"🔌 <b>{car} plugged in</b>"
            if tesla["plugged_in"]:
                text += f"\nBattery {tesla['battery_pct']}% · limit {tesla['limit_pct']}%"
            text += "\nWrong car? Tap the right one."
        else:
            car = cars.current_car()
            text = f"🔌 <b>Which car is plugged in?</b>\nCounting it as the <b>{car}</b> until you tap."
        cars.set_car(ts, car)
        notify(text,
               buttons=[(name, f"car:{ts}:{name}") for name in cars.CARS])


def _evening_car_check(now: datetime):
    """Once an evening: logs the Model Y's odometer, reminds to plug it in, and reports tires and updates."""
    today = now.strftime("%Y-%m-%d")
    if now.hour != config.PLUG_REMINDER_HOUR or state.last_evening_check_date == today:
        return
    state.last_evening_check_date = today
    car = tesla_fleet.get_car(max_age_s=0)
    if not car:
        return
    odometer.record(car)
    if car["battery_pct"] < config.PLUG_REMINDER_PCT and not car["plugged_in"]:
        notify(f"🔌 <b>Plug in the Model Y tonight?</b>\nBattery {car['battery_pct']}% (~{car['range_miles']} mi) "
               f"and not plugged in, as of {datetime.fromisoformat(car['as_of']):%a %-I:%M %p}.")
    if car["odometer"] is None:
        return  # stored data without the tire and software part
    health = _car_health(car)
    if health and health != state.last_car_health:  # each problem once, not every evening
        notify(f"🚗 <b>Model Y needs attention</b>\n{health}")
    state.last_car_health = health


def _car_health(car: dict) -> str:
    lines = []
    if car["low_tires"]:
        lines.append(f"🛞 Low tire pressure: {', '.join(car['low_tires'])}. /car shows the pressures.")
    if car["update"]:
        lines.append(f"⬆️ Software update {car['update']} is waiting; install it from the Tesla app.")
    return "\n".join(lines)


def _touch_heartbeat():
    """Records a completed cycle for the container healthcheck.

    Deliberately NOT touched on skipped or failed cycles, so a wedged or
    permanently failing loop eventually turns the container unhealthy.
    """
    try:
        with open(config.HEARTBEAT_FILE, "w") as f:
            f.write(datetime.now(config.TZ).isoformat())
    except OSError as e:
        log.warning(f"Could not write heartbeat file: {e}")


def run_cycle():
    """One evaluation of the world: read telemetry, decide, act, record."""
    config.load_dynamic_config()
    now = datetime.now(config.TZ)

    try:
        stats = get_powerwall_stats()
        tou = get_tou_period(now)

        try:
            cp_status = get_charger_status()
            stats["is_plugged_in"] = cp_status.get("is_plugged_in", False)
            stats["cp_session_energy_kwh"] = cp_status.get("energy_kwh", 0.0)
            stats["car_full"] = cp_status.get("charging_status") == "FULLY_CHARGED"
            if stats["car_full"] and state.charger_state == state.State.CHARGING:
                _end_full_charge(cp_status)
            _ask_which_car(cp_status, now)
            if cp_status["charging_status"] == "CHARGING" and cars.current_car() == "Model Y":
                tesla_fleet.get_car()  # keeps the battery level on the dashboard current
            _sync_with_hardware(cp_status, now)
        except Exception as e:
            log_chargepoint.warning(f"Failed to get charger status: {e}")
            cp_status = {}
        try:
            _evening_car_check(now)
        except Exception as e:
            log.warning(f"Evening Model Y check failed: {e}")
        record_live(stats, cp_status, now)

        if check_manual_mode():
            try:
                _run_manual_cycle(stats, cp_status, now, tou)
                _touch_heartbeat()
            except Exception as e:
                log_mode.warning(f"Manual mode cycle failed: {e}")
            return

        _evaluate_alerts(stats, cp_status)

        if stats["grid_kw"] > GRID_DRAW_THRESHOLD_KW:
            state.bump("grid_draw_count")
            log_netzero.warning(
                f"GRID DRAW DETECTED | grid={stats['grid_kw']}kW | solar={stats['solar_kw']}kW | "
                f"battery={stats['battery_pct']}% | tou={tou} | rate=${get_tou_rate(now)}/kWh | "
                f"charger_state={state.charger_state}"
            )

        if _protective_stop(stats, now):
            _touch_heartbeat()
            return

        stats["goal_night_kwh"] = _goal_night_kwh(now, stats.get("is_plugged_in", True), stats["battery_pct"])
        action, reason = evaluate(stats, now)
        if action == "start" and not cp_status:
            action, reason = "hold", "ChargePoint unreachable, so the plug state is unknown"
        log.info(
            f"CYCLE | action={action} | state={state.charger_state} | tou={tou} | "
            f"source={stats.get('data_source', '?')} | "
            f"battery={stats['battery_pct']}% | solar={stats['solar_kw']}kW | "
            f"surplus={stats['solar_surplus_kw']}kW | home={stats['home_kw']}kW | "
            f"grid={stats['grid_kw']}kW | session={get_session_minutes():.0f}min | "
            f"blackout={is_in_night_blackout(now)} | {reason}"
        )

        # State transitions happen only after the hardware confirms the action,
        # so a rejected start never inflates counters and a failed stop retries.
        if action == "start":
            try:
                start_charger(config.DEFAULT_CHARGER_AMPERAGE)
            except ChargePointStartError as e:
                log_chargepoint.warning(f"CHARGE START REJECTED | {e}")
                if str(e) != state.last_start_notice:  # one alert per distinct reason, not every cycle
                    notify(f"⚠️ <b>EV Charging Start Notice</b>\n{e}")
                state.last_start_notice = str(e)
            else:
                state.last_start_notice = None
                state.begin_session(now, config.DEFAULT_CHARGER_AMPERAGE)
                log_chargepoint.info(
                    f"CHARGE STARTED | battery={stats['battery_pct']}% | solar={stats['solar_kw']}kW | "
                    f"amperage={config.DEFAULT_CHARGER_AMPERAGE}A | tou={tou} | reason={reason}"
                )
                notify(
                    f"🟢 Charging started\n{reason}\n"
                    f"Battery: {stats['battery_pct']}% | Solar: {stats['solar_kw']}kW | TOU: {tou}"
                )

        elif action == "stop":
            duration = get_session_minutes()
            stop_charger()  # raising leaves state CHARGING, so the next cycle retries
            log_chargepoint.info(
                f"CHARGE STOPPED | battery={stats['battery_pct']}% | solar={stats['solar_kw']}kW | "
                f"tou={tou} | reason={reason} | session_duration={duration:.0f}min"
            )
            notify(
                f"🔴 Charging stopped\n{reason}\n"
                f"Battery: {stats['battery_pct']}% | Solar: {stats['solar_kw']}kW\n"
                f"Session: {_session_summary(cp_status, duration)}"
            )
            # The session start is kept until the row is logged, so it records the duration.
            state.charger_state = state.State.IDLE
            state.session_stop_reason = reason

        state.consecutive_api_failures = 0
        log_to_csv(stats, action, reason, now)
        if state.charger_state == state.State.IDLE:
            state.charge_session_start = None
        _touch_heartbeat()

    except requests.exceptions.HTTPError as e:
        status = e.response.status_code if e.response is not None else "N/A"
        log.error(f"POWERWALL API ERROR | status={status} | {e}")
        _note_api_failure("Failed to fetch Powerwall stats")
    except Exception as e:
        log.error(f"CYCLE ERROR | {type(e).__name__}: {e}", exc_info=True)
        _note_api_failure(f"Encountered repeated cycle errors ({type(e).__name__})")


def _goal_night_kwh(now: datetime, plugged_in: bool = True, powerwall_pct: float = 100.0) -> float:
    """Tracks the charging goal: clears it once met or expired, else returns the kWh
    it still needs beyond expected solar (which the decision may charge at night)."""
    try:
        goal = charge_goal.get_goal()
        if goal is None:
            return 0.0
        prog = charge_goal.progress(goal)
        if prog["remaining_kwh"] <= 0 and not prog["met"]:
            tesla_fleet.get_car()  # by the meter the battery should be there: let the car confirm
            prog = charge_goal.progress(goal)
        summary = charge_goal.describe(goal, prog)
        if prog["met"]:
            charge_goal.clear_goal()
            log.info(f"GOAL MET | {summary}")
            notify(f"🎯 <b>Charging goal reached</b>\n{summary}.")
            return 0.0
        if now >= goal["deadline"]:
            charge_goal.clear_goal()
            log.info(f"GOAL EXPIRED | {summary}")
            notify(f"⏰ <b>Charging goal deadline passed</b>\n{summary}.")
            return 0.0
        # A goal cannot progress without its car on the charger: say so once a day.
        car_ready = plugged_in and cars.current_car() == goal["car"]
        today = now.strftime("%Y-%m-%d")
        if not car_ready and state.last_goal_plug_alert_date != today:
            state.last_goal_plug_alert_date = today
            notify(f"🔌 <b>Plug in the {goal['car']}</b>\nYour charging goal can't progress without it: {summary}.\n"
                   f"Already plugged in? Send /car.")
        if plugged_in and not car_ready:
            return 0.0  # never charge the other car at night for this goal
        needed = charge_goal.night_kwh_needed(now, goal, prog["remaining_kwh"])
        if (needed > 0 and plugged_in and is_cheapest_period(now) and powerwall_pct < config.BATTERY_STOP_PCT
                and state.last_goal_pause_alert != goal["deadline"]):
            state.last_goal_pause_alert = goal["deadline"]
            notify(f"⏸ <b>Charging goal paused</b>\nThe Powerwall is at {powerwall_pct:.0f}%, below its "
                   f"{config.BATTERY_STOP_PCT:g}% stop level. {summary}.\nSend /full to charge anyway.")
        return needed
    except Exception as e:
        log.warning(f"Charging goal check failed: {e}")
        return 0.0


def _note_api_failure(description: str):
    if state.bump("consecutive_api_failures") == API_FAILURE_ALERT_STREAK:
        notify(
            f"⚠️ <b>Smart EV Charger Notice</b>\n{description} for "
            f"{API_FAILURE_ALERT_STREAK} consecutive cycles. Will keep retrying."
        )


_was_charging = False


def _report_session_cost():
    """Posts what a charging session cost once the charger goes idle."""
    global _was_charging
    charging = state.charger_state == state.State.CHARGING
    if _was_charging and not charging:
        sheets_db.flush()  # the session's last rows must be in the sheet before it is read back
        sessions = get_recent_sessions(limit=1)
        if sessions:
            notify(_session_cost_message(_with_final_kwh(sessions[0])))
    _was_charging = charging


def _with_final_kwh(s: dict) -> dict:
    """Scales the logged session up to ChargePoint's final total.

    The log reads the meter every cycle, so energy after the last reading
    (e.g. the car finishing on its own) is missing; it is priced like the rest.
    """
    try:
        final = get_last_session_kwh()
    except Exception as e:
        log_chargepoint.warning(f"Could not read the session's final kWh: {e}")
        return s
    if not final > s["energy_kwh"] > 0:
        return s
    scale = final / s["energy_kwh"]
    return {**s, "energy_kwh": final, "grid_kwh": s["grid_kwh"] * scale, "cost": s["cost"] * scale}


def _session_cost_message(s: dict) -> str:
    free = s["energy_kwh"] - s["grid_kwh"]
    return (f"💵 <b>{s['car']} session cost: ${s['cost']:.2f}</b>\n"
            f"{s['energy_kwh']:.1f} kWh charged · {s['grid_kwh']:.1f} kWh from grid · "
            f"{free:.1f} kWh free (solar/Powerwall)")


_cycle_lock = threading.Lock()


def run_cycle_safe():
    """Runs one cycle, guaranteeing the scheduler is never blocked or re-entered.

    The cycle runs on a throwaway thread so a hung network call cannot wedge the
    scheduler; the lock is held by that thread and released only when it really
    finishes, so a timed-out cycle cannot be overlapped by the next one.
    """
    if not _cycle_lock.acquire(blocking=False):
        log.warning("SKIP CYCLE | Previous cycle is still running.")
        return

    def worker():
        try:
            run_cycle()
            _report_session_cost()
        except Exception as e:
            log.error(f"Uncaught exception in run_cycle: {e}", exc_info=True)
        finally:
            _cycle_lock.release()

    thread = threading.Thread(target=worker, daemon=True, name="CycleWorker")
    thread.start()
    thread.join(timeout=CYCLE_TIMEOUT_SECONDS)
    if thread.is_alive():
        log.error(
            f"CYCLE TIMEOUT | run_cycle exceeded {CYCLE_TIMEOUT_SECONDS:.0f}s. "
            f"Returning to the scheduler; the next cycle will be skipped until it finishes."
        )


def _run_in_thread(fn, name: str):
    return lambda: threading.Thread(target=fn, daemon=True, name=name).start()


_scheduled_interval: int | None = None


def _register_cycle_job(interval_minutes: int):
    """(Re-)registers the control-cycle job at the given interval."""
    global _scheduled_interval
    schedule.clear("cycle")
    schedule.every(interval_minutes).minutes.do(run_cycle_safe).tag("cycle")
    _scheduled_interval = interval_minutes


def _sync_cycle_interval():
    """Applies a runtime CHECK_INTERVAL_MINUTES change to the scheduler.

    Called only from the main thread: the `schedule` module's job list is not
    thread-safe against the run_pending() loop.
    """
    if config.CHECK_INTERVAL_MINUTES != _scheduled_interval:
        log.info(f"INTERVAL | Cycle interval changed {_scheduled_interval} -> {config.CHECK_INTERVAL_MINUTES}min")
        _register_cycle_job(config.CHECK_INTERVAL_MINUTES)


def check_monthly_schedule():
    """Sends the bill infographic on the first morning of each month."""
    if datetime.now(config.TZ).day != 1:
        return
    log.info("MONTHLY TRIGGER | Sending monthly bill report...")
    try:
        send_monthly_telegram_report(period="last_month")
    except Exception as e:
        log.error(f"Failed to send the monthly report: {e}")


def send_weekly_report():
    """Posts last week's car and home energy report (scheduled for Monday morning)."""
    from reporting.weekly_report import weekly_report_text
    try:
        notify(weekly_report_text("last_week"))
    except Exception as e:
        log.error(f"Failed to send the weekly report: {e}")


def sync_energy_history():
    try:
        energy_history.sync()
    except Exception as e:
        log.warning(f"Energy history sync failed: {type(e).__name__}: {e}")


_shutdown_event = threading.Event()


def handle_shutdown(signum, frame):
    """Flushes pending writes, then lets the main loop exit on its own.

    Setting an event instead of sys.exit() avoids SystemExit unwinding inside
    whatever the main thread happened to be doing when the signal arrived.
    """
    log.info("SHUTDOWN | Signal received — leaving charger state untouched")
    lifecycle.record_exit(f"stop signal {signal.Signals(signum).name}, e.g. docker stop/restart")
    lifecycle.flush_pending()  # docker stop_grace_period is 20s
    _shutdown_event.set()


def adopt_startup_state():
    """Aligns in-memory state with the charger before the first cycle runs."""
    try:
        status = get_charger_status()
        log_chargepoint.info(
            f"STARTUP CHECK | status={status['charging_status']} | plugged_in={status['is_plugged_in']} | "
            f"connected={status['is_connected']} | amperage={status['amperage_limit']}A"
        )
        if state.sync_with_hardware(status, datetime.now(config.TZ)) == "adopted":
            log.info("STARTUP SYNC | Adopting active charging session.")
    except Exception as e:
        log_chargepoint.warning(f"STARTUP CHECK FAILED | {e} — will retry on the first cycle")


def main():
    signal.signal(signal.SIGTERM, handle_shutdown)
    signal.signal(signal.SIGINT, handle_shutdown)

    # 1. Primary source of truth: Load Google Sheets settings immediately on startup
    config.load_dynamic_config(remote=True, force_refresh=True)

    log.info("=" * 70)
    log.info("STARTUP | Smart EV Charger")
    log.info(f"STARTUP | Mode: {config.MANUAL_MODE_OVERRIDE.upper()}")
    log.info(f"STARTUP | Thresholds: start={config.BATTERY_START_PCT}% | stop={config.BATTERY_STOP_PCT}%")
    log.info(f"STARTUP | Charge Window: {config.ALLOWED_CHARGE_START_HOUR}:00 - {config.ALLOWED_CHARGE_END_HOUR}:00")
    from agent.llm_client import resolve_llm_config
    llm = resolve_llm_config()
    source = ("code default" if llm["model"] == config.DEFAULT_LLM_MODEL else
              f"overrides code default {config.DEFAULT_LLM_MODEL} via LLM_MODEL in .env or the Sheets "
              f"Settings tab; '/model default' resets it")
    log.info(f"STARTUP | LLM Provider: {llm['provider']} | Model: {llm['model']} ({source})")
    log.info(f"STARTUP | Min session: {config.MIN_CHARGE_MINUTES}min | Interval: {config.CHECK_INTERVAL_MINUTES}min")
    log.info(f"STARTUP | Amperage: default={config.DEFAULT_CHARGER_AMPERAGE}A max={config.MAX_CHARGER_AMPERAGE}A")
    log.info(f"STARTUP | CSV log: {config.CSV_LOG_FILE} | Text log: {config.TEXT_LOG_FILE}")
    from services.powerwall import active_source
    log.info(f"STARTUP | Powerwall data: {active_source()} | "
             f"Tesla calls budget: {config.TESLA_MONTHLY_CALL_BUDGET}/month")
    log.info("=" * 70)

    # Read the previous run's exit marker and heartbeat before this run overwrites them.
    try:
        notify(lifecycle.startup_message())
    except Exception as e:
        log.warning(f"Could not send the startup notice: {e}")

    # 2. Reconcile manual mode and adopt current hardware charging state
    check_manual_mode()
    adopt_startup_state()
    _touch_heartbeat()

    tz_name = getattr(config.TZ, "key", str(config.TZ))
    schedule.every().day.at(config.DAILY_RESET_TIME, tz_name).do(daily_reset)
    schedule.every().day.at(config.DAILY_AGENT_TIME, tz_name).do(_run_in_thread(run_daily_agent, "DailyAgent"))
    schedule.every().day.at("07:00", tz_name).do(_run_in_thread(check_monthly_schedule, "MonthlyReport"))
    schedule.every().monday.at("07:05", tz_name).do(_run_in_thread(send_weekly_report, "WeeklyReport"))
    # Metered Tesla history: one call a night for yesterday.
    schedule.every().day.at("01:00", tz_name).do(_run_in_thread(sync_energy_history, "EnergyHistory"))
    _register_cycle_job(config.CHECK_INTERVAL_MINUTES)

    if config.TELEGRAM_BOT_TOKEN:
        start_telegram_bot(run_cycle_safe)
    start_dashboard_server()

    run_cycle_safe()
    _run_in_thread(sync_energy_history, "EnergyHistory")()  # backfills missing days, if any

    while not _shutdown_event.is_set():
        schedule.run_pending()
        _sync_cycle_interval()
        time.sleep(1)
    log.info("SHUTDOWN | Main loop exited cleanly")


if __name__ == "__main__":
    main()
