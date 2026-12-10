"""Energy that follows the power and is anchored to the hourly register of the meter.

Norwegian meters send the energy register once an hour, some seconds after the hour it
is valid for. A sensor with the register puts all the energy of an hour in the next
one. This estimate adds the integrated power to the last register, from the hour the
register is valid for, so the energy lands in the hour it was used. Each register
corrects the estimate, so it does not drift.

Times are seconds (UTC timestamps), power in W and energy in kWh.
"""

import math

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


class LiveEnergyEstimator:
    """Estimate the energy register between the hourly registers."""

    def __init__(self) -> None:
        """Initialize the estimator."""
        # Integrated energy since start, at the last sample
        self._total = 0.0
        self._last: tuple[float, float] | None = None
        # The integral at the last hour boundary a pair of samples crossed
        self._boundary: tuple[float, float] | None = None
        # The value and the integral at the hour of the last register used
        self._anchor: tuple[float, float] | None = None
        # The hour of an anchor taken before a sample after the hour gave its integral
        self._provisional_hour: float | None = None
        # The last register used, which the next is checked against, if known
        self._register: float | None = None
        # The time the last register used is valid for, if known
        self._register_time: float | None = None
        # When the two last registers came, used or not, the latest last
        self._registers_received: tuple[float | None, float | None] = (None, None)
        # Restored, or data was missing since: the next register is not checked against
        # the integrated power
        self._take_next_register = False
        # The register that waits to be confirmed, as it rose or fell more than
        # plausible: when it came, the register, the time it is valid for, the
        # integral then, and whether it fell as a reset
        self._pending: tuple[float, float, float, float, bool] | None = None
        # The time and the integral of the first sample, at the start or after
        # missing data
        self._segment_start: tuple[float, float] | None = None
        # The highest value returned, which the next is not below
        self._shown: float | None = None

    @property
    def register(self) -> float | None:
        """Return the last register used."""
        return self._register

    @property
    def register_time(self) -> float | None:
        """Return the time the last register used is valid for."""
        return self._register_time

    def _integral(self, t: float) -> float:
        """Return the integral at t, holding the last power for up to MAX_GAP."""
        if self._last is None:
            return self._total
        t0, p0 = self._last
        held = min(max(t - t0, 0.0), MAX_GAP)
        return self._total + p0 * held / WATT_SECONDS_PER_KWH

    def add_power(self, t: float, watts: float) -> float | None:
        """Add a power sample received at t.

        Return the time since the sample before when it is longer than MAX_GAP, so
        that nothing was integrated.
        """
        gap: float | None = None
        if not math.isfinite(watts):
            return gap
        if self._last is None:
            self._segment_start = (t, self._total)
        else:
            t0, p0 = self._last
            dt = t - t0
            hour = _hour_start(t)
            if 0 < dt <= MAX_GAP:
                if hour > t0:
                    # The integral at the boundary, on the line between the samples
                    x = hour - t0
                    p_hour = p0 + (watts - p0) * x / dt
                    area = (p0 + p_hour) / 2 * x
                    self._set_boundary(hour, self._total + area / WATT_SECONDS_PER_KWH)
                self._total += (p0 + watts) / 2 * dt / WATT_SECONDS_PER_KWH
            elif dt > MAX_GAP or dt < 0:
                # Data was missing, or the clock went back: nothing is integrated
                if dt > MAX_GAP:
                    gap = dt
                self._take_next_register = True
                self._segment_start = (t, self._total)
                if hour > t0:
                    self._set_boundary(hour, self._total)
        self._last = (t, watts)
        return gap

    def _set_boundary(self, hour: float, integral: float) -> None:
        self._boundary = (hour, integral)
        if self._provisional_hour == hour and self._anchor is not None:
            # The anchor was taken with the power held: move it to the boundary
            self._anchor = (self._anchor[0], integral)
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
        if self._boundary is not None and self._boundary[0] == hour:
            return self._boundary[1], False
        if self._last is not None and self._last[0] <= hour:
            # The next sample gives the integral on the line to it
            return self._integral(hour), True
        if self._segment_start is not None and hour <= self._segment_start[0] <= t:
            # The first sample came after the hour: the energy before it is not known
            return self._segment_start[1], False
        return self._integral(t), False

    def _confirmed(
        self, t: float, kwh: float, valid_at: float, *, reset: bool
    ) -> tuple[float, float] | None:
        """Return the register to use and the time it is valid for, or None.

        A register that is not plausible waits for one of the same kind, not below
        it, from a later hour and at least CONFIRM_AFTER later. If the power allows
        the rise between them, the later one is used. Otherwise, for a rise, the one
        that waited is used and the later waits in its place; for a reset, the later
        waits in its place. A register that does not agree with the one that waits
        takes its place.
        """
        integral = self._integral(t)
        waiting = (t, kwh, valid_at, integral, reset)
        pending = self._pending
        # Only a register of the same kind confirms, so a wrong low register does not
        # let a wrong high one through. Not below the one that waits, as a wrong
        # register is followed by a right one below it.
        if pending is None or pending[4] != reset or kwh < pending[1]:
            self._pending = waiting
            return None
        pending_t, pending_kwh, pending_valid_at, pending_integral, _ = pending
        if _hour_start(t) <= _hour_start(pending_t) or t - pending_t < CONFIRM_AFTER:
            return None
        rise = kwh - pending_kwh
        if rise <= PLAUSIBLE_FACTOR * (integral - pending_integral) + (
            PLAUSIBLE_MARGIN_KWH
        ):
            self._pending = None
            return kwh, valid_at
        # This one rose more than the power allows, and may be wrong in turn: it
        # waits. A reset takes the value down, and a wrong one would be followed back
        # up by the right register, counted as use, so only a rise the power allows
        # confirms it. For a rise, the one that waited is used: power that is wrong,
        # as 0 while the register rises, then holds each register an hour, not for
        # ever.
        self._pending = waiting
        return None if reset else (pending_kwh, pending_valid_at)

    def add_register(self, t: float, kwh: float) -> bool:
        """Add the register received at t. Return whether it was used."""
        if not math.isfinite(kwh):
            return False
        if self._last is None or t - self._last[0] > MAX_GAP:
            # No power for a while, or none to check against: as with a gap
            self._take_next_register = True
        hour = _hour_start(t)
        earlier, last = self._registers_received
        frequent = earlier is not None and 0 <= t - earlier < FREQUENT_REGISTER
        self._registers_received = (last, t)
        at_hour = t - hour <= REGISTER_WINDOW and not frequent
        base, provisional = self._integral_at_hour(t, at_hour=at_hour)
        valid_at = hour if at_hour else t
        confirmed: tuple[float, float] | None = None
        value: float | None = None
        reference = self._register if self._register is not None else self._shown
        if (
            reference is not None
            and kwh < RESET_SHARE * reference
            and reference - kwh > RESET_MIN_KWH
        ):
            confirmed = self._confirmed(t, kwh, valid_at, reset=True)
            if confirmed is None:
                return False
            # A new or reset meter: follow it down, as a reset of the statistics
            self._shown = None
        elif self._register is not None and kwh < self._register:
            # Lower than the last, but no reset: a register does not go back, so this
            # one is wrong, and the value would have to go down to follow it
            return False
        elif (
            self._anchor is not None
            and self._register is not None
            and not self._take_next_register
        ):
            # The anchor is from a register, with no restart or missing data since:
            # only then does the integrated power cover all the use since the last
            # register, so that the rise can be checked against it
            anchor_kwh, anchor_base = self._anchor
            # Up to the time the register is valid for
            integrated = base - anchor_base
            rise = kwh - self._register
            if rise > PLAUSIBLE_FACTOR * integrated + PLAUSIBLE_MARGIN_KWH:
                confirmed = self._confirmed(t, kwh, valid_at, reset=False)
                if confirmed is None:
                    return False
            else:
                # The estimate at the hour, if the register allows it
                estimate = anchor_kwh + base - anchor_base
                value = min(max(estimate, kwh), kwh + BAND_KWH)
        if confirmed is None:
            self._pending = None
        elif confirmed != (kwh, valid_at):
            # The register that waited is used, from the integral now
            kwh, valid_at = confirmed
            provisional = False
        self._register = kwh
        self._register_time = valid_at
        self._anchor = (kwh if value is None else value, base)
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
        self._anchor = (shown, self._total)
        self._shown = shown
        self._register = register
        self._register_time = register_time
        self._take_next_register = True

    def value(self, t: float) -> float | None:
        """Return the estimate at t, never below a value returned before.

        Only a new or reset meter, confirmed by a register from a later hour, takes it
        lower.
        """
        if self._anchor is None:
            return None
        anchor_kwh, anchor_base = self._anchor
        estimate = anchor_kwh + self._integral(t) - anchor_base
        if self._shown is None or estimate > self._shown:
            self._shown = estimate
        return self._shown
