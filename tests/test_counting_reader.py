"""Tests for the reader that counts what comes from the meter."""

import pytest

from custom_components.amshan.counting_reader import CountingReader

from . import read_fixture_bytes
from .frames import p1_readout

KAIFA_LONG = "issue055_kaifa_hdlc_15.hex"


def _with_wrong_checksum(frame: bytes) -> bytes:
    return frame[:-3] + bytes([frame[-3] ^ 0xFF]) + frame[-2:]


def test_valid_messages_are_returned_and_counted() -> None:
    """Data in pieces gives the messages, and each is counted once."""
    data = read_fixture_bytes(KAIFA_LONG)
    reader = CountingReader()

    messages = [m for byte in data + data for m in reader.read(bytes([byte]))]

    assert [m.is_valid for m in messages] == [True, True]
    assert (reader.valid, reader.invalid) == (2, 0)
    assert reader.received_bytes == 2 * len(data)
    assert not reader.is_unreadable


def test_p1_is_read() -> None:
    """The reader finds the protocol itself, as the library does."""
    reader = CountingReader()

    messages = reader.read(p1_readout("KFM5KAIFA-METER", ["1-0:1.7.0(01.193*kW)"]))

    assert [m.is_valid for m in messages] == [True]
    assert reader.valid == 1


def test_noise_is_unreadable() -> None:
    """Many bytes without a message are what a wrong parity or baud rate gives."""
    reader = CountingReader()

    assert reader.read(bytes.fromhex("7e032d17") * 20) == []

    assert reader.valid == 0
    assert reader.is_unreadable


@pytest.mark.parametrize("data", [b"", b"\x00", b"\xff" * 4])
def test_nothing_or_a_few_bytes_are_not_unreadable(data: bytes) -> None:
    """Opening a port can give a stray byte, which tells nothing of the settings."""
    reader = CountingReader()

    reader.read(data)

    assert not reader.is_unreadable


def test_wrong_checksum_is_counted_also_before_a_valid_message() -> None:
    """The library leaves out an invalid message before the first valid one."""
    frame = read_fixture_bytes(KAIFA_LONG)
    reader = CountingReader()

    assert reader.read(_with_wrong_checksum(frame)) == []
    assert (reader.valid, reader.invalid) == (0, 1)
    assert reader.is_unreadable

    assert [m.is_valid for m in reader.read(frame)] == [True]
    assert (reader.valid, reader.invalid) == (1, 1)
    assert not reader.is_unreadable


def test_restart_forgets_the_count_and_half_a_message() -> None:
    """What came with other settings is not taken with what comes after."""
    frame = read_fixture_bytes(KAIFA_LONG)
    reader = CountingReader()
    reader.read(frame + frame[:40])

    reader.restart()

    assert (reader.received_bytes, reader.valid, reader.invalid) == (0, 0, 0)
    assert reader.read(frame[40:]) == []
    assert [m.is_valid for m in reader.read(frame)] == [True]
