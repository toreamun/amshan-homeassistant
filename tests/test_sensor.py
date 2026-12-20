"""Characterisation tests for the sensor entities.

The snapshots record what users see today for meter frames from public GitHub
issues (meter ids anonymised): entity ids, unique ids, names, units, classes,
states and the device. A changed snapshot means users would see different
entities or device data.
"""

from enum import Enum
import logging
import math
from typing import Any

from freezegun.api import FrozenDateTimeFactory
from han import dlde, obis_map
import pytest
from pytest_homeassistant.common import (
    MockConfigEntry,
    mock_restore_cache,
    mock_restore_cache_with_extra_data,
)
from syrupy.assertion import SnapshotAssertion

from custom_components.amshan.const import (
    CONF_METER_INFO,
    CONF_OPTIONS_SCALE_FACTOR,
    DOMAIN,
)
from custom_components.amshan.meter_info import MeterInfo
from custom_components.amshan.sensor import (
    PARALLEL_UPDATES,
    SENSOR_TYPES,
    SIGNAL_AVAILABILITY,
    AmsHanEntity,
)
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import (
    device_registry as dr,
    dispatcher,
    entity_platform,
    entity_registry as er,
)
from homeassistant.util import dt as dt_util

from . import (
    AIDON_HOURLY,
    AIDON_REACTIVE_IMPORT_STATE,
    AIDON_REACTIVE_IMPORT_UNIQUE_ID,
    KAIFA_LONG,
    KAIFA_METER_INFO,
    KAIFA_SHORT,
    KAMSTRUP_LONG,
    assert_no_errors,
    async_receive,
    async_receive_message,
    async_setup_tcp_entry,
    enable_meter_id_sensor,
)
from .frames import p1_readout
from .p1 import P1_IDENT

KAMSTRUP_METER_ID = "7359992890941742"

# The values that P1 meters send, from three phases and with a gas meter
P1_LINES = [
    "1-3:0.2.8(50)",
    "0-0:1.0.0(261217120000W)",
    "0-0:96.1.1(4530303533303037353137303531353139)",
    "1-0:1.8.0(001234.567*kWh)",
    "1-0:2.8.0(000012.345*kWh)",
    "1-0:3.8.0(000100.001*kVArh)",
    "1-0:4.8.0(000200.002*kVArh)",
    "1-0:1.7.0(01.234*kW)",
    "1-0:2.7.0(00.000*kW)",
    "1-0:3.7.0(00.100*kVAr)",
    "1-0:4.7.0(00.000*kVAr)",
    "1-0:21.7.0(00.400*kW)",
    "1-0:41.7.0(00.410*kW)",
    "1-0:61.7.0(00.424*kW)",
    "1-0:22.7.0(00.000*kW)",
    "1-0:42.7.0(00.000*kW)",
    "1-0:62.7.0(00.000*kW)",
    "1-0:32.7.0(230.1*V)",
    "1-0:52.7.0(231.2*V)",
    "1-0:72.7.0(232.3*V)",
    "1-0:31.7.0(001.7*A)",
    "1-0:51.7.0(001.8*A)",
    "1-0:71.7.0(001.9*A)",
    "0-1:96.1.0(4730303339303031)",
]


def _plain(value: Any) -> Any:
    """Return enum members as their value, so snapshots do not show HA types."""
    return value.value if isinstance(value, Enum) else value


def _user_visible(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    device_registry: dr.DeviceRegistry,
    entry_id: str,
) -> dict[str, Any]:
    """Return what users see, leaving out registry fields that vary by HA version."""
    entities: dict[str, Any] = {}
    for entry in er.async_entries_for_config_entry(entity_registry, entry_id):
        if entry.disabled_by:
            # Disabled by default: in the registry, without a state
            entities[entry.entity_id] = {
                "unique_id": entry.unique_id,
                "disabled_by": _plain(entry.disabled_by),
            }
            continue
        state = hass.states.get(entry.entity_id)
        assert state is not None
        entities[entry.entity_id] = {
            "unique_id": entry.unique_id,
            "entity_category": _plain(entry.entity_category),
            "state": state.state,
            "attributes": {
                _plain(key): _plain(value) for key, value in state.attributes.items()
            },
        }
    devices = [
        {
            "identifiers": sorted(device.identifiers),
            "manufacturer": device.manufacturer,
            "model": device.model,
            "name": device.name,
            "serial_number": device.serial_number,
            "sw_version": device.sw_version,
        }
        for device in dr.async_entries_for_config_entry(device_registry, entry_id)
    ]
    return {"entities": dict(sorted(entities.items())), "devices": devices}


@pytest.mark.parametrize(
    "fixture",
    [AIDON_HOURLY, KAMSTRUP_LONG, KAIFA_LONG],
)
async def test_entities_from_meter_frame(
    hass: HomeAssistant,
    tcp_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    device_registry: dr.DeviceRegistry,
    snapshot: SnapshotAssertion,
    caplog: pytest.LogCaptureFixture,
    fixture: str,
) -> None:
    """A meter frame creates the same entities and device as before."""
    await async_receive(hass, tcp_entry, fixture)

    assert_no_errors(caplog)
    visible = _user_visible(hass, entity_registry, device_registry, tcp_entry.entry_id)
    assert visible == snapshot
    # No sensors without a registry entry, which the snapshot would not show
    enabled = {k for k, v in visible["entities"].items() if "disabled_by" not in v}
    assert set(hass.states.async_entity_ids("sensor")) == enabled


async def test_entities_from_p1_telegram(
    hass: HomeAssistant,
    tcp_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    device_registry: dr.DeviceRegistry,
    snapshot: SnapshotAssertion,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A P1 telegram creates the same entities and device as before.

    The first telegrams also decide whether the live energy sensors are enabled.
    """
    telegram = dlde.DataReadout(p1_readout(P1_IDENT, P1_LINES))
    assert telegram.is_valid

    for _ in range(5):
        await async_receive_message(hass, tcp_entry, telegram)

    assert_no_errors(caplog)
    visible = _user_visible(hass, entity_registry, device_registry, tcp_entry.entry_id)
    assert visible == snapshot
    enabled = {k for k, v in visible["entities"].items() if "disabled_by" not in v}
    assert set(hass.states.async_entity_ids("sensor")) == enabled

    # The meter as stored for an entry of an older version, which had none
    assert tcp_entry.data[CONF_METER_INFO] == snapshot(name="meter_info")


async def test_short_frame_updates_existing_entities(
    hass: HomeAssistant,
    tcp_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A short frame (power only) updates entities made from a long frame."""
    await async_receive(hass, tcp_entry, KAIFA_LONG)
    entity_ids = set(entity_registry.entities)
    assert hass.states.get("sensor.kaifa_active_power_import").state == "5419"

    await async_receive(hass, tcp_entry, KAIFA_SHORT)

    assert_no_errors(caplog)
    assert set(entity_registry.entities) == entity_ids
    assert hass.states.get("sensor.kaifa_active_power_import").state == "4417"
    assert hass.states.get("sensor.kaifa_voltage_l1").state == "234.2"


async def test_a_measure_without_a_sensor_is_logged_once(
    hass: HomeAssistant,
    tcp_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A measure without a sensor is logged once, and not for each list.

    The time of the meter in each long list of a Kaifa has no sensor.
    """
    caplog.set_level(logging.DEBUG, "custom_components.amshan.sensor")

    await async_receive(hass, tcp_entry, KAIFA_LONG)
    await async_receive(hass, tcp_entry, KAIFA_LONG)

    ignored = [r.getMessage() for r in caplog.records if "unhandled" in r.getMessage()]
    assert ignored == ["Ignore unhandled measure_id meter_datetime"]


async def test_short_frame_alone_creates_no_entities(
    hass: HomeAssistant,
    tcp_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A short frame has no meter id, so no entities are made from it."""
    await async_receive(hass, tcp_entry, KAIFA_SHORT)

    assert tcp_entry.runtime_data.integration.measure_queue.empty()
    assert_no_errors(caplog)
    assert not er.async_entries_for_config_entry(entity_registry, tcp_entry.entry_id)


async def test_entities_come_with_the_first_long_frame_after_short_ones(
    hass: HomeAssistant,
    tcp_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Entities are made when a long frame comes, after any number of short ones.

    A Kaifa meter sends a short list every two seconds and a long one every ten,
    so the first frames of a new entry are often short.
    """
    for _ in range(5):
        await async_receive(hass, tcp_entry, KAIFA_SHORT)
    assert not er.async_entries_for_config_entry(entity_registry, tcp_entry.entry_id)

    await async_receive(hass, tcp_entry, KAIFA_LONG)

    assert_no_errors(caplog)
    assert er.async_entries_for_config_entry(entity_registry, tcp_entry.entry_id)
    assert hass.states.get("sensor.kaifa_voltage_l1").state == "234.2"
    assert hass.states.get("sensor.kaifa_active_power_import").state == "5419"

    await async_receive(hass, tcp_entry, KAIFA_SHORT)

    assert hass.states.get("sensor.kaifa_active_power_import").state == "4417"


@pytest.mark.parametrize(
    "registered_unit",
    [
        # Registered before Home Assistant normalised kVArh to kvarh
        "kVArh",
        # Registered since then
        "kvarh",
    ],
)
async def test_reactive_energy_registered_before_device_class(
    hass: HomeAssistant,
    tcp_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    caplog: pytest.LogCaptureFixture,
    registered_unit: str,
) -> None:
    """An entity registered without the device class gets it with no unit change."""
    registered = entity_registry.async_get_or_create(
        "sensor",
        "amshan",
        AIDON_REACTIVE_IMPORT_UNIQUE_ID,
        config_entry=tcp_entry,
        suggested_object_id="aidon_reactive_power_import_total",
        original_device_class=None,
        unit_of_measurement=registered_unit,
    )

    await async_receive(hass, tcp_entry, AIDON_HOURLY)

    assert_no_errors(caplog)
    entry = entity_registry.async_get(registered.entity_id)
    assert entry is not None
    assert entry.original_device_class == "reactive_energy"
    assert entry.unit_of_measurement == "kvarh"

    # Set by Home Assistant to keep showing an old unit; kVArh and kvarh are the same
    assert "sensor.private" not in entry.options
    state = hass.states.get(registered.entity_id)
    assert state is not None
    assert state.attributes.get("unit_of_measurement") == "kvarh"
    assert state.state == AIDON_REACTIVE_IMPORT_STATE


async def test_reactive_energy_display_unit_can_be_chosen(
    hass: HomeAssistant,
    tcp_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """With the device class, users can show reactive energy in varh."""
    registered = entity_registry.async_get_or_create(
        "sensor",
        "amshan",
        AIDON_REACTIVE_IMPORT_UNIQUE_ID,
        config_entry=tcp_entry,
        suggested_object_id="aidon_reactive_power_import_total",
    )
    entity_registry.async_update_entity_options(
        registered.entity_id, "sensor", {"unit_of_measurement": "varh"}
    )

    await async_receive(hass, tcp_entry, AIDON_HOURLY)

    assert_no_errors(caplog)
    state = hass.states.get(registered.entity_id)
    assert state is not None
    assert state.attributes.get("unit_of_measurement") == "varh"
    assert float(state.state) == pytest.approx(
        float(AIDON_REACTIVE_IMPORT_STATE) * 1000
    )


@pytest.mark.usefixtures("mock_meter_connection")
async def test_hourly_sensor_does_not_restore_unavailable(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An hourly sensor that was unavailable at stop starts as unknown."""
    freezer.move_to("2026-12-08 12:30:00+00:00")
    mock_restore_cache(
        hass, [State("sensor.kaifa_active_power_import_total", "unavailable")]
    )
    entry = await async_setup_tcp_entry(hass)

    await async_receive(hass, entry, KAIFA_LONG)

    assert_no_errors(caplog)
    assert hass.states.get("sensor.kaifa_active_power_import_total").state == "unknown"


@pytest.mark.parametrize(
    ("last_reported", "expected"),
    [
        # The register came this hour with the value it had last hour
        ("2026-12-08 12:00:10+00:00", "1500.25"),
        # The last register came last hour
        ("2026-12-08 11:00:10+00:00", "unknown"),
    ],
)
@pytest.mark.usefixtures("mock_meter_connection")
async def test_hourly_value_restored_when_reported_this_hour(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
    last_reported: str,
    expected: str,
) -> None:
    """An hourly value is restored when it came this hour, also if it did not change.

    Home Assistant changes last_updated only when the value changes, as for a
    register of reactive or exported energy that stands still.
    """
    entity_id = "sensor.kamstrup_active_power_import_total"
    mock_restore_cache(
        hass,
        [
            State(
                entity_id,
                "1500.25",
                {"unit_of_measurement": "kWh"},
                last_updated=dt_util.parse_datetime("2026-12-08 11:00:10+00:00"),
                last_reported=dt_util.parse_datetime(last_reported),
            )
        ],
    )
    freezer.move_to("2026-12-08 12:40:00+00:00")
    entry = await async_setup_tcp_entry(hass)

    await async_receive(hass, entry, KAMSTRUP_LONG)

    assert_no_errors(caplog)
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == expected


@pytest.mark.usefixtures("mock_meter_connection")
async def test_scale_factor_option(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """The scale factor applies to power and current, not to voltage or ids."""
    enable_meter_id_sensor(entity_registry, "Kaifa")
    entry = await async_setup_tcp_entry(hass, {CONF_OPTIONS_SCALE_FACTOR: 2.0})

    await async_receive(hass, entry, KAIFA_LONG)

    assert hass.states.get("sensor.kaifa_active_power_import").state == "10838"
    assert hass.states.get("sensor.kaifa_reactive_power_export").state == "1070"
    assert hass.states.get("sensor.kaifa_current_l2").state == "45.484"
    assert hass.states.get("sensor.kaifa_voltage_l1").state == "234.2"
    assert hass.states.get("sensor.kaifa_meter_id").state == "7359992890941742"


@pytest.mark.usefixtures("mock_meter_connection")
async def test_entries_do_not_update_each_others_sensors(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A frame to one entry does not update the sensors of another entry.

    The two fixtures have the same fake meter id, like two meters without a meter
    id, which both have none.
    """
    enable_meter_id_sensor(entity_registry, "Kamstrup")
    enable_meter_id_sensor(entity_registry, "Kaifa")
    kamstrup = await async_setup_tcp_entry(hass, entry_id="01JAMSHANTESTENTRYKAMSTRUP")
    kaifa = await async_setup_tcp_entry(hass, entry_id="01JAMSHANTESTENTRYKAIFA000")
    await async_receive(hass, kamstrup, KAMSTRUP_LONG)

    await async_receive(hass, kaifa, KAIFA_LONG)

    assert (
        hass.states.get("sensor.kaifa_meter_id").state
        == hass.states.get("sensor.kamstrup_meter_id").state
    )
    assert hass.states.get("sensor.kaifa_active_power_import").state == "5419"
    assert hass.states.get("sensor.kamstrup_active_power_import").state == "396"
    assert_no_errors(caplog)


def _register_kamstrup_entity(
    entity_registry: er.EntityRegistry, key: str, shown_unit: str
) -> str:
    """Register an hourly sensor, shown in a unit users chose."""
    entity_id = f"sensor.kamstrup_{key}"
    entity_registry.async_get_or_create(
        "sensor",
        "amshan",
        f"Kamstrup-{KAMSTRUP_METER_ID}-{key}",
        suggested_object_id=f"kamstrup_{key}",
    )
    if shown_unit not in {"kWh", "kvarh"}:
        entity_registry.async_update_entity_options(
            entity_id, "sensor", {"unit_of_measurement": shown_unit}
        )
    return entity_id


@pytest.mark.parametrize(
    ("key", "native_unit", "shown_unit", "shown_value"),
    [
        ("active_power_import_total", "kWh", "kWh", 1500.25),
        ("active_power_import_total", "kWh", "Wh", 1500250),
        ("reactive_power_import_total", "kvarh", "varh", 1500250),
    ],
)
@pytest.mark.usefixtures("mock_meter_connection")
async def test_hourly_value_restored_in_the_shown_unit(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
    key: str,
    native_unit: str,
    shown_unit: str,
    shown_value: float,
) -> None:
    """A value restored within the hour shows as before, in the unit users chose."""
    freezer.move_to("2026-12-08 12:30:00+00:00")
    entity_id = _register_kamstrup_entity(entity_registry, key, shown_unit)
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(entity_id, str(shown_value), {"unit_of_measurement": shown_unit}),
                {"native_value": 1500.25, "native_unit_of_measurement": native_unit},
            )
        ],
    )
    freezer.move_to("2026-12-08 12:40:00+00:00")
    entry = await async_setup_tcp_entry(hass)

    await async_receive(hass, entry, KAMSTRUP_LONG)

    assert_no_errors(caplog)
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.attributes.get("unit_of_measurement") == shown_unit
    assert float(state.state) == pytest.approx(shown_value, abs=0.001)


@pytest.mark.parametrize(
    "stored",
    [
        # Stored in another native unit than the sensor has
        {"native_value": 1500250, "native_unit_of_measurement": "Wh"},
        # Not a value a sensor can have
        {"native_value": True, "native_unit_of_measurement": "kWh"},
    ],
)
@pytest.mark.usefixtures("mock_meter_connection")
async def test_hourly_value_stored_that_cannot_be_shown_is_not_used(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    freezer: FrozenDateTimeFactory,
    stored: dict[str, Any],
) -> None:
    """A stored value that is not a number in the native unit is not restored."""
    freezer.move_to("2026-12-08 12:30:00+00:00")
    entity_id = _register_kamstrup_entity(
        entity_registry, "active_power_import_total", "kWh"
    )
    mock_restore_cache_with_extra_data(
        hass, [(State(entity_id, "1500.25", {"unit_of_measurement": "kWh"}), stored)]
    )
    freezer.move_to("2026-12-08 12:40:00+00:00")
    entry = await async_setup_tcp_entry(hass)

    await async_receive(hass, entry, KAMSTRUP_LONG)

    assert hass.states.get(entity_id).state == "unknown"


@pytest.mark.xfail(
    reason="A stored register that cannot be a meter reading is restored", strict=True
)
@pytest.mark.parametrize(
    "native_value",
    [
        pytest.param(-1500.25, id="negative"),
        pytest.param(math.nan, id="nan"),
        pytest.param(math.inf, id="inf"),
        pytest.param("-1500.25", id="negative-text"),
        pytest.param("not a number", id="text"),
    ],
)
@pytest.mark.usefixtures("mock_meter_connection")
async def test_hourly_value_stored_that_cannot_be_a_reading_is_not_used(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    freezer: FrozenDateTimeFactory,
    native_value: float | str,
) -> None:
    """A stored register that is negative or not a finite number is not restored.

    An energy register counts up from 0, so the meter never sends such a value.
    """
    freezer.move_to("2026-12-08 12:30:00+00:00")
    entity_id = _register_kamstrup_entity(
        entity_registry, "active_power_import_total", "kWh"
    )
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(entity_id, str(native_value), {"unit_of_measurement": "kWh"}),
                {"native_value": native_value, "native_unit_of_measurement": "kWh"},
            )
        ],
    )
    freezer.move_to("2026-12-08 12:40:00+00:00")
    entry = await async_setup_tcp_entry(hass)

    await async_receive(hass, entry, KAMSTRUP_LONG)

    assert hass.states.get(entity_id).state == "unknown"


@pytest.mark.xfail(
    reason="A stored register that cannot be a meter reading is restored", strict=True
)
@pytest.mark.parametrize("stored_state", ["-1500.25", "nan", "inf"])
@pytest.mark.usefixtures("mock_meter_connection")
async def test_hourly_state_from_an_older_version_that_cannot_be_a_reading_is_not_used(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    freezer: FrozenDateTimeFactory,
    stored_state: str,
) -> None:
    """A state stored by an older version that cannot be a reading is not restored."""
    freezer.move_to("2026-12-08 12:30:00+00:00")
    entity_id = _register_kamstrup_entity(
        entity_registry, "active_power_import_total", "kWh"
    )
    mock_restore_cache(
        hass, [State(entity_id, stored_state, {"unit_of_measurement": "kWh"})]
    )
    freezer.move_to("2026-12-08 12:40:00+00:00")
    entry = await async_setup_tcp_entry(hass)

    await async_receive(hass, entry, KAMSTRUP_LONG)

    assert hass.states.get(entity_id).state == "unknown"


@pytest.mark.parametrize(
    ("shown_unit", "stored_state", "expected"),
    [
        ("kWh", "1500.25", "1500.25"),
        # The shown value cannot be read as the native value
        ("Wh", "1500250", "unknown"),
    ],
)
@pytest.mark.usefixtures("mock_meter_connection")
async def test_hourly_value_stored_by_an_older_version(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
    shown_unit: str,
    stored_state: str,
    expected: str,
) -> None:
    """A state stored without the native value is used only in the native unit.

    Versions before stored only the state, which is in the unit users chose.
    """
    freezer.move_to("2026-12-08 12:30:00+00:00")
    entity_id = _register_kamstrup_entity(
        entity_registry, "active_power_import_total", shown_unit
    )
    mock_restore_cache(
        hass, [State(entity_id, stored_state, {"unit_of_measurement": shown_unit})]
    )
    freezer.move_to("2026-12-08 12:40:00+00:00")
    entry = await async_setup_tcp_entry(hass)

    await async_receive(hass, entry, KAMSTRUP_LONG)

    assert_no_errors(caplog)
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == expected


@pytest.mark.usefixtures("mock_meter_connection")
@pytest.mark.parametrize("stored", [None, math.inf, 0.0])
async def test_scale_factor_that_cannot_be_a_ratio_is_not_used(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture, stored: float | None
) -> None:
    """A stored scale factor that is not finite and above 0 is not used.

    Older versions stored 0 and infinity, which JSON gives back as null.
    """
    entry = await async_setup_tcp_entry(hass, {CONF_OPTIONS_SCALE_FACTOR: stored})

    await async_receive(hass, entry, KAIFA_LONG)

    assert hass.states.get("sensor.kaifa_active_power_import").state == "5419"
    assert_no_errors(caplog)
    warnings = [
        r.getMessage()
        for r in caplog.records
        if r.name == "custom_components.amshan.sensor" and r.levelno == logging.WARNING
    ]
    expected = (
        f"The scale factor {stored} is not a number above 0, so 1 is used. Set it "
        "in the options of the integration"
    )
    assert warnings == [expected]


async def test_energy_keeps_whole_watt_hours(
    hass: HomeAssistant,
    tcp_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Energy keeps whole Wh (here varh), so a reading is not up to 5 Wh off."""
    await async_receive(hass, tcp_entry, AIDON_HOURLY)

    assert_no_errors(caplog)
    entity_id = entity_registry.async_get_entity_id(
        "sensor", "amshan", AIDON_REACTIVE_IMPORT_UNIQUE_ID
    )
    assert entity_id is not None
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == AIDON_REACTIVE_IMPORT_STATE == "11022.844"


# Decimals shown by default, by unit: energy as the integration suggests, the others
# as Home Assistant shows their device class. Users can choose other in the entity
# settings
DISPLAY_PRECISION = {"W": 0, "var": 0, "A": 2, "V": 0, "kWh": 2, "kvarh": 2}


@pytest.mark.parametrize("fixture", [AIDON_HOURLY, KAIFA_LONG])
async def test_suggested_display_precision(
    hass: HomeAssistant,
    tcp_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    caplog: pytest.LogCaptureFixture,
    fixture: str,
) -> None:
    """Numbers in the default units are shown with as many decimals as before."""
    await async_receive(hass, tcp_entry, fixture)

    assert_no_errors(caplog)
    shown = [
        (
            entry.unit_of_measurement,
            entry.options.get("sensor", {}).get("suggested_display_precision"),
        )
        for entry in er.async_entries_for_config_entry(
            entity_registry, tcp_entry.entry_id
        )
        # Set when the entity is added, so not for one disabled by default
        if not entry.disabled_by
    ]
    assert shown
    for unit, precision in shown:
        assert precision == DISPLAY_PRECISION.get(unit), unit


async def test_chosen_display_precision_is_kept(
    hass: HomeAssistant,
    tcp_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Decimals a user has chosen for energy go before the suggested ones."""
    registered = entity_registry.async_get_or_create(
        "sensor",
        "amshan",
        AIDON_REACTIVE_IMPORT_UNIQUE_ID,
        config_entry=tcp_entry,
        suggested_object_id="aidon_reactive_power_import_total",
    )
    entity_registry.async_update_entity_options(
        registered.entity_id, "sensor", {"display_precision": 1}
    )

    await async_receive(hass, tcp_entry, AIDON_HOURLY)

    assert_no_errors(caplog)
    entry = entity_registry.async_get(registered.entity_id)
    assert entry is not None
    assert entry.options["sensor"] == {
        "display_precision": 1,
        "suggested_display_precision": 2,
    }


@pytest.mark.usefixtures("mock_meter_connection")
async def test_scaled_energy_is_rounded_to_whole_watt_hours(
    hass: HomeAssistant,
) -> None:
    """Energy is rounded to whole Wh after the scale factor."""
    entry = await async_setup_tcp_entry(hass, {CONF_OPTIONS_SCALE_FACTOR: 0.3})

    await async_receive(hass, entry, AIDON_HOURLY)

    # 44547043 Wh * 0.3 = 13364112.9 Wh
    assert hass.states.get("sensor.aidon_active_power_import_total").state == (
        "13364.113"
    )


@pytest.mark.parametrize(
    ("fixture", "name", "serial_number"),
    [
        (KAIFA_LONG, "Kaifa MA304H3E", "7359992890941742"),
        (AIDON_HOURLY, "Aidon", None),
    ],
)
async def test_device_card(
    hass: HomeAssistant,
    tcp_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
    fixture: str,
    name: str,
    serial_number: str | None,
) -> None:
    """The device shows the meter id as serial number, and no list version."""
    await async_receive(hass, tcp_entry, fixture)

    [device] = dr.async_entries_for_config_entry(device_registry, tcp_entry.entry_id)
    assert device.name == name
    assert device.serial_number == serial_number
    assert device.sw_version is None


async def test_device_no_longer_shows_the_list_version_as_firmware(
    hass: HomeAssistant,
    tcp_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
) -> None:
    """A device from an earlier version loses the list version it showed as firmware."""
    device_registry.async_get_or_create(
        config_entry_id=tcp_entry.entry_id,
        identifiers={("amshan", "kaifa-ma304h3e-7359992890941742")},
        name="Kaifa MA304H3E",
        sw_version="KFM_001",
    )

    await async_receive(hass, tcp_entry, KAIFA_LONG)

    [device] = dr.async_entries_for_config_entry(device_registry, tcp_entry.entry_id)
    assert device.sw_version is None


@pytest.mark.parametrize(
    ("meter_info", "unique_id"),
    [
        (
            MeterInfo(None, "ABC", None, "XYZ", None, "5"),
            "None-5-active_power_import",
        ),
        (
            MeterInfo(None, "ABC", None, "XYZ", None, None),
            "CEID-01JAMSHANTESTENTRY00000000-{'ABC'}XYZ-active_power_import",
        ),
        (
            MeterInfo("Aidon", None, None, None, None, None),
            "CEID-01JAMSHANTESTENTRY00000000-{'Aidon'}None-active_power_import",
        ),
    ],
    ids=["manufacturer-id-and-meter-id", "manufacturer-id-only", "manufacturer-only"],
)
async def test_unique_id_is_kept(
    hass: HomeAssistant,
    tcp_entry: MockConfigEntry,
    meter_info: MeterInfo,
    unique_id: str,
) -> None:
    """Unique ids keep the form earlier versions gave them, odd as it is."""
    entity = AmsHanEntity(
        SENSOR_TYPES["active_power_import"],
        {"meter_manufacturer_id": "ABC"},
        1.0,
        meter_info,
        tcp_entry,
    )

    assert entity.unique_id == unique_id
    # The meter pushes its data, so Home Assistant must not poll the sensor
    assert not entity.should_poll


def test_sensor_platform_does_not_limit_parallel_updates() -> None:
    """The meter pushes its data, so updates of the sensors are not limited."""
    assert PARALLEL_UPDATES == 0


@pytest.mark.usefixtures("mock_meter_connection")
@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("active_power_import", "396"),
        ("active_power_import_total", "1234.567"),
        ("active_energy_import_estimated", "1234.567"),
    ],
)
async def test_new_entity_id_is_taken_in_place(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
    key: str,
    value: str,
) -> None:
    """A sensor given a new entity id keeps its value and signals, not added again.

    The hourly and the live energy sensor show a restored value, as the frame has
    no hourly list.
    """
    freezer.move_to("2026-12-08 12:30:00+00:00")
    entity_id = f"sensor.kamstrup_{key}"
    # The frame has no hourly list, so the energy sensors show the restored value
    state = State(entity_id, value, {"unit_of_measurement": "kWh"})
    if key == "active_power_import_total":
        mock_restore_cache(hass, [state])
    elif key == "active_energy_import_estimated":
        mock_restore_cache_with_extra_data(hass, [(state, {"shown": float(value)})])
    freezer.move_to("2026-12-08 12:40:00+00:00")
    entry = await async_setup_tcp_entry(hass)
    await async_receive(hass, entry, KAMSTRUP_LONG)
    assert hass.states.get(entity_id).state == value
    entity = entity_platform.async_get_platforms(hass, DOMAIN)[0].entities[entity_id]
    removed: list[bool] = []
    entity.async_on_remove(lambda: removed.append(True))

    entity_registry.async_update_entity(entity_id, new_entity_id=f"{entity_id}_new")
    await hass.async_block_till_done()

    assert not removed
    assert hass.states.get(entity_id) is None
    assert hass.states.get(f"{entity_id}_new").state == value

    # The signals of the entry still reach the sensor under its new id
    dispatcher.async_dispatcher_send(
        hass,
        SIGNAL_AVAILABILITY.format(entry.entry_id),
        False,  # noqa: FBT003
    )
    await hass.async_block_till_done()

    assert_no_errors(caplog)
    assert hass.states.get(entity_id) is None
    assert hass.states.get(f"{entity_id}_new").state == "unavailable"


# The meter information, which the device card and the diagnostics show
METER_INFO_KEYS = {
    obis_map.FIELD_METER_ID,
    obis_map.FIELD_METER_MANUFACTURER,
    obis_map.FIELD_METER_MANUFACTURER_ID,
    obis_map.FIELD_METER_TYPE,
    obis_map.FIELD_OBIS_LIST_VER_ID,
}


def test_meter_information_sensors_are_disabled_by_default() -> None:
    """Each sensor of the meter information is added disabled."""
    enabled = [
        key
        for key in METER_INFO_KEYS
        if SENSOR_TYPES[key].entity_registry_enabled_default
    ]

    assert enabled == []


async def test_meter_information_sensors_from_a_meter_are_disabled(
    hass: HomeAssistant,
    tcp_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    """The sensors of the meter information that a meter sends have no state."""
    await async_receive(hass, tcp_entry, KAIFA_LONG)

    entities = [
        entity
        for entity in er.async_entries_for_config_entry(
            entity_registry, tcp_entry.entry_id
        )
        if entity.unique_id.rsplit("-", 1)[-1] in METER_INFO_KEYS
    ]
    # The Kaifa list has no manufacturer ID
    assert len(entities) == len(METER_INFO_KEYS) - 1
    for entity in entities:
        assert entity.disabled_by is er.RegistryEntryDisabler.INTEGRATION, entity
        assert hass.states.get(entity.entity_id) is None, entity


async def test_meter_information_sensor_enabled_before_is_kept(
    hass: HomeAssistant,
    tcp_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    """A meter information sensor in the registry already, enabled, stays enabled.

    As one from an earlier version, where these sensors were enabled.
    """
    enable_meter_id_sensor(entity_registry, "Kaifa", tcp_entry)

    await async_receive(hass, tcp_entry, KAIFA_LONG)

    registered = entity_registry.async_get("sensor.kaifa_meter_id")
    assert registered is not None
    assert registered.disabled_by is None
    assert (
        hass.states.get("sensor.kaifa_meter_id").state == KAIFA_METER_INFO["meter_id"]
    )
