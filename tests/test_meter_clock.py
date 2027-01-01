"""Tests of how the clock of the meter is read, for the diagnostics.

The clock of the meter shows local time, and is read in the time zone of Home
Assistant. han gives it without a time zone when the meter does not tell its
deviation from UTC, as most do, and for P1, whose S/W it drops. Some Norwegian
Aidon meters tell a deviation that is wrong: 0, or +60 in summer in the DLMS
sign, which han reads as UTC-01:00.
"""

from collections.abc import Iterator
import datetime as dt
import zoneinfo

import pytest

from custom_components.amshan.meter_clock import local_time
from homeassistant.util import dt as dt_util


def _clock(*time: int, offset_minutes: int | None = None) -> dt.datetime:
    """Return a time as han gives it, with the offset from UTC the meter tells."""
    tzinfo = (
        None
        if offset_minutes is None
        else dt.timezone(dt.timedelta(minutes=offset_minutes))
    )
    return dt.datetime(*time, tzinfo=tzinfo)


@pytest.fixture(autouse=True)
def oslo() -> Iterator[None]:
    """Let Home Assistant stand in Oslo, without starting it."""
    before = dt_util.get_default_time_zone()
    dt_util.set_default_time_zone(zoneinfo.ZoneInfo("Europe/Oslo"))
    yield
    dt_util.set_default_time_zone(before)


@pytest.mark.parametrize(
    "offset", [None, 0, -60, 60], ids=["without", "aidon", "utc-1", "right"]
)
def test_winter_clock_shows_local_time(offset: int | None) -> None:
    """09:40 on the clock of the meter is 09:40 in Oslo, whatever deviation it tells."""
    clock = _clock(2022, 12, 26, 9, 40, offset_minutes=offset)
    assert (
        local_time(clock).astimezone(dt.UTC).isoformat() == "2022-12-26T08:40:00+00:00"
    )


@pytest.mark.parametrize(
    "offset", [None, 0, -60, 120], ids=["without", "aidon", "old-aidon", "right"]
)
def test_summer_clock_shows_local_time(offset: int | None) -> None:
    """In summer, 09:40 in Oslo is 07:40 UTC, whatever deviation the meter tells."""
    clock = _clock(2022, 7, 1, 9, 40, offset_minutes=offset)
    assert (
        local_time(clock).astimezone(dt.UTC).isoformat() == "2022-07-01T07:40:00+00:00"
    )


def test_clock_is_read_in_the_time_zone_of_home_assistant() -> None:
    """In New York, 09:40 on the clock is 09:40 there, not in Oslo."""
    dt_util.set_default_time_zone(zoneinfo.ZoneInfo("America/New_York"))
    clock = _clock(2022, 12, 26, 9, 40, offset_minutes=60)
    assert (
        local_time(clock).astimezone(dt.UTC).isoformat() == "2022-12-26T14:40:00+00:00"
    )


@pytest.mark.parametrize(
    ("clock", "expected"),
    [
        # The first in summer time and the second in winter time, as a meter that
        # tells the right deviation sends them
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
    """In the night summer time ends, a deviation that fits the second is used.

    In the night summer time begins, the skipped hour is read as before it.
    """
    assert local_time(clock).astimezone(dt.UTC).isoformat() == expected
