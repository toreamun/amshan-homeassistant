"""Tests for reading the meter once, as the setup does, and its errors."""

import asyncio
from collections.abc import Callable
import errno
import logging
import os
import socket
import sys
from typing import Any
from unittest.mock import MagicMock, patch

from han import autodecoder
import pytest
from pytest_homeassistant.typing import MqttMockHAClient
import pytest_socket
import serialx

from custom_components.amshan import config_flow, metercon
from custom_components.amshan.config_flow import MeterReader, input_errors
from custom_components.amshan.const import (
    CONF_CONNECTION_CONFIG,
    CONF_MQTT_TOPICS,
    ConnectionType,
)

# The real function, imported before the tests patch it
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError

from . import KAIFA_LONG, KAIFA_METER_INFO, SERIAL_CONFIG, read_fixture_bytes, tcp_data
from .flow import (
    async_read,
    fake_connection_factory,
    meter_on_port,
    patch_connection,
    patch_frame_wait,
    serial_config,
)
from .frames import NOISE


@pytest.mark.skipif(
    sys.platform != "linux" or os.geteuid() == 0,
    reason="Needs a port the user may not open, and root may open any port",
)
async def test_serial_port_without_access(pty: tuple[int, str]) -> None:
    """A real port the user may not open shows how to get access."""
    _, port = pty
    os.chmod(port, 0)  # noqa: PTH101

    result, errors = await async_read({**SERIAL_CONFIG, "port": port})

    assert result is None
    assert errors == {"base": "serial_permission_denied"}


async def _async_device_connection_error(
    config: dict[str, Any], error: Exception
) -> dict[str, Any]:
    """Return the errors shown when connecting with config fails with error."""
    with patch_connection(fake_connection_factory(None, error=error)):
        result, errors = await async_read(config)

    assert result is None
    return errors


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        # Only the time limit of the setup is a connect timeout
        (TimeoutError(), "serial_exception_general"),
        (
            FileNotFoundError(errno.ENOENT, "No such file or directory"),
            "serial_exception_errno_2",
        ),
        # The device file is left behind by a device that is unplugged
        (OSError(errno.ENODEV, "No such device"), "serial_exception_errno_2"),
        (OSError(errno.ENXIO, "No such device or address"), "serial_exception_errno_2"),
        (OSError(errno.EIO, "Input/output error"), "serial_exception_general"),
        (IsADirectoryError(errno.EISDIR, "Is a directory"), "serial_exception_general"),
        # Settings that serialx does not take
        (ValueError("3.0 is not a valid StopBits"), "serial_exception_general"),
        (
            serialx.UnsupportedSetting("Unsupported byte size 9"),
            "serial_exception_general",
        ),
    ],
    ids=[
        "timeout",
        "no-device",
        "enodev",
        "enxio",
        "os-error",
        "not-a-device",
        "invalid-setting",
        "unsupported-setting",
    ],
)
async def test_serial_connection_error(error: Exception, expected: str) -> None:
    """Each error a local serial port gives shows its own error message."""
    errors = await _async_device_connection_error(serial_config("/dev/ttyUSB0"), error)

    assert errors == {"base": expected}


@pytest.mark.parametrize(
    "error",
    [
        PermissionError(errno.EACCES, "Permission denied"),
        PermissionError(errno.EPERM, "Operation not permitted"),
    ],
    ids=["eacces", "eperm"],
)
async def test_serial_connection_without_access_to_the_port(
    error: PermissionError, caplog: pytest.LogCaptureFixture
) -> None:
    """A port Home Assistant may not open shows how to give access to it."""
    errors = await _async_device_connection_error(serial_config("/dev/ttyUSB0"), error)

    assert errors == {"base": "serial_permission_denied"}
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


async def test_serial_connection_to_a_port_in_use(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A port locked by another program shows that it is in use."""
    error = OSError(errno.EBUSY, "Serial port is already locked by another process")

    errors = await _async_device_connection_error(serial_config("/dev/ttyUSB0"), error)

    assert errors == {"base": "serial_port_in_use"}
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.parametrize(
    "port",
    ["hwgrep://0403:6001", "sokcet://192.0.2.10:3001", "spy:///dev/ttyUSB0"],
    ids=["hwgrep-url", "misspelled-url", "spy-url"],
)
async def test_serial_connection_with_an_unsupported_url(
    port: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A URL of a type serialx does not have shows that it is not supported."""
    # What serialx raises for the URL, which is not an OSError
    with pytest.raises(serialx.SerialException) as raised:
        serialx.serial_for_url(port)
    assert not isinstance(raised.value, OSError)

    errors = await _async_device_connection_error(serial_config(port), raised.value)

    assert errors == {"base": "serial_unsupported_url"}
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.parametrize(
    "config",
    [
        tcp_data()[CONF_CONNECTION_CONFIG],
        serial_config("socket://meter.lan:3001"),
        serial_config("TCP://meter.lan:3001"),
        serial_config("rfc2217://meter.lan:3001"),
        serial_config("esphome://meter.lan/?port_name=han"),
    ],
    ids=["tcp", "socket-url", "tcp-url", "rfc2217-url", "esphome-url"],
)
@pytest.mark.parametrize(
    "error",
    [
        ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused"),
        ConnectionResetError(errno.ECONNRESET, "Connection reset by peer"),
        OSError(errno.EHOSTUNREACH, "No route to host"),
        socket.gaierror(socket.EAI_NONAME, "Name or service not known"),
        # What asyncio raises when every address of a host name fails
        OSError("Multiple exceptions: [Errno 111] ..., [Errno 111] ..."),
        # A timeout of the network, not the time limit of the setup
        TimeoutError(errno.ETIMEDOUT, "Connection timed out"),
        # A firewall that rejects the connection
        PermissionError(errno.EACCES, "Permission denied"),
        # Errors that have a text of their own for a local port
        OSError(errno.EBUSY, "Device or resource busy"),
        FileNotFoundError(errno.ENOENT, "No such file or directory"),
    ],
    ids=[
        "refused",
        "reset",
        "no-route",
        "name-not-found",
        "multiple",
        "timed-out",
        "no-access",
        "busy",
        "not-found",
    ],
)
async def test_network_connection_error_is_not_shown_as_a_serial_error(
    config: dict[str, Any], error: OSError
) -> None:
    """A connection over the network shows the connection error for every OSError.

    Also when it is a serial port given as a network URL.
    """
    errors = await _async_device_connection_error(config, error)

    assert errors == {"base": "cannot_connect"}


async def test_esphome_serial_proxy_before_esphome_has_loaded(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A serial proxy of an ESPHome device that is not loaded yet cannot connect.

    The usb integration has the URL type until ESPHome is loaded, and raises
    what Home Assistant raises for an entry that is not ready. It is logged
    without a traceback, as its text tells the cause.
    """
    config = serial_config("esphome-hass://esphome/01JESPHOMEENTRY?port_name=han")
    error = ConfigEntryNotReady("ESPHome has not loaded yet")

    errors = await _async_device_connection_error(config, error)

    assert errors == {"base": "cannot_connect"}
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.parametrize(
    "config",
    [
        tcp_data()[CONF_CONNECTION_CONFIG],
        serial_config("esphome-hass://esphome/01JESPHOMEENTRY?port_name=han"),
    ],
    ids=["tcp", "esphome-hass"],
)
async def test_other_home_assistant_error_on_a_network_connection_is_unknown(
    config: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    """Only an ESPHome device that is not loaded yet shows that it cannot connect.

    Another error of Home Assistant is unexpected, and logged with its traceback.
    """
    errors = await _async_device_connection_error(
        config, HomeAssistantError("Something else")
    )

    assert errors == {"base": "unknown"}
    [record] = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert record.exc_info


async def test_serial_url_without_a_port_number_is_a_serial_error() -> None:
    """A network URL that serialx cannot use shows the serial error."""
    config = serial_config("socket://meter.lan")
    with pytest.raises(ValueError, match="port") as raised:
        serialx.serial_for_url(config["port"]).open()

    errors = await _async_device_connection_error(config, raised.value)

    assert errors == {"base": "serial_exception_general"}


@pytest.mark.parametrize(
    ("host", "errors"),
    [
        ("meter.lan", {}),
        ("meter.lan.", {}),
        ("my_meter.lan", {}),
        ("måler.lan", {}),
        ("192.0.2.10", {}),
        ("2001:db8::10", {}),
        ("fe80::1%eth0", {}),
        ("FE80:0:0:0:0:0:0:1", {}),
        ("xn--mler-roa.lan", {}),
        ("METER.LAN", {}),
        ("::ffff:192.0.2.10", {}),
        ("fe80::1%eth..0", {}),
        ("_meter.lan", {"host": "voluptuous_host"}),
        ("", {"host": "voluptuous_host"}),
        (" 192.0.2.10", {"host": "voluptuous_host"}),
        ("-meter.lan", {"host": "voluptuous_host"}),
        ("[2001:db8::1]", {"host": "voluptuous_host"}),
        ("::1", {}),
        ("meter-.lan", {"host": "voluptuous_host"}),
        ("meter..lan", {"host": "voluptuous_host"}),
        ("a" * 64 + ".lan", {"host": "voluptuous_host"}),
        ("999.1.1.1", {"host": "voluptuous_host"}),
        ("192.0.2", {"host": "voluptuous_host"}),
        ("meter lan", {"host": "voluptuous_host"}),
        ("meter/lan", {"host": "voluptuous_host"}),
        ("http://meter.lan", {"host": "voluptuous_host"}),
        ("meter.lan:3001", {"host": "voluptuous_host"}),
    ],
)
def test_host_schema(host: str, errors: dict[str, str]) -> None:
    """The host field takes an IP address or a host name, before the address lookup.

    An underscore is accepted inside a label of a host name, as some local names
    have one.
    """
    assert input_errors(ConnectionType.NETWORK, {"host": host, "port": 3001}) == errors


async def test_device_connection_invalid_serial_port(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A serial port name that cannot be used at all shows the serial error."""
    # The real connection, which fails before any port is opened
    result, errors = await async_read(serial_config("/dev/tty\x00x"))

    assert result is None
    assert errors == {"base": "serial_exception_general"}
    # The log the error message points to has the cause
    [record] = [r for r in caplog.records if r.exc_info]
    assert record.name == "custom_components.amshan.config_flow"
    assert record.levelno == logging.ERROR
    assert isinstance(record.exc_info[1], ValueError)


@pytest.mark.skipif(
    sys.platform != "linux", reason="Opens a pseudo terminal, tried on Linux only"
)
async def test_device_connection_to_a_locked_serial_port() -> None:
    """A real port that another reader has locked shows that it is in use."""
    controller, device = os.openpty()
    in_use = serialx.serial_for_url(os.ttyname(device), exclusive=True)
    in_use.open()
    try:
        # A short wait, in case the port opens and the test fails
        with patch_frame_wait(0.01):
            result, errors = await async_read(serial_config(os.ttyname(device)))

        assert result is None
        assert errors == {"base": "serial_port_in_use"}
    finally:
        in_use.close()
        os.close(device)
        os.close(controller)


@pytest.mark.parametrize(
    ("port", "expected"),
    [
        ("/dev/ttyAMSHANTEST", "serial_exception_errno_2"),
        ("hwgrep://0403:6001", "serial_unsupported_url"),
    ],
    ids=["no-device", "unsupported-url"],
)
async def test_device_connection_to_a_serial_port_that_cannot_be_opened(
    port: str, expected: str
) -> None:
    """The real connection gives the errors the messages are chosen from."""
    result, errors = await async_read(serial_config(port))

    assert result is None
    assert errors == {"base": expected}


@pytest.mark.parametrize(
    "url",
    [
        "socket://127.0.0.1:{port}",
        "tcp://127.0.0.1:{port}",
        "rfc2217://127.0.0.1:{port}",
        # A name that may have more than one address, which all refuse
        "socket://localhost:{port}",
    ],
)
@pytest.mark.usefixtures("socket_enabled")
async def test_device_connection_to_a_serial_url_that_refuses(url: str) -> None:
    """A refused connection of a serial port over the network is a connection error."""
    # The tests may connect to 127.0.0.1 only, and localhost can also be ::1.
    # The limit is set again before the next test.
    pytest_socket.socket_allow_hosts(["127.0.0.1", "::1"])
    # A port that is taken but not listened on refuses, and no one else gets it
    with (
        socket.socket() as taken,
        patch_frame_wait(0.01),
    ):
        taken.bind(("127.0.0.1", 0))
        port = taken.getsockname()[1]

        result, errors = await async_read(serial_config(url.format(port=port)))

    assert result is None
    assert errors == {"base": "cannot_connect"}


@pytest.mark.usefixtures("socket_enabled")
async def test_device_connection_to_a_serial_url_with_an_unknown_host() -> None:
    """A host name of a serial port URL that is not found is a connection error."""
    # The answer of the name lookup, which the tests may not do for real
    with patch.object(
        asyncio.get_running_loop(),
        "getaddrinfo",
        side_effect=socket.gaierror(socket.EAI_NONAME, "Name or service not known"),
    ) as getaddrinfo:
        result, errors = await async_read(
            serial_config("socket://no-such-host.invalid:3001")
        )

    assert getaddrinfo.call_args.args[0] == "no-such-host.invalid"

    assert result is None
    assert errors == {"base": "cannot_connect"}


@pytest.mark.skipif(
    sys.platform != "linux", reason="Opens a pseudo terminal, tried on Linux only"
)
async def test_device_connection_with_one_and_a_half_stop_bits() -> None:
    """A port set up with 1.5 stop bits opens, as it did with pyserial."""
    controller, device = os.openpty()
    try:
        config = {**serial_config(os.ttyname(device)), "stopbits": 1.5}
        with patch_frame_wait(0.01):
            result, errors = await async_read(config)

        # Opened, and then no meter sent anything
        assert result is None
        assert errors == {"base": "timeout_read_messages"}
    finally:
        os.close(device)
        os.close(controller)


async def test_wait_for_frame_passes_cancellation_on() -> None:
    """A cancelled flow, as at shutdown, is not taken for a timeout."""
    reader = MeterReader()
    task = asyncio.create_task(
        reader._async_try_get_message(asyncio.Queue(), 10)  # noqa: SLF001
    )
    await asyncio.sleep(0)

    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task


async def test_device_connection_that_hangs_times_out() -> None:
    """A connection that never opens gives the connect timeout error."""
    get_connection_factory = fake_connection_factory(None, hangs=True)

    with (
        patch_connection(get_connection_factory),
        patch("custom_components.amshan.config_flow.MAX_CONNECT_WAIT_TIME", 0.01),
    ):
        # Fails here if there is no time limit
        async with asyncio.timeout(1):
            result, errors = await async_read({})

    assert result is None
    assert errors == {"base": "timeout_connect"}


async def test_device_connection_unexpected_error_shows_unknown(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An unexpected error shows the unknown error and logs what happened."""
    with patch_connection(
        fake_connection_factory(None, error=RuntimeError("unexpected"))
    ):
        result, errors = await async_read({})

    assert result is None
    assert errors == {"base": "unknown"}
    [record] = [r for r in caplog.records if r.exc_info]
    assert isinstance(record.exc_info[1], RuntimeError)


async def test_device_connection_cancelled_while_connecting_is_passed_on() -> None:
    """A flow cancelled while connecting is cancelled, not a connect timeout."""
    get_connection_factory = fake_connection_factory(None, hangs=True)

    with patch_connection(get_connection_factory):
        task = asyncio.create_task(async_read({}))
        await asyncio.sleep(0)
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task


async def test_device_connection_cancelled_while_waiting_closes_transport() -> None:
    """A flow cancelled while waiting for a frame closes the connection."""
    transport = MagicMock(spec=asyncio.Transport)

    get_connection_factory = fake_connection_factory(None, transport=transport)

    with patch_connection(get_connection_factory):
        task = asyncio.create_task(async_read({}))
        await asyncio.sleep(0.01)
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

    transport.close.assert_called_once_with()


@pytest.mark.parametrize(
    ("port", "shown"),
    [
        ("/dev/ttyUSB0", "/dev/ttyUSB0"),
        (
            "esphome://meter.lan/?port_name=HAN&key=SECRETKEY",
            "esphome://meter.lan/?port_name=HAN&key=REDACTED",
        ),
    ],
    ids=["local", "with-secrets"],
)
async def test_device_connection_closes_the_port_after_an_unexpected_error(
    caplog: pytest.LogCaptureFixture, port: str, shown: str
) -> None:
    """An unexpected error while reading closes the port and logs it without secrets.

    The port is closed, so that the next try can open it.
    """
    transport = MagicMock(spec=asyncio.Transport)

    get_connection_factory = fake_connection_factory(KAIFA_LONG, transport=transport)

    with (
        patch_connection(get_connection_factory),
        patch.object(
            autodecoder.AutoDecoder,
            "decode_message",
            side_effect=RuntimeError("unexpected"),
        ),
    ):
        result, errors = await async_read(serial_config(port))

    assert result is None
    assert errors == {"base": "unknown"}
    transport.close.assert_called_once_with()
    assert "SECRET" not in caplog.text
    [record] = [r for r in caplog.records if r.exc_info]
    assert shown in record.getMessage()


async def test_mqtt_validation_cancelled_while_waiting_unsubscribes(
    hass: HomeAssistant, mqtt_mock: MqttMockHAClient
) -> None:
    """A flow cancelled while waiting for an MQTT message unsubscribes."""
    task = asyncio.create_task(async_read({CONF_MQTT_TOPICS: "han/meter"}, hass=hass))
    await asyncio.sleep(0.01)
    assert mqtt_mock.is_active_subscription("han/meter")
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert not mqtt_mock.is_active_subscription("han/meter")


async def test_wait_for_frame_timeout_leaves_task_uncancelled() -> None:
    """A wait that times out gives None and leaves no pending cancellation."""
    reader = MeterReader()
    result = await reader._async_try_get_message(asyncio.Queue(), 0.01)  # noqa: SLF001

    assert result is None
    assert asyncio.current_task().cancelling() == 0


@pytest.mark.parametrize(
    ("port", "errors"),
    [
        (1, {}),
        (65535, {}),
        (0, {"port": "voluptuous_port"}),
        (65536, {"port": "voluptuous_port"}),
    ],
)
def test_port_schema(port: int, errors: dict[str, str]) -> None:
    """The port field takes a port from 1 to 65535."""
    assert (
        input_errors(ConnectionType.NETWORK, {"host": "meter.lan", "port": port})
        == errors
    )


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        (tcp_data()[CONF_CONNECTION_CONFIG], "192.0.2.10:3001"),
        ({**SERIAL_CONFIG, "port": "/dev/ttyUSB0"}, "/dev/ttyUSB0"),
        (
            {**SERIAL_CONFIG, "port": "esphome://meter.lan/?port_name=han&key=SECRET"},
            "esphome://meter.lan/?port_name=han&key=REDACTED",
        ),
    ],
    ids=["tcp", "serial", "url-with-a-key"],
)
@pytest.mark.parametrize(
    "error",
    [OSError(errno.EIO, "Input/output error"), FileNotFoundError(errno.ENOENT, "Gone")],
    ids=["logged-as-error", "logged-for-debugging"],
)
async def test_device_connection_error_log_names_the_connection(
    caplog: pytest.LogCaptureFixture,
    config: dict[str, Any],
    expected: str,
    error: OSError,
) -> None:
    """The log says which port or host failed, without the secrets of a URL."""
    caplog.set_level(logging.DEBUG)

    await _async_device_connection_error(config, error)

    [record] = [
        r for r in caplog.records if r.name == "custom_components.amshan.config_flow"
    ]
    assert expected in record.getMessage()
    assert "SECRET" not in record.getMessage()
    # The log is not markdown
    assert "`" not in record.getMessage()


@pytest.mark.parametrize(
    ("config", "error", "expected", "level"),
    [
        (
            {**SERIAL_CONFIG, "port": "/dev/ttyUSB0"},
            FileNotFoundError(errno.ENOENT, "No such file or directory"),
            "serial_exception_errno_2",
            logging.DEBUG,
        ),
        (
            {**SERIAL_CONFIG, "port": "socket://meter.lan:3001"},
            ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused"),
            "cannot_connect",
            logging.ERROR,
        ),
    ],
    ids=["no-device", "refused"],
)
async def test_device_connection_error_log_level(
    caplog: pytest.LogCaptureFixture,
    config: dict[str, Any],
    error: OSError,
    expected: str,
    level: int,
) -> None:
    """An error the message explains is logged for debugging, others with the cause."""
    caplog.set_level(logging.DEBUG)

    errors = await _async_device_connection_error(config, error)

    assert errors == {"base": expected}
    [record] = [
        r for r in caplog.records if r.name == "custom_components.amshan.config_flow"
    ]
    assert record.levelno == level
    assert bool(record.exc_info) is (level == logging.ERROR)


@pytest.mark.parametrize(
    ("baudrate", "errors"),
    [
        (49, {"advanced": "voluptuous_baudrate"}),
        (50, {}),
        (2400, {}),
        (4_000_000, {}),
        (4_000_001, {"advanced": "voluptuous_baudrate"}),
        (24_000_000_000, {"advanced": "voluptuous_baudrate"}),
    ],
)
def test_baud_rate_schema(baudrate: int, errors: dict[str, str]) -> None:
    """The baud rate field takes a rate a serial port can have.

    An error is shown on the section the field is in.
    """
    assert (
        input_errors(
            ConnectionType.SERIAL, {"port": "/dev/ttyUSB0", "baudrate": baudrate}
        )
        == errors
    )


@pytest.mark.skipif(
    sys.platform != "linux", reason="Opens a pseudo terminal, tried on Linux only"
)
async def test_unreadable_data_is_told_apart_from_no_data(
    pty: tuple[int, str],
) -> None:
    """Data without a valid message, as with a wrong parity, has its own error."""

    def send(phase: config_flow.Phase) -> None:
        if phase.action == "wait_for_data":
            os.write(pty[0], NOISE)

    with patch_frame_wait(0.05):
        _, errors = await async_read({**SERIAL_CONFIG, "port": pty[1]}, on_phase=send)

    assert errors == {"base": "unreadable_data"}


@pytest.mark.skipif(
    sys.platform != "linux", reason="Opens a pseudo terminal, tried on Linux only"
)
async def test_noise_before_a_valid_message_is_no_error(
    pty: tuple[int, str],
) -> None:
    """A meter read means a valid message came, so the data was not unreadable."""

    def send(phase: config_flow.Phase) -> None:
        if phase.action == "wait_for_data":
            os.write(pty[0], NOISE + read_fixture_bytes(KAIFA_LONG))

    with patch_frame_wait(0.5):
        meter, errors = await async_read(
            {**SERIAL_CONFIG, "port": pty[1]}, on_phase=send
        )

    assert meter is not None
    assert meter.meter_id == KAIFA_METER_INFO["meter_id"]
    assert errors == {}


@pytest.mark.skipif(
    sys.platform != "linux", reason="Opens a pseudo terminal, tried on Linux only"
)
async def test_device_connection_leaves_the_serial_port_free(
    pty: tuple[int, str],
) -> None:
    """The port can be opened and locked again as soon as the setup has tried it."""
    config = {**SERIAL_CONFIG, "port": pty[1]}

    for _ in range(20):
        with patch_frame_wait(0.01):
            _, errors = await async_read(config)
        assert errors == {"base": "timeout_read_messages"}

        # As the entry does when it is set up
        transport, protocol = await metercon.get_connection_factory(
            config, asyncio.Queue()
        )()
        transport.close()
        await asyncio.wait_for(protocol.done, 1)


async def test_device_connection_that_does_not_close_is_not_waited_for() -> None:
    """A connection that is never reported closed does not stop the setup."""
    transport = MagicMock(spec=asyncio.Transport)
    never_done: asyncio.Future[None] = asyncio.get_running_loop().create_future()

    get_connection_factory = fake_connection_factory(
        None, transport=transport, protocol=MagicMock(done=never_done)
    )

    with (
        patch_connection(get_connection_factory),
        patch_frame_wait(0.01),
        patch("custom_components.amshan.config_flow.MAX_CLOSE_WAIT_TIME", 0.01),
    ):
        # Fails here if there is no time limit
        async with asyncio.timeout(1):
            result, errors = await async_read({})

    assert result is None
    assert errors == {"base": "timeout_read_messages"}
    transport.close.assert_called_once_with()


async def test_tcp_connection_with_an_invalid_value_is_not_a_serial_error() -> None:
    """An error that is not of the system shows no serial port error for TCP."""
    errors = await _async_device_connection_error(
        tcp_data()[CONF_CONNECTION_CONFIG], ValueError("invalid")
    )

    assert errors == {"base": "unknown"}


def _error_with_a_cause(error: Exception, cause: Exception) -> Exception:
    """Return error as when it is raised from cause."""
    error.__cause__ = cause
    return error


@pytest.mark.parametrize(
    ("port", "shown"),
    [
        (
            "esphome://meter.lan/?port_name=han&key=SECRETKEY",
            "esphome://meter.lan/?port_name=han&key=REDACTED",
        ),
        (
            "rfc2217://user:SECRETPW@meter.lan:2217",
            "rfc2217://REDACTED@meter.lan:2217",
        ),
    ],
    ids=["key", "password-before-the-host"],
)
@pytest.mark.parametrize(
    "make_error",
    [
        lambda port: OSError(errno.EIO, f"Could not open {port}"),
        lambda port: FileNotFoundError(errno.ENOENT, "No such file or directory", port),
        lambda port: serialx.SerialException(f"Could not open {port}"),
        lambda port: RuntimeError(f"Could not open {port}"),
    ],
    ids=["os-error", "explained-error", "serialx-error", "unexpected-error"],
)
async def test_device_connection_error_log_has_no_secrets_of_the_error(
    caplog: pytest.LogCaptureFixture,
    port: str,
    shown: str,
    make_error: Callable[[str], Exception],
) -> None:
    """Secrets in the text of the error, or of its cause, do not reach the log."""
    caplog.set_level(logging.DEBUG)
    error = _error_with_a_cause(make_error(port), ValueError(f"Invalid URL {port}"))

    await _async_device_connection_error(serial_config(port), error)

    # The whole log as it is written, with the traceback of the error
    assert "SECRET" not in caplog.text
    [record] = [
        r for r in caplog.records if r.name == "custom_components.amshan.config_flow"
    ]
    assert shown in record.getMessage()
    # What failed is still there
    assert type(error).__name__ in record.getMessage()
    if isinstance(error, OSError):
        assert errno.errorcode[error.errno] in record.getMessage()


async def test_device_connection_error_log_has_the_cause_without_secrets(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A port without secrets is logged with the text of the error and its cause."""
    error = _error_with_a_cause(
        OSError(errno.EIO, "Input/output error"), ValueError("The cause")
    )

    await _async_device_connection_error(serial_config("/dev/ttyUSB0"), error)

    assert "Input/output error" in caplog.text
    assert "The cause" in caplog.text


@pytest.mark.parametrize("has_wait_closed", [True, False], ids=["serialx", "other"])
async def test_device_connection_waits_until_the_connection_is_closed(
    *, has_wait_closed: bool
) -> None:
    """The setup returns when the connection it tried is closed, not before."""
    loop = asyncio.get_running_loop()
    closed: asyncio.Future[None] = loop.create_future()
    close_called = asyncio.Event()
    transport = MagicMock(spec=asyncio.Transport)
    transport.close.side_effect = close_called.set
    protocol = MagicMock(done=closed)
    if has_wait_closed:
        # serialx has wait_closed(), which is waited for instead of the protocol
        async def wait_closed() -> None:
            await closed

        transport.wait_closed = wait_closed
        protocol.done = loop.create_future()
        protocol.done.set_result(None)

    get_connection_factory = fake_connection_factory(
        None, transport=transport, protocol=protocol
    )

    with (
        patch_connection(get_connection_factory),
        patch_frame_wait(0.01),
    ):
        task = asyncio.ensure_future(async_read({}))
        async with asyncio.timeout(1):
            await close_called.wait()
        # Closing is asked for, but the port is not free yet
        await asyncio.sleep(0.05)
        assert not task.done()

        closed.set_result(None)
        async with asyncio.timeout(1):
            assert await task == (None, {"base": "timeout_read_messages"})


@pytest.mark.parametrize(
    ("config", "meter_found", "level"),
    [
        # The entry would fail to open a local port that is still locked
        (serial_config("/dev/ttyUSB0"), False, logging.WARNING),
        (serial_config("socket://192.0.2.10:3001"), True, logging.DEBUG),
        (tcp_data()[CONF_CONNECTION_CONFIG], True, logging.DEBUG),
    ],
    ids=["local-port", "serial-url", "tcp"],
)
async def test_device_connection_with_a_meter_that_does_not_close(
    caplog: pytest.LogCaptureFixture,
    config: dict[str, Any],
    *,
    meter_found: bool,
    level: int,
) -> None:
    """A local port that is not closed in time is an error, as it is still locked."""
    caplog.set_level(logging.DEBUG, "custom_components.amshan.config_flow")
    transport = MagicMock(spec=asyncio.Transport)
    never_done: asyncio.Future[None] = asyncio.get_running_loop().create_future()

    get_connection_factory = fake_connection_factory(
        KAIFA_LONG, transport=transport, protocol=MagicMock(done=never_done)
    )

    with (
        patch_connection(get_connection_factory),
        patch("custom_components.amshan.config_flow.MAX_CLOSE_WAIT_TIME", 0.01),
    ):
        async with asyncio.timeout(1):
            result, errors = await async_read(config)

    transport.close.assert_called_once_with()
    assert (result is not None) is meter_found
    assert errors == ({} if meter_found else {"base": "serial_port_not_released"})
    [record] = [r for r in caplog.records if "not closed" in r.getMessage()]
    assert record.levelno == level


async def test_local_port_that_does_not_close_keeps_the_error_of_the_reading(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """With no meter read, the error of the reading is shown, and the port logged."""
    transport = MagicMock(spec=asyncio.Transport)
    never_done: asyncio.Future[None] = asyncio.get_running_loop().create_future()

    get_connection_factory = fake_connection_factory(
        None, transport=transport, protocol=MagicMock(done=never_done)
    )

    with (
        patch_connection(get_connection_factory),
        patch_frame_wait(0.01),
        patch("custom_components.amshan.config_flow.MAX_CLOSE_WAIT_TIME", 0.01),
    ):
        async with asyncio.timeout(1):
            result = await async_read(serial_config("/dev/ttyUSB0"))

    assert result == (None, {"base": "timeout_read_messages"})
    assert "is not closed 0.0 s after it was tried" in caplog.text


async def test_reading_closes_the_port_when_telling_the_phase_fails(
    hass: HomeAssistant,
) -> None:
    """The port is closed also when telling the phase after connecting fails."""
    transport = MagicMock(spec=asyncio.Transport)

    get_connection_factory = fake_connection_factory(None, transport=transport)

    def on_phase(_phase: object) -> None:
        msg = "Broken"
        raise RuntimeError(msg)

    with (
        patch_connection(get_connection_factory),
        pytest.raises(RuntimeError, match="Broken"),
    ):
        await MeterReader(on_phase).async_read(
            hass, ConnectionType.SERIAL, serial_config("/dev/ttyUSB0")
        )

    transport.close.assert_called_once()


async def test_error_of_the_search_is_logged_without_secrets(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """The text of the error can have the URL in it."""
    url = "rfc2217://user:hunter2@192.0.2.10:2217"
    transport = MagicMock(spec=asyncio.Transport)
    config = {**SERIAL_CONFIG, "port": url, "baudrate": "auto", "parity": "auto"}

    get_connection_factory = fake_connection_factory(None, transport=transport)

    with (
        patch_connection(get_connection_factory),
        patch(
            "custom_components.amshan.config_flow.async_find_settings",
            side_effect=ConnectionResetError(f"Lost {url}"),
        ),
    ):
        _, errors = await async_read(config)

    assert errors == {"base": "cannot_connect"}
    assert "hunter2" not in caplog.text


async def test_search_that_is_cancelled_closes_the_port(hass: HomeAssistant) -> None:
    """The cancel is passed on, so that the reading ends with the dialog."""
    opened: list[MagicMock] = []
    noise = {(rate, p): NOISE for rate in (2400, 9600, 115200) for p in "ENO"}
    config = {**SERIAL_CONFIG, "baudrate": "auto", "parity": "auto"}
    with patch_connection(meter_on_port(noise, opened)):
        reading = asyncio.create_task(async_read(config))
        await asyncio.sleep(0.05)
        reading.cancel()
        await asyncio.wait([reading])

    assert reading.cancelled()
    opened[0].close.assert_called_once()
