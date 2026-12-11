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

from han import autodecoder, common as han_type, obis_map
import probatio
import serial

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
from .metercon import get_connection_factory, get_meter_messages

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigFlowResult

_LOGGER = logging.getLogger(__name__)


# max number of frames to search for needed meter information
# Some meters sends 3 frames containing minimal of data between larger frames. Skip.
# Some frames may be abortet correctly. Add some for that.
# A max count of 4 should be the normal situation, but a little more is more robust.
MAX_FRAME_SEARCH_COUNT = 6

# Kamstrup sends data frame every 10 sec. Aidon every 2.5 sec. Kaifa evry 2 sec.
MAX_FRAME_WAIT_TIME = 12.0
# Opening the TCP connection, before waiting for frames. A serial port is opened
# without awaiting, so this cannot stop it.
MAX_CONNECT_WAIT_TIME = 10.0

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
            config[CONF_SERIAL_BYTESIZE] = int(config[CONF_SERIAL_BYTESIZE])
            config[CONF_SERIAL_STOPBITS] = float(config[CONF_SERIAL_STOPBITS])
        elif connection_type == ConnectionType.NETWORK:
            config[CONF_TCP_PORT] = int(config[CONF_TCP_PORT])
        elif connection_type == ConnectionType.MQTT:
            # strip empty elements
            topics = [
                x.strip() for x in config[CONF_MQTT_TOPICS].split(",") if x.strip()
            ]
            config[CONF_MQTT_TOPICS] = ",".join(topics)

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
        key = _connection_key(connection_type, config)
        return [
            entry
            for entry in self._async_current_entries(include_ignore=False)
            if entry.data.get(CONF_CONNECTION_TYPE) == connection_type.value
            and _connection_key(connection_type, entry.data[CONF_CONNECTION_CONFIG])
            == key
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
                # Open to test if port is available. The lock comes before
                # pyserial sets up the port, so a port locked by another reader,
                # such as this integration, is left alone.
                port = serial.Serial(device, exclusive=True)
            except serial.SerialException:
                # It has some error, skip this one
                continue
            else:
                port.close()
                return device

        return None


def _connection_key(connection_type: ConnectionType, config: dict[str, Any]) -> object:
    """Return what tells a connection apart: the port, host and port, or topics."""
    if connection_type == ConnectionType.SERIAL:
        return config[CONF_SERIAL_PORT]
    if connection_type == ConnectionType.NETWORK:
        return (_host_key(config[CONF_TCP_HOST]), int(config[CONF_TCP_PORT]))
    return frozenset(
        topic.strip() for topic in config[CONF_MQTT_TOPICS].split(",") if topic.strip()
    )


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
    ) -> MeterInfo:
        """Decode meter data stream and return meter information if available."""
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

        if without_meter_id is not None:
            return without_meter_id
        raise TimeoutError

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

        transport = None
        try:
            try:
                async with asyncio.timeout(MAX_CONNECT_WAIT_TIME):
                    transport, _ = await connection_factory()
            except TimeoutError as ex:
                _LOGGER.debug(
                    "Timeout when connecting to HAN-port (limit %.1f s): %s",
                    MAX_CONNECT_WAIT_TIME,
                    ex,
                )
                self._set_base_error(VALIDATION_ERROR_TIMEOUT_CONNECT)
                return None
            except serial.SerialException as ex:
                if ex.errno == errno.ENOENT:
                    # No such file or directory
                    self._set_base_error(VALIDATION_ERROR_SERIAL_EXCEPTION_ERRNO_2)
                    _LOGGER.debug(
                        "Serial exception when connecting to HAN-port: %s", ex
                    )
                else:
                    self._set_base_error(VALIDATION_ERROR_SERIAL_EXCEPTION_GENERAL)
                    _LOGGER.exception("Serial exception when connecting to HAN-port")
                return None
            except OSError as ex:
                # After TimeoutError and SerialException, which are also OSError
                self._set_base_error(VALIDATION_ERROR_CONNECT)
                _LOGGER.exception(
                    "Connection error (%s) when connecting to HAN-port",
                    type(ex).__name__,
                )
                return None
            except Exception:
                _LOGGER.exception("Unexpected error connecting to HAN-port")
                self._set_base_error(VALIDATION_ERROR_UNKNOWN)
                return None

            try:
                return await self._async_get_meter_info(measure_queue)
            except TimeoutError:
                self._set_base_error(VALIDATION_ERROR_TIMEOUT_READ_MESSAGE)
                return None
        finally:
            if transport:
                transport.close()

    async def _async_validate_mqtt_connection(
        self, hass: HomeAssistant, user_input: dict[str, Any]
    ) -> MeterInfo | None:
        measure_queue: asyncio.Queue[han_type.MeterMessageBase] = asyncio.Queue()

        @callback
        def message_received(mqtt_message: mqtt.ReceiveMessage) -> None:
            """Handle new MQTT messages."""
            for meter_message in get_meter_messages(mqtt_message):
                measure_queue.put_nowait(meter_message)

        topics = {x.strip() for x in user_input[CONF_MQTT_TOPICS].split(",")}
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
            try:
                return await self._async_get_meter_info(measure_queue)
            except TimeoutError:
                self._set_base_error(VALIDATION_ERROR_TIMEOUT_READ_MESSAGE)
                return None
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
        # Input with no topic gives one empty topic, which MQTT does not accept
        topics = {x.strip() for x in user_input[CONF_MQTT_TOPICS].split(",")}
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
                    probatio.Optional(CONF_SERIAL_BAUDRATE): cv.positive_int,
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

        try:
            schema(user_input)
        except probatio.MultipleInvalid as ex:
            for err in ex.errors:
                for element in err.path:
                    self.errors[str(element)] = VALIDATION_ERROR_VOLUPTUOUS_BASE + str(
                        element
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
