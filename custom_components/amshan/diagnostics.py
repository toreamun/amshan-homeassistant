"""AMSHAN diagnostics."""

from typing import TYPE_CHECKING, Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_UNIQUE_ID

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
    return {"config_entry": async_redact_data(config_entry.as_dict(), TO_REDACT)}
