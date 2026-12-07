"""Tests for reading the envelope of a Tibber Pulse."""

import json
import logging
import zlib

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
    """Return the frames and telegrams read from an envelope, as octets."""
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
    # Not b"x": that is 78, a valid start of a zlib stream
    p1_not_compressed = frames.pulse_envelope(frames.pulse_record(b"P1", b"\xff\xff"))

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        read_mqtt_payload(unknown_field)
        read_mqtt_payload(p1_not_compressed)
        read_mqtt_payload(unknown_field)

    reports = [r for r in caplog.records if "not fully understood" in r.getMessage()]
    assert [r.levelno for r in reports] == [
        logging.WARNING,
        logging.DEBUG,
        logging.DEBUG,
    ]
    assert "field 9" in reports[0].getMessage()
    assert "P1" in reports[1].getMessage()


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


def test_han_and_p1_records_are_read_in_order() -> None:
    """HAN and P1 records in one envelope give their messages in record order."""
    first, second = frames.p1_records(telegram(1), telegram(2))
    envelope = frames.pulse_envelope(first, han_record(frame(1)), second)

    [han_frame] = frames_alone(frame(1))
    assert frames_read(envelope) == [telegram(1), han_frame, telegram(2)]


def test_a_telegram_split_over_two_records_is_read() -> None:
    """The stream is read as a whole, so a telegram may span records."""
    envelope = frames.pulse_envelope(
        *frames.p1_records(telegram(1)[:20], telegram(1)[20:] + telegram(2))
    )

    assert frames_read(envelope) == [telegram(1), telegram(2)]


def test_a_p1_record_that_is_not_compressed_is_read() -> None:
    """A record that starts like a telegram is read as one, without zlib."""
    envelope = frames.pulse_envelope(frames.pulse_record(b"P1", telegram(1)))

    assert frames_read(envelope) == [telegram(1)]


def test_a_p1_telegram_with_wrong_checksum_is_returned_as_invalid() -> None:
    """A telegram whose CRC does not match is returned, but as invalid."""
    bad = telegram(1)[:-6] + b"0000\r\n"

    envelope = frames.p1_envelope(bad)

    assert frames_read(envelope) == [bad]
    messages = read_mqtt_payload(envelope)
    assert messages is not None
    assert not any(m.is_valid for m in messages)


def not_understood_warning(caplog: pytest.LogCaptureFixture) -> str:
    """Return the one warning logged, which must ask for a report."""
    [warning] = [r for r in caplog.records if r.levelno == logging.WARNING]
    message = warning.getMessage()
    assert "report" in message
    return message


def test_p1_data_that_cannot_be_decompressed_keeps_the_telegrams_before(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The stream cannot be read past an error, so only telegrams before are kept."""
    first, _, third = frames.p1_records(telegram(1), telegram(2), telegram(3))
    broken = frames.pulse_record(b"P1", b"\xff\xff")
    envelope = frames.pulse_envelope(first, broken, third)

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        assert frames_read(envelope) == [telegram(1)]

    message = not_understood_warning(caplog)
    assert "cannot be decompressed" in message
    assert "after 1 telegrams" in message


def test_p1_records_without_the_first_are_warned_about(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A record after the first cannot start the stream."""
    _, second = frames.p1_records(telegram(1), telegram(2))

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        assert frames_read(frames.pulse_envelope(second)) == []

    assert "cannot be decompressed" in not_understood_warning(caplog)


@pytest.mark.parametrize(
    ("size", "read"), [(65_536, [telegram(1)]), (65_537, [])], ids=["at", "over"]
)
def test_a_p1_record_may_decompress_to_at_most_64_kib(
    caplog: pytest.LogCaptureFixture, size: int, read: list[bytes]
) -> None:
    """A record that decompresses to more than 64 KiB is not read."""
    data = b"\n" * (size - len(telegram(1))) + telegram(1)
    envelope = frames.p1_envelope(data)

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        assert frames_read(envelope) == read

    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    if read:
        assert not warnings
    else:
        assert "more than 65536 octets" in not_understood_warning(caplog)


def test_p1_data_ending_inside_the_zlib_header_gives_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A record that is only the start of a stream gives no telegram and no warning."""
    envelope = frames.pulse_envelope(frames.pulse_record(b"P1", b"x"))

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        assert frames_read(envelope) == []

    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.parametrize(
    "records",
    [
        [zlib.compress(telegram(1)), zlib.compress(telegram(2))],
        [zlib.compress(telegram(1)) + b"more"],
    ],
    ids=["stream per record", "data after the stream"],
)
def test_p1_data_after_the_end_of_the_zlib_stream_is_warned_about(
    caplog: pytest.LogCaptureFixture, records: list[bytes]
) -> None:
    """Data after the end of the stream is not read, as the format is not known."""
    envelope = frames.pulse_envelope(
        *(frames.pulse_record(b"P1", data) for data in records)
    )

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        assert frames_read(envelope) == [telegram(1)]

    message = not_understood_warning(caplog)
    assert "after the end of the zlib stream after 1 telegrams" in message


def test_p1_data_after_a_record_that_cannot_be_read_is_warned_about(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A record that cannot be read may have been part of the stream."""
    first, _, third = frames.p1_records(telegram(1), telegram(2), telegram(3))
    envelope = frames.pulse_envelope(first, BROKEN_RECORDS["kind not ASCII"], third)

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        assert frames_read(envelope) == [telegram(1)]

    assert "after a record that cannot be read" in not_understood_warning(caplog)


@pytest.mark.parametrize(
    "text", [b'{"power": 1234}', telegram(1)[:5]], ids=["not a telegram", "cut"]
)
def test_p1_data_without_a_telegram_is_warned_about(
    caplog: pytest.LogCaptureFixture, text: bytes
) -> None:
    """P1 data that gives text but no telegram in the envelope is not understood."""
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        assert frames_read(frames.p1_envelope(text)) == []

    message = not_understood_warning(caplog)
    assert f"P1 data of {len(text)} octets without a telegram" in message


def test_han_records_after_p1_data_that_cannot_be_read_are_read(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Only the P1 stream stops at an error."""
    first, _, third = frames.p1_records(telegram(1), telegram(2), telegram(3))
    broken = frames.pulse_record(b"P1", b"\xff\xff")
    envelope = frames.pulse_envelope(first, broken, han_record(frame(1)), third)

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        assert frames_read(envelope) == [telegram(1), *frames_alone(frame(1))]

    assert "after 1 telegrams" in not_understood_warning(caplog)


@pytest.mark.parametrize(
    "without_data",
    [
        frames.pulse_record(b"P1", b""),
        frames.protobuf_field(2, b"P1") + frames.protobuf_field(3, 5),
    ],
    ids=["empty", "data as varint"],
)
def test_p1_data_after_a_p1_record_without_data_is_warned_about(
    caplog: pytest.LogCaptureFixture, without_data: bytes
) -> None:
    """The Pulse never sends a P1 record without data, so part of it may be lost."""
    first, _, third = frames.p1_records(telegram(1), telegram(2), telegram(3))
    envelope = frames.pulse_envelope(first, without_data, third)

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        assert frames_read(envelope) == [telegram(1)]

    message = not_understood_warning(caplog)
    assert "after a record that cannot be read or has no data" in message


def test_all_not_understood_in_an_envelope_is_told_in_one_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The one warning of a run tells all that is not understood in the envelope."""
    first, _, third = frames.p1_records(telegram(1), telegram(2), telegram(3))
    broken = frames.pulse_record(b"P1", b"\xff\xff")
    envelope = frames.pulse_envelope(first, broken, third) + frames.protobuf_field(9, 1)

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        assert frames_read(envelope) == [telegram(1)]

    message = not_understood_warning(caplog)
    assert "top level field 9 of wire type 0; P1 data that cannot be" in message
    assert "after 1 telegrams. Meter messages read from it: 1." in message
    assert len([r for r in caplog.records if "understood" in r.getMessage()]) == 1


@pytest.mark.parametrize(
    "cut",
    [3, len(b"/XYZ5TEST\r"), -4],
    ids=["in the first line", "between CR and LF", "in the CRC"],
)
def test_a_telegram_split_anywhere_over_two_records_is_read(cut: int) -> None:
    """The reader keeps its state between records, wherever the telegram is split."""
    envelope = frames.p1_envelope(telegram(1)[:cut], telegram(1)[cut:])

    messages = read_mqtt_payload(envelope)

    assert messages is not None
    assert [m.as_bytes for m in messages] == [telegram(1)]
    assert messages[0].is_valid


def test_a_p1_record_not_compressed_is_not_limited(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The limit is for what data decompresses to; data not compressed is in hand."""
    data = telegram(1) + b"\n" * 70_000
    envelope = frames.pulse_envelope(frames.pulse_record(b"P1", data))

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        assert frames_read(envelope) == [telegram(1)]

    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_a_p1_record_not_compressed_between_compressed_ones_is_read() -> None:
    """A record that is not compressed leaves the stream as it is."""
    first, third = frames.p1_compressed(telegram(1), telegram(3))
    envelope = frames.pulse_envelope(
        frames.pulse_record(b"P1", first),
        frames.pulse_record(b"P1", telegram(2)),
        frames.pulse_record(b"P1", third),
    )

    assert frames_read(envelope) == [telegram(1), telegram(2), telegram(3)]


def test_field_4_of_a_p1_record_is_not_used(caplog: pytest.LogCaptureFixture) -> None:
    """A wrong length in field 4 does not keep the telegram from being read."""
    [compressed] = frames.p1_compressed(telegram(1))
    record = frames.pulse_record(b"P1", compressed) + frames.protobuf_field(4, 1)

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        assert frames_read(frames.pulse_envelope(record)) == [telegram(1)]

    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_records_of_other_kinds_besides_han_are_warned_about(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A new kind of record besides the known ones may be a change of format."""
    envelope = frames.pulse_envelope(
        han_record(frame(1)), frames.pulse_record(b"XYZ", b"a")
    )

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        assert frames_read(envelope) == frames_alone(frame(1))

    message = not_understood_warning(caplog)
    assert "records of kind XYZ. Meter messages read from it: 1." in message


def test_p1_data_ending_inside_a_telegram_is_logged_at_debug_level(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The next envelope starts a new stream, so the rest of a telegram is lost."""
    envelope = frames.p1_envelope(telegram(1)[:20])

    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        assert frames_read(envelope) == []

    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert "ends inside a telegram" in caplog.text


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


@given(st.lists(st.integers(min_value=0, max_value=10**9), min_size=1, max_size=5))
def test_p1_telegrams_are_read_back(numbers: list[int]) -> None:
    """P1 telegrams compressed as by a Tibber Pulse are read back as they were."""
    telegrams = [telegram(n) for n in numbers]

    assert frames_read(frames.p1_envelope(*telegrams)) == telegrams


@given(st.lists(st.binary(), min_size=1, max_size=4))
def test_p1_records_of_any_data_are_read_without_exception(datas: list[bytes]) -> None:
    """P1 records of any data give a list, whatever the zlib stream holds."""
    envelope = frames.pulse_envelope(*(frames.pulse_record(b"P1", d) for d in datas))

    assert isinstance(read_mqtt_payload(envelope), list)


@given(st.integers(min_value=0, max_value=2), st.data())
def test_p1_telegrams_before_a_changed_record_are_read(
    changed: int, data: st.DataObject
) -> None:
    """The telegrams of the records before a changed or cut record are read."""
    telegrams = [telegram(1), telegram(2), telegram(3)]
    compressed = frames.p1_compressed(*telegrams)
    octets = bytearray(compressed[changed])
    position = data.draw(st.integers(min_value=0, max_value=len(octets) - 1))
    if data.draw(st.booleans()):
        octets[position] ^= data.draw(st.integers(min_value=1, max_value=255))
    else:
        del octets[position:]
    compressed[changed] = bytes(octets)
    envelope = frames.pulse_envelope(
        *(frames.pulse_record(b"P1", c) for c in compressed)
    )

    assert frames_read(envelope)[:changed] == telegrams[:changed]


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
