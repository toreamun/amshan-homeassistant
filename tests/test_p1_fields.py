"""Tests of the sensors of P1 fields that han 2.6 names.

The telegrams follow the examples of the dsmr_parser tests: Dutch meters send the
energy of tariffs 1 and 2 and no total, Lithuanian meters the total and four
tariffs, with frequency and counts.
"""

from han import dlde
import pytest
from pytest_homeassistant.common import MockConfigEntry

from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from . import async_receive_message
from .frames import p1_readout

# The meter type, which gives the unique ids, and the voltage, which makes sensors
COMMON = ["0-0:96.1.1(4530303533303037353137303531353139)", "1-0:32.7.0(230.1*V)"]
DUTCH = [
    *COMMON,
    "1-0:1.8.1(001234.567*kWh)",
    "1-0:1.8.2(000765.432*kWh)",
    "1-0:2.8.1(000012.345*kWh)",
    "1-0:2.8.2(000001.234*kWh)",
    "0-0:96.14.0(0002)",
    "0-0:96.7.21(00004)",
    "0-0:96.7.9(00002)",
    "1-0:32.32.0(00001)",
    "1-0:32.36.0(00000)",
]
LITHUANIAN = [
    *COMMON,
    "1-0:1.8.0(002000.000*kWh)",
    "1-0:2.8.0(000100.000*kWh)",
    *(f"1-0:1.8.{n}(000500.000*kWh)" for n in range(1, 5)),
    *(f"1-0:2.8.{n}(000025.000*kWh)" for n in range(1, 5)),
    "1-0:3.8.1(000032.377*kvarh)",
    "1-0:4.8.1(000169.558*kvarh)",
    "1-0:9.7.0(01.500*kVA)",
    "1-0:10.7.0(00.000*kVA)",
    "1-0:14.7.0(50.02*Hz)",
]
HUNGARIAN = [
    *COMMON,
    "1-0:5.7.0(00.100*kvar)",
    "1-0:5.8.0(000010.000*kvarh)",
    "1-0:15.8.0(003000.000*kWh)",
]
BELGIAN = [*COMMON, "1-0:1.4.0(02.351*kW)"]
TARIFFS = [
    f"active_power_{direction}_total_tariff_{n}"
    for direction in ("import", "export")
    for n in (1, 2)
]


async def _async_entities(
    hass: HomeAssistant, entry: MockConfigEntry, lines: list[str]
) -> dict[str, er.RegistryEntry]:
    """Return the entities of the telegram, by their key, after it is received."""
    telegram = dlde.DataReadout(p1_readout("ISK5\\2M550T-1012", lines))
    assert telegram.is_valid
    await async_receive_message(hass, entry, telegram)
    registry = er.async_get(hass)
    return {
        entity.unique_id.rsplit("-", 1)[-1]: entity
        for entity in er.async_entries_for_config_entry(registry, entry.entry_id)
    }


async def test_energy_of_each_tariff_is_enabled_without_a_total(
    hass: HomeAssistant, tcp_entry: MockConfigEntry
) -> None:
    """Meters that send no total get the tariffs, for the energy dashboard."""
    entities = await _async_entities(hass, tcp_entry, DUTCH)

    assert all(entities[key].disabled_by is None for key in TARIFFS)
    state = hass.states.get(entities["active_power_import_total_tariff_1"].entity_id)
    assert state is not None
    assert (state.state, state.attributes["unit_of_measurement"]) == (
        "1234.567",
        "kWh",
    )
    assert state.attributes["state_class"] == "total_increasing"


async def test_energy_of_each_tariff_is_disabled_beside_a_total(
    hass: HomeAssistant, tcp_entry: MockConfigEntry
) -> None:
    """Meters that send the total keep it, and the tariffs can be enabled."""
    entities = await _async_entities(hass, tcp_entry, LITHUANIAN)

    assert entities["active_power_import_total"].disabled_by is None
    assert all(
        entities[key].disabled_by is er.RegistryEntryDisabler.INTEGRATION
        for key in (*TARIFFS, "active_power_import_total_tariff_4")
    )


@pytest.mark.parametrize(
    ("lines", "keys"),
    [
        pytest.param(
            DUTCH,
            [
                "active_tariff",
                "power_failures",
                "long_power_failures",
                "voltage_sags_l1",
                "voltage_swells_l1",
            ],
            id="dutch",
        ),
        pytest.param(LITHUANIAN, ["frequency"], id="lithuanian"),
    ],
)
async def test_diagnostic_fields_are_disabled(
    hass: HomeAssistant, tcp_entry: MockConfigEntry, lines: list[str], keys: list[str]
) -> None:
    """Frequency, tariff and counts are diagnostics, disabled by default."""
    entities = await _async_entities(hass, tcp_entry, lines)

    for key in keys:
        assert entities[key].entity_category is EntityCategory.DIAGNOSTIC
        assert entities[key].disabled_by is er.RegistryEntryDisabler.INTEGRATION


@pytest.mark.parametrize(
    ("lines", "keys"),
    [
        pytest.param(
            LITHUANIAN,
            [
                "reactive_power_import_total_tariff_1",
                "reactive_power_export_total_tariff_1",
                "apparent_power_import",
                "apparent_power_export",
            ],
            id="lithuanian",
        ),
        pytest.param(
            HUNGARIAN,
            [
                "reactive_power_q1",
                "reactive_power_q1_total",
                "active_power_absolute_total",
            ],
            id="hungarian",
        ),
    ],
)
async def test_other_new_fields_are_disabled(
    hass: HomeAssistant, tcp_entry: MockConfigEntry, lines: list[str], keys: list[str]
) -> None:
    """Reactive energy of each tariff, quadrants and apparent power can be enabled."""
    entities = await _async_entities(hass, tcp_entry, lines)

    for key in keys:
        assert entities[key].entity_category is None
        assert entities[key].disabled_by is er.RegistryEntryDisabler.INTEGRATION


async def test_current_average_demand_is_enabled(
    hass: HomeAssistant, tcp_entry: MockConfigEntry
) -> None:
    """Belgian and Swiss meters send the current average demand."""
    entities = await _async_entities(hass, tcp_entry, BELGIAN)

    entity = entities["active_power_import_current_average"]
    assert entity.disabled_by is None
    state = hass.states.get(entity.entity_id)
    assert state is not None
    assert (state.state, state.attributes["unit_of_measurement"]) == ("2351", "W")


async def test_live_energy_is_disabled_when_the_meter_sends_each_tariff(
    hass: HomeAssistant, tcp_entry: MockConfigEntry
) -> None:
    """The energy of the tariffs is the counter of the meter, so no estimate is used.

    Without the total, the live sensors would wait for it, and show nothing.
    """
    for _ in range(3):
        entities = await _async_entities(hass, tcp_entry, DUTCH)

    assert {
        key: entities[key].disabled_by
        for key in ("active_energy_import_estimated", "active_energy_export_estimated")
    } == dict.fromkeys(
        ("active_energy_import_estimated", "active_energy_export_estimated"),
        er.RegistryEntryDisabler.INTEGRATION,
    )
    assert entities["active_power_import_total_tariff_1"].disabled_by is None
