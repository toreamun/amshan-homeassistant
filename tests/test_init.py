"""Tests for config entry setup, migration and unload."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from importlib import metadata
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry

from custom_components.amshan.const import CONF_CONNECTION_CONFIG, DOMAIN

from . import assert_no_errors, async_receive, tcp_data


@pytest.mark.parametrize(
    ("version", "data", "unique_id"),
    [
        # Version 1 had flat connection data and hourly energy sensors
        pytest.param(
            1,
            lambda: tcp_data()[CONF_CONNECTION_CONFIG],
            "kaifa-meter-123-energy_hour",
            id="v1",
        ),
        pytest.param(2, tcp_data, "kaifa-meter-123-active_power_import", id="v2"),
    ],
)
@pytest.mark.usefixtures("mock_meter_connection")
async def test_old_entry_is_not_migrated(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    caplog: pytest.LogCaptureFixture,
    version: int,
    data: Callable[[], dict],
    unique_id: str,
) -> None:
    """Entries from before version 3 are left as they are, with advice in the log."""
    entry = MockConfigEntry(domain=DOMAIN, version=version, data=data())
    entry.add_to_hass(hass)
    entity = entity_registry.async_get_or_create(
        "sensor", DOMAIN, unique_id, config_entry=entry, suggested_object_id="old"
    )

    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.MIGRATION_ERROR
    assert entry.version == version
    assert entry.data == data()
    assert entity_registry.async_get(entity.entity_id) == entity
    assert _integration_errors(caplog) == [
        "The configuration entry Mock Title has config version "
        f"{version}, created before release 2022.2 of the integration, and can no "
        "longer be migrated. Please remove the integration and add it again."
    ]


@pytest.mark.usefixtures("mock_meter_connection")
async def test_newer_major_version_is_not_loaded(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Home Assistant refuses an entry from a newer config version."""
    entry = MockConfigEntry(domain=DOMAIN, version=4, data=tcp_data())
    entry.add_to_hass(hass)

    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.MIGRATION_ERROR
    assert _integration_errors(caplog) == []


def _integration_errors(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == "custom_components.amshan" and r.levelno == logging.ERROR
    ]


@pytest.mark.usefixtures("mock_meter_connection")
async def test_newer_minor_version_is_loaded(hass: HomeAssistant) -> None:
    """An entry with config version 3 and another minor version loads."""
    entry = MockConfigEntry(domain=DOMAIN, version=3, minor_version=2, data=tcp_data())
    entry.add_to_hass(hass)

    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED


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
