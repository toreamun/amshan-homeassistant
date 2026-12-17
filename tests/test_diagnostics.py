"""Tests for the diagnostics of the AMS HAN meter integration."""

import json

import pytest
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.components.diagnostics import get_diagnostics_for_config_entry
from pytest_homeassistant.typing import ClientSessionGenerator

from custom_components.amshan.const import (
    CONF_CONNECTION_CONFIG,
    CONF_CONNECTION_TYPE,
    CONF_METER_INFO,
    CONF_SERIAL_PORT,
    DOMAIN,
)
from custom_components.amshan.diagnostics import async_get_config_entry_diagnostics
from homeassistant.core import HomeAssistant

from . import KAIFA_METER_INFO, SERIAL_CONFIG, tcp_data
from .test_another_meter import ELECTRICITY_METER_ID, GAS_METER_ID, P1_STORED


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
    entry = MockConfigEntry(
        domain=DOMAIN, version=3, data={**tcp_data(), CONF_METER_INFO: KAIFA_METER_INFO}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    assert "7359992890941742" not in json.dumps(diagnostics)
    assert diagnostics["config_entry"]["data"][CONF_METER_INFO] == {
        **KAIFA_METER_INFO,
        "meter_id": "**REDACTED**",
    }


@pytest.mark.usefixtures("mock_meter_connection")
@pytest.mark.parametrize(
    ("title", "shown"),
    [
        (f"ISK {ELECTRICITY_METER_ID} (network)", "ISK **REDACTED** (network)"),
        (f"Gas {GAS_METER_ID}", "Gas **REDACTED**"),
        ("Cabin", "Cabin"),
    ],
)
async def test_diagnostics_hide_the_serial_number_of_a_p1_meter(
    hass: HomeAssistant, hass_client: ClientSessionGenerator, title: str, shown: str
) -> None:
    """It comes as the meter type, which the setup also has in the title."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        title=title,
        data={**tcp_data(), CONF_METER_INFO: P1_STORED},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    assert ELECTRICITY_METER_ID not in json.dumps(diagnostics)
    assert GAS_METER_ID not in json.dumps(diagnostics)
    assert diagnostics["config_entry"]["title"] == shown
    assert diagnostics["config_entry"]["data"][CONF_METER_INFO] == {
        **P1_STORED,
        "type": "**REDACTED**",
        "meter_id": "**REDACTED**",
    }
    # The entry itself is not changed
    assert entry.title == title
    assert entry.data[CONF_METER_INFO] == P1_STORED


@pytest.mark.usefixtures("mock_meter_connection")
@pytest.mark.parametrize(("meter", "gas_meter"), [("3132", "313233"), ("3233", "3132")])
async def test_diagnostics_hide_all_of_serial_numbers_that_overlap(
    hass: HomeAssistant, meter: str, gas_meter: str
) -> None:
    """The start of one can be the other."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        title=f"Meter {meter}, gas {gas_meter}",
        data={
            **tcp_data(),
            CONF_METER_INFO: {**P1_STORED, "type": meter, "meter_id": gas_meter},
        },
    )
    entry.add_to_hass(hass)

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    assert diagnostics["config_entry"]["title"] == (
        "Meter **REDACTED**, gas **REDACTED**"
    )


@pytest.mark.usefixtures("mock_meter_connection")
@pytest.mark.parametrize(
    ("port", "shown"),
    [
        ("/dev/serial/by-id/usb-meter", "/dev/serial/by-id/usb-meter"),
        ("socket://192.0.2.10:3001", "socket://192.0.2.10:3001"),
        (
            "esphome://192.0.2.10/?port_name=han&key=SECRET&password=SECRET",
            "esphome://192.0.2.10/?port_name=han&key=REDACTED&password=REDACTED",
        ),
        (
            "rfc2217://user:SECRET@192.0.2.10:2217",
            "rfc2217://REDACTED@192.0.2.10:2217",
        ),
    ],
    ids=["device", "socket-url", "url-with-secrets", "url-with-a-password"],
)
async def test_diagnostics_hide_the_secrets_of_a_serial_port_url(
    hass: HomeAssistant, hass_client: ClientSessionGenerator, port: str, shown: str
) -> None:
    """A serial port is shown as it is, but a key or password in a URL is hidden."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data={
            CONF_CONNECTION_TYPE: "serial",
            CONF_CONNECTION_CONFIG: {**SERIAL_CONFIG, CONF_SERIAL_PORT: port},
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    assert "SECRET" not in json.dumps(diagnostics)
    config = diagnostics["config_entry"]["data"][CONF_CONNECTION_CONFIG]
    assert config == {**SERIAL_CONFIG, CONF_SERIAL_PORT: shown}
    # The entry itself is not changed
    assert entry.data[CONF_CONNECTION_CONFIG][CONF_SERIAL_PORT] == port
