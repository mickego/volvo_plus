"""Pure smart-charging helpers: read a price list and pick the cheapest hours."""

from collections.abc import Mapping
from datetime import datetime, timedelta, tzinfo
import math
from typing import Any

_START_KEYS = ("start", "start_time", "startsAt", "from", "datetime", "time")
_VALUE_KEYS = ("value", "price", "total", "energy")
_ATTR_PAIRS = (("raw_today", "raw_tomorrow"), ("today", "tomorrow"), ("prices", None), ("data", None))


def _to_dt(value: Any, tz: tzinfo) -> datetime | None:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=tz)


def _pick(item: Mapping[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in item and item[key] is not None:
            return item[key]
    return None


def _numbers_to_slots(values: list[float], day: datetime, tz: tzinfo) -> list[tuple[datetime, float]]:
    """A bare list of prices: 24/23/25 values are hourly, 96 are quarter-hourly."""
    midnight = datetime.combine(day.astimezone(tz).date(), datetime.min.time(), tzinfo=tz)
    step = timedelta(minutes=15) if len(values) >= 90 else timedelta(hours=1)
    return [(midnight + step * i, float(v)) for i, v in enumerate(values) if isinstance(v, (int, float))]


def parse_prices(attrs: Mapping[str, Any], now: datetime, tz: tzinfo) -> list[tuple[datetime, float]]:
    """Return [(start (aware), price)] sorted, from Nordpool/Tibber-like attributes."""
    slots: dict[datetime, float] = {}
    for offset, (today_key, tomorrow_key) in enumerate(_ATTR_PAIRS):
        for day_offset, key in ((0, today_key), (1, tomorrow_key)):
            raw = attrs.get(key) if key else None
            if not isinstance(raw, list) or not raw:
                continue
            if all(isinstance(v, (int, float)) for v in raw):
                for start, price in _numbers_to_slots(raw, now + timedelta(days=day_offset), tz):
                    slots[start] = price
                continue
            for item in raw:
                if not isinstance(item, Mapping):
                    continue
                start = _to_dt(_pick(item, _START_KEYS), tz)
                value = _pick(item, _VALUE_KEYS)
                if start is not None and isinstance(value, (int, float)):
                    slots[start] = float(value)
        if slots:
            break  # the first attribute style that works wins
    return sorted(slots.items())


def slot_length(slots: list[tuple[datetime, float]]) -> timedelta:
    """Length of one price slot, from the spacing of the list (default 1 h)."""
    gaps = [b[0] - a[0] for a, b in zip(slots, slots[1:]) if b[0] > a[0]]
    return min(gaps) if gaps else timedelta(hours=1)


def hours_needed(battery_pct: float | None, target_pct: float | None, capacity_kwh: float | None, charger_kw: float) -> float:
    """Hours of charging to reach the target (charger efficiency 90 %)."""
    if battery_pct is None or not capacity_kwh or charger_kw <= 0:
        return 0.0
    target = 100.0 if target_pct is None else target_pct
    kwh = max(0.0, (target - battery_pct) / 100 * capacity_kwh)
    return kwh / (charger_kw * 0.9)


def plan(
    slots: list[tuple[datetime, float]],
    now: datetime,
    deadline: datetime,
    needed_hours: float,
) -> dict[str, Any]:
    """Pick the cheapest slots between now and the deadline.

    Returns chosen slot starts plus the average price of the plan and of
    charging right away, so the saving can be shown.
    """
    length = slot_length(slots)
    candidates = [(s, p) for s, p in slots if s + length > now and s < deadline]
    count = math.ceil(needed_hours / (length.total_seconds() / 3600)) if needed_hours > 0 else 0
    chosen_sorted = sorted(candidates, key=lambda sp: (sp[1], sp[0]))[:count]
    chosen = {s for s, _ in chosen_sorted}
    immediate = candidates[:count]
    avg = lambda items: (sum(p for _, p in items) / len(items)) if items else None  # noqa: E731
    return {
        "chosen": chosen,
        "slot_hours": length.total_seconds() / 3600,
        "avg_price": avg(chosen_sorted),
        "avg_price_now": avg(immediate),
        "complete": len(chosen) >= count and count > 0,
        "candidates": candidates,
    }
