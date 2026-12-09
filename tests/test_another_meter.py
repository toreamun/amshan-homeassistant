"""Tests for lists from another meter than the one stored in the config entry."""

from typing import Any

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.amshan.const import CONF_METER_INFO, DOMAIN
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from . import AIDON_HOURLY, KAIFA_METER_INFO, assert_no_errors, async_receive, tcp_data

KAIFA_LONG = "issue055_kaifa_hdlc_15.hex"
KAIFA_SHORT = "issue055_kaifa_hdlc_3.hex"
KAIFA_METER_ID = "7359992890941742"
# A meter id that none of the fixtures has
STORED_METER_ID = "6970631401234567"
AIDON_VOLTAGE = "sensor.aidon_voltage_l1"
ANOTHER_METER_LOG = "another meter"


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


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage() for r in caplog.records if ANOTHER_METER_LOG in r.getMessage()
    ]


@pytest.mark.xfail(strict=True, reason="Lists from another meter are used")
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


@pytest.mark.xfail(strict=True, reason="Lists from another meter are used")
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
    assert hass.states.get("sensor.kaifa_voltage_l1") is None


@pytest.mark.xfail(strict=True, reason="Lists from another meter are used")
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
