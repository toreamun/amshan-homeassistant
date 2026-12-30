"""Tests for lists from another meter than the one stored in the config entry."""

from typing import Any

from freezegun.api import FrozenDateTimeFactory
from han import dlde, hdlc
import pytest
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_mqtt_message,
    async_fire_time_changed,
)

from custom_components.amshan.const import (
    CONF_CONNECTION_CONFIG,
    CONF_CONNECTION_TYPE,
    CONF_METER_INFO,
    CONF_MQTT_TOPICS,
    DOMAIN,
)
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from . import (
    AIDON_HOURLY,
    KAIFA_LONG,
    KAIFA_METER_INFO,
    KAIFA_SHORT,
    assert_no_errors,
    async_receive,
    async_receive_message,
    read_fixture_bytes,
    tcp_data,
)
from .frames import checksum, p1_envelope, p1_readout
from .p1 import (
    GAS_METER_ID,
    NEW_GAS_METER_ID,
    OTHER_ELECTRICITY_METER_ID,
    P1_IDENT,
    P1_STORED,
    p1_with_gas_meter,
)

KAIFA_METER_ID = "7359992890941742"
# A meter id that none of the fixtures has
STORED_METER_ID = "6970631401234567"
AIDON_VOLTAGE = "sensor.aidon_voltage_l1"
ANOTHER_METER_LOG = "another meter ID"


async def _async_setup(
    hass: HomeAssistant, meter_info: dict[str, Any] | None
) -> MockConfigEntry:
    data = tcp_data()
    if meter_info is not None:
        data[CONF_METER_INFO] = meter_info
    entry = MockConfigEntry(domain=DOMAIN, version=3, data=data)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _stored(meter_id: str | None) -> dict[str, Any]:
    return {**KAIFA_METER_INFO, "meter_id": meter_id}


def _kaifa_long_from(meter_id: str) -> hdlc.HdlcFrame:
    """Return the long Kaifa list as sent by a meter with another meter id."""
    raw = read_fixture_bytes(KAIFA_LONG)
    body = raw[1:-3].replace(KAIFA_METER_ID.encode(), meter_id.encode())
    assert body != raw[1:-3]
    [frame] = hdlc.HdlcFrameReader(
        use_octet_stuffing=False, use_abort_sequence=False
    ).read(b"\x7e" + body + checksum(body) + b"\x7e")
    assert frame.is_valid
    return frame


async def _async_receive_frame(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    frame: hdlc.HdlcFrame | dlde.DataReadout,
) -> None:
    await async_receive_message(hass, entry, frame)


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage() for r in caplog.records if ANOTHER_METER_LOG in r.getMessage()
    ]


@pytest.mark.usefixtures("mock_meter_connection")
async def test_list_from_another_meter_creates_no_sensors(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A list with another meter id than the stored one is ignored, with one warning.

    The warning does not show the meter ids.
    """
    entry = await _async_setup(hass, _stored(STORED_METER_ID))

    await async_receive(hass, entry, KAIFA_LONG)
    await async_receive(hass, entry, KAIFA_LONG)

    assert not er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    [warning] = _warnings(caplog)
    assert KAIFA_METER_ID not in warning
    assert STORED_METER_ID not in warning
    assert_no_errors(caplog)


@pytest.mark.usefixtures("mock_meter_connection")
async def test_list_from_another_meter_does_not_update_sensors(
    hass: HomeAssistant,
) -> None:
    """A list from another meter does not change the values of the sensors.

    The Aidon list has no meter id, so it is used.
    """
    entry = await _async_setup(hass, _stored(STORED_METER_ID))
    await async_receive(hass, entry, AIDON_HOURLY)
    voltage = hass.states.get(AIDON_VOLTAGE).state

    await async_receive(hass, entry, KAIFA_LONG)

    assert hass.states.get(AIDON_VOLTAGE).state == voltage


@pytest.mark.usefixtures("mock_meter_connection")
async def test_lists_from_another_meter_do_not_keep_sensors_available(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Sensors become unavailable when only another meter sends."""
    entry = await _async_setup(hass, _stored(STORED_METER_ID))
    await async_receive(hass, entry, AIDON_HOURLY)

    freezer.tick(58)
    await async_receive(hass, entry, KAIFA_LONG)
    freezer.tick(3)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    assert hass.states.get(AIDON_VOLTAGE).state == STATE_UNAVAILABLE


@pytest.mark.usefixtures("mock_meter_connection")
async def test_list_from_the_stored_meter_is_used(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A list with the stored meter id, or without a meter id, is used."""
    entry = await _async_setup(hass, _stored(KAIFA_METER_ID))

    await async_receive(hass, entry, KAIFA_LONG)
    await async_receive(hass, entry, KAIFA_SHORT)

    assert hass.states.get("sensor.kaifa_voltage_l1") is not None
    assert hass.states.get("sensor.kaifa_active_power_import").state == "4417"
    assert not _warnings(caplog)


@pytest.mark.parametrize("meter_info", [None, _stored(None)], ids=["none", "no-id"])
@pytest.mark.usefixtures("mock_meter_connection")
async def test_any_meter_is_used_without_a_stored_meter_id(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture, meter_info: Any
) -> None:
    """Without a stored meter id there is nothing to compare with."""
    entry = await _async_setup(hass, meter_info)

    await async_receive(hass, entry, KAIFA_LONG)

    assert hass.states.get("sensor.kaifa_voltage_l1") is not None
    assert not _warnings(caplog)


@pytest.mark.usefixtures("mock_meter_connection")
async def test_entry_without_meter_info_ignores_another_meter_after_storing(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """An older entry stores the meter id of its first list and uses it at once."""
    entry = await _async_setup(hass, None)
    await async_receive(hass, entry, KAIFA_LONG)
    assert entry.data[CONF_METER_INFO]["meter_id"] == KAIFA_METER_ID
    voltage = hass.states.get("sensor.kaifa_voltage_l1").state

    await _async_receive_frame(hass, entry, _kaifa_long_from(STORED_METER_ID))

    assert hass.states.get("sensor.kaifa_voltage_l1").state == voltage
    assert len(_warnings(caplog)) == 1


@pytest.mark.usefixtures("mock_meter_connection")
async def test_another_meter_is_warned_about_again_after_reload(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """The warning comes once for each run of the entry."""
    entry = await _async_setup(hass, _stored(STORED_METER_ID))
    await async_receive(hass, entry, KAIFA_LONG)
    await async_receive(hass, entry, KAIFA_LONG)
    assert len(_warnings(caplog)) == 1

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await async_receive(hass, entry, KAIFA_LONG)

    assert len(_warnings(caplog)) == 2


@pytest.mark.usefixtures("mock_meter_connection")
async def test_short_list_after_another_meter_is_not_used(
    hass: HomeAssistant,
) -> None:
    """A short list after a list from another meter is likely from that meter too.

    As when the meter has been replaced by one of the same make: its long lists are
    ignored, while its short lists change the power and keep all sensors available.
    """
    entry = await _async_setup(hass, _stored(KAIFA_METER_ID))
    await async_receive(hass, entry, KAIFA_LONG)
    power = hass.states.get("sensor.kaifa_active_power_import").state

    await _async_receive_frame(hass, entry, _kaifa_long_from(STORED_METER_ID))
    await async_receive(hass, entry, KAIFA_SHORT)

    assert hass.states.get("sensor.kaifa_active_power_import").state == power


@pytest.mark.usefixtures("mock_meter_connection")
async def test_short_list_is_used_again_after_the_stored_meter(
    hass: HomeAssistant,
) -> None:
    """A short list is used again once a list with the stored meter id has come."""
    entry = await _async_setup(hass, _stored(KAIFA_METER_ID))
    await async_receive(hass, entry, KAIFA_LONG)
    await _async_receive_frame(hass, entry, _kaifa_long_from(STORED_METER_ID))
    await async_receive(hass, entry, KAIFA_SHORT)
    assert hass.states.get("sensor.kaifa_active_power_import").state == "5419"

    await async_receive(hass, entry, KAIFA_LONG)
    await async_receive(hass, entry, KAIFA_SHORT)

    assert hass.states.get("sensor.kaifa_active_power_import").state == "4417"


def _unique_ids(hass: HomeAssistant, entry: MockConfigEntry) -> list[str]:
    return [
        e.unique_id
        for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    ]


@pytest.mark.usefixtures("mock_meter_connection")
async def test_p1_with_a_new_device_on_its_m_bus_is_still_used(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A P1 meter whose gas meter is replaced is the same meter.

    The id of an M-Bus device, such as a gas meter, comes as the meter id of a P1
    telegram, and is stored as such. When the device is replaced, the electricity
    meter is the same.
    """
    entry = await _async_setup(hass, P1_STORED)
    await _async_receive_frame(hass, entry, p1_with_gas_meter(GAS_METER_ID, 230.1))
    [voltage] = [
        e.entity_id
        for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        if e.entity_id.endswith("_voltage_l1")
    ]
    assert hass.states.get(voltage).state == "230.1"

    await _async_receive_frame(hass, entry, p1_with_gas_meter(NEW_GAS_METER_ID, 231.5))

    assert hass.states.get(voltage).state == "231.5"
    assert not _warnings(caplog)


@pytest.mark.usefixtures("mock_meter_connection")
async def test_p1_after_a_new_device_on_its_m_bus_keeps_its_unique_ids(
    hass: HomeAssistant,
) -> None:
    """After a restart, the sensors are made with the unique ids they had.

    They come from the stored meter id, not from the new gas meter in the first
    telegram, so they are not made again as new sensors.
    """
    entry = await _async_setup(hass, P1_STORED)
    await _async_receive_frame(hass, entry, p1_with_gas_meter(NEW_GAS_METER_ID, 230.1))

    unique_ids = _unique_ids(hass, entry)
    assert unique_ids
    assert all(GAS_METER_ID in unique_id for unique_id in unique_ids)


@pytest.mark.usefixtures("mock_meter_connection")
async def test_p1_from_another_electricity_meter_is_ignored(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A P1 telegram with another id of the electricity meter itself is ignored."""
    entry = await _async_setup(hass, P1_STORED)
    await _async_receive_frame(
        hass,
        entry,
        p1_with_gas_meter(GAS_METER_ID, 230.1, OTHER_ELECTRICITY_METER_ID),
    )

    assert not _unique_ids(hass, entry)
    assert len(_warnings(caplog)) == 1


@pytest.mark.usefixtures("mock_meter_connection")
async def test_p1_set_up_by_an_older_version_is_checked_by_the_electricity_meter(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """An entry without stored meter info stores it, and checks P1 as a new one.

    A new gas meter in the same run is the same meter.
    """
    entry = await _async_setup(hass, None)
    await _async_receive_frame(hass, entry, p1_with_gas_meter(GAS_METER_ID, 230.1))
    [voltage] = [
        e.entity_id
        for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        if e.entity_id.endswith("_voltage_l1")
    ]

    await _async_receive_frame(hass, entry, p1_with_gas_meter(NEW_GAS_METER_ID, 231.5))

    assert hass.states.get(voltage).state == "231.5"
    assert not _warnings(caplog)


@pytest.mark.usefixtures("mock_meter_connection")
async def test_p1_without_the_id_of_the_electricity_meter_is_used(
    hass: HomeAssistant,
) -> None:
    """A P1 telegram with an empty id of the electricity meter is not checked.

    Not even after a telegram from another electricity meter was ignored.
    """
    entry = await _async_setup(hass, P1_STORED)
    await _async_receive_frame(
        hass,
        entry,
        p1_with_gas_meter(GAS_METER_ID, 230.1, OTHER_ELECTRICITY_METER_ID),
    )
    assert not _unique_ids(hass, entry)

    await _async_receive_frame(hass, entry, p1_with_gas_meter(GAS_METER_ID, 231.5, ""))

    assert _unique_ids(hass, entry)


@pytest.mark.usefixtures("mqtt_mock")
async def test_pulse_envelope_from_two_meters_uses_only_the_stored_one(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A Tibber Pulse envelope with telegrams of two meters gives the stored one.

    The telegram of the other meter comes last, so that it would be the value left,
    and has the voltage of L2, which the stored meter does not send.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data={
            CONF_CONNECTION_TYPE: "hass_mqtt",
            CONF_CONNECTION_CONFIG: {CONF_MQTT_TOPICS: "han/meter"},
            CONF_METER_INFO: P1_STORED,
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    envelope = p1_envelope(
        p1_with_gas_meter(GAS_METER_ID, 230.1).as_bytes,
        p1_readout(
            P1_IDENT,
            [
                f"0-0:96.1.1({OTHER_ELECTRICITY_METER_ID})",
                "1-0:32.7.0(240.9*V)",
                "1-0:52.7.0(239.8*V)",
                f"0-1:96.1.0({GAS_METER_ID})",
            ],
        ),
    )

    async_fire_mqtt_message(hass, "han/meter", envelope)
    await hass.async_block_till_done()

    entities = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    [voltage] = [e.entity_id for e in entities if e.unique_id.endswith("-voltage_l1")]
    assert hass.states.get(voltage).state == "230.1"
    assert not [e for e in entities if e.unique_id.endswith("-voltage_l2")]
    assert len(_warnings(caplog)) == 1
