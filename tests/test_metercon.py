"""Tests for the meter connections and for reading meter messages from MQTT."""

from __future__ import annotations

import asyncio
import os
import sys
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import serial
from han import autodecoder

from custom_components.amshan.const import (
    CONF_CONNECTION_CONFIG,
    CONF_SERIAL_BAUDRATE,
    CONF_SERIAL_BYTESIZE,
    CONF_SERIAL_DSRDTR,
    CONF_SERIAL_PARITY,
    CONF_SERIAL_PORT,
    CONF_SERIAL_RTSCTS,
    CONF_SERIAL_STOPBITS,
    CONF_SERIAL_XONXOFF,
)
from custom_components.amshan.metercon import get_connection_factory, get_meter_message

from . import read_fixture_bytes, read_hdlc_fixture, tcp_data

FIXTURE = "issue055_kaifa_hdlc_15.hex"
FRAME = read_fixture_bytes(FIXTURE)
DLMS = read_hdlc_fixture(FIXTURE).payload


def _message(payload: bytes) -> SimpleNamespace:
    """Return the parts of an MQTT message that get_meter_message uses."""
    return SimpleNamespace(payload=payload, topic="han/meter")


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(FRAME, id="hdlc"),
        pytest.param(FRAME[1:-1], id="hdlc-without-flags"),
        pytest.param(FRAME.hex().encode(), id="hdlc-as-hex"),
        pytest.param(DLMS, id="dlms"),
        pytest.param(DLMS.hex().encode(), id="dlms-as-hex"),
    ],
)
def test_payload_formats(payload: bytes) -> None:
    """HDLC frames and DLMS messages are read, binary or as hex text."""
    message = get_meter_message(_message(payload))

    assert message is not None
    decoder = autodecoder.AutoDecoder()
    decoded = decoder.decode_message(message)
    assert decoded["active_power_import"] == 5419
    assert decoded == decoder.decode_message(read_hdlc_fixture(FIXTURE))


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(b'{"power": 1}', id="json"),
        pytest.param(FRAME[:-3] + bytes([FRAME[-3] ^ 0xFF]) + FRAME[-2:], id="bad-fcs"),
    ],
)
def test_ignored_payloads(payload: bytes) -> None:
    """JSON objects and frames with a bad checksum give no message."""
    assert get_meter_message(_message(payload)) is None


# As the config flow stores it: bytesize as int and stopbits as float
SERIAL_CONFIG = {
    CONF_SERIAL_PORT: "/dev/ttyAMSHANTEST",
    CONF_SERIAL_BAUDRATE: 2400,
    CONF_SERIAL_PARITY: "N",
    CONF_SERIAL_BYTESIZE: 8,
    CONF_SERIAL_STOPBITS: 1.0,
    CONF_SERIAL_XONXOFF: False,
    CONF_SERIAL_RTSCTS: False,
    CONF_SERIAL_DSRDTR: False,
}


def _connect(protocol_factory: Any) -> tuple[MagicMock, Any]:
    """Make the protocol as the event loop would, connected to a mock transport."""
    transport = MagicMock()
    protocol = protocol_factory()
    protocol.connection_made(transport)
    return transport, protocol


def _assert_delivers_frames(protocol: Any, queue: asyncio.Queue) -> None:
    """Check that received data ends up as a meter message in the queue."""
    protocol.data_received(FRAME)
    decoded = autodecoder.AutoDecoder().decode_message(queue.get_nowait())
    assert decoded["active_power_import"] == 5419


async def test_tcp_connection_factory() -> None:
    """The TCP connection uses the amshan library as it is meant to be used."""
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue()

    async def create_connection(
        protocol_factory: Any, *args: Any, **kwargs: Any
    ) -> tuple[MagicMock, Any]:
        return _connect(protocol_factory)

    with patch.object(
        loop, "create_connection", side_effect=create_connection
    ) as create:
        factory = get_connection_factory(tcp_data()[CONF_CONNECTION_CONFIG], queue)
        _, protocol = await factory()

    create.assert_awaited_once()
    assert create.call_args.args[1:] == ()
    assert create.call_args.kwargs == {"host": "192.0.2.10", "port": 3001}
    _assert_delivers_frames(protocol, queue)


async def test_serial_connection_factory() -> None:
    """The serial connection uses the amshan library as it is meant to be used."""
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue()

    async def create_serial_connection(
        _loop: Any, protocol_factory: Any, *args: Any, **kwargs: Any
    ) -> tuple[MagicMock, Any]:
        return _connect(protocol_factory)

    with patch(
        "serial_asyncio.create_serial_connection",
        side_effect=create_serial_connection,
    ) as create:
        factory = get_connection_factory(SERIAL_CONFIG, queue)
        _, protocol = await factory()

    create.assert_awaited_once()
    assert create.call_args.args[0] is loop
    assert create.call_args.args[2:] == ()
    assert create.call_args.kwargs == {
        "url": "/dev/ttyAMSHANTEST",
        "baudrate": 2400,
        "parity": "N",
        "bytesize": 8,
        "stopbits": 1.0,
        "xonxoff": False,
        "rtscts": False,
        "dsrdtr": False,
        "exclusive": True,
    }
    _assert_delivers_frames(protocol, queue)


@pytest.mark.skipif(
    sys.platform != "linux", reason="Opens a pseudo terminal, tried on Linux only"
)
async def test_serial_connection_locks_the_port() -> None:
    """A serial port in use cannot be opened again, by this or another reader."""
    controller, device = os.openpty()
    try:
        config = {**SERIAL_CONFIG, CONF_SERIAL_PORT: os.ttyname(device)}
        factory = get_connection_factory(config, asyncio.Queue())
        transport, protocol = await factory()
        try:
            with pytest.raises(
                serial.SerialException, match="Could not exclusively lock port"
            ):
                await factory()
        finally:
            transport.close()
            await asyncio.wait_for(protocol.done, 1)
    finally:
        os.close(device)
        os.close(controller)
