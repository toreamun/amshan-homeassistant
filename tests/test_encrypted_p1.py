"""Tests of encrypted P1 telegrams, as meters of the Polish grid operator Stoen send.

The data lines are a general-glo-ciphering APDU without its tag octet and with a
system title of no octets, encrypted with made-up keys (see frames.ciphered).
"""

from types import SimpleNamespace
from typing import Any

from han import autodecoder, dlde
from han.protection import SecurityKeys
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.amshan.const import DOMAIN
from custom_components.amshan.meter_mqtt import get_meter_messages
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from . import async_receive_message, tcp_data
from .flow import (
    async_network_flow,
    async_submit,
    fake_connection_factory,
    patch_connection,
    patch_frame_wait,
)
from .frames import AUTHENTICATION_KEY, ENCRYPTION_KEY, p1_protected_readout

pytest.importorskip("cryptography")

KEYS_INPUT = {
    "encryption_key": ENCRYPTION_KEY.hex(),
    "authentication_key": AUTHENTICATION_KEY.hex(),
}
WRONG_KEY = "ff" * 16
RAW = p1_protected_readout(
    "EGM5G35",
    [
        "0-0:96.1.0(3130303030303031)",
        "1-0:1.8.0(001234.567*kWh)",
        "1-0:1.7.0(01.193*kW)",
        # Sensors are made from a list with the voltage
        "1-0:32.7.0(230.1*V)",
    ],
)
TELEGRAM = dlde.DataReadout(RAW)


async def _async_flow_to_keys(hass: HomeAssistant) -> dict[str, Any]:
    with patch_frame_wait(0.05):
        return await async_network_flow(hass, [TELEGRAM] * 3)


async def _async_send_keys(
    hass: HomeAssistant, flow_id: str, keys: dict[str, str]
) -> dict[str, Any]:
    with (
        patch_frame_wait(0.05),
        patch_connection(fake_connection_factory([TELEGRAM] * 3)),
    ):
        return await async_submit(hass, flow_id, keys)


def test_the_telegram_of_the_tests_is_valid_and_encrypted() -> None:
    """The library reads it as an encrypted telegram with a valid checksum."""
    assert (TELEGRAM.is_protected, TELEGRAM.is_valid) == (True, True)


@pytest.mark.usefixtures("mock_meter_connection")
async def test_encrypted_p1_meter_asks_for_the_keys(hass: HomeAssistant) -> None:
    """The keys are asked for, with the manufacturer of the identification line."""
    result = await _async_flow_to_keys(hass)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "security_keys"
    assert not result["errors"]
    assert result["description_placeholders"]["manufacturer_id"] == "EGM"
    fields = [str(key) for key in result["data_schema"].schema]
    assert fields == ["encryption_key", "authentication_key"]


@pytest.mark.usefixtures("mock_meter_connection")
async def test_encrypted_p1_meter_is_set_up_with_the_keys(
    hass: HomeAssistant,
) -> None:
    """The telegram decrypted with the keys gives the meter."""
    result = await _async_flow_to_keys(hass)

    result = await _async_send_keys(hass, result["flow_id"], KEYS_INPUT)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["security_keys"] == KEYS_INPUT


@pytest.mark.usefixtures("mock_meter_connection")
async def test_wrong_key_for_encrypted_p1_is_asked_for_again(
    hass: HomeAssistant,
) -> None:
    """The tag does not match a wrong key."""
    result = await _async_flow_to_keys(hass)

    result = await _async_send_keys(
        hass, result["flow_id"], {**KEYS_INPUT, "encryption_key": WRONG_KEY}
    )

    assert result["step_id"] == "security_keys"
    assert result["errors"] == {"base": "wrong_keys"}


@pytest.mark.usefixtures("mock_meter_connection")
async def test_entry_with_keys_gives_the_values_of_encrypted_p1(
    hass: HomeAssistant,
) -> None:
    """The sensors get the values of the decrypted data lines."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data={**tcp_data(), "security_keys": KEYS_INPUT},
        entry_id="01JAMSHANTESTENTRY00000000",
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    await async_receive_message(hass, entry, TELEGRAM)

    states = {
        state.entity_id.split("_", 1)[1]: state.state
        for state in hass.states.async_all("sensor")
    }
    assert states["active_power_import"] == "1193"
    assert states["active_power_import_total"] == "1234.567"


def test_encrypted_p1_over_mqtt_is_one_valid_message() -> None:
    """The payload is read as P1, though its content is not text."""
    [message] = get_meter_messages(SimpleNamespace(payload=RAW, topic="han/meter"))

    assert isinstance(message, dlde.DataReadout)
    assert (message.is_protected, message.is_valid) == (True, True)
    keys = SecurityKeys.from_hex(
        KEYS_INPUT["encryption_key"],
        authentication_key=KEYS_INPUT["authentication_key"],
    )
    decoded = autodecoder.AutoDecoder(security_keys=keys).decode_message(message)
    assert decoded is not None
    assert decoded["active_power_import"] == 1193
