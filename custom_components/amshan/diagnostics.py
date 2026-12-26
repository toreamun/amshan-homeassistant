"""AMSHAN diagnostics."""

from typing import TYPE_CHECKING, Any

from homeassistant.components.diagnostics import REDACTED, async_redact_data
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_UNIQUE_ID

from .const import (
    CONF_AUTHENTICATION_KEY,
    CONF_CONNECTION_CONFIG,
    CONF_ENCRYPTION_KEY,
    CONF_METER_INFO,
    CONF_SERIAL_PORT,
)
from .metercon import redact_serial_port

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from . import AmsHanConfigEntry

# The unique id ends with the meter serial number (MeterInfo.unique_id), which is
# also the meter id of the stored meter info
TO_REDACT = {
    CONF_UNIQUE_ID,
    "meter_id",
    # The keys of an encrypted meter
    CONF_ENCRYPTION_KEY,
    CONF_AUTHENTICATION_KEY,
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant,  # noqa: ARG001
    config_entry: AmsHanConfigEntry,
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    entry = async_redact_data(config_entry.as_dict(), TO_REDACT)
    _hide_p1_serial_numbers(entry, config_entry.data.get(CONF_METER_INFO))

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


def _hide_p1_serial_numbers(
    entry: dict[str, Any], meter_info: dict[str, str | None] | None
) -> None:
    """Hide the serial number of a P1 meter in the meter info and the title.

    It comes as the meter type, which the setup has in the title. Only P1 meters
    send a manufacturer id. The type of other meters is the model, and is shown.
    """
    if not meter_info or not meter_info.get("manufacturer_id"):
        return

    serial_numbers = []
    for key in ("type", "meter_id"):
        if serial_number := meter_info.get(key):
            entry["data"][CONF_METER_INFO][key] = REDACTED
            serial_numbers.append(serial_number)

    # The longest first, as one can be a part of the other
    for serial_number in sorted(serial_numbers, key=len, reverse=True):
        entry["title"] = entry["title"].replace(serial_number, REDACTED)
