"""Tests for finding the baud rate and parity of a serial port."""

import asyncio
from collections.abc import Callable, Iterator
from unittest.mock import patch

from han.common import MeterMessageBase
import pytest

from custom_components.amshan import serial_settings
from custom_components.amshan.counting_reader import CountingReader
from custom_components.amshan.serial_settings import (
    Found,
    LineSettings,
    async_find_settings,
    settings_to_try,
)

from . import read_fixture_bytes
from .frames import NOISE, p1_readout, with_bad_fcs

FRAME = read_fixture_bytes("issue055_kaifa_hdlc_3.hex")
BROKEN = with_bad_fcs(FRAME)
P1 = p1_readout("KFM5KAIFA-METER", ["1-0:1.7.0(01.193*kW)"])

EVEN = LineSettings(2400, "E")
NONE = LineSettings(2400, "N")
ODD = LineSettings(2400, "O")
FAST = LineSettings(115200, "N")


@pytest.fixture(autouse=True)
def _short_times() -> Iterator[None]:
    """Make a second of the meter 10 ms."""
    with patch.multiple(
        serial_settings,
        QUIET_TIME=0.005,
        MAX_FIRST_DATA_TIME=0.15,
        MAX_TRY_TIME=0.25,
        MAX_FIND_TIME=0.9,
        SETTLE_TIME=0.002,
    ):
        yield


class FakePort:
    """A port that gives what each of the settings makes of the data."""

    def __init__(
        self,
        sends: dict[LineSettings, list[bytes]],
        settings: LineSettings = EVEN,
        interval: float = 0.02,
    ) -> None:
        """Initialize the port, open with the settings."""
        self.sends = sends
        self.settings = settings
        self.changes: list[LineSettings] = []
        self.interval = interval
        self.reader = CountingReader()
        self.queue: asyncio.Queue[MeterMessageBase] = asyncio.Queue()
        self.closing = False

    def is_closing(self) -> bool:
        """Return whether the port is closed or lost."""
        return self.closing

    async def reconfigure_port(self, *, baudrate: int, parity: str) -> None:
        """Change the settings."""
        self.settings = LineSettings(baudrate, parity)
        self.changes.append(self.settings)

    async def async_send(self) -> None:
        """Send until cancelled."""
        number = 0
        while True:
            await asyncio.sleep(self.interval)
            if data := self.sends.get(self.settings):
                for message in self.reader.read(data[number % len(data)]):
                    self.queue.put_nowait(message)
            number += 1


async def _async_find(
    port: FakePort,
    candidates: list[LineSettings] | None = None,
    on_try: Callable[[LineSettings, int], None] = lambda *_: None,
) -> Found:
    sending = asyncio.create_task(port.async_send())
    try:
        return await async_find_settings(
            port,
            port.reader,
            port.queue,
            candidates or settings_to_try(None, None),
            on_try,
        )
    finally:
        sending.cancel()


def test_settings_to_try() -> None:
    """Even at 2400 is first, and a setting the user has chosen is kept."""
    both = settings_to_try(None, None)
    assert both[:4] == [EVEN, NONE, ODD, FAST]
    assert len(both) == len(set(both)) == 6

    assert settings_to_try(4800, None) == [
        LineSettings(4800, "E"),
        LineSettings(4800, "N"),
        LineSettings(4800, "O"),
    ]
    assert [s.baudrate for s in settings_to_try(None, "O")] == [2400, 115200, 9600]
    assert settings_to_try(2400, "N") == [NONE]


async def test_first_settings_that_work_are_used_without_a_change() -> None:
    """Most meters are read at once, and what was read is kept."""
    port = FakePort({EVEN: [FRAME], NONE: [FRAME]})

    assert await _async_find(port) == Found(EVEN, got_data=True)

    assert port.changes == []
    assert port.queue.qsize() >= 2


@pytest.mark.parametrize("noise", [NOISE, BROKEN], ids=["noise", "checksum"])
@pytest.mark.parametrize("working", settings_to_try(None, None)[1:], ids=str)
async def test_goes_on_past_settings_that_do_not_work(
    working: LineSettings, noise: bytes
) -> None:
    """Each of the settings before the working one is tried and left."""
    candidates = settings_to_try(None, None)
    port = FakePort({s: [noise] for s in candidates} | {working: [FRAME]})
    tried: list[tuple[LineSettings, int]] = []

    found = await _async_find(port, on_try=lambda *told: tried.append(told))

    assert found == Found(working, got_data=True)
    until = candidates[: candidates.index(working) + 1]
    assert tried == [(s, number) for number, s in enumerate(until, start=1)]
    assert port.settings == working
    # Only what was read with the settings that work
    assert port.queue.qsize() >= 2
    while not port.queue.empty():
        assert port.queue.get_nowait().is_valid


async def test_settings_that_do_not_work_at_the_front() -> None:
    """Any settings can be tried first, also those no meter has."""
    dummies = [LineSettings(300, "E"), LineSettings(9600, "E")]
    port = FakePort({s: [NOISE] for s in dummies} | {EVEN: [FRAME]}, dummies[0])

    assert await _async_find(port, [*dummies, EVEN]) == Found(EVEN, got_data=True)


async def test_settings_that_give_nothing_are_passed_after_data_has_come() -> None:
    """A wrong baud rate may also give no data at all."""
    port = FakePort({EVEN: [NOISE], ODD: [FRAME]})

    assert await _async_find(port) == Found(ODD, got_data=True)


async def test_no_data_ends_the_search_at_once() -> None:
    """Without any data, the settings are not what is wrong."""
    port = FakePort({})

    assert await _async_find(port) == Found(None, got_data=False)

    assert port.changes == []


async def test_a_stray_byte_does_not_reject_settings() -> None:
    """Opening the port can give a byte before the first message."""
    port = FakePort({EVEN: [b"\x00", FRAME, FRAME]})

    assert await _async_find(port) == Found(EVEN, got_data=True)


async def test_a_message_that_had_begun_does_not_reject_settings() -> None:
    """The port can be opened in the middle of a message."""
    port = FakePort({EVEN: [FRAME]})
    asyncio.get_running_loop().call_soon(port.reader.read, FRAME[10:])

    assert await _async_find(port) == Found(EVEN, got_data=True)


async def test_nothing_works() -> None:
    """Data came with all the settings, twice, and could be read with none."""
    candidates = settings_to_try(None, None)
    port = FakePort({s: [NOISE] for s in candidates})

    assert await _async_find(port) == Found(None, got_data=True)

    assert port.changes == [*candidates[1:], *candidates]


async def test_noise_without_a_pause_is_left() -> None:
    """A wrong baud rate can give bytes all the time."""
    port = FakePort({EVEN: [NOISE * 5], NONE: [FRAME]}, interval=0.001)

    assert await _async_find(port) == Found(NONE, got_data=True)


async def test_the_best_is_used_when_all_have_errors() -> None:
    """Settings that read some messages are better than none."""
    port = FakePort(
        {
            EVEN: [FRAME, BROKEN, BROKEN],
            NONE: [FRAME, BROKEN],
            ODD: [BROKEN],
        }
    )

    assert await _async_find(port, [EVEN, NONE, ODD]) == Found(NONE, got_data=True)

    assert port.settings == NONE


async def test_settings_without_errors_are_better_than_some_with() -> None:
    """Settings with errors do not end the search."""
    port = FakePort({EVEN: [FRAME, BROKEN], NONE: [FRAME]})

    assert await _async_find(port) == Found(NONE, got_data=True)


async def test_p1_is_found() -> None:
    """P1 is sent at 115200 without parity."""
    port = FakePort({s: [NOISE] for s in (EVEN, NONE, ODD)} | {FAST: [P1]})

    assert await _async_find(port) == Found(FAST, got_data=True)


async def test_search_ends_in_time() -> None:
    """No more settings are tried when the time is out."""
    port = FakePort({s: [NOISE] for s in settings_to_try(None, None)})
    with patch.object(serial_settings, "MAX_FIND_TIME", 0.001):
        assert await _async_find(port) == Found(None, got_data=True)

    assert port.changes == []


async def test_a_change_that_gets_no_answer_is_an_error() -> None:
    """A server of RFC 2217 may not answer."""
    port = FakePort({EVEN: [NOISE]})

    async def never(**_: object) -> None:
        await asyncio.Event().wait()

    port.reconfigure_port = never
    with (
        patch.object(serial_settings, "MAX_CHANGE_TIME", 0.01),
        pytest.raises(TimeoutError),
    ):
        await _async_find(port)


async def test_the_rest_of_a_message_after_a_change_does_not_reject_settings() -> None:
    """A change can come in the middle of a message, as when the server is slow."""
    port = FakePort({EVEN: [NOISE], NONE: [FRAME]})
    change = port.reconfigure_port

    async def change_in_a_message(*, baudrate: int, parity: str) -> None:
        await change(baudrate=baudrate, parity=parity)
        asyncio.get_running_loop().call_later(0.004, port.reader.read, FRAME[10:])

    port.reconfigure_port = change_in_a_message

    assert await _async_find(port) == Found(NONE, got_data=True)


async def test_long_p1_telegram_is_not_noise() -> None:
    """The library reads telegrams of up to 16 KB."""
    lines = [f"1-0:1.7.0(0{i % 10}.193*kW)" for i in range(120)]
    telegram = p1_readout("KFM5KAIFA-METER", lines)
    assert len(telegram) > 2400
    port = FakePort({EVEN: [NOISE]})
    sent = 0

    async def send() -> None:
        nonlocal sent
        while True:
            data = NOISE
            if port.settings == FAST:
                data = telegram[sent : sent + 64]
                sent = (sent + 64) % (len(telegram) // 64 * 64 + 64)
            port.reader.read(data)
            # A pause after each telegram, and after each piece of noise
            await asyncio.sleep(0.1 if port.settings != FAST or not sent else 0)

    port.async_send = send

    # Longer times, as a slow test run is not to look like a pause in the telegram
    with patch.multiple(serial_settings, QUIET_TIME=0.05, MAX_TRY_TIME=1):
        assert await _async_find(port, [EVEN, FAST]) == Found(FAST, got_data=True)


async def test_one_message_is_not_enough() -> None:
    """Other settings are tried when only one message came in the time."""
    port = FakePort({EVEN: [FRAME, *[b""] * 50], NONE: [FRAME]})

    assert await _async_find(port) == Found(NONE, got_data=True)


async def test_one_message_is_used_when_nothing_is_better() -> None:
    """The messages are kept, and the port is not changed to what it has."""
    port = FakePort({EVEN: [FRAME, *[b""] * 50]})

    assert await _async_find(port, [EVEN]) == Found(EVEN, got_data=True)

    assert port.changes == []
    assert port.queue.qsize() == 1


async def test_many_errors_are_not_good_enough_at_once() -> None:
    """Two messages in a row after several errors are not settings without errors."""
    port = FakePort({EVEN: [FRAME, BROKEN, BROKEN, FRAME, FRAME], NONE: [FRAME]})

    assert await _async_find(port) == Found(NONE, got_data=True)


async def test_data_of_the_settings_before_is_left_out() -> None:
    """Data on its way when the settings are changed is not read with the new."""
    port = FakePort({EVEN: [NOISE], ODD: [FRAME]})
    change = port.reconfigure_port

    def late() -> None:
        for message in port.reader.read(FRAME + FRAME):
            port.queue.put_nowait(message)

    async def change_with_data_on_its_way(*, baudrate: int, parity: str) -> None:
        await change(baudrate=baudrate, parity=parity)
        if port.settings == NONE:
            asyncio.get_running_loop().call_soon(late)

    port.reconfigure_port = change_with_data_on_its_way
    with patch.object(serial_settings, "MAX_FIRST_DATA_TIME", 0.03):
        assert await _async_find(port) == Found(ODD, got_data=True)

    assert port.queue.qsize() == 2


async def test_lost_connection_ends_the_search() -> None:
    """The port is not changed after it is lost, as it may be used by another."""
    port = FakePort({EVEN: [NOISE]})

    def lose() -> None:
        port.closing = True

    asyncio.get_running_loop().call_later(0.01, lose)

    with pytest.raises(ConnectionError):
        await _async_find(port)

    assert port.changes == []


async def test_search_can_be_cancelled() -> None:
    """A closed dialog ends the search."""
    port = FakePort({s: [NOISE] for s in settings_to_try(None, None)})
    finding = asyncio.create_task(_async_find(port))
    await asyncio.sleep(0.03)

    finding.cancel()
    await asyncio.wait([finding])

    assert finding.cancelled()


async def test_settings_are_tried_again_after_a_broken_first_message() -> None:
    """One broken message does not rule out the right settings."""
    port = FakePort({s: [NOISE] for s in settings_to_try(None, None)})
    port.sends[EVEN] = [BROKEN]
    change = port.reconfigure_port

    async def mend(*, baudrate: int, parity: str) -> None:
        await change(baudrate=baudrate, parity=parity)
        port.sends[EVEN] = [FRAME]

    port.reconfigure_port = mend

    assert await _async_find(port) == Found(EVEN, got_data=True)
    assert len(port.changes) == 6


async def test_refused_settings_are_skipped() -> None:
    """An adapter or server can lack one of them."""
    port = FakePort({EVEN: [NOISE], ODD: [FRAME]})
    change = port.reconfigure_port

    async def refuse_none(*, baudrate: int, parity: str) -> None:
        if parity == "N":
            msg = "Not supported"
            raise OSError(msg)
        await change(baudrate=baudrate, parity=parity)

    port.reconfigure_port = refuse_none

    assert await _async_find(port) == Found(ODD, got_data=True)


async def test_port_is_set_back_after_settings_that_are_refused() -> None:
    """What a refused change did to the port is not known."""
    port = FakePort({EVEN: [FRAME, *[b""] * 50]})
    change = port.reconfigure_port

    async def refuse_none(*, baudrate: int, parity: str) -> None:
        if parity == "N":
            msg = "Not supported"
            raise OSError(msg)
        await change(baudrate=baudrate, parity=parity)

    port.reconfigure_port = refuse_none

    assert await _async_find(port, [EVEN, NONE]) == Found(EVEN, got_data=True)
    assert port.changes == [EVEN]


async def test_a_few_bytes_at_a_time_are_rejected_soon() -> None:
    """A message at 115200 is only a byte or two at 2400."""
    port = FakePort({s: [b"\x00"] for s in (EVEN, NONE, ODD)})
    port.sends[FAST] = [FRAME]
    start = asyncio.get_running_loop().time()

    assert await _async_find(port) == Found(FAST, got_data=True)

    # Less than the time to try one of them
    assert asyncio.get_running_loop().time() - start < 0.25
