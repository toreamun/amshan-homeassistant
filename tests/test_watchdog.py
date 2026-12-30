"""Tests of the watchdog alone, with a drop that is told what to answer."""

from freezegun.api import FrozenDateTimeFactory
from pytest_homeassistant.common import async_fire_time_changed

from custom_components.amshan.watchdog import NoDataWatchdog
from homeassistant.core import CALLBACK_TYPE, CoreState, HomeAssistant
from homeassistant.util import dt as dt_util


async def _async_advance(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, seconds: float
) -> None:
    freezer.tick(seconds)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


def _watchdog(
    hass: HomeAssistant, answers: list[bool]
) -> tuple[list[float], CALLBACK_TYPE]:
    """Return the times of the drops tried, and the stop of a started watchdog.

    Each try answers the next of answers: whether there was a connection to drop.
    """
    tried: list[float] = []
    start = dt_util.utcnow().timestamp()

    def drop() -> bool:
        tried.append(dt_util.utcnow().timestamp() - start)
        return answers[len(tried) - 1]

    return tried, NoDataWatchdog(hass, lambda _available: None, drop).async_start()


async def test_pause_doubles_after_a_drop_a_try_and_a_drop(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """A try without a connection between two drops does not start the pauses over.

    It is the same silence: drop after the timeout of 60 s, a try after the pause
    of 120 s finds no connection, a drop a timeout later, and then a pause of 240 s.
    """
    freezer.move_to("2026-12-30 12:00:00+00:00")
    tried, stop = _watchdog(hass, [True, False, True, True])

    for _ in range(14):
        await _async_advance(hass, freezer, 30)

    assert tried == [60, 180, 240]
    await _async_advance(hass, freezer, 60)
    assert tried == [60, 180, 240, 480]
    stop()


async def test_no_drop_while_home_assistant_stops(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """The connection is closed by the stop itself, not dropped to connect again."""
    freezer.move_to("2026-12-30 12:00:00+00:00")
    tried, stop = _watchdog(hass, [True])

    hass.set_state(CoreState.stopping)
    try:
        await _async_advance(hass, freezer, 61)
    finally:
        hass.set_state(CoreState.running)

    assert tried == []
    stop()
