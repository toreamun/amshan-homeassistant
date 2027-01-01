"""Tests of the watchdog alone, with a drop that is told what to answer."""

from freezegun.api import FrozenDateTimeFactory

from custom_components.amshan.watchdog import NoDataWatchdog
from homeassistant.core import CALLBACK_TYPE, CoreState, HomeAssistant
from homeassistant.util import dt as dt_util

from . import async_advance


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
    expected = [60, 180, 240, 480]
    tried, stop = _watchdog(hass, [True, False, True, True])

    try:
        passed = 0
        for count, at in enumerate(expected, 1):
            # Nothing a second before, so that a try at another time shows
            await async_advance(hass, freezer, at - 1 - passed)
            assert len(tried) == count - 1, at
            await async_advance(hass, freezer, 1)
            passed = at
            assert tried == expected[:count]

        # And no other try soon after
        await async_advance(hass, freezer, 20)
        assert tried == expected
    finally:
        stop()


async def test_no_drop_while_home_assistant_stops(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Nothing is dropped while Home Assistant stops."""
    freezer.move_to("2026-12-30 12:00:00+00:00")
    tried, stop = _watchdog(hass, [True])

    hass.set_state(CoreState.stopping)
    try:
        await async_advance(hass, freezer, 61)
    finally:
        hass.set_state(CoreState.running)
        stop()

    assert tried == []
