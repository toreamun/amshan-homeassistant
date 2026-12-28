"""Descriptions of broken messages from a meter, for the diagnostics."""

from collections import deque
from typing import TYPE_CHECKING, Any

from han import dlde, hdlc

from homeassistant.util import dt as dt_util

if TYPE_CHECKING:
    from han import common as han_type

KEPT_DESCRIPTIONS = 5

# The lists of a meter have different lengths, so some are kept to find one to compare
# with
KEPT_VALID_MESSAGES = 5

MAX_LISTED_DIFFERENCES = 20


class BrokenMessages:
    """Describe the last broken messages without what is in them.

    The diagnostics are often shared, and a message has the meter ID and the
    consumption. Hiding the known meter ID is not enough, as it may be what is broken.

    The library drops a frame with bytes lost or added without passing it on, so those
    are not described. They are seen as bytes received that are in no valid message.
    """

    def __init__(self) -> None:
        """Initialize BrokenMessages class."""
        self._descriptions: deque[dict[str, Any]] = deque(maxlen=KEPT_DESCRIPTIONS)
        self._valid: deque[bytes] = deque(maxlen=KEPT_VALID_MESSAGES)

    @property
    def descriptions(self) -> list[dict[str, Any]]:
        """Return the descriptions, with the newest last."""
        return list(self._descriptions)

    def message_received(self, message: han_type.MeterMessageBase) -> None:
        """Describe the message if it is broken, or keep it to compare with."""
        data = message.as_bytes or b""
        if message.is_valid:
            self._valid.append(data)
            return

        # With a broken header, the length is that of what was read before it was found
        description = {
            "time": dt_util.utcnow().isoformat(),
            "type": message.message_type.name,
            "problem": _problem(message),
            "length": len(data),
        }
        self._descriptions.append(description | self._differences(data))

    def _differences(self, data: bytes) -> dict[str, Any]:
        """Return where the data differs from the last valid message as long.

        Values that change from message to message, such as the power, differ too.
        """
        for valid in reversed(self._valid):
            if len(valid) == len(data):
                positions = [
                    position
                    for position, (new, old) in enumerate(zip(data, valid, strict=True))
                    if new != old
                ]
                return {
                    "differences": len(positions),
                    "differs_at": positions[:MAX_LISTED_DIFFERENCES],
                }
        return {}


def _problem(message: han_type.MeterMessageBase) -> str:
    """Return the first reason found for the message not being valid."""
    if isinstance(message, hdlc.HdlcFrame) and not message.header.is_header_good:
        return "broken header"

    if isinstance(message, dlde.DataReadout):
        # Encrypted content is not text, so an encrypted readout is not checked here
        if not message.is_protected and not message.as_bytes.isascii():
            return "not ASCII"
        try:
            _ = message.identification_line
            checksum = message.expected_checksum
        except ValueError:
            return "unreadable first or last line"
        # Without a checksum, only an encrypted readout is not valid
        if checksum is None:
            return "no checksum"

    return "wrong checksum"
