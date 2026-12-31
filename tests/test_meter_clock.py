"""Tests of how the clock of the meter is read, for the diagnostics.

The clock of the meter shows local time, and is read in the time zone of Home
Assistant, as the meter stands where Home Assistant does. han gives it without a
time zone when the meter does not tell its deviation from UTC, as Kaifa, Swedish
Aidon and P1 meters do. Norwegian Aidon meters tell a deviation that is wrong: 0,
or +60 in summer.
"""

import datetime as dt

import pytest

from custom_components.amshan.meter_clock import local_time
from homeassistant.core import HomeAssistant


def _clock(*time: int, offset_minutes: int | None = None) -> dt.datetime:
    """Return a time as han gives it, with the offset from UTC the meter tells."""
    tzinfo = (
        None
        if offset_minutes is None
        else dt.timezone(dt.timedelta(minutes=offset_minutes))
    )
    return dt.datetime(*time, tzinfo=tzinfo)


@pytest.fixture(autouse=True)
async def oslo(hass: HomeAssistant) -> None:
    """Let Home Assistant stand in Oslo."""
    await hass.config.async_set_time_zone("Europe/Oslo")


@pytest.mark.parametrize(
    ("clock", "expected"),
    [
        (_clock(2022, 12, 26, 9, 40), "2022-12-26T08:40:00+00:00"),
        (_clock(2022, 7, 1, 9, 40), "2022-07-01T07:40:00+00:00"),
        # A Norwegian Aidon tells 0; another meter may tell UTC-1 or the right one
        (_clock(2022, 12, 26, 9, 40, offset_minutes=0), "2022-12-26T08:40:00+00:00"),
        (_clock(2022, 7, 1, 9, 40, offset_minutes=0), "2022-07-01T07:40:00+00:00"),
        (
            _clock(2022, 12, 26, 9, 40, offset_minutes=-60),
            "2022-12-26T08:40:00+00:00",
        ),
        (
            _clock(2022, 12, 26, 9, 40, offset_minutes=60),
            "2022-12-26T08:40:00+00:00",
        ),
    ],
    ids=["winter", "summer", "aidon-winter", "aidon-summer", "utc-1", "utc+1"],
)
def test_clock_shows_local_time(clock: dt.datetime, expected: str) -> None:
    """09:40 on the clock of the meter is 09:40 in Oslo, whatever deviation it tells."""
    assert local_time(clock).astimezone(dt.UTC).isoformat() == expected


@pytest.mark.parametrize(
    ("clock", "expected"),
    [
        # In summer time, as a meter that tells the right deviation sends it
        (
            _clock(2026, 10, 25, 2, 30, offset_minutes=120),
            "2026-10-25T00:30:00+00:00",
        ),
        (
            _clock(2026, 10, 25, 2, 30, offset_minutes=60),
            "2026-10-25T01:30:00+00:00",
        ),
        # Without a deviation, or with one that fits neither, the first is taken
        (_clock(2026, 10, 25, 2, 30), "2026-10-25T00:30:00+00:00"),
        pytest.param(
            _clock(2026, 10, 25, 2, 30, offset_minutes=0),
            "2026-10-25T01:30:00+00:00",
            marks=pytest.mark.xfail(
                reason="the deviation 0 of a Norwegian Aidon cannot tell them apart",
                raises=AssertionError,
                strict=True,
            ),
        ),
        # The hour summer time skips is read as a time without a deviation is
        (
            _clock(2026, 3, 29, 2, 30, offset_minutes=120),
            "2026-03-29T01:30:00+00:00",
        ),
    ],
    ids=["first", "second", "without", "second-aidon", "missing"],
)
def test_deviation_tells_the_two_0230_apart(clock: dt.datetime, expected: str) -> None:
    """In the night summer time ends, a deviation that fits the second is used."""
    assert local_time(clock).astimezone(dt.UTC).isoformat() == expected
