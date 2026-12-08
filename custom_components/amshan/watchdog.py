"""Watch for the meter going silent.

Meters send at fixed intervals, from every 2 seconds to every 10 seconds, and a
Tibber Pulse may batch its messages. The timeout is therefore learned from the
intervals between decoded messages. When no data comes within it, the sensors
go unavailable. A network connection that sends nothing is dropped, so that
the connection manager connects again: a peer that is gone without closing the
connection, such as a ser2net host that restarted, is otherwise never noticed.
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

# Before enough intervals are known; also the timeout of a meter sending every
# 10 seconds, the longest normal interval known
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
    # The wall clock, as for expire_after of MQTT sensors; the tests freeze it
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
        self._last_data: float | None = None
        self._last_drop: float | None = None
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
        self._schedule()

    @callback
    def data_received(self) -> None:
        """Note a decoded message, after the sensors are updated from it.

        Sensors not available keep the values of the message, and write them
        when told they are available again.
        """
        now = _now()
        # Also while unavailable, so that a source slower than the default timeout
        # is learned
        if (
            self._last_data is not None
            and MIN_INTERVAL <= now - self._last_data <= MAX_INTERVAL
        ):
            self._intervals.append(now - self._last_data)
        self._last_data = now
        if not self._available:
            self._available = True
            _LOGGER.info("Data from the meter again, the sensors are available again")
            self._availability_changed(True)  # noqa: FBT003
        self._schedule()

    def _unavailable_at(self) -> float | None:
        if not self._available:
            return None
        return (self._last_data or self._started) + self.timeout

    def _drop_at(self) -> float:
        if self._last_drop is None:
            return self._last_message + self.timeout
        return self._last_drop + self._drop_pause

    def _schedule(self) -> None:
        """Set the timer for the first deadline."""
        self._cancel()
        deadlines = [] if (at := self._unavailable_at()) is None else [at]
        if self._drop_connection is not None:
            deadlines.append(self._drop_at())
        if deadlines:
            # Checks the wall clock when it runs, and waits again if it is early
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
                now - (self._last_data or self._started),
            )
            self._availability_changed(False)  # noqa: FBT003

        if (drop := self._drop_connection) is not None and now >= self._drop_at():
            # Logged once while the meter is silent, as for going unavailable
            if self._last_drop is None:
                level = logging.INFO
                self._drop_pause = FIRST_DROP_PAUSE
            else:
                level = logging.DEBUG
                self._drop_pause = min(2 * self._drop_pause, MAX_DROP_PAUSE)
            self._last_drop = now
            silent = now - self._last_message
            try:
                dropped = drop()
            except Exception:
                # Not raised, so that the timer is set again and dropping retried
                _LOGGER.exception("Error dropping the meter connection")
                dropped = False
            if dropped:
                _LOGGER.log(
                    level,
                    "Nothing from the meter for %d seconds, connecting again",
                    silent,
                )
            else:
                _LOGGER.debug(
                    "Nothing from the meter for %d seconds, and no open connection "
                    "to drop",
                    silent,
                )
        self._schedule()
