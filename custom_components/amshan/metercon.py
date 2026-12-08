"""Meter connection module."""

import json
import logging
from typing import TYPE_CHECKING, Any

from han import (
    common as han_type,
    dlde,
    hdlc,
    meter_connection,
    serial_connection_factory as han_serial,
    tcp_connection_factory as han_tcp,
)
import serial

from homeassistant.components import mqtt
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError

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


_LOGGER: logging.Logger = logging.getLogger(__name__)

NETWORK_SERIAL_URLS = ("socket://", "rfc2217://")


def setup_meter_connection(
    config: Mapping[str, Any],
    measure_queue: asyncio.Queue[han_type.MeterMessageBase],
    on_connected: Callable[[asyncio.BaseTransport], None],
) -> meter_connection.ConnectionManager:
    """Initialize ConnectionManager using configured connection type.

    on_connected gets the transport of each new connection.
    """
    connection_factory = get_connection_factory(config, measure_queue)

    async def connect() -> meter_connection.MeterTransportProtocol:
        transport, protocol = await connection_factory()
        on_connected(transport)
        return transport, protocol

    return meter_connection.ConnectionManager(connect)


def is_network_connection(config: Mapping[str, Any]) -> bool:
    """Return whether the connection can die without being closed.

    That is a TCP connection, or a serial port over the network: a socket:// or
    rfc2217:// URL. A local serial port, also one given as a URL such as
    hwgrep://, reports a lost device as an error.
    """
    return CONF_TCP_HOST in config or (
        config.get(CONF_SERIAL_PORT, "").lower().startswith(NETWORK_SERIAL_URLS)
    )


def get_connection_factory(
    config: Mapping[str, Any],
    measure_queue: asyncio.Queue[han_type.MeterMessageBase],
) -> meter_connection.AsyncConnectionFactory:
    """Get connection factory based on configured connection type."""

    async def tcp_connection_factory() -> meter_connection.MeterTransportProtocol:
        return await han_tcp.create_tcp_message_connection(
            measure_queue,
            host=config[CONF_TCP_HOST],
            port=config[CONF_TCP_PORT],
        )

    async def serial_connection_factory() -> meter_connection.MeterTransportProtocol:
        try:
            return await han_serial.create_serial_message_connection(
                measure_queue,
                url=config[CONF_SERIAL_PORT],
                baudrate=config[CONF_SERIAL_BAUDRATE],
                parity=config[CONF_SERIAL_PARITY],
                bytesize=config[CONF_SERIAL_BYTESIZE],
                stopbits=float(config[CONF_SERIAL_STOPBITS]),
                xonxoff=config[CONF_SERIAL_XONXOFF],
                rtscts=config[CONF_SERIAL_RTSCTS],
                dsrdtr=config[CONF_SERIAL_DSRDTR],
                # Two readers of one port would each get only part of the data
                exclusive=True,
            )
        except (ValueError, OverflowError) as ex:
            # pyserial cannot use the port at all, such as an unknown URL protocol
            # or a baud rate too large for the system
            msg = f"Cannot use serial port {config[CONF_SERIAL_PORT]!r}: {ex}"
            raise serial.SerialException(msg) from ex

    # select tcp or serial connection factory
    return (
        tcp_connection_factory if CONF_TCP_HOST in config else serial_connection_factory
    )


async def async_setup_meter_mqtt_subscriptions(
    hass: HomeAssistant,
    config: Mapping[str, Any],
    measure_queue: asyncio.Queue[han_type.MeterMessageBase],
) -> CALLBACK_TYPE:
    """Set up MQTT topic subscriptions."""

    @callback
    def message_received(mqtt_message: mqtt.models.ReceiveMessage) -> None:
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
        for meter_message in get_meter_messages(mqtt_message):
            measure_queue.put_nowait(meter_message)

    topics = {x.strip() for x in config[CONF_MQTT_TOPICS].split(",")}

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
                await mqtt.client.async_subscribe(
                    hass, topic, message_received, 1, encoding=None
                )
            )
    except HomeAssistantError as ex:
        for unsubscribe in unsubscribers:
            unsubscribe()
        raise ConfigEntryNotReady(not_available) from ex
    _LOGGER.debug(
        "Successfully subscribed to %d MQTT topic(s): %s", len(topics), topics
    )

    @callback
    def unsubscribe_mqtt() -> None:
        _LOGGER.debug("Unsubscribe %d MQTT topic(s): %s", len(unsubscribers), topics)
        for unsubscribe in unsubscribers:
            unsubscribe()

    return unsubscribe_mqtt


def get_meter_messages(
    mqtt_message: mqtt.models.ReceiveMessage,
) -> list[han_type.MeterMessageBase]:
    """Get the meter messages of an MQTT message.

    A Tibber Pulse envelope gives one message for each valid frame or P1 telegram,
    in order, and text from the Pulse gives none. Other payloads give at most one
    message. Invalid frames and telegrams, such as those with a wrong checksum, and
    frames without payload, are left out. Use this both when setting up and when
    running, so that no reader gets the first frame of an envelope only.
    """
    payload = _payload_as_bytes(mqtt_message)
    pulse_messages = tibber_pulse.read_mqtt_payload(payload)
    if pulse_messages is None:
        message = _get_meter_message(mqtt_message, payload)
        return [message] if message else []

    if pulse_messages:
        _LOGGER.debug(
            "Got %d meter messages from Tibber Pulse envelope from topic %s",
            len(pulse_messages),
            mqtt_message.topic,
        )
    messages: list[han_type.MeterMessageBase] = []
    for message in pulse_messages:
        if message.is_valid and message.payload is not None:
            messages.append(message)
        else:
            _LOGGER.debug(
                "Got invalid meter message in Tibber Pulse envelope from topic %s: %s",
                mqtt_message.topic,
                message.as_bytes.hex(),
            )
    return messages


def _payload_as_bytes(mqtt_message: mqtt.models.ReceiveMessage) -> bytes:
    """Return the payload of a message subscribed to with encoding None.

    Home Assistant gives such a payload as bytes. A payload given as text is
    encoded back to the bytes it was decoded from.
    """
    payload = mqtt_message.payload
    if isinstance(payload, bytes):
        return payload
    if isinstance(payload, str):
        return payload.encode()
    return bytes(payload)


def _get_meter_message(
    mqtt_message: mqtt.models.ReceiveMessage, payload: bytes
) -> han_type.MeterMessageBase | None:
    """Get the meter message of a payload other than a Tibber Pulse envelope or text."""
    # Try first to read as HDLC-frame.
    message = _try_read_meter_message(payload)
    if message is not None:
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

    # Try message containing DLMS (binary) message without HDLC framing
    # Some bridges encode the binary data as hex string, and this must be decoded
    if _is_hex_string(payload):
        payload = _hex_payload_to_binary(payload)
    return han_type.DlmsMessage(payload)


def _try_read_meter_message(payload: bytes) -> han_type.MeterMessageBase | None:
    """Try to parse HDLC-frame from payload."""
    if payload.startswith(b"/"):
        try:
            return dlde.DataReadout(payload)
        except ValueError as ex:
            _LOGGER.debug("Starts with '/', but not a valid P1 message: %s", ex)

    frame_reader = hdlc.HdlcFrameReader(
        use_octet_stuffing=False, use_abort_sequence=False
    )

    # Reader expects flag sequence in start and end.
    flag_seqeuence = hdlc.HdlcFrameReader.FLAG_SEQUENCE.to_bytes(1, byteorder="big")
    if not payload.startswith(flag_seqeuence):
        frame_reader.read(flag_seqeuence)

    frames = frame_reader.read(payload)
    if len(frames) == 0:
        # add flag sequence to the end
        frames = frame_reader.read(flag_seqeuence)

    if len(frames) > 0:
        return frames[0]

    if not _is_hex_string(payload):
        return None

    return _try_read_meter_message(_hex_payload_to_binary(payload))


def _is_hex_string(payload: bytes) -> bool:
    if (len(payload) % 2) == 0:
        try:
            int(payload, 16)
        except ValueError:
            return False
        else:
            return True
    return False


def _hex_payload_to_binary(payload: bytes) -> bytes:
    return bytes.fromhex(payload.decode("utf8"))
