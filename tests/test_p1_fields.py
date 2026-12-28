"""Tests of the sensors of P1 fields that han 2.6 names.

The telegrams follow the examples of the dsmr_parser tests: Dutch meters send the
energy of tariffs 1 and 2 and no total, Lithuanian meters the total and four
tariffs, with frequency and counts, Hungarian meters the quadrants and the sum of
import and export, and Belgian meters the current average demand.
"""

from han import dlde
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.amshan.sensor import LISTS_WITH_REGISTER, SENSOR_TYPES
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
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
# The total of import, and the tariffs of export only
EXPORT_TARIFFS = [
    *COMMON,
    "1-0:1.8.0(002000.000*kWh)",
    "1-0:2.8.1(000012.345*kWh)",
    "1-0:2.8.2(000001.234*kWh)",
]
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
    assert state.attributes["device_class"] == "energy"


async def test_energy_of_each_tariff_is_disabled_beside_a_total(
    hass: HomeAssistant, tcp_entry: MockConfigEntry
) -> None:
    """Meters that send the total keep it, and the tariffs are disabled."""
    entities = await _async_entities(hass, tcp_entry, LITHUANIAN)

    assert entities["active_power_import_total"].disabled_by is None
    assert all(
        entities[key].disabled_by is er.RegistryEntryDisabler.INTEGRATION
        for key in (*TARIFFS, "active_power_import_total_tariff_4")
    )


@pytest.mark.parametrize(
    ("lines", "keys", "category"),
    [
        # Frequency, tariff and counts are diagnostics
        pytest.param(
            DUTCH,
            [
                "active_tariff",
                "power_failures",
                "long_power_failures",
                "voltage_sags_l1",
                "voltage_swells_l1",
            ],
            EntityCategory.DIAGNOSTIC,
            id="dutch-diagnostics",
        ),
        pytest.param(
            LITHUANIAN, ["frequency"], EntityCategory.DIAGNOSTIC, id="frequency"
        ),
        # Reactive energy of each tariff, quadrants and apparent power are measurements,
        # not diagnostics
        pytest.param(
            LITHUANIAN,
            [
                "reactive_power_import_total_tariff_1",
                "reactive_power_export_total_tariff_1",
                "apparent_power_import",
                "apparent_power_export",
            ],
            None,
            id="lithuanian-values",
        ),
        pytest.param(
            HUNGARIAN,
            [
                "reactive_power_q1",
                "reactive_power_q1_total",
                "active_power_absolute_total",
            ],
            None,
            id="hungarian-values",
        ),
    ],
)
async def test_rarely_needed_fields_are_disabled(
    hass: HomeAssistant,
    tcp_entry: MockConfigEntry,
    lines: list[str],
    keys: list[str],
    category: EntityCategory | None,
) -> None:
    """These sensors are disabled by the integration, so the user can enable them."""
    entities = await _async_entities(hass, tcp_entry, lines)

    for key in keys:
        assert entities[key].entity_category is category
        assert entities[key].disabled_by is er.RegistryEntryDisabler.INTEGRATION


async def test_current_average_demand_is_enabled(
    hass: HomeAssistant, tcp_entry: MockConfigEntry
) -> None:
    """The current average demand, as Belgian and Swiss meters send it, is in W."""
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
    for _ in range(LISTS_WITH_REGISTER):
        entities = await _async_entities(hass, tcp_entry, DUTCH)

    assert all(
        entities[key].disabled_by is er.RegistryEntryDisabler.INTEGRATION
        for key in ("active_energy_import_estimated", "active_energy_export_estimated")
    )
    assert entities["active_power_import_total_tariff_1"].disabled_by is None


async def test_each_direction_is_decided_by_its_own_total(
    hass: HomeAssistant, tcp_entry: MockConfigEntry
) -> None:
    """The total of import does not disable the tariffs of export, nor the reverse.

    The live energy of export is disabled by its tariffs, and that of import by the
    total.
    """
    for _ in range(LISTS_WITH_REGISTER):
        entities = await _async_entities(hass, tcp_entry, EXPORT_TARIFFS)

    assert entities["active_power_export_total_tariff_1"].disabled_by is None
    assert all(
        entities[key].disabled_by is er.RegistryEntryDisabler.INTEGRATION
        for key in ("active_energy_import_estimated", "active_energy_export_estimated")
    )


async def test_live_energy_is_enabled_by_a_list_without_the_tariffs(
    hass: HomeAssistant, tcp_entry: MockConfigEntry
) -> None:
    """A list with the tariffs does not decide it, as with the register.

    The live sensors are made from the next list without them.
    """
    await _async_entities(hass, tcp_entry, DUTCH)
    entities = await _async_entities(hass, tcp_entry, [*COMMON, "1-0:1.7.0(01.234*kW)"])

    assert entities["active_energy_import_estimated"].disabled_by is None


async def test_energy_of_a_tariff_without_a_unit_shows_no_value(
    hass: HomeAssistant, tcp_entry: MockConfigEntry
) -> None:
    """The library keeps a value without a unit as text, in a scale not known."""
    entities = await _async_entities(
        hass, tcp_entry, [*COMMON, "1-0:1.8.1(001234.567)", "1-0:1.8.2(000765.432*kWh)"]
    )

    state = hass.states.get(entities["active_power_import_total_tariff_1"].entity_id)
    assert state is not None
    assert state.state == "unknown"


@pytest.mark.parametrize(
    ("keys", "device_class", "unit", "state_class", "scale"),
    [
        (
            [
                "active_power_import_total_tariff_4",
                "active_power_export_total_tariff_4",
                "active_power_absolute_total",
            ],
            SensorDeviceClass.ENERGY,
            "kWh",
            SensorStateClass.TOTAL_INCREASING,
            0.001,
        ),
        (
            [
                "reactive_power_import_total_tariff_4",
                "reactive_power_export_total_tariff_4",
                "reactive_power_q4_total",
            ],
            SensorDeviceClass.REACTIVE_ENERGY,
            "kvarh",
            SensorStateClass.TOTAL_INCREASING,
            0.001,
        ),
        (
            ["reactive_power_q4"],
            SensorDeviceClass.REACTIVE_POWER,
            "var",
            SensorStateClass.MEASUREMENT,
            None,
        ),
        (
            ["apparent_power_import", "apparent_power_export"],
            SensorDeviceClass.APPARENT_POWER,
            "VA",
            SensorStateClass.MEASUREMENT,
            None,
        ),
        (
            ["active_power_import_current_average"],
            SensorDeviceClass.POWER,
            "W",
            SensorStateClass.MEASUREMENT,
            None,
        ),
        (
            ["frequency"],
            SensorDeviceClass.FREQUENCY,
            "Hz",
            SensorStateClass.MEASUREMENT,
            None,
        ),
        (
            ["power_failures", "voltage_swells_l3"],
            None,
            None,
            SensorStateClass.TOTAL_INCREASING,
            None,
        ),
        (["active_tariff"], None, None, None, None),
    ],
)
def test_sensors_of_the_new_fields_have_the_unit_of_the_values(
    keys: list[str],
    device_class: SensorDeviceClass | None,
    unit: str | None,
    state_class: SensorStateClass | None,
    scale: float | None,
) -> None:
    """The library gives Wh, varh, var, VA, W, Hz and counts; energy is in kWh.

    The numbers are shown only as numbers: a value han keeps as text is left out.
    """
    for key in keys:
        description = SENSOR_TYPES[key]
        assert (
            description.device_class,
            description.native_unit_of_measurement,
            description.state_class,
            description.scale,
        ) == (device_class, unit, state_class, scale), key
        assert description.numbers_only is (unit is not None), key


async def test_a_total_that_is_not_a_number_does_not_disable_the_tariffs(
    hass: HomeAssistant, tcp_entry: MockConfigEntry
) -> None:
    """A total without a unit is kept as text and shows nothing, as the tariffs would.

    The tariffs that can be shown are then the counter of the meter.
    """
    entities = await _async_entities(
        hass, tcp_entry, [*COMMON, "1-0:1.8.0(002000.000)", "1-0:1.8.1(001234.567*kWh)"]
    )

    assert entities["active_power_import_total_tariff_1"].disabled_by is None


async def test_hourly_sensors_are_made_only_for_the_registers_a_p1_meter_sends(
    hass: HomeAssistant, tcp_entry: MockConfigEntry
) -> None:
    """Each P1 telegram has every register the meter sends, so no hourly list comes.

    A meter that sends only the tariffs would get hourly sensors that show nothing.
    """
    entities = await _async_entities(hass, tcp_entry, DUTCH)

    assert (
        not {
            "active_power_import_total",
            "active_power_export_total",
            "reactive_power_import_total",
            "reactive_power_export_total",
        }
        & entities.keys()
    )


async def test_hourly_sensor_of_a_register_a_p1_meter_sends_is_made(
    hass: HomeAssistant, tcp_entry: MockConfigEntry
) -> None:
    """The total of a Lithuanian meter is made, and registers it does not send not."""
    entities = await _async_entities(hass, tcp_entry, LITHUANIAN)

    assert entities["active_power_import_total"].disabled_by is None
    assert "reactive_power_import_total" not in entities


async def test_p1_telegram_without_voltage_makes_sensors(
    hass: HomeAssistant, tcp_entry: MockConfigEntry
) -> None:
    """Older Dutch meters (DSMR 4.0) send no voltage.

    A P1 telegram is the whole list each time, unlike the short DLMS lists, so the
    sensors are made from it.
    """
    entities = await _async_entities(
        hass,
        tcp_entry,
        [
            "0-0:96.1.1(4530303533303037353137303531353139)",
            "1-0:1.8.1(001234.567*kWh)",
            "1-0:1.8.2(000765.432*kWh)",
            "1-0:1.7.0(01.193*kW)",
        ],
    )

    assert entities["active_power_import_total_tariff_1"].disabled_by is None
    state = hass.states.get(entities["active_power_import"].entity_id)
    assert state is not None
    assert state.state == "1193"
