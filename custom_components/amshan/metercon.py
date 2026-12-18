"""The connection to the meter, and the messages that come on MQTT."""

import json
import logging
import os
import re
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from han import (
    common as han_type,
    dlde,
    hdlc,
    meter_connection,
    serial_connection_factory as han_serial,
    tcp_connection_factory as han_tcp,
)
import serialx

from homeassistant.components import mqtt
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryError,
    ConfigEntryNotReady,
    HomeAssistantError,
)

from . import tibber_pulse
from .const import (
    CONF_MQTT_TOPICS,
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
)

if TYPE_CHECKING:
    import asyncio
    from collections.abc import Callable, Mapping

    from .reading_counts import ReadingCounts


_LOGGER: logging.Logger = logging.getLogger(__name__)

# The URL types of serialx that carry only the data, and not the settings of the
# port, which are set in the device at the other end
RAW_TCP_URL_SCHEMES = frozenset({"socket", "tcp"})

# The URL types of serialx that connect to a host and port over TCP
TCP_SERIAL_URL_SCHEMES = RAW_TCP_URL_SCHEMES | {"rfc2217"}

# The URL types of serialx that go over the network. esphome:// is only there
# when aioesphomeapi is installed. esphome-hass:// is an ESPHome serial proxy as
# Home Assistant lists it in the port selector, through its ESPHome integration.
NETWORK_SERIAL_URL_SCHEMES = TCP_SERIAL_URL_SCHEMES | {"esphome", "esphome-hass"}

# The user name and password before the host of a URL, as in
# rfc2217://user:password@host:2217. It ends at the last @ before the path.
_URL_USER_INFO = re.compile(r"^(\s*[A-Za-z][A-Za-z0-9+.-]*://)[^/?#]*@")

# The start of what may be the identification line of a P1 telegram, such as
# /ISK5\2M550T-1012 (the same start as in han.dlde).
_P1_IDENT_START = re.compile(rb"/[A-Z]{2}[A-Za-z]\d")
# An octet that is not ASCII text, which a P1 telegram and text before it never have.
_NOT_ASCII_TEXT = re.compile(rb"[^\t\n\r\x20-\x7e]")


def setup_meter_connection(
    config: Mapping[str, Any],
    measure_queue: asyncio.Queue[han_type.MeterMessageBase],
    on_connected: Callable[[asyncio.BaseTransport], None],
    counts: ReadingCounts,
) -> meter_connection.ConnectionManager:
    """Initialize ConnectionManager using configured connection type.

    on_connected gets the transport of each new connection.
    """

    async def connect() -> meter_connection.MeterTransportProtocol:
        connection_factory = get_connection_factory(
            config, measure_queue, counts.new_reader()
        )
        try:
            transport, protocol = await connection_factory()
        except Exception:
            counts.connection_failed()
            raise

        counts.connected()
        on_connected(transport)
        return transport, protocol

    return meter_connection.ConnectionManager(connect)


def is_network_connection(config: Mapping[str, Any]) -> bool:
    """Return whether the connection goes over the network.

    That is a TCP connection, or a serial port over the network: a socket://,
    tcp://, rfc2217:// or esphome:// URL. Such a connection can die without being
    closed, and its errors are those of the network, not of a serial port. A local
    serial port, also one given as a URL such as device://, reports a lost device
    as an error.
    """
    if CONF_TCP_HOST in config:
        return True
    return _serial_url_scheme(config) in NETWORK_SERIAL_URL_SCHEMES


def is_raw_tcp_serial(config: Mapping[str, Any]) -> bool:
    """Return whether the serial port is a URL whose settings are not used."""
    return _serial_url_scheme(config) in RAW_TCP_URL_SCHEMES


def _serial_url_scheme(config: Mapping[str, Any]) -> str:
    """Return the type of the URL of a serial port, or nothing if it is no URL."""
    try:
        # As serialx finds the type of a URL, so blanks before it are skipped
        return urlparse(str(config.get(CONF_SERIAL_PORT, ""))).scheme
    except ValueError:
        return ""


def mqtt_topics(value: str) -> list[str]:
    """Return the MQTT topics of a list separated by commas.

    Stripped of white space, with empty topics and repeats left out, in the
    order entered.
    """
    return list(dict.fromkeys(x.strip() for x in value.split(",") if x.strip()))


def redact_serial_port(port: str) -> str:
    """Return the serial port without the secrets a URL can have, for logging.

    serialx hides the values of the parameters it knows as secrets, such as the
    key of esphome://, but not a user name and password before the host.
    """
    return _URL_USER_INFO.sub(r"\1REDACTED@", serialx.redact_uri(port))


def _stop_bits(config: Mapping[str, Any]) -> float:
    """Return the stop bits to ask serialx for.

    A local port on POSIX has no 1.5 stop bits. pyserial, which opened the ports
    before serialx, used 2 there, while serialx refuses to open the port. 2 keeps
    a port set up with 1.5 working. A port over the network gets 1.5, as the port
    at the other end may have it.
    """
    stop_bits = float(config[CONF_SERIAL_STOPBITS])
    if (
        stop_bits == 1.5  # noqa: PLR2004
        and os.name == "posix"
        and not is_network_connection(config)
    ):
        _LOGGER.debug(
            "Using 2 stop bits for %s, as a local port has no 1.5 stop bits",
            redact_serial_port(str(config[CONF_SERIAL_PORT])),
        )
        return 2.0
    return stop_bits


def get_connection_factory(
    config: Mapping[str, Any],
    measure_queue: asyncio.Queue[han_type.MeterMessageBase],
    reader: han_type.MeterReaderBase[Any] | None = None,
) -> meter_connection.AsyncConnectionFactory:
    """Get connection factory based on configured connection type.

    The messages are read by the reader, or by those of the library.
    """
    readers = [reader] if reader else None

    async def tcp_connection_factory() -> meter_connection.MeterTransportProtocol:
        return await han_tcp.create_tcp_message_connection(
            measure_queue,
            host=config[CONF_TCP_HOST],
            port=config[CONF_TCP_PORT],
            readers=readers,
        )

    async def serial_connection_factory() -> meter_connection.MeterTransportProtocol:
        return await han_serial.create_serial_message_connection(
            measure_queue,
            url=config[CONF_SERIAL_PORT],
            baudrate=config[CONF_SERIAL_BAUDRATE],
            parity=config[CONF_SERIAL_PARITY],
            bytesize=config[CONF_SERIAL_BYTESIZE],
            stopbits=_stop_bits(config),
            xonxoff=config[CONF_SERIAL_XONXOFF],
            rtscts=config[CONF_SERIAL_RTSCTS],
            dsrdtr=config[CONF_SERIAL_DSRDTR],
            # Two readers of one port would each get only part of the data
            exclusive=True,
            readers=readers,
        )

    # select tcp or serial connection factory
    return (
        tcp_connection_factory if CONF_TCP_HOST in config else serial_connection_factory
    )


async def async_setup_meter_mqtt_subscriptions(
    hass: HomeAssistant,
    config: Mapping[str, Any],
    measure_queue: asyncio.Queue[han_type.MeterMessageBase],
    counts: ReadingCounts,
) -> CALLBACK_TYPE:
    """Set up MQTT topic subscriptions."""

    @callback
    def message_received(mqtt_message: mqtt.ReceiveMessage) -> None:
        """Handle new MQTT messages."""
        _LOGGER.debug(
            (
                "Message with timestamp %s, QOS %d, retain flagg %s, "
                "and payload length %d received "
                "from topic %s from subscription to topic %s"
            ),
            mqtt_message.timestamp,
            mqtt_message.qos,
            bool(mqtt_message.retain),
            len(mqtt_message.payload),
            mqtt_message.topic,
            mqtt_message.subscribed_topic,
        )
        counts.mqtt_message_received()
        for meter_message in get_meter_messages(
            mqtt_message, counts.mqtt_meter_message_received
        ):
            measure_queue.put_nowait(meter_message)

    topics = mqtt_topics(config[CONF_MQTT_TOPICS])
    if not topics:
        # Not set up without a topic, which would never get data
        msg = "The entry has no MQTT topic. Remove it and set it up again"
        raise ConfigEntryError(msg)

    # Let Home Assistant try again when MQTT is not set up or not enabled yet.
    # A fixed message, as MQTT's error texts are not loaded until it is set up.
    not_available = (
        "MQTT is not available. Check that the MQTT integration is set up and enabled"
    )
    if not await mqtt.async_wait_for_mqtt_client(hass):
        raise ConfigEntryNotReady(not_available)

    _LOGGER.debug("Try to subscribe to %d MQTT topic(s): %s", len(topics), topics)
    unsubscribers: list[CALLBACK_TYPE] = []
    try:
        # One at a time, so those made before a failure are unsubscribed
        for topic in topics:
            unsubscribers.append(  # noqa: PERF401
                await mqtt.async_subscribe(
                    hass, topic, message_received, 1, encoding=None
                )
            )
    # Unsubscribed on any error, also a cancel; only an error from MQTT is worth a
    # retry, others are passed on
    except BaseException as ex:
        _unsubscribe_all(unsubscribers)
        if isinstance(ex, HomeAssistantError):
            raise ConfigEntryNotReady(not_available) from ex
        raise
    _LOGGER.debug(
        "Successfully subscribed to %d MQTT topic(s): %s", len(topics), topics
    )

    @callback
    def unsubscribe_mqtt() -> None:
        _LOGGER.debug("Unsubscribe %d MQTT topic(s): %s", len(unsubscribers), topics)
        _unsubscribe_all(unsubscribers)

    return unsubscribe_mqtt


def _unsubscribe_all(unsubscribers: list[CALLBACK_TYPE]) -> None:
    """Unsubscribe each topic, and go on after an error, which is logged."""
    for unsubscribe in unsubscribers:
        try:
            unsubscribe()
        except Exception:
            _LOGGER.exception("Error unsubscribing from an MQTT topic")


def get_meter_messages(
    mqtt_message: mqtt.ReceiveMessage,
    on_message: Callable[[han_type.MeterMessageBase], None] = lambda _: None,
) -> list[han_type.MeterMessageBase]:
    """Get the meter messages of an MQTT message.

    A Tibber Pulse envelope gives one message for each valid frame or P1 telegram,
    in order, and text from the Pulse gives none. Other payloads give at most one
    message. Invalid frames and telegrams, such as those with a wrong checksum, and
    frames without payload, are left out. Use this both when setting up and when
    running, so that no reader gets the first frame of an envelope only.

    on_message is called with each message, also those that are left out.
    """
    payload = _payload_as_bytes(mqtt_message)
    pulse_messages = tibber_pulse.read_mqtt_payload(payload)
    if pulse_messages is None:
        message = _get_meter_message(mqtt_message, payload, on_message)
        return [message] if message else []

    if pulse_messages:
        _LOGGER.debug(
            "Got %d meter messages from Tibber Pulse envelope from topic %s",
            len(pulse_messages),
            mqtt_message.topic,
        )
    messages: list[han_type.MeterMessageBase] = []
    for message in pulse_messages:
        on_message(message)
        if message.is_valid and message.payload is not None:
            messages.append(message)
        else:
            _LOGGER.debug(
                "Got invalid meter message in Tibber Pulse envelope from topic %s: %s",
                mqtt_message.topic,
                message.as_bytes.hex(),
            )
    return messages


def _payload_as_bytes(mqtt_message: mqtt.ReceiveMessage) -> bytes:
    """Return the payload of a message subscribed to with encoding None.

    Home Assistant gives such a payload as bytes, but the type of the payload also
    allows text and bytearray. Text is encoded as UTF-8, and a bytearray is copied
    to bytes.
    """
    payload = mqtt_message.payload
    return payload.encode() if isinstance(payload, str) else bytes(payload)


def _get_meter_message(
    mqtt_message: mqtt.ReceiveMessage,
    payload: bytes,
    on_message: Callable[[han_type.MeterMessageBase], None],
) -> han_type.MeterMessageBase | None:
    """Get the meter message of a payload other than a Tibber Pulse envelope.

    Status text from the Tibber Pulse is read elsewhere, as no messages. A P1
    telegram is text too, and is read here.
    """
    # Try first to read as a P1 telegram or an HDLC frame.
    message = _try_read_meter_message(payload)
    if message is not None:
        on_message(message)
        if message.message_type == han_type.MeterMessageType.P1:
            if message.is_valid:
                _LOGGER.debug(
                    "Got valid P1 message from topic %s: %s",
                    mqtt_message.topic,
                    payload.hex(),
                )
                return message

            _LOGGER.debug(
                "Got invalid P1 message from topic %s: %s",
                mqtt_message.topic,
                payload.hex(),
            )

            return None

        if message.is_valid:
            if message.payload is not None:
                _LOGGER.debug(
                    (
                        "Got valid frame of expected length with correct "
                        "checksum from topic %s: %s"
                    ),
                    mqtt_message.topic,
                    payload.hex(),
                )
                return message

            _LOGGER.debug(
                (
                    "Got empty frame of expected length with correct "
                    "checksum from topic %s: %s"
                ),
                mqtt_message.topic,
                payload.hex(),
            )
        else:
            _LOGGER.debug(
                "Got invalid frame from topic %s: %s",
                mqtt_message.topic,
                payload.hex(),
            )
        return None

    try:
        json_data = json.loads(payload)
        if isinstance(json_data, dict):
            _LOGGER.debug(
                "Ignore JSON in payload without HDLC framing from topic %s: %s",
                mqtt_message.topic,
                json_data,
            )
            return None
    except ValueError:
        pass

    _LOGGER.debug(
        "Got payload without HDLC framing from topic %s: %s",
        mqtt_message.topic,
        payload.hex(),
    )

    dlms_message = _read_dlms(payload)
    if dlms_message is not None:
        on_message(dlms_message)
    return dlms_message


def _read_dlms(payload: bytes) -> han_type.DlmsMessage | None:
    """Read a DLMS (binary) message without HDLC framing.

    Return None if the payload is too short for one, such as a status, or an empty
    payload that clears a retained topic.
    """
    # Some bridges encode the binary data as hex string, and this must be decoded
    message = han_type.DlmsMessage(_from_hex(payload) or payload)
    return message if message.is_valid else None


def _try_read_meter_message(payload: bytes) -> han_type.MeterMessageBase | None:
    """Try to read a P1 telegram or an HDLC frame from the payload."""
    if (readout := _read_p1_telegram(payload)) is not None:
        return readout

    frame_reader = hdlc.HdlcFrameReader(
        use_octet_stuffing=False, use_abort_sequence=False
    )

    # Reader expects flag sequence in start and end.
    flag_sequence = hdlc.HdlcFrameReader.FLAG_SEQUENCE.to_bytes(1, byteorder="big")
    if not payload.startswith(flag_sequence):
        frame_reader.read(flag_sequence)

    frames = frame_reader.read(payload)
    if len(frames) == 0:
        # add flag sequence to the end
        frames = frame_reader.read(flag_sequence)

    if len(frames) > 0:
        return frames[0]

    binary = _from_hex(payload)
    if not binary:
        return None

    return _try_read_meter_message(binary)


def _read_p1_telegram(payload: bytes) -> dlde.DataReadout | None:
    """Read the P1 telegram of a payload, or return None if it has none.

    A P1 reader may send the end of the previous telegram, or the start of one that
    was cut, before the next telegram. So the telegram may start at any
    identification line in the text at the start of the payload, and the first
    one that gives a valid telegram is used. If none does, the first telegram that
    could be read is returned, to be left out as invalid. A payload that starts
    with "/" and has an end line ("!") is always read as P1, so that it is never
    read in another way, where the checksum is not checked; one without an end line
    is still read as DLMS. HDLC frames and DLMS have octets that are not
    text near the start, and hex text has no "/", so neither is read here.
    """
    not_text = _NOT_ASCII_TEXT.search(payload)
    text_end = not_text.start() if not_text else len(payload)
    starts = [match.start() for match in _P1_IDENT_START.finditer(payload, 0, text_end)]
    if payload.startswith(b"/") and starts[:1] != [0]:
        starts.insert(0, 0)

    first: dlde.DataReadout | None = None
    for start in starts:
        try:
            readout = dlde.DataReadout(payload[start:])
        except ValueError as ex:
            _LOGGER.debug("Starts as a P1 telegram, but is not one: %s", ex)
            continue
        if readout.is_valid:
            return readout
        if first is None:
            first = readout
    return first


def _from_hex(payload: bytes) -> bytes | None:
    """Return the binary data of a payload of hex text, or None if it is not hex.

    bytes.fromhex takes bytes from Python 3.14.
    """
    try:
        return bytes.fromhex(payload)
    except ValueError:
        return None
