"""Tests for the diagnostics of the AMS HAN meter integration."""

import json

import pytest
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.components.diagnostics import get_diagnostics_for_config_entry
from pytest_homeassistant.typing import ClientSessionGenerator

from custom_components.amshan.const import DOMAIN
from homeassistant.core import HomeAssistant

from . import tcp_data


async def async_setup_entry_with_unique_id(
    hass: HomeAssistant, unique_id: str | None
) -> MockConfigEntry:
    """Set up a TCP config entry with the given unique id."""
    entry = MockConfigEntry(
        domain=DOMAIN, version=3, data=tcp_data(), unique_id=unique_id
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


@pytest.mark.usefixtures("mock_meter_connection")
@pytest.mark.parametrize(
    ("unique_id", "serial_number"),
    [
        ("kaifa-ma304h3e-7359992890941742", "7359992890941742"),
        # The unique id cannot be split safely when the serial number has a hyphen
        ("meter-type-7359992-890941742", "7359992"),
    ],
)
async def test_diagnostics_hide_the_meter_serial_number(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    unique_id: str,
    serial_number: str,
) -> None:
    """The unique id, which ends with the serial number, is hidden whole."""
    entry = await async_setup_entry_with_unique_id(hass, unique_id)

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    assert serial_number not in json.dumps(diagnostics)
    assert diagnostics["config_entry"]["unique_id"] == "**REDACTED**"
    assert diagnostics["config_entry"]["data"] == tcp_data()


@pytest.mark.usefixtures("mock_meter_connection")
async def test_diagnostics_of_an_entry_without_unique_id(
    hass: HomeAssistant, hass_client: ClientSessionGenerator
) -> None:
    """An entry for a meter that sends no meter id has no unique id to hide."""
    entry = await async_setup_entry_with_unique_id(hass, None)

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    assert diagnostics["config_entry"]["unique_id"] is None
    assert diagnostics["config_entry"]["data"] == tcp_data()


@pytest.mark.usefixtures("mock_meter_connection")
async def test_diagnostics_hide_the_stored_meter_id(
    hass: HomeAssistant, hass_client: ClientSessionGenerator
) -> None:
    """The meter id in the stored meter info is hidden, the rest is shown."""
    meter_info = {
        "manufacturer": "Kaifa",
        "manufacturer_id": None,
        "type": "MA304H3E",
        "type_id": None,
        "list_version_id": "KFM_001",
        "meter_id": "7359992890941742",
    }
    entry = MockConfigEntry(
        domain=DOMAIN, version=3, data={**tcp_data(), "meter_info": meter_info}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    assert "7359992890941742" not in json.dumps(diagnostics)
    assert diagnostics["config_entry"]["data"]["meter_info"] == {
        **meter_info,
        "meter_id": "**REDACTED**",
    }
