"""Tests for the counts of what comes from the meter."""

import asyncio
import datetime as dt
from typing import Any
from unittest.mock import MagicMock, patch

from freezegun.api import FrozenDateTimeFactory
from han.meter_connection import SmartMeterMessageProtocol
import pytest
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_mqtt_message,
    async_fire_time_changed,
)

from custom_components.amshan.const import CONF_METER_INFO, DOMAIN, ConnectionType
from custom_components.amshan.diagnostics import async_get_config_entry_diagnostics
from custom_components.amshan.reading_counts import ReadingCounts
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from . import (
    AIDON_HOURLY,
    KAIFA_LONG,
    KAIFA_METER_INFO,
    SENSOR_UPDATE,
    async_setup_tcp_entry,
    read_fixture_bytes,
    tcp_data,
)
from .frames import frame, han_record, pulse_envelope, with_bad_fcs, with_replaced

KAIFA_LONG_FRAME = read_fixture_bytes(KAIFA_LONG)


class FakeServer:
    """Connections as the library makes them, with data given by the test."""

    def __init__(self) -> None:
        """Initialize the server, which lets a meter connect."""
        self.protocols: list[SmartMeterMessageProtocol] = []
        self.transports: list[MagicMock] = []
        self.refuse = False

    async def connect(self, queue: asyncio.Queue, **kwargs: Any) -> tuple:
        """Make a connection, as create_tcp_message_connection."""
        if self.refuse:
            raise ConnectionRefusedError
        transport = MagicMock(spec=asyncio.Transport)
        transport.is_closing.return_value = False
        transport.get_extra_info.return_value = ("192.0.2.10", 3001)
        protocol = SmartMeterMessageProtocol(queue, kwargs["readers"])
        protocol.connection_made(transport)
        self.transports.append(transport)
        self.protocols.append(protocol)
        return transport, protocol

    async def async_send(self, hass: HomeAssistant, data: bytes) -> None:
        """Send on the last connection."""
        self.protocols[-1].data_received(data)
        await hass.async_block_till_done()

    async def async_lose(self, hass: HomeAssistant) -> None:
        """Lose the last connection."""
        self.transports[-1].is_closing.return_value = True
        self.protocols[-1].connection_lost(None)
        await _async_let_tasks_run(hass)


async def _async_let_tasks_run(hass: HomeAssistant) -> None:
    """Let the connection manager, a background task, get on."""
    for _ in range(20):
        await asyncio.sleep(0)
    await hass.async_block_till_done()


async def _async_reading(hass: HomeAssistant, entry: MockConfigEntry) -> Any:
    return (await async_get_config_entry_diagnostics(hass, entry))["reading"]


@pytest.fixture
def server() -> Any:
    """Let the entry connect to a server that the test controls."""
    fake = FakeServer()
    with patch(
        "custom_components.amshan.metercon.han_tcp.create_tcp_message_connection",
        fake.connect,
    ):
        yield fake


async def test_counts_of_a_connection(
    hass: HomeAssistant, server: FakeServer, freezer: FrozenDateTimeFactory
) -> None:
    """Each message is counted once, by what became of it."""
    freezer.move_to("2026-12-16T20:00:00+00:00")
    entry = await async_setup_tcp_entry(hass)
    await _async_let_tasks_run(hass)
    freezer.move_to("2026-12-16T20:00:10+00:00")
    await server.async_send(hass, KAIFA_LONG_FRAME)
    freezer.move_to("2026-12-16T20:00:20+00:00")
    # One with a wrong checksum, and a valid one that cannot be decoded
    broken, unknown = with_bad_fcs(KAIFA_LONG_FRAME), frame(1)
    await server.async_send(hass, broken + unknown)

    reading = await _async_reading(hass, entry)
    assert [m["problem"] for m in reading.pop("last_broken")] == ["wrong checksum"]
    # The clock of the meter is tested below, in the time zone of Oslo
    assert reading.pop("last_meter_clock") is not None
    assert reading.pop("meter_clock_behind_seconds") is not None
    assert reading == {
        "counting_since": "2026-12-16T20:00:00+00:00",
        "last_data": "2026-12-16T20:00:20+00:00",
        "last_used": "2026-12-16T20:00:10+00:00",
        "connected": True,
        "connections": 1,
        "failed_connections": 0,
        "received_bytes": len(KAIFA_LONG_FRAME + broken + unknown),
        "bytes_in_valid_messages": len(KAIFA_LONG_FRAME + unknown) - 4,
        "valid_messages": 2,
        "broken_messages": 1,
        "not_decoded": 1,
        "from_another_meter": 0,
    }


async def test_counts_go_on_after_a_new_connection(
    hass: HomeAssistant, server: FakeServer
) -> None:
    """The half message of the connection that was lost is not mixed in."""
    entry = await async_setup_tcp_entry(hass)
    await _async_let_tasks_run(hass)
    await server.async_send(hass, KAIFA_LONG_FRAME + KAIFA_LONG_FRAME[:40])

    await server.async_lose(hass)
    # The rest of the message, which the last connection had the start of
    await server.async_send(hass, KAIFA_LONG_FRAME[40:])
    assert (await _async_reading(hass, entry))["valid_messages"] == 1
    await server.async_send(hass, KAIFA_LONG_FRAME)

    reading = await _async_reading(hass, entry)
    assert len(server.protocols) == 2
    assert reading["connections"] == 2
    assert reading["connected"] is True
    assert reading["received_bytes"] == 3 * len(KAIFA_LONG_FRAME)
    assert reading["bytes_in_valid_messages"] == 2 * (len(KAIFA_LONG_FRAME) - 2)
    assert (reading["valid_messages"], reading["broken_messages"]) == (2, 0)


async def test_connection_that_fails_is_counted(
    hass: HomeAssistant, server: FakeServer
) -> None:
    """A server that cannot be reached again is told apart from one that is silent."""
    entry = await async_setup_tcp_entry(hass)
    await _async_let_tasks_run(hass)
    server.refuse = True

    await server.async_lose(hass)
    await _async_let_tasks_run(hass)

    reading = await _async_reading(hass, entry)
    assert reading["connected"] is False
    assert (reading["connections"], reading["failed_connections"]) == (1, 1)
    assert reading["last_data"] is reading["last_used"] is None


async def test_lost_connection_is_not_connected(
    hass: HomeAssistant, server: FakeServer
) -> None:
    """The status is that of the connection now."""
    entry = await async_setup_tcp_entry(hass)
    await _async_let_tasks_run(hass)
    server.refuse = True

    await server.async_lose(hass)

    assert (await _async_reading(hass, entry))["connected"] is False


async def test_messages_from_another_meter_are_counted(
    hass: HomeAssistant, server: FakeServer
) -> None:
    """They are ignored, and not among those that could not be decoded."""
    info = {**KAIFA_METER_INFO, "meter_id": "another"}
    entry = MockConfigEntry(
        domain=DOMAIN, version=3, data={**tcp_data(), CONF_METER_INFO: info}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await _async_let_tasks_run(hass)

    await server.async_send(hass, KAIFA_LONG_FRAME)

    reading = await _async_reading(hass, entry)
    assert (reading["from_another_meter"], reading["not_decoded"]) == (1, 0)
    assert reading["last_used"] is None


async def test_message_that_the_sensors_are_not_updated_from_is_not_used(
    hass: HomeAssistant, server: FakeServer
) -> None:
    """The sensors become unavailable then, so the diagnostics must not look fine."""
    entry = await async_setup_tcp_entry(hass)
    await _async_let_tasks_run(hass)

    with patch(SENSOR_UPDATE, side_effect=ValueError):
        await server.async_send(hass, KAIFA_LONG_FRAME)

    reading = await _async_reading(hass, entry)
    assert reading["valid_messages"] == 1
    assert reading["last_used"] is None


@pytest.mark.usefixtures("mqtt_mock")
async def test_counts_of_mqtt(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """There is no connection of its own, and a payload can have no message."""
    freezer.move_to("2026-12-16T20:00:00+00:00")
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data={
            "connection_type": ConnectionType.MQTT.value,
            "connection": {"mqtt_topics": "han/meter"},
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    good, bad = KAIFA_LONG_FRAME, with_bad_fcs(KAIFA_LONG_FRAME)
    for payload in (
        good,
        bad,
        pulse_envelope(han_record(good), han_record(bad)),
        b'{"status": "ok"}',
        b"on",
        b"",
    ):
        async_fire_mqtt_message(hass, "han/meter", payload)
    await hass.async_block_till_done()

    reading = await _async_reading(hass, entry)
    assert [m["problem"] for m in reading.pop("last_broken")] == ["wrong checksum"] * 2
    assert reading.pop("last_meter_clock") is not None
    assert reading.pop("meter_clock_behind_seconds") is not None
    assert reading == {
        "counting_since": "2026-12-16T20:00:00+00:00",
        "last_data": "2026-12-16T20:00:00+00:00",
        "last_used": "2026-12-16T20:00:00+00:00",
        "mqtt_messages": 6,
        "mqtt_messages_without_meter_message": 3,
        "valid_messages": 2,
        "broken_messages": 2,
        "not_decoded": 0,
        "from_another_meter": 0,
    }


async def test_entry_that_is_not_loaded_has_no_counts(hass: HomeAssistant) -> None:
    """The rest of the diagnostics is there, as it can tell why."""
    entry = MockConfigEntry(domain=DOMAIN, version=3, data=tcp_data())
    entry.add_to_hass(hass)

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    assert diagnostics["reading"] is None
    assert diagnostics["config_entry"]["data"] == tcp_data()


async def test_counts_start_again_when_the_entry_is_loaded(
    hass: HomeAssistant, server: FakeServer
) -> None:
    """They are those of the connection in use."""
    entry = await async_setup_tcp_entry(hass)
    await _async_let_tasks_run(hass)
    await server.async_send(hass, KAIFA_LONG_FRAME)

    assert await hass.config_entries.async_reload(entry.entry_id)
    await _async_let_tasks_run(hass)

    reading = await _async_reading(hass, entry)
    assert (reading["connections"], reading["received_bytes"]) == (1, 0)


# The long Kaifa list was sent 2022-12-26 09:40:00, and the hourly Aidon list
# 2022-09-01 19:58:50, with the deviation not specified, as the fixture's Aidon
# sends it. Some Norwegian Aidon meters tell 0.
AIDON_TIME_NOT_SPECIFIED = bytes.fromhex("07e6090104133a32ff8000ff")
# One sent in 2019 told +60 in summer.
AIDON_TIME_AS_NORWEGIAN_AIDON = bytes.fromhex("07e6090104133a32ff000000")
AIDON_TIME_AS_OLD_NORWEGIAN_AIDON = bytes.fromhex("07e6090104133a32ff003c00")
# When the Aidon list is received, its clock as local time, and the seconds behind
AIDON_RECEIVED = ("2022-09-01T17:59:01+00:00", "2022-09-01T19:58:50+02:00", 11.0)


def _aidon_with_time(time: bytes) -> bytes:
    """Return the hourly Aidon list with another deviation."""
    return with_replaced(
        read_fixture_bytes(AIDON_HOURLY), AIDON_TIME_NOT_SPECIFIED, time
    )


@pytest.mark.parametrize(
    ("data", "received", "clock", "behind"),
    [
        (
            KAIFA_LONG_FRAME,
            "2022-12-26T08:40:02.5+00:00",
            "2022-12-26T09:40:00+01:00",
            2.5,
        ),
        (_aidon_with_time(AIDON_TIME_AS_NORWEGIAN_AIDON), *AIDON_RECEIVED),
        (_aidon_with_time(AIDON_TIME_AS_OLD_NORWEGIAN_AIDON), *AIDON_RECEIVED),
    ],
    ids=["kaifa", "norwegian-aidon", "old-norwegian-aidon"],
)
async def test_clock_of_the_meter(
    hass: HomeAssistant,
    server: FakeServer,
    freezer: FrozenDateTimeFactory,
    data: bytes,
    received: str,
    clock: str,
    behind: float,
) -> None:
    """The clock of the meter in local time, and how far behind it the list came."""
    await hass.config.async_set_time_zone("Europe/Oslo")
    entry = await async_setup_tcp_entry(hass)
    await _async_let_tasks_run(hass)
    freezer.move_to(received)

    await server.async_send(hass, data)

    reading = await _async_reading(hass, entry)
    assert reading["last_meter_clock"] == clock
    assert reading["meter_clock_behind_seconds"] == behind


async def test_list_without_the_clock_leaves_the_last_one(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """None before a list with a clock; after one without, the last and its seconds."""
    await hass.config.async_set_time_zone("Europe/Oslo")
    freezer.move_to("2026-12-16T20:00:05+00:00")
    counts = ReadingCounts()
    assert counts.as_dict(is_connected=True)["last_meter_clock"] is None

    counts.used(dt.datetime(2026, 12, 16, 21, 0))  # noqa: DTZ001
    freezer.tick(10)
    counts.used()

    reading = counts.as_dict(is_connected=True)
    assert reading["last_used"] == "2026-12-16T20:00:15+00:00"
    assert reading["last_meter_clock"] == "2026-12-16T21:00:00+01:00"
    assert reading["meter_clock_behind_seconds"] == 5.0


async def test_clock_in_the_hour_that_comes_twice(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """The second 02:30 the night summer time ends is behind from the later time."""
    await hass.config.async_set_time_zone("Europe/Oslo")
    freezer.move_to("2026-10-25T01:30:04+00:00")
    counts = ReadingCounts()

    counts.used(
        dt.datetime(2026, 10, 25, 2, 30, tzinfo=dt.timezone(dt.timedelta(hours=1)))
    )

    reading = counts.as_dict(is_connected=True)
    assert reading["last_meter_clock"] == "2026-10-25T02:30:00+01:00"
    assert reading["meter_clock_behind_seconds"] == 4.0


async def test_sensors_stay_available_when_the_diagnostics_fail(
    hass: HomeAssistant, server: FakeServer, freezer: FrozenDateTimeFactory
) -> None:
    """A fault in what the diagnostics note does not make the sensors unavailable.

    The watchdog is told of the list before the counts are, as the counts are
    only for the diagnostics.
    """
    entry = await async_setup_tcp_entry(hass)
    await _async_let_tasks_run(hass)
    registry = er.async_get(hass)

    with patch.object(ReadingCounts, "used", side_effect=RuntimeError) as used:
        for count in range(1, 4):
            await server.async_send(hass, KAIFA_LONG_FRAME)
            freezer.tick(40)
            async_fire_time_changed(hass)
            await hass.async_block_till_done()

            assert used.call_count == count
            enabled = [
                e.entity_id
                for e in er.async_entries_for_config_entry(registry, entry.entry_id)
                if not e.disabled
            ]
            assert enabled
            assert all(hass.states.get(e).state != STATE_UNAVAILABLE for e in enabled)
