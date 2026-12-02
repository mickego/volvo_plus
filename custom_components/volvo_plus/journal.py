"""Trip journal: detects trips from odometer changes and keeps statistics."""

from collections.abc import Callable
import logging
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .api import ApiLocation, ApiValue
from .const import (
    CONF_ENERGY_PRICE,
    CONF_FUEL_PRICE,
    CONF_HEATER_KW,
    CONF_HEATER_MIN,
    DATA_BATTERY_CAPACITY,
    DOMAIN,
    EVENT_TRIP,
)
from .coordinator import VolvoConfigEntry
from .trips_logic import MAX_TRIPS, TripTracker, aggregate

_LOGGER = logging.getLogger(__name__)
STORE_VERSION = 1
MAX_HEATER_RUNS = 1000


def journal_signal(entry_id: str) -> str:
    """Dispatcher signal for journal changes."""
    return f"{DOMAIN}_journal_{entry_id}"


def _num(field: Any) -> float | None:
    if isinstance(field, ApiValue):
        try:
            return float(field.value)
        except (TypeError, ValueError):
            return None
    return None


class VolvoJournal:
    """Records trips and heater runs, survives restarts."""

    def __init__(self, hass: HomeAssistant, entry: VolvoConfigEntry) -> None:
        """Initialize."""
        self.hass = hass
        self.entry = entry
        self._store: Store[dict[str, Any]] = Store(hass, STORE_VERSION, f"{DOMAIN}_{entry.entry_id}_journal")
        self.tracker = TripTracker()
        self.trips: list[dict[str, Any]] = []
        self.heater_runs: list[str] = []
        self._unsubs: list[Callable[[], None]] = []
        self._engine_on: bool | None = None

    async def async_load(self) -> None:
        """Load stored trips."""
        data = await self._store.async_load() or {}
        self.trips = list(data.get("trips", []))[:MAX_TRIPS]
        self.heater_runs = list(data.get("heater_runs", []))[:MAX_HEATER_RUNS]
        self.tracker.restore(data.get("tracker"))

    @callback
    def async_start(self) -> None:
        """Start listening to the coordinators and to commands."""
        rt = self.entry.runtime_data
        self._unsubs.append(rt.slow_coordinator.async_add_listener(self._on_slow))
        self._unsubs.append(rt.medium_coordinator.async_add_listener(self._on_medium))
        rt.context.api.command_listeners.append(self._on_command)

    async def async_stop(self) -> None:
        """Stop and save."""
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        listeners = self.entry.runtime_data.context.api.command_listeners
        if self._on_command in listeners:
            listeners.remove(self._on_command)
        await self._async_save()

    # ---- data access ---------------------------------------------------------

    def _field(self, key: str) -> Any:
        for coordinator in self.entry.runtime_data.interval_coordinators:
            if coordinator.data and key in coordinator.data:
                return coordinator.data[key]
        return None

    def _location(self) -> tuple[float, float] | None:
        loc = self._field("location")
        return (loc.latitude, loc.longitude) if isinstance(loc, ApiLocation) else None

    def _engine_running(self) -> bool:
        field = self._field("engineStatus")
        return isinstance(field, ApiValue) and str(field.value).upper() == "RUNNING"

    # ---- listeners -----------------------------------------------------------

    @callback
    def _on_medium(self) -> None:
        running = self._engine_running()
        if self._engine_on and not running and self.tracker.in_trip:
            # Engine just stopped: fetch a fresh odometer so the trip ends exactly.
            self.hass.async_create_task(self.entry.runtime_data.slow_coordinator.async_request_refresh())
        self._engine_on = running

    @callback
    def _on_slow(self) -> None:
        was_in_trip = self.tracker.in_trip
        trip = self.tracker.update(
            dt_util.utcnow(),
            _num(self._field("odometer")),
            engine_on=self._engine_running(),
            battery=_num(self._field("batteryChargeLevel")),
            fuel=_num(self._field("fuelAmount")),
            location=self._location(),
            capacity_kwh=_num(self._field(DATA_BATTERY_CAPACITY)),
        )
        if trip is not None:
            self.trips.insert(0, trip)
            del self.trips[MAX_TRIPS:]
            self.hass.bus.async_fire(EVENT_TRIP, {"entry_id": self.entry.entry_id, "trip": trip})
        if trip is not None or was_in_trip != self.tracker.in_trip:
            self.hass.async_create_task(self._async_save())

    def _on_command(self, command: str, ok: bool) -> None:
        if ok and command == "climatization-start":
            self.heater_runs.insert(0, dt_util.utcnow().isoformat())
            del self.heater_runs[MAX_HEATER_RUNS:]
            self.hass.async_create_task(self._async_save())

    # ---- output --------------------------------------------------------------

    def export(self, limit: int = 100) -> dict[str, Any]:
        """Data for the dashboard: latest trips, monthly totals and price settings."""
        opts = self.entry.options
        energy = opts.get(CONF_ENERGY_PRICE)
        fuel = opts.get(CONF_FUEL_PRICE)
        heater_kw = float(opts.get(CONF_HEATER_KW) or 3.0)
        heater_min = float(opts.get(CONF_HEATER_MIN) or 15)
        months = aggregate(
            self.trips,
            self.heater_runs,
            dt_util.get_default_time_zone(),
            energy_price=float(energy) if energy not in (None, "") else None,
            fuel_price=float(fuel) if fuel not in (None, "") else None,
            heater_kw=heater_kw,
            heater_minutes=heater_min,
        )
        return {
            "trips": self.trips[:limit],
            "months": months[:24],
            "in_trip": self.tracker.in_trip,
            "energy_price": energy,
            "fuel_price": fuel,
            "heater_kw": heater_kw,
            "heater_minutes": heater_min,
        }

    async def _async_save(self) -> None:
        await self._store.async_save(
            {"trips": self.trips, "heater_runs": self.heater_runs, "tracker": self.tracker.as_dict()}
        )
        async_dispatcher_send(self.hass, journal_signal(self.entry.entry_id))
