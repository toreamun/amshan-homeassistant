"""Tests for the descriptions of broken messages."""

import json

from freezegun.api import FrozenDateTimeFactory
from han import dlde, hdlc
import pytest

from custom_components.amshan.broken_messages import BrokenMessages
from custom_components.amshan.counting_reader import CountingReader

from . import KAIFA_LONG, read_fixture_bytes
from .frames import p1_protected_readout, p1_readout

KAIFA_LONG_FRAME = read_fixture_bytes(KAIFA_LONG)
METER_ID = b"7359992890941742"
TELEGRAM = p1_readout("KFM5KAIFA-METER", ["1-0:1.7.0(01.193*kW)"])
PROTECTED = p1_protected_readout("EGM5G35", ["1-0:1.7.0(01.193*kW)"])


def _descriptions(*chunks: bytes) -> list[dict]:
    """Return the descriptions after the chunks are read on one connection."""
    broken = BrokenMessages()
    reader = CountingReader(on_message=broken.message_received)
    for chunk in chunks:
        reader.read(chunk)
    return broken.descriptions


def _with_changed(data: bytes, *positions: int) -> bytes:
    """Return the frame with one bit changed at each position, the flag not counted."""
    changed = bytearray(data)
    for position in positions:
        changed[position + 1] ^= 0x40
    return bytes(changed)


def test_changed_bytes(freezer: FrozenDateTimeFactory) -> None:
    """The positions tell where bits were changed."""
    freezer.move_to("2026-12-16T20:00:00+00:00")

    assert _descriptions(KAIFA_LONG_FRAME, _with_changed(KAIFA_LONG_FRAME, 70, 90)) == [
        {
            "time": "2026-12-16T20:00:00+00:00",
            "type": "HDLC_DLMS",
            "problem": "wrong checksum",
            "length": len(KAIFA_LONG_FRAME) - 2,
            "differences": 2,
            "differs_at": [70, 90],
        }
    ]


def test_lost_bytes() -> None:
    """The library passes on no such message, so only the bytes tell of it."""
    broken = BrokenMessages()
    reader = CountingReader(on_message=broken.message_received)

    reader.read(
        KAIFA_LONG_FRAME
        + KAIFA_LONG_FRAME[:60]
        + KAIFA_LONG_FRAME[65:]
        + KAIFA_LONG_FRAME
    )

    assert not broken.descriptions
    assert (reader.valid, reader.invalid) == (2, 0)
    assert reader.valid_bytes == 2 * (len(KAIFA_LONG_FRAME) - 2)
    assert reader.received_bytes == 3 * len(KAIFA_LONG_FRAME) - 5


def test_broken_header() -> None:
    """The message is given up at once, so its length is not known."""
    description = _descriptions(KAIFA_LONG_FRAME, _with_changed(KAIFA_LONG_FRAME, 4))[0]

    assert description["problem"] == "broken header"
    assert description["length"] < 20
    assert "differs_at" not in description


def test_only_the_first_differences_are_listed() -> None:
    """A message that is noise all through does not fill the file."""
    noise = _with_changed(KAIFA_LONG_FRAME, *range(40, 100))

    description = _descriptions(KAIFA_LONG_FRAME, noise)[0]

    assert description["differences"] == 60
    assert description["differs_at"] == list(range(40, 60))


def test_broken_before_any_valid_message() -> None:
    """Such as with a wrong parity, when there is never a valid one."""
    description = _descriptions(_with_changed(KAIFA_LONG_FRAME, 70))[0]

    assert description["problem"] == "wrong checksum"
    assert "differs_at" not in description


def test_the_encrypted_telegram_of_the_tests_is_valid() -> None:
    """The telegram the cases change is valid and read as encrypted."""
    readout = dlde.DataReadout(PROTECTED)

    assert (readout.is_protected, readout.is_valid) == (True, True)


@pytest.mark.parametrize(
    ("telegram", "problem"),
    [
        pytest.param(
            TELEGRAM.replace(b"01.193", b"91.193"), "wrong checksum", id="value"
        ),
        pytest.param(
            TELEGRAM.replace(b"01.193", b"\xb11.193"), "not ASCII", id="not-ascii"
        ),
        pytest.param(
            TELEGRAM[: TELEGRAM.index(b"!") + 1] + b"XYZ1\r\n",
            "unreadable first or last line",
            id="end-line",
        ),
        # The encrypted content is not text, and is not what is wrong
        pytest.param(
            PROTECTED[:-6] + b"0000\r\n", "wrong checksum", id="encrypted-checksum"
        ),
        pytest.param(
            p1_protected_readout("EGM5G35", ["1-0:1.7.0(01.193*kW)"], with_crc=False),
            "no checksum",
            id="encrypted-without-checksum",
        ),
        pytest.param(
            PROTECTED[:-6] + b"XYZ1\r\n",
            "unreadable first or last line",
            id="encrypted-end-line",
        ),
    ],
)
def test_p1(telegram: bytes, problem: str) -> None:
    """A telegram is described by what is wrong with it."""
    broken = BrokenMessages()
    broken.message_received(dlde.DataReadout(telegram))

    description = broken.descriptions[0]
    assert (description["type"], description["problem"]) == ("P1", problem)
    assert description["length"] == len(telegram)


def test_the_last_five_are_kept() -> None:
    """The newest is last."""
    descriptions = _descriptions(
        KAIFA_LONG_FRAME, *(_with_changed(KAIFA_LONG_FRAME, 70 + n) for n in range(7))
    )

    assert [d["differs_at"] for d in descriptions] == [[72], [73], [74], [75], [76]]


def test_content_is_not_described() -> None:
    """The file is shared, and a message has the meter ID and the consumption."""
    frames = hdlc.HdlcFrameReader(use_octet_stuffing=False).read(
        KAIFA_LONG_FRAME.replace(METER_ID, b"7359992890941743")
    )
    valid = hdlc.HdlcFrameReader(use_octet_stuffing=False).read(KAIFA_LONG_FRAME)
    broken = BrokenMessages()
    broken.message_received(valid[0])
    broken.message_received(frames[0])

    text = json.dumps(broken.descriptions)

    assert "735999" not in text
    assert b"735999".hex() not in text
    description = broken.descriptions[0]
    assert (description["differences"], len(description["differs_at"])) == (1, 1)
