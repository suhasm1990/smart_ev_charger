import tests  # noqa: F401  -- must stay first: isolates Sheets and log files (see tests/__init__.py)

# isort: split
import asyncio
import unittest

import main
import services.chargepoint as cp
from core import config, state
from tests.helpers import MockedCycle, charger, powerwall


def full_charger() -> dict:
    return {**charger(), "charging_status": "FULLY_CHARGED", "energy_kwh": 59.97, "miles_added": 212.0}


class TestFullChargeStatus(unittest.TestCase):
    def test_full_session_is_not_reported_as_charging(self):
        """A full car keeps its session open, but it is no longer charging."""
        class FakeClient:
            async def get_home_charger_status(self, device_id):
                return type("Home", (), {"charging_status": "CHARGING", "is_plugged_in": True,
                                         "is_connected": True, "amperage_limit": 32})()

            async def get_user_charging_status(self):
                return type("User", (), {"session_id": 0, "state": "fully_charged"})()

        async def fake_client():
            return FakeClient()

        original = cp._get_client
        cp._get_client = fake_client
        try:
            status = asyncio.run(cp._get_charger_status())
        finally:
            cp._get_client = original
        self.assertEqual(status["charging_status"], "FULLY_CHARGED")


class TestFullChargeCycle(unittest.TestCase):
    def setUp(self):
        self.mock = MockedCycle()
        self.mock.reset_state()
        self.addCleanup(self.mock.restore)
        self.mock.install(powerwall(battery_pct=60.0), full_charger())
        self.sent = []
        self.mock._patch(main, "notify", self.sent.append)
        self.mock._patch(main, "set_charger_amperage_limit", lambda a: self.mock.calls.append(("amperage", a)))

    def test_full_car_ends_a_manual_charge_with_a_summary(self):
        self.mock.enter_manual()
        main.run_cycle()
        self.assertEqual(state.charger_state, state.State.IDLE)
        self.assertEqual(config.MANUAL_MODE_OVERRIDE, "auto")
        self.assertNotIn(("stop", None), self.mock.calls)
        self.assertIn(("amperage", config.DEFAULT_CHARGER_AMPERAGE), self.mock.calls)
        self.assertIn("fully charged", self.sent[0])
        self.assertIn("60.0 kWh", self.sent[0])

    def test_auto_mode_does_not_restart_a_full_car(self):
        main.run_cycle()
        self.assertNotIn(("start", config.DEFAULT_CHARGER_AMPERAGE), self.mock.calls)
        self.assertEqual(self.sent, [])


if __name__ == "__main__":
    unittest.main()
