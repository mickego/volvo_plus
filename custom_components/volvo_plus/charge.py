"""Smart charging advice: a binary sensor that is on during the cheapest hours.

Volvo's API has no charging control, so this only *advises*. Use the sensor
as a trigger in an automation to switch a wallbox or smart plug.
"""

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.core import callback
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.util import dt as dt_util

from .api import ApiValue
from .binary_sensor import VolvoBinarySensorDescription
from .charge_logic import hours_needed, parse_prices, plan
from .const import (
    CONF_CHARGE_READY,
    CONF_CHARGER_KW,
    CONF_PRICE_ENTITY,
    DATA_BATTERY_CAPACITY,
)
from .coordinator import VolvoConfigEntry
from .entity import VolvoBaseEntity
from .schedule_logic import ScheduleError, parse_hhmm


def _num(field: Any) -> float | None:
    try:
        return float(field.value) if isinstance(field, ApiValue) else None
    except (TypeError, ValueError):
        return None


class VolvoSmartChargeSensor(VolvoBaseEntity, BinarySensorEntity):
    """On while the car should charge to be full/at target cheaply by the ready time."""

    def __init__(self, entry: VolvoConfigEntry) -> None:
        """Initialize."""
        super().__init__(entry, VolvoBinarySensorDescription(key="smart_charge_now", on_values=()))
        self._attrs: dict[str, Any] = {"status": "no_price_entity"}
        self._unsubs: list[Callable[[], None]] = []

    async def async_added_to_hass(self) -> None:
        """Re-plan when prices, the battery or the clock change."""
        price = self.entry.options.get(CONF_PRICE_ENTITY)
        if price:
            self._unsubs.append(async_track_state_change_event(self.hass, [price], self._changed))
        self._unsubs.append(async_track_time_interval(self.hass, self._tick, timedelta(minutes=5)))
        for coordinator in (self.entry.runtime_data.fast_coordinator, self.entry.runtime_data.medium_coordinator):
            self._unsubs.append(coordinator.async_add_listener(self._recalc))
        self.async_on_remove(self._cleanup)
        self._recalc()

    @callback
    def _cleanup(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()

    @callback
    def _changed(self, _event: Any) -> None:
        self._recalc()

    @callback
    def _tick(self, _now: Any) -> None:
        self._recalc()

    def _field(self, key: str) -> Any:
        for c in self.entry.runtime_data.interval_coordinators:
            if c.data and key in c.data:
                return c.data[key]
        return None

    @callback
    def _recalc(self) -> None:
        self._attr_is_on, self._attrs = self._compute()
        if self.hass:
            self.async_write_ha_state()

    def _compute(self) -> tuple[bool | None, dict[str, Any]]:
        opts = self.entry.options
        price_entity = opts.get(CONF_PRICE_ENTITY)
        if not price_entity:
            return None, {"status": "no_price_entity"}
        state = self.hass.states.get(price_entity)
        if state is None:
            return None, {"status": "price_unavailable"}
        now = dt_util.now()
        tz = dt_util.get_default_time_zone()
        slots = parse_prices(state.attributes, now, tz)
        if not slots:
            return None, {"status": "no_price_data"}
        battery = _num(self._field("batteryChargeLevel"))
        target = _num(self._field("targetBatteryChargeLevel"))
        capacity = _num(self._field(DATA_BATTERY_CAPACITY))
        connected = str(getattr(self._field("chargerConnectionStatus"), "value", "")).upper() == "CONNECTED"
        need = hours_needed(battery, target, capacity, float(opts.get(CONF_CHARGER_KW) or 7.4))
        try:
            ready = parse_hhmm(opts.get(CONF_CHARGE_READY) or "07:00")
        except ScheduleError:
            ready = parse_hhmm("07:00")
        deadline = datetime.combine(now.date(), ready, tzinfo=tz)
        if deadline <= now:
            deadline += timedelta(days=1)
        result = plan(slots, now, deadline, need)
        length = timedelta(hours=result["slot_hours"])
        on = any(s <= now < s + length for s in result["chosen"])
        attrs: dict[str, Any] = {
            "status": "ok" if result["complete"] or need == 0 else "not_enough_prices",
            "hours_needed": round(need, 2),
            "ready_by": deadline.isoformat(),
            "connected": connected,
            "planned_slots": sorted(s.isoformat() for s in result["chosen"]),
            "average_price": round(result["avg_price"], 3) if result["avg_price"] is not None else None,
            "average_price_if_now": round(result["avg_price_now"], 3) if result["avg_price_now"] is not None else None,
        }
        if result["avg_price"] is not None and result["avg_price_now"] is not None and capacity and battery is not None:
            kwh = max(0.0, ((target if target is not None else 100.0) - battery) / 100 * capacity)
            attrs["estimated_saving"] = round((result["avg_price_now"] - result["avg_price"]) * kwh, 2)
        return (on and need > 0 and connected), attrs

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the plan."""
        return self._attrs
