"""Test with the usb integration itself that a waiting entry is loaded by its scan.

The other tests of port events call the callback of amshan directly. This one
lets usb scan, filter the ports and call it, with only the list of serial ports
made up. It starts the scan as aiousbwatcher does when a USB device comes, and
does not move the clock, which would also let Home Assistant try the setup again.
"""

import errno
from typing import Any
from unittest.mock import patch

from han.serial_connection_factory import create_serial_message_connection
import pytest

from custom_components.amshan.const import DOMAIN
from homeassistant.components import usb
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from . import SERIAL_OPEN, async_set_up, serial_entry

BY_ID = "/dev/serial/by-id/usb-FTDI_FT230X_Basic_UART_AMSHANTEST-if00-port0"
PORT = usb.USBDevice(
    device=BY_ID,
    resolved_device="/dev/ttyUSB1",
    vid="0403",
    pid="6015",
    serial_number="AMSHANTEST",
    manufacturer="FTDI",
    description="FT230X Basic UART",
)

pytestmark = pytest.mark.xfail(
    reason="An entry is not loaded again when its USB port comes", strict=True
)


@pytest.fixture
def port_events() -> list[Any]:
    """Leave the callbacks of port events to usb in this module."""
    return []


async def test_waiting_entry_is_loaded_by_the_scan_of_usb(
    hass: HomeAssistant, pty: tuple[int, str]
) -> None:
    """The port usb finds loads the entry that waits for it."""
    # Taken as set up for the other tests, set up for real here
    hass.config.components.remove("usb")
    ports: list[usb.USBDevice] = []
    with patch(
        "homeassistant.components.usb.scan_serial_ports",
        side_effect=lambda: list(ports),
    ):
        assert await async_setup_component(hass, "usb", {})
        assert await async_setup_component(hass, DOMAIN, {})

        entry = serial_entry(hass, BY_ID)
        gone = OSError(errno.ENOENT, "No such file or directory")
        with patch(SERIAL_OPEN, side_effect=gone):
            assert not await async_set_up(hass, entry)
        assert entry.state is ConfigEntryState.SETUP_RETRY

        async def open_serial(*args: Any, **kwargs: Any) -> Any:
            return await create_serial_message_connection(
                *args, **{**kwargs, "url": pty[1]}
            )

        ports.append(PORT)
        with patch(SERIAL_OPEN, side_effect=open_serial):
            await hass.data[usb._USB_DATA]._async_scan_serial()  # noqa: SLF001
            await hass.async_block_till_done()

            assert entry.state is ConfigEntryState.LOADED

            assert await hass.config_entries.async_unload(entry.entry_id)
            await hass.async_block_till_done()
