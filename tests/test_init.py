"""Tests for config entry setup, migration and unload."""

import asyncio
from collections.abc import Callable, Generator
from importlib import metadata
import json
import logging
import os
from pathlib import Path
import sys
from typing import Any
from unittest.mock import ANY, MagicMock, call, patch

from han.serial_connection_factory import create_serial_message_connection
import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_mqtt_message
from pytest_homeassistant.typing import MqttMockHAClient

from custom_components.amshan.const import (
    CONF_CONNECTION_CONFIG,
    CONF_CONNECTION_TYPE,
    CONF_MQTT_TOPICS,
    CONF_SERIAL_PORT,
    DOMAIN,
)
from custom_components.amshan.meter_mqtt import async_setup_meter_mqtt_subscriptions
from custom_components.amshan.reading_counts import ReadingCounts
from custom_components.amshan.sensor import MeterMeasureProcessor
import homeassistant
from homeassistant.components import mqtt
from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers import entity_registry as er

from . import (
    AIDON_HOURLY,
    COMPONENT,
    KAIFA_LONG,
    KAIFA_SHORT,
    SERIAL_CONFIG,
    assert_no_errors,
    assert_translated_reason,
    async_receive,
    async_setup_mqtt_entry,
    async_setup_tcp_entry,
    frames,
    read_fixture_bytes,
    tcp_data,
)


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
    advice = (
        f"The configuration entry has config version {version}, created before "
        "release 2022.2 of the integration, and can no longer be migrated. "
        "Delete the entry, and add the meter again"
    )
    # Logged by Home Assistant, and shown translated on the integration card
    assert entry.reason == advice
    assert_translated_reason(entry, "config_version_too_old", {"version": str(version)})
    assert f"Error migrating entry Mock Title for {DOMAIN}: {advice}" in caplog.text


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
    # Closed, and then waited for, as a serial port is locked until it is closed
    assert [name for name, _, _ in mock_meter_connection.mock_calls][-2:] == [
        "close",
        "wait_closed",
    ]
    mock_meter_connection.close.assert_called_once_with()
    mock_meter_connection.wait_closed.assert_awaited_once_with()


async def test_failed_platform_unload_keeps_connection(
    hass: HomeAssistant, tcp_entry: MockConfigEntry, mock_meter_connection: MagicMock
) -> None:
    """The connection stays open when the sensor platform fails to unload."""
    with patch(
        "homeassistant.config_entries.ConfigEntries.async_forward_entry_unload",
        return_value=False,
    ):
        assert not await hass.config_entries.async_unload(tcp_entry.entry_id)
        await hass.async_block_till_done()

    assert tcp_entry.state is ConfigEntryState.FAILED_UNLOAD
    mock_meter_connection.close.assert_not_called()


async def test_readings_are_used_after_a_failed_unload(
    hass: HomeAssistant, tcp_entry: MockConfigEntry
) -> None:
    """The connection is kept, and so are the readings that come on it."""
    with patch(
        "homeassistant.config_entries.ConfigEntries.async_forward_entry_unload",
        return_value=False,
    ):
        assert not await hass.config_entries.async_unload(tcp_entry.entry_id)
    assert tcp_entry.state is ConfigEntryState.FAILED_UNLOAD

    await async_receive(hass, tcp_entry, AIDON_HOURLY)

    assert hass.states.async_all("sensor")


async def test_reading_while_unloading_adds_no_sensors(
    hass: HomeAssistant, tcp_entry: MockConfigEntry, caplog: pytest.LogCaptureFixture
) -> None:
    """A reading that comes after the sensors are removed does not add them again.

    Nothing would remove them, and they would be in the way of those of a reload.
    """
    unload_platforms = hass.config_entries.async_unload_platforms_or_raise

    async def unload_and_receive(*args: Any) -> None:
        await unload_platforms(*args)
        await async_receive(hass, tcp_entry, AIDON_HOURLY)

    with patch.object(
        hass.config_entries, "async_unload_platforms_or_raise", unload_and_receive
    ):
        assert await hass.config_entries.async_unload(tcp_entry.entry_id)
    assert not hass.states.async_all("sensor")

    assert await hass.config_entries.async_setup(tcp_entry.entry_id)
    await async_receive(hass, tcp_entry, AIDON_HOURLY)

    assert hass.states.async_all("sensor")
    assert_no_errors(caplog)


async def test_unload_does_not_wait_for_ever_on_the_connection(
    hass: HomeAssistant,
    tcp_entry: MockConfigEntry,
    mock_meter_connection: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Unloading ends, with a warning, when the connection does not close."""
    mock_meter_connection.wait_closed.side_effect = asyncio.Event().wait

    with patch("custom_components.amshan.CONNECTION_CLOSE_TIMEOUT", 0.01):
        assert await hass.config_entries.async_unload(tcp_entry.entry_id)
        await hass.async_block_till_done()

    assert tcp_entry.state is ConfigEntryState.NOT_LOADED
    assert [
        record.getMessage()
        for record in caplog.records
        if record.name == "custom_components.amshan"
        and record.levelno == logging.WARNING
    ] == [
        (
            "The meter connection did not close within 0.01 seconds. A serial port "
            "may stay locked for a while, and connecting is retried until it is free"
        )
    ]


async def test_unload_ends_the_connect_loop(
    hass: HomeAssistant, mock_meter_connection: MagicMock
) -> None:
    """The task connecting to the meter ends with the entry.

    The mocked close() does not end connect_loop, so it ends here only because Home
    Assistant cancels the task.
    """
    ended = asyncio.Event()

    async def connect_loop() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            ended.set()

    mock_meter_connection.connect_loop.side_effect = connect_loop
    entry = await async_setup_tcp_entry(hass)

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert ended.is_set()


async def test_stopping_home_assistant_ends_the_connect_loop(
    hass: HomeAssistant, mock_meter_connection: MagicMock
) -> None:
    """Home Assistant cancels the task connecting to the meter when it stops."""
    ended = asyncio.Event()

    async def connect_loop() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            ended.set()

    mock_meter_connection.connect_loop.side_effect = connect_loop
    await async_setup_tcp_entry(hass)

    await hass.async_stop(force=True)

    assert ended.is_set()


async def test_unload_after_stop_waits_for_the_connection(
    hass: HomeAssistant,
    tcp_entry: MockConfigEntry,
    mock_meter_connection: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Unloading after the stop event closes and waits for the connection.

    A listener for the stop event must not close the connection, or a later unload
    would not wait for it.
    """
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()

    assert await hass.config_entries.async_unload(tcp_entry.entry_id)
    await hass.async_block_till_done()

    mock_meter_connection.close.assert_called_once_with()
    mock_meter_connection.wait_closed.assert_awaited_once_with()
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR] == []


async def test_failed_setup_closes_the_connection(
    hass: HomeAssistant, mock_meter_connection: MagicMock
) -> None:
    """A setup that fails after the receiver is set up closes the connection."""
    ended = asyncio.Event()

    async def connect_loop() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            ended.set()

    mock_meter_connection.connect_loop.side_effect = connect_loop
    with patch.object(
        hass.config_entries,
        "async_forward_entry_setups",
        side_effect=RuntimeError("Sensor platform failed"),
    ):
        entry = MockConfigEntry(domain=DOMAIN, version=3, data=tcp_data())
        entry.add_to_hass(hass)
        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR
    mock_meter_connection.close.assert_called_once_with()
    mock_meter_connection.wait_closed.assert_awaited_once_with()
    assert ended.is_set()

    # No stop listener is left to close the connection again
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    mock_meter_connection.close.assert_called_once_with()


async def test_failed_setup_keeps_its_error_when_closing_fails(
    hass: HomeAssistant,
    mock_meter_connection: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An error closing the connection does not hide why the setup failed."""
    mock_meter_connection.close.side_effect = RuntimeError("Close failed")
    with patch.object(
        hass.config_entries,
        "async_forward_entry_setups",
        side_effect=ConfigEntryNotReady("Not ready"),
    ):
        entry = MockConfigEntry(domain=DOMAIN, version=3, data=tcp_data())
        entry.add_to_hass(hass)
        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    # Tried again later, as the error of the setup asked for
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert "Error closing the meter connection after a failed setup" in caplog.text


async def test_unload_fails_when_closing_the_connection_fails(
    hass: HomeAssistant, tcp_entry: MockConfigEntry, mock_meter_connection: MagicMock
) -> None:
    """An error closing the connection is shown as a failed unload."""
    mock_meter_connection.close.side_effect = RuntimeError("Close failed")

    assert not await hass.config_entries.async_unload(tcp_entry.entry_id)
    await hass.async_block_till_done()

    assert tcp_entry.state is ConfigEntryState.FAILED_UNLOAD


async def test_error_ending_the_connect_loop_is_logged(
    hass: HomeAssistant,
    mock_meter_connection: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An error that ends the task connecting to the meter is logged at once."""
    mock_meter_connection.connect_loop.side_effect = RuntimeError("Back-off failed")

    entry = await async_setup_tcp_entry(hass)
    await hass.async_block_till_done()

    assert [
        (record.levelno, record.getMessage())
        for record in caplog.records
        if record.name == "custom_components.amshan"
        and record.levelno >= logging.WARNING
    ] == [
        (
            logging.ERROR,
            (
                f"Task {DOMAIN} connection {entry.title} ended with an error: "
                "Back-off failed"
            ),
        )
    ]


@pytest.mark.usefixtures("mock_meter_connection")
async def test_error_ending_the_processing_loop_is_logged(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """An error that ends the task processing the readings is logged at once."""
    with patch.object(
        MeterMeasureProcessor,
        "_async_process_measures",
        side_effect=RuntimeError("Processing failed"),
    ):
        entry = await async_setup_tcp_entry(hass)
        await hass.async_block_till_done()

    assert (
        f"Task {DOMAIN} readings {entry.title} ended with an error: Processing failed"
        in [
            record.getMessage()
            for record in caplog.records
            if record.levelno == logging.ERROR
        ]
    )


async def test_processing_loop_lets_a_cancel_through(
    hass: HomeAssistant, tcp_entry: MockConfigEntry
) -> None:
    """The loop processing the readings ends as cancelled when it is cancelled."""
    processor = MeterMeasureProcessor(hass, tcp_entry, asyncio.Queue(), MagicMock())
    task = asyncio.create_task(processor.async_process_measures_loop())
    await asyncio.sleep(0)

    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task


async def test_reload_keeps_entities(
    hass: HomeAssistant,
    tcp_entry: MockConfigEntry,
    mock_meter_connection: MagicMock,
    entity_registry: er.EntityRegistry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Reloading reconnects and gives the same entities."""
    await async_receive(hass, tcp_entry, KAIFA_LONG)
    entities = entity_registry.entities
    entity_ids = set(entities)

    assert await hass.config_entries.async_reload(tcp_entry.entry_id)
    await hass.async_block_till_done()
    await async_receive(hass, tcp_entry, KAIFA_LONG)

    assert tcp_entry.state is ConfigEntryState.LOADED
    assert set(entity_registry.entities) == entity_ids
    enabled = [x for x in entity_ids if not entities[x].disabled]
    states = {x: hass.states.get(x).state for x in enabled}
    assert "unavailable" not in states.values()
    assert states["sensor.kaifa_active_power_import"] == "5419"
    assert states["sensor.kaifa_voltage_l1"] == "234.2"
    mock_meter_connection.close.assert_called_once()
    assert mock_meter_connection.connect_loop.await_count == 2
    assert_no_errors(caplog)


def _manifest() -> dict[str, Any]:
    """Return the manifest of the integration."""
    path = COMPONENT / "manifest.json"
    manifest: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return manifest


def test_manifest_requirement_is_installed() -> None:
    """Tests run with the amshan version the manifest requires."""
    requirements = _manifest()["requirements"]
    assert requirements == [f"amshan[serialx]=={metadata.version('amshan')}"]


def test_manifest_names_the_loggers_of_its_libraries() -> None:
    """The manifest names the loggers of the amshan library, han, and of serialx."""
    assert _manifest()["loggers"] == ["han", "serialx"]


def test_manifest_depends_on_usb() -> None:
    """The port selector lists the ports through usb, so usb is set up first."""
    assert "usb" in _manifest()["dependencies"]


def test_manifest_integration_type_is_device() -> None:
    """Each entry is one meter, so the integration is a device integration."""
    assert _manifest()["integration_type"] == "device"


def test_marketplace_shows_the_name_of_the_integration() -> None:
    """The Marketplace shows the integration by the name it has in Home Assistant."""
    hacs = json.loads((COMPONENT.parents[1] / "hacs.json").read_text(encoding="utf-8"))

    assert hacs["name"] == _manifest()["name"]


def test_manifest_categories_and_connectivity_are_known() -> None:
    """The manifest uses categories and connectivity Home Assistant knows."""
    manifest = _manifest()
    generated = Path(homeassistant.__file__).parent / "generated"
    categories = {
        f"{category['slug']}.{subcategory['slug']}"
        for category in json.loads(
            (generated / "integration_categories.json").read_text(encoding="utf-8")
        )
        for subcategory in category.get("subcategories", [])
    }
    connectivity = {
        value["slug"]
        for value in json.loads(
            (generated / "integration_connectivity.json").read_text(encoding="utf-8")
        )
    }

    assert manifest.get("categories") == ["energy.meters_monitoring"]
    assert set(manifest["categories"]) <= categories
    assert manifest.get("connectivity") == ["serial", "network", "mqtt", "esphome"]
    assert set(manifest["connectivity"]) <= connectivity


@pytest.fixture
def mqtt_client_available() -> Generator[None]:
    """Let the wait for the MQTT client succeed, without setting up MQTT."""
    with patch(
        "homeassistant.components.mqtt.async_wait_for_mqtt_client", return_value=True
    ):
        yield


MQTT_NOT_AVAILABLE = (
    "MQTT is not available. Check that the MQTT integration is set up and "
    "enabled. Home Assistant tries again"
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
        patch("homeassistant.components.mqtt.async_subscribe") as subscribe,
    ):
        entry = await async_setup_mqtt_entry(hass, "han/meter")

    wait_for_client.assert_awaited_once_with(hass)
    subscribe.assert_not_called()
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert entry.reason == MQTT_NOT_AVAILABLE
    assert_translated_reason(entry, "mqtt_not_available")


@pytest.mark.usefixtures("mqtt_client_available")
async def test_mqtt_entry_retries_when_subscribing_fails(hass: HomeAssistant) -> None:
    """An MQTT entry is set up again later when Home Assistant cannot subscribe."""
    with patch(
        "homeassistant.components.mqtt.async_subscribe",
        wraps=mqtt.async_subscribe,
    ) as subscribe:
        entry = await async_setup_mqtt_entry(hass, "han/meter")

    # The error comes from Home Assistant, as MQTT is not set up even though the
    # wait for the client is patched to succeed. In use, the wait catches this.
    subscribe.assert_awaited_once()
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert entry.reason == MQTT_NOT_AVAILABLE
    assert_translated_reason(entry, "mqtt_not_available")


@pytest.mark.usefixtures("mqtt_client_available")
async def test_mqtt_entry_failed_subscription_unsubscribes(hass: HomeAssistant) -> None:
    """Topics already subscribed are unsubscribed when a later one fails."""
    unsubscribe = MagicMock()
    with patch(
        "homeassistant.components.mqtt.async_subscribe",
        side_effect=[unsubscribe, HomeAssistantError("MQTT is not enabled")],
    ) as subscribe:
        entry = await async_setup_mqtt_entry(hass, "han/a, han/b")

    assert subscribe.await_count == 2
    unsubscribe.assert_called_once_with()
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_mqtt_entry_subscribes_to_each_topic_once_in_order(
    hass: HomeAssistant, mqtt_mock: MqttMockHAClient
) -> None:
    """Each topic is subscribed once, in the order entered.

    Entries from older versions can have a topic more than once.
    """
    entry = await async_setup_mqtt_entry(hass, "han/b, ,han/a,han/b")

    assert entry.state is ConfigEntryState.LOADED
    assert [
        c.args[0]
        for c in mqtt_mock.async_subscribe.call_args_list
        if c.args[0].startswith("han/")
    ] == ["han/b", "han/a"]


async def test_mqtt_entry_without_topics_is_not_set_up(
    hass: HomeAssistant, mqtt_mock: MqttMockHAClient, caplog: pytest.LogCaptureFixture
) -> None:
    """An entry without an MQTT topic fails to set up, and is not loaded without one."""
    entry = await async_setup_mqtt_entry(hass, " , ")

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert "The entry has no MQTT topic" in caplog.text
    assert_translated_reason(entry, "mqtt_no_topic")

    # Before, the empty topic was subscribed to
    assert not [
        c for c in mqtt_mock.async_subscribe.call_args_list if not c.args[0].strip()
    ]


@pytest.mark.usefixtures("mqtt_client_available")
async def test_mqtt_entry_unsubscribes_when_subscribing_fails_otherwise(
    hass: HomeAssistant,
) -> None:
    """Topics already subscribed are unsubscribed also on another error.

    Home Assistant raises only a HomeAssistantError today; this guards against
    another error leaving subscriptions behind.
    """
    unsubscribe = MagicMock()
    with patch(
        "homeassistant.components.mqtt.async_subscribe",
        side_effect=[unsubscribe, RuntimeError("Unexpected")],
    ):
        entry = await async_setup_mqtt_entry(hass, "han/a, han/b")

    unsubscribe.assert_called_once_with()
    assert entry.state is ConfigEntryState.SETUP_ERROR


@pytest.mark.usefixtures("mqtt_client_available")
async def test_mqtt_subscribing_cancelled_unsubscribes(hass: HomeAssistant) -> None:
    """Topics already subscribed are unsubscribed when subscribing is cancelled."""
    unsubscribe = MagicMock()
    with (
        patch(
            "homeassistant.components.mqtt.async_subscribe",
            side_effect=[unsubscribe, asyncio.CancelledError()],
        ),
        pytest.raises(asyncio.CancelledError),
    ):
        await async_setup_meter_mqtt_subscriptions(
            hass,
            {CONF_MQTT_TOPICS: "han/a, han/b"},
            asyncio.Queue(),
            ReadingCounts(),
        )

    unsubscribe.assert_called_once_with()


@pytest.mark.usefixtures("mqtt_client_available")
async def test_mqtt_entry_failing_unsubscribe_keeps_the_error_of_subscribing(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """An unsubscribe that fails is logged, and the others are still unsubscribed."""
    failing = MagicMock(side_effect=HomeAssistantError("Already unsubscribed"))
    unsubscribe = MagicMock()
    with patch(
        "homeassistant.components.mqtt.async_subscribe",
        side_effect=[failing, unsubscribe, HomeAssistantError("MQTT is not enabled")],
    ):
        entry = await async_setup_mqtt_entry(hass, "han/a, han/b, han/c")

    unsubscribe.assert_called_once_with()
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert "Error unsubscribing from an MQTT topic" in caplog.text


@pytest.mark.usefixtures("mqtt_client_available")
async def test_mqtt_unsubscribe_goes_on_after_a_failing_topic(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Unsubscribing goes on with the other topics when one fails."""
    failing = MagicMock(side_effect=HomeAssistantError("Already unsubscribed"))
    unsubscribe = MagicMock()
    with patch(
        "homeassistant.components.mqtt.async_subscribe",
        side_effect=[failing, unsubscribe],
    ):
        unsubscribe_all = await async_setup_meter_mqtt_subscriptions(
            hass,
            {CONF_MQTT_TOPICS: "han/a, han/b"},
            asyncio.Queue(),
            ReadingCounts(),
        )

    unsubscribe_all()

    unsubscribe.assert_called_once_with()
    assert "Error unsubscribing from an MQTT topic" in caplog.text


async def test_mqtt_entry_subscribes_and_unsubscribes(
    hass: HomeAssistant, mqtt_mock: MqttMockHAClient
) -> None:
    """An MQTT entry subscribes to each topic, and unsubscribes when unloaded."""
    entry = await async_setup_mqtt_entry(hass, "han/a, han/b")

    assert entry.state is ConfigEntryState.LOADED

    # MQTT subscribes to its own discovery topics too
    calls = [
        c
        for c in mqtt_mock.async_subscribe.call_args_list
        if c.args[0].startswith("han/")
    ]
    assert len(calls) == 2

    # The only test of QoS 1, and of a payload that is not decoded
    mqtt_mock.async_subscribe.assert_has_calls(
        [
            call("han/a", ANY, 1, None, ANY),
            call("han/b", ANY, 1, None, ANY),
        ],
        any_order=True,
    )
    assert mqtt_mock.is_active_subscription("han/a")
    assert mqtt_mock.is_active_subscription("han/b")

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert not mqtt_mock.is_active_subscription("han/a")
    assert not mqtt_mock.is_active_subscription("han/b")


KAIFA_SHORT_FRAME = read_fixture_bytes(KAIFA_SHORT)
KAIFA_LONG_FRAME = read_fixture_bytes(KAIFA_LONG)


@pytest.mark.parametrize(
    ("frames_in_envelope", "active_power_import"),
    [
        pytest.param(
            [KAIFA_SHORT_FRAME, KAIFA_SHORT_FRAME, KAIFA_LONG_FRAME],
            "5419",
            id="long-last",
        ),
        pytest.param([KAIFA_LONG_FRAME, KAIFA_SHORT_FRAME], "4417", id="long-first"),
    ],
)
@pytest.mark.usefixtures("mqtt_mock")
async def test_mqtt_entry_reads_every_frame_of_a_tibber_pulse_envelope(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    frames_in_envelope: list[bytes],
    active_power_import: str,
) -> None:
    """The frames of a Tibber Pulse envelope create and update the sensors."""
    await async_setup_mqtt_entry(hass, "pulse/publish")
    envelope = frames.pulse_envelope(*map(frames.han_record, frames_in_envelope))

    async_fire_mqtt_message(hass, "pulse/publish", envelope)
    await hass.async_block_till_done()

    # The sensors of the long list are only created from the frame with the meter id
    assert hass.states.get("sensor.kaifa_voltage_l1").state == "234.2"
    assert hass.states.get("sensor.kaifa_active_power_import").state == (
        active_power_import
    )
    assert_no_errors(caplog)


@pytest.mark.usefixtures("mqtt_mock")
async def test_mqtt_entry_reads_p1_telegrams_of_a_tibber_pulse_envelope(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """The P1 telegrams of a Tibber Pulse envelope create and update the sensors."""
    # Sensors are only created from a message with voltage, which real P1 telegrams
    # have
    await async_setup_mqtt_entry(hass, "pulse/publish")
    envelope = frames.p1_envelope(
        *(
            frames.p1_readout(
                "ABC5XYZ", [f"1-0:1.7.0(0{n}.000*kW)", "1-0:32.7.0(230.1*V)"]
            )
            for n in (1, 2)
        )
    )

    async_fire_mqtt_message(hass, "pulse/publish", envelope)
    await hass.async_block_till_done()

    assert hass.states.get("sensor.abc_voltage_l1").state == "230.1"
    assert hass.states.get("sensor.abc_active_power_import").state == "2000"
    assert_no_errors(caplog)


@pytest.mark.skipif(
    sys.platform != "linux", reason="Opens a pseudo terminal, tried on Linux only"
)
async def test_reload_opens_the_locked_serial_port_again(hass: HomeAssistant) -> None:
    """A reload opens the locked serial port again."""
    # It does so even without waiting for the port to close, as the transport
    # closes it in a callback before the reload opens it. The wait is checked by
    # test_unload_closes_connection.
    controller, device = os.openpty()
    outcomes: list[str] = []
    connected = asyncio.Event()

    async def open_serial(*args: Any, **kwargs: Any) -> Any:
        try:
            result = await create_serial_message_connection(*args, **kwargs)
        except OSError as ex:
            outcomes.append(f"error: {ex}")
            raise
        outcomes.append("opened")
        connected.set()
        return result

    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data={
            CONF_CONNECTION_TYPE: "serial",
            CONF_CONNECTION_CONFIG: {
                **SERIAL_CONFIG,
                CONF_SERIAL_PORT: os.ttyname(device),
            },
        },
    )
    entry.add_to_hass(hass)
    try:
        with patch(
            "custom_components.amshan.metercon.han_serial.create_serial_message_connection",
            side_effect=open_serial,
        ):
            assert await hass.config_entries.async_setup(entry.entry_id)
            await asyncio.wait_for(connected.wait(), 5)
            connected.clear()

            assert await hass.config_entries.async_reload(entry.entry_id)
            await asyncio.wait_for(connected.wait(), 5)
    finally:
        # Unload before the pseudo terminal goes, also when the test fails
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        os.close(device)
        os.close(controller)

    assert outcomes == ["opened", "opened"]
