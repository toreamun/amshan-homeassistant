"""AMSHAN diagnostics."""

from typing import TYPE_CHECKING, Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_UNIQUE_ID

from .const import CONF_CONNECTION_CONFIG, CONF_SERIAL_PORT
from .metercon import redact_serial_port

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from . import AmsHanConfigEntry

# The unique id ends with the meter serial number (MeterInfo.unique_id), which is
# also the meter id of the stored meter info
TO_REDACT = {CONF_UNIQUE_ID, "meter_id"}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant,  # noqa: ARG001
    config_entry: AmsHanConfigEntry,
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    entry = async_redact_data(config_entry.as_dict(), TO_REDACT)
    # A serial port URL can have a key or a password, such as esphome://. The
    # port of a TCP connection has the same key, and is a number.
    connection = entry["data"].get(CONF_CONNECTION_CONFIG, {})
    if isinstance(port := connection.get(CONF_SERIAL_PORT), str):
        connection[CONF_SERIAL_PORT] = redact_serial_port(port)

    reading = None
    if config_entry.state is ConfigEntryState.LOADED:
        integration = config_entry.runtime_data.integration
        reading = integration.counts.as_dict(is_connected=integration.is_connected)
    return {"config_entry": entry, "reading": reading}
