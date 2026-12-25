"""Energy that follows the power and is anchored to the hourly register of the meter.

Norwegian meters send the energy register once an hour, some seconds after the hour it
is valid for. A sensor with the register puts all the energy of an hour in the next
one. This estimate adds the integrated power to the last register, from the hour the
register is valid for, so the energy lands in the hour it was used. Each register
corrects the estimate, so it does not drift.

Times are seconds (UTC timestamps), power in W and energy in kWh.
"""

import math
from typing import NamedTuple

HOUR = 3600.0
WATT_SECONDS_PER_KWH = 3_600_000.0

# A register received later than this after the hour is not taken as valid at the hour
REGISTER_WINDOW = 120.0

# A register received when the two before came within this time is valid when it
# comes, not at the hour: a meter that sends it in every list, as P1 does, already
# has the energy since the hour in it. Norwegian meters send it once an hour, at
# times twice.
FREQUENT_REGISTER = 1800.0

# A register that rises more than this, compared with the integrated energy, waits for
# a register from a later hour to confirm it. The value does not go down, so a single
# wrong register taken as it is would hold the sensor still until the use caught up
# with it, and put the whole rise in one period of the statistics. The factor and the
# margin leave room for the usual errors of the integrated power.
PLAUSIBLE_FACTOR = 2.0
PLAUSIBLE_MARGIN_KWH = 0.5
# The confirming register comes at least this long after the one that waits, so a
# copy of a list just after the hour does not confirm it
CONFIRM_AFTER = 1800.0

# A register this far below the last one is a new or reset meter, when a register from
# a later hour confirms it. Both limits must hold, so a small drop near zero, or a few
# percent of a large counter, is no reset: such a register is left out as too low.
RESET_SHARE = 0.9
RESET_MIN_KWH = 1.0

# The estimate is kept when it is from the register to this far above it, and moved to
# the nearest limit otherwise, as registers are sent in steps of up to 10 Wh. Moving it
# each hour would move noise between the hours.
BAND_KWH = 0.01

# A gap between two power samples longer than this counts as no data: nothing is
# integrated, and the next register makes up for it. The shortest watchdog timeout.
MAX_GAP = 30.0


def _hour_start(t: float) -> float:
    return math.floor(t / HOUR) * HOUR


def _plausible_rise(integrated: float) -> float:
    """Return how much a register can rise while this much energy is integrated."""
    return PLAUSIBLE_FACTOR * integrated + PLAUSIBLE_MARGIN_KWH


class _Sample(NamedTuple):
    """A power sample, and when it was received."""

    time: float
    watts: float


class _IntegralAt(NamedTuple):
    """The integrated energy at a time."""

    time: float
    integral: float


class _Anchor(NamedTuple):
    """What the estimate counts from: the value in kWh, and the integral then."""

    kwh: float
    integral: float


class _Register(NamedTuple):
    """A register, and the time it is valid for."""

    kwh: float
    valid_at: float


class _WaitingRegister(NamedTuple):
    """A register that rose or fell more than plausible, and waits to be confirmed."""

    register: _Register
    received_at: float

    integral: float
    """The integral when it was received."""

    is_reset: bool
    """Whether it fell as from a new or reset meter."""


class LiveEnergyEstimator:
    """Estimate the energy register between the hourly registers."""

    def __init__(self) -> None:
        """Initialize the estimator."""
        # Integrated energy since start, at the last sample
        self._total = 0.0
        self._last: _Sample | None = None
        # The integral at the last hour boundary a pair of samples crossed
        self._boundary: _IntegralAt | None = None
        # From the last register used, at its hour or when it came, or from the value
        # restored
        self._anchor: _Anchor | None = None
        # The hour of an anchor taken before a sample after the hour gave its integral
        self._provisional_hour: float | None = None
        # The last register used, which the next is checked against, if known
        self._register_kwh: float | None = None
        # The time the last register used is valid for, if known
        self._register_time: float | None = None
        # When the two last registers came, used or not, the latest last
        self._registers_received: tuple[float | None, float | None] = (None, None)
        # Restored, or data was missing since: the next register is not checked against
        # the integrated power
        self._take_next_register = False
        # The register that waits to be confirmed, if any
        self._waiting: _WaitingRegister | None = None
        # At the first sample, at the start or after missing data
        self._segment_start: _IntegralAt | None = None
        # The highest value returned, which the next is not below
        self._shown: float | None = None

    @property
    def register(self) -> float | None:
        """Return the last register used."""
        return self._register_kwh

    @property
    def register_time(self) -> float | None:
        """Return the time the last register used is valid for."""
        return self._register_time

    def _integral(self, t: float) -> float:
        """Return the integral at t, holding the last power for up to MAX_GAP."""
        if self._last is None:
            return self._total
        held = min(max(t - self._last.time, 0.0), MAX_GAP)
        return self._total + self._last.watts * held / WATT_SECONDS_PER_KWH

    def add_power(self, t: float, watts: float) -> float | None:
        """Add a power sample received at t.

        Return the time since the sample before when it is longer than MAX_GAP, so
        that nothing was integrated.
        """
        gap: float | None = None
        if not math.isfinite(watts):
            return gap
        if self._last is None:
            self._segment_start = _IntegralAt(t, self._total)
        else:
            t0, watts0 = self._last
            dt = t - t0
            hour = _hour_start(t)
            if 0 < dt <= MAX_GAP:
                if hour > t0:
                    # The integral at the boundary, on the line between the samples
                    x = hour - t0
                    watts_at_hour = watts0 + (watts - watts0) * x / dt
                    area = (watts0 + watts_at_hour) / 2 * x
                    self._set_boundary(hour, self._total + area / WATT_SECONDS_PER_KWH)
                self._total += (watts0 + watts) / 2 * dt / WATT_SECONDS_PER_KWH
            elif dt > MAX_GAP or dt < 0:
                # Data was missing, or the clock went back: nothing is integrated
                if dt > MAX_GAP:
                    gap = dt
                self._take_next_register = True
                self._segment_start = _IntegralAt(t, self._total)
                if hour > t0:
                    self._set_boundary(hour, self._total)
        self._last = _Sample(t, watts)
        return gap

    def _set_boundary(self, hour: float, integral: float) -> None:
        self._boundary = _IntegralAt(hour, integral)
        if self._provisional_hour == hour and self._anchor is not None:
            # The anchor was taken with the power held: move it to the boundary
            self._anchor = self._anchor._replace(integral=integral)
            self._provisional_hour = None

    def mark_gap(self) -> None:
        """Stop integrating until the next power sample, as data is missing."""
        self._last = None
        self._take_next_register = True

    def _integral_at_hour(self, t: float, *, at_hour: bool) -> tuple[float, bool]:
        """Return the integral at the hour of t, or at t, and whether it may change."""
        hour = _hour_start(t)
        if not at_hour:
            return self._integral(t), False
        if self._boundary is not None and self._boundary.time == hour:
            return self._boundary.integral, False
        if self._last is not None and self._last.time <= hour:
            # The next sample gives the integral on the line to it
            return self._integral(hour), True
        if self._segment_start is not None and hour <= self._segment_start.time <= t:
            # The first sample came after the hour: the energy before it is not known
            return self._segment_start.integral, False
        return self._integral(t), False

    def _register_to_use(
        self, received: _Register, t: float, *, is_reset: bool
    ) -> _Register | None:
        """Return which register to use, the one received or the one that waits.

        None is to use neither yet. The one that waits is changed as below.

        A register that is not plausible waits for one of the same kind, not below
        it, received in a later hour and at least CONFIRM_AFTER later. If the power
        allows the rise between them, the later one is used. Otherwise, for a rise,
        the one that waited is used and the later waits in its place; for a reset, the
        later waits in its place. A register that does not agree with the one that
        waits takes its place.
        """
        waiting = self._waiting
        as_waiting = _WaitingRegister(received, t, self._integral(t), is_reset)

        # Only a register of the same kind confirms, so a wrong low register does not
        # let a wrong high one through. Not below the one that waits, as a wrong
        # register is followed by a right one below it.
        if (
            waiting is None
            or waiting.is_reset != is_reset
            or received.kwh < waiting.register.kwh
        ):
            self._waiting = as_waiting
            return None

        if (
            _hour_start(t) <= _hour_start(waiting.received_at)
            or t - waiting.received_at < CONFIRM_AFTER
        ):
            return None

        rise = received.kwh - waiting.register.kwh
        if rise <= _plausible_rise(as_waiting.integral - waiting.integral):
            self._waiting = None
            return received

        # This one rose more than the power allows, and may be wrong in turn: it
        # waits. A reset takes the value down, and a wrong one would be followed back
        # up by the right register, counted as use, so only a rise the power allows
        # confirms it. For a rise, the one that waited is used: power that is wrong,
        # as 0 while the register rises, then holds each register an hour, not for
        # ever.
        self._waiting = as_waiting
        return None if is_reset else waiting.register

    def _is_reset(self, kwh: float) -> bool:
        """Return whether a register is as far down as that of a new or reset meter."""
        reference = (
            self._register_kwh if self._register_kwh is not None else self._shown
        )
        return (
            reference is not None
            and kwh < RESET_SHARE * reference
            and reference - kwh > RESET_MIN_KWH
        )

    def add_register(self, t: float, kwh: float) -> bool:
        """Add the register received at t.

        Return whether a register was used: this one, or one that waited and that
        this one confirms.
        """
        if not math.isfinite(kwh):
            return False

        if self._last is None or t - self._last.time > MAX_GAP:
            # No power for a while, or none to check against: as with a gap
            self._take_next_register = True

        hour = _hour_start(t)
        earlier, last = self._registers_received
        frequent = earlier is not None and 0 <= t - earlier < FREQUENT_REGISTER
        self._registers_received = (last, t)
        at_hour = t - hour <= REGISTER_WINDOW and not frequent
        integral, provisional = self._integral_at_hour(t, at_hour=at_hour)
        received = _Register(kwh, valid_at=hour if at_hour else t)

        # The one that waited may be used in place of the one received
        used = received
        estimate: float | None = None
        if self._is_reset(kwh):
            to_use = self._register_to_use(received, t, is_reset=True)
            if to_use is None:
                return False
            used = to_use

            # A new or reset meter: follow it down, as a reset of the statistics
            self._shown = None
        elif self._register_kwh is not None and kwh < self._register_kwh:
            # Lower than the last, but no reset: a register does not go back, so this
            # one is wrong, and the value would have to go down to follow it
            return False
        elif (
            self._anchor is not None
            and self._register_kwh is not None
            and not self._take_next_register
        ):
            # The anchor is from a register, with no restart or missing data since:
            # only then does the integrated power cover all the use since the last
            # register, so that the rise can be checked against it, up to the time
            # the register is valid for
            integrated = integral - self._anchor.integral
            if kwh - self._register_kwh > _plausible_rise(integrated):
                to_use = self._register_to_use(received, t, is_reset=False)
                if to_use is None:
                    return False
                used = to_use
            else:
                # The estimate at the hour, if the register allows it
                unbounded = self._anchor.kwh + integral - self._anchor.integral
                estimate = min(max(unbounded, kwh), kwh + BAND_KWH)

        if used is received:
            self._waiting = None
        else:
            # The register that waited is used, from the integral now
            provisional = False

        self._register_kwh = used.kwh
        self._register_time = used.valid_at
        self._anchor = _Anchor(used.kwh if estimate is None else estimate, integral)
        self._provisional_hour = hour if provisional else None
        self._take_next_register = False
        return True

    def restore(
        self,
        shown: float,
        register: float | None = None,
        register_time: float | None = None,
    ) -> None:
        """Start a new estimator from the value shown before a restart.

        The register is the last one used before the restart, and the time it is
        valid for, if known.
        """
        self._anchor = _Anchor(shown, self._total)
        self._shown = shown
        self._register_kwh = register
        self._register_time = register_time
        self._take_next_register = True

    def value(self, t: float) -> float | None:
        """Return the estimate at t, never below a value returned before.

        Only a new or reset meter, confirmed by a register from a later hour, takes it
        lower.
        """
        if self._anchor is None:
            return None
        estimate = self._anchor.kwh + self._integral(t) - self._anchor.integral
        if self._shown is None or estimate > self._shown:
            self._shown = estimate
        return self._shown
