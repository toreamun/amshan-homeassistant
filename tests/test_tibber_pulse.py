"""Tests for reading the envelope of a Tibber Pulse."""

import json
import logging

from han.hdlc import HdlcFrame, HdlcFrameReader
from hypothesis import assume, given, strategies as st
import pytest

from custom_components.amshan.tibber_pulse import (
    PulseRecord,
    read_envelope,
    read_mqtt_payload,
)

from . import frames
from .frames import frame, han_record, p1_readout

LOGGER = "custom_components.amshan.tibber_pulse"
ENVELOPE_PREFIX = bytes.fromhex("08dcd902")


def read_alone(raw: bytes) -> HdlcFrame:
    """Read a frame on its own, to compare with what the envelope gives."""
    [read] = HdlcFrameReader(use_octet_stuffing=False).read(raw)
    return read


def frames_read(envelope: bytes) -> list[bytes]:
    """Return the frames read from an envelope, as octets."""
    messages = read_mqtt_payload(envelope)
    assert messages is not None
    return [m.as_bytes for m in messages]


def frames_alone(*raws: bytes) -> list[bytes]:
    """Return each frame read on its own, as octets."""
    return [read_alone(raw).as_bytes for raw in raws]


def telegram(n: int) -> bytes:
    """A valid P1 telegram, made unique by n."""
    lines = [f"1-0:1.8.0({n:012.3f}*kWh)", "1-0:1.7.0(01.234*kW)"]
    return p1_readout("XYZ5TEST", lines)


def test_every_frame_of_an_envelope_is_read() -> None:
    """Each record of an envelope gives its frame, in order."""
    raws = [frame(n) for n in range(5)]
    envelope = frames.pulse_envelope(*(han_record(raw) for raw in raws))

    messages = read_mqtt_payload(envelope)

    assert messages is not None
    assert [m.as_bytes for m in messages] == [read_alone(raw).as_bytes for raw in raws]
    assert all(isinstance(m, HdlcFrame) and m.is_valid for m in messages)


def test_a_record_can_hold_more_than_one_frame() -> None:
    """A record with two frames gives both."""
    envelope = frames.pulse_envelope(han_record(frame(1) + frame(2)))

    assert frames_read(envelope) == frames_alone(frame(1), frame(2))


def test_a_flag_octet_inside_a_frame_does_not_split_it() -> None:
    """A 0x7E octet inside a frame is data, not a flag."""
    # The last octet before the closing flag is 0x7E, like a flag
    raw = frames.frame_with_last_octet(0x7E)
    envelope = frames.pulse_envelope(han_record(raw), han_record(frame(1)))

    messages = read_mqtt_payload(envelope)

    assert messages is not None
    assert [m.is_valid for m in messages] == [True, True]
    assert messages[0].as_bytes == read_alone(raw).as_bytes


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="P1 is not read yet")
def test_every_p1_telegram_of_an_envelope_is_read() -> None:
    """Each P1 record gives its telegram, in order, from one zlib stream."""
    envelope = frames.p1_envelope(telegram(1), telegram(2), telegram(3))

    assert frames_read(envelope) == [telegram(1), telegram(2), telegram(3)]
    assert all(m.is_valid for m in read_mqtt_payload(envelope) or [])


def test_a_frame_with_wrong_checksum_is_returned_as_invalid() -> None:
    """A frame with a wrong checksum is returned, marked invalid."""
    envelope = frames.pulse_envelope(han_record(frames.with_bad_fcs(frame(1))))

    messages = read_mqtt_payload(envelope)

    assert messages is not None
    assert [m.is_valid for m in messages] == [False]


def test_read_envelope_gives_uptime_kind_and_data() -> None:
    """The records give the uptime, the kind and the data."""
    envelope = frames.pulse_envelope(
        han_record(frame(1), uptime_ms=291_973_460),
        frames.pulse_record(b"XYZ", b"other", uptime_ms=291_975_604),
    )

    assert read_envelope(envelope) == [
        PulseRecord(uptime_ms=291_973_460, kind="HAN", data=frame(1)),
        PulseRecord(uptime_ms=291_975_604, kind="XYZ", data=b"other"),
    ]


def test_records_of_unknown_kind_give_no_messages() -> None:
    """Records of an unknown kind are left out."""
    envelope = frames.pulse_envelope(
        frames.pulse_record(b"XYZ", frame(1)), han_record(frame(2))
    )

    assert frames_read(envelope) == frames_alone(frame(2))


def test_an_envelope_whose_han_records_hold_no_frames_gives_an_empty_list() -> None:
    """HAN records without frames give an empty list."""
    envelope = frames.pulse_envelope(han_record(b""))

    assert read_mqtt_payload(envelope) == []


@pytest.mark.parametrize("cut", [1, 5, 20])
def test_a_cut_envelope_gives_the_whole_records(cut: int) -> None:
    """An envelope cut in its last record gives the records before."""
    envelope = frames.pulse_envelope(*(han_record(frame(n)) for n in range(3)))

    assert frames_read(envelope[:-cut]) == frames_alone(frame(0), frame(1))


@pytest.mark.parametrize(
    "tail",
    [b"\x92", b"\x12\x80", b"\x12\x05ab"],
    ids=["in a key", "in a length", "in the data"],
)
def test_an_envelope_cut_after_whole_records_keeps_them(tail: bytes) -> None:
    """An envelope cut in a key, length or data keeps the whole records."""
    envelope = frames.pulse_envelope(*(han_record(frame(n)) for n in range(2))) + tail

    assert frames_read(envelope) == frames_alone(frame(0), frame(1))


def test_an_envelope_cut_in_its_only_record_has_no_records() -> None:
    """An envelope cut in its only record has no whole HAN record, and no frames."""
    envelope = frames.pulse_envelope(han_record(frame(1)))

    assert read_envelope(envelope[:-3]) is None
    assert read_mqtt_payload(envelope[:-3]) == []


BROKEN_RECORDS = {
    "cut inside": frames.protobuf_field(2, b"HAN") + b"\x1a\x05ab",
    "kind not ASCII": frames.pulse_record(b"H\xc5N", frame(9)),
    "field number 0": b"\x00\x00",
    "wire type 7": bytes([1 << 3 | 7]),
    "varint of 11 octets": b"\x08" + b"\xff" * 10 + b"\x01",
}


@pytest.mark.parametrize("broken", BROKEN_RECORDS.values(), ids=BROKEN_RECORDS.keys())
def test_a_broken_record_between_good_ones_is_skipped(broken: bytes) -> None:
    """A record that cannot be read is skipped, and the others are read."""
    envelope = frames.pulse_envelope(han_record(frame(1)), broken, han_record(frame(2)))

    assert frames_read(envelope) == frames_alone(frame(1), frame(2))


def test_a_record_field_of_wrong_wire_type_is_ignored() -> None:
    """A record field of another wire type than expected is ignored."""
    kind_as_varint = frames.protobuf_field(2, 5) + frames.protobuf_field(3, b"a")
    data_as_varint = frames.protobuf_field(2, b"HAN") + frames.protobuf_field(3, 5)
    envelope = frames.pulse_envelope(
        kind_as_varint, data_as_varint, han_record(frame(1))
    )

    assert read_envelope(envelope) == [
        PulseRecord(uptime_ms=None, kind="", data=b"a"),
        PulseRecord(uptime_ms=None, kind="HAN", data=b""),
        PulseRecord(uptime_ms=1_000, kind="HAN", data=frame(1)),
    ]
    assert frames_read(envelope) == frames_alone(frame(1))


@pytest.mark.parametrize(
    ("uptime_field", "uptime_ms"),
    [
        (frames.protobuf_field(1, 7, fixed32=True), 7),
        (frames.protobuf_field(1, 5), 5),
        (frames.protobuf_field(1, 2**64 - 1), 2**64 - 1),
    ],
    ids=["fixed32", "varint", "varint of 10 octets"],
)
def test_uptime_can_be_fixed32_or_varint(uptime_field: bytes, uptime_ms: int) -> None:
    """The uptime is read as fixed64, fixed32 or varint."""
    record = (
        uptime_field + frames.protobuf_field(2, b"HAN") + frames.protobuf_field(3, b"")
    )

    assert read_envelope(frames.pulse_envelope(record)) == [
        PulseRecord(uptime_ms=uptime_ms, kind="HAN", data=b"")
    ]


def test_field_3_as_varint_is_allowed_on_top_level() -> None:
    """Field 3 on the top level is allowed as a varint, also of 10 octets."""
    envelope = frames.pulse_envelope(han_record(frame(1)))
    ten_octets = b"\x18" + b"\xff" * 9 + b"\x01"

    assert read_envelope(envelope + ten_octets) == read_envelope(envelope)
    assert read_envelope(envelope + frames.protobuf_field(3, 7)) == read_envelope(
        envelope
    )


def test_a_bytearray_payload_is_read_like_bytes() -> None:
    """A bytearray payload gives the same as bytes."""
    envelope = frames.pulse_envelope(han_record(frame(1)))

    # A caller without type checks may give a bytearray
    assert read_envelope(bytearray(envelope)) == read_envelope(envelope)  # type: ignore[arg-type]


GOOD_ENVELOPE = frames.pulse_envelope(han_record(frame(1)))

NOT_ENVELOPES = {
    "empty": b"",
    "HDLC frame": frame(1),
    "HDLC frame without flags": frames.hdlc_frame(b"x")[1:-1],
    "DLMS without framing": frames.data_notification(b"\x00"),
    "P1 telegram": frames.p1_readout("ABC5XYZ", ["1-0:1.8.0(000001.000*kWh)"]),
    "hex string": frame(1).hex().encode(),
    "status JSON": json.dumps({"status": {"rssi": -68}}).encode(),
    "prefix only": bytes.fromhex("08dcd902"),
    "prefix and garbage": bytes.fromhex("08dcd902ff"),
    "no HAN record": frames.pulse_envelope(frames.pulse_record(b"XYZ", b"a")),
    "field 1 not 44252": frames.protobuf_field(1, 44253)
    + frames.protobuf_field(2, han_record(frame(1))),
}

# Envelopes with something not understood after a HAN record, as new firmware may send
NOT_UNDERSTOOD = {
    "unknown field on top level": GOOD_ENVELOPE + frames.protobuf_field(9, 1),
    "field 1 as bytes": GOOD_ENVELOPE + frames.protobuf_field(1, b"x"),
    "field 1 as fixed32": GOOD_ENVELOPE + frames.protobuf_field(1, 7, fixed32=True),
    "field 2 as varint": GOOD_ENVELOPE + frames.protobuf_field(2, 5),
    "field 3 as bytes": GOOD_ENVELOPE + frames.protobuf_field(3, b"x"),
    "then field number 0": GOOD_ENVELOPE + b"\x00\x00",
    "then wire type 3": GOOD_ENVELOPE + bytes([3 << 3 | 3]),
    "then wire type 4": GOOD_ENVELOPE + bytes([3 << 3 | 4]),
    "then wire type 6": GOOD_ENVELOPE + bytes([3 << 3 | 6]),
    "then wire type 7": GOOD_ENVELOPE + bytes([3 << 3 | 7]),
    "then varint of 11 octets": GOOD_ENVELOPE + b"\x18" + b"\xff" * 10 + b"\x01",
}


@pytest.mark.parametrize("payload", NOT_ENVELOPES.values(), ids=NOT_ENVELOPES.keys())
def test_other_payloads_are_not_envelopes(payload: bytes) -> None:
    """Payloads that are not an envelope are not read as one."""
    assert read_envelope(payload) is None
    # What starts like an envelope is never left to be read as another format
    expected = [] if payload.startswith(ENVELOPE_PREFIX) else None
    assert read_mqtt_payload(payload) == expected


@pytest.mark.parametrize("payload", NOT_UNDERSTOOD.values(), ids=NOT_UNDERSTOOD.keys())
def test_what_is_not_understood_is_skipped(
    payload: bytes, caplog: pytest.LogCaptureFixture
) -> None:
    """The records are read also when something else is not understood."""
    assert read_envelope(payload) == read_envelope(GOOD_ENVELOPE)
    assert frames_read(payload) == frames_alone(frame(1))
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1


def test_an_unknown_field_between_records_is_skipped() -> None:
    """An unknown top level field is skipped, and the records after it are read."""
    envelope = frames.pulse_envelope(
        han_record(frame(1)), frames.protobuf_field(9, 1), han_record(frame(2))
    )

    assert frames_read(envelope) == frames_alone(frame(1), frame(2))


def test_a_cut_alone_is_not_warned_about(caplog: pytest.LogCaptureFixture) -> None:
    """A cut is no change of format, so it leaves the warning for one."""
    envelope = frames.pulse_envelope(han_record(frame(1)))

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        assert read_mqtt_payload(envelope[:-3]) == []

    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert "cut" in caplog.text


def test_what_is_not_understood_is_warned_about_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The first envelope not understood is logged as a warning, later ones not."""
    unknown_field = GOOD_ENVELOPE + frames.protobuf_field(9, 1)
    p1_only = frames.pulse_envelope(frames.pulse_record(b"P1", b"x"))

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        read_envelope(unknown_field)
        read_envelope(p1_only)
        read_envelope(unknown_field)

    levels = [r.levelno for r in caplog.records]
    assert levels == [logging.WARNING, logging.DEBUG, logging.DEBUG]
    assert "field 9" in caplog.records[0].getMessage()
    assert "P1" in caplog.records[1].getMessage()


def test_a_cut_and_a_skipped_record_are_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A cut envelope and a skipped record are logged."""
    envelope = frames.pulse_envelope(
        han_record(frame(1)), BROKEN_RECORDS["kind not ASCII"], han_record(frame(2))
    )

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        read_envelope(envelope[:-3])

    assert "skipped" in caplog.text.lower()
    assert "cut" in caplog.text.lower()


def test_other_payloads_are_not_logged(caplog: pytest.LogCaptureFixture) -> None:
    """Payloads from other sources are not logged by the envelope reader."""
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        for payload in (frame(1), b"Debug: x", b'{"status": {}}'):
            read_envelope(payload)

    assert caplog.text == ""


def test_a_pulse_with_p1_records_is_warned_about_as_not_read_yet(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """P1 records are a known format not read yet, not a change to report."""
    p1_only = frames.pulse_envelope(frames.pulse_record(b"P1", b"x"))

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        assert read_mqtt_payload(p1_only) == []

    [warning] = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert "P1" in warning.getMessage()
    assert "not read yet" in warning.getMessage()
    assert "report" not in warning.getMessage()


PULSE_TEXTS = [
    b"Debug: Recovered duplicated data from meter.",
    b"Debug: Unknown command 'help'\r\n",
    b"Hello",
]


@pytest.mark.parametrize("payload", PULSE_TEXTS)
def test_pulse_text_gives_no_messages(
    payload: bytes, caplog: pytest.LogCaptureFixture
) -> None:
    """Text from the Pulse is not an envelope, gives no messages and is logged."""
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        assert read_envelope(payload) is None
        assert read_mqtt_payload(payload) == []

    assert payload.decode().strip() in caplog.text


@given(st.lists(st.binary(), min_size=1, max_size=4))
def test_han_records_of_any_data_are_read_back(datas: list[bytes]) -> None:
    """HAN records of any data are read back as they were built."""
    envelope = frames.pulse_envelope(*(han_record(data) for data in datas))

    assert read_envelope(envelope) == [
        PulseRecord(uptime_ms=1_000, kind="HAN", data=data) for data in datas
    ]
    assert isinstance(read_mqtt_payload(envelope), list)


@given(st.binary())
def test_any_payload_is_read_without_exception(payload: bytes) -> None:
    """No payload makes the reader raise, and what has the prefix is never None."""
    assert isinstance(read_mqtt_payload(ENVELOPE_PREFIX + payload), list)
    messages = read_mqtt_payload(payload)
    assert messages is None or isinstance(messages, list)


@given(st.binary())
def test_payloads_without_the_prefix_are_left_to_the_caller(payload: bytes) -> None:
    """A payload without the prefix gives None, unless it is text from the Pulse."""
    assume(not payload.startswith(ENVELOPE_PREFIX))
    assume(not payload.startswith((b"Debug:", b"Hello")))

    assert read_mqtt_payload(payload) is None
