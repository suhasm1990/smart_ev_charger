"""The Model Y's real miles per kWh and cost per mile, from its odometer instead of the EPA figure.

The odometer and battery level are saved in the Google Sheets Settings tab (key
ODOMETER_LOG) at each plug-in, evening check and /car. Tesla only gives the odometer
while the car is awake (its stored data leaves it out), so plug-ins matter most. Between two readings, the energy
used is what the charger delivered at home, corrected for the change in battery level.
"""
import json
from datetime import datetime
from itertools import pairwise

from core import cars, config
from reporting.csv_logger import _ev_intervals_between, _resolve_date_range
from reporting.logger import log

SETTINGS_KEY = "ODOMETER_LOG"
CAR = "Model Y"
_KEPT = 200  # readings; Telemetry holds about 62 days
# Energy the EPA figure says was used but home charging doesn't explain. Below
# this it can be rounding or gentle driving; above it, the car charged elsewhere.
_AWAY_KWH = 5.0
_MIN_MILES = 10


def readings() -> dict[int, tuple[float, float]]:
    """Reading time (epoch seconds) -> (odometer miles, battery %), oldest first."""
    from services.sheets_db import get_settings
    raw = get_settings().get(SETTINGS_KEY) or "{}"
    try:
        return dict(sorted((int(ts), (float(miles), float(pct))) for ts, (miles, pct) in json.loads(raw).items()))
    except (ValueError, TypeError, AttributeError) as e:
        log.warning(f"Ignoring unreadable {SETTINGS_KEY} setting: {e}")
        return {}


def record(car: dict):
    """Saves a Model Y reading (from tesla_fleet.get_car) when it includes the odometer."""
    from services.sheets_db import get_settings, update_settings
    if car["odometer"] is None or not get_settings():
        return  # Sheets unreachable: writing now would drop the earlier readings
    ts = int(datetime.fromisoformat(car["as_of"]).timestamp())
    log_ = sorted({**readings(), ts: (round(car["odometer"], 1), car["battery_pct"])}.items())
    update_settings({SETTINGS_KEY: json.dumps(dict(log_[-_KEPT:]))}, blocking=True)


def real_cost(period: str = "this_month") -> dict | None:
    """Miles driven, mi/kWh and home cost per mile over a period; None without enough driving.

    Stretches in which the car charged away from home are left out, because
    that energy and its price are unknown.
    """
    start, end, label = _resolve_date_range(period)
    days = {ts: datetime.fromtimestamp(ts, config.TZ).date() for ts in readings()}
    # Driving in the period starts from the last reading before it.
    first = max((day for day in days.values() if day < start), default=start)
    points = [(ts, *r) for ts, r in readings().items() if first <= days[ts] <= end]
    charges = [(iv.reading.when.timestamp(), iv.kwh, iv.grid_cost)
               for iv in _ev_intervals_between(first, end)
               if iv.car == CAR and iv.kwh and iv.reading.when]

    miles = used_kwh = away_miles = 0.0
    for (t0, odo0, pct0), (t1, odo1, pct1) in pairwise(points):
        home_kwh = sum(kwh for ts, kwh, _ in charges if t0 < ts <= t1)
        used = home_kwh + cars.battery_kwh("Model Y", pct0 - pct1)
        driven = odo1 - odo0
        if driven / cars.miles(CAR, 1) - used > _AWAY_KWH:
            away_miles += driven
        else:
            miles += driven
            used_kwh += used
    if miles < _MIN_MILES or used_kwh <= 0:
        return None
    charged = sum(kwh for _, kwh, _ in charges)
    cost_per_kwh = sum(cost for _, _, cost in charges) / charged if charged else None
    return {
        "period": label,
        "measured_from": first.isoformat(),
        "miles": round(miles, 1),
        "kwh_used": round(used_kwh, 1),
        "miles_per_kwh": round(miles / used_kwh, 2),
        "epa_miles_per_kwh": cars.miles(CAR, 1),
        "cents_per_mile": None if cost_per_kwh is None else round(cost_per_kwh * used_kwh / miles * 100, 1),
        "away_miles": round(away_miles, 1),
        "note": "Home charging only: solar and Powerwall energy count as free, and miles from stretches "
                "with charging elsewhere (away_miles) are left out.",
    }
