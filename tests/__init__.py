"""Tests for the AMS HAN meter integration."""

import logging
from pathlib import Path
from typing import Any

from han import hdlc
from han.common import MeterMessageBase
import pytest
from pytest_homeassistant.common import MockConfigEntry, load_fixture

from custom_components.amshan.const import (
    CONF_CONNECTION_CONFIG,
    CONF_CONNECTION_TYPE,
    CONF_SERIAL_BAUDRATE,
    CONF_SERIAL_BYTESIZE,
    CONF_SERIAL_DSRDTR,
    CONF_SERIAL_PARITY,
    CONF_SERIAL_PORT,
    CONF_SERIAL_RTSCTS,
    CONF_SERIAL_STOPBITS,
    CONF_SERIAL_XONXOFF,
    CONF_TCP_HOST,
    CONF_TCP_PORT,
    DOMAIN,
)
from homeassistant.core import HomeAssistant

# The folder of the integration
COMPONENT = Path(__file__).parents[1] / "custom_components/amshan"

# What gives a list to the sensors, for a test to patch so that it fails
SENSOR_UPDATE = "custom_components.amshan.sensor.MeterSensors.update"

# A long Aidon frame with the hourly list, and the reactive import energy sensor it
# makes. The fixed config entry id is part of the unique id for this meter.
AIDON_HOURLY = "issue044_aidon_hdlc_28.hex"
# The meter info of the Kaifa fixtures, as the config entry stores it
KAIFA_METER_INFO = {
    "manufacturer": "Kaifa",
    "manufacturer_id": None,
    "type": "MA304H3E",
    "type_id": None,
    "list_version_id": "KFM_001",
    "meter_id": "7359992890941742",
}
# The meter info of AIDON_HOURLY, which has no meter id
AIDON_METER_INFO = {
    "manufacturer": "Aidon",
    "manufacturer_id": None,
    "type": None,
    "type_id": None,
    "list_version_id": None,
    "meter_id": None,
}
AIDON_REACTIVE_IMPORT = "sensor.aidon_reactive_power_import_total"
AIDON_REACTIVE_IMPORT_UNIQUE_ID = (
    "CEID-01JAMSHANTESTENTRY00000000-{'Aidon'}None-reactive_power_import_total"
)
AIDON_REACTIVE_IMPORT_STATE = "11022.844"

# Serial connection data as the config flow stores it
SERIAL_CONFIG = {
    CONF_SERIAL_PORT: "/dev/ttyAMSHANTEST",
    CONF_SERIAL_BAUDRATE: 2400,
    CONF_SERIAL_PARITY: "N",
    CONF_SERIAL_BYTESIZE: 8,
    CONF_SERIAL_STOPBITS: 1.0,
    CONF_SERIAL_XONXOFF: False,
    CONF_SERIAL_RTSCTS: False,
    CONF_SERIAL_DSRDTR: False,
}


def tcp_data() -> dict[str, Any]:
    """Return new config entry data for a TCP connection."""
    return {
        CONF_CONNECTION_TYPE: "network_tcpip",
        CONF_CONNECTION_CONFIG: {CONF_TCP_HOST: "192.0.2.10", CONF_TCP_PORT: 3001},
    }


def read_fixture_bytes(name: str) -> bytes:
    """Read a hex file, where lines starting with # are comments."""
    lines = load_fixture(name).splitlines()
    return bytes.fromhex("".join(x for x in lines if not x.startswith("#")))


def read_hdlc_fixture(name: str) -> hdlc.HdlcFrame:
    """Read a HDLC frame with flags from a hex file."""
    frames = hdlc.HdlcFrameReader(
        use_octet_stuffing=False, use_abort_sequence=False
    ).read(read_fixture_bytes(name))
    assert len(frames) == 1
    assert frames[0].is_valid
    return frames[0]


async def async_setup_tcp_entry(
    hass: HomeAssistant,
    options: dict[str, Any] | None = None,
    entry_id: str = "01JAMSHANTESTENTRY00000000",
) -> MockConfigEntry:
    """Set up a TCP config entry. The connection must be mocked."""
    # Fixed id, since it is part of unique ids for meters without meter id
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data=tcp_data(),
        options=options or {},
        entry_id=entry_id,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def async_receive(
    hass: HomeAssistant, entry: MockConfigEntry, fixture: str
) -> None:
    """Let the integration receive a frame as if from the meter connection."""
    await async_receive_message(hass, entry, read_hdlc_fixture(fixture))


async def async_receive_message(
    hass: HomeAssistant, entry: MockConfigEntry, message: MeterMessageBase
) -> None:
    """Let the integration receive a message as if from the meter connection."""
    entry.runtime_data.integration.measure_queue.put_nowait(message)
    # The processing loop is not a tracked task. This works because it handles
    # a frame without awaiting between taking it from the queue and adding
    # or updating entities.
    await hass.async_block_till_done()


def assert_no_errors(caplog: pytest.LogCaptureFixture) -> None:
    """Fail on logged errors, since the processing loop logs and swallows them."""
    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert not errors
