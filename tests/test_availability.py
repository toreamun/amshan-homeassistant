"""Tests for sensors going unavailable, and reconnecting, when no data comes."""

import asyncio
from collections.abc import Generator
import datetime as dt
from functools import partial
import logging
from typing import Any
from unittest.mock import MagicMock, patch

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant.components.recorder.common import (
    async_wait_recording_done,
    do_adhoc_statistics,
    statistics_during_period,
)

from custom_components.amshan.const import (
    CONF_CONNECTION_CONFIG,
    CONF_CONNECTION_TYPE,
    CONF_SERIAL_PORT,
    DOMAIN,
)
from custom_components.amshan.watchdog import NoDataWatchdog
from homeassistant.components.recorder import Recorder, get_instance
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.setup import async_setup_component

from . import (
    AIDON_HOURLY,
    KAIFA_LONG,
    KAIFA_SHORT,
    KAMSTRUP_LONG,
    SERIAL_CONFIG,
    UndecodableMessage,
    assert_no_errors,
    async_receive,
    async_setup_mqtt_entry,
    async_setup_tcp_entry,
    enable_meter_id_sensor,
)

AIDON_ENERGY = "sensor.aidon_active_power_import_total"
POWER = "sensor.kaifa_active_power_import"
VOLTAGE = "sensor.kaifa_voltage_l1"
ENERGY_HOUR = "sensor.kaifa_active_power_import_total"

PERIOD_START = dt.datetime(2026, 12, 8, 12, 0, tzinfo=dt.UTC)
UNAVAILABLE_LOG = "sensors are unavailable"
AVAILABLE_LOG = "sensors are available again"
DROP_LOG = "connecting again"


async def _async_advance(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, seconds: float
) -> None:
    """Let time pass and run the timers that are due."""
    freezer.tick(seconds)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


def _amshan_states(hass: HomeAssistant, entry: MockConfigEntry) -> set[str]:
    """Return the states of all enabled sensors of the entry."""
    entities = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    enabled = [e.entity_id for e in entities if not e.disabled]
    assert enabled
    return {hass.states.get(entity_id).state for entity_id in enabled}


def _count(caplog: pytest.LogCaptureFixture, text: str) -> int:
    return sum(text in r.getMessage() for r in caplog.records)


async def test_sensors_unavailable_without_data(
    hass: HomeAssistant,
    tcp_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """All sensors go unavailable 60 s after data, before the interval is known."""
    await async_receive(hass, tcp_entry, KAIFA_LONG)

    await _async_advance(hass, freezer, 58)
    assert STATE_UNAVAILABLE not in _amshan_states(hass, tcp_entry)

    await _async_advance(hass, freezer, 3)
    assert _amshan_states(hass, tcp_entry) == {STATE_UNAVAILABLE}
    assert_no_errors(caplog)


@pytest.mark.usefixtures("mock_meter_connection")
async def test_entry_without_data_leaves_other_entries_available(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An entry without data does not make the sensors of another entry unavailable.

    The two fixtures have the same fake meter id, like two meters without a meter
    id, which both have none.
    """
    enable_meter_id_sensor(entity_registry, "Kaifa")
    enable_meter_id_sensor(entity_registry, "Kamstrup")
    kaifa = await async_setup_tcp_entry(hass, entry_id="01JAMSHANTESTENTRYKAIFA000")
    kamstrup = await async_setup_tcp_entry(hass, entry_id="01JAMSHANTESTENTRYKAMSTRUP")
    await async_receive(hass, kaifa, KAIFA_LONG)
    await async_receive(hass, kamstrup, KAMSTRUP_LONG)
    assert (
        hass.states.get("sensor.kaifa_meter_id").state
        == hass.states.get("sensor.kamstrup_meter_id").state
    )

    await _async_advance(hass, freezer, 58)
    await async_receive(hass, kamstrup, KAMSTRUP_LONG)
    await _async_advance(hass, freezer, 3)

    assert _amshan_states(hass, kaifa) == {STATE_UNAVAILABLE}
    assert STATE_UNAVAILABLE not in _amshan_states(hass, kamstrup)
    assert_no_errors(caplog)


@pytest.mark.usefixtures("mock_meter_connection")
async def test_data_for_one_entry_leaves_another_unavailable(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Data again makes the sensors of its own entry available, not of another."""
    kaifa = await async_setup_tcp_entry(hass, entry_id="01JAMSHANTESTENTRYKAIFA000")
    kamstrup = await async_setup_tcp_entry(hass, entry_id="01JAMSHANTESTENTRYKAMSTRUP")
    await async_receive(hass, kaifa, KAIFA_LONG)
    await async_receive(hass, kamstrup, KAMSTRUP_LONG)
    await _async_advance(hass, freezer, 61)
    assert _amshan_states(hass, kaifa) == {STATE_UNAVAILABLE}
    assert _amshan_states(hass, kamstrup) == {STATE_UNAVAILABLE}

    await async_receive(hass, kamstrup, KAMSTRUP_LONG)

    assert STATE_UNAVAILABLE not in _amshan_states(hass, kamstrup)
    assert _amshan_states(hass, kaifa) == {STATE_UNAVAILABLE}


async def test_all_sensors_available_again_on_data(
    hass: HomeAssistant,
    tcp_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Data again makes every sensor available, also those not in the message."""
    await async_receive(hass, tcp_entry, KAIFA_LONG)
    await _async_advance(hass, freezer, 61)

    # The short frame has power only
    await async_receive(hass, tcp_entry, KAIFA_SHORT)

    assert STATE_UNAVAILABLE not in _amshan_states(hass, tcp_entry)
    assert hass.states.get(POWER).state == "4417"
    assert hass.states.get(VOLTAGE).state == "234.2"
    assert hass.states.get(ENERGY_HOUR).state != STATE_UNAVAILABLE
    assert_no_errors(caplog)


async def test_new_value_written_once_when_data_comes_again(
    hass: HomeAssistant,
    tcp_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A sensor in the message goes from unavailable to its new value at once.

    An old value in between could trigger automations.
    """
    states: list[str] = []
    await async_receive(hass, tcp_entry, KAIFA_LONG)
    async_track_state_change_event(
        hass, POWER, lambda event: states.append(event.data["new_state"].state)
    )
    await _async_advance(hass, freezer, 61)

    await async_receive(hass, tcp_entry, KAIFA_SHORT)

    assert states == [STATE_UNAVAILABLE, "4417"]


async def test_unavailable_logged_once_each_way(
    hass: HomeAssistant,
    tcp_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Going unavailable and back is logged once each, at info level."""
    await async_receive(hass, tcp_entry, KAIFA_LONG)
    for _ in range(5):
        await _async_advance(hass, freezer, 61)
    await async_receive(hass, tcp_entry, KAIFA_SHORT)
    await async_receive(hass, tcp_entry, KAIFA_SHORT)

    assert _count(caplog, UNAVAILABLE_LOG) == 1
    assert _count(caplog, AVAILABLE_LOG) == 1
    assert all(
        r.levelname == "INFO"
        for r in caplog.records
        if UNAVAILABLE_LOG in r.getMessage() or AVAILABLE_LOG in r.getMessage()
    )


@pytest.mark.parametrize(
    ("interval", "available_after", "unavailable_after"),
    [
        pytest.param(2, 28, 31, id="fast-meter"),
        pytest.param(30, 170, 190, id="slow-source"),
    ],
)
async def test_timeout_learned_from_the_intervals(
    hass: HomeAssistant,
    tcp_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    interval: int,
    available_after: int,
    unavailable_after: int,
) -> None:
    """The timeout is 6 intervals, and at least 30 seconds."""
    await async_receive(hass, tcp_entry, KAIFA_LONG)
    for _ in range(5):
        await _async_advance(hass, freezer, interval)
        await async_receive(hass, tcp_entry, KAIFA_SHORT)

    await _async_advance(hass, freezer, available_after)
    assert STATE_UNAVAILABLE not in _amshan_states(hass, tcp_entry)

    await _async_advance(hass, freezer, unavailable_after - available_after)
    assert _amshan_states(hass, tcp_entry) == {STATE_UNAVAILABLE}


async def test_outage_is_not_learned_as_an_interval(
    hass: HomeAssistant,
    tcp_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """After a long outage, the timeout is still from the normal intervals."""
    await async_receive(hass, tcp_entry, KAIFA_LONG)
    for _ in range(5):
        await _async_advance(hass, freezer, 2)
        await async_receive(hass, tcp_entry, KAIFA_SHORT)
    await _async_advance(hass, freezer, 3600)

    await async_receive(hass, tcp_entry, KAIFA_SHORT)
    await _async_advance(hass, freezer, 31)

    assert _amshan_states(hass, tcp_entry) == {STATE_UNAVAILABLE}


async def _async_receive_at_intervals(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    intervals: list[float],
    frames: int = 1,
) -> None:
    """Receive a long frame, then short frames after each interval.

    frames is the number of short frames that come together each time.
    """
    await async_receive(hass, entry, KAIFA_LONG)
    for interval in intervals:
        await _async_advance(hass, freezer, interval)
        for _ in range(frames):
            await async_receive(hass, entry, KAIFA_SHORT)


async def _async_assert_timeout(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    limit: float,
) -> None:
    """Assert that the sensors go unavailable after limit seconds, not before."""
    await _async_advance(hass, freezer, limit - 5)
    assert STATE_UNAVAILABLE not in _amshan_states(hass, entry)
    await _async_advance(hass, freezer, 10)
    assert _amshan_states(hass, entry) == {STATE_UNAVAILABLE}


@pytest.mark.parametrize(
    ("intervals", "limit"),
    [
        pytest.param([2, 2, 15, 2, 2], 90, id="longest-counts"),
        pytest.param([2, 2, 2, 2], 60, id="four-are-not-enough"),
        pytest.param([10] + [2] * 20, 30, id="last-20-count"),
    ],
)
async def test_timeout_from_the_longest_of_the_last_intervals(
    hass: HomeAssistant,
    tcp_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    intervals: list[float],
    limit: float,
) -> None:
    """The timeout follows the longest of the last 20 intervals, from 5 known."""
    await _async_receive_at_intervals(hass, tcp_entry, freezer, intervals)

    await _async_assert_timeout(hass, tcp_entry, freezer, limit)


async def test_timeout_learned_from_a_source_slower_than_the_default(
    hass: HomeAssistant,
    tcp_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A source sending every 90 seconds gets a timeout of 9 minutes."""
    await _async_receive_at_intervals(hass, tcp_entry, freezer, [90] * 5)

    await _async_assert_timeout(hass, tcp_entry, freezer, 540)


async def test_messages_sent_together_do_not_lower_the_timeout(
    hass: HomeAssistant,
    tcp_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Many messages sent together, as by a Tibber Pulse, are not intervals."""
    await _async_receive_at_intervals(hass, tcp_entry, freezer, [10] * 5, frames=25)

    await _async_assert_timeout(hass, tcp_entry, freezer, 60)


async def test_not_unavailable_when_home_assistant_stops(
    hass: HomeAssistant,
    tcp_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Sensors are not set unavailable while Home Assistant stops."""
    await async_receive(hass, tcp_entry, KAIFA_LONG)

    hass.set_state(CoreState.stopping)
    try:
        await _async_advance(hass, freezer, 61)
        assert STATE_UNAVAILABLE not in _amshan_states(hass, tcp_entry)
    finally:
        hass.set_state(CoreState.running)


async def test_no_timer_after_unload(
    hass: HomeAssistant,
    tcp_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Unloading stops the watchdog. Timers left behind fail the test at teardown."""
    await async_receive(hass, tcp_entry, KAIFA_LONG)

    assert await hass.config_entries.async_unload(tcp_entry.entry_id)
    await _async_advance(hass, freezer, 3600)

    assert _count(caplog, UNAVAILABLE_LOG) == 0
    assert_no_errors(caplog)


@pytest.fixture
def transports() -> list[MagicMock]:
    """Return the transports made by the mocked connection factories."""
    return []


def _connection(transports: list[MagicMock]) -> Any:
    """Return a factory for connections that never send, lost when closed or aborted."""

    async def connect(*args: Any, **kwargs: Any) -> tuple[MagicMock, MagicMock]:
        protocol = MagicMock()
        protocol.done = asyncio.get_running_loop().create_future()
        transport = MagicMock()
        transport.is_closing.return_value = False

        def lose() -> None:
            transport.is_closing.return_value = True
            if not protocol.done.done():
                protocol.done.set_result(None)

        transport.close.side_effect = lose
        transport.abort.side_effect = lose
        transports.append(transport)
        return transport, protocol

    return connect


@pytest.fixture
def tcp_connection(transports: list[MagicMock]) -> Generator[None]:
    """Replace the TCP connection with one that never sends data."""
    with patch(
        "custom_components.amshan.metercon.han_tcp.create_tcp_message_connection",
        side_effect=_connection(transports),
    ):
        yield


async def _async_let_tasks_run() -> None:
    """Let tasks run, as a timer that is due at once would, without the clock."""
    for _ in range(50):
        await asyncio.sleep(0)


async def _async_wait_for_connection(
    hass: HomeAssistant, transports: list[MagicMock], count: int
) -> None:
    """Wait until the connection manager has made count connections."""
    # Not asyncio.timeout(): the frozen clock would never let it expire
    for _ in range(100):
        if len(transports) >= count:
            break
        await asyncio.sleep(0)
    assert len(transports) == count, "not the expected connections"
    await hass.async_block_till_done()


def _aborts(transports: list[MagicMock]) -> int:
    return sum(t.abort.call_count for t in transports)


@pytest.mark.usefixtures("tcp_connection")
async def test_tcp_connection_dropped_with_growing_pause(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    transports: list[MagicMock],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A silent TCP connection is dropped after the timeout, then with growing pauses.

    The pauses are 2, 4 and 8 minutes, then 15, so a dead peer never leaves the
    connection hanging, and a meter without power is not asked again and again.
    """
    await async_setup_tcp_entry(hass)
    await _async_wait_for_connection(hass, transports, 1)

    await _async_advance(hass, freezer, 58)
    assert _aborts(transports) == 0
    await _async_advance(hass, freezer, 3)
    assert _aborts(transports) == 1
    await _async_wait_for_connection(hass, transports, 2)

    # Each drop happens when the time is advanced past it, so the next pause is
    # counted from there
    for drops, pause in enumerate((2, 4, 8, 15, 15), start=2):
        await _async_advance(hass, freezer, pause * 60 - 5)
        assert _aborts(transports) == drops - 1
        await _async_advance(hass, freezer, 10)
        assert _aborts(transports) == drops
        await _async_wait_for_connection(hass, transports, drops + 1)
    assert_no_errors(caplog)


@pytest.mark.parametrize("is_valid", [True, False])
@pytest.mark.usefixtures("tcp_connection")
async def test_undecodable_data_keeps_the_connection(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    transports: list[MagicMock],
    is_valid: bool,  # noqa: FBT001
) -> None:
    """Data not understood keeps the connection, but not the sensors, available."""
    entry = await async_setup_tcp_entry(hass)
    await _async_wait_for_connection(hass, transports, 1)
    await async_receive(hass, entry, KAIFA_LONG)

    queue = entry.runtime_data.integration.measure_queue
    for _ in range(6):
        await _async_advance(hass, freezer, 30)
        queue.put_nowait(UndecodableMessage(is_valid=is_valid))
        await hass.async_block_till_done()

    assert _amshan_states(hass, entry) == {STATE_UNAVAILABLE}
    assert _aborts(transports) == 0
    assert len(transports) == 1
    transports[0].close.assert_not_called()


@pytest.mark.parametrize(
    ("port", "aborts"),
    [
        pytest.param("/dev/ttyUSB0", 0, id="local"),
        pytest.param("socket://192.0.2.10:3001", 1, id="socket-url"),
        pytest.param("tcp://192.0.2.10:3001", 1, id="tcp-url"),
        pytest.param("rfc2217://192.0.2.10:3001", 1, id="rfc2217-url"),
        pytest.param("esphome://192.0.2.10/?port_name=han", 1, id="esphome-url"),
        pytest.param(" socket://192.0.2.10:3001", 1, id="blank-before-url"),
        # A local port given as a URL
        pytest.param("device:///dev/ttyUSB0", 0, id="device-url"),
    ],
)
async def test_serial_connection_dropped_only_for_a_url(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    transports: list[MagicMock],
    port: str,
    aborts: int,
) -> None:
    """A serial port URL is dropped like a network connection, a local port is not."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data={
            CONF_CONNECTION_TYPE: "serial",
            CONF_CONNECTION_CONFIG: {**SERIAL_CONFIG, CONF_SERIAL_PORT: port},
        },
    )
    entry.add_to_hass(hass)
    with patch(
        "custom_components.amshan.metercon.han_serial.create_serial_message_connection",
        side_effect=_connection(transports),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await _async_wait_for_connection(hass, transports, 1)

        await _async_advance(hass, freezer, 61)

        assert _aborts(transports) == aborts
        if not aborts:
            assert len(transports) == 1
            transports[0].close.assert_not_called()


@pytest.mark.usefixtures("mock_meter_connection")
async def test_energy_statistics_unchanged_by_an_outage(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The last energy value written again after an outage is no new cycle."""
    freezer.move_to(PERIOD_START)
    assert await async_setup_component(hass, "sensor", {})
    entry = await async_setup_tcp_entry(hass)
    await async_receive(hass, entry, AIDON_HOURLY)
    energy = hass.states.get(AIDON_ENERGY).state
    await _async_advance(hass, freezer, 61)
    assert hass.states.get(AIDON_ENERGY).state == STATE_UNAVAILABLE

    # A message without the energy value, so the sensor has its last value again.
    # The short Kaifa list serves, as only the values matter here.
    await async_receive(hass, entry, KAIFA_SHORT)
    assert hass.states.get(AIDON_ENERGY).state == energy
    await _async_advance(hass, freezer, 60)
    await async_receive(hass, entry, AIDON_HOURLY)
    await async_wait_recording_done(hass)
    freezer.move_to(PERIOD_START + dt.timedelta(minutes=5))
    do_adhoc_statistics(hass, start=PERIOD_START)
    await async_wait_recording_done(hass)

    stats = await get_instance(hass).async_add_executor_job(
        partial(
            statistics_during_period,
            hass,
            PERIOD_START,
            statistic_ids={AIDON_ENERGY},
            period="5minute",
            types={"state", "sum"},
        )
    )
    assert [(row["state"], row["sum"]) for row in stats[AIDON_ENERGY]] == [
        (pytest.approx(float(energy)), pytest.approx(0))
    ]
    assert "Detected new cycle" not in caplog.text
    assert_no_errors(caplog)


@pytest.mark.usefixtures("tcp_connection")
async def test_drops_of_a_silent_connection_logged_once(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    transports: list[MagicMock],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Only the first drop while the meter is silent is logged at info level."""
    caplog.set_level(logging.DEBUG, logger="custom_components.amshan")
    entry = await async_setup_tcp_entry(hass)
    await _async_wait_for_connection(hass, transports, 1)
    for drops, wait in enumerate((61, 121, 241), start=1):
        await _async_advance(hass, freezer, wait)
        await _async_wait_for_connection(hass, transports, drops + 1)
    assert _aborts(transports) == 3

    # Data, and silence again, starts a new silent period. The sensors are made
    # from this data, after the silence, and are available.
    await async_receive(hass, entry, KAIFA_LONG)
    assert STATE_UNAVAILABLE not in _amshan_states(hass, entry)
    await _async_advance(hass, freezer, 61)
    assert _aborts(transports) == 4

    drops = [r for r in caplog.records if DROP_LOG in r.getMessage()]
    assert [r.levelname for r in drops] == ["INFO", "DEBUG", "DEBUG", "INFO"]


async def test_no_connection_to_drop_is_not_logged_as_dropped(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Without an open connection, nothing is said to connect again."""
    caplog.set_level(logging.DEBUG, logger="custom_components.amshan.watchdog")
    transports: list[MagicMock] = []
    connect = _connection(transports)

    async def first_then_gone(*args: Any, **kwargs: Any) -> tuple[MagicMock, MagicMock]:
        # The setup opens the first, and the host is gone when it is lost
        if transports:
            msg = "no route to host"
            raise OSError(msg)
        return await connect(*args, **kwargs)

    with patch(
        "custom_components.amshan.metercon.han_tcp.create_tcp_message_connection",
        side_effect=first_then_gone,
    ):
        await async_setup_tcp_entry(hass)
        transports[0].close()
        await _async_let_tasks_run()
        await _async_advance(hass, freezer, 61)

    assert "no open connection to drop" in caplog.text
    assert DROP_LOG not in caplog.text


async def test_no_connection_after_a_drop_is_tried_again_after_the_timeout(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    transports: list[MagicMock],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When the host is gone after a drop, dropping is tried once each timeout.

    The connection that was dropped cannot be made again, so there is no open
    connection at the next drop. The try after it is a timeout later, not at once.
    """
    caplog.set_level(logging.DEBUG, logger="custom_components.amshan.watchdog")
    connect = _connection(transports)

    async def connect_once(*args: Any, **kwargs: Any) -> tuple[MagicMock, MagicMock]:
        if transports:
            msg = "host is down"
            raise OSError(msg)
        return await connect(*args, **kwargs)

    with patch(
        "custom_components.amshan.metercon.han_tcp.create_tcp_message_connection",
        side_effect=connect_once,
    ):
        await async_setup_tcp_entry(hass)
        await _async_wait_for_connection(hass, transports, 1)
        await _async_advance(hass, freezer, 61)
        assert _aborts(transports) == 1

        # The pause after the drop is over, and there is no connection to drop
        await _async_advance(hass, freezer, 125)
        await _async_let_tasks_run()
        assert _count(caplog, "no open connection to drop") == 1

        await _async_advance(hass, freezer, 61)
        assert _count(caplog, "no open connection to drop") == 2


async def test_drop_after_no_connection_to_drop_is_followed_by_the_pause(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    transports: list[MagicMock],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A drop after a try with no connection waits the pause before the next."""
    caplog.set_level(logging.DEBUG, logger="custom_components.amshan.watchdog")
    connect = _connection(transports)
    tries = 0

    async def connect_later(*args: Any, **kwargs: Any) -> tuple[MagicMock, MagicMock]:
        nonlocal tries
        tries += 1
        # The setup opens the first, and the host is down when it is lost
        if tries == 2:
            msg = "host is down"
            raise OSError(msg)
        return await connect(*args, **kwargs)

    with patch(
        "custom_components.amshan.metercon.han_tcp.create_tcp_message_connection",
        side_effect=connect_later,
    ):
        await async_setup_tcp_entry(hass)
        transports[0].close()
        await _async_let_tasks_run()
        # No connection at the first timeout, then one is made
        await _async_advance(hass, freezer, 61)
        assert _count(caplog, "no open connection to drop") == 1
        await _async_wait_for_connection(hass, transports, 2)

        await _async_advance(hass, freezer, 61)
        assert _aborts(transports) == 1
        await _async_wait_for_connection(hass, transports, 3)
        await _async_let_tasks_run()
        assert _aborts(transports) == 1

        # Not a timeout after the drop, but the pause of two minutes
        await _async_advance(hass, freezer, 61)
        assert _aborts(transports) == 1
        await _async_advance(hass, freezer, 60)
        assert _aborts(transports) == 2


@pytest.mark.usefixtures("tcp_connection")
async def test_error_dropping_the_connection_keeps_the_watchdog(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    transports: list[MagicMock],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An error dropping the connection is logged, and dropping is tried again."""
    await async_setup_tcp_entry(hass)
    await _async_wait_for_connection(hass, transports, 1)
    transports[0].abort.side_effect = OSError("cannot abort")

    await _async_advance(hass, freezer, 61)
    await _async_advance(hass, freezer, 125)

    assert transports[0].abort.call_count == 2
    assert "cannot abort" in caplog.text


@pytest.mark.usefixtures("mqtt_mock")
async def test_mqtt_sensors_unavailable_without_data(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """MQTT sensors go unavailable too; there is no connection to drop."""
    entry = await async_setup_mqtt_entry(hass, "han/meter")
    assert entry.runtime_data.integration.drop_connection is None
    await async_receive(hass, entry, KAIFA_LONG)

    await _async_advance(hass, freezer, 61)

    assert _amshan_states(hass, entry) == {STATE_UNAVAILABLE}


async def test_reload_starts_a_new_watchdog(
    hass: HomeAssistant,
    tcp_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """After a reload, only the new watchdog watches the sensors."""
    await async_receive(hass, tcp_entry, KAIFA_LONG)
    await _async_advance(hass, freezer, 30)
    assert await hass.config_entries.async_reload(tcp_entry.entry_id)
    await hass.async_block_till_done()
    await async_receive(hass, tcp_entry, KAIFA_LONG)

    # Past the timeout of the data before the reload
    await _async_advance(hass, freezer, 40)
    assert STATE_UNAVAILABLE not in _amshan_states(hass, tcp_entry)

    await _async_advance(hass, freezer, 25)
    assert _amshan_states(hass, tcp_entry) == {STATE_UNAVAILABLE}
    assert _count(caplog, UNAVAILABLE_LOG) == 1


async def test_try_without_a_connection_is_not_a_drop(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A connection made after a try without one is dropped after the timeout.

    The try does not lengthen the pause, and the first real drop is logged.
    """
    drop = MagicMock(side_effect=[False, True])
    stop = NoDataWatchdog(hass, MagicMock(), drop).async_start()

    await _async_advance(hass, freezer, 61)
    assert drop.call_count == 1
    await _async_advance(hass, freezer, 61)
    stop()

    assert drop.call_count == 2
    assert [r.levelname for r in caplog.records if DROP_LOG in r.getMessage()] == [
        "INFO"
    ]
