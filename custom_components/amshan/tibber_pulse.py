"""Read the messages a Tibber Pulse sends on MQTT.

A Tibber Pulse reads the meter on the HAN port and publishes what it reads on MQTT.
Some minutes after it starts, it stops sending one meter frame per MQTT message.
Instead it collects the frames for about ten seconds and sends them together in one
message, here called an envelope. A Kaifa meter, for example, sends list 1 every
two seconds and list 2 every ten seconds, so an envelope usually holds four list 1
frames followed by one list 2 frame. Read as one HDLC frame, such a message gives
only its first frame, and the list 2 and list 3 data never arrives.

The envelope is a small protobuf message. The format is not documented by Tibber;
what is described here is read from captured messages (Pulse firmware 1.2.3 and
1.2.5). An envelope with one record looks like this (octets in hex). Each field
starts with a key, the field number shifted left by three bits and or-ed with the
wire type (0 varint, 1 fixed64, 2 length-delimited, 5 fixed32), so 08 is field 1 as
a varint and 12 is field 2 as length-delimited::

    08 dc d9 02              field 1, varint: 44252 (0xACDC), in every envelope
    12 <length>              field 2: one record (repeated)
       09 <8 octets>           field 1, fixed64: uptime of the Pulse in ms
       12 03 48 41 4e          field 2: the kind of data, "HAN" (or "P1")
       1a <length> <data>      field 3: the data

A ``HAN`` record holds whole HDLC frames, with flags and without octet stuffing. A
0x7E octet can therefore appear inside a frame; the length of the record, not the
flag, tells where the data ends.

Pulse models for P1 meters send ``P1`` records instead, and also field 3 (a varint,
so far always 1) on the top level. The data of the ``P1`` records of an envelope is
one zlib stream: the first record starts it, and each record is flushed, so far
always at the end of a telegram, but the stream is never ended. A record can
therefore only be decompressed after the records before it, and the telegrams are
read from the stream as from a serial port, so a telegram may also span records. A
record that starts with ``/`` is read as text that is not compressed, by the same
reader: compressed data never starts with ``/``, neither at the start of the stream
(RFC 1950 reserves the compression method it would give) nor after a flush (RFC 1951
reserves the block type it would give). Field 4 of a ``P1`` record, the length of
the telegram, is not used; a telegram is checked by its checksum, when it has one.

The same topic also carries other messages from the Pulse: status JSON every two
minutes, single HDLC frames in the first minutes after it starts, and text such as
``Debug: …`` and ``Hello``. ``read_mqtt_payload`` gives the frames and telegrams of
an envelope, an empty list for text from the Pulse, and None for anything else,
which the caller then reads as another format. A message that starts like an
envelope but cannot be read, or has neither ``HAN`` nor ``P1`` records, also gives
an empty list: read as another format, it would give its first frame only.

A message is taken as an envelope when it starts with ``08 dc d9 02``. The other formats
read by this integration start with other octets (HDLC with 0x7E, P1 with ``/`` or with
text before it, DLMS with 0xE6 or 0x0F, hex text with a digit or letter, JSON with
``{``), so they are never taken as an envelope. Since the format may change with new
firmware, the reader reads what it can: on the top level, anything but field 1 or 3 as a
varint and field 2 as length-delimited is skipped, and when the data after some records
cannot be read, or the message is cut, the whole records before are kept. A record that
cannot be read is skipped. In a record, unknown fields are ignored, and so is a field
whose value is not of the expected kind (a number for the uptime, octets for the kind
and the data).

The first envelope with something not understood is logged as a warning, so that a
change of format is noticed; later ones, of any kind, are logged at debug level for
as long as Home Assistant runs. Not understood are: on the top level, fields that are
skipped; records of other kinds besides ``HAN`` or ``P1`` records, or no such records
at all; and ``P1`` data that cannot be decompressed, decompresses to more than 64 KiB
in one record, comes after the end of the stream, comes after a record that cannot
be read or a ``P1`` record without data (either may have held part of the stream),
or gives text but no telegram in the whole envelope. The telegrams from the records
before such ``P1`` data are kept, but nothing after it, as the stream cannot be read
past an error. The warning tells all that is not understood in the envelope, and how
many meter messages are read from it. A cut envelope, a
skipped record and ``P1`` data that ends inside a telegram, after its first line,
are otherwise logged at debug level.
"""

from dataclasses import dataclass
import logging
from typing import TYPE_CHECKING
import zlib

from han.dlde import ModeDReader
from han.hdlc import HdlcFrameReader

if TYPE_CHECKING:
    from collections.abc import Iterator

    from han.dlde import DataReadout
    from han.hdlc import HdlcFrame

_LOGGER = logging.getLogger(__name__)

# The first octets of an envelope: field 1 (varint) with the value 44252
_ENVELOPE_PREFIX = b"\x08\xdc\xd9\x02"

_VARINT = 0
_FIXED64 = 1
_LENGTH_DELIMITED = 2
_FIXED32 = 5

# Field numbers of an envelope and of a record
_ENVELOPE_RECORD = 2
_RECORD_UPTIME = 1
_RECORD_KIND = 2
_RECORD_DATA = 3

# Wire type of each field allowed on the top level of an envelope
_ENVELOPE_FIELDS = {1: _VARINT, _ENVELOPE_RECORD: _LENGTH_DELIMITED, 3: _VARINT}

# The kinds of record that are read
_HAN = "HAN"
_P1 = "P1"
_READ_KINDS = {_HAN, _P1}

# Kind of a record without a kind, or that cannot be read
_NO_KIND = ""

# A P1 telegram starts with this; compressed P1 data never does
_P1_TELEGRAM_START = b"/"

# Most octets one P1 record may decompress to; the telegrams seen are below 1 kB
_MAX_P1_OCTETS = 65_536

# What the Pulse sends as text on the data topic, besides status JSON
_PULSE_TEXT_PREFIX = b"Debug:"
_PULSE_HELLO = b"Hello"

_MAX_VARINT_OCTETS = 10


class _LogOnce:
    """Log at warning level the first time, and at debug level after that."""

    def __init__(self) -> None:
        self.logged = False

    def log(self, msg: str, *args: object) -> None:
        """Log msg with args."""
        level = logging.DEBUG if self.logged else logging.WARNING
        self.logged = True
        _LOGGER.log(level, msg, *args)


_NOT_UNDERSTOOD = _LogOnce()


def _report_not_understood(size: int, not_understood: list[str], read: int) -> None:
    """Log what is not understood in an envelope of size octets, if anything."""
    if not_understood:
        _NOT_UNDERSTOOD.log(
            "Tibber Pulse envelope of %d octets not fully understood: %s. Meter "
            "messages read from it: %d. Please report this, as the format may have "
            "changed with new firmware",
            size,
            "; ".join(not_understood),
            read,
        )


class _CutError(Exception):
    """The data ends inside a field."""

    def __init__(self) -> None:
        super().__init__("the data ends inside a field")


class _MalformedError(Exception):
    """The data is not a protobuf message."""


@dataclass(frozen=True)
class PulseRecord:
    """A record of a Tibber Pulse envelope."""

    uptime_ms: int | None
    """Uptime of the Pulse when it read the data, in milliseconds, if given."""

    kind: str
    """Kind of data, such as ``HAN`` for HDLC frames, or empty if not known."""

    data: bytes
    """The data: HDLC frames for ``HAN``, part of a zlib stream for ``P1``."""


def read_envelope(payload: bytes) -> list[PulseRecord] | None:
    """Read the records of a Tibber Pulse envelope.

    Args:
        payload: an MQTT message from a Tibber Pulse, or from any other source.

    Returns:
        The records, also of unknown kinds, or None when the payload is not an
        envelope, or is one without ``HAN`` or ``P1`` records. A record that cannot
        be read is given with no kind and no data, as one without a kind is.
        What is not understood is reported by ``read_mqtt_payload``.
    """
    return _read_envelope(payload)[0]


def _read_envelope(payload: bytes) -> tuple[list[PulseRecord] | None, list[str]]:
    """Return the records as ``read_envelope`` does, and what is not understood."""
    if not payload.startswith(_ENVELOPE_PREFIX):
        return None, []

    records: list[PulseRecord] = []
    not_understood: list[str] = []
    cut = False
    try:
        for number, wire_type, value in _fields(payload):
            if _ENVELOPE_FIELDS.get(number) != wire_type:
                not_understood.append(
                    f"top level field {number} of wire type {wire_type}"
                )
                continue
            if number == _ENVELOPE_RECORD and isinstance(value, bytes):
                records.append(_read_record(value))
    except _CutError:
        cut = True
        _LOGGER.debug(
            "Tibber Pulse envelope of %d octets is cut; %d records read before the cut",
            len(payload),
            len(records),
        )
    except _MalformedError as ex:
        not_understood.append(f"{ex} after {len(records)} records")

    kinds = {record.kind for record in records}
    read_kinds = sorted(kinds & _READ_KINDS)
    other_kinds = kinds - _READ_KINDS
    if not read_kinds:
        if cut and not not_understood:
            # A cut is no change of format, so the warning is left for one
            return None, []
        names = ", ".join(sorted(kind or "no kind" for kind in other_kinds))
        not_understood.append(f"no {_HAN} or {_P1} records ({names or 'no records'})")
    elif other_kinds - {_NO_KIND}:
        # Records that cannot be read, which give no kind, are only logged
        names = ", ".join(sorted(other_kinds - {_NO_KIND}))
        not_understood.append(f"records of kind {names}")
    return (records if read_kinds else None), not_understood


def read_mqtt_payload(payload: bytes) -> list[HdlcFrame | DataReadout] | None:
    """Read the meter messages of an MQTT message from a Tibber Pulse.

    Args:
        payload: an MQTT message from a Tibber Pulse, or from any other source.

    Returns:
        In the order of the records, what ``HdlcFrameReader.read`` gives for each
        ``HAN`` record (frames with correct and incorrect checksum, and headers given
        up, see ``han.hdlc``) and what ``ModeDReader.read`` gives for the ``P1``
        records (telegrams with correct and incorrect checksum, see ``han.dlde``).
        An empty list for text from the Pulse and for a payload that starts like an
        envelope but cannot be read or has neither ``HAN`` nor ``P1`` records, or
        None for payloads from other sources. The list is also empty when the
        records hold no frames or telegrams.
    """
    records, not_understood = _read_envelope(payload)
    if records is None:
        if payload.startswith(_ENVELOPE_PREFIX):
            _report_not_understood(len(payload), not_understood, 0)
            return []
        if _is_pulse_text(payload):
            _LOGGER.debug(
                "Text from Tibber Pulse: %s", payload.decode("utf-8", "replace")
            )
            return []
        return None

    messages: list[HdlcFrame | DataReadout] = []
    p1_reader = _P1Reader()
    for record in records:
        if record.kind == _HAN:
            # Each record holds whole frames, so it is read on its own
            messages.extend(HdlcFrameReader(use_octet_stuffing=False).read(record.data))
        elif record.kind == _P1 and record.data:
            messages.extend(p1_reader.read(record.data))
        elif record.kind in {_P1, _NO_KIND}:
            # A P1 record without data, as the Pulse never sends, or a record that
            # cannot be read may have held part of the P1 stream
            p1_reader.skip()
    not_understood.extend(p1_reader.finish())
    _report_not_understood(len(payload), not_understood, len(messages))
    return messages


class _P1Reader:
    """Read the telegrams of the P1 records of one envelope, record by record."""

    def __init__(self) -> None:
        self._decompressor = zlib.decompressobj()
        self._telegram_reader = ModeDReader()
        self._telegrams = 0
        self._text_octets = 0
        self._skipped = False
        self._failure: str | None = None

    def read(self, data: bytes) -> list[DataReadout]:
        """Return the telegrams completed by the data of the next P1 record.

        When the data cannot be decompressed, what it decompresses to before the
        error is not read either.
        """
        if self._failure is not None:
            return []
        if data.startswith(_P1_TELEGRAM_START):
            text = data
        elif self._skipped:
            return self._fail(
                "P1 data after a record that cannot be read or has no data"
            )
        else:
            try:
                # One octet more than allowed tells if the record decompresses to more
                text = self._decompressor.decompress(data, _MAX_P1_OCTETS + 1)
            except zlib.error as ex:
                return self._fail(f"P1 data that cannot be decompressed ({ex})")
            if len(text) > _MAX_P1_OCTETS:
                return self._fail(
                    f"a P1 record of more than {_MAX_P1_OCTETS} octets decompressed"
                )
        telegrams = self._telegram_reader.read(text)
        self._telegrams += len(telegrams)
        self._text_octets += len(text)
        if self._decompressor.unused_data:
            self._fail("P1 data after the end of the zlib stream")
        return telegrams

    def skip(self) -> None:
        """Note a record that may have held part of the stream, but gives no data."""
        self._skipped = True

    def finish(self) -> list[str]:
        """Return what is not understood of the P1 data of the envelope, if anything."""
        if self._failure is None:
            if not self._telegram_reader.is_in_hunt_mode:
                # Data before the end of the first line of a telegram is not noticed
                _LOGGER.debug(
                    "P1 data of a Tibber Pulse envelope ends inside a telegram"
                )
            elif self._text_octets and not self._telegrams:
                self._fail(f"P1 data of {self._text_octets} octets without a telegram")
        return [] if self._failure is None else [self._failure]

    def _fail(self, what: str) -> list[DataReadout]:
        """Stop reading, as the stream cannot be read past what is not understood."""
        self._failure = f"{what} after {self._telegrams} telegrams"
        return []


def _is_pulse_text(payload: bytes) -> bool:
    """Return True for text the Pulse sends on the data topic."""
    text = payload.rstrip(b"\r\n")
    return text.startswith(_PULSE_TEXT_PREFIX) or text == _PULSE_HELLO


def _read_record(data: bytes) -> PulseRecord:
    """Read a record, or return one with no kind and no data when it cannot be."""
    uptime_ms: int | None = None
    kind = ""
    record_data = b""
    try:
        for number, _, value in _fields(data):
            if number == _RECORD_UPTIME and isinstance(value, int):
                uptime_ms = value
            elif number == _RECORD_KIND and isinstance(value, bytes):
                kind = value.decode("ascii")
            elif number == _RECORD_DATA and isinstance(value, bytes):
                record_data = value
    except (_CutError, _MalformedError, UnicodeDecodeError) as ex:
        _LOGGER.debug("Skipped a Tibber Pulse record of %d octets: %s", len(data), ex)
        return PulseRecord(uptime_ms=None, kind=_NO_KIND, data=b"")
    return PulseRecord(uptime_ms=uptime_ms, kind=kind, data=record_data)


def _fields(data: bytes) -> Iterator[tuple[int, int, int | bytes]]:
    """Read the fields of a protobuf message, as (field number, wire type, value).

    Raises:
        _CutError: when the data ends inside a field.
        _MalformedError: when the data is not a protobuf message.
    """
    position = 0
    while position < len(data):
        key, position = _read_varint(data, position)
        number, wire_type = key >> 3, key & 7
        if number == 0:
            msg = "field number 0"
            raise _MalformedError(msg)

        value: int | bytes
        if wire_type == _VARINT:
            value, position = _read_varint(data, position)
        elif wire_type in (_FIXED64, _FIXED32):
            size = 8 if wire_type == _FIXED64 else 4
            value = int.from_bytes(_take(data, position, size), "little")
            position += size
        elif wire_type == _LENGTH_DELIMITED:
            size, position = _read_varint(data, position)
            value = _take(data, position, size)
            position += size
        else:
            msg = f"unknown wire type {wire_type}"
            raise _MalformedError(msg)
        yield number, wire_type, value


def _take(data: bytes, position: int, size: int) -> bytes:
    """Return size octets from position, or raise _CutError when there are fewer."""
    if position + size > len(data):
        raise _CutError
    return bytes(data[position : position + size])


def _read_varint(data: bytes, position: int) -> tuple[int, int]:
    """Read a varint, and return it and the position after it."""
    value = 0
    for count in range(_MAX_VARINT_OCTETS):
        if position >= len(data):
            raise _CutError
        octet = data[position]
        position += 1
        value |= (octet & 0x7F) << (7 * count)
        if not octet & 0x80:
            return value, position
    msg = "varint longer than 10 octets"
    raise _MalformedError(msg)
