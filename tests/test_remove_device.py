"""Tests for deleting the devices an entry no longer uses."""

from typing import Any
from unittest.mock import MagicMock

import pytest
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.typing import WebSocketGenerator

from custom_components.amshan.const import CONF_METER_INFO, DOMAIN
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.setup import async_setup_component

from . import AIDON_HOURLY, KAIFA_METER_INFO, async_receive, tcp_data


async def _async_delete(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator, device_id: str
) -> dict[str, Any]:
    """Delete a device as the user does, and return the answer."""
    assert await async_setup_component(hass, "config", {})
    client = await hass_ws_client(hass)
    await client.send_json_auto_id(
        {"type": "config/device_registry/remove", "device_id": device_id}
    )
    answer = await client.receive_json()
    await hass.async_block_till_done()
    return answer


def _add_old_device(
    entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
) -> tuple[str, str]:
    """Add a device as from an older version, and return its id and its sensor."""
    device = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "an-older-identifier")},
        name="Aidon None",
    )
    sensor = entity_registry.async_get_or_create(
        "sensor",
        DOMAIN,
        "an-older-unique-id",
        config_entry=entry,
        device_id=device.id,
    )
    return device.id, sensor.entity_id


def _meter_device_id(entity_registry: er.EntityRegistry) -> str:
    sensor = entity_registry.async_get("sensor.aidon_active_power_import")
    assert sensor
    assert sensor.device_id
    return sensor.device_id


async def test_device_not_in_use_can_be_deleted(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    tcp_entry: MockConfigEntry,
) -> None:
    """A device left by an older version is deleted with its sensors."""
    device_id, sensor = _add_old_device(tcp_entry, device_registry, entity_registry)
    await async_receive(hass, tcp_entry, AIDON_HOURLY)

    answer = await _async_delete(hass, hass_ws_client, device_id)

    assert answer["success"]
    assert device_registry.async_get(device_id) is None
    assert entity_registry.async_get(sensor) is None
    # The meter is as before
    assert device_registry.async_get(_meter_device_id(entity_registry))
    assert hass.states.get("sensor.aidon_active_power_import")


async def test_device_of_the_meter_cannot_be_deleted(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    tcp_entry: MockConfigEntry,
) -> None:
    """The meter in use is removed with its entry only."""
    await async_receive(hass, tcp_entry, AIDON_HOURLY)
    device_id = _meter_device_id(entity_registry)

    answer = await _async_delete(hass, hass_ws_client, device_id)

    assert not answer["success"]
    assert "rejected by integration" in answer["error"]["message"]
    assert device_registry.async_get(device_id)


@pytest.mark.parametrize("loaded", [True, False])
async def test_no_device_can_be_deleted_before_the_meter_is_read(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    tcp_entry: MockConfigEntry,
    *,
    loaded: bool,
) -> None:
    """Which device is the meter is not known until then."""
    device_id, _ = _add_old_device(tcp_entry, device_registry, entity_registry)
    if not loaded:
        await async_receive(hass, tcp_entry, AIDON_HOURLY)
        assert await hass.config_entries.async_unload(tcp_entry.entry_id)

    answer = await _async_delete(hass, hass_ws_client, device_id)

    assert not answer["success"]
    assert "rejected by integration" in answer["error"]["message"]
    assert device_registry.async_get(device_id)


@pytest.fixture
async def kaifa_entry(
    hass: HomeAssistant, mock_meter_connection: MagicMock
) -> MockConfigEntry:
    """Return a loaded entry with a stored meter ID, before its meter is read."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data={**tcp_data(), CONF_METER_INFO: KAIFA_METER_INFO},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _add_kaifa_device(
    entry: MockConfigEntry, device_registry: dr.DeviceRegistry
) -> str:
    """Add the device of the stored meter, as from an earlier run."""
    return device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "kaifa-ma304h3e-7359992890941742")},
        name="Kaifa MA304H3E",
    ).id


async def test_the_stored_meter_is_enough_to_tell_the_devices_apart(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    kaifa_entry: MockConfigEntry,
) -> None:
    """Also with a silent meter, or all its sensors disabled."""
    meter_id = _add_kaifa_device(kaifa_entry, device_registry)
    old_id, _ = _add_old_device(kaifa_entry, device_registry, entity_registry)

    answer = await _async_delete(hass, hass_ws_client, meter_id)
    assert "rejected by integration" in answer["error"]["message"]
    assert device_registry.async_get(meter_id)

    assert (await _async_delete(hass, hass_ws_client, old_id))["success"]
    assert device_registry.async_get(old_id) is None


async def test_stored_meter_is_kept_when_a_list_lacks_the_meter_id(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    kaifa_entry: MockConfigEntry,
) -> None:
    """Such a list gives the sensors another device, until the next start."""
    meter_id = _add_kaifa_device(kaifa_entry, device_registry)
    await async_receive(hass, kaifa_entry, AIDON_HOURLY)
    other_id = _meter_device_id(entity_registry)
    assert other_id != meter_id

    for device_id in (meter_id, other_id):
        answer = await _async_delete(hass, hass_ws_client, device_id)
        assert "rejected by integration" in answer["error"]["message"]
        assert device_registry.async_get(device_id)


async def test_the_reading_of_one_meter_does_not_tell_about_another(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    tcp_entry: MockConfigEntry,
) -> None:
    """A device is compared with the sensors of its own entry only."""
    other = MockConfigEntry(domain=DOMAIN, version=3, data=tcp_data())
    other.add_to_hass(hass)
    assert await hass.config_entries.async_setup(other.entry_id)
    device_id, _ = _add_old_device(other, device_registry, entity_registry)
    await async_receive(hass, tcp_entry, AIDON_HOURLY)

    answer = await _async_delete(hass, hass_ws_client, device_id)

    assert "rejected by integration" in answer["error"]["message"]
    assert device_registry.async_get(device_id)
