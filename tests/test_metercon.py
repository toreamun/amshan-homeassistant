"""Tests for the meter connections and for reading meter messages from MQTT."""

import asyncio
import os
import sys
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

from han import autodecoder, common as han_type
import pytest
import serial

from custom_components.amshan.const import (
    CONF_CONNECTION_CONFIG,
    CONF_SERIAL_BAUDRATE,
    CONF_SERIAL_BYTESIZE,
    CONF_SERIAL_DSRDTR,
    CONF_SERIAL_PARITY,
    CONF_SERIAL_PORT,
    CONF_SERIAL_RTSCTS,
    CONF_SERIAL_STOPBITS,
    CONF_SERIAL_XONXOFF,
)
from custom_components.amshan.metercon import get_connection_factory, get_meter_messages

from . import frames, read_fixture_bytes, read_hdlc_fixture, tcp_data

FIXTURE = "issue055_kaifa_hdlc_15.hex"
FRAME = read_fixture_bytes(FIXTURE)
DLMS = read_hdlc_fixture(FIXTURE).payload


def _message(payload: str | bytes | bytearray) -> SimpleNamespace:
    """Return the parts of an MQTT message that get_meter_messages uses."""
    return SimpleNamespace(payload=payload, topic="han/meter")


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(FRAME, id="hdlc"),
        pytest.param(FRAME[1:-1], id="hdlc-without-flags"),
        pytest.param(FRAME.hex().encode(), id="hdlc-as-hex"),
        pytest.param(DLMS, id="dlms"),
        pytest.param(DLMS.hex().encode(), id="dlms-as-hex"),
        pytest.param(FRAME.hex(), id="hdlc-as-hex-given-as-str"),
        pytest.param(bytearray(FRAME), id="hdlc-given-as-bytearray"),
    ],
)
def test_payload_formats(payload: str | bytes | bytearray) -> None:
    """HDLC frames and DLMS messages are read, binary or as hex text.

    Also when the payload is given as text or as a bytearray, as the type of
    ReceiveMessage.payload allows.
    """
    [message] = get_meter_messages(_message(payload))

    decoder = autodecoder.AutoDecoder()
    decoded = decoder.decode_message(message)
    assert decoded["active_power_import"] == 5419
    assert decoded == decoder.decode_message(read_hdlc_fixture(FIXTURE))


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(b'{"power": 1}', id="json"),
        pytest.param(frames.with_bad_fcs(FRAME), id="bad-fcs"),
    ],
)
def test_ignored_payloads(payload: bytes) -> None:
    """JSON objects and frames with a bad checksum give no message."""
    assert get_meter_messages(_message(payload)) == []


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(b"0x12", id="hex-prefix"),
        pytest.param(b"0a_b", id="underscore"),
    ],
)
def test_text_int_reads_as_hex_is_read_as_binary(payload: bytes) -> None:
    """Text that int() reads as a hex number, but that is not hex data, is binary."""
    messages = get_meter_messages(_message(payload))

    assert [message.as_bytes for message in messages] == [payload]


P1_TELEGRAM = frames.p1_readout(
    "ABC5XYZ", ["1-0:32.7.0(230.1*V)", "1-0:1.8.0(000001.000*kWh)"]
)


@pytest.mark.parametrize(
    "before",
    [
        pytest.param(b"", id="alone"),
        pytest.param(b"B4C\r\n", id="end-of-the-telegram-before"),
        pytest.param(b"!B4C\r\n", id="end-line-of-the-telegram-before"),
        pytest.param(b"a/b\r\n", id="slash-in-the-text-before"),
        pytest.param(b"\r\n", id="line-break"),
        pytest.param(b" ", id="space"),
    ],
)
def test_a_p1_telegram_gives_one_message(before: bytes) -> None:
    """A P1 telegram gives one valid message, also when the payload has text before it.

    A P1 reader may send the end of the previous telegram before the next one.
    The identification line must still be read, so that the meter is known.
    """
    [message] = get_meter_messages(_message(before + P1_TELEGRAM))

    assert message.is_valid
    assert message.as_bytes == P1_TELEGRAM
    [decoded] = _decode_all([message])
    assert decoded["meter_manufacturer_id"] == "ABC"
    assert decoded["voltage_l1"] == 230.1


@pytest.mark.parametrize(
    "before",
    [
        pytest.param(b"", id="alone"),
        pytest.param(b"B4C\r\n", id="end-of-the-telegram-before"),
    ],
)
@pytest.mark.parametrize(
    "damaged",
    [
        pytest.param(P1_TELEGRAM.replace(b"230.1", b"231.1"), id="changed-value"),
        pytest.param(P1_TELEGRAM.replace(b"\r\n", b"\n"), id="line-feeds-only"),
    ],
)
def test_a_p1_telegram_with_a_bad_checksum_gives_no_message(
    before: bytes, damaged: bytes
) -> None:
    """A P1 telegram with a wrong checksum gives no message, after text or not.

    The checksum covers the line breaks, so a telegram whose line breaks were
    changed on the way is not valid either.
    """
    assert get_meter_messages(_message(before + damaged)) == []


def test_a_p1_telegram_after_text_as_hex_is_read_as_p1() -> None:
    """A P1 telegram after text is read as P1 also when the payload is hex text."""
    payload = (b"B4C\r\n" + P1_TELEGRAM).hex().encode()

    [message] = get_meter_messages(_message(payload))

    assert message.is_valid
    assert message.as_bytes == P1_TELEGRAM


def test_a_p1_telegram_with_a_lowercase_letter_in_the_flag_id_is_read() -> None:
    """The third letter of the manufacturer id may be lowercase, as in ISk."""
    telegram = frames.p1_readout("ISk5\\2MT382-1000", ["1-0:1.8.0(000001.000*kWh)"])

    [message] = get_meter_messages(_message(b"B4C\r\n" + telegram))

    assert message.is_valid
    assert message.as_bytes == telegram


@pytest.mark.parametrize(
    ("before", "message_type"),
    [
        pytest.param(b"\x00", han_type.MeterMessageType.DLMS, id="not-text"),
        pytest.param(FRAME, han_type.MeterMessageType.HDLC_DLMS, id="hdlc-frame"),
    ],
)
def test_binary_data_before_a_p1_telegram_is_read_as_before(
    before: bytes, message_type: han_type.MeterMessageType
) -> None:
    """Only text may come before a P1 telegram, so binary data before it is not P1."""
    [message] = get_meter_messages(_message(before + P1_TELEGRAM))

    assert message.message_type == message_type


@pytest.mark.parametrize(
    "before",
    [
        pytest.param(P1_TELEGRAM[:30], id="start-of-a-cut-telegram"),
        pytest.param(b"noise /XYZ9" + b"x" * 17 + b"\r\n", id="text-like-an-ident"),
    ],
)
def test_a_whole_p1_telegram_after_a_false_start_is_read(before: bytes) -> None:
    """The whole telegram is read when the text before it has an identification line.

    Such a line may be the start of a telegram that was cut, or text that looks
    like one.
    """
    [message] = get_meter_messages(_message(before + P1_TELEGRAM))

    assert message.is_valid
    assert message.as_bytes == P1_TELEGRAM


def test_a_p1_telegram_with_a_damaged_identification_line_gives_no_message() -> None:
    """A telegram that starts with "/" is read as P1, also when its ident is damaged.

    It must not be read in another way, where the checksum is not checked.
    """
    damaged = P1_TELEGRAM.replace(b"/ABC5", b"/AB15", 1)

    assert get_meter_messages(_message(damaged)) == []


def test_a_p1_telegram_without_checksum_after_text_is_read() -> None:
    """A telegram with no checksum after "!" is read, also after text."""
    telegram = P1_TELEGRAM[: P1_TELEGRAM.rindex(b"!") + 1] + b"\r\n"

    [message] = get_meter_messages(_message(b"B4C\r\n" + telegram))

    assert message.is_valid
    assert message.as_bytes == telegram


@pytest.mark.xfail(
    strict=True,
    reason="A telegram without checksum cannot tell a false start from a true one",
)
def test_a_cut_telegram_before_one_without_checksum_is_not_merged() -> None:
    """The start of a cut telegram is not read together with the telegram after it.

    With a checksum, the false start gives an invalid telegram and the next start is
    tried. Without one, the two are read as one telegram.
    """
    telegram = P1_TELEGRAM[: P1_TELEGRAM.rindex(b"!") + 1] + b"\r\n"

    [message] = get_meter_messages(_message(P1_TELEGRAM[:30] + telegram))

    assert message.as_bytes == telegram


@pytest.mark.xfail(
    strict=True,
    reason="A telegram without end line is read as DLMS, without a checksum",
)
@pytest.mark.parametrize(
    "before",
    [
        pytest.param(b"", id="alone"),
        pytest.param(b"B4C\r\n", id="end-of-the-telegram-before"),
    ],
)
def test_a_p1_telegram_without_end_line_gives_no_message(before: bytes) -> None:
    """A telegram that was cut before its end line gives no message."""
    cut = P1_TELEGRAM[: P1_TELEGRAM.rindex(b"!")]

    assert get_meter_messages(_message(before + cut)) == []


def test_a_tibber_pulse_envelope_of_p1_telegrams_gives_one_message_each() -> None:
    """Each P1 telegram of a Tibber Pulse envelope gives a valid message."""
    telegrams = [
        frames.p1_readout("ABC5XYZ", [f"1-0:1.8.0(00000{n}.000*kWh)"]) for n in (1, 2)
    ]

    messages = get_meter_messages(_message(frames.p1_envelope(*telegrams)))

    assert [m.as_bytes for m in messages] == telegrams
    assert [d["active_power_import_total"] for d in _decode_all(messages)] == [
        1000,
        2000,
    ]


def _decode_all(messages: list[Any]) -> list[dict[str, Any]]:
    decoder = autodecoder.AutoDecoder()
    return [decoder.decode_message(message) for message in messages]


def test_every_frame_of_a_tibber_pulse_envelope_is_read() -> None:
    """Each frame of a Tibber Pulse envelope gives a message, in order."""
    envelope = frames.pulse_envelope(
        frames.han_record(FRAME), frames.han_record(FRAME), frames.han_record(FRAME)
    )

    messages = get_meter_messages(_message(envelope))

    expected = autodecoder.AutoDecoder().decode_message(read_hdlc_fixture(FIXTURE))
    assert _decode_all(messages) == [expected] * 3


def test_a_tibber_pulse_frame_with_a_bad_checksum_is_left_out() -> None:
    """A frame in an envelope with a bad checksum gives no message."""
    bad = frames.with_bad_fcs(FRAME)
    envelope = frames.pulse_envelope(
        frames.han_record(FRAME), frames.han_record(bad), frames.han_record(FRAME)
    )

    assert len(get_meter_messages(_message(envelope))) == 2


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(b"Debug: Recovered duplicated data from meter.", id="debug"),
        pytest.param(b"Hello", id="hello"),
    ],
)
def test_tibber_pulse_text_gives_no_messages(payload: bytes) -> None:
    """Text from a Tibber Pulse gives no message, instead of a message to decode."""
    assert get_meter_messages(_message(payload)) == []


TIBBER_PULSE_PREFIX = bytes.fromhex("08dcd902")


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(
            frames.pulse_envelope(frames.pulse_record(b"P1", b"x")), id="p1-records"
        ),
        pytest.param(
            frames.pulse_envelope(frames.han_record(FRAME))[:-5], id="cut-only-record"
        ),
        pytest.param(TIBBER_PULSE_PREFIX + b"\x00\x00" + FRAME, id="garbage"),
    ],
)
def test_a_tibber_pulse_envelope_is_never_read_as_another_format(
    payload: bytes,
) -> None:
    """An envelope that cannot be read, or has no HAN records, gives no message."""
    assert payload.startswith(TIBBER_PULSE_PREFIX)

    assert get_meter_messages(_message(payload)) == []


# As the config flow stores it: bytesize as int and stopbits as float
SERIAL_CONFIG = {
    CONF_SERIAL_PORT: "/dev/ttyAMSHANTEST",
    CONF_SERIAL_BAUDRATE: 2400,
    CONF_SERIAL_PARITY: "N",
    CONF_SERIAL_BYTESIZE: 8,
    CONF_SERIAL_STOPBITS: 1.0,
    CONF_SERIAL_XONXOFF: False,
    CONF_SERIAL_RTSCTS: False,
    CONF_SERIAL_DSRDTR: False,
}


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
        "serial_asyncio.create_serial_connection",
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
            with pytest.raises(
                serial.SerialException, match="Could not exclusively lock port"
            ):
                await factory()
        finally:
            transport.close()
            await asyncio.wait_for(protocol.done, 1)
    finally:
        os.close(device)
        os.close(controller)
