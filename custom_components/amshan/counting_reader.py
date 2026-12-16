"""A reader of meter messages that counts what it gets."""

from typing import TYPE_CHECKING, Any, override

from han import common as han_type, dlde, hdlc

if TYPE_CHECKING:
    from collections.abc import Sequence

# Opening a port can give a stray byte or two. The shortest list of a meter is
# longer than this.
MAX_STRAY_BYTES = 16


class CountingReader(han_type.MeterReaderBase[han_type.MeterMessageBase]):
    """Read HDLC frames and P1 telegrams, and count bytes and messages.

    The connection of the library tells nothing before the first valid message, so
    a wrong parity or baud rate looks the same as a meter that sends nothing. The
    count tells them apart.
    """

    def __init__(self) -> None:
        """Initialize CountingReader class."""
        self.restart()

    def restart(self) -> None:
        """Forget what has come, as when the settings of the port are changed."""
        self.received_bytes = 0
        self.valid = 0
        self.invalid = 0

        # The same as those of the library. The first one to read a valid message is
        # used alone after it.
        self._readers: Sequence[han_type.MeterReaderBase[Any]] = [
            hdlc.HdlcFrameReader(use_octet_stuffing=False),
            dlde.ModeDReader(),
        ]

    @property
    def is_unreadable(self) -> bool:
        """Return whether data has come, but no valid message."""
        return not self.valid and self.received_bytes > MAX_STRAY_BYTES

    @property
    @override
    def is_in_hunt_mode(self) -> bool:
        return all(reader.is_in_hunt_mode for reader in self._readers)

    @override
    def read(self, data_chunk: bytes) -> list[han_type.MeterMessageBase]:
        """Return the messages completed by the data.

        Invalid messages are left out until a valid one has come, as the library
        does.
        """
        self.received_bytes += len(data_chunk)
        for reader in self._readers:
            messages: list[han_type.MeterMessageBase] = reader.read(data_chunk)
            valid = sum(message.is_valid for message in messages)
            self.valid += valid
            self.invalid += len(messages) - valid
            if valid:
                self._readers = [reader]
            if self.valid:
                return messages
        return []
