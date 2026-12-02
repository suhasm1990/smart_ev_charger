import tests  # noqa: F401  -- must stay first: isolates Sheets and log files (see tests/__init__.py)

# isort: split
import unittest
import unittest.mock

import services.chargepoint as cp
from core import config


class TestChargePointHelpers(unittest.TestCase):
    def test_cloudflare_html_errors_are_summarised(self):
        self.assertEqual(
            cp._clean_error(Exception("<html><div>502 Bad Gateway</div></html>")),
            "ChargePoint API Bad Gateway (Cloudflare 502)",
        )
        self.assertEqual(
            cp._clean_error(Exception("<!DOCTYPE html><div>503 unavailable</div>")),
            "ChargePoint API Service Unavailable (Cloudflare 503)",
        )

    def test_plain_errors_are_passed_through_truncated(self):
        self.assertEqual(cp._clean_error(Exception("Failed to start charging: 422")),
                         "Failed to start charging: 422")
        self.assertLessEqual(len(cp._clean_error(Exception("x" * 500))), 150)

    def test_missing_credentials_raise_a_clear_error(self):
        original = config.CHARGEPOINT_USERNAME, config.CHARGEPOINT_COULOMB_TOKEN
        config.CHARGEPOINT_USERNAME = config.CHARGEPOINT_COULOMB_TOKEN = ""
        try:
            cp._client = None
            with self.assertRaises(RuntimeError):
                # Through _run, the only supported entry point for sync callers
                # (coroutines assert they run on the dedicated loop).
                cp._run(cp._get_client(), timeout=5.0)
        finally:
            config.CHARGEPOINT_USERNAME, config.CHARGEPOINT_COULOMB_TOKEN = original

    def test_start_charger_defaults_to_configured_amperage(self):
        """Auto mode must charge at DEFAULT_CHARGER_AMPERAGE, not a hardcoded 20A."""
        sent = []
        original = cp._run
        cp._run = lambda coro, timeout=60.0: (coro.close(), sent.append("called"))
        try:
            import inspect
            self.assertIsNone(inspect.signature(cp.start_charger).parameters["amperage_limit"].default)
            cp.start_charger()
            self.assertEqual(sent, ["called"])
        finally:
            cp._run = original

    def _run_start(self, status: dict, amperage: int) -> list:
        import asyncio
        calls = []

        class FakeClient:
            async def set_amperage_limit(self, charger_id, amperage_limit):
                calls.append(("amps", amperage_limit))

            async def start_charging_session(self, device_id):
                calls.append(("start",))
                return type("Session", (), {"session_id": 1})()

        async def fake_status():
            return status

        async def fake_client():
            return FakeClient()

        originals = cp._get_charger_status, cp._get_client
        cp._get_charger_status, cp._get_client = fake_status, fake_client
        try:
            asyncio.run(cp._start_charger(amperage))
        finally:
            cp._get_charger_status, cp._get_client = originals
        return calls

    def test_amperage_is_reapplied_after_session_start(self):
        """ChargePoint resets the limit on session start, so it must be set again afterwards."""
        calls = self._run_start({"is_plugged_in": True, "charging_status": "AVAILABLE"}, 32)
        self.assertEqual(calls, [("amps", 32), ("start",), ("amps", 32)])

    def test_amperage_is_applied_when_already_charging(self):
        calls = self._run_start({"is_plugged_in": True, "charging_status": "CHARGING",
                                 "amperage_limit": 20}, 32)
        self.assertEqual(calls, [("amps", 32)])

    def test_failed_status_read_blocks_the_start(self):
        """An unknown plug state must not lead to a blind start request."""
        import asyncio
        started = []

        async def broken_status():
            raise RuntimeError("FORBIDDEN")

        async def fake_client():
            started.append("client")

        originals = cp._get_charger_status, cp._get_client
        cp._get_charger_status, cp._get_client = broken_status, fake_client
        try:
            with self.assertRaises(RuntimeError):
                asyncio.run(cp._start_charger(32))
        finally:
            cp._get_charger_status, cp._get_client = originals
        self.assertEqual(started, [])

    def test_library_user_agent_is_replaced(self):
        """Cloudflare 403s the python_chargepoint User-Agent on the discovery call."""
        import python_chargepoint.client as cp_client

        async def create(**kwargs):
            return cp_client.USER_AGENT

        original = cp._client
        cp._client = None
        try:
            with unittest.mock.patch.object(cp_client.ChargePoint, "create", create), \
                 unittest.mock.patch.multiple(config, CHARGEPOINT_USERNAME="u", CHARGEPOINT_COULOMB_TOKEN="t"):
                agent = cp._run(cp._get_client(), timeout=5.0)
        finally:
            cp._client = original
        self.assertNotIn("python_chargepoint", agent)


class TestChargePointLive(unittest.TestCase):
    """Opt-in live check; skipped unless real credentials are configured."""

    @unittest.skipUnless(config.CHARGEPOINT_USERNAME and config.CHARGEPOINT_COULOMB_TOKEN,
                         "ChargePoint credentials not configured")
    def test_live_status_fetch(self):
        status = cp.get_charger_status()
        self.assertIn("charging_status", status)
        self.assertIn("is_plugged_in", status)


if __name__ == "__main__":
    unittest.main()
