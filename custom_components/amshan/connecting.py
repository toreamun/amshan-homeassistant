"""Why a connection to a meter on a serial port or the network could not be opened."""

from enum import StrEnum
import errno
import logging
from typing import TYPE_CHECKING, Any

import serialx

from homeassistant.exceptions import ConfigEntryNotReady

from .const import CONF_MQTT_TOPICS, CONF_SERIAL_PORT, CONF_TCP_HOST, CONF_TCP_PORT
from .meter_mqtt import mqtt_topics
from .metercon import is_network_connection, redact_serial_port

if TYPE_CHECKING:
    from collections.abc import Mapping


_LOGGER: logging.Logger = logging.getLogger(__name__)

# Opening the connection, before any data. Also a serial port, which serialx opens
# without blocking the event loop.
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
    ex: Exception, config: Mapping[str, Any], error: str, logger: logging.Logger
) -> None:
    """Log to logger that connecting with config failed with ex, shown as error.

    An error whose message explains the cause is logged for debugging, others
    as errors with the traceback. For a port with secrets only the type of the
    error and its error number are logged: the text of the error, and of the
    errors that led to it, can have the URL with the secrets in it.
    """
    name = connection_name(config)

    # The text of an entry that is not ready tells why, such as that ESPHome has
    # not loaded yet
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
