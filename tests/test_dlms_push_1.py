"""The sensors of the list "DLMS push 1" that Kamstrup meters may send, as in Denmark.

The list has the power factor of each phase and in total, and the active energy of
each phase (Kamstrup 5512-2584, 5.2.1).
"""

from typing import Any

from han import dlde, obis_map
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.amshan.energy_resolution import ENERGY_REGISTERS
from custom_components.amshan.sensor import (
    ACTIVE_EXPORT_TARIFFS,
    ACTIVE_IMPORT_TARIFFS,
    P1_COUNTS,
    REACTIVE_EXPORT_TARIFFS,
    REACTIVE_IMPORT_TARIFFS,
    REACTIVE_QUADRANT_TOTALS,
    SENSOR_TYPES,
)
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from . import (
    KAIFA_LONG,
    LANGUAGES,
    async_receive,
    async_receive_message,
    async_setup_tcp_entry,
    translations,
)
from .frames import p1_readout

pytestmark = pytest.mark.usefixtures("mock_meter_connection")

DLMS_PUSH_1 = "kamstrup_dlms_push_1.hex"

POWER_FACTORS_OF_PHASES = {
    obis_map.FIELD_POWER_FACTOR_L1,
    obis_map.FIELD_POWER_FACTOR_L2,
    obis_map.FIELD_POWER_FACTOR_L3,
}
POWER_FACTORS = {obis_map.FIELD_POWER_FACTOR, *POWER_FACTORS_OF_PHASES}
ENERGY_OF_PHASES = {
    obis_map.FIELD_ACTIVE_POWER_IMPORT_TOTAL_L1,
    obis_map.FIELD_ACTIVE_POWER_IMPORT_TOTAL_L2,
    obis_map.FIELD_ACTIVE_POWER_IMPORT_TOTAL_L3,
    obis_map.FIELD_ACTIVE_POWER_EXPORT_TOTAL_L1,
    obis_map.FIELD_ACTIVE_POWER_EXPORT_TOTAL_L2,
    obis_map.FIELD_ACTIVE_POWER_EXPORT_TOTAL_L3,
}

# The energy of the phases in the fixture in kWh, read in 10 Wh as the Norwegian
# specification says, and read in Wh
ENERGY_SHOWN = {
    obis_map.FIELD_ACTIVE_POWER_IMPORT_TOTAL_L1: (12000.0, 1200.0),
    obis_map.FIELD_ACTIVE_POWER_IMPORT_TOTAL_L2: (24000.0, 2400.0),
    obis_map.FIELD_ACTIVE_POWER_IMPORT_TOTAL_L3: (36000.0, 3600.0),
    obis_map.FIELD_ACTIVE_POWER_EXPORT_TOTAL_L1: (5.0, 0.5),
    obis_map.FIELD_ACTIVE_POWER_EXPORT_TOTAL_L2: (10.0, 1.0),
    obis_map.FIELD_ACTIVE_POWER_EXPORT_TOTAL_L3: (20.0, 2.0),
}


def _measures(
    entity_registry: er.EntityRegistry, entry: MockConfigEntry
) -> dict[str, er.RegistryEntry]:
    """Return the registered sensors of an entry by their measure."""
    return {
        entity.unique_id.rsplit("-", 1)[-1]: entity
        for entity in er.async_entries_for_config_entry(entity_registry, entry.entry_id)
    }


def test_power_factors_have_no_unit() -> None:
    """A power factor has no unit, and no ratio of a current transformer.

    han reads it from 0 to 1, which the device class takes without a unit.
    """
    for measure in POWER_FACTORS:
        description = SENSOR_TYPES[measure]
        assert description.device_class is SensorDeviceClass.POWER_FACTOR
        assert description.native_unit_of_measurement is None
        assert description.state_class is SensorStateClass.MEASUREMENT
        assert not description.use_configured_scaling


def test_energy_of_the_phases_is_described_as_the_total() -> None:
    """In kWh, scaled by the ratio of a current transformer as the totals are.

    Not hourly sensors: those are made for every meter, and only this list has the
    energy of each phase, sent with every message.
    """
    total = SENSOR_TYPES[obis_map.FIELD_ACTIVE_POWER_IMPORT_TOTAL]
    for measure in ENERGY_OF_PHASES:
        description = SENSOR_TYPES[measure]
        assert description.device_class is SensorDeviceClass.ENERGY
        assert description.native_unit_of_measurement == UnitOfEnergy.KILO_WATT_HOUR
        assert description.state_class is SensorStateClass.TOTAL_INCREASING
        assert description.scale == total.scale
        assert description.decimals == total.decimals
        assert description.use_configured_scaling
        assert not description.is_hour_sensor


# Registers and counts sent only in P1 telegrams, which give the decimals: the
# resolution chosen for the Kamstrup list does not apply
P1_REGISTERS = {
    *ACTIVE_IMPORT_TARIFFS,
    *ACTIVE_EXPORT_TARIFFS,
    *REACTIVE_IMPORT_TARIFFS,
    *REACTIVE_EXPORT_TARIFFS,
    *REACTIVE_QUADRANT_TOTALS,
    obis_map.FIELD_ACTIVE_POWER_ABSOLUTE_TOTAL,
    *P1_COUNTS,
}


def test_every_register_follows_the_resolution_of_the_registers() -> None:
    """Each register of the lists is scaled with the resolution chosen for the others.

    One that is not would be ten times too high for a meter set up to send Wh.
    """
    registers = {
        key
        for key, description in SENSOR_TYPES.items()
        if description.state_class is SensorStateClass.TOTAL_INCREASING
    } - P1_REGISTERS

    assert registers == ENERGY_REGISTERS
    assert P1_REGISTERS.isdisjoint(ENERGY_REGISTERS)
    assert registers >= ENERGY_OF_PHASES


def test_only_the_total_power_factor_is_enabled_by_default() -> None:
    """The sensors of each phase are many, and few need them."""
    enabled = {
        key
        for key in POWER_FACTORS | ENERGY_OF_PHASES
        if SENSOR_TYPES[key].entity_registry_enabled_default
    }

    assert enabled == {obis_map.FIELD_POWER_FACTOR}


async def test_dlms_push_1_has_the_new_sensors(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """The total power factor has a state, and the phases are made disabled."""
    entry = await async_setup_tcp_entry(hass)

    await async_receive(hass, entry, DLMS_PUSH_1)

    measures = _measures(entity_registry, entry)
    assert measures.keys() >= POWER_FACTORS | ENERGY_OF_PHASES
    total = measures[obis_map.FIELD_POWER_FACTOR]
    assert hass.states.get(total.entity_id).state == "0.83"
    for measure in POWER_FACTORS_OF_PHASES | ENERGY_OF_PHASES:
        disabled_by = measures[measure].disabled_by
        assert disabled_by is er.RegistryEntryDisabler.INTEGRATION, measure


@pytest.mark.parametrize(
    ("options", "shown"),
    [({}, 0), ({"energy_resolution": 10}, 0), ({"energy_resolution": 1}, 1)],
)
async def test_energy_of_the_phases_has_the_resolution_of_the_registers(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    options: dict[str, Any],
    shown: int,
) -> None:
    """Enabled, the energy of each phase is read as the totals are."""
    entry = await async_setup_tcp_entry(hass, options)
    await async_receive(hass, entry, DLMS_PUSH_1)
    for entity in _measures(entity_registry, entry).values():
        entity_registry.async_update_entity(entity.entity_id, disabled_by=None)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    await async_receive(hass, entry, DLMS_PUSH_1)

    measures = _measures(entity_registry, entry)
    for measure, values in ENERGY_SHOWN.items():
        state = hass.states.get(measures[measure].entity_id)
        assert float(state.state) == values[shown], measure
    power_factor = hass.states.get(measures[obis_map.FIELD_POWER_FACTOR_L1].entity_id)
    assert power_factor.state == "0.3"


async def test_ratio_of_a_current_transformer_scales_the_energy_not_the_factor(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """The energy of each phase is scaled as the totals are, the power factor not."""
    entry = await async_setup_tcp_entry(hass, {"scale_factor": 40})
    await async_receive(hass, entry, DLMS_PUSH_1)
    for entity in _measures(entity_registry, entry).values():
        entity_registry.async_update_entity(entity.entity_id, disabled_by=None)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    await async_receive(hass, entry, DLMS_PUSH_1)

    measures = _measures(entity_registry, entry)
    for measure, values in ENERGY_SHOWN.items():
        state = hass.states.get(measures[measure].entity_id)
        assert float(state.state) == values[0] * 40, measure
    for measure in POWER_FACTORS:
        state = hass.states.get(measures[measure].entity_id)
        assert float(state.state) <= 1, measure


@pytest.mark.parametrize(
    ("line", "shown"), [("1-0:13.7.0(0.95)", "0.95"), ("1-0:13.7.0(99.2*%)", "unknown")]
)
async def test_power_factor_that_is_not_a_number_is_not_shown(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    line: str,
    shown: str,
) -> None:
    """A power factor as text is unknown, as it may be in another scale.

    han keeps a P1 power factor with a unit it does not know as text: shown, "99.2"
    in percent would be read as a power factor of 99.2.
    """
    entry = await async_setup_tcp_entry(hass)
    lines = ["1-0:32.7.0(230.1*V)", line]
    telegram = dlde.DataReadout(p1_readout("ISK5\\2M550T-1012", lines))
    assert telegram.is_valid

    await async_receive_message(hass, entry, telegram)

    measures = _measures(entity_registry, entry)
    state = hass.states.get(measures[obis_map.FIELD_POWER_FACTOR].entity_id)
    assert state.state == shown


async def test_other_meters_do_not_get_the_new_sensors(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """Only a list with the values makes their sensors."""
    entry = await async_setup_tcp_entry(hass)

    await async_receive(hass, entry, KAIFA_LONG)

    measures = _measures(entity_registry, entry)
    assert not measures.keys() & (POWER_FACTORS | ENERGY_OF_PHASES)


# The names follow the texts of OBIS (Blue Book Ed. 13, table 50: "Power factor"),
# in the form of the names the integration has
NAMES = {
    "en": (
        "Power factor",
        "Power factor phase L1",
        "Cumulative active import energy (A+) (Q1+Q4) phase L1",
        "Cumulative active export energy (A-) (Q2+Q3) phase L3",
    ),
    "nb": (
        "Effektfaktor",
        "Effektfaktor fase L1",
        "Akkumulert aktiv importenergi (A+) (Q1+Q4) fase L1",
        "Akkumulert aktiv eksportenergi (A-) (Q2+Q3) fase L3",
    ),
    "nn": (
        "Effektfaktor",
        "Effektfaktor fase L1",
        "Akkumulert aktiv importenergi (A+) (Q1+Q4) fase L1",
        "Akkumulert aktiv eksportenergi (A-) (Q2+Q3) fase L3",
    ),
    "sv": (
        "Effektfaktor",
        "Effektfaktor fas L1",
        "Mätarställning aktiv energi uttag (A+) (Q1+Q4) fas L1",
        "Mätarställning aktiv energi inmatning (A-) (Q2+Q3) fas L3",
    ),
    "da": (
        "Effektfaktor",
        "Effektfaktor fase L1",
        "Akkumuleret aktiv importenergi (A+) (Q1+Q4) fase L1",
        "Akkumuleret aktiv eksportenergi (A-) (Q2+Q3) fase L3",
    ),
}


@pytest.mark.parametrize("language", LANGUAGES)
def test_new_sensors_are_named_in_each_language(language: str) -> None:
    """Named as the quantities of OBIS, in the form of the other names."""
    sensors = translations(language)["entity"]["sensor"]

    names = tuple(
        sensors[key]["name"]
        for key in [
            obis_map.FIELD_POWER_FACTOR,
            obis_map.FIELD_POWER_FACTOR_L1,
            obis_map.FIELD_ACTIVE_POWER_IMPORT_TOTAL_L1,
            obis_map.FIELD_ACTIVE_POWER_EXPORT_TOTAL_L3,
        ]
    )

    assert names == NAMES[language]
