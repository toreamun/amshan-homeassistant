"""Tests for the AMS HAN meter integration."""

import json
import logging
from pathlib import Path
from typing import Any

from freezegun.api import FrozenDateTimeFactory
from han import hdlc
from han.common import MeterMessageBase, MeterMessageType
import pytest
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed,
    load_fixture,
)

from custom_components.amshan.const import (
    CONF_CONNECTION_CONFIG,
    CONF_CONNECTION_TYPE,
    CONF_METER_INFO,
    CONF_MQTT_TOPICS,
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
from homeassistant.components.repairs import (
    DOMAIN as REPAIRS_DOMAIN,
    RepairsFlowManager,
    repairs_flow_manager,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.setup import async_setup_component

# The languages of the translations
LANGUAGES = ["da", "en", "nb", "nn", "sv"]

# The folder of the integration
COMPONENT = Path(__file__).parents[1] / "custom_components/amshan"

# What gives a list to the sensors, for a test to patch so that it fails
SENSOR_UPDATE = "custom_components.amshan.sensor.MeterSensors.update"

# A long Aidon frame with the hourly list, and the reactive import energy sensor it
# makes. The fixed config entry id is part of the unique id for this meter.
AIDON_HOURLY = "issue044_aidon_hdlc_28.hex"
# The Aidon list of AIDON_HOURLY without the registers, like the Norwegian list 2
AIDON_WITHOUT_REGISTER = "aidon_uten_teller.hex"
# A long Kamstrup frame without the hourly list. Where it is the first list, the hourly
# sensors restore their value.
KAMSTRUP_LONG = "issue033_kamstrup_hdlc_11.hex"
# The hourly list of a Kamstrup meter whose registers are in Wh, not in 10 Wh as the
# Norwegian specification says: the display showed 25 260 kWh some days later, and
# the register is 25 036 933 (hass-AMS #108)
KAMSTRUP_WH_HOURLY = "hass_ams_issue108_kamstrup_hourly.hex"
# A Kaifa frame with the long list, and one with the short list
KAIFA_LONG = "issue055_kaifa_hdlc_15.hex"
KAIFA_SHORT = "issue055_kaifa_hdlc_3.hex"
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


SERIAL_OPEN = (
    "custom_components.amshan.metercon.han_serial.create_serial_message_connection"
)
TCP_OPEN = "custom_components.amshan.metercon.han_tcp.create_tcp_message_connection"


def serial_entry(hass: HomeAssistant, port: str, **kwargs: Any) -> MockConfigEntry:
    """Add a config entry for a meter on a serial port, not set up."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data={
            CONF_CONNECTION_TYPE: "serial",
            CONF_CONNECTION_CONFIG: {**SERIAL_CONFIG, CONF_SERIAL_PORT: port},
        },
        **kwargs,
    )
    entry.add_to_hass(hass)
    return entry


def tcp_entry(hass: HomeAssistant, **kwargs: Any) -> MockConfigEntry:
    """Add a config entry for a meter on the network, not set up."""
    entry = MockConfigEntry(domain=DOMAIN, version=3, data=tcp_data(), **kwargs)
    entry.add_to_hass(hass)
    return entry


async def async_set_up(hass: HomeAssistant, entry: MockConfigEntry) -> bool:
    """Set up a config entry, and return whether it was set up."""
    result = await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return result


def translations(language: str) -> dict[str, Any]:
    """Return the translations of the integration in a language."""
    return json.loads(
        (COMPONENT / "translations" / f"{language}.json").read_text(encoding="utf-8")
    )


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
    security_keys: dict[str, str] | None = None,
) -> MockConfigEntry:
    """Set up a TCP config entry, with keys if given. The connection must be mocked."""
    keys = {} if security_keys is None else {"security_keys": security_keys}
    # Fixed id, since it is part of unique ids for meters without meter id
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data={**tcp_data(), **keys},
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


async def async_advance(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, seconds: float
) -> None:
    """Let time pass and run the timers that are due."""
    freezer.tick(seconds)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def async_setup_mqtt_entry(
    hass: HomeAssistant, topics: str, meter_info: dict[str, Any] | None = None
) -> MockConfigEntry:
    """Set up an MQTT config entry; MQTT is set up only if the test sets it up.

    With meter_info, the entry has it stored, as after its setup.
    """
    stored = {} if meter_info is None else {CONF_METER_INFO: meter_info}
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data={
            CONF_CONNECTION_TYPE: "hass_mqtt",
            CONF_CONNECTION_CONFIG: {CONF_MQTT_TOPICS: topics},
            **stored,
        },
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


class UndecodableMessage(MeterMessageBase):
    """A message from the meter that the decoder does not understand."""

    def __init__(self, *, is_valid: bool = True) -> None:
        """Initialize the message."""
        super().__init__()
        self._is_valid = is_valid

    @property
    def message_type(self) -> MeterMessageType:
        """Return the message type."""
        return MeterMessageType.UNKNOWN

    @property
    def is_valid(self) -> bool:
        """Return whether the message is valid."""
        return self._is_valid

    @property
    def as_bytes(self) -> bytes | None:
        """Return the message bytes."""
        return b"\x01\x02"

    @property
    def payload(self) -> bytes | None:
        """Return the payload."""
        return b"\x01\x02"


def assert_no_errors(caplog: pytest.LogCaptureFixture) -> None:
    """Fail on logged errors, since the processing loop logs and swallows them."""
    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert not errors


def enable_meter_id_sensor(
    entity_registry: er.EntityRegistry,
    manufacturer: str,
    config_entry: MockConfigEntry | None = None,
) -> None:
    """Register the meter ID sensor of the test meters enabled, as a user can.

    The sensor is disabled by default, and the test meters have the same meter ID.
    """
    entity_registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{manufacturer}-{KAIFA_METER_INFO['meter_id']}-meter_id",
        suggested_object_id=f"{manufacturer.lower()}_meter_id",
        config_entry=config_entry,
    )


def assert_translated_reason(
    entry: MockConfigEntry, key: str, placeholders: dict[str, str] | None = None
) -> None:
    """Assert that the card of the entry shows the reason in the user's language."""
    assert entry.error_reason_translation_domain == DOMAIN
    assert entry.error_reason_translation_key == key
    assert entry.error_reason_translation_placeholders == placeholders


def issues(hass: HomeAssistant) -> list[ir.IssueEntry]:
    """Return the issues of the integration in Repairs."""
    return [i for i in ir.async_get(hass).issues.values() if i.domain == DOMAIN]


async def async_open_issue(
    hass: HomeAssistant,
) -> tuple[RepairsFlowManager, FlowResult]:
    """Open the one issue of the integration as the user does, and return its flow."""
    assert await async_setup_component(hass, REPAIRS_DOMAIN, {})
    manager = repairs_flow_manager(hass)
    assert manager is not None
    [issue] = issues(hass)
    result = await manager.async_init(DOMAIN, context={"issue_id": issue.issue_id})
    return manager, result
