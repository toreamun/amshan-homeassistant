"""Recorder statistics for the sensors, with a real recorder.

The statistics made before a sensor gets a device class must go on after it.
"""

from datetime import UTC, datetime, timedelta
from functools import partial

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant.components.recorder.common import (
    async_wait_recording_done,
    do_adhoc_statistics,
    statistics_during_period,
)

from homeassistant.components.recorder import Recorder, get_instance, statistics
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component

from . import (
    AIDON_HOURLY,
    AIDON_REACTIVE_IMPORT,
    AIDON_REACTIVE_IMPORT_STATE,
    AIDON_REACTIVE_IMPORT_UNIQUE_ID,
    assert_no_errors,
    async_receive,
    async_setup_tcp_entry,
)

# The last two values before the update, below the value in the frame
STATES_BEFORE_UPDATE = ("11022.14", "11022.34")
PERIOD_START = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)


async def _async_get_metadata(hass: HomeAssistant) -> StatisticMetaData:
    metadata = await get_instance(hass).async_add_executor_job(
        partial(statistics.get_metadata, hass, statistic_ids={AIDON_REACTIVE_IMPORT})
    )
    return metadata[AIDON_REACTIVE_IMPORT][1]


@pytest.mark.xfail(
    strict=True, reason="Reactive energy has no device class and a custom unit"
)
@pytest.mark.parametrize(
    ("old_unit", "old_unit_class"),
    [
        # Statistics made before Home Assistant normalised kVArh to kvarh
        ("kVArh", None),
        # Statistics made since then
        ("kvarh", "reactive_energy"),
    ],
)
@pytest.mark.usefixtures("mock_meter_connection")
async def test_reactive_energy_statistics_continue(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
    old_unit: str,
    old_unit_class: str | None,
) -> None:
    """Statistics go on without a unit warning when the device class comes."""
    next_period = PERIOD_START + timedelta(minutes=5)
    freezer.move_to(PERIOD_START)

    # Loaded before the integration in a running Home Assistant
    assert await async_setup_component(hass, "sensor", {})
    statistics.async_import_statistics(
        hass,
        StatisticMetaData(
            has_sum=True,
            mean_type=StatisticMeanType.NONE,
            name=None,
            source="recorder",
            statistic_id=AIDON_REACTIVE_IMPORT,
            unit_class=old_unit_class,
            unit_of_measurement=old_unit,
        ),
        [StatisticData(start=PERIOD_START - timedelta(hours=1), state=11000.0, sum=0)],
    )
    await async_wait_recording_done(hass)
    assert (await _async_get_metadata(hass))["unit_of_measurement"] == old_unit

    # The states before the update: no device class
    entity_registry.async_get_or_create(
        "sensor",
        "amshan",
        AIDON_REACTIVE_IMPORT_UNIQUE_ID,
        suggested_object_id="aidon_reactive_power_import_total",
    )
    for minute, value in enumerate(STATES_BEFORE_UPDATE, start=1):
        freezer.move_to(PERIOD_START + timedelta(minutes=minute))
        hass.states.async_set(
            AIDON_REACTIVE_IMPORT,
            value,
            {"unit_of_measurement": "kvarh", "state_class": "total_increasing"},
        )
    await async_wait_recording_done(hass)
    freezer.move_to(next_period)
    do_adhoc_statistics(hass, start=PERIOD_START)
    await async_wait_recording_done(hass)

    # As when Home Assistant stops, so the entity can take the entity id
    hass.states.async_remove(AIDON_REACTIVE_IMPORT)
    freezer.move_to(next_period + timedelta(minutes=1))
    entry = await async_setup_tcp_entry(hass)
    await async_receive(hass, entry, AIDON_HOURLY)
    state = hass.states.get(AIDON_REACTIVE_IMPORT)
    assert state is not None
    assert state.attributes.get("device_class") == "reactive_energy"
    await async_wait_recording_done(hass)
    freezer.move_to(next_period + timedelta(minutes=5))
    do_adhoc_statistics(hass, start=next_period)
    await async_wait_recording_done(hass)

    assert_no_errors(caplog)
    assert "long term statistics will be suppressed" not in caplog.text
    issues = await get_instance(hass).async_add_executor_job(
        statistics.validate_statistics, hass
    )
    assert AIDON_REACTIVE_IMPORT not in issues
    metadata = await _async_get_metadata(hass)
    assert metadata["unit_of_measurement"] == "kvarh"
    assert metadata["unit_class"] == "reactive_energy"
    stats = await get_instance(hass).async_add_executor_job(
        partial(
            statistics_during_period,
            hass,
            PERIOD_START,
            statistic_ids={AIDON_REACTIVE_IMPORT},
            period="5minute",
            types={"state", "sum"},
        )
    )
    first, second = (float(value) for value in STATES_BEFORE_UPDATE)
    new = float(AIDON_REACTIVE_IMPORT_STATE)

    # The sum goes on from the period before the update, without a reset or a jump
    assert [(row["state"], row["sum"]) for row in stats[AIDON_REACTIVE_IMPORT]] == [
        (pytest.approx(second), pytest.approx(second - first)),
        (pytest.approx(new), pytest.approx(new - first)),
    ]
