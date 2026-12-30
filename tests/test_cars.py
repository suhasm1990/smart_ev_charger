import tests  # noqa: F401  -- must stay first: isolates Sheets and log files (see tests/__init__.py)

# isort: split
import unittest
from datetime import datetime, timedelta
from unittest import mock

import main
import reporting.csv_logger as csv_logger
import reporting.notifications as notifications
from agent import telegram_bot
from core import cars, config, state
from core import goal as charge_goal
from dashboard import data as dashboard_data
from reporting import weekly_report
from services import sheets_db
from tests.helpers import MockedCycle, charger, powerwall, tesla

NOW = datetime(2026, 12, 28, 18, 0, tzinfo=config.TZ)


def _ts(hour, day=28):
    return int(datetime(2026, 12, day, hour, tzinfo=config.TZ).timestamp())


def _row(hour, minute, charger_state, meter_kwh, action="hold"):
    when = datetime(2026, 12, 28, hour, minute, tzinfo=config.TZ)
    return {"timestamp": when.isoformat(), "date": "2026-12-28", "charger_state": charger_state, "action": action,
            "charger_amperage": "32", "solar_kw": "0", "battery_kw": "0", "home_kw": "1", "grid_kw": "1",
            "cp_session_energy_kwh": str(meter_kwh), "session_active_minutes": "15"}


# 10 kWh in the morning, 20 kWh in the afternoon.
ROWS = [
    _row(9, 0, "CHARGING", 0.0, "start"), _row(9, 15, "CHARGING", 10.0), _row(9, 30, "IDLE", 0.0),
    _row(14, 0, "CHARGING", 0.0, "start"), _row(14, 15, "CHARGING", 20.0), _row(14, 30, "IDLE", 0.0),
]


class CarTestCase(unittest.TestCase):
    def setUp(self):
        self.store = {"CHECK_INTERVAL_MINUTES": "15"}  # a reachable sheet is never empty
        state.reset_for_tests()
        self.addCleanup(state.reset_for_tests)
        for target, name, fake in (
            (sheets_db, "get_settings", lambda force_refresh=False: dict(self.store)),
            (sheets_db, "update_settings", lambda s, blocking=False: self.store.update(s) or True),
            (sheets_db, "save_car_log", lambda raw: self.store.update(CAR_LOG=raw) or True),
            (sheets_db, "save_charge_goal", lambda raw: self.store.update(CHARGE_GOAL=raw) or True),
            (csv_logger, "get_all_log_rows", lambda days=7, force_refresh=False: ROWS),
        ):
            p = mock.patch.object(target, name, fake)
            p.start()
            self.addCleanup(p.stop)


class TestCarLog(CarTestCase):
    def test_everything_is_the_prologue_until_a_plug_in_is_recorded(self):
        self.assertEqual(cars.current_car(), "Prologue")
        self.assertEqual({s["car"] for s in csv_logger.sessions_between(NOW.date(), NOW.date())}, {"Prologue"})

    def test_sessions_and_totals_are_split_by_car(self):
        cars.set_car(_ts(8), "Prologue")
        cars.set_car(_ts(13), "Model Y")
        first, second = csv_logger.sessions_between(NOW.date(), NOW.date())
        self.assertEqual((first["car"], second["car"]), ("Prologue", "Model Y"))
        self.assertEqual(first["miles_added"], round(10 * config.PROLOGUE_MILES_PER_KWH, 1))
        self.assertEqual(second["miles_added"], round(20 * config.MODEL_Y_MILES_PER_KWH, 1))

        day = csv_logger.get_daily_charging_cost("2026-12-28")
        self.assertEqual({c: t["kwh"] for c, t in day["by_car"].items()}, {"Model Y": 20.0, "Prologue": 10.0})
        self.assertAlmostEqual(day["estimated_miles_added"], first["miles_added"] + second["miles_added"], places=1)

    def test_a_late_correction_relabels_logged_energy(self):
        cars.set_car(_ts(13), "Prologue")
        cars.set_car(_ts(13), "Model Y")
        self.assertEqual(csv_logger.sessions_between(NOW.date(), NOW.date())[1]["car"], "Model Y")
        self.assertEqual(len(cars.plug_log()), 1)

    def test_nothing_is_written_while_sheets_is_unreachable(self):
        self.store.clear()
        self.assertFalse(cars.set_car(_ts(13), "Model Y"))
        self.assertEqual(self.store, {})

    def test_weekly_report_lists_each_car(self):
        cars.set_car(_ts(13), "Model Y")
        with mock.patch.object(weekly_report, "metered_daily_totals", return_value={}), \
             mock.patch.object(csv_logger, "datetime", wraps=datetime) as dt:
            dt.now.return_value = NOW
            text = weekly_report.weekly_report_text("this_week")
        self.assertIn("<b>Model Y</b>: 20.0 kWh · ~73 mi", text)
        self.assertIn("<b>Prologue</b>: 10.0 kWh · ~28 mi", text)

    def test_dashboard_month_is_split_by_car(self):
        cars.set_car(_ts(13), "Model Y")
        with mock.patch.object(csv_logger, "metered_daily_totals", return_value={}):
            car = dashboard_data._month(NOW)["car"]
        self.assertEqual(car["by_car"]["Model Y"]["kwh"], 20.0)
        self.assertEqual(car["miles"], round(20 * config.MODEL_Y_MILES_PER_KWH + 10 * config.PROLOGUE_MILES_PER_KWH))


class TestPlugInQuestion(CarTestCase):
    def ask(self, *readings):
        """Feeds charger readings 15 minutes apart; returns the questions asked."""
        with mock.patch.object(main, "notify") as notify:
            for i, reading in enumerate(readings):
                main._ask_which_car(reading, NOW + timedelta(minutes=15 * i))
        return notify.call_args_list

    def test_asks_once_per_plug_in_and_assumes_the_last_car(self):
        cars.set_car(_ts(8), "Model Y")
        calls = self.ask(charger(plugged_in=False), charger(), charger(charging=True), charger())
        self.assertEqual(len(calls), 1)
        self.assertIn("Model Y", calls[0].args[0])
        ts = int((NOW + timedelta(minutes=15)).timestamp())
        self.assertEqual(calls[0].kwargs["buttons"], [(c, f"car:{ts}:{c}") for c in cars.CARS])
        self.assertEqual(cars.plug_log()[ts], "Model Y")

    def test_the_tesla_answers_instead_of_the_user(self):
        for plugged_in, car in ((True, "Model Y"), (False, "Prologue")):
            state.last_plug = None
            reading = tesla(plugged_in=plugged_in)
            with mock.patch.object(main.tesla_fleet, "get_car", return_value=reading):
                calls = self.ask(charger(plugged_in=False), charger())
            self.assertIn(f"{car} plugged in", calls[0].args[0])
            self.assertTrue(calls[0].kwargs["buttons"])
            self.assertEqual(cars.current_car(), car)

    def test_car_message_offers_access_or_shows_the_battery(self):
        reading = tesla(low_tires=["rear left"], update="2026.44.3")
        with mock.patch.object(telegram_bot.tesla_fleet, "get_car", return_value=reading):
            text = telegram_bot.car_text()
        for part in ("Model Y 45% · limit 80% · ~147 mi (as of Mon 6:00 PM)", "42 · 42 · 41 · 42 psi",
                     "Low: rear left", "1,234 mi on the odometer", "2026.44.3"):
            self.assertIn(part, text)
        with mock.patch.object(telegram_bot.tesla_fleet, "get_car", return_value=None), \
             mock.patch.object(telegram_bot.tesla_fleet, "car_access_denied", True):
            self.assertIn("let this app read your Tesla</a>", telegram_bot.car_text())

    def test_car_message_shows_the_last_logged_odometer_of_a_sleeping_car(self):
        with mock.patch.object(telegram_bot.tesla_fleet, "get_car", return_value=tesla(odometer=None)):
            self.assertIn("next time the car is awake", telegram_bot.car_text())
            self.store["ODOMETER_LOG"] = f'{{"{_ts(8)}": [1200.0, 50]}}'
            self.assertIn("1,200 mi on the odometer (Mon Dec 28)", telegram_bot.car_text())

    def test_car_message_says_when_nothing_is_plugged_in(self):
        with mock.patch.object(telegram_bot.tesla_fleet, "get_car", return_value=None):
            self.assertIn("On the charger", telegram_bot.car_text())
            state.last_plug = "unplugged"
            self.assertIn("Nothing is plugged in", telegram_bot.car_text())

    def test_no_question_after_a_restart_with_the_car_plugged_in(self):
        self.assertEqual(self.ask(charger(), charger(charging=True)), [])

    def test_quick_swap_after_a_full_car_is_noticed(self):
        full = {**charger(), "charging_status": "FULLY_CHARGED"}
        self.assertEqual(len(self.ask(full, full, charger(charging=True))), 1)

    def test_buttons_reach_telegram(self):
        with mock.patch.object(config, "TELEGRAM_BOT_TOKEN", "t"), \
             mock.patch.object(config, "TELEGRAM_ALLOWED_USER_ID", 1), \
             mock.patch.object(config, "PUSHOVER_USER_KEY", ""), \
             mock.patch.object(notifications.requests, "post") as post:
            notifications._deliver("Which car?", buttons=[("Model Y", "car:1:Model Y")])
        self.assertEqual(post.call_args.kwargs["json"]["reply_markup"],
                         {"inline_keyboard": [[{"text": "Model Y", "callback_data": "car:1:Model Y"}]]})

    def test_full_cycle_asks_after_a_plug_in(self):
        cycle = MockedCycle()
        self.addCleanup(cycle.restore)
        cycle.install(powerwall(battery_pct=30.0), charger())
        state.last_plug = "unplugged"
        with mock.patch.object(main, "notify") as notify:
            main.run_cycle()
        self.assertIn("Which car", notify.call_args.args[0])


class TestTelegramCar(CarTestCase):
    def test_names_are_understood(self):
        for text, car in (("my Tesla", "Model Y"), ("model y", "Model Y"), ("the Honda", "Prologue")):
            telegram_bot.set_plugged_in_car(text)
            self.assertEqual(cars.current_car(), car)
        self.assertIn("Error", telegram_bot.set_plugged_in_car("the truck"))

    def test_correction_replaces_the_latest_plug_in(self):
        cars.set_car(_ts(13), "Prologue")
        telegram_bot.set_plugged_in_car("tesla")
        self.assertEqual(cars.plug_log(), {_ts(13): "Model Y"})

    def test_missed_swap_counts_from_the_running_session(self):
        cars.set_car(_ts(8), "Prologue")
        state.begin_session(datetime(2026, 12, 28, 14, 0, tzinfo=config.TZ), 32)
        telegram_bot.set_plugged_in_car("tesla")
        self.assertEqual(cars.plug_log(), {_ts(8): "Prologue", _ts(14): "Model Y"})


class TestGoalForOneCar(CarTestCase):
    def setUp(self):
        super().setUp()
        cars.set_car(_ts(8), "Prologue")
        cars.set_car(_ts(13), "Model Y")
        self.set_at = datetime(2026, 12, 28, 8, 0, tzinfo=config.TZ)

    def test_only_the_goals_car_counts(self):
        goal = charge_goal.set_goal(100, NOW + timedelta(days=1), self.set_at, "Model Y")
        self.assertEqual(charge_goal.progress(goal)["added_kwh"], 20.0)
        self.assertEqual(charge_goal.get_goal()["car"], "Model Y")

    def test_the_other_car_is_never_charged_at_night_for_it(self):
        charge_goal.set_goal(100, NOW + timedelta(days=1), self.set_at, "Prologue")
        with mock.patch.object(main, "notify") as notify, \
             mock.patch.object(charge_goal, "night_kwh_needed", return_value=9.0):
            self.assertEqual(main._goal_night_kwh(NOW), 0.0)
            self.assertIn("Plug in the Prologue", notify.call_args.args[0])
            cars.set_car(_ts(17), "Prologue")
            self.assertEqual(main._goal_night_kwh(NOW), 9.0)


if __name__ == "__main__":
    unittest.main()
