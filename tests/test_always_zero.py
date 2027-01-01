"""Tests for sensors of values that the meter does not measure, and sends as 0."""

from dataclasses import replace
import inspect
import json
from unittest.mock import patch

import pytest
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.components.diagnostics import get_diagnostics_for_config_entry
from pytest_homeassistant.typing import ClientSessionGenerator

from custom_components.amshan.always_zero import (
    ALWAYS_ZERO_BY_KAIFA_TYPE,
    _is_to_be_restored,
    always_zero_measures,
    describe,
)
from custom_components.amshan.const import CONF_ALWAYS_ZERO_HANDLED, DOMAIN
from custom_components.amshan.meter_info import MeterInfo
from homeassistant.components.repairs import (
    DOMAIN as REPAIRS_DOMAIN,
    RepairsFlowManager,
    repairs_flow_manager,
)
from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.setup import async_setup_component

from . import (
    AIDON_HOURLY,
    KAIFA_LONG,
    KAIFA_METER_INFO,
    assert_no_errors,
    async_open_issue,
    async_receive,
    issues,
    tcp_data,
)

UNIQUE_ID = "Kaifa-7359992890941742-voltage_l2"
VOLTAGE_L2 = "sensor.kaifa_voltage_l2"
VOLTAGE_L2_SHOWN = f"Phase L2 voltage ({VOLTAGE_L2})"
KAIFA = MeterInfo.from_dict(KAIFA_METER_INFO)

pytestmark = pytest.mark.usefixtures("mock_meter_connection")

# From Home Assistant 2027.1, the diagnostics have the repair issues of the entry
DIAGNOSTICS_HAVE_ISSUES = (
    "include_issues" in inspect.signature(get_diagnostics_for_config_entry).parameters
)


async def _async_load(
    hass: HomeAssistant, fixture: str = KAIFA_LONG
) -> MockConfigEntry:
    """Load an entry, and let it receive a list that makes the sensors."""
    entry = MockConfigEntry(domain=DOMAIN, version=3, data=tcp_data())
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await async_receive(hass, entry, fixture)
    return entry


async def _async_load_with_sensor(
    hass: HomeAssistant, disabled_by: er.RegistryEntryDisabler | None = None
) -> MockConfigEntry:
    """Load an entry that has the sensor from an earlier version."""
    entry = MockConfigEntry(domain=DOMAIN, version=3, data=tcp_data())
    entry.add_to_hass(hass)
    er.async_get(hass).async_get_or_create(
        "sensor",
        DOMAIN,
        UNIQUE_ID,
        suggested_object_id="kaifa_voltage_l2",
        config_entry=entry,
        disabled_by=disabled_by,
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await async_receive(hass, entry, KAIFA_LONG)
    return entry


async def _async_open_question(
    hass: HomeAssistant, sensors: str = VOLTAGE_L2_SHOWN
) -> tuple[RepairsFlowManager, str]:
    """Open the question as the user does, and return its flow."""
    manager, result = await async_open_issue(hass)
    assert result["type"] is FlowResultType.MENU
    assert result["menu_options"] == ["disable", "keep"]
    assert result["description_placeholders"] == {
        "meter": "Kaifa MA304H3E",
        "sensors": sensors,
    }
    return manager, result["flow_id"]


async def _async_answer(
    hass: HomeAssistant, answer: str, sensors: str = VOLTAGE_L2_SHOWN
) -> None:
    """Open the question and answer it."""
    manager, flow_id = await _async_open_question(hass, sensors)
    result = await manager.async_configure(flow_id, {"next_step_id": answer})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()


async def _async_disable_device(hass: HomeAssistant, entry: MockConfigEntry) -> str:
    """Disable the device of the meter as the user does, and return its id."""
    devices = dr.async_get(hass)
    [device] = dr.async_entries_for_config_entry(devices, entry.entry_id)
    devices.async_update_device(device.id, disabled_by=dr.DeviceEntryDisabler.USER)
    await hass.async_block_till_done()
    return device.id


async def _async_enable_device(hass: HomeAssistant, device_id: str) -> None:
    dr.async_get(hass).async_update_device(device_id, disabled_by=None)
    await hass.async_block_till_done()


@pytest.mark.parametrize(
    ("meter_info", "measures"),
    [
        pytest.param(KAIFA, {"voltage_l2"}, id="direct"),
        pytest.param(
            replace(KAIFA, type="MA304T3"), {"voltage_l2", "current_l2"}, id="ct"
        ),
        pytest.param(replace(KAIFA, type="MA304H4"), set(), id="four-wires"),
        pytest.param(replace(KAIFA, list_version_id="other"), set(), id="other-list"),
        pytest.param(replace(KAIFA, manufacturer="Aidon"), set(), id="other-maker"),
        pytest.param(replace(KAIFA, type=None), set(), id="no-type"),
    ],
)
def test_measures_of_each_meter(meter_info: MeterInfo, measures: set[str]) -> None:
    """Only the values that the specification of the meter says are always 0."""
    assert always_zero_measures(meter_info) == measures


async def test_new_sensor_is_disabled(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """The user can enable it, and is not asked about it."""
    entry = await _async_load(hass)

    registered = er.async_get(hass).async_get(VOLTAGE_L2)
    assert registered is not None
    assert registered.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert hass.states.get("sensor.kaifa_voltage_l1") is not None
    assert hass.states.get("sensor.kaifa_voltage_l3") is not None
    assert not issues(hass)
    assert entry.data[CONF_ALWAYS_ZERO_HANDLED] is True
    assert_no_errors(caplog)


async def test_sensor_the_user_enables_is_not_asked_about(hass: HomeAssistant) -> None:
    """Enabling it is an answer."""
    entry = await _async_load(hass)
    er.async_get(hass).async_update_entity(VOLTAGE_L2, disabled_by=None)

    assert await hass.config_entries.async_reload(entry.entry_id)
    await async_receive(hass, entry, KAIFA_LONG)

    assert hass.states.get(VOLTAGE_L2) is not None
    assert not issues(hass)


async def test_sensor_from_before_is_kept_until_the_user_answers(
    hass: HomeAssistant,
) -> None:
    """The user may have it in a dashboard, so it is asked about."""
    entry = await _async_load_with_sensor(hass)

    [issue] = issues(hass)
    assert issue.is_fixable
    assert hass.states.get(VOLTAGE_L2).state == "0.0"
    assert CONF_ALWAYS_ZERO_HANDLED not in entry.data


@pytest.mark.parametrize("answer", ["disable", "keep"])
async def test_the_user_is_asked_once(hass: HomeAssistant, answer: str) -> None:
    """The answer is remembered, also when the sensor is enabled later."""
    entry = await _async_load_with_sensor(hass)

    await _async_answer(hass, answer)

    is_disabled = er.async_get(hass).async_get(VOLTAGE_L2).disabled
    assert is_disabled is (answer == "disable")
    assert (hass.states.get(VOLTAGE_L2) is None) is is_disabled
    assert entry.state is ConfigEntryState.LOADED
    assert not issues(hass)

    er.async_get(hass).async_update_entity(VOLTAGE_L2, disabled_by=None)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await async_receive(hass, entry, KAIFA_LONG)
    assert not issues(hass)


async def test_sensor_already_disabled_is_not_asked_about(hass: HomeAssistant) -> None:
    """The user has found out, and has disabled it."""
    await _async_load_with_sensor(hass, er.RegistryEntryDisabler.USER)

    assert not issues(hass)


async def test_sensor_disabled_while_asked(hass: HomeAssistant) -> None:
    """The question is gone at the next load."""
    entry = await _async_load_with_sensor(hass)
    er.async_get(hass).async_update_entity(
        VOLTAGE_L2, disabled_by=er.RegistryEntryDisabler.USER
    )

    assert await hass.config_entries.async_reload(entry.entry_id)
    await async_receive(hass, entry, KAIFA_LONG)

    assert not issues(hass)


async def test_question_is_gone_with_the_entry(hass: HomeAssistant) -> None:
    """There is nothing left to disable."""
    entry = await _async_load_with_sensor(hass)

    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()

    assert not issues(hass)


async def test_other_meters_are_as_before(hass: HomeAssistant) -> None:
    """Nothing is disabled, asked or stored."""
    entry = await _async_load(hass, AIDON_HOURLY)

    assert not issues(hass)
    assert CONF_ALWAYS_ZERO_HANDLED not in entry.data


async def test_renamed_sensor_is_disabled(hass: HomeAssistant) -> None:
    """Also when another sensor has been given its old name."""
    await _async_load_with_sensor(hass)
    manager, flow_id = await _async_open_question(hass)
    registry = er.async_get(hass)
    registry.async_update_entity(VOLTAGE_L2, new_entity_id="sensor.renamed")
    registry.async_update_entity("sensor.kaifa_voltage_l1", new_entity_id=VOLTAGE_L2)

    await manager.async_configure(flow_id, {"next_step_id": "disable"})

    assert registry.async_get("sensor.renamed").disabled
    assert not registry.async_get(VOLTAGE_L2).disabled


async def test_question_shows_the_names_in_use(hass: HomeAssistant) -> None:
    """The sensor can be renamed after the question was made."""
    await _async_load_with_sensor(hass)
    er.async_get(hass).async_update_entity(VOLTAGE_L2, new_entity_id="sensor.renamed")

    await _async_open_question(hass, "Phase L2 voltage (sensor.renamed)")


async def test_entry_deleted_while_the_question_is_open(hass: HomeAssistant) -> None:
    """The flow ends, and does not fail."""
    entry = await _async_load_with_sensor(hass)
    manager, flow_id = await _async_open_question(hass)
    assert await hass.config_entries.async_remove(entry.entry_id)

    result = await manager.async_configure(flow_id, {"next_step_id": "disable"})

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "entry_removed"


async def test_sensor_restored_with_a_new_entry_is_asked_about(
    hass: HomeAssistant,
) -> None:
    """Home Assistant restores it as it was when the meter is set up again."""
    entry = await _async_load_with_sensor(hass)
    assert await hass.config_entries.async_remove(entry.entry_id)
    entry = await _async_load(hass)
    assert not er.async_get(hass).async_get(VOLTAGE_L2).disabled

    assert await hass.config_entries.async_reload(entry.entry_id)
    await async_receive(hass, entry, KAIFA_LONG)

    assert len(issues(hass)) == 1


async def test_sensor_of_a_disabled_device_is_asked_about_later(
    hass: HomeAssistant,
) -> None:
    """It comes back with the device, so nothing is settled."""
    entry = await _async_load_with_sensor(hass)

    device_id = await _async_disable_device(hass, entry)
    registered = er.async_get(hass).async_get(VOLTAGE_L2)
    assert registered.disabled_by is er.RegistryEntryDisabler.DEVICE
    assert await hass.config_entries.async_reload(entry.entry_id)
    await async_receive(hass, entry, KAIFA_LONG)
    assert not issues(hass)
    assert CONF_ALWAYS_ZERO_HANDLED not in entry.data

    await _async_enable_device(hass, device_id)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await async_receive(hass, entry, KAIFA_LONG)
    assert len(issues(hass)) == 1


async def test_sensor_of_a_disabled_and_deleted_entry_is_asked_about(
    hass: HomeAssistant,
) -> None:
    """Home Assistant restores it as enabled, as it was disabled only with the entry."""
    entry = await _async_load_with_sensor(hass)
    assert await hass.config_entries.async_set_disabled_by(
        entry.entry_id, ConfigEntryDisabler.USER
    )
    await hass.async_block_till_done()
    registered = er.async_get(hass).async_get(VOLTAGE_L2)
    assert registered.disabled_by is er.RegistryEntryDisabler.CONFIG_ENTRY
    assert await hass.config_entries.async_remove(entry.entry_id)

    entry = await _async_load(hass)
    assert not er.async_get(hass).async_get(VOLTAGE_L2).disabled
    assert await hass.config_entries.async_reload(entry.entry_id)
    await async_receive(hass, entry, KAIFA_LONG)

    assert len(issues(hass)) == 1


async def test_sensor_of_a_disabled_and_deleted_device_is_asked_about(
    hass: HomeAssistant,
) -> None:
    """Home Assistant restores it with the device, which the user can enable."""
    entry = await _async_load_with_sensor(hass)
    device_id = await _async_disable_device(hass, entry)
    assert await hass.config_entries.async_remove(entry.entry_id)

    entry = await _async_load(hass)
    registered = er.async_get(hass).async_get(VOLTAGE_L2)
    assert registered.disabled_by is er.RegistryEntryDisabler.DEVICE
    await _async_enable_device(hass, device_id)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await async_receive(hass, entry, KAIFA_LONG)

    assert len(issues(hass)) == 1


@pytest.mark.parametrize("is_open", [True, False])
async def test_sensor_is_disabled_when_its_device_is_disabled_while_asked(
    hass: HomeAssistant, *, is_open: bool
) -> None:
    """The answer holds also after the user enables the device again."""
    entry = await _async_load_with_sensor(hass)
    if is_open:
        manager, flow_id = await _async_open_question(hass)
        device_id = await _async_disable_device(hass, entry)
        await manager.async_configure(flow_id, {"next_step_id": "disable"})
    else:
        device_id = await _async_disable_device(hass, entry)
        await _async_answer(hass, "disable")

    await _async_enable_device(hass, device_id)

    registered = er.async_get(hass).async_get(VOLTAGE_L2)
    assert registered.disabled_by is er.RegistryEntryDisabler.USER


async def test_nothing_is_asked_when_the_user_has_disabled_the_sensor(
    hass: HomeAssistant,
) -> None:
    """The question would have no sensors, so it ends when it is opened."""
    entry = await _async_load_with_sensor(hass)
    [issue] = issues(hass)
    er.async_get(hass).async_update_entity(
        VOLTAGE_L2, disabled_by=er.RegistryEntryDisabler.USER
    )

    assert await async_setup_component(hass, REPAIRS_DOMAIN, {})
    result = await repairs_flow_manager(hass).async_init(
        DOMAIN, context={"issue_id": issue.issue_id}
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert not issues(hass)
    assert entry.data[CONF_ALWAYS_ZERO_HANDLED] is True


async def test_two_sensors_in_one_question(hass: HomeAssistant) -> None:
    """As for a meter that measures neither the voltage nor the current."""
    entry = MockConfigEntry(domain=DOMAIN, version=3, data=tcp_data())
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    for measure in ("voltage_l2", "current_l2"):
        registry.async_get_or_create(
            "sensor",
            DOMAIN,
            f"Kaifa-7359992890941742-{measure}",
            suggested_object_id=f"kaifa_{measure}",
            config_entry=entry,
        )
    with patch.dict(
        ALWAYS_ZERO_BY_KAIFA_TYPE,
        {"MA304H3E": ALWAYS_ZERO_BY_KAIFA_TYPE["MA304T3"]},
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await async_receive(hass, entry, KAIFA_LONG)

    await _async_answer(
        hass,
        "disable",
        f"Current phase L2 (sensor.kaifa_current_l2), {VOLTAGE_L2_SHOWN}",
    )

    assert registry.async_get(VOLTAGE_L2).disabled
    assert registry.async_get("sensor.kaifa_current_l2").disabled


async def test_question_shows_the_name_the_user_gave(hass: HomeAssistant) -> None:
    """It is what the user knows the sensor by."""
    await _async_load_with_sensor(hass)
    er.async_get(hass).async_update_entity(VOLTAGE_L2, name="My voltage")

    await _async_open_question(hass, f"My voltage ({VOLTAGE_L2})")


@pytest.mark.parametrize(
    ("name", "shown"),
    [
        ("**Main** meter", r"\*\*Main\*\* meter"),
        ("_L2_ [V](x) `a`", r"\_L2\_ \[V\](x) \`a\`"),
        ("<b>L2</b> ~~V~~", r"\<b\>L2\</b\> \~\~V\~\~"),
        (r"L2 \* &amp;", r"L2 \\\* \&amp;"),
    ],
)
async def test_question_shows_a_name_as_it_is_written(
    hass: HomeAssistant, name: str, shown: str
) -> None:
    """The question is Markdown, where such a name would be bold text or a link."""
    await _async_load_with_sensor(hass)
    er.async_get(hass).async_update_entity(VOLTAGE_L2, name=name)

    await _async_open_question(hass, f"{shown} ({VOLTAGE_L2})")


async def test_sensor_without_a_name_is_shown_by_its_entity_id(
    hass: HomeAssistant,
) -> None:
    """A sensor gets its name in the registry when it is added."""
    sensor = er.async_get(hass).async_get_or_create("sensor", DOMAIN, UNIQUE_ID)
    assert sensor.name is None
    assert sensor.original_name is None

    assert describe([sensor]) == sensor.entity_id


@pytest.mark.parametrize(
    ("meter", "unique_id", "waited_for"),
    [
        (KAIFA, "Kaifa-7359992890941742-voltage_l2", True),
        (
            replace(KAIFA, meter_id=None),
            "CEID-ENTRY-{'Kaifa'}None-voltage_l2",
            False,
        ),
    ],
    ids=["with-id", "no-id"],
)
def test_only_a_deleted_sensor_with_the_meter_id_is_waited_for(
    hass: HomeAssistant, meter: MeterInfo, unique_id: str, *, waited_for: bool
) -> None:
    """A sensor without the meter id has the id of the entry, so it is not restored.

    Here one of the entry itself, deleted from the registry.
    """
    entry = MockConfigEntry(domain=DOMAIN, version=3, data=tcp_data(), entry_id="ENTRY")
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    registered = registry.async_get_or_create(
        "sensor", DOMAIN, unique_id, config_entry=entry
    )
    registry.async_remove(registered.entity_id)

    assert _is_to_be_restored(hass, entry, meter, ["voltage_l2"]) is waited_for


@pytest.mark.skipif(
    not DIAGNOSTICS_HAVE_ISSUES, reason="The diagnostics have no repair issues"
)
async def test_diagnostics_have_the_question_without_the_meter(
    hass: HomeAssistant, hass_client: ClientSessionGenerator
) -> None:
    """The question is not kept over a restart, so only its id is in the diagnostics.

    What it tells of the meter and its sensors is left out.
    """
    entry = await _async_load_with_sensor(hass)
    [issue] = issues(hass)

    diagnostics = await get_diagnostics_for_config_entry(
        hass, hass_client, entry, include_issues=True
    )

    [exported] = diagnostics["issues"]
    assert exported["issue_id"] == issue.issue_id
    assert exported["is_persistent"] is False
    assert "data" not in exported
    assert "translation_placeholders" not in exported
    assert "Kaifa" not in json.dumps(exported)
