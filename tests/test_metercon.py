"""Tests for the connections to the meter over a serial port or the network."""

import asyncio
import errno
import logging
import os
import sys
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

from han import autodecoder
import pytest
import serialx

from custom_components.amshan.const import (
    CONF_CONNECTION_CONFIG,
    CONF_SERIAL_PORT,
    CONF_SERIAL_STOPBITS,
)
from custom_components.amshan.metercon import (
    NETWORK_SERIAL_URL_SCHEMES,
    get_connection_factory,
    is_network_connection,
    redact_serial_port,
    redact_serial_port_secrets,
)

from . import KAIFA_LONG, SERIAL_CONFIG, read_fixture_bytes, tcp_data

FRAME = read_fixture_bytes(KAIFA_LONG)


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
        "serialx.create_serial_connection",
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
            with pytest.raises(OSError, match="already locked") as raised:
                await factory()
            assert raised.value.errno == errno.EBUSY
        finally:
            transport.close()
            await asyncio.wait_for(protocol.done, 1)
    finally:
        os.close(device)
        os.close(controller)


@pytest.mark.parametrize(
    ("port", "expected"),
    [
        ("/dev/ttyUSB0", False),
        ("/dev/serial/by-id/usb-tcp-meter", False),
        ("socket://192.0.2.10:3001", True),
        ("tcp://192.0.2.10:3001", True),
        ("TCP://192.0.2.10:3001", True),
        ("rfc2217://192.0.2.10:3001", True),
        ("esphome://192.0.2.10/?port_name=han", True),
        # An ESPHome serial proxy as Home Assistant lists it in the port selector
        ("esphome-hass://esphome/01JESPHOMEENTRY?port_name=han", True),
        # serialx skips blanks before the URL, as from a paste
        (" socket://192.0.2.10:3001", True),
        ("\tsocket://192.0.2.10:3001", True),
        # No URL of a network type
        ("socket", False),
        ("192.0.2.10:3001", False),
        ("socket://[::1", False),
        # A local port given as a URL
        ("device:///dev/ttyUSB0", False),
    ],
)
def test_serial_port_over_the_network(port: str, *, expected: bool) -> None:
    """A serial port given as a network URL counts as a network connection."""
    config = {**SERIAL_CONFIG, CONF_SERIAL_PORT: port}

    assert is_network_connection(config) is expected


def test_serialx_takes_tcp_and_socket_urls_for_the_same_connection() -> None:
    """Both URL types are the same kind of connection in serialx, not a local port."""
    tcp = serialx.serial_for_url("tcp://127.0.0.1:1")
    local = serialx.serial_for_url("/dev/ttyUSB0")

    assert type(tcp) is type(serialx.serial_for_url("socket://127.0.0.1:1"))
    assert type(tcp) is not type(local)


@pytest.mark.parametrize(
    ("os_name", "port", "stopbits", "expected"),
    [
        ("posix", "/dev/ttyUSB0", 1.0, 1.0),
        ("posix", "/dev/ttyUSB0", 1.5, 2.0),
        ("posix", "device:///dev/ttyUSB0", 1.5, 2.0),
        ("posix", "/dev/ttyUSB0", 2.0, 2.0),
        # The port at the other end may have 1.5 stop bits
        ("posix", "rfc2217://192.0.2.10:3001", 1.5, 1.5),
        ("nt", "COM3", 1.5, 1.5),
    ],
)
async def test_serial_connection_uses_two_stop_bits_for_one_and_a_half_on_posix(
    caplog: pytest.LogCaptureFixture,
    os_name: str,
    port: str,
    stopbits: float,
    expected: float,
) -> None:
    """A local port on POSIX has no 1.5 stop bits, and gets 2 as with pyserial."""
    caplog.set_level(logging.DEBUG, "custom_components.amshan.metercon")
    config = {**SERIAL_CONFIG, CONF_SERIAL_PORT: port, CONF_SERIAL_STOPBITS: stopbits}

    with (
        # Only for the module, not for the whole process
        patch("custom_components.amshan.metercon.os", SimpleNamespace(name=os_name)),
        patch(
            "custom_components.amshan.metercon.han_serial.create_serial_message_connection"
        ) as create,
    ):
        await get_connection_factory(config, asyncio.Queue())()

    assert create.call_args.kwargs["stopbits"] == expected
    # The change is logged, as the entry still says 1.5
    assert [port in r.getMessage() for r in caplog.records] == (
        [True] if expected != stopbits else []
    )


@pytest.mark.skipif(
    sys.platform != "linux", reason="Opens a pseudo terminal, tried on Linux only"
)
@pytest.mark.parametrize(("stopbits", "two"), [(1.0, False), (1.5, True), (2.0, True)])
async def test_serial_connection_sets_the_stop_bits_of_the_port(
    pty: tuple[int, str], stopbits: float, *, two: bool
) -> None:
    """The stop bits reach the port: 2 for 1.5, which the port does not have."""
    termios = pytest.importorskip("termios")
    config = {**SERIAL_CONFIG, CONF_SERIAL_PORT: pty[1], CONF_SERIAL_STOPBITS: stopbits}

    transport, protocol = await get_connection_factory(config, asyncio.Queue())()
    try:
        port = os.open(pty[1], os.O_RDONLY | os.O_NOCTTY)
        try:
            cflag = termios.tcgetattr(port)[2]
        finally:
            os.close(port)
    finally:
        transport.close()
        await asyncio.wait_for(protocol.done, 1)

    assert bool(cflag & termios.CSTOPB) is two


async def test_serial_connection_passes_an_invalid_port_name_on() -> None:
    """The error of a port name that cannot be used is raised as it is."""
    config = {**SERIAL_CONFIG, CONF_SERIAL_PORT: "/dev/tty\x00x"}
    factory = get_connection_factory(config, asyncio.Queue())

    with pytest.raises(ValueError, match="null"):
        await factory()


@pytest.mark.parametrize(
    ("port", "shown"),
    [
        ("/dev/ttyUSB0", "/dev/ttyUSB0"),
        ("socket://192.0.2.10:3001", "socket://192.0.2.10:3001"),
        (
            "esphome://192.0.2.10/?port_name=han&key=SECRET&password=SECRET",
            "esphome://192.0.2.10/?port_name=han&key=REDACTED&password=REDACTED",
        ),
        ("rfc2217://user:SECRET@192.0.2.10:2217", "rfc2217://REDACTED@192.0.2.10:2217"),
        (
            " rfc2217://user:SE@CRET@192.0.2.10:2217",
            " rfc2217://REDACTED@192.0.2.10:2217",
        ),
        (
            "rfc2217://SECRET@[2001:db8::1]:2217?key=SECRET",
            "rfc2217://REDACTED@[2001:db8::1]:2217?key=REDACTED",
        ),
        # An @ after the host is not a user name
        ("socket://192.0.2.10:3001/a@b", "socket://192.0.2.10:3001/a@b"),
        ("/dev/serial/by-id/usb-a@b", "/dev/serial/by-id/usb-a@b"),
    ],
)
def test_serial_port_without_secrets(port: str, shown: str) -> None:
    """A key or password in a serial port URL is hidden, the rest is kept."""
    assert redact_serial_port(port) == shown


@pytest.mark.parametrize(
    ("port", "text", "shown"),
    [
        pytest.param(
            "rfc2217://user:SECRET@192.0.2.10:2217",
            "Failed: rfc2217://user:SECRET@192.0.2.10:2217, SECRET refused",
            "Failed: rfc2217://REDACTED@192.0.2.10:2217, REDACTED refused",
            id="url-and-password",
        ),
        pytest.param(
            "rfc2217://user:SE%40CRET@192.0.2.10:2217",
            "Password SE@CRET or SE%40CRET refused",
            "Password REDACTED or REDACTED refused",
            id="decoded-and-as-typed",
        ),
        # A plus is a plus in a user name or password, but a blank in a query
        pytest.param(
            "rfc2217://user:p%40+ss@192.0.2.10:2217",
            "Password p@+ss refused",
            "Password REDACTED refused",
            id="plus-in-password",
        ),
        pytest.param(
            " rfc2217://user:SE@CRET@192.0.2.10:2217",
            "Cannot open user:SE@CRET@192.0.2.10",
            "Cannot open REDACTED@192.0.2.10",
            id="at-in-password",
        ),
        pytest.param(
            "esphome://192.0.2.10/?port_name=han&key=K3Y%2B%3D&password=PW",
            "Key K3Y+= and PW refused for esphome://192.0.2.10/?port_name=han",
            "Key REDACTED and REDACTED refused for esphome://192.0.2.10/?port_name=han",
            id="key-and-password",
        ),
        # Nothing to take out of the text
        pytest.param(
            "socket://192.0.2.10:3001",
            "Cannot open socket://192.0.2.10:3001",
            "Cannot open socket://192.0.2.10:3001",
            id="no-secrets",
        ),
        pytest.param(
            "esphome://192.0.2.10/?port_name=han&key=",
            "Cannot open han",
            "Cannot open han",
            id="empty-key",
        ),
    ],
)
def test_secrets_of_a_serial_port_are_taken_out_of_a_text(
    port: str, text: str, shown: str
) -> None:
    """The user name, password and keys of a port URL are taken out of a text.

    In the form they have in the URL and decoded, as an error can have either.
    """
    assert redact_serial_port_secrets(text, port) == shown


async def test_stop_bits_log_has_no_secrets(caplog: pytest.LogCaptureFixture) -> None:
    """The log of the changed stop bits names the port without its secrets."""
    caplog.set_level(logging.DEBUG, "custom_components.amshan.metercon")
    port = "unknown://user:SECRETPW@192.0.2.10/?key=SECRETKEY"
    config = {**SERIAL_CONFIG, CONF_SERIAL_PORT: port, CONF_SERIAL_STOPBITS: 1.5}

    with (
        patch("custom_components.amshan.metercon.os", SimpleNamespace(name="posix")),
        patch(
            "custom_components.amshan.metercon.han_serial.create_serial_message_connection"
        ),
    ):
        await get_connection_factory(config, asyncio.Queue())()

    assert "unknown://REDACTED@192.0.2.10/?key=REDACTED" in caplog.text
    assert "SECRET" not in caplog.text


def test_every_network_url_type_of_serialx_is_known() -> None:
    """The URL types counted as network connections are those serialx has.

    Fails when serialx gets a new URL type, which must be put with the network
    types or with the local ones here.
    """
    registered = {
        scheme.removesuffix("://")
        for scheme, handlers in serialx.common._REGISTERED_URI_HANDLERS.items()  # noqa: SLF001
        if handlers
    }
    # device:// is the local port of the platform, the others name one way to open it
    local = {
        "device",
        "posix",
        "extended-posix",
        "linux",
        "darwin",
        "freebsd",
        "windows",
        "pyodide",
    }
    assert registered, "serialx has no register of URL types where it was"
    assert registered - local <= NETWORK_SERIAL_URL_SCHEMES

    # esphome:// is only registered when aioesphomeapi is installed, and
    # esphome-hass:// by the usb and esphome integrations of Home Assistant
    assert NETWORK_SERIAL_URL_SCHEMES - {"esphome", "esphome-hass"} <= registered
