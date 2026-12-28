"""Config flow for AMS HAN meter integration."""

import asyncio
import contextlib
import dataclasses
from enum import StrEnum
from ipaddress import ip_address
import logging
import math
import os
import socket
from typing import TYPE_CHECKING, Any, NamedTuple, override
from urllib.parse import SplitResult, urlsplit

from han import (
    autodecoder,
    common as han_type,
    dlde,
    meter_connection,
    obis_map,
    protection as han_protection,
)
import probatio

from homeassistant import config_entries
from homeassistant.components import mqtt, usb
from homeassistant.const import UnitOfTime
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.data_entry_flow import UnknownFlow, section
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv, selector
from homeassistant.util.hass_dict import HassKey
from homeassistant.util.network import is_host_valid, is_ip_address

from . import (
    is_live_energy_interval,
    is_scale_factor,
    live_energy_interval,
    with_serial_device,
)
from .connecting import (
    CONNECT_TIMEOUT,
    ConnectError,
    OpenError,
    async_open,
    connection_error,
    connection_name,
    has_secrets,
    log_connection_error,
)
from .const import (
    CONF_AUTHENTICATION_KEY,
    CONF_CONNECTION_CONFIG,
    CONF_CONNECTION_TYPE,
    CONF_ENCRYPTION_KEY,
    CONF_METER_INFO,
    CONF_MQTT_TOPICS,
    CONF_OPTIONS_ENERGY_RESOLUTION,
    CONF_OPTIONS_LIVE_ENERGY_INTERVAL,
    CONF_OPTIONS_SCALE_FACTOR,
    CONF_SECURITY_KEYS,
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
    CONFIG_VERSION,
    DOMAIN,
    LIVE_ENERGY_INTERVAL_MAX,
    LIVE_ENERGY_INTERVAL_MIN,
    ConnectionType,
)
from .counting_reader import CountingReader
from .energy_resolution import (
    COUNTRIES_TO_ASK,
    DENMARK,
    ENERGY_RESOLUTION_SCHEMA,
    OPTIONS_ENERGY_RESOLUTION_SCHEMA,
    SUGGESTED_RESOLUTION,
    chosen_resolution,
    has_energy_resolution,
    resolution_from_form,
)
from .markdown import markdown_code, markdown_text
from .meter_info import MeterInfo, stored_meter_info
from .meter_mqtt import get_meter_messages, mqtt_topics
from .metercon import (
    TCP_SERIAL_URL_SCHEMES,
    get_connection_factory,
    is_network_connection,
    is_raw_tcp_serial,
)
from .security_keys import keys_to_store, normalized_key_hex, security_keys_of
from .serial_settings import LineSettings, async_find_settings, settings_to_try

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Mapping

    from homeassistant.config_entries import ConfigFlowResult

_LOGGER = logging.getLogger(__name__)


# The forms, and checking what is entered in them before connecting

# The highest baud rate Linux has a name for (B4000000)
MAX_BAUD_RATE = 4_000_000
MIN_BAUD_RATE = 50

# Links to serial ports that do not change when an adapter is plugged in again
SERIAL_BY_ID_FOLDER = "/dev/serial/by-id/"
# The section of the serial settings, which most adapters do not need changed
SECTION_ADVANCED = "advanced"
# 2400 for M-Bus from the meter, 115200 for P1 and readers such as the OSS
BAUD_RATES = ["2400", "115200"]
# Of the baud rate and the parity: found by trying, and stored as what was found
AUTOMATIC = "auto"
# The baud rate field takes a value of its own, and shows the value, not the text
# of the option. Option keys must be in lower case, so it has no text of its own.
AUTOMATIC_BAUD_RATE = "Auto"


def _dropdown(
    options: list[str],
    translation_key: str | None = None,
    *,
    custom_value: bool = False,
) -> selector.SelectSelector:
    config = selector.SelectSelectorConfig(
        options=options,
        custom_value=custom_value,
        mode=selector.SelectSelectorMode.DROPDOWN,
    )
    if translation_key:
        config["translation_key"] = translation_key
    return selector.SelectSelector(config)


NETWORK_SCHEMA = probatio.Schema(
    {
        probatio.Required(CONF_TCP_HOST): selector.TextSelector(),
        # Required by the validation. If it is required here, Home Assistant shows
        # the lowest port, 1, in the empty form.
        probatio.Optional(CONF_TCP_PORT): selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=1, max=65535, step=1, mode=selector.NumberSelectorMode.BOX
            )
        ),
    }
)

MQTT_SCHEMA = probatio.Schema(
    {
        probatio.Required(CONF_MQTT_TOPICS): selector.TextSelector(
            selector.TextSelectorConfig(multiple=True)
        ),
    }
)

# Byte size and stop bits are text, as a dropdown has text options. _stored_form
# stores them as numbers, as before. The parity is in lower case, as the options
# of its dropdown are keys of its texts, and stored in upper case, as before. The
# automatic baud rate is Auto in the form and auto when the meter is read, and the
# entry stores the baud rate and parity that were found.
_SERIAL_DEFAULTS: dict[str, Any] = {
    CONF_SERIAL_BAUDRATE: AUTOMATIC_BAUD_RATE,
    CONF_SERIAL_PARITY: AUTOMATIC,
    CONF_SERIAL_BYTESIZE: "8",
    CONF_SERIAL_STOPBITS: "1",
    CONF_SERIAL_XONXOFF: False,
    CONF_SERIAL_RTSCTS: False,
    CONF_SERIAL_DSRDTR: False,
}


def _with_default(key: str) -> probatio.Optional:
    """Return the key of a field in the section, with its default."""
    return probatio.Optional(key, default=_SERIAL_DEFAULTS[key])


SERIAL_SCHEMA = probatio.Schema(
    {
        probatio.Required(CONF_SERIAL_PORT): selector.SerialPortSelector(),
        # No default: the frontend would show it in the fields, and neither the
        # defaults of the fields nor what is suggested for them
        probatio.Optional(SECTION_ADVANCED): section(
            probatio.Schema(
                {
                    _with_default(CONF_SERIAL_BAUDRATE): _dropdown(
                        [AUTOMATIC_BAUD_RATE, *BAUD_RATES], custom_value=True
                    ),
                    _with_default(CONF_SERIAL_PARITY): _dropdown(
                        [AUTOMATIC, "e", "n", "o"], "parity"
                    ),
                    _with_default(CONF_SERIAL_BYTESIZE): _dropdown(
                        ["5", "6", "7", "8"]
                    ),
                    _with_default(CONF_SERIAL_STOPBITS): _dropdown(["1", "1.5", "2"]),
                    _with_default(CONF_SERIAL_XONXOFF): selector.BooleanSelector(),
                    _with_default(CONF_SERIAL_RTSCTS): selector.BooleanSelector(),
                    _with_default(CONF_SERIAL_DSRDTR): selector.BooleanSelector(),
                }
            ),
            {"collapsed": True},
        ),
    }
)


def _stored_form(
    connection_type: ConnectionType, user_input: dict[str, Any]
) -> _Connection:
    """Return the connection type and config to read and store, from the form input.

    A serial port that is a plain socket:// URL is a network connection. The
    serial settings of the section are stored next to the port, as numbers, and
    the topics as text separated by commas, as before. An automatic baud rate or
    parity is auto, and the reading gives the one to store.
    """
    config = dict(user_input)  # create a copy to be able to make changes
    if connection_type == ConnectionType.SERIAL:
        # Stored next to the port, as before the section
        config.update({**_SERIAL_DEFAULTS, **config.pop(SECTION_ADVANCED, {})})
        # serialx skips blanks before a URL, so they are not part of the port
        config[CONF_SERIAL_PORT] = config[CONF_SERIAL_PORT].strip()
        address = _plain_socket_url_address(config[CONF_SERIAL_PORT])
        if address:
            # A TCP connection, and stored as one. serialx uses only the host
            # and port of such a URL.
            connection_type = ConnectionType.NETWORK
            config = {CONF_TCP_HOST: address[0], CONF_TCP_PORT: address[1]}
        else:
            # A baud rate that is not a number is left for the validation
            with contextlib.suppress(ValueError):
                config[CONF_SERIAL_BAUDRATE] = int(config[CONF_SERIAL_BAUDRATE])
            if str(config[CONF_SERIAL_BAUDRATE]).lower() == AUTOMATIC:
                config[CONF_SERIAL_BAUDRATE] = AUTOMATIC
            config[CONF_SERIAL_BYTESIZE] = int(config[CONF_SERIAL_BYTESIZE])
            config[CONF_SERIAL_STOPBITS] = float(config[CONF_SERIAL_STOPBITS])
            if config[CONF_SERIAL_PARITY] != AUTOMATIC:
                config[CONF_SERIAL_PARITY] = config[CONF_SERIAL_PARITY].upper()
    elif connection_type == ConnectionType.NETWORK:
        # A port with decimals, or none, is refused by the validation
        if CONF_TCP_PORT in config:
            config[CONF_TCP_PORT] = _as_whole_number(config[CONF_TCP_PORT])
    elif connection_type == ConnectionType.MQTT:
        # One topic in each field, or more separated by commas. Stored as text
        # separated by commas, as before the list.
        config[CONF_MQTT_TOPICS] = ",".join(
            mqtt_topics(",".join(config[CONF_MQTT_TOPICS]))
        )
    return _Connection(connection_type, config)


def _form_input(
    connection_type: ConnectionType, config: Mapping[str, Any]
) -> dict[str, Any]:
    """Return the form input of a stored connection, the reverse of _stored_form.

    A setting the entry does not have gets the default of the form.
    """
    if connection_type == ConnectionType.MQTT:
        return {CONF_MQTT_TOPICS: mqtt_topics(config[CONF_MQTT_TOPICS])}
    if connection_type == ConnectionType.NETWORK:
        return dict(config)

    config = _without_unused_settings(config)
    advanced = {
        key: config.get(key, default) for key, default in _SERIAL_DEFAULTS.items()
    }
    for key in (CONF_SERIAL_BAUDRATE, CONF_SERIAL_BYTESIZE, CONF_SERIAL_STOPBITS):
        # Stop bits are stored as 1.0, and are 1 in the dropdown
        advanced[key] = str(advanced[key]).removesuffix(".0")
    advanced[CONF_SERIAL_PARITY] = advanced[CONF_SERIAL_PARITY].lower()
    if advanced[CONF_SERIAL_BAUDRATE] == AUTOMATIC:
        advanced[CONF_SERIAL_BAUDRATE] = AUTOMATIC_BAUD_RATE
    return {CONF_SERIAL_PORT: config[CONF_SERIAL_PORT], SECTION_ADVANCED: advanced}


def _without_unused_settings(config: Mapping[str, Any]) -> dict[str, Any]:
    """Return the config without the line settings of a raw TCP port.

    A tcp:// or socket:// port uses none of them, as the device at the other end
    has them. The stored ones were not tried, and would be wrong for another port,
    so the form has its defaults, and they are no change.
    """
    if not is_raw_tcp_serial(config):
        return dict(config)
    return {key: value for key, value in config.items() if key not in _SERIAL_DEFAULTS}


def _plain_socket_url_address(port: str) -> tuple[str, int] | None:
    """Return the host and port of a socket:// URL with nothing more than those.

    None for any other port, and for a URL with a path, query, user, password or
    fragment, which is stored as it was entered. A port of 0 is returned, for the
    network validation to refuse.
    """
    found = _url_host_and_port(port, ("socket",))
    if found is None:
        return None
    url, host, tcp_port = found
    if url.path or url.query or url.fragment or "@" in url.netloc:
        return None
    return host, tcp_port


def _as_whole_number(value: Any) -> Any:
    """Return a float without decimals as an int, as a number field gives floats.

    Any other value is returned as it is; the validation refuses those that are
    not whole numbers.
    """
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def _whole_number(value: Any) -> Any:
    """Refuse a number with decimals, which cv.port would cut to a whole number."""
    if isinstance(value, float) and not value.is_integer():
        msg = "Not a whole number"
        raise probatio.Invalid(msg)
    return value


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


# Where an error goes that is not about one field
ERROR_BASE = "base"

# Followed by the name of the field. Named after the library that was used before
INVALID_FIELD_PREFIX = "voluptuous_"

# The name of the serial port in the errors: the TCP port has the same key, "port"
SERIAL_PORT_FIELD = "serial_port"

# What is checked in each form before connecting
_INPUT_SCHEMAS = {
    ConnectionType.SERIAL: probatio.Schema(
        {
            probatio.Required(CONF_SERIAL_PORT): cv.string,
            probatio.Optional(CONF_SERIAL_BAUDRATE): probatio.Any(
                AUTOMATIC,
                probatio.All(
                    cv.positive_int,
                    probatio.Range(min=MIN_BAUD_RATE, max=MAX_BAUD_RATE),
                ),
            ),
        },
        extra=probatio.ALLOW_EXTRA,
    ),
    ConnectionType.NETWORK: probatio.Schema(
        {
            probatio.Required(CONF_TCP_HOST): _host,
            probatio.Required(CONF_TCP_PORT): probatio.All(_whole_number, cv.port),
        }
    ),
    ConnectionType.MQTT: probatio.Schema(
        {probatio.Required(CONF_MQTT_TOPICS): cv.string}
    ),
}


def input_errors(
    connection_type: ConnectionType, config: Mapping[str, Any]
) -> dict[str, str]:
    """Return the errors of the fields of the input, found without connecting."""
    names: dict[str, str] = {}
    places: dict[str, str] = {}
    if connection_type == ConnectionType.SERIAL:
        names = {CONF_SERIAL_PORT: SERIAL_PORT_FIELD}
        # The form shows no error of a field inside a section, only of it
        places = {CONF_SERIAL_BAUDRATE: SECTION_ADVANCED}

    errors: dict[str, str] = {}
    try:
        _INPUT_SCHEMAS[connection_type](config)
    except probatio.MultipleInvalid as ex:
        for err in ex.errors:
            for element in err.path:
                field = str(element)
                errors[places.get(field, field)] = INVALID_FIELD_PREFIX + names.get(
                    field, field
                )
    return errors


async def async_connection_errors(
    hass: HomeAssistant, connection_type: ConnectionType, config: Mapping[str, Any]
) -> dict[str, str]:
    """Return the errors of the host or the topics, found without connecting.

    The input is to have no errors of input_errors.
    """
    if connection_type == ConnectionType.NETWORK:
        return await _async_host_errors(hass.loop, config[CONF_TCP_HOST])
    if connection_type == ConnectionType.MQTT:
        return _topic_errors(config[CONF_MQTT_TOPICS])
    return {}


async def _async_host_errors(
    loop: asyncio.AbstractEventLoop, host: str
) -> dict[str, str]:
    try:
        await loop.getaddrinfo(
            host, None, family=0, type=socket.SOCK_STREAM, proto=0, flags=0
        )
    # A name idna cannot encode is stopped by the schema, before the lookup
    except OSError as ex:
        _LOGGER.debug("Could not resolve host '%s': %s", host, ex)
        return {CONF_TCP_HOST: FormError.HOST_CHECK}
    return {}


def _topic_errors(topics_entered: str) -> dict[str, str]:
    topics = mqtt_topics(topics_entered)
    if not topics:
        return {CONF_MQTT_TOPICS: INVALID_FIELD_PREFIX + CONF_MQTT_TOPICS}
    for topic in topics:
        try:
            mqtt.valid_subscribe_topic(topic)
        except probatio.Invalid:
            return {CONF_MQTT_TOPICS: FormError.MQTT_INVALID_SUBSCRIBE_TOPIC}
    return {}


def errors_on_the_serial_port(errors: Mapping[str, str]) -> dict[str, str]:
    """Return the errors, with those of a socket:// URL on the serial port field.

    An invalid host or port gets the error of the serial port, as the field holds
    both. A host that is not found keeps its own error.
    """
    moved = dict(errors)
    for field in (CONF_TCP_HOST, CONF_TCP_PORT):
        error = moved.pop(field, None)
        if error:
            moved[CONF_SERIAL_PORT] = (
                error
                if error == FormError.HOST_CHECK
                else INVALID_FIELD_PREFIX + SERIAL_PORT_FIELD
            )
    return moved


# The flow that sets up an entry and changes its connection


class FormError(StrEnum):
    """Errors shown in the forms of the config flow, as keys of their texts.

    A field that the schema refuses, or an empty field, has INVALID_FIELD_PREFIX and
    its name instead. The options flow has its own errors.
    """

    CANNOT_CONNECT = "cannot_connect"
    TIMEOUT_CONNECT = "timeout_connect"
    UNKNOWN = "unknown"
    TIMEOUT_READ_MESSAGES = "timeout_read_messages"
    UNREADABLE_DATA = "unreadable_data"
    HOST_CHECK = "host_check"
    SERIAL_EXCEPTION_GENERAL = "serial_exception_general"
    SERIAL_PORT_NOT_FOUND = "serial_exception_errno_2"
    SERIAL_PERMISSION_DENIED = "serial_permission_denied"
    SERIAL_PORT_IN_USE = "serial_port_in_use"
    SERIAL_UNSUPPORTED_URL = "serial_unsupported_url"
    SERIAL_PORT_NOT_RELEASED = "serial_port_not_released"
    MQTT_NOT_AVAILABLE = "mqtt_not_available"
    MQTT_INVALID_SUBSCRIBE_TOPIC = "invalid_subscribe_topic"

    # Only when the connection of an entry is changed
    NO_METER_ID = "no_meter_id"

    # Of an encrypted meter. With KEYS_REQUIRED, WRONG_KEYS and KEYS_NOT_VERIFIED the
    # keys are asked for; the others are shown in the form of the connection, as no
    # key would help. INVALID_KEY is on the field of the key.
    KEYS_REQUIRED = "keys_required"
    WRONG_KEYS = "wrong_keys"
    KEYS_NOT_VERIFIED = "keys_not_verified"
    ENCRYPTED_LIST_NOT_KNOWN = "encrypted_list_not_known"
    UNSUPPORTED_PROTECTION = "unsupported_protection"
    INVALID_KEY = "invalid_key"


# The errors of a reading that ask for the keys of the meter
_ERRORS_ASKING_FOR_KEYS = frozenset(
    {FormError.KEYS_REQUIRED, FormError.WRONG_KEYS, FormError.KEYS_NOT_VERIFIED}
)

# Errors of an encrypted meter after which no message would be decoded, so that the
# reading stops at once. Messages that were decrypted, but not decoded, may be of a
# list that is not known while another list of the meter is.
_ERRORS_ENDING_READING = frozenset(
    {FormError.KEYS_REQUIRED, FormError.WRONG_KEYS, FormError.UNSUPPORTED_PROTECTION}
)


class AbortReason(StrEnum):
    """Reasons for ending the flow, as keys of their texts in the translations.

    The texts of a refusal name an entry by its title: the one in the way, with its
    connection, or the one whose connection is changed.
    """

    ALREADY_CONFIGURED = "already_configured"

    # Shown as errors in the form instead when the connection of an entry is changed,
    # so that another connection can be chosen
    CONNECTION_IN_USE = "connection_in_use"
    METER_NEEDS_OWN_CONNECTION = "meter_needs_own_connection"

    # Only when the connection of an entry is changed
    WRONG_METER = "wrong_meter"
    RESTART_NEEDED = "restart_needed"
    CANNOT_MIGRATE = "cannot_migrate"

    # When an entry is reconfigured: with the meter read, or with the connection it
    # had. The first is the key Home Assistant uses: given as the reason, the text of
    # the integration is shown instead of the one of Home Assistant, which is not in
    # Norwegian
    RECONFIGURED = "reconfigure_successful"
    CONNECTION_UNCHANGED = "connection_unchanged"


# The name of the background task that reads the meter
READ_METER_TASK = "amshan read meter"

# Lets one flow at a time read the meter of an entry, by entry id
_READING_LOCKS: HassKey[dict[str, asyncio.Lock]] = HassKey(f"{DOMAIN}_reading_locks")

# The form step of each connection type, in the order of the menu
_FORM_STEPS = {
    ConnectionType.SERIAL: "serial_connection",
    ConnectionType.NETWORK: "network_connection",
    ConnectionType.MQTT: "hass_mqtt_connection",
}


def _security_keys_schema(*, authenticated: bool) -> probatio.Schema:
    """Return the form of the keys, with the authentication key if it is used."""
    password = selector.TextSelector(
        selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
    )
    fields: dict[Any, Any] = {probatio.Required(CONF_ENCRYPTION_KEY): password}
    if authenticated:
        fields[probatio.Optional(CONF_AUTHENTICATION_KEY)] = password
    return probatio.Schema(fields)


class AmsHanConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Set up a meter, or change the connection of one that is set up.

    The steps of both:

    1. A menu of the connection types: user, or reconfigure for an entry.
    2. The form of the type: serial_connection, network_connection or
       hass_mqtt_connection. The input is checked without connecting. An entry that
       has the connection already is loaded again, without step 3.
    3. read_meter: shows progress while a background task reads the meter. An error is
       shown in the form of step 2.
    4. finish: makes the entry.

    When the connection of an entry is changed, the background task of step 3 changes
    the entry itself, as finish is reached only while a browser shows the flow. finish
    then shows what that gave. An entry without a unique id is changed after
    confirm_meter, where the user confirms the meter. A loaded entry is unloaded while
    the meter is read, unless the old or the new connection is MQTT, which can be
    shared. It is loaded again after.
    """

    VERSION = CONFIG_VERSION

    def __init__(self) -> None:
        """Initialize AmsHanConfigFlow class."""
        # Shown in the form. A form sent replaces it with the errors of its input.
        # The lookup of the host and the end of a reading add to it, as another
        # request may have written it while they awaited. Other errors replace it.
        self._errors: dict[str, str] = {}

        # What was entered in the form, shown again if reading the meter fails
        self._form_step = ""
        self._entered: dict[str, Any] | None = None

        # The connection to read, the task reading it, and the meter it read
        self._connection_type = ConnectionType.SERIAL
        self._config: dict[str, Any] = {}
        self._read_task: asyncio.Task[MeterInfo | None] | None = None
        self._meter_info: MeterInfo | None = None
        self._is_p1 = False
        # The answer about the display of a meter whose list does not tell it
        self._energy_resolution: int | None = None

        # The keys of an encrypted meter as stored, entered or those of the entry
        # whose connection is changed, and how the meter protects its messages
        self._stored_keys: dict[str, str] | None = None
        self._protection: han_protection.ProtectionInfo | None = None

        # The flow is closed, by async_remove
        self._removed = False

        # The phase of the reading shown in the progress
        self._phase = Phase("", {})

        # The entry in the way, for the text of an error in the form
        self._error_placeholders: dict[str, str] | None = None

        # Held while the meter of the entry being changed is read. The holders are the
        # reading and each request that is about to read, as a form can be sent twice.
        # Also whether the entry was unloaded for the reading.
        self._reading_lock: asyncio.Lock | None = None
        self._reading_holders = 0
        self._unloaded = False

        # What to show when the meter of an entry is read: that its connection is
        # changed, why it cannot be, or the form to confirm the meter
        self._reconfigure_result: ConfigFlowResult | None = None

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
        """Show the connection types to choose from."""
        return self.async_show_menu(
            step_id="user", menu_options=list(_FORM_STEPS.values())
        )

    async def async_step_reconfigure(
        self,
        user_input: dict[str, Any] | None = None,  # noqa: ARG002
    ) -> ConfigFlowResult:
        """Show the connection types, to change the connection of an entry."""
        entry = self._get_reconfigure_entry()

        # Home Assistant lets two go on, and both would unload and load the entry.
        # The new one takes over, as one left by closing the browser stays open and
        # cannot be found again.
        for flow in self._async_in_progress(
            match_context={
                "source": config_entries.SOURCE_RECONFIGURE,
                "entry_id": entry.entry_id,
            }
        ):
            self.hass.config_entries.flow.async_abort(flow["flow_id"])

        if refusal := self._refuse_not_loadable(entry):
            return refusal

        # The type of the entry first, as a menu has no selected choice
        connection = _entry_connection(entry)
        own_type = connection.type if connection else None
        steps = sorted(_FORM_STEPS, key=lambda form_type: form_type != own_type)
        return self.async_show_menu(
            step_id="reconfigure",
            menu_options=[_FORM_STEPS[form_type] for form_type in steps],
            description_placeholders=_entry_placeholders(entry),
        )

    async def async_step_serial_connection(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the serial_connection step."""
        return await self._async_form_step(
            ConnectionType.SERIAL, SERIAL_SCHEMA, user_input
        )

    async def async_step_network_connection(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the network_connection step."""
        return await self._async_form_step(
            ConnectionType.NETWORK, NETWORK_SCHEMA, user_input
        )

    async def async_step_hass_mqtt_connection(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle hass_mqtt_connection step."""
        if not self._is_mqtt_available():
            # The form with the error, so that it can be sent again once MQTT is
            # set up
            self._errors = {ERROR_BASE: FormError.MQTT_NOT_AVAILABLE}
            return self._show_form(ConnectionType.MQTT, MQTT_SCHEMA, user_input)
        return await self._async_form_step(ConnectionType.MQTT, MQTT_SCHEMA, user_input)

    async def _async_form_step(
        self,
        form_type: ConnectionType,
        schema: probatio.Schema,
        user_input: dict[str, Any] | None,
    ) -> ConfigFlowResult:
        """Check what was entered, and read the meter, or show the form.

        Without input, the form is shown with what was entered before, as after
        reading the meter failed, or with the connection of the entry to change.
        """
        if user_input:
            self._error_placeholders = None
            self._form_step = _FORM_STEPS[form_type]
            self._entered = user_input

            # Keys entered are for the meter read before, which this may not be
            self._stored_keys = None
            self._protection = None
            if result := await self._async_check_input(form_type, user_input):
                return result

        return self._show_form(form_type, schema, user_input)

    def _show_form(
        self,
        form_type: ConnectionType,
        schema: probatio.Schema,
        user_input: dict[str, Any] | None,
    ) -> ConfigFlowResult:
        return self.async_show_form(
            step_id=_FORM_STEPS[form_type],
            data_schema=self.add_suggested_values_to_schema(
                schema, user_input or self._suggested(form_type)
            ),
            errors=self._errors,
            description_placeholders=self._error_placeholders,
        )

    def _suggested(self, form_type: ConnectionType) -> dict[str, Any] | None:
        """Return what to show in a form that was not just sent."""
        if self._entered is not None or not self._is_reconfigure():
            return self._entered
        connection = _entry_connection(self._get_reconfigure_entry())
        if connection is None or connection.type != form_type:
            return None
        return _form_input(*connection)

    def _is_reconfigure(self) -> bool:
        return self.source == config_entries.SOURCE_RECONFIGURE

    async def _async_check_input(
        self, form_type: ConnectionType, user_input: dict[str, Any]
    ) -> ConfigFlowResult | None:
        """Check the input without connecting, and then read the meter.

        Return the progress of reading the meter, an abort, or None to show the
        form with the errors. An entry that has the connection already is loaded
        again without reading the meter.
        """
        connection_type, config = _stored_form(form_type, user_input)

        # Checked first, as finding the entries on the connection needs valid input
        self._errors = input_errors(connection_type, config)
        if not self._errors:
            if connection_type == ConnectionType.SERIAL:
                # Compared with the entries, and stored, as its link by id
                config[CONF_SERIAL_PORT] = await self._async_port_by_id(
                    config[CONF_SERIAL_PORT]
                )
            if result := await self._async_check_connection(connection_type, config):
                return result

        if self._errors:
            if form_type != connection_type:
                # A plain socket:// URL in the serial port field, stored as network
                self._errors = errors_on_the_serial_port(self._errors)
            return None
        return await self._async_start_reading(connection_type, config)

    async def _async_check_connection(
        self, connection_type: ConnectionType, config: dict[str, Any]
    ) -> ConfigFlowResult | None:
        """Check the connection without connecting, and note the errors.

        Return an abort, or the entry loaded again if it has the connection already.
        Otherwise return None, with the errors in self._errors.
        """
        if self._is_reconfigure():
            self._raise_if_closed()
            entry = self._get_reconfigure_entry()
            stored = _entry_connection(entry)

            # Settings that are not used are no change, and the stored ones are kept.
            # The meter of an entry with keys is read, as the keys may be new.
            if (
                stored
                and CONF_SECURITY_KEYS not in entry.data
                and stored.type == connection_type
                and _without_unused_settings(stored.config)
                == _without_unused_settings(config)
            ):
                return self._update_entry(*stored)

        # A connection of an entry without a unique id is that entry's alone,
        # whatever meter would be read. It is not tried, as a try could take
        # the connection from the entry: ser2net takes one client by default.
        if conflict := await self._async_conflict(connection_type, config):
            return self._refuse(*conflict)

        # The lookup awaits, and self._errors may be replaced meanwhile, by a reading
        # that ended or a form sent again: the errors are added to the one there now
        errors = await async_connection_errors(self.hass, connection_type, config)
        self._errors.update(errors)
        return None

    async def _async_start_reading(
        self, connection_type: ConnectionType, config: dict[str, Any]
    ) -> ConfigFlowResult:
        """Show the progress of reading the meter, or why it cannot be read."""
        if self._is_reconfigure():
            self._raise_if_closed()
            entry = self._get_reconfigure_entry()
            if self._stored_keys is None:
                self._stored_keys = entry.data.get(CONF_SECURITY_KEYS)
            await self._async_begin_reading(entry, connection_type)
            if refusal := self._refuse_not_loadable(entry):
                self._end_reading()
                return refusal

        if self._read_task is not None and self._read_task.done():
            # Cancelled when a form sent twice showed an error
            self._read_task = None
        if self._read_task is not None:
            # A form sent while this one was checked reads the meter already.
            # The entry is to have the connection that is read.
            self._end_reading()
            return await self.async_step_read_meter()

        self._connection_type = connection_type
        self._config = config
        self._phase = first_phase(connection_type, config)
        return await self.async_step_read_meter()

    async def async_step_read_meter(
        self,
        user_input: dict[str, Any] | None = None,  # noqa: ARG002
    ) -> ConfigFlowResult:
        """Show progress while the meter is read, then go on or back to the form.

        The step is called again when the reading is done, and also while it goes
        on, as when the frontend loads the flow again. One task reads the meter.
        """
        if self._read_task is None:
            # Not started at once. A task done before the progress is shown would
            # make this step return progress_done at once, and Home Assistant then
            # calls the form step with the same input, which would read again.
            # A background task, so that Home Assistant cancels it early when it
            # stops.
            self._read_task = self.hass.async_create_background_task(
                self._async_read_meter(), READ_METER_TASK, eager_start=False
            )

            # However it ends, and also when the browser that showed it is closed
            self._read_task.add_done_callback(lambda _: self._end_reading())
        if not self._read_task.done():
            return self.async_show_progress(
                step_id="read_meter",
                progress_action=self._phase.action,
                description_placeholders=self._phase.placeholders,
                progress_task=self._read_task,
            )

        task, self._read_task = self._read_task, None
        if task.cancelled():
            # As when Home Assistant stops while the flow lives
            _LOGGER.warning(
                "Reading the meter on %s was cancelled",
                connection_name(self._config),
            )
            self._errors = {ERROR_BASE: FormError.UNKNOWN}
            return self.async_show_progress_done(next_step_id=self._form_step)
        self._meter_info = task.result()
        if self._meter_info is None and not self._errors:
            _LOGGER.error("Reading the meter gave neither a meter nor an error")
            self._errors[ERROR_BASE] = FormError.UNKNOWN
        if self._errors.get(ERROR_BASE) in _ERRORS_ASKING_FOR_KEYS:
            return self.async_show_progress_done(next_step_id="security_keys")
        if self._errors or self._meter_info is None:
            return self.async_show_progress_done(next_step_id=self._form_step)
        return self.async_show_progress_done(next_step_id="finish")

    async def async_step_security_keys(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the keys of an encrypted meter, and read it again with them.

        The authentication key is asked for when the meter authenticates its
        messages, and may be left out: the messages are then not checked.
        """
        # Shown only after a reading that saw protected messages
        assert self._protection is not None  # noqa: S101
        authenticated = bool(self._protection.authenticated)
        if user_input is not None:
            encryption_key = normalized_key_hex(user_input[CONF_ENCRYPTION_KEY])
            entered = user_input.get(CONF_AUTHENTICATION_KEY) or ""
            authentication_key = (
                normalized_key_hex(entered) if entered.strip() else None
            )
            self._errors = {}
            if encryption_key is None:
                self._errors[CONF_ENCRYPTION_KEY] = FormError.INVALID_KEY
            if entered.strip() and authentication_key is None:
                self._errors[CONF_AUTHENTICATION_KEY] = FormError.INVALID_KEY
            if encryption_key is not None and not self._errors:
                self._stored_keys = keys_to_store(encryption_key, authentication_key)
                return await self._async_start_reading(
                    self._connection_type, self._config
                )

        errors = (
            {}
            if self._errors.get(ERROR_BASE) == FormError.KEYS_REQUIRED
            else self._errors
        )
        return self.async_show_form(
            step_id="security_keys",
            data_schema=_security_keys_schema(authenticated=authenticated),
            errors=errors,
            description_placeholders={
                "manufacturer_id": markdown_text(
                    self._protection.manufacturer_id or "?"
                )
            },
        )

    @callback
    @override
    def async_remove(self) -> None:
        """Note that the flow is closed, so that no reading begins after.

        Home Assistant cancels the reading once it is shown as progress. A flow
        closed while its input is checked is removed before the reading is made.
        An entry that was unloaded is loaded again when the reading ends.
        """
        self._removed = True

    async def _async_read_meter(self) -> MeterInfo | None:
        """Read the meter, and show each phase of it.

        The connection of an entry is changed here, and not in a step after this, as
        Home Assistant goes on to that step only while a browser shows the flow. An
        entry without a unique id is changed only when the user confirms the meter.
        """
        if self._removed:
            return None
        try:
            keys = (
                None
                if self._stored_keys is None
                else security_keys_of({CONF_SECURITY_KEYS: self._stored_keys})
            )
            read_result = await MeterReader(self._phase_changed, keys).async_read(
                self.hass, self._connection_type, self._config
            )
            self._is_p1 = read_result.is_p1
            if read_result.protection is not None:
                self._protection = read_result.protection
            if read_result.error:
                self._errors[ERROR_BASE] = read_result.error
            meter_info = read_result.meter_info
            if meter_info:
                self._config = {**self._config, **read_result.found_settings}
            if meter_info and self._is_reconfigure():
                self._reconfigure_result = await self._async_reconfigure(meter_info)
            return meter_info  # noqa: TRY300
        except Exception as ex:
            # Shown in the form, as the flow would otherwise wait for this task
            # forever. The name is the port, host or topics, without secrets.
            name = connection_name(self._config)
            if has_secrets(self._config):
                # No traceback: the text of the error can have the URL with the
                # secrets in it
                _LOGGER.error(  # noqa: TRY400
                    "Unexpected error (%s) when reading the meter on %s. The text "
                    "of the error is left out, as the port has secrets",
                    type(ex).__name__,
                    name,
                )
            else:
                _LOGGER.exception("Unexpected error when reading the meter on %s", name)
            self._errors = {ERROR_BASE: FormError.UNKNOWN}
            return None

    @callback
    def _phase_changed(self, phase: Phase) -> None:
        """Show the next phase. The frontend loads the flow again to show it.

        No progress value is sent, so the frontend shows a spinner and no percent.
        The time used of a phase would say only how near the reading is to giving
        up, as a meter that sends is read in a second or two.
        """
        self._phase = phase
        self.async_notify_flow_changed()

    async def async_step_finish(
        self,
        user_input: dict[str, Any] | None = None,  # noqa: ARG002
    ) -> ConfigFlowResult:
        """Make the entry of the meter that was read, unless it has one.

        For an entry whose connection is changed, show what the reading gave.
        """
        if self._reconfigure_result is not None:
            return self._reconfigure_result

        # read_meter goes on here only with the meter it read
        assert self._meter_info is not None  # noqa: S101
        meter_info = self._meter_info
        connection_type, config = self._connection_type, self._config

        # Without a unique id, the connection tells the meter: an entry without
        # one has its connection to itself, and a meter without one gets a
        # connection nobody uses. Either may be the same meter, set up once from
        # a list with its meter id and once from a list without it. Meters with
        # a meter id can share a connection, as it can carry several meters.
        conflict = await self._async_conflict(connection_type, config, meter_info)
        if meter_info.unique_id:
            entry = await self.async_set_unique_id(meter_info.unique_id)
            # The check of Home Assistant, not one of the entry returned: it lets a
            # meter whose entry is ignored be added by hand
            self._abort_if_unique_id_configured(
                error=AbortReason.ALREADY_CONFIGURED,
                description_placeholders=_entry_placeholders(entry) if entry else None,
            )

        # Checked again, for an entry made while the meter was read
        if conflict:
            return self._abort_for(*conflict)

        if has_energy_resolution(meter_info) and self._energy_resolution is None:
            return self._show_energy_resolution_form(meter_info)

        return self.async_create_entry(
            title=_entry_title(meter_info, connection_type),
            data=with_serial_device(
                {
                    CONF_CONNECTION_TYPE: connection_type.value,
                    CONF_CONNECTION_CONFIG: config,
                    CONF_METER_INFO: meter_info.as_dict(),
                    **(
                        {}
                        if self._stored_keys is None
                        else {CONF_SECURITY_KEYS: self._stored_keys}
                    ),
                }
            ),
            options=(
                {}
                if self._energy_resolution is None
                else {CONF_OPTIONS_ENERGY_RESOLUTION: self._energy_resolution}
            ),
        )

    def _show_energy_resolution_form(self, meter_info: MeterInfo) -> ConfigFlowResult:
        """Ask what the display shows, as the list does not tell the resolution.

        Where many meters have three decimals, the text tells the user to look, and
        in Denmark it does not refer to the Norwegian specification. The standard of
        the specification is suggested in each.
        """
        if self.hass.config.country in COUNTRIES_TO_ASK:
            step_id = "energy_resolution_sweden"
        elif self.hass.config.country == DENMARK:
            step_id = "energy_resolution_denmark"
        else:
            step_id = "energy_resolution"
        return self.async_show_form(
            step_id=step_id,
            data_schema=self.add_suggested_values_to_schema(
                ENERGY_RESOLUTION_SCHEMA,
                SUGGESTED_RESOLUTION,
            ),
            description_placeholders={"meter": meter_info.name},
        )

    async def async_step_energy_resolution(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Store what the display shows, and make the entry."""
        if user_input is not None:
            self._energy_resolution = resolution_from_form(user_input)
        return await self.async_step_finish()

    async def async_step_energy_resolution_sweden(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Store what the display shows, and make the entry."""
        return await self.async_step_energy_resolution(user_input)

    async def async_step_energy_resolution_denmark(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Store what the display shows, and make the entry."""
        return await self.async_step_energy_resolution(user_input)

    async def _async_reconfigure(
        self, meter_info: MeterInfo, *, confirmed: bool = False
    ) -> ConfigFlowResult | None:
        """Change the connection of the entry, if the meter is the one of the entry.

        Return what to show, or None to show the form with an error. An entry without
        a unique id is changed when the user has confirmed the meter.
        """
        entry = self._get_reconfigure_entry()
        stored = _entry_meter_info(entry)

        # P1 is compared by the electricity meter, as the sensors also do, when both
        # have its id
        another_p1 = (
            meter_info.is_another_electricity_meter(stored) if self._is_p1 else None
        )

        if entry.unique_id and not meter_info.unique_id and another_p1 is None:
            self._set_error_for(FormError.NO_METER_ID, entry)
            return None

        # Checked again, for an entry made while the meter was read, or while the
        # confirmation was shown
        if conflict := await self._async_conflict(
            self._connection_type, self._config, meter_info
        ):
            return self._refuse(*conflict)

        # The entry gets no unique id, also when a meter id is found now. The id is
        # stored with the meter, and may be that of another entry.
        if (
            not entry.unique_id
            and meter_info.unique_id
            and (
                other := self.hass.config_entries.async_entry_for_domain_unique_id(
                    DOMAIN, meter_info.unique_id
                )
            )
        ):
            return self._abort_for(AbortReason.ALREADY_CONFIGURED, other)

        if another_p1 is not None:
            is_another = another_p1
        elif entry.unique_id:
            is_another = meter_info.unique_id != entry.unique_id
        else:
            is_another = stored.differs_from(meter_info)
        if is_another:
            meter = " ".join(filter(None, [meter_info.name, meter_info.meter_id]))
            return self.async_abort(
                reason=AbortReason.WRONG_METER,
                description_placeholders={
                    **_entry_placeholders(entry),
                    "meter": markdown_text(meter),
                },
            )
        if entry.unique_id or confirmed:
            self._raise_if_closed()
            return self._update_entry(self._connection_type, self._config, meter_info)
        self._meter_info = meter_info
        return await self.async_step_confirm_meter()

    async def async_step_confirm_meter(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Let the user confirm the meter of an entry without a meter id."""
        # Shown only after the meter is read
        assert self._meter_info is not None  # noqa: S101
        if user_input is not None:
            if result := await self._async_reconfigure(
                self._meter_info, confirmed=True
            ):
                return result
            form: ConfigFlowResult = await getattr(
                self, f"async_step_{self._form_step}"
            )()
            return form
        return self.async_show_form(
            step_id="confirm_meter",
            description_placeholders={
                "title": markdown_text(self._get_reconfigure_entry().title),
                "meter": markdown_text(self._meter_info.name),
                "connection": _shown_connection(self._config),
            },
        )

    def _update_entry(
        self,
        connection_type: ConnectionType,
        config: dict[str, Any],
        meter_info: MeterInfo | None = None,
    ) -> ConfigFlowResult:
        """Store the connection, and the meter if it was read, and load the entry.

        A disabled entry is not loaded. The text tells whether the meter was read.
        """
        entry = self._get_reconfigure_entry()
        if refusal := self._refuse_not_loadable(entry):
            return refusal

        data: dict[str, Any] = {
            **entry.data,
            CONF_CONNECTION_TYPE: connection_type.value,
            CONF_CONNECTION_CONFIG: config,
        }
        if meter_info and self._stored_keys is not None:
            # The keys the meter was read with, entered now or those stored
            data[CONF_SECURITY_KEYS] = self._stored_keys
        stored = meter = _entry_meter_info(entry)
        if meter_info:
            # A short list leaves out what a long list told before
            read = {k: v for k, v in meter_info.as_dict().items() if v is not None}
            meter = MeterInfo.from_dict({**stored.as_dict(), **read})
            if self._is_p1:
                meter = meter.with_stored_p1_meter_id(stored)
            data[CONF_METER_INFO] = meter.as_dict()

        # A title of the user is kept. An entry of an older version may have no meter
        # stored, and a title made from the meter that is read now.
        title = entry.title
        if (old := _entry_connection(entry)) and title in (
            _entry_title(stored, old.type),
            _entry_title(meter, old.type),
        ):
            title = _entry_title(meter, connection_type)

        result = self.async_update_reload_and_abort(
            entry,
            title=title,
            data=with_serial_device(data),
            reason=AbortReason.CONNECTION_UNCHANGED
            if meter_info is None
            else AbortReason.RECONFIGURED,
        )

        # Loaded with the new connection here, and not again when the reading ends
        self._unloaded = False
        return result

    async def _async_begin_reading(
        self, entry: config_entries.ConfigEntry, connection_type: ConnectionType
    ) -> None:
        """Wait for the turn to read the meter of the entry, and stop the entry.

        A reading that this flow took over from closes its connection first, and
        loads the entry again if it unloaded it. _end_reading is called when the
        reading ends, or here if it does not begin.
        """
        # Held already if the form is sent twice
        if self._reading_lock is None:
            locks = self.hass.data.setdefault(_READING_LOCKS, {})
            lock = locks.setdefault(entry.entry_id, asyncio.Lock())
            await lock.acquire()
            self._reading_lock = lock
        self._reading_holders += 1

        unload: asyncio.Task[bool] | None = None
        try:
            own = _entry_connection(entry)

            # A serial port is locked by the entry, and ser2net takes one client by
            # default. Also another address than that of the entry can lead to the
            # same server or port. Any number can subscribe to a topic.
            if ConnectionType.MQTT in (connection_type, own.type if own else None):
                return

            # A setup or unload that goes on ends first
            async with entry.setup_lock:
                pass
            self._raise_if_closed()

            # One that waits to try again would take the connection during the reading
            if entry.state in (
                config_entries.ConfigEntryState.LOADED,
                config_entries.ConfigEntryState.SETUP_RETRY,
            ):
                self._unloaded = True

                # In a task of its own. Home Assistant cancels the request when the
                # browser is gone, and an unload that is cancelled leaves an entry
                # that cannot be loaded.
                unload = self.hass.async_create_task(
                    self.hass.config_entries.async_unload(entry.entry_id),
                    "amshan unload to read meter",
                )
                await asyncio.shield(unload)
        except BaseException:
            if unload is not None:
                unload.add_done_callback(lambda _: self._end_reading())
            else:
                self._end_reading()
            raise

    @callback
    def _raise_if_closed(self) -> None:
        """End a request that goes on after its dialog is closed.

        The entry may be deleted, or be read by another flow.
        """
        if self._removed:
            raise UnknownFlow

    @callback
    def _end_reading(self) -> None:
        """Let another flow read the meter, and load the entry if it was unloaded.

        Not while another request of this flow is about to read, or reads. The entry
        is not loaded if it is loaded by another or deleted since, or if Home
        Assistant stops. Home Assistant does not load an entry that is disabled.
        """
        # A setup reads without holding anything, and gets here too
        self._reading_holders = max(self._reading_holders - 1, 0)
        if self._reading_holders:
            return
        if self._reading_lock is not None:
            self._reading_lock.release()
            self._reading_lock = None
        if not self._unloaded:
            return
        self._unloaded = False
        entry = self.hass.config_entries.async_get_entry(self._reconfigure_entry_id)
        if (
            entry is not None
            and entry.state is config_entries.ConfigEntryState.NOT_LOADED
            and not self.hass.is_stopping
        ):
            self.hass.config_entries.async_schedule_reload(entry.entry_id)

    def _refuse_not_loadable(
        self, entry: config_entries.ConfigEntry
    ) -> ConfigFlowResult | None:
        """Abort if the entry cannot be loaded, whatever connection it gets."""
        if entry.state is config_entries.ConfigEntryState.MIGRATION_ERROR:
            return self._abort_for(AbortReason.CANNOT_MIGRATE, entry)
        if entry.state is config_entries.ConfigEntryState.FAILED_UNLOAD:
            return self._abort_for(AbortReason.RESTART_NEEDED, entry)
        return None

    async def _async_port_by_id(self, port: str) -> str:
        """Return the by-id link of a device file, as /dev/ttyUSB0 may change.

        The number of a USB adapter can change when it is plugged in again or the
        host starts, while its link in /dev/serial/by-id follows the adapter. A
        port without a link, and a serial port URL, are returned as they are.
        """
        if not port.startswith("/dev/") or port.startswith(SERIAL_BY_ID_FOLDER):
            return port
        try:
            return await self.hass.async_add_executor_job(usb.get_serial_by_id, port)
        except OSError as ex:
            # The folder cannot be read, or is removed with the last adapter
            _LOGGER.debug("No by-id link of %s could be read: %r", port, ex)
            return port

    async def _async_entries_on_connection(
        self, connection_type: ConnectionType, config: dict[str, Any]
    ) -> list[config_entries.ConfigEntry]:
        # Across connection types, as a serial port URL can be a network connection
        key = _connection_key(connection_type, config)
        entries = [
            (entry, _entry_connection_key(entry))
            for entry in self._async_current_entries(include_ignore=False)
        ]

        # A local port by the device file it leads to: entries stored before
        # ports were stored by id have /dev/ttyUSB0, and the list gives the link
        ports = {
            port
            for port in map(_local_port, [key, *(k for _, k in entries)])
            if port is not None
        }
        if ports:
            device_files = await self.hass.async_add_executor_job(_device_files, ports)
            key = _by_device_file(key, device_files)
            entries = [(e, _by_device_file(k, device_files)) for e, k in entries]
        return [entry for entry, entry_key in entries if entry_key == key]

    async def _async_conflict(
        self,
        connection_type: ConnectionType,
        config: dict[str, Any],
        meter_info: MeterInfo | None = None,
    ) -> tuple[AbortReason, config_entries.ConfigEntry] | None:
        """Return why the connection cannot be used, and the entry in the way.

        An entry without a unique id has its connection to itself, and a meter that
        is read without one needs a connection nobody uses. So does an entry being
        changed that has none, as it gets none. That entry is not in the way itself.
        """
        own = self._get_reconfigure_entry() if self._is_reconfigure() else None
        on_connection = await self._async_entries_on_connection(connection_type, config)
        others = [entry for entry in on_connection if entry is not own]
        if other := _without_unique_id(others):
            return AbortReason.CONNECTION_IN_USE, other
        if others and (
            (meter_info and not meter_info.unique_id) or (own and not own.unique_id)
        ):
            return AbortReason.METER_NEEDS_OWN_CONNECTION, others[0]
        return None

    def _refuse(
        self, reason: AbortReason, entry: config_entries.ConfigEntry
    ) -> ConfigFlowResult | None:
        """End the setup, or let the user choose another connection for an entry."""
        if not self._is_reconfigure():
            return self._abort_for(reason, entry)
        self._set_error_for(reason, entry)
        return None

    def _set_error_for(
        self, error: FormError | AbortReason, entry: config_entries.ConfigEntry
    ) -> None:
        """Set an error for the form that tells of an entry.

        The frontend shows it as text, and not as markdown like an abort.
        """
        self._errors = {ERROR_BASE: error}
        self._error_placeholders = {"title": entry.title}

    def _abort_for(
        self, reason: AbortReason, entry: config_entries.ConfigEntry
    ) -> ConfigFlowResult:
        """Abort, telling the entry in the way and its connection."""
        return self.async_abort(
            reason=reason, description_placeholders=_entry_placeholders(entry)
        )

    def _is_mqtt_available(self) -> bool:
        return mqtt.DOMAIN in self.hass.config.components


# The entries, their connections, and how they are shown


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


def _local_port(key: object) -> str | None:
    """Return the device file of the key of a local serial port, else None."""
    if (
        isinstance(key, tuple)
        and len(key) == 2  # noqa: PLR2004
        and key[0] == ConnectionType.SERIAL
        and isinstance(key[1], str)
        and key[1].startswith("/dev/")
    ):
        return key[1]
    return None


def _device_files(ports: set[str]) -> dict[str, str]:
    """Return the device file each port leads to, with its links followed."""
    return {port: os.path.realpath(port) for port in ports}


def _by_device_file(key: object, device_files: dict[str, str]) -> object:
    """Return the key of a local port by the device file it leads to."""
    port = _local_port(key)
    return key if port is None else (ConnectionType.SERIAL, device_files[port])


class _Connection(NamedTuple):
    """The connection of an entry."""

    type: ConnectionType
    config: dict[str, Any]


def _entry_connection(entry: config_entries.ConfigEntry) -> _Connection | None:
    """Return the connection type and config of an entry, or None if unreadable."""
    try:
        connection_type = ConnectionType(entry.data[CONF_CONNECTION_TYPE])
        config = entry.data[CONF_CONNECTION_CONFIG]
        # Fails if a value of the connection is missing or cannot be read
        _connection_key(connection_type, config)
    except (KeyError, ValueError, TypeError, AttributeError) as ex:
        # Only the type of the error, as its text can have a value of the entry
        _LOGGER.debug(
            "Entry %s has no connection that can be read, so it is not compared (%s)",
            entry.entry_id,
            type(ex).__name__,
        )
        return None
    return _Connection(connection_type, config)


def _entry_connection_key(entry: config_entries.ConfigEntry) -> object:
    """Return the connection key of an entry, or None if it cannot be read.

    No new connection has the key None, so such an entry stops no setup.
    """
    connection = _entry_connection(entry)
    return _connection_key(*connection) if connection else None


def _network_key(host: str, port: int) -> tuple[ConnectionType, str, int]:
    return (ConnectionType.NETWORK, _host_key(host), port)


def _tcp_url_key(port: str) -> tuple[ConnectionType, str, int] | None:
    """Return the network key of a serial port URL to a host and port over TCP.

    None for a local port, for another URL type, and for a URL without a host or
    a valid port. esphome:// is left out: its port is that of the ESPHome API.
    """
    found = _url_host_and_port(port, TCP_SERIAL_URL_SCHEMES)
    return _network_key(found[1], found[2]) if found else None


def _url_host_and_port(
    port: str, schemes: Collection[str]
) -> tuple[SplitResult, str, int] | None:
    """Return a URL of one of the schemes, with its host and valid port, or None."""
    try:
        url = urlsplit(port)
        if url.scheme in schemes and url.hostname and url.port is not None:
            return url, url.hostname, url.port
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


def _entry_title(meter_info: MeterInfo, connection_type: ConnectionType) -> str:
    """Return the title the setup gives an entry."""
    return f"{meter_info.name} ({connection_type.name.lower()})"


def _entry_meter_info(entry: config_entries.ConfigEntry) -> MeterInfo:
    """Return the meter stored in an entry, with no values if none is stored."""
    return stored_meter_info(entry) or MeterInfo.from_dict({})


def _without_unique_id(
    entries: list[config_entries.ConfigEntry],
) -> config_entries.ConfigEntry | None:
    """Return the first entry without a unique id, or None.

    The connection of such an entry is its own.
    """
    return next((entry for entry in entries if entry.unique_id is None), None)


_CONNECTION_FIELDS = {
    ConnectionType.SERIAL: (CONF_SERIAL_PORT,),
    ConnectionType.NETWORK: (CONF_TCP_HOST, CONF_TCP_PORT),
    ConnectionType.MQTT: (CONF_MQTT_TOPICS,),
}


def _entry_placeholders(entry: config_entries.ConfigEntry) -> dict[str, str]:
    """Return the title and connection of an entry, for a text in markdown.

    A connection that cannot be read is shown as ?, as for an entry found by its
    unique id, or the one whose connection is changed.
    """
    connection = _entry_connection(entry)
    if connection is None:
        return {"title": markdown_text(entry.title), "connection": "?"}
    connection_type, config = connection

    # Only the fields of its type, as those are the ones that are read
    fields = {
        key: config[key] for key in _CONNECTION_FIELDS[connection_type] if key in config
    }
    return {
        "title": markdown_text(entry.title),
        "connection": _shown_connection(fields),
    }


def _shown_connection(config: Mapping[str, Any]) -> str:
    """Return the connection as the texts of the flow show it, as markdown.

    As code, and topics are said to be MQTT, a word that is the same in each
    language, so that a topic is not taken for a port.
    """
    if CONF_MQTT_TOPICS in config:
        topics = mqtt_topics(config[CONF_MQTT_TOPICS])
        return "MQTT " + ", ".join(markdown_code(topic) for topic in topics)
    return markdown_code(connection_name(config))


# Reading the meter once, to learn which it is

# max number of frames to search for needed meter information
# Some meters send 3 frames with little data between the larger frames. Skip them.
# Some frames may be aborted. Add some for those.
# A max count of 4 should be the normal situation, but a little more is more robust.
MAX_FRAME_SEARCH_COUNT = 6

# Kamstrup sends a frame every 10 s, Aidon every 2.5 s and Kaifa every 2 s.
MAX_FRAME_WAIT_TIME = 12.0
# For the connection to be closed after it is tried. serialx releases a serial
# port a moment after close().
MAX_CLOSE_WAIT_TIME = 2.0


def _candidates_for(config: Mapping[str, Any]) -> list[LineSettings]:
    """Return the settings to try on a serial port, the only one if it is chosen.

    A port that has them set in the device at the other end gets the first, as
    they are not used. Empty for a network connection.
    """
    if CONF_SERIAL_PORT not in config or CONF_TCP_HOST in config:
        return []
    baudrate, parity = config[CONF_SERIAL_BAUDRATE], config[CONF_SERIAL_PARITY]
    candidates = settings_to_try(
        None if baudrate == AUTOMATIC else baudrate,
        None if parity == AUTOMATIC else parity,
    )
    return candidates[:1] if is_raw_tcp_serial(config) else candidates


def _as_config(settings: LineSettings) -> dict[str, Any]:
    return {
        CONF_SERIAL_BAUDRATE: settings.baudrate,
        CONF_SERIAL_PARITY: settings.parity,
    }


class Phase(NamedTuple):
    """A phase of reading the meter: the key of its text, and its placeholders."""

    action: str
    placeholders: dict[str, str]


def _wait_for_data(connection: str) -> Phase:
    return Phase("wait_for_data", {"connection": connection})


def _try_settings(
    config: Mapping[str, Any], settings: LineSettings, number: int, total: int
) -> Phase:
    stop_bits = f"{config[CONF_SERIAL_STOPBITS]:g}"
    return Phase(
        "try_settings",
        {
            "connection": _shown_connection(config),
            "settings": f"{settings.baudrate} "
            f"{config[CONF_SERIAL_BYTESIZE]}{settings.parity}{stop_bits}",
            "number": str(number),
            "total": str(total),
        },
    )


def _wait_for_meter_id(meter: str) -> Phase:
    return Phase("wait_for_meter_id", {"meter": meter})


def first_phase(connection_type: ConnectionType, config: Mapping[str, Any]) -> Phase:
    """Return the phase that reading the meter begins with.

    MQTT has no connection of its own to make, so it begins waiting for data.
    """
    connection = _shown_connection(config)
    if connection_type == ConnectionType.MQTT:
        return _wait_for_data(connection)
    return Phase("connect", {"connection": connection})


async def _async_close(
    transport: asyncio.BaseTransport, protocol: meter_connection.SmartMeterBaseProtocol
) -> bool:
    """Close the connection, and return whether it was seen to close in time.

    Waits until it is closed, so that the entry made next can open and lock a serial
    port at once. serialx has wait_closed() for when the port is free. On Linux it
    has let go of the port already when the protocol is told that the connection is
    lost, but that is not promised.
    """
    transport.close()
    wait_closed = getattr(transport, "wait_closed", None)
    try:
        async with asyncio.timeout(MAX_CLOSE_WAIT_TIME):
            await (wait_closed() if wait_closed else protocol.done)
    except TimeoutError:
        return False
    return True


class ReadResult(NamedTuple):
    """What reading the meter gave."""

    meter_info: MeterInfo | None
    """None when no meter was read, and then error should be set."""

    error: FormError | None
    """Why no meter was read. A meter read means that a valid message came, so the
    data was not unreadable."""

    is_p1: bool
    """Whether the meter sent P1."""

    found_settings: dict[str, Any]
    """The baud rate and parity to store: those found by trying, or the only ones."""

    protection: han_protection.ProtectionInfo | None = None
    """How the meter protects its messages, when a message was protected and not
    decoded."""


class MeterReader:
    """Read the meter once, to learn which it is. A reader is for one reading.

    Not a reader of the library, which takes the messages out of the bytes.
    """

    def __init__(
        self,
        on_phase: Callable[[Phase], None] | None = None,
        security_keys: han_protection.SecurityKeys | None = None,
    ) -> None:
        """Initialize MeterReader class.

        on_phase is told of each phase after the first, which first_phase gives.
        security_keys are those of an encrypted meter.
        """
        self._on_phase = on_phase
        self._security_keys = security_keys
        self._protection: han_protection.ProtectionInfo | None = None
        self._protection_error: FormError | None = None
        self._error: FormError | None = None
        self._is_p1 = False
        self._found_settings: dict[str, Any] = {}

    async def async_read(
        self,
        hass: HomeAssistant,
        connection_type: ConnectionType,
        config: dict[str, Any],
    ) -> ReadResult:
        """Try the connection and read the meter.

        The input is to have no errors of input_errors and async_connection_errors.
        An error while connecting or reading is the error of the reading. An error
        after that, as when the connection is closed, is raised.
        """
        if connection_type == ConnectionType.MQTT:
            meter_info = await self._async_read_mqtt(hass, config)
        else:
            meter_info = await self._async_read_device(config)
        return ReadResult(
            meter_info,
            self._error,
            self._is_p1,
            self._found_settings,
            self._protection,
        )

    def _phase(self, phase: Phase) -> None:
        if self._on_phase is not None:
            self._on_phase(phase)

    async def _async_get_meter_info(
        self, measure_queue: asyncio.Queue[han_type.MeterMessageBase]
    ) -> MeterInfo | None:
        """Decode meter data stream and return meter information, or None if none came.

        None, not a TimeoutError, so that a TimeoutError raised while decoding is
        an unexpected error, and not taken as no data.
        """
        decoder = autodecoder.AutoDecoder(security_keys=self._security_keys)

        # A short list can give the manufacturer without the meter id, which comes in
        # a longer list some seconds later. After the first such list, lists are read
        # for at most MAX_FRAME_WAIT_TIME more. If none of them has the id, as for
        # meters that never send it, the meter info without the id is used. A P1
        # telegram holds all values each time, so after one without the id no
        # telegram with it is to be expected, and it is used at once.
        without_meter_id: MeterInfo | None = None
        deadline = 0.0
        waited_again = False
        loop = asyncio.get_running_loop()
        searched = 0

        # Without keys, or with keys that do not fit, no message would be decoded, so
        # the reading stops. A meter that sent a list that is decoded is read on.
        while (
            without_meter_id is not None
            or self._protection_error not in _ERRORS_ENDING_READING
        ):
            if without_meter_id is None:
                if searched == MAX_FRAME_SEARCH_COUNT:
                    break
                searched += 1
                wait = MAX_FRAME_WAIT_TIME
            else:
                wait = deadline - loop.time()
                if wait <= 0:
                    break

            message = await self._async_try_get_message(measure_queue, wait)
            if message is None:
                continue

            # A message with a wrong checksum can be decoded too, but with a wrong
            # meter ID. It may have been the list with the ID, so the next is waited
            # for, but only once, as a line with noise can have many.
            if not message.is_valid:
                if without_meter_id is not None and not waited_again:
                    waited_again = True
                    deadline = loop.time() + MAX_FRAME_WAIT_TIME
                continue

            measure_data = decoder.decode_message(message)
            if not measure_data:
                self._note_protection(message)
                continue

            if (
                obis_map.FIELD_METER_MANUFACTURER_ID not in measure_data
                and obis_map.FIELD_METER_MANUFACTURER not in measure_data
            ):
                _LOGGER.debug("Decoded measure data is missing required info")
                continue

            meter_info = MeterInfo.from_measure_data(measure_data)
            self._is_p1 = message.message_type == han_type.MeterMessageType.P1
            if meter_info.meter_id or self._is_p1:
                return meter_info
            if without_meter_id is None:
                deadline = loop.time() + MAX_FRAME_WAIT_TIME
                self._phase(_wait_for_meter_id(meter_info.name))
            without_meter_id = meter_info

        return without_meter_id

    def _note_protection(self, message: han_type.MeterMessageBase) -> None:
        """Note why the first protected message that was not decoded was not.

        A message that is not protected, or not well-formed, is passed over. An
        encrypted P1 telegram has a system title of no octets: its manufacturer is
        in the identification line.
        """
        payload = message.payload
        try:
            described = han_protection.describe_protection(payload or b"")
        except han_protection.MalformedProtectionError:
            return
        if (
            described is not None
            and described.manufacturer_id is None
            and isinstance(message, dlde.DataReadout)
        ):
            with contextlib.suppress(ValueError):
                described = dataclasses.replace(
                    described,
                    manufacturer_id=message.identification_line.manufacturer_id,
                )
        if described is not None and self._protection_error is None:
            self._protection = described
            self._protection_error = self._why_not_decoded(payload or b"", described)

    def _why_not_decoded(
        self, payload: bytes, described: han_protection.ProtectionInfo
    ) -> FormError:
        """Return why a protected message was not decoded.

        Decrypted without its tag checked, the content of a wrong key is noise, and
        so not to be told from a list that no decoder knows.
        """
        if not described.supported:
            return FormError.UNSUPPORTED_PROTECTION
        if self._security_keys is None:
            return FormError.KEYS_REQUIRED
        try:
            unprotected = han_protection.unprotect(payload, self._security_keys)
        except han_protection.AuthenticationError:
            return FormError.WRONG_KEYS
        except han_protection.ProtectionError:
            return FormError.UNSUPPORTED_PROTECTION
        if unprotected.verified:
            return FormError.ENCRYPTED_LIST_NOT_KNOWN
        return FormError.KEYS_NOT_VERIFIED

    async def _async_meter_info_or_error(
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
            self._error = FormError.UNKNOWN
            return None
        if meter_info is None:
            self._error = self._protection_error or FormError.TIMEOUT_READ_MESSAGES
        return meter_info

    async def _async_try_get_message(
        self,
        measure_queue: asyncio.Queue[han_type.MeterMessageBase],
        wait: float,
    ) -> han_type.MeterMessageBase | None:
        # Catch the TimeoutError outside the timeout block: inside it the timeout is
        # still a CancelledError, and catching that would also swallow a real
        # cancellation of the flow.
        try:
            async with asyncio.timeout(wait):
                return await measure_queue.get()
        except TimeoutError:
            _LOGGER.debug("Timeout waiting %.1f seconds for meter measure", wait)
            return None

    async def _async_read_device(self, config: dict[str, Any]) -> MeterInfo | None:
        """Connect to the meter and read it, or return None with an error set.

        Tells the phase of waiting for data once connected, after finding the baud
        rate and parity if they are to be found.
        """
        candidates = _candidates_for(config)
        if candidates:
            config = {**config, **_as_config(candidates[0])}
        measure_queue: asyncio.Queue[han_type.MeterMessageBase] = asyncio.Queue()
        reader = CountingReader()
        connection_factory = get_connection_factory(config, measure_queue, reader)

        name = connection_name(config)

        try:
            transport, protocol = await async_open(connection_factory, config)
        except OpenError as failed:
            self._error = FormError(failed.error)
            if failed.error is ConnectError.TIMEOUT_CONNECT:
                _LOGGER.debug(
                    "No connection to HAN-port %s within %.1f s", name, CONNECT_TIMEOUT
                )
            else:
                log_connection_error(failed.cause, config, failed.error, _LOGGER)
            return None

        meter_info = None
        try:
            settings = candidates[0] if candidates else None
            if len(candidates) > 1:
                settings = await self._async_find_settings(
                    transport, reader, measure_queue, config, candidates
                )
                if settings is None:
                    return None
            if settings is not None:
                self._found_settings = _as_config(settings)
            self._phase(_wait_for_data(_shown_connection(config)))
            meter_info = await self._async_meter_info_or_error(
                measure_queue, f"HAN-port {name}"
            )
            _LOGGER.debug(
                "HAN-port %s gave %d bytes, %d valid and %d invalid messages",
                name,
                reader.received_bytes,
                reader.valid,
                reader.invalid,
            )
            if reader.is_unreadable:
                self._error = FormError.UNREADABLE_DATA
        finally:
            closed = await _async_close(transport, protocol)

        if closed:
            return meter_info
        if is_network_connection(config):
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
            self._error = FormError.SERIAL_PORT_NOT_RELEASED
        return None

    async def _async_find_settings(
        self,
        transport: Any,
        reader: CountingReader,
        measure_queue: asyncio.Queue[han_type.MeterMessageBase],
        config: Mapping[str, Any],
        candidates: list[LineSettings],
    ) -> LineSettings | None:
        """Find the baud rate and parity on the open port, or set an error."""

        def on_try(settings: LineSettings, number: int) -> None:
            self._phase(_try_settings(config, settings, number, len(candidates)))

        try:
            found = await async_find_settings(
                transport, reader, measure_queue, candidates, on_try
            )
        # Every error is shown in the form, and logged by log_connection_error
        except Exception as ex:  # noqa: BLE001
            self._connection_failed(ex, config)
            return None

        if found.settings is None:
            self._error = (
                FormError.UNREADABLE_DATA
                if found.got_data
                else FormError.TIMEOUT_READ_MESSAGES
            )
        else:
            _LOGGER.debug(
                "HAN-port %s is read with %s", connection_name(config), found.settings
            )
        return found.settings

    def _connection_failed(self, ex: Exception, config: Mapping[str, Any]) -> None:
        """Show the error in the form, and log it."""
        error = FormError(connection_error(ex, config))
        self._error = error
        log_connection_error(ex, config, error, _LOGGER)

    async def _async_read_mqtt(
        self, hass: HomeAssistant, config: dict[str, Any]
    ) -> MeterInfo | None:
        """Read the meter on its topics, or return None with an error set."""
        measure_queue: asyncio.Queue[han_type.MeterMessageBase] = asyncio.Queue()

        @callback
        def message_received(mqtt_message: mqtt.ReceiveMessage) -> None:
            """Handle new MQTT messages."""
            for meter_message in get_meter_messages(mqtt_message):
                measure_queue.put_nowait(meter_message)

        topics = mqtt_topics(config[CONF_MQTT_TOPICS])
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
                self._error = FormError.MQTT_NOT_AVAILABLE
                return None
            return await self._async_meter_info_or_error(measure_queue, "MQTT")
        finally:
            # No wait after unsubscribing: setup can subscribe to the same topic
            # again at once (amshan #32), as Home Assistant handles that since
            # 2023.6, and for wildcard topics since 2026.10
            for unsubscribe in unsubscribers:
                unsubscribe()


# The options

# Without a default, an omitted value fails instead of replacing the stored.
# The interval is optional: omitted, the stored one is kept. The scale
# factor has no lower limit in the field, as it must be above 0, which a
# limit cannot tell, and the error says so.
OPTIONS_SCHEMA = probatio.Schema(
    {
        probatio.Required(CONF_OPTIONS_SCALE_FACTOR): selector.NumberSelector(
            selector.NumberSelectorConfig(
                step="any", mode=selector.NumberSelectorMode.BOX
            )
        ),
        probatio.Optional(CONF_OPTIONS_LIVE_ENERGY_INTERVAL): selector.NumberSelector(
            selector.NumberSelectorConfig(
                min=LIVE_ENERGY_INTERVAL_MIN,
                max=LIVE_ENERGY_INTERVAL_MAX,
                step=1,
                unit_of_measurement=UnitOfTime.SECONDS,
                mode=selector.NumberSelectorMode.BOX,
            )
        ),
    }
)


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
        # Not answered, nothing is suggested, and it is left unanswered when saved
        suggested_energy_resolution = chosen_resolution(options)
        if user_input is not None:
            user_input = dict(user_input)
            scale_factor = user_input[CONF_OPTIONS_SCALE_FACTOR]
            if not is_scale_factor(scale_factor):
                errors[CONF_OPTIONS_SCALE_FACTOR] = "invalid_scale_factor"
            interval = user_input.get(CONF_OPTIONS_LIVE_ENERGY_INTERVAL)
            if interval is not None:
                # Read as a number, so decimals are rejected and not cut away
                interval = _as_whole_number(interval)
                user_input[CONF_OPTIONS_LIVE_ENERGY_INTERVAL] = interval
                if not is_live_energy_interval(interval):
                    errors[CONF_OPTIONS_LIVE_ENERGY_INTERVAL] = (
                        "invalid_live_energy_interval"
                    )
            if CONF_OPTIONS_ENERGY_RESOLUTION in user_input:
                # As text, to be shown again if another field is refused
                suggested_energy_resolution = user_input[CONF_OPTIONS_ENERGY_RESOLUTION]
                user_input[CONF_OPTIONS_ENERGY_RESOLUTION] = resolution_from_form(
                    user_input
                )
            if not errors:
                return self.async_create_entry(data={**options, **user_input})
            # Show what was given in the fields again, unless JSON cannot hold it
            if math.isfinite(scale_factor):
                suggested = scale_factor
            if interval is not None and math.isfinite(interval):
                suggested_interval = interval

        # Only a meter whose list does not tell the resolution is asked about it
        schema = OPTIONS_SCHEMA
        if has_energy_resolution(stored_meter_info(self.config_entry)):
            schema = OPTIONS_SCHEMA.extend(OPTIONS_ENERGY_RESOLUTION_SCHEMA.schema)
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                schema,
                {
                    CONF_OPTIONS_SCALE_FACTOR: suggested,
                    CONF_OPTIONS_LIVE_ENERGY_INTERVAL: suggested_interval,
                    CONF_OPTIONS_ENERGY_RESOLUTION: suggested_energy_resolution,
                },
            ),
            errors=errors,
        )
