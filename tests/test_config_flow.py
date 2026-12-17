"""Tests for the config flow and options flow."""

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import AbstractContextManager, ExitStack, nullcontext
import errno
import inspect
import json
import logging
import math
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
from typing import Any
from unittest.mock import MagicMock, patch

from han import autodecoder
from han.common import MeterMessageBase
from han.serial_connection_factory import create_serial_message_connection
import probatio
import pytest
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_mqtt_message,
)
from pytest_homeassistant.typing import MqttMockHAClient
import pytest_socket
import serialx

from custom_components.amshan import ConnectionType, config_flow, metercon
from custom_components.amshan.config_flow import ConfigFlowValidation, _connection_key
from custom_components.amshan.const import (
    CONF_CONNECTION_CONFIG,
    CONF_CONNECTION_TYPE,
    CONF_METER_INFO,
    CONF_MQTT_TOPICS,
    CONF_OPTIONS_LIVE_ENERGY_INTERVAL,
    CONF_OPTIONS_SCALE_FACTOR,
    CONF_SERIAL_PORT,
    CONF_TCP_HOST,
    CONF_TCP_PORT,
    DOMAIN,
)
from custom_components.amshan.counting_reader import CountingReader
from homeassistant.components import mqtt

# The real function, imported before the tests patch it
from homeassistant.components.usb import get_serial_by_id as real_get_serial_by_id
from homeassistant.config_entries import SOURCE_IGNORE, ConfigFlowResult
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.data_entry_flow import (
    EVENT_DATA_ENTRY_FLOW_PROGRESS_UPDATE,
    EVENT_DATA_ENTRY_FLOW_PROGRESSED,
    FlowResultType,
    InvalidData,
    UnknownFlow,
    section,
)
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers import config_validation as cv, selector, translation
from homeassistant.setup import async_setup_component

from . import (
    COMPONENT,
    KAIFA_METER_INFO,
    SERIAL_CONFIG,
    async_receive,
    frames,
    read_fixture_bytes,
    read_hdlc_fixture,
    tcp_data,
)
from .frames import NOISE
from .test_entity_names import LANGUAGES, _translations

KAIFA_LONG = "issue055_kaifa_hdlc_15.hex"
KAIFA_SHORT = "issue055_kaifa_hdlc_3.hex"

# The name of the background task of the flow that reads the meter
READ_METER_TASK = "amshan read meter"


@pytest.mark.parametrize(
    "missing", [["async_timeout"], ["serial", "serial_asyncio"]], ids=lambda m: m[0]
)
def test_config_flow_imports_without(missing: list[str]) -> None:
    """The config flow can be imported without async_timeout and without pyserial."""
    # A separate process, so a fresh import does not replace the registered flow handler
    code = (
        "import sys; "
        + "".join(f"sys.modules[{module!r}] = None; " for module in missing)
        + "import custom_components.amshan.config_flow"
    )
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code],
        capture_output=True,
        check=False,
        cwd=Path(__file__).parents[1],
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_config_flow_uses_no_deprecated_constants() -> None:
    """Importing the config flow makes Home Assistant log no deprecation."""
    code = (
        "import logging; logging.basicConfig(); "
        "import custom_components.amshan.config_flow"
    )
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code],
        capture_output=True,
        check=True,
        cwd=Path(__file__).parents[1],
        text=True,
    )
    assert "deprecated" not in result.stderr.lower(), result.stderr


async def test_options_flow_changes_scale_factor(
    hass: HomeAssistant, tcp_entry: MockConfigEntry, mock_meter_connection: MagicMock
) -> None:
    """Changing the scale factor stores it and reloads the entry to use it."""
    await async_receive(hass, tcp_entry, KAIFA_LONG)
    assert hass.states.get("sensor.kaifa_active_power_import").state == "5419"

    result = await hass.config_entries.options.async_init(tcp_entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"
    assert _suggested_scale_factor(result) == 1.0

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={CONF_OPTIONS_SCALE_FACTOR: 2.0}
    )
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert tcp_entry.options == {CONF_OPTIONS_SCALE_FACTOR: 2.0}
    assert mock_meter_connection.connect_loop.await_count == 2
    await async_receive(hass, tcp_entry, KAIFA_LONG)
    assert hass.states.get("sensor.kaifa_active_power_import").state == "10838"


# The options flow loads the entry with the new options, also when it was not loaded
@pytest.mark.usefixtures("mock_meter_connection")
async def test_options_flow_shows_stored_scale_factor(hass: HomeAssistant) -> None:
    """The form shows the stored scale factor, and a new value replaces it."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data=tcp_data(),
        options={CONF_OPTIONS_SCALE_FACTOR: 2.0, "other": 1},
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert _suggested_scale_factor(result) == 2.0

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={CONF_OPTIONS_SCALE_FACTOR: 0.5}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY

    # The entry is loaded again with the options, so its tasks end with the test
    await hass.async_block_till_done()
    # Other stored options are kept
    assert entry.options == {CONF_OPTIONS_SCALE_FACTOR: 0.5, "other": 1}


async def _async_wait_for_reading(hass: HomeAssistant) -> None:
    """Wait until the meter is read, and the flow has noted it.

    Not for all background tasks: those of a loaded entry go on until it is unloaded.
    """
    if reading := [t for t in asyncio.all_tasks() if t.get_name() == READ_METER_TASK]:
        await asyncio.wait(reading)
    await hass.async_block_till_done()


async def _async_submit(
    hass: HomeAssistant, flow_id: str, user_input: dict[str, Any] | None = None
) -> dict:
    """Send a form, and if the meter is read, wait for it and return what comes."""
    result = await hass.config_entries.flow.async_configure(flow_id, user_input)
    if result["type"] is FlowResultType.SHOW_PROGRESS:
        await _async_wait_for_reading(hass)
        result = await hass.config_entries.flow.async_configure(flow_id)
    return result


async def _async_form(hass: HomeAssistant, step: str) -> ConfigFlowResult:
    """Choose a connection type in the menu, and return the form of it."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": step}
    )


def _suggested_scale_factor(result: ConfigFlowResult) -> Any:
    return _suggested(result, CONF_OPTIONS_SCALE_FACTOR)


def _suggested(result: ConfigFlowResult, key: str) -> Any:
    return _suggested_values(result["data_schema"])[key]


def _shown(schema: probatio.Schema) -> dict[str, Any]:
    """Return what the frontend shows in a form when it opens.

    As computeInitialHaFormData of the frontend: the suggested value of a field, else
    its default, and only for a section with neither those of the fields in it.
    """
    shown: dict[str, Any] = {}
    for key, value in schema.schema.items():
        suggested = (key.description or {}).get("suggested_value")
        if suggested is not None:
            shown[str(key)] = suggested
        elif not isinstance(key.default, probatio.Undefined):
            shown[str(key)] = key.default()
        elif isinstance(value, section):
            shown[str(key)] = _shown(value.schema)
    return shown


def _suggested_values(schema: probatio.Schema) -> dict[str, Any]:
    """Return the suggested value of each field of a form, None for no value."""
    return {
        str(key): (key.description or {}).get("suggested_value")
        for key in schema.schema
    }


@pytest.mark.usefixtures("mock_meter_connection")
async def test_options_flow_changes_live_energy_interval(hass: HomeAssistant) -> None:
    """The live energy is written every 60 s, unless another interval is stored."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data=tcp_data(),
        options={CONF_OPTIONS_SCALE_FACTOR: 2.0},
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert _suggested(result, CONF_OPTIONS_LIVE_ENERGY_INTERVAL) == 60
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            CONF_OPTIONS_SCALE_FACTOR: 2.0,
            CONF_OPTIONS_LIVE_ENERGY_INTERVAL: 30,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {
        CONF_OPTIONS_SCALE_FACTOR: 2.0,
        CONF_OPTIONS_LIVE_ENERGY_INTERVAL: 30,
    }

    # The entry is loaded again with the options, so its tasks end with the test
    await hass.async_block_till_done()

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert _suggested(result, CONF_OPTIONS_LIVE_ENERGY_INTERVAL) == 30


@pytest.mark.parametrize("interval", [9, 301, math.inf])
async def test_options_flow_rejects_live_energy_interval_out_of_range(
    hass: HomeAssistant, interval: int
) -> None:
    """The interval must be from 10 to 300 s, which the number field checks.

    The number field has the range, so a value out of range fails the schema of
    the form before the step, and nothing is stored.
    """
    entry = MockConfigEntry(domain=DOMAIN, version=3, data=tcp_data())
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    with pytest.raises(InvalidData):
        await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                CONF_OPTIONS_SCALE_FACTOR: 1.0,
                CONF_OPTIONS_LIVE_ENERGY_INTERVAL: interval,
            },
        )

    assert entry.options == {}


@pytest.mark.usefixtures("mock_meter_connection")
async def test_options_flow_rejects_live_energy_interval_with_decimals(
    hass: HomeAssistant,
) -> None:
    """An interval with decimals is rejected, not cut to whole seconds."""
    entry = MockConfigEntry(domain=DOMAIN, version=3, data=tcp_data())
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_OPTIONS_SCALE_FACTOR: 1.0, CONF_OPTIONS_LIVE_ENERGY_INTERVAL: 10.9},
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {
        CONF_OPTIONS_LIVE_ENERGY_INTERVAL: "invalid_live_energy_interval"
    }
    assert _suggested(result, CONF_OPTIONS_LIVE_ENERGY_INTERVAL) == 10.9
    assert entry.options == {}


@pytest.mark.usefixtures("mock_meter_connection")
@pytest.mark.parametrize("interval", [math.nan, "nan"], ids=["nan", "nan-text"])
async def test_options_flow_rejects_live_energy_interval_that_is_not_a_number(
    hass: HomeAssistant, interval: Any
) -> None:
    """NaN, which the number field lets through, is rejected.

    The form shows the stored interval again, as JSON cannot hold NaN.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data=tcp_data(),
        options={CONF_OPTIONS_LIVE_ENERGY_INTERVAL: 30},
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_OPTIONS_SCALE_FACTOR: 1.0, CONF_OPTIONS_LIVE_ENERGY_INTERVAL: interval},
    )

    assert result["errors"] == {
        CONF_OPTIONS_LIVE_ENERGY_INTERVAL: "invalid_live_energy_interval"
    }
    assert _suggested(result, CONF_OPTIONS_LIVE_ENERGY_INTERVAL) == 30
    assert entry.options == {CONF_OPTIONS_LIVE_ENERGY_INTERVAL: 30}


@pytest.mark.usefixtures("mock_meter_connection")
async def test_options_flow_stores_a_whole_interval_as_whole_seconds(
    hass: HomeAssistant,
) -> None:
    """An interval given as 20.0 is stored as 20."""
    entry = MockConfigEntry(domain=DOMAIN, version=3, data=tcp_data())
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_OPTIONS_SCALE_FACTOR: 1.0, CONF_OPTIONS_LIVE_ENERGY_INTERVAL: 20.0},
    )

    # The entry is loaded again with the options, so its tasks end with the test
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    interval = entry.options[CONF_OPTIONS_LIVE_ENERGY_INTERVAL]
    assert interval == 20
    assert type(interval) is int


@pytest.mark.parametrize(
    ("scale_factor", "interval", "error_key"),
    [
        (0.0, 120, CONF_OPTIONS_SCALE_FACTOR),
        (2.0, 10.5, CONF_OPTIONS_LIVE_ENERGY_INTERVAL),
    ],
)
async def test_options_flow_shows_both_values_again_after_an_error(
    hass: HomeAssistant, scale_factor: float, interval: int, error_key: str
) -> None:
    """After an error in one field, the form shows what was given in both."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data=tcp_data(),
        options={
            CONF_OPTIONS_SCALE_FACTOR: 40.0,
            CONF_OPTIONS_LIVE_ENERGY_INTERVAL: 30,
        },
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_OPTIONS_SCALE_FACTOR: scale_factor,
            CONF_OPTIONS_LIVE_ENERGY_INTERVAL: interval,
        },
    )

    assert result["type"] is FlowResultType.FORM
    assert list(result["errors"]) == [error_key]
    assert _suggested(result, CONF_OPTIONS_SCALE_FACTOR) == scale_factor
    assert _suggested(result, CONF_OPTIONS_LIVE_ENERGY_INTERVAL) == interval


async def test_options_flow_keeps_scale_factor_when_field_is_omitted(
    hass: HomeAssistant,
) -> None:
    """A submitted form without the field does not reset the stored scale factor."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data=tcp_data(),
        options={CONF_OPTIONS_SCALE_FACTOR: 40.0},
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    with pytest.raises(InvalidData):
        await hass.config_entries.options.async_configure(result["flow_id"], {})

    assert entry.options == {CONF_OPTIONS_SCALE_FACTOR: 40.0}


async def test_options_form_has_number_fields(hass: HomeAssistant) -> None:
    """The scale factor and the interval are number fields.

    The scale factor has no limits in the field: 0 is no ratio either, so a lower
    limit cannot tell what is allowed, and a meter may need a large factor. The
    interval is from 10 to 300 whole seconds.
    """
    entry = MockConfigEntry(domain=DOMAIN, version=3, data=tcp_data())
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)

    schema = result["data_schema"].schema
    scale_factor = schema[CONF_OPTIONS_SCALE_FACTOR]
    interval = schema[CONF_OPTIONS_LIVE_ENERGY_INTERVAL]
    assert isinstance(scale_factor, selector.NumberSelector)
    assert scale_factor.config["mode"] == selector.NumberSelectorMode.BOX
    assert scale_factor.config["step"] == "any"
    assert "min" not in scale_factor.config
    assert "max" not in scale_factor.config
    assert isinstance(interval, selector.NumberSelector)
    assert interval.config["mode"] == selector.NumberSelectorMode.BOX
    assert (interval.config["min"], interval.config["max"]) == (10, 300)
    assert interval.config["step"] == 1
    assert interval.config["unit_of_measurement"] == "s"


@pytest.mark.parametrize("language", LANGUAGES)
def test_options_step_has_a_title_and_a_description(language: str) -> None:
    """The options step has a title and a description in each language."""
    step = _translations(language)["options"]["step"]["init"]

    assert step["title"]
    assert step["description"]


async def test_options_flow_rejects_text_as_scale_factor(hass: HomeAssistant) -> None:
    """Text that is not a number fails the form schema."""
    entry = MockConfigEntry(domain=DOMAIN, version=3, data=tcp_data())
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    with pytest.raises(InvalidData):
        await hass.config_entries.options.async_configure(
            result["flow_id"], {CONF_OPTIONS_SCALE_FACTOR: "abc"}
        )

    assert entry.options == {}


@pytest.mark.parametrize(
    ("scale_factor", "suggested"),
    [
        (0.0, 0.0),
        (-1.0, -1.0),
        (math.inf, 1.0),
        (math.nan, 1.0),
    ],
)
async def test_options_flow_rejects_scale_factor_that_cannot_be_a_ratio(
    hass: HomeAssistant, scale_factor: float, suggested: float
) -> None:
    """A scale factor must be a finite number above 0, as it is a ratio.

    The form shows the rejected value again, unless it is not finite, as JSON
    cannot hold it.
    """
    entry = MockConfigEntry(domain=DOMAIN, version=3, data=tcp_data())
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={CONF_OPTIONS_SCALE_FACTOR: scale_factor}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_OPTIONS_SCALE_FACTOR: "invalid_scale_factor"}
    assert _suggested_scale_factor(result) == suggested
    assert entry.options == {}


@pytest.mark.parametrize("stored", [None, 0.0, math.inf])
async def test_options_flow_suggests_1_without_a_valid_stored_scale_factor(
    hass: HomeAssistant, stored: float | None
) -> None:
    """The form suggests 1 when no valid scale factor is stored.

    Infinity was stored as null, as JSON cannot hold it.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data=tcp_data(),
        options={CONF_OPTIONS_SCALE_FACTOR: stored},
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert _suggested_scale_factor(result) == 1.0


type Connect = Callable[[], Awaitable[tuple[MagicMock, MagicMock]]]


def _closed_protocol() -> MagicMock:
    """Return a protocol whose connection is lost as soon as it is closed."""
    done: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    done.set_result(None)
    return MagicMock(done=done)


def _fake_connection_factory(
    fixture: str | list[str] | MeterMessageBase | None,
    delay: float = 0,
    error: Exception | None = None,
) -> Callable[..., Connect]:
    """Return a get_connection_factory that fails with error or queues frames.

    The frames are read from HDLC fixtures, or a message is given as it is.
    """

    def get_connection_factory(
        _config: object, measure_queue: asyncio.Queue, *_: object
    ) -> Connect:
        async def connect() -> tuple[MagicMock, MagicMock]:
            if error is not None:
                raise error
            if isinstance(fixture, MeterMessageBase):
                messages = [fixture]
            else:
                names = [fixture] if isinstance(fixture, str) else fixture or []
                messages = [read_hdlc_fixture(name) for name in names]
            for message in messages:
                asyncio.get_running_loop().call_later(
                    delay, measure_queue.put_nowait, message
                )
            return MagicMock(spec=asyncio.Transport), _closed_protocol()

        return connect

    return get_connection_factory


def _only_once(
    get_connection_factory: Callable[..., Connect], tried: list[object], msg: str
) -> Callable[..., Connect]:
    """Return get_connection_factory, failing with msg if called a second time.

    A second connection then ends the test, which could otherwise go on in a loop.
    pytest.fail is no Exception, so the flow does not show it as an error.
    """

    def once(config: object, queue: asyncio.Queue, *_: object) -> Connect:
        tried.append(config)
        if len(tried) > 1:
            pytest.fail(msg)
        return get_connection_factory(config, queue)

    return once


async def _async_network_flow(
    hass: HomeAssistant,
    fixture: str | list[str] | None,
    delay: float = 0,
    error: Exception | None = None,
) -> dict:
    """Run the config flow for a network connection to a meter."""
    result = await _async_form(hass, "network_connection")
    assert result["step_id"] == "network_connection"
    with patch(
        "custom_components.amshan.config_flow.get_connection_factory",
        _fake_connection_factory(fixture, delay, error),
    ):
        return await _async_submit(
            hass, result["flow_id"], tcp_data()[CONF_CONNECTION_CONFIG]
        )


@pytest.mark.parametrize(
    ("port", "host"),
    [
        ("socket://192.0.2.10:3001", "192.0.2.10"),
        (" socket://192.0.2.10:3001\t", "192.0.2.10"),
        ("socket://[2001:db8::1]:3001", "2001:db8::1"),
        ("socket://meter.lan:3001", "meter.lan"),
    ],
    ids=["ipv4", "blanks", "ipv6", "name"],
)
@pytest.mark.usefixtures("mock_meter_connection")
async def test_serial_flow_stores_a_plain_socket_url_as_a_network_entry(
    hass: HomeAssistant, port: str, host: str
) -> None:
    """A socket:// URL with just a host and port is a network connection.

    It is stored as one, as if it was entered as a network connection.
    """
    addresses = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.10", 3001))]
    with patch.object(hass.loop, "getaddrinfo", return_value=addresses):
        result = await _async_serial_flow_with_meter(hass, KAIFA_LONG, port=port)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Kaifa MA304H3E (network)"
    assert result["data"] == {
        CONF_CONNECTION_TYPE: ConnectionType.NETWORK.value,
        CONF_CONNECTION_CONFIG: {CONF_TCP_HOST: host, CONF_TCP_PORT: 3001},
        CONF_METER_INFO: KAIFA_METER_INFO,
    }


@pytest.mark.parametrize(
    "port",
    [
        "socket://192.0.2.10:3001?logging=debug",
        "socket://192.0.2.10:3001/",
        "socket://user@192.0.2.10:3001",
        "socket://:secret@192.0.2.10:3001",
        "socket://192.0.2.10:3001#meter",
        "tcp://192.0.2.10:3001",
        "rfc2217://192.0.2.10:3001",
    ],
)
@pytest.mark.usefixtures("mock_meter_connection")
async def test_serial_flow_stores_other_serial_port_urls_as_entered(
    hass: HomeAssistant, port: str
) -> None:
    """A URL with more than a host and port is stored as the serial port entered.

    Nothing that was entered is left out.
    """
    result = await _async_serial_flow_with_meter(hass, KAIFA_LONG, port=port)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Kaifa MA304H3E (serial)"
    assert result["data"][CONF_CONNECTION_TYPE] == ConnectionType.SERIAL.value
    assert result["data"][CONF_CONNECTION_CONFIG] == _serial_config(port)


@pytest.mark.parametrize(
    ("port", "error"),
    [
        ("socket://192.0.2.10:0", "voluptuous_serial_port"),
        ("socket://meter lan:3001", "voluptuous_serial_port"),
        ("socket://no-such-host.invalid:3001", "host_check"),
    ],
    ids=["port-zero", "invalid-host", "unknown-host"],
)
async def test_serial_flow_shows_an_error_of_a_plain_socket_url_on_the_port(
    hass: HomeAssistant, port: str, error: str
) -> None:
    """An error in the host or port of the URL is shown on the serial port field."""
    with patch.object(
        hass.loop,
        "getaddrinfo",
        side_effect=socket.gaierror(socket.EAI_NONAME, "Name or service not known"),
    ):
        result = await _async_serial_flow_with_meter(hass, KAIFA_LONG, port=port)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "serial_connection"
    assert result["errors"] == {"port": error}


@pytest.mark.parametrize(
    "port",
    [
        "socket://192.0.2.10:99999",
        "socket://[meter]:3001",
        "socket://192.0.2.10",
        "socket://192.0.2.10:+3001",
    ],
    ids=["port-too-high", "host-in-brackets", "no-port", "port-with-sign"],
)
async def test_serial_flow_shows_an_error_of_a_socket_url_that_cannot_be_read(
    hass: HomeAssistant, port: str
) -> None:
    """A socket:// URL that cannot be read is tried as a serial port.

    It is not taken as a network connection. serialx refuses it as it opens it,
    which shows the general error of a serial port.
    """
    result = await _async_form(hass, "serial_connection")
    with patch(
        "custom_components.amshan.config_flow.get_connection_factory",
        _fake_connection_factory(None, error=ValueError("Invalid port")),
    ):
        result = await _async_submit(
            hass, result["flow_id"], {**SERIAL_INPUT, "port": port}
        )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "serial_exception_general"}
    assert _suggested(result, "port") == port


async def test_serial_flow_shows_errors_of_both_host_and_port_once_on_the_port(
    hass: HomeAssistant,
) -> None:
    """Errors in both the host and the port of the URL give one error on the port."""
    result = await _async_serial_flow_with_meter(
        hass, KAIFA_LONG, port="socket://meter lan:0"
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"port": "voluptuous_serial_port"}


async def test_serial_flow_shows_the_socket_url_again_after_an_error(
    hass: HomeAssistant,
) -> None:
    """The form shown again has the URL as entered, not a host and port."""
    result = await _async_serial_flow_with_meter(
        hass, KAIFA_LONG, port="socket://192.0.2.10:0"
    )

    assert result["errors"] == {"port": "voluptuous_serial_port"}
    assert _suggested(result, "port") == "socket://192.0.2.10:0"


@pytest.mark.usefixtures("mock_meter_connection")
async def test_serial_flow_stores_a_plain_socket_url_without_the_advanced_settings(
    hass: HomeAssistant,
) -> None:
    """The settings of the serial port are not used, so they are not checked.

    The server at the host sets the baud rate and parity of the meter.
    """
    result = await _async_form(hass, "serial_connection")
    with patch(
        "custom_components.amshan.config_flow.get_connection_factory",
        _fake_connection_factory(KAIFA_LONG),
    ):
        result = await _async_submit(
            hass,
            result["flow_id"],
            {
                "port": "socket://192.0.2.10:3001",
                "advanced": {**ADVANCED_DEFAULTS, "baudrate": "fast"},
            },
        )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_CONNECTION_CONFIG] == {
        CONF_TCP_HOST: "192.0.2.10",
        CONF_TCP_PORT: 3001,
    }


@pytest.mark.usefixtures("mock_meter_connection")
async def test_serial_flow_on_the_same_socket_url_as_an_entry_without_unique_id(
    hass: HomeAssistant,
) -> None:
    """A socket:// URL in use by an earlier serial entry is in use.

    The URL entered now is taken as a network connection, and the earlier entry
    has the URL as its serial port. It is refused before the URL is tried, as
    the earlier entry has no unique id.
    """
    MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data={
            CONF_CONNECTION_TYPE: ConnectionType.SERIAL.value,
            CONF_CONNECTION_CONFIG: _serial_config("socket://192.0.2.10:3001"),
        },
    ).add_to_hass(hass)

    result = await _async_serial_flow(
        hass, AssertionError("The URL is tried"), port="socket://192.0.2.10:3001"
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "connection_in_use"


async def test_network_form_has_a_host_and_a_port(hass: HomeAssistant) -> None:
    """The host is text, and the port a whole number from 1 to 65535."""
    result = await _async_form(hass, "network_connection")

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "network_connection"
    schema = result["data_schema"].schema
    assert isinstance(schema["host"], selector.TextSelector)
    port = schema["port"]
    assert isinstance(port, selector.NumberSelector)
    assert port.config["min"] == 1
    assert port.config["max"] == 65535
    assert port.config["step"] == 1
    assert port.config["mode"] == selector.NumberSelectorMode.BOX
    with pytest.raises(probatio.Invalid):
        result["data_schema"]({})


async def test_network_form_has_an_empty_port(hass: HomeAssistant) -> None:
    """Home Assistant would enter the lowest port, 1, in a field that is required."""
    result = await _async_form(hass, "network_connection")

    [port] = [key for key in result["data_schema"].schema if key == "port"]
    assert isinstance(port, probatio.Optional)
    assert port.default is probatio.UNDEFINED
    assert port.description is None


async def test_network_flow_refuses_a_missing_port(hass: HomeAssistant) -> None:
    """The form does not require it, so it is checked when the form is sent."""
    result = await _async_form(hass, "network_connection")
    with patch(
        "custom_components.amshan.config_flow.get_connection_factory"
    ) as get_connection_factory:
        result = await _async_submit(hass, result["flow_id"], {"host": "192.0.2.10"})

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"port": "voluptuous_port"}
    assert _suggested_values(result["data_schema"]) == {
        "host": "192.0.2.10",
        "port": None,
    }
    get_connection_factory.assert_not_called()


@pytest.mark.usefixtures("mock_meter_connection")
async def test_network_flow_stores_the_port_as_a_whole_number(
    hass: HomeAssistant,
) -> None:
    """The number field gives a float, which is stored as the whole number."""
    result = await _async_form(hass, "network_connection")
    with patch(
        "custom_components.amshan.config_flow.get_connection_factory",
        _fake_connection_factory(KAIFA_LONG),
    ):
        result = await _async_submit(
            hass, result["flow_id"], {"host": "192.0.2.10", "port": 3001.0}
        )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    port = result["data"][CONF_CONNECTION_CONFIG][CONF_TCP_PORT]
    assert port == 3001
    assert type(port) is int


@pytest.mark.parametrize("port", [3001.5, "nan"])
async def test_network_flow_refuses_a_port_that_is_not_a_whole_number(
    hass: HomeAssistant, port: float | str
) -> None:
    """A port with decimals is an error, and is not cut to another port.

    The number field lets the text "nan" through as a number that is not one.
    """
    result = await _async_form(hass, "network_connection")
    with patch(
        "custom_components.amshan.config_flow.get_connection_factory"
    ) as get_connection_factory:
        result = await _async_submit(
            hass, result["flow_id"], {"host": "192.0.2.10", "port": port}
        )

    assert result["errors"] == {"port": "voluptuous_port"}
    get_connection_factory.assert_not_called()


async def test_network_form_keeps_what_was_entered_after_an_error(
    hass: HomeAssistant,
) -> None:
    """The form shown again with an error has the host and port entered."""
    result = await _async_form(hass, "network_connection")
    with patch(
        "custom_components.amshan.config_flow.get_connection_factory",
        _fake_connection_factory(
            None, error=ConnectionRefusedError(errno.ECONNREFUSED, "Refused")
        ),
    ):
        result = await _async_submit(
            hass, result["flow_id"], {"host": "192.0.2.10", "port": 3002}
        )

    assert result["errors"] == {"base": "cannot_connect"}
    assert _suggested_values(result["data_schema"]) == {
        "host": "192.0.2.10",
        "port": 3002,
    }


@pytest.mark.parametrize("language", LANGUAGES)
def test_network_form_explains_what_to_enter(language: str) -> None:
    """The step names ser2net, and that a URL such as rfc2217:// is a serial port."""
    step = _translations(language)["config"]["step"]["network_connection"]

    assert "ser2net" in step["description"]
    assert "rfc2217://" in step["description"]


@pytest.mark.parametrize("delay", [0, 0.05], ids=["at-once", "while-waiting"])
@pytest.mark.usefixtures("mock_meter_connection")
async def test_network_flow_creates_entry(hass: HomeAssistant, delay: float) -> None:
    """A network connection that receives a meter frame creates an entry."""
    result = await _async_network_flow(hass, KAIFA_LONG, delay)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Kaifa MA304H3E (network)"
    assert result["data"] == {**tcp_data(), CONF_METER_INFO: KAIFA_METER_INFO}
    assert result["result"].unique_id == "kaifa-ma304h3e-7359992890941742"


@pytest.mark.usefixtures("mock_meter_connection")
async def test_network_flow_waits_for_the_meter_id(hass: HomeAssistant) -> None:
    """A short list with the manufacturer but no meter id is not enough."""
    # A Kaifa meter sends a short list every two seconds and its id every ten
    result = await _async_network_flow(hass, [KAIFA_SHORT, KAIFA_LONG])

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Kaifa MA304H3E (network)"
    assert result["result"].unique_id == "kaifa-ma304h3e-7359992890941742"


@pytest.mark.usefixtures("mock_meter_connection")
async def test_network_flow_waits_for_the_meter_id_past_many_short_lists(
    hass: HomeAssistant,
) -> None:
    """The meter id is found also after more short lists than the search count."""
    # More short lists than MAX_FRAME_SEARCH_COUNT, as when some cannot be decoded
    result = await _async_network_flow(hass, [KAIFA_SHORT] * 7 + [KAIFA_LONG])

    assert result["result"].unique_id == "kaifa-ma304h3e-7359992890941742"


@pytest.mark.usefixtures("mock_meter_connection")
async def test_network_flow_without_meter_id_uses_the_manufacturer(
    hass: HomeAssistant,
) -> None:
    """A meter that sends no meter id is set up from the manufacturer alone."""
    with patch("custom_components.amshan.config_flow.MAX_FRAME_WAIT_TIME", 0.01):
        result = await _async_network_flow(hass, KAIFA_SHORT)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Kaifa (network)"
    assert result["result"].unique_id is None


async def test_network_flow_already_configured(hass: HomeAssistant) -> None:
    """The same meter cannot be added twice.

    The entry has no connection that can be read, and is still named in the abort.
    """
    MockConfigEntry(
        domain=DOMAIN, title="Kaifa", unique_id="kaifa-ma304h3e-7359992890941742"
    ).add_to_hass(hass)

    result = await _async_network_flow(hass, KAIFA_LONG)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert result["description_placeholders"] == {"title": "Kaifa", "connection": "?"}


async def test_network_flow_no_frames(hass: HomeAssistant) -> None:
    """A connection without meter frames shows an error after waiting."""
    with patch("custom_components.amshan.config_flow.MAX_FRAME_WAIT_TIME", 0.01):
        result = await _async_network_flow(hass, None)

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "timeout_read_messages"}


async def test_network_flow_connection_refused(hass: HomeAssistant) -> None:
    """A refused connection shows the connection error, without waiting for frames."""
    with patch.object(
        ConfigFlowValidation, "_async_get_meter_info", autospec=True
    ) as get_meter_info:
        result = await _async_network_flow(hass, None, error=ConnectionRefusedError())

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}
    get_meter_info.assert_not_called()


@pytest.mark.parametrize(
    "error",
    [
        OSError(errno.EHOSTUNREACH, "No route to host"),
        OSError(errno.ENETUNREACH, "Network is unreachable"),
        # What asyncio raises when every address of a host name fails differently
        OSError("Multiple exceptions: [Errno 113] ..., [Errno 101] ..."),
    ],
    ids=["no-route", "network-unreachable", "multiple"],
)
async def test_network_flow_os_error(hass: HomeAssistant, error: OSError) -> None:
    """A network error other than a refused connection shows the connection error."""
    result = await _async_network_flow(hass, None, error=error)

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}


@pytest.mark.skipif(
    sys.platform != "linux" or os.geteuid() == 0,
    reason="Needs a port the user may not open, and root may open any port",
)
async def test_serial_port_without_access(pty: tuple[int, str]) -> None:
    """A real port the user may not open shows how to get access."""
    _, port = pty
    os.chmod(port, 0)  # noqa: PTH101
    validation = ConfigFlowValidation()

    result = await validation._async_validate_device_connection(  # noqa: SLF001
        {**SERIAL_CONFIG, "port": port}
    )

    assert result is None
    assert validation.errors == {"base": "serial_permission_denied"}


def _serial_config(port: str) -> dict[str, Any]:
    """Return serial connection data for the port."""
    return {**SERIAL_CONFIG, "port": port}


async def _async_device_connection_error(
    config: dict[str, Any], error: Exception
) -> dict[str, Any]:
    """Return the errors shown when connecting with config fails with error."""
    validation = ConfigFlowValidation()
    with patch(
        "custom_components.amshan.config_flow.get_connection_factory",
        _fake_connection_factory(None, error=error),
    ):
        result = await validation._async_validate_device_connection(config)  # noqa: SLF001

    assert result is None
    return validation.errors


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        # Only the time limit of the setup is a connect timeout
        (TimeoutError(), "serial_exception_general"),
        (
            FileNotFoundError(errno.ENOENT, "No such file or directory"),
            "serial_exception_errno_2",
        ),
        # The device file is left behind by a device that is unplugged
        (OSError(errno.ENODEV, "No such device"), "serial_exception_errno_2"),
        (OSError(errno.ENXIO, "No such device or address"), "serial_exception_errno_2"),
        (OSError(errno.EIO, "Input/output error"), "serial_exception_general"),
        (IsADirectoryError(errno.EISDIR, "Is a directory"), "serial_exception_general"),
        # Settings that serialx does not take
        (ValueError("3.0 is not a valid StopBits"), "serial_exception_general"),
        (
            serialx.UnsupportedSetting("Unsupported byte size 9"),
            "serial_exception_general",
        ),
    ],
    ids=[
        "timeout",
        "no-device",
        "enodev",
        "enxio",
        "os-error",
        "not-a-device",
        "invalid-setting",
        "unsupported-setting",
    ],
)
async def test_serial_connection_error(error: Exception, expected: str) -> None:
    """Each error a local serial port gives shows its own error message."""
    errors = await _async_device_connection_error(_serial_config("/dev/ttyUSB0"), error)

    assert errors == {"base": expected}


@pytest.mark.parametrize(
    "error",
    [
        PermissionError(errno.EACCES, "Permission denied"),
        PermissionError(errno.EPERM, "Operation not permitted"),
    ],
    ids=["eacces", "eperm"],
)
async def test_serial_connection_without_access_to_the_port(
    error: PermissionError, caplog: pytest.LogCaptureFixture
) -> None:
    """A port Home Assistant may not open shows how to give access to it."""
    errors = await _async_device_connection_error(_serial_config("/dev/ttyUSB0"), error)

    assert errors == {"base": "serial_permission_denied"}
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


async def test_serial_connection_to_a_port_in_use(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A port locked by another program shows that it is in use."""
    error = OSError(errno.EBUSY, "Serial port is already locked by another process")

    errors = await _async_device_connection_error(_serial_config("/dev/ttyUSB0"), error)

    assert errors == {"base": "serial_port_in_use"}
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.parametrize(
    "port",
    ["hwgrep://0403:6001", "sokcet://192.0.2.10:3001", "spy:///dev/ttyUSB0"],
    ids=["hwgrep-url", "misspelled-url", "spy-url"],
)
async def test_serial_connection_with_an_unsupported_url(
    port: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A URL of a type serialx does not have shows that it is not supported."""
    # What serialx raises for the URL, which is not an OSError
    with pytest.raises(serialx.SerialException) as raised:
        serialx.serial_for_url(port)
    assert not isinstance(raised.value, OSError)

    errors = await _async_device_connection_error(_serial_config(port), raised.value)

    assert errors == {"base": "serial_unsupported_url"}
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.parametrize(
    "config",
    [
        tcp_data()[CONF_CONNECTION_CONFIG],
        _serial_config("socket://meter.lan:3001"),
        _serial_config("TCP://meter.lan:3001"),
        _serial_config("rfc2217://meter.lan:3001"),
        _serial_config("esphome://meter.lan/?port_name=han"),
    ],
    ids=["tcp", "socket-url", "tcp-url", "rfc2217-url", "esphome-url"],
)
@pytest.mark.parametrize(
    "error",
    [
        ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused"),
        ConnectionResetError(errno.ECONNRESET, "Connection reset by peer"),
        OSError(errno.EHOSTUNREACH, "No route to host"),
        socket.gaierror(socket.EAI_NONAME, "Name or service not known"),
        # What asyncio raises when every address of a host name fails
        OSError("Multiple exceptions: [Errno 111] ..., [Errno 111] ..."),
        # A timeout of the network, not the time limit of the setup
        TimeoutError(errno.ETIMEDOUT, "Connection timed out"),
        # A firewall that rejects the connection
        PermissionError(errno.EACCES, "Permission denied"),
        # Errors that have a text of their own for a local port
        OSError(errno.EBUSY, "Device or resource busy"),
        FileNotFoundError(errno.ENOENT, "No such file or directory"),
    ],
    ids=[
        "refused",
        "reset",
        "no-route",
        "name-not-found",
        "multiple",
        "timed-out",
        "no-access",
        "busy",
        "not-found",
    ],
)
async def test_network_connection_error_is_not_shown_as_a_serial_error(
    config: dict[str, Any], error: OSError
) -> None:
    """A connection over the network shows the connection error for every OSError.

    Also when it is a serial port given as a network URL.
    """
    errors = await _async_device_connection_error(config, error)

    assert errors == {"base": "cannot_connect"}


async def test_esphome_serial_proxy_before_esphome_has_loaded(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A serial proxy of an ESPHome device that is not loaded yet cannot connect.

    The usb integration has the URL type until ESPHome is loaded, and raises
    what Home Assistant raises for an entry that is not ready. It is logged
    without a traceback, as its text tells the cause.
    """
    config = _serial_config("esphome-hass://esphome/01JESPHOMEENTRY?port_name=han")
    error = ConfigEntryNotReady("ESPHome has not loaded yet")

    errors = await _async_device_connection_error(config, error)

    assert errors == {"base": "cannot_connect"}
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.parametrize(
    "config",
    [
        tcp_data()[CONF_CONNECTION_CONFIG],
        _serial_config("esphome-hass://esphome/01JESPHOMEENTRY?port_name=han"),
    ],
    ids=["tcp", "esphome-hass"],
)
async def test_other_home_assistant_error_on_a_network_connection_is_unknown(
    config: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    """Only an ESPHome device that is not loaded yet shows that it cannot connect.

    Another error of Home Assistant is unexpected, and logged with its traceback.
    """
    errors = await _async_device_connection_error(
        config, HomeAssistantError("Something else")
    )

    assert errors == {"base": "unknown"}
    [record] = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert record.exc_info


async def test_serial_url_without_a_port_number_is_a_serial_error() -> None:
    """A network URL that serialx cannot use shows the serial error."""
    config = _serial_config("socket://meter.lan")
    with pytest.raises(ValueError, match="port") as raised:
        serialx.serial_for_url(config["port"]).open()

    errors = await _async_device_connection_error(config, raised.value)

    assert errors == {"base": "serial_exception_general"}


async def _async_serial_flow(
    hass: HomeAssistant, error: Exception, port: str = "/dev/ttyUSB0"
) -> dict:
    """Run the config flow for a serial port that fails with error."""
    result = await _async_form(hass, "serial_connection")
    assert result["step_id"] == "serial_connection"
    with patch(
        "custom_components.amshan.config_flow.get_connection_factory",
        _fake_connection_factory(None, error=error),
    ):
        return await _async_submit(hass, result["flow_id"], {"port": port})


async def test_serial_flow_shows_a_failed_connection_of_a_plain_socket_url(
    hass: HomeAssistant,
) -> None:
    """A plain socket:// URL that cannot connect shows the network error."""
    result = await _async_serial_flow(
        hass,
        ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused"),
        port="socket://192.0.2.10:3001",
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "serial_connection"
    assert result["errors"] == {"base": "cannot_connect"}


@pytest.mark.parametrize(
    ("error", "port", "expected"),
    [
        (
            PermissionError(errno.EACCES, "Permission denied"),
            "/dev/ttyUSB0",
            "serial_permission_denied",
        ),
        (
            OSError(errno.EBUSY, "Locked by another process"),
            "/dev/ttyUSB0",
            "serial_port_in_use",
        ),
        (
            serialx.SerialException("No handler registered"),
            "hwgrep://0403:6001",
            "serial_unsupported_url",
        ),
    ],
    ids=["no-access", "in-use", "unsupported-url"],
)
async def test_serial_flow_shows_the_form_again_with_the_error(
    hass: HomeAssistant, error: Exception, port: str, expected: str
) -> None:
    """The serial form is shown again with the error for the port."""
    result = await _async_serial_flow(hass, error, port)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "serial_connection"
    assert result["errors"] == {"base": expected}


def _error_texts(language: str) -> dict[str, str]:
    """Return the error texts of the config flow in the language."""
    texts: dict[str, str] = _translations(language)["config"]["error"]
    return texts


@pytest.mark.parametrize("language", LANGUAGES)
def test_serial_errors_have_a_text_in_each_language(language: str) -> None:
    """Each language has the same errors, and names the group for the port."""
    texts = _error_texts(language)

    assert set(texts) == set(_error_texts("en"))
    assert all(texts.values())
    assert "dialout" in texts["serial_permission_denied"]


async def _async_network_flow_with_host(hass: HomeAssistant, host: str) -> dict:
    """Run the config flow for a network connection to the given host."""
    result = await _async_form(hass, "network_connection")
    config = {**tcp_data()[CONF_CONNECTION_CONFIG], "host": host}
    with patch(
        "custom_components.amshan.config_flow.get_connection_factory",
        _fake_connection_factory(KAIFA_LONG),
    ):
        return await _async_submit(hass, result["flow_id"], config)


async def test_network_flow_host_name_that_is_not_found(hass: HomeAssistant) -> None:
    """A valid host name that the lookup does not find shows the host error.

    The name is looked up as it was entered, with its underscore and letters.
    """
    looked_up = []

    async def getaddrinfo(name: str, *_args: object, **_kwargs: object) -> list:
        looked_up.append(name)
        raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")

    with patch.object(hass.loop, "getaddrinfo", getaddrinfo):
        result = await _async_network_flow_with_host(hass, "Måler_1.lan.")

    assert looked_up == ["Måler_1.lan."]
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"host": "host_check"}


@pytest.mark.parametrize(
    "host",
    ["meter..lan", "a" * 64 + ".lan", "m" + "æ" * 70 + ".lan"],
    ids=["empty-label", "label-too-long", "non-ascii-too-long"],
)
async def test_network_flow_invalid_host_name(hass: HomeAssistant, host: str) -> None:
    """A host name that idna cannot encode is rejected before the address lookup."""
    looked_up = []

    async def getaddrinfo(name: str, *_args: object, **_kwargs: object) -> list:
        looked_up.append(name)
        return []

    with patch.object(hass.loop, "getaddrinfo", getaddrinfo):
        result = await _async_network_flow_with_host(hass, host)

    assert looked_up == []

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"host": "voluptuous_host"}


@pytest.mark.usefixtures("mock_meter_connection")
async def test_network_flow_short_ipv6_address(hass: HomeAssistant) -> None:
    """A shortened IPv6 address in lower case is accepted."""
    result = await _async_network_flow_with_host(hass, "2001:db8::10")

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_CONNECTION_CONFIG]["host"] == "2001:db8::10"


@pytest.mark.parametrize(
    ("host", "errors"),
    [
        ("meter.lan", {}),
        ("meter.lan.", {}),
        ("my_meter.lan", {}),
        ("måler.lan", {}),
        ("192.0.2.10", {}),
        ("2001:db8::10", {}),
        ("fe80::1%eth0", {}),
        ("FE80:0:0:0:0:0:0:1", {}),
        ("xn--mler-roa.lan", {}),
        ("METER.LAN", {}),
        ("::ffff:192.0.2.10", {}),
        ("fe80::1%eth..0", {}),
        ("_meter.lan", {"host": "voluptuous_host"}),
        ("", {"host": "voluptuous_host"}),
        (" 192.0.2.10", {"host": "voluptuous_host"}),
        ("-meter.lan", {"host": "voluptuous_host"}),
        ("[2001:db8::1]", {"host": "voluptuous_host"}),
        ("::1", {}),
        ("meter-.lan", {"host": "voluptuous_host"}),
        ("meter..lan", {"host": "voluptuous_host"}),
        ("a" * 64 + ".lan", {"host": "voluptuous_host"}),
        ("999.1.1.1", {"host": "voluptuous_host"}),
        ("192.0.2", {"host": "voluptuous_host"}),
        ("meter lan", {"host": "voluptuous_host"}),
        ("meter/lan", {"host": "voluptuous_host"}),
        ("http://meter.lan", {"host": "voluptuous_host"}),
        ("meter.lan:3001", {"host": "voluptuous_host"}),
    ],
)
def test_host_schema(host: str, errors: dict[str, str]) -> None:
    """The host field takes an IP address or a host name, before the address lookup.

    An underscore is accepted inside a label of a host name, as some local names
    have one.
    """
    validation = ConfigFlowValidation()

    validation._validate_schema(  # noqa: SLF001
        ConnectionType.NETWORK, {"host": host, "port": 3001}
    )

    assert validation.errors == errors


async def _async_mqtt_flow(hass: HomeAssistant, topics: list[str]) -> dict:
    """Run the config flow for MQTT.

    MQTT is marked as loaded. It is set up only with the mqtt_mock fixture.
    """
    hass.config.components.add("mqtt")
    result = await _async_form(hass, "hass_mqtt_connection")
    assert result["step_id"] == "hass_mqtt_connection"
    return await _async_submit(hass, result["flow_id"], {"mqtt_topics": topics})


async def test_mqtt_form_takes_one_topic_in_each_field(hass: HomeAssistant) -> None:
    """The topics are a list of text fields."""
    hass.config.components.add("mqtt")
    result = await _async_form(hass, "hass_mqtt_connection")

    topics = result["data_schema"].schema["mqtt_topics"]
    assert isinstance(topics, selector.TextSelector)
    assert topics.config["multiple"] is True
    with pytest.raises(probatio.Invalid):
        result["data_schema"]({"mqtt_topics": "han/a,han/b"})


async def test_mqtt_form_keeps_what_was_entered_after_an_error(
    hass: HomeAssistant,
) -> None:
    """The form shown again with an error has the topics entered."""
    result = await _async_mqtt_flow(hass, ["han/meter", "han/#/meter"])

    assert result["errors"] == {"mqtt_topics": "invalid_subscribe_topic"}
    [key] = result["data_schema"].schema
    assert key.description == {"suggested_value": ["han/meter", "han/#/meter"]}


@pytest.mark.parametrize("language", LANGUAGES)
def test_mqtt_form_explains_what_to_enter(language: str) -> None:
    """The description of the topics has an example."""
    step = _translations(language)["config"]["step"]["hass_mqtt_connection"]

    assert "pulse/publish" in step["data_description"]["mqtt_topics"]
    assert step["description"]


MENU_OPTIONS = ["serial_connection", "network_connection", "hass_mqtt_connection"]


async def test_user_step_is_a_menu_of_the_connection_types(hass: HomeAssistant) -> None:
    """The first step is a menu of the three connection types, in this order."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )

    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == "user"
    assert result["menu_options"] == MENU_OPTIONS


@pytest.mark.parametrize("language", LANGUAGES)
def test_each_menu_option_has_a_label_and_a_description(language: str) -> None:
    """Each choice of the menu has a label and a description in each language."""
    step = _translations(language)["config"]["step"]["user"]

    assert list(step["menu_options"]) == MENU_OPTIONS
    assert all(step["menu_options"].values())
    assert list(step["menu_option_descriptions"]) == MENU_OPTIONS
    assert all(step["menu_option_descriptions"].values())


@pytest.mark.usefixtures("skip_entry_setup")
async def test_mqtt_flow_creates_entry(
    hass: HomeAssistant, mqtt_mock: MqttMockHAClient
) -> None:
    """MQTT topics that receive a meter frame create an entry.

    The topics are stored without blanks, empty ones and repeats, in the order
    they were entered.
    """
    result = await _async_mqtt_flow_receiving(
        hass,
        mqtt_mock,
        "han/a",
        read_fixture_bytes(KAIFA_LONG),
        # Blanks, an empty field, and topics separated by a comma in one field
        entered=[" han/b ", "", "han/a, han/b,"],
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Kaifa MA304H3E (mqtt)"
    assert result["data"] == {
        CONF_CONNECTION_TYPE: ConnectionType.MQTT.value,
        CONF_CONNECTION_CONFIG: {CONF_MQTT_TOPICS: "han/b,han/a"},
        CONF_METER_INFO: KAIFA_METER_INFO,
    }
    assert result["result"].unique_id == "kaifa-ma304h3e-7359992890941742"


async def test_mqtt_flow_rejects_an_invalid_topic(hass: HomeAssistant) -> None:
    """A topic MQTT cannot subscribe to is shown as an error on the topic field."""
    result = await _async_mqtt_flow(hass, ["han/meter", "han/#/meter"])

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"mqtt_topics": "invalid_subscribe_topic"}


async def test_mqtt_flow_mqtt_not_set_up(hass: HomeAssistant) -> None:
    """MQTT that is loaded but not set up shows that MQTT is not available."""
    with patch(
        "homeassistant.components.mqtt.async_subscribe",
        wraps=mqtt.async_subscribe,
    ) as subscribe:
        result = await _async_mqtt_flow(hass, ["han/meter"])

    # The error comes from Home Assistant when subscribing, not from an earlier check
    subscribe.assert_called_once()
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "mqtt_not_available"}


async def test_mqtt_form_keeps_the_topics_when_mqtt_is_gone_after_reading(
    hass: HomeAssistant, mqtt_mock: MqttMockHAClient
) -> None:
    """MQTT gone while the meter is read shows the form with the topics entered."""

    async def read_meter(
        validator: ConfigFlowValidation, hass: HomeAssistant, *_args: object
    ) -> None:
        hass.config.components.remove(mqtt.DOMAIN)
        validator.errors["base"] = "mqtt_not_available"

    result = await _async_form(hass, "hass_mqtt_connection")
    try:
        with patch.object(
            ConfigFlowValidation,
            "async_read_meter",
            autospec=True,
            side_effect=read_meter,
        ):
            result = await _async_submit(
                hass, result["flow_id"], {CONF_MQTT_TOPICS: ["han/a"]}
            )
    finally:
        hass.config.components.add(mqtt.DOMAIN)

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "mqtt_not_available"}
    assert _suggested(result, CONF_MQTT_TOPICS) == ["han/a"]


async def test_mqtt_flow_failed_subscription_unsubscribes(hass: HomeAssistant) -> None:
    """Topics already subscribed are unsubscribed when a later one fails."""
    unsubscribe = MagicMock()
    with patch(
        "homeassistant.components.mqtt.async_subscribe",
        side_effect=[unsubscribe, HomeAssistantError("MQTT is not enabled")],
    ) as subscribe:
        result = await _async_mqtt_flow(hass, ["han/a, han/b"])

    assert subscribe.await_count == 2
    assert result["errors"] == {"base": "mqtt_not_available"}
    unsubscribe.assert_called_once_with()


async def _async_mqtt_flow_receiving(
    hass: HomeAssistant,
    mqtt_mock: MqttMockHAClient,
    subscribe_topic: str,
    payload: bytes,
    topic: str | None = None,
    entered: list[str] | None = None,
) -> dict:
    """Run the config flow for MQTT, and send payload once it has subscribed.

    The topics entered are subscribe_topic, unless entered is given.
    """
    flow = asyncio.create_task(_async_mqtt_flow(hass, entered or [subscribe_topic]))

    # Polled, so that a flow that ends without subscribing does not hang the test
    async with asyncio.timeout(5):
        while not mqtt_mock.is_active_subscription(subscribe_topic):
            if flow.done():
                return flow.result()
            await asyncio.sleep(0)
    async_fire_mqtt_message(hass, topic or subscribe_topic, payload)
    return await flow


@pytest.fixture
async def skip_entry_setup(hass: HomeAssistant) -> AsyncGenerator[None]:
    """Neither set up nor unload the entry the flow creates.

    The entry is unloaded here, while unloading is still patched, as Home Assistant
    unloads entries left loaded only after this fixture ends.
    """
    with (
        patch("custom_components.amshan.async_setup_entry", return_value=True),
        patch("custom_components.amshan.async_unload_entry", return_value=True),
    ):
        yield
        for entry in hass.config_entries.async_entries(DOMAIN):
            await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.usefixtures("skip_entry_setup")
async def test_mqtt_flow_reads_every_frame_of_a_tibber_pulse_envelope(
    hass: HomeAssistant, mqtt_mock: MqttMockHAClient
) -> None:
    """The meter is found in a frame after the first of a Tibber Pulse envelope."""
    # A Kaifa meter sends its id in the long list only, and the Pulse sends it last
    envelope = frames.pulse_envelope(
        frames.han_record(read_fixture_bytes(KAIFA_SHORT)),
        frames.han_record(read_fixture_bytes(KAIFA_LONG)),
    )
    result = await _async_mqtt_flow_receiving(
        hass, mqtt_mock, "pulse/publish", envelope
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Kaifa MA304H3E (mqtt)"
    assert result["result"].unique_id == "kaifa-ma304h3e-7359992890941742"


@pytest.mark.usefixtures("skip_entry_setup")
async def test_mqtt_flow_reads_p1_telegrams_of_a_tibber_pulse_envelope(
    hass: HomeAssistant, mqtt_mock: MqttMockHAClient
) -> None:
    """A Tibber Pulse for P1 meters sends its telegrams in a compressed envelope."""
    telegram = frames.p1_readout("ABC5XYZ", ["1-0:1.8.0(000001.000*kWh)"])
    with patch("custom_components.amshan.config_flow.MAX_FRAME_WAIT_TIME", 0.01):
        result = await _async_mqtt_flow_receiving(
            hass, mqtt_mock, "pulse/publish", frames.p1_envelope(telegram)
        )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "ABC XYZ (mqtt)"


@pytest.mark.usefixtures("skip_entry_setup")
async def test_mqtt_flow_skips_an_invalid_p1_telegram_of_a_tibber_pulse_envelope(
    hass: HomeAssistant, mqtt_mock: MqttMockHAClient
) -> None:
    """A telegram with a wrong checksum is left out, and the next one is used."""
    bad = frames.p1_readout("BAD5XYZ", ["1-0:1.8.0(000001.000*kWh)"])[:-6] + b"0000\r\n"
    good = frames.p1_readout("ABC5XYZ", ["1-0:1.8.0(000001.000*kWh)"])
    with patch("custom_components.amshan.config_flow.MAX_FRAME_WAIT_TIME", 0.01):
        result = await _async_mqtt_flow_receiving(
            hass, mqtt_mock, "pulse/publish", frames.p1_envelope(bad, good)
        )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "ABC XYZ (mqtt)"


@pytest.mark.usefixtures("skip_entry_setup")
async def test_mqtt_flow_sets_up_a_p1_meter_without_waiting(
    hass: HomeAssistant, mqtt_mock: MqttMockHAClient
) -> None:
    """A P1 telegram holds all values each time, so no later one is waited for."""
    telegram = frames.p1_readout("ABC5XYZ", ["1-0:1.8.0(000001.000*kWh)"])
    try_get_message = ConfigFlowValidation._async_try_get_message  # noqa: SLF001
    with (
        patch("custom_components.amshan.config_flow.MAX_FRAME_WAIT_TIME", 0.01),
        patch.object(
            ConfigFlowValidation,
            "_async_try_get_message",
            autospec=True,
            side_effect=try_get_message,
        ) as get_message,
    ):
        result = await _async_mqtt_flow_receiving(
            hass, mqtt_mock, "han/meter", telegram
        )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "ABC XYZ (mqtt)"
    assert get_message.await_count == 1


@pytest.mark.usefixtures("skip_entry_setup")
async def test_mqtt_flow_does_not_wait_after_unsubscribing(
    hass: HomeAssistant, mqtt_mock: MqttMockHAClient
) -> None:
    """The flow ends at once after unsubscribing, as setup can subscribe again."""
    telegram = frames.p1_readout("ABC5XYZ", ["1-0:1.8.0(000001.000*kWh)"])
    with patch.object(asyncio, "sleep", wraps=asyncio.sleep) as sleep:
        result = await _async_mqtt_flow_receiving(
            hass, mqtt_mock, "han/#", telegram, "han/meter"
        )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert not mqtt_mock.is_active_subscription("han/#")
    delays = [
        call.args[0] if call.args else call.kwargs.get("delay", 0)
        for call in sleep.call_args_list
    ]
    assert all(delay == 0 for delay in delays)


async def test_device_connection_invalid_serial_port(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A serial port name that cannot be used at all shows the serial error."""
    validation = ConfigFlowValidation()

    # The real connection, which fails before any port is opened
    result = await validation._async_validate_device_connection(  # noqa: SLF001
        _serial_config("/dev/tty\x00x")
    )

    assert result is None
    assert validation.errors == {"base": "serial_exception_general"}
    # The log the error message points to has the cause
    [record] = [r for r in caplog.records if r.exc_info]
    assert record.name == "custom_components.amshan.config_flow"
    assert record.levelno == logging.ERROR
    assert isinstance(record.exc_info[1], ValueError)


@pytest.mark.skipif(
    sys.platform != "linux", reason="Opens a pseudo terminal, tried on Linux only"
)
async def test_device_connection_to_a_locked_serial_port() -> None:
    """A real port that another reader has locked shows that it is in use."""
    controller, device = os.openpty()
    in_use = serialx.serial_for_url(os.ttyname(device), exclusive=True)
    in_use.open()
    try:
        validation = ConfigFlowValidation()

        # A short wait, in case the port opens and the test fails
        with patch("custom_components.amshan.config_flow.MAX_FRAME_WAIT_TIME", 0.01):
            result = await validation._async_validate_device_connection(  # noqa: SLF001
                _serial_config(os.ttyname(device))
            )

        assert result is None
        assert validation.errors == {"base": "serial_port_in_use"}
    finally:
        in_use.close()
        os.close(device)
        os.close(controller)


@pytest.mark.parametrize(
    ("port", "expected"),
    [
        ("/dev/ttyAMSHANTEST", "serial_exception_errno_2"),
        ("hwgrep://0403:6001", "serial_unsupported_url"),
    ],
    ids=["no-device", "unsupported-url"],
)
async def test_device_connection_to_a_serial_port_that_cannot_be_opened(
    port: str, expected: str
) -> None:
    """The real connection gives the errors the messages are chosen from."""
    validation = ConfigFlowValidation()

    result = await validation._async_validate_device_connection(  # noqa: SLF001
        _serial_config(port)
    )

    assert result is None
    assert validation.errors == {"base": expected}


@pytest.mark.parametrize(
    "url",
    [
        "socket://127.0.0.1:{port}",
        "tcp://127.0.0.1:{port}",
        "rfc2217://127.0.0.1:{port}",
        # A name that may have more than one address, which all refuse
        "socket://localhost:{port}",
    ],
)
@pytest.mark.usefixtures("socket_enabled")
async def test_device_connection_to_a_serial_url_that_refuses(url: str) -> None:
    """A refused connection of a serial port over the network is a connection error."""
    # The tests may connect to 127.0.0.1 only, and localhost can also be ::1.
    # The limit is set again before the next test.
    pytest_socket.socket_allow_hosts(["127.0.0.1", "::1"])
    validation = ConfigFlowValidation()
    # A port that is taken but not listened on refuses, and no one else gets it
    with (
        socket.socket() as taken,
        patch("custom_components.amshan.config_flow.MAX_FRAME_WAIT_TIME", 0.01),
    ):
        taken.bind(("127.0.0.1", 0))
        port = taken.getsockname()[1]

        result = await validation._async_validate_device_connection(  # noqa: SLF001
            _serial_config(url.format(port=port))
        )

    assert result is None
    assert validation.errors == {"base": "cannot_connect"}


@pytest.mark.usefixtures("socket_enabled")
async def test_device_connection_to_a_serial_url_with_an_unknown_host() -> None:
    """A host name of a serial port URL that is not found is a connection error."""
    validation = ConfigFlowValidation()

    # The answer of the name lookup, which the tests may not do for real
    with patch.object(
        asyncio.get_running_loop(),
        "getaddrinfo",
        side_effect=socket.gaierror(socket.EAI_NONAME, "Name or service not known"),
    ) as getaddrinfo:
        result = await validation._async_validate_device_connection(  # noqa: SLF001
            _serial_config("socket://no-such-host.invalid:3001")
        )

    assert getaddrinfo.call_args.args[0] == "no-such-host.invalid"

    assert result is None
    assert validation.errors == {"base": "cannot_connect"}


@pytest.mark.skipif(
    sys.platform != "linux", reason="Opens a pseudo terminal, tried on Linux only"
)
async def test_device_connection_with_one_and_a_half_stop_bits() -> None:
    """A port set up with 1.5 stop bits opens, as it did with pyserial."""
    controller, device = os.openpty()
    try:
        config = {**_serial_config(os.ttyname(device)), "stopbits": 1.5}
        validation = ConfigFlowValidation()
        with patch("custom_components.amshan.config_flow.MAX_FRAME_WAIT_TIME", 0.01):
            result = await validation._async_validate_device_connection(config)  # noqa: SLF001

        # Opened, and then no meter sent anything
        assert result is None
        assert validation.errors == {"base": "timeout_read_messages"}
    finally:
        os.close(device)
        os.close(controller)


async def test_wait_for_frame_passes_cancellation_on() -> None:
    """A cancelled flow, as at shutdown, is not taken for a timeout."""
    validation = ConfigFlowValidation()
    task = asyncio.create_task(
        validation._async_try_get_message(asyncio.Queue(), 10)  # noqa: SLF001
    )
    await asyncio.sleep(0)

    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task


async def test_device_connection_that_hangs_times_out() -> None:
    """A connection that never opens gives the connect timeout error."""

    def get_connection_factory(
        _config: object, _queue: asyncio.Queue, *_: object
    ) -> Connect:
        async def connect() -> tuple[MagicMock, MagicMock]:
            await asyncio.Event().wait()
            raise AssertionError

        return connect

    validation = ConfigFlowValidation()
    with (
        patch(
            "custom_components.amshan.config_flow.get_connection_factory",
            get_connection_factory,
        ),
        patch("custom_components.amshan.config_flow.MAX_CONNECT_WAIT_TIME", 0.01),
    ):
        # Fails here if there is no time limit
        async with asyncio.timeout(1):
            result = await validation._async_validate_device_connection({})  # noqa: SLF001

    assert result is None
    assert validation.errors == {"base": "timeout_connect"}


async def test_device_connection_unexpected_error_shows_unknown(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An unexpected error shows the unknown error and logs what happened."""
    validation = ConfigFlowValidation()
    with patch(
        "custom_components.amshan.config_flow.get_connection_factory",
        _fake_connection_factory(None, error=RuntimeError("unexpected")),
    ):
        result = await validation._async_validate_device_connection({})  # noqa: SLF001

    assert result is None
    assert validation.errors == {"base": "unknown"}
    [record] = [r for r in caplog.records if r.exc_info]
    assert isinstance(record.exc_info[1], RuntimeError)


async def test_device_connection_cancelled_while_connecting_is_passed_on() -> None:
    """A flow cancelled while connecting is cancelled, not a connect timeout."""

    def get_connection_factory(
        _config: object, _queue: asyncio.Queue, *_: object
    ) -> Connect:
        async def connect() -> tuple[MagicMock, MagicMock]:
            await asyncio.Event().wait()
            raise AssertionError

        return connect

    validation = ConfigFlowValidation()
    with patch(
        "custom_components.amshan.config_flow.get_connection_factory",
        get_connection_factory,
    ):
        task = asyncio.create_task(
            validation._async_validate_device_connection({})  # noqa: SLF001
        )
        await asyncio.sleep(0)
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

    assert validation.errors == {}


async def test_device_connection_cancelled_while_waiting_closes_transport() -> None:
    """A flow cancelled while waiting for a frame closes the connection."""
    transport = MagicMock(spec=asyncio.Transport)

    def get_connection_factory(
        _config: object, _queue: asyncio.Queue, *_: object
    ) -> Connect:
        async def connect() -> tuple[MagicMock, MagicMock]:
            return transport, _closed_protocol()

        return connect

    validation = ConfigFlowValidation()
    with patch(
        "custom_components.amshan.config_flow.get_connection_factory",
        get_connection_factory,
    ):
        task = asyncio.create_task(
            validation._async_validate_device_connection({})  # noqa: SLF001
        )
        await asyncio.sleep(0.01)
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

    transport.close.assert_called_once_with()


@pytest.mark.parametrize(
    ("port", "shown"),
    [
        ("/dev/ttyUSB0", "/dev/ttyUSB0"),
        (
            "esphome://meter.lan/?port_name=HAN&key=SECRETKEY",
            "esphome://meter.lan/?port_name=HAN&key=REDACTED",
        ),
    ],
    ids=["local", "with-secrets"],
)
async def test_device_connection_closes_the_port_after_an_unexpected_error(
    caplog: pytest.LogCaptureFixture, port: str, shown: str
) -> None:
    """An unexpected error while reading closes the port and logs it without secrets.

    The port is closed, so that the next try can open it.
    """
    transport = MagicMock(spec=asyncio.Transport)

    def get_connection_factory(
        _config: object, queue: asyncio.Queue, *_: object
    ) -> Connect:
        async def connect() -> tuple[MagicMock, MagicMock]:
            queue.put_nowait(read_hdlc_fixture(KAIFA_LONG))
            return transport, _closed_protocol()

        return connect

    validation = ConfigFlowValidation()
    with (
        patch(
            "custom_components.amshan.config_flow.get_connection_factory",
            get_connection_factory,
        ),
        patch.object(
            autodecoder.AutoDecoder,
            "decode_message",
            side_effect=RuntimeError("unexpected"),
        ),
    ):
        result = await validation._async_validate_device_connection(  # noqa: SLF001
            _serial_config(port)
        )

    assert result is None
    assert validation.errors == {"base": "unknown"}
    transport.close.assert_called_once_with()
    assert "SECRET" not in caplog.text
    [record] = [r for r in caplog.records if r.exc_info]
    assert shown in record.getMessage()


async def test_mqtt_validation_cancelled_while_waiting_unsubscribes(
    hass: HomeAssistant, mqtt_mock: MqttMockHAClient
) -> None:
    """A flow cancelled while waiting for an MQTT message unsubscribes."""
    validation = ConfigFlowValidation()
    task = asyncio.create_task(
        validation._async_validate_mqtt_connection(  # noqa: SLF001
            hass, {CONF_MQTT_TOPICS: "han/meter"}
        )
    )
    await asyncio.sleep(0.01)
    assert mqtt_mock.is_active_subscription("han/meter")
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert not mqtt_mock.is_active_subscription("han/meter")


async def test_wait_for_frame_timeout_leaves_task_uncancelled() -> None:
    """A wait that times out gives None and leaves no pending cancellation."""
    validation = ConfigFlowValidation()
    with patch("custom_components.amshan.config_flow.MAX_FRAME_WAIT_TIME", 0.01):
        result = await validation._async_try_get_message(asyncio.Queue())  # noqa: SLF001

    assert result is None
    assert asyncio.current_task().cancelling() == 0


@pytest.mark.parametrize(
    ("port", "errors"),
    [
        (1, {}),
        (65535, {}),
        (0, {"port": "voluptuous_port"}),
        (65536, {"port": "voluptuous_port"}),
    ],
)
def test_port_schema(port: int, errors: dict[str, str]) -> None:
    """The port field takes a port from 1 to 65535."""
    validation = ConfigFlowValidation()

    validation._validate_schema(  # noqa: SLF001
        ConnectionType.NETWORK, {"host": "meter.lan", "port": port}
    )

    assert validation.errors == errors


def test_port_error_names_the_ports_that_are_valid() -> None:
    """The error text in each language names the ports from 1 to 65535."""
    paths = sorted((COMPONENT / "translations").glob("*.json"))
    assert [path.stem for path in paths] == ["en", "nb", "nn", "sv"]
    for path in paths:
        text = json.loads(path.read_text(encoding="utf-8"))["config"]["error"][
            "voluptuous_port"
        ]
        assert re.findall(r"\d+", text) == ["1", "65535"], path.name


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        (tcp_data()[CONF_CONNECTION_CONFIG], "192.0.2.10:3001"),
        ({**SERIAL_CONFIG, "port": "/dev/ttyUSB0"}, "/dev/ttyUSB0"),
        (
            {**SERIAL_CONFIG, "port": "esphome://meter.lan/?port_name=han&key=SECRET"},
            "esphome://meter.lan/?port_name=han&key=REDACTED",
        ),
    ],
    ids=["tcp", "serial", "url-with-a-key"],
)
@pytest.mark.parametrize(
    "error",
    [OSError(errno.EIO, "Input/output error"), FileNotFoundError(errno.ENOENT, "Gone")],
    ids=["logged-as-error", "logged-for-debugging"],
)
async def test_device_connection_error_log_names_the_connection(
    caplog: pytest.LogCaptureFixture,
    config: dict[str, Any],
    expected: str,
    error: OSError,
) -> None:
    """The log says which port or host failed, without the secrets of a URL."""
    caplog.set_level(logging.DEBUG)

    await _async_device_connection_error(config, error)

    [record] = [
        r for r in caplog.records if r.name == "custom_components.amshan.config_flow"
    ]
    assert expected in record.getMessage()
    assert "SECRET" not in record.getMessage()
    # The log is not markdown
    assert "`" not in record.getMessage()


@pytest.mark.parametrize(
    ("config", "error", "expected", "level"),
    [
        (
            {**SERIAL_CONFIG, "port": "/dev/ttyUSB0"},
            FileNotFoundError(errno.ENOENT, "No such file or directory"),
            "serial_exception_errno_2",
            logging.DEBUG,
        ),
        (
            {**SERIAL_CONFIG, "port": "socket://meter.lan:3001"},
            ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused"),
            "cannot_connect",
            logging.ERROR,
        ),
    ],
    ids=["no-device", "refused"],
)
async def test_device_connection_error_log_level(
    caplog: pytest.LogCaptureFixture,
    config: dict[str, Any],
    error: OSError,
    expected: str,
    level: int,
) -> None:
    """An error the message explains is logged for debugging, others with the cause."""
    caplog.set_level(logging.DEBUG)

    errors = await _async_device_connection_error(config, error)

    assert errors == {"base": expected}
    [record] = [
        r for r in caplog.records if r.name == "custom_components.amshan.config_flow"
    ]
    assert record.levelno == level
    assert bool(record.exc_info) is (level == logging.ERROR)


async def test_serial_flow_removes_blanks_around_the_port(hass: HomeAssistant) -> None:
    """Blanks around the port, as from a paste, are not part of the port."""
    configs: list[dict[str, Any]] = []
    fake = _fake_connection_factory(None, error=FileNotFoundError(errno.ENOENT, "Gone"))

    def get_connection_factory(
        config: dict[str, Any], queue: asyncio.Queue, *_: object
    ) -> Connect:
        configs.append(config)
        return fake(config, queue)

    result = await _async_form(hass, "serial_connection")
    with patch(
        "custom_components.amshan.config_flow.get_connection_factory",
        get_connection_factory,
    ):
        result = await _async_submit(
            hass, result["flow_id"], {"port": " rfc2217://meter.lan:3001\t"}
        )

    assert [config["port"] for config in configs] == ["rfc2217://meter.lan:3001"]
    # A network URL, so the error is that of a connection
    assert result["errors"] == {"base": "cannot_connect"}


@pytest.mark.parametrize(
    ("baudrate", "errors"),
    [
        (49, {"advanced": "voluptuous_baudrate"}),
        (50, {}),
        (2400, {}),
        (4_000_000, {}),
        (4_000_001, {"advanced": "voluptuous_baudrate"}),
        (24_000_000_000, {"advanced": "voluptuous_baudrate"}),
    ],
)
def test_baud_rate_schema(baudrate: int, errors: dict[str, str]) -> None:
    """The baud rate field takes a rate a serial port can have.

    An error is shown on the section the field is in.
    """
    validation = ConfigFlowValidation()

    validation._validate_schema(  # noqa: SLF001
        ConnectionType.SERIAL, {"port": "/dev/ttyUSB0", "baudrate": baudrate}
    )

    assert validation.errors == errors


def test_every_error_of_the_config_flow_has_a_text() -> None:
    """Each error the config flow can show has a text."""
    errors = {
        value
        for name, value in vars(config_flow).items()
        if name.startswith("VALIDATION_ERROR_")
        and name not in ("VALIDATION_ERROR_BASE", "VALIDATION_ERROR_VOLUPTUOUS_BASE")
    }
    assert len(errors) > 10

    texts = _error_texts("en")

    assert errors <= set(texts)
    assert re.findall(r"\d+", texts["voluptuous_baudrate"]) == ["50", "4000000"]


@pytest.mark.parametrize(
    ("connection_type", "user_input", "field", "error"),
    [
        (
            ConnectionType.SERIAL,
            {CONF_SERIAL_PORT: None},
            CONF_SERIAL_PORT,
            "voluptuous_serial_port",
        ),
        (
            ConnectionType.SERIAL,
            {CONF_SERIAL_PORT: "/dev/ttyUSB0", "baudrate": 1},
            # The section, as the form shows no error of a field inside it
            "advanced",
            "voluptuous_baudrate",
        ),
        (
            ConnectionType.NETWORK,
            {CONF_TCP_HOST: "not a host", CONF_TCP_PORT: 3001},
            CONF_TCP_HOST,
            "voluptuous_host",
        ),
        (
            ConnectionType.NETWORK,
            {CONF_TCP_HOST: "192.0.2.10", CONF_TCP_PORT: 0},
            CONF_TCP_PORT,
            "voluptuous_port",
        ),
        (
            ConnectionType.MQTT,
            {CONF_MQTT_TOPICS: None},
            CONF_MQTT_TOPICS,
            "voluptuous_mqtt_topics",
        ),
    ],
    ids=["serial-port", "baudrate", "host", "tcp-port", "mqtt-topics"],
)
def test_every_field_error_of_the_schema_has_a_text(
    connection_type: ConnectionType, user_input: dict[str, Any], field: str, error: str
) -> None:
    """An invalid field of each connection type gets an error that has a text.

    The serial port and the TCP port have the same key, but not the same text.
    """
    validation = ConfigFlowValidation()

    validation._validate_schema(connection_type, user_input)  # noqa: SLF001

    assert validation.errors == {field: error}
    assert error in _error_texts("en")


@pytest.mark.skipif(
    sys.platform != "linux", reason="Opens a pseudo terminal, tried on Linux only"
)
async def test_unreadable_data_is_told_apart_from_no_data(
    pty: tuple[int, str],
) -> None:
    """Data without a valid message, as with a wrong parity, has its own error."""
    validation = ConfigFlowValidation()

    def send(phase: config_flow.Phase) -> None:
        if phase.action == "wait_for_data":
            os.write(pty[0], NOISE)

    validation._on_phase = send  # noqa: SLF001
    with patch("custom_components.amshan.config_flow.MAX_FRAME_WAIT_TIME", 0.05):
        await validation._async_validate_device_connection(  # noqa: SLF001
            {**SERIAL_CONFIG, "port": pty[1]}
        )

    assert validation.errors == {"base": "unreadable_data"}


@pytest.mark.skipif(
    sys.platform != "linux", reason="Opens a pseudo terminal, tried on Linux only"
)
async def test_device_connection_leaves_the_serial_port_free(
    pty: tuple[int, str],
) -> None:
    """The port can be opened and locked again as soon as the setup has tried it."""
    config = {**SERIAL_CONFIG, "port": pty[1]}

    for _ in range(20):
        validation = ConfigFlowValidation()
        with patch("custom_components.amshan.config_flow.MAX_FRAME_WAIT_TIME", 0.01):
            await validation._async_validate_device_connection(config)  # noqa: SLF001
        assert validation.errors == {"base": "timeout_read_messages"}

        # As the entry does when it is set up
        transport, protocol = await metercon.get_connection_factory(
            config, asyncio.Queue()
        )()
        transport.close()
        await asyncio.wait_for(protocol.done, 1)


@pytest.mark.skipif(
    sys.platform != "linux", reason="Opens a pseudo terminal, tried on Linux only"
)
async def test_serial_flow_sets_up_a_real_port(
    hass: HomeAssistant, pty: tuple[int, str], by_id: Path
) -> None:
    """The whole flow with a real port: entered, tried, and opened by the new entry."""
    controller, port = pty
    (by_id / "usb-meter").symlink_to(port)
    outcomes: list[str] = []
    opened_by_entry = asyncio.Event()

    async def open_serial(*args: Any, **kwargs: Any) -> Any:
        try:
            result = await create_serial_message_connection(*args, **kwargs)
        except OSError as ex:
            outcomes.append(f"error: {ex}")
            raise
        outcomes.append("opened")
        if len(outcomes) > 1:
            opened_by_entry.set()
        # The meter sends two frames, as many as the baud rate is found by
        os.write(controller, read_fixture_bytes(KAIFA_LONG) * 2)
        return result

    result = await _async_form(hass, "serial_connection")
    entered = str(by_id / "usb-meter")
    with patch(
        "custom_components.amshan.metercon.han_serial.create_serial_message_connection",
        side_effect=open_serial,
    ):
        # No parity, as it cannot be set on a pseudo terminal
        result = await _async_submit(
            hass, result["flow_id"], {"port": entered, "advanced": {"parity": "n"}}
        )
        try:
            assert result["type"] is FlowResultType.CREATE_ENTRY
            await asyncio.wait_for(opened_by_entry.wait(), 5)
        finally:
            # Unload before the pseudo terminal goes, also when the test fails
            for entry in hass.config_entries.async_entries(DOMAIN):
                assert await hass.config_entries.async_unload(entry.entry_id)
            await _async_wait_for_reading(hass)

    # Tried by the setup, and then opened by the entry without waiting for the lock
    assert outcomes == ["opened", "opened"]


async def test_device_connection_that_does_not_close_is_not_waited_for() -> None:
    """A connection that is never reported closed does not stop the setup."""
    transport = MagicMock(spec=asyncio.Transport)
    never_done: asyncio.Future[None] = asyncio.get_running_loop().create_future()

    def get_connection_factory(
        _config: object, _queue: asyncio.Queue, *_: object
    ) -> Connect:
        async def connect() -> tuple[MagicMock, MagicMock]:
            return transport, MagicMock(done=never_done)

        return connect

    validation = ConfigFlowValidation()
    with (
        patch(
            "custom_components.amshan.config_flow.get_connection_factory",
            get_connection_factory,
        ),
        patch("custom_components.amshan.config_flow.MAX_FRAME_WAIT_TIME", 0.01),
        patch("custom_components.amshan.config_flow.MAX_CLOSE_WAIT_TIME", 0.01),
    ):
        # Fails here if there is no time limit
        async with asyncio.timeout(1):
            result = await validation._async_validate_device_connection({})  # noqa: SLF001

    assert result is None
    assert validation.errors == {"base": "timeout_read_messages"}
    transport.close.assert_called_once_with()


def test_config_flow_does_not_need_the_unknown_url_error_of_serialx() -> None:
    """The flow works when serialx has its error for an unknown URL type elsewhere.

    The error class is not part of what serialx exports, so it may be moved.
    """
    code = """
import serialx, serialx.common

class Moved(serialx.SerialException):
    pass

def get_serial_classes(url):
    raise Moved("No handler registered for URI scheme")

del serialx.common.UnknownUriScheme
serialx.get_serial_classes = get_serial_classes

from custom_components.amshan import config_flow

print(config_flow._connection_error(Moved("unknown"), {"port": "hwgrep://0403:6001"}))
"""
    # A separate process, so a fresh import does not replace the registered flow handler
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code],
        capture_output=True,
        check=False,
        cwd=Path(__file__).parents[1],
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "serial_unsupported_url"


async def test_tcp_connection_with_an_invalid_value_is_not_a_serial_error() -> None:
    """An error that is not of the system shows no serial port error for TCP."""
    errors = await _async_device_connection_error(
        tcp_data()[CONF_CONNECTION_CONFIG], ValueError("invalid")
    )

    assert errors == {"base": "unknown"}


def _error_with_a_cause(error: Exception, cause: Exception) -> Exception:
    """Return error as when it is raised from cause."""
    error.__cause__ = cause
    return error


@pytest.mark.parametrize(
    ("port", "shown"),
    [
        (
            "esphome://meter.lan/?port_name=han&key=SECRETKEY",
            "esphome://meter.lan/?port_name=han&key=REDACTED",
        ),
        (
            "rfc2217://user:SECRETPW@meter.lan:2217",
            "rfc2217://REDACTED@meter.lan:2217",
        ),
    ],
    ids=["key", "password-before-the-host"],
)
@pytest.mark.parametrize(
    "make_error",
    [
        lambda port: OSError(errno.EIO, f"Could not open {port}"),
        lambda port: FileNotFoundError(errno.ENOENT, "No such file or directory", port),
        lambda port: serialx.SerialException(f"Could not open {port}"),
        lambda port: RuntimeError(f"Could not open {port}"),
    ],
    ids=["os-error", "explained-error", "serialx-error", "unexpected-error"],
)
async def test_device_connection_error_log_has_no_secrets_of_the_error(
    caplog: pytest.LogCaptureFixture,
    port: str,
    shown: str,
    make_error: Callable[[str], Exception],
) -> None:
    """Secrets in the text of the error, or of its cause, do not reach the log."""
    caplog.set_level(logging.DEBUG)
    error = _error_with_a_cause(make_error(port), ValueError(f"Invalid URL {port}"))

    await _async_device_connection_error(_serial_config(port), error)

    # The whole log as it is written, with the traceback of the error
    assert "SECRET" not in caplog.text
    [record] = [
        r for r in caplog.records if r.name == "custom_components.amshan.config_flow"
    ]
    assert shown in record.getMessage()
    # What failed is still there
    assert type(error).__name__ in record.getMessage()
    if isinstance(error, OSError):
        assert errno.errorcode[error.errno] in record.getMessage()


async def test_device_connection_error_log_has_the_cause_without_secrets(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A port without secrets is logged with the text of the error and its cause."""
    error = _error_with_a_cause(
        OSError(errno.EIO, "Input/output error"), ValueError("The cause")
    )

    await _async_device_connection_error(_serial_config("/dev/ttyUSB0"), error)

    assert "Input/output error" in caplog.text
    assert "The cause" in caplog.text


@pytest.mark.parametrize("has_wait_closed", [True, False], ids=["serialx", "other"])
async def test_device_connection_waits_until_the_connection_is_closed(
    *, has_wait_closed: bool
) -> None:
    """The setup returns when the connection it tried is closed, not before."""
    loop = asyncio.get_running_loop()
    closed: asyncio.Future[None] = loop.create_future()
    close_called = asyncio.Event()
    transport = MagicMock(spec=asyncio.Transport)
    transport.close.side_effect = close_called.set
    protocol = MagicMock(done=closed)
    if has_wait_closed:
        # serialx has wait_closed(), which is waited for instead of the protocol
        async def wait_closed() -> None:
            await closed

        transport.wait_closed = wait_closed
        protocol.done = loop.create_future()
        protocol.done.set_result(None)

    def get_connection_factory(
        _config: object, _queue: asyncio.Queue, *_: object
    ) -> Connect:
        async def connect() -> tuple[MagicMock, MagicMock]:
            return transport, protocol

        return connect

    validation = ConfigFlowValidation()
    with (
        patch(
            "custom_components.amshan.config_flow.get_connection_factory",
            get_connection_factory,
        ),
        patch("custom_components.amshan.config_flow.MAX_FRAME_WAIT_TIME", 0.01),
    ):
        task = asyncio.ensure_future(
            validation._async_validate_device_connection({})  # noqa: SLF001
        )
        async with asyncio.timeout(1):
            await close_called.wait()
        # Closing is asked for, but the port is not free yet
        await asyncio.sleep(0.05)
        assert not task.done()

        closed.set_result(None)
        async with asyncio.timeout(1):
            assert await task is None

    assert validation.errors == {"base": "timeout_read_messages"}


@pytest.mark.parametrize(
    ("config", "meter_found", "level"),
    [
        # The entry would fail to open a local port that is still locked
        (_serial_config("/dev/ttyUSB0"), False, logging.WARNING),
        (_serial_config("socket://192.0.2.10:3001"), True, logging.DEBUG),
        (tcp_data()[CONF_CONNECTION_CONFIG], True, logging.DEBUG),
    ],
    ids=["local-port", "serial-url", "tcp"],
)
async def test_device_connection_with_a_meter_that_does_not_close(
    caplog: pytest.LogCaptureFixture,
    config: dict[str, Any],
    *,
    meter_found: bool,
    level: int,
) -> None:
    """A local port that is not closed in time is an error, as it is still locked."""
    caplog.set_level(logging.DEBUG, "custom_components.amshan.config_flow")
    transport = MagicMock(spec=asyncio.Transport)
    never_done: asyncio.Future[None] = asyncio.get_running_loop().create_future()

    def get_connection_factory(
        _config: object, queue: asyncio.Queue, *_: object
    ) -> Connect:
        async def connect() -> tuple[MagicMock, MagicMock]:
            queue.put_nowait(read_hdlc_fixture(KAIFA_LONG))
            return transport, MagicMock(done=never_done)

        return connect

    validation = ConfigFlowValidation()
    with (
        patch(
            "custom_components.amshan.config_flow.get_connection_factory",
            get_connection_factory,
        ),
        patch("custom_components.amshan.config_flow.MAX_CLOSE_WAIT_TIME", 0.01),
    ):
        async with asyncio.timeout(1):
            result = await validation._async_validate_device_connection(config)  # noqa: SLF001

    transport.close.assert_called_once_with()
    assert (result is not None) is meter_found
    assert validation.errors == (
        {} if meter_found else {"base": "serial_port_not_released"}
    )
    [record] = [r for r in caplog.records if "not closed" in r.getMessage()]
    assert record.levelno == level


async def test_mqtt_flow_mqtt_not_loaded(hass: HomeAssistant) -> None:
    """Choosing MQTT before the MQTT integration is loaded shows that it is missing."""
    result = await _async_form(hass, "hass_mqtt_connection")

    # The form, so that it can be sent again once MQTT is set up
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "hass_mqtt_connection"
    assert result["errors"] == {"base": "mqtt_not_available"}

    # Sent while MQTT is still missing, it is not tried
    with patch("homeassistant.components.mqtt.async_subscribe") as subscribe:
        result = await _async_submit(
            hass, result["flow_id"], {CONF_MQTT_TOPICS: ["han/meter"]}
        )

    assert result["errors"] == {"base": "mqtt_not_available"}
    subscribe.assert_not_called()


@pytest.mark.usefixtures("skip_entry_setup")
async def test_mqtt_flow_sent_again_once_mqtt_is_set_up(
    hass: HomeAssistant, mqtt_mock: MqttMockHAClient
) -> None:
    """The form shown while MQTT is missing creates the entry once it is there."""
    hass.config.components.remove("mqtt")
    result = await _async_form(hass, "hass_mqtt_connection")
    assert result["errors"] == {"base": "mqtt_not_available"}

    hass.config.components.add("mqtt")
    flow = asyncio.create_task(
        _async_submit(hass, result["flow_id"], {CONF_MQTT_TOPICS: ["han/a"]})
    )

    # Polled, so that a flow that ends without subscribing does not hang the test
    async with asyncio.timeout(5):
        while not mqtt_mock.is_active_subscription("han/a"):
            if flow.done():
                break
            await asyncio.sleep(0)
    async_fire_mqtt_message(hass, "han/a", read_fixture_bytes(KAIFA_LONG))
    result = await flow

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_CONNECTION_CONFIG] == {CONF_MQTT_TOPICS: "han/a"}


# The form gives the baud rate, byte size and stop bits as text, and the parity
# in lower case
ADVANCED_DEFAULTS = {
    "baudrate": "auto",
    "parity": "auto",
    "bytesize": "8",
    "stopbits": "1",
    "xonxoff": False,
    "rtscts": False,
    "dsrdtr": False,
}

# The input that gives SERIAL_CONFIG. It has no parity, as tests open SERIAL_CONFIG
# on a pseudo terminal, where parity cannot be set.
SERIAL_INPUT = {
    "port": "/dev/ttyUSB0",
    "advanced": {**ADVANCED_DEFAULTS, "baudrate": "2400", "parity": "n"},
}


async def _async_serial_flow_with_meter(
    hass: HomeAssistant,
    fixture: str | list[str] | None,
    port: str = "/dev/ttyUSB0",
) -> dict:
    """Run the config flow for a serial port, with a fake connection to a meter."""
    result = await _async_form(hass, "serial_connection")
    assert result["step_id"] == "serial_connection"
    with patch(
        "custom_components.amshan.config_flow.get_connection_factory",
        _fake_connection_factory(fixture),
    ):
        return await _async_submit(
            hass, result["flow_id"], {**SERIAL_INPUT, "port": port}
        )


@pytest.mark.usefixtures("mock_meter_connection")
async def test_flow_loaded_again_while_the_meter_is_read_reads_it_once(
    hass: HomeAssistant,
) -> None:
    """The form is answered with progress, also when loaded again, and read once."""
    tried: list[object] = []
    result = await _async_form(hass, "serial_connection")
    with patch(
        "custom_components.amshan.config_flow.get_connection_factory",
        _only_once(
            _fake_connection_factory(KAIFA_LONG, delay=0.05),
            tried,
            "The meter is read again",
        ),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], SERIAL_INPUT
        )
        assert result["type"] is FlowResultType.SHOW_PROGRESS
        assert result["step_id"] == "read_meter"
        again = await hass.config_entries.flow.async_configure(result["flow_id"])
        assert again["type"] is FlowResultType.SHOW_PROGRESS
        assert again["step_id"] == "read_meter"
        await asyncio.sleep(0.01)
        assert len(tried) == 1

        await _async_wait_for_reading(hass)
        result = await hass.config_entries.flow.async_configure(result["flow_id"])

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Kaifa MA304H3E (serial)"


async def test_serial_flow_that_fails_at_once_tries_once_and_shows_the_form(
    hass: HomeAssistant,
) -> None:
    """A connection that fails at once is tried once, and the form shows the error.

    Home Assistant sends the input to the form step again if the reading step
    returns progress_done at once, so the reading must not be done before it.
    """
    tried: list[object] = []
    result = await _async_form(hass, "serial_connection")
    with patch(
        "custom_components.amshan.config_flow.get_connection_factory",
        _only_once(
            _fake_connection_factory(
                None, error=FileNotFoundError(errno.ENOENT, "Gone")
            ),
            tried,
            "The port is tried again",
        ),
    ):
        result = await _async_submit(hass, result["flow_id"], SERIAL_INPUT)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "serial_connection"
    assert result["errors"] == {"base": "serial_exception_errno_2"}
    assert len(tried) == 1


async def _async_progress_seen(
    hass: HomeAssistant, flow_id: str, user_input: dict[str, Any]
) -> tuple[list[tuple[str, dict[str, str]]], dict]:
    """Send the form, and load the flow each time it changes, as the frontend does.

    Return each progress action with its placeholders, once in a row, and what
    came at the end.
    """
    changed = asyncio.Event()

    @callback
    def flow_changed(event: Event) -> None:
        if event.data["flow_id"] == flow_id:
            changed.set()

    unsubscribe = hass.bus.async_listen(EVENT_DATA_ENTRY_FLOW_PROGRESSED, flow_changed)
    seen: list[tuple[str, dict[str, str]]] = []
    try:
        result = await hass.config_entries.flow.async_configure(flow_id, user_input)
        while result["type"] is FlowResultType.SHOW_PROGRESS:
            shown = (result["progress_action"], result["description_placeholders"])
            if not seen or seen[-1] != shown:
                seen.append(shown)
            async with asyncio.timeout(2):
                await changed.wait()
            changed.clear()
            result = await hass.config_entries.flow.async_configure(flow_id)
    finally:
        unsubscribe()
    return seen, result


def _meter_sending(*lists: tuple[float, str]) -> Callable[..., Connect]:
    """Return a get_connection_factory whose meter sends each list after a delay."""

    def get_connection_factory(
        _config: object, queue: asyncio.Queue, *_: object
    ) -> Connect:
        async def connect() -> tuple[MagicMock, MagicMock]:
            for delay, name in lists:
                asyncio.get_running_loop().call_later(
                    delay, queue.put_nowait, read_hdlc_fixture(name)
                )
            return MagicMock(spec=asyncio.Transport), _closed_protocol()

        return connect

    return get_connection_factory


@pytest.mark.usefixtures("mock_meter_connection")
async def test_serial_flow_tells_what_it_waits_for(hass: HomeAssistant) -> None:
    """The progress tells that it connects, waits for data, and for the meter id."""
    result = await _async_form(hass, "serial_connection")
    with patch(
        "custom_components.amshan.config_flow.get_connection_factory",
        _meter_sending((0.2, KAIFA_SHORT), (0.6, KAIFA_LONG)),
    ):
        seen, result = await _async_progress_seen(hass, result["flow_id"], SERIAL_INPUT)

    port = {"connection": "`/dev/ttyUSB0`"}
    assert seen == [
        ("connect", port),
        ("wait_for_data", port),
        ("wait_for_meter_id", {"meter": "Kaifa"}),
    ]
    assert result["type"] is FlowResultType.CREATE_ENTRY


@pytest.mark.usefixtures("mock_meter_connection")
async def test_serial_flow_shows_a_port_url_without_its_secrets(
    hass: HomeAssistant,
) -> None:
    """The port in the progress has no key or password."""
    port = "esphome://meter.lan/?port_name=han&key=SECRET"
    result = await _async_form(hass, "serial_connection")
    with patch(
        "custom_components.amshan.config_flow.get_connection_factory",
        _fake_connection_factory(KAIFA_LONG, delay=0.05),
    ):
        seen, _ = await _async_progress_seen(
            hass, result["flow_id"], {**SERIAL_INPUT, "port": port}
        )

    assert seen
    assert all("SECRET" not in str(placeholders) for _, placeholders in seen)
    assert seen[0][1]["connection"] == (
        "`esphome://meter.lan/?port_name=han&key=REDACTED`"
    )


async def test_mqtt_flow_tells_the_topics_it_waits_on(
    hass: HomeAssistant, mqtt_mock: MqttMockHAClient
) -> None:
    """The progress of MQTT tells the topics, and there is nothing to connect to.

    It shows them as the aborts do, said to be MQTT and in backticks.
    """
    result = await _async_form(hass, "hass_mqtt_connection")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_MQTT_TOPICS: ["han/a", "han/b"]}
    )

    assert result["type"] is FlowResultType.SHOW_PROGRESS
    assert result["progress_action"] == "wait_for_data"
    assert result["description_placeholders"] == {"connection": "MQTT `han/a`, `han/b`"}
    hass.config_entries.flow.async_abort(result["flow_id"])
    await _async_wait_for_reading(hass)


async def test_closing_the_mqtt_flow_while_the_meter_is_read_unsubscribes(
    hass: HomeAssistant, mqtt_mock: MqttMockHAClient
) -> None:
    """A flow closed while it waits for MQTT data lets go of the topics."""
    result = await _async_form(hass, "hass_mqtt_connection")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_MQTT_TOPICS: ["han/a"]}
    )
    await asyncio.sleep(0.01)
    assert mqtt_mock.is_active_subscription("han/a")

    hass.config_entries.flow.async_abort(result["flow_id"])
    async with asyncio.timeout(2):
        await _async_wait_for_reading(hass)

    assert not mqtt_mock.is_active_subscription("han/a")


@pytest.mark.usefixtures("mock_meter_connection")
async def test_progress_has_a_spinner_and_no_percent(hass: HomeAssistant) -> None:
    """No progress value is sent, so the frontend shows a spinner and no percent."""
    sent = async_capture_events(hass, EVENT_DATA_ENTRY_FLOW_PROGRESS_UPDATE)
    result = await _async_form(hass, "serial_connection")
    with (
        patch(
            "custom_components.amshan.config_flow.get_connection_factory",
            _fake_connection_factory(None),
        ),
        # The waiting for data then takes 1.5 seconds, long enough for a progress
        # value sent each second to be seen
        patch("custom_components.amshan.config_flow.MAX_FRAME_WAIT_TIME", 0.25),
    ):
        result = await _async_submit(hass, result["flow_id"], SERIAL_INPUT)

    assert result["errors"] == {"base": "timeout_read_messages"}
    assert sent == []


@pytest.mark.parametrize(
    "error", [RuntimeError("Broken"), OSError(errno.EIO, "Close failed")]
)
async def test_unexpected_error_while_reading_shows_the_form(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture, error: Exception
) -> None:
    """An error not handled in the reading shows the form, and is logged."""
    result = await _async_form(hass, "serial_connection")
    with patch.object(
        ConfigFlowValidation, "async_read_meter", autospec=True, side_effect=error
    ):
        result = await _async_submit(hass, result["flow_id"], SERIAL_INPUT)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "serial_connection"
    assert result["errors"] == {"base": "unknown"}
    assert "Unexpected error when reading the meter on /dev/ttyUSB0" in caplog.text


async def test_reading_without_meter_or_error_shows_an_error(
    hass: HomeAssistant,
) -> None:
    """A reading that gives no meter shows an error, also if it set none."""
    result = await _async_form(hass, "serial_connection")
    with patch.object(
        ConfigFlowValidation, "async_read_meter", autospec=True, return_value=None
    ):
        result = await _async_submit(hass, result["flow_id"], SERIAL_INPUT)

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "unknown"}


@pytest.mark.usefixtures("mock_meter_connection")
async def test_the_meter_is_read_in_a_background_task(hass: HomeAssistant) -> None:
    """The reading is a background task, which Home Assistant stops early."""
    result = await _async_form(hass, "serial_connection")
    with patch(
        "custom_components.amshan.config_flow.get_connection_factory",
        _fake_connection_factory(KAIFA_LONG, delay=0.05),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], SERIAL_INPUT
        )
        await asyncio.sleep(0)
        assert any(
            task.get_name() == READ_METER_TASK
            for task in hass._background_tasks  # noqa: SLF001
        )
        await _async_wait_for_reading(hass)


async def test_closing_the_flow_while_the_meter_is_read_closes_the_port(
    hass: HomeAssistant,
) -> None:
    """A flow closed while it waits for the meter closes the port."""
    transport = MagicMock(spec=asyncio.Transport)
    opened = asyncio.Event()

    def get_connection_factory(
        _config: object, _queue: asyncio.Queue, *_: object
    ) -> Connect:
        async def connect() -> tuple[MagicMock, MagicMock]:
            opened.set()
            return transport, _closed_protocol()

        return connect

    result = await _async_form(hass, "serial_connection")
    with patch(
        "custom_components.amshan.config_flow.get_connection_factory",
        get_connection_factory,
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], SERIAL_INPUT
        )
        assert result["type"] is FlowResultType.SHOW_PROGRESS
        await asyncio.wait_for(opened.wait(), 1)

        hass.config_entries.flow.async_abort(result["flow_id"])

        # At once, not when the reading would have given up
        async with asyncio.timeout(2):
            await _async_wait_for_reading(hass)

    transport.close.assert_called_once()


@pytest.mark.usefixtures("mock_meter_connection")
async def test_unexpected_error_on_a_port_with_secrets_logs_no_secrets(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """An error text that may hold the key of the port URL is not logged."""
    port = "esphome://meter.lan/?port_name=han&key=SECRET"
    result = await _async_form(hass, "serial_connection")
    with patch.object(
        ConfigFlowValidation,
        "async_read_meter",
        autospec=True,
        side_effect=OSError(errno.EIO, f"Failed on {port}"),
    ):
        result = await _async_submit(
            hass, result["flow_id"], {**SERIAL_INPUT, "port": port}
        )

    assert result["errors"] == {"base": "unknown"}
    assert "Unexpected error" in caplog.text
    assert "OSError" in caplog.text
    assert "SECRET" not in caplog.text


@pytest.mark.usefixtures("mock_meter_connection")
async def test_reading_cancelled_while_the_flow_lives_shows_the_form(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A reading cancelled, as when Home Assistant stops, shows the form once."""
    tried: list[object] = []
    result = await _async_form(hass, "serial_connection")
    with patch(
        "custom_components.amshan.config_flow.get_connection_factory",
        _only_once(_fake_connection_factory(None), tried, "The meter is read again"),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], SERIAL_INPUT
        )
        await asyncio.sleep(0.01)
        flow = hass.config_entries.flow._progress[result["flow_id"]]  # noqa: SLF001
        flow.async_get_progress_task().cancel()
        result = await _async_submit(hass, result["flow_id"])

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "unknown"}
    assert "Reading the meter on /dev/ttyUSB0 was cancelled" in caplog.text


@pytest.mark.usefixtures("mock_meter_connection")
async def test_flow_closed_while_the_input_is_checked_reads_nothing(
    hass: HomeAssistant,
) -> None:
    """A flow closed while its input is checked does not read the meter after."""
    checking = asyncio.Event()
    go_on = asyncio.Event()

    async def port_by_id(_flow: object, port: str) -> str:
        checking.set()
        await go_on.wait()
        return port

    factory = MagicMock(side_effect=_fake_connection_factory(KAIFA_LONG))
    result = await _async_form(hass, "serial_connection")
    with (
        patch.object(config_flow.AmsHanConfigFlow, "_async_port_by_id", port_by_id),
        patch("custom_components.amshan.config_flow.get_connection_factory", factory),
    ):
        submit = asyncio.create_task(
            hass.config_entries.flow.async_configure(result["flow_id"], SERIAL_INPUT)
        )
        await checking.wait()
        hass.config_entries.flow.async_abort(result["flow_id"])
        go_on.set()
        with pytest.raises(UnknownFlow):
            await submit
        await _async_wait_for_reading(hass)

    factory.assert_not_called()


@pytest.mark.usefixtures("mock_meter_connection")
async def test_two_submissions_at_once_read_and_store_one_port(
    hass: HomeAssistant,
) -> None:
    """Two forms sent at once read one port, and the entry has the port read."""
    gate = asyncio.Event()

    async def port_by_id(_flow: object, port: str) -> str:
        await gate.wait()
        return port

    meter = _fake_connection_factory(KAIFA_LONG, delay=0.05)
    read: list[str] = []

    def get_connection_factory(
        config: dict, queue: asyncio.Queue, *_: object
    ) -> Connect:
        read.append(config[CONF_SERIAL_PORT])
        return meter(config, queue)

    result = await _async_form(hass, "serial_connection")
    flow_id = result["flow_id"]
    with (
        patch.object(config_flow.AmsHanConfigFlow, "_async_port_by_id", port_by_id),
        patch(
            "custom_components.amshan.config_flow.get_connection_factory",
            get_connection_factory,
        ),
    ):
        submits = [
            asyncio.create_task(
                hass.config_entries.flow.async_configure(
                    flow_id, {**SERIAL_INPUT, "port": port}
                )
            )
            for port in ("/dev/ttyUSB0", "/dev/ttyUSB1")
        ]
        await asyncio.sleep(0.01)
        gate.set()
        for submitted in await asyncio.gather(*submits):
            assert submitted["type"] is FlowResultType.SHOW_PROGRESS
        result = await _async_submit(hass, flow_id)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert len(read) == 1
    assert result["data"][CONF_CONNECTION_CONFIG][CONF_SERIAL_PORT] == read[0]


async def test_reading_closes_the_port_when_telling_the_phase_fails(
    hass: HomeAssistant,
) -> None:
    """The port is closed also when telling the phase after connecting fails."""
    transport = MagicMock(spec=asyncio.Transport)

    def get_connection_factory(
        _config: object, _queue: asyncio.Queue, *_: object
    ) -> Connect:
        async def connect() -> tuple[MagicMock, MagicMock]:
            return transport, _closed_protocol()

        return connect

    def on_phase(_phase: object) -> None:
        msg = "Broken"
        raise RuntimeError(msg)

    with (
        patch(
            "custom_components.amshan.config_flow.get_connection_factory",
            get_connection_factory,
        ),
        pytest.raises(RuntimeError, match="Broken"),
    ):
        await ConfigFlowValidation().async_read_meter(
            hass, ConnectionType.SERIAL, _serial_config("/dev/ttyUSB0"), on_phase
        )

    transport.close.assert_called_once()


@pytest.mark.parametrize("with_another_meter", [False, True])
@pytest.mark.parametrize("meter", [KAIFA_LONG, KAIFA_SHORT], ids=["with-id", "no-id"])
async def test_entry_made_on_the_port_while_the_meter_is_read_ends_the_flow(
    hass: HomeAssistant, meter: str, *, with_another_meter: bool
) -> None:
    """An entry without a meter id made on the port while it is read is kept alone.

    The abort names that entry, also when a meter with a meter id is on the port,
    and whether or not the meter read has a meter id, as when it was there before.
    """
    if with_another_meter:
        MockConfigEntry(
            domain=DOMAIN,
            version=3,
            title="Another meter",
            unique_id="another-meter",
            data={
                CONF_CONNECTION_TYPE: ConnectionType.SERIAL.value,
                CONF_CONNECTION_CONFIG: _serial_config("/dev/ttyUSB0"),
            },
        ).add_to_hass(hass)
    result = await _async_form(hass, "serial_connection")
    with patch(
        "custom_components.amshan.config_flow.get_connection_factory",
        _fake_connection_factory(meter, delay=0.05),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], SERIAL_INPUT
        )
        assert result["type"] is FlowResultType.SHOW_PROGRESS
        MockConfigEntry(
            domain=DOMAIN,
            version=3,
            title="Kaifa (serial)",
            data={
                CONF_CONNECTION_TYPE: ConnectionType.SERIAL.value,
                CONF_CONNECTION_CONFIG: _serial_config("/dev/ttyUSB0"),
            },
        ).add_to_hass(hass)
        result = await _async_submit(hass, result["flow_id"])

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "connection_in_use"
    assert result["description_placeholders"] == {
        "title": "Kaifa (serial)",
        "connection": "`/dev/ttyUSB0`",
    }


@pytest.mark.parametrize(
    ("user_input", "parity"),
    [
        ({"port": "/dev/ttyUSB0"}, "E"),
        ({"port": "/dev/ttyUSB0", "advanced": {}}, "E"),
        ({"port": "/dev/ttyUSB0", "advanced": {"parity": "n"}}, "N"),
    ],
    ids=["left-out", "empty", "only-parity"],
)
@pytest.mark.usefixtures("mock_meter_connection", "first_settings_work")
async def test_serial_flow_stores_the_defaults_of_what_was_not_entered(
    hass: HomeAssistant, user_input: dict[str, Any], parity: str
) -> None:
    """A section left out, empty or with some fields is stored with the defaults."""
    result = await _async_form(hass, "serial_connection")
    with patch(
        "custom_components.amshan.config_flow.get_connection_factory",
        _fake_connection_factory(KAIFA_LONG),
    ):
        result = await _async_submit(hass, result["flow_id"], user_input)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_CONNECTION_CONFIG] == {
        **_serial_config("/dev/ttyUSB0"),
        "parity": parity,
    }


async def test_serial_form_has_a_port_selector_and_the_advanced_settings(
    hass: HomeAssistant,
) -> None:
    """The port is chosen or entered, and the rest are in a collapsed section.

    The section has the defaults an earlier version suggested, except for the baud
    rate and parity, which are found by trying.
    """
    result = await _async_form(hass, "serial_connection")

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "serial_connection"
    assert result["errors"] == {}
    schema = result["data_schema"].schema
    assert isinstance(schema["port"], selector.SerialPortSelector)
    advanced = schema["advanced"]
    assert isinstance(advanced, section)
    assert advanced.options == {"collapsed": True}
    baudrate = advanced.schema.schema["baudrate"]
    assert baudrate.config["options"] == ["auto", "2400", "115200"]
    assert baudrate.config["custom_value"] is True
    assert result["data_schema"]({"port": "/dev/ttyUSB0", "advanced": {}}) == {
        "port": "/dev/ttyUSB0",
        "advanced": ADVANCED_DEFAULTS,
    }
    with pytest.raises(probatio.Invalid):
        result["data_schema"]({})


async def test_serial_form_opens_no_port(hass: HomeAssistant, by_id: Path) -> None:
    """Showing the form opens no port, as a port may be in use by a reader.

    An earlier version tried the ports it found in the by-id folder with Path,
    to suggest one. The folder here has a port, so that search would find it if
    it came back, and the test would fail.
    """
    (by_id / "usb-meter").symlink_to(by_id)
    with (
        patch(
            "custom_components.amshan.config_flow.Path",
            return_value=by_id,
            create=True,
        ),
        patch("serialx.serial_for_url") as serial_for_url,
    ):
        await _async_form(hass, "serial_connection")

    serial_for_url.assert_not_called()


@pytest.mark.usefixtures("mock_meter_connection")
async def test_serial_flow_stores_the_advanced_settings_as_before(
    hass: HomeAssistant,
) -> None:
    """The settings of the section are stored next to the port, as numbers.

    An entry has the same data as one set up by an earlier version.
    """
    result = await _async_form(hass, "serial_connection")
    advanced = {
        "baudrate": "115200",
        "parity": "e",
        "bytesize": "7",
        "stopbits": "1.5",
        "xonxoff": True,
        "rtscts": True,
        "dsrdtr": True,
    }
    with patch(
        "custom_components.amshan.config_flow.get_connection_factory",
        _fake_connection_factory(KAIFA_LONG),
    ):
        result = await _async_submit(
            hass, result["flow_id"], {"port": "/dev/ttyUSB0", "advanced": advanced}
        )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_CONNECTION_CONFIG] == {
        "port": "/dev/ttyUSB0",
        "baudrate": 115200,
        "parity": "E",
        "bytesize": 7,
        "stopbits": 1.5,
        "xonxoff": True,
        "rtscts": True,
        "dsrdtr": True,
    }


@pytest.mark.parametrize(
    ("baudrate", "stored"), [("9600", 9600), (" 38400 ", 38400)], ids=["", "blanks"]
)
@pytest.mark.usefixtures("mock_meter_connection", "first_settings_work")
async def test_serial_flow_takes_a_baud_rate_of_its_own(
    hass: HomeAssistant, baudrate: str, stored: int
) -> None:
    """A baud rate that is not in the list can be entered."""
    result = await _async_form(hass, "serial_connection")
    with patch(
        "custom_components.amshan.config_flow.get_connection_factory",
        _fake_connection_factory(KAIFA_LONG),
    ):
        result = await _async_submit(
            hass,
            result["flow_id"],
            {"port": "/dev/ttyUSB0", "advanced": {"baudrate": baudrate}},
        )

    assert result["data"][CONF_CONNECTION_CONFIG]["baudrate"] == stored


@pytest.mark.parametrize(
    "baudrate", ["fast", "", "2400.5", "0", "-2400", "24000000000"]
)
async def test_serial_flow_refuses_a_baud_rate_that_is_not_a_number(
    hass: HomeAssistant, baudrate: str
) -> None:
    """A baud rate that is not a whole number in range is an error of the section.

    On the section, as the form shows no error of a field inside a section. No
    port is opened.
    """
    result = await _async_form(hass, "serial_connection")
    with patch(
        "custom_components.amshan.config_flow.get_connection_factory"
    ) as get_connection_factory:
        result = await _async_submit(
            hass,
            result["flow_id"],
            {"port": "/dev/ttyUSB0", "advanced": {"baudrate": baudrate}},
        )

    assert result["errors"] == {"advanced": "voluptuous_baudrate"}
    get_connection_factory.assert_not_called()


async def test_serial_form_keeps_what_was_entered_after_an_error(
    hass: HomeAssistant,
) -> None:
    """The form shown again with an error has the port and settings entered."""
    result = await _async_form(hass, "serial_connection")
    # Not the default parity, so that the form shows what was chosen
    advanced = {**ADVANCED_DEFAULTS, "baudrate": "115200", "parity": "o"}
    with patch(
        "custom_components.amshan.config_flow.get_connection_factory",
        _fake_connection_factory(None, error=FileNotFoundError(errno.ENOENT, "Gone")),
    ):
        result = await _async_submit(
            hass, result["flow_id"], {"port": "/dev/ttyUSB7", "advanced": advanced}
        )

    assert result["errors"] == {"base": "serial_exception_errno_2"}
    assert _suggested(result, "port") == "/dev/ttyUSB7"
    assert _suggested_values(result["data_schema"].schema["advanced"].schema) == (
        advanced
    )


async def test_serial_form_shows_the_defaults_in_the_section(
    hass: HomeAssistant,
) -> None:
    """The fields of the section show their defaults, as the section has none.

    The frontend shows the default of a section before what is in its fields.
    """
    result = await _async_form(hass, "serial_connection")

    fields = probatio.to_field_list(
        result["data_schema"], custom_serializer=cv.custom_serializer
    )
    advanced = next(field for field in fields if field["name"] == "advanced")
    assert "default" not in advanced
    assert {
        field["name"]: field["default"] for field in advanced["schema"]
    } == ADVANCED_DEFAULTS


@pytest.mark.usefixtures("first_settings_work")
async def test_serial_input_without_the_section_gets_the_defaults(
    hass: HomeAssistant,
) -> None:
    """The settings are stored also when the section is not sent."""
    result = await _async_form(hass, "serial_connection")
    with patch(
        "custom_components.amshan.config_flow.get_connection_factory",
        _fake_connection_factory(KAIFA_LONG),
    ):
        result = await _async_submit(hass, result["flow_id"], {"port": "/dev/ttyUSB0"})

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_CONNECTION_CONFIG] == {
        **SERIAL_CONFIG,
        "port": "/dev/ttyUSB0",
        "parity": "E",
    }


@pytest.mark.parametrize("language", LANGUAGES)
def test_parity_description_tells_what_is_tried(language: str) -> None:
    """Each parity is named, and P1 uses none."""
    parity = _translations(language)["config"]["step"]["serial_connection"]["sections"][
        "advanced"
    ]["data_description"]["parity"]

    assert all(f"({option})" in parity for option in ("E", "N", "O"))
    assert "P1" in parity


@pytest.mark.parametrize("language", LANGUAGES)
def test_serial_form_has_texts_for_the_section_and_the_parity(language: str) -> None:
    """The section has a description, and each parity a name.

    The name and description of each field are checked for all forms together.
    """
    step = _translations(language)["config"]["step"]["serial_connection"]

    assert step["sections"]["advanced"]["description"]
    parity = _translations(language)["selector"]["parity"]["options"]
    assert sorted(parity) == ["auto", "e", "n", "o"]
    assert all(parity.values())


@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize("field", ["baudrate", "parity"])
def test_each_option_of_the_form_has_a_text(language: str, field: str) -> None:
    """The options of the field in the form are the keys of their texts."""
    section = config_flow.SERIAL_SCHEMA.schema[
        next(k for k in config_flow.SERIAL_SCHEMA.schema if k == "advanced")
    ]
    selector = next(v for k, v in section.schema.schema.items() if k == field)

    texts = _translations(language)["selector"][field]["options"]
    assert sorted(selector.config["options"]) == sorted(texts)


@pytest.mark.parametrize("language", LANGUAGES)
def test_options_of_the_selectors_have_keys_that_hassfest_takes(language: str) -> None:
    """The key of an option is lower case, as hassfest checks.

    Hassfest refuses the translations otherwise: «Invalid translation key 'N',
    need to be [a-z0-9-_]+ and cannot start or end with a hyphen or underscore».
    """
    selectors = _translations(language)["selector"]

    keys = [key for s in selectors.values() for key in s.get("options", {})]
    assert keys
    assert all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-_]*[a-z0-9])?", key) for key in keys)


@pytest.mark.usefixtures("mock_meter_connection")
async def test_serial_flow_creates_entry(hass: HomeAssistant) -> None:
    """A serial port that receives a meter frame creates an entry.

    The byte size and stop bits come from the form as text, and are stored as numbers.
    """
    result = await _async_serial_flow_with_meter(hass, KAIFA_LONG)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Kaifa MA304H3E (serial)"
    assert result["data"] == {
        "device": "/dev/ttyUSB0",
        CONF_CONNECTION_TYPE: ConnectionType.SERIAL.value,
        CONF_CONNECTION_CONFIG: _serial_config("/dev/ttyUSB0"),
        CONF_METER_INFO: KAIFA_METER_INFO,
    }
    assert result["result"].unique_id == "kaifa-ma304h3e-7359992890941742"


@pytest.mark.usefixtures("mock_meter_connection")
async def test_network_flow_skips_data_without_the_manufacturer(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Data that decodes without the manufacturer is passed over for the next."""
    decoded = autodecoder.AutoDecoder().decode_message(read_hdlc_fixture(KAIFA_LONG))
    caplog.set_level(logging.DEBUG, logger="custom_components.amshan.config_flow")
    with patch.object(
        autodecoder.AutoDecoder,
        "decode_message",
        side_effect=[{"active_power_import": 1000}, decoded],
    ) as decode:
        result = await _async_network_flow(hass, [KAIFA_LONG, KAIFA_LONG])

    assert decode.call_count == 2
    assert "Decoded measure data is missing required info" in caplog.text
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == "kaifa-ma304h3e-7359992890941742"


@pytest.mark.usefixtures("mock_meter_connection")
async def test_network_flow_shows_an_unexpected_error_while_reading(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """An unexpected error while reading the meter is shown in the form and logged."""
    with patch.object(
        autodecoder.AutoDecoder,
        "decode_message",
        side_effect=RuntimeError("unexpected"),
    ):
        result = await _async_network_flow(hass, KAIFA_LONG)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "network_connection"
    assert result["errors"] == {"base": "unknown"}
    [record] = [r for r in caplog.records if r.exc_info]
    assert record.levelno == logging.ERROR
    assert isinstance(record.exc_info[1], RuntimeError)


@pytest.mark.usefixtures("skip_entry_setup")
async def test_mqtt_flow_shows_an_unexpected_error_while_reading(
    hass: HomeAssistant, mqtt_mock: MqttMockHAClient, caplog: pytest.LogCaptureFixture
) -> None:
    """An unexpected error while reading MQTT is shown in the form and logged.

    The topic is unsubscribed, so that no subscription is left behind.
    """
    with patch.object(
        autodecoder.AutoDecoder,
        "decode_message",
        side_effect=RuntimeError("unexpected"),
    ):
        result = await _async_mqtt_flow_receiving(
            hass, mqtt_mock, "han/meter", read_fixture_bytes(KAIFA_LONG)
        )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "hass_mqtt_connection"
    assert result["errors"] == {"base": "unknown"}
    [record] = [r for r in caplog.records if r.exc_info]
    assert record.levelno == logging.ERROR
    assert isinstance(record.exc_info[1], RuntimeError)
    assert not mqtt_mock.is_active_subscription("han/meter")


@pytest.mark.usefixtures("mqtt_mock")
async def test_mqtt_flow_without_messages_times_out(hass: HomeAssistant) -> None:
    """MQTT topics without meter messages show an error after waiting."""
    with patch("custom_components.amshan.config_flow.MAX_FRAME_WAIT_TIME", 0.01):
        result = await _async_mqtt_flow(hass, ["han/meter"])

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "timeout_read_messages"}


@pytest.mark.parametrize(
    "topics", [[], [""], [" ", " , ,"]], ids=["none", "empty", "blank"]
)
async def test_mqtt_flow_rejects_no_topic(
    hass: HomeAssistant, topics: list[str]
) -> None:
    """Input without a topic is shown as an error on the topic field."""
    result = await _async_mqtt_flow(hass, topics)

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"mqtt_topics": "voluptuous_mqtt_topics"}


@pytest.mark.usefixtures("mock_meter_connection")
async def test_network_flow_without_meter_id_on_a_connection_in_use(
    hass: HomeAssistant,
) -> None:
    """A meter without a meter id is not added again on the same host and port."""
    MockConfigEntry(domain=DOMAIN, version=3, data=tcp_data()).add_to_hass(hass)

    with patch("custom_components.amshan.config_flow.MAX_FRAME_WAIT_TIME", 0.01):
        result = await _async_network_flow(hass, KAIFA_SHORT)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "connection_in_use"


@pytest.mark.usefixtures("mock_meter_connection")
async def test_serial_flow_without_meter_id_on_a_port_in_use(
    hass: HomeAssistant,
) -> None:
    """A meter without a meter id is not added again on the same serial port.

    The other serial settings do not matter: the port is the meter.
    """
    MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data={
            CONF_CONNECTION_TYPE: ConnectionType.SERIAL.value,
            CONF_CONNECTION_CONFIG: {
                **_serial_config("/dev/ttyUSB0"),
                "baudrate": 9600,
            },
        },
    ).add_to_hass(hass)

    with patch("custom_components.amshan.config_flow.MAX_FRAME_WAIT_TIME", 0.01):
        result = await _async_serial_flow_with_meter(hass, KAIFA_SHORT)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "connection_in_use"


@pytest.mark.usefixtures("skip_entry_setup")
async def test_mqtt_flow_without_meter_id_on_topics_in_use(
    hass: HomeAssistant, mqtt_mock: MqttMockHAClient
) -> None:
    """A meter without a meter id is not added again on the same MQTT topics."""
    MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data={
            CONF_CONNECTION_TYPE: ConnectionType.MQTT.value,
            CONF_CONNECTION_CONFIG: {CONF_MQTT_TOPICS: "han/meter"},
        },
    ).add_to_hass(hass)

    with patch("custom_components.amshan.config_flow.MAX_FRAME_WAIT_TIME", 0.01):
        result = await _async_mqtt_flow_receiving(
            hass, mqtt_mock, "han/meter", read_fixture_bytes(KAIFA_SHORT)
        )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "connection_in_use"


@pytest.mark.usefixtures("mock_meter_connection")
async def test_network_flow_without_meter_id_on_a_connection_of_a_meter_with_id(
    hass: HomeAssistant,
) -> None:
    """A meter without a meter id is not added where a meter with one is set up.

    It may be that meter, whose list with the meter id did not come in time. The
    port of the stored entry is text, as in entries from older versions.
    """
    data = tcp_data()
    data[CONF_CONNECTION_CONFIG]["port"] = "3001"
    MockConfigEntry(
        domain=DOMAIN,
        version=3,
        title="Kaifa MA304H3E (network)",
        data=data,
        unique_id="another-meter",
    ).add_to_hass(hass)

    with patch("custom_components.amshan.config_flow.MAX_FRAME_WAIT_TIME", 0.01):
        result = await _async_network_flow(hass, KAIFA_SHORT)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "meter_needs_own_connection"
    assert result["description_placeholders"] == {
        "title": "Kaifa MA304H3E (network)",
        "connection": "`192.0.2.10:3001`",
    }


@pytest.mark.usefixtures("mock_meter_connection")
async def test_network_flow_without_meter_id_with_other_connection_types_in_use(
    hass: HomeAssistant,
) -> None:
    """Entries of other connection types on other connections stop no setup."""
    MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data={
            CONF_CONNECTION_TYPE: ConnectionType.MQTT.value,
            CONF_CONNECTION_CONFIG: {CONF_MQTT_TOPICS: "han/meter"},
        },
    ).add_to_hass(hass)
    MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data={
            CONF_CONNECTION_TYPE: ConnectionType.SERIAL.value,
            CONF_CONNECTION_CONFIG: _serial_config("/dev/ttyUSB0"),
        },
    ).add_to_hass(hass)

    with patch("custom_components.amshan.config_flow.MAX_FRAME_WAIT_TIME", 0.01):
        result = await _async_network_flow(hass, KAIFA_SHORT)

    assert result["type"] is FlowResultType.CREATE_ENTRY


@pytest.mark.usefixtures("mock_meter_connection")
@pytest.mark.parametrize(
    "port",
    [
        "socket://192.0.2.10:3001",
        "tcp://192.0.2.10:3001",
        "rfc2217://192.0.2.10:3001",
    ],
)
async def test_network_flow_without_meter_id_on_a_serial_url_to_the_same_host(
    hass: HomeAssistant, port: str
) -> None:
    """A meter without a meter id is not added on a host and port in use.

    The entry in use is a serial port given as a URL to the same host and port,
    as a server such as ser2net takes only one client.
    """
    MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data={
            CONF_CONNECTION_TYPE: ConnectionType.SERIAL.value,
            CONF_CONNECTION_CONFIG: _serial_config(port),
        },
    ).add_to_hass(hass)

    with patch("custom_components.amshan.config_flow.MAX_FRAME_WAIT_TIME", 0.01):
        result = await _async_network_flow(hass, KAIFA_SHORT)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "connection_in_use"


@pytest.mark.usefixtures("mock_meter_connection")
async def test_serial_flow_without_meter_id_on_a_network_connection_in_use(
    hass: HomeAssistant,
) -> None:
    """A serial port URL to a host and port in use as a network entry is in use."""
    MockConfigEntry(domain=DOMAIN, version=3, data=tcp_data()).add_to_hass(hass)

    with patch("custom_components.amshan.config_flow.MAX_FRAME_WAIT_TIME", 0.01):
        result = await _async_serial_flow_with_meter(
            hass, KAIFA_SHORT, port="socket://192.0.2.10:3001"
        )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "connection_in_use"


@pytest.mark.usefixtures("mock_meter_connection")
async def test_network_flow_shows_a_timeout_error_of_the_decoder_as_unexpected(
    hass: HomeAssistant,
) -> None:
    """A TimeoutError raised while decoding is an unexpected error, not no data."""
    with patch.object(
        autodecoder.AutoDecoder, "decode_message", side_effect=TimeoutError
    ):
        result = await _async_network_flow(hass, KAIFA_LONG)

    assert result["errors"] == {"base": "unknown"}


@pytest.mark.usefixtures("mock_meter_connection")
@pytest.mark.parametrize(
    "data",
    [
        tcp_data(),
        {
            CONF_CONNECTION_TYPE: ConnectionType.SERIAL.value,
            CONF_CONNECTION_CONFIG: _serial_config("socket://192.0.2.10:3001"),
        },
    ],
    ids=["network", "serial-url"],
)
async def test_network_flow_on_a_connection_of_a_meter_without_id_does_not_connect(
    hass: HomeAssistant, data: dict[str, Any]
) -> None:
    """A connection used by a meter without a meter id is not tried again.

    That meter has the connection to itself, whatever meter would be read. A try
    could take the connection from the entry, as ser2net takes one client by
    default, or end it with kickolduser.
    """
    MockConfigEntry(domain=DOMAIN, version=3, data=data).add_to_hass(hass)

    with patch.object(
        ConfigFlowValidation, "async_read_meter", autospec=True
    ) as validate:
        result = await _async_network_flow(hass, KAIFA_LONG)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "connection_in_use"
    validate.assert_not_called()


@pytest.mark.usefixtures("mock_meter_connection")
async def test_network_flow_can_be_tried_again_after_an_unexpected_error(
    hass: HomeAssistant,
) -> None:
    """After an unexpected error while reading, the same form can be sent again."""
    result = await _async_form(hass, "network_connection")
    for fail in (True, False):
        with (
            patch(
                "custom_components.amshan.config_flow.get_connection_factory",
                _fake_connection_factory(KAIFA_LONG),
            ),
            patch.object(
                autodecoder.AutoDecoder,
                "decode_message",
                side_effect=RuntimeError("unexpected"),
            )
            if fail
            else nullcontext(),
        ):
            result = await _async_submit(
                hass, result["flow_id"], tcp_data()[CONF_CONNECTION_CONFIG]
            )
        if fail:
            assert result["errors"] == {"base": "unknown"}

    assert result["type"] is FlowResultType.CREATE_ENTRY


@pytest.mark.usefixtures("mock_meter_connection")
@pytest.mark.parametrize(
    ("unique_id", "expected"),
    [
        ("another-meter", FlowResultType.CREATE_ENTRY),
        (None, FlowResultType.ABORT),
    ],
    ids=["of-a-meter-with-id", "of-a-meter-without-id"],
)
async def test_serial_flow_with_meter_id_on_a_network_connection_in_use(
    hass: HomeAssistant,
    unique_id: str | None,
    expected: FlowResultType,
) -> None:
    """A meter with a meter id may share a host and port with another meter.

    But not with a meter without one, which may be this meter.
    """
    MockConfigEntry(
        domain=DOMAIN, version=3, data=tcp_data(), unique_id=unique_id
    ).add_to_hass(hass)

    result = await _async_serial_flow_with_meter(
        hass, KAIFA_LONG, port="socket://192.0.2.10:3001"
    )

    assert result["type"] is expected
    if expected is FlowResultType.ABORT:
        assert result["reason"] == "connection_in_use"


@pytest.mark.usefixtures("mock_meter_connection")
async def test_serial_flow_without_meter_id_on_a_network_connection_by_ipv6(
    hass: HomeAssistant,
) -> None:
    """An IPv6 address in a serial port URL is the address of a network entry."""
    data = tcp_data()
    data[CONF_CONNECTION_CONFIG][CONF_TCP_HOST] = "2001:db8::1"
    MockConfigEntry(domain=DOMAIN, version=3, data=data).add_to_hass(hass)

    with patch("custom_components.amshan.config_flow.MAX_FRAME_WAIT_TIME", 0.01):
        result = await _async_serial_flow_with_meter(
            hass, KAIFA_SHORT, port="socket://[2001:DB8:0::1]:3001"
        )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "connection_in_use"


@pytest.mark.usefixtures("mock_meter_connection")
@pytest.mark.parametrize(
    "data",
    [
        {},
        {CONF_TCP_HOST: "192.0.2.10", CONF_TCP_PORT: 3001},
        {**tcp_data(), CONF_CONNECTION_TYPE: "unknown"},
        {CONF_CONNECTION_TYPE: ConnectionType.NETWORK.value},
        {
            CONF_CONNECTION_TYPE: ConnectionType.NETWORK.value,
            CONF_CONNECTION_CONFIG: None,
        },
        {
            CONF_CONNECTION_TYPE: ConnectionType.NETWORK.value,
            CONF_CONNECTION_CONFIG: {CONF_TCP_HOST: "192.0.2.10", CONF_TCP_PORT: None},
        },
        {
            CONF_CONNECTION_TYPE: ConnectionType.SERIAL.value,
            CONF_CONNECTION_CONFIG: {CONF_SERIAL_PORT: None},
        },
    ],
    ids=[
        "no-data",
        "flat-data",
        "unknown-type",
        "no-connection",
        "connection-none",
        "port-none",
        "serial-port-none",
    ],
)
async def test_network_flow_without_meter_id_passes_over_entries_it_cannot_read(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture, data: dict[str, Any]
) -> None:
    """An entry whose connection cannot be read does not stop a setup."""
    caplog.set_level(logging.DEBUG, logger="custom_components.amshan.config_flow")
    MockConfigEntry(domain=DOMAIN, version=3, data=data).add_to_hass(hass)

    with patch("custom_components.amshan.config_flow.MAX_FRAME_WAIT_TIME", 0.01):
        result = await _async_network_flow(hass, KAIFA_SHORT)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert "has no connection that can be read" in caplog.text


@pytest.mark.parametrize(
    ("port", "host"),
    [
        ("socket://192.0.2.10:3001", "192.0.2.10"),
        ("tcp://192.0.2.10:3001", "192.0.2.10"),
        ("rfc2217://192.0.2.10:3001", "192.0.2.10"),
        ("socket://Meter.Local:3001", "meter.local"),
        ("socket://[2001:db8::1]:3001", "2001:DB8:0:0:0:0:0:1"),
        ("rfc2217://user:password@192.0.2.10:3001?logging=debug", "192.0.2.10"),
        (" socket://192.0.2.10:3001 ", "192.0.2.10"),
    ],
    ids=[
        "socket",
        "tcp",
        "rfc2217",
        "host-in-other-case",
        "ipv6-in-another-form",
        "with-user-and-options",
        "with-blanks",
    ],
)
def test_connection_key_of_a_serial_url_is_that_of_its_host_and_port(
    port: str, host: str
) -> None:
    """A serial port URL to a host and port over TCP is that network connection."""
    assert _connection_key(
        ConnectionType.SERIAL, {CONF_SERIAL_PORT: port}
    ) == _connection_key(
        ConnectionType.NETWORK, {CONF_TCP_HOST: host, CONF_TCP_PORT: 3001}
    )


@pytest.mark.parametrize(
    "port",
    [
        "socket://192.0.2.10:3002",
        "esphome://192.0.2.10:3001/?port_name=HAN",
        "socket://192.0.2.10",
        "socket://192.0.2.10:notaport",
        "socket://192.0.2.10:99999",
        "socket://:3001",
        "socket://[2001:db8::1:3001",
        "/dev/ttyUSB0",
    ],
    ids=[
        "other-port",
        "esphome",
        "without-port",
        "invalid-port",
        "port-out-of-range",
        "without-host",
        "unclosed-ipv6",
        "local-port",
    ],
)
def test_connection_key_of_another_serial_port_is_not_that_of_the_host(
    port: str,
) -> None:
    """Another port, ESPHome, a URL without a host or valid port, and a local port.

    These are other connections. ESPHome's API port is not the serial port, and
    a URL that cannot be read cannot be compared.
    """
    assert _connection_key(
        ConnectionType.SERIAL, {CONF_SERIAL_PORT: port}
    ) != _connection_key(
        ConnectionType.NETWORK, {CONF_TCP_HOST: "192.0.2.10", CONF_TCP_PORT: 3001}
    )


@pytest.mark.parametrize(
    ("connection_type", "stored", "entered"),
    [
        (
            ConnectionType.NETWORK,
            {CONF_TCP_HOST: "Meter.Local", CONF_TCP_PORT: "3001"},
            {CONF_TCP_HOST: "meter.local", CONF_TCP_PORT: 3001},
        ),
        (
            ConnectionType.MQTT,
            {CONF_MQTT_TOPICS: "han/a,han/b"},
            {CONF_MQTT_TOPICS: " han/b , han/a"},
        ),
        (
            # Stored before the setup removed the blanks around the port
            ConnectionType.SERIAL,
            {CONF_SERIAL_PORT: " /dev/ttyUSB0 "},
            {CONF_SERIAL_PORT: "/dev/ttyUSB0"},
        ),
    ],
    ids=["host-in-other-case", "topics-in-other-order", "port-with-blanks"],
)
def test_connection_key_is_the_same_for_the_same_connection(
    connection_type: ConnectionType,
    stored: dict[str, Any],
    entered: dict[str, Any],
) -> None:
    """A host name in other case, or the topics in another order, is the same."""
    assert _connection_key(connection_type, stored) == _connection_key(
        connection_type, entered
    )


def test_connection_key_is_the_same_for_an_ip_address_in_another_form() -> None:
    """An IPv6 address with its zeros written out is the same address."""
    assert _connection_key(
        ConnectionType.NETWORK, {CONF_TCP_HOST: "2001:DB8::1", CONF_TCP_PORT: 3001}
    ) == _connection_key(
        ConnectionType.NETWORK,
        {CONF_TCP_HOST: "2001:0db8:0:0:0:0:0:1", CONF_TCP_PORT: 3001},
    )


def test_connection_key_for_topics_that_overlap_is_another() -> None:
    """Topics that overlap, such as a wildcard, are another connection.

    Both may get the data of one meter, but they may also get the data of
    several, so they are not taken as the same.
    """
    assert _connection_key(
        ConnectionType.MQTT, {CONF_MQTT_TOPICS: "han/a"}
    ) != _connection_key(ConnectionType.MQTT, {CONF_MQTT_TOPICS: "han/+"})


@pytest.mark.usefixtures("mock_meter_connection")
async def test_network_flow_with_meter_id_on_a_connection_of_a_meter_without_id(
    hass: HomeAssistant,
) -> None:
    """A meter with a meter id is not added where a meter without one is set up.

    It may be that meter, whose list with the meter id did not come in time when it
    was set up.
    """
    MockConfigEntry(
        domain=DOMAIN, version=3, title="Kaifa (network)", data=tcp_data()
    ).add_to_hass(hass)

    result = await _async_network_flow(hass, KAIFA_LONG)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "connection_in_use"
    assert result["description_placeholders"] == {
        "title": "Kaifa (network)",
        "connection": "`192.0.2.10:3001`",
    }


@pytest.mark.usefixtures("mock_meter_connection")
async def test_network_flow_with_meter_id_on_a_connection_in_use(
    hass: HomeAssistant,
) -> None:
    """A meter with its own meter id is added also on a connection in use.

    One connection or MQTT topic can carry the data of several meters, each set up
    once by its meter id.
    """
    MockConfigEntry(
        domain=DOMAIN, version=3, data=tcp_data(), unique_id="another-meter"
    ).add_to_hass(hass)

    result = await _async_network_flow(hass, KAIFA_LONG)

    assert result["type"] is FlowResultType.CREATE_ENTRY


@pytest.mark.usefixtures("mock_meter_connection")
async def test_network_flow_without_meter_id_on_another_port(
    hass: HomeAssistant,
) -> None:
    """A meter without a meter id is added on another port of the same host."""
    data = tcp_data()
    data[CONF_CONNECTION_CONFIG]["port"] = 3002
    MockConfigEntry(domain=DOMAIN, version=3, data=data).add_to_hass(hass)

    with patch("custom_components.amshan.config_flow.MAX_FRAME_WAIT_TIME", 0.01):
        result = await _async_network_flow(hass, KAIFA_SHORT)

    assert result["type"] is FlowResultType.CREATE_ENTRY


BY_ID = "/dev/serial/by-id/usb-FTDI_FT232R_USB_UART_A10K1234-if00-port0"


def _by_id_of_usb0(dev_path: str) -> str:
    """Stand in for usb.get_serial_by_id with a by-id link to /dev/ttyUSB0 only."""
    return BY_ID if dev_path == "/dev/ttyUSB0" else dev_path


@pytest.mark.usefixtures("mock_meter_connection")
async def test_serial_flow_stores_a_typed_port_by_id(
    hass: HomeAssistant,
) -> None:
    """A port typed as /dev/ttyUSB0 is stored by the link that does not change.

    The number of a USB adapter can change when it is plugged in again or the
    host starts, and the by-id link follows the adapter.
    """
    with patch(
        "homeassistant.components.usb.get_serial_by_id", side_effect=_by_id_of_usb0
    ):
        result = await _async_serial_flow_with_meter(hass, KAIFA_LONG)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_CONNECTION_CONFIG]["port"] == BY_ID


@pytest.mark.usefixtures("mock_meter_connection")
async def test_serial_flow_stores_a_typed_port_without_a_link_as_typed(
    hass: HomeAssistant,
) -> None:
    """A port with no by-id link, as in a container without it, is kept."""
    with patch(
        "homeassistant.components.usb.get_serial_by_id", side_effect=_by_id_of_usb0
    ):
        result = await _async_serial_flow_with_meter(
            hass, KAIFA_LONG, port="/dev/ttyAMA0"
        )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_CONNECTION_CONFIG]["port"] == "/dev/ttyAMA0"


@pytest.mark.usefixtures("mock_meter_connection")
async def test_serial_flow_looks_up_no_link_for_a_url(
    hass: HomeAssistant,
) -> None:
    """A serial port URL is no device file, so no link is looked up."""
    with patch("homeassistant.components.usb.get_serial_by_id") as get_serial_by_id:
        result = await _async_serial_flow_with_meter(
            hass, KAIFA_LONG, port="rfc2217://192.0.2.10:2217"
        )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_CONNECTION_CONFIG]["port"] == "rfc2217://192.0.2.10:2217"
    get_serial_by_id.assert_not_called()


@pytest.mark.usefixtures("mock_meter_connection")
async def test_serial_flow_with_a_typed_port_in_use_by_id(
    hass: HomeAssistant,
) -> None:
    """A typed port is compared by its link with the ports in use.

    The earlier entry has no unique id, so its port is its own whatever meter is
    read.
    """
    MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data={
            CONF_CONNECTION_TYPE: ConnectionType.SERIAL.value,
            CONF_CONNECTION_CONFIG: _serial_config(BY_ID),
        },
    ).add_to_hass(hass)

    with patch(
        "homeassistant.components.usb.get_serial_by_id", side_effect=_by_id_of_usb0
    ):
        result = await _async_serial_flow_with_meter(hass, KAIFA_LONG)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "connection_in_use"


def _old_serial_entry(hass: HomeAssistant, port: str) -> None:
    """Add an entry without a unique id, so its port is its own."""
    MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data={
            CONF_CONNECTION_TYPE: ConnectionType.SERIAL.value,
            CONF_CONNECTION_CONFIG: _serial_config(port),
        },
    ).add_to_hass(hass)


def _usb0_links() -> AbstractContextManager[Any]:
    """Patch a host where BY_ID is a link to /dev/ttyUSB0."""
    realpath = os.path.realpath

    def _realpath(path: Any, *args: Any, **kwargs: Any) -> Any:
        return "/dev/ttyUSB0" if path == BY_ID else realpath(path, *args, **kwargs)

    stack = ExitStack()
    stack.enter_context(
        patch(
            "homeassistant.components.usb.get_serial_by_id",
            side_effect=_by_id_of_usb0,
        )
    )
    stack.enter_context(patch("os.path.realpath", side_effect=_realpath))
    return stack


@pytest.mark.usefixtures("mock_meter_connection")
@pytest.mark.parametrize(
    ("stored", "entered"),
    [("/dev/ttyUSB0", "/dev/ttyUSB0"), ("/dev/ttyUSB0", BY_ID)],
    ids=["typed", "chosen-by-id"],
)
async def test_serial_flow_on_a_port_stored_before_by_id(
    hass: HomeAssistant, stored: str, entered: str
) -> None:
    """An entry stored as /dev/ttyUSB0 has the port its by-id link leads to.

    Entries stored before ports were stored by id have the device file. The
    port is compared by the device file it leads to, typed or chosen in the list,
    before it is tried, as the earlier entry may have it open.
    """
    _old_serial_entry(hass, stored)

    with _usb0_links():
        result = await _async_serial_flow(
            hass, AssertionError("The port is tried"), port=entered
        )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "connection_in_use"
    # Where the entry is set up, not what was entered now
    assert result["description_placeholders"]["connection"] == f"`{stored}`"


@pytest.mark.usefixtures("mock_meter_connection")
async def test_serial_flow_on_another_port_than_one_stored_before_by_id(
    hass: HomeAssistant,
) -> None:
    """An entry on another device file stops no setup."""
    _old_serial_entry(hass, "/dev/ttyUSB1")

    with _usb0_links():
        result = await _async_serial_flow_with_meter(hass, KAIFA_SHORT)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_CONNECTION_CONFIG]["port"] == BY_ID


@pytest.mark.usefixtures("mock_meter_connection")
@pytest.mark.parametrize(
    "error",
    [
        PermissionError(errno.EACCES, "Permission denied"),
        # The folder is removed with the last adapter, between the check and the read
        FileNotFoundError(errno.ENOENT, "No such file or directory"),
    ],
    ids=["no-access", "folder-gone"],
)
async def test_serial_flow_stores_the_port_as_typed_when_no_link_can_be_read(
    hass: HomeAssistant, error: OSError
) -> None:
    """A by-id folder that cannot be read leaves the port as it was typed."""
    with patch("homeassistant.components.usb.get_serial_by_id", side_effect=error):
        result = await _async_serial_flow_with_meter(hass, KAIFA_LONG)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_CONNECTION_CONFIG]["port"] == "/dev/ttyUSB0"


@pytest.mark.usefixtures("mock_meter_connection")
async def test_serial_flow_stores_a_port_with_blanks_by_id(
    hass: HomeAssistant,
) -> None:
    """The blanks are removed before the link is looked up."""
    with patch(
        "homeassistant.components.usb.get_serial_by_id", side_effect=_by_id_of_usb0
    ):
        result = await _async_serial_flow_with_meter(
            hass, KAIFA_LONG, port=" /dev/ttyUSB0\t"
        )

    assert result["data"][CONF_CONNECTION_CONFIG]["port"] == BY_ID


def test_get_serial_by_id_is_a_function_that_keeps_a_port_without_a_link(
    tmp_path: Path,
) -> None:
    """The function of usb the flow calls in the executor, as the tests patch it."""
    port = str(tmp_path / "ttyUSB0")

    assert not inspect.iscoroutinefunction(real_get_serial_by_id)
    assert real_get_serial_by_id(port) == port


async def _async_forms(hass: HomeAssistant) -> dict[tuple[str, str], probatio.Schema]:
    """Return the schema of each form of the config and options flows."""
    forms = {}
    for step in ("serial_connection", "network_connection", "hass_mqtt_connection"):
        result = await _async_form(hass, step)
        assert result["step_id"] == step
        forms["config", step] = result["data_schema"]

    entry = MockConfigEntry(domain=DOMAIN, version=3, data=tcp_data())
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    forms["options", result["step_id"]] = result["data_schema"]
    return forms


# Fields of the serial form whose value tells all there is, by step and section.
# The description of the section says what the defaults are chosen for.
FIELDS_WITHOUT_DESCRIPTION = {
    ("config", "serial_connection", "advanced"): {
        "bytesize",
        "stopbits",
        "xonxoff",
        "rtscts",
        "dsrdtr",
    },
}


@pytest.mark.usefixtures("mqtt_mock")
async def test_every_field_of_the_forms_has_a_name_and_a_description(
    hass: HomeAssistant,
) -> None:
    """Each field, also in a section, has a name and a description in each language.

    The fields are taken from the forms, so a new field without texts is found. The
    fields in FIELDS_WITHOUT_DESCRIPTION have a name and no description.
    """
    forms = await _async_forms(hass)

    missing = []
    for language in LANGUAGES:
        translations = _translations(language)
        for (flow, step), schema in forms.items():
            texts = translations[flow]["step"][step]
            for key, value in schema.schema.items():
                if isinstance(value, section):
                    in_section = texts.get("sections", {}).get(str(key), {})
                    if not in_section.get("name"):
                        missing.append(f"{language} {flow} {step} {key}: name")
                    fields = [(in_section, str(k)) for k in value.schema.schema]
                    without = FIELDS_WITHOUT_DESCRIPTION.get((flow, step, str(key)))
                else:
                    fields = [(texts, str(key))]
                    without = None
                for where, field in fields:
                    if not where.get("data", {}).get(field):
                        missing.append(f"{language} {flow} {step} {field}: data")
                    descriptions = where.get("data_description", {})
                    if without and field in without:
                        if field in descriptions:
                            missing.append(
                                f"{language} {flow} {step} {field}: has a description"
                            )
                    elif not descriptions.get(field):
                        missing.append(
                            f"{language} {flow} {step} {field}: data_description"
                        )

    assert not missing


def test_each_phase_of_the_progress_has_a_text_with_its_placeholders() -> None:
    """Each language has a text for each phase, with the placeholders it is given."""
    phases = [
        config_flow.ConfigFlowValidation.first_phase(
            ConnectionType.SERIAL, {CONF_SERIAL_PORT: "/dev/ttyUSB0"}
        ),
        config_flow.ConfigFlowValidation.first_phase(
            ConnectionType.MQTT, {CONF_MQTT_TOPICS: "han/a"}
        ),
        config_flow._wait_for_data("/dev/ttyUSB0"),  # noqa: SLF001
        config_flow._wait_for_meter_id("Kaifa"),  # noqa: SLF001
    ]

    wrong = []
    for language in LANGUAGES:
        texts = _translations(language)["config"]["progress"]
        for phase in phases:
            text = texts.get(phase.action, "")
            if set(re.findall(r"{(\w+)}", text)) != set(phase.placeholders):
                wrong.append(f"{language} {phase.action}: {text!r}")

    assert not wrong


def test_reading_the_meter_has_a_title_in_each_language() -> None:
    """The progress step has a title of its own, not only the integration's name."""
    missing = [
        language
        for language in LANGUAGES
        if not _translations(language)["config"]["step"]
        .get("read_meter", {})
        .get("title")
    ]

    assert not missing


def test_bit_fields_have_norwegian_names() -> None:
    """Data bits and stop bits have Norwegian plurals in Bokmål."""
    names = _translations("nb")["config"]["step"]["serial_connection"]["sections"][
        "advanced"
    ]["data"]

    assert (names["bytesize"], names["stopbits"]) == ("Databiter", "Stoppbiter")


@pytest.mark.parametrize("language", LANGUAGES)
def test_serial_port_description_tells_of_esphome_and_the_urls(language: str) -> None:
    """The list also has ESPHome devices, and a port can be a device or a URL."""
    port = _translations(language)["config"]["step"]["serial_connection"][
        "data_description"
    ]["port"]

    assert "ESPHome" in port
    assert "/dev/ttyUSB0" in port
    assert "socket://" in port
    assert "rfc2217://" in port


@pytest.mark.parametrize(
    ("port", "shown"),
    [
        (
            "esphome://192.0.2.20:6053/?port_name=han&key=SECRET",
            "`esphome://192.0.2.20:6053/",
        ),
        ("rfc2217://user:SECRET@192.0.2.20:3001", "`rfc2217://"),
    ],
    ids=["key", "password"],
)
@pytest.mark.usefixtures("mock_meter_connection")
async def test_abort_for_the_same_meter_names_its_entry_and_connection(
    hass: HomeAssistant, port: str, shown: str
) -> None:
    """The abort tells where the meter is set up, without the secrets of the URL."""
    MockConfigEntry(
        domain=DOMAIN,
        version=3,
        title="Kaifa MA304H3E (serial)",
        unique_id="kaifa-ma304h3e-7359992890941742",
        data={
            CONF_CONNECTION_TYPE: ConnectionType.SERIAL.value,
            CONF_CONNECTION_CONFIG: _serial_config(port),
        },
    ).add_to_hass(hass)

    result = await _async_network_flow(hass, KAIFA_LONG)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    placeholders = result["description_placeholders"]
    assert placeholders["title"] == "Kaifa MA304H3E (serial)"
    assert placeholders["connection"].startswith(shown)
    assert placeholders["connection"].endswith("`")
    assert "SECRET" not in placeholders["connection"]


@pytest.mark.parametrize(
    ("topics", "shown"),
    [
        ("han/meter", "MQTT `han/meter`"),
        ("han/meter,han/other", "MQTT `han/meter`, `han/other`"),
    ],
    ids=["one", "two"],
)
@pytest.mark.usefixtures("skip_entry_setup")
async def test_abort_for_topics_in_use_names_the_topics(
    hass: HomeAssistant,
    mqtt_mock: MqttMockHAClient,
    topics: str,
    shown: str,
) -> None:
    """The connection of an MQTT entry is its topics, said to be MQTT.

    MQTT is the same word in each language, so it can be in the placeholder.
    """
    MockConfigEntry(
        domain=DOMAIN,
        version=3,
        title="Kaifa (mqtt)",
        data={
            CONF_CONNECTION_TYPE: ConnectionType.MQTT.value,
            CONF_CONNECTION_CONFIG: {CONF_MQTT_TOPICS: topics},
        },
    ).add_to_hass(hass)

    result = await _async_mqtt_flow(hass, topics.split(","))

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "connection_in_use"
    assert result["description_placeholders"] == {
        "title": "Kaifa (mqtt)",
        "connection": shown,
    }


ABORT_REASONS = (
    config_flow.ABORT_ALREADY_CONFIGURED,
    config_flow.ABORT_CONNECTION_IN_USE,
    config_flow.ABORT_METER_NEEDS_OWN_CONNECTION,
)


@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize("reason", ABORT_REASONS)
def test_each_abort_has_a_text_with_the_entry_and_its_connection(
    language: str, reason: str
) -> None:
    """Each language has a text for each abort, with the title and connection.

    The connection comes in backticks, as the frontend shows the abort as markdown
    and a port or topic can have characters that markdown would use.
    """
    text = _translations(language)["config"]["abort"][reason]

    assert set(re.findall(r"{(\w+)}", text)) == {"title", "connection"}
    assert "`" not in text


@pytest.mark.parametrize("language", LANGUAGES)
async def test_home_assistant_takes_the_texts(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture, language: str
) -> None:
    """Home Assistant drops a text it cannot parse, and logs an error.

    It parses the texts as Python format strings, so they cannot have the select
    of the ICU message format that the frontend could have formatted.
    """
    await async_setup_component(hass, "homeassistant", {})

    texts = await translation.async_get_translations(hass, language, "config", [DOMAIN])

    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    abort = f"component.{DOMAIN}.config.abort."
    assert {key for key in texts if key.startswith(abort)} == {
        abort + reason
        for reason in (
            *ABORT_REASONS,
            config_flow.ABORT_WRONG_METER,
            config_flow.ABORT_RESTART_NEEDED,
            config_flow.ABORT_CANNOT_MIGRATE,
            # The reason of Home Assistant when an entry is reconfigured
            "reconfigure_successful",
        )
    }


@pytest.mark.parametrize("language", LANGUAGES)
def test_long_texts_have_a_line_for_each_thing(language: str) -> None:
    """A text that tells what happened and then why has a line for each.

    The frontend shows progress and aborts as markdown with line breaks.
    """
    config = _translations(language)["config"]

    assert "\n" in config["progress"]["wait_for_meter_id"]
    # The second line tells how long it waits
    assert "\n" in config["progress"]["wait_for_data"]
    assert "\n" in config["step"]["hass_mqtt_connection"]["description"]
    assert config["step"]["network_connection"]["description"].count("\n") >= 2
    for reason in ("connection_in_use", "meter_needs_own_connection"):
        assert "\n" in config["abort"][reason], reason


def test_a_timeout_of_rfc2217_negotiation_is_a_failed_connection() -> None:
    """rfc2217:// to raw TCP gives a failed connection, as the README says.

    serialx 1.15.1 gave up on the negotiation with a TimeoutError after 5 s, when
    tried against a server that does not answer, which is before the time limit
    of connecting. A TimeoutError is an OSError, and on a network connection
    that is a failed connection.
    """
    config = _serial_config("rfc2217://192.0.2.10:3001")

    assert config_flow._connection_error(TimeoutError(), config) == "cannot_connect"  # noqa: SLF001


@pytest.mark.parametrize("language", LANGUAGES)
def test_error_texts_tell_what_to_do(language: str) -> None:
    """The errors of reading and connecting say what to check, not only what failed.

    The title of the MQTT step has no (s) or (r) for a plural.
    """
    errors = _error_texts(language)

    assert "HAN" in errors["timeout_read_messages"]
    assert "MQTT" in errors["timeout_read_messages"]
    assert f"{config_flow.MAX_CONNECT_WAIT_TIME:g}" in errors["timeout_connect"]
    # The name is checked by the schema: this error is a name that is not found
    assert "DNS" not in errors["host_check"]
    mqtt = _translations(language)["config"]["step"]["hass_mqtt_connection"]
    assert "(" not in mqtt["title"]

    # JSON from a reader is skipped, so the reader must send the raw data
    assert "JSON" in mqtt["description"]
    assert "JSON" in errors["timeout_read_messages"]

    # Shown on the folded section, so it begins with the field
    advanced = _translations(language)["config"]["step"]["serial_connection"]
    baudrate = advanced["sections"]["advanced"]["data"]["baudrate"]
    assert baudrate.lower() in errors["voluptuous_baudrate"].lower()
    assert not errors["voluptuous_baudrate"].startswith(("Må", "Must", "Måste"))

    # The URL type tells whether the settings are used, not what is at the end
    assert "socket://" in advanced["sections"]["advanced"]["description"]
    assert "tcp://" in advanced["sections"]["advanced"]["description"]

    # A serial proxy of ESPHome is chosen in the list, not typed as a URL
    assert "ESPHome" in errors["serial_unsupported_url"]

    # Whole numbers, said the same way as the baud rate
    assert "65535" in errors["voluptuous_port"]
    assert "(" not in errors["voluptuous_port"]
    assert "IP-address" not in errors["voluptuous_host"]
    assert "DNS" not in errors["voluptuous_host"]

    # A wildcard is a whole level of the topic, and # is the last: # and +/a are
    # valid, so a slash on each side is not the rule
    assert "#" in errors["invalid_subscribe_topic"]
    assert not errors["invalid_subscribe_topic"].endswith("/")

    # A port that is typed in is not chosen in the list again
    assert not errors["serial_exception_errno_2"].endswith(("lista", "list", "listan"))

    # The group is the usual way to the port, not the only one
    usually = {
        "nb": "vanligvis",
        "nn": "vanlegvis",
        "en": "usually",
        "sv": "vanligtvis",
    }
    assert usually[language] in errors["serial_permission_denied"]

    # The network choice is not taken for a serial port over the network
    menu = _translations(language)["config"]["step"]["user"]["menu_options"]
    assert "TCP" in menu["network_connection"]


def test_nynorsk_uses_a_infinitive_and_vert() -> None:
    """Nynorsk uses a-infinitive and the passive with vert.

    No kople, vere, blir or bruker, and not the Bokmål word Tidsavbrudd. The
    titles are nouns, as the a-infinitive Kopla til would read as an order.
    """
    text = json.dumps(_translations("nn"), ensure_ascii=False)

    assert not re.findall(r"\b(?:[Kk]ople|vere|blir|bruker|Tidsavbrudd)\b", text)
    steps = _translations("nn")["config"]["step"].values()
    assert not [step["title"] for step in steps if step["title"].startswith("Kopla")]


def test_swedish_names_the_oss_chip_by_its_name() -> None:
    """OSS-brikken is a name, not a word to translate."""
    advanced = _translations("sv")["config"]["step"]["serial_connection"]["sections"]
    baudrate = advanced["advanced"]["data_description"]["baudrate"]

    assert "OSS-brikken" in baudrate


def test_swedish_mqtt_title_is_swedish() -> None:
    """The Swedish verb is prenumerera, and topics are ämnen."""
    title = _translations("sv")["config"]["step"]["hass_mqtt_connection"]["title"]

    assert title == "Prenumerera på MQTT-ämnen"


@pytest.mark.parametrize(
    ("readme", "language", "section"),
    [
        ("README.md", "nb", "URL-typen må passe"),
        ("README.en.md", "en", "The URL type must match"),
    ],
)
def test_readme_quotes_the_errors_as_the_setup_shows_them(
    readme: str, language: str, section: str
) -> None:
    """The README quotes the beginning of the errors of a wrong ser2net URL type."""
    text = (Path(__file__).parents[1] / readme).read_text(encoding="utf-8")
    errors = _error_texts(language)
    quoted = re.findall(r'[«"]([^»"]+)[»"]', text.split(section)[1])

    assert errors["cannot_connect"].startswith(quoted[0])
    assert errors["timeout_read_messages"].startswith(quoted[1])


@pytest.mark.parametrize(
    ("readme", "language"), [("README.md", "nb"), ("README.en.md", "en")]
)
def test_readme_names_the_menu_options_as_the_setup_shows_them(
    readme: str, language: str
) -> None:
    """The README tells which choices the menu has, with their names."""
    text = (Path(__file__).parents[1] / readme).read_text(encoding="utf-8")
    menu = _translations(language)["config"]["step"]["user"]["menu_options"]

    for name in menu.values():
        assert f"«{name}»" in text or f'"{name}"' in text, name


@pytest.mark.usefixtures("mock_meter_connection", "skip_entry_setup")
async def test_a_meter_with_an_ignored_entry_can_be_added_by_hand(
    hass: HomeAssistant,
) -> None:
    """An ignored entry of the meter does not stop adding it by hand."""
    MockConfigEntry(
        domain=DOMAIN,
        source=SOURCE_IGNORE,
        unique_id="kaifa-ma304h3e-7359992890941742",
    ).add_to_hass(hass)

    result = await _async_network_flow(hass, KAIFA_LONG)

    assert result["type"] is FlowResultType.CREATE_ENTRY


@pytest.mark.parametrize(
    "data",
    [
        {
            CONF_CONNECTION_TYPE: ConnectionType.NETWORK.value,
            CONF_CONNECTION_CONFIG: {},
        },
        {CONF_CONNECTION_TYPE: ConnectionType.SERIAL.value, CONF_CONNECTION_CONFIG: {}},
        {CONF_CONNECTION_TYPE: ConnectionType.MQTT.value, CONF_CONNECTION_CONFIG: {}},
        {CONF_CONNECTION_TYPE: "unknown", CONF_CONNECTION_CONFIG: {}},
        {CONF_CONNECTION_TYPE: ConnectionType.SERIAL.value, CONF_CONNECTION_CONFIG: 1},
    ],
    ids=["network", "serial", "mqtt", "unknown-type", "not-a-mapping"],
)
@pytest.mark.usefixtures("mock_meter_connection")
async def test_abort_for_the_same_meter_in_an_entry_with_a_broken_connection(
    hass: HomeAssistant, data: dict[str, Any]
) -> None:
    """A connection that cannot be read is shown as ?, not as None or a part."""
    MockConfigEntry(
        domain=DOMAIN,
        version=3,
        title="Kaifa",
        unique_id="kaifa-ma304h3e-7359992890941742",
        data=data,
    ).add_to_hass(hass)

    result = await _async_network_flow(hass, KAIFA_LONG)

    assert result["reason"] == "already_configured"
    assert result["description_placeholders"]["connection"] == "?"


def test_an_ipv6_host_is_shown_in_brackets() -> None:
    """The port can then be told apart from the address."""
    config = {CONF_TCP_HOST: "2001:db8::1", CONF_TCP_PORT: 3001}

    assert config_flow._connection_name(config) == "[2001:db8::1]:3001"  # noqa: SLF001


@pytest.mark.usefixtures("mock_meter_connection")
async def test_abort_shows_the_connection_of_the_type_of_the_entry(
    hass: HomeAssistant,
) -> None:
    """A field of another type left in a stored entry is not shown, nor read."""
    MockConfigEntry(
        domain=DOMAIN,
        version=3,
        title="Kaifa",
        unique_id="kaifa-ma304h3e-7359992890941742",
        data={
            CONF_CONNECTION_TYPE: ConnectionType.NETWORK.value,
            CONF_CONNECTION_CONFIG: {
                CONF_TCP_HOST: "192.0.2.10",
                CONF_TCP_PORT: 3001,
                CONF_MQTT_TOPICS: 5,
            },
        },
    ).add_to_hass(hass)

    result = await _async_network_flow(hass, KAIFA_LONG)

    assert result["reason"] == "already_configured"
    assert result["description_placeholders"]["connection"] == "`192.0.2.10:3001`"


def test_a_connection_with_backticks_is_shown_as_code() -> None:
    """A backtick in a topic or port does not end the code of the markdown.

    The code is in as many backticks as one more than the longest run in it.
    """
    shown = config_flow._shown_connection(  # noqa: SLF001
        {CONF_MQTT_TOPICS: "han/a`b,han/``c"}
    )

    assert shown == "MQTT ``han/a`b``, ```han/``c```"


def test_a_title_is_shown_as_it_is_and_not_as_markdown() -> None:
    """A title such as Måler *vest* is not shown in italics."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Måler *vest* [a](b) <i>_x_ `y` \\",
        unique_id="x",
        data={
            CONF_CONNECTION_TYPE: ConnectionType.SERIAL.value,
            CONF_CONNECTION_CONFIG: _serial_config("/dev/ttyUSB0"),
        },
    )

    title = config_flow._entry_placeholders(entry)["title"]  # noqa: SLF001

    assert title == "Måler \\*vest\\* \\[a\\](b) \\<i\\>\\_x\\_ \\`y\\` \\\\"


async def test_serial_form_shows_the_advanced_settings_after_an_error(
    hass: HomeAssistant,
) -> None:
    """The section shows what was entered, and not its defaults, after an error."""
    result = await _async_form(hass, "serial_connection")
    assert _shown(result["data_schema"])["advanced"] == ADVANCED_DEFAULTS
    entered = {**ADVANCED_DEFAULTS, "baudrate": "115200", "parity": "o"}

    with patch(
        "custom_components.amshan.config_flow.get_connection_factory",
        _fake_connection_factory(None, error=FileNotFoundError(errno.ENOENT, "Gone")),
    ):
        result = await _async_submit(
            hass, result["flow_id"], {"port": "/dev/ttyUSB0", "advanced": entered}
        )

    assert result["errors"] == {"base": "serial_exception_errno_2"}
    assert _shown(result["data_schema"])["advanced"] == entered


def _meter_on_port(
    sends: dict[tuple[int, str], bytes], opened: list[MagicMock]
) -> Callable[..., Connect]:
    """Return a get_connection_factory to a meter that sends by the settings used."""

    def get_connection_factory(
        config: dict[str, Any], queue: asyncio.Queue, reader: CountingReader
    ) -> Connect:
        async def connect() -> tuple[MagicMock, MagicMock]:
            settings = [(config["baudrate"], config["parity"])]
            loop = asyncio.get_running_loop()

            async def reconfigure_port(*, baudrate: int, parity: str) -> None:
                settings[0] = (baudrate, parity)

            def send() -> None:
                nonlocal sending
                for message in reader.read(sends.get(settings[0], b"")):
                    queue.put_nowait(message)
                sending = loop.call_later(0.02, send)

            sending = loop.call_later(0.02, send)
            transport = MagicMock(spec=asyncio.Transport)
            transport.is_closing.return_value = False
            transport.reconfigure_port = reconfigure_port
            opened.append(transport)
            # The timer is another one after each time it sends
            transport.close.side_effect = lambda: sending.cancel()  # noqa: PLW0108
            return transport, _closed_protocol()

        return connect

    return get_connection_factory


_short_search = patch.multiple(
    "custom_components.amshan.serial_settings",
    QUIET_TIME=0.005,
    SETTLE_TIME=0.001,
    MAX_FIRST_DATA_TIME=0.1,
)


@pytest.mark.parametrize(
    ("advanced", "baudrate", "parity", "tried"),
    [
        ({}, 2400, "E", ["2400 8E1"]),
        ({}, 2400, "O", ["2400 8E1", "2400 8N1", "2400 8O1"]),
        ({"baudrate": "4800"}, 4800, "N", ["4800 8E1", "4800 8N1"]),
        ({"parity": "n"}, 115200, "N", ["2400 8N1", "115200 8N1"]),
    ],
    ids=["first", "odd", "chosen-baudrate", "chosen-parity"],
)
@pytest.mark.usefixtures("mock_meter_connection")
async def test_serial_flow_finds_and_stores_the_baud_rate_and_parity(
    hass: HomeAssistant,
    advanced: dict[str, str],
    baudrate: int,
    parity: str,
    tried: list[str],
) -> None:
    """The port is opened once, and what works is stored, not that it was found."""
    meter = read_fixture_bytes(KAIFA_LONG)
    rates = {2400, 4800, 9600, 115200}
    sends = {(rate, p): NOISE for rate in rates for p in "ENO"}
    sends[baudrate, parity] = meter
    opened: list[MagicMock] = []
    phases: list[config_flow.Phase] = []
    changed = config_flow.AmsHanConfigFlow._phase_changed  # noqa: SLF001

    def phase_changed(flow: Any, phase: config_flow.Phase) -> None:
        phases.append(phase)
        changed(flow, phase)

    result = await _async_form(hass, "serial_connection")
    with (
        _short_search,
        patch(
            "custom_components.amshan.config_flow.get_connection_factory",
            _meter_on_port(sends, opened),
        ),
        patch.object(config_flow.AmsHanConfigFlow, "_phase_changed", phase_changed),
    ):
        result = await _async_submit(
            hass, result["flow_id"], {"port": "/dev/ttyUSB0", "advanced": advanced}
        )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    config = result["data"][CONF_CONNECTION_CONFIG]
    assert (config["baudrate"], config["parity"]) == (baudrate, parity)
    assert len(opened) == 1
    tries = [p.placeholders for p in phases if p.action == "try_settings"]
    assert [p["settings"] for p in tries] == tried
    assert [p["number"] for p in tries] == [str(n + 1) for n in range(len(tried))]
    assert phases[-1].action == "wait_for_data"


@pytest.mark.parametrize(
    ("data", "error"), [(NOISE, "unreadable_data"), (b"", "timeout_read_messages")]
)
async def test_serial_flow_that_finds_no_settings_shows_the_form(
    hass: HomeAssistant, data: bytes, error: str
) -> None:
    """The form is shown again with the automatic choice that was sent."""
    sends = {(rate, p): data for rate in (2400, 9600, 115200) for p in "ENO"}
    result = await _async_form(hass, "serial_connection")
    with (
        _short_search,
        patch(
            "custom_components.amshan.config_flow.get_connection_factory",
            _meter_on_port(sends, []),
        ),
    ):
        result = await _async_submit(
            hass, result["flow_id"], {"port": "/dev/ttyUSB0", "advanced": {}}
        )

    assert result["errors"] == {"base": error}
    assert _shown(result["data_schema"])["advanced"] == ADVANCED_DEFAULTS


async def test_chosen_settings_that_do_not_work_are_not_replaced(
    hass: HomeAssistant,
) -> None:
    """Only what is automatic is tried."""
    sends = {(9600, "N"): NOISE, (2400, "E"): read_fixture_bytes(KAIFA_LONG)}
    advanced = {"baudrate": "9600", "parity": "n"}
    result = await _async_form(hass, "serial_connection")
    with (
        patch("custom_components.amshan.config_flow.MAX_FRAME_WAIT_TIME", 0.05),
        patch(
            "custom_components.amshan.config_flow.get_connection_factory",
            _meter_on_port(sends, []),
        ),
        patch(
            "custom_components.amshan.config_flow.async_find_settings"
        ) as find_settings,
    ):
        result = await _async_submit(
            hass, result["flow_id"], {"port": "/dev/ttyUSB0", "advanced": advanced}
        )

    assert result["errors"] == {"base": "unreadable_data"}
    find_settings.assert_not_called()


async def test_a_port_that_cannot_be_changed_is_an_error_and_is_closed(
    hass: HomeAssistant,
) -> None:
    """An adapter that is unplugged during the search ends it."""
    result = await _async_form(hass, "serial_connection")
    transport = MagicMock(spec=asyncio.Transport)

    def get_connection_factory(*_: object) -> Connect:
        async def connect() -> tuple[MagicMock, MagicMock]:
            return transport, _closed_protocol()

        return connect

    with (
        patch(
            "custom_components.amshan.config_flow.get_connection_factory",
            get_connection_factory,
        ),
        patch(
            "custom_components.amshan.config_flow.async_find_settings",
            side_effect=OSError(errno.EIO, "Input/output error"),
        ),
    ):
        result = await _async_submit(hass, result["flow_id"], {"port": "/dev/ttyUSB0"})

    assert result["errors"] == {"base": "serial_exception_general"}
    transport.close.assert_called_once()


@pytest.mark.parametrize(
    ("port", "number"),
    [
        ("/dev/ttyUSB0", 6),
        ("rfc2217://192.0.2.10:2217", 6),
        ("esphome://192.0.2.10:6053?key=a", 6),
        ("tcp://192.0.2.10:3001", 1),
        ("TCP://192.0.2.10:3001", 1),
        ("socket://192.0.2.10:3001?a=b", 1),
    ],
)
def test_settings_are_not_tried_where_they_are_not_used(port: str, number: int) -> None:
    """Raw TCP has them set in the device at the other end."""
    config = {**SERIAL_CONFIG, "port": port, "baudrate": "auto", "parity": "auto"}

    assert len(config_flow._candidates_for(config)) == number  # noqa: SLF001


async def test_error_of_the_search_is_logged_without_secrets(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """The text of the error can have the URL in it."""
    url = "rfc2217://user:hunter2@192.0.2.10:2217"
    validation = ConfigFlowValidation()
    transport = MagicMock(spec=asyncio.Transport)
    config = {**SERIAL_CONFIG, "port": url, "baudrate": "auto", "parity": "auto"}

    def get_connection_factory(*_: object) -> Connect:
        async def connect() -> tuple[MagicMock, MagicMock]:
            return transport, _closed_protocol()

        return connect

    with (
        patch(
            "custom_components.amshan.config_flow.get_connection_factory",
            get_connection_factory,
        ),
        patch(
            "custom_components.amshan.config_flow.async_find_settings",
            side_effect=ConnectionResetError(f"Lost {url}"),
        ),
    ):
        await validation._async_validate_device_connection(config)  # noqa: SLF001

    assert validation.errors == {"base": "cannot_connect"}
    assert "hunter2" not in caplog.text


async def test_search_that_is_cancelled_closes_the_port(hass: HomeAssistant) -> None:
    """The cancel is passed on, so that the reading ends with the dialog."""
    opened: list[MagicMock] = []
    noise = {(rate, p): NOISE for rate in (2400, 9600, 115200) for p in "ENO"}
    validation = ConfigFlowValidation()
    config = {**SERIAL_CONFIG, "baudrate": "auto", "parity": "auto"}
    with patch(
        "custom_components.amshan.config_flow.get_connection_factory",
        _meter_on_port(noise, opened),
    ):
        reading = asyncio.create_task(
            validation._async_validate_device_connection(config)  # noqa: SLF001
        )
        await asyncio.sleep(0.05)
        reading.cancel()
        await asyncio.wait([reading])

    assert reading.cancelled()
    opened[0].close.assert_called_once()
