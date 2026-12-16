"""Tests for showing in Home Assistant which entry uses a serial port."""

from typing import Any
from unittest.mock import patch

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.amshan import ConnectionType
from custom_components.amshan.const import DOMAIN
from homeassistant.components.usb import SerialDevice
from homeassistant.components.usb.consumers import async_get_serial_port_consumers
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_DEVICE
from homeassistant.core import HomeAssistant

from . import KAIFA_METER_INFO, SERIAL_CONFIG, tcp_data

PORT = "/dev/serial/by-id/usb-Reader-if00-port0"


def _data_before_port_in_use(port: str = PORT) -> dict[str, Any]:
    """Return the data of a serial entry as an earlier version stored it."""
    return {
        "connection_type": ConnectionType.SERIAL.value,
        "connection": {**SERIAL_CONFIG, "port": port},
        "meter_info": KAIFA_METER_INFO,
    }


async def _async_set_up(hass: HomeAssistant, data: dict[str, Any]) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, version=3, data=data)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


@pytest.mark.usefixtures("mock_meter_connection")
async def test_port_is_added_to_a_stored_entry(hass: HomeAssistant) -> None:
    """An entry from before gets the port when it is loaded, and nothing else."""
    data = _data_before_port_in_use()

    entry = await _async_set_up(hass, data)

    assert entry.state is ConfigEntryState.LOADED
    assert dict(entry.data) == {**data, CONF_DEVICE: PORT}


@pytest.mark.usefixtures("mock_meter_connection")
async def test_network_entry_gets_no_port(hass: HomeAssistant) -> None:
    """The port of a TCP connection is a number, and not a serial port."""
    entry = await _async_set_up(hass, tcp_data())

    assert dict(entry.data) == tcp_data()


@pytest.mark.parametrize(
    ("data", "port"),
    [(_data_before_port_in_use(), PORT), (tcp_data(), None)],
    ids=["another-port", "network"],
)
@pytest.mark.usefixtures("mock_meter_connection")
async def test_port_of_an_earlier_connection_is_corrected(
    hass: HomeAssistant, data: dict[str, Any], port: str | None
) -> None:
    """An earlier version can have changed the connection without the copy."""
    entry = await _async_set_up(hass, {**data, CONF_DEVICE: "/dev/ttyOLD"})

    assert entry.data.get(CONF_DEVICE) == port


@pytest.mark.parametrize(
    ("port", "shown"),
    [
        (PORT, PORT),
        ("tcp://192.0.2.10:3001", "tcp://192.0.2.10:3001"),
        (
            "rfc2217://user:SECRET@192.0.2.10:2217",
            "rfc2217://REDACTED@192.0.2.10:2217",
        ),
        ("esphome://192.0.2.10:6053?key=SECRET", "esphome://192.0.2.10:6053"),
    ],
    ids=["local", "tcp", "rfc2217", "esphome"],
)
@pytest.mark.usefixtures("mock_meter_connection")
async def test_home_assistant_finds_the_entry_of_a_port(
    hass: HomeAssistant, port: str, shown: str
) -> None:
    """Its list of serial ports has the entry, without a password or key."""
    entry = await _async_set_up(hass, _data_before_port_in_use(port))

    consumers = await async_get_serial_port_consumers(hass, [])

    assert list(consumers) == [shown]
    assert [(c.config_entry_id, c.active) for c in consumers[shown]] == [
        (entry.entry_id, True)
    ]
    assert "SECRET" not in entry.data[CONF_DEVICE]


@pytest.mark.usefixtures("mock_meter_connection")
async def test_home_assistant_finds_the_entry_by_another_path(
    hass: HomeAssistant,
) -> None:
    """Its scan gives another path to the port than the link that is stored."""
    entry = await _async_set_up(hass, _data_before_port_in_use())
    scanned = SerialDevice(
        device="/dev/ttyUSB0", serial_number=None, manufacturer=None, description=None
    )

    with patch(
        "homeassistant.components.usb.consumers.os.path.realpath",
        side_effect=lambda path: {PORT: "/dev/ttyUSB0"}.get(path, path),
    ):
        consumers = await async_get_serial_port_consumers(hass, [scanned])

    assert [c.config_entry_id for c in consumers["/dev/ttyUSB0"]] == [entry.entry_id]
