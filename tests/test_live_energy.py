"""The live energy: the integrated power, anchored to the hourly register."""

from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from functools import partial
import math
from typing import Any
from unittest.mock import patch

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed,
    mock_restore_cache_with_extra_data,
)
from pytest_homeassistant.components.recorder.common import (
    async_wait_recording_done,
    do_adhoc_statistics,
    statistics_during_period,
)

from custom_components.amshan.const import (
    CONF_OPTIONS_LIVE_ENERGY_INTERVAL,
    CONF_OPTIONS_SCALE_FACTOR,
    DOMAIN,
)
from custom_components.amshan.live_energy import LiveEnergyEstimator
from custom_components.amshan.sensor import (
    LIVE_ENERGY_TYPES,
    SENSOR_TYPES,
    SIGNAL_AVAILABILITY,
    SIGNAL_MEASURE,
)
from homeassistant.components.recorder import Recorder, get_instance
from homeassistant.components.sensor import DOMAIN as SENSOR_DOMAIN
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import (
    CoreState,
    Event,
    EventStateChangedData,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.helpers import dispatcher, entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.setup import async_setup_component

from . import (
    AIDON_HOURLY,
    AIDON_WITHOUT_REGISTER,
    assert_no_errors,
    async_receive,
    async_setup_tcp_entry,
)

H = 1_765_368_000.0  # 2025-12-10 12:00 UTC, a whole hour
START = datetime(2026, 12, 10, 12, 0, 10, tzinfo=UTC)  # The sensor tests start here
LIVE_IMPORT = "sensor.aidon_active_energy_import_estimated"
LIVE_EXPORT = "sensor.aidon_active_energy_export_estimated"
REGISTER_IMPORT = "sensor.aidon_active_power_import_total"
REGISTER_EXPORT = "sensor.aidon_active_power_export_total"
LIVE_IMPORT_UNIQUE_ID = (
    "CEID-01JAMSHANTESTENTRY00000000-{'Aidon'}None-active_energy_import_estimated"
)


@pytest.fixture
def no_watchdog() -> Generator[None]:
    """Leave out the watchdog, for lists sent past the processor."""
    with patch("custom_components.amshan.sensor.NoDataWatchdog"):
        yield


async def async_setup_live(
    hass: HomeAssistant, options: dict[str, Any] | None = None
) -> MockConfigEntry:
    """Set up an entry that gets a list without the register, then the hourly list.

    This is the order of a Norwegian meter, which makes the live sensors enabled.
    """
    entry = await async_setup_tcp_entry(hass, options)
    await async_receive(hass, entry, AIDON_WITHOUT_REGISTER)
    await async_receive(hass, entry, AIDON_HOURLY)
    return entry


def send_measure(hass: HomeAssistant, entry: ConfigEntry, data: dict[str, Any]) -> None:
    """Send a list to the sensors of the entry, past the processor."""
    dispatcher.async_dispatcher_send(hass, SIGNAL_MEASURE.format(entry.entry_id), data)


def send_availability(
    hass: HomeAssistant,
    entry: ConfigEntry,
    available: bool,  # noqa: FBT001
) -> None:
    """Tell the sensors of the entry that data stopped or came again."""
    dispatcher.async_dispatcher_send(
        hass, SIGNAL_AVAILABILITY.format(entry.entry_id), available
    )


def enable_live_import(hass: HomeAssistant) -> None:
    """Enable the live import sensor before the entry is set up, as a user can."""
    er.async_get(hass).async_get_or_create(
        SENSOR_DOMAIN,
        DOMAIN,
        LIVE_IMPORT_UNIQUE_ID,
        suggested_object_id="aidon_active_energy_import_estimated",
    )


def feed(
    estimator: LiveEnergyEstimator,
    start: float,
    end: float,
    watts: float,
    registers: dict[float, float] | None = None,
) -> dict[float, bool]:
    """Add a constant power every 2 seconds, and the registers at their times.

    Everything comes in time order. A register at the time of a sample comes after
    it, as in a list with both. Return whether each register was used.
    """
    used = {}
    pending = sorted((registers or {}).items())

    def registers_until(t: float, *, inclusive: bool) -> None:
        while pending and (pending[0][0] <= t if inclusive else pending[0][0] < t):
            at, kwh = pending.pop(0)
            used[at] = estimator.add_register(at, kwh)

    t = start
    while t <= end:
        registers_until(t, inclusive=False)
        estimator.add_power(t, watts)
        registers_until(t, inclusive=True)
        t += 2
    registers_until(end, inclusive=True)
    return used


def test_no_value_before_the_first_register() -> None:
    """No value before the first register."""
    estimator = LiveEnergyEstimator()
    feed(estimator, H - 100, H - 2, 1000)
    assert estimator.value(H) is None


def test_the_register_is_valid_at_the_hour_it_comes_after() -> None:
    """The register is valid at the hour it comes after."""
    estimator = LiveEnergyEstimator()
    feed(estimator, H - 10, H + 10, 3600, {H + 10: 100.0})
    # Received 10 s into the hour, valid at the hour: the 10 s since are added
    assert estimator.value(H + 10) == pytest.approx(100.0 + 3600 * 10 / 3_600_000)


def test_the_energy_lands_in_the_hour_it_was_used() -> None:
    """The energy lands in the hour it was used."""
    estimator = LiveEnergyEstimator()
    feed(estimator, H - 10, H + 3600 - 2, 1000, {H + 10: 100.0})
    # Just before the next hour, the hour has its whole kWh (1000 W for an hour)
    assert estimator.value(H + 3600 - 1) == pytest.approx(100.0 + 1 - 1 / 3600)
    # The next register agrees, so it changes nothing
    feed(estimator, H + 3600, H + 3600 + 10, 1000, {H + 3600 + 10: 101.0})
    assert estimator.value(H + 3600 + 10) == pytest.approx(101.0 + 10 / 3600)


def test_an_estimate_below_the_register_is_corrected_up() -> None:
    """An estimate below the register is corrected up."""
    estimator = LiveEnergyEstimator()
    # The meter used more than the power showed
    registers = {H + 10: 100.0, H + 3600 + 10: 101.2}
    feed(estimator, H - 10, H + 3600 + 10, 1000, registers)
    assert estimator.value(H + 3600 + 10) == pytest.approx(101.2 + 10 / 3600)


def test_an_estimate_above_the_register_is_held_until_caught_up() -> None:
    """An estimate above the register is held until caught up."""
    estimator = LiveEnergyEstimator()
    feed(estimator, H - 10, H + 3600 + 8, 1000, {H + 10: 100.0})
    shown = estimator.value(H + 3600 + 9)
    assert shown is not None
    # The meter used less than the power showed: never down
    feed(estimator, H + 3600 + 10, H + 3600 + 10, 1000, {H + 3600 + 10: 100.9})
    assert estimator.value(H + 3600 + 10) == shown
    # 10 Wh above the register, as it allows, plus 1000 W passes the shown value
    # after about 324 s
    feed(estimator, H + 3600 + 12, H + 3600 + 400, 1000)
    assert estimator.value(H + 3600 + 400) == pytest.approx(100.91 + 400 / 3600)


@pytest.mark.parametrize(
    ("register", "anchor"),
    [
        # The estimate at the hour is 101.0: kept when the register allows it
        (100.995, 101.0),
        (101.0, 101.0),
        # Moved to the nearest value the register allows
        (100.98, 100.99),
        (101.004, 101.004),
    ],
)
def test_the_estimate_is_kept_within_the_step_of_the_register(
    register: float, anchor: float
) -> None:
    """The estimate is kept from the register to 10 Wh above it."""
    estimator = LiveEnergyEstimator()
    feed(estimator, H - 10, H + 3600 + 10, 1000, {H + 10: 100.0})
    estimator.add_register(H + 3600 + 10, register)
    # Nothing was shown before, so the value is not held above the anchor
    assert estimator.value(H + 3600 + 10) == pytest.approx(
        anchor + 10 / 3600, abs=0.0002
    )


def test_an_unchanged_register_is_used() -> None:
    """Without consumption the register stays, also with the estimate above it."""
    estimator = LiveEnergyEstimator()
    feed(estimator, H - 10, H + 7200 + 10, 4, {H + 10: 100.0, H + 3600 + 10: 100.0})
    used = feed(estimator, H + 7200 + 12, H + 7200 + 14, 4, {H + 7200 + 12: 100.0})
    assert used[H + 7200 + 12]


def test_the_hour_is_taken_on_the_line_between_two_samples() -> None:
    """The hour is taken on the line between two samples."""
    estimator = LiveEnergyEstimator()
    estimator.add_power(H - 4, 0)
    estimator.add_power(H + 4, 7200)
    estimator.add_register(H + 10, 100.0)
    # From the hour: the line from 3600 W to 7200 W over 4 s, then 7200 W held
    expected = 100.0 + ((3600 + 7200) / 2 * 4 + 7200 * 6) / 3_600_000
    assert estimator.value(H + 10) == pytest.approx(expected)


def test_a_gap_is_not_integrated() -> None:
    """A gap is not integrated."""
    estimator = LiveEnergyEstimator()
    estimator.add_power(H + 10, 3600)
    estimator.add_register(H + 10, 100.0)
    estimator.add_power(H + 610, 3600)
    # Nothing for the 600 s without data: the next register makes up for it
    assert estimator.value(H + 610) == pytest.approx(100.0)


def test_the_power_is_held_for_a_while_between_samples() -> None:
    """The power is held for a while between samples."""
    estimator = LiveEnergyEstimator()
    estimator.add_power(H + 10, 3600)
    estimator.add_register(H + 10, 100.0)
    # Read before the next sample: the last power is held, at most 30 s
    assert estimator.value(H + 20) == pytest.approx(100.0 + 3600 * 10 / 3_600_000)
    assert estimator.value(H + 100) == pytest.approx(100.0 + 3600 * 30 / 3_600_000)


def test_a_marked_gap_stops_the_integration() -> None:
    """A marked gap stops the integration."""
    estimator = LiveEnergyEstimator()
    estimator.add_power(H + 10, 3600)
    estimator.add_register(H + 10, 100.0)
    estimator.mark_gap()
    assert estimator.value(H + 20) == pytest.approx(100.0)


def test_a_register_that_rises_too_much_waits_for_the_next() -> None:
    """A register that rises too much waits for the next."""
    estimator = LiveEnergyEstimator()
    # 50 kWh more than 1 kWh integrated: not used alone
    used = feed(
        estimator, H - 10, H + 3600 + 10, 1000, {H + 10: 100.0, H + 3600 + 10: 151.0}
    )
    assert not used[H + 3600 + 10]
    assert estimator.value(H + 3600 + 10) == pytest.approx(101.0, abs=0.01)
    # The next register agrees with it, so both were right
    used = feed(estimator, H + 3600 + 12, H + 7200 + 10, 1000, {H + 7200 + 10: 152.0})
    assert used[H + 7200 + 10]
    assert estimator.value(H + 7200 + 10) == pytest.approx(152.0, abs=0.01)


def test_a_single_wrong_register_is_left_out() -> None:
    """A single wrong register is left out."""
    estimator = LiveEnergyEstimator()
    registers = {H + 10: 100.0, H + 3600 + 10: 151.0, H + 7200 + 10: 102.0}
    used = feed(estimator, H - 10, H + 7200 + 10, 1000, registers)
    assert not used[H + 3600 + 10]
    # The next register follows the first, not the wrong one
    assert used[H + 7200 + 10]
    assert estimator.value(H + 7200 + 10) == pytest.approx(102.0, abs=0.01)


def test_a_register_after_missing_data_is_taken() -> None:
    """The register rises more than the power showed when data was missing."""
    estimator = LiveEnergyEstimator()
    feed(estimator, H - 10, H + 600, 1000, {H + 10: 100.0})
    # Three hours without data, then a register 30 kWh higher
    used = feed(
        estimator,
        H + 3 * 3600 - 10,
        H + 3 * 3600 + 10,
        1000,
        {H + 3 * 3600 + 10: 130.0},
    )
    assert used[H + 3 * 3600 + 10]
    assert estimator.value(H + 3 * 3600 + 10) == pytest.approx(
        130.0 + 10 / 3600, abs=0.001
    )


def test_a_register_after_unavailable_is_taken() -> None:
    """The same when the connection was marked as unavailable."""
    estimator = LiveEnergyEstimator()
    feed(estimator, H - 10, H + 3600 - 2, 1000, {H + 10: 100.0})
    estimator.mark_gap()
    used = feed(estimator, H + 3600, H + 3600 + 10, 1000, {H + 3600 + 10: 110.0})
    assert used[H + 3600 + 10]


def test_a_repeated_register_does_not_confirm_a_jump() -> None:
    """The same register twice in an hour is no confirmation."""
    estimator = LiveEnergyEstimator()
    registers = {H + 10: 100.0, H + 3600 + 10: 151.0, H + 3600 + 20: 151.0}
    used = feed(estimator, H - 10, H + 3600 + 20, 1000, registers)
    assert not used[H + 3600 + 10]
    assert not used[H + 3600 + 20]


def test_a_register_without_recent_power_is_taken_after_a_gap() -> None:
    """A register that comes before the power after a gap is not held back."""
    estimator = LiveEnergyEstimator()
    feed(estimator, H - 10, H + 600, 1000, {H + 10: 100.0})
    # The power stopped at H + 600; the register comes before the next sample
    assert estimator.add_register(H + 3 * 3600 + 10, 130.0)


def test_a_clock_that_goes_back_is_a_gap() -> None:
    """A sample before the last one is a gap, and the next register is taken."""
    estimator = LiveEnergyEstimator()
    feed(estimator, H - 10, H + 100, 3600, {H + 10: 100.0})
    before = estimator.value(H + 100)
    estimator.add_power(H + 40, 3600)
    estimator.add_power(H + 42, 3600)
    # Nothing for the step back; the 2 s after it are real time
    assert estimator.value(H + 42) == pytest.approx(before + 3600 * 2 / 3_600_000)
    assert estimator.add_register(H + 42, 150.0)


def test_power_that_is_not_a_number_is_left_out() -> None:
    """NaN and infinity are left out."""
    estimator = LiveEnergyEstimator()
    feed(estimator, H - 10, H + 10, 3600, {H + 10: 100.0})
    estimator.add_power(H + 12, math.nan)
    estimator.add_power(H + 14, math.inf)
    assert not estimator.add_register(H + 16, math.nan)
    assert estimator.value(H + 12) == pytest.approx(100.0 + 3600 * 12 / 3_600_000)


def test_an_anchor_before_the_next_sample_is_moved_to_the_boundary() -> None:
    """A register between the hour and the first sample after it is anchored right."""
    estimator = LiveEnergyEstimator()
    estimator.add_power(H - 4, 0)
    estimator.add_register(H + 1, 100.0)
    estimator.add_power(H + 4, 7200)
    # From the hour: the line from 3600 W to 7200 W over 4 s
    expected = 100.0 + (3600 + 7200) / 2 * 4 / 3_600_000
    assert estimator.value(H + 4) == pytest.approx(expected)


def test_a_register_slightly_down_is_left_out() -> None:
    """A register slightly down is left out."""
    estimator = LiveEnergyEstimator()
    used = feed(
        estimator, H - 10, H + 3600 + 10, 0, {H + 10: 100.0, H + 3600 + 10: 99.0}
    )
    assert not used[H + 3600 + 10]
    assert estimator.value(H + 3600 + 10) == pytest.approx(100.0)


def test_a_new_meter_with_a_lower_register_is_followed_down() -> None:
    """A new meter with a lower register is followed down, when confirmed."""
    estimator = LiveEnergyEstimator()
    registers = {H + 10: 100.0, H + 3600 + 10: 5.0, H + 7200 + 10: 5.0}
    used = feed(estimator, H - 10, H + 7200 + 10, 0, registers)
    # Far below: a new or reset meter, once a register from a later hour agrees
    assert not used[H + 3600 + 10]
    assert used[H + 7200 + 10]
    assert estimator.value(H + 7200 + 10) == pytest.approx(5.0)


def test_a_single_low_register_is_no_new_meter() -> None:
    """One low register, and then the right one again, changes nothing."""
    estimator = LiveEnergyEstimator()
    registers = {H + 10: 100.0, H + 3600 + 10: 5.0, H + 7200 + 10: 100.0}
    used = feed(estimator, H - 10, H + 7200 + 10, 0, registers)
    assert not used[H + 3600 + 10]
    assert used[H + 7200 + 10]
    assert estimator.value(H + 7200 + 10) == pytest.approx(100.0)


def test_two_low_registers_that_the_power_does_not_join_are_no_new_meter() -> None:
    """Two low registers, the second risen more than the power allows, change nothing.

    Followed down, the value would come back up with the right register, and the
    statistics would count the way back up as use.
    """
    estimator = LiveEnergyEstimator()
    registers = {
        H + 10: 1000.0,
        H + 3600 + 10: 100.0,
        H + 7200 + 10: 800.0,
        H + 10800 + 10: 1000.0,
    }
    used = feed(estimator, H - 10, H + 10800 + 10, 0, registers)
    assert not used[H + 3600 + 10]
    assert not used[H + 7200 + 10]
    assert used[H + 10800 + 10]
    assert estimator.value(H + 10800 + 10) == pytest.approx(1000.0)


def test_a_low_register_not_joined_by_the_power_waits_in_place_of_the_first() -> None:
    """A new meter is followed once two of its registers agree with the power."""
    estimator = LiveEnergyEstimator()
    registers = {
        H + 10: 1000.0,
        H + 3600 + 10: 100.0,
        H + 7200 + 10: 800.0,
        H + 10800 + 10: 800.2,
    }
    used = feed(estimator, H - 10, H + 10800 + 10, 0, registers)
    assert used == {
        H + 10: True,
        H + 3600 + 10: False,
        H + 7200 + 10: False,
        H + 10800 + 10: True,
    }
    assert estimator.value(H + 10800 + 10) == pytest.approx(800.2)


def test_a_counter_near_zero_is_no_new_meter() -> None:
    """An unchanged register at 0 is no reset, also with the power above it."""
    estimator = LiveEnergyEstimator()
    feed(estimator, H - 10, H + 3600 - 2, 4, {H + 10: 0.0})
    shown = estimator.value(H + 3600 - 1)
    assert shown is not None
    assert shown > 0
    used = feed(estimator, H + 3600, H + 3600 + 10, 0, {H + 3600 + 10: 0.0})
    assert used[H + 3600 + 10]
    # Never down, so the statistics count nothing twice
    assert estimator.value(H + 3600 + 10) == shown


def test_a_restored_value_near_zero_is_no_new_meter() -> None:
    """A restored value a few Wh above a register of 0 is no reset."""
    estimator = LiveEnergyEstimator()
    # Restored without the register, as stored by a version without it
    estimator.restore(0.004)
    feed(estimator, H - 10, H + 3600 + 10, 0, {H + 10: 0.0, H + 3600 + 10: 0.0})
    assert estimator.value(H + 3600 + 10) == pytest.approx(0.004)


def test_an_unchanged_register_without_power_is_used() -> None:
    """Without consumption the register stays the same."""
    estimator = LiveEnergyEstimator()
    registers = {H + 10: 100.0, H + 3600 + 10: 100.0}
    used = feed(estimator, H - 10, H + 3600 + 10, 0, registers)
    assert used[H + 3600 + 10]
    assert estimator.value(H + 3600 + 10) == pytest.approx(100.0)


def test_a_new_meter_after_a_restart_is_followed_down() -> None:
    """A meter replaced while Home Assistant was down starts the value again."""
    estimator = LiveEnergyEstimator()
    estimator.restore(100.0)
    feed(estimator, H - 10, H + 3600 + 10, 0, {H + 10: 5.0, H + 3600 + 10: 5.0})
    assert estimator.value(H + 3600 + 10) == pytest.approx(5.0)


def test_after_a_restart_a_register_below_the_last_is_left_out() -> None:
    """The register from before the restart is restored, and checked against."""
    estimator = LiveEnergyEstimator()
    estimator.restore(100.5, register=100.0)
    used = feed(estimator, H - 10, H + 10, 0, {H + 10: 99.0})
    assert not used[H + 10]
    assert estimator.value(H + 10) == pytest.approx(100.5)


def test_after_a_restart_the_first_register_is_taken() -> None:
    """After a restart the first register is taken."""
    estimator = LiveEnergyEstimator()
    estimator.restore(100.0)
    assert estimator.value(H) == pytest.approx(100.0)
    # Home Assistant was down for long: the register is far above, and is used
    feed(estimator, H - 10, H + 10, 1000, {H + 10: 150.0})
    assert estimator.value(H + 10) == pytest.approx(150.0 + 10 / 3600)


@pytest.mark.usefixtures("mock_meter_connection")
async def test_live_energy_sensor_follows_the_power(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The sensor starts at the register and adds the power until the next."""
    freezer.move_to(START)
    entry = await async_setup_live(hass)
    register = float(hass.states.get(REGISTER_IMPORT).state)
    live = hass.states.get(LIVE_IMPORT)
    assert live is not None
    assert float(live.state) == pytest.approx(register, abs=0.001)

    # 3600 W for 10 minutes, a sample every 2 seconds
    for _ in range(300):
        freezer.tick(timedelta(seconds=2))
        send_measure(hass, entry, {"active_power_import": 3600})
    await hass.async_block_till_done()
    live = hass.states.get(LIVE_IMPORT)
    # Written every 60 s, and the last sample is a whole number of minutes in
    assert float(live.state) == pytest.approx(register + 0.6, abs=0.011)
    assert_no_errors(caplog)


@pytest.mark.usefixtures("mock_meter_connection")
async def test_live_energy_sensor_stops_while_unavailable(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Live energy sensor stops while unavailable."""
    freezer.move_to(START)
    entry = await async_setup_live(hass)
    register = float(hass.states.get(REGISTER_IMPORT).state)

    send_measure(hass, entry, {"active_power_import": 3600})
    send_availability(hass, entry, False)  # noqa: FBT003
    await hass.async_block_till_done()
    assert hass.states.get(LIVE_IMPORT).state == "unavailable"

    freezer.tick(timedelta(minutes=10))
    send_availability(hass, entry, True)  # noqa: FBT003
    send_measure(hass, entry, {"active_power_import": 3600})
    await hass.async_block_till_done()
    # Nothing was integrated while there was no data
    assert float(hass.states.get(LIVE_IMPORT).state) == pytest.approx(
        register, abs=0.002
    )


@pytest.mark.usefixtures("mock_meter_connection")
async def test_live_energy_sensor_checks_against_the_restored_register(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """After a restart, a register below the last one used is left out."""
    freezer.move_to(START)
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(LIVE_IMPORT, "44548.2"),
                {"shown": 44548.2, "register": 44548.0},
            )
        ],
    )
    enable_live_import(hass)
    entry = await async_setup_tcp_entry(hass)
    # The list that makes the entity has a register of 44547.043, below 44548.0
    await async_receive(hass, entry, AIDON_HOURLY)
    assert float(hass.states.get(LIVE_IMPORT).state) == pytest.approx(44548.2)
    entity = hass.data[SENSOR_DOMAIN].get_entity(LIVE_IMPORT)
    assert entity is not None
    # Kept for the next restart: the register used last, not the lower one
    assert entity.extra_restore_state_data.as_dict() == {
        "shown": 44548.2,
        "register": 44548.0,
        "register_time": None,
        "scale_factor": 1.0,
        "register_factor": 1.0,
    }


@pytest.mark.xfail(strict=True, reason="The entity is not added")
@pytest.mark.usefixtures("mock_meter_connection")
async def test_live_energy_sensor_starts_again_from_stored_data_that_is_no_dict(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Home Assistant stores a dict, but reads whatever JSON the file has."""
    freezer.move_to(START)
    # Far from the register, so that a value restored from it would show
    stored: Any = [99999.0]
    mock_restore_cache_with_extra_data(hass, [(State(LIVE_IMPORT, "99999.0"), stored)])
    enable_live_import(hass)
    entry = await async_setup_tcp_entry(hass)
    await async_receive(hass, entry, AIDON_HOURLY)
    register = float(hass.states.get(REGISTER_IMPORT).state)
    assert float(hass.states.get(LIVE_IMPORT).state) == pytest.approx(register)


@pytest.mark.usefixtures("mock_meter_connection")
async def test_live_energy_sensor_uses_the_list_it_was_made_from(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """The first list, with the register, reaches the new entity, also after a restart.

    Home Assistant adds the entity before the list is sent to the entities.
    """
    freezer.move_to(START)
    mock_restore_cache_with_extra_data(
        hass,
        [(State(LIVE_IMPORT, "44540.0"), {"shown": 44540.0, "register": 44540.0})],
    )
    enable_live_import(hass)
    entry = await async_setup_tcp_entry(hass)
    await async_receive(hass, entry, AIDON_HOURLY)
    register = float(hass.states.get(REGISTER_IMPORT).state)
    assert float(hass.states.get(LIVE_IMPORT).state) == pytest.approx(register)


@pytest.mark.usefixtures("mock_meter_connection", "no_watchdog")
async def test_live_energy_statistics_put_the_energy_before_the_hour(
    recorder_mock: Recorder, hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """The statistics have the energy in the five minutes it was used.

    The register sensor gets it in the period after the hour, when the register comes.
    """
    start = datetime(2026, 12, 8, 12, 58, 0, tzinfo=UTC)
    hour = start + timedelta(minutes=2)
    freezer.move_to(start)
    assert await async_setup_component(hass, "sensor", {})
    # Written every 10 s, so the last sample after the hour is in its five minutes
    entry = await async_setup_live(hass, {CONF_OPTIONS_LIVE_ENERGY_INTERVAL: 10})
    register = float(hass.states.get(REGISTER_IMPORT).state)

    # 3600 W from the start, a sample every 2 s, 0.12 kWh up to the hour
    for second in range(2, 141, 2):
        if second == 120:
            # The timer writes the value a second before the hour
            freezer.move_to(hour - timedelta(seconds=1))
            async_fire_time_changed(hass, hour - timedelta(seconds=1))
        freezer.move_to(start + timedelta(seconds=second))
        if second == 130:
            # The register for the hour comes 10 s after it, with the power
            send_measure(
                hass,
                entry,
                {
                    "active_power_import": 3600,
                    "active_power_import_total": round((register + 0.12) * 1000),
                },
            )
        else:
            send_measure(hass, entry, {"active_power_import": 3600})
    await hass.async_block_till_done()
    await async_wait_recording_done(hass)
    freezer.move_to(hour + timedelta(minutes=5, seconds=1))
    do_adhoc_statistics(hass, start=hour - timedelta(minutes=5))
    do_adhoc_statistics(hass, start=hour)
    await async_wait_recording_done(hass)

    stats = await get_instance(hass).async_add_executor_job(
        partial(
            statistics_during_period,
            hass,
            hour - timedelta(minutes=5),
            statistic_ids={LIVE_IMPORT, REGISTER_IMPORT},
            period="5minute",
            types={"sum"},
        )
    )
    live = [row["sum"] for row in stats[LIVE_IMPORT]]
    total = [row["sum"] for row in stats[REGISTER_IMPORT]]
    # Before the hour: the live sensor has the 0.12 kWh, but for the last second
    assert live[0] == pytest.approx(0.12, abs=0.0015)
    assert total[0] == pytest.approx(0.0)
    # After the hour: the register sensor gets the 0.12 kWh used before it
    assert total[1] == pytest.approx(0.12)
    assert live[1] - live[0] == pytest.approx(3600 * 20 / 3_600_000, abs=0.0015)


@pytest.mark.usefixtures("mock_meter_connection")
async def test_live_energy_sensor_is_enabled_without_the_register_in_each_list(
    hass: HomeAssistant,
) -> None:
    """A meter with the register in some lists only gets the live sensors enabled."""
    await async_setup_live(hass)
    entity = er.async_get(hass).async_get(LIVE_IMPORT)
    assert entity is not None
    assert entity.disabled_by is None
    assert hass.states.get(LIVE_IMPORT) is not None


@pytest.mark.usefixtures("mock_meter_connection")
async def test_live_energy_sensor_waits_for_a_list_without_the_register(
    hass: HomeAssistant,
) -> None:
    """A Norwegian meter set up as its hourly list comes gets the live sensors enabled.

    They are made from the next list without the register, not from the hourly list,
    which would make them disabled for good.
    """
    entry = await async_setup_tcp_entry(hass)
    await async_receive(hass, entry, AIDON_HOURLY)
    assert er.async_get(hass).async_get(LIVE_IMPORT) is None
    assert hass.states.get(REGISTER_IMPORT) is not None

    await async_receive(hass, entry, AIDON_WITHOUT_REGISTER)
    entity = er.async_get(hass).async_get(LIVE_IMPORT)
    assert entity is not None
    assert entity.disabled_by is None
    assert hass.states.get(LIVE_IMPORT) is not None


@pytest.mark.usefixtures("mock_meter_connection")
async def test_live_energy_sensor_is_disabled_with_the_register_in_each_list(
    hass: HomeAssistant,
) -> None:
    """A meter with the register in three long lists in a row gets it disabled.

    As P1 and Swedish meters, which have it in each list. The user can enable it.
    """
    entry = await async_setup_tcp_entry(hass)
    for _ in range(2):
        await async_receive(hass, entry, AIDON_HOURLY)
    assert er.async_get(hass).async_get(LIVE_IMPORT) is None

    await async_receive(hass, entry, AIDON_HOURLY)
    entity = er.async_get(hass).async_get(LIVE_IMPORT)
    assert entity is not None
    assert entity.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert hass.states.get(LIVE_IMPORT) is None


@pytest.mark.parametrize(
    ("options", "interval"),
    [
        ({}, 60),
        ({CONF_OPTIONS_LIVE_ENERGY_INTERVAL: 20}, 20),
        # A stored value that is not allowed is not used
        ({CONF_OPTIONS_LIVE_ENERGY_INTERVAL: 0}, 60),
        ({CONF_OPTIONS_LIVE_ENERGY_INTERVAL: "x"}, 60),
        ({CONF_OPTIONS_LIVE_ENERGY_INTERVAL: True}, 60),
    ],
)
@pytest.mark.usefixtures("mock_meter_connection")
async def test_live_energy_sensor_writes_at_the_interval_of_the_options(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    options: dict[str, Any],
    interval: int,
) -> None:
    """While the power comes, the value is written when the interval has passed."""
    start = datetime(2026, 12, 10, 12, 0, 10, tzinfo=UTC)
    freezer.move_to(start)
    entry = await async_setup_live(hass, options)
    register = hass.states.get(LIVE_IMPORT).state

    def power_after(seconds: int) -> str:
        freezer.move_to(start + timedelta(seconds=seconds))
        send_measure(hass, entry, {"active_power_import": 3600})
        return hass.states.get(LIVE_IMPORT).state

    for seconds in range(2, interval, 2):
        assert power_after(seconds) == register
    assert float(power_after(interval)) > float(register)


def test_the_register_is_valid_at_the_hour_when_it_comes_soon_after() -> None:
    """The time of the register is the hour it is valid for."""
    estimator = LiveEnergyEstimator()
    feed(estimator, H - 10, H + 20, 3600.0, {H + 10: 100.0})
    assert estimator.register == 100.0
    assert estimator.register_time == H


def test_a_late_register_is_valid_when_it_comes() -> None:
    """A register long after the hour is taken as valid when it came."""
    estimator = LiveEnergyEstimator()
    feed(estimator, H + 590, H + 620, 3600.0, {H + 600: 100.0})
    assert estimator.register_time == H + 600


@pytest.mark.parametrize(
    ("after_hour", "register_time", "added_kwh"),
    [
        # At the limit, valid at the hour: the energy since the hour is added
        (120, H, 3600 * 120 / 3_600_000),
        # Just past it, valid when it came: nothing is added
        (122, H + 122, 0.0),
    ],
)
def test_the_register_is_valid_at_the_hour_up_to_two_minutes_after(
    after_hour: int, register_time: float, added_kwh: float
) -> None:
    """A register up to two minutes after the hour is valid at the hour.

    A meter clock that is behind, or a slow path, gives a register later in the
    hour; after two minutes it is taken as valid when it came.
    """
    estimator = LiveEnergyEstimator()
    t = H + after_hour
    feed(estimator, H - 10, t, 3600.0, {t: 100.0})
    assert estimator.register_time == register_time
    assert estimator.value(t) == pytest.approx(100.0 + added_kwh)


def test_a_register_before_the_hour_is_valid_when_it_came() -> None:
    """A register that comes just before the hour is valid when it came.

    A meter clock that is ahead can send the hourly list before the hour of Home
    Assistant. The energy until the hour then lands in the hour before.
    """
    estimator = LiveEnergyEstimator()
    feed(estimator, H - 20, H, 3600.0, {H - 6: 100.0})
    assert estimator.register_time == H - 6
    assert estimator.value(H) == pytest.approx(100.0 + 3600 * 6 / 3_600_000)


def test_registers_before_the_hour_are_used_each_hour() -> None:
    """A meter clock that is ahead sends each hourly list before the hour.

    Each register is used, none is taken as a repeat or a jump.
    """
    estimator = LiveEnergyEstimator()
    used = feed(
        estimator,
        H - 20,
        H + 2 * 3600,
        1000.0,
        {H - 6: 100.0, H + 3600 - 6: 101.0, H + 2 * 3600 - 6: 102.0},
    )
    assert used == {H - 6: True, H + 3600 - 6: True, H + 2 * 3600 - 6: True}
    assert estimator.register_time == H + 2 * 3600 - 6
    # The register, and the 6 s since it came
    assert estimator.value(H + 2 * 3600) == pytest.approx(102.0 + 1000 * 6 / 3_600_000)


def test_registers_are_used_over_the_change_from_daylight_saving_time() -> None:
    """The hours are hours of UTC, also when the local clock goes back.

    On 25 October 2026 Norway goes from UTC+2 to UTC+1 at 01:00 UTC, so 00:00 and
    01:00 UTC are both 02:00 local time.
    """
    hour = datetime(2026, 10, 25, 0, tzinfo=UTC).timestamp()
    estimator = LiveEnergyEstimator()
    registers = {hour + n * 3600 + 10: 100.0 + n for n in range(3)}
    used = feed(estimator, hour - 10, hour + 2 * 3600 + 10, 1000.0, registers)
    assert used == dict.fromkeys(registers, True)
    assert estimator.register_time == hour + 2 * 3600
    assert estimator.value(hour + 2 * 3600 + 10) == pytest.approx(102.0 + 10 / 3600)


def test_an_hourly_list_that_comes_twice_is_valid_at_the_hour() -> None:
    """The same hourly list twice is still valid at the hour, not as from P1."""
    estimator = LiveEnergyEstimator()
    feed(estimator, H - 10, H + 20, 3600.0, {H + 10: 100.0, H + 12: 100.0})
    assert estimator.register_time == H
    assert estimator.value(H + 20) == pytest.approx(100.0 + 3600 * 20 / 3_600_000)


def test_registers_in_every_list_are_valid_when_they_come() -> None:
    """A register in every list, as from P1, already has the energy since the hour.

    The live sensors are disabled for such meters, but users can enable them.
    """
    estimator = LiveEnergyEstimator()
    start = H - 100

    def register(t: float) -> float:
        return 100.0 + 3600 * (t - start) / 3_600_000

    times = [start + 10 * n for n in range(23)]  # every 10 s, to H + 120
    feed(estimator, start, H + 120, 3600.0, {t: register(t) for t in times})
    assert estimator.value(H + 120) <= register(H + 120) + 0.01


@pytest.mark.parametrize(
    ("before", "after"),
    [
        # Higher
        (1.0, 2.0),
        # Lower by less than a reset: left out if the old value were restored
        (1.0, 0.95),
        # Lower by more than a reset: waits if the old value were restored
        (2.0, 1.0),
    ],
)
@pytest.mark.usefixtures("mock_meter_connection")
async def test_live_energy_follows_the_register_after_a_new_scale_factor(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, before: float, after: float
) -> None:
    """With a new scale factor, the live energy follows the register at once.

    The register sensor jumps to the new scale; the live sensor should not keep the
    old scale until a later hour confirms the new.
    """
    freezer.move_to(START)
    entry = await async_setup_live(hass, {CONF_OPTIONS_SCALE_FACTOR: before})
    hass.config_entries.async_update_entry(
        entry, options={CONF_OPTIONS_SCALE_FACTOR: after}
    )
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    freezer.move_to(datetime(2026, 12, 10, 13, 0, 10, tzinfo=UTC))
    await async_receive(hass, entry, AIDON_HOURLY)

    register = float(hass.states.get(REGISTER_IMPORT).state)
    assert float(hass.states.get(LIVE_IMPORT).state) == pytest.approx(
        register, abs=0.001
    )


def test_the_time_of_the_register_is_restored() -> None:
    """After a restart, the register and its time are as before."""
    estimator = LiveEnergyEstimator()
    estimator.restore(100.2, 100.0, H)
    assert estimator.register == 100.0
    assert estimator.register_time == H


@pytest.mark.usefixtures("mock_meter_connection")
async def test_live_energy_sensor_shows_the_last_reading(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """The attributes show the reading the value is anchored to, and its time."""
    freezer.move_to(START)
    await async_setup_live(hass)
    register = float(hass.states.get(REGISTER_IMPORT).state)
    attributes = hass.states.get(LIVE_IMPORT).attributes
    assert attributes["last_reading"] == pytest.approx(register, abs=0.0005)
    assert attributes["last_reading_time"] == datetime(2026, 12, 10, 12, tzinfo=UTC)
    entity = hass.data[SENSOR_DOMAIN].get_entity(LIVE_IMPORT)
    assert entity is not None
    assert entity.extra_restore_state_data.as_dict()["register_time"] == (
        datetime(2026, 12, 10, 12, tzinfo=UTC).timestamp()
    )


@pytest.mark.usefixtures("mock_meter_connection")
async def test_live_energy_sensor_shows_the_restored_reading(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """After a restart, the attributes show the reading from before it."""
    freezer.move_to(datetime(2026, 12, 10, 12, 30, tzinfo=UTC))
    reading_time = datetime(2026, 12, 10, 12, tzinfo=UTC)
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(LIVE_IMPORT, "44548.2"),
                {
                    "shown": 44548.2,
                    "register": 44548.0,
                    "register_time": reading_time.timestamp(),
                },
            )
        ],
    )
    entry = await async_setup_tcp_entry(hass)
    await async_receive(hass, entry, AIDON_WITHOUT_REGISTER)
    attributes = hass.states.get(LIVE_IMPORT).attributes
    assert attributes["last_reading"] == 44548.0
    assert attributes["last_reading_time"] == reading_time


@pytest.mark.parametrize(
    "extra",
    [
        {"shown": math.nan, "register": 44548.0, "register_time": 0.0},
        {"shown": True, "register": 44548.0},
        {"shown": 44548.2, "register": math.inf},
        {"shown": 44548.2, "register": 44548.0, "register_time": math.nan},
        {"shown": 44548.2, "register": 44548.0, "register_time": 1e20},
    ],
)
@pytest.mark.usefixtures("mock_meter_connection")
async def test_live_energy_sensor_leaves_out_restored_data_that_is_not_valid(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
    extra: dict[str, Any],
) -> None:
    """Values that are not finite numbers, or no time, are not restored.

    The value goes on from the next register, and writing the state does not fail.
    """
    freezer.move_to(START)
    mock_restore_cache_with_extra_data(hass, [(State(LIVE_IMPORT, "44548.2"), extra)])
    entry = await async_setup_tcp_entry(hass)
    await async_receive(hass, entry, AIDON_WITHOUT_REGISTER)
    await async_receive(hass, entry, AIDON_HOURLY)
    state = hass.states.get(LIVE_IMPORT)
    assert math.isfinite(float(state.state))
    assert_no_errors(caplog)


@pytest.mark.usefixtures("mock_meter_connection")
async def test_live_energy_sensor_shows_the_restored_value_at_once(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """After a restart, the restored value is the first state, not unknown.

    The entity is made from the first long list. Its first state is written when it
    is added, before the list reaches it.
    """
    freezer.move_to(datetime(2026, 12, 10, 12, 30, tzinfo=UTC))
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(LIVE_IMPORT, "44548.2"),
                {"shown": 44548.2, "register": 44548.0, "register_time": None},
            )
        ],
    )
    written: list[str] = []

    @callback
    def on_state(event: Event[EventStateChangedData]) -> None:
        if (new_state := event.data["new_state"]) is not None:
            written.append(new_state.state)

    async_track_state_change_event(hass, LIVE_IMPORT, on_state)
    entry = await async_setup_tcp_entry(hass)
    await async_receive(hass, entry, AIDON_WITHOUT_REGISTER)
    assert written
    assert written[0] == "44548.2"
    assert "unknown" not in written


def test_registers_without_power_are_used() -> None:
    """With no power at all, there is nothing to check the register against."""
    estimator = LiveEnergyEstimator()
    used = [
        estimator.add_register(H + hour * 3600 + 10, 100.0 + 3 * hour)
        for hour in range(4)
    ]
    assert used == [True, True, True, True]


def test_registers_that_rise_while_the_power_is_zero_are_followed() -> None:
    """A register that keeps rising is followed, even if the power says otherwise.

    Each rise is more than the power allows, so it waits for the next register to
    confirm it, and the sensor follows an hour behind instead of standing still.
    """
    estimator = LiveEnergyEstimator()
    registers = {H + hour * 3600 + 10: 100.0 + hour for hour in range(5)}
    used = feed(estimator, H, H + 4 * 3600 + 20, 0.0, registers)
    assert list(used.values()) == [True, False, True, True, True]
    assert estimator.register == 103.0
    assert estimator.value(H + 4 * 3600 + 20) == pytest.approx(103.0)


def test_live_energy_types_follow_sensors_of_the_same_direction() -> None:
    """Each live sensor follows the power and the register of its own direction."""
    for key, description in LIVE_ENERGY_TYPES.items():
        direction = key.split("_")[2]
        assert description.power_key == f"active_power_{direction}"
        assert description.register_key == f"active_power_{direction}_total"
        assert description.power_key in SENSOR_TYPES
        assert description.register_key in SENSOR_TYPES


@pytest.mark.usefixtures("mock_meter_connection")
async def test_live_energy_integrates_the_scaled_power(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """The power is scaled as its sensor, so it adds up to the scaled register."""
    freezer.move_to(START)
    entry = await async_setup_live(hass, {CONF_OPTIONS_SCALE_FACTOR: 10.0})
    register = float(hass.states.get(REGISTER_IMPORT).state)

    # 360 W, 3600 W after the scale factor, for 10 minutes
    for _ in range(300):
        freezer.tick(timedelta(seconds=2))
        send_measure(hass, entry, {"active_power_import": 360})
    await hass.async_block_till_done()

    assert float(hass.states.get(LIVE_IMPORT).state) == pytest.approx(
        register + 0.6, abs=0.011
    )


@pytest.mark.usefixtures("mock_meter_connection")
async def test_live_energy_export_follows_the_power_exported(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """The export sensor adds the power exported, and the import sensor does not."""
    freezer.move_to(START)
    entry = await async_setup_live(hass)
    import_register = float(hass.states.get(REGISTER_IMPORT).state)
    export_register = float(hass.states.get(REGISTER_EXPORT).state)

    for _ in range(300):
        freezer.tick(timedelta(seconds=2))
        send_measure(
            hass, entry, {"active_power_import": 0, "active_power_export": 3600}
        )
    await hass.async_block_till_done()

    assert float(hass.states.get(LIVE_EXPORT).state) == pytest.approx(
        export_register + 0.6, abs=0.011
    )
    assert float(hass.states.get(LIVE_IMPORT).state) == pytest.approx(
        import_register, abs=0.001
    )


@pytest.mark.usefixtures("mock_meter_connection")
async def test_live_energy_sensor_is_not_written_for_a_register_not_used(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """A register that is left out does not write the value before the interval."""
    freezer.move_to(START)
    entry = await async_setup_live(hass)
    register_wh = float(hass.states.get(REGISTER_IMPORT).state) * 1000
    freezer.tick(timedelta(seconds=2))
    send_measure(hass, entry, {"active_power_import": 3600})
    before = hass.states.get(LIVE_IMPORT)

    # Lower than the last register, but no reset: left out
    freezer.tick(timedelta(seconds=2))
    send_measure(
        hass,
        entry,
        {"active_power_import": 3600, "active_power_import_total": register_wh - 5},
    )
    await hass.async_block_till_done()

    after = hass.states.get(LIVE_IMPORT)
    assert after.last_updated == before.last_updated
    assert after.state == before.state


@pytest.mark.usefixtures("mock_meter_connection", "no_watchdog")
async def test_live_energy_sensor_is_not_written_by_the_timer_while_unavailable(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """The value before the end of five minutes is not written without data."""
    freezer.move_to(START)
    # Data stops below, and the watchdog would report it again
    entry = await async_setup_live(hass)
    send_availability(hass, entry, False)  # noqa: FBT003
    await hass.async_block_till_done()
    # Home Assistant updates the time in the same state object
    reported = hass.states.get(LIVE_IMPORT).last_reported

    at = datetime(2026, 12, 10, 12, 4, 59, tzinfo=UTC)
    freezer.move_to(at)
    async_fire_time_changed(hass, at)
    await hass.async_block_till_done()

    # The same state written again would only change the time it was reported
    assert hass.states.get(LIVE_IMPORT).last_reported == reported
    assert hass.states.get(LIVE_IMPORT).state == "unavailable"


def test_a_wrong_register_on_each_side_of_the_hour_is_no_reset() -> None:
    """The same wrong register just before and just after the hour is not confirmed.

    A reset is confirmed by a register from a later hour, not by a copy seconds later.
    """
    estimator = LiveEnergyEstimator()
    feed(
        estimator,
        H - 10,
        H + 3610,
        1000.0,
        {H + 10: 100.0, H + 3598: 5.0, H + 3604: 5.0},
    )
    assert estimator.register == 100.0
    assert estimator.value(H + 3610) > 100.0


def test_the_rise_of_a_register_is_checked_up_to_its_hour() -> None:
    """The power after the hour is not counted when the register is valid at it."""
    estimator = LiveEnergyEstimator()
    feed(estimator, H - 10, H + 3598, 0.0, {H + 10: 100.0})
    # 18 kW after the hour gives 0.6 kWh until the register comes, which would make
    # a rise of 1.5 kWh in an hour without power look plausible
    used = feed(estimator, H + 3600, H + 3720, 18000.0, {H + 3720: 101.5})
    assert used == {H + 3720: False}


def test_the_power_before_the_register_came_is_after_the_hour() -> None:
    """With the first sample after the hour, the energy since it is counted."""
    estimator = LiveEnergyEstimator()
    feed(estimator, H + 5, H + 40, 7200.0, {H + 30: 100.0})
    assert estimator.register_time == H
    assert estimator.value(H + 40) == pytest.approx(100.0 + 7200 * 35 / 3_600_000)


@pytest.mark.xfail(
    strict=True,
    reason="Three registers within FREQUENT_REGISTER are taken as from a meter that "
    "sends it in every list",
)
def test_an_hourly_list_that_comes_three_times_is_valid_at_the_hour() -> None:
    """The same hourly list three times is still valid at the hour."""
    estimator = LiveEnergyEstimator()
    feed(
        estimator, H - 10, H + 30, 12000.0, {H + 2: 100.0, H + 4: 100.0, H + 20: 100.0}
    )
    assert estimator.register_time == H


def test_a_new_meter_that_sends_the_register_in_every_list_is_followed_down() -> None:
    """With a register every 10 s, a new meter is followed in the next hour."""
    estimator = LiveEnergyEstimator()
    registers = {H + s: 5000.0 for s in range(10, 600, 10)}
    registers |= {H + s: 3000.0 + (s - 600) / 3600 for s in range(600, 7200, 10)}
    used = feed(estimator, H, H + 7200, 3600.0, registers)
    followed = [t for t in sorted(used) if t >= H + 600 and used[t]]
    # Confirmed by the first register both in a later hour and half an hour after
    assert followed[0] == H + 3600
    assert estimator.value(H + 7200) < 3002


@pytest.mark.usefixtures("mock_meter_connection")
async def test_live_energy_sensor_keeps_the_energy_since_the_last_write_on_reload(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """The value stored when the entry is reloaded has the power up to then."""
    freezer.move_to(START)
    entry = await async_setup_live(hass)
    register = float(hass.states.get(LIVE_IMPORT).state)

    # 3600 W for 30 s, within the interval, so the value is not written
    for _ in range(15):
        freezer.tick(timedelta(seconds=2))
        send_measure(hass, entry, {"active_power_import": 3600})
    assert float(hass.states.get(LIVE_IMPORT).state) == pytest.approx(register)

    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await async_receive(hass, entry, AIDON_WITHOUT_REGISTER)

    assert float(hass.states.get(LIVE_IMPORT).state) == pytest.approx(
        register + 0.03, abs=0.002
    )


@pytest.mark.usefixtures("mock_meter_connection")
async def test_live_energy_sensor_is_not_written_while_home_assistant_stops(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """After the states are stored at stop, no higher value reaches the recorder."""
    freezer.move_to(START)
    entry = await async_setup_live(hass)
    hass.set_state(CoreState.stopping)
    reported = hass.states.get(LIVE_IMPORT).last_reported

    for _ in range(40):
        freezer.tick(timedelta(seconds=2))
        send_measure(hass, entry, {"active_power_import": 3600})
    await hass.async_block_till_done()

    assert hass.states.get(LIVE_IMPORT).last_reported == reported
    hass.set_state(CoreState.running)


@pytest.mark.usefixtures("mock_meter_connection", "no_watchdog")
async def test_live_energy_sensor_warns_when_no_register_is_used_for_hours(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A sensor that has used no register for three hours says so, once."""
    freezer.move_to(START)
    # Lists without power follow, and the watchdog would see no data
    entry = await async_setup_live(hass)
    register_wh = float(hass.states.get(REGISTER_IMPORT).state) * 1000

    def register_at(hour: int, wh: float) -> None:
        freezer.move_to(datetime(2026, 12, 10, hour, 0, 10, tzinfo=UTC))
        send_measure(hass, entry, {"active_power_import_total": wh})

    # Lower than the last, but no reset: left out each hour
    for hour in (13, 14):
        register_at(hour, register_wh - 5)
    assert "No reading used" not in caplog.text
    assert "Readings used again" not in caplog.text
    # Three hours after the register used at setup
    register_at(15, register_wh - 5)
    assert caplog.text.count("No reading used") == 1
    register_at(16, register_wh - 5)
    assert caplog.text.count("No reading used") == 1

    register_at(17, register_wh + 1000)
    assert "Readings used again" in caplog.text

    # Warned again when registers are left out once more
    for hour in (18, 19):
        register_at(hour, register_wh + 995)
    assert caplog.text.count("No reading used") == 1
    register_at(20, register_wh + 995)
    assert caplog.text.count("No reading used") == 2


@pytest.mark.usefixtures("mock_meter_connection", "no_watchdog")
async def test_live_energy_sensor_warns_when_registers_stop_coming(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """With power but no register for three hours, the sensor says so, once."""
    freezer.move_to(START)
    entry = await async_setup_live(hass)

    # Before each five minutes, from 12:04:59 to 15:14:59
    for period in range(39):
        at = datetime(2026, 12, 10, 12, 4, 59, tzinfo=UTC) + timedelta(
            minutes=5 * period
        )
        freezer.move_to(at - timedelta(seconds=1))
        send_measure(hass, entry, {"active_power_import": 1000})
        freezer.move_to(at)
        async_fire_time_changed(hass, at)
        await hass.async_block_till_done()
        # Three hours after the register at 12:00:10: first at 15:04:59
        if at < START + timedelta(hours=3):
            assert "No reading used" not in caplog.text
        else:
            assert f"No reading used for {LIVE_IMPORT} " in caplog.text
    # Once for each of the sensors, import and export
    for entity_id in (LIVE_IMPORT, LIVE_EXPORT):
        assert caplog.text.count(f"No reading used for {entity_id} ") == 1


def test_a_wrong_register_below_the_one_that_waits_does_not_confirm_it() -> None:
    """Two different wrong low registers do not confirm a reset."""
    estimator = LiveEnergyEstimator()
    registers = {H + 10: 1000.0, H + 600: 400.0, H + 5410: 300.0}
    feed(estimator, H - 10, H + 5420, 1000.0, registers)
    assert estimator.register == 1000.0
    assert estimator.value(H + 5420) > 1000.0


def test_a_wrong_register_in_the_next_hour_within_half_an_hour_is_no_reset() -> None:
    """A copy in a later hour, but less than half an hour after, does not confirm."""
    estimator = LiveEnergyEstimator()
    registers = {H + 10: 1000.0, H + 3000: 5.0, H + 3700: 5.0}
    feed(estimator, H - 10, H + 3710, 1000.0, registers)
    assert estimator.register == 1000.0


def test_a_low_register_that_waits_does_not_confirm_a_high_one() -> None:
    """A wrong low register, then a wrong high one, does not take the high one.

    The low one waits as a reset, the high one as a rise: they do not confirm
    each other.
    """
    estimator = LiveEnergyEstimator()
    registers = {H + 10: 1001.0, H + 3610: 0.0, H + 7210: 1500.0}
    used = feed(estimator, H - 10, H + 7220, 1000.0, registers)
    assert used[H + 7210] is False
    assert estimator.register == 1001.0


def test_a_wrong_high_register_does_not_take_the_place_of_the_one_it_confirms() -> None:
    """With power that is wrong, a wrong high register confirms the one that waits.

    The one that waited is used, not the wrong one, which waits in turn and is left
    out when the next is below it.
    """
    estimator = LiveEnergyEstimator()
    registers = {H + 10: 100.0, H + 3610: 101.0, H + 7210: 150.0}
    used = feed(estimator, H, H + 7220, 0.0, registers)
    # 101 is used, as 150 confirms it, but not 150
    assert used[H + 7210]
    assert estimator.register == 101.0
    # Valid at the hour it came in, not at the hour of the one that confirmed it
    assert estimator.register_time == H + 3600
    assert estimator.value(H + 7220) < 150.0

    # The next is below 150, which is left out, and the register is followed on
    used = feed(
        estimator, H + 7222, H + 14420, 0.0, {H + 10810: 102.0, H + 14410: 103.0}
    )
    assert used == {H + 10810: False, H + 14410: True}
    assert estimator.register == 102.0


def test_a_register_valid_when_it_comes_is_not_moved_to_the_hour() -> None:
    """A register that comes often, just after the hour, is anchored when it came.

    The next sample crosses the hour, but the register was not taken at the hour,
    so its anchor stays where it was taken.
    """
    estimator = LiveEnergyEstimator()
    feed(estimator, H - 30, H - 2, 3600.0, {H - 20: 100.0, H - 10: 100.01})
    assert estimator.add_register(H + 1, 100.02)
    assert estimator.register_time == H + 1
    shown = estimator.value(H + 1)
    assert shown is not None
    estimator.add_power(H + 2, 3600.0)
    # 1 s of 3600 W since the register came, not 2 s since the hour
    assert estimator.value(H + 2) == pytest.approx(shown + 0.001)


def test_a_register_before_a_gap_over_the_hour_counts_from_after_the_gap() -> None:
    """A register taken at the hour before the next sample, which comes after a gap.

    Nothing is integrated over the gap, so the anchor is moved to the integral of
    the sample after it, and the power held before the hour is not counted.
    """
    estimator = LiveEnergyEstimator()
    estimator.add_power(H - 5, 3600.0)
    assert estimator.add_register(H + 1, 100.0)
    estimator.add_power(H + 60, 3600.0)
    estimator.add_power(H + 62, 3600.0)
    # From the sample after the gap: 2 s of 3600 W
    assert estimator.value(H + 62) == pytest.approx(100.002)


def test_a_register_after_a_gap_within_the_hour_counts_from_after_the_gap() -> None:
    """A register at the hour after a gap since the hour counts from the gap.

    The energy from the hour to the first sample after the gap is not known, so it
    is left out.
    """
    estimator = LiveEnergyEstimator()
    estimator.add_power(H + 10, 3600.0)
    estimator.add_power(H + 60, 3600.0)
    assert estimator.add_register(H + 70, 100.0)
    estimator.add_power(H + 80, 3600.0)
    # From the sample after the gap: 20 s of 3600 W
    assert estimator.value(H + 80) == pytest.approx(100.02)


def high_power_registers(estimator: LiveEnergyEstimator) -> dict[float, bool]:
    """Feed 10 kW for two hours, with a register at each hour.

    The first two follow the power. The third rises 25 kWh, more than twice the 10 kWh
    the power gives in an hour, with the margin.
    """
    return feed(
        estimator,
        H - 10,
        H + 7220,
        10_000.0,
        {H + 10: 100.0, H + 3610: 110.0, H + 7210: 135.0},
    )


def test_a_rise_more_than_the_power_since_the_last_register_waits() -> None:
    """The rise is checked against the energy since the last register only."""
    estimator = LiveEnergyEstimator()
    used = high_power_registers(estimator)
    assert used == {H + 10: True, H + 3610: True, H + 7210: False}
    assert estimator.register == 110.0


def test_a_register_that_waits_is_used_and_the_next_waits_in_its_place() -> None:
    """The register after the one that waits rises 25 kWh again, as the power does not.

    The one that waited is used, and the later one waits in its place, as the rise
    between them is checked against the energy between them.
    """
    estimator = LiveEnergyEstimator()
    high_power_registers(estimator)
    used = feed(estimator, H + 7222, H + 10820, 10_000.0, {H + 10810: 160.0})
    assert used[H + 10810]
    assert estimator.register == 135.0


def test_a_register_that_rises_as_the_power_from_the_one_that_waits_is_used() -> None:
    """The register after the one that waits rises 20 kWh from it, and 45 from the last.

    The rise from the one that waits is what the power gives with the margin, so it
    confirms that one and is used, though the rise from the last one used is more
    than the power since then.
    """
    estimator = LiveEnergyEstimator()
    high_power_registers(estimator)
    used = feed(estimator, H + 7222, H + 10820, 10_000.0, {H + 10810: 155.0})
    assert used[H + 10810]
    assert estimator.register == 155.0


def test_a_small_drop_of_a_counter_is_no_reset() -> None:
    """A register 0.8 kWh down is no reset, though it is 16 % below the last.

    Both limits must hold, so it is left out, as is the next, which would confirm
    it as a reset.
    """
    estimator = LiveEnergyEstimator()
    registers = {H + 10: 5.0, H + 3610: 4.2, H + 7210: 4.3}
    used = feed(estimator, H, H + 7220, 0.0, registers)
    assert used == {H + 10: True, H + 3610: False, H + 7210: False}
    assert estimator.register == 5.0


def test_a_drop_of_a_small_share_of_a_counter_is_no_reset() -> None:
    """A register 2 kWh down is no reset, though more than 1 kWh, as it is 0.2 %.

    It is left out, as is the next, which would confirm it as a reset.
    """
    estimator = LiveEnergyEstimator()
    registers = {H + 10: 1000.0, H + 3610: 998.0, H + 7210: 998.1}
    used = feed(estimator, H, H + 7220, 0.0, registers)
    assert used == {H + 10: True, H + 3610: False, H + 7210: False}
    assert estimator.register == 1000.0


@pytest.mark.parametrize(
    ("seconds", "samples", "warnings"),
    [
        # Ten gaps in a row after the list at setup, said once
        (60, 10, 1),
        # Two gaps in a row
        (60, 2, 0),
        # Three gaps in a row
        (60, 3, 1),
        # Not further apart than it is integrated over
        (30, 10, 0),
        (10, 10, 0),
    ],
)
@pytest.mark.usefixtures("mock_meter_connection", "no_watchdog")
async def test_live_energy_sensor_warns_when_the_power_comes_too_seldom(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
    seconds: int,
    samples: int,
    warnings: int,
) -> None:
    """Power further apart than the sensor integrates over is said once.

    Between the hourly registers the sensor then does not follow the use.
    """
    freezer.move_to(START)
    entry = await async_setup_live(hass)
    for n in range(samples):
        freezer.move_to(START + timedelta(seconds=seconds * (n + 1)))
        send_measure(hass, entry, {"active_power_import": 1000})
    await hass.async_block_till_done()
    assert caplog.text.count(f"Power for {LIVE_IMPORT} comes") == warnings


@pytest.mark.usefixtures("mock_meter_connection", "no_watchdog")
async def test_live_energy_sensor_does_not_warn_after_one_gap_in_the_power(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Power missing for a while, then coming as before, is no reason to warn."""
    freezer.move_to(START)
    entry = await async_setup_live(hass)
    # Gaps, but with power as before between them, not three in a row
    times = [10, 20, 30, 300, 310, 320, 330, 900, 910, 920, 1500, 1510, 2100, 2110]
    for seconds in times:
        freezer.move_to(START + timedelta(seconds=seconds))
        send_measure(hass, entry, {"active_power_import": 1000})
    await hass.async_block_till_done()
    assert "comes only every" not in caplog.text


@pytest.mark.usefixtures("mock_meter_connection")
async def test_a_known_live_sensor_does_not_make_the_other_from_the_hourly_list(
    hass: HomeAssistant,
) -> None:
    """Whether a live sensor is made, and enabled, is decided for each of them.

    The import sensor Home Assistant already has is made at once. The export sensor
    it does not have waits for a list without its register.
    """
    enable_live_import(hass)
    entry = await async_setup_tcp_entry(hass)
    await async_receive(hass, entry, AIDON_HOURLY)
    assert hass.states.get(REGISTER_EXPORT) is not None
    assert hass.states.get(LIVE_IMPORT) is not None
    assert er.async_get(hass).async_get(LIVE_EXPORT) is None

    await async_receive(hass, entry, AIDON_WITHOUT_REGISTER)
    entity = er.async_get(hass).async_get(LIVE_EXPORT)
    assert entity is not None
    assert entity.disabled_by is None


@pytest.mark.usefixtures("mock_meter_connection", "no_watchdog")
async def test_live_energy_sensor_warns_when_no_register_comes_after_start(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """With power but no register at all for three hours from start, it says so."""
    freezer.move_to(START)
    entry = await async_setup_tcp_entry(hass)
    await async_receive(hass, entry, AIDON_WITHOUT_REGISTER)

    # Before each five minutes, to 15:14:59
    for period in range(39):
        at = datetime(2026, 12, 10, 12, 4, 59, tzinfo=UTC) + timedelta(
            minutes=5 * period
        )
        freezer.move_to(at - timedelta(seconds=1))
        send_measure(hass, entry, {"active_power_import": 1000})
        freezer.move_to(at)
        async_fire_time_changed(hass, at)
        await hass.async_block_till_done()
        # Three hours after the sensor was added at 12:00:10: first at 15:04:59
        if at < START + timedelta(hours=3):
            assert "No reading for" not in caplog.text
        else:
            assert f"No reading for {LIVE_IMPORT} " in caplog.text
    assert caplog.text.count(f"No reading for {LIVE_IMPORT} ") == 1


@pytest.mark.usefixtures("mock_meter_connection", "no_watchdog")
async def test_live_energy_sensor_counts_gaps_in_the_power_past_a_sample_left_out(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A power sample that is not a number does not end the gaps in a row."""
    freezer.move_to(START)
    entry = await async_setup_live(hass)
    for seconds, watts in [(60, 1000.0), (90, math.nan), (120, 1000.0), (180, 1000.0)]:
        freezer.move_to(START + timedelta(seconds=seconds))
        send_measure(hass, entry, {"active_power_import": watts})
    await hass.async_block_till_done()
    assert caplog.text.count(f"Power for {LIVE_IMPORT} comes") == 1
