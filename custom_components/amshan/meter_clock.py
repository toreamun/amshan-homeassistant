"""The clock of the meter, read as local time."""

from typing import TYPE_CHECKING

from homeassistant.util import dt as dt_util

if TYPE_CHECKING:
    import datetime as dt


def local_time(clock: dt.datetime) -> dt.datetime:
    """Return the time on the clock of a meter as local time of Home Assistant.

    The clock shows local time, as the meter stands where Home Assistant does. The
    deviation from UTC a meter may tell is not trusted: Norwegian Aidon meters tell
    0, or +60 in summer, with local time. It only tells the two hours apart when
    summer time ends, if it fits the second.
    """
    local = clock.replace(tzinfo=dt_util.get_default_time_zone(), fold=0)
    # Fold 1 is the second of the hour that comes twice, an hour after the first.
    # In the hour summer time skips, fold 1 comes before, and is not used.
    later = local.replace(fold=1)
    if (
        clock.tzinfo is not None
        and clock.utcoffset() == later.utcoffset()
        and later.timestamp() > local.timestamp()
    ):
        return later
    return local
