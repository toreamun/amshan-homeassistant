"""Counts of what comes from a meter while it is read, for the diagnostics."""

from typing import TYPE_CHECKING, Any

from homeassistant.util import dt as dt_util

from .broken_messages import BrokenMessages
from .counting_reader import CountingReader
from .meter_clock import local_time

if TYPE_CHECKING:
    import datetime as dt

    from han import common as han_type


class ReadingCounts:
    """What has come from the meter since the entry was loaded.

    They tell a silent meter from one that cannot be reached, and noise on the line
    from messages that are not understood.
    """

    def __init__(self) -> None:
        """Initialize ReadingCounts class."""
        self._since = dt_util.utcnow()
        self._last_data: dt.datetime | None = None
        self._last_used: dt.datetime | None = None
        self._last_meter_clock: dt.datetime | None = None
        self._meter_clock_behind: float | None = None

        # Of the connections before the one in use, which has its own in the reader
        self._received_bytes = 0
        self._valid = 0
        self._valid_bytes = 0
        self._broken = 0
        self._reader: CountingReader | None = None
        self._last_broken = BrokenMessages()

        self._connections = 0
        self._failed_connections = 0
        self._mqtt_messages = 0
        self._mqtt_messages_with_meter_message = 0
        self._mqtt_message_is_counted = False
        self._not_decoded = 0
        self._from_another_meter = 0

    def new_reader(self) -> CountingReader:
        """Return a reader for a new connection.

        Each connection has its own, as the last one can have ended in the middle of
        a message.
        """
        if self._reader is not None:
            self._received_bytes += self._reader.received_bytes
            self._valid += self._reader.valid
            self._valid_bytes += self._reader.valid_bytes
            self._broken += self._reader.invalid
        self._reader = CountingReader(
            on_data=self._data_received,
            on_message=self._last_broken.message_received,
        )
        return self._reader

    def connected(self) -> None:
        """Count a connection that was made."""
        self._connections += 1

    def connection_failed(self) -> None:
        """Count a connection that could not be made."""
        self._failed_connections += 1

    def mqtt_message_received(self) -> None:
        """Count an MQTT message, before the meter messages in it."""
        self._data_received()
        self._mqtt_messages += 1
        self._mqtt_message_is_counted = False

    def mqtt_meter_message_received(self, message: han_type.MeterMessageBase) -> None:
        """Count a meter message in the last MQTT message."""
        if not self._mqtt_message_is_counted:
            self._mqtt_message_is_counted = True
            self._mqtt_messages_with_meter_message += 1

        if message.is_valid:
            self._valid += 1
        else:
            self._broken += 1
        self._last_broken.message_received(message)

    def used(self, meter_clock: dt.datetime | None = None) -> None:
        """Note the time of a message that the sensors are updated from.

        If the message has the clock of the meter, also note the clock as local
        time, and the seconds from it until now, negative if the clock is ahead.
        They hold both the error of the clock and the delay of the message. A
        message without the clock keeps the last clock and its seconds.
        """
        self._last_used = dt_util.utcnow()
        if meter_clock is not None:
            self._last_meter_clock = local_time(meter_clock)
            behind = self._last_used - self._last_meter_clock
            self._meter_clock_behind = round(behind.total_seconds(), 1)

    def not_decoded(self) -> None:
        """Count a valid message that could not be decoded."""
        self._not_decoded += 1

    def ignored_from_another_meter(self) -> None:
        """Count a message from another meter than the one of the entry."""
        self._from_another_meter += 1

    def as_dict(self, *, is_connected: bool | None) -> dict[str, Any]:
        """Return the counts, with those of MQTT if is_connected is None."""
        counts = {
            "counting_since": self._since.isoformat(),
            "last_data": _as_text(self._last_data),
            "last_used": _as_text(self._last_used),
            "last_meter_clock": _as_text(self._last_meter_clock),
            "meter_clock_behind_seconds": self._meter_clock_behind,
            "not_decoded": self._not_decoded,
            "from_another_meter": self._from_another_meter,
            "last_broken": self._last_broken.descriptions,
        }
        if is_connected is None:
            without_meter_message = (
                self._mqtt_messages - self._mqtt_messages_with_meter_message
            )
            return {
                **counts,
                "mqtt_messages": self._mqtt_messages,
                "mqtt_messages_without_meter_message": without_meter_message,
                "valid_messages": self._valid,
                "broken_messages": self._broken,
            }

        reader = self._reader or CountingReader()
        return {
            **counts,
            "connected": is_connected,
            "connections": self._connections,
            "failed_connections": self._failed_connections,
            "received_bytes": self._received_bytes + reader.received_bytes,
            # Without the flags between HDLC frames, which are among those received
            "bytes_in_valid_messages": self._valid_bytes + reader.valid_bytes,
            "valid_messages": self._valid + reader.valid,
            "broken_messages": self._broken + reader.invalid,
        }

    def _data_received(self) -> None:
        self._last_data = dt_util.utcnow()


def _as_text(time: dt.datetime | None) -> str | None:
    return None if time is None else time.isoformat()
