"""Telegram control surface: LLM tool-calling assistant plus slash commands."""
import functools
import hashlib
import html
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta

import telebot
from telebot.handler_backends import BaseMiddleware, CancelUpdate

from agent import llm_client
from agent.alerts import add_alert, list_alerts, remove_alert
from core import cars, config, lifecycle, state
from core import goal as charge_goal
from core.manual_override import MIN_MANUAL_HOURS, manual_reset_at
from core.tou import (
    RATE_SCHEDULES,
    get_tou_period,
    get_tou_rate,
    provider,
    provider_label,
    weekday_schedule_description,
)
from reporting import odometer
from reporting.csv_logger import get_daily_charging_cost as calc_cost
from reporting.csv_logger import get_energy_saving_advice as calc_advice
from reporting.csv_logger import get_ev_kwh_since, get_monthly_billing_data, get_recent_sessions, get_session_minutes
from reporting.csv_logger import get_home_energy_summary as calc_home_summary
from reporting.logger import log, tail_lines
from reporting.notifications import notify, strip_html
from reporting.report_generator import generate_monthly_report_image
from services import tesla_fleet, web_search
from services.chargepoint import get_charger_status as get_cp_status
from services.chargepoint import set_charger_amperage_limit, start_charger
from services.charger_ops import stop_and_restore_defaults
from services.powerwall import get_powerwall_stats
from services.sheets_db import add_user_instruction

RUN_CYCLE_CALLBACK = None
MAX_HISTORY_MESSAGES = 20
TELEGRAM_MAX_CHARS = 3800


def _trigger_cycle():
    """Re-evaluates immediately so a settings change takes effect at once."""
    if RUN_CYCLE_CALLBACK:
        threading.Thread(target=RUN_CYCLE_CALLBACK, daemon=True, name="BotCycle").start()


def _clamp_amperage(value, default=None) -> int:
    """Coerces an amperage to a supported integer within the charger's range."""
    fallback = config.DEFAULT_CHARGER_AMPERAGE if default is None else default
    try:
        amperage = int(float(value))
    except (TypeError, ValueError):
        return fallback
    if not config.MIN_CHARGER_AMPERAGE <= amperage <= config.MAX_CHARGER_AMPERAGE:
        return fallback
    return amperage


# ── LLM tools ───────────────────────────────────────────────────────────────

def _goal_summary() -> str:
    try:
        goal = charge_goal.get_goal()
        return charge_goal.describe(goal, charge_goal.progress(goal)) if goal else "none"
    except Exception as e:
        return f"unavailable ({e})"


def get_system_status() -> str:
    """Gets the current EV charger state, the Model Y's battery, range and charge limit, battery percentage, solar generation, house usage, current grid import, and active thresholds."""
    try:
        pw = get_powerwall_stats()
    except Exception as e:
        pw = {}
        log.warning(f"Bot failed to get Powerwall stats: {e}")
    try:
        cp = get_cp_status()
    except Exception as e:
        cp = {}
        log.warning(f"Bot failed to get charger status: {e}")

    # Trust the hardware over in-memory state, which may have drifted.
    charging = cp.get("charging_status") == "CHARGING"
    state.sync_with_hardware(cp, datetime.now(config.TZ))

    is_manual = config.MANUAL_MODE_OVERRIDE == "manual"
    return json.dumps({
        "charger_state": "CHARGING" if charging else str(state.charger_state),
        "is_charging": charging,
        "session_duration_minutes": round(get_session_minutes(), 1),
        "battery_pct": pw.get("battery_pct"),
        "battery_activity": pw.get("battery_activity"),
        "battery_flow": pw.get("battery_flow_desc"),
        "battery_kw": pw.get("battery_kw", 0.0),
        "solar_kw": pw.get("solar_kw"),
        "home_kw": pw.get("home_kw"),
        "surplus_kw": pw.get("solar_surplus_kw"),
        "grid_kw": pw.get("grid_kw"),
        "grid_export_kw": pw.get("grid_export_kw", 0.0),
        "self_powered_pct": pw.get("self_powered_pct", 100.0),
        "island_mode": pw.get("island_mode"),
        "storm_mode": pw.get("storm_mode"),
        "charging_status": cp.get("charging_status", "UNKNOWN"),
        "is_plugged_in": cp.get("is_plugged_in", False),
        "is_connected": cp.get("is_connected", False),
        "amperage_limit": cp.get("amperage_limit", config.DEFAULT_CHARGER_AMPERAGE),
        "cp_session_energy_kwh": cp.get("energy_kwh", 0.0),
        "cp_charging_power_kw": cp.get("power_kw", 0.0),
        "cp_miles_added": round(cars.miles(cars.current_car(), cp.get("energy_kwh", 0.0)), 1),
        "car": cars.current_car(),
        "model_y": tesla_fleet.get_car(),
        "default_amperage": config.DEFAULT_CHARGER_AMPERAGE,
        "max_amperage": config.MAX_CHARGER_AMPERAGE,
        "config_battery_start_pct": config.BATTERY_START_PCT,
        "config_battery_stop_pct": config.BATTERY_STOP_PCT,
        "config_blackout_start_hour": config.NIGHT_BLACKOUT_START_HOUR,
        "config_blackout_end_hour": config.NIGHT_BLACKOUT_END_HOUR,
        "miles_goal": _goal_summary(),
        "manual_mode_override": config.MANUAL_MODE_OVERRIDE,
        "mode_behavior": (
            "MANUAL_MODE: Automatic solar and battery stop thresholds (e.g. stop at 35%) and charge windows are PAUSED. "
            "Charging continues until the user manually stops it, switches back to auto, or the daily reset at "
            f"{config.NIGHT_BLACKOUT_END_HOUR}:00 (the first one at least {MIN_MANUAL_HOURS} hours after manual mode was set)."
            if is_manual else
            f"AUTO_MODE: Inside the charge window ({config.ALLOWED_CHARGE_START_HOUR}:00-"
            f"{config.ALLOWED_CHARGE_END_HOUR}:00), charging starts when the Powerwall is at or above "
            f"{config.BATTERY_START_PCT}% and stops when it drops below {config.BATTERY_STOP_PCT}% or the window ends. "
            "Solar readings do not start or stop it. Night charging happens only for a charging goal, at the cheapest rate."
        ),
        "manual_guard_stop_battery_pct": state.manual_guard_stop_battery_pct,
        "manual_guard_stop_time": state.manual_guard_stop_time.isoformat() if state.manual_guard_stop_time else None,
    })


def estimate_charge_time(target_pct: float, car: str = "", battery_pct: float = None, amperage: int = None) -> str:
    """Estimates the clock time a car reaches a battery percentage, e.g. "when will it reach 80%?". Only answers; it starts nothing. For several targets, call it once per target.

    Args:
        target_pct: Battery percentage to reach, up to 100.
        car: 'Model Y' (the Tesla) or 'Prologue' (the Honda). Leave empty if not said: the car on the charger.
        battery_pct: The car's battery now, only if the user said it. Needed for the Prologue, whose battery can't be read.
        amperage: Charging current to assume, only if the user asked about one.
    """
    name = _car_named(car) if car else cars.current_car()
    target = float(target_pct)
    if not 0 < target <= 100:
        return "Error: target_pct must be above 0 and at most 100."
    now = datetime.now(config.TZ)
    limit, as_of = None, now
    if battery_pct is None:
        reading = tesla_fleet.get_car(max_age_s=300) if name == "Model Y" else None
        if not reading:
            return f"The {name}'s battery can't be read. Ask the user for its current battery percentage."
        battery_pct, limit = reading["battery_pct"], reading["limit_pct"]
        as_of = datetime.fromisoformat(reading["as_of"])
    needed = cars.battery_kwh(name, target - float(battery_pct)) - get_ev_kwh_since(as_of, name)
    if needed <= 0:
        return json.dumps({"car": name, "battery_pct": battery_pct, "note": f"Already at {target:g}% or about to be."})

    cp = get_cp_status()
    charging = cp["charging_status"] == "CHARGING" and name == cars.current_car()
    if amperage is None and charging and cp["power_kw"] > 0:
        kw = cp["power_kw"]  # measured
    else:
        kw = state.charger_power_kw(_clamp_amperage(amperage, cp["amperage_limit"] if charging else None))
    done = now + timedelta(hours=needed / kw)
    result = {
        "car": name, "battery_pct": battery_pct, "battery_as_of": f"{as_of:%a %H:%M}", "target_pct": target,
        "charging_now": charging, "charging_kw": kw, "kwh_needed": round(needed, 1),
        "hours_needed": round(needed / kw, 1),
        "reached_at" if charging else "reached_at_if_charging_starts_now": f"{done:%A %b %d %H:%M}",
    }
    if limit is not None and limit < target:
        result["warning"] = f"The car's own charge limit is {limit}%, so it stops there until raised in the Tesla app."
    if config.MANUAL_MODE_OVERRIDE != "manual":
        result["automation"] = (
            f"Auto mode may pause charging and make it later: it charges {config.ALLOWED_CHARGE_START_HOUR}:00-"
            f"{config.ALLOWED_CHARGE_END_HOUR}:00 and stops below {config.BATTERY_STOP_PCT:g}% Powerwall.")
    elif state.manual_guard_stop_time and state.manual_guard_stop_time < done:
        result["warning"] = f"Charging is set to stop earlier, at {state.manual_guard_stop_time:%a %H:%M}."
    return json.dumps(result)


def search_web(query: str) -> str:
    """Searches the web and returns the top results with links. Use for facts the other tools don't have: weather, gas prices, car specs, utility news.

    Args:
        query: What to search for. Never include personal details such as names, addresses or account data.
    """
    _turn.used_web = True
    return json.dumps(web_search.search(query))


def get_recent_charging_sessions(limit: int = 5, date_or_period: str = None) -> str:
    """Gets EV charging sessions from logs, including start time, end time, duration in minutes, battery level change, and why charging stopped.
    Use this whenever the user asks for session details, session history, or why charging stopped.

    Args:
        limit: Number of recent sessions to return (default 5).
        date_or_period: Optional date or period filter such as 'today', 'yesterday', 'this_week', or 'YYYY-MM-DD'. If provided, only sessions from that period are returned.
    """
    sessions = get_recent_sessions(limit=limit, period=date_or_period)
    if not sessions:
        if date_or_period:
            return f"No charging sessions recorded for {date_or_period}."
        return "No recent charging sessions found in logs."

    header = f"Charging Sessions ({len(sessions)} recorded"
    if date_or_period:
        header += f" for {date_or_period}"
    header += "):\n\n"

    return header + "\n\n".join(
        f"Session {i}:\n"
        f"  • Car: {s['car']}\n"
        f"  • Start Time: {s.get('start_time', 'N/A')}\n"
        f"  • End Time: {s.get('end_time', 'N/A')}\n"
        f"  • Duration: {s.get('max_duration_minutes', 0):.1f} min\n"
        f"  • Battery SoC: {s.get('start_battery_pct', 'N/A')}% -> {s.get('end_battery_pct', 'N/A')}%\n"
        f"  • Energy: {s['energy_kwh']:.1f} kWh ({s['grid_kwh']:.1f} kWh from grid)\n"
        f"  • Cost: ${s['cost']:.2f}\n"
        f"  • Stop Reason: {s.get('stop_reason') or 'Normal completion or manual stop'}"
        for i, s in enumerate(sessions, 1)
    )


def get_tou_schedule() -> str:
    """Gets Time-Of-Use electricity rate periods, night blackout windows, peak/partial-peak/off-peak hours, and rates for the configured utility provider."""
    schedule = RATE_SCHEDULES.get(provider(), RATE_SCHEDULES["MID"])
    def fmt(season):
        return {k: f"${v:.5f}/kWh" for k, v in schedule[season].items()}
    return json.dumps({
        "utility_provider": provider_label(),
        "timezone": str(config.TZ),
        "current_rate_per_kwh": f"${get_tou_rate(datetime.now(config.TZ)):.5f}",
        "summer_rates": fmt("summer"),
        "winter_rates": fmt("winter"),
        "weekday_schedule": weekday_schedule_description(),
        "weekend_schedule": {"off_peak": "All day on weekends and holidays"},
        "night_blackout_window": f"{config.NIGHT_BLACKOUT_START_HOUR}:00 - {config.NIGHT_BLACKOUT_END_HOUR}:00",
        "night_blackout_description":
            f"No EV charging between {config.NIGHT_BLACKOUT_START_HOUR}:00 and "
            f"{config.NIGHT_BLACKOUT_END_HOUR}:00 on weekdays (not on utility holidays)",
    })


def get_tesla_powerwall_status() -> str:
    """Gets detailed Tesla Powerwall stats: battery level (SoC %), charge/discharge power (kW), solar generation, home usage, grid export/import, self-powered percentage, and grid connection status."""
    try:
        return json.dumps(get_powerwall_stats())
    except Exception as e:
        log.warning(f"Bot failed to get Powerwall stats: {e}")
        return json.dumps({"error": f"Failed to get Powerwall stats: {e}"})


def read_application_logs(num_lines: int = 50, level: str = None) -> str:
    """Reads recent system event, decision, and error logs from the Google Sheets 'System Logs' tab (falling back to local log file if offline).

    Args:
        num_lines: Number of trailing lines to read (default 50).
        level: Optional level filter ('INFO', 'WARNING', or 'ERROR').
    """
    try:
        from services.sheets_db import get_system_logs
        logs = get_system_logs(limit=num_lines, level_filter=level)
        if logs:
            return "\n".join(
                f"[{entry['timestamp']}] {entry['level']} ({entry['module']}): {entry['message']}"
                for entry in logs
            )
    except Exception as e:
        log.warning(f"Failed to read logs from Google Sheets: {e}")

    lines = tail_lines(config.TEXT_LOG_FILE, num_lines, level)
    if lines:
        return "\n".join(lines)

    return "No system logs found."


def read_source_code(file_path: str = "main.py", start_line: int = 1, end_line: int = 100) -> str:
    """Reads a snippet of source code from a file in the repository, with line numbers.
    Use this whenever the user asks how a component works or wants to inspect logic.

    Args:
        file_path: Relative path to a project file (e.g. 'main.py', 'core/decision.py').
        start_line: Starting line number (1-indexed, default 1).
        end_line: Ending line number (default 100).
    """
    path = os.path.normpath(file_path).lstrip("/\\")
    # Keep the assistant inside the repository and away from credentials.
    if path.startswith("..") or path.startswith(".env") or "service_account" in path:
        return json.dumps({"error": "Access to sensitive files or parent directories is restricted."})
    if not os.path.isfile(path):
        return json.dumps({"error": f"File '{path}' not found in repository."})
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        first = max(1, start_line)
        last = min(len(lines), end_line if end_line and end_line > 0 else first + 100)
        return json.dumps({
            "file": path,
            "total_lines": len(lines),
            "showing_lines": f"{first}-{last}",
            "content": "".join(f"{i}: {lines[i - 1]}" for i in range(first, last + 1)),
        })
    except OSError as e:
        return json.dumps({"error": f"Failed to read source code: {e}"})


def get_active_ai_model() -> str:
    """Gets the currently active AI provider and model name."""
    cfg = llm_client.resolve_llm_config()
    return json.dumps({
        "provider": cfg["provider"],
        "model": cfg["model"],
        "default_model": config.DEFAULT_LLM_MODEL,
        "summary": f"Currently configured with {cfg['provider'].upper()} ({cfg['model']})",
    })


# Shortcuts the user might type, mapped to a model name. None means "that provider's default".
_MODEL_ALIASES = {
    "gemini": None, "google": None, "hydrogen": "gemini-4-hydrogen",
    "gemini-pro": "gemini-2.5-pro", "gemini_pro": "gemini-2.5-pro", "pro": "gemini-2.5-pro",
    "flash": "gemini-3.8-flash",
    "nvidia": None, "nemotron": None,
    "nemotron-super": "nvidia/nemotron-3.5-super-vl-120b-a12b",
    "nemotron-ultra": "nvidia/nemotron-3-ultra-550b-a55b",
    "nemotron-nano": "nvidia/nemotron-3-nano-30b-a3b",
    "openrouter": None, "groq": None,
    "openai": None, "chatgpt": None, "gpt": None,
    "anthropic": None, "claude": None, "sonnet": None,
}
# Provider for each bare provider-name alias above.
_PROVIDER_ALIASES = {
    "gemini": "gemini", "google": "gemini", "nvidia": "nvidia", "nemotron": "nvidia",
    "openrouter": "openrouter", "groq": "groq",
    "openai": "openai", "chatgpt": "openai", "gpt": "openai",
    "anthropic": "anthropic", "claude": "anthropic", "sonnet": "anthropic",
}
_SAVED_MODELS_KEPT = 8


def saved_models() -> list[str]:
    """Models that passed the test call when added, newest first."""
    return [m for m in config.LLM_SAVED_MODELS.split(",") if m.strip()]


def switch_llm_model(provider: str = "", model_name: str = None) -> str:
    """Switches the active AI model, or reports the current one. A new model is test-called first and only saved if it answers.

    Args:
        provider: A model name (e.g. 'gemini-4-hydrogen'), 'provider:model-id' for a model hosted by another company (e.g. 'nvidia:moonshotai/kimi-k3.1-pro', 'groq:openai/gpt-oss-120b', 'openrouter:qwen/qwen3-coder:free'), a shortcut ('gemini', 'nvidia', 'groq', 'gemini-pro'), 'default' to go back to the built-in default, or 'status'.
        model_name: Optional specific model name; when given, it wins over the first argument.
    """
    key = (provider or "").strip()
    lowered = key.lower()
    if not (key or model_name) or lowered in ("status", "current", "what", "check", "get", "info"):
        cfg = llm_client.resolve_llm_config()
        return f"Currently using <b>{cfg['provider'].upper()}</b> with model <code>{cfg['model']}</code>."

    if model_name:
        # "/model nvidia moonshotai/kimi-k3.1-pro" reads as "nvidia:moonshotai/kimi-k3.1-pro".
        model = model_name.strip()
        if lowered in _PROVIDER_ALIASES:
            model = f"{_PROVIDER_ALIASES[lowered]}:{model}"
    elif lowered in ("default", "reset"):
        # Store "follow the default" rather than today's default, so a later code change still applies.
        config.update(LLM_PROVIDER="", LLM_MODEL="")
        log.info(f"AI model reset to the code default '{config.DEFAULT_LLM_MODEL}'")
        return f"✅ Back to the default AI model (<code>{config.DEFAULT_LLM_MODEL}</code>)."
    elif _MODEL_ALIASES.get(lowered):
        model = _MODEL_ALIASES[lowered]
    elif lowered in _PROVIDER_ALIASES:
        name = _PROVIDER_ALIASES[lowered]
        model = f"{name}:{llm_client.PROVIDER_MODELS[name]}"
    else:
        model = key

    resolved, bare = llm_client.split_model(model)
    if resolved is None:
        return (f"Error: Can't tell which provider <code>{html.escape(model)}</code> belongs to. Put the provider "
                f"first, like <code>nvidia:moonshotai/kimi-k3.1-pro</code> ({', '.join(llm_client.PROVIDER_DEFAULTS)}).")

    cfg = llm_client.config_for(resolved, bare)
    if not cfg["api_key"]:
        return f"Warning: {llm_client.PROVIDER_DEFAULTS[resolved][0]} is not configured in .env."

    try:
        llm_client.test_model(cfg)
    except Exception as e:
        log.error(f"Test call to '{model}' failed: {e}")
        return (f"❌ <code>{html.escape(model)}</code> didn't answer a test call, so the current model stays.\n"
                f"{html.escape(llm_client.friendly_error(e))}")

    saved = [model] + [m for m in saved_models() if m != model]
    config.update(LLM_PROVIDER=resolved, LLM_MODEL=model, LLM_SAVED_MODELS=",".join(saved[:_SAVED_MODELS_KEPT]))
    log.info(f"AI model switched to provider='{resolved}', model='{model}'")
    return f"✅ Tested and switched the AI model to <b>{resolved.upper()}</b> (<code>{html.escape(bare)}</code>)."


# Model behind each button id. Telegram caps button data at 64 bytes, too short for
# some model names, so a button carries a hash of the name.
_model_choices: dict[str, str] = {}
_MODELS_PER_PROVIDER = 10


def _model_button(model: str, label: str) -> telebot.types.InlineKeyboardButton:
    """A button that switches to `model`, ticked when it is the one in use."""
    data = f"model:{hashlib.sha256(model.encode()).hexdigest()[:16]}"
    _model_choices[data] = model
    in_use = llm_client.split_model(model) == llm_client.split_model(config.LLM_MODEL or config.DEFAULT_LLM_MODEL)
    return telebot.types.InlineKeyboardButton(label + (" ✓" if in_use else ""), callback_data=data)


def top_models_menu() -> tuple[str, telebot.types.InlineKeyboardMarkup | None]:
    """The /model message: the model in use and the best free ones, one button each."""
    from agent import model_catalog
    cfg = llm_client.resolve_llm_config()
    text = f"🧠 In use: <b>{html.escape(cfg['model'])}</b> ({cfg['provider']})\n"
    more = ("\n\n<b>Your models</b> (tap to copy):\n"
            + "\n".join(f"• <code>/model {html.escape(m)}</code>" for m in saved_models() + ["default"])
            + "\n\n<code>/model free</code> lists every free model.")
    try:
        top = model_catalog.top_free_models()
    except Exception as e:
        log.warning(f"Benchmark scores unavailable: {e}")
        return f"{text}⚠️ Couldn't load the benchmark scores.{more}", None
    if not top:
        return f"{text}No free model with a benchmark score found.{more}", None
    markup = telebot.types.InlineKeyboardMarkup()
    for model, score in top:
        name = llm_client.split_model(model)[1].split("/")[-1].removesuffix(":free")
        markup.row(_model_button(model, f"{name} · {score:.0f}/100"))
    return (f"{text}🏆 Best free models for your keys, by benchmark. Tap to test and switch.\n"
            f"<i>Scores: Artificial Analysis Intelligence Index, higher is better.</i>{more}"), markup


def free_models_menu(word: str = "") -> tuple[str, telebot.types.InlineKeyboardMarkup]:
    """The /model free message: free chat models by host, one button each."""
    from agent import model_catalog
    lines = ["🆓 <b>Free AI models</b>: tap one to test it and switch. ✓ is the one in use."]
    markup = telebot.types.InlineKeyboardMarkup()
    for host, ids, error in model_catalog.free_models(word):
        if error is not None:
            lines.append(f"• {host}: couldn't load the list ({html.escape(llm_client.friendly_error(error))})")
            continue
        note = f", showing {_MODELS_PER_PROVIDER}; add a word to narrow, e.g. /model free {host} kimi" \
            if len(ids) > _MODELS_PER_PROVIDER else ""
        lines.append(f"• {host}: {len(ids)} found{note}")
        if not ids:
            continue
        markup.row(telebot.types.InlineKeyboardButton(f"— {host.upper()} —", callback_data="model:header"))
        buttons = [_model_button(f"{host}:{i}", i.split("/")[-1]) for i in ids[:_MODELS_PER_PROVIDER]]
        for i in range(0, len(buttons), 2):
            markup.row(*buttons[i:i + 2])
    return "\n".join(lines), markup


def pick_model_button(data: str) -> str | None:
    """The model behind a button, or None for a header or a list from before a restart."""
    return _model_choices.get(data)


def retick_model_buttons(markup: telebot.types.InlineKeyboardMarkup) -> telebot.types.InlineKeyboardMarkup:
    """The same buttons with the ✓ on the model in use now."""
    result = telebot.types.InlineKeyboardMarkup()
    for row in markup.keyboard:
        result.row(*(_model_button(_model_choices[b.callback_data], b.text.removesuffix(" ✓"))
                     if b.callback_data in _model_choices else b for b in row))
    return result


def set_battery_thresholds(start_pct: float, stop_pct: float) -> str:
    """Updates the battery start and stop percentage thresholds.

    Args:
        start_pct: Battery level (%) required to start or resume charging.
        stop_pct: Battery level (%) at which charging stops to protect home power.
    """
    try:
        start = float(start_pct)
        stop = float(stop_pct)
    except (TypeError, ValueError):
        return "Error: Invalid numeric value for battery thresholds."
    if start <= stop:
        return f"Error: Battery start threshold ({start}%) must be strictly greater than stop threshold ({stop}%)."
    config.update(BATTERY_START_PCT=start, BATTERY_STOP_PCT=stop)
    _trigger_cycle()
    return f"Success: Set battery start threshold to {config.BATTERY_START_PCT}% and stop to {config.BATTERY_STOP_PCT}%."


def set_blackout_hours(start_hour: int, end_hour: int) -> str:
    """Updates the TOU night blackout start and end hours (24-hour format).

    Args:
        start_hour: Hour (0-23) when the blackout begins (default 16).
        end_hour: Hour (0-23) when the blackout ends (default 9).
    """
    try:
        config.update(NIGHT_BLACKOUT_START_HOUR=int(start_hour), NIGHT_BLACKOUT_END_HOUR=int(end_hour))
    except (TypeError, ValueError):
        return "Error: Invalid hour values for the blackout window."
    _trigger_cycle()
    return (f"Success: Set the night blackout window to "
            f"{config.NIGHT_BLACKOUT_START_HOUR}:00 - {config.NIGHT_BLACKOUT_END_HOUR}:00.")


def set_override_mode(mode: str) -> str:
    """Controls the automation override mode.

    Args:
        mode: 'manual' to pause solar automation, or 'auto' to resume automatic tracking.
    """
    normalized = (mode or "").lower().strip()
    if normalized not in ("manual", "auto"):
        return "Error: Mode must be 'manual' or 'auto'."
    config.update(MANUAL_MODE_OVERRIDE=normalized)
    if normalized == "auto":
        state.clear_manual_guards()
        try:
            set_charger_amperage_limit(config.DEFAULT_CHARGER_AMPERAGE)
        except Exception as e:
            log.warning(f"Could not restore default amperage: {e}")
    _trigger_cycle()
    return f"Success: Configured override mode to '{normalized}'."


def start_charging(amperage: int = 20, stop_battery_pct: float = None,
                   stop_at_hour: int = None, duration_hours: float = None) -> str:
    """Forces the charger to start at the given amperage, with optional guardrails that stop it and return to Auto mode.

    Args:
        amperage: Current limit in Amps (20 for normal, 32 for full power, range 8-32).
        stop_battery_pct: Optional battery percentage below which charging stops. Only pass if explicitly requested.
        stop_at_hour: Optional hour (0-23) when charging stops; the next time the clock reads that hour. Only pass if explicitly requested.
        duration_hours: Optional maximum duration in hours before stopping. Only pass if explicitly requested.
    """
    def optional(value, cast):
        try:
            return cast(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    amperage = _clamp_amperage(amperage)
    now = datetime.now(config.TZ)
    hours, hour = optional(duration_hours, float), optional(stop_at_hour, int)
    stop_times = [now + timedelta(hours=hours)] if hours else []
    if hour is not None and 0 <= hour <= 23:
        # The next time the clock reads that hour, so "until 6" set at 22:00 means tomorrow morning.
        at = now.replace(hour=hour, minute=0, second=0, microsecond=0)
        stop_times.append(at if at > now else at + timedelta(days=1))
    state.set_manual_guards(optional(stop_battery_pct, float), min(stop_times, default=None))
    try:
        start_charger(amperage)
    except Exception as e:
        state.clear_manual_guards()  # nothing started, so nothing to guard
        return f"Error starting charger: {e}"

    state.begin_session(now, amperage)
    config.update(MANUAL_MODE_OVERRIDE="manual")

    guards = []
    if state.manual_guard_stop_battery_pct is not None:
        guards.append(f"stop if battery < {state.manual_guard_stop_battery_pct}%")
    if state.manual_guard_stop_time is not None:
        guards.append(f"stop at {state.manual_guard_stop_time:%a %H:%M}")

    notify(f"🟢 Charging started (Forced manually via Telegram at {amperage}A"
           f"{' — guards: ' + ', '.join(guards) if guards else ''})")
    _trigger_cycle()
    return (f"Success: Sent start command at {amperage}A. "
            f"Active guardrails: {', '.join(guards) or 'none (runs until stopped or the daily reset)'}. "
            f"Switched to Manual override.")


def charge_full() -> str:
    """/full: charges at max power and restarts the manual-mode timer from now."""
    s = state.snapshot()
    if (s.manual_mode_set_at and s.charger_state == state.State.CHARGING
            and s.active_amperage == config.MAX_CHARGER_AMPERAGE):
        reply = f"⚡ Already charging at max power ({s.active_amperage}A)."
    else:
        reply = start_charging(config.MAX_CHARGER_AMPERAGE)
        if reply.startswith("Error"):
            return reply
    now = datetime.now(config.TZ)
    state.manual_mode_set_at = now
    return f"{reply}\nManual mode runs until {manual_reset_at(now):%a %H:%M}; /stop or /auto to end it."


def stop_charging() -> str:
    """Immediately forces the charger to stop charging."""
    try:
        stop_and_restore_defaults()

        state.end_session("Stopped manually via Telegram bot")
        state.clear_manual_guards()
        config.update(MANUAL_MODE_OVERRIDE="manual")

        notify("🔴 Charging stopped (Forced manually via Telegram)")
        _trigger_cycle()
        return "Success: Sent stop command. Switched to Manual override to prevent an automatic restart."
    except Exception as e:
        return f"Error stopping charger: {e}"


def set_charger_amperage(amperage: int) -> str:
    """Updates the charger's amperage limit dynamically (between 8 and 32 Amps).

    Args:
        amperage: The current limit to set in Amps.
    """
    clamped = _clamp_amperage(amperage, default=0)
    if not clamped:
        return (f"Error: Amperage must be between {config.MIN_CHARGER_AMPERAGE} "
                f"and {config.MAX_CHARGER_AMPERAGE} Amps.")
    try:
        set_charger_amperage_limit(clamped)
        state.active_amperage = clamped
        return f"Success: Charger amperage limit set to {clamped}A."
    except Exception as e:
        return f"Error setting amperage: {e}"


def manage_custom_alert(action: str = "list", field: str = "battery_pct", operator: str = "gte",
                        value: float = 80.0, message: str = "", alert_id: str = "") -> str:
    """Manages custom notification alerts: add a new alert, list active alerts, or remove one.

    Args:
        action: One of 'add', 'list', or 'remove'.
        field: Metric to monitor ('battery_pct', 'solar_kw', 'home_kw', 'grid_kw', 'charging_status', 'is_plugged_in', 'log_errors').
        operator: Comparison operator ('eq', 'ne', 'gt', 'gte', 'lt', 'lte').
        value: Numeric threshold to compare against.
        message: Alert message sent when the condition triggers.
        alert_id: 8-character ID of the alert to remove.
    """
    act = (action or "list").lower().strip()
    if act in ("add", "create", "set"):
        return add_alert(field=field, operator=operator, value=value, message=message, once=True)
    if act in ("remove", "delete", "clear"):
        return remove_alert(alert_id)
    return list_alerts()


def get_daily_charging_cost(date_or_period: str = "today") -> str:
    """Calculates grid energy drawn (kWh), solar energy used, total energy added, estimated miles added, and cost ($) for EV charging over a period.
    Use this whenever the user asks about total miles added today, miles or range added, total kWh charged, charging cost, or solar energy used.

    Args:
        date_or_period: Period or date, e.g. 'today', 'yesterday', 'this_week', 'this_month', or 'YYYY-MM-DD'.
    """
    return json.dumps(calc_cost(period=date_or_period))


def get_home_energy_summary(date_or_period: str = "today") -> str:
    """Calculates total home electricity consumption, solar generated, grid imported, total bill cost, and the split between EV charging and home appliances.
    Use this whenever the user asks how much the home consumed or cost over a period.

    Args:
        date_or_period: Period or date, e.g. 'today', 'yesterday', 'this_week', 'this_month', or 'YYYY-MM-DD'.
    """
    return json.dumps(calc_home_summary(period=date_or_period))


def get_energy_saving_advice() -> str:
    """Analyses recent 7-day usage to find peak solar windows, high-cost grid draws, and actionable ways to reduce the bill.
    Use this whenever the user asks for advice on reducing their bill or when to run heavy appliances.
    """
    return json.dumps(calc_advice())


def add_agent_instruction(text: str) -> str:
    """Saves a note or override instruction for the Daily AI Agent to apply on its next run."""
    if add_user_instruction(text):
        return f"Success: Saved instruction '{text}' for the Daily AI Agent."
    return "Error: Failed to save the instruction. Please check the Google Sheets integration."


def set_miles_goal(miles: float, deadline: str, car: str = "") -> str:
    """Sets a goal to add a number of miles to one car by a deadline, e.g. "add 100 miles by tomorrow".
    The charger uses solar first and charges at the cheapest night rate only for what solar can't cover in time.

    Args:
        miles: Miles of range to add.
        deadline: Local deadline as 'YYYY-MM-DD HH:MM' (24-hour). For a day with no time (e.g. 'by tomorrow', 'within 2 days') use 23:59 of that day.
        car: 'Model Y' (the Tesla) or 'Prologue' (the Honda). Leave empty if not said: the car on the charger.
    """
    now = datetime.now(config.TZ)
    try:
        goal = charge_goal.set_goal(float(miles), _deadline(deadline), now,
                                    _car_named(car) if car else cars.current_car())
    except (TypeError, ValueError) as e:
        return _goal_error(e, now)
    _trigger_cycle()
    kwh = goal["miles"] / cars.miles(goal["car"], 1)
    return (f"Success: Goal set to add {goal['miles']:.0f} miles to the {goal['car']} (~{kwh:.1f} kWh) by "
            f"{goal['deadline']:%A %b %d %H:%M}. {_goal_outlook(goal, now)}")


def set_battery_goal(target_pct: float, deadline: str) -> str:
    """Sets a goal to bring the Model Y (the Tesla) to a battery level by a deadline, e.g. "Tesla to 80% by 7 AM".
    Not for the Prologue, whose battery can't be read: use set_miles_goal for it. Replaces any active goal.

    Args:
        target_pct: Battery percentage to reach, up to 100.
        deadline: Local deadline as 'YYYY-MM-DD HH:MM' (24-hour). If no time is given, use 07:00 on the next morning.
    """
    now = datetime.now(config.TZ)
    car = tesla_fleet.get_car(max_age_s=0)
    if not car:
        return "Error: the Model Y's battery can't be read right now. Try again later, or set a miles goal instead."
    try:
        goal = charge_goal.set_battery_goal(float(target_pct), _deadline(deadline), now, car["battery_pct"])
    except (TypeError, ValueError) as e:
        return _goal_error(e, now)
    _trigger_cycle()
    reply = (f"Success: Goal set to bring the Model Y from {car['battery_pct']}% to {goal['target_pct']:.0f}% "
             f"(~{cars.battery_kwh('Model Y', goal['target_pct'] - car['battery_pct']):.0f} kWh) by "
             f"{goal['deadline']:%A %b %d %H:%M}. {_goal_outlook(goal, now)}")
    if car["limit_pct"] < goal["target_pct"]:
        reply += (f" WARNING: the car's own charge limit is {car['limit_pct']}%, so it will stop there. "
                  f"Raise the limit in the Tesla app.")
    return reply


def _deadline(text: str) -> datetime:
    """'YYYY-MM-DD HH:MM', or a date alone for the end of that day, in local time."""
    text = (text or "").strip()
    if len(text) == 10:
        text += " 23:59"
    return datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=config.TZ)


def _goal_error(e: Exception, now: datetime) -> str:
    return f"Error: {e}. Current local time is {now:%Y-%m-%d %H:%M %A}; pass deadline as 'YYYY-MM-DD HH:MM'."


def _goal_outlook(goal: dict, now: datetime) -> str:
    """How the goal will be met, and a warning when the cheap hours before the deadline are too few."""
    text = ("Solar is used first; night charging at the cheapest rate only covers what solar is not expected to "
            "provide in time, whatever the Powerwall level.")
    needed = charge_goal.night_kwh_needed(now, goal, charge_goal.progress(goal)["remaining_kwh"])
    cheap = charge_goal.cheap_kwh_until(now, goal["deadline"])
    if needed > cheap:
        text += (f" WARNING: about {needed:.0f} kWh is needed beyond solar but only about {cheap:.0f} kWh fits in the "
                 f"cheap hours before the deadline. /full charges faster, at any rate.")
    return text


def set_plug_reminder(battery_pct: float, hour: int = None) -> str:
    """Changes the evening reminder to plug in the Model Y when its battery is low.

    Args:
        battery_pct: Remind when the battery is below this percentage; 0 turns the reminder off.
        hour: Optional hour (0-23) of the evening check. Only pass if explicitly requested.
    """
    try:
        pct, at = float(battery_pct), config.PLUG_REMINDER_HOUR if hour is None else int(hour)
    except (TypeError, ValueError):
        return "Error: battery_pct and hour must be numbers."
    if not (0 <= pct <= 100 and 0 <= at <= 23):
        return "Error: battery_pct must be 0-100 and hour 0-23."
    config.update(PLUG_REMINDER_PCT=pct, PLUG_REMINDER_HOUR=at)
    return f"Success: The Model Y is checked at {at}:00; reminder below {pct:g}%." if pct else "Success: Plug-in reminder off."


def get_real_cost_per_mile(period: str = "this_month") -> str:
    """The Model Y's real cost per mile and mi/kWh, from its odometer and battery instead of the EPA estimate.

    Args:
        period: e.g. 'this_week', 'last_week', 'this_month', 'last_month' or 'YYYY-MM-DD'.
    """
    result = odometer.real_cost(period)
    return json.dumps(result) if result else "Not enough odometer readings with driving in that period yet."


def _car_named(name: str) -> str:
    """The car meant by "tesla", "the Honda", "model y"...; raises ValueError if unclear."""
    text = name.lower()
    if "tesla" in text or "model" in text:
        return "Model Y"
    if "honda" in text or "prologue" in text:
        return "Prologue"
    raise ValueError(f"unknown car '{name}'; use {' or '.join(cars.CARS)}")


def _current_plug_in() -> int:
    """When the car now on the charger arrived: the running session's start or the last plug-in, if later."""
    start = state.charge_session_start or datetime.now(config.TZ)
    last = next(reversed(cars.plug_log()), None)
    if last is None or state.charge_session_start:
        return max(last or 0, int(start.timestamp()))
    return last


def set_plugged_in_car(car: str) -> str:
    """Records which car is on the charger now. Use when the user says which car they plugged in, or corrects it.

    Args:
        car: 'Model Y' (the Tesla) or 'Prologue' (the Honda).
    """
    try:
        name = _car_named(car)
    except ValueError as e:
        return f"Error: {e}."
    return _save_car(_current_plug_in(), name)


def _save_car(ts: int, car: str) -> str:
    if not cars.set_car(ts, car):
        return "Error: could not save the car to Google Sheets. Please try again."
    return f"✅ {car} on the charger since {datetime.fromtimestamp(ts, config.TZ):%a %-I:%M %p}."


def car_buttons(ts: int) -> telebot.types.InlineKeyboardMarkup:
    """One button per car, for the plug-in at `ts` (same data as the plug-in question in main.py)."""
    markup = telebot.types.InlineKeyboardMarkup()
    markup.row(*(telebot.types.InlineKeyboardButton(car, callback_data=f"car:{ts}:{car}") for car in cars.CARS))
    return markup


def get_miles_goal() -> str:
    """Shows the active miles or battery goal: progress, what remains, the deadline, and how much may be charged at night."""
    goal = charge_goal.get_goal()
    if goal is None:
        return "No charging goal is active."
    prog = charge_goal.progress(goal)
    night = charge_goal.night_kwh_needed(datetime.now(config.TZ), goal, prog["remaining_kwh"])
    return json.dumps({
        "summary": charge_goal.describe(goal, prog),
        "deadline": goal["deadline"].strftime("%Y-%m-%d %H:%M"),
        **prog,
        "kwh_needed_beyond_expected_solar": night,
    })


def clear_miles_goal() -> str:
    """Cancels the active miles or battery goal, so night charging stops and only solar charging continues."""
    if charge_goal.get_goal() is None:
        return "No charging goal was active."
    if not charge_goal.clear_goal():
        return "Error: Failed to clear the goal. Please check the Google Sheets integration."
    _trigger_cycle()
    return "Success: Charging goal cancelled."


def trigger_daily_agent() -> str:
    """Runs the Daily AI Agent planner to analyse recent solar generation, optimise the charge window, and update battery thresholds.
    Use this whenever the user asks to run the daily agent or plan today's charging.
    """
    from agent.daily_agent import run_daily_agent
    try:
        if not run_daily_agent():
            return "Error: The Daily AI Agent failed; the reason was sent to Telegram. Settings are unchanged."
        return "Success: Ran the Daily AI Agent. The plan and settings have been updated and sent to Telegram."
    except Exception as e:
        return f"Error executing the Daily AI Agent: {e}"


def run_antigravity_dev_task(task_description: str, pr_number: int = None) -> str:
    """Dispatches an autonomous developer agent in the background to investigate logs, fix code, run tests, and open or update a GitHub Pull Request.
    Use this whenever the user asks to investigate a bug, fix code, add a feature, or create/update a PR.

    Args:
        task_description: Detailed description of what to investigate, fix, or update.
        pr_number: Optional PR number if updating an existing open PR.
    """
    from agent.dev_agent import dispatch_dev_task_background
    dispatch_dev_task_background(task_description, pr_number)
    target = f"update PR #{pr_number}" if pr_number else "investigate, fix, and open a Pull Request"
    return f"Autonomous agent dispatched in the background to {target}. You will get a Telegram notification when it finishes."


def restart_and_update_application() -> str:
    """Restarts the container so it pulls the latest code from GitHub and reloads.
    Use this whenever the user asks to restart, update, pull the latest code, or reload after merging a PR.
    """
    _schedule_exit("restart requested in chat")
    return "🔄 Restarting now. The container will pull the latest code from GitHub and be back in ~5-10 seconds."


def _schedule_exit(reason: str = "Telegram /update", delay: float = 2.0):
    """Exits after a short delay so the acknowledgement reaches Telegram first, ensuring all Sheets writes flush."""
    def worker():
        time.sleep(delay)
        log.info("RESTART | Flushing pending writes, then exiting to trigger a container restart and git pull.")
        lifecycle.flush_pending()
        lifecycle.record_exit(reason)
        os._exit(0)
    threading.Thread(target=worker, daemon=True, name="Restart").start()


# ── Monthly report ──────────────────────────────────────────────────────────

_pending_image = threading.local()


def generate_monthly_report(period: str = "last_month") -> str:
    """Generates a high-resolution PNG monthly electricity bill report for a month (e.g. 'last_month', 'this_month', 'June 2026', or 'YYYY-MM').
    Use this whenever the user asks for a monthly bill report, usage graph, or bill image.
    """
    data = get_monthly_billing_data(period=period)
    if "error" in data:
        return json.dumps({"error": data["error"]})

    # Hand the computed summary straight to the renderer rather than recomputing it.
    path = generate_monthly_report_image(period=period, data=data)
    if not (path and os.path.exists(path)):
        return json.dumps({"error": "Failed to generate the monthly report image."})
    _pending_image.path = path
    return json.dumps({"status": "success", "image_path": path,
                       "note": "Monthly report PNG generated successfully."})


def get_weekly_report(period: str = "last_week") -> str:
    """Weekly car charging and home energy report: sessions, kWh, cost, solar share, peak use, whole-home estimate.
    period is 'last_week' (Monday to Sunday) or 'this_week' (so far). Use for any weekly summary request.
    """
    from reporting.weekly_report import weekly_report_text
    return weekly_report_text(period)


def _send_report_photo(bot, chat_id, path: str) -> bool:
    """Sends a generated bill infographic; False when there is no image to send."""
    if not (path and os.path.exists(path)):
        return False
    with open(path, "rb") as f:
        bot.send_photo(chat_id, photo=f, caption="⚡ <b>Monthly Electricity & Utility Bill Report</b>",
                       parse_mode="HTML")
    return True


def send_monthly_telegram_report(period: str = "last_month"):
    """Sends the monthly bill infographic to the configured Telegram user."""
    if not (config.TELEGRAM_BOT_TOKEN and config.TELEGRAM_ALLOWED_USER_ID):
        return
    try:
        if _send_report_photo(telebot.TeleBot(config.TELEGRAM_BOT_TOKEN), config.TELEGRAM_ALLOWED_USER_ID,
                              generate_monthly_report_image(period=period)):
            log.info("Sent the monthly report image to Telegram.")
    except Exception as e:
        log.error(f"Failed to send the monthly report to Telegram: {e}")


def _model_y_text(tesla: dict) -> str:
    return (f"Model Y {tesla['battery_pct']}% · limit {tesla['limit_pct']}% · ~{tesla['range_miles']} mi"
            f" (as of {datetime.fromisoformat(tesla['as_of']):%a %-I:%M %p})")


def car_text() -> str:
    """The /car message: which car is on the charger, and the Model Y's battery or how to allow reading it."""
    if state.last_plug == "unplugged":  # as of the last 15-minute check
        text = f"🚗 Nothing is plugged in. Last on the charger: <b>{cars.current_car()}</b>. Tap to change."
    else:
        text = f"🚗 On the charger: <b>{cars.current_car()}</b>. Tap to change."
    # Right after the owner allows access, /car must see it at once.
    tesla = tesla_fleet.get_car(0 if tesla_fleet.car_access_denied else tesla_fleet.CAR_MAX_AGE_S)
    if tesla:
        text += f"\n🔋 {_model_y_text(tesla)}"
        if tesla["tires_psi"]:
            text += f"\n🛞 {' · '.join(map(str, tesla['tires_psi']))} psi (front left, front right, rear left, rear right)"
        if tesla["low_tires"]:
            text += f"\n⚠️ Low: {', '.join(tesla['low_tires'])}"
        odometer.record(tesla)
        logged = odometer.readings()
        if logged:
            at = max(logged)
            text += f"\n🛣 {logged[at][0]:,.0f} mi on the odometer ({datetime.fromtimestamp(at, config.TZ):%a %b %-d})"
        else:
            text += "\n🛣 Odometer: read the next time the car is awake, e.g. when you plug in"
        if tesla["update"]:
            text += f"\n⬆️ Software update {html.escape(tesla['update'])} is waiting"
    elif tesla_fleet.car_access_denied:
        text += (f"\n\nTo recognise the Model Y by itself, "
                 f"<a href=\"{html.escape(tesla_fleet.car_access_url())}\">let this app read your Tesla</a>, then send "
                 f"/car again. A \"not found\" page after you approve is normal.")
    return text


def status_text() -> str:
    """A compact live status card built without the AI model, so it works when the model is down."""
    s = json.loads(get_system_status())
    now = datetime.now(config.TZ)

    def kw(key):
        return "–" if s.get(key) is None else f"{s[key]} kW"

    if s["is_charging"]:
        car = (f"charging at {s['amperage_limit']}A · {s['session_duration_minutes']:.0f} min · "
               f"{s['cp_session_energy_kwh']:.1f} kWh · ~{s['cp_miles_added']:.0f} mi")
    elif s["charging_status"] == "FULLY_CHARGED":
        car = "plugged in, fully charged"
    else:
        car = "plugged in, not charging"
    car = f"{s['car']} {car}" if s["is_plugged_in"] else "Unplugged"
    battery = "–" if s["battery_pct"] is None else f"{s['battery_pct']}% ({s['battery_activity']})"
    lines = [
        f"⚡ <b>Status</b> · {now:%H:%M} · {config.MANUAL_MODE_OVERRIDE.upper()} mode",
        f"🚗 {car}",
        f"🔋 Powerwall {battery}",
        f"☀️ Solar {kw('solar_kw')} · 🏠 Home {kw('home_kw')} · 🔌 Grid {kw('grid_kw')}",
        f"⚙️ Window {config.ALLOWED_CHARGE_START_HOUR}:00–{config.ALLOWED_CHARGE_END_HOUR}:00 · "
        f"start ≥{config.BATTERY_START_PCT:g}% · stop &lt;{config.BATTERY_STOP_PCT:g}%",
        f"💲 {get_tou_period(now).replace('_', '-')} ${get_tou_rate(now):.3f}/kWh",
    ]
    if s["model_y"]:
        lines.insert(2, f"🔋 {_model_y_text(s['model_y'])}")
    if s["miles_goal"] != "none":
        lines.append(f"🎯 {html.escape(s['miles_goal'])}")
    if s["manual_guard_stop_battery_pct"] is not None or state.manual_guard_stop_time:
        guards = [f"battery &lt; {s['manual_guard_stop_battery_pct']}%"] if s["manual_guard_stop_battery_pct"] is not None else []
        if state.manual_guard_stop_time:
            guards.append(f"{state.manual_guard_stop_time:%a %H:%M}")
        lines.append(f"🛑 Manual charge stops at: {' or '.join(guards)}")
    return "\n".join(lines)


# ── Response formatting ─────────────────────────────────────────────────────

_UNSUPPORTED_TAGS = re.compile(
    r"</?(?:ul|ol|li|p|br|div|span|header|footer|section|h[1-6]|table|tr|td|th)[^>]*>", re.IGNORECASE)


# Tags Telegram's HTML mode accepts; anything else in model text is escaped.
_ALLOWED_TAG = re.compile(
    r"(</?(?:b|strong|i|em|u|ins|s|strike|del|code|pre|blockquote|tg-spoiler)>|<a href=\"[^\"<>]*\">|</a>)",
    re.IGNORECASE)


def clean_telegram_html(text: str) -> str:
    """Normalises model output (HTML or Markdown) into the HTML subset Telegram accepts.

    Stray "<", ">" and "&" (e.g. "stop below < 35%") are escaped: Telegram
    rejects the whole message otherwise.
    """
    if not text:
        return ""
    text = _UNSUPPORTED_TAGS.sub("\n", text)
    text = re.sub(r"^[ \t]*#{1,6}[ \t]+(.+?)[ \t#]*$", r"**\1**", text, flags=re.MULTILINE)
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)
    text = re.sub(r"`([^`]+)`", r"<code>\1</code>", text)
    text = re.sub(r"(?<!\w)\*([^\*\n]+?)\*(?!\w)", r"<i>\1</i>", text)
    text = re.sub(r"(?<!\w)_([^_\n]+?)_(?!\w)", r"<i>\1</i>", text)
    text = re.sub(r"^[ \t]*[\*\-][ \t]+", "• ", text, flags=re.MULTILINE)
    parts = _ALLOWED_TAG.split(text)
    text = "".join(part if i % 2 else html.escape(html.unescape(part), quote=False)
                   for i, part in enumerate(parts))
    return re.sub(r"\n{3,}", "\n\n", text).strip()


# ── LLM message handling ────────────────────────────────────────────────────

# Whether this thread's current turn has read web pages.
_turn = threading.local()


def _not_after_web(fn):
    """Web pages can carry text that tries to instruct the model, so no action runs in a turn that read them."""
    @functools.wraps(fn)
    def guarded(**kwargs):
        if _turn.used_web:
            return "Not done: actions are off after a web search. Ask the user to confirm this action in a new message."
        return fn(**kwargs)
    return guarded


READ_TOOLS = [
    get_system_status, estimate_charge_time, search_web, get_recent_charging_sessions, get_daily_charging_cost,
    get_home_energy_summary, get_energy_saving_advice, generate_monthly_report, get_weekly_report,
    get_tou_schedule, get_tesla_powerwall_status, read_application_logs, read_source_code,
    get_real_cost_per_mile, get_miles_goal,
]
ACTION_TOOLS = [
    set_battery_thresholds, set_blackout_hours, set_override_mode,
    start_charging, stop_charging, set_charger_amperage, manage_custom_alert,
    switch_llm_model, trigger_daily_agent, add_agent_instruction,
    set_miles_goal, set_battery_goal, set_plug_reminder, clear_miles_goal, set_plugged_in_car,
    run_antigravity_dev_task, restart_and_update_application,
]
TOOLS = READ_TOOLS + [_not_after_web(fn) for fn in ACTION_TOOLS]

SYSTEM_INSTRUCTION = (
    "You are an AI assistant for a Smart EV Charger. You help the user monitor and control their solar EV charging system.\n\n"
    "Answer any question, not only the ones listed here: pick the tools that have the facts, call several if needed, and work out the answer from their results. Use 'search_web' when they don't have it, and name the source with its link. Say so when something can't be found.\n\n"
    "CAPABILITIES & TOOLS:\n"
    "- Charging time: for 'when will it reach 80%?' or 'how long to 85%?', call 'estimate_charge_time' (never 'set_battery_goal', which changes the charging). Say it is an estimate, and pass on its warning or automation note.\n"
    "- Real-time status: Call 'get_system_status' or 'get_tesla_powerwall_status' for Powerwall battery %, solar, home load, grid, and charger state.\n"
    "- History & metrics: Call 'get_daily_charging_cost' (returns 'total_sessions_count' for session count, and 'total_kwh_added') or 'get_recent_charging_sessions' (pass date_or_period='today' or 'yesterday' to filter by date), 'get_home_energy_summary', or 'get_weekly_report' (weekly car + home report; show its text as is).\n"
    "- Advice & TOU rates: Call 'get_energy_saving_advice' or 'get_tou_schedule'.\n"
    "- Charger control: Call 'start_charging' (use 32A for full/maximum power, 20A otherwise) or 'stop_charging'. Only pass stop_battery_pct, stop_at_hour, or duration_hours if explicitly asked.\n"
    "- Thresholds & blackout: Call 'set_battery_thresholds', 'set_blackout_hours', or 'set_override_mode'.\n"
    "- Miles goals: when the user asks to add miles/range by a time (e.g. 'add 100 miles by tomorrow', 'within 2 days'), call 'set_miles_goal'; use 'get_miles_goal' for progress and 'clear_miles_goal' to cancel. Work out the deadline from the current local time given at the start of each message.\n"
    "- Battery goals: when the user wants the Tesla at a percentage (e.g. 'Tesla to 80% by 7 AM'), call 'set_battery_goal'; repeat any WARNING it returns. 'get_miles_goal' and 'clear_miles_goal' work for it too.\n"
    "- Two cars share the charger: Model Y (the Tesla) and Prologue (the Honda). When the user says which one is plugged in, call 'set_plugged_in_car'. Totals per car are in 'by_car' from 'get_daily_charging_cost'. For the Tesla's real cost per mile or efficiency call 'get_real_cost_per_mile'; for its plug-in reminder 'set_plug_reminder'.\n"
    "- Alerts & models: Call 'manage_custom_alert' or 'switch_llm_model'.\n"
    "- Daily planner & system: Call 'trigger_daily_agent', 'generate_monthly_report', 'read_application_logs', 'read_source_code', or 'restart_and_update_application'.\n\n"
    "CRITICAL OPERATIONAL RULES:\n"
    "1. When asked how many charging sessions happened (e.g. 'How many charging sessions happened today?'), report 'total_sessions_count' from 'get_daily_charging_cost'. NEVER report 'charging_intervals_count' (which counts polling rows, not sessions).\n"
    "2. When the user asks for session details or history for a specific day (or asks 'Total charging session details' after asking about today/yesterday), ALWAYS pass date_or_period='today' (or the specified date) to 'get_recent_charging_sessions' so sessions from other days are excluded.\n"
    "3. Whenever the user asks about status, metrics, battery, solar, or costs, ALWAYS call the relevant tool to fetch fresh live data. Never guess or use stale numbers.\n"
    "4. In MANUAL mode, automatic solar optimization and battery-stop thresholds are paused until auto mode is restored.\n"
    "5. After running a tool, always provide a concise, friendly natural language summary of the results.\n"
    "6. Format responses using clean Telegram HTML (<b>bold</b>, <i>italic</i>, <code>code</code>). Avoid unsupported HTML tags."
)

_history: list = []
_history_lock = threading.Lock()


def handle_message_with_llm(text: str) -> str:
    """Runs one assistant turn against the shared conversation history; returns Telegram HTML."""
    global _history
    cfg = llm_client.resolve_llm_config()
    if not cfg.get("api_key"):
        return f"LLM API key is not configured for provider '{cfg.get('provider')}'. Please set the environment variables."

    if text.strip().lower() in ("/clear", "/reset"):
        with _history_lock:
            _history = []
        return "Conversation history cleared."

    with _history_lock:
        history = list(_history)

    _turn.used_web = False
    # The bot has no clock of its own; relative dates like "tomorrow" need one.
    stamped = f"[Current local time: {datetime.now(config.TZ):%A %Y-%m-%d %H:%M %Z}]\n{text}"
    reply, updated = llm_client.chat_with_tools(
        history=history, user_text=stamped, tools=TOOLS, system_instruction=SYSTEM_INSTRUCTION,
    )

    calls = llm_client.tool_calls_made(updated, stamped)
    # Web text is dropped from the history, so it can't steer a later turn where actions are allowed.
    kept = [{**m, "content": "(web results, already used)"} if m.get("name") == "search_web" else m for m in updated]
    with _history_lock:
        _history = llm_client.trim_history(kept, MAX_HISTORY_MESSAGES)
    # The label names the model that actually answered (the fallback, if used).
    # An empty reply stays empty so the caller's status fallback still triggers.
    if not reply.strip():
        return ""
    return "\n\n".join(filter(None, (clean_telegram_html(reply), tool_calls_text(calls), llm_client.model_label())))


_SHOWN_CHARS = 160  # of each tool call's arguments and result


def tool_calls_text(calls: list[tuple[str, str, str]]) -> str:
    """The tools behind an answer, with what was asked and returned, folded up until tapped."""
    if not calls:
        return ""

    def short(text: str) -> str:
        text = " ".join(text.split())
        return html.escape(text[:_SHOWN_CHARS] + ("…" if len(text) > _SHOWN_CHARS else ""), quote=False)

    lines = [f"{i}. <b>{html.escape(name)}</b>({short((args or '').strip().removeprefix('{').removesuffix('}'))})\n→ {short(result)}"
             for i, (name, args, result) in enumerate(calls, 1)]
    return f"<blockquote expandable>🔧 Tool calls: {len(calls)}\n" + "\n".join(lines) + "</blockquote>"


# ── Polling loop ────────────────────────────────────────────────────────────

# Shown in Telegram's command menu and in /help.
COMMANDS = (
    ("status", "Live charger, Powerwall and solar status"),
    ("full", "Charge at max power now"),
    ("stop", "Stop charging now"),
    ("auto", "Return to automatic charging"),
    ("car", "Show or change which car is plugged in"),
    ("plan", "Run the AI planner now"),
    ("bill", "Monthly bill infographic"),
    ("weekly", "Weekly car and home energy report"),
    ("logs", "Recent events, e.g. /logs 30 ERROR"),
    ("model", "Show or switch the AI model"),
    ("update", "Pull the latest code and restart"),
    ("clear", "Forget the chat history"),
)

HELP_TEXT = (
    "🔋 <b>Welcome to the Smart EV Charger Assistant!</b>\n\n"
    "I'm powered by AI and can control your solar charger. Text me in natural language, for example:\n"
    "• <i>'Run daily agent'</i> or <i>'Plan today's charging'</i>\n"
    "• <i>'Why did charging stop last time?'</i>\n"
    "• <i>'What are the peak and partial peak timings?'</i>\n"
    "• <i>'Switch model to nvidia'</i> or <i>'Use gemini pro'</i>\n"
    "• <i>'Tesla to 80% by 7 AM'</i>\n"
    "• <i>'When will it reach 80%? And 85%?'</i>\n"
    "• <i>'Compare my cost per mile with California gas prices now'</i>\n"
    "• <i>'Charge with full power'</i>\n"
    "• <i>'Stop charging when battery goes below 40%'</i>\n"
    "• <i>'Turn on manual mode'</i>\n\n"
    "<b>Instant commands (no AI needed):</b>\n" + "\n".join(f"/{name} – {text}" for name, text in COMMANDS)
)


class AuthMiddleware(BaseMiddleware):
    """Rejects every message from anyone but the allowlisted owner.

    This runs before dispatch, so authorisation cannot be forgotten when a new
    handler is added — which matters because an accepted message can reach
    shell execution through the dev agent, restart the container, and start or
    stop the physical charger.
    """

    def __init__(self, bot):
        super().__init__()
        self.bot = bot
        self.update_types = ["message", "edited_message"]

    def pre_process(self, message, data):
        if message.from_user.id == config.TELEGRAM_ALLOWED_USER_ID:
            return None
        log.warning(
            f"UNAUTHORIZED | Rejected Telegram message from user_id={message.from_user.id} "
            f"(@{getattr(message.from_user, 'username', None)})"
        )
        try:
            self.bot.reply_to(message, "Unauthorized: you are not allowed to control this EV charger.")
        except Exception:
            pass
        return CancelUpdate()

    def post_process(self, message, data, exception):
        if exception:
            log.error(f"Unhandled Telegram handler error: {exception}", exc_info=exception)


def _bot_polling_loop():
    bot = telebot.TeleBot(config.TELEGRAM_BOT_TOKEN, use_class_middlewares=True)
    bot.setup_middleware(AuthMiddleware(bot))

    def command(*names):
        """Registers a slash-command handler. Authorisation is handled upstream."""
        def decorator(fn):
            bot.message_handler(commands=list(names))(fn)
            return fn
        return decorator

    @command("start", "help")
    def _help(message):
        bot.reply_to(message, HELP_TEXT, parse_mode="HTML")

    @command("model", "models")
    def _model(message):
        parts = (message.text or "").strip().split(maxsplit=2)
        if len(parts) > 1 and parts[1].lower() == "free":
            bot.send_chat_action(message.chat.id, "typing")
            text, markup = free_models_menu(parts[2] if len(parts) > 2 else "")
            bot.reply_to(message, text, parse_mode="HTML", reply_markup=markup)
            return
        if len(parts) == 1:
            bot.send_chat_action(message.chat.id, "typing")
            text, markup = top_models_menu()
            bot.reply_to(message, text, parse_mode="HTML", reply_markup=markup)
            return
        bot.send_chat_action(message.chat.id, "typing")  # the test call can take a few seconds
        bot.reply_to(message, switch_llm_model(parts[1], parts[2] if len(parts) > 2 else None),
                     parse_mode="HTML")

    @bot.callback_query_handler(func=lambda call: (call.data or "").startswith("model:"))
    def _pick_model(call):
        # Button taps bypass AuthMiddleware (it only sees messages), so check here.
        if call.from_user.id != config.TELEGRAM_ALLOWED_USER_ID:
            bot.answer_callback_query(call.id, "Unauthorized.")
            return
        model = pick_model_button(call.data)
        if model is None:
            bot.answer_callback_query(call.id, "" if call.data == "model:header" else
                                      "This list is out of date. Send /model again.")
            return
        bot.answer_callback_query(call.id, f"Testing {model}…")
        chat_id, message_id = call.message.chat.id, call.message.message_id
        bot.edit_message_text(f"⏳ Testing <code>{html.escape(model)}</code>…", chat_id, message_id, parse_mode="HTML")
        # The buttons stay, so another model is one tap away if this one doesn't answer.
        bot.edit_message_text(switch_llm_model(model), chat_id, message_id, parse_mode="HTML",
                              reply_markup=retick_model_buttons(call.message.reply_markup))

    @command("car")
    def _car(message):
        bot.reply_to(message, car_text(), parse_mode="HTML",
                     reply_markup=car_buttons(_current_plug_in()))

    @bot.callback_query_handler(func=lambda call: (call.data or "").startswith("car:"))
    def _pick_car(call):
        # Button taps bypass AuthMiddleware (it only sees messages), so check here.
        if call.from_user.id != config.TELEGRAM_ALLOWED_USER_ID:
            bot.answer_callback_query(call.id, "Unauthorized.")
            return
        _, ts, car = call.data.split(":")
        reply = _save_car(int(ts), car)
        bot.answer_callback_query(call.id, reply)
        # The buttons stay, so a wrong tap can be corrected here.
        try:
            bot.edit_message_text(f"{reply} Tap to change.", call.message.chat.id, call.message.message_id,
                                  reply_markup=car_buttons(int(ts)))
        except telebot.apihelper.ApiTelegramException:
            pass  # same car tapped twice: Telegram rejects an edit that changes nothing

    @command("status")
    def _status(message):
        bot.send_chat_action(message.chat.id, "typing")
        bot.reply_to(message, status_text(), parse_mode="HTML")

    @command("full", "max")
    def _full(message):
        bot.reply_to(message, html.escape(charge_full()))

    @command("stop")
    def _stop(message):
        bot.reply_to(message, html.escape(stop_charging()))

    @command("auto")
    def _auto(message):
        bot.reply_to(message, html.escape(set_override_mode("auto")))

    @command("restart", "update")
    def _restart(message):
        bot.reply_to(message, "🔄 <b>Restarting...</b>\nPulling the latest code. Back online in ~5-10s.",
                     parse_mode="HTML")
        _schedule_exit(f"Telegram {message.text.split()[0]}")

    @command("daily_agent", "plan", "daily_plan")
    def _daily_agent(message):
        bot.send_chat_action(message.chat.id, "typing")
        from agent.daily_agent import run_daily_agent
        try:
            # On failure run_daily_agent has already sent the notice with the reason.
            if run_daily_agent():
                bot.reply_to(message, "✅ <b>Daily AI Agent finished.</b> See the update above for today's plan.",
                             parse_mode="HTML")
        except Exception as e:
            bot.reply_to(message, f"❌ <b>Daily AI Agent error:</b> {html.escape(str(e))}", parse_mode="HTML")

    @command("monthly_report", "bill", "monthly_bill")
    def _monthly(message):
        bot.send_chat_action(message.chat.id, "upload_photo")
        args = (message.text or "").split(maxsplit=1)
        period = args[1].strip() if len(args) > 1 else "last_month"
        if not _send_report_photo(bot, message.chat.id, generate_monthly_report_image(period)):
            bot.reply_to(message, f"Error: could not generate a monthly report for '{period}'.")

    @command("weekly", "week", "weekly_report")
    def _weekly(message):
        bot.send_chat_action(message.chat.id, "typing")
        args = (message.text or "").split(maxsplit=1)
        period = "this_week" if len(args) > 1 and "this" in args[1].lower() else "last_week"
        from reporting.weekly_report import weekly_report_text
        bot.reply_to(message, weekly_report_text(period), parse_mode="HTML")

    @command("logs", "log", "syslog")
    def _logs(message):
        bot.send_chat_action(message.chat.id, "typing")
        parts = (message.text or "").strip().split()
        count = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 25
        level = parts[2].upper() if len(parts) > 2 and parts[2].upper() in ("INFO", "WARNING", "ERROR") else None
        text = read_application_logs(num_lines=count, level=level)
        bot.reply_to(message, f"📋 <b>Recent System Logs</b>\n\n<pre>{html.escape(text[-TELEGRAM_MAX_CHARS:])}</pre>",
                     parse_mode="HTML")

    def _reply(message, text: str):
        """Replies in Telegram HTML; long or unparseable replies fall back to plain-text chunks."""
        if len(text) <= TELEGRAM_MAX_CHARS:
            try:
                bot.reply_to(message, text, parse_mode="HTML")
                return
            except telebot.apihelper.ApiTelegramException as e:
                log.warning(f"Telegram HTML parse error: {e}. Retrying as plain text.")
        for chunk in telebot.util.smart_split(strip_html(text).strip(), TELEGRAM_MAX_CHARS):
            bot.reply_to(message, chunk)

    @bot.message_handler(func=lambda message: True)
    def _chat(message):
        bot.send_chat_action(message.chat.id, "typing")
        _pending_image.path = None
        try:
            reply = handle_message_with_llm(message.text)
            path, _pending_image.path = _pending_image.path, None
            if reply:
                _reply(message, reply)
            elif not path:
                # The model returned nothing; the live status is the most useful answer.
                bot.reply_to(message, status_text(), parse_mode="HTML")
            _send_report_photo(bot, message.chat.id, path)
        except Exception as e:
            log.error(f"Telegram bot error: {e}", exc_info=True)
            bot.reply_to(message, f"Sorry, I encountered an error: {e}")

    try:
        bot.set_my_commands([telebot.types.BotCommand(name, text) for name, text in COMMANDS])
    except Exception as e:
        log.warning(f"Could not register the Telegram command menu: {e}")

    log.info("Telegram bot polling started.")
    while True:
        try:
            bot.infinity_polling(timeout=60, long_polling_timeout=20, logger_level=logging.WARNING)
        except Exception as e:
            log.warning(f"Telegram polling interrupted ({e}). Reconnecting in 5s...")
            time.sleep(5)


def start_telegram_bot(run_cycle_callback):
    """Starts the bot on a daemon thread, wired to trigger control cycles."""
    global RUN_CYCLE_CALLBACK
    RUN_CYCLE_CALLBACK = run_cycle_callback
    if not config.TELEGRAM_BOT_TOKEN:
        log.warning("TELEGRAM_BOT_TOKEN is not configured. Telegram bot disabled.")
        return
    if config.TELEGRAM_ALLOWED_USER_ID is None:
        # Refusing to start is the safe default: this bot can run shell commands
        # via the dev agent, so an unset allowlist must not mean "allow anyone".
        log.error(
            "TELEGRAM_ALLOWED_USER_ID is missing or not a number. Telegram bot disabled — "
            "set it to your numeric Telegram user ID to enable remote control."
        )
        return
    threading.Thread(target=_bot_polling_loop, daemon=True, name="TelegramBot").start()
    log.info("Telegram bot thread started.")
