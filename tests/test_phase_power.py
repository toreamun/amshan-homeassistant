"""Tests of the power of each phase."""

from han import dlde
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.amshan.const import CONF_METER_INFO, DOMAIN
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from . import tcp_data
from .frames import p1_readout
from .test_another_meter import P1_IDENT

ELECTRICITY_METER_ID = "4530303439303030303030303030303030"
P1_METER_INFO = {
    "manufacturer": None,
    "manufacturer_id": "ISK",
    "type": ELECTRICITY_METER_ID,
    "type_id": "M550T-1012",
    "list_version_id": None,
    "meter_id": None,
}

# Power of each phase as a P1 meter sends it, in kW and kvar
PHASE_POWER_LINES = {
    "active_power_import_l1": ("1-0:21.7.0(00.524*kW)", "524"),
    "active_power_import_l2": ("1-0:41.7.0(01.250*kW)", "1250"),
    "active_power_import_l3": ("1-0:61.7.0(00.003*kW)", "3"),
    "active_power_export_l1": ("1-0:22.7.0(00.000*kW)", "0"),
    "active_power_export_l2": ("1-0:42.7.0(00.010*kW)", "10"),
    "active_power_export_l3": ("1-0:62.7.0(00.000*kW)", "0"),
    "reactive_power_import_l1": ("1-0:23.7.0(00.120*kvar)", "120"),
    "reactive_power_import_l2": ("1-0:43.7.0(00.000*kvar)", "0"),
    "reactive_power_import_l3": ("1-0:63.7.0(00.045*kvar)", "45"),
    "reactive_power_export_l1": ("1-0:24.7.0(00.000*kvar)", "0"),
    "reactive_power_export_l2": ("1-0:44.7.0(00.200*kvar)", "200"),
    "reactive_power_export_l3": ("1-0:64.7.0(00.000*kvar)", "0"),
}


async def _async_setup_with_p1_telegram(hass: HomeAssistant) -> MockConfigEntry:
    data = {**tcp_data(), CONF_METER_INFO: P1_METER_INFO}
    entry = MockConfigEntry(domain=DOMAIN, version=3, data=data)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    readout = dlde.DataReadout(
        p1_readout(
            P1_IDENT,
            [
                f"0-0:96.1.1({ELECTRICITY_METER_ID})",
                "1-0:1.7.0(01.777*kW)",
                # Entities are made from a list with the voltage
                "1-0:32.7.0(230.1*V)",
                *(line for line, _ in PHASE_POWER_LINES.values()),
            ],
        )
    )
    assert readout.is_valid
    entry.runtime_data.integration.measure_queue.put_nowait(readout)
    await hass.async_block_till_done()
    return entry


def _entity_id(hass: HomeAssistant, entry: MockConfigEntry, key: str) -> str:
    [entity_id] = [
        e.entity_id
        for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        if e.unique_id.endswith(f"-{key}")
    ]
    return entity_id


@pytest.mark.usefixtures("mock_meter_connection")
async def test_p1_telegram_gives_the_power_of_each_phase(hass: HomeAssistant) -> None:
    """The power of each phase in a P1 telegram is shown in W and var."""
    entry = await _async_setup_with_p1_telegram(hass)

    for key, (_, value) in PHASE_POWER_LINES.items():
        if key.startswith("reactive"):
            continue
        state = hass.states.get(_entity_id(hass, entry, key))
        assert state is not None, key
        assert state.state == value, key


@pytest.mark.usefixtures("mock_meter_connection")
async def test_reactive_power_of_each_phase_is_disabled_by_default(
    hass: HomeAssistant,
) -> None:
    """The reactive power of each phase is added disabled, as it is seldom used.

    The active power of each phase is enabled.
    """
    entry = await _async_setup_with_p1_telegram(hass)
    registry = er.async_get(hass)

    for key in PHASE_POWER_LINES:
        entity = registry.async_get(_entity_id(hass, entry, key))
        assert entity is not None
        if key.startswith("reactive"):
            assert entity.disabled_by is er.RegistryEntryDisabler.INTEGRATION, key
            assert hass.states.get(entity.entity_id) is None, key
        else:
            assert entity.disabled_by is None, key
