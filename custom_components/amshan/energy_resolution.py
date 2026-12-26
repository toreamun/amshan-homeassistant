"""The resolution of the energy registers of Kamstrup meters.

The Norwegian list of Kamstrup sends the registers without a scaler, and the meter
must be known to read them (Kamstrup 5512-2584, page 10). Kamstrup's Norwegian
specification gives 10 Wh, and the display then has two decimals (Kamstrup
5512-2441). The grid company can set the meter up with three decimals, as many
Swedish meters are, and the registers are then in Wh.
Nothing in a list tells the two apart, so the user is asked what the display shows.
"""

from types import MappingProxyType
from typing import TYPE_CHECKING, Any, TypeGuard

from han import obis_map
import probatio

from homeassistant.core import callback
from homeassistant.helpers import issue_registry as ir, selector

from .const import CONF_OPTIONS_ENERGY_RESOLUTION, DOMAIN

if TYPE_CHECKING:
    from collections.abc import Mapping

    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

    from .meter_info import MeterInfo

# The list the registers come without a scaler in
KAMSTRUP_LIST = "Kamstrup_V0001"

# The registers whose resolution the list does not tell
ENERGY_REGISTERS = frozenset(
    {
        obis_map.FIELD_ACTIVE_POWER_IMPORT_TOTAL,
        obis_map.FIELD_ACTIVE_POWER_EXPORT_TOTAL,
        obis_map.FIELD_REACTIVE_POWER_IMPORT_TOTAL,
        obis_map.FIELD_REACTIVE_POWER_EXPORT_TOTAL,
        obis_map.FIELD_ACTIVE_POWER_IMPORT_TOTAL_L1,
        obis_map.FIELD_ACTIVE_POWER_IMPORT_TOTAL_L2,
        obis_map.FIELD_ACTIVE_POWER_IMPORT_TOTAL_L3,
        obis_map.FIELD_ACTIVE_POWER_EXPORT_TOTAL_L1,
        obis_map.FIELD_ACTIVE_POWER_EXPORT_TOTAL_L2,
        obis_map.FIELD_ACTIVE_POWER_EXPORT_TOTAL_L3,
    }
)

# The resolutions in Wh, with the one of the specification first
RESOLUTION_STANDARD = 10
RESOLUTION_WH = 1
RESOLUTIONS = (RESOLUTION_STANDARD, RESOLUTION_WH)

# Where many meters have three decimals: the user is told to look at the display
COUNTRIES_TO_ASK = frozenset({"SE"})

# Meters there may send "DLMS push 1" with the version of the Norwegian list, and the
# grid companies give its resolution differently: the text does not refer to Norway
DENMARK = "DK"

TRANSLATION_KEY = "energy_resolution"

RESOLUTION_SELECTOR = selector.SelectSelector(
    selector.SelectSelectorConfig(
        options=[str(resolution) for resolution in RESOLUTIONS],
        translation_key=TRANSLATION_KEY,
        mode=selector.SelectSelectorMode.LIST,
    )
)

# The question, in the config flow and Repairs
ENERGY_RESOLUTION_SCHEMA = probatio.Schema(
    {probatio.Required(CONF_OPTIONS_ENERGY_RESOLUTION): RESOLUTION_SELECTOR}
)

# In the options it can be left unanswered, so that saving other options does not
# answer it
OPTIONS_ENERGY_RESOLUTION_SCHEMA = probatio.Schema(
    {probatio.Optional(CONF_OPTIONS_ENERGY_RESOLUTION): RESOLUTION_SELECTOR}
)

# The answer suggested where the question is asked: the one of the specification
SUGGESTED_RESOLUTION: Mapping[str, str] = MappingProxyType(
    {CONF_OPTIONS_ENERGY_RESOLUTION: str(RESOLUTION_STANDARD)}
)


def has_energy_resolution(meter_info: MeterInfo | None) -> bool:
    """Return whether the registers of the meter can have either resolution.

    P1 from Kamstrup has the registers in kWh with their decimals, and is not
    affected.
    """
    return meter_info is not None and meter_info.list_version_id == KAMSTRUP_LIST


def is_energy_resolution(value: object) -> TypeGuard[float]:
    """Return whether a value is one of the resolutions. True is not taken as 1."""
    return (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and value in RESOLUTIONS
    )


def energy_resolution(options: Mapping[str, Any]) -> int | None:
    """Return the resolution the user has chosen, or None if not asked.

    A value that is not one of the resolutions is taken as not chosen.
    """
    resolution = options.get(CONF_OPTIONS_ENERGY_RESOLUTION)
    return int(resolution) if is_energy_resolution(resolution) else None


def register_factor(options: Mapping[str, Any], meter_info: MeterInfo) -> float:
    """Return the factor of the registers, as han reads them in 10 Wh.

    1 when they are as han reads them, so that a whole number stays whole.
    """
    if (
        has_energy_resolution(meter_info)
        and energy_resolution(options) == RESOLUTION_WH
    ):
        return RESOLUTION_WH / RESOLUTION_STANDARD
    return 1


def resolution_from_form(user_input: Mapping[str, Any]) -> int:
    """Return the resolution answered in a form.

    The selector gives the number as text. It is stored as a number, so that the
    texts of the answers do not change it.
    """
    return int(user_input[CONF_OPTIONS_ENERGY_RESOLUTION])


def chosen_resolution(options: Mapping[str, Any]) -> str | None:
    """Return the chosen resolution as a form shows it, or None if not chosen."""
    resolution = energy_resolution(options)
    return None if resolution is None else str(resolution)


def issue_id(entry_id: str) -> str:
    """Return the id of the question about the display of the meter of an entry."""
    return f"{TRANSLATION_KEY}_{entry_id}"


@callback
def async_ask_about_resolution(
    hass: HomeAssistant, entry: ConfigEntry, meter_info: MeterInfo
) -> None:
    """Ask about the display of a meter set up before the question, where needed.

    Only where many meters have three decimals. The answer is stored as an option,
    and the user can change it there later.
    """
    question = issue_id(entry.entry_id)
    if (
        not has_energy_resolution(meter_info)
        or hass.config.country not in COUNTRIES_TO_ASK
        or energy_resolution(entry.options) is not None
    ):
        ir.async_delete_issue(hass, DOMAIN, question)
        return

    ir.async_create_issue(
        hass,
        DOMAIN,
        question,
        config_entry_id=entry.entry_id,
        data={"kind": TRANSLATION_KEY, "entry_id": entry.entry_id},
        is_fixable=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key=TRANSLATION_KEY,
        translation_placeholders={"meter": meter_info.name},
    )
