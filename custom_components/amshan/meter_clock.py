"""The clock of the meter, read as local time."""

from typing import TYPE_CHECKING

from homeassistant.util import dt as dt_util

if TYPE_CHECKING:
    import datetime as dt


def local_time(clock: dt.datetime) -> dt.datetime:
    """Return the time on the clock of a meter as local time of Home Assistant.

    The clock is taken to show the local time of Home Assistant. If Home Assistant
    stands in another time zone than the meter, the time is off by the difference,
    also for a meter that tells a right deviation.

    The deviation from UTC a meter may tell is not trusted. Some Norwegian Aidon
    meters tell 0 with local time, and one told +60 in summer (DLMS sign, which han
    reads as UTC-01:00). The deviation only picks the second of an hour that comes
    twice, as when summer time ends, if it fits that hour. Without a deviation, or with
    one that fits neither, the first is taken. A time in the hour summer time skips
    is read with the offset from before.
    """
    local = clock.replace(tzinfo=dt_util.get_default_time_zone(), fold=0)
    # Fold 1 is the second of the hour that comes twice, an hour after the first.
    # In the hour summer time skips, fold 1 comes before, and is not used.
    later = local.replace(fold=1)
    if clock.utcoffset() == later.utcoffset() and later.timestamp() > local.timestamp():
        return later
    return local
