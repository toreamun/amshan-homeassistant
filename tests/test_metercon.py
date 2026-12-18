"""Tests for the meter connections and for reading meter messages from MQTT."""

import asyncio
import errno
import logging
import os
import sys
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

from han import autodecoder, common as han_type
import pytest
import serialx

from custom_components.amshan.const import (
    CONF_CONNECTION_CONFIG,
    CONF_SERIAL_PORT,
    CONF_SERIAL_STOPBITS,
)
from custom_components.amshan.metercon import (
    NETWORK_SERIAL_URL_SCHEMES,
    get_connection_factory,
    get_meter_messages,
    is_network_connection,
    mqtt_topics,
    redact_serial_port,
)

from . import SERIAL_CONFIG, frames, read_fixture_bytes, read_hdlc_fixture, tcp_data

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


def test_an_empty_frame_is_logged_as_empty_and_not_as_invalid(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A valid frame without information is logged once, as empty."""
    caplog.set_level(logging.DEBUG, "custom_components.amshan.metercon")

    frame = frames.frame_without_information()

    assert get_meter_messages(_message(frame)) == []

    logged = [record.getMessage() for record in caplog.records]
    expected = (
        "Got empty frame of expected length with correct checksum from topic "
        f"han/meter: {frame.hex()}"
    )
    assert [text for text in logged if text.startswith("Got ")] == [expected]


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(b"0x1234", id="hex-prefix"),
        pytest.param(b"0a_b0c", id="underscore"),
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
        "serialx.create_serial_connection",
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
            with pytest.raises(OSError, match="already locked") as raised:
                await factory()
            assert raised.value.errno == errno.EBUSY
        finally:
            transport.close()
            await asyncio.wait_for(protocol.done, 1)
    finally:
        os.close(device)
        os.close(controller)


@pytest.mark.parametrize(
    ("port", "expected"),
    [
        ("/dev/ttyUSB0", False),
        ("/dev/serial/by-id/usb-tcp-meter", False),
        ("socket://192.0.2.10:3001", True),
        ("tcp://192.0.2.10:3001", True),
        ("TCP://192.0.2.10:3001", True),
        ("rfc2217://192.0.2.10:3001", True),
        ("esphome://192.0.2.10/?port_name=han", True),
        # An ESPHome serial proxy as Home Assistant lists it in the port selector
        ("esphome-hass://esphome/01JESPHOMEENTRY?port_name=han", True),
        # serialx skips blanks before the URL, as from a paste
        (" socket://192.0.2.10:3001", True),
        ("\tsocket://192.0.2.10:3001", True),
        # No URL of a network type
        ("socket", False),
        ("192.0.2.10:3001", False),
        ("socket://[::1", False),
        # A local port given as a URL
        ("device:///dev/ttyUSB0", False),
    ],
)
def test_serial_port_over_the_network(port: str, *, expected: bool) -> None:
    """A serial port given as a network URL counts as a network connection."""
    config = {**SERIAL_CONFIG, CONF_SERIAL_PORT: port}

    assert is_network_connection(config) is expected


def test_serialx_takes_tcp_and_socket_urls_for_the_same_connection() -> None:
    """Both URL types are the same kind of connection in serialx, not a local port."""
    tcp = serialx.serial_for_url("tcp://127.0.0.1:1")
    local = serialx.serial_for_url("/dev/ttyUSB0")

    assert type(tcp) is type(serialx.serial_for_url("socket://127.0.0.1:1"))
    assert type(tcp) is not type(local)


@pytest.mark.parametrize(
    ("os_name", "port", "stopbits", "expected"),
    [
        ("posix", "/dev/ttyUSB0", 1.0, 1.0),
        ("posix", "/dev/ttyUSB0", 1.5, 2.0),
        ("posix", "device:///dev/ttyUSB0", 1.5, 2.0),
        ("posix", "/dev/ttyUSB0", 2.0, 2.0),
        # The port at the other end may have 1.5 stop bits
        ("posix", "rfc2217://192.0.2.10:3001", 1.5, 1.5),
        ("nt", "COM3", 1.5, 1.5),
    ],
)
async def test_serial_connection_uses_two_stop_bits_for_one_and_a_half_on_posix(
    caplog: pytest.LogCaptureFixture,
    os_name: str,
    port: str,
    stopbits: float,
    expected: float,
) -> None:
    """A local port on POSIX has no 1.5 stop bits, and gets 2 as with pyserial."""
    caplog.set_level(logging.DEBUG, "custom_components.amshan.metercon")
    config = {**SERIAL_CONFIG, CONF_SERIAL_PORT: port, CONF_SERIAL_STOPBITS: stopbits}

    with (
        # Only for the module, not for the whole process
        patch("custom_components.amshan.metercon.os", SimpleNamespace(name=os_name)),
        patch(
            "custom_components.amshan.metercon.han_serial.create_serial_message_connection"
        ) as create,
    ):
        await get_connection_factory(config, asyncio.Queue())()

    assert create.call_args.kwargs["stopbits"] == expected
    # The change is logged, as the entry still says 1.5
    assert [port in r.getMessage() for r in caplog.records] == (
        [True] if expected != stopbits else []
    )


@pytest.mark.skipif(
    sys.platform != "linux", reason="Opens a pseudo terminal, tried on Linux only"
)
@pytest.mark.parametrize(("stopbits", "two"), [(1.0, False), (1.5, True), (2.0, True)])
async def test_serial_connection_sets_the_stop_bits_of_the_port(
    pty: tuple[int, str], stopbits: float, *, two: bool
) -> None:
    """The stop bits reach the port: 2 for 1.5, which the port does not have."""
    termios = pytest.importorskip("termios")
    config = {**SERIAL_CONFIG, CONF_SERIAL_PORT: pty[1], CONF_SERIAL_STOPBITS: stopbits}

    transport, protocol = await get_connection_factory(config, asyncio.Queue())()
    try:
        port = os.open(pty[1], os.O_RDONLY | os.O_NOCTTY)
        try:
            cflag = termios.tcgetattr(port)[2]
        finally:
            os.close(port)
    finally:
        transport.close()
        await asyncio.wait_for(protocol.done, 1)

    assert bool(cflag & termios.CSTOPB) is two


async def test_serial_connection_passes_an_invalid_port_name_on() -> None:
    """The error of a port name that cannot be used is raised as it is."""
    config = {**SERIAL_CONFIG, CONF_SERIAL_PORT: "/dev/tty\x00x"}
    factory = get_connection_factory(config, asyncio.Queue())

    with pytest.raises(ValueError, match="null"):
        await factory()


@pytest.mark.parametrize(
    ("port", "shown"),
    [
        ("/dev/ttyUSB0", "/dev/ttyUSB0"),
        ("socket://192.0.2.10:3001", "socket://192.0.2.10:3001"),
        (
            "esphome://192.0.2.10/?port_name=han&key=SECRET&password=SECRET",
            "esphome://192.0.2.10/?port_name=han&key=REDACTED&password=REDACTED",
        ),
        ("rfc2217://user:SECRET@192.0.2.10:2217", "rfc2217://REDACTED@192.0.2.10:2217"),
        (
            " rfc2217://user:SE@CRET@192.0.2.10:2217",
            " rfc2217://REDACTED@192.0.2.10:2217",
        ),
        (
            "rfc2217://SECRET@[2001:db8::1]:2217?key=SECRET",
            "rfc2217://REDACTED@[2001:db8::1]:2217?key=REDACTED",
        ),
        # An @ after the host is not a user name
        ("socket://192.0.2.10:3001/a@b", "socket://192.0.2.10:3001/a@b"),
        ("/dev/serial/by-id/usb-a@b", "/dev/serial/by-id/usb-a@b"),
    ],
)
def test_serial_port_without_secrets(port: str, shown: str) -> None:
    """A key or password in a serial port URL is hidden, the rest is kept."""
    assert redact_serial_port(port) == shown


async def test_stop_bits_log_has_no_secrets(caplog: pytest.LogCaptureFixture) -> None:
    """The log of the changed stop bits names the port without its secrets."""
    caplog.set_level(logging.DEBUG, "custom_components.amshan.metercon")
    port = "unknown://user:SECRETPW@192.0.2.10/?key=SECRETKEY"
    config = {**SERIAL_CONFIG, CONF_SERIAL_PORT: port, CONF_SERIAL_STOPBITS: 1.5}

    with (
        patch("custom_components.amshan.metercon.os", SimpleNamespace(name="posix")),
        patch(
            "custom_components.amshan.metercon.han_serial.create_serial_message_connection"
        ),
    ):
        await get_connection_factory(config, asyncio.Queue())()

    assert "unknown://REDACTED@192.0.2.10/?key=REDACTED" in caplog.text
    assert "SECRET" not in caplog.text


def test_every_network_url_type_of_serialx_is_known() -> None:
    """The URL types counted as network connections are those serialx has.

    Fails when serialx gets a new URL type, which must be put with the network
    types or with the local ones here.
    """
    registered = {
        scheme.removesuffix("://")
        for scheme, handlers in serialx.common._REGISTERED_URI_HANDLERS.items()  # noqa: SLF001
        if handlers
    }
    # device:// is the local port of the platform, the others name one way to open it
    local = {
        "device",
        "posix",
        "extended-posix",
        "linux",
        "darwin",
        "freebsd",
        "windows",
        "pyodide",
    }
    assert registered, "serialx has no register of URL types where it was"
    assert registered - local <= NETWORK_SERIAL_URL_SCHEMES

    # esphome:// is only registered when aioesphomeapi is installed, and
    # esphome-hass:// by the usb and esphome integrations of Home Assistant
    assert NETWORK_SERIAL_URL_SCHEMES - {"esphome", "esphome-hass"} <= registered


@pytest.mark.parametrize(
    ("value", "topics"),
    [
        ("han/a", ["han/a"]),
        (" han/b , han/a ", ["han/b", "han/a"]),
        ("han/a,,han/a, ,", ["han/a"]),
        ("", []),
        (" , ", []),
    ],
    ids=["one", "with-blanks", "empty-and-repeated", "empty", "only-blanks"],
)
def test_mqtt_topics_are_split_without_blanks_empty_ones_and_repeats(
    value: str, topics: list[str]
) -> None:
    """The topics come in the order they were entered, each once."""
    assert mqtt_topics(value) == topics


@pytest.mark.parametrize("payload", [b"", b" ", b"on", b"1", b"0102"])
def test_mqtt_payload_too_short_for_a_message(payload: bytes) -> None:
    """Such as a status, or an empty payload that clears a retained topic."""
    assert get_meter_messages(_message(payload)) == []
