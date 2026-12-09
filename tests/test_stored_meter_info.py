"""Tests for the meter info stored in the config entry."""

from typing import Any
from unittest.mock import MagicMock

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.amshan.const import DOMAIN
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr, entity_registry as er

from . import AIDON_HOURLY, async_receive, tcp_data

KAIFA_LONG = "issue055_kaifa_hdlc_15.hex"
KAIFA_SHORT = "issue055_kaifa_hdlc_3.hex"
KAIFA_METER_INFO = {
    "manufacturer": "Kaifa",
    "manufacturer_id": None,
    "type": "MA304H3E",
    "type_id": None,
    "list_version_id": "KFM_001",
    "meter_id": "7359992890941742",
}
# The key is part of what is stored, so the tests spell it out
METER_INFO = "meter_info"
ENTRY_ID = "01JAMSHANTESTENTRY00000000"


async def _async_setup(hass: HomeAssistant, data: dict[str, Any]) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, version=3, data=data, entry_id=ENTRY_ID)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


@pytest.mark.xfail(strict=True, reason="The meter info is not stored")
@pytest.mark.usefixtures("mock_meter_connection")
async def test_flow_stores_the_meter_info(hass: HomeAssistant) -> None:
    """The setup flow stores the meter info it read in the config entry."""
    from .test_config_flow import _async_network_flow  # noqa: PLC0415

    result = await _async_network_flow(hass, KAIFA_LONG)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].data == {**tcp_data(), METER_INFO: KAIFA_METER_INFO}


@pytest.mark.xfail(strict=True, reason="The meter info is not stored")
async def test_entry_without_meter_info_stores_it_once(
    hass: HomeAssistant, mock_meter_connection: MagicMock
) -> None:
    """An entry from an older version stores the meter info of its first list.

    Storing it does not reload the entry, and a short list without the meter id
    is not used.
    """
    entry = await _async_setup(hass, tcp_data())
    await async_receive(hass, entry, KAIFA_SHORT)
    assert METER_INFO not in entry.data

    await async_receive(hass, entry, KAIFA_LONG)
    await hass.async_block_till_done()

    assert entry.data == {**tcp_data(), METER_INFO: KAIFA_METER_INFO}
    assert mock_meter_connection.connect_loop.await_count == 1


@pytest.mark.usefixtures("mock_meter_connection")
async def test_stored_meter_info_is_not_replaced(hass: HomeAssistant) -> None:
    """A list from the meter does not replace the stored meter info."""
    stored = {**KAIFA_METER_INFO, "list_version_id": "KFM_000"}
    entry = await _async_setup(hass, {**tcp_data(), METER_INFO: stored})

    await async_receive(hass, entry, KAIFA_LONG)

    assert entry.data[METER_INFO] == stored


@pytest.mark.xfail(strict=True, reason="The device is named from the first list")
@pytest.mark.usefixtures("mock_meter_connection")
async def test_device_is_named_from_stored_meter_info(hass: HomeAssistant) -> None:
    """The device has the type of the stored meter info, if a list lacks it.

    The unique ids still come from the lists, so they do not change.
    """
    stored = {
        "manufacturer": "Aidon",
        "manufacturer_id": None,
        "type": "6525",
        "type_id": None,
        "list_version_id": None,
        "meter_id": None,
    }
    entry = await _async_setup(hass, {**tcp_data(), METER_INFO: stored})

    await async_receive(hass, entry, AIDON_HOURLY)

    [device] = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert device.name == "Aidon 6525"
    assert device.model == "6525"
    entity = er.async_get(hass).async_get("sensor.aidon_voltage_l1")
    assert entity is not None
    assert entity.unique_id == f"CEID-{ENTRY_ID}-{{'Aidon'}}None-voltage_l1"


async def test_options_change_reloads_the_entry(
    hass: HomeAssistant, mock_meter_connection: MagicMock
) -> None:
    """Changing the options still reloads the entry, so the new options apply."""
    entry = await _async_setup(hass, tcp_data())

    result = await hass.config_entries.options.async_init(entry.entry_id)
    await hass.config_entries.options.async_configure(
        result["flow_id"], {"scale_factor": 2.0}
    )
    await hass.async_block_till_done()

    assert mock_meter_connection.connect_loop.await_count == 2
