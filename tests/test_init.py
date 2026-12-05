"""Tests for config entry setup, migration and unload."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Generator
from importlib import metadata
from pathlib import Path
from unittest.mock import ANY, MagicMock, call, patch

import pytest
from homeassistant.components import mqtt
from homeassistant.components.mqtt import client as mqtt_client
from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry

from custom_components.amshan.const import (
    CONF_CONNECTION_CONFIG,
    CONF_CONNECTION_TYPE,
    CONF_MQTT_TOPICS,
    DOMAIN,
)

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


@pytest.fixture
def mqtt_client_available() -> Generator[None]:
    """Let the wait for the MQTT client succeed, without setting up MQTT."""
    with patch(
        "homeassistant.components.mqtt.async_wait_for_mqtt_client", return_value=True
    ):
        yield


async def _async_setup_mqtt_entry(hass: HomeAssistant, topics: str) -> MockConfigEntry:
    """Set up an MQTT config entry, without setting up MQTT itself."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data={
            CONF_CONNECTION_TYPE: "hass_mqtt",
            CONF_CONNECTION_CONFIG: {CONF_MQTT_TOPICS: topics},
        },
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


MQTT_NOT_AVAILABLE = (
    "MQTT is not available. Check that the MQTT integration is set up and enabled"
)


@pytest.mark.parametrize(
    "mqtt_entry_disabled_by",
    [
        pytest.param(None, id="no-mqtt-entry"),
        pytest.param(ConfigEntryDisabler.USER, id="mqtt-entry-disabled"),
    ],
)
async def test_mqtt_entry_retries_when_mqtt_is_not_available(
    hass: HomeAssistant, mqtt_entry_disabled_by: ConfigEntryDisabler | None
) -> None:
    """An MQTT entry waits for the MQTT client, and is set up again later."""
    if mqtt_entry_disabled_by:
        MockConfigEntry(domain="mqtt", disabled_by=mqtt_entry_disabled_by).add_to_hass(
            hass
        )
    with (
        patch(
            "homeassistant.components.mqtt.async_wait_for_mqtt_client",
            wraps=mqtt.async_wait_for_mqtt_client,
        ) as wait_for_client,
        patch("homeassistant.components.mqtt.client.async_subscribe") as subscribe,
    ):
        entry = await _async_setup_mqtt_entry(hass, "han/meter")

    wait_for_client.assert_awaited_once_with(hass)
    subscribe.assert_not_called()
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert entry.reason == MQTT_NOT_AVAILABLE


@pytest.mark.usefixtures("mqtt_client_available")
async def test_mqtt_entry_retries_when_subscribing_fails(hass: HomeAssistant) -> None:
    """An MQTT entry is set up again later when Home Assistant cannot subscribe."""
    with patch(
        "homeassistant.components.mqtt.client.async_subscribe",
        wraps=mqtt_client.async_subscribe,
    ) as subscribe:
        entry = await _async_setup_mqtt_entry(hass, "han/meter")

    # The error comes from Home Assistant, as MQTT is not set up even though the
    # wait for the client is patched to succeed. In use, the wait catches this.
    subscribe.assert_awaited_once()
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert entry.reason == MQTT_NOT_AVAILABLE


@pytest.mark.usefixtures("mqtt_client_available")
async def test_mqtt_entry_failed_subscription_unsubscribes(hass: HomeAssistant) -> None:
    """Topics already subscribed are unsubscribed when a later one fails."""
    unsubscribe = MagicMock()
    with patch(
        "homeassistant.components.mqtt.client.async_subscribe",
        side_effect=[unsubscribe, HomeAssistantError("MQTT is not enabled")],
    ) as subscribe:
        entry = await _async_setup_mqtt_entry(hass, "han/a, han/b")

    assert subscribe.await_count == 2
    unsubscribe.assert_called_once_with()
    assert entry.state is ConfigEntryState.SETUP_RETRY


@pytest.mark.usefixtures("mqtt_client_available")
async def test_mqtt_entry_subscribes_and_unsubscribes(hass: HomeAssistant) -> None:
    """An MQTT entry subscribes to each topic, and unsubscribes when unloaded."""
    unsubscribers = [MagicMock(), MagicMock()]
    with patch(
        "homeassistant.components.mqtt.client.async_subscribe",
        side_effect=unsubscribers,
    ) as subscribe:
        entry = await _async_setup_mqtt_entry(hass, "han/a, han/b")

    assert entry.state is ConfigEntryState.LOADED
    assert subscribe.await_count == 2
    subscribe.assert_has_awaits(
        [
            call(hass, "han/a", ANY, 1, encoding=None),
            call(hass, "han/b", ANY, 1, encoding=None),
        ],
        any_order=True,
    )
    for unsubscribe in unsubscribers:
        unsubscribe.assert_not_called()

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    for unsubscribe in unsubscribers:
        unsubscribe.assert_called_once_with()
