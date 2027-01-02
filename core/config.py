import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv()


def _env(key: str, default: str = "") -> str:
    return os.getenv(key, default)


def _env_float(key: str, default: str) -> float:
    try:
        return float(os.getenv(key, default))
    except ValueError:
        return float(default)


def _env_int(key: str, default: str) -> int:
    try:
        return int(os.getenv(key, default))
    except ValueError:
        return int(default)


# ── NetZero Energy API ──────────────────────────────────────────────────────
NETZERO_SITE_ID   = _env("NETZERO_SITE_ID")
NETZERO_API_TOKEN = _env("NETZERO_API_TOKEN")
NETZERO_BASE_URL  = _env("NETZERO_BASE_URL", "https://api.netzero.energy/api/v1")

# ── Tesla Fleet API (Powerwall) ─────────────────────────────────────────────
# Preferred Powerwall source when TESLA_CLIENT_ID and TESLA_REFRESH_TOKEN are
# set; NetZero stays as the fallback. TESLA_REFRESH_TOKEN is only the first
# token: Tesla rotates it on every refresh, and the newest one is kept in
# TESLA_TOKEN_FILE (under logs/, which survives restarts).
TESLA_CLIENT_ID      = _env("TESLA_CLIENT_ID")  # TESLA_CLIENT_SECRET is only needed by tools/tesla_fleet_check.py
TESLA_REFRESH_TOKEN  = _env("TESLA_REFRESH_TOKEN")
TESLA_ENERGY_SITE_ID = _env("TESLA_ENERGY_SITE_ID")
TESLA_REDIRECT_URI   = _env("TESLA_REDIRECT_URI", "https://suhasm1990.github.io/callback")
TESLA_API_BASE       = _env("TESLA_API_BASE", "https://fleet-api.prd.na.vn.cloud.tesla.com")
TESLA_TOKEN_FILE     = _env("TESLA_TOKEN_FILE", "logs/tesla_fleet.json")
# v2: export taken from total_grid_energy_exported; a new name makes the NAS re-fetch once.
ENERGY_HISTORY_FILE  = _env("ENERGY_HISTORY_FILE", "logs/energy_history_v2.csv")
ENERGY_HISTORY_BACKFILL_MONTHS = _env_int("ENERGY_HISTORY_BACKFILL_MONTHS", "1")  # months before the current one
# Tesla bills 500 data calls per $1 and credits $10 a month. 4,500 calls ($9)
# keeps a margin; past it, live data falls back to NetZero until the 1st.
TESLA_MONTHLY_CALL_BUDGET = _env_int("TESLA_MONTHLY_CALL_BUDGET", "4500")

# ── ChargePoint ─────────────────────────────────────────────────────────────
CHARGEPOINT_USERNAME      = _env("CHARGEPOINT_USERNAME")
CHARGEPOINT_COULOMB_TOKEN = _env("CHARGEPOINT_COULOMB_TOKEN")
CHARGEPOINT_DEVICE_ID     = _env_int("CHARGEPOINT_DEVICE_ID", "0")

# ── Notifications ───────────────────────────────────────────────────────────
PUSHOVER_USER_KEY  = _env("PUSHOVER_USER_KEY")
PUSHOVER_API_TOKEN = _env("PUSHOVER_API_TOKEN")
GRID_EXPORT_ALERT_THRESHOLD_KW = _env_float("GRID_EXPORT_ALERT_THRESHOLD_KW", "1.0")

TELEGRAM_BOT_TOKEN = _env("TELEGRAM_BOT_TOKEN")

# ── Web dashboard ───────────────────────────────────────────────────────────
DASHBOARD_HOST  = _env("DASHBOARD_HOST", "0.0.0.0")
DASHBOARD_PORT  = _env_int("DASHBOARD_PORT", "8080")  # 0 disables the dashboard
DASHBOARD_TOKEN = _env("DASHBOARD_TOKEN")             # optional: require ?token=...


def _telegram_user_id() -> int | None:
    """Parses the allowlisted Telegram user ID, or None if unset or invalid.

    Normalising to int-or-None matters because the bot reaches shell execution
    through the dev agent: a value left as a string would never equal the
    incoming integer user ID, silently locking the owner out, while an unset
    value must deny everyone rather than everyone.
    """
    raw = _env("TELEGRAM_ALLOWED_USER_ID").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


TELEGRAM_ALLOWED_USER_ID: int | None = _telegram_user_id()

# ── Google Sheets ───────────────────────────────────────────────────────────
GOOGLE_SHEET_URL = _env(
    "GOOGLE_SHEET_URL",
    "https://docs.google.com/spreadsheets/d/1-GKCjMHUIPdh_2vvN9CadfisgOwwYAe0GHkQk3e1HUA",
)

# ── Schedule ────────────────────────────────────────────────────────────────
TZ = ZoneInfo(_env("TZ", "America/Los_Angeles"))
DAILY_RESET_TIME = _env("DAILY_RESET_TIME", "00:00")
DAILY_AGENT_TIME = _env("DAILY_AGENT_TIME", "07:00")
CHECK_INTERVAL_MINUTES = _env_int("CHECK_INTERVAL_MINUTES", "15")

# ── Utility rate plan (MID, PGE, or a custom provider) ──────────────────────
UTILITY_PROVIDER = _env("UTILITY_PROVIDER", "MID").upper().strip()
_IS_MID = UTILITY_PROVIDER == "MID"
UTILITY_FIXED_MONTHLY_FEE        = _env_float("UTILITY_FIXED_MONTHLY_FEE", "32.00" if _IS_MID else "0.00")
UTILITY_EEA_RATE                 = _env_float("UTILITY_EEA_RATE", "0.0120" if _IS_MID else "0.0000")
UTILITY_CIA_RATE                 = _env_float("UTILITY_CIA_RATE", "0.0028" if _IS_MID else "0.0000")
UTILITY_STATE_SURCHARGE_RATE     = _env_float("UTILITY_STATE_SURCHARGE_RATE", "0.0003" if _IS_MID else "0.0000")
UTILITY_VOLUMETRIC_ADDER         = _env_float("UTILITY_VOLUMETRIC_ADDER", "0.0151" if _IS_MID else "0.0000")
UTILITY_LOCAL_SURCHARGE_PCT      = _env_float("UTILITY_LOCAL_SURCHARGE_PCT", "0.065" if _IS_MID else "0.000")
UTILITY_TAX_MULTIPLIER           = _env_float("UTILITY_TAX_MULTIPLIER", "1.065" if _IS_MID else "1.000")
UTILITY_SOLAR_EXPORT_CREDIT_RATE = _env_float("UTILITY_SOLAR_EXPORT_CREDIT_RATE", "0.076" if _IS_MID else "0.080")

# ── Baseline & Night Clamps ─────────────────────────────────────────────────
SOLAR_NIGHT_CUTOFF_HOUR_START    = _env_int("SOLAR_NIGHT_CUTOFF_HOUR_START", "21")  # 9:00 PM
SOLAR_NIGHT_CUTOFF_HOUR_END      = _env_int("SOLAR_NIGHT_CUTOFF_HOUR_END", "6")     # 6:00 AM
OVERNIGHT_BASELINE_KW            = _env_float("OVERNIGHT_BASELINE_KW", "0.5")       # 500W idle baseline when battery rests

# ── Charger & vehicle ───────────────────────────────────────────────────────
MIN_CHARGE_MINUTES       = _env_int("MIN_CHARGE_MINUTES", "15")
DEFAULT_CHARGER_AMPERAGE = _env_int("DEFAULT_CHARGER_AMPERAGE", "20")
MIN_CHARGER_AMPERAGE     = _env_int("MIN_CHARGER_AMPERAGE", "8")
MAX_CHARGER_AMPERAGE     = _env_int("MAX_CHARGER_AMPERAGE", "32")
CHARGER_VOLTAGE          = _env_float("CHARGER_VOLTAGE", "240.0")
PROLOGUE_MILES_PER_KWH   = _env_float("PROLOGUE_MILES_PER_KWH", "2.8")
MODEL_Y_MILES_PER_KWH    = _env_float("MODEL_Y_MILES_PER_KWH", "3.65")
MODEL_Y_RANGE_MILES      = _env_float("MODEL_Y_RANGE_MILES", "326")  # at 100%; the car showed 261 mi at 80%
PROLOGUE_RANGE_MILES     = _env_float("PROLOGUE_RANGE_MILES", "290")  # at 100%; EPA rates the trims 273-308
POWERWALL_USABLE_KWH     = _env_float("POWERWALL_USABLE_KWH", "13.5")
# Gas car the weekly report compares charging cost against.
GAS_CAR_MPG              = _env_float("GAS_CAR_MPG", "30")
GAS_PRICE_PER_GALLON     = _env_float("GAS_PRICE_PER_GALLON", "4.75")

# ── LLM (model-agnostic via litellm) ────────────────────────────────────────
# The one place to change the default AI model. The provider (gemini, nvidia,
# openai, anthropic) is worked out from the model name, so this is all you edit.
# Overridden, in order, by the LLM_MODEL env var and then the runtime setting in
# Google Sheets (changed from Telegram with /model; "/model default" resets to this).
# An empty LLM_MODEL means "follow this default", so changing it here takes effect
# on restart even though every setting is saved to Sheets.
DEFAULT_LLM_MODEL = "gemini-4-hydrogen"

# Old code defaults that were saved to Sheets as if the user had picked them. A
# stored value in this set counts as "follow the default" (all are retired anyway).
_FORMER_DEFAULT_LLM_MODELS = {"gemini-2.5-flash", "gemini/gemini-2.5-flash", "models/gemini-2.5-flash"}


def _llm_model(value) -> str:
    """Runtime LLM_MODEL: '' (follow DEFAULT_LLM_MODEL) or an explicit model name."""
    model = str(value or "").strip()
    return "" if model.lower() in _FORMER_DEFAULT_LLM_MODELS | {"none", "default"} else model


# Only needed for a model name that doesn't reveal its provider; normally leave empty.
LLM_PROVIDER        = _env("LLM_PROVIDER").lower().strip()
LLM_MODEL           = _llm_model(_env("LLM_MODEL") or _env("GEMINI_MODEL"))  # '' -> DEFAULT_LLM_MODEL
LLM_API_KEY         = _env("LLM_API_KEY")
LLM_BASE_URL        = _env("LLM_BASE_URL")
LLM_THINKING_BUDGET = _env_int("LLM_THINKING_BUDGET", "8192")
# Backup used when the primary provider keeps failing (timeouts, 5xx, rate limits).
# Set LLM_FALLBACK_PROVIDER to an empty string to disable it.
LLM_FALLBACK_PROVIDER = _env("LLM_FALLBACK_PROVIDER", "gemini").lower().strip()
LLM_FALLBACK_MODEL    = _env("LLM_FALLBACK_MODEL")  # empty -> that provider's fallback default

NVIDIA_API_KEY    = _env("NVIDIA_API_KEY")
OPENAI_API_KEY    = _env("OPENAI_API_KEY")
ANTHROPIC_API_KEY = _env("ANTHROPIC_API_KEY")
GEMINI_API_KEY    = _env("GEMINI_API_KEY")
OPENROUTER_API_KEY = _env("OPENROUTER_API_KEY")
GROQ_API_KEY      = _env("GROQ_API_KEY")

# ── Paths ───────────────────────────────────────────────────────────────────
DYNAMIC_CONFIG_FILE = _env("DYNAMIC_CONFIG_FILE", "logs/config_dynamic.json")
CSV_LOG_FILE        = _env("CSV_LOG_FILE", "logs/charger_log.csv")
TEXT_LOG_FILE       = _env("TEXT_LOG_FILE", "logs/charger.log")
HEARTBEAT_FILE      = _env("HEARTBEAT_FILE", "logs/heartbeat")
ALERTS_FILE         = _env("ALERTS_FILE", "logs/alerts.json")
GOOGLE_CREDENTIALS_FILE = _env("GOOGLE_CREDENTIALS_FILE", "service_account.json")
# NOTE: reporting/logger.py reads TEXT_LOG_FILE and its LOG_* settings straight
# from the environment — it must stay importable without core, since core's own
# modules import it.

# ── Runtime-tunable settings ────────────────────────────────────────────────
# Every key here can be changed at runtime by the Telegram bot or the morning
# planner. Precedence, lowest to highest: environment -> local JSON -> Sheets.


def _interval_minutes(value) -> int:
    """Clamps the runtime-tunable cycle interval to a sane 1-60 minute range."""
    return max(1, min(60, int(value)))


def _optional(cast):
    """A cast that also accepts None / "" / "none" / "null" as "not set"."""
    def convert(value):
        if value is None or str(value).strip().lower() in ("", "none", "null"):
            return None
        return cast(value)
    return convert


DYNAMIC_CONFIG_SCHEMA: dict[str, tuple[type, str]] = {
    "CHECK_INTERVAL_MINUTES":        (_interval_minutes, "15"),
    "BATTERY_START_PCT":             (float, "40"),
    "BATTERY_STOP_PCT":              (float, "25"),
    "BATTERY_LOW_RESERVE_PCT":       (float, "15"),
    "NIGHT_BLACKOUT_START_HOUR":     (int,   "16"),
    "NIGHT_BLACKOUT_END_HOUR":       (int,   "9"),
    "ALLOWED_CHARGE_START_HOUR":     (int,   "0"),
    "ALLOWED_CHARGE_END_HOUR":       (int,   "24"),
    "MANUAL_MODE_OVERRIDE":          (str,   "default"),  # 'manual', 'auto', or 'default'
    "MANUAL_GUARD_STOP_BATTERY_PCT": (_optional(float), "None"),
    "MANUAL_GUARD_STOP_TIME":        (_optional(str),   "None"),  # ISO datetime
    # New name: the old EV_MILES_PER_KWH row in the Settings sheet (3.53, before charging losses) is ignored.
    "PROLOGUE_MILES_PER_KWH":        (float, "2.8"),   # EPA 34-37 kWh/100 mi, charging losses included
    "MODEL_Y_MILES_PER_KWH":         (float, "3.65"),  # 2027 Premium AWD: EPA 123 MPGe, charging losses included
    # The Tesla Gateway's grid clamp under-reads (Nov 2026: it saw ~35% of what
    # the MID meter billed) and misses a steady ~0.15 kW house load. Set 100
    # and 0 in the Settings sheet once the installer fixes it.
    "GATEWAY_GRID_READ_PCT":         (float, "35"),
    "HOUSE_ALWAYS_ON_KW":            (float, "0.15"),
    # Evening Telegram reminder when the Model Y is unplugged and below this %; 0 turns it off.
    "PLUG_REMINDER_PCT":             (float, "40"),
    "PLUG_REMINDER_HOUR":            (int,   "20"),  # also when the car is checked for tires and updates
    "LLM_PROVIDER":                  (str,   ""),  # empty -> inferred from LLM_MODEL
    "LLM_MODEL":                     (_llm_model, ""),  # empty -> DEFAULT_LLM_MODEL
    "LLM_SAVED_MODELS":              (str,   ""),  # comma list of models added from Telegram, newest first
}

# Statically declared so linters and readers can see every dynamic key; the
# authoritative values are (re)applied through _apply()/update() under the lock.
BATTERY_START_PCT             = _env_float("BATTERY_START_PCT", "40")
BATTERY_STOP_PCT              = _env_float("BATTERY_STOP_PCT", "25")
BATTERY_LOW_RESERVE_PCT       = _env_float("BATTERY_LOW_RESERVE_PCT", "15")
NIGHT_BLACKOUT_START_HOUR     = _env_int("NIGHT_BLACKOUT_START_HOUR", "16")
NIGHT_BLACKOUT_END_HOUR       = _env_int("NIGHT_BLACKOUT_END_HOUR", "9")
ALLOWED_CHARGE_START_HOUR     = _env_int("ALLOWED_CHARGE_START_HOUR", "0")
ALLOWED_CHARGE_END_HOUR       = _env_int("ALLOWED_CHARGE_END_HOUR", "24")
MANUAL_MODE_OVERRIDE          = _env("MANUAL_MODE_OVERRIDE", "default")  # 'manual', 'auto', or 'default'
MANUAL_GUARD_STOP_BATTERY_PCT = None
MANUAL_GUARD_STOP_TIME        = None
GATEWAY_GRID_READ_PCT         = _env_float("GATEWAY_GRID_READ_PCT", "35")
HOUSE_ALWAYS_ON_KW            = _env_float("HOUSE_ALWAYS_ON_KW", "0.15")
PLUG_REMINDER_PCT             = _env_float("PLUG_REMINDER_PCT", "40")
PLUG_REMINDER_HOUR            = _env_int("PLUG_REMINDER_HOUR", "20")
LLM_SAVED_MODELS              = _env("LLM_SAVED_MODELS")

# Guards every read-modify-write of the dynamic keys above. Static env-derived
# keys are written once at import and need no locking.
_dynamic_lock = threading.RLock()


@dataclass(frozen=True)
class ConfigSnapshot:
    CHECK_INTERVAL_MINUTES: int
    BATTERY_START_PCT: float
    BATTERY_STOP_PCT: float
    BATTERY_LOW_RESERVE_PCT: float
    NIGHT_BLACKOUT_START_HOUR: int
    NIGHT_BLACKOUT_END_HOUR: int
    ALLOWED_CHARGE_START_HOUR: int
    ALLOWED_CHARGE_END_HOUR: int
    MANUAL_MODE_OVERRIDE: str
    MANUAL_GUARD_STOP_BATTERY_PCT: float | None
    MANUAL_GUARD_STOP_TIME: str | None
    PROLOGUE_MILES_PER_KWH: float
    MODEL_Y_MILES_PER_KWH: float
    GATEWAY_GRID_READ_PCT: float
    HOUSE_ALWAYS_ON_KW: float
    PLUG_REMINDER_PCT: float
    PLUG_REMINDER_HOUR: int
    LLM_PROVIDER: str
    LLM_MODEL: str
    LLM_SAVED_MODELS: str


def snapshot() -> ConfigSnapshot:
    """One consistent view of every dynamic key, for multi-field decisions."""
    return ConfigSnapshot(**_dynamic_values())


def update(**changes):
    """Validated, locked setter for runtime-tunable keys.

    Casts values via the schema, applies the start>stop hysteresis guard, and
    persists to Sheets + local JSON. Unknown keys raise KeyError so callers
    cannot silently create config that nothing reads.
    """
    unknown = set(changes) - set(DYNAMIC_CONFIG_SCHEMA)
    if unknown:
        raise KeyError(f"Not runtime-tunable: {', '.join(sorted(unknown))}")
    with _dynamic_lock:
        _apply(changes)
    save_dynamic_config()


# Sheets is the declared primary source of truth, so sync failures must be
# visible — but load runs every cycle, so warn at most once per 10 minutes.
# None (not 0.0) means "never warned": time.monotonic() counts from boot, so
# on a freshly booted host `monotonic() - 0.0` can be under the interval and
# a 0.0 sentinel would silently swallow the first warning.
_last_sync_warning = None
_SYNC_WARNING_INTERVAL_S = 600.0


def _warn_sync_failure(operation: str, error: Exception):
    global _last_sync_warning
    now = time.monotonic()
    if _last_sync_warning is not None and now - _last_sync_warning < _SYNC_WARNING_INTERVAL_S:
        return
    _last_sync_warning = now
    logging.getLogger("EV_CHARGER").warning(f"Config {operation} with Google Sheets failed: {error}")


def _apply(source: dict):
    with _dynamic_lock:
        g = globals()
        for key, (cast, _) in DYNAMIC_CONFIG_SCHEMA.items():
            if key not in source:
                continue
            try:
                g[key] = cast(source[key])
            except (ValueError, TypeError):
                pass
        # Guard: start percentage must always be strictly greater than stop percentage
        if g["BATTERY_START_PCT"] <= g["BATTERY_STOP_PCT"]:
            g["BATTERY_START_PCT"] = g["BATTERY_STOP_PCT"] + 10.0


def _dynamic_values() -> dict:
    with _dynamic_lock:
        return {key: globals()[key] for key in DYNAMIC_CONFIG_SCHEMA}


def _write_local(data: dict):
    """Mirrors the runtime settings to the local JSON file (best effort)."""
    try:
        os.makedirs(os.path.dirname(DYNAMIC_CONFIG_FILE) or ".", exist_ok=True)
        with open(DYNAMIC_CONFIG_FILE, "w") as f:
            json.dump(data, f, indent=4)
    except OSError:
        pass


def load_dynamic_config(remote: bool = True, force_refresh: bool = False):
    """Reloads runtime settings with Google Sheets as the main source of truth, syncing to local JSON."""
    # The Sheets round-trip happens outside the lock so a slow network call
    # never blocks other threads' config reads/writes.
    sheets_data = None
    if remote:
        try:
            from services.sheets_db import get_settings
            sheets_data = get_settings(force_refresh=force_refresh)
        except Exception as e:
            _warn_sync_failure("load", e)

    with _dynamic_lock:
        _apply({key: os.getenv(key, default) for key, (_, default) in DYNAMIC_CONFIG_SCHEMA.items()})

        try:
            with open(DYNAMIC_CONFIG_FILE) as f:
                _apply(json.load(f))
        except (OSError, ValueError):
            pass

        if sheets_data:
            _apply(sheets_data)
            _write_local(_dynamic_values())  # keep the local mirror in sync with Sheets

        try:
            from core.state import state
            state.restore_guards_from_config()
        except Exception:
            pass


def save_dynamic_config(blocking: bool = True):
    """Persists runtime settings to Google Sheets (main source of truth) and mirrors to local JSON."""
    data = _dynamic_values()
    try:
        from services.sheets_db import update_settings
        update_settings(data, blocking=blocking)
    except Exception as e:
        _warn_sync_failure("save", e)
    _write_local(data)


# Populate from environment and disk only; the cloud layer loads on first cycle or startup.
load_dynamic_config(remote=False)
