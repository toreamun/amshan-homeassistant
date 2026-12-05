"""
Characterisation tests for the sensor entities.

The snapshots record what users see today for meter frames from public GitHub
issues (meter ids anonymised): entity ids, unique ids, names, units, classes,
states and the device. A changed snapshot means users would see different
entities or device data.
"""

from __future__ import annotations

from enum import Enum
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry
from syrupy.assertion import SnapshotAssertion

from custom_components.amshan.const import CONF_OPTIONS_SCALE_FACTOR

from . import assert_no_errors, async_receive, async_setup_tcp_entry

KAIFA_LONG = "issue055_kaifa_hdlc_15.hex"
KAIFA_SHORT = "issue055_kaifa_hdlc_3.hex"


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
    entities = {}
    for entry in er.async_entries_for_config_entry(entity_registry, entry_id):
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
            "sw_version": device.sw_version,
        }
        for device in dr.async_entries_for_config_entry(device_registry, entry_id)
    ]
    return {"entities": dict(sorted(entities.items())), "devices": devices}


@pytest.mark.parametrize(
    "fixture",
    ["issue044_aidon_hdlc_28.hex", "issue033_kamstrup_hdlc_11.hex", KAIFA_LONG],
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
    assert set(hass.states.async_entity_ids("sensor")) == set(visible["entities"])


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


@pytest.mark.usefixtures("mock_meter_connection")
async def test_scale_factor_option(hass: HomeAssistant) -> None:
    """The scale factor applies to power and current, not to voltage or ids."""
    entry = await async_setup_tcp_entry(hass, {CONF_OPTIONS_SCALE_FACTOR: 2.0})

    await async_receive(hass, entry, KAIFA_LONG)

    assert hass.states.get("sensor.kaifa_active_power_import").state == "10838"
    assert hass.states.get("sensor.kaifa_reactive_power_export").state == "1070"
    assert hass.states.get("sensor.kaifa_current_l2").state == "45.484"
    assert hass.states.get("sensor.kaifa_voltage_l1").state == "234.2"
    assert hass.states.get("sensor.kaifa_meter_id").state == "7359992890941742"
