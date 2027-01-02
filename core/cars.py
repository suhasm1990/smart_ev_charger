"""Which car is on the charger, and how far each one goes per kWh.

ChargePoint can't tell the cars apart, so Telegram asks at each plug-in. The
answers live in the Google Sheets Settings tab (key CAR_LOG) as plug-in time ->
car, separate from the telemetry rows, so answering late or correcting a wrong
tap also fixes the energy already logged. Until answered, a plug-in counts as
the car charged last.
"""
import json
import threading
from datetime import datetime

from core import config
from reporting.logger import log

SETTINGS_KEY = "CAR_LOG"
# Car -> its runtime setting for miles per kWh.
CARS = {"Model Y": "MODEL_Y_MILES_PER_KWH", "Prologue": "PROLOGUE_MILES_PER_KWH"}
RANGES = {"Model Y": "MODEL_Y_RANGE_MILES", "Prologue": "PROLOGUE_RANGE_MILES"}
FIRST_CAR = "Prologue"  # everything charged before the first recorded plug-in
_KEPT = 300  # plug-ins; Telemetry holds about 62 days

_lock = threading.Lock()


def miles(car: str, kwh: float) -> float:
    return kwh * getattr(config, CARS[car])


def battery_kwh(car: str, battery_pct: float) -> float:
    """Charger kWh (losses included) behind this many percent of the car's battery."""
    return battery_pct / 100 * getattr(config, RANGES[car]) / miles(car, 1)


def plug_log() -> dict[int, str]:
    """Plug-in time (epoch seconds) -> car, oldest first."""
    from services.sheets_db import get_settings
    raw = get_settings().get(SETTINGS_KEY) or "{}"
    try:
        return dict(sorted((int(ts), car) for ts, car in json.loads(raw).items() if car in CARS))
    except (ValueError, AttributeError) as e:
        log.warning(f"Ignoring unreadable {SETTINGS_KEY} setting: {e}")
        return {}


def car_at(when: datetime | None, plugs: dict[int, str]) -> str:
    """The car on the charger at `when`: the one from the latest plug-in up to then."""
    car = FIRST_CAR
    if when is not None:
        for ts, plugged in plugs.items():
            if ts > when.timestamp():
                break
            car = plugged
    return car


def current_car() -> str:
    return next(reversed(plug_log().values()), FIRST_CAR)


def set_car(ts: int, car: str) -> bool:
    """Records `car` for the plug-in at `ts`, replacing any earlier answer for it."""
    from services.sheets_db import get_settings, save_car_log
    with _lock:
        if not get_settings():
            return False  # Sheets unreachable: writing now would drop the earlier plug-ins
        plugs = sorted({**plug_log(), ts: car}.items())
        return save_car_log(json.dumps(dict(plugs[-_KEPT:])))
