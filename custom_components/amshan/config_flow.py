"""Config flow for AMS HAN meter integration."""

import asyncio
import errno
from ipaddress import ip_address
import logging
import math
import os
from pathlib import Path
import socket
from typing import TYPE_CHECKING, Any, assert_never, override
from urllib.parse import urlsplit

from han import autodecoder, common as han_type, obis_map
import probatio
import serialx

from homeassistant import config_entries
from homeassistant.components import mqtt
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.util.network import is_host_valid, is_ip_address

from . import (
    CONFIG_VERSION,
    ConnectionType,
    MeterInfo,
    is_live_energy_interval,
    is_scale_factor,
    live_energy_interval,
)
from .const import (
    CONF_CONNECTION_CONFIG,
    CONF_CONNECTION_TYPE,
    CONF_METER_INFO,
    CONF_MQTT_TOPICS,
    CONF_OPTIONS_LIVE_ENERGY_INTERVAL,
    CONF_OPTIONS_SCALE_FACTOR,
    CONF_SERIAL_BAUDRATE,
    CONF_SERIAL_BYTESIZE,
    CONF_SERIAL_DSRDTR,
    CONF_SERIAL_PARITY,
    CONF_SERIAL_PORT,
    CONF_SERIAL_RTSCTS,
    CONF_SERIAL_STOPBITS,
    CONF_SERIAL_XONXOFF,
    CONF_TCP_HOST,
    CONF_TCP_PORT,
    DOMAIN,
)
from .metercon import (
    TCP_SERIAL_URL_SCHEMES,
    get_connection_factory,
    get_meter_messages,
    is_network_connection,
    mqtt_topics,
    redact_serial_port,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from homeassistant.config_entries import ConfigFlowResult

_LOGGER = logging.getLogger(__name__)


# max number of frames to search for needed meter information
# Some meters sends 3 frames containing minimal of data between larger frames. Skip.
# Some frames may be abortet correctly. Add some for that.
# A max count of 4 should be the normal situation, but a little more is more robust.
MAX_FRAME_SEARCH_COUNT = 6

# Kamstrup sends data frame every 10 sec. Aidon every 2.5 sec. Kaifa evry 2 sec.
MAX_FRAME_WAIT_TIME = 12.0
# Opening the connection, before waiting for frames. Also a serial port, which
# serialx opens without blocking the event loop.
MAX_CONNECT_WAIT_TIME = 10.0
# For the connection to be closed after it is tried. serialx releases a serial
# port a moment after close().
MAX_CLOSE_WAIT_TIME = 2.0
# The highest baud rate Linux has a name for (B4000000)
MAX_BAUD_RATE = 4_000_000
MIN_BAUD_RATE = 50

# Error codes
# Use the key base if you want to show an error unrelated to a specific field.
# The specified errors need to refer to a key in a translation file.
VALIDATION_ERROR_BASE = "base"
VALIDATION_ERROR_CONNECT = "cannot_connect"
VALIDATION_ERROR_TIMEOUT_CONNECT = "timeout_connect"
VALIDATION_ERROR_UNKNOWN = "unknown"
VALIDATION_ERROR_TIMEOUT_READ_MESSAGE = "timeout_read_messages"
VALIDATION_ERROR_HOST_CHECK = "host_check"
VALIDATION_ERROR_VOLUPTUOUS_BASE = "voluptuous_"
VALIDATION_ERROR_SERIAL_EXCEPTION_GENERAL = "serial_exception_general"
VALIDATION_ERROR_SERIAL_EXCEPTION_ERRNO_2 = "serial_exception_errno_2"
VALIDATION_ERROR_SERIAL_PERMISSION_DENIED = "serial_permission_denied"
VALIDATION_ERROR_SERIAL_PORT_IN_USE = "serial_port_in_use"
VALIDATION_ERROR_SERIAL_UNSUPPORTED_URL = "serial_unsupported_url"
VALIDATION_ERROR_MQTT_NOT_AVAILAVLE = "mqtt_not_available"
VALIDATION_ERROR_MQTT_INVALID_SUBSCRIBE_TOPIC = "invalid_subscribe_topic"


class AmsHanConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for amshan."""

    VERSION = CONFIG_VERSION

    def __init__(self) -> None:
        """Initialize AmsHanConfigFlow class."""
        self._validator = ConfigFlowValidation()

    @staticmethod
    @callback
    @override
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        """Get options flow handler."""
        return AmsHanOptionsFlowHandler()

    @override
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step."""
        errors = {}
        if user_input is not None:
            connection_type = self._validator.validate_connection_type_input(user_input)

            if connection_type == ConnectionType.NETWORK:
                return await self.async_step_network_connection()

            if connection_type == ConnectionType.SERIAL:
                return await self.async_step_serial_connection()

            if connection_type == ConnectionType.MQTT:
                if self._is_mqtt_available():
                    return await self.async_step_hass_mqtt_connection()
                errors[VALIDATION_ERROR_BASE] = VALIDATION_ERROR_MQTT_NOT_AVAILAVLE

        return self.async_show_form(
            step_id="user",
            data_schema=probatio.Schema(
                {probatio.Required("type"): probatio.In(["serial", "network", "MQTT"])}
            ),
            errors=errors,
        )

    async def async_step_serial_connection(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the serial_connection step."""
        if user_input:
            entry_result = await self._async_try_create_entry(
                ConnectionType.SERIAL, user_input
            )
            if entry_result:
                return entry_result
        else:
            # set defaults
            port = await self.hass.async_add_executor_job(
                self._try_get_first_available_serial
            )

            user_input = {
                CONF_SERIAL_PORT: port or "",
                CONF_SERIAL_BAUDRATE: 2400,
                CONF_SERIAL_PARITY: "N",
                CONF_SERIAL_BYTESIZE: "8",
                CONF_SERIAL_STOPBITS: "1",
                CONF_SERIAL_XONXOFF: False,
                CONF_SERIAL_RTSCTS: False,
                CONF_SERIAL_DSRDTR: False,
            }

        return self.async_show_form(
            step_id="serial_connection",
            data_schema=probatio.Schema(
                {
                    probatio.Required(
                        CONF_SERIAL_PORT, default=user_input[CONF_SERIAL_PORT]
                    ): cv.string,
                    probatio.Optional(
                        CONF_SERIAL_BAUDRATE, default=user_input[CONF_SERIAL_BAUDRATE]
                    ): cv.positive_int,
                    probatio.Optional(
                        CONF_SERIAL_PARITY, default=user_input[CONF_SERIAL_PARITY]
                    ): probatio.In(["N", "E", "O"]),
                    # use string as workaround gui bug
                    probatio.Optional(
                        CONF_SERIAL_BYTESIZE, default=user_input[CONF_SERIAL_BYTESIZE]
                    ): probatio.In(["5", "6", "7", "8"]),
                    # use string as workaround gui bug
                    probatio.Optional(
                        CONF_SERIAL_STOPBITS, default=user_input[CONF_SERIAL_STOPBITS]
                    ): probatio.In(["1", "1.5", "2"]),
                    probatio.Optional(
                        CONF_SERIAL_XONXOFF, default=user_input[CONF_SERIAL_XONXOFF]
                    ): cv.boolean,
                    probatio.Optional(
                        CONF_SERIAL_RTSCTS, default=user_input[CONF_SERIAL_RTSCTS]
                    ): cv.boolean,
                    probatio.Optional(
                        CONF_SERIAL_DSRDTR, default=user_input[CONF_SERIAL_DSRDTR]
                    ): cv.boolean,
                }
            ),
            errors=self._validator.errors,
        )

    async def async_step_network_connection(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the network_connection step."""
        if user_input:
            entry_result = await self._async_try_create_entry(
                ConnectionType.NETWORK, user_input
            )
            if entry_result:
                return entry_result
        else:
            # set defaults
            user_input = {
                CONF_TCP_HOST: "",
                CONF_TCP_PORT: None,
            }

        return self.async_show_form(
            step_id="network_connection",
            data_schema=probatio.Schema(
                {
                    probatio.Required(
                        CONF_TCP_HOST, default=user_input[CONF_TCP_HOST]
                    ): cv.string,
                    probatio.Required(
                        CONF_TCP_PORT, default=user_input[CONF_TCP_PORT]
                    ): cv.positive_int,
                }
            ),
            errors=self._validator.errors,
        )

    async def async_step_hass_mqtt_connection(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle hass_mqtt_connection step."""
        if user_input:
            entry_result = await self._async_try_create_entry(
                ConnectionType.MQTT, user_input
            )
            if entry_result:
                return entry_result
        else:
            # set defaults
            user_input = {
                CONF_MQTT_TOPICS: "",
            }

        return self.async_show_form(
            step_id="hass_mqtt_connection",
            data_schema=probatio.Schema(
                {
                    probatio.Required(
                        CONF_MQTT_TOPICS, default=user_input[CONF_MQTT_TOPICS]
                    ): cv.string,
                }
            ),
            errors=self._validator.errors,
        )

    async def _async_try_create_entry(
        self, connection_type: ConnectionType, user_input: dict[str, Any]
    ) -> ConfigFlowResult | None:
        config = dict(user_input)  # create a copy to be able to make changes
        if connection_type == ConnectionType.SERIAL:
            # serialx skips blanks before a URL, so they are not part of the port
            config[CONF_SERIAL_PORT] = config[CONF_SERIAL_PORT].strip()
            config[CONF_SERIAL_BYTESIZE] = int(config[CONF_SERIAL_BYTESIZE])
            config[CONF_SERIAL_STOPBITS] = float(config[CONF_SERIAL_STOPBITS])
        elif connection_type == ConnectionType.NETWORK:
            config[CONF_TCP_PORT] = int(config[CONF_TCP_PORT])
        elif connection_type == ConnectionType.MQTT:
            config[CONF_MQTT_TOPICS] = ",".join(mqtt_topics(config[CONF_MQTT_TOPICS]))

        # A connection of an entry without a unique id is that entry's alone,
        # whatever meter would be read. It is not tried, as a try could take the
        # connection from the entry: ser2net takes one client by default.
        if any(
            entry.unique_id is None
            for entry in self._entries_on_connection(connection_type, config)
        ):
            return self.async_abort(reason="already_configured")

        meter_info = await self._validator.async_validate_connection_input(
            self.hass,
            connection_type,
            config,
        )

        if not self._validator.errors and meter_info:
            # Without a unique id, the connection tells the meter: an entry without
            # one has its connection to itself, and a meter without one gets a
            # connection nobody uses. Either may be the same meter, set up once from
            # a list with its meter id and once from a list without it. Meters with
            # a meter id can share a connection, as it can carry several meters.
            on_connection = self._entries_on_connection(connection_type, config)
            if meter_info.unique_id:
                await self.async_set_unique_id(meter_info.unique_id)
                self._abort_if_unique_id_configured()

                # Checked again, for an entry made while the meter was read
                if any(entry.unique_id is None for entry in on_connection):
                    return self.async_abort(reason="already_configured")
            elif on_connection:
                return self.async_abort(reason="already_configured")

            return self.async_create_entry(
                title=f"{meter_info.name} ({connection_type.name.lower()})",
                data={
                    CONF_CONNECTION_TYPE: connection_type.value,
                    CONF_CONNECTION_CONFIG: config,
                    CONF_METER_INFO: meter_info.as_dict(),
                },
            )

        return None

    def _entries_on_connection(
        self, connection_type: ConnectionType, config: dict[str, Any]
    ) -> list[config_entries.ConfigEntry]:
        # Across connection types, as a serial port URL can be a network connection
        key = _connection_key(connection_type, config)
        return [
            entry
            for entry in self._async_current_entries(include_ignore=False)
            if _entry_connection_key(entry) == key
        ]

    def _is_mqtt_available(self) -> bool:
        return mqtt.DOMAIN in self.hass.config.components

    @staticmethod
    def _try_get_first_available_serial() -> str | None:
        try:
            # udev links only USB serial devices (ttyUSB, ttyACM) here,
            # so the folder is often missing
            with os.scandir(Path("/dev/serial/by-id")) as entries:
                devices = [entry.path for entry in entries if entry.is_symlink()]
        except OSError:
            return None

        for device in devices:
            try:
                # Open to test if port is available: entering the port opens it,
                # as making the port object does not. The lock comes before
                # serialx sets up the port, so a port locked by another reader,
                # such as this integration, is left alone.
                with serialx.serial_for_url(device, exclusive=True):
                    pass
            except (OSError, serialx.SerialException, ValueError, RuntimeError) as ex:
                _LOGGER.debug("Serial port %s is not suggested: %r", device, ex)
            except Exception:
                # Skip the port whatever the error is, as it is only a suggestion
                _LOGGER.warning(
                    "Unexpected error when trying serial port %s",
                    device,
                    exc_info=True,
                )
            else:
                return device

        return None


def _connection_key(connection_type: ConnectionType, config: dict[str, Any]) -> object:
    """Return what tells a connection apart: the port, host and port, or topics.

    A serial port URL to a host and port over TCP has the key of a network
    connection to that host and port, as a server such as ser2net takes one
    client by default.
    """
    if connection_type == ConnectionType.SERIAL:
        # An entry stored before the setup removed the blanks may still have them
        port = config[CONF_SERIAL_PORT].strip()
        return _tcp_url_key(port) or (ConnectionType.SERIAL, port)
    if connection_type == ConnectionType.NETWORK:
        return _network_key(config[CONF_TCP_HOST], int(config[CONF_TCP_PORT]))
    return (ConnectionType.MQTT, frozenset(mqtt_topics(config[CONF_MQTT_TOPICS])))


def _entry_connection_key(entry: config_entries.ConfigEntry) -> object:
    """Return the connection key of an entry, or None if it cannot be read.

    No new connection has the key None, so such an entry stops no setup.
    """
    try:
        connection_type = ConnectionType(entry.data[CONF_CONNECTION_TYPE])
        return _connection_key(connection_type, entry.data[CONF_CONNECTION_CONFIG])
    except (KeyError, ValueError, TypeError, AttributeError) as ex:
        # Only the type of the error, as its text can have a value of the entry
        _LOGGER.debug(
            "Entry %s has no connection that can be read, so it is not compared (%s)",
            entry.entry_id,
            type(ex).__name__,
        )
        return None


def _network_key(host: str, port: int) -> tuple[ConnectionType, str, int]:
    return (ConnectionType.NETWORK, _host_key(host), port)


def _tcp_url_key(port: str) -> tuple[ConnectionType, str, int] | None:
    """Return the network key of a serial port URL to a host and port over TCP.

    None for a local port, for another URL type, and for a URL without a host or
    a valid port. esphome:// is left out: its port is that of the ESPHome API.
    """
    try:
        url = urlsplit(port)
        if (
            url.scheme in TCP_SERIAL_URL_SCHEMES
            and url.hostname
            and url.port is not None
        ):
            return _network_key(url.hostname, url.port)
    except ValueError:
        # A host in brackets that is not an IPv6 address, or a port that is not
        # a number from 0 to 65535
        pass
    return None


def _host_key(host: str) -> str:
    """Return an IP address in its short form, or a host name in lower case."""
    try:
        return ip_address(host).compressed
    except ValueError:
        return host.lower()


def _host(value: Any) -> str:
    """Validate an IP address or host name, before the address lookup.

    A host name is checked in the ASCII form the lookup uses (idna). An underscore
    is accepted inside a label, as some local names have one.
    """
    host = cv.string(value)
    if is_ip_address(host):
        return host
    try:
        valid = is_host_valid(host.encode("idna").decode("ascii").replace("_", "-"))
    except UnicodeError:
        valid = False
    if not valid:
        msg = "Invalid IP address or host name"
        raise probatio.Invalid(msg)
    return host


# Errors with a message that says what is wrong, so that the log is not needed
_ERRORS_THAT_EXPLAIN_THE_CAUSE = frozenset(
    {
        VALIDATION_ERROR_SERIAL_EXCEPTION_ERRNO_2,
        VALIDATION_ERROR_SERIAL_PERMISSION_DENIED,
        VALIDATION_ERROR_SERIAL_PORT_IN_USE,
        VALIDATION_ERROR_SERIAL_UNSUPPORTED_URL,
    }
)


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


def _connection_error(ex: Exception, config: Mapping[str, Any]) -> str:  # noqa: PLR0911
    """Return the error to show when connecting with config fails with ex.

    For a connection over the network, which is TCP or a serial port given as a
    network URL, every OSError is a failed connection.

    For a local port, serialx raises an OSError, mostly that of the system, for
    a port it cannot open, and an error of its own, which is not an OSError,
    for a URL or a setting it does not have.
    """
    if isinstance(ex, OSError):
        if is_network_connection(config):
            return VALIDATION_ERROR_CONNECT
        if ex.errno == errno.EBUSY:
            # Locked or taken by another reader
            return VALIDATION_ERROR_SERIAL_PORT_IN_USE
        if ex.errno in (errno.ENOENT, errno.ENODEV, errno.ENXIO):
            # Also the device file left behind by a device that is unplugged
            return VALIDATION_ERROR_SERIAL_EXCEPTION_ERRNO_2
        if isinstance(ex, PermissionError):
            return VALIDATION_ERROR_SERIAL_PERMISSION_DENIED
        return VALIDATION_ERROR_SERIAL_EXCEPTION_GENERAL
    if CONF_TCP_HOST in config:
        # Not a serial port, so no error of one
        return VALIDATION_ERROR_UNKNOWN
    if isinstance(ex, serialx.SerialException):
        if _is_unknown_serial_url_type(str(config.get(CONF_SERIAL_PORT))):
            return VALIDATION_ERROR_SERIAL_UNSUPPORTED_URL
        # A setting serialx does not have
        return VALIDATION_ERROR_SERIAL_EXCEPTION_GENERAL
    if isinstance(ex, ValueError):
        # An invalid port name or setting
        return VALIDATION_ERROR_SERIAL_EXCEPTION_GENERAL
    return VALIDATION_ERROR_UNKNOWN


def _connection_name(config: Mapping[str, Any]) -> str:
    """Return the port or host of the connection for the log, without secrets."""
    if CONF_TCP_HOST in config:
        return f"{config[CONF_TCP_HOST]}:{config.get(CONF_TCP_PORT)}"
    # A serial port URL can have a key or a password, such as esphome://
    return redact_serial_port(str(config.get(CONF_SERIAL_PORT)))


def _has_secrets(config: Mapping[str, Any]) -> bool:
    """Return whether the connection is a serial port URL with secrets."""
    if CONF_TCP_HOST in config:
        return False
    port = str(config.get(CONF_SERIAL_PORT))
    return redact_serial_port(port) != port


def _log_connection_error(ex: Exception, config: Mapping[str, Any], error: str) -> None:
    """Log that connecting with config failed with ex, shown as error.

    An error whose message explains the cause is logged for debugging, others
    as errors with the traceback. For a port with secrets only the type of the
    error and its error number are logged: the text of the error, and of the
    errors that led to it, can have the URL with the secrets in it.
    """
    name = _connection_name(config)
    explained = error in _ERRORS_THAT_EXPLAIN_THE_CAUSE
    if _has_secrets(config):
        kind = type(ex).__name__
        if isinstance(ex, OSError) and ex.errno is not None:
            kind += f", {errno.errorcode.get(ex.errno, ex.errno)}"
        _LOGGER.log(
            logging.DEBUG if explained else logging.ERROR,
            "Error (%s) when connecting to HAN-port %s. The text of the error is "
            "left out, as the port has secrets",
            kind,
            name,
        )
    elif explained:
        _LOGGER.debug("Error when connecting to HAN-port %s: %r", name, ex)
    else:
        _LOGGER.error(
            "Error (%s) when connecting to HAN-port %s",
            type(ex).__name__,
            name,
            exc_info=ex,
        )


class ConfigFlowValidation:
    """ConfigFlow input validation."""

    def __init__(self) -> None:
        """Initialize ConfigFlowValidation class."""
        self.errors: dict[str, Any] = {}

    def _set_base_error(self, error_key: str) -> None:
        """Show an error unrelated to a specific field.

        :param error_key: error key that needs to refer to a key in a translation file.
        """
        self.errors[VALIDATION_ERROR_BASE] = error_key

    async def _async_get_meter_info(
        self, measure_queue: asyncio.Queue[han_type.MeterMessageBase]
    ) -> MeterInfo | None:
        """Decode meter data stream and return meter information, or None if none came.

        None, not a TimeoutError, so that a TimeoutError raised while decoding is
        an unexpected error, and not taken as no data.
        """
        decoder = autodecoder.AutoDecoder()

        # A short list can give the manufacturer without the meter id, which comes in
        # a longer list some seconds later. After the first such list, lists are read
        # for at most MAX_FRAME_WAIT_TIME more. If none of them has the id, as for
        # meters that never send it, the meter info without the id is used. A P1
        # telegram holds all values each time, so after one without the id no
        # telegram with it is to be expected, and it is used at once.
        without_meter_id: MeterInfo | None = None
        deadline = 0.0
        loop = asyncio.get_running_loop()
        searched = 0
        while True:
            if without_meter_id is None:
                if searched == MAX_FRAME_SEARCH_COUNT:
                    break
                searched += 1
                wait = MAX_FRAME_WAIT_TIME
            else:
                wait = deadline - loop.time()
                if wait <= 0:
                    break

            measure = await self._async_try_get_message(measure_queue, wait)
            if measure is None:
                continue

            decoded_measure = decoder.decode_message(measure)
            if decoded_measure:
                if (
                    obis_map.FIELD_METER_MANUFACTURER_ID in decoded_measure
                    or obis_map.FIELD_METER_MANUFACTURER in decoded_measure
                ):
                    meter_info = MeterInfo.from_measure_data(decoded_measure)
                    if (
                        meter_info.meter_id
                        or measure.message_type == han_type.MeterMessageType.P1
                    ):
                        return meter_info
                    if without_meter_id is None:
                        deadline = loop.time() + MAX_FRAME_WAIT_TIME
                    without_meter_id = meter_info
                else:
                    _LOGGER.debug("Decoded measure data is missing required info")

        return without_meter_id

    async def _async_read_meter_info(
        self, measure_queue: asyncio.Queue[han_type.MeterMessageBase], source: str
    ) -> MeterInfo | None:
        """Return the meter information from the queue, or None with an error set.

        source names the connection in the log. An unexpected error is shown in
        the form, so that the setup can be tried again, instead of ending the flow.
        """
        try:
            meter_info = await self._async_get_meter_info(measure_queue)
        except Exception:
            _LOGGER.exception("Unexpected error when reading %s", source)
            self._set_base_error(VALIDATION_ERROR_UNKNOWN)
            return None
        if meter_info is None:
            self._set_base_error(VALIDATION_ERROR_TIMEOUT_READ_MESSAGE)
        return meter_info

    async def _async_try_get_message(
        self,
        measure_queue: asyncio.Queue[han_type.MeterMessageBase],
        wait: float | None = None,
    ) -> han_type.MeterMessageBase | None:
        # Read here, not as the default value, so that tests can patch it
        if wait is None:
            wait = MAX_FRAME_WAIT_TIME
        # Catch the TimeoutError outside the timeout block: inside it the timeout is
        # still a CancelledError, and catching that would also swallow a real
        # cancellation of the flow.
        try:
            async with asyncio.timeout(wait):
                return await measure_queue.get()
        except TimeoutError:
            _LOGGER.debug("Timeout waiting %.1f seconds for meter measure", wait)
            return None

    async def _async_validate_device_connection(
        self, user_input: dict[str, Any]
    ) -> MeterInfo | None:
        """Try to connect and get meter information to validate connection data."""
        measure_queue: asyncio.Queue[han_type.MeterMessageBase] = asyncio.Queue()
        connection_factory = get_connection_factory(user_input, measure_queue)

        name = _connection_name(user_input)

        time_limit = asyncio.timeout(MAX_CONNECT_WAIT_TIME)
        try:
            async with time_limit:
                transport, protocol = await connection_factory()
        # Every error is shown in the form, and logged by _log_connection_error
        except Exception as ex:  # noqa: BLE001
            if isinstance(ex, TimeoutError) and time_limit.expired():
                # Only this limit: a timeout of the network is an error of
                # the connection
                _LOGGER.debug(
                    "No connection to HAN-port %s within %.1f s",
                    name,
                    MAX_CONNECT_WAIT_TIME,
                )
                self._set_base_error(VALIDATION_ERROR_TIMEOUT_CONNECT)
                return None
            error = _connection_error(ex, user_input)
            self._set_base_error(error)
            _log_connection_error(ex, user_input, error)
            return None

        meter_info = None
        closed = False
        try:
            meter_info = await self._async_read_meter_info(
                measure_queue, f"HAN-port {name}"
            )
        finally:
            transport.close()
            # Wait until it is closed, so that the entry made next can open and
            # lock a serial port at once. serialx has wait_closed() for when
            # the port is free. On Linux it has let go of the port already when
            # the protocol is told that the connection is lost, but that is
            # not promised.
            wait_closed = getattr(transport, "wait_closed", None)
            try:
                async with asyncio.timeout(MAX_CLOSE_WAIT_TIME):
                    await (wait_closed() if wait_closed else protocol.done)
                closed = True
            except TimeoutError:
                pass

        if closed:
            return meter_info
        if is_network_connection(user_input):
            # Nothing is locked, so the entry can connect while this one closes
            _LOGGER.debug("HAN-port %s is not closed yet", name)
            return meter_info
        # A local port is still locked, and the entry could not open it
        _LOGGER.warning(
            "HAN-port %s is not closed %.1f s after it was tried, so it may "
            "still be locked. Try again",
            name,
            MAX_CLOSE_WAIT_TIME,
        )
        if meter_info is not None:
            self._set_base_error(VALIDATION_ERROR_CONNECT)
        return None

    async def _async_validate_mqtt_connection(
        self, hass: HomeAssistant, user_input: dict[str, Any]
    ) -> MeterInfo | None:
        measure_queue: asyncio.Queue[han_type.MeterMessageBase] = asyncio.Queue()

        @callback
        def message_received(mqtt_message: mqtt.ReceiveMessage) -> None:
            """Handle new MQTT messages."""
            for meter_message in get_meter_messages(mqtt_message):
                measure_queue.put_nowait(meter_message)

        topics = mqtt_topics(user_input[CONF_MQTT_TOPICS])
        unsubscribers: list[CALLBACK_TYPE] = []
        try:
            try:
                # One at a time, so those made before a failure are unsubscribed
                for topic in topics:
                    unsubscribers.append(  # noqa: PERF401
                        await mqtt.async_subscribe(
                            hass, topic, message_received, 1, encoding=None
                        )
                    )
            except HomeAssistantError as ex:
                # MQTT is loaded, but not set up or not enabled
                _LOGGER.debug("Could not subscribe to MQTT topic: %s", ex)
                self._set_base_error(VALIDATION_ERROR_MQTT_NOT_AVAILAVLE)
                return None
            return await self._async_read_meter_info(measure_queue, "MQTT")
        finally:
            # No wait after unsubscribing: setup can subscribe to the same topic
            # again at once (amshan #32), as Home Assistant handles that since
            # 2023.6, and for wildcard topics since 2026.10
            for unsubscribe in unsubscribers:
                unsubscribe()

    async def _async_validate_host_address(
        self, loop: asyncio.AbstractEventLoop, user_input: dict[str, Any]
    ) -> None:
        try:
            await loop.getaddrinfo(
                user_input[CONF_TCP_HOST],
                None,
                family=0,
                type=socket.SOCK_STREAM,
                proto=0,
                flags=0,
            )
        # A name idna cannot encode is stopped by the schema, before the lookup
        except OSError as ex:
            _LOGGER.debug(
                "Could not resolve host '%s': %s", user_input[CONF_TCP_HOST], ex
            )
            self.errors[CONF_TCP_HOST] = VALIDATION_ERROR_HOST_CHECK

    def _validate_topics(self, user_input: dict[str, Any]) -> None:
        topics = mqtt_topics(user_input[CONF_MQTT_TOPICS])
        if not topics:
            self.errors[CONF_MQTT_TOPICS] = (
                VALIDATION_ERROR_VOLUPTUOUS_BASE + CONF_MQTT_TOPICS
            )
            return
        for topic in topics:
            try:
                mqtt.valid_subscribe_topic(topic)
            except probatio.Invalid:
                self.errors[CONF_MQTT_TOPICS] = (
                    VALIDATION_ERROR_MQTT_INVALID_SUBSCRIBE_TOPIC
                )

    def _validate_schema(
        self, connection_type: ConnectionType, user_input: dict[str, Any]
    ) -> None:
        if connection_type == ConnectionType.SERIAL:
            schema = probatio.Schema(
                {
                    probatio.Required(CONF_SERIAL_PORT): cv.string,
                    probatio.Optional(CONF_SERIAL_BAUDRATE): probatio.All(
                        cv.positive_int,
                        probatio.Range(min=MIN_BAUD_RATE, max=MAX_BAUD_RATE),
                    ),
                },
                extra=probatio.ALLOW_EXTRA,
            )
        elif connection_type == ConnectionType.NETWORK:
            schema = probatio.Schema(
                {
                    probatio.Required(CONF_TCP_HOST): _host,
                    probatio.Required(CONF_TCP_PORT): cv.port,
                }
            )
        elif connection_type == ConnectionType.MQTT:
            schema = probatio.Schema(
                {
                    probatio.Required(CONF_MQTT_TOPICS): cv.string,
                }
            )
        else:
            assert_never(connection_type)

        # The serial port and the TCP port share the key "port", but not the text
        names = (
            {CONF_SERIAL_PORT: "serial_port"}
            if connection_type == ConnectionType.SERIAL
            else {}
        )
        try:
            schema(user_input)
        except probatio.MultipleInvalid as ex:
            for err in ex.errors:
                for element in err.path:
                    field = str(element)
                    self.errors[field] = VALIDATION_ERROR_VOLUPTUOUS_BASE + names.get(
                        field, field
                    )

    def validate_connection_type_input(
        self, user_input: dict[str, Any]
    ) -> ConnectionType:
        """Validate user input from first step."""
        self.errors = {}
        return ConnectionType[user_input["type"].upper()]

    async def async_validate_connection_input(
        self,
        hass: HomeAssistant,
        connection_type: ConnectionType,
        user_input: dict[str, Any],
    ) -> MeterInfo | None:
        """Validate user input from connection step and try connection."""
        self.errors = {}

        self._validate_schema(connection_type, user_input)

        if not self.errors and connection_type == ConnectionType.NETWORK:
            await self._async_validate_host_address(hass.loop, user_input)
        elif not self.errors and connection_type == ConnectionType.MQTT:
            self._validate_topics(user_input)

        if not self.errors and connection_type in (
            ConnectionType.NETWORK,
            ConnectionType.SERIAL,
        ):
            return await self._async_validate_device_connection(user_input)

        if not self.errors and connection_type == ConnectionType.MQTT:
            return await self._async_validate_mqtt_connection(hass, user_input)

        return None


class AmsHanOptionsFlowHandler(config_entries.OptionsFlowWithReload):
    """Config flow options handler."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage the options."""
        errors: dict[str, str] = {}
        options = self.config_entry.options
        stored = options.get(CONF_OPTIONS_SCALE_FACTOR)
        suggested = stored if is_scale_factor(stored) else 1.0
        suggested_interval: float = live_energy_interval(options)
        if user_input is not None:
            user_input = dict(user_input)
            scale_factor = user_input[CONF_OPTIONS_SCALE_FACTOR]
            if not is_scale_factor(scale_factor):
                errors[CONF_OPTIONS_SCALE_FACTOR] = "invalid_scale_factor"
            interval = user_input.get(CONF_OPTIONS_LIVE_ENERGY_INTERVAL)
            if interval is not None:
                # Read as a number, so decimals are rejected and not cut away
                if math.isfinite(interval) and interval == int(interval):
                    interval = int(interval)
                    user_input[CONF_OPTIONS_LIVE_ENERGY_INTERVAL] = interval
                if not is_live_energy_interval(interval):
                    errors[CONF_OPTIONS_LIVE_ENERGY_INTERVAL] = (
                        "invalid_live_energy_interval"
                    )
            if not errors:
                return self.async_create_entry(data={**options, **user_input})
            # Show what was given in both fields again, unless JSON cannot hold it
            if math.isfinite(scale_factor):
                suggested = scale_factor
            if interval is not None and math.isfinite(interval):
                suggested_interval = interval

        # Without a default, an omitted value fails instead of replacing the stored.
        # The interval is optional: omitted, the stored one is kept.
        schema = probatio.Schema(
            {
                probatio.Required(CONF_OPTIONS_SCALE_FACTOR): probatio.Coerce(float),
                probatio.Optional(CONF_OPTIONS_LIVE_ENERGY_INTERVAL): probatio.Coerce(
                    float
                ),
            }
        )
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                schema,
                {
                    CONF_OPTIONS_SCALE_FACTOR: suggested,
                    CONF_OPTIONS_LIVE_ENERGY_INTERVAL: suggested_interval,
                },
            ),
            errors=errors,
        )
