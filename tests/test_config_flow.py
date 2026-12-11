"""Tests for the config flow and options flow."""

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
import errno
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
import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_mqtt_message
from pytest_homeassistant.typing import MqttMockHAClient
import serial

from custom_components.amshan import ConnectionType
from custom_components.amshan.config_flow import (
    AmsHanConfigFlow,
    ConfigFlowValidation,
    _connection_key,
)
from custom_components.amshan.const import (
    CONF_CONNECTION_CONFIG,
    CONF_CONNECTION_TYPE,
    CONF_METER_INFO,
    CONF_MQTT_TOPICS,
    CONF_OPTIONS_LIVE_ENERGY_INTERVAL,
    CONF_OPTIONS_SCALE_FACTOR,
    CONF_TCP_HOST,
    CONF_TCP_PORT,
    DOMAIN,
)
from homeassistant.components import mqtt
from homeassistant.config_entries import ConfigFlowResult
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from homeassistant.exceptions import HomeAssistantError

from . import (
    COMPONENT,
    KAIFA_METER_INFO,
    async_receive,
    frames,
    read_fixture_bytes,
    read_hdlc_fixture,
    tcp_data,
)

KAIFA_LONG = "issue055_kaifa_hdlc_15.hex"
KAIFA_SHORT = "issue055_kaifa_hdlc_3.hex"


def test_config_flow_imports_without_async_timeout() -> None:
    """The config flow can be imported when async_timeout is not installed."""
    # A separate process, so a fresh import does not replace the registered flow handler
    code = (
        "import sys; sys.modules['async_timeout'] = None; "
        "import custom_components.amshan.config_flow"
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
    # Other stored options are kept
    assert entry.options == {CONF_OPTIONS_SCALE_FACTOR: 0.5, "other": 1}


def _suggested_scale_factor(result: ConfigFlowResult) -> Any:
    return _suggested(result, CONF_OPTIONS_SCALE_FACTOR)


def _suggested(result: ConfigFlowResult, key: str) -> Any:
    [field] = [x for x in result["data_schema"].schema if str(x) == key]
    return (field.description or {}).get("suggested_value")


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

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert _suggested(result, CONF_OPTIONS_LIVE_ENERGY_INTERVAL) == 30


@pytest.mark.parametrize("interval", [9, 301])
async def test_options_flow_rejects_live_energy_interval_out_of_range(
    hass: HomeAssistant, interval: int
) -> None:
    """The interval must be from 10 to 300 s, and the form shows the rejected value."""
    entry = MockConfigEntry(domain=DOMAIN, version=3, data=tcp_data())
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_OPTIONS_SCALE_FACTOR: 1.0, CONF_OPTIONS_LIVE_ENERGY_INTERVAL: interval},
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {
        CONF_OPTIONS_LIVE_ENERGY_INTERVAL: "invalid_live_energy_interval"
    }
    assert _suggested(result, CONF_OPTIONS_LIVE_ENERGY_INTERVAL) == interval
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

    assert result["type"] is FlowResultType.CREATE_ENTRY
    interval = entry.options[CONF_OPTIONS_LIVE_ENERGY_INTERVAL]
    assert interval == 20
    assert type(interval) is int


@pytest.mark.parametrize(
    ("scale_factor", "interval", "error_key"),
    [
        (0.0, 120, CONF_OPTIONS_SCALE_FACTOR),
        (2.0, 5, CONF_OPTIONS_LIVE_ENERGY_INTERVAL),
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


def _fake_connection_factory(
    fixture: str | list[str] | None, delay: float = 0, error: Exception | None = None
) -> Callable[..., Connect]:
    """Return a get_connection_factory that fails with error or queues frames."""

    def get_connection_factory(
        _config: object, measure_queue: asyncio.Queue
    ) -> Connect:
        async def connect() -> tuple[MagicMock, MagicMock]:
            if error is not None:
                raise error
            for name in [fixture] if isinstance(fixture, str) else fixture or []:
                asyncio.get_running_loop().call_later(
                    delay, measure_queue.put_nowait, read_hdlc_fixture(name)
                )
            return MagicMock(), MagicMock()

        return connect

    return get_connection_factory


async def _async_network_flow(
    hass: HomeAssistant,
    fixture: str | list[str] | None,
    delay: float = 0,
    error: Exception | None = None,
) -> dict:
    """Run the config flow for a network connection to a meter."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"type": "network"}
    )
    assert result["step_id"] == "network_connection"
    with patch(
        "custom_components.amshan.config_flow.get_connection_factory",
        _fake_connection_factory(fixture, delay, error),
    ):
        return await hass.config_entries.flow.async_configure(
            result["flow_id"], tcp_data()[CONF_CONNECTION_CONFIG]
        )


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
    """The same meter cannot be added twice."""
    MockConfigEntry(
        domain=DOMAIN, unique_id="kaifa-ma304h3e-7359992890941742"
    ).add_to_hass(hass)

    result = await _async_network_flow(hass, KAIFA_LONG)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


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


async def test_serial_flow_without_serial_by_id(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    """The serial form opens with no port suggested when there is no by-id folder."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    with patch(
        "custom_components.amshan.config_flow.Path",
        return_value=tmp_path / "missing",
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"type": "serial"}
        )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "serial_connection"
    assert result["errors"] == {}
    assert result["data_schema"]({})["port"] == ""


@pytest.mark.parametrize(
    ("entries", "opens", "expected"),
    [
        (["usb-meter"], True, "usb-meter"),
        (["usb-meter"], False, None),
        ([], True, None),
        (["not-a-link"], True, None),
    ],
    ids=["opens", "busy", "empty", "no-symlink"],
)
def test_first_available_serial(
    tmp_path: Path, entries: list[str], *, opens: bool, expected: str | None
) -> None:
    """The first symlink in the by-id folder that can be opened is suggested."""
    by_id = tmp_path / "by-id"
    by_id.mkdir()
    device = tmp_path / "ttyUSB0"
    device.touch()
    for name in entries:
        if name == "not-a-link":
            (by_id / name).touch()
        else:
            (by_id / name).symlink_to(device)
    serial_mock = MagicMock(side_effect=None if opens else serial.SerialException)

    with (
        patch("custom_components.amshan.config_flow.Path", return_value=by_id),
        patch("custom_components.amshan.config_flow.serial.Serial", serial_mock),
    ):
        result = AmsHanConfigFlow._try_get_first_available_serial()  # noqa: SLF001

    assert result == (str(by_id / expected) if expected else None)


def test_first_available_serial_skips_busy_port(tmp_path: Path) -> None:
    """A busy port is skipped, and the next one that opens is suggested and closed."""
    by_id = tmp_path / "by-id"
    by_id.mkdir()
    for name in ("usb-a", "usb-b"):
        (by_id / name).symlink_to(tmp_path)
    port = MagicMock()
    serial_mock = MagicMock(side_effect=[serial.SerialException, port])

    with (
        patch("custom_components.amshan.config_flow.Path", return_value=by_id),
        patch("custom_components.amshan.config_flow.serial.Serial", serial_mock),
    ):
        result = AmsHanConfigFlow._try_get_first_available_serial()  # noqa: SLF001

    # The folder order is not fixed, so the second device tried is the one to suggest
    assert serial_mock.call_count == 2
    assert result == serial_mock.call_args_list[1].args[0]
    port.close.assert_called_once()


@pytest.mark.skipif(
    sys.platform != "linux", reason="Opens a pseudo terminal, tried on Linux only"
)
def test_first_available_serial_leaves_port_in_use_alone(tmp_path: Path) -> None:
    """A port in use is not suggested, and its settings are not changed."""
    termios = pytest.importorskip("termios")
    controller, device = os.openpty()
    by_id = tmp_path / "by-id"
    by_id.mkdir()
    (by_id / "usb-meter").symlink_to(os.ttyname(device))
    in_use = serial.Serial(os.ttyname(device), baudrate=2400, exclusive=True)
    try:
        with patch("custom_components.amshan.config_flow.Path", return_value=by_id):
            result = AmsHanConfigFlow._try_get_first_available_serial()  # noqa: SLF001

        assert result is None
        assert termios.tcgetattr(in_use.fd)[4] == termios.B2400
    finally:
        in_use.close()
        os.close(device)
        os.close(controller)


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (TimeoutError(), "timeout_connect"),
        (serial.SerialException("could not open port"), "serial_exception_general"),
        (
            serial.SerialException(errno.ENOENT, "No such file or directory"),
            "serial_exception_errno_2",
        ),
        (
            serial.SerialException(errno.EACCES, "Permission denied"),
            "serial_exception_general",
        ),
        # pyserial lets some errors after opening the port through unwrapped
        (OSError(errno.EIO, "Input/output error"), "cannot_connect"),
    ],
    ids=["timeout", "serial-general", "serial-no-device", "serial-access", "os-error"],
)
async def test_device_connection_error(error: OSError, expected: str) -> None:
    """Each OSError the connection gives shows its own error message."""
    validation = ConfigFlowValidation()
    with patch(
        "custom_components.amshan.config_flow.get_connection_factory",
        _fake_connection_factory(None, error=error),
    ):
        result = await validation._async_validate_device_connection({})  # noqa: SLF001

    assert result is None
    assert validation.errors == {"base": expected}


async def _async_network_flow_with_host(hass: HomeAssistant, host: str) -> dict:
    """Run the config flow for a network connection to the given host."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"type": "network"}
    )
    config = {**tcp_data()[CONF_CONNECTION_CONFIG], "host": host}
    with patch(
        "custom_components.amshan.config_flow.get_connection_factory",
        _fake_connection_factory(KAIFA_LONG),
    ):
        return await hass.config_entries.flow.async_configure(result["flow_id"], config)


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


async def _async_mqtt_flow(hass: HomeAssistant, topics: str) -> dict:
    """Run the config flow for MQTT.

    MQTT is marked as loaded. It is set up only with the mqtt_mock fixture.
    """
    hass.config.components.add("mqtt")
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"type": "MQTT"}
    )
    assert result["step_id"] == "hass_mqtt_connection"
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {"mqtt_topics": topics}
    )


async def test_mqtt_flow_rejects_an_invalid_topic(hass: HomeAssistant) -> None:
    """A topic MQTT cannot subscribe to is shown as an error on the topic field."""
    result = await _async_mqtt_flow(hass, "han/meter, han/#/meter")

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"mqtt_topics": "invalid_subscribe_topic"}


async def test_mqtt_flow_mqtt_not_set_up(hass: HomeAssistant) -> None:
    """MQTT that is loaded but not set up shows that MQTT is not available."""
    with patch(
        "homeassistant.components.mqtt.async_subscribe",
        wraps=mqtt.async_subscribe,
    ) as subscribe:
        result = await _async_mqtt_flow(hass, "han/meter")

    # The error comes from Home Assistant when subscribing, not from an earlier check
    subscribe.assert_called_once()
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "mqtt_not_available"}


async def test_mqtt_flow_failed_subscription_unsubscribes(hass: HomeAssistant) -> None:
    """Topics already subscribed are unsubscribed when a later one fails."""
    unsubscribe = MagicMock()
    with patch(
        "homeassistant.components.mqtt.async_subscribe",
        side_effect=[unsubscribe, HomeAssistantError("MQTT is not enabled")],
    ) as subscribe:
        result = await _async_mqtt_flow(hass, "han/a, han/b")

    assert subscribe.await_count == 2
    assert result["errors"] == {"base": "mqtt_not_available"}
    unsubscribe.assert_called_once_with()


async def _async_mqtt_flow_receiving(
    hass: HomeAssistant,
    mqtt_mock: MqttMockHAClient,
    subscribe_topic: str,
    payload: bytes,
    topic: str | None = None,
) -> dict:
    """Run the config flow for MQTT, and send payload once it has subscribed."""
    flow = asyncio.create_task(_async_mqtt_flow(hass, subscribe_topic))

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


def _serial_config(port: str, baudrate: int = 2400) -> dict[str, Any]:
    """Return serial connection data as the config flow stores it."""
    return {
        "port": port,
        "baudrate": baudrate,
        "parity": "N",
        "bytesize": 8,
        "stopbits": 1.0,
        "xonxoff": False,
        "rtscts": False,
        "dsrdtr": False,
    }


async def _async_assert_serial_error(
    config: dict[str, Any], caplog: pytest.LogCaptureFixture, cause: type
) -> None:
    """Connect for real and check the serial error and its logged cause."""
    validation = ConfigFlowValidation()

    result = await validation._async_validate_device_connection(config)  # noqa: SLF001

    assert result is None
    assert validation.errors == {"base": "serial_exception_general"}
    # The log the error message points to has what pyserial said
    [record] = [r for r in caplog.records if r.exc_info]
    assert record.name == "custom_components.amshan.config_flow"
    assert record.levelno == logging.ERROR
    assert isinstance(record.exc_info[1], serial.SerialException)
    assert isinstance(record.exc_info[1].__cause__, cause)


@pytest.mark.parametrize(
    "port",
    ["tcp://192.0.2.10:3001", "sokcet://192.0.2.10:3001", "/dev/tty\x00x"],
    ids=["tcp-url", "misspelled-url", "null-character"],
)
async def test_device_connection_invalid_serial_port(
    port: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A serial port pyserial cannot use at all shows the serial error."""
    # The real connection, which fails in pyserial before any port is opened
    await _async_assert_serial_error(_serial_config(port), caplog, ValueError)


@pytest.mark.skipif(
    sys.platform != "linux", reason="pyserial on Linux sets the rate in a signed int"
)
async def test_device_connection_too_large_baud_rate(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A baud rate too large for the system shows the serial error."""
    controller, device = os.openpty()
    try:
        config = _serial_config(os.ttyname(device), baudrate=2**31)
        await _async_assert_serial_error(config, caplog, OverflowError)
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

    def get_connection_factory(_config: object, _queue: asyncio.Queue) -> Connect:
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

    def get_connection_factory(_config: object, _queue: asyncio.Queue) -> Connect:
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
    transport = MagicMock()

    def get_connection_factory(_config: object, _queue: asyncio.Queue) -> Connect:
        async def connect() -> tuple[MagicMock, MagicMock]:
            return transport, MagicMock()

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


async def test_mqtt_flow_mqtt_not_loaded(hass: HomeAssistant) -> None:
    """Choosing MQTT before the MQTT integration is loaded shows that it is missing."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"type": "MQTT"}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "mqtt_not_available"}


# The form gives the byte size and stop bits as text
SERIAL_INPUT = {**_serial_config("/dev/ttyUSB0"), "bytesize": "8", "stopbits": "1"}


async def _async_serial_flow(
    hass: HomeAssistant, tmp_path: Path, fixture: str | list[str] | None
) -> dict:
    """Run the config flow for a serial port, with a fake connection to a meter."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    with patch(
        "custom_components.amshan.config_flow.Path",
        return_value=tmp_path / "missing",
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"type": "serial"}
        )
    assert result["step_id"] == "serial_connection"
    with patch(
        "custom_components.amshan.config_flow.get_connection_factory",
        _fake_connection_factory(fixture),
    ):
        return await hass.config_entries.flow.async_configure(
            result["flow_id"], SERIAL_INPUT
        )


@pytest.mark.usefixtures("mock_meter_connection")
async def test_serial_flow_creates_entry(hass: HomeAssistant, tmp_path: Path) -> None:
    """A serial port that receives a meter frame creates an entry.

    The byte size and stop bits come from the form as text, and are stored as numbers.
    """
    result = await _async_serial_flow(hass, tmp_path, KAIFA_LONG)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Kaifa MA304H3E (serial)"
    assert result["data"] == {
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


@pytest.mark.usefixtures("mqtt_mock")
async def test_mqtt_flow_without_messages_times_out(hass: HomeAssistant) -> None:
    """MQTT topics without meter messages show an error after waiting."""
    with patch("custom_components.amshan.config_flow.MAX_FRAME_WAIT_TIME", 0.01):
        result = await _async_mqtt_flow(hass, "han/meter")

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "timeout_read_messages"}


@pytest.mark.parametrize("topics", ["", " ", " , ,"])
async def test_mqtt_flow_rejects_no_topic(hass: HomeAssistant, topics: str) -> None:
    """Input without a topic is shown as an error on the topic field."""
    result = await _async_mqtt_flow(hass, topics)

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"mqtt_topics": "invalid_subscribe_topic"}


@pytest.mark.usefixtures("mock_meter_connection")
async def test_network_flow_without_meter_id_on_a_connection_in_use(
    hass: HomeAssistant,
) -> None:
    """A meter without a meter id is not added again on the same host and port."""
    MockConfigEntry(domain=DOMAIN, version=3, data=tcp_data()).add_to_hass(hass)

    with patch("custom_components.amshan.config_flow.MAX_FRAME_WAIT_TIME", 0.01):
        result = await _async_network_flow(hass, KAIFA_SHORT)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


@pytest.mark.usefixtures("mock_meter_connection")
async def test_serial_flow_without_meter_id_on_a_port_in_use(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    """A meter without a meter id is not added again on the same serial port.

    The other serial settings do not matter: the port is the meter.
    """
    MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data={
            CONF_CONNECTION_TYPE: ConnectionType.SERIAL.value,
            CONF_CONNECTION_CONFIG: _serial_config("/dev/ttyUSB0", baudrate=9600),
        },
    ).add_to_hass(hass)

    with patch("custom_components.amshan.config_flow.MAX_FRAME_WAIT_TIME", 0.01):
        result = await _async_serial_flow(hass, tmp_path, KAIFA_SHORT)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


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
    assert result["reason"] == "already_configured"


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
        domain=DOMAIN, version=3, data=data, unique_id="another-meter"
    ).add_to_hass(hass)

    with patch("custom_components.amshan.config_flow.MAX_FRAME_WAIT_TIME", 0.01):
        result = await _async_network_flow(hass, KAIFA_SHORT)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


@pytest.mark.usefixtures("mock_meter_connection")
async def test_network_flow_without_meter_id_with_other_connection_types_in_use(
    hass: HomeAssistant,
) -> None:
    """Entries of other connection types are not compared with a network one."""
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
    ],
    ids=["host-in-other-case", "topics-in-other-order"],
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


@pytest.mark.xfail(
    reason="An IPv6 address written in another form is another connection",
    strict=True,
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


@pytest.mark.xfail(
    reason="A meter with a meter id is added where one without it is set up",
    strict=True,
)
@pytest.mark.usefixtures("mock_meter_connection")
async def test_network_flow_with_meter_id_on_a_connection_of_a_meter_without_id(
    hass: HomeAssistant,
) -> None:
    """A meter with a meter id is not added where a meter without one is set up.

    It may be that meter, whose list with the meter id did not come in time when it
    was set up.
    """
    MockConfigEntry(domain=DOMAIN, version=3, data=tcp_data()).add_to_hass(hass)

    result = await _async_network_flow(hass, KAIFA_LONG)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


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
