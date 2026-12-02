"""WebSocket API used by the dashboard cards."""

try:  # Home Assistant moved from voluptuous to probatio (same API)
    import probatio as vol
except ImportError:  # pragma: no cover - older Home Assistant
    import voluptuous as vol  # type: ignore[no-redef]

from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr

from .const import DOMAIN

_KEY = f"{DOMAIN}_ws_registered"


def find_entry(hass: HomeAssistant, entry_id: str | None, device_id: str | None):
    """Find a loaded config entry by id, by device, or the only one."""
    entries = [e for e in hass.config_entries.async_entries(DOMAIN) if getattr(e, "runtime_data", None)]
    if entry_id:
        entries = [e for e in entries if e.entry_id == entry_id]
    elif device_id:
        device = dr.async_get(hass).async_get(device_id)
        wanted = set(device.config_entries) if device else set()
        entries = [e for e in entries if e.entry_id in wanted]
    return entries[0] if len(entries) >= 1 and (entry_id or device_id or len(entries) == 1) else None


@websocket_api.websocket_command(
    {
        vol.Required("type"): "volvo_plus/trips",
        vol.Optional("entry_id"): str,
        vol.Optional("device_id"): str,
        vol.Optional("limit", default=100): vol.All(int, vol.Range(min=1, max=500)),
    }
)
@websocket_api.async_response
async def _ws_trips(hass: HomeAssistant, connection, msg: dict) -> None:
    entry = find_entry(hass, msg.get("entry_id"), msg.get("device_id"))
    if entry is None or entry.runtime_data.journal is None:
        connection.send_error(msg["id"], "not_found", "Volvo Plus entry not found")
        return
    connection.send_result(msg["id"], entry.runtime_data.journal.export(msg["limit"]))


@callback
def async_setup_websocket(hass: HomeAssistant) -> None:
    """Register the commands once."""
    if hass.data.get(_KEY):
        return
    websocket_api.async_register_command(hass, _ws_trips)
    hass.data[_KEY] = True
