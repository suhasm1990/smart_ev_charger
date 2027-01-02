"""Charging goals, met by solar first and cheap night hours only if needed.

Two kinds: "add 100 miles by tomorrow" (either car), and "Tesla to 80% by 7 AM",
measured from the Model Y's own battery reading.

The goal lives in the Google Sheets Settings tab (key CHARGE_GOAL) so it
survives restarts. Miles are measured from logged charging, and night
charging is requested only for the part that solar is not expected to cover
before the deadline.
"""
import json
from datetime import datetime, timedelta

from core import cars, config
from core.tou import is_cheapest_period
from reporting.logger import log

SETTINGS_KEY = "CHARGE_GOAL"
MAX_GOAL_DAYS = 7


def get_goal() -> dict | None:
    """The active goal with parsed datetimes, or None."""
    from services.sheets_db import get_settings
    raw = get_settings().get(SETTINGS_KEY)
    if not raw:
        return None
    try:
        goal = json.loads(raw)
        return {
            "miles": float(goal.get("miles", 0)),
            "target_pct": goal.get("target_pct"),  # None for a miles goal
            "start_pct": goal.get("start_pct"),
            "car": goal.get("car", cars.FIRST_CAR),
            "deadline": datetime.fromisoformat(goal["deadline"]),
            "set_at": datetime.fromisoformat(goal["set_at"]),
        }
    except (ValueError, KeyError, TypeError) as e:
        log.warning(f"Ignoring unreadable {SETTINGS_KEY} setting {raw!r}: {e}")
        return None


def set_goal(miles: float, deadline: datetime, now: datetime, car: str = cars.FIRST_CAR) -> dict:
    """Validates and stores a goal; raises ValueError with a user-facing reason."""
    if miles <= 0:
        raise ValueError("miles must be greater than zero")
    return _save({"miles": miles, "car": car}, deadline, now)


def set_battery_goal(target_pct: float, deadline: datetime, now: datetime, battery_pct: float) -> dict:
    """Stores a goal to bring the Model Y from `battery_pct` now to `target_pct`."""
    if not battery_pct < target_pct <= 100:
        raise ValueError(f"the target must be above the current {battery_pct:.0f}% and at most 100%")
    return _save({"target_pct": target_pct, "start_pct": battery_pct, "car": "Model Y"}, deadline, now)


def _save(goal: dict, deadline: datetime, now: datetime) -> dict:
    if deadline <= now:
        raise ValueError(f"the deadline {deadline:%a %b %d %H:%M} is already in the past")
    if deadline - now > timedelta(days=MAX_GOAL_DAYS):
        raise ValueError(f"the deadline must be within {MAX_GOAL_DAYS} days")
    from services.sheets_db import save_charge_goal
    payload = {**goal, "deadline": deadline.isoformat(), "set_at": now.isoformat()}
    if not save_charge_goal(json.dumps(payload)):
        raise ValueError("could not save the goal to Google Sheets")
    return get_goal()


def clear_goal() -> bool:
    from services.sheets_db import clear_charge_goal
    return clear_charge_goal()


def progress(goal: dict) -> dict:
    """Where the goal stands: at least `met` and `remaining_kwh`, from data already at hand (no Tesla call)."""
    return _miles_progress(goal) if goal["target_pct"] is None else _battery_progress(goal)


def _battery_progress(goal: dict) -> dict:
    """From the newest battery reading, less what the charger has delivered since it was taken.

    Only a reading can say the goal is met: the car itself reports the target, or stops at a limit
    that is at least the target.
    """
    from reporting.csv_logger import get_ev_kwh_since
    from services import tesla_fleet
    car = tesla_fleet.last_car()
    battery, as_of = goal["start_pct"], goal["set_at"]
    met = False
    if car:
        battery, as_of = car["battery_pct"], datetime.fromisoformat(car["as_of"])
        met = battery >= goal["target_pct"] or (car["at_limit"] and car["limit_pct"] >= goal["target_pct"])
    needed_kwh = cars.battery_kwh("Model Y", goal["target_pct"] - battery) - get_ev_kwh_since(as_of, goal["car"])
    return {
        "met": met,
        "battery_pct": battery,
        "battery_as_of": as_of.isoformat(),
        "remaining_kwh": 0.0 if met else round(max(0.0, needed_kwh), 2),
    }


def _miles_progress(goal: dict) -> dict:
    from reporting.csv_logger import get_ev_kwh_since
    car = goal["car"]
    target_kwh = goal["miles"] / cars.miles(car, 1)
    added_kwh = get_ev_kwh_since(goal["set_at"], car)
    remaining_kwh = round(max(0.0, target_kwh - added_kwh), 2)
    return {
        "met": remaining_kwh <= 0,
        "target_kwh": round(target_kwh, 2),
        "added_kwh": added_kwh,
        "added_miles": round(cars.miles(car, added_kwh), 1),
        "remaining_kwh": remaining_kwh,
        "remaining_miles": round(cars.miles(car, remaining_kwh), 1),
    }


def expected_solar_kwh(now: datetime, deadline: datetime, profile: list[dict], charger_kw: float) -> float:
    """Solar the car can expect before the deadline, from the 7-day hourly averages.

    Each remaining hour contributes its average surplus (solar minus house
    load), capped at what the charger can draw.
    """
    surplus = {p["hour"]: max(0.0, p["solar_kw"] - p["house_kw"]) for p in profile}
    total = 0.0
    hour = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    while hour < deadline:
        total += min(charger_kw, surplus.get(hour.hour, 0.0))
        hour += timedelta(hours=1)
    return round(total, 2)


def night_kwh_needed(now: datetime, goal: dict, remaining_kwh: float) -> float:
    """kWh the goal still needs beyond the solar expected before its deadline."""
    from core.state import charger_power_kw
    from reporting.csv_logger import get_energy_saving_advice
    profile = get_energy_saving_advice().get("hourly_profile_7_days", [])
    solar = expected_solar_kwh(now, goal["deadline"], profile,
                               charger_power_kw(config.DEFAULT_CHARGER_AMPERAGE))
    return round(max(0.0, remaining_kwh - solar), 2)


def cheap_kwh_until(now: datetime, deadline: datetime) -> float:
    """The most the charger can add before the deadline in hours billed at their day's lowest rate."""
    from core.state import charger_power_kw
    hours, at = 0.0, now
    while at < deadline:
        step = min(deadline, at.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1))
        if is_cheapest_period(at):
            hours += (step - at).total_seconds() / 3600
        at = step
    return hours * charger_power_kw(config.DEFAULT_CHARGER_AMPERAGE)


def describe(goal: dict, prog: dict) -> str:
    if goal["target_pct"] is not None:
        return (f"{goal['car']}: battery {prog['battery_pct']:.0f}%, goal {goal['target_pct']:.0f}% by "
                f"{goal['deadline']:%a %b %d %H:%M}; {prog['remaining_kwh']:.1f} kWh to go")
    return (f"{goal['car']}: {prog['added_miles']:.0f} of {goal['miles']:.0f} miles added; "
            f"{prog['remaining_miles']:.0f} miles to go by {goal['deadline']:%a %b %d %H:%M}")
