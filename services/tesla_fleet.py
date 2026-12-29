"""Powerwall live status, metered energy history and the Model Y's battery from the Tesla Fleet API.

Tesla refresh tokens are single use: every refresh returns a new one, saved to
TESLA_TOKEN_FILE and backed up to the Google Sheet settings tab, because a new
image starts with an empty logs/ folder. TESLA_REFRESH_TOKEN in .env is only
the seed, adopted on first start and again whenever it changes (a new sign-in).

Requests are not retried: Tesla bills every response below HTTP 500, and the
caller falls back to NetZero for that cycle anyway.
"""
import hashlib
import json
import logging
import os
import threading
import time
import urllib.parse
from datetime import date, datetime, timedelta

import requests

from core import config
from services import sheets_db
from services.netzero import build_stats

TOKEN_URL = "https://fleet-auth.prd.vn.cloud.tesla.com/oauth2/v3/token"
SHEETS_KEY = "TESLA_TOKEN_STATE"
_REFRESH_MARGIN_S = 300  # refresh the access token 5 minutes before it expires

log = logging.getLogger("TESLA")
_session = requests.Session()
_lock = threading.Lock()


class TeslaAuthError(RuntimeError):
    """The refresh token was rejected: someone has to sign in again."""


class TeslaBudgetError(RuntimeError):
    """This month's call budget is used up."""


def is_configured() -> bool:
    return bool(config.TESLA_CLIENT_ID and config.TESLA_REFRESH_TOKEN and config.TESLA_ENERGY_SITE_ID)


# ── Token store (also holds this month's call count) ────────────────────────

def _load() -> dict:
    """The local store; on a fresh container, the copy backed up in Sheets."""
    try:
        with open(config.TESLA_TOKEN_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        pass
    if sheets_db.is_disabled():
        return {}
    try:
        backup = json.loads(sheets_db.get_settings(force_refresh=True).get(SHEETS_KEY) or "{}")
    except Exception:
        return {}
    if backup:
        _save(backup)
    return backup


def _save(store: dict):
    """Atomic write, so a crash mid-write cannot lose the only valid token."""
    path = config.TESLA_TOKEN_FILE
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(f"{path}.tmp", "w") as f:
        json.dump(store, f)
    os.replace(f"{path}.tmp", path)


def _store() -> dict:
    """The saved tokens, restarted from the .env seed when that seed is new."""
    store = _load()
    seed = hashlib.sha256(config.TESLA_REFRESH_TOKEN.encode()).hexdigest()[:16]
    if store.get("seed") != seed:
        store = {"seed": seed, "refresh_token": config.TESLA_REFRESH_TOKEN, "usage": store.get("usage")}
        _save(store)
    return store


def _access_token(store: dict, force: bool) -> str:
    if not force and store.get("expires_at", 0) - time.time() > _REFRESH_MARGIN_S:
        return store["access_token"]
    response = _session.post(TOKEN_URL, timeout=20, data={
        "grant_type": "refresh_token",
        "client_id": config.TESLA_CLIENT_ID,
        "refresh_token": store["refresh_token"],
    })
    if response.status_code in (400, 401, 403):
        raise TeslaAuthError(
            f"Tesla rejected the refresh token (HTTP {response.status_code}). Sign in again with "
            f"tools/tesla_fleet_check.py and put the new TESLA_REFRESH_TOKEN in .env.")
    response.raise_for_status()
    body = response.json()
    store.update(refresh_token=body["refresh_token"], access_token=body["access_token"],
                 expires_at=time.time() + float(body["expires_in"]))
    _save(store)
    if not sheets_db.is_disabled():
        sheets_db.update_settings({SHEETS_KEY: json.dumps(store)}, blocking=True)
    return store["access_token"]


def _month() -> str:
    return datetime.now(config.TZ).strftime("%Y-%m")


def calls_this_month() -> int:
    usage = _load().get("usage") or {}
    return usage.get("calls", 0) if usage.get("month") == _month() else 0


# ── API ─────────────────────────────────────────────────────────────────────

def _get(path: str, params: dict = None) -> dict | list:
    """One billed GET. A 401 (token revoked early) or 403 (access granted since the last
    refresh) gets one token refresh and retry."""
    url = f"{config.TESLA_API_BASE}/api/1{path}"
    with _lock:
        for force_refresh in (False, True):
            store = _store()
            calls = calls_this_month()
            if calls >= config.TESLA_MONTHLY_CALL_BUDGET:
                raise TeslaBudgetError(f"Tesla call budget reached ({calls} calls this month)")
            token = _access_token(store, force_refresh)
            response = _session.get(url, params=params, timeout=20, headers={"Authorization": f"Bearer {token}"})
            if response.status_code < 500:
                store["usage"] = {"month": _month(), "calls": calls + 1}
                _save(store)
            if response.status_code not in (401, 403):
                break
    response.raise_for_status()
    return response.json().get("response") or {}


def _get_site(path: str, params: dict = None) -> dict:
    return _get(f"/energy_sites/{config.TESLA_ENERGY_SITE_ID}{path}", params)


def get_powerwall_stats(now: datetime = None) -> dict:
    """Live solar, home, grid and battery figures, in the same shape as NetZero's."""
    return build_stats(_get_site("/live_status"), now, source="Tesla")


def get_energy_intervals(first: date, last: date) -> list[dict]:
    """Metered energy for local days first..last as Tesla's time_series (Wh per interval).

    One call either way: a single day comes in 5-minute steps (period=day),
    a longer range in 30-minute steps (period=month).
    """
    start = datetime(first.year, first.month, first.day, tzinfo=config.TZ)
    end = datetime(last.year, last.month, last.day, tzinfo=config.TZ) + timedelta(days=1, seconds=-1)
    body = _get_site("/calendar_history", params={
        "kind": "energy",
        "period": "day" if first == last else "month",
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "time_zone": str(config.TZ),
    })
    return body.get("time_series") or []


# ── Model Y ─────────────────────────────────────────────────────────────────

CAR_MAX_AGE_S = 1800
# The Powerwall comes first: car reads stop at this share of the monthly call budget.
_CAR_BUDGET_SHARE = 0.8

_TIRES = {"fl": "front left", "fr": "front right", "rl": "rear left", "rr": "rear right"}
_PSI_PER_BAR = 14.504
_UPDATE_WAITING = ("available", "scheduled", "downloading_wifi_wait")

_vin: str | None = None
_car: dict | None = None  # the newest reading
_car_read_at: float | None = None  # last attempt, so a failing read is not repeated every cycle either
car_access_denied = False  # True until the owner lets this app read the car (see car_access_url)


def last_car() -> dict | None:
    """The newest Model Y reading, without calling Tesla."""
    return _car


def get_car(max_age_s: float = CAR_MAX_AGE_S) -> dict | None:
    """The Model Y's battery, charge limit, range, plug state, odometer, tires and pending update, or None when it can't be read.

    Never wakes the car: when it is asleep, Tesla's last stored data is used.
    """
    global _car, _car_read_at, car_access_denied
    if not is_configured() or calls_this_month() >= config.TESLA_MONTHLY_CALL_BUDGET * _CAR_BUDGET_SHARE:
        return None
    if _car_read_at is not None and time.monotonic() - _car_read_at < max_age_s:
        return _car
    _car_read_at = time.monotonic()
    try:
        _car = _read_car()
        car_access_denied = False
    except Exception as e:
        # The error text holds the car's VIN (in the URL), so only the status is logged.
        status = getattr(getattr(e, "response", None), "status_code", None)
        car_access_denied = status == 403
        log.warning(f"Could not read the Model Y: {type(e).__name__} (HTTP {status})")
        _car = None
    return _car


def _read_car() -> dict | None:
    global _vin
    if _vin is None:
        cars = _get("/vehicles")
        if not cars:
            return None
        _vin = cars[0]["vin"]
    try:
        data = _get(f"/vehicles/{_vin}/vehicle_data", params={"endpoints": "charge_state;vehicle_state"})
    except requests.HTTPError as e:
        if e.response.status_code != 408:  # 408: asleep or offline
            raise
        data = _get(f"/vehicles/{_vin}/vehicle_data_cached")
    charge = data["charge_state"]
    vehicle = data.get("vehicle_state") or {}  # stored data may leave parts out
    tires = [vehicle.get(f"tpms_pressure_{t}") for t in _TIRES]
    update = vehicle.get("software_update") or {}
    return {
        "battery_pct": charge["battery_level"],
        "limit_pct": charge["charge_limit_soc"],
        "range_miles": round(charge["battery_range"]),
        "plugged_in": charge["charging_state"] != "Disconnected",
        "at_limit": charge["charging_state"] == "Complete",
        "odometer": vehicle.get("odometer"),
        "tires_psi": [round(bar * _PSI_PER_BAR) for bar in tires] if all(tires) else None,
        "low_tires": [name for t, name in _TIRES.items() if vehicle.get(f"tpms_soft_warning_{t}")],
        "update": update["version"].strip() if update.get("status") in _UPDATE_WAITING else None,
        "as_of": datetime.fromtimestamp(charge["timestamp"] / 1000, config.TZ).isoformat(),
    }


def car_access_url() -> str:
    """Tesla's page where the owner lets this app read the car. The current token then gains access by itself."""
    return "https://auth.tesla.com/oauth2/v3/authorize?" + urllib.parse.urlencode({
        "response_type": "code",
        "client_id": config.TESLA_CLIENT_ID,
        "redirect_uri": config.TESLA_REDIRECT_URI,
        "scope": "openid offline_access energy_device_data vehicle_device_data",
        "state": "car-access",
        "prompt_missing_scopes": "true",
    })
