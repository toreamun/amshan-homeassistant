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
    12 <length>              field 2: one record (repeated, one per frame)
       09 <8 octets>           field 1, fixed64: uptime of the Pulse in ms
       12 03 48 41 4e          field 2: the kind of data, "HAN"
       1a <length> <data>      field 3: the data

A ``HAN`` record holds whole HDLC frames, with flags and without octet stuffing. A
0x7E octet can therefore appear inside a frame; the length of the record, not the
flag, tells where the data ends. Pulse models for P1 meters send ``P1`` records with
a compressed telegram and also field 3 (a varint) on the top level; ``P1`` records
are not read yet.

The same topic also carries other messages from the Pulse: status JSON every two
minutes, single HDLC frames in the first minutes after it starts, and text such as
``Debug: …`` and ``Hello``. ``read_mqtt_payload`` gives the frames of an envelope,
an empty list for text from the Pulse, and None for anything else, which the caller
then reads as another format. A message that starts like an envelope but cannot be
read, or has no ``HAN`` records, also gives an empty list: read as another format,
it would give its first frame only.

A message is taken as an envelope when it starts with ``08 dc d9 02``. The other
formats read by this integration start with other octets (HDLC with 0x7E, P1 with
``/``, DLMS with 0xE6 or 0x0F, hex text with a digit or letter, JSON with ``{``), so
they are never taken as an envelope. Since the format may change with new firmware,
the reader reads what it can: on the top level, anything but field 1 or 3 as a
varint and field 2 as length-delimited is skipped, and when the data after some
records cannot be read, or the message is cut, the whole records before are kept.
A record that cannot be read is skipped. In a record, unknown fields are ignored,
and so is a field whose value is not of the expected kind (a number for the uptime,
octets for the kind and the data).

The first envelope with something not understood on the top level, or without
``HAN`` records, is logged as a warning, so that a change of format is noticed;
later ones, of any kind, are logged at debug level for as long as Home Assistant
runs. A cut envelope and a skipped record are otherwise logged at debug level.
"""

from dataclasses import dataclass
import logging
from typing import TYPE_CHECKING

from han.hdlc import HdlcFrameReader

if TYPE_CHECKING:
    from collections.abc import Iterator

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

# The only kind of record read for now, and one known but not read yet
_HAN = "HAN"
_P1 = "P1"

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
    """Kind of data, such as ``HAN`` for HDLC frames."""

    data: bytes
    """The data, as read from the meter for ``HAN``."""


def read_envelope(payload: bytes) -> list[PulseRecord] | None:
    """Read the records of a Tibber Pulse envelope.

    Args:
        payload: an MQTT message from a Tibber Pulse, or from any other source.

    Returns:
        The records, also of unknown kinds, or None when the payload is not an
        envelope, or is one without ``HAN`` records.
    """
    if not payload.startswith(_ENVELOPE_PREFIX):
        return None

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
                record = _read_record(value)
                if record is not None:
                    records.append(record)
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
    if _HAN not in kinds:
        if kinds == {_P1} and not not_understood:
            _NOT_UNDERSTOOD.log("Tibber Pulse sends P1 data, which is not read yet")
            return None
        if cut and not not_understood:
            # A cut is no change of format, so the warning is left for one
            return None
        not_understood.append(
            f"no {_HAN} records ({', '.join(sorted(kinds)) or 'no records'})"
        )
    if not_understood:
        _NOT_UNDERSTOOD.log(
            "Tibber Pulse envelope of %d octets not fully understood: %s. %s Please "
            "report this, as the format may have changed with new firmware",
            len(payload),
            "; ".join(not_understood),
            "Its HAN records are read." if _HAN in kinds else "No frames are read.",
        )
    return records if _HAN in kinds else None


def read_mqtt_payload(payload: bytes) -> list[HdlcFrame] | None:
    """Read the meter messages of an MQTT message from a Tibber Pulse.

    Args:
        payload: an MQTT message from a Tibber Pulse, or from any other source.

    Returns:
        What ``HdlcFrameReader.read`` gives for each ``HAN`` record (frames with
        correct and incorrect checksum, and headers given up, see ``han.hdlc``), an
        empty list for text from the Pulse and for a payload that starts like an
        envelope but cannot be read or has no ``HAN`` records, or None for payloads
        from other sources. The list is also empty when
        the ``HAN`` records hold no frames.
    """
    records = read_envelope(payload)
    if records is None:
        if payload.startswith(_ENVELOPE_PREFIX):
            # Why it cannot be read is logged by read_envelope
            return []
        if _is_pulse_text(payload):
            _LOGGER.debug(
                "Text from Tibber Pulse: %s", payload.decode("utf-8", "replace")
            )
            return []
        return None

    messages: list[HdlcFrame] = []
    for record in records:
        if record.kind == _HAN:
            # Each record holds whole frames, so it is read on its own
            messages.extend(HdlcFrameReader(use_octet_stuffing=False).read(record.data))
    return messages


def _is_pulse_text(payload: bytes) -> bool:
    """Return True for text the Pulse sends on the data topic."""
    text = payload.rstrip(b"\r\n")
    return text.startswith(_PULSE_TEXT_PREFIX) or text == _PULSE_HELLO


def _read_record(data: bytes) -> PulseRecord | None:
    """Read a record, or return None when it cannot be read."""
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
        return None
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
