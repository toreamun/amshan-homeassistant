"""Tests of entity names, entity ids, icons and their translations."""

import json

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.amshan.sensor import LIVE_ENERGY_TYPES, SENSOR_TYPES
from homeassistant.core import HomeAssistant
from homeassistant.helpers import (
    area_registry as ar,
    device_registry as dr,
    entity_registry as er,
    typing as typing_helpers,
)

from . import (
    AIDON_HOURLY,
    COMPONENT,
    KAIFA_LONG,
    LANGUAGES,
    async_receive,
    async_setup_tcp_entry,
    translations,
)

# Undefined from Home Assistant 2026.12, where the alias UNDEFINED is deprecated
NAME_NOT_SET = (
    typing_helpers.Undefined
    if hasattr(typing_helpers, "Undefined")
    else typing_helpers.UNDEFINED
)

DESCRIPTIONS = {
    description.key: description
    for description in [*SENSOR_TYPES.values(), *LIVE_ENERGY_TYPES.values()]
}


@pytest.mark.parametrize("language", LANGUAGES)
def test_every_sensor_has_a_translated_name(language: str) -> None:
    """Each sensor is named by its translation key, in every language."""
    names = translations(language).get("entity", {}).get("sensor", {})
    assert names.keys() == DESCRIPTIONS.keys()
    for key, description in DESCRIPTIONS.items():
        assert description.translation_key == key
        assert description.name is NAME_NOT_SET
        assert names[key]["name"]
    # Two equal names could not be told apart
    assert len({name["name"] for name in names.values()}) == len(names)


def test_icons_are_in_icons_json() -> None:
    """Icons other than the default of the device class are in icons.json."""
    icons = json.loads((COMPONENT / "icons.json").read_text(encoding="utf-8"))
    assert all(description.icon is None for description in DESCRIPTIONS.values())
    assert {
        key: icon["default"] for key, icon in icons["entity"]["sensor"].items()
    } == {
        "active_power_export": "mdi:flash-outline",
        "active_power_export_l1": "mdi:flash-outline",
        "active_power_export_l2": "mdi:flash-outline",
        "active_power_export_l3": "mdi:flash-outline",
        "reactive_power_export": "mdi:flash-outline",
        "reactive_power_export_l1": "mdi:flash-outline",
        "reactive_power_export_l2": "mdi:flash-outline",
        "reactive_power_export_l3": "mdi:flash-outline",
        "voltage_l1": "mdi:alpha-v-box-outline",
        "voltage_l2": "mdi:alpha-v-box-outline",
        "voltage_l3": "mdi:alpha-v-box-outline",
        "active_power_import_total": "mdi:counter",
        "active_power_export_total": "mdi:counter",
        "reactive_power_import_total": "mdi:counter",
        "reactive_power_export_total": "mdi:counter",
        "active_energy_import_estimated": "mdi:counter",
        "active_energy_export_estimated": "mdi:counter",
    }


async def test_existing_entity_keeps_its_entity_id(
    hass: HomeAssistant,
    tcp_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    """An entity from an earlier version keeps its entity id, name and icon."""
    registered = entity_registry.async_get_or_create(
        "sensor",
        "amshan",
        "Kaifa-7359992890941742-voltage_l1",
        config_entry=tcp_entry,
        suggested_object_id="kaifa_voltage_l1",
        has_entity_name=False,
        original_name="Phase L1 voltage",
        original_icon="mdi:alpha-v-box-outline",
    )
    entity_registry.async_update_entity(
        registered.entity_id, name="My voltage", icon="mdi:home"
    )

    await async_receive(hass, tcp_entry, KAIFA_LONG)

    entry = entity_registry.async_get("sensor.kaifa_voltage_l1")
    assert entry is not None
    assert entry.unique_id == "Kaifa-7359992890941742-voltage_l1"
    assert entry.has_entity_name
    assert entry.translation_key == "voltage_l1"
    assert entry.original_icon is None
    assert (entry.name, entry.icon) == ("My voltage", "mdi:home")
    state = hass.states.get("sensor.kaifa_voltage_l1")
    assert state is not None
    assert state.state == "234.2"
    assert state.attributes["friendly_name"] == "Kaifa MA304H3E My voltage"


@pytest.mark.usefixtures("mock_meter_connection")
async def test_existing_entity_with_another_entity_id_is_named_in_the_language(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """An entity id the user changed is kept, and the old English name goes."""
    # Translations are loaded when the entry is set up
    hass.config.language = "nb"
    entry = await async_setup_tcp_entry(hass)
    registered = entity_registry.async_get_or_create(
        "sensor",
        "amshan",
        "Kaifa-7359992890941742-voltage_l1",
        config_entry=entry,
        suggested_object_id="kaifa_voltage_l1",
        has_entity_name=False,
        original_name="Phase L1 voltage",
    )
    entity_registry.async_update_entity(
        registered.entity_id, new_entity_id="sensor.my_voltage"
    )

    await async_receive(hass, entry, KAIFA_LONG)

    assert hass.states.get("sensor.kaifa_voltage_l1") is None
    state = hass.states.get("sensor.my_voltage")
    assert state is not None
    assert state.state == "234.2"
    assert state.attributes["friendly_name"] == "Kaifa MA304H3E Spenning fase L1"


async def test_existing_entity_with_a_compat_name_gets_the_device_name_first(
    hass: HomeAssistant,
    tcp_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    """A name kept from before entity names loses that, as Home Assistant decides.

    Home Assistant kept a name given before it moved to entity names, and that did
    not start with the device name, as the compat name, shown as it is. It clears
    the compat name when an entity gets an entity name, without logging.
    """
    registered = entity_registry.async_get_or_create(
        "sensor",
        "amshan",
        "Kaifa-7359992890941742-voltage_l1",
        config_entry=tcp_entry,
        suggested_object_id="kaifa_voltage_l1",
        has_entity_name=False,
        original_name="Phase L1 voltage",
    )
    # Only the private update sets a compat name
    entity_registry._async_update_entity(  # noqa: SLF001
        registered.entity_id, name="My voltage", compat_name="My voltage"
    )
    before = entity_registry.async_get(registered.entity_id)
    assert before is not None
    assert before.compat_name == "My voltage"

    await async_receive(hass, tcp_entry, KAIFA_LONG)

    entry = entity_registry.async_get("sensor.kaifa_voltage_l1")
    assert entry is not None
    assert entry.compat_name is None
    assert entry.name == "My voltage"
    state = hass.states.get("sensor.kaifa_voltage_l1")
    assert state is not None
    assert state.attributes["friendly_name"] == "Kaifa MA304H3E My voltage"


@pytest.mark.parametrize(
    ("language", "name"),
    [
        ("en", "Current phase L1"),
        ("nb", "Strøm fase L1"),
        ("nn", "Straum fase L1"),
        ("sv", "Fasström L1"),
        ("da", "Strøm fase L1"),
        # No German translation, so English
        ("de", "Current phase L1"),
    ],
)
@pytest.mark.usefixtures("mock_meter_connection")
async def test_new_entity_is_named_in_the_language_of_home_assistant(
    hass: HomeAssistant, language: str, name: str
) -> None:
    """A new entity is named in the language, but its entity id is not."""
    hass.config.language = language
    entry = await async_setup_tcp_entry(hass)

    await async_receive(hass, entry, KAIFA_LONG)

    state = hass.states.get("sensor.kaifa_current_l1")
    assert state is not None
    assert state.attributes["friendly_name"] == f"Kaifa MA304H3E {name}"


@pytest.mark.parametrize(
    ("language", "name"),
    [
        ("nb", "Akkumulert aktiv importenergi (timesavlesning) (A+) (Q1+Q4)"),
        # The name of the Swedish recommendation for the local interface
        ("sv", "Mätarställning aktiv energi uttag (A+) (Q1+Q4)"),
    ],
)
@pytest.mark.usefixtures("mock_meter_connection")
async def test_hourly_entity_is_named_in_the_language(
    hass: HomeAssistant, language: str, name: str
) -> None:
    """An hourly reading is named in the language too."""
    hass.config.language = language
    entry = await async_setup_tcp_entry(hass)

    await async_receive(hass, entry, AIDON_HOURLY)

    state = hass.states.get("sensor.aidon_active_power_import_total")
    assert state is not None
    assert state.attributes["friendly_name"] == f"Aidon {name}"


@pytest.mark.parametrize(
    ("language", "name"),
    [
        ("en", "Cumulative active import energy (live, estimated)"),
        ("nb", "Akkumulert aktiv importenergi (løpende, estimert)"),
        ("nn", "Akkumulert aktiv importenergi (løpande, estimert)"),
        ("sv", "Ackumulerad aktiv energi uttag (löpande, uppskattad)"),
    ],
)
@pytest.mark.usefixtures("mock_meter_connection")
async def test_live_energy_entity_is_named_as_cumulative(
    hass: HomeAssistant, language: str, name: str
) -> None:
    """The live energy is named as the same quantity as the hourly reading."""
    hass.config.language = language
    entry = await async_setup_tcp_entry(hass)

    await async_receive(hass, entry, KAIFA_LONG)

    state = hass.states.get("sensor.kaifa_active_energy_import_estimated")
    assert state is not None
    assert state.attributes["friendly_name"] == f"Kaifa MA304H3E {name}"


@pytest.mark.usefixtures("mock_meter_connection")
async def test_entry_added_again_gives_the_same_entity_ids(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """An entry removed and added again gives the same entity ids.

    History and statistics are kept by entity id. A meter without a meter id gets
    new unique ids in a new entry, so only the entity ids the integration sets
    can match.
    """
    entity_id = "sensor.aidon_active_power_import_total"
    first = await async_setup_tcp_entry(hass, entry_id="01JAMSHANTESTENTRY00000001")
    await async_receive(hass, first, AIDON_HOURLY)
    registered = entity_registry.async_get(entity_id)
    assert registered is not None
    assert await hass.config_entries.async_remove(first.entry_id)
    await hass.async_block_till_done()

    second = await async_setup_tcp_entry(hass, entry_id="01JAMSHANTESTENTRY00000002")
    await async_receive(hass, second, AIDON_HOURLY)

    entry = entity_registry.async_get(entity_id)
    assert entry is not None
    assert entry.config_entry_id == second.entry_id
    assert entry.unique_id != registered.unique_id


async def test_recreating_entity_ids_keeps_them(
    hass: HomeAssistant,
    tcp_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    device_registry: dr.DeviceRegistry,
    area_registry: ar.AreaRegistry,
) -> None:
    """Recreate entity IDs gives back the entity ids set, also in an area."""
    await async_receive(hass, tcp_entry, KAIFA_LONG)
    entry = entity_registry.async_get("sensor.kaifa_voltage_l1")
    assert entry is not None
    assert entry.device_id is not None
    device_registry.async_update_device(
        entry.device_id, area_id=area_registry.async_create("Stue").id
    )

    for registered in er.async_entries_for_config_entry(
        entity_registry, tcp_entry.entry_id
    ):
        assert (
            entity_registry.async_regenerate_entity_id(registered)
            == registered.entity_id
        )
