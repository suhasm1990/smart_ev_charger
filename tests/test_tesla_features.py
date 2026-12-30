"""Model Y battery goals, evening check and real cost per mile."""
import tests  # noqa: F401  -- must stay first: isolates Sheets and log files (see tests/__init__.py)

# isort: split
from datetime import datetime, timedelta
from unittest import mock

import main
import reporting.csv_logger as csv_logger
from agent import telegram_bot
from core import cars, config, state
from core import goal as charge_goal
from reporting import odometer, weekly_report
from services import sheets_db, tesla_fleet
from tests.helpers import frozen_now, tesla
from tests.test_cars import NOW, CarTestCase, _ts

KWH_PER_PCT = 326 / 3.65 / 100


class FeatureCase(CarTestCase):
    def setUp(self):
        super().setUp()
        cars.set_car(_ts(8), "Model Y")
        self.added_kwh = 0.0
        self.notes = []
        self.reading = tesla()
        for target, name, fake in (
            (sheets_db, "clear_charge_goal", lambda: self.store.pop("CHARGE_GOAL", None) is not None),
            (sheets_db, "update_settings", lambda s, blocking=False: self.store.update(s) or True),
            (csv_logger, "get_ev_kwh_since", lambda since, car: self.added_kwh),
            (csv_logger, "get_energy_saving_advice", lambda: {}),
            (tesla_fleet, "last_car", lambda: self.reading),
            (tesla_fleet, "get_car", lambda max_age_s=0: self.reading),
            (telegram_bot, "_trigger_cycle", lambda: None),
            (telegram_bot, "datetime", frozen_now(NOW)),
            (main, "notify", self.notes.append),
        ):
            p = mock.patch.object(target, name, fake)
            p.start()
            self.addCleanup(p.stop)


class TestBatteryGoal(FeatureCase):
    DEADLINE = NOW + timedelta(hours=13)

    def set_goal(self, pct=80):
        return charge_goal.set_battery_goal(pct, self.DEADLINE, NOW, 45)

    def test_energy_comes_from_the_reading_less_what_was_added_since(self):
        goal = self.set_goal()
        self.assertAlmostEqual(charge_goal.progress(goal)["remaining_kwh"], 35 * KWH_PER_PCT, places=1)
        self.added_kwh = 10.0
        self.assertAlmostEqual(charge_goal.progress(goal)["remaining_kwh"], 35 * KWH_PER_PCT - 10, places=1)

    def test_an_unreadable_car_falls_back_to_the_level_at_the_start(self):
        goal = self.set_goal()
        self.reading, self.added_kwh = None, 100.0
        prog = charge_goal.progress(goal)
        self.assertEqual((prog["remaining_kwh"], prog["met"], prog["battery_pct"]), (0.0, False, 45))

    def test_only_the_car_can_confirm_the_goal(self):
        self.set_goal()
        self.added_kwh = 100.0
        self.assertEqual(main._goal_night_kwh(NOW), 0.0)
        self.assertIn("CHARGE_GOAL", self.store)
        self.reading = tesla(battery_pct=80)
        self.assertEqual(main._goal_night_kwh(NOW), 0.0)
        self.assertNotIn("CHARGE_GOAL", self.store)
        self.assertIn("Charging goal reached", self.notes[0])

    def test_stopping_at_the_cars_limit_counts_only_when_the_limit_covers_the_goal(self):
        self.reading = tesla(battery_pct=79, at_limit=True)
        self.assertTrue(charge_goal.progress(self.set_goal(80))["met"])
        self.assertFalse(charge_goal.progress(self.set_goal(90))["met"])

    def test_expires_at_the_deadline(self):
        self.set_goal()
        self.assertEqual(main._goal_night_kwh(self.DEADLINE), 0.0)
        self.assertIn("deadline passed", self.notes[0])

    def test_telegram_tool_sets_it_and_warns(self):
        reply = telegram_bot.set_battery_goal(90, "2026-12-29 07:00")
        self.assertIn("from 45% to 90%", reply)
        self.assertIn("charge limit is 80%", reply)
        self.assertEqual(charge_goal.get_goal()["target_pct"], 90)
        # Monday 18:00 to Tuesday 02:00 holds far fewer cheap hours than 40 kWh needs.
        self.assertIn("cheap hours before the deadline", telegram_bot.set_battery_goal(90, "2026-12-29 02:00"))
        self.assertIn("Error", telegram_bot.set_battery_goal(40, "2026-12-29 07:00"))
        self.reading = None
        self.assertIn("can't be read", telegram_bot.set_battery_goal(90, "2026-12-29 07:00"))


class TestEveningCheck(FeatureCase):
    EVENING = NOW.replace(hour=20, minute=10)

    def check(self, now=EVENING, **reading):
        self.reading = tesla(**reading)
        self.notes.clear()
        main._evening_car_check(now)
        return list(self.notes)

    def test_reminds_once_when_low_and_unplugged(self):
        self.assertEqual(self.check(now=NOW, battery_pct=20, plugged_in=False), [])
        self.assertIn("Plug in the Model Y", self.check(battery_pct=20, plugged_in=False)[0])
        self.assertEqual(self.check(battery_pct=20, plugged_in=False), [])

    def test_quiet_when_plugged_in_or_charged_enough(self):
        self.assertEqual(self.check(battery_pct=20), [])
        state.last_evening_check_date = None
        self.assertEqual(self.check(battery_pct=60, plugged_in=False), [])

    def test_each_car_problem_is_reported_once(self):
        problem = {"low_tires": ["rear left"], "update": "2026.44.3"}
        note = self.check(**problem)[0]
        self.assertIn("rear left", note)
        self.assertIn("2026.44.3", note)
        self.assertEqual(self.check(now=self.EVENING + timedelta(days=1), **problem), [])
        self.assertEqual(len(self.check(now=self.EVENING + timedelta(days=2), low_tires=["front left"])), 1)

    def test_logs_the_odometer(self):
        self.check()
        self.assertEqual(list(odometer.readings().values()), [(1234.4, 45.0)])

    def test_a_sleeping_car_without_an_odometer_still_reports_low_tires(self):
        self.assertIn("rear left", self.check(odometer=None, low_tires=["rear left"])[0])
        self.assertEqual(odometer.readings(), {})

    def test_reminder_is_adjustable(self):
        with mock.patch.object(config, "update") as update:
            self.assertIn("Success", telegram_bot.set_plug_reminder(50, 21))
            self.assertIn("Error", telegram_bot.set_plug_reminder(50, 25))
        update.assert_called_once_with(PLUG_REMINDER_PCT=50.0, PLUG_REMINDER_HOUR=21)


class TestRealCost(FeatureCase):
    """The shared rows charge 10 kWh at 09:15 and 20 kWh at 14:15 on Dec 28, all from the grid."""

    def log(self, *points):
        for day, hour, miles, pct in points:
            odometer.record(tesla(datetime(2026, 12, day, hour, tzinfo=config.TZ), odometer=miles, battery_pct=pct))

    def test_miles_per_kwh_and_cost_from_the_odometer(self):
        # 90 miles on the 30 kWh charged, ending at the same battery level.
        self.log((27, 20, 1000, 60), (28, 20, 1090, 60))
        real = odometer.real_cost("2026-12-28")
        self.assertEqual((real["miles"], real["kwh_used"], real["miles_per_kwh"]), (90, 30, 3.0))
        cost = csv_logger.get_daily_charging_cost("2026-12-28")["by_car"]["Model Y"]["cost"]
        self.assertAlmostEqual(real["cents_per_mile"], cost / 90 * 100, places=1)

    def test_battery_change_counts_as_energy(self):
        self.log((27, 20, 1000, 70), (28, 20, 1090, 60))
        self.assertAlmostEqual(odometer.real_cost("2026-12-28")["kwh_used"], 30 + 10 * KWH_PER_PCT, places=1)

    def test_charging_elsewhere_is_left_out(self):
        self.log((27, 20, 1000, 60), (28, 8, 1300, 60), (28, 20, 1390, 60))
        real = odometer.real_cost("2026-12-28")
        self.assertEqual((real["miles"], real["away_miles"]), (90, 300))

    def test_not_enough_driving_gives_nothing(self):
        self.log((27, 20, 1000, 60))
        self.assertIsNone(odometer.real_cost("2026-12-28"))
        self.assertIn("Not enough", telegram_bot.get_real_cost_per_mile("2026-12-28"))

    def test_driving_is_measured_from_the_last_reading_before_the_period(self):
        self.log((24, 20, 1000, 60), (28, 20, 1090, 60))
        real = odometer.real_cost("2026-12-28")
        self.assertEqual((real["miles"], real["measured_from"]), (90, "2026-12-24"))

    def test_shown_in_the_weekly_report(self):
        self.log((27, 20, 1000, 60), (28, 20, 1090, 60))
        with mock.patch.object(weekly_report, "metered_daily_totals", return_value={}), \
             mock.patch.object(csv_logger, "datetime", wraps=datetime) as dt:
            dt.now.return_value = NOW
            self.assertIn("Model Y by odometer: 90 mi · 3.0 mi/kWh", weekly_report.weekly_report_text("this_week"))

    def test_nothing_is_written_while_sheets_is_unreachable(self):
        self.store.clear()
        self.log((27, 20, 1000, 60))
        self.assertEqual(self.store, {})
