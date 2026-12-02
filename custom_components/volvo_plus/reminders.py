"""Service and inspection reminders (dates or odometer), with notifications."""

from collections.abc import Callable
import logging
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_change
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .api import ApiValue
from .const import DOMAIN, EVENT_REMINDER
from .coordinator import VolvoConfigEntry
from .notifier import _is_sv, async_notify
from .reminders_logic import Reminder, ReminderError, complete, create, status

_LOGGER = logging.getLogger(__name__)
STORE_VERSION = 1
MAX_REMINDERS = 40


def reminders_signal(entry_id: str) -> str:
    """Dispatcher signal for reminder changes."""
    return f"{DOMAIN}_reminders_{entry_id}"


class VolvoReminders:
    """Keeps reminders and warns when they are close."""

    def __init__(self, hass: HomeAssistant, entry: VolvoConfigEntry) -> None:
        """Initialize."""
        self.hass = hass
        self.entry = entry
        self._store: Store[dict[str, Any]] = Store(hass, STORE_VERSION, f"{DOMAIN}_{entry.entry_id}_reminders")
        self._items: dict[str, Reminder] = {}
        self._unsubs: list[Callable[[], None]] = []

    @property
    def items(self) -> list[Reminder]:
        """All reminders."""
        return list(self._items.values())

    def odometer(self) -> float | None:
        """Current odometer in km, if known."""
        data = self.entry.runtime_data.slow_coordinator.data or {}
        field = data.get("odometer")
        try:
            return float(field.value) if isinstance(field, ApiValue) else None
        except (TypeError, ValueError):
            return None

    def status_list(self) -> list[dict[str, Any]]:
        """Reminders with their live status, most urgent first."""
        today, odo = dt_util.now().date(), self.odometer()
        rows = [{**r.as_dict(), **status(r, today, odo)} for r in self._items.values()]
        rows.sort(key=lambda r: (not r["soon"], r["days_left"] if r["days_left"] is not None else 10**6, r["km_left"] if r["km_left"] is not None else 10**9))
        return rows

    async def async_load(self) -> None:
        """Load stored reminders."""
        data = await self._store.async_load() or {}
        for raw in data.get("items", []):
            try:
                rem = Reminder.from_dict(raw)
            except (TypeError, KeyError):
                continue
            self._items[rem.id] = rem

    @callback
    def async_start(self) -> None:
        """Check every morning and whenever the odometer is refreshed."""
        self._unsubs.append(async_track_time_change(self.hass, self._daily, hour=8, minute=0, second=0))
        self._unsubs.append(self.entry.runtime_data.slow_coordinator.async_add_listener(self._on_slow))
        self.hass.async_create_task(self.async_check())

    @callback
    def async_stop(self) -> None:
        """Stop checking."""
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()

    async def async_add(self, title: str, **kwargs: Any) -> Reminder:
        """Create a reminder. Raises ReminderError for invalid input."""
        if len(self._items) >= MAX_REMINDERS:
            raise ReminderError(f"at most {MAX_REMINDERS} reminders")
        rem = create(title, **kwargs)
        self._items[rem.id] = rem
        await self._async_save()
        await self.async_check()
        return rem

    async def async_remove(self, rem_id: str) -> bool:
        """Delete a reminder."""
        if self._items.pop(rem_id, None) is None:
            return False
        persistent_notification.async_dismiss(self.hass, self._notification_id(rem_id))
        await self._async_save()
        return True

    async def async_complete(self, rem_id: str) -> bool:
        """Mark a reminder done: repeating ones move on, others are removed."""
        rem = self._items.get(rem_id)
        if rem is None:
            return False
        persistent_notification.async_dismiss(self.hass, self._notification_id(rem_id))
        if complete(rem, dt_util.now().date()) is None:
            self._items.pop(rem_id, None)
        await self._async_save()
        return True

    # ---- internals -------------------------------------------------------------

    def _notification_id(self, rem_id: str) -> str:
        return f"{DOMAIN}_reminder_{self.entry.entry_id}_{rem_id}"

    @callback
    def _daily(self, _now: Any) -> None:
        self.hass.async_create_task(self.async_check())

    @callback
    def _on_slow(self) -> None:
        if any(r.kind == "km" and not r.notified for r in self._items.values()):
            self.hass.async_create_task(self.async_check())

    async def async_check(self) -> None:
        """Warn once for every reminder that has come within its lead time."""
        today, odo = dt_util.now().date(), self.odometer()
        changed = False
        sv = _is_sv(self.hass)
        model = self.entry.runtime_data.context.vehicle.model
        for rem in list(self._items.values()):
            st = status(rem, today, odo)
            if not st["soon"] or rem.notified:
                continue
            rem.notified, changed = True, True
            if rem.kind == "date":
                left = st["days_left"]
                text = (
                    (f"{rem.title}: försenad med {-left} dagar" if sv else f"{rem.title}: overdue by {-left} days")
                    if left < 0
                    else (f"{rem.title}: {left} dagar kvar" if sv else f"{rem.title}: {left} days left")
                )
            else:
                left = st["km_left"]
                text = (
                    (f"{rem.title}: passerad med {-left:.0f} km" if sv else f"{rem.title}: passed by {-left:.0f} km")
                    if left < 0
                    else (f"{rem.title}: {left:.0f} km kvar" if sv else f"{rem.title}: {left:.0f} km left")
                )
            persistent_notification.async_create(
                self.hass, text, title=f"Volvo {model}", notification_id=self._notification_id(rem.id)
            )
            self.hass.bus.async_fire(EVENT_REMINDER, {"entry_id": self.entry.entry_id, "reminder": {**rem.as_dict(), **st}})
            await async_notify(self.hass, self.entry, f"Volvo {model}", text)
        if changed:
            await self._async_save()

    async def _async_save(self) -> None:
        await self._store.async_save({"items": [r.as_dict() for r in self._items.values()]})
        async_dispatcher_send(self.hass, reminders_signal(self.entry.entry_id))
