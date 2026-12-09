"""Tests of entity names, entity ids, icons and their translations."""

import json
from pathlib import Path

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.amshan.sensor import SENSOR_TYPES
from homeassistant.core import HomeAssistant
from homeassistant.helpers import (
    area_registry as ar,
    device_registry as dr,
    entity_registry as er,
)

from . import AIDON_HOURLY, async_receive, async_setup_tcp_entry

COMPONENT = Path(__file__).parents[1] / "custom_components/amshan"
LANGUAGES = ["en", "nb", "nn", "sv"]
KAIFA_LONG = "issue055_kaifa_hdlc_15.hex"


def _translations(language: str) -> dict:
    return json.loads(
        (COMPONENT / "translations" / f"{language}.json").read_text(encoding="utf-8")
    )


@pytest.mark.xfail(reason="Sensors are named in code", strict=True)
@pytest.mark.parametrize("language", LANGUAGES)
def test_every_sensor_has_a_translated_name(language: str) -> None:
    """Each sensor is named by its translation key, in every language."""
    names = _translations(language).get("entity", {}).get("sensor", {})
    for key, description in SENSOR_TYPES.items():
        assert description.translation_key == key
        assert description.name is None
        assert names[key]["name"]


@pytest.mark.xfail(reason="Icons are set in code", strict=True)
def test_icons_are_in_icons_json() -> None:
    """Icons other than the default of the device class are in icons.json."""
    icons = json.loads((COMPONENT / "icons.json").read_text(encoding="utf-8"))
    for key, description in SENSOR_TYPES.items():
        assert description.icon is None
        default = icons["entity"]["sensor"].get(key, {}).get("default")
        assert default is None or default.startswith("mdi:")


async def test_existing_entity_keeps_its_entity_id(
    hass: HomeAssistant,
    tcp_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    """An entity from an earlier version keeps its entity id."""
    entity_registry.async_get_or_create(
        "sensor",
        "amshan",
        "Kaifa-7359992890941742-voltage_l1",
        config_entry=tcp_entry,
        suggested_object_id="kaifa_voltage_l1",
    )

    await async_receive(hass, tcp_entry, KAIFA_LONG)

    entity_id = entity_registry.async_get_entity_id(
        "sensor", "amshan", "Kaifa-7359992890941742-voltage_l1"
    )
    assert entity_id == "sensor.kaifa_voltage_l1"
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == "234.2"


@pytest.mark.parametrize(
    ("language", "name"),
    [
        ("en", "Kaifa MA304H3E Active power import (Q1+Q4)"),
        pytest.param(
            "nb",
            "Kaifa MA304H3E Aktiv effekt import (Q1+Q4)",
            marks=pytest.mark.xfail(reason="Sensors are named in code", strict=True),
        ),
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

    state = hass.states.get("sensor.kaifa_active_power_import")
    assert state is not None
    assert state.attributes["friendly_name"] == name


@pytest.mark.usefixtures("mock_meter_connection")
async def test_entry_added_again_gives_the_same_entity_ids(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """History and statistics go on when an entry is removed and added again.

    They are kept by entity id. A meter without a meter id gets new unique ids in
    a new entry, so only the entity ids the integration sets can match.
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
