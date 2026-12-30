"""Tests of the power of each phase."""

from han import dlde
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.amshan.const import (
    CONF_METER_INFO,
    CONF_OPTIONS_SCALE_FACTOR,
    DOMAIN,
)
from homeassistant.const import ATTR_DEVICE_CLASS, ATTR_UNIT_OF_MEASUREMENT
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from . import async_receive_message, tcp_data
from .frames import p1_readout
from .p1 import P1_IDENT

METER_ID = "4530303439303030303030303030303030"
P1_METER_INFO = {
    "manufacturer": None,
    "manufacturer_id": "ISK",
    "type": METER_ID,
    "type_id": "M550T-1012",
    "list_version_id": None,
    "meter_id": None,
}

# Power of each phase as a P1 meter sends it, in kW and kvar. The values differ,
# so that a mix-up of phases or directions shows.
PHASE_POWER_LINES = {
    "active_power_import_l1": ("1-0:21.7.0(00.524*kW)", "524"),
    "active_power_import_l2": ("1-0:41.7.0(01.250*kW)", "1250"),
    "active_power_import_l3": ("1-0:61.7.0(00.003*kW)", "3"),
    "active_power_export_l1": ("1-0:22.7.0(00.011*kW)", "11"),
    "active_power_export_l2": ("1-0:42.7.0(00.010*kW)", "10"),
    "active_power_export_l3": ("1-0:62.7.0(00.007*kW)", "7"),
    "reactive_power_import_l1": ("1-0:23.7.0(00.120*kvar)", "120"),
    "reactive_power_import_l2": ("1-0:43.7.0(00.001*kvar)", "1"),
    "reactive_power_import_l3": ("1-0:63.7.0(00.045*kvar)", "45"),
    "reactive_power_export_l1": ("1-0:24.7.0(00.002*kvar)", "2"),
    "reactive_power_export_l2": ("1-0:44.7.0(00.200*kvar)", "200"),
    "reactive_power_export_l3": ("1-0:64.7.0(00.009*kvar)", "9"),
}


async def _async_setup_with_p1_telegram(
    hass: HomeAssistant, options: dict | None = None
) -> MockConfigEntry:
    data = {**tcp_data(), CONF_METER_INFO: P1_METER_INFO}
    entry = MockConfigEntry(domain=DOMAIN, version=3, data=data, options=options or {})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await _async_receive_p1_telegram(hass, entry)
    return entry


async def _async_receive_p1_telegram(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    readout = dlde.DataReadout(
        p1_readout(
            P1_IDENT,
            [
                f"0-0:96.1.1({METER_ID})",
                "1-0:1.7.0(01.777*kW)",
                # Entities are made from a list with the voltage
                "1-0:32.7.0(230.1*V)",
                *(line for line, _ in PHASE_POWER_LINES.values()),
            ],
        )
    )
    assert readout.is_valid
    await async_receive_message(hass, entry, readout)


async def _async_setup_with_every_phase_enabled(
    hass: HomeAssistant, options: dict | None = None
) -> MockConfigEntry:
    """Set up, enable the reactive power of each phase, and receive a telegram."""
    entry = await _async_setup_with_p1_telegram(hass, options)
    registry = er.async_get(hass)
    for key in PHASE_POWER_LINES:
        registry.async_update_entity(_entity_id(hass, entry, key), disabled_by=None)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await _async_receive_p1_telegram(hass, entry)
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
    """The power of each phase in a P1 telegram is shown in W and var.

    The reactive power, which is added disabled, is enabled first.
    """
    entry = await _async_setup_with_every_phase_enabled(hass)

    for key, (_, value) in PHASE_POWER_LINES.items():
        state = hass.states.get(_entity_id(hass, entry, key))
        assert state is not None, key
        assert state.state == value, key
        reactive = key.startswith("reactive")
        assert state.attributes[ATTR_UNIT_OF_MEASUREMENT] == (
            "var" if reactive else "W"
        ), key
        assert state.attributes[ATTR_DEVICE_CLASS] == (
            "reactive_power" if reactive else "power"
        ), key


@pytest.mark.usefixtures("mock_meter_connection")
async def test_scale_factor_applies_to_the_power_of_each_phase(
    hass: HomeAssistant,
) -> None:
    """The scale factor of the options applies to the power of each phase."""
    entry = await _async_setup_with_every_phase_enabled(
        hass, {CONF_OPTIONS_SCALE_FACTOR: 2.0}
    )

    for key in PHASE_POWER_LINES:
        state = hass.states.get(_entity_id(hass, entry, key))
        assert state is not None, key
        assert state.state == str(2 * int(PHASE_POWER_LINES[key][1])), key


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


@pytest.mark.usefixtures("mock_meter_connection")
async def test_power_is_made_only_for_the_phases_a_meter_sends(
    hass: HomeAssistant,
) -> None:
    """A meter that sends the power of one phase gets no sensors for the others."""
    data = {**tcp_data(), CONF_METER_INFO: P1_METER_INFO}
    entry = MockConfigEntry(domain=DOMAIN, version=3, data=data)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    sent = "active_power_import_l1"
    readout = dlde.DataReadout(
        p1_readout(
            P1_IDENT,
            [
                f"0-0:96.1.1({METER_ID})",
                "1-0:1.7.0(01.777*kW)",
                "1-0:32.7.0(230.1*V)",
                PHASE_POWER_LINES[sent][0],
            ],
        )
    )
    await async_receive_message(hass, entry, readout)

    made = {
        e.unique_id.rsplit("-", 1)[-1]
        for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    }
    assert {key for key in made if "_power_" in key and key[-3:-1] == "_l"} == {sent}
