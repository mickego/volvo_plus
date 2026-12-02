"""Pure reminder rules (no Home Assistant imports)."""

from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any
import uuid

KINDS = ("date", "km")


class ReminderError(ValueError):
    """Invalid reminder."""


@dataclass
class Reminder:
    """A date- or odometer-based reminder."""

    id: str
    title: str
    kind: str = "date"
    due_date: str | None = None  # ISO date
    due_km: float | None = None
    yearly: bool = False  # date reminders: repeat every year
    interval_km: float | None = None  # km reminders: repeat every N km
    lead_days: int = 14
    lead_km: int = 500
    notified: bool = False
    extra: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        """Serialize."""
        return {k: getattr(self, k) for k in (
            "id", "title", "kind", "due_date", "due_km", "yearly", "interval_km", "lead_days", "lead_km", "notified")}

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Reminder":
        """Deserialize."""
        return cls(**{k: raw[k] for k in (
            "id", "title", "kind", "due_date", "due_km", "yearly", "interval_km", "lead_days", "lead_km", "notified") if k in raw})


def create(
    title: str,
    *,
    due_date: str | None = None,
    due_km: float | None = None,
    yearly: bool = False,
    interval_km: float | None = None,
    lead_days: int = 14,
    lead_km: int = 500,
) -> Reminder:
    """Validate and build a reminder. Exactly one of due_date / due_km."""
    title = (title or "").strip()
    if not title:
        raise ReminderError("title is required")
    if (due_date is None) == (due_km is None):
        raise ReminderError("give either due_date or due_km")
    if due_date is not None:
        try:
            date.fromisoformat(due_date)
        except ValueError as ex:
            raise ReminderError(f"invalid date: {due_date!r}") from ex
        return Reminder(uuid.uuid4().hex[:8], title, "date", due_date=due_date, yearly=yearly, lead_days=lead_days)
    if due_km is None or due_km <= 0:
        raise ReminderError("due_km must be positive")
    return Reminder(uuid.uuid4().hex[:8], title, "km", due_km=float(due_km), interval_km=interval_km, lead_km=lead_km)


def status(rem: Reminder, today: date, odometer: float | None) -> dict[str, Any]:
    """days_left / km_left and whether it is time to warn (or overdue)."""
    days_left = km_left = None
    if rem.kind == "date" and rem.due_date:
        days_left = (date.fromisoformat(rem.due_date) - today).days
        soon = days_left <= rem.lead_days
        overdue = days_left < 0
    else:
        if rem.due_km is not None and odometer is not None:
            km_left = round(rem.due_km - odometer, 1)
        soon = km_left is not None and km_left <= rem.lead_km
        overdue = km_left is not None and km_left < 0
    return {"days_left": days_left, "km_left": km_left, "soon": soon, "overdue": overdue}


def _add_year(day: date) -> date:
    try:
        return day.replace(year=day.year + 1)
    except ValueError:  # 29 Feb
        return day + timedelta(days=365)


def complete(rem: Reminder, today: date) -> Reminder | None:
    """Mark done: repeating reminders move on, others return None (remove)."""
    if rem.kind == "date" and rem.yearly and rem.due_date:
        due = date.fromisoformat(rem.due_date)
        while due <= today:
            due = _add_year(due)
        rem.due_date, rem.notified = due.isoformat(), False
        return rem
    if rem.kind == "km" and rem.interval_km and rem.due_km is not None:
        rem.due_km += rem.interval_km
        rem.notified = False
        return rem
    return None
