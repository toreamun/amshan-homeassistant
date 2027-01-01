"""Tests for changing the connection of an entry that is set up."""

import asyncio
from collections.abc import Callable
import errno
import re
import threading
from typing import Any
from unittest.mock import MagicMock, patch

from han import dlde
from han.common import MeterMessageBase
import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_mqtt_message
from pytest_homeassistant.typing import MqttMockHAClient

from custom_components.amshan.config_flow import _form_input
from custom_components.amshan.const import (
    CONF_ALWAYS_ZERO_HANDLED,
    CONF_CONNECTION_CONFIG,
    CONF_CONNECTION_TYPE,
    CONF_METER_INFO,
    CONF_MQTT_TOPICS,
    CONF_SERIAL_BAUDRATE,
    CONF_SERIAL_BYTESIZE,
    CONF_SERIAL_DSRDTR,
    CONF_SERIAL_PORT,
    CONF_SERIAL_RTSCTS,
    CONF_SERIAL_STOPBITS,
    CONF_SERIAL_XONXOFF,
    CONF_TCP_HOST,
    CONF_TCP_PORT,
    DOMAIN,
    ConnectionType,
)
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryDisabler,
    ConfigEntryState,
)
from homeassistant.const import CONF_DEVICE
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, UnknownFlow
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import entity_registry as er

from . import (
    AIDON_HOURLY,
    AIDON_METER_INFO,
    KAIFA_LONG,
    KAIFA_METER_INFO,
    KAIFA_SHORT,
    LANGUAGES,
    SERIAL_CONFIG,
    assert_no_errors,
    async_receive,
    read_fixture_bytes,
    tcp_data,
    translations,
)
from .flow import (
    ADVANCED_DEFAULTS,
    MENU_OPTIONS,
    READ_METER_TASK,
    SERIAL_INPUT,
    Connect,
    async_submit,
    async_wait_for_reading,
    fake_connection_factory,
    is_reading_locked,
    patch_connection,
    patch_frame_wait,
    shown_in_form,
    suggested_value,
)
from .frames import p1_readout
from .p1 import (
    ELECTRICITY_METER_ID,
    GAS_METER_ID,
    NEW_GAS_METER_ID,
    OTHER_ELECTRICITY_METER_ID,
    P1_IDENT,
    P1_STORED,
    p1_with_gas_meter,
)

BY_ID_PORT = "/dev/serial/by-id/usb-Reader-if00-port0"
KAIFA_UNIQUE_ID = "kaifa-ma304h3e-7359992890941742"
KAIFA_TITLE = "Kaifa MA304H3E (network)"
SAME_ADDRESS = {CONF_TCP_HOST: "192.0.2.10", CONF_TCP_PORT: 3001}
NEW_ADDRESS = {CONF_TCP_HOST: "192.0.2.20", CONF_TCP_PORT: 3002}

pytestmark = pytest.mark.usefixtures("mock_meter_connection")


def _data(connection_type: str, config: dict[str, Any]) -> dict[str, Any]:
    """Return the data of an entry of the Kaifa meter on the connection."""
    return {
        CONF_CONNECTION_TYPE: connection_type,
        CONF_CONNECTION_CONFIG: config,
        CONF_METER_INFO: KAIFA_METER_INFO,
    }


# From Home Assistant 2027.1, it refuses to change an entry that is disabled or
# not migrated, before the flow of the integration starts
HOME_ASSISTANT_REFUSES = hasattr(ConfigEntry, "_async_check_flow_update")
ONLY_IF_HOME_ASSISTANT_DOES_NOT_REFUSE = pytest.mark.skipif(
    HOME_ASSISTANT_REFUSES, reason="Home Assistant refuses it before the flow"
)
ONLY_IF_HOME_ASSISTANT_REFUSES = pytest.mark.skipif(
    not HOME_ASSISTANT_REFUSES, reason="Home Assistant leaves it to the flow"
)


def _entry(**changes: Any) -> MockConfigEntry:
    """Return an entry of the Kaifa meter on the network, with changes."""
    return MockConfigEntry(
        **{
            "domain": DOMAIN,
            "version": 3,
            "title": KAIFA_TITLE,
            "unique_id": KAIFA_UNIQUE_ID,
            "data": {**tcp_data(), CONF_METER_INFO: KAIFA_METER_INFO},
            **changes,
        }
    )


def _entry_without_id(**changes: Any) -> MockConfigEntry:
    """Return an entry of the Aidon meter, which sends no meter id."""
    return _entry(
        **{
            "title": "Aidon (network)",
            "unique_id": None,
            "data": {**tcp_data(), CONF_METER_INFO: AIDON_METER_INFO},
            **changes,
        }
    )


async def _async_set_up(hass: HomeAssistant, entry: MockConfigEntry) -> MockConfigEntry:
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def _async_form(
    hass: HomeAssistant, entry: MockConfigEntry, step: str = "network_connection"
) -> dict:
    """Start to reconfigure the entry, and choose a connection type in the menu."""
    result = await entry.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.MENU
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": step}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == step
    return result


def _meter(
    fixture: str | MeterMessageBase | None,
    error: Exception | None = None,
    delay: float = 0,
    on_connect: Callable[[], None] = lambda: None,
    protocol: MagicMock | None = None,
) -> Any:
    """Patch the connection of the flow to one to a meter that sends the fixture."""
    factory = fake_connection_factory(fixture, delay, error, protocol=protocol)

    def get_connection_factory(
        config: object, queue: asyncio.Queue, *_: object
    ) -> Connect:
        on_connect()
        return factory(config, queue)

    return patch_connection(side_effect=get_connection_factory)


async def _async_reconfigure(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    user_input: dict[str, Any],
    fixture: str | MeterMessageBase | None = KAIFA_LONG,
    step: str = "network_connection",
    **meter: Any,
) -> dict:
    """Reconfigure the entry with a meter that sends the fixture."""
    result = await _async_form(hass, entry, step)
    with (
        _meter(fixture, **meter),
        patch_frame_wait(0.05),
    ):
        result = await async_submit(hass, result["flow_id"], user_input)
    await hass.async_block_till_done()
    return result


def _assert_reconfigured(result: dict, reason: str = "reconfigure_successful") -> None:
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == reason


async def test_reconfigured_entry_gets_the_text_of_the_integration(
    hass: HomeAssistant,
) -> None:
    """The frontend looks the text up in the translations of the integration.

    It uses the domain of the flow unless the result names another one.
    """
    entry = await _async_set_up(hass, _entry())

    result = await _async_reconfigure(hass, entry, NEW_ADDRESS)

    _assert_reconfigured(result)
    assert result.get("translation_domain") is None


async def test_menu_has_the_type_of_the_entry_first(hass: HomeAssistant) -> None:
    """The menu has the same choices as the setup, with the one in use first."""
    entry = await _async_set_up(hass, _entry())

    result = await entry.start_reconfigure_flow(hass)

    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == "reconfigure"
    assert result["description_placeholders"] == {
        "title": KAIFA_TITLE,
        "connection": "`192.0.2.10:3001`",
    }
    assert result["menu_options"][0] == "network_connection"
    assert sorted(result["menu_options"]) == sorted(MENU_OPTIONS)


async def test_network_form_shows_the_connection_of_the_entry(
    hass: HomeAssistant,
) -> None:
    """The network form has the host and port of the entry."""
    entry = await _async_set_up(hass, _entry())

    result = await _async_form(hass, entry)

    assert suggested_value(result, CONF_TCP_HOST) == "192.0.2.10"
    assert suggested_value(result, CONF_TCP_PORT) == 3001


@pytest.mark.parametrize(("stopbits", "shown"), [(1.0, "1"), (1.5, "1.5")])
async def test_serial_form_shows_the_connection_of_the_entry(
    hass: HomeAssistant, stopbits: float, shown: str
) -> None:
    """The serial form has the port, and the settings in the section as it takes them.

    They are stored next to the port, and as numbers.
    """
    config = {**SERIAL_CONFIG, "baudrate": 9600, "parity": "O", "stopbits": stopbits}
    entry = await _async_set_up(
        hass,
        _entry(data=_data("serial", config)),
    )

    result = await _async_form(hass, entry, "serial_connection")

    assert suggested_value(result, CONF_SERIAL_PORT) == SERIAL_CONFIG[CONF_SERIAL_PORT]
    assert shown_in_form(result["data_schema"])["advanced"] == {
        **ADVANCED_DEFAULTS,
        "baudrate": "9600",
        "parity": "o",
        "stopbits": shown,
    }


async def test_mqtt_form_shows_the_topics_of_the_entry(
    hass: HomeAssistant, mqtt_mock: MqttMockHAClient
) -> None:
    """The MQTT form has each topic of the entry in a field of its own."""
    entry = await _async_set_up(
        hass,
        _entry(data=_data("hass_mqtt", {CONF_MQTT_TOPICS: "han/a,han/b"})),
    )

    result = await _async_form(hass, entry, "hass_mqtt_connection")

    assert suggested_value(result, CONF_MQTT_TOPICS) == ["han/a", "han/b"]


async def test_form_of_another_type_is_not_filled_from_the_entry(
    hass: HomeAssistant,
) -> None:
    """A type the entry does not have shows its form as the setup does."""
    entry = await _async_set_up(hass, _entry())

    result = await _async_form(hass, entry, "serial_connection")

    assert suggested_value(result, CONF_SERIAL_PORT) is None


async def test_new_address_keeps_the_entry_and_its_entities(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """A new address is stored and used, with the same entry and entities."""
    entry = await _async_set_up(hass, _entry(options={"scale_factor": 2.0}))
    await async_receive(hass, entry, KAIFA_LONG)
    before = {
        e.entity_id: e.unique_id
        for e in er.async_entries_for_config_entry(entity_registry, entry.entry_id)
    }
    assert before

    _assert_reconfigured(await _async_reconfigure(hass, entry, NEW_ADDRESS))

    assert hass.config_entries.async_entries(DOMAIN) == [entry]
    assert entry.data[CONF_CONNECTION_TYPE] == "network_tcpip"
    assert entry.data[CONF_CONNECTION_CONFIG] == NEW_ADDRESS
    assert entry.data[CONF_METER_INFO] == KAIFA_METER_INFO
    assert entry.unique_id == KAIFA_UNIQUE_ID
    assert entry.title == KAIFA_TITLE
    assert entry.options == {"scale_factor": 2.0}
    assert entry.state is ConfigEntryState.LOADED

    await async_receive(hass, entry, KAIFA_LONG)
    after = {
        e.entity_id: e.unique_id
        for e in er.async_entries_for_config_entry(entity_registry, entry.entry_id)
    }
    assert after == before


async def test_answer_about_sensors_that_are_always_zero_is_kept(
    hass: HomeAssistant,
) -> None:
    """Otherwise a user who keeps the sensors would be asked again."""
    data = {
        **tcp_data(),
        CONF_METER_INFO: KAIFA_METER_INFO,
        CONF_ALWAYS_ZERO_HANDLED: True,
    }
    entry = await _async_set_up(hass, _entry(data=data))

    _assert_reconfigured(await _async_reconfigure(hass, entry, NEW_ADDRESS))

    assert entry.data[CONF_CONNECTION_CONFIG] == NEW_ADDRESS
    assert entry.data[CONF_ALWAYS_ZERO_HANDLED] is True


@pytest.mark.parametrize(
    ("title", "expected"),
    [(KAIFA_TITLE, "Kaifa MA304H3E (serial)"), ("Cabin", "Cabin")],
)
async def test_another_type_changes_only_a_title_that_the_setup_made(
    hass: HomeAssistant, title: str, expected: str
) -> None:
    """The type in the title follows the connection, but a title of the user stays."""
    entry = await _async_set_up(hass, _entry(title=title))

    _assert_reconfigured(
        await _async_reconfigure(hass, entry, SERIAL_INPUT, step="serial_connection")
    )

    assert entry.title == expected
    assert entry.data[CONF_CONNECTION_TYPE] == "serial"
    assert entry.data[CONF_CONNECTION_CONFIG] == {
        **SERIAL_CONFIG,
        CONF_SERIAL_PORT: "/dev/ttyUSB0",
    }
    assert entry.state is ConfigEntryState.LOADED


async def test_unchanged_connection_loads_the_entry_again_without_reading(
    hass: HomeAssistant, mock_meter_connection: MagicMock
) -> None:
    """The same connection is not read, as the entry has it already."""
    entry = await _async_set_up(hass, _entry())
    tried = MagicMock()

    _assert_reconfigured(
        await _async_reconfigure(hass, entry, SAME_ADDRESS, on_connect=tried),
        "connection_unchanged",
    )

    tried.assert_not_called()
    assert mock_meter_connection.connect_loop.await_count == 2
    assert entry.state is ConfigEntryState.LOADED


async def test_unchanged_connection_tells_that_the_meter_was_not_read(
    hass: HomeAssistant, mock_meter_connection: MagicMock
) -> None:
    """The entry is loaded again with a text of its own, from the integration."""
    entry = await _async_set_up(hass, _entry())

    result = await _async_reconfigure(hass, entry, SAME_ADDRESS)

    _assert_reconfigured(result, "connection_unchanged")
    assert result.get("translation_domain") is None


async def test_socket_url_of_the_same_connection_loads_the_entry_again(
    hass: HomeAssistant, mock_meter_connection: MagicMock
) -> None:
    """A socket:// URL in the serial port field is the network connection it names."""
    entry = await _async_set_up(hass, _entry())
    tried = MagicMock()

    _assert_reconfigured(
        await _async_reconfigure(
            hass,
            entry,
            {**SERIAL_INPUT, "port": "socket://192.0.2.10:3001"},
            step="serial_connection",
            on_connect=tried,
        ),
        "connection_unchanged",
    )

    tried.assert_not_called()
    assert mock_meter_connection.connect_loop.await_count == 2
    assert entry.data[CONF_CONNECTION_CONFIG] == SAME_ADDRESS


async def test_another_meter_is_refused(hass: HomeAssistant) -> None:
    """A meter with another meter id is not taken for the meter of the entry."""
    entry = await _async_set_up(hass, _entry(unique_id="kaifa-ma304h3e-1"))
    data = dict(entry.data)

    result = await _async_reconfigure(hass, entry, NEW_ADDRESS)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_meter"
    assert entry.data == data
    assert entry.state is ConfigEntryState.LOADED


async def test_missing_meter_id_is_an_error_when_the_entry_has_one(
    hass: HomeAssistant,
) -> None:
    """A meter that has not sent its meter id may be another, so it is not accepted."""
    entry = await _async_set_up(hass, _entry())
    data = dict(entry.data)

    result = await _async_reconfigure(hass, entry, NEW_ADDRESS, KAIFA_SHORT)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "network_connection"
    assert result["errors"] == {"base": "no_meter_id"}
    assert result["description_placeholders"]["title"] == entry.title
    assert entry.data == data


@pytest.mark.parametrize(
    "other", [{"manufacturer": "Kamstrup"}, {"type": "MA105H2E"}, {"meter_id": "1"}]
)
async def test_entry_without_id_is_not_moved_to_another_meter(
    hass: HomeAssistant, other: dict[str, str]
) -> None:
    """Without a unique id, what is known of the meter tells that one is another."""
    info = {**KAIFA_METER_INFO, "meter_id": None, **other}
    entry = await _async_set_up(
        hass, _entry(unique_id=None, data={**tcp_data(), CONF_METER_INFO: info})
    )

    result = await _async_reconfigure(hass, entry, NEW_ADDRESS)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_meter"
    assert entry.data[CONF_CONNECTION_CONFIG] == SAME_ADDRESS


async def test_meter_without_id_is_confirmed(hass: HomeAssistant) -> None:
    """Two like meters without a meter id look the same, so the user confirms it."""
    entry = await _async_set_up(hass, _entry_without_id())

    result = await _async_reconfigure(hass, entry, NEW_ADDRESS, AIDON_HOURLY)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "confirm_meter"
    assert entry.data[CONF_CONNECTION_CONFIG] == SAME_ADDRESS

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    await hass.async_block_till_done()

    _assert_reconfigured(result)
    assert entry.data[CONF_CONNECTION_CONFIG] == NEW_ADDRESS
    assert entry.unique_id is None
    assert entry.state is ConfigEntryState.LOADED


async def test_entry_without_id_can_be_reconfigured_when_the_meter_sends_one(
    hass: HomeAssistant,
) -> None:
    """An entry made from a short list has no meter id, though its meter has one."""
    info = {**KAIFA_METER_INFO, "type": None, "meter_id": None}
    entry = await _async_set_up(
        hass,
        _entry(unique_id=None, data={**tcp_data(), CONF_METER_INFO: info}),
    )

    result = await _async_reconfigure(hass, entry, NEW_ADDRESS, KAIFA_LONG)
    assert result["step_id"] == "confirm_meter"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    await hass.async_block_till_done()

    _assert_reconfigured(result)
    assert entry.unique_id is None
    assert entry.data == _data("network_tcpip", NEW_ADDRESS)


async def test_entry_is_unloaded_before_its_own_connection_is_read(
    hass: HomeAssistant, mock_meter_connection: MagicMock
) -> None:
    """A serial port is opened by the flow only when the entry has closed it."""
    port = "/dev/ttyUSB0"
    entry = await _async_set_up(
        hass,
        _entry(data=_data("serial", {**SERIAL_CONFIG, CONF_SERIAL_PORT: port})),
    )
    seen: list[tuple[ConfigEntryState, int]] = []

    def note() -> None:
        closed = mock_meter_connection.wait_closed.await_count
        seen.append((entry.state, closed))

    changed = {"port": port, "advanced": {**SERIAL_INPUT["advanced"], "parity": "e"}}
    _assert_reconfigured(
        await _async_reconfigure(
            hass, entry, changed, step="serial_connection", on_connect=note
        )
    )

    assert seen == [(ConfigEntryState.NOT_LOADED, 1)]

    # Before and after, and not once more when the flow ends
    assert mock_meter_connection.connect_loop.await_count == 2
    assert entry.data[CONF_CONNECTION_CONFIG]["parity"] == "E"
    assert entry.state is ConfigEntryState.LOADED


NETWORK = ("network_tcpip", SAME_ADDRESS)
MQTT = ("hass_mqtt", {CONF_MQTT_TOPICS: "han/a"})


@pytest.mark.parametrize(
    ("own", "step", "user_input", "state"),
    [
        (NETWORK, "network_connection", NEW_ADDRESS, ConfigEntryState.NOT_LOADED),
        (
            NETWORK,
            "hass_mqtt_connection",
            {CONF_MQTT_TOPICS: ["han/b"]},
            ConfigEntryState.LOADED,
        ),
        (MQTT, "network_connection", NEW_ADDRESS, ConfigEntryState.LOADED),
        (
            MQTT,
            "hass_mqtt_connection",
            {CONF_MQTT_TOPICS: ["han/b"]},
            ConfigEntryState.LOADED,
        ),
    ],
)
async def test_entry_is_stopped_if_it_may_hold_what_is_read(
    hass: HomeAssistant,
    mqtt_mock: MqttMockHAClient,
    own: tuple[str, dict[str, Any]],
    step: str,
    user_input: dict[str, Any],
    state: ConfigEntryState,
) -> None:
    """Another address can lead to the same server or port, which takes one client.

    Any number can subscribe to a topic, and it takes no port, so MQTT stops nothing.
    """
    entry = await _async_set_up(hass, _entry(data=_data(*own)))
    result = await _async_form(hass, entry, step)

    with _meter(None):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input
        )
        assert result["type"] is FlowResultType.SHOW_PROGRESS
        assert entry.state is state
        hass.config_entries.flow.async_abort(result["flow_id"])
        await async_wait_for_reading(hass)

    assert entry.state is ConfigEntryState.LOADED


# The same connection as that of the entry, written in another way, so that it is
# the same port to open, but not an unchanged entry
SAME_PORT_AS_URL = {**SERIAL_INPUT, "port": "tcp://192.0.2.10:3001"}


def _reading() -> asyncio.Task:
    """Return the task that reads the meter."""
    return next(t for t in asyncio.all_tasks() if t.get_name() == READ_METER_TASK)


async def _async_begin_on_the_same_connection(
    hass: HomeAssistant, entry: MockConfigEntry
) -> str:
    """Send the form with the connection of the entry, and return the flow id."""
    result = await _async_form(hass, entry, "serial_connection")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], SAME_PORT_AS_URL
    )
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    assert entry.state is ConfigEntryState.NOT_LOADED
    return result["flow_id"]


async def test_entry_is_loaded_again_when_the_reading_fails(
    hass: HomeAssistant,
) -> None:
    """The meter is read by the entry while the user corrects the form."""
    entry = await _async_set_up(hass, _entry())
    data = dict(entry.data)

    result = await _async_reconfigure(
        hass,
        entry,
        SAME_PORT_AS_URL,
        step="serial_connection",
        error=ConnectionRefusedError(errno.ECONNREFUSED, "Refused"),
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}
    assert entry.state is ConfigEntryState.LOADED
    assert entry.data == data


async def test_entry_is_loaded_again_when_the_meter_is_another(
    hass: HomeAssistant,
) -> None:
    """An entry unloaded for the reading goes on when the meter is refused."""
    entry = await _async_set_up(hass, _entry(unique_id="kaifa-ma304h3e-1"))

    result = await _async_reconfigure(
        hass, entry, SAME_PORT_AS_URL, step="serial_connection"
    )

    assert result["reason"] == "wrong_meter"
    assert entry.state is ConfigEntryState.LOADED


async def test_entry_is_loaded_again_when_the_dialog_is_closed(
    hass: HomeAssistant,
    mock_meter_connection: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Closing the dialog while the meter is read does not leave the entry stopped."""
    entry = await _async_set_up(hass, _entry())
    done: list[bool] = []
    with _meter(None):
        flow_id = await _async_begin_on_the_same_connection(hass, entry)
        await asyncio.sleep(0)
        reading = _reading()

        def connect(*_: object) -> MagicMock:
            done.append(reading.done())
            return mock_meter_connection

        with patch(
            "custom_components.amshan.async_setup_meter_connection", side_effect=connect
        ):
            hass.config_entries.flow.async_abort(flow_id)
            await async_wait_for_reading(hass)

    # The reading ends, and closes the port, before the entry opens it
    assert done == [True]
    assert entry.state is ConfigEntryState.LOADED
    assert_no_errors(caplog)


async def test_entry_is_loaded_again_when_the_confirmation_is_closed(
    hass: HomeAssistant,
) -> None:
    """Closing the dialog at the confirmation does not leave the entry stopped."""
    entry = await _async_set_up(hass, _entry_without_id())
    result = await _async_reconfigure(
        hass, entry, SAME_PORT_AS_URL, AIDON_HOURLY, step="serial_connection"
    )
    assert result["step_id"] == "confirm_meter"

    # The entry goes on also while the user decides
    assert entry.state is ConfigEntryState.LOADED

    hass.config_entries.flow.async_abort(result["flow_id"])
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.data[CONF_CONNECTION_CONFIG] == SAME_ADDRESS


async def test_entry_waiting_to_retry_does_not_retry_while_the_meter_is_read(
    hass: HomeAssistant,
) -> None:
    """An entry whose port was gone is the one most in need of a reconfigure."""
    entry = _entry()
    entry.add_to_hass(hass)
    with patch(
        "custom_components.amshan.async_setup_meter_connection",
        side_effect=ConfigEntryNotReady("Gone"),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY
    seen: list[ConfigEntryState] = []

    _assert_reconfigured(
        await _async_reconfigure(
            hass,
            entry,
            SAME_PORT_AS_URL,
            step="serial_connection",
            on_connect=lambda: seen.append(entry.state),
        )
    )

    assert seen == [ConfigEntryState.NOT_LOADED]
    assert entry.state is ConfigEntryState.LOADED


@ONLY_IF_HOME_ASSISTANT_DOES_NOT_REFUSE
@pytest.mark.parametrize(
    ("fixture", "stored"), [(KAIFA_LONG, True), (None, False)], ids=["read", "failed"]
)
async def test_disabled_entry_is_not_started(
    hass: HomeAssistant, fixture: str | None, *, stored: bool
) -> None:
    """A disabled entry can be changed, and stays disabled, also when it fails."""
    entry = _entry(disabled_by=ConfigEntryDisabler.USER)
    entry.add_to_hass(hass)

    await _async_reconfigure(
        hass,
        entry,
        SAME_PORT_AS_URL,
        fixture,
        step="serial_connection",
        error=None if fixture else OSError("Failed"),
    )

    assert entry.state is ConfigEntryState.NOT_LOADED
    assert (entry.data[CONF_CONNECTION_TYPE] == "serial") is stored


@ONLY_IF_HOME_ASSISTANT_REFUSES
async def test_home_assistant_refuses_to_change_a_disabled_entry(
    hass: HomeAssistant,
) -> None:
    """The entry is left as it is, and not started."""
    entry = _entry(disabled_by=ConfigEntryDisabler.USER)
    entry.add_to_hass(hass)
    data = dict(entry.data)

    result = await entry.start_reconfigure_flow(hass)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "entry_disabled"
    assert result["translation_domain"] == "homeassistant"
    assert entry.data == data
    assert entry.state is ConfigEntryState.NOT_LOADED


async def test_entry_disabled_while_the_meter_is_read_is_not_started(
    hass: HomeAssistant,
) -> None:
    """The entry is not loaded again after the user has disabled it."""
    entry = await _async_set_up(hass, _entry())
    with _meter(None):
        flow_id = await _async_begin_on_the_same_connection(hass, entry)
        await hass.config_entries.async_set_disabled_by(
            entry.entry_id, ConfigEntryDisabler.USER
        )
        hass.config_entries.flow.async_abort(flow_id)
        await async_wait_for_reading(hass)

    assert entry.state is ConfigEntryState.NOT_LOADED


@pytest.mark.parametrize(
    ("fixture", "stored"), [(KAIFA_LONG, True), (None, False)], ids=["read", "failed"]
)
async def test_entry_disabled_while_the_change_is_read_stays_disabled(
    hass: HomeAssistant, fixture: str | None, *, stored: bool
) -> None:
    """The change is stored if the meter was read, and the entry is not started.

    Home Assistant refuses a change of a disabled entry only when the flow starts.
    """
    entry = await _async_set_up(hass, _entry())
    data = dict(entry.data)
    with (
        _meter(fixture, error=None if fixture else OSError("Failed")),
        patch_frame_wait(0.05),
    ):
        flow_id = await _async_begin_on_the_same_connection(hass, entry)
        await hass.config_entries.async_set_disabled_by(
            entry.entry_id, ConfigEntryDisabler.USER
        )
        await async_wait_for_reading(hass)
        result = await hass.config_entries.flow.async_configure(flow_id)
    await hass.async_block_till_done()

    expected = FlowResultType.ABORT if stored else FlowResultType.FORM
    assert result["type"] is expected
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert entry.disabled_by is ConfigEntryDisabler.USER
    assert (entry.data[CONF_CONNECTION_TYPE] == "serial") is stored
    if not stored:
        assert entry.data == data


async def test_entry_loaded_by_another_while_the_meter_is_read(
    hass: HomeAssistant,
    mock_meter_connection: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An entry loaded again by the user is not set up a second time."""
    entry = await _async_set_up(hass, _entry())
    with _meter(None):
        flow_id = await _async_begin_on_the_same_connection(hass, entry)
        assert await hass.config_entries.async_reload(entry.entry_id)
        hass.config_entries.flow.async_abort(flow_id)
        await async_wait_for_reading(hass)

    assert entry.state is ConfigEntryState.LOADED
    assert mock_meter_connection.connect_loop.await_count == 2
    assert_no_errors(caplog)


async def test_entry_that_cannot_be_unloaded_is_not_read(hass: HomeAssistant) -> None:
    """The port may still be open, and only a restart of Home Assistant helps."""
    entry = await _async_set_up(hass, _entry())
    tried = MagicMock()

    with patch(
        "custom_components.amshan.async_unload_entry", side_effect=OSError("Failed")
    ):
        result = await _async_reconfigure(
            hass, entry, SAME_PORT_AS_URL, step="serial_connection", on_connect=tried
        )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "restart_needed"
    tried.assert_not_called()
    assert not is_reading_locked(hass)
    assert entry.state is ConfigEntryState.FAILED_UNLOAD

    # Told at once the next time
    result = await entry.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "restart_needed"


async def test_new_reconfigure_takes_over_from_one_left_open(
    hass: HomeAssistant,
) -> None:
    """A dialog left by closing the browser cannot be found again, and is closed.

    Home Assistant would let both go on, and both would unload and load the entry.
    """
    entry = await _async_set_up(hass, _entry())
    other = await _async_set_up(hass, _entry(unique_id="kaifa-ma304h3e-1"))
    of_other = await other.start_reconfigure_flow(hass)
    with _meter(None):
        left = await _async_begin_on_the_same_connection(hass, entry)

        new = await entry.start_reconfigure_flow(hass)
        await async_wait_for_reading(hass)

    assert new["type"] is FlowResultType.MENU
    in_progress = {f["flow_id"] for f in hass.config_entries.flow.async_progress()}
    assert left not in in_progress
    assert in_progress == {new["flow_id"], of_other["flow_id"]}
    assert entry.state is ConfigEntryState.LOADED


@pytest.mark.parametrize("fixture", [KAIFA_LONG, None], ids=["read", "no-data"])
async def test_entry_goes_on_when_the_browser_is_closed(
    hass: HomeAssistant, fixture: str | None
) -> None:
    """The entry is loaded when the reading ends, though nothing asks for the flow."""
    entry = await _async_set_up(hass, _entry())
    with (
        _meter(fixture),
        patch_frame_wait(0.01),
    ):
        await _async_begin_on_the_same_connection(hass, entry)
        await async_wait_for_reading(hass)

    assert entry.state is ConfigEntryState.LOADED

    # The form was sent, so the change is made
    assert (entry.data[CONF_CONNECTION_TYPE] == "serial") is (fixture is not None)


async def test_connection_of_an_entry_without_id_is_an_error_in_the_form(
    hass: HomeAssistant,
) -> None:
    """The user can choose another connection, as the dialog goes on."""
    entry = await _async_set_up(hass, _entry())
    await _async_set_up(
        hass,
        _entry_without_id(
            data={
                CONF_CONNECTION_TYPE: "network_tcpip",
                CONF_CONNECTION_CONFIG: NEW_ADDRESS,
                CONF_METER_INFO: AIDON_METER_INFO,
            }
        ),
    )
    tried = MagicMock()

    result = await _async_reconfigure(hass, entry, NEW_ADDRESS, on_connect=tried)

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "connection_in_use"}
    assert result["description_placeholders"]["title"] == "Aidon (network)"
    tried.assert_not_called()

    # The next error is not about that entry
    with _meter(None, error=OSError("Failed")):
        result = await async_submit(
            hass, result["flow_id"], {**NEW_ADDRESS, CONF_TCP_PORT: 3003}
        )
    assert result["errors"] == {"base": "cannot_connect"}
    assert result["description_placeholders"] is None


async def test_meter_without_id_cannot_move_to_a_connection_in_use(
    hass: HomeAssistant,
) -> None:
    """A meter without a meter id needs a connection of its own, as in the setup."""
    entry = await _async_set_up(hass, _entry_without_id())
    await _async_set_up(
        hass,
        _entry(data=_data("network_tcpip", NEW_ADDRESS)),
    )

    result = await _async_reconfigure(hass, entry, NEW_ADDRESS, AIDON_HOURLY)

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "meter_needs_own_connection"}
    assert entry.data[CONF_CONNECTION_CONFIG] == SAME_ADDRESS


async def test_new_connection_is_kept_when_the_entry_is_not_ready(
    hass: HomeAssistant,
) -> None:
    """The entry tries again with the new connection when loading it fails."""
    entry = await _async_set_up(hass, _entry())
    with patch(
        "custom_components.amshan.async_setup_meter_connection",
        side_effect=ConfigEntryNotReady("Busy"),
    ):
        _assert_reconfigured(await _async_reconfigure(hass, entry, NEW_ADDRESS))

    assert entry.data[CONF_CONNECTION_CONFIG] == NEW_ADDRESS
    assert entry.state is ConfigEntryState.SETUP_RETRY

    # Ends the timer of the retry
    await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("language", LANGUAGES)
def test_reconfigure_has_texts_in_each_language(language: str) -> None:
    """Each step of the reconfigure has a text."""
    texts = translations(language)["config"]

    assert {"reconfigure", "confirm_meter"} <= texts["step"].keys()
    assert texts["step"]["reconfigure"]["menu_options"].keys() == set(MENU_OPTIONS)


@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize(
    ("part", "key", "placeholders"),
    [
        ("abort", "wrong_meter", {"title", "meter"}),
        ("abort", "restart_needed", {"title"}),
        ("abort", "cannot_migrate", {"title"}),
        ("error", "no_meter_id", {"title"}),
        ("error", "connection_in_use", {"title"}),
        ("error", "meter_needs_own_connection", {"title"}),
    ],
)
def test_texts_name_the_entry(
    language: str, part: str, key: str, placeholders: set[str]
) -> None:
    """Each text tells which entry it is about, with what the flow gives it."""
    text = translations(language)["config"][part][key]

    assert set(re.findall(r"{(\w+)}", text)) == placeholders


async def test_meter_of_another_entry_is_refused(hass: HomeAssistant) -> None:
    """An entry without a meter id is not moved to a meter that has an entry."""
    info = {**KAIFA_METER_INFO, "meter_id": None}
    entry = await _async_set_up(
        hass, _entry(unique_id=None, data={**tcp_data(), CONF_METER_INFO: info})
    )
    await _async_set_up(
        hass,
        _entry(
            title="Cabin",
            data={
                CONF_CONNECTION_TYPE: "network_tcpip",
                CONF_CONNECTION_CONFIG: {CONF_TCP_HOST: "192.0.2.30", CONF_TCP_PORT: 1},
            },
        ),
    )

    result = await _async_reconfigure(hass, entry, NEW_ADDRESS)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert result["description_placeholders"]["title"] == "Cabin"
    assert entry.data[CONF_CONNECTION_CONFIG] == SAME_ADDRESS


async def test_short_list_keeps_what_is_known_of_the_meter(
    hass: HomeAssistant,
) -> None:
    """A list without the type does not remove the type the entry has stored."""
    info = {**KAIFA_METER_INFO, "meter_id": None}
    entry = await _async_set_up(
        hass, _entry(unique_id=None, data={**tcp_data(), CONF_METER_INFO: info})
    )

    result = await _async_reconfigure(hass, entry, NEW_ADDRESS, KAIFA_SHORT)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    await hass.async_block_till_done()

    _assert_reconfigured(result)
    assert entry.data[CONF_METER_INFO] == info
    assert entry.title == KAIFA_TITLE


async def test_mqtt_entry_goes_on_while_its_topics_are_read(
    hass: HomeAssistant, mqtt_mock: MqttMockHAClient
) -> None:
    """Any number can subscribe to a topic, so the entry does not have to stop."""
    entry = await _async_set_up(
        hass,
        _entry(data=_data("hass_mqtt", {CONF_MQTT_TOPICS: "han/a,han/b"})),
    )
    result = await _async_form(hass, entry, "hass_mqtt_connection")

    # The same topics in another order, so not an unchanged entry
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_MQTT_TOPICS: ["han/b", "han/a"]}
    )

    assert result["type"] is FlowResultType.SHOW_PROGRESS
    assert entry.state is ConfigEntryState.LOADED
    hass.config_entries.flow.async_abort(result["flow_id"])
    await async_wait_for_reading(hass)


async def test_entry_is_loaded_again_while_an_error_after_the_reading_is_shown(
    hass: HomeAssistant,
) -> None:
    """The entry goes on while the form tells that no meter id was found."""
    entry = await _async_set_up(hass, _entry())

    result = await _async_reconfigure(
        hass, entry, SAME_PORT_AS_URL, KAIFA_SHORT, step="serial_connection"
    )

    assert result["errors"] == {"base": "no_meter_id"}
    assert entry.state is ConfigEntryState.LOADED


async def test_entry_is_loaded_again_when_the_reading_is_cancelled(
    hass: HomeAssistant,
) -> None:
    """The entry goes on while the form tells of an unexpected error."""
    entry = await _async_set_up(hass, _entry())
    with _meter(None):
        flow_id = await _async_begin_on_the_same_connection(hass, entry)
        _reading().cancel()
        await async_wait_for_reading(hass)
    result = await hass.config_entries.flow.async_configure(flow_id)
    await hass.async_block_till_done()

    assert result["errors"] == {"base": "unknown"}
    assert entry.state is ConfigEntryState.LOADED


async def test_entry_that_is_being_loaded_is_unloaded_before_the_reading(
    hass: HomeAssistant,
) -> None:
    """The reading waits for a reload that goes on, and then stops the entry."""
    entry = await _async_set_up(hass, _entry())
    result = await _async_form(hass, entry, "serial_connection")
    with _meter(None):
        await entry.setup_lock.acquire()
        entry._async_set_state(  # noqa: SLF001
            hass, ConfigEntryState.SETUP_IN_PROGRESS, None
        )
        sending = hass.async_create_task(
            hass.config_entries.flow.async_configure(
                result["flow_id"], SAME_PORT_AS_URL
            )
        )
        for _ in range(10):
            await asyncio.sleep(0)
        assert not sending.done()

        entry._async_set_state(hass, ConfigEntryState.LOADED, None)  # noqa: SLF001
        entry.setup_lock.release()
        result = await sending

    assert result["type"] is FlowResultType.SHOW_PROGRESS
    assert entry.state is ConfigEntryState.NOT_LOADED
    hass.config_entries.flow.async_abort(result["flow_id"])
    await async_wait_for_reading(hass)
    assert entry.state is ConfigEntryState.LOADED


async def test_entry_is_loaded_again_when_the_dialog_is_closed_as_it_unloads(
    hass: HomeAssistant, mock_meter_connection: MagicMock
) -> None:
    """The dialog can be closed while the entry waits for its port to close."""
    entry = await _async_set_up(hass, _entry())
    result = await _async_form(hass, entry, "serial_connection")
    closed = asyncio.Event()
    mock_meter_connection.wait_closed.side_effect = closed.wait
    tried = MagicMock()
    with _meter(None, on_connect=tried):
        sending = asyncio.create_task(
            hass.config_entries.flow.async_configure(
                result["flow_id"], SAME_PORT_AS_URL
            )
        )
        async with asyncio.timeout(1):
            while entry.state is not ConfigEntryState.UNLOAD_IN_PROGRESS:  # noqa: ASYNC110
                await asyncio.sleep(0)
        hass.config_entries.flow.async_abort(result["flow_id"])
        closed.set()
        await asyncio.wait([sending])
        sending.exception()
        await async_wait_for_reading(hass)

    tried.assert_not_called()
    assert entry.state is ConfigEntryState.LOADED


async def test_entry_is_not_loaded_again_when_home_assistant_stops(
    hass: HomeAssistant,
) -> None:
    """Home Assistant closes the flows when it stops, and loads no entry then."""
    entry = await _async_set_up(hass, _entry())
    with _meter(None):
        flow_id = await _async_begin_on_the_same_connection(hass, entry)
        hass.set_state(CoreState.stopping)
        hass.config_entries.flow.async_abort(flow_id)
        await async_wait_for_reading(hass)
        hass.set_state(CoreState.running)

    assert entry.state is ConfigEntryState.NOT_LOADED


async def test_entry_deleted_while_the_meter_is_read(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """An entry that is deleted is not loaded again, and gives no error."""
    entry = await _async_set_up(hass, _entry())
    with _meter(None):
        flow_id = await _async_begin_on_the_same_connection(hass, entry)
        await hass.config_entries.async_remove(entry.entry_id)
        await async_wait_for_reading(hass)

    with pytest.raises(UnknownFlow):
        hass.config_entries.flow.async_get(flow_id)
    assert not hass.config_entries.async_entries(DOMAIN)
    assert_no_errors(caplog)


async def test_connection_taken_while_the_meter_is_read_is_an_error(
    hass: HomeAssistant,
) -> None:
    """An entry without a meter id, made during the reading, has its connection."""
    entry = await _async_set_up(hass, _entry())
    other = _entry_without_id(
        data={
            CONF_CONNECTION_TYPE: "network_tcpip",
            CONF_CONNECTION_CONFIG: NEW_ADDRESS,
            CONF_METER_INFO: AIDON_METER_INFO,
        }
    )

    result = await _async_reconfigure(
        hass, entry, NEW_ADDRESS, on_connect=lambda: other.add_to_hass(hass)
    )

    assert result["errors"] == {"base": "connection_in_use"}
    assert entry.data[CONF_CONNECTION_CONFIG] == SAME_ADDRESS


@pytest.mark.parametrize(
    "port", ["tcp://192.0.2.10:3001", "socket://192.0.2.10:3001/?timeout=5"]
)
async def test_unchanged_raw_tcp_port_loads_the_entry_again(
    hass: HomeAssistant, mock_meter_connection: MagicMock, port: str
) -> None:
    """A port over raw TCP, as the form shows it, is the connection of the entry.

    The form shows its baud rate and parity as Auto, as they are not used, and the
    stored ones are kept.
    """
    stored = {**SERIAL_CONFIG, CONF_SERIAL_PORT: port}
    entry = await _async_set_up(hass, _entry(data=_data("serial", stored)))
    tried = MagicMock()

    _assert_reconfigured(
        await _async_reconfigure(
            hass,
            entry,
            _form_input(ConnectionType.SERIAL, stored),
            step="serial_connection",
            on_connect=tried,
        ),
        "connection_unchanged",
    )

    tried.assert_not_called()
    assert mock_meter_connection.connect_loop.await_count == 2
    assert entry.data[CONF_CONNECTION_CONFIG] == stored


@pytest.mark.parametrize(
    "change",
    [
        {CONF_SERIAL_STOPBITS: "2"},
        {CONF_SERIAL_BYTESIZE: "7"},
        {CONF_SERIAL_XONXOFF: True},
        {CONF_SERIAL_RTSCTS: True},
        {CONF_SERIAL_DSRDTR: True},
    ],
)
async def test_line_settings_of_a_raw_tcp_port_are_no_change(
    hass: HomeAssistant, mock_meter_connection: MagicMock, change: dict[str, Any]
) -> None:
    """A tcp:// port uses none of the line settings, as the other end has them."""
    stored = {**SERIAL_CONFIG, CONF_SERIAL_PORT: "tcp://192.0.2.10:3001"}
    entry = await _async_set_up(hass, _entry(data=_data("serial", stored)))
    form = _form_input(ConnectionType.SERIAL, stored)
    form["advanced"] = {**form["advanced"], **change}
    tried = MagicMock()

    _assert_reconfigured(
        await _async_reconfigure(
            hass, entry, form, step="serial_connection", on_connect=tried
        ),
        "connection_unchanged",
    )

    tried.assert_not_called()
    assert entry.data[CONF_CONNECTION_CONFIG] == stored


@pytest.mark.usefixtures("first_settings_work")
async def test_another_baud_rate_of_an_rfc2217_port_is_a_change(
    hass: HomeAssistant,
) -> None:
    """An rfc2217:// port sets the baud rate at the other end, so it is read again."""
    stored = {**SERIAL_CONFIG, CONF_SERIAL_PORT: "rfc2217://192.0.2.10:3001"}
    entry = await _async_set_up(hass, _entry(data=_data("serial", stored)))
    form = _form_input(ConnectionType.SERIAL, stored)
    form["advanced"] = {**form["advanced"], CONF_SERIAL_BAUDRATE: "9600"}
    tried = MagicMock()

    _assert_reconfigured(
        await _async_reconfigure(
            hass, entry, form, step="serial_connection", on_connect=tried
        )
    )

    tried.assert_called()


async def test_socket_url_of_a_connection_in_use_is_refused(
    hass: HomeAssistant,
) -> None:
    """A socket:// URL is a network connection, which another entry can have.

    The error is for the whole form, and not moved to the serial port field.
    """
    entry = await _async_set_up(hass, _entry())
    await _async_set_up(
        hass,
        _entry_without_id(
            data={
                CONF_CONNECTION_TYPE: "network_tcpip",
                CONF_CONNECTION_CONFIG: NEW_ADDRESS,
                CONF_METER_INFO: AIDON_METER_INFO,
            }
        ),
    )
    tried = MagicMock()

    result = await _async_reconfigure(
        hass,
        entry,
        {**SERIAL_INPUT, "port": "socket://192.0.2.20:3002"},
        step="serial_connection",
        on_connect=tried,
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "serial_connection"
    assert result["errors"] == {"base": "connection_in_use"}
    assert result["description_placeholders"] == {"title": "Aidon (network)"}
    tried.assert_not_called()
    assert entry.data[CONF_CONNECTION_CONFIG] == SAME_ADDRESS


async def test_port_that_is_not_released_is_an_error(hass: HomeAssistant) -> None:
    """The meter was read, but the entry could not open the port, so nothing changes."""
    entry = await _async_set_up(hass, _entry())
    never = MagicMock(done=hass.loop.create_future())

    with patch("custom_components.amshan.config_flow.MAX_CLOSE_WAIT_TIME", 0.01):
        result = await _async_reconfigure(
            hass, entry, SERIAL_INPUT, step="serial_connection", protocol=never
        )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "serial_port_not_released"}
    assert entry.data[CONF_CONNECTION_CONFIG] == SAME_ADDRESS


def _p1_entry(**changes: Any) -> MockConfigEntry:
    unique_id = f"none-{ELECTRICITY_METER_ID}-{GAS_METER_ID}".lower()
    return _entry(
        **{
            "unique_id": unique_id,
            "data": {**tcp_data(), CONF_METER_INFO: P1_STORED},
            **changes,
        }
    )


async def test_p1_meter_with_a_new_gas_meter_is_the_same_meter(
    hass: HomeAssistant,
) -> None:
    """The meter id of P1 can be that of a gas meter, which can be replaced.

    The stored one is kept, as the unique ids of the entities are made with it.
    """
    entry = await _async_set_up(hass, _p1_entry())

    _assert_reconfigured(
        await _async_reconfigure(
            hass, entry, NEW_ADDRESS, p1_with_gas_meter(NEW_GAS_METER_ID, 230.1)
        )
    )

    assert entry.data[CONF_CONNECTION_CONFIG] == NEW_ADDRESS
    assert entry.data[CONF_METER_INFO]["meter_id"] == GAS_METER_ID


async def test_p1_meter_without_its_gas_meter_is_the_same_meter(
    hass: HomeAssistant,
) -> None:
    """The gas meter can be removed, and the electricity meter is then read alone."""
    entry = await _async_set_up(hass, _p1_entry())
    alone = dlde.DataReadout(
        p1_readout(P1_IDENT, [f"0-0:96.1.1({ELECTRICITY_METER_ID})"])
    )

    _assert_reconfigured(await _async_reconfigure(hass, entry, NEW_ADDRESS, alone))

    assert entry.data[CONF_METER_INFO]["meter_id"] == GAS_METER_ID


async def test_another_p1_meter_with_the_same_gas_meter_is_refused(
    hass: HomeAssistant,
) -> None:
    """The electricity meter is the one the entry is for."""
    entry = await _async_set_up(hass, _p1_entry())
    other = p1_with_gas_meter(GAS_METER_ID, 230.1, OTHER_ELECTRICITY_METER_ID)

    result = await _async_reconfigure(hass, entry, NEW_ADDRESS, other)

    assert result["reason"] == "wrong_meter"
    assert entry.data[CONF_CONNECTION_CONFIG] == SAME_ADDRESS


async def test_p1_entry_without_id_with_a_new_gas_meter_is_confirmed(
    hass: HomeAssistant,
) -> None:
    """The gas meter does not tell that the electricity meter is another."""
    entry = await _async_set_up(hass, _p1_entry(unique_id=None))

    result = await _async_reconfigure(
        hass, entry, NEW_ADDRESS, p1_with_gas_meter(NEW_GAS_METER_ID, 230.1)
    )

    assert result["step_id"] == "confirm_meter"


@pytest.mark.parametrize("field", ["manufacturer_id", "type_id"])
async def test_entry_without_id_is_not_moved_to_a_meter_with_another_code(
    hass: HomeAssistant, field: str
) -> None:
    """The codes tell the meters apart when a meter sends no names."""
    info = {**P1_STORED, "type": None, "meter_id": None, field: "other"}
    entry = await _async_set_up(
        hass, _entry_without_id(data={**tcp_data(), CONF_METER_INFO: info})
    )

    result = await _async_reconfigure(
        hass, entry, NEW_ADDRESS, p1_with_gas_meter(GAS_METER_ID, 230.1)
    )

    assert result["reason"] == "wrong_meter"


@pytest.mark.parametrize(
    ("other", "error"),
    [
        (
            _entry_without_id(
                data={
                    **_data("network_tcpip", NEW_ADDRESS),
                    CONF_METER_INFO: AIDON_METER_INFO,
                }
            ),
            "connection_in_use",
        ),
        (
            _entry(data=_data("network_tcpip", NEW_ADDRESS)),
            "meter_needs_own_connection",
        ),
    ],
    ids=["without-id", "with-id"],
)
async def test_connection_taken_before_the_meter_is_confirmed_is_an_error(
    hass: HomeAssistant, other: MockConfigEntry, error: str
) -> None:
    """The confirmation can stay open while another entry gets the connection."""
    entry = await _async_set_up(hass, _entry_without_id())
    result = await _async_reconfigure(hass, entry, NEW_ADDRESS, AIDON_HOURLY)
    assert result["step_id"] == "confirm_meter"
    other.add_to_hass(hass)

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "network_connection"
    assert result["errors"] == {"base": error}
    assert suggested_value(result, CONF_TCP_HOST) == "192.0.2.20"
    assert entry.data[CONF_CONNECTION_CONFIG] == SAME_ADDRESS

    # Another connection can be chosen, and is confirmed and stored
    with _meter(AIDON_HOURLY), patch_frame_wait(0.05):
        result = await async_submit(
            hass, result["flow_id"], {**NEW_ADDRESS, CONF_TCP_PORT: 3003}
        )
    assert result["step_id"] == "confirm_meter"
    _assert_reconfigured(
        await hass.config_entries.flow.async_configure(result["flow_id"], {})
    )
    await hass.async_block_till_done()
    assert entry.data[CONF_CONNECTION_CONFIG][CONF_TCP_PORT] == 3003


async def test_meter_set_up_before_it_is_confirmed_is_refused(
    hass: HomeAssistant,
) -> None:
    """The meter can get an entry of its own while the confirmation is open."""
    info = {**KAIFA_METER_INFO, "meter_id": None}
    entry = await _async_set_up(
        hass, _entry(unique_id=None, data={**tcp_data(), CONF_METER_INFO: info})
    )
    result = await _async_reconfigure(hass, entry, NEW_ADDRESS)
    assert result["step_id"] == "confirm_meter"
    _entry(data=_data("network_tcpip", {**NEW_ADDRESS, CONF_TCP_PORT: 1})).add_to_hass(
        hass
    )

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})

    assert result["reason"] == "already_configured"
    assert entry.data[CONF_CONNECTION_CONFIG] == SAME_ADDRESS


@ONLY_IF_HOME_ASSISTANT_DOES_NOT_REFUSE
async def test_entry_that_cannot_be_migrated_is_refused(hass: HomeAssistant) -> None:
    """Such an entry cannot be loaded, whatever connection it has."""
    entry = _entry(version=2)
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.MIGRATION_ERROR

    result = await entry.start_reconfigure_flow(hass)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "cannot_migrate"
    assert result["description_placeholders"]["title"] == KAIFA_TITLE


@ONLY_IF_HOME_ASSISTANT_REFUSES
async def test_home_assistant_refuses_to_change_an_entry_not_migrated(
    hass: HomeAssistant,
) -> None:
    """An entry whose migration failed is left as it is."""
    entry = _entry(version=2)
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    data = dict(entry.data)

    result = await entry.start_reconfigure_flow(hass)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "entry_not_migrated"
    assert result["translation_domain"] == "homeassistant"
    assert entry.data == data
    assert entry.state is ConfigEntryState.MIGRATION_ERROR


async def test_entry_that_failed_to_unload_since_the_menu_is_not_changed(
    hass: HomeAssistant,
) -> None:
    """It cannot be loaded, so it is not told that the change succeeded."""
    entry = await _async_set_up(hass, _entry())
    result = await _async_form(hass, entry)
    with patch(
        "custom_components.amshan.async_unload_entry", side_effect=OSError("Failed")
    ):
        assert not await hass.config_entries.async_unload(entry.entry_id)

    result = await async_submit(hass, result["flow_id"], SAME_ADDRESS)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "restart_needed"


async def test_entry_is_loaded_again_when_the_request_is_cancelled_as_it_unloads(
    hass: HomeAssistant, mock_meter_connection: MagicMock
) -> None:
    """Home Assistant cancels the request when the browser is gone."""
    entry = await _async_set_up(hass, _entry())
    result = await _async_form(hass, entry, "serial_connection")
    closed = asyncio.Event()
    mock_meter_connection.wait_closed.side_effect = closed.wait
    with _meter(None):
        sending = asyncio.create_task(
            hass.config_entries.flow.async_configure(
                result["flow_id"], SAME_PORT_AS_URL
            )
        )
        async with asyncio.timeout(1):
            while entry.state is not ConfigEntryState.UNLOAD_IN_PROGRESS:  # noqa: ASYNC110
                await asyncio.sleep(0)
        sending.cancel()
        await asyncio.wait([sending])
        assert sending.cancelled()
        closed.set()
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED


async def test_form_sent_again_while_the_entry_unloads_keeps_it_stopped(
    hass: HomeAssistant, mock_meter_connection: MagicMock
) -> None:
    """The request that is gone does not load the entry during the next reading."""
    entry = await _async_set_up(hass, _entry())
    result = await _async_form(hass, entry, "serial_connection")
    closed = asyncio.Event()
    mock_meter_connection.wait_closed.side_effect = closed.wait
    with _meter(None):
        first, second = (
            asyncio.create_task(
                hass.config_entries.flow.async_configure(
                    result["flow_id"], SAME_PORT_AS_URL
                )
            )
            for _ in range(2)
        )
        async with asyncio.timeout(1):
            while entry.state is not ConfigEntryState.UNLOAD_IN_PROGRESS:  # noqa: ASYNC110
                await asyncio.sleep(0)
        first.cancel()
        await asyncio.wait([first])
        closed.set()
        result = await second
        await asyncio.sleep(0.01)

        assert result["type"] is FlowResultType.SHOW_PROGRESS
        assert entry.state is ConfigEntryState.NOT_LOADED
        assert is_reading_locked(hass, entry.entry_id)

        hass.config_entries.flow.async_abort(result["flow_id"])
        await async_wait_for_reading(hass)

    assert entry.state is ConfigEntryState.LOADED
    assert not is_reading_locked(hass, entry.entry_id)


async def test_entry_is_loaded_again_when_a_form_sent_twice_is_closed(
    hass: HomeAssistant,
) -> None:
    """Both requests show the same reading, and the entry goes on after it."""
    entry = await _async_set_up(hass, _entry())
    result = await _async_form(hass, entry, "serial_connection")
    flow_id = result["flow_id"]
    tried = MagicMock()
    with _meter(None, on_connect=tried):
        results = await asyncio.gather(
            *(
                hass.config_entries.flow.async_configure(flow_id, SAME_PORT_AS_URL)
                for _ in range(2)
            )
        )
        await asyncio.sleep(0.01)
        assert [r["type"] for r in results] == [FlowResultType.SHOW_PROGRESS] * 2
        assert entry.state is ConfigEntryState.NOT_LOADED

        hass.config_entries.flow.async_abort(flow_id)
        await async_wait_for_reading(hass)

    tried.assert_called_once()
    assert entry.state is ConfigEntryState.LOADED
    assert not is_reading_locked(hass, entry.entry_id)


async def test_form_sent_after_a_cancelled_reading_does_not_leave_the_entry_stopped(
    hass: HomeAssistant,
) -> None:
    """A form sent twice can show an error, which cancels the reading of the other."""
    address = {CONF_TCP_HOST: "meter.lan", CONF_TCP_PORT: 3001}
    entry = await _async_set_up(hass, _entry())
    result = await _async_form(hass, entry)
    flow_id = result["flow_id"]
    go_on = asyncio.Event()
    lookups = 0

    async def getaddrinfo(*_args: object, **_kwargs: object) -> list:
        nonlocal lookups
        lookups += 1
        lookup = lookups
        if lookup == 2:
            await go_on.wait()
        # Of the second form, and if the third one is checked twice
        if lookup in (2, 4):
            raise OSError
        return [object()]

    with _meter(None), patch.object(hass.loop, "getaddrinfo", getaddrinfo):
        first, second = (
            asyncio.create_task(
                hass.config_entries.flow.async_configure(flow_id, address)
            )
            for _ in range(2)
        )
        assert (await first)["type"] is FlowResultType.SHOW_PROGRESS
        go_on.set()
        assert (await second)["errors"] == {"host": "host_check"}
        await async_wait_for_reading(hass)
        assert entry.state is ConfigEntryState.LOADED

        result = await hass.config_entries.flow.async_configure(flow_id, address)
        assert result["type"] is FlowResultType.SHOW_PROGRESS
        hass.config_entries.flow.async_abort(flow_id)
        await async_wait_for_reading(hass)

    assert entry.state is ConfigEntryState.LOADED
    assert not is_reading_locked(hass, entry.entry_id)


async def test_entry_deleted_while_the_form_is_open_closes_the_flow(
    hass: HomeAssistant,
) -> None:
    """The form of an entry that is gone cannot be sent."""
    entry = await _async_set_up(hass, _entry())
    other = await _async_set_up(hass, _entry(unique_id="kaifa-ma304h3e-1"))
    await _async_form(hass, entry)
    kept = await other.start_reconfigure_flow(hass)

    await hass.config_entries.async_remove(entry.entry_id)

    in_progress = {f["flow_id"] for f in hass.config_entries.flow.async_progress()}
    assert in_progress == {kept["flow_id"]}


@pytest.mark.parametrize(
    ("step", "user_input", "state"),
    [
        ("serial_connection", SAME_PORT_AS_URL, ConfigEntryState.NOT_LOADED),
        (
            "hass_mqtt_connection",
            {CONF_MQTT_TOPICS: ["han/b"]},
            ConfigEntryState.LOADED,
        ),
    ],
)
async def test_new_reconfigure_waits_for_the_reading_it_took_over_from(
    hass: HomeAssistant,
    mqtt_mock: MqttMockHAClient,
    step: str,
    user_input: dict[str, Any],
    state: ConfigEntryState,
) -> None:
    """The port is closed first, and the entry is as if the first never was."""
    entry = await _async_set_up(hass, _entry())
    closing = MagicMock(done=hass.loop.create_future())
    with _meter(None, protocol=closing):
        await _async_begin_on_the_same_connection(hass, entry)
        await asyncio.sleep(0.01)
    with _meter(None):
        first = _reading()
        result = await _async_form(hass, entry, step)
        sending = hass.async_create_task(
            hass.config_entries.flow.async_configure(result["flow_id"], user_input)
        )
        await asyncio.sleep(0.01)
        assert not first.done()
        assert not sending.done()

        closing.done.set_result(None)
        result = await sending
        assert first.done()
        assert result["type"] is FlowResultType.SHOW_PROGRESS
        await hass.async_block_till_done()
        assert entry.state is state

        hass.config_entries.flow.async_abort(result["flow_id"])
        await async_wait_for_reading(hass)
    assert entry.state is ConfigEntryState.LOADED


@pytest.mark.parametrize("delete", [False, True], ids=["closed", "deleted"])
async def test_form_being_checked_when_the_dialog_is_closed_does_nothing(
    hass: HomeAssistant, mock_meter_connection: MagicMock, *, delete: bool
) -> None:
    """The host can take time to look up, and the dialog can be closed meanwhile."""
    address = {CONF_TCP_HOST: "meter.lan", CONF_TCP_PORT: 3001}
    entry = await _async_set_up(hass, _entry())
    result = await _async_form(hass, entry)
    looking_up = asyncio.Event()
    go_on = asyncio.Event()

    async def getaddrinfo(*_args: object, **_kwargs: object) -> list:
        looking_up.set()
        await go_on.wait()
        return [object()]

    tried = MagicMock()
    with (
        _meter(None, on_connect=tried),
        patch.object(hass.loop, "getaddrinfo", getaddrinfo),
    ):
        sending = asyncio.create_task(
            hass.config_entries.flow.async_configure(result["flow_id"], address)
        )
        await looking_up.wait()
        if delete:
            await hass.config_entries.async_remove(entry.entry_id)
        else:
            hass.config_entries.flow.async_abort(result["flow_id"])
        closed = mock_meter_connection.wait_closed.await_count
        go_on.set()
        with pytest.raises(UnknownFlow):
            await sending
        await async_wait_for_reading(hass)

    tried.assert_not_called()

    # The entry was not stopped, not even for a moment
    assert mock_meter_connection.wait_closed.await_count == closed
    if not delete:
        assert entry.state is ConfigEntryState.LOADED


async def test_form_closed_while_the_port_is_looked_up_changes_nothing(
    hass: HomeAssistant, mock_meter_connection: MagicMock
) -> None:
    """Also an unchanged connection is not stored and loaded for a closed dialog."""
    entry = await _async_set_up(hass, _entry(data=_data("serial", SERIAL_CONFIG)))
    result = await _async_form(hass, entry, "serial_connection")
    loaded = mock_meter_connection.connect_loop.await_count

    looking_up = asyncio.Event()
    go_on = threading.Event()

    def get_serial_by_id(port: str) -> str:
        hass.loop.call_soon_threadsafe(looking_up.set)
        assert go_on.wait(5)
        return port

    with patch(
        "custom_components.amshan.config_flow.usb.get_serial_by_id", get_serial_by_id
    ):
        sending = asyncio.create_task(
            hass.config_entries.flow.async_configure(
                result["flow_id"], shown_in_form(result["data_schema"])
            )
        )
        await looking_up.wait()
        hass.config_entries.flow.async_abort(result["flow_id"])
        go_on.set()
        with pytest.raises(UnknownFlow):
            await sending
    await hass.async_block_till_done()

    assert mock_meter_connection.connect_loop.await_count == loaded


async def test_entry_without_id_cannot_share_the_connection_of_a_meter_with_id(
    hass: HomeAssistant,
) -> None:
    """The entry gets no unique id, also when the meter sends its meter id."""
    info = {**KAIFA_METER_INFO, "meter_id": None}
    entry = await _async_set_up(
        hass, _entry(unique_id=None, data={**tcp_data(), CONF_METER_INFO: info})
    )
    await _async_set_up(
        hass,
        _entry(unique_id="kaifa-ma304h3e-1", data=_data("network_tcpip", NEW_ADDRESS)),
    )

    result = await _async_reconfigure(hass, entry, NEW_ADDRESS)

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "meter_needs_own_connection"}


async def test_title_of_an_entry_without_meter_info_is_changed(
    hass: HomeAssistant,
) -> None:
    """An entry of an older version has no meter info until a list has come."""
    entry = await _async_set_up(hass, _entry(data=tcp_data()))

    _assert_reconfigured(
        await _async_reconfigure(hass, entry, SERIAL_INPUT, step="serial_connection")
    )

    assert entry.title == "Kaifa MA304H3E (serial)"
    assert entry.data[CONF_METER_INFO] == KAIFA_METER_INFO


async def test_title_in_an_error_is_plain_text(hass: HomeAssistant) -> None:
    """The frontend shows an error in a form as text, and not as markdown."""
    entry = await _async_set_up(hass, _entry(title="House_1 *new*"))

    result = await _async_reconfigure(hass, entry, NEW_ADDRESS, KAIFA_SHORT)

    assert result["errors"] == {"base": "no_meter_id"}
    assert result["description_placeholders"]["title"] == "House_1 *new*"


async def test_error_before_the_reading_does_not_stop_the_entry(
    hass: HomeAssistant,
) -> None:
    """The host is looked up first, as no reading loads the entry again after it."""
    address = {CONF_TCP_HOST: "meter.lan", CONF_TCP_PORT: 3001}
    entry = await _async_set_up(hass, _entry(data=_data("network_tcpip", address)))

    with patch.object(hass.loop, "getaddrinfo", side_effect=OSError("Unknown")):
        result = await _async_reconfigure(
            hass, entry, {**address, CONF_TCP_HOST: "METER.lan"}
        )

    assert result["errors"] == {"host": "host_check"}
    assert entry.state is ConfigEntryState.LOADED


@pytest.mark.parametrize(
    ("stored", "reason"),
    [("/dev/ttyUSB0", "reconfigure_successful"), (BY_ID_PORT, "connection_unchanged")],
)
async def test_port_is_stored_by_id(
    hass: HomeAssistant, stored: str, reason: str
) -> None:
    """The device file is stored as its link, and is the same port as the link."""
    entry = await _async_set_up(
        hass, _entry(data=_data("serial", {**SERIAL_CONFIG, CONF_SERIAL_PORT: stored}))
    )
    tried = MagicMock()

    with patch(
        "custom_components.amshan.config_flow.usb.get_serial_by_id",
        return_value=BY_ID_PORT,
    ):
        _assert_reconfigured(
            await _async_reconfigure(
                hass,
                entry,
                {**SERIAL_INPUT, "port": "/dev/ttyUSB0"},
                step="serial_connection",
                on_connect=tried,
            ),
            reason,
        )

    assert entry.data[CONF_CONNECTION_CONFIG][CONF_SERIAL_PORT] == BY_ID_PORT

    # Read only if the entry gets another connection than it had
    assert tried.called is (stored != BY_ID_PORT)


@pytest.mark.parametrize(
    "data", [{}, {CONF_CONNECTION_TYPE: "serial", CONF_CONNECTION_CONFIG: {}}]
)
async def test_entry_whose_connection_cannot_be_read_can_be_changed(
    hass: HomeAssistant, data: dict[str, Any]
) -> None:
    """The forms are empty, and the entry gets a connection that can be read."""
    entry = _entry(data=data, title="Mine")
    entry.add_to_hass(hass)

    _assert_reconfigured(await _async_reconfigure(hass, entry, NEW_ADDRESS))

    assert entry.data == _data("network_tcpip", NEW_ADDRESS)
    assert entry.title == "Mine"


async def test_serial_setting_that_is_not_stored_is_shown_as_the_default(
    hass: HomeAssistant,
) -> None:
    """An entry can lack a setting that an older version did not store."""
    config = {CONF_SERIAL_PORT: "/dev/ttyUSB0", "baudrate": 9600}
    entry = _entry(data=_data("serial", config))
    entry.add_to_hass(hass)

    result = await _async_form(hass, entry, "serial_connection")

    assert shown_in_form(result["data_schema"])["advanced"] == {
        **ADVANCED_DEFAULTS,
        "baudrate": "9600",
    }


async def test_serial_form_sent_as_shown_changes_nothing(hass: HomeAssistant) -> None:
    """What the form shows is the connection of the entry, also when it is sent."""
    config = {**SERIAL_CONFIG, "baudrate": 9600, "parity": "O", "stopbits": 1.5}
    entry = await _async_set_up(hass, _entry(data=_data("serial", config)))
    before = dict(entry.data)
    result = await _async_form(hass, entry, "serial_connection")
    tried = MagicMock()

    with _meter(KAIFA_LONG, on_connect=tried):
        result = await async_submit(
            hass, result["flow_id"], shown_in_form(result["data_schema"])
        )
    await hass.async_block_till_done()

    _assert_reconfigured(result, "connection_unchanged")
    tried.assert_not_called()
    assert entry.data == before


async def test_meter_info_that_is_read_replaces_the_stored(hass: HomeAssistant) -> None:
    """A meter can get a new list version."""
    old = {**KAIFA_METER_INFO, "list_version_id": "OLD"}
    entry = await _async_set_up(hass, _entry(data={**tcp_data(), CONF_METER_INFO: old}))

    _assert_reconfigured(await _async_reconfigure(hass, entry, NEW_ADDRESS))

    assert entry.data[CONF_METER_INFO] == KAIFA_METER_INFO


async def test_port_that_the_user_clears_is_refused(hass: HomeAssistant) -> None:
    """The form does not require it, so it is checked when the form is sent."""
    entry = await _async_set_up(hass, _entry())
    before = dict(entry.data)

    result = await _async_reconfigure(hass, entry, {CONF_TCP_HOST: "192.0.2.99"})

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_TCP_PORT: "voluptuous_port"}
    assert suggested_value(result, CONF_TCP_HOST) == "192.0.2.99"
    assert suggested_value(result, CONF_TCP_PORT) is None
    assert entry.data == before
    assert entry.state is ConfigEntryState.LOADED


async def test_form_keeps_what_was_entered_when_the_reading_fails(
    hass: HomeAssistant,
) -> None:
    """The form shows the new address, and not that of the entry."""
    entry = await _async_set_up(hass, _entry())

    result = await _async_reconfigure(
        hass, entry, NEW_ADDRESS, None, error=OSError("Failed")
    )

    assert result["errors"] == {"base": "cannot_connect"}
    assert suggested_value(result, CONF_TCP_HOST) == "192.0.2.20"


async def test_mqtt_topics_are_changed(
    hass: HomeAssistant, mqtt_mock: MqttMockHAClient
) -> None:
    """The entry gets the new topic, and leaves the old one."""
    entry = await _async_set_up(hass, _entry(data=_data(*MQTT)))
    result = await _async_form(hass, entry, "hass_mqtt_connection")
    sending = asyncio.create_task(
        async_submit(hass, result["flow_id"], {CONF_MQTT_TOPICS: ["han/b"]})
    )
    async with asyncio.timeout(5):
        while not mqtt_mock.is_active_subscription("han/b"):  # noqa: ASYNC110
            await asyncio.sleep(0)
    async_fire_mqtt_message(hass, "han/b", read_fixture_bytes(KAIFA_LONG))
    _assert_reconfigured(await sending)
    await hass.async_block_till_done()

    assert entry.data == _data("hass_mqtt", {CONF_MQTT_TOPICS: "han/b"})
    assert mqtt_mock.is_active_subscription("han/b")
    assert not mqtt_mock.is_active_subscription("han/a")


async def test_texts_get_the_meter_and_the_entry(hass: HomeAssistant) -> None:
    """The refusal and the confirmation tell of both."""
    entry = await _async_set_up(hass, _entry(unique_id="kaifa-ma304h3e-1"))
    result = await _async_reconfigure(hass, entry, NEW_ADDRESS)
    assert result["reason"] == "wrong_meter"
    assert result["description_placeholders"]["title"] == KAIFA_TITLE
    assert result["description_placeholders"]["meter"] == (
        "Kaifa MA304H3E 7359992890941742"
    )

    entry = await _async_set_up(
        hass, _entry_without_id(data={**tcp_data(), CONF_METER_INFO: AIDON_METER_INFO})
    )
    result = await _async_reconfigure(
        hass, entry, {**NEW_ADDRESS, CONF_TCP_PORT: 3003}, AIDON_HOURLY
    )
    assert result["step_id"] == "confirm_meter"
    assert result["description_placeholders"] == {
        "title": "Aidon (network)",
        "meter": "Aidon",
        "connection": "`192.0.2.20:3003`",
    }


async def test_dialog_closed_while_it_waits_for_its_turn_does_not_stop_the_entry(
    hass: HomeAssistant, mock_meter_connection: MagicMock
) -> None:
    """The entry goes on, and the next dialog gets its turn."""
    entry = await _async_set_up(hass, _entry())
    closing = MagicMock(done=hass.loop.create_future())
    with _meter(None, protocol=closing):
        await _async_begin_on_the_same_connection(hass, entry)
        await asyncio.sleep(0.01)
    with _meter(None):
        result = await _async_form(hass, entry, "serial_connection")
        sending = asyncio.create_task(
            hass.config_entries.flow.async_configure(
                result["flow_id"], SAME_PORT_AS_URL
            )
        )
        await asyncio.sleep(0.01)
        hass.config_entries.flow.async_abort(result["flow_id"])
        closing.done.set_result(None)
        with pytest.raises(UnknownFlow):
            await sending
        await async_wait_for_reading(hass)
    assert entry.state is ConfigEntryState.LOADED

    # Only for the first dialog
    assert mock_meter_connection.wait_closed.await_count == 1

    _assert_reconfigured(await _async_reconfigure(hass, entry, NEW_ADDRESS))


async def test_confirmation_closed_while_it_is_checked_changes_nothing(
    hass: HomeAssistant,
) -> None:
    """The ports are looked up once more, and the dialog can be closed meanwhile."""
    entry = await _async_set_up(hass, _entry_without_id())
    result = await _async_reconfigure(
        hass, entry, SERIAL_INPUT, AIDON_HOURLY, step="serial_connection"
    )
    assert result["step_id"] == "confirm_meter"
    looking_up = asyncio.Event()
    go_on = threading.Event()

    def device_files(ports: set[str]) -> dict[str, str]:
        hass.loop.call_soon_threadsafe(looking_up.set)
        assert go_on.wait(5)
        return {port: port for port in ports}

    with patch("custom_components.amshan.config_flow._device_files", device_files):
        sending = asyncio.create_task(
            hass.config_entries.flow.async_configure(result["flow_id"], {})
        )
        await looking_up.wait()
        hass.config_entries.flow.async_abort(result["flow_id"])
        go_on.set()
        with pytest.raises(UnknownFlow):
            await sending

    assert entry.data[CONF_CONNECTION_CONFIG] == SAME_ADDRESS


@pytest.mark.usefixtures("first_settings_work")
async def test_settings_that_are_found_are_stored(hass: HomeAssistant) -> None:
    """Automatic is a choice of the form, and not a setting of a port."""
    entry = await _async_set_up(hass, _entry())

    _assert_reconfigured(
        await _async_reconfigure(
            hass,
            entry,
            {"port": "/dev/ttyUSB0", "advanced": {}},
            step="serial_connection",
        )
    )

    config = entry.data[CONF_CONNECTION_CONFIG]
    assert (config["baudrate"], config["parity"]) == (2400, "E")


def test_settings_of_raw_tcp_are_automatic_when_changed() -> None:
    """They were stored without being tried, and would be wrong for another port.

    The port uses none of them, so the form has the defaults of all.
    """
    stored = {
        **SERIAL_CONFIG,
        "port": "socket://192.0.2.10:3001",
        CONF_SERIAL_STOPBITS: 2.0,
        CONF_SERIAL_BYTESIZE: 7,
        CONF_SERIAL_XONXOFF: True,
    }

    advanced = _form_input(ConnectionType.SERIAL, stored)["advanced"]

    assert advanced == {
        CONF_SERIAL_BAUDRATE: "Auto",
        "parity": "auto",
        CONF_SERIAL_BYTESIZE: "8",
        CONF_SERIAL_STOPBITS: "1",
        CONF_SERIAL_XONXOFF: False,
        CONF_SERIAL_RTSCTS: False,
        CONF_SERIAL_DSRDTR: False,
    }


@pytest.mark.usefixtures("first_settings_work")
async def test_serial_device_follows_the_connection(hass: HomeAssistant) -> None:
    """The entry has the new port there, and none for the network."""
    entry = await _async_set_up(hass, _entry())
    assert CONF_DEVICE not in entry.data

    for port in ("/dev/ttyUSB0", "/dev/ttyUSB1"):
        _assert_reconfigured(
            await _async_reconfigure(
                hass,
                entry,
                {"port": port, "advanced": {}},
                step="serial_connection",
            )
        )
        assert entry.data[CONF_DEVICE] == port

    _assert_reconfigured(await _async_reconfigure(hass, entry, NEW_ADDRESS))
    assert entry.data == _data("network_tcpip", NEW_ADDRESS)


@pytest.mark.parametrize(
    "data",
    [
        {},
        {CONF_CONNECTION_TYPE: "serial", CONF_CONNECTION_CONFIG: {}},
        {CONF_CONNECTION_TYPE: "serial", CONF_CONNECTION_CONFIG: None},
    ],
)
async def test_entry_that_cannot_be_loaded_can_be_changed(
    hass: HomeAssistant, data: dict[str, Any]
) -> None:
    """Its connection cannot be read, and the change is not refused for that."""
    entry = _entry(data=data)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_ERROR

    _assert_reconfigured(await _async_reconfigure(hass, entry, NEW_ADDRESS))

    assert entry.state is ConfigEntryState.LOADED
