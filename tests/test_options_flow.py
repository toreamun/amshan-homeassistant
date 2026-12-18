"""Tests for the options of an entry."""

import math
from typing import Any
from unittest.mock import MagicMock

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.amshan.const import (
    CONF_OPTIONS_LIVE_ENERGY_INTERVAL,
    CONF_OPTIONS_SCALE_FACTOR,
    DOMAIN,
)

# The real function, imported before the tests patch it
from homeassistant.config_entries import ConfigFlowResult
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from homeassistant.helpers import selector

from . import KAIFA_LONG, LANGUAGES, async_receive, tcp_data, translations
from .flow import suggested_value


async def test_options_flow_changes_scale_factor(
    hass: HomeAssistant, tcp_entry: MockConfigEntry, mock_meter_connection: MagicMock
) -> None:
    """Changing the scale factor stores it and reloads the entry to use it."""
    await async_receive(hass, tcp_entry, KAIFA_LONG)
    assert hass.states.get("sensor.kaifa_active_power_import").state == "5419"

    result = await hass.config_entries.options.async_init(tcp_entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"
    assert _suggested_scale_factor(result) == 1.0

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={CONF_OPTIONS_SCALE_FACTOR: 2.0}
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert tcp_entry.options == {CONF_OPTIONS_SCALE_FACTOR: 2.0}
    assert mock_meter_connection.connect_loop.await_count == 2
    await async_receive(hass, tcp_entry, KAIFA_LONG)
    assert hass.states.get("sensor.kaifa_active_power_import").state == "10838"


# The options flow loads the entry with the new options, also when it was not loaded
@pytest.mark.usefixtures("mock_meter_connection")
async def test_options_flow_shows_stored_scale_factor(hass: HomeAssistant) -> None:
    """The form shows the stored scale factor, and a new value replaces it."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data=tcp_data(),
        options={CONF_OPTIONS_SCALE_FACTOR: 2.0, "other": 1},
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert _suggested_scale_factor(result) == 2.0

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={CONF_OPTIONS_SCALE_FACTOR: 0.5}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY

    # The entry is loaded again with the options, so its tasks end with the test
    await hass.async_block_till_done()
    # Other stored options are kept
    assert entry.options == {CONF_OPTIONS_SCALE_FACTOR: 0.5, "other": 1}


def _suggested_scale_factor(result: ConfigFlowResult) -> Any:
    return suggested_value(result, CONF_OPTIONS_SCALE_FACTOR)


@pytest.mark.usefixtures("mock_meter_connection")
async def test_options_flow_changes_live_energy_interval(hass: HomeAssistant) -> None:
    """The live energy is written every 60 s, unless another interval is stored."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data=tcp_data(),
        options={CONF_OPTIONS_SCALE_FACTOR: 2.0},
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert suggested_value(result, CONF_OPTIONS_LIVE_ENERGY_INTERVAL) == 60
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            CONF_OPTIONS_SCALE_FACTOR: 2.0,
            CONF_OPTIONS_LIVE_ENERGY_INTERVAL: 30,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {
        CONF_OPTIONS_SCALE_FACTOR: 2.0,
        CONF_OPTIONS_LIVE_ENERGY_INTERVAL: 30,
    }

    # The entry is loaded again with the options, so its tasks end with the test
    await hass.async_block_till_done()

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert suggested_value(result, CONF_OPTIONS_LIVE_ENERGY_INTERVAL) == 30


@pytest.mark.parametrize("interval", [9, 301, math.inf])
async def test_options_flow_rejects_live_energy_interval_out_of_range(
    hass: HomeAssistant, interval: int
) -> None:
    """The interval must be from 10 to 300 s, which the number field checks.

    The number field has the range, so a value out of range fails the schema of
    the form before the step, and nothing is stored.
    """
    entry = MockConfigEntry(domain=DOMAIN, version=3, data=tcp_data())
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    with pytest.raises(InvalidData):
        await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                CONF_OPTIONS_SCALE_FACTOR: 1.0,
                CONF_OPTIONS_LIVE_ENERGY_INTERVAL: interval,
            },
        )

    assert entry.options == {}


@pytest.mark.usefixtures("mock_meter_connection")
async def test_options_flow_rejects_live_energy_interval_with_decimals(
    hass: HomeAssistant,
) -> None:
    """An interval with decimals is rejected, not cut to whole seconds."""
    entry = MockConfigEntry(domain=DOMAIN, version=3, data=tcp_data())
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_OPTIONS_SCALE_FACTOR: 1.0, CONF_OPTIONS_LIVE_ENERGY_INTERVAL: 10.9},
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {
        CONF_OPTIONS_LIVE_ENERGY_INTERVAL: "invalid_live_energy_interval"
    }
    assert suggested_value(result, CONF_OPTIONS_LIVE_ENERGY_INTERVAL) == 10.9
    assert entry.options == {}


@pytest.mark.usefixtures("mock_meter_connection")
@pytest.mark.parametrize("interval", [math.nan, "nan"], ids=["nan", "nan-text"])
async def test_options_flow_rejects_live_energy_interval_that_is_not_a_number(
    hass: HomeAssistant, interval: Any
) -> None:
    """NaN, which the number field lets through, is rejected.

    The form shows the stored interval again, as JSON cannot hold NaN.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data=tcp_data(),
        options={CONF_OPTIONS_LIVE_ENERGY_INTERVAL: 30},
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_OPTIONS_SCALE_FACTOR: 1.0, CONF_OPTIONS_LIVE_ENERGY_INTERVAL: interval},
    )

    assert result["errors"] == {
        CONF_OPTIONS_LIVE_ENERGY_INTERVAL: "invalid_live_energy_interval"
    }
    assert suggested_value(result, CONF_OPTIONS_LIVE_ENERGY_INTERVAL) == 30
    assert entry.options == {CONF_OPTIONS_LIVE_ENERGY_INTERVAL: 30}


@pytest.mark.usefixtures("mock_meter_connection")
async def test_options_flow_stores_a_whole_interval_as_whole_seconds(
    hass: HomeAssistant,
) -> None:
    """An interval given as 20.0 is stored as 20."""
    entry = MockConfigEntry(domain=DOMAIN, version=3, data=tcp_data())
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_OPTIONS_SCALE_FACTOR: 1.0, CONF_OPTIONS_LIVE_ENERGY_INTERVAL: 20.0},
    )

    # The entry is loaded again with the options, so its tasks end with the test
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    interval = entry.options[CONF_OPTIONS_LIVE_ENERGY_INTERVAL]
    assert interval == 20
    assert type(interval) is int


@pytest.mark.parametrize(
    ("scale_factor", "interval", "error_key"),
    [
        (0.0, 120, CONF_OPTIONS_SCALE_FACTOR),
        (2.0, 10.5, CONF_OPTIONS_LIVE_ENERGY_INTERVAL),
    ],
)
async def test_options_flow_shows_both_values_again_after_an_error(
    hass: HomeAssistant, scale_factor: float, interval: int, error_key: str
) -> None:
    """After an error in one field, the form shows what was given in both."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data=tcp_data(),
        options={
            CONF_OPTIONS_SCALE_FACTOR: 40.0,
            CONF_OPTIONS_LIVE_ENERGY_INTERVAL: 30,
        },
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_OPTIONS_SCALE_FACTOR: scale_factor,
            CONF_OPTIONS_LIVE_ENERGY_INTERVAL: interval,
        },
    )

    assert result["type"] is FlowResultType.FORM
    assert list(result["errors"]) == [error_key]
    assert suggested_value(result, CONF_OPTIONS_SCALE_FACTOR) == scale_factor
    assert suggested_value(result, CONF_OPTIONS_LIVE_ENERGY_INTERVAL) == interval


async def test_options_flow_keeps_scale_factor_when_field_is_omitted(
    hass: HomeAssistant,
) -> None:
    """A submitted form without the field does not reset the stored scale factor."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data=tcp_data(),
        options={CONF_OPTIONS_SCALE_FACTOR: 40.0},
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    with pytest.raises(InvalidData):
        await hass.config_entries.options.async_configure(result["flow_id"], {})

    assert entry.options == {CONF_OPTIONS_SCALE_FACTOR: 40.0}


async def test_options_form_has_number_fields(hass: HomeAssistant) -> None:
    """The scale factor and the interval are number fields.

    The scale factor has no limits in the field: 0 is no ratio either, so a lower
    limit cannot tell what is allowed, and a meter may need a large factor. The
    interval is from 10 to 300 whole seconds.
    """
    entry = MockConfigEntry(domain=DOMAIN, version=3, data=tcp_data())
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)

    schema = result["data_schema"].schema
    scale_factor = schema[CONF_OPTIONS_SCALE_FACTOR]
    interval = schema[CONF_OPTIONS_LIVE_ENERGY_INTERVAL]
    assert isinstance(scale_factor, selector.NumberSelector)
    assert scale_factor.config["mode"] == selector.NumberSelectorMode.BOX
    assert scale_factor.config["step"] == "any"
    assert "min" not in scale_factor.config
    assert "max" not in scale_factor.config
    assert isinstance(interval, selector.NumberSelector)
    assert interval.config["mode"] == selector.NumberSelectorMode.BOX
    assert (interval.config["min"], interval.config["max"]) == (10, 300)
    assert interval.config["step"] == 1
    assert interval.config["unit_of_measurement"] == "s"


@pytest.mark.parametrize("language", LANGUAGES)
def test_options_step_has_a_title_and_a_description(language: str) -> None:
    """The options step has a title and a description in each language."""
    step = translations(language)["options"]["step"]["init"]

    assert step["title"]
    assert step["description"]


async def test_options_flow_rejects_text_as_scale_factor(hass: HomeAssistant) -> None:
    """Text that is not a number fails the form schema."""
    entry = MockConfigEntry(domain=DOMAIN, version=3, data=tcp_data())
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    with pytest.raises(InvalidData):
        await hass.config_entries.options.async_configure(
            result["flow_id"], {CONF_OPTIONS_SCALE_FACTOR: "abc"}
        )

    assert entry.options == {}


@pytest.mark.parametrize(
    ("scale_factor", "suggested"),
    [
        (0.0, 0.0),
        (-1.0, -1.0),
        (math.inf, 1.0),
        (math.nan, 1.0),
    ],
)
async def test_options_flow_rejects_scale_factor_that_cannot_be_a_ratio(
    hass: HomeAssistant, scale_factor: float, suggested: float
) -> None:
    """A scale factor must be a finite number above 0, as it is a ratio.

    The form shows the rejected value again, unless it is not finite, as JSON
    cannot hold it.
    """
    entry = MockConfigEntry(domain=DOMAIN, version=3, data=tcp_data())
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={CONF_OPTIONS_SCALE_FACTOR: scale_factor}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_OPTIONS_SCALE_FACTOR: "invalid_scale_factor"}
    assert _suggested_scale_factor(result) == suggested
    assert entry.options == {}


@pytest.mark.parametrize("stored", [None, 0.0, math.inf])
async def test_options_flow_suggests_1_without_a_valid_stored_scale_factor(
    hass: HomeAssistant, stored: float | None
) -> None:
    """The form suggests 1 when no valid scale factor is stored.

    Infinity was stored as null, as JSON cannot hold it.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data=tcp_data(),
        options={CONF_OPTIONS_SCALE_FACTOR: stored},
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert _suggested_scale_factor(result) == 1.0
