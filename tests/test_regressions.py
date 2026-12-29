"""Regression coverage for defects found and fixed during the refactor."""
import tests  # noqa: F401  -- must stay first: isolates Sheets and log files (see tests/__init__.py)

# isort: split
import logging
import os
import time
import unittest

import reporting.csv_logger as csv_logger
import services.sheets_db as sheets_db
from agent import llm_client
from core import config, state
from reporting.logger import tail_lines


class FakeWorksheet:
    """Records what actually lands in the sheet, without touching the network."""

    def __init__(self, values=None):
        self.values = values or [["Key", "Value"]]
        self.reads = 0

    def get_all_values(self):
        self.reads += 1
        return [list(row) for row in self.values]

    def clear(self):
        self.values = []

    def update(self, range_name=None, values=None):
        self.values = [list(row) for row in values]

    def as_dict(self):
        return {row[0]: row[1] for row in self.values[1:] if len(row) >= 2}


class TestSettingsPersistence(unittest.TestCase):
    """A threshold save used to clear the whole Settings tab, losing other keys."""

    def setUp(self):
        self.sheet = FakeWorksheet()
        self._original = sheets_db.get_or_create_worksheet
        sheets_db.get_or_create_worksheet = lambda *a, **k: self.sheet
        sheets_db._settings_cache, sheets_db._settings_cache_time = None, 0.0

    def tearDown(self):
        sheets_db.get_or_create_worksheet = self._original
        sheets_db._settings_cache, sheets_db._settings_cache_time = None, 0.0

    def test_user_instruction_survives_a_threshold_save(self):
        sheets_db.add_user_instruction("Charge only after 10am")
        sheets_db._write_settings({"BATTERY_START_PCT": "40", "BATTERY_STOP_PCT": "25"})
        stored = self.sheet.as_dict()
        self.assertEqual(stored.get("USER_INSTRUCTION"), "Charge only after 10am")
        self.assertEqual(stored.get("BATTERY_START_PCT"), "40")

    def test_clear_user_instruction_removes_only_that_key(self):
        sheets_db.add_user_instruction("Charge only after 10am")
        sheets_db._write_settings({"BATTERY_START_PCT": "40"})
        sheets_db.clear_user_instruction()
        stored = self.sheet.as_dict()
        self.assertNotIn("USER_INSTRUCTION", stored)
        self.assertEqual(stored.get("BATTERY_START_PCT"), "40")

    def test_settings_reads_are_cached(self):
        """The control loop reads settings every cycle; it must not refetch each time."""
        sheets_db._settings_cache, sheets_db._settings_cache_time = None, 0.0
        for _ in range(20):
            sheets_db.get_settings()
        self.assertEqual(self.sheet.reads, 1)

    def test_force_refresh_bypasses_the_cache(self):
        sheets_db.get_settings()
        sheets_db.get_settings(force_refresh=True)
        self.assertEqual(self.sheet.reads, 2)

    def test_stale_cache_is_served_when_sheets_fails(self):
        sheets_db.get_settings(force_refresh=True)
        sheets_db._settings_cache_time = 0.0  # Expire it.
        sheets_db.get_or_create_worksheet = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline"))
        self.assertIsInstance(sheets_db.get_settings(), dict)


class TestAmperageAccounting(unittest.TestCase):
    """Analytics used a hardcoded 4.8 kW and mispriced non-default amperages."""

    def _reading(self, **overrides):
        row = {
            "date": "2026-08-01", "timestamp": "2026-08-01T12:00:00",
            "solar_kw": "0", "home_kw": "8", "grid_kw": "8",
            "charger_state": "CHARGING", "action": "hold",
            "session_active_minutes": "60", **overrides,
        }
        return next(csv_logger._readings([row]))

    def test_32a_row_is_priced_at_its_own_power(self):
        self.assertAlmostEqual(self._reading(charger_amperage="32").ev_power_kw, 7.68, places=2)

    def test_20a_row_is_priced_at_its_own_power(self):
        self.assertAlmostEqual(self._reading(charger_amperage="20").ev_power_kw, 4.8, places=2)

    def test_legacy_rows_fall_back_to_the_configured_default(self):
        expected = state.charger_power_kw(config.DEFAULT_CHARGER_AMPERAGE)
        self.assertAlmostEqual(self._reading(charger_amperage="").ev_power_kw, expected, places=2)

    def test_out_of_range_amperage_is_rejected(self):
        expected = state.charger_power_kw(config.DEFAULT_CHARGER_AMPERAGE)
        self.assertAlmostEqual(self._reading(charger_amperage="999").ev_power_kw, expected, places=2)

    def test_idle_rows_draw_no_charger_power(self):
        reading = self._reading(charger_state="IDLE", action="hold")
        self.assertEqual(reading.ev_power_kw, 0.0)


class TestAnalyticsRobustness(unittest.TestCase):
    def setUp(self):
        self._original = csv_logger.get_all_log_rows

    def tearDown(self):
        csv_logger.get_all_log_rows = self._original

    def test_advice_handles_rows_outside_the_window(self):
        csv_logger.get_all_log_rows = lambda days=7, force_refresh=False: [{
            "date": "2020-01-01", "timestamp": "2020-01-01T12:00:00", "solar_kw": "3",
            "home_kw": "1", "grid_kw": "0", "charger_state": "IDLE", "action": "hold",
        }]
        advice = csv_logger.get_energy_saving_advice()
        self.assertNotIn("error", advice)
        self.assertIn("recommended_evening_battery_reserve_pct", advice)

    def test_malformed_rows_are_skipped_not_fatal(self):
        csv_logger.get_all_log_rows = lambda days=7, force_refresh=False: [
            {"date": "not-a-date", "solar_kw": "x"},
            {"timestamp": "", "grid_kw": None},
            {},
        ]
        for result in (csv_logger.get_daily_charging_cost("today"),
                       csv_logger.get_energy_saving_advice()):
            self.assertNotIn("error", result)

    def test_empty_history_reports_cleanly(self):
        csv_logger.get_all_log_rows = lambda days=7, force_refresh=False: []
        self.assertIn("error", csv_logger.get_daily_charging_cost("today"))
        self.assertIn("error", csv_logger.get_monthly_billing_data("last_month"))

    def test_future_month_is_rejected(self):
        csv_logger.get_all_log_rows = lambda days=365, force_refresh=False: [
            {"date": "2026-08-01", "timestamp": "2026-08-01T12:00:00"}]
        self.assertIn("error", csv_logger.get_monthly_billing_data("2099-01"))


class TestConversationHistory(unittest.TestCase):
    """Blind truncation could orphan a tool result and get rejected by the API."""

    HISTORY = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "call_1"}]},
        {"role": "tool", "tool_call_id": "call_1", "content": "result"},
        {"role": "assistant", "content": "done"},
        {"role": "user", "content": "second"},
    ]

    def _has_orphan_tool_message(self, messages):
        return any(
            m.get("role") == "tool" and not any(p.get("tool_calls") for p in messages[:i])
            for i, m in enumerate(messages)
        )

    def test_no_orphan_tool_results_at_any_limit(self):
        for limit in range(1, len(self.HISTORY) + 2):
            trimmed = llm_client.trim_history(self.HISTORY, limit)
            self.assertFalse(self._has_orphan_tool_message(trimmed), f"limit={limit}")

    def test_system_prompt_is_preserved(self):
        trimmed = llm_client.trim_history(self.HISTORY, 2)
        self.assertEqual(trimmed[0]["role"], "system")

    def test_short_history_is_returned_unchanged(self):
        self.assertEqual(llm_client.trim_history(self.HISTORY, 50), self.HISTORY)


class TestLogTailing(unittest.TestCase):
    """Error scanning used to read the entire multi-megabyte log every cycle."""

    def setUp(self):
        self.path = f"{config.TEXT_LOG_FILE}.tailtest"
        with open(self.path, "w") as f:
            for i in range(50_000):
                level = "ERROR" if i % 1000 == 0 else "INFO"
                f.write(f"2026-08-27 12:00:00,000 | {level:<8} | EV_CHARGER   | line {i}\n")

    def tearDown(self):
        import os
        os.remove(self.path)

    def test_returns_the_last_lines(self):
        lines = tail_lines(self.path, 100)
        self.assertEqual(len(lines), 100)
        self.assertIn("line 49999", lines[-1])

    def test_level_filter_applies(self):
        self.assertTrue(all("ERROR" in line for line in tail_lines(self.path, 5, level="ERROR")))

    def test_cost_is_bounded_not_proportional_to_file_size(self):
        start = time.perf_counter()
        tail_lines(self.path, 100)
        self.assertLess(time.perf_counter() - start, 0.05)

    def test_missing_file_returns_empty(self):
        self.assertEqual(tail_lines("/nonexistent/path.log", 10), [])


if __name__ == "__main__":
    unittest.main()


class TestTelegramAuthorization(unittest.TestCase):
    """The bot reaches shell execution via the dev agent, so authorisation is
    enforced once in middleware rather than repeated in each handler."""

    OWNER = 111
    ATTACKER = 999

    def setUp(self):
        import telebot

        from agent.telegram_bot import AuthMiddleware

        self.reached = []
        self.replies = []
        self.bot = telebot.TeleBot("1:fake", validate_token=False,
                                   use_class_middlewares=True, threaded=False)
        self.bot.reply_to = lambda message, text, **kw: self.replies.append(text)
        self.bot.send_chat_action = lambda *a, **k: None
        self.bot.setup_middleware(AuthMiddleware(self.bot))

        self._original_allowed = config.TELEGRAM_ALLOWED_USER_ID
        config.TELEGRAM_ALLOWED_USER_ID = self.OWNER

        # Registered exactly as a future contributor would, with no auth code:
        # if the middleware is the real choke point, these stay unreachable.
        @self.bot.message_handler(commands=["logs"])
        def _logs(message):
            self.reached.append("command")

        @self.bot.message_handler(func=lambda message: True)
        def _chat(message):
            self.reached.append("catchall")

    def tearDown(self):
        config.TELEGRAM_ALLOWED_USER_ID = self._original_allowed

    def _send(self, user_id, text):
        from types import SimpleNamespace
        self.reached.clear()
        self.bot.process_new_messages([SimpleNamespace(
            from_user=SimpleNamespace(id=user_id, is_bot=False, first_name="t", username="t"),
            chat=SimpleNamespace(id=user_id, type="private"), text=text, content_type="text",
            message_id=1, date=0, json={}, entities=None, caption=None, html_text=text,
        )])
        return list(self.reached)

    def test_owner_reaches_commands_and_chat(self):
        self.assertEqual(self._send(self.OWNER, "/logs"), ["command"])
        self.assertEqual(self._send(self.OWNER, "charge at 32A"), ["catchall"])

    def test_unauthorized_user_reaches_no_handler(self):
        self.assertEqual(self._send(self.ATTACKER, "/logs"), [])
        self.assertEqual(self._send(self.ATTACKER, "charge at 32A"), [])
        self.assertEqual(self._send(self.ATTACKER, "/update"), [])

    def test_unauthorized_user_is_told_why(self):
        self.replies.clear()
        self._send(self.ATTACKER, "/logs")
        self.assertTrue(any("Unauthorized" in r for r in self.replies))

    def test_bot_refuses_to_start_without_an_allowlist(self):
        """An unset allowlist must deny everyone, not allow everyone."""
        from agent import telegram_bot
        started = []
        original_token, original_allowed = config.TELEGRAM_BOT_TOKEN, config.TELEGRAM_ALLOWED_USER_ID
        original_thread = telegram_bot.threading.Thread
        config.TELEGRAM_BOT_TOKEN = "1:fake"
        telegram_bot.threading.Thread = lambda *a, **k: type(
            "T", (), {"start": lambda self: started.append(1)})()
        try:
            for bad_value in (None,):
                config.TELEGRAM_ALLOWED_USER_ID = bad_value
                telegram_bot.start_telegram_bot(lambda: None)
                self.assertEqual(started, [], f"bot started with allowlist={bad_value!r}")
        finally:
            telegram_bot.threading.Thread = original_thread
            config.TELEGRAM_BOT_TOKEN, config.TELEGRAM_ALLOWED_USER_ID = original_token, original_allowed

    def test_invalid_allowlist_values_parse_to_none(self):
        """A non-numeric ID must become None (deny) rather than an unmatchable string."""
        import importlib

        import core.config as config_module
        original = os.environ.get("TELEGRAM_ALLOWED_USER_ID")
        try:
            for raw, expected in (("", None), ("   ", None), ("not-a-number", None), ("12345", 12345)):
                os.environ["TELEGRAM_ALLOWED_USER_ID"] = raw
                importlib.reload(config_module)
                self.assertEqual(config_module.TELEGRAM_ALLOWED_USER_ID, expected, f"input {raw!r}")
        finally:
            if original is None:
                os.environ.pop("TELEGRAM_ALLOWED_USER_ID", None)
            else:
                os.environ["TELEGRAM_ALLOWED_USER_ID"] = original
            importlib.reload(config_module)


class TestSheetsLoggingFeedbackLoop(unittest.TestCase):
    """A warning raised while writing to Sheets must not be queued for Sheets.

    Without a guard, a missing service_account.json produced an unbounded loop:
    warn -> log handler -> syslog queue -> worker -> warn again.
    """

    def setUp(self):
        self._creds = sheets_db.CREDS_FILE
        self._warned = sheets_db._credentials_warned
        self._active = getattr(sheets_db._worker_local, "active", False)

    def tearDown(self):
        sheets_db.CREDS_FILE = self._creds
        sheets_db._credentials_warned = self._warned
        sheets_db._worker_local.active = self._active

    def test_worker_threads_do_not_queue_their_own_logs(self):
        sheets_db._worker_local.active = True
        self.assertTrue(sheets_db.in_worker())
        self.assertFalse(sheets_db.append_system_log("t", "WARNING", "m", "would loop"))

    def test_missing_credentials_warn_only_once(self):
        sheets_db.CREDS_FILE = "/definitely/not/here.json"
        sheets_db._credentials_warned = False
        sheets_db._client = None
        with self.assertLogs("EV_CHARGER", level="WARNING") as captured:
            sheets_db.get_client()
            for _ in range(50):
                sheets_db.get_client()
        warnings = [line for line in captured.output if "not found" in line]
        self.assertEqual(len(warnings), 1, f"expected 1 warning, got {len(warnings)}")

    def test_disabled_integration_does_not_queue_work(self):
        sheets_db.CREDS_FILE = "/definitely/not/here.json"
        self.assertTrue(sheets_db.is_disabled())
        self.assertFalse(sheets_db.append_log_row(["row"]))
        self.assertFalse(sheets_db.append_system_log("t", "INFO", "m", "msg"))

    def test_log_handler_bails_out_inside_a_worker(self):
        from reporting.logger import GoogleSheetsLogHandler
        sheets_db._worker_local.active = True
        record = logging.LogRecord("EV_CHARGER", logging.WARNING, __file__, 1,
                                   "credentials not found", (), None)
        queued = []
        original = sheets_db.append_system_log
        sheets_db.append_system_log = lambda **kw: queued.append(kw)
        try:
            GoogleSheetsLogHandler().emit(record)
        finally:
            sheets_db.append_system_log = original
        self.assertEqual(queued, [], "handler re-entered the Sheets pipeline")


class TestBatteryThresholdGuards(unittest.TestCase):
    """Guards against unreachable or inverted start/stop battery thresholds."""

    def test_daily_agent_corrects_inverted_thresholds(self):
        from agent.daily_agent import _apply_plan
        from core import config
        bad_plan = {
            "battery_start_pct": 40.0,
            "battery_stop_pct": 43.0,
            "charge_window_start_hour": 10,
            "charge_window_end_hour": 16,
        }
        _apply_plan(bad_plan)
        self.assertGreater(config.BATTERY_START_PCT, config.BATTERY_STOP_PCT)
        self.assertEqual(config.BATTERY_STOP_PCT, 43.0)
        self.assertEqual(config.BATTERY_START_PCT, 53.0)

    def test_telegram_bot_rejects_inverted_thresholds(self):
        from agent.telegram_bot import set_battery_thresholds
        response = set_battery_thresholds(40.0, 43.0)
        self.assertTrue(response.startswith("Error:"))

    def test_config_apply_enforces_start_greater_than_stop(self):
        from core import config
        config._apply({"BATTERY_START_PCT": 30.0, "BATTERY_STOP_PCT": 35.0})
        self.assertGreater(config.BATTERY_START_PCT, config.BATTERY_STOP_PCT)


class TestSettingsSyncAndPersistence(unittest.TestCase):
    """Guards Google Sheets as the single source of truth for runtime settings."""

    def test_sheets_settings_sync_to_local_config(self):
        from unittest.mock import patch

        import services.sheets_db as sheets_db
        from core import config

        fake_sheets_settings = {
            "BATTERY_START_PCT": "60.0",
            "BATTERY_STOP_PCT": "35.0",
            "MANUAL_MODE_OVERRIDE": "manual",
            "LLM_PROVIDER": "nvidia",
            "LLM_MODEL": "nvidia/nemotron-3-super-120b-a12b",
        }

        with patch.object(sheets_db, "get_settings", return_value=fake_sheets_settings):
            config.load_dynamic_config(remote=True, force_refresh=True)
            self.assertEqual(config.MANUAL_MODE_OVERRIDE, "manual")
            self.assertEqual(config.BATTERY_START_PCT, 60.0)
            self.assertEqual(config.BATTERY_STOP_PCT, 35.0)
            self.assertEqual(config.LLM_PROVIDER, "nvidia")
            self.assertEqual(config.LLM_MODEL, "nvidia/nemotron-3-super-120b-a12b")




class TestMeteredEnergyColumn(unittest.TestCase):
    """The metered kWh column is appended last so legacy rows stay parseable."""

    def test_log_to_csv_records_the_metered_energy(self):
        import csv
        import tempfile
        from datetime import datetime
        from unittest.mock import patch

        import reporting.csv_logger as csv_logger
        from core import config
        from tests.helpers import powerwall

        with tempfile.TemporaryDirectory() as tmp:
            csv_path = os.path.join(tmp, "log.csv")
            stats = powerwall()
            stats["cp_session_energy_kwh"] = 4.25
            with patch.object(config, "CSV_LOG_FILE", csv_path), \
                 patch("services.sheets_db.append_log_row", return_value=True):
                csv_logger.log_to_csv(stats, "hold", "test", datetime.now(config.TZ))
            with open(csv_path, newline="") as f:
                row = list(csv.DictReader(f))[0]
        self.assertEqual(row["cp_session_energy_kwh"], "4.25")

    def test_legacy_rows_without_the_column_read_as_zero(self):
        from reporting.csv_logger import _num
        legacy_row = {"date": "2026-01-01"}
        self.assertEqual(_num(legacy_row.get("cp_session_energy_kwh")), 0.0)


class TestNighttimeNoiseAndGapScaling(unittest.TestCase):
    """Guards nighttime noise clamp and proportional downtime scaling."""

    def test_nighttime_tare_noise_is_clamped_in_readings(self):
        from reporting.csv_logger import _readings
        # Row at 02:00 with 150W tare noise and -150W grid noise
        night_row = {
            "timestamp": "2026-08-15T02:00:00-07:00",
            "date": "2026-08-15",
            "time": "02:00",
            "solar_kw": "0.15",
            "grid_kw": "-0.15",
            "battery_kw": "0.0",
            "home_kw": "0.0",
        }
        readings = list(_readings([night_row]))
        self.assertEqual(len(readings), 1)
        r = readings[0]
        self.assertEqual(r.solar_kw, 0.0, "150W solar tare noise clamped to 0 at night")
        self.assertGreaterEqual(r.grid_kw, 0.0, "Negative grid noise clamped to prevent fake export")
        self.assertGreaterEqual(r.home_kw, 0.5, "Overnight baseline floor applied when battery idle")

    def test_netzero_get_powerwall_stats_clamps_night_noise(self):
        from datetime import datetime
        from unittest.mock import patch

        import services.netzero as netzero
        from core import config

        night_time = datetime(2026, 8, 15, 2, 0, tzinfo=config.TZ)
        mock_payload = {
            "percentage_charged": 20.0,
            "live_status": {
                "solar_power": 150,
                "load_power": 0,
                "grid_power": -150,
                "battery_power": 0,
                "percentage_charged": 20.0,
            }
        }
        with patch.object(netzero, "_fetch", return_value=mock_payload), \
             patch.object(config, "NETZERO_SITE_ID", "mock_site"), \
             patch.object(config, "NETZERO_API_TOKEN", "mock_token"):
            stats = netzero.get_powerwall_stats(now=night_time)
            self.assertEqual(stats["solar_kw"], 0.0)
            self.assertEqual(stats["grid_export_kw"], 0.0)
            self.assertEqual(stats["home_kw"], 0.5)
            self.assertEqual(stats["grid_kw"], 0.5)



class TestModelLabel(unittest.TestCase):
    """Chat replies name the model that produced them."""

    def setUp(self):
        from agent import telegram_bot
        self.bot = telegram_bot
        self._chat, self._resolve = llm_client.chat_with_tools, llm_client.resolve_llm_config
        llm_client.resolve_llm_config = lambda: {"provider": "nvidia", "model": "nvidia/model<x>",
                                                 "api_key": "k", "base_url": None}

    def tearDown(self):
        llm_client.chat_with_tools, llm_client.resolve_llm_config = self._chat, self._resolve

    def test_label_is_html_escaped(self):
        self.assertEqual(llm_client.model_label(), "🤖 <i>Model: nvidia/model&lt;x&gt;</i>")

    def test_chat_reply_carries_model_footer(self):
        def chat(history, user_text, tools, system_instruction):
            llm_client._last_used.cfg = llm_client.resolve_llm_config()
            return "Battery is 62%.", []
        llm_client.chat_with_tools = chat
        reply = self.bot.handle_message_with_llm("battery?")
        self.assertTrue(reply.startswith("Battery is 62%."))
        self.assertTrue(reply.endswith("Model: nvidia/model&lt;x&gt;</i>"))

    def test_empty_reply_stays_empty_for_status_fallback(self):
        llm_client.chat_with_tools = lambda history, user_text, tools, system_instruction: ("", [])
        self.assertEqual(self.bot.handle_message_with_llm("status"), "")


class TestLLMFallback(unittest.TestCase):
    """The backup model takes over only on transient failures, and never replays tool actions."""

    PRIMARY = {"provider": "nvidia", "model": "nvidia/primary", "api_key": "k", "base_url": None}

    def setUp(self):
        self._saved = (llm_client.resolve_llm_config, llm_client._complete, llm_client._generate_json_with,
                       config.LLM_FALLBACK_PROVIDER, config.LLM_FALLBACK_MODEL, config.GEMINI_API_KEY)
        llm_client.resolve_llm_config = lambda: dict(self.PRIMARY)
        config.LLM_FALLBACK_PROVIDER, config.LLM_FALLBACK_MODEL, config.GEMINI_API_KEY = "gemini", "", "g"

    def tearDown(self):
        (llm_client.resolve_llm_config, llm_client._complete, llm_client._generate_json_with,
         config.LLM_FALLBACK_PROVIDER, config.LLM_FALLBACK_MODEL, config.GEMINI_API_KEY) = self._saved

    @staticmethod
    def _response(content="", tool_calls=None):
        from types import SimpleNamespace
        message = SimpleNamespace(content=content, tool_calls=tool_calls)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])

    def test_fallback_config_skips_same_model_or_missing_key(self):
        self.assertEqual(llm_client.resolve_fallback_config(self.PRIMARY)["provider"], "gemini")
        config.GEMINI_API_KEY = ""
        self.assertIsNone(llm_client.resolve_fallback_config(self.PRIMARY))
        config.GEMINI_API_KEY = "g"
        config.LLM_FALLBACK_MODEL = "gemini-x"
        same = {"provider": "gemini", "model": "gemini-x"}
        self.assertIsNone(llm_client.resolve_fallback_config(same))
        config.LLM_FALLBACK_MODEL = ""
        # The default Gemini primary still gets a different Gemini model as its backup.
        default = {"provider": "gemini", "model": config.DEFAULT_LLM_MODEL}
        self.assertNotEqual(llm_client.resolve_fallback_config(default)["model"], config.DEFAULT_LLM_MODEL)
        # Any other primary falls back to the code default model.
        self.assertEqual(llm_client.resolve_fallback_config(self.PRIMARY)["model"], config.DEFAULT_LLM_MODEL)

    def test_json_falls_back_when_model_is_retired(self):
        def generate(cfg, messages):
            if not cfg.get("fallback"):
                raise RuntimeError('NotFoundError: {"code": 404, "message": "This model models/x is no '
                                   'longer available to new users.", "status": "NOT_FOUND"}')
            return {"ok": True}
        llm_client._generate_json_with = generate
        self.assertEqual(llm_client.generate_json("plan"), {"ok": True})

    def test_json_falls_back_on_transient_error_and_labels_it(self):
        def generate(cfg, messages):
            if not cfg.get("fallback"):
                raise RuntimeError("Request timed out")
            return {"ok": True}
        llm_client._generate_json_with = generate
        self.assertEqual(llm_client.generate_json("plan"), {"ok": True})
        self.assertIn("(fallback)", llm_client.model_label())

    def test_json_raises_the_last_error_when_every_model_fails(self):
        def generate(cfg, messages):
            raise ValueError(f"bad request from {cfg['model']}")
        llm_client._generate_json_with = generate
        with self.assertRaises(ValueError):
            llm_client.generate_json("plan")

    def test_chat_falls_back_when_no_tool_has_run(self):
        def complete(**kwargs):
            if "gemini" not in kwargs["model"]:
                raise RuntimeError("503 overloaded")
            return self._response("All good.")
        llm_client._complete = complete
        reply, _ = llm_client.chat_with_tools([], "status?", [])
        self.assertEqual(reply, "All good.")
        self.assertIn("(fallback)", llm_client.model_label())

    def test_chat_never_replays_a_turn_after_a_tool_ran(self):
        from types import SimpleNamespace
        actions = []

        def start_charger() -> str:
            """Starts charging."""
            actions.append("start")
            return "started"

        call = SimpleNamespace(id="1", function=SimpleNamespace(name="start_charger", arguments="{}"),
                               model_dump=lambda: {"id": "1"})
        responses = iter([self._response(tool_calls=[call])])

        def complete(**kwargs):
            if "gemini" in kwargs["model"]:
                return self._response("replayed")
            try:
                return next(responses)
            except StopIteration:
                raise RuntimeError("Request timed out")
        llm_client._complete = complete
        reply, _ = llm_client.chat_with_tools([], "start charging", [start_charger])
        self.assertTrue(reply.startswith("⚠️ Couldn't reach the AI model"))
        self.assertEqual(actions, ["start"])


class TestChargingAcrossMidnight(unittest.TestCase):
    """A session spanning 00:00 is split between the two local days, not double counted."""

    def setUp(self):
        from datetime import datetime, timedelta
        self._rows, self._datetime = csv_logger.get_all_log_rows, csv_logger.datetime
        start = datetime(2026, 10, 18, 23, 0, tzinfo=config.TZ)
        rows = []
        for i in range(9):  # charging 23:00 -> 01:00, stop row at 01:00
            t = start + timedelta(minutes=15 * i)
            rows.append({"timestamp": t.isoformat(), "date": t.strftime("%Y-%m-%d"), "time": t.strftime("%H:%M"),
                         "charger_state": "CHARGING" if i < 8 else "IDLE", "action": "hold" if i < 8 else "stop",
                         "session_active_minutes": str(15 * i), "charger_amperage": "20",
                         "solar_kw": "0", "home_kw": "5.3", "grid_kw": "5.3"})
        csv_logger.get_all_log_rows = lambda days=7, force_refresh=False: rows

        class FrozenNow(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2026, 10, 19, 2, 0, tzinfo=config.TZ)
        csv_logger.datetime = FrozenNow

    def tearDown(self):
        csv_logger.get_all_log_rows, csv_logger.datetime = self._rows, self._datetime

    def test_each_day_gets_its_own_hour(self):
        for period in ("yesterday", "today"):
            result = csv_logger.get_daily_charging_cost(period)
            self.assertEqual(result["total_charging_minutes"], 60.0, period)
            self.assertEqual(result["total_kwh_added"], 4.8, period)


class TestLogRowsCoverPeriod(unittest.TestCase):
    """Long periods fetch enough Sheets history, and a short cached fetch is not reused for them."""

    def setUp(self):
        self._fetch = sheets_db.get_recent_logs
        self.requested = []
        sheets_db.get_recent_logs = lambda days=7, headers=None: self.requested.append(days) or [{"date": "2026-10-01"}]
        csv_logger._log_rows_cache = None

    def tearDown(self):
        sheets_db.get_recent_logs = self._fetch
        csv_logger._log_rows_cache = None

    def test_month_query_refetches_beyond_cached_week(self):
        from datetime import date
        csv_logger.get_all_log_rows()                      # caches 7 days
        csv_logger._rows_since(date(2000, 1, 1))           # needs far more
        self.assertEqual(len(self.requested), 2)
        self.assertGreater(self.requested[1], 7)
        csv_logger.get_all_log_rows()                      # wider cache serves the short request
        self.assertEqual(len(self.requested), 2)


class TestModelNameDrivesProvider(unittest.TestCase):
    """Changing the model name alone is enough to switch providers."""

    def setUp(self):
        from agent import llm_client
        from core import config
        self.llm_client, self.config = llm_client, config
        self._saved = (config.LLM_PROVIDER, config.LLM_MODEL, config.GEMINI_API_KEY)

    def tearDown(self):
        self.config.LLM_PROVIDER, self.config.LLM_MODEL, self.config.GEMINI_API_KEY = self._saved

    def test_infer_provider(self):
        infer = self.llm_client.infer_provider
        self.assertEqual(infer("gemini-4-hydrogen"), "gemini")
        self.assertEqual(infer("nvidia/nemotron-3.5-super-vl-120b-a12b"), "nvidia")
        self.assertEqual(infer("claude-sonnet-5"), "anthropic")
        self.assertEqual(infer("gpt-4o"), "openai")
        self.assertEqual(infer("o3-mini"), "openai")
        self.assertIsNone(infer("my-custom-model"))

    def test_model_name_wins_over_stale_provider(self):
        self.config.LLM_PROVIDER, self.config.LLM_MODEL = "nvidia", "gemini-4-hydrogen"
        self.assertEqual(self.llm_client.resolve_llm_config()["provider"], "gemini")

    def test_empty_model_uses_code_default(self):
        self.config.LLM_PROVIDER, self.config.LLM_MODEL = "", ""
        cfg = self.llm_client.resolve_llm_config()
        self.assertEqual((cfg["provider"], cfg["model"]), ("gemini", self.config.DEFAULT_LLM_MODEL))

    def test_unknown_name_falls_back_to_explicit_provider(self):
        self.config.LLM_PROVIDER, self.config.LLM_MODEL = "openai", "my-custom-model"
        self.assertEqual(self.llm_client.resolve_llm_config()["provider"], "openai")

    def test_switch_by_bare_name_and_reset_to_default(self):
        from unittest.mock import patch

        from agent import telegram_bot
        self.config.GEMINI_API_KEY = "g"
        with patch.object(self.config, "update") as update, \
                patch.object(self.llm_client, "test_model"), patch.object(self.config, "LLM_SAVED_MODELS", ""):
            telegram_bot.switch_llm_model("gemini-2.5-pro")
            update.assert_called_with(LLM_PROVIDER="gemini", LLM_MODEL="gemini-2.5-pro",
                                      LLM_SAVED_MODELS="gemini-2.5-pro")
            telegram_bot.switch_llm_model("default")
            update.assert_called_with(LLM_PROVIDER="", LLM_MODEL="")

    def test_provider_prefix_names_the_host(self):
        split = self.llm_client.split_model
        self.assertEqual(split("nvidia:moonshotai/kimi-k3.1-pro"), ("nvidia", "moonshotai/kimi-k3.1-pro"))
        self.assertEqual(split("openrouter:qwen/qwen3-coder:free"), ("openrouter", "qwen/qwen3-coder:free"))
        self.assertEqual(split("qwen/qwen3-coder:free"), (None, "qwen/qwen3-coder:free"))
        self.assertEqual(split("gemini-4-hydrogen"), ("gemini", "gemini-4-hydrogen"))

    def test_prefixed_model_resolves_to_its_host(self):
        from unittest.mock import patch
        self.config.LLM_MODEL = "groq:openai/gpt-oss-120b"
        with patch.object(self.config, "GROQ_API_KEY", "q"):
            cfg = self.llm_client.resolve_llm_config()
        self.assertEqual((cfg["provider"], cfg["model"], cfg["api_key"]), ("groq", "openai/gpt-oss-120b", "q"))
        self.assertEqual(self.llm_client.format_model_name("groq", cfg["model"]), "groq/openai/gpt-oss-120b")
        self.assertEqual(self.llm_client.format_model_name("nvidia", "openai/gpt-oss-120b"),
                         "openai/openai/gpt-oss-120b")
        self.assertEqual(self.llm_client.format_model_name("gemini", "gemini/gemini-3.8-flash"),
                         "gemini/gemini-3.8-flash")

    def test_added_model_is_tested_saved_and_listed(self):
        from unittest.mock import patch

        from agent import telegram_bot
        with patch.object(self.config, "NVIDIA_API_KEY", "n"), patch.object(self.config, "update") as update, \
                patch.object(self.config, "LLM_SAVED_MODELS", "gemini-3.8-flash"), \
                patch.object(self.llm_client, "test_model") as test:
            reply = telegram_bot.switch_llm_model("nvidia", "moonshotai/kimi-k3.1-pro")
        test.assert_called_once()
        self.assertEqual(test.call_args[0][0]["model"], "moonshotai/kimi-k3.1-pro")
        update.assert_called_with(LLM_PROVIDER="nvidia", LLM_MODEL="nvidia:moonshotai/kimi-k3.1-pro",
                                  LLM_SAVED_MODELS="nvidia:moonshotai/kimi-k3.1-pro,gemini-3.8-flash")
        self.assertIn("✅", reply)

    def test_model_that_fails_the_test_call_is_not_saved(self):
        from unittest.mock import patch

        from agent import telegram_bot
        with patch.object(self.config, "NVIDIA_API_KEY", "n"), patch.object(self.config, "update") as update, \
                patch.object(self.llm_client, "test_model", side_effect=Exception("404 model not found")):
            reply = telegram_bot.switch_llm_model("nvidia:no-such/model")
        update.assert_not_called()
        self.assertIn("current model stays", reply)

    def test_stale_former_default_in_sheets_follows_code_default(self):
        from unittest.mock import patch

        import services.sheets_db as sheets_db
        stale = {"LLM_PROVIDER": "gemini", "LLM_MODEL": "gemini-2.5-flash"}
        with patch.object(sheets_db, "get_settings", return_value=stale):
            self.config.load_dynamic_config(remote=True, force_refresh=True)
        self.assertEqual(self.config.LLM_MODEL, "")
        self.assertEqual(self.llm_client.resolve_llm_config()["model"], self.config.DEFAULT_LLM_MODEL)

    def test_explicit_choice_in_sheets_still_wins(self):
        from unittest.mock import patch

        import services.sheets_db as sheets_db
        chosen = {"LLM_PROVIDER": "nvidia", "LLM_MODEL": "nvidia/nemotron-3.5-super-vl-120b-a12b"}
        with patch.object(sheets_db, "get_settings", return_value=chosen):
            self.config.load_dynamic_config(remote=True, force_refresh=True)
        self.assertEqual(self.llm_client.resolve_llm_config()["provider"], "nvidia")


class TestMeteredEnergySourceBreakdown(unittest.TestCase):
    """Overnight grid charging was reported as 60 kWh, mostly "Powerwall", across one session.

    Real case: a session from 23:05 that ended at 00:15, then a 35.38 kWh
    session from 00:30 that hit the car's limit and sat at 0 kW (still
    CHARGING) all morning. Energy must come from the ChargePoint meter, the two
    sessions must stay separate, and grid power must not be relabelled as
    Powerwall.
    """

    def setUp(self):
        from datetime import datetime, timedelta
        self._rows, self._datetime = csv_logger.get_all_log_rows, csv_logger.datetime
        rows = []

        def add(t, charging, minutes, meter, action="hold", ev_kw=0.0, solar=0.0, battery=0.0):
            home = 0.4 + ev_kw
            grid = max(0.0, home - solar - max(0.0, battery))
            rows.append({"timestamp": t.isoformat(), "date": t.strftime("%Y-%m-%d"), "time": t.strftime("%H:%M"),
                         "charger_state": "CHARGING" if charging else "IDLE", "action": action,
                         "session_active_minutes": str(minutes), "charger_amperage": "32",
                         "solar_kw": str(solar), "home_kw": str(home), "grid_kw": str(grid),
                         "battery_kw": str(battery), "cp_session_energy_kwh": str(meter)})

        t = datetime(2026, 11, 13, 23, 0, tzinfo=config.TZ)
        add(t, False, 0, 0)
        # Session A: 23:05 -> 00:15, 7.68 kW, 1.92 kWh per 15 minutes.
        for i, minutes in enumerate((10, 25, 40, 55)):
            t += timedelta(minutes=15)
            add(t, True, minutes, round(1.28 + 1.92 * i, 2), ev_kw=7.68)
        t += timedelta(minutes=15)
        add(t, True, 70, 8.96, action="stop", ev_kw=7.68)          # 00:15
        # Session B from 00:30, straight after A with no idle row between.
        t += timedelta(minutes=15)
        meter, minutes = 0.0, 0
        add(t, True, minutes, meter, action="start")
        while t < datetime(2026, 11, 14, 9, 15, tzinfo=config.TZ):
            t += timedelta(minutes=15)
            minutes += 15
            drawing = meter < 35.38
            meter = round(min(35.38, meter + 1.92), 2)
            daylight = t.hour >= 7
            add(t, True, minutes, meter, ev_kw=7.68 if drawing else 0.0,
                solar=2.12 if daylight else 0.0, battery=-1.72 if daylight else 0.0)
        csv_logger.get_all_log_rows = lambda days=7, force_refresh=False: rows

        class FrozenNow(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2026, 11, 14, 9, 20, tzinfo=config.TZ)
        csv_logger.datetime = FrozenNow

    def tearDown(self):
        csv_logger.get_all_log_rows, csv_logger.datetime = self._rows, self._datetime

    def test_today_counts_both_sessions_from_the_meter(self):
        result = csv_logger.get_daily_charging_cost("today")
        self.assertEqual(result["total_sessions_count"], 2)
        # A's two after-midnight intervals (3.84) + all of B (35.38).
        self.assertAlmostEqual(result["total_kwh_added"], 39.22, places=2)
        self.assertAlmostEqual(result["ev_grid_kwh_pulled"], 39.22, places=2)
        self.assertEqual(result["powerwall_battery_kwh_used"], 0.0)
        self.assertEqual(result["solar_kwh_used"], 0.0)
        # A: 15 minutes after midnight; B: 00:30 -> 09:15.
        self.assertEqual(result["total_charging_minutes"], 15 + 525)

    def test_yesterday_keeps_the_pre_midnight_part(self):
        result = csv_logger.get_daily_charging_cost("yesterday")
        self.assertEqual(result["total_sessions_count"], 1)
        self.assertAlmostEqual(result["total_kwh_added"], 5.12, places=2)

    def test_sessions_are_listed_separately(self):
        sessions = csv_logger.get_recent_sessions(limit=5)
        self.assertEqual([s["energy_kwh"] for s in sessions], [35.38, 8.96])

    def test_goal_progress_uses_metered_energy(self):
        from datetime import datetime
        since = datetime(2026, 11, 14, 0, 20, tzinfo=config.TZ)
        self.assertAlmostEqual(csv_logger.get_ev_kwh_since(since, "Prologue"), 35.38, places=2)


class TestEnergySourceSplit(unittest.TestCase):
    def _reading(self, **values):
        row = {"date": "2026-08-01", "timestamp": "2026-08-01T21:00:00", "charger_state": "CHARGING",
               "charger_amperage": "32", **{k: str(v) for k, v in values.items()}}
        return next(csv_logger._readings([row]))

    def test_car_takes_solar_then_powerwall_then_grid(self):
        # The Gateway's home/grid readings under-read, so they are ignored.
        r = self._reading(solar_kw=2.0, home_kw=2.7, grid_kw=0.7, battery_kw=4.0)
        solar, battery, grid = csv_logger._split_sources(r, 1.92, 0.25)
        self.assertAlmostEqual(solar, 0.5)
        self.assertAlmostEqual(battery, 1.0)
        self.assertAlmostEqual(grid, 0.42)

    def test_powerwall_charging_is_not_credited(self):
        r = self._reading(solar_kw=0, home_kw=7.6, grid_kw=7.6, battery_kw=-1.0)
        self.assertEqual(csv_logger._split_sources(r, 1.9, 0.25), (0.0, 0.0, 1.9))

    def test_unexplained_energy_is_grid_not_powerwall(self):
        r = self._reading(solar_kw=0, home_kw=0.4, grid_kw=0.4, battery_kw=0)
        self.assertEqual(csv_logger._split_sources(r, 1.92, 0.25), (0.0, 0.0, 1.92))


class TestPlannerTimeoutAndFailureReporting(unittest.TestCase):
    """Gemini 3+ gets an explicit thinking level, and a failed plan never reports success."""

    def test_gemini_4_gets_explicit_thinking_level(self):
        from agent import llm_client
        cfg = {"provider": "gemini", "model": "gemini-4-hydrogen", "api_key": "k", "base_url": None}
        _, planner = llm_client._completion_kwargs(cfg, effort=llm_client.PLANNER_REASONING_EFFORT)
        _, chat = llm_client._completion_kwargs(cfg)
        self.assertEqual(planner["reasoning_effort"], "medium")
        self.assertEqual(chat["reasoning_effort"], "low")
        old = {"provider": "gemini", "model": "gemini-2.5-pro", "api_key": "k", "base_url": None}
        self.assertNotIn("reasoning_effort", llm_client._completion_kwargs(old)[1])

    def test_planner_omits_temperature_for_gemini_4(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        from agent import llm_client
        seen = {}

        def complete(**kwargs):
            seen.update(kwargs)
            delta = SimpleNamespace(content='{"ok": true}')
            return [SimpleNamespace(choices=[SimpleNamespace(delta=delta)])]
        cfg = {"provider": "gemini", "model": "gemini-4-hydrogen", "api_key": "k", "base_url": None}
        with patch.object(llm_client, "_complete", complete):
            self.assertEqual(llm_client._generate_json_with(cfg, []), {"ok": True})
        self.assertNotIn("temperature", seen)
        self.assertEqual(seen["reasoning_effort"], "medium")

    def test_failed_plan_returns_false_and_tool_reports_error(self):
        from unittest.mock import patch

        from agent import daily_agent, telegram_bot
        with patch.object(daily_agent.llm_client, "resolve_llm_config", return_value={"provider": "gemini", "api_key": "k"}), \
             patch.object(daily_agent, "get_energy_saving_advice", return_value=""), \
             patch.object(daily_agent, "get_home_energy_summary", return_value={}), \
             patch.object(daily_agent, "get_settings", return_value={}), \
             patch.object(daily_agent, "build_prompt", return_value="p"), \
             patch.object(daily_agent.llm_client, "generate_json", side_effect=RuntimeError("Read timed out")), \
             patch.object(daily_agent, "notify") as notify:
            self.assertFalse(daily_agent.run_daily_agent())
            self.assertIn("took too long", notify.call_args[0][0])
        with patch.object(daily_agent, "run_daily_agent", return_value=False):
            self.assertTrue(telegram_bot.trigger_daily_agent().startswith("Error"))


class TestOverloadRetryAndFallbackChain(unittest.TestCase):
    """A failing or slow model hands over to the next one, ending on another provider, with a short message."""

    OVERLOAD = '503 {"message": "This model is currently experiencing high demand.", "status": "UNAVAILABLE"}'

    def setUp(self):
        from agent import llm_client
        from core import config
        self.llm, self.config = llm_client, config
        self._saved = (config.LLM_FALLBACK_PROVIDER, config.LLM_FALLBACK_MODEL, config.GEMINI_API_KEY,
                       config.NVIDIA_API_KEY, config.OPENAI_API_KEY, config.ANTHROPIC_API_KEY)
        config.LLM_FALLBACK_PROVIDER, config.LLM_FALLBACK_MODEL = "gemini", ""
        config.GEMINI_API_KEY, config.NVIDIA_API_KEY, config.OPENAI_API_KEY, config.ANTHROPIC_API_KEY = "g", "n", "", ""

    def tearDown(self):
        (self.config.LLM_FALLBACK_PROVIDER, self.config.LLM_FALLBACK_MODEL, self.config.GEMINI_API_KEY,
         self.config.NVIDIA_API_KEY, self.config.OPENAI_API_KEY, self.config.ANTHROPIC_API_KEY) = self._saved

    def test_mid_stream_failure_is_not_retried_on_the_same_model(self):
        from unittest.mock import patch
        calls = []

        def stream():
            raise RuntimeError(self.OVERLOAD)
            yield  # pragma: no cover

        def complete(**kwargs):
            calls.append(1)
            return stream()
        with patch.object(self.llm, "_complete", complete):
            with self.assertRaises(RuntimeError):
                self.llm._stream_text(model="m")
        self.assertEqual(len(calls), 1)

    def test_chain_adds_another_provider_after_gemini(self):
        primary = {"provider": "gemini", "model": self.config.DEFAULT_LLM_MODEL}
        chain = self.llm.resolve_fallback_configs(primary)
        self.assertEqual([c["provider"] for c in chain], ["gemini", "nvidia"])
        self.config.NVIDIA_API_KEY = ""
        self.assertEqual([c["provider"] for c in self.llm.resolve_fallback_configs(primary)], ["gemini"])

    def test_json_walks_the_chain_until_one_answers(self):
        from unittest.mock import patch
        tried = []

        def generate(cfg, messages):
            tried.append(cfg["provider"])
            if cfg["provider"] == "gemini":
                raise RuntimeError(self.OVERLOAD)
            return {"ok": True}
        primary = {"provider": "gemini", "model": self.config.DEFAULT_LLM_MODEL, "api_key": "g", "base_url": None}
        with patch.object(self.llm, "resolve_llm_config", return_value=primary), \
             patch.object(self.llm, "_generate_json_with", generate):
            self.assertEqual(self.llm.generate_json("plan"), {"ok": True})
        self.assertEqual(tried, ["gemini", "gemini", "nvidia"])
        self.assertIn("(fallback)", self.llm.model_label())

    def test_friendly_error_is_short(self):
        friendly = self.llm.friendly_error(RuntimeError(self.OVERLOAD * 5))
        self.assertIn("overloaded", friendly)
        self.assertNotIn("UNAVAILABLE", friendly)
        self.assertIn("too long", self.llm.friendly_error(RuntimeError("Read timed out after 120s")))
