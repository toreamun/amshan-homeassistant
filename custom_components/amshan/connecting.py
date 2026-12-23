"""Opening the connection to a meter on a serial port or the network.

The setup of an entry opens the connection once, and the reading goes on with it,
so that a serial port or a ser2net connection is not opened, closed and opened
again. The config flow and the setup tell why a connection could not be opened
with the same reasons. An entry waiting for its USB serial port is set up again
when the port comes.
"""

import asyncio
from enum import StrEnum
import errno
import logging
from typing import TYPE_CHECKING, Any, override

from han import meter_connection
import serialx

from homeassistant.components import usb
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import callback
from homeassistant.exceptions import ConfigEntryError, ConfigEntryNotReady

from .const import (
    CONF_CONNECTION_CONFIG,
    CONF_CONNECTION_TYPE,
    CONF_MQTT_TOPICS,
    CONF_SERIAL_PORT,
    CONF_TCP_HOST,
    CONF_TCP_PORT,
    DOMAIN,
    ConnectionType,
)
from .meter_mqtt import mqtt_topics
from .metercon import (
    get_connection_factory,
    is_network_connection,
    redact_serial_port,
    redact_serial_port_secrets,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from han import common as han_type

    from homeassistant.core import HomeAssistant

    from .reading_counts import ReadingCounts

_LOGGER: logging.Logger = logging.getLogger(__name__)

# Opening the connection, before any data. Also a serial port, which serialx opens
# without blocking the event loop. The texts of timeout_connect say 10 seconds.
CONNECT_TIMEOUT = 10.0


class ConnectError(StrEnum):
    """Why a connection could not be opened, as the key of its text."""

    CANNOT_CONNECT = "cannot_connect"
    TIMEOUT_CONNECT = "timeout_connect"
    SERIAL_EXCEPTION_GENERAL = "serial_exception_general"
    SERIAL_PORT_NOT_FOUND = "serial_exception_errno_2"
    SERIAL_PERMISSION_DENIED = "serial_permission_denied"
    SERIAL_PORT_IN_USE = "serial_port_in_use"
    SERIAL_UNSUPPORTED_URL = "serial_unsupported_url"
    UNKNOWN = "unknown"


# Errors with a message that says what is wrong, so that the log is not needed
_ERRORS_THAT_EXPLAIN_THE_CAUSE = frozenset(
    {
        ConnectError.SERIAL_PORT_NOT_FOUND,
        ConnectError.SERIAL_PERMISSION_DENIED,
        ConnectError.SERIAL_PORT_IN_USE,
        ConnectError.SERIAL_UNSUPPORTED_URL,
    }
)


def connection_name(config: Mapping[str, Any]) -> str:
    """Return the topics, the host and port, or the serial port, without secrets.

    It is shown in the log, and in the texts of the config flow and the setup.
    """
    if CONF_MQTT_TOPICS in config:
        return ", ".join(mqtt_topics(config[CONF_MQTT_TOPICS]))
    if CONF_TCP_HOST in config:
        host = str(config[CONF_TCP_HOST])
        # An IPv6 address in brackets, so that the port can be told apart
        if ":" in host:
            host = f"[{host}]"
        return f"{host}:{config.get(CONF_TCP_PORT)}"
    # A serial port URL can have a key or a password, such as esphome://
    return redact_serial_port(str(config.get(CONF_SERIAL_PORT)))


def has_secrets(config: Mapping[str, Any]) -> bool:
    """Return whether the connection is a serial port URL with secrets."""
    if CONF_TCP_HOST in config:
        return False
    port = str(config.get(CONF_SERIAL_PORT))
    return redact_serial_port(port) != port


def _without_secrets(ex: Exception, config: Mapping[str, Any]) -> Exception:
    """Return the error with the secrets of the serial port URL out of its text.

    The library logs the text of an error when it connects again. The error is
    made again of the same type, with the secrets taken out of its arguments, so
    that the log tells the same as before. An error that cannot be made again
    without them becomes a ConnectionError with the rest of its text.
    """
    port = str(config.get(CONF_SERIAL_PORT))

    def redact(value: object) -> object:
        return (
            redact_serial_port_secrets(value, port) if isinstance(value, str) else value
        )

    without = ConnectionError(redact(str(ex)))
    try:
        made = type(ex)(*(redact(arg) for arg in ex.args))
        if isinstance(ex, OSError) and ex.filename is not None:
            # The fourth argument is the error number of Windows
            names = [redact(ex.filename)]
            if ex.filename2 is not None:
                names += [None, redact(ex.filename2)]
            made = type(ex)(*made.args, *names)
        # Not an error that puts the secrets in its text again
        text = str(made)
    except Exception:  # noqa: BLE001 - an error type that takes other arguments
        return without
    return made if redact(text) == text else without


def _is_unknown_serial_url_type(port: str) -> bool:
    """Return whether serialx has no way to open a port given as this URL.

    Asked of serialx when it has failed, as the error it raises for an unknown
    URL type is not among the names it exports.
    """
    try:
        serialx.get_serial_classes(port)
    except serialx.SerialException:
        return True
    except ValueError:
        # Not a URL that can be read, which is another error
        return False
    return False


def connection_error(ex: Exception, config: Mapping[str, Any]) -> ConnectError:  # noqa: PLR0911
    """Return why connecting with config failed with ex.

    For a connection over the network, which is TCP or a serial port given as a
    network URL, every OSError is a failed connection.

    For a local port, serialx raises an OSError, mostly that of the system, for
    a port it cannot open, and an error of its own, which is not an OSError,
    for a URL or a setting it does not have.

    ConfigEntryNotReady from the serial proxy of an ESPHome device that is not
    loaded is a failed connection too.
    """
    if isinstance(ex, OSError):
        if is_network_connection(config):
            return ConnectError.CANNOT_CONNECT
        if ex.errno == errno.EBUSY:
            # Locked or taken by another reader
            return ConnectError.SERIAL_PORT_IN_USE
        if ex.errno in (errno.ENOENT, errno.ENODEV, errno.ENXIO):
            # Also the device file left behind by a device that is unplugged
            return ConnectError.SERIAL_PORT_NOT_FOUND
        if isinstance(ex, PermissionError):
            return ConnectError.SERIAL_PERMISSION_DENIED
        return ConnectError.SERIAL_EXCEPTION_GENERAL
    if isinstance(ex, ConfigEntryNotReady) and is_network_connection(config):
        # The serial proxy of an ESPHome device that is not loaded yet
        return ConnectError.CANNOT_CONNECT
    if CONF_TCP_HOST in config:
        # Not a serial port, so no error of one
        return ConnectError.UNKNOWN
    if isinstance(ex, serialx.SerialException):
        if _is_unknown_serial_url_type(str(config.get(CONF_SERIAL_PORT))):
            return ConnectError.SERIAL_UNSUPPORTED_URL
        # A setting serialx does not have
        return ConnectError.SERIAL_EXCEPTION_GENERAL
    if isinstance(ex, ValueError):
        # An invalid port name or setting
        return ConnectError.SERIAL_EXCEPTION_GENERAL
    return ConnectError.UNKNOWN


def log_connection_error(
    ex: BaseException,
    config: Mapping[str, Any],
    error: str,
    logger: logging.Logger,
    *,
    explained: bool | None = None,
) -> None:
    """Log to logger that connecting with config failed with ex, shown as error.

    An error whose message explains the cause is logged for debugging, others
    as errors with the traceback. explained tells which it is, when not by the
    error. For a port with secrets only the type of the error and its error
    number are logged, without the traceback: the text of the error, and of the
    errors that led to it, can have the URL with the secrets in it.
    """
    name = connection_name(config)

    # ConfigEntryNotReady from the serial proxy of ESPHome tells why in its text,
    # such as that the ESPHome device is not loaded yet
    if explained is None:
        explained = error in _ERRORS_THAT_EXPLAIN_THE_CAUSE or isinstance(
            ex, ConfigEntryNotReady
        )
    if has_secrets(config):
        kind = type(ex).__name__
        if isinstance(ex, OSError) and ex.errno is not None:
            kind += f", {errno.errorcode.get(ex.errno, ex.errno)}"
        logger.log(
            logging.DEBUG if explained else logging.ERROR,
            "Error (%s) when connecting to HAN-port %s. The text of the error is "
            "left out, as the port has secrets",
            kind,
            name,
        )
    elif explained:
        logger.debug("Error when connecting to HAN-port %s: %r", name, ex)
    else:
        logger.error(
            "Error (%s) when connecting to HAN-port %s",
            type(ex).__name__,
            name,
            exc_info=ex,
        )


class OpenError(Exception):
    """A connection that could not be opened, with why."""

    def __init__(self, error: ConnectError, cause: BaseException) -> None:
        """Keep why, and the error the connection failed with."""
        super().__init__(error)
        self.error = error
        self.cause = cause


async def async_open[T](
    open_connection: Callable[[], Awaitable[T]], config: Mapping[str, Any]
) -> T:
    """Open a connection with config within CONNECT_TIMEOUT, or raise OpenError.

    OpenError is not chained to the error, as its text can have secrets. A
    CancelledError is raised as it is when the task was cancelled. On the limit,
    open_connection is cancelled and must not leave a connection open.
    """
    task = asyncio.current_task()
    cancelling = task.cancelling() if task else 0
    time_limit = asyncio.timeout(CONNECT_TIMEOUT)
    try:
        async with time_limit:
            return await open_connection()
    except (Exception, asyncio.CancelledError) as ex:
        if task is not None and task.cancelling() > cancelling:
            # A cancel from outside wins, also over an error of the connection as
            # it was closed. The limit takes its own cancel back as it ends.
            if isinstance(ex, asyncio.CancelledError):
                raise
            raise asyncio.CancelledError from None
        if isinstance(ex, asyncio.CancelledError):
            # Not cancelled from outside, such as an ESPHome serial proxy that
            # lost its device: a failed connection, as when the reading connects
            # again
            raise OpenError(ConnectError.CANNOT_CONNECT, ex) from None
        # The limit, also when the connection failed in another way as it was
        # cancelled. A TimeoutError of the network or the device, an OSError, is
        # an error of the connection.
        if time_limit.expired():
            raise OpenError(ConnectError.TIMEOUT_CONNECT, ex) from None
        raise OpenError(connection_error(ex, config), ex) from None


def _is_permanent(
    ex: BaseException, config: Mapping[str, Any], error: ConnectError
) -> bool:
    """Return whether connecting will fail the same way until the entry is changed.

    So it is for a URL type serialx does not have, and for a local port whose
    name or settings it does not take: its own error or a ValueError, not an
    OSError. A port that is gone, in use or without access can come back, or be
    given access, without a change. Over the network, serialx raises its own
    error also for what can pass, such as an ESPHome serial proxy without its
    device attached yet.

    esphome-hass:// is known before ESPHome is loaded: usb, which this
    integration depends on, has it until then, as not ready.
    """
    return error is ConnectError.SERIAL_UNSUPPORTED_URL or (
        error is ConnectError.SERIAL_EXCEPTION_GENERAL
        and not isinstance(ex, OSError)
        and not is_network_connection(config)
    )


# Errors whose text tells to see the log for the cause. The others are logged
# for debugging: the text on the card tells why, and Home Assistant logs the
# reason at info level when it retries. The config flow logs a failed connection
# as an error, as it does not retry.
_LOGGED_ERRORS = frozenset(
    {ConnectError.SERIAL_EXCEPTION_GENERAL, ConnectError.UNKNOWN}
)

# The error last logged for each port, by its name without secrets. Home
# Assistant retries a setup without end, so the same error is logged as an error
# once, until the port has been opened.
_last_logged: dict[str, ConnectError] = {}


def _setup_error(
    ex: BaseException, config: Mapping[str, Any], error: ConnectError
) -> ConfigEntryError | ConfigEntryNotReady:
    """Return the error to end the setup with, after logging ex.

    The errors whose text tells to see the log are logged as errors, once for
    each port until it is opened. The others are logged for debugging.
    """
    name = connection_name(config)
    logged = error in _LOGGED_ERRORS
    log_as_error = logged and _last_logged.get(name) is not error
    if logged:
        _last_logged[name] = error
    log_connection_error(ex, config, error, _LOGGER, explained=not log_as_error)
    kind = ConfigEntryError if _is_permanent(ex, config, error) else ConfigEntryNotReady
    # The message is the reason in the log, and on the card when the text is not
    # loaded. Without the text of ex, which can have secrets.
    return kind(
        f"Could not open HAN-port {name} ({error})",
        translation_domain=DOMAIN,
        translation_key=error.value,
        translation_placeholders={"port": name},
    )


class _ConnectionManager(meter_connection.ConnectionManager):
    """A connection manager that begins with the connection the setup opened.

    close() hands a first connection that is not read to the library as its
    own, which is not in the API of amshan 2.4.0: the tests that the connection
    not yet read is closed, and waited for, tell if another version does not.
    """

    def __init__(
        self,
        first: meter_connection.MeterTransportProtocol,
        connect: meter_connection.AsyncConnectionFactory,
    ) -> None:
        self._unused_first: meter_connection.MeterTransportProtocol | None = first
        self._connect = connect
        super().__init__(self._first_or_new)

    async def _first_or_new(self) -> meter_connection.MeterTransportProtocol:
        if (first := self._unused_first) is not None:
            self._unused_first = None
            return first
        return await self._connect()

    @override
    def close(self) -> None:
        """Close as the library does, also the first connection if it is not read.

        The library then closes it as its own, so that wait_closed() waits until
        the port is let go.
        """
        if (first := self._unused_first) is not None:
            self._unused_first = None
            self._connection = first
        super().close()


async def async_setup_meter_connection(
    config: Mapping[str, Any],
    measure_queue: asyncio.Queue[han_type.MeterMessageBase],
    on_connected: Callable[[asyncio.BaseTransport], None],
    counts: ReadingCounts,
) -> meter_connection.ConnectionManager:
    """Open the connection to the meter, and return a manager that goes on with it.

    on_connected gets the transport of each new connection. Raises
    ConfigEntryNotReady when the connection cannot be opened now, and
    ConfigEntryError when it cannot be opened until the entry is changed. Data is
    not waited for.
    """

    async def open_connection() -> meter_connection.MeterTransportProtocol:
        connection_factory = get_connection_factory(
            config, measure_queue, counts.new_reader()
        )
        try:
            return await connection_factory()
        except Exception:
            counts.connection_failed()
            raise

    def take(
        connection: meter_connection.MeterTransportProtocol,
    ) -> meter_connection.MeterTransportProtocol:
        transport, _ = connection
        try:
            counts.connected()
            on_connected(transport)
        except BaseException:
            # Not left open without an owner, holding the port
            transport.close()
            raise
        return connection

    async def connect() -> meter_connection.MeterTransportProtocol:
        try:
            connection = await open_connection()
        except Exception as ex:
            if not has_secrets(config):
                raise
            # Not chained to the error with the secrets
            raise _without_secrets(ex, config) from None
        return take(connection)

    try:
        opened = await async_open(open_connection, config)
    except OpenError as failed:
        raise _setup_error(failed.cause, config, failed.error) from None
    _last_logged.pop(connection_name(config), None)

    # Not among the errors of the connection: an error here is not of the port
    return _ConnectionManager(take(opened), connect)


@callback
def async_listen_for_usb_ports(hass: HomeAssistant) -> None:
    """Set up an entry waiting for its USB serial port again when the port comes.

    Home Assistant tries a setup again up to 10 minutes apart. An entry that is
    loaded connects again by itself, within a minute, and one with an error is not
    tried again by Home Assistant either, so they are left as they are. A port is
    named by its by-id link, when it has one, and by its /dev/tty device; a port
    stored by another link is not found. At start, usb tells of every port there as
    added, so an entry waiting for a port that is there, as when it was locked, is
    set up again then.
    """

    @callback
    def port_event(
        added: set[usb.USBDevice],
        removed: set[usb.USBDevice],  # noqa: ARG001 - a port that goes is left to the reading
    ) -> None:
        # The scan of usb can come after the stop, and the retry of Home
        # Assistant does not set up an entry then either
        if hass.is_stopping:
            return
        names = {name for port in added for name in (port.device, port.resolved_device)}
        for entry in hass.config_entries.async_entries(DOMAIN):
            if (
                entry.state is ConfigEntryState.SETUP_RETRY
                and entry.data[CONF_CONNECTION_TYPE] == ConnectionType.SERIAL.value
                and entry.data[CONF_CONNECTION_CONFIG][CONF_SERIAL_PORT] in names
            ):
                _LOGGER.debug(
                    "HAN-port %s came, setting up its entry again",
                    connection_name(entry.data[CONF_CONNECTION_CONFIG]),
                )
                hass.config_entries.async_schedule_reload(entry.entry_id)

    usb.async_register_port_event_callback(hass, port_event)
