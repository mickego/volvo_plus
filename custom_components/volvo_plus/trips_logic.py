"""Pure trip detection and statistics (no Home Assistant imports)."""

from collections import defaultdict
from datetime import datetime, timedelta, tzinfo
from typing import Any

MIN_MOVE_KM = 0.05  # odometer must grow by more than this to count as driving
MIN_TRIP_KM = 0.5  # shorter trips are dropped
IDLE_CLOSE = timedelta(minutes=12)  # engine on but not moving this long ends a trip
MAX_TRIPS = 500


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _parse(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


class TripTracker:
    """Turns a stream of (odometer, battery, fuel, location) readings into trips.

    A trip starts when the odometer grows and ends when it stops growing (or the
    engine has been idle for a while). Resolution is the polling interval.
    """

    def __init__(self) -> None:
        """Initialize."""
        self.last: dict[str, Any] | None = None  # last reading while parked
        self.active: dict[str, Any] | None = None

    @property
    def in_trip(self) -> bool:
        """True while a trip is being recorded."""
        return self.active is not None

    def update(
        self,
        now: datetime,
        odometer: float | None,
        *,
        engine_on: bool = False,
        battery: float | None = None,
        fuel: float | None = None,
        location: tuple[float, float] | None = None,
        capacity_kwh: float | None = None,
    ) -> dict[str, Any] | None:
        """Feed a reading. Returns a finished trip dict when one just ended."""
        if odometer is None:
            return None
        snap = {"t": now, "odo": odometer, "battery": battery, "fuel": fuel, "loc": location}
        done = None
        if self.active is None:
            if self.last and odometer > self.last["odo"] + MIN_MOVE_KM:
                prev = self.last
                self.active = {
                    "start_t": prev["t"],
                    "start_odo": prev["odo"],
                    "start_battery": prev["battery"],
                    "start_fuel": prev["fuel"],
                    "start_loc": prev["loc"],
                    "end_odo": odometer,
                    "end_battery": battery,
                    "end_fuel": fuel,
                    "last_move_t": now,
                }
        else:
            act = self.active
            if odometer > act["end_odo"] + MIN_MOVE_KM:
                act.update(end_odo=odometer, end_battery=battery, end_fuel=fuel, last_move_t=now)
            elif not engine_on or now - act["last_move_t"] >= IDLE_CLOSE:
                done = self._finish(act, snap, capacity_kwh)
                self.active = None
        if self.active is None:
            self.last = snap
        return done

    @staticmethod
    def _finish(act: dict[str, Any], snap: dict[str, Any], capacity: float | None) -> dict[str, Any] | None:
        distance = act["end_odo"] - act["start_odo"]
        if distance < MIN_TRIP_KM:
            return None
        start, end = act["start_t"], act["last_move_t"]
        minutes = max((end - start).total_seconds() / 60, 1)
        kwh = litres = None
        sb, eb = act["start_battery"], act["end_battery"]
        if capacity and sb is not None and eb is not None and sb >= eb:
            kwh = round((sb - eb) / 100 * capacity, 2)
        sf, ef = act["start_fuel"], act["end_fuel"]
        if sf is not None and ef is not None and sf >= ef:
            litres = round(sf - ef, 2)
        return {
            "id": start.isoformat(),
            "start": start.isoformat(),
            "end": end.isoformat(),
            "distance_km": round(distance, 1),
            "duration_min": round(minutes),
            "avg_speed": round(distance / (minutes / 60)),
            "kwh": kwh,
            "litres": litres,
            "kwh_per_100": round(kwh / distance * 100, 1) if kwh is not None else None,
            "l_per_100": round(litres / distance * 100, 1) if litres is not None else None,
            "start_battery": sb,
            "end_battery": eb,
            "start_loc": list(act["start_loc"]) if act["start_loc"] else None,
            "end_loc": list(snap["loc"]) if snap["loc"] else None,
        }

    def as_dict(self) -> dict[str, Any]:
        """Serialize."""

        def dump(d: dict[str, Any] | None) -> dict[str, Any] | None:
            if d is None:
                return None
            return {k: (_iso(v) if isinstance(v, datetime) else v) for k, v in d.items()}

        return {"last": dump(self.last), "active": dump(self.active)}

    def restore(self, raw: dict[str, Any] | None) -> None:
        """Restore from as_dict() output."""

        def load(d: dict[str, Any] | None) -> dict[str, Any] | None:
            if not d:
                return None
            return {
                k: (_parse(v) if k in ("t", "start_t", "last_move_t") else (tuple(v) if k.endswith("loc") and v else v))
                for k, v in d.items()
            }

        raw = raw or {}
        try:
            self.last, self.active = load(raw.get("last")), load(raw.get("active"))
        except (ValueError, TypeError):
            self.last = self.active = None


def aggregate(
    trips: list[dict[str, Any]],
    heater_runs: list[str],
    tz: tzinfo,
    *,
    energy_price: float | None = None,
    fuel_price: float | None = None,
    heater_kw: float = 3.0,
    heater_minutes: float = 15,
) -> list[dict[str, Any]]:
    """Per-month totals, newest first. Heater energy/cost are estimates."""
    months: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"trips": 0, "km": 0.0, "kwh": 0.0, "litres": 0.0, "km_kwh": 0.0, "km_litres": 0.0, "heater_runs": 0}
    )
    for trip in trips:
        key = datetime.fromisoformat(trip["start"]).astimezone(tz).strftime("%Y-%m")
        m = months[key]
        m["trips"] += 1
        m["km"] += trip["distance_km"]
        if trip.get("kwh") is not None:
            m["kwh"] += trip["kwh"]
            m["km_kwh"] += trip["distance_km"]
        if trip.get("litres") is not None:
            m["litres"] += trip["litres"]
            m["km_litres"] += trip["distance_km"]
    for stamp in heater_runs:
        months[datetime.fromisoformat(stamp).astimezone(tz).strftime("%Y-%m")]["heater_runs"] += 1

    out = []
    for key in sorted(months, reverse=True):
        m = months[key]
        heater_kwh = m["heater_runs"] * heater_minutes / 60 * heater_kw
        cost = None
        if energy_price is not None or fuel_price is not None:
            cost = m["kwh"] * (energy_price or 0) + m["litres"] * (fuel_price or 0)
        out.append(
            {
                "month": key,
                "trips": m["trips"],
                "km": round(m["km"], 1),
                "kwh": round(m["kwh"], 1),
                "litres": round(m["litres"], 1),
                "kwh_per_100": round(m["kwh"] / m["km_kwh"] * 100, 1) if m["km_kwh"] else None,
                "l_per_100": round(m["litres"] / m["km_litres"] * 100, 1) if m["km_litres"] else None,
                "cost": round(cost, 1) if cost is not None else None,
                "heater_runs": m["heater_runs"],
                "heater_kwh": round(heater_kwh, 1),
                "heater_cost": round(heater_kwh * energy_price, 1) if energy_price is not None else None,
            }
        )
    return out
