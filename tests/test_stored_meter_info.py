"""Tests for the meter info stored in the config entry."""

from typing import Any
from unittest.mock import MagicMock

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.amshan import MeterInfo, stored_meter_info
from custom_components.amshan.const import (
    CONF_ALWAYS_ZERO_HANDLED,
    CONF_METER_INFO,
    DOMAIN,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er

from . import AIDON_HOURLY, AIDON_METER_INFO, KAIFA_METER_INFO, async_receive, tcp_data

KAIFA_LONG = "issue055_kaifa_hdlc_15.hex"
KAIFA_SHORT = "issue055_kaifa_hdlc_3.hex"
KAMSTRUP_LONG = "issue033_kamstrup_hdlc_11.hex"
ENTRY_ID = "01JAMSHANTESTENTRY00000000"


async def _async_setup(hass: HomeAssistant, data: dict[str, Any]) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, version=3, data=data, entry_id=ENTRY_ID)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _device(hass: HomeAssistant, entry: MockConfigEntry) -> dr.DeviceEntry:
    [device] = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    return device


async def test_entry_without_meter_info_stores_it_once(
    hass: HomeAssistant, mock_meter_connection: MagicMock
) -> None:
    """An entry from an older version stores the meter info of its first list.

    Storing it does not reload the entry. A short list without voltage creates no
    sensors, so it is not used.
    """
    entry = await _async_setup(hass, tcp_data())
    await async_receive(hass, entry, KAIFA_SHORT)
    assert CONF_METER_INFO not in entry.data

    await async_receive(hass, entry, KAIFA_LONG)
    await hass.async_block_till_done()

    assert entry.data == {
        **tcp_data(),
        CONF_METER_INFO: KAIFA_METER_INFO,
        CONF_ALWAYS_ZERO_HANDLED: True,
    }
    assert mock_meter_connection.connect_loop.await_count == 1
    assert _device(hass, entry).name == "Kaifa MA304H3E"


@pytest.mark.usefixtures("mock_meter_connection")
async def test_entry_without_meter_info_stores_a_list_without_meter_id(
    hass: HomeAssistant,
) -> None:
    """The first list is stored as it is, also without a meter id.

    It is the list the unique ids come from, so the stored meter info matches them.
    """
    entry = await _async_setup(hass, tcp_data())

    await async_receive(hass, entry, AIDON_HOURLY)

    assert entry.data[CONF_METER_INFO] == AIDON_METER_INFO


@pytest.mark.usefixtures("mock_meter_connection")
async def test_stored_meter_info_is_not_replaced(hass: HomeAssistant) -> None:
    """A list from the meter does not replace the stored meter info."""
    stored = {**KAIFA_METER_INFO, "list_version_id": "KFM_000"}
    entry = await _async_setup(hass, {**tcp_data(), CONF_METER_INFO: stored})

    await async_receive(hass, entry, KAIFA_LONG)

    assert entry.data[CONF_METER_INFO] == stored


@pytest.mark.usefixtures("mock_meter_connection")
async def test_device_is_named_from_stored_meter_info(hass: HomeAssistant) -> None:
    """The device has the type of the stored meter info, if a list lacks it.

    The unique ids and the device identifier still come from the lists, so they
    do not change.
    """
    stored = {**AIDON_METER_INFO, "type": "6525"}
    entry = await _async_setup(hass, {**tcp_data(), CONF_METER_INFO: stored})

    await async_receive(hass, entry, AIDON_HOURLY)

    device = _device(hass, entry)
    assert device.name == "Aidon 6525"
    assert device.model == "6525"
    assert device.identifiers == {(DOMAIN, ENTRY_ID)}
    entity = er.async_get(hass).async_get("sensor.aidon_voltage_l1")
    assert entity is not None
    assert entity.unique_id == f"CEID-{ENTRY_ID}-{{'Aidon'}}None-voltage_l1"


@pytest.mark.usefixtures("mock_meter_connection")
async def test_another_meter_keeps_its_identity(hass: HomeAssistant) -> None:
    """A list from another meter than the stored one gives that meter's identity.

    The device is still named from the stored meter info. Telling the user about
    the other meter is left to a warning.
    """
    entry = await _async_setup(hass, {**tcp_data(), CONF_METER_INFO: KAIFA_METER_INFO})

    await async_receive(hass, entry, KAMSTRUP_LONG)

    device = _device(hass, entry)
    [(_, identifier)] = device.identifiers
    assert identifier.startswith("kamstrup-")
    assert device.name == "Kaifa MA304H3E"
    assert hass.states.get("sensor.kamstrup_voltage_l1") is not None


@pytest.mark.usefixtures("mock_meter_connection")
async def test_meter_info_that_is_not_a_mapping_is_not_used(
    hass: HomeAssistant,
) -> None:
    """Stored meter info that is not a mapping is ignored, so the list names it."""
    entry = await _async_setup(hass, {**tcp_data(), CONF_METER_INFO: "Kaifa"})

    await async_receive(hass, entry, KAIFA_LONG)

    assert _device(hass, entry).name == "Kaifa MA304H3E"


@pytest.mark.parametrize("stored", [None, "Kaifa", ["Kaifa"]])
def test_stored_meter_info_that_is_not_a_mapping_is_none(stored: Any) -> None:
    """Only a mapping is read as meter info."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_METER_INFO: stored})

    assert stored_meter_info(entry) is None


def test_stored_meter_info_is_read() -> None:
    """The stored mapping gives the meter info."""
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_METER_INFO: KAIFA_METER_INFO})

    assert stored_meter_info(entry) == MeterInfo(
        manufacturer="Kaifa",
        manufacturer_id=None,
        type="MA304H3E",
        type_id=None,
        list_version_id="KFM_001",
        meter_id="7359992890941742",
    )


@pytest.mark.parametrize(
    ("changes", "unique_id"),
    [
        ({}, "Kaifa-7359992890941742-voltage_l1"),
        (
            {"meter_id": None, "manufacturer_id": "KFM", "type_id": "6"},
            "CEID-ENTRY-{'KFM'}6-voltage_l1",
        ),
        ({"meter_id": None}, "CEID-ENTRY-{'Kaifa'}None-voltage_l1"),
    ],
    ids=["meter-id", "manufacturer-id", "manufacturer"],
)
def test_sensor_unique_id(changes: dict[str, str | None], unique_id: str) -> None:
    """The unique ids must not change, or the sensors would lose their history."""
    meter = MeterInfo.from_dict({**KAIFA_METER_INFO, **changes})

    assert meter.sensor_unique_id("voltage_l1", "ENTRY") == unique_id


def test_meter_info_from_dict_keeps_only_known_text() -> None:
    """Unknown keys are left out, and missing values or values not text are None."""
    info = MeterInfo.from_dict({"manufacturer": "Kaifa", "type": 304, "other": "x"})

    assert info == MeterInfo(
        manufacturer="Kaifa",
        manufacturer_id=None,
        type=None,
        type_id=None,
        list_version_id=None,
        meter_id=None,
    )
    assert MeterInfo.from_dict(info.as_dict()) == info


async def test_options_change_reloads_the_entry(
    hass: HomeAssistant, mock_meter_connection: MagicMock
) -> None:
    """Changing the options reloads the entry, so the new options apply."""
    entry = await _async_setup(hass, tcp_data())

    result = await hass.config_entries.options.async_init(entry.entry_id)
    await hass.config_entries.options.async_configure(
        result["flow_id"], {"scale_factor": 2.0}
    )
    await hass.async_block_till_done()

    assert mock_meter_connection.connect_loop.await_count == 2


async def test_options_change_loads_an_entry_that_was_not_loaded(
    hass: HomeAssistant, mock_meter_connection: MagicMock
) -> None:
    """Changing the options of an entry that is not loaded loads it."""
    entry = MockConfigEntry(domain=DOMAIN, version=3, data=tcp_data())
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    await hass.config_entries.options.async_configure(
        result["flow_id"], {"scale_factor": 2.0}
    )
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert mock_meter_connection.connect_loop.await_count == 1


@pytest.mark.parametrize(
    ("info", "name"),
    [
        ({"manufacturer": "Kaifa", "type": "MA304H3E"}, "Kaifa MA304H3E"),
        ({"manufacturer": "Aidon"}, "Aidon"),
        ({"manufacturer_id": "ELL", "type_id": "5"}, "ELL 5"),
        ({"type": "MA304H3E"}, "MA304H3E"),
        ({}, "AMS HAN meter"),
    ],
)
def test_meter_name(info: dict[str, str], name: str) -> None:
    """The name is made of what the meter sends, or a general name."""
    assert MeterInfo.from_dict(info).name == name
