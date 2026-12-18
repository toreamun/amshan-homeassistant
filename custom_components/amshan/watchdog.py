"""Watch for the meter going silent.

Meters send every 1 to 10 seconds, not always at an even pace, and a Tibber
Pulse may send the messages of about ten seconds together. The timeout is
therefore learned from the intervals between the lists used, which leaves out
those from another meter. When no data
comes within it, the sensors go unavailable.

A connection over the network, TCP or a serial port given as a network URL such
as socket:// or rfc2217://, is dropped when no message comes within the timeout,
decoded or not, so that the connection manager connects again: a peer that is
gone without closing the connection, such as a ser2net host that restarted, is
otherwise never noticed. A local serial port reports a lost device as an error,
and MQTT is left to Home Assistant.
"""

from collections import deque
import logging
from typing import TYPE_CHECKING

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.util import dt as dt_util

if TYPE_CHECKING:
    from collections.abc import Callable
    import datetime as dt

_LOGGER: logging.Logger = logging.getLogger(__name__)

# The timeout is TIMEOUT_INTERVALS times the longest of the last KNOWN_INTERVALS
# intervals, from MIN_TIMEOUT to MAX_TIMEOUT. Until MIN_KNOWN_INTERVALS are known
# it is DEFAULT_TIMEOUT, the timeout of a meter sending every 10 seconds, such
# as Kamstrup.
DEFAULT_TIMEOUT = 60.0
MIN_TIMEOUT = 30.0
MAX_TIMEOUT = 600.0
TIMEOUT_INTERVALS = 6
MIN_KNOWN_INTERVALS = 5
KNOWN_INTERVALS = 20

# Messages sent together are no interval, and a longer silence than one giving
# the longest timeout is an outage
MIN_INTERVAL = 0.5
MAX_INTERVAL = MAX_TIMEOUT / TIMEOUT_INTERVALS

# Pauses between drops of a connection that stays silent, such as when the meter
# has no power while ser2net still answers
FIRST_DROP_PAUSE = 120.0
MAX_DROP_PAUSE = 900.0


def _now() -> float:
    # The wall clock, as async_track_point_in_utc_time and the Home Assistant test
    # tools use it. A jump of the clock ahead may make the sensors unavailable, or
    # drop the connection, until the next message, and a jump of less than 100
    # seconds is learned as an interval. A jump back delays both as much.
    return dt_util.utcnow().timestamp()


class NoDataWatchdog:
    """Set sensors unavailable, and drop the connection, when no data comes."""

    def __init__(
        self,
        hass: HomeAssistant,
        availability_changed: Callable[[bool], None],
        drop_connection: Callable[[], bool] | None,
    ) -> None:
        """Initialize the watchdog.

        availability_changed is called with whether the sensors are available, when
        that changes. drop_connection returns whether there was an open connection
        to drop, and is None for connections not to be dropped.
        """
        self._hass = hass
        self._availability_changed = availability_changed
        self._drop_connection = drop_connection
        self._available = True
        self._intervals: deque[float] = deque(maxlen=KNOWN_INTERVALS)
        self._started = self._last_message = _now()
        self._last_used: float | None = None
        self._last_drop: float | None = None
        self._last_try: float | None = None
        self._drop_pause = FIRST_DROP_PAUSE
        self._cancel_timer: CALLBACK_TYPE | None = None

    @callback
    def async_start(self) -> CALLBACK_TYPE:
        """Start watching, and return a function stopping it."""
        self._schedule()
        return self._cancel

    @property
    def timeout(self) -> float:
        """Return the seconds without data before the sensors go unavailable."""
        if len(self._intervals) < MIN_KNOWN_INTERVALS:
            return DEFAULT_TIMEOUT
        return min(
            max(TIMEOUT_INTERVALS * max(self._intervals), MIN_TIMEOUT), MAX_TIMEOUT
        )

    @callback
    def message_received(self) -> None:
        """Note a message from the meter, decoded or not."""
        self._last_message = _now()
        self._last_drop = None
        self._last_try = None
        self._schedule()

    @callback
    def list_used(self) -> None:
        """Note a list that is used, after the sensors are updated from it.

        Sensors not available keep the values of the list, and write them
        when told they are available again.
        """
        now = _now()
        # Also while unavailable, so that a source slower than the default timeout
        # is learned
        if (
            self._last_used is not None
            and MIN_INTERVAL <= now - self._last_used <= MAX_INTERVAL
        ):
            self._intervals.append(now - self._last_used)
        self._last_used = now
        if not self._available:
            self._available = True
            _LOGGER.info("Data from the meter again, the sensors are available again")
            self._availability_changed(True)  # noqa: FBT003
        self._schedule()

    def _unavailable_at(self) -> float | None:
        if not self._available:
            return None
        return (self._last_used or self._started) + self.timeout

    def _drop_at(self) -> float:
        # After a try that found no open connection, also one after a drop whose
        # connection could not be made again, the next try is a timeout later: the
        # pause after the drop is over by then. A drop clears the try.
        if self._last_try is not None:
            return self._last_try + self.timeout
        if self._last_drop is not None:
            return self._last_drop + self._drop_pause
        return self._last_message + self.timeout

    def _schedule(self) -> None:
        """Set the timer for the first deadline."""
        self._cancel()
        deadlines = [] if (at := self._unavailable_at()) is None else [at]
        if self._drop_connection is not None:
            deadlines.append(self._drop_at())
        if deadlines:
            # Run when the wall clock has reached the time; _async_check compares
            # again itself
            self._cancel_timer = async_track_point_in_utc_time(
                self._hass,
                self._async_check,
                dt_util.utc_from_timestamp(min(deadlines)),
            )

    @callback
    def _cancel(self) -> None:
        if self._cancel_timer is not None:
            self._cancel_timer()
            self._cancel_timer = None

    @callback
    def _async_check(self, _time: dt.datetime) -> None:
        self._cancel_timer = None
        if self._hass.is_stopping:
            return
        now = _now()
        if (at := self._unavailable_at()) is not None and now >= at:
            self._available = False
            _LOGGER.info(
                "No data from the meter for %d seconds, the sensors are unavailable",
                now - (self._last_used or self._started),
            )
            self._availability_changed(False)  # noqa: FBT003

        if (drop := self._drop_connection) is not None and now >= self._drop_at():
            self._try_drop(drop, now)
        self._schedule()

    def _try_drop(self, drop: Callable[[], bool], now: float) -> None:
        silent = now - self._last_message
        try:
            dropped = drop()
        except Exception:
            # Not raised, so that the timer is set again and dropping retried
            _LOGGER.exception("Error dropping the meter connection")
            dropped = False
        if not dropped:
            # Tried again after the timeout, not after a pause: the connection
            # made next may be silent too
            self._last_try = now
            _LOGGER.debug(
                "Nothing from the meter for %d seconds, and no open connection to drop",
                silent,
            )
            return
        # Logged once while the meter is silent, as for going unavailable
        if self._last_drop is None:
            level = logging.INFO
            self._drop_pause = FIRST_DROP_PAUSE
        else:
            level = logging.DEBUG
            self._drop_pause = min(2 * self._drop_pause, MAX_DROP_PAUSE)
        self._last_drop = now
        self._last_try = None
        _LOGGER.log(
            level, "Nothing from the meter for %d seconds, connecting again", silent
        )
