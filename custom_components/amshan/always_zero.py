"""Sensors of values that a meter does not measure, and always sends as 0.

In an IT network, the meter has three phases and no neutral. Some Kaifa meters for it
do not measure all values of phase L2. Their list has a place for the values, so 0 is
sent, which looks like a dead phase.
"""

import re
from typing import TYPE_CHECKING

from han import obis_map

from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er, issue_registry as ir

from .const import CONF_ALWAYS_ZERO_HANDLED, DOMAIN

if TYPE_CHECKING:
    from collections.abc import Iterable

    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

    from . import MeterInfo

# The list version of the specification that says which values are always 0
KAIFA_LIST_VERSION = "KFM_001"

# By the meter type, and not by the value: the current of a phase is often 0 when
# nothing uses it
ALWAYS_ZERO_BY_KAIFA_TYPE = {
    "MA304H3E": frozenset({obis_map.FIELD_VOLTAGE_L2}),
    "MA304T3": frozenset({obis_map.FIELD_VOLTAGE_L2, obis_map.FIELD_CURRENT_L2}),
}

# A sensor disabled with its device or entry is enabled again together with it
NOT_DISABLED_BY_ITSELF = frozenset(
    {
        None,
        er.RegistryEntryDisabler.CONFIG_ENTRY,
        er.RegistryEntryDisabler.DEVICE,
    }
)

MARKDOWN_CHARACTERS = re.compile(r"[\\`*_\[\]<>~&]")


def always_zero_measures(meter_info: MeterInfo) -> frozenset[str]:
    """Return the measures that the meter always sends as 0."""
    if (
        meter_info.manufacturer != "Kaifa"
        or meter_info.list_version_id != KAIFA_LIST_VERSION
        or meter_info.type is None
    ):
        return frozenset()
    return ALWAYS_ZERO_BY_KAIFA_TYPE.get(meter_info.type, frozenset())


def issue_id(entry_id: str) -> str:
    """Return the id of the question about the sensors of an entry."""
    return f"always_zero_{entry_id}"


def registered_sensors(
    hass: HomeAssistant, entry_id: str, measures: Iterable[str]
) -> list[er.RegistryEntry]:
    """Return the registered sensors of the measures, whatever their entity ids are."""
    # As made by MeterInfo.sensor_unique_id
    endings = tuple(f"-{measure}" for measure in measures)
    return [
        registered
        for registered in er.async_entries_for_config_entry(
            er.async_get(hass), entry_id
        )
        if registered.unique_id.endswith(endings)
    ]


def describe(sensors: Iterable[er.RegistryEntry]) -> str:
    """Return the names and entity ids of the sensors, to show to the user."""
    return ", ".join(sorted(_describe(sensor) for sensor in sensors))


def _describe(sensor: er.RegistryEntry) -> str:
    name = sensor.name or sensor.original_name
    if not name:
        return sensor.entity_id

    # The user can have given any name, and the question is shown as Markdown
    name_as_written = MARKDOWN_CHARACTERS.sub(r"\\\g<0>", name)
    return f"{name_as_written} ({sensor.entity_id})"


@callback
def async_ask_about_sensors(
    hass: HomeAssistant, entry: ConfigEntry, meter_info: MeterInfo
) -> None:
    """Ask whether to disable sensors that an earlier version has enabled.

    Call it before the sensors are added, as new ones are added disabled. The user is
    asked once. One who enables such a sensor later wants it.
    """
    if entry.data.get(CONF_ALWAYS_ZERO_HANDLED):
        return

    measures = always_zero_measures(meter_info)
    sensors = registered_sensors(hass, entry.entry_id, measures)
    enabled = [sensor for sensor in sensors if not sensor.disabled]
    if enabled:
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id(entry.entry_id),
            config_entry_id=entry.entry_id,
            data={
                "entry_id": entry.entry_id,
                "meter": meter_info.name,
                "measures": ",".join(sorted(measures)),
            },
            is_fixable=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="always_zero",
            translation_placeholders={
                "meter": meter_info.name,
                "sensors": describe(enabled),
            },
        )
        return

    ir.async_delete_issue(hass, DOMAIN, issue_id(entry.entry_id))
    # A sensor disabled with its device comes back with it, and one from a deleted
    # entry is restored as it was. They are looked at again the next time.
    if all(
        sensor.disabled_by is not er.RegistryEntryDisabler.DEVICE for sensor in sensors
    ) and not _is_to_be_restored(hass, entry, meter_info, measures):
        async_set_handled(hass, entry)


def _is_to_be_restored(
    hass: HomeAssistant,
    entry: ConfigEntry,
    meter_info: MeterInfo,
    measures: Iterable[str],
) -> bool:
    """Return whether a sensor of a deleted entry of the meter will be enabled.

    Only for a meter with a meter id: the unique ids of a meter without one have the
    id of the entry, which a deleted entry does not share.
    """
    if not meter_info.meter_id:
        return False

    # The entry id is not part of the unique id of a meter with a meter id
    unique_ids = {
        meter_info.sensor_unique_id(measure, entry.entry_id) for measure in measures
    }
    return any(
        deleted.platform == DOMAIN
        and deleted.disabled_by in NOT_DISABLED_BY_ITSELF
        and deleted.unique_id in unique_ids
        for deleted in er.async_get(hass).deleted_entities.values()
    )


@callback
def async_set_handled(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remember not to ask again. Changing the data does not reload the entry."""
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_ALWAYS_ZERO_HANDLED: True}
    )
