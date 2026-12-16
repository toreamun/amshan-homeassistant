"""Tests for messages with a wrong checksum, which the library passes on."""

import asyncio
from unittest.mock import patch

from freezegun.api import FrozenDateTimeFactory
from han import common as han_type, dlde, hdlc
import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.amshan.config_flow import ConfigFlowValidation, MeterInfo
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant

from . import async_receive, read_fixture_bytes, read_hdlc_fixture
from .frames import p1_readout

KAIFA_LONG = "issue055_kaifa_hdlc_15.hex"
KAIFA_SHORT = "issue055_kaifa_hdlc_3.hex"
POWER = "sensor.kaifa_active_power_import"
WARNING = "messages in a row from the meter were broken"
METER_ID = b"7359992890941742"

# 5419 W, and what one wrong bit makes of it
POWER_VALUE = b"\x06\x00\x00\x15\x2b"
WRONG_POWER_VALUE = b"\x06\x40\x00\x15\x2b"

P1_LINES = ["0-0:96.1.1(4B464D)", "1-0:1.7.0(01.193*kW)", "1-0:32.7.0(230.1*V)"]


def _broken_frame(old: bytes, new: bytes) -> hdlc.HdlcFrame:
    """Return the long list with a value changed on the way, and not its checksum."""
    data = read_fixture_bytes(KAIFA_LONG)
    assert data.count(old) == 1
    frames = hdlc.HdlcFrameReader(use_octet_stuffing=False).read(data.replace(old, new))
    assert len(frames) == 1
    assert not frames[0].is_valid
    return frames[0]


def _broken_telegram() -> dlde.DataReadout:
    telegram = p1_readout("KFM5KAIFA-METER", P1_LINES)
    readout = dlde.DataReadout(telegram.replace(b"01.193", b"91.193"))
    assert not readout.is_valid
    return readout


async def _async_put(
    hass: HomeAssistant, entry: MockConfigEntry, message: han_type.MeterMessageBase
) -> None:
    entry.runtime_data.integration.measure_queue.put_nowait(message)
    await hass.async_block_till_done()


async def test_values_with_a_wrong_checksum_are_not_used(
    hass: HomeAssistant, tcp_entry: MockConfigEntry
) -> None:
    """Noise on the line does not give the power another value."""
    await async_receive(hass, tcp_entry, KAIFA_LONG)
    assert hass.states.get(POWER).state == "5419"

    await _async_put(hass, tcp_entry, _broken_frame(POWER_VALUE, WRONG_POWER_VALUE))

    assert hass.states.get(POWER).state == "5419"


async def test_p1_with_a_wrong_checksum_is_not_used(
    hass: HomeAssistant, tcp_entry: MockConfigEntry
) -> None:
    """A telegram is checked as a frame is."""
    await _async_put(hass, tcp_entry, _broken_telegram())

    assert not hass.states.async_all("sensor")


async def test_sensors_go_unavailable_when_every_checksum_is_wrong(
    hass: HomeAssistant, tcp_entry: MockConfigEntry, freezer: FrozenDateTimeFactory
) -> None:
    """Messages that are not used do not keep the sensors available."""
    await async_receive(hass, tcp_entry, KAIFA_LONG)

    for _ in range(3):
        freezer.tick(30)
        async_fire_time_changed(hass)
        await _async_put(hass, tcp_entry, _broken_frame(POWER_VALUE, WRONG_POWER_VALUE))

    assert hass.states.get(POWER).state == STATE_UNAVAILABLE


async def test_setup_does_not_take_the_meter_id_of_a_wrong_checksum() -> None:
    """The meter ID is stored, and is the identity of the entry."""
    queue: asyncio.Queue[han_type.MeterMessageBase] = asyncio.Queue()
    queue.put_nowait(_broken_frame(METER_ID, b"7359992890941743"))
    valid = hdlc.HdlcFrameReader(use_octet_stuffing=False).read(
        read_fixture_bytes(KAIFA_LONG)
    )
    queue.put_nowait(valid[0])

    meter_info = await ConfigFlowValidation()._async_get_meter_info(queue)  # noqa: SLF001

    assert meter_info is not None
    assert meter_info.meter_id == METER_ID.decode()


async def _async_read_in_setup(
    messages: list[tuple[float, han_type.MeterMessageBase]],
) -> MeterInfo | None:
    """Return what the setup finds when each message comes at its time.

    A list with the meter ID is waited for in 0.3 seconds, and not 12.
    """
    queue: asyncio.Queue[han_type.MeterMessageBase] = asyncio.Queue()
    loop = asyncio.get_running_loop()
    timers = [loop.call_later(at, queue.put_nowait, msg) for at, msg in messages]
    try:
        with patch("custom_components.amshan.config_flow.MAX_FRAME_WAIT_TIME", 0.3):
            return await ConfigFlowValidation()._async_get_meter_info(queue)  # noqa: SLF001
    finally:
        for timer in timers:
            timer.cancel()


async def test_setup_waits_for_the_meter_id_after_a_wrong_checksum() -> None:
    """The list with the ID was broken, so the next one is waited for."""
    meter_info = await _async_read_in_setup(
        [
            (0, read_hdlc_fixture(KAIFA_SHORT)),
            (0.2, _broken_frame(POWER_VALUE, WRONG_POWER_VALUE)),
            (0.25, _broken_frame(POWER_VALUE, WRONG_POWER_VALUE)),
            (0.4, read_hdlc_fixture(KAIFA_LONG)),
        ]
    )

    assert meter_info is not None
    assert meter_info.meter_id == METER_ID.decode()


async def test_setup_waits_only_once_more_for_the_meter_id() -> None:
    """A line with much noise does not keep the setup reading."""
    broken = _broken_frame(POWER_VALUE, WRONG_POWER_VALUE)

    meter_info = await _async_read_in_setup(
        [
            (0, read_hdlc_fixture(KAIFA_SHORT)),
            (0.2, broken),
            (0.4, broken),
            (0.65, read_hdlc_fixture(KAIFA_LONG)),
        ]
    )

    assert meter_info is not None
    assert meter_info.meter_id is None


async def test_one_warning_when_many_checksums_in_a_row_are_wrong(
    hass: HomeAssistant,
    tcp_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A lasting fault is seen in the log, without the values of the meter."""
    broken = _broken_frame(POWER_VALUE, WRONG_POWER_VALUE)

    for _ in range(9):
        await _async_put(hass, tcp_entry, broken)
    assert WARNING not in caplog.text

    for _ in range(20):
        await _async_put(hass, tcp_entry, broken)
    warnings = [r for r in caplog.records if WARNING in r.getMessage()]
    assert [r.levelname for r in warnings] == ["WARNING"]
    assert broken.as_bytes.hex() not in warnings[0].getMessage()


async def test_warning_again_after_a_valid_message(
    hass: HomeAssistant,
    tcp_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Noise now and then gives no warning, and a fault that comes back does."""
    broken = _broken_frame(POWER_VALUE, WRONG_POWER_VALUE)

    for _ in range(3):
        for _ in range(9):
            await _async_put(hass, tcp_entry, broken)
        await async_receive(hass, tcp_entry, KAIFA_LONG)
    assert WARNING not in caplog.text

    for _ in range(2):
        for _ in range(10):
            await _async_put(hass, tcp_entry, broken)
        await async_receive(hass, tcp_entry, KAIFA_LONG)
    assert caplog.text.count(WARNING) == 2
