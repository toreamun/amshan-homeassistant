"""Tests that setting up an entry checks that its serial port or host can be opened.

The setup opens the connection once and hands it on to the reading, so that a
serial port or a ser2net connection is not opened, closed and opened again. It
does not wait for data: the setup flow has checked that, and a meter that is
silent for a while is the watchdog's to tell.
"""

import asyncio
from contextlib import nullcontext
from datetime import timedelta
import errno
import logging
import os
import re
import socket
from typing import Any
from unittest.mock import MagicMock, patch

from han.serial_connection_factory import create_serial_message_connection
import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed
import serialx

from custom_components.amshan import connecting
from custom_components.amshan.connecting import CONNECT_TIMEOUT, ConnectError
from custom_components.amshan.const import CONF_CONNECTION_CONFIG, DOMAIN
from custom_components.amshan.reading_counts import ReadingCounts
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.util import dt as dt_util

from . import (
    KAIFA_LONG,
    LANGUAGES,
    SERIAL_CONFIG,
    SERIAL_OPEN,
    TCP_OPEN,
    async_set_up,
    read_fixture_bytes,
    serial_entry,
    tcp_data,
    tcp_entry,
    translations,
)

SECRET_URL = "socket://amshan:SECRETWORD@192.0.2.10:3001"  # noqa: S105


def _assert_retry(entry: MockConfigEntry, key: str) -> None:
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert entry.error_reason_translation_domain == DOMAIN
    assert entry.error_reason_translation_key == key
    assert set(entry.error_reason_translation_placeholders or {}) == {"port"}


def _our_warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        r
        for r in caplog.records
        if r.name.startswith("custom_components.amshan")
        and r.levelno >= logging.WARNING
    ]


def _recording(opened: list[Any]) -> Any:
    """Return a serial port opener that keeps the connections it opens."""

    async def open_serial(*args: Any, **kwargs: Any) -> Any:
        connection = await create_serial_message_connection(*args, **kwargs)
        opened.append(connection)
        return connection

    return open_serial


async def _tcp_setup() -> Any:
    """Set up the connection to a host, opened as TCP_OPEN is patched."""
    return await connecting.async_setup_meter_connection(
        tcp_data()[CONF_CONNECTION_CONFIG],
        asyncio.Queue(),
        lambda _: None,
        ReadingCounts(),
    )


async def _serial_setup(on_connected: Any = lambda _: None) -> Any:
    """Set up the connection to a serial port, opened as SERIAL_OPEN is patched."""
    return await connecting.async_setup_meter_connection(
        SERIAL_CONFIG, asyncio.Queue(), on_connected, ReadingCounts()
    )


async def _manager(transport: MagicMock, protocol: MagicMock) -> Any:
    """Set up the connection to a host, with the given transport and protocol."""
    with patch(TCP_OPEN, return_value=(transport, protocol)):
        return await _tcp_setup()


def _protocol() -> MagicMock:
    """Return a protocol whose done is set when its connection is lost."""
    protocol = MagicMock()
    protocol.done = asyncio.get_running_loop().create_future()
    return protocol


async def test_missing_serial_port_retries_the_setup(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A serial port that is not there, such as an adapter that is out, is retried.

    The reason is on the card, and Home Assistant logs it, so it is not a warning.
    """
    entry = serial_entry(hass, "/dev/serial/by-id/usb-AMSHAN_TEST_not_there-port0")

    assert not await async_set_up(hass, entry)

    _assert_retry(entry, "serial_exception_errno_2")
    assert _our_warnings(caplog) == []


@pytest.mark.parametrize(
    ("error", "key"),
    [
        pytest.param(
            OSError(errno.ENOENT, "No such file"),
            "serial_exception_errno_2",
            id="enoent",
        ),
        pytest.param(
            OSError(errno.ENODEV, "No such device"),
            "serial_exception_errno_2",
            id="enodev",
        ),
        pytest.param(
            OSError(errno.EBUSY, "Device or resource busy"),
            "serial_port_in_use",
            id="ebusy",
        ),
        # The access can be given without changing the entry, so it is retried
        pytest.param(
            PermissionError(errno.EACCES, "Permission denied"),
            "serial_permission_denied",
            id="eacces",
        ),
        pytest.param(
            OSError(errno.ENXIO, "No such device or address"),
            "serial_exception_errno_2",
            id="enxio",
        ),
        pytest.param(
            OSError(errno.EIO, "Input/output error"),
            "serial_exception_general",
            id="eio",
        ),
        # Its own timeout, not that of the setup: the device did not answer
        pytest.param(TimeoutError(), "serial_exception_general", id="timeout"),
    ],
)
async def test_serial_port_error_retries_the_setup(
    hass: HomeAssistant, error: OSError, key: str
) -> None:
    """An error opening a serial port is retried, with its reason shown."""
    entry = serial_entry(hass, "/dev/ttyAMSHANTEST")

    with patch(SERIAL_OPEN, side_effect=error):
        assert not await async_set_up(hass, entry)

    _assert_retry(entry, key)


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(
            ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused"),
            id="refused",
        ),
        pytest.param(OSError(errno.EHOSTUNREACH, "No route to host"), id="unreachable"),
        pytest.param(OSError(-2, "Name or service not known"), id="unknown-host"),
        # Its own timeout, such as of the TCP handshake, not that of the setup
        pytest.param(TimeoutError(), id="timeout"),
    ],
)
async def test_network_error_retries_the_setup(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture, error: OSError
) -> None:
    """A host that cannot be connected to is retried.

    The reason is on the card, so it is not logged as a warning at each retry.
    """
    entry = tcp_entry(hass)

    with patch(TCP_OPEN, side_effect=error):
        assert not await async_set_up(hass, entry)

    _assert_retry(entry, "cannot_connect")
    assert _our_warnings(caplog) == []


async def test_unexpected_error_retries_the_setup_and_is_logged(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """An error that is not known is logged with its traceback, for a bug report."""
    entry = tcp_entry(hass)

    with patch(TCP_OPEN, side_effect=RuntimeError("Unexpected")):
        assert not await async_set_up(hass, entry)

    _assert_retry(entry, "unknown")
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert any(r.exc_info and "Unexpected" in str(r.exc_info[1]) for r in errors)


async def test_hanging_connection_retries_the_setup(hass: HomeAssistant) -> None:
    """A connection that does not open in time is given up and retried."""
    entry = tcp_entry(hass)
    cancelled = asyncio.Event()

    async def hang(*args: Any, **kwargs: Any) -> Any:
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    with (
        patch(TCP_OPEN, side_effect=hang),
        patch("custom_components.amshan.connecting.CONNECT_TIMEOUT", 0.05),
    ):
        assert not await async_set_up(hass, entry)

    _assert_retry(entry, "timeout_connect")
    assert cancelled.is_set()


async def test_time_limit_is_told_when_the_connection_ends_otherwise(
    hass: HomeAssistant,
) -> None:
    """A connection that fails when the limit cancels it has timed out.

    Such as a serial port that fails to close after the open is cancelled.
    """
    entry = tcp_entry(hass)

    async def hang(*args: Any, **kwargs: Any) -> Any:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise OSError(errno.EIO, "Input/output error") from None

    with (
        patch(TCP_OPEN, side_effect=hang),
        patch("custom_components.amshan.connecting.CONNECT_TIMEOUT", 0.05),
    ):
        assert not await async_set_up(hass, entry)

    _assert_retry(entry, "timeout_connect")


async def test_connection_cancelled_by_itself_retries_the_setup(
    hass: HomeAssistant,
) -> None:
    """A connection that ends with CancelledError, when the setup is not cancelled.

    It has failed, as when the reading connects again.
    """
    entry = tcp_entry(hass)

    with patch(TCP_OPEN, side_effect=asyncio.CancelledError):
        assert not await async_set_up(hass, entry)

    _assert_retry(entry, "cannot_connect")


async def test_cancelled_setup_is_not_a_failed_connection(
    hass: HomeAssistant,
) -> None:
    """A setup cancelled while it connects, such as when Home Assistant stops, ends."""
    started = asyncio.Event()

    async def hang(*args: Any, **kwargs: Any) -> Any:
        started.set()
        await asyncio.Event().wait()

    with patch(TCP_OPEN, side_effect=hang):
        task = asyncio.ensure_future(_tcp_setup())
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_cancelled_setup_ends_also_when_the_connection_fails_closing(
    hass: HomeAssistant,
) -> None:
    """A cancel from outside wins over an error of the connection as it is closed."""
    started = asyncio.Event()

    async def hang(*args: Any, **kwargs: Any) -> Any:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise OSError(errno.EIO, "Input/output error") from None

    with patch(TCP_OPEN, side_effect=hang):
        task = asyncio.ensure_future(_tcp_setup())
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_error_the_text_refers_to_the_log_for_is_logged_once(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Home Assistant retries without end, so the same error is not logged each time.

    After the port has been opened, a new error is logged again.
    """
    error = OSError(errno.EIO, "Input/output error")

    for _ in range(3):
        with (
            patch(SERIAL_OPEN, side_effect=error),
            pytest.raises(ConfigEntryNotReady),
        ):
            await _serial_setup()
    assert len(_our_warnings(caplog)) == 1

    with patch(SERIAL_OPEN, return_value=(MagicMock(), _protocol())):
        (await _serial_setup()).close()
    with patch(SERIAL_OPEN, side_effect=error), pytest.raises(ConfigEntryNotReady):
        await _serial_setup()
    assert len(_our_warnings(caplog)) == 2


async def test_esphome_serial_proxy_not_loaded_retries_the_setup(
    hass: HomeAssistant,
) -> None:
    """The serial proxy of an ESPHome device that is not loaded yet is retried."""
    entry = serial_entry(hass, "esphome-hass://AMSHAN test device/port0")

    with patch(SERIAL_OPEN, side_effect=ConfigEntryNotReady("ESPHome is not loaded")):
        assert not await async_set_up(hass, entry)

    _assert_retry(entry, "cannot_connect")


async def test_esphome_serial_proxy_without_its_device_retries_the_setup(
    hass: HomeAssistant,
) -> None:
    """Serialx tells of a device that is not attached yet with its own error."""
    entry = serial_entry(hass, "esphome-hass://AMSHAN test device/port0")
    error = serialx.SerialException("No device is attached to serial proxy")

    # The URL type is known, as usb has it until ESPHome is loaded
    with (
        patch(SERIAL_OPEN, side_effect=error),
        patch(
            "custom_components.amshan.connecting._is_unknown_serial_url_type",
            return_value=False,
        ),
    ):
        assert not await async_set_up(hass, entry)

    _assert_retry(entry, "serial_exception_general")


@pytest.mark.parametrize(
    ("port", "error", "key"),
    [
        pytest.param(
            "amshannotaurl://192.0.2.10:3001",
            None,
            "serial_unsupported_url",
            id="unsupported-url",
        ),
        pytest.param(
            "/dev/ttyAMSHANTEST",
            serialx.SerialException("Invalid parity"),
            "serial_exception_general",
            id="setting",
        ),
        pytest.param(
            "/dev/ttyAMSHANTEST",
            ValueError("Invalid port"),
            "serial_exception_general",
            id="port-name",
        ),
    ],
)
async def test_serial_port_that_cannot_work_fails_the_setup(
    hass: HomeAssistant, port: str, error: Exception | None, key: str
) -> None:
    """A URL type, name or setting serialx does not have is an error, not retried."""
    entry = serial_entry(hass, port)

    with patch(SERIAL_OPEN, side_effect=error) if error else nullcontext():
        assert not await async_set_up(hass, entry)

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert entry.error_reason_translation_key == key


async def test_error_the_text_refers_to_the_log_for_is_logged(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """The text says to see the log, so the cause is in it at the default level."""
    entry = serial_entry(hass, "/dev/ttyAMSHANTEST")

    with patch(SERIAL_OPEN, side_effect=OSError(errno.EIO, "Input/output error")):
        assert not await async_set_up(hass, entry)

    _assert_retry(entry, "serial_exception_general")
    assert any(
        "Input/output error" in r.getMessage() + str(r.exc_info)
        for r in _our_warnings(caplog)
    )


@pytest.mark.parametrize(
    ("port", "error", "state"),
    [
        pytest.param(
            SECRET_URL,
            ConnectionRefusedError(
                errno.ECONNREFUSED, f"Could not connect to {SECRET_URL}"
            ),
            ConfigEntryState.SETUP_RETRY,
            id="retried",
        ),
        pytest.param(
            SECRET_URL,
            RuntimeError(f"Unexpected for {SECRET_URL}"),
            ConfigEntryState.SETUP_RETRY,
            id="unknown",
        ),
        pytest.param(
            SECRET_URL,
            serialx.SerialException(f"Cannot open {SECRET_URL}"),
            ConfigEntryState.SETUP_RETRY,
            id="serialx",
        ),
        # An error number that is not a number is no error number, and can be text
        pytest.param(
            SECRET_URL,
            OSError("SECRETWORD", "failed"),
            ConfigEntryState.SETUP_RETRY,
            id="text-as-error-number",
            marks=pytest.mark.xfail(strict=True, reason="Logged as the error number"),
        ),
        # Home Assistant logs an error that ends the setup with its traceback
        pytest.param(
            "amshannotaurl://amshan:SECRETWORD@192.0.2.10:3001",
            None,
            ConfigEntryState.SETUP_ERROR,
            id="error",
        ),
    ],
)
async def test_secrets_of_a_serial_url_are_not_shown_or_logged(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    port: str,
    error: Exception | None,
    state: ConfigEntryState,
) -> None:
    """A port URL with a password is shown and logged without it."""
    caplog.set_level(logging.DEBUG)
    entry = serial_entry(hass, port)

    with patch(SERIAL_OPEN, side_effect=error) if error else nullcontext():
        assert not await async_set_up(hass, entry)

    assert entry.state is state
    assert "SECRETWORD" not in (entry.reason or "")
    assert "SECRETWORD" not in str(entry.error_reason_translation_placeholders)
    assert "SECRETWORD" not in caplog.text


async def test_entry_waiting_is_loaded_when_the_port_is_back(
    hass: HomeAssistant, pty: tuple[int, str]
) -> None:
    """Home Assistant tries again, and the entry is loaded once the port is there."""
    _, port = pty
    opened: list[Any] = []
    entry = serial_entry(hass, port)

    with patch(SERIAL_OPEN, side_effect=OSError(errno.ENOENT, "No such file")):
        assert not await async_set_up(hass, entry)
    _assert_retry(entry, "serial_exception_errno_2")

    with patch(SERIAL_OPEN, side_effect=_recording(opened)):
        # The first try again is after 5 seconds
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=10))
        for _ in range(100):
            await hass.async_block_till_done()
            if entry.state is not ConfigEntryState.SETUP_IN_PROGRESS:
                break
            await asyncio.sleep(0.01)

        assert entry.state is ConfigEntryState.LOADED
        assert len(opened) == 1

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


class _TextError(Exception):
    """An error whose text cannot be made."""

    def __str__(self) -> str:
        raise ValueError(self.args[0])


_LEFT_OUT = ". The text of the error is left out, as the port has secrets"


@pytest.mark.parametrize(
    ("error", "logged"),
    [
        pytest.param(
            ConnectionRefusedError(
                errno.ECONNREFUSED, f"Could not connect to {SECRET_URL}"
            ),
            f"ConnectionError: ConnectionRefusedError, ECONNREFUSED{_LEFT_OUT}",
            id="refused",
        ),
        pytest.param(
            OSError(errno.ECONNREFUSED, "Refused", SECRET_URL),
            f"ConnectionError: ConnectionRefusedError, ECONNREFUSED{_LEFT_OUT}",
            id="file-name",
        ),
        pytest.param(
            RuntimeError(f"Unexpected for {SECRET_URL}"),
            f"ConnectionError: RuntimeError{_LEFT_OUT}",
            id="unknown",
        ),
        pytest.param(
            serialx.SerialException(f"Cannot open {SECRET_URL}"),
            f"ConnectionError: SerialException{_LEFT_OUT}",
            id="serialx",
        ),
        # The secret on its own, not in the URL
        pytest.param(
            RuntimeError("Authentication failed with SECRETWORD"),
            f"ConnectionError: RuntimeError{_LEFT_OUT}",
            id="secret-alone",
        ),
        # A name that is not found has an error number that is not one of the system
        pytest.param(
            socket.gaierror(socket.EAI_NONAME, f"Unknown host in {SECRET_URL}"),
            f"ConnectionError: gaierror, {socket.EAI_NONAME}{_LEFT_OUT}",
            id="name-not-found",
        ),
        pytest.param(
            TimeoutError(f"No answer from {SECRET_URL}"),
            f"ConnectionError: TimeoutError{_LEFT_OUT}",
            id="timeout",
        ),
        # An error number that is not a number is no error number, and can be text
        pytest.param(
            OSError("SECRETWORD", "failed"),
            f"ConnectionError: OSError{_LEFT_OUT}",
            id="text-as-error-number",
            marks=pytest.mark.xfail(strict=True, reason="Logged as the error number"),
        ),
        # The text is not made, so an error whose text cannot be made is logged
        pytest.param(
            _TextError(f"Cannot open {SECRET_URL}"),
            f"ConnectionError: _TextError{_LEFT_OUT}",
            id="no-text",
        ),
    ],
)
@pytest.mark.parametrize(
    "port",
    [SECRET_URL, "esphome://192.0.2.10/?port_name=han&key=SECRETKEY"],
    ids=["password", "key"],
)
async def test_secrets_are_not_logged_when_connecting_again(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    port: str,
    error: Exception,
    logged: str,
) -> None:
    """A port URL with a password or key is not logged when the reading connects again.

    Only the type of the error and its error number are logged, as when the entry
    is set up: the text of the error can have the secrets in another form.
    """
    entry = serial_entry(hass, port)
    protocol = _protocol()

    with patch(SERIAL_OPEN, return_value=(MagicMock(), protocol)):
        assert await async_set_up(hass, entry)
    with patch(SERIAL_OPEN, side_effect=error) as open_serial:
        # The connection is lost, and the reading connects again
        protocol.done.set_result(None)
        for _ in range(100):
            if open_serial.call_count:
                break
            await asyncio.sleep(0.01)
        assert open_serial.call_count

        assert f"Error connecting: {logged}" in caplog.text
        assert "SECRETWORD" not in caplog.text
        assert "SECRETKEY" not in caplog.text

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_error_text_is_logged_when_the_port_has_no_secrets(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """The text of the error of a port without secrets is logged, as before."""
    port = "socket://192.0.2.10:3001"
    entry = serial_entry(hass, port)
    protocol = _protocol()

    with patch(SERIAL_OPEN, return_value=(MagicMock(), protocol)):
        assert await async_set_up(hass, entry)
    with patch(SERIAL_OPEN, side_effect=RuntimeError(f"Unexpected for {port}")) as (
        open_serial
    ):
        protocol.done.set_result(None)
        for _ in range(100):
            if open_serial.call_count:
                break
            await asyncio.sleep(0.01)
        assert open_serial.call_count

        assert f"Error connecting: RuntimeError: Unexpected for {port}" in caplog.text

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_setup_hands_its_connection_to_the_reading(
    hass: HomeAssistant, pty: tuple[int, str]
) -> None:
    """The port opened by the setup is the one read, not opened a second time."""
    controller, port = pty
    opened: list[Any] = []
    entry = serial_entry(hass, port)

    # The mock counts each try, also one that fails, such as with the port in use
    with patch(SERIAL_OPEN, side_effect=_recording(opened)) as open_serial:
        assert await hass.config_entries.async_setup(entry.entry_id)
        # Opened by the setup itself, before it returned
        assert len(opened) == 1

        integration = entry.runtime_data.integration
        os.write(controller, read_fixture_bytes(KAIFA_LONG))
        for _ in range(500):
            if integration.counts.as_dict(is_connected=True)["valid_messages"]:
                break
            await asyncio.sleep(0.01)
        await hass.async_block_till_done()
        assert integration.counts.as_dict(is_connected=True)["valid_messages"]

        assert open_serial.call_count == 1
        assert integration.is_connected
        transport, _ = opened[0]
        assert not transport.is_closing()

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert transport.is_closing()


async def test_failed_setup_after_connecting_closes_the_port(
    hass: HomeAssistant, pty: tuple[int, str]
) -> None:
    """A setup that fails after the port is open closes it, to be opened again."""
    _, port = pty
    opened: list[Any] = []
    entry = serial_entry(hass, port)

    with (
        patch(SERIAL_OPEN, side_effect=_recording(opened)),
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            side_effect=RuntimeError("Sensor platform failed"),
        ),
    ):
        assert not await async_set_up(hass, entry)

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert len(opened) == 1
    transport, _ = opened[0]
    assert transport.is_closing()


async def test_connection_not_yet_read_is_closed_with_the_manager(
    hass: HomeAssistant,
) -> None:
    """An entry unloaded before the reading began does not leave the port open.

    In a setup the reading most often takes the connection at once, as the task
    starts eagerly, so this is tested on the manager itself.
    """
    transport = MagicMock()
    manager = await _manager(transport, _protocol())

    manager.close()

    transport.close.assert_called_once()


async def test_connection_is_closed_when_taking_it_fails(
    hass: HomeAssistant,
) -> None:
    """A port opened by a setup that then fails is not left open without an owner.

    The error is not one of the connection, so it is not told as a setting that
    cannot work: Home Assistant logs it as an error of the setup.
    """
    transport = MagicMock()
    message = "Not a reading"

    def fail(_: object) -> None:
        raise ValueError(message)

    with (
        patch(SERIAL_OPEN, return_value=(transport, _protocol())),
        pytest.raises(ValueError, match=message),
    ):
        await _serial_setup(fail)

    transport.close.assert_called_once()


async def test_closing_waits_for_the_connection_not_yet_read(
    hass: HomeAssistant,
) -> None:
    """A new try on the port waits until the first connection has let it go."""
    protocol = _protocol()
    manager = await _manager(MagicMock(), protocol)

    manager.close()
    waiting = asyncio.ensure_future(manager.wait_closed())
    for _ in range(50):
        await asyncio.sleep(0)
    assert not waiting.done()

    # The transport tells the protocol that the port is closed
    protocol.done.set_result(None)
    await asyncio.wait_for(waiting, 1)


# The errors of an entry that are not from the connection, with the placeholders
# the code gives
ENTRY_ERRORS = {
    "config_version_too_old": {"version"},
    "mqtt_no_topic": set(),
    "mqtt_not_available": set(),
}


@pytest.mark.parametrize("language", LANGUAGES)
def test_setup_errors_are_translated(language: str) -> None:
    """Each reason a setup or migration can end with has a text in each language."""
    exceptions = translations(language).get("exceptions", {})

    missing = [
        error
        for error in [*ConnectError, *ENTRY_ERRORS]
        if not exceptions.get(error, {}).get("message")
    ]

    assert missing == []


@pytest.mark.parametrize("language", LANGUAGES)
def test_entry_error_texts_have_the_placeholders_the_code_gives(language: str) -> None:
    """A text uses only the placeholders the error has, and all of them."""
    exceptions = translations(language)["exceptions"]

    assert {
        error: set(re.findall(r"{([^}]*)}", exceptions[error]["message"]))
        for error in ENTRY_ERRORS
    } == ENTRY_ERRORS


@pytest.mark.parametrize("language", LANGUAGES)
def test_setup_timeout_text_has_the_time_limit(language: str) -> None:
    """The text tells the limit the setup waits."""
    message = translations(language)["exceptions"]["timeout_connect"]["message"]

    assert f"{CONNECT_TIMEOUT:g}" in message
