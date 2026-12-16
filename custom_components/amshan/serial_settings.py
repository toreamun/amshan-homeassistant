"""Find the baud rate and parity of a serial port by trying them."""

import asyncio
import logging
from typing import TYPE_CHECKING, Any, NamedTuple, Protocol

from .counting_reader import MAX_STRAY_BYTES, CountingReader

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

_LOGGER: logging.Logger = logging.getLogger(__name__)

# Time without data that ends a message, or several sent right after each other
QUIET_TIME = 0.5

# For the first data. Kamstrup sends every 10 seconds, the others more often.
MAX_FIRST_DATA_TIME = 15.0

# For two messages from a meter that sends every 10 seconds
MAX_TRY_TIME = 25.0

# No more settings are tried after this
MAX_FIND_TIME = 90.0

# A broken message can rule out the right settings, so all are tried again
MAX_ROUNDS = 2

# A server of RFC 2217 is to answer a change
MAX_CHANGE_TIME = 5.0

# For data on its way in the adapter when the settings are changed
SETTLE_TIME = 0.2

# More than the longest P1 telegram the library reads, for noise without a pause
MAX_NOISE_BYTES = 20_000

# Valid and invalid messages to judge settings by that give both
MAX_MESSAGES = 6
VALID_IN_A_ROW = 2


class LineSettings(NamedTuple):
    """The settings of a serial port that are tried."""

    baudrate: int
    parity: str


# Even first: the meters measured send it, and adapters that read a meter with
# another parity also do with even. 115200 is for P1 and readers such as the OSS.
_CANDIDATES = (
    LineSettings(2400, "E"),
    LineSettings(2400, "N"),
    LineSettings(2400, "O"),
    LineSettings(115200, "N"),
    LineSettings(9600, "E"),
    LineSettings(9600, "N"),
)


class ChangeablePort(Protocol):
    """A serial transport whose settings can be changed while it is open."""

    def is_closing(self) -> bool:
        """Return whether the port is closed or lost."""

    async def reconfigure_port(self, *, baudrate: int, parity: str) -> None:
        """Change the settings."""


class Found(NamedTuple):
    """The settings that were found, if any, and whether any data came."""

    settings: LineSettings | None
    got_data: bool


def settings_to_try(baudrate: int | None, parity: str | None) -> list[LineSettings]:
    """Return the settings to try, in order, where None is one to be found."""
    candidates = (
        LineSettings(
            candidate.baudrate if baudrate is None else baudrate,
            candidate.parity if parity is None else parity,
        )
        for candidate in _CANDIDATES
    )
    return list(dict.fromkeys(candidates))


async def async_find_settings(
    port: ChangeablePort,
    reader: CountingReader,
    queue: asyncio.Queue[Any],
    candidates: Sequence[LineSettings],
    on_try: Callable[[LineSettings, int], None],
) -> Found:
    """Return the first settings that read the meter without errors.

    The port is open with the first candidate, and is left with the settings that
    are returned. The messages read since the last change are in the queue. on_try is
    told of each candidate and its number. Raises an OSError if the port is lost.

    Settings that give some messages and some errors are used only if no others are
    better. Nothing at all with the first ones is a matter of the cable or the meter,
    and no others are tried. A few bytes are not nothing: a message at 115200 is only
    a byte or two at 2400.
    """
    loop = asyncio.get_running_loop()
    end = loop.time() + MAX_FIND_TIME
    received = 0
    best: LineSettings | None = None
    best_share = 0.0
    current: LineSettings | None = candidates[0]

    for number, settings in [*enumerate(candidates, start=1)] * MAX_ROUNDS:
        is_new_round = number == 1
        if loop.time() >= end or (is_new_round and best is not None):
            break
        on_try(settings, number)
        if settings != current:
            # What a refused change did to the port is not known
            current = None
            try:
                await _async_change(port, reader, queue, settings)
            # An adapter or server can lack one of them, and has errors of its own
            except Exception as ex:
                _raise_if_lost(port)
                # A server that does not answer is not asked again for nothing
                if isinstance(ex, TimeoutError) and best is None:
                    raise
                _LOGGER.debug("%s was refused: %s", settings, type(ex).__name__)
                continue
            current = settings

        share = await _async_share_of_valid(port, reader)
        _LOGGER.debug(
            "%s gave %d bytes, %d valid and %d invalid messages",
            settings,
            reader.received_bytes,
            reader.valid,
            reader.invalid,
        )
        received += reader.received_bytes
        if share == 1:
            return Found(settings, got_data=True)
        if share > best_share:
            best, best_share = settings, share
        if not received:
            break

    if best is not None and best != current:
        await _async_change(port, reader, queue, best)
    return Found(best, got_data=received > MAX_STRAY_BYTES)


async def _async_change(
    port: ChangeablePort,
    reader: CountingReader,
    queue: asyncio.Queue[Any],
    settings: LineSettings,
) -> None:
    """Change the settings, and forget what came with the settings before."""
    _raise_if_lost(port)
    async with asyncio.timeout(MAX_CHANGE_TIME):
        await port.reconfigure_port(baudrate=settings.baudrate, parity=settings.parity)
    await asyncio.sleep(SETTLE_TIME)
    reader.restart()
    while not queue.empty():
        queue.get_nowait()


async def _async_share_of_valid(port: ChangeablePort, reader: CountingReader) -> float:
    """Return the share of the messages that are valid, 1 when it is good enough.

    0 when data came without a valid message before a pause, or when nothing came.
    Data that comes at once can be the rest of a message that had begun when the
    port was opened or changed, and a few bytes can be stray. Then the next data
    decides.
    """
    loop = asyncio.get_running_loop()
    start = loop.time()
    is_rest = reader.received_bytes > 0
    bursts = 0
    burst_start = 0

    while True:
        _raise_if_lost(port)
        messages = reader.valid + reader.invalid

        # One invalid is let through, as of a message that had begun
        if reader.valid_in_a_row >= VALID_IN_A_ROW and reader.invalid <= 1:
            return 1
        if reader.valid and messages >= MAX_MESSAGES:
            break
        if not reader.valid and reader.received_bytes > MAX_NOISE_BYTES:
            break

        had_data = reader.received_bytes > 0
        end = start + (MAX_TRY_TIME if had_data else MAX_FIRST_DATA_TIME)
        if loop.time() >= end:
            break
        if await reader.async_wait_for_data(min(QUIET_TIME, end - loop.time())):
            if not had_data:
                is_rest = loop.time() - start < QUIET_TIME
            continue

        burst_bytes = reader.received_bytes - burst_start
        if burst_bytes:
            burst_start = reader.received_bytes
            bursts += 1
            tells_nothing = is_rest or burst_bytes <= MAX_STRAY_BYTES
            if not reader.valid and (bursts > 1 or not tells_nothing):
                break

    # One valid message alone is not enough for 1
    return reader.valid / max(messages, VALID_IN_A_ROW)


def _raise_if_lost(port: ChangeablePort) -> None:
    """Raise when the port is lost, as it cannot be changed or read any more."""
    if port.is_closing():
        msg = "The connection was lost while the settings were tried"
        raise ConnectionResetError(msg)
