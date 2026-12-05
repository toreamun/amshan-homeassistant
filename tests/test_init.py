"""Tests for config entry setup, migration and unload."""

from __future__ import annotations

import json
from importlib import metadata
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from han import obis_map
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry

from custom_components.amshan.const import CONF_CONNECTION_CONFIG, DOMAIN

from . import assert_no_errors, async_receive, tcp_data

MIGRATION_HANDLER_MISSING = pytest.mark.xfail(
    raises=AssertionError,
    strict=True,
    reason=(
        "Home Assistant calls async_migrate_entry, but the migration is named "
        "async_migrate_config_entry, sets the version directly and has "
        "CFG_VERSION_3 = 1"
    ),
)


@MIGRATION_HANDLER_MISSING
@pytest.mark.usefixtures("mock_meter_connection")
async def test_migrate_from_v1(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """Version 1 entries get nested connection data and renamed unique ids."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=1,
        data=tcp_data()[CONF_CONNECTION_CONFIG],
    )
    entry.add_to_hass(hass)
    entity = entity_registry.async_get_or_create(
        "sensor", DOMAIN, "kaifa-meter-123-energy_hour", config_entry=entry
    )

    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.version == 3
    assert entry.data == tcp_data()
    assert entity_registry.async_get(entity.entity_id).unique_id == (
        "kaifa-meter-123-energy_total"
    )


@MIGRATION_HANDLER_MISSING
@pytest.mark.usefixtures("mock_meter_connection")
async def test_migrate_from_v2(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """Version 2 entries get entity ids based on manufacturer and measure."""
    entry = MockConfigEntry(domain=DOMAIN, version=2, data=tcp_data())
    entry.add_to_hass(hass)
    entity = entity_registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"kaifa-meter-123-{obis_map.FIELD_ACTIVE_POWER_IMPORT}",
        config_entry=entry,
        suggested_object_id="old_name",
    )

    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.version == 3
    assert entry.data == tcp_data()
    migrated = entity_registry.async_get_entity_id("sensor", DOMAIN, entity.unique_id)
    assert migrated == f"sensor.kaifa_{obis_map.FIELD_ACTIVE_POWER_IMPORT}"


async def test_unload_closes_connection(
    hass: HomeAssistant, tcp_entry: MockConfigEntry, mock_meter_connection: MagicMock
) -> None:
    """Unloading the entry closes the meter connection."""
    mock_meter_connection.connect_loop.assert_awaited_once()

    assert await hass.config_entries.async_unload(tcp_entry.entry_id)
    await hass.async_block_till_done()

    assert tcp_entry.state is ConfigEntryState.NOT_LOADED
    mock_meter_connection.close.assert_called_once()


async def test_reload_keeps_entities(
    hass: HomeAssistant,
    tcp_entry: MockConfigEntry,
    mock_meter_connection: MagicMock,
    entity_registry: er.EntityRegistry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Reloading reconnects and gives the same entities."""
    await async_receive(hass, tcp_entry, "issue055_kaifa_hdlc_15.hex")
    entity_ids = set(entity_registry.entities)

    assert await hass.config_entries.async_reload(tcp_entry.entry_id)
    await hass.async_block_till_done()
    await async_receive(hass, tcp_entry, "issue055_kaifa_hdlc_15.hex")

    assert tcp_entry.state is ConfigEntryState.LOADED
    assert set(entity_registry.entities) == entity_ids
    states = {x: hass.states.get(x).state for x in entity_ids}
    assert "unavailable" not in states.values()
    assert states["sensor.kaifa_active_power_import"] == "5419"
    assert states["sensor.kaifa_voltage_l1"] == "234.2"
    mock_meter_connection.close.assert_called_once()
    assert mock_meter_connection.connect_loop.await_count == 2
    assert_no_errors(caplog)


def test_manifest_requirement_is_installed() -> None:
    """Tests run with the amshan version the manifest requires."""
    manifest = Path(__file__).parents[1] / "custom_components/amshan/manifest.json"
    requirements = json.loads(manifest.read_text(encoding="utf-8"))["requirements"]
    assert requirements == [f"amshan[serial]=={metadata.version('amshan')}"]
