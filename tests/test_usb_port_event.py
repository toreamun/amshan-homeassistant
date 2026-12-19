"""Tests that an entry waiting for its USB serial port is loaded when the port comes.

Home Assistant tries a setup again up to 10 minutes apart. When the usb
integration tells that a port was added, an entry waiting for that port is
loaded again at once.
"""

from collections.abc import Callable
import errno
from typing import Any
from unittest.mock import MagicMock, patch

from han.serial_connection_factory import create_serial_message_connection
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.amshan.const import (
    CONF_CONNECTION_CONFIG,
    CONF_CONNECTION_TYPE,
    CONF_MQTT_TOPICS,
    DOMAIN,
)
from homeassistant.components.usb import USBDevice
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.setup import async_setup_component

from . import SERIAL_OPEN, async_set_up, serial_entry, tcp_entry

BY_ID = "/dev/serial/by-id/usb-FTDI_FT230X_Basic_UART_AMSHANTEST-if00-port0"
OTHER_BY_ID = "/dev/serial/by-id/usb-other-port0"
WAITING = ConfigEntryState.SETUP_RETRY

pytestmark = pytest.mark.xfail(
    reason="An entry is not loaded again when its USB port comes", strict=True
)


def _usb_port(device: str, resolved_device: str) -> USBDevice:
    return USBDevice(
        device=device,
        resolved_device=resolved_device,
        vid="0403",
        pid="6015",
        serial_number="AMSHANTEST",
        manufacturer="FTDI",
        description="FT230X Basic UART",
    )


PORT = _usb_port(BY_ID, "/dev/ttyUSB1")


@pytest.fixture(autouse=True)
async def amshan_set_up(hass: HomeAssistant, usb_set_up: None) -> None:
    """Set up amshan before the entries are added, so that it listens.

    After usb is taken as set up, so that setting up amshan does not set it up.
    """
    assert await async_setup_component(hass, DOMAIN, {})


async def _port_event(
    hass: HomeAssistant,
    port_events: list[Callable[..., None]],
    added: set[USBDevice],
    removed: frozenset[USBDevice] = frozenset(),
) -> None:
    """Send a port event as the usb integration does, and let it be handled."""
    assert port_events, "amshan listens for no USB port events"
    for callback in port_events:
        callback(added, set(removed))
    await hass.async_block_till_done()


async def _reloads(
    hass: HomeAssistant,
    port_events: list[Callable[..., None]],
    added: set[USBDevice],
    removed: frozenset[USBDevice] = frozenset(),
) -> MagicMock:
    """Send a port event, and return the reloads it scheduled."""
    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        await _port_event(hass, port_events, added, removed)
    return reload


@pytest.mark.parametrize(
    "entry_port",
    [
        BY_ID,
        # Stored without a by-id link, as when the adapter has none
        "/dev/ttyUSB1",
    ],
    ids=["by-id", "resolved-device"],
)
async def test_waiting_entry_is_loaded_when_its_port_comes(
    hass: HomeAssistant,
    port_events: list[Callable[..., None]],
    pty: tuple[int, str],
    entry_port: str,
) -> None:
    """The entry is loaded at once, not at the next try of Home Assistant."""
    entry = serial_entry(hass, entry_port)
    gone = OSError(errno.ENOENT, "No such file or directory")
    with patch(SERIAL_OPEN, side_effect=gone):
        assert not await async_set_up(hass, entry)
    assert entry.state is WAITING

    opened: list[Any] = []

    async def open_serial(*args: Any, **kwargs: Any) -> Any:
        connection = await create_serial_message_connection(
            *args, **{**kwargs, "url": pty[1]}
        )
        opened.append(connection)
        return connection

    with patch(SERIAL_OPEN, side_effect=open_serial):
        await _port_event(hass, port_events, {PORT})

        assert entry.state is ConfigEntryState.LOADED
        assert len(opened) == 1

        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_another_port_does_not_load_the_entry(
    hass: HomeAssistant, port_events: list[Callable[..., None]]
) -> None:
    """A port that is not the one of the entry leaves it waiting."""
    serial_entry(hass, BY_ID, state=WAITING)

    other = _usb_port(OTHER_BY_ID, "/dev/ttyUSB2")
    (await _reloads(hass, port_events, {other})).assert_not_called()


async def test_removed_port_does_not_load_the_entry(
    hass: HomeAssistant, port_events: list[Callable[..., None]]
) -> None:
    """Only a port that comes loads an entry."""
    serial_entry(hass, BY_ID, state=WAITING)

    (await _reloads(hass, port_events, set(), frozenset({PORT}))).assert_not_called()


async def test_port_removed_as_another_comes_does_not_load_its_entry(
    hass: HomeAssistant, port_events: list[Callable[..., None]]
) -> None:
    """In one scan, only the port that came counts."""
    serial_entry(hass, BY_ID, state=WAITING)

    other = _usb_port(OTHER_BY_ID, "/dev/ttyUSB2")
    reload = await _reloads(hass, port_events, {other}, frozenset({PORT}))
    reload.assert_not_called()


async def test_entries_of_ports_that_come_together_are_all_loaded_again(
    hass: HomeAssistant, port_events: list[Callable[..., None]]
) -> None:
    """Two adapters found in one scan load both their entries."""
    entry = serial_entry(hass, BY_ID, state=WAITING)
    other = serial_entry(hass, OTHER_BY_ID, state=WAITING)

    other_port = _usb_port(OTHER_BY_ID, "/dev/ttyUSB2")
    reload = await _reloads(hass, port_events, {PORT, other_port})
    assert sorted(c.args[0] for c in reload.call_args_list) == sorted(
        [entry.entry_id, other.entry_id]
    )


@pytest.mark.parametrize(
    "state",
    [
        # Connects again by itself
        ConfigEntryState.LOADED,
        # Its setting cannot work, whether the port is there or not
        ConfigEntryState.SETUP_ERROR,
        # Being set up, as when the first scan of usb tells of every port
        ConfigEntryState.SETUP_IN_PROGRESS,
        # Disabled, or not set up yet
        ConfigEntryState.NOT_LOADED,
    ],
)
async def test_entry_not_waiting_is_not_loaded_again(
    hass: HomeAssistant,
    port_events: list[Callable[..., None]],
    state: ConfigEntryState,
) -> None:
    """Only an entry that waits for another try is loaded again."""
    serial_entry(hass, BY_ID, state=state)

    (await _reloads(hass, port_events, {PORT})).assert_not_called()


async def test_network_entry_is_not_loaded_again(
    hass: HomeAssistant, port_events: list[Callable[..., None]]
) -> None:
    """A port event does not concern an entry on the network or MQTT.

    They come first, so that the entry on the port after them is loaded too.
    """
    tcp_entry(hass, state=WAITING)
    MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data={
            CONF_CONNECTION_TYPE: "hass_mqtt",
            CONF_CONNECTION_CONFIG: {CONF_MQTT_TOPICS: ["han/#"]},
        },
        state=WAITING,
    ).add_to_hass(hass)
    entry = serial_entry(hass, BY_ID, state=WAITING)

    (await _reloads(hass, port_events, {PORT})).assert_called_once_with(entry.entry_id)


async def test_only_the_entry_of_the_port_is_loaded_again(
    hass: HomeAssistant, port_events: list[Callable[..., None]]
) -> None:
    """Of two waiting entries, only the one on the port that came is loaded."""
    entry = serial_entry(hass, BY_ID, state=WAITING)
    serial_entry(hass, OTHER_BY_ID, state=WAITING)

    (await _reloads(hass, port_events, {PORT})).assert_called_once_with(entry.entry_id)


async def test_waiting_entry_is_not_loaded_while_home_assistant_stops(
    hass: HomeAssistant, port_events: list[Callable[..., None]]
) -> None:
    """A port that comes as Home Assistant stops does not open the port again."""
    serial_entry(hass, BY_ID, state=WAITING)
    hass.set_state(CoreState.stopping)

    (await _reloads(hass, port_events, {PORT})).assert_not_called()
