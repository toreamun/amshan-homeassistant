"""Tests for the resolution of the energy registers of Kamstrup meters.

The Norwegian list of Kamstrup has the registers in 10 Wh, and no scaler: the meter
must be known to read them (Kamstrup 5512-2584, page 10). Some meters, as in Sweden,
are set up with three decimals on the display, and then send the registers in Wh.
"""

from dataclasses import replace
import math
from typing import Any

from freezegun.api import FrozenDateTimeFactory
from han import dlde
import pytest
from pytest_homeassistant.common import (
    MockConfigEntry,
    mock_restore_cache,
    mock_restore_cache_with_extra_data,
)

from custom_components.amshan.const import (
    CONF_METER_INFO,
    CONF_OPTIONS_SCALE_FACTOR,
    DOMAIN,
)
from custom_components.amshan.energy_resolution import (
    energy_resolution,
    register_factor,
)
from custom_components.amshan.meter_info import MeterInfo
from custom_components.amshan.sensor import HourlyExtraStoredData
from homeassistant.components.sensor import DOMAIN as SENSOR_DOMAIN
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, State
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from . import (
    AIDON_HOURLY,
    AIDON_REACTIVE_IMPORT,
    AIDON_REACTIVE_IMPORT_STATE,
    KAIFA_METER_INFO,
    KAMSTRUP_LONG,
    KAMSTRUP_WH_HOURLY,
    LANGUAGES,
    assert_no_errors,
    async_open_issue,
    async_receive,
    async_receive_message,
    async_setup_tcp_entry,
    issues,
    tcp_data,
    translations,
)
from .flow import async_network_flow, async_submit, suggested_value
from .frames import p1_readout

pytestmark = pytest.mark.usefixtures("mock_meter_connection")

# Written out, as the stored key must not change
RESOLUTION = "energy_resolution"

# The registers of KAMSTRUP_WH_HOURLY in kWh and kvarh, read in 10 Wh as the
# specification says, and read in Wh, which is right for this meter
REGISTERS = {
    "sensor.kamstrup_active_power_import_total": ("250369.33", "25036.933"),
    "sensor.kamstrup_active_power_export_total": ("2.49", "0.249"),
    "sensor.kamstrup_reactive_power_import_total": ("23364.5", "2336.45"),
    "sensor.kamstrup_reactive_power_export_total": ("99144.5", "9914.45"),
}
IMPORT_TOTAL = "sensor.kamstrup_active_power_import_total"
LIVE_IMPORT = "sensor.kamstrup_active_energy_import_estimated"
LIVE_IMPORT_UNIQUE_ID = "Kamstrup-5706567000000108-active_energy_import_estimated"
# The meter of KAMSTRUP_LONG, which has no registers
LIVE_IMPORT_LONG_UNIQUE_ID = "Kamstrup-7359992890941742-active_energy_import_estimated"

# The meter of KAMSTRUP_LONG, as a config entry stores it
KAMSTRUP_METER_INFO = {
    **KAIFA_METER_INFO,
    "manufacturer": "Kamstrup",
    "type": "6861111BN242101040",
    "list_version_id": "Kamstrup_V0001",
}
KAMSTRUP = MeterInfo.from_dict(KAMSTRUP_METER_INFO)


def _states(hass: HomeAssistant, entity_ids: list[str]) -> list[str]:
    states = [hass.states.get(entity_id) for entity_id in entity_ids]
    return [state.state if state else "missing" for state in states]


# The sensors


@pytest.mark.parametrize(
    ("options", "shown"),
    [
        pytest.param({}, 0, id="not-set"),
        pytest.param({RESOLUTION: 10}, 0, id="10-wh"),
        pytest.param({RESOLUTION: 1}, 1, id="1-wh"),
    ],
)
async def test_registers_are_read_in_the_resolution_of_the_meter(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    options: dict[str, Any],
    shown: int,
) -> None:
    """The registers are in 10 Wh, unless the user has said the meter has Wh."""
    entry = await async_setup_tcp_entry(hass, options)

    await async_receive(hass, entry, KAMSTRUP_WH_HOURLY)

    assert_no_errors(caplog)
    assert _states(hass, list(REGISTERS)) == [v[shown] for v in REGISTERS.values()]


async def test_resolution_does_not_change_power_current_or_voltage(
    hass: HomeAssistant,
) -> None:
    """Only the registers have the resolution of the display."""
    others = [
        "sensor.kamstrup_active_power_import",
        "sensor.kamstrup_reactive_power_export",
        "sensor.kamstrup_current_l2",
        "sensor.kamstrup_voltage_l1",
    ]
    entry = await async_setup_tcp_entry(hass, {RESOLUTION: 1})

    await async_receive(hass, entry, KAMSTRUP_WH_HOURLY)

    assert _states(hass, others) == ["518", "267", "2.01", "236"]


async def test_resolution_and_scale_factor_both_apply(hass: HomeAssistant) -> None:
    """A meter with current transformers can also have Wh."""
    entry = await async_setup_tcp_entry(
        hass, {RESOLUTION: 1, CONF_OPTIONS_SCALE_FACTOR: 40}
    )

    await async_receive(hass, entry, KAMSTRUP_WH_HOURLY)

    assert hass.states.get(IMPORT_TOTAL).state == "1001477.32"


async def test_resolution_does_not_change_other_meters(hass: HomeAssistant) -> None:
    """Other meters send a scaler with their registers."""
    entry = await async_setup_tcp_entry(hass, {RESOLUTION: 1})

    await async_receive(hass, entry, AIDON_HOURLY)

    assert hass.states.get(AIDON_REACTIVE_IMPORT).state == AIDON_REACTIVE_IMPORT_STATE


async def test_resolution_does_not_change_kamstrup_p1(hass: HomeAssistant) -> None:
    """P1 from Kamstrup has the registers in kWh with their decimals."""
    telegram = dlde.DataReadout(
        p1_readout(
            # As a Swedish Kamstrup meter sends it (amsreader-firmware #934)
            "KAM5",
            [
                "0-0:1.0.0(250525184215S)",
                "1-0:1.8.0(00028073.776*kWh)",
                "1-0:2.8.0(00000000.000*kWh)",
                "1-0:1.7.0(0000.976*kW)",
                "1-0:32.7.0(233.9*V)",
            ],
        )
    )
    assert telegram.is_valid
    entry = await async_setup_tcp_entry(hass, {RESOLUTION: 1})

    await async_receive_message(hass, entry, telegram)

    totals = [
        state.state
        for state in hass.states.async_all(SENSOR_DOMAIN)
        if state.entity_id.endswith("_active_power_import_total")
    ]
    assert totals == ["28073.776"], hass.states.async_all(SENSOR_DOMAIN)


async def test_live_energy_follows_the_register_in_its_resolution(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """The live energy starts from the register, read in Wh."""
    freezer.move_to("2025-04-15 19:00:55+00:00")
    er.async_get(hass).async_get_or_create(
        SENSOR_DOMAIN,
        DOMAIN,
        LIVE_IMPORT_UNIQUE_ID,
        suggested_object_id="kamstrup_active_energy_import_estimated",
    )
    entry = await async_setup_tcp_entry(hass, {RESOLUTION: 1})

    await async_receive(hass, entry, KAMSTRUP_WH_HOURLY)

    assert float(hass.states.get(LIVE_IMPORT).state) == pytest.approx(
        25036.933, abs=0.002
    )


# What is restored after a reload or restart


def _restore_hourly(
    hass: HomeAssistant, value: float, extra: dict[str, Any] | None = None
) -> None:
    """Store an import register that came this hour, with the extra data given."""
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(IMPORT_TOTAL, str(value), {"unit_of_measurement": "kWh"}),
                {
                    "native_value": value,
                    "native_unit_of_measurement": "kWh",
                    "reported": dt_util.utcnow().timestamp() - 60,
                    **(extra or {}),
                },
            )
        ],
    )


@pytest.mark.parametrize(
    ("options", "extra", "expected"),
    [
        pytest.param({}, None, "250369.33", id="stored-before-not-set"),
        pytest.param({}, {"factor": 1.0}, "250369.33", id="stored-1-not-set"),
        pytest.param(
            {RESOLUTION: 1}, {"factor": 0.1}, "250369.33", id="stored-and-set-wh"
        ),
        pytest.param({RESOLUTION: 1}, None, "unknown", id="stored-before-set-wh"),
        pytest.param(
            {RESOLUTION: 1},
            {"factor": 1.0},
            "unknown",
            id="stored-10-wh-set-wh",
        ),
        pytest.param({}, {"factor": 0.1}, "unknown", id="stored-wh-set-10-wh"),
        pytest.param(
            {CONF_OPTIONS_SCALE_FACTOR: 40},
            {"factor": 1.0},
            "unknown",
            id="scale-factor-changed",
        ),
        # Versions before stored no factor, and their scale factor is taken as now
        pytest.param(
            {CONF_OPTIONS_SCALE_FACTOR: 40}, None, "250369.33", id="stored-before-ct"
        ),
        pytest.param({}, {"factor": 0}, "unknown", id="factor-0"),
        pytest.param({}, {"factor": -1.0}, "unknown", id="factor-negative"),
        pytest.param({}, {"factor": "1.0"}, "unknown", id="factor-text"),
        pytest.param({}, {"factor": True}, "unknown", id="factor-bool"),
        pytest.param({}, {"factor": None}, "250369.33", id="factor-none"),
    ],
)
async def test_hourly_value_is_restored_only_in_the_same_scale(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    options: dict[str, Any],
    extra: dict[str, Any] | None,
    expected: str,
) -> None:
    """A value stored with another scale would be wrong until the next register.

    The stored value is in the unit of the sensor, so it is compared by the factor it
    was scaled with. Data stored before the factor, has the scale of the 10 Wh.
    """
    freezer.move_to("2026-12-08 12:30:00+00:00")
    _restore_hourly(hass, 250369.33, extra)
    entry = await async_setup_tcp_entry(hass, options)

    # The list without the registers makes the sensors
    await async_receive(hass, entry, KAMSTRUP_LONG)

    assert hass.states.get(IMPORT_TOTAL).state == expected


@pytest.mark.parametrize(
    ("options", "expected"),
    [({}, "250369.33"), ({RESOLUTION: 1}, "unknown")],
    ids=["not-set", "set-wh"],
)
async def test_hourly_state_of_versions_before_is_in_10_wh(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    options: dict[str, Any],
    expected: str,
) -> None:
    """The oldest versions stored only the state, read in 10 Wh."""
    freezer.move_to("2026-12-08 12:30:00+00:00")
    mock_restore_cache(
        hass, [State(IMPORT_TOTAL, "250369.33", {"unit_of_measurement": "kWh"})]
    )
    entry = await async_setup_tcp_entry(hass, options)

    await async_receive(hass, entry, KAMSTRUP_LONG)

    assert hass.states.get(IMPORT_TOTAL).state == expected


async def test_hourly_sensor_stores_its_factor(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """The factor is stored with the value, to be compared when restored."""
    freezer.move_to("2025-04-15 19:00:55+00:00")
    entry = await async_setup_tcp_entry(hass, {RESOLUTION: 1})
    await async_receive(hass, entry, KAMSTRUP_WH_HOURLY)

    entity = hass.data[SENSOR_DOMAIN].get_entity(IMPORT_TOTAL)
    assert entity is not None
    assert entity.extra_restore_state_data.as_dict()["factor"] == pytest.approx(0.1)


async def test_live_energy_stores_the_factor_of_the_register(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """The factor is stored, so that the next start goes on from the value."""
    freezer.move_to("2025-04-15 19:00:55+00:00")
    er.async_get(hass).async_get_or_create(
        SENSOR_DOMAIN,
        DOMAIN,
        LIVE_IMPORT_UNIQUE_ID,
        suggested_object_id="kamstrup_active_energy_import_estimated",
    )
    entry = await async_setup_tcp_entry(hass, {RESOLUTION: 1})
    await async_receive(hass, entry, KAMSTRUP_WH_HOURLY)

    entity = hass.data[SENSOR_DOMAIN].get_entity(LIVE_IMPORT)
    assert entity is not None
    stored = entity.extra_restore_state_data.as_dict()
    assert (stored["scale_factor"], stored["register_factor"]) == (1.0, 0.1)


@pytest.mark.parametrize(
    ("extra", "restored"),
    [
        pytest.param({"register_factor": 0.1}, True, id="stored-wh"),
        pytest.param({}, False, id="stored-before"),
        pytest.param({"register_factor": 1.0}, False, id="stored-10-wh"),
        pytest.param({"register_factor": "0.1"}, False, id="text"),
        pytest.param({"register_factor": math.nan}, False, id="nan"),
    ],
)
async def test_live_energy_starts_again_when_the_resolution_changed(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    extra: dict[str, Any],
    *,
    restored: bool,
) -> None:
    """As when the scale factor changes, the register is followed from the next."""
    freezer.move_to("2025-04-15 19:00:55+00:00")
    er.async_get(hass).async_get_or_create(
        SENSOR_DOMAIN,
        DOMAIN,
        LIVE_IMPORT_LONG_UNIQUE_ID,
        suggested_object_id="kamstrup_active_energy_import_estimated",
    )
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(LIVE_IMPORT, "250369.0"),
                {
                    "shown": 250369.0,
                    "register": 250369.0,
                    "register_time": None,
                    "scale_factor": 1.0,
                    **extra,
                },
            )
        ],
    )
    entry = await async_setup_tcp_entry(hass, {RESOLUTION: 1})

    # Without registers, so the value is what was restored, if anything
    await async_receive(hass, entry, KAMSTRUP_LONG)

    state = hass.states.get(LIVE_IMPORT).state
    assert state == ("250369.0" if restored else "unknown")


# Setting up a meter


async def test_kamstrup_meter_is_asked_about_its_display(hass: HomeAssistant) -> None:
    """The user can tell the decimals of the display, which give the resolution."""
    result = await async_network_flow(hass, KAMSTRUP_LONG)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "energy_resolution"
    # The standard of the specification, also when the user just goes on
    assert suggested_value(result, RESOLUTION) == "10"


async def test_kamstrup_meter_in_sweden_is_told_to_look(hass: HomeAssistant) -> None:
    """In Sweden many meters have three decimals, but not all: nothing is chosen."""
    hass.config.country = "SE"

    result = await async_network_flow(hass, KAMSTRUP_LONG)

    assert result["step_id"] == "energy_resolution_sweden"
    assert suggested_value(result, RESOLUTION) == "10"


async def test_kamstrup_meter_in_denmark_is_not_told_of_norway(
    hass: HomeAssistant,
) -> None:
    """The text in Denmark does not refer to the Norwegian specification.

    Danish meters send the same list version, and the grid companies give the
    resolution differently.
    """
    hass.config.country = "DK"

    result = await async_network_flow(hass, KAMSTRUP_LONG)

    assert result["step_id"] == "energy_resolution_denmark"
    assert suggested_value(result, RESOLUTION) == "10"


@pytest.mark.parametrize("language", LANGUAGES)
def test_question_in_denmark_does_not_name_a_specification(language: str) -> None:
    """The Danish question tells to look at the display, not what Kamstrup says."""
    steps = translations(language)["config"]["step"]

    assert "Kamstrup" in steps["energy_resolution"]["description"]
    assert "Kamstrup" not in steps["energy_resolution_denmark"]["description"]


@pytest.mark.parametrize("country", ["NO", "SE", "DK"])
@pytest.mark.parametrize(("answer", "stored"), [("10", 10), ("1", 1)])
async def test_answer_about_the_display_is_stored(
    hass: HomeAssistant, country: str, answer: str, stored: int
) -> None:
    """The answer is an option, which the user can change later."""
    hass.config.country = country
    result = await async_network_flow(hass, KAMSTRUP_LONG)

    result = await async_submit(hass, result["flow_id"], {RESOLUTION: answer})

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["options"] == {RESOLUTION: stored}
    assert result["data"][CONF_METER_INFO]["manufacturer"] == "Kamstrup"


@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize(
    "step",
    ["energy_resolution", "energy_resolution_sweden", "energy_resolution_denmark"],
)
def test_question_about_the_display_is_translated(language: str, step: str) -> None:
    """Each step explains the question, and both answers are named."""
    texts = translations(language)
    shown = texts["config"]["step"][step]
    assert shown["title"]
    assert shown["description"]
    assert shown["data"][RESOLUTION]
    assert set(texts["selector"][RESOLUTION]["options"]) == {"10", "1"}


# The options


def _entry(
    hass: HomeAssistant,
    options: dict[str, Any],
    meter_info: dict[str, Any] = KAMSTRUP_METER_INFO,
) -> MockConfigEntry:
    """Add an entry of a meter set up before, with its meter info."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data={**tcp_data(), CONF_METER_INFO: meter_info},
        options=options,
    )
    entry.add_to_hass(hass)
    return entry


@pytest.mark.parametrize(
    ("stored", "shown"),
    [({}, None), ({RESOLUTION: 10}, "10"), ({RESOLUTION: 1}, "1")],
)
async def test_options_show_the_resolution_of_a_kamstrup_meter(
    hass: HomeAssistant, stored: dict[str, Any], shown: str | None
) -> None:
    """The options of a Kamstrup meter have the question, with the stored answer.

    Not answered, nothing is chosen, so that it is not answered by saving.
    """
    entry = _entry(hass, stored)

    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert suggested_value(result, RESOLUTION) == shown


async def test_options_store_the_resolution(hass: HomeAssistant) -> None:
    """The answer is stored as a number, with the other options."""
    entry = _entry(hass, {CONF_OPTIONS_SCALE_FACTOR: 1.0})
    result = await hass.config_entries.options.async_init(entry.entry_id)

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_OPTIONS_SCALE_FACTOR: 1.0, RESOLUTION: "1"}
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[RESOLUTION] == 1

    # The changed options load the entry, whose reading must end with the test
    await hass.async_block_till_done()
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_saving_other_options_leaves_the_question_open(
    hass: HomeAssistant,
) -> None:
    """A user who has not answered, and changes another option, is still asked."""
    entry = await _async_load_kamstrup(hass, "SE", {CONF_OPTIONS_SCALE_FACTOR: 1.0})
    result = await hass.config_entries.options.async_init(entry.entry_id)

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_OPTIONS_SCALE_FACTOR: 1.0}
    )
    await hass.async_block_till_done()
    await async_receive(hass, entry, KAMSTRUP_LONG)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert RESOLUTION not in entry.options
    assert len(issues(hass)) == 1


async def test_options_of_other_meters_have_no_resolution(
    hass: HomeAssistant,
) -> None:
    """Only the list of Kamstrup lacks a scaler."""
    entry = _entry(hass, {}, KAIFA_METER_INFO)

    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert RESOLUTION not in {str(key) for key in result["data_schema"].schema}


# The question for meters set up before


async def _async_load_kamstrup(
    hass: HomeAssistant, country: str | None, options: dict[str, Any]
) -> MockConfigEntry:
    hass.config.country = country
    entry = _entry(hass, options)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await async_receive(hass, entry, KAMSTRUP_LONG)
    return entry


async def test_kamstrup_meter_in_sweden_is_asked_once(hass: HomeAssistant) -> None:
    """A meter set up before the question has no answer, and is asked in Repairs."""
    entry = await _async_load_kamstrup(hass, "SE", {})

    [issue] = issues(hass)
    assert issue.issue_id == f"energy_resolution_{entry.entry_id}"
    assert issue.is_fixable
    assert issue.translation_key == "energy_resolution"


@pytest.mark.parametrize(
    ("country", "options"),
    [
        pytest.param("NO", {}, id="norway"),
        pytest.param(None, {}, id="no-country"),
        pytest.param("SE", {RESOLUTION: 10}, id="answered-10"),
        pytest.param("SE", {RESOLUTION: 1}, id="answered-1"),
    ],
)
async def test_kamstrup_meter_is_not_asked(
    hass: HomeAssistant, country: str | None, options: dict[str, Any]
) -> None:
    """Outside Sweden, or with an answer, the meter is as the user set it up."""
    await _async_load_kamstrup(hass, country, options)

    assert issues(hass) == []


@pytest.mark.parametrize(
    ("country", "options"),
    [("SE", {RESOLUTION: 10}), ("NO", {})],
    ids=["answered", "moved"],
)
async def test_question_is_gone_when_no_longer_needed(
    hass: HomeAssistant, country: str, options: dict[str, Any]
) -> None:
    """Answered in the options, or no longer in Sweden, the question is removed."""
    entry = await _async_load_kamstrup(hass, "SE", {})
    assert len(issues(hass)) == 1

    hass.config.country = country
    hass.config_entries.async_update_entry(entry, options=options)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await async_receive(hass, entry, KAMSTRUP_LONG)

    assert issues(hass) == []


async def test_other_meter_in_sweden_is_not_asked(hass: HomeAssistant) -> None:
    """Other meters send a scaler."""
    hass.config.country = "SE"
    entry = await async_setup_tcp_entry(hass)

    await async_receive(hass, entry, AIDON_HOURLY)

    assert issues(hass) == []


async def test_answer_in_repairs_is_stored_and_used(hass: HomeAssistant) -> None:
    """The answer is stored as the option, and the entry is loaded again with it."""
    hass.config.country = "SE"
    entry = await async_setup_tcp_entry(hass)
    await async_receive(hass, entry, KAMSTRUP_WH_HOURLY)
    assert hass.states.get(IMPORT_TOTAL).state == "250369.33"

    manager, result = await async_open_issue(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["description_placeholders"] == {
        "meter": "Kamstrup 6841138AN245101090"
    }
    assert suggested_value(result, RESOLUTION) == "10"
    result = await manager.async_configure(result["flow_id"], {RESOLUTION: "1"})
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {RESOLUTION: 1}
    assert entry.state is ConfigEntryState.LOADED
    await async_receive(hass, entry, KAMSTRUP_WH_HOURLY)
    assert hass.states.get(IMPORT_TOTAL).state == "25036.933"
    assert issues(hass) == []


async def test_entry_removed_while_asked_in_repairs(hass: HomeAssistant) -> None:
    """The question is gone with the entry, and an open one has nothing to change."""
    entry = await _async_load_kamstrup(hass, "SE", {})
    manager, result = await async_open_issue(hass)

    await hass.config_entries.async_remove(entry.entry_id)

    assert issues(hass) == []
    result = await manager.async_configure(result["flow_id"], {RESOLUTION: "1"})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "entry_removed"


# The stored option


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        pytest.param(10, 10, id="10"),
        pytest.param(1, 1, id="1"),
        pytest.param(1.0, 1, id="1.0"),
        pytest.param(True, None, id="true"),
        pytest.param("1", None, id="text"),
        pytest.param(100, None, id="other"),
        pytest.param(None, None, id="none"),
    ],
)
def test_only_a_resolution_is_read_from_the_options(
    stored: object, expected: int | None
) -> None:
    """Another value is taken as no answer, and the registers are read in 10 Wh.

    True is not taken as 1, though Python says they are equal.
    """
    options = {RESOLUTION: stored}

    assert energy_resolution(options) == expected
    assert register_factor(options, KAMSTRUP) == (0.1 if expected == 1 else 1.0)


def test_only_the_kamstrup_list_has_a_resolution() -> None:
    """A Kamstrup meter on P1, or with another list, sends its decimals."""
    options = {RESOLUTION: 1}

    assert register_factor(options, replace(KAMSTRUP, list_version_id=None)) == 1.0
    assert register_factor(options, MeterInfo.from_dict(KAIFA_METER_INFO)) == 1.0


@pytest.mark.parametrize("stored", [100, "1", True])
async def test_stored_resolution_that_cannot_be_read_is_told(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture, stored: object
) -> None:
    """The registers are read in 10 Wh, and the user is told to set it."""
    entry = await async_setup_tcp_entry(hass, {RESOLUTION: stored})

    await async_receive(hass, entry, KAMSTRUP_WH_HOURLY)

    assert hass.states.get(IMPORT_TOTAL).state == "250369.33"
    assert "is not 10 or 1 Wh, so 10 Wh is used" in caplog.text


def test_hourly_factor_is_read_as_stored() -> None:
    """The factor goes through the stored data unchanged."""
    data = HourlyExtraStoredData(25036.933, "kWh", None, 0.1)

    assert HourlyExtraStoredData.from_dict(data.as_dict()) == data


async def test_answer_in_the_options_wins_over_an_open_question(
    hass: HomeAssistant,
) -> None:
    """A question left open while the user answers in the options changes nothing."""
    entry = await _async_load_kamstrup(hass, "SE", {})
    manager, result = await async_open_issue(hass)
    hass.config_entries.async_update_entry(entry, options={RESOLUTION: 1})

    result = await manager.async_configure(result["flow_id"], {RESOLUTION: "10"})

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_answered"
    assert entry.options == {RESOLUTION: 1}
