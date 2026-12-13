"""Tests for the config flow and options flow."""

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import nullcontext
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
from han.serial_connection_factory import create_serial_message_connection
import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_mqtt_message
from pytest_homeassistant.typing import MqttMockHAClient
import pytest_socket
import serialx

from custom_components.amshan import ConnectionType, config_flow, metercon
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
    CONF_SERIAL_PORT,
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
    SERIAL_CONFIG,
    async_receive,
    frames,
    read_fixture_bytes,
    read_hdlc_fixture,
    tcp_data,
)
from .test_entity_names import LANGUAGES, _translations

KAIFA_LONG = "issue055_kaifa_hdlc_15.hex"
KAIFA_SHORT = "issue055_kaifa_hdlc_3.hex"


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


def _closed_protocol() -> MagicMock:
    """Return a protocol whose connection is lost as soon as it is closed."""
    done: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    done.set_result(None)
    return MagicMock(done=done)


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
            return MagicMock(spec=asyncio.Transport), _closed_protocol()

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
        result["flow_id"], {"next_step_id": "network_connection"}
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
            result["flow_id"], {"next_step_id": "serial_connection"}
        )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "serial_connection"
    assert result["errors"] == {}
    assert result["data_schema"]({})["port"] == ""


@pytest.mark.parametrize(
    ("entries", "error", "expected"),
    [
        (["usb-meter"], None, "usb-meter"),
        (["usb-meter"], OSError(errno.EBUSY, "Locked by another process"), None),
        (["usb-meter"], PermissionError(errno.EACCES, "Permission denied"), None),
        (["usb-meter"], serialx.SerialException("Not a serial port"), None),
        # The search only suggests a port, so no error may stop the form
        (["usb-meter"], RuntimeError("termios2 speed fields are zero"), None),
        (["usb-meter"], ValueError("Invalid setting"), None),
        ([], None, None),
        (["not-a-link"], None, None),
    ],
    ids=[
        "opens",
        "busy",
        "no-access",
        "serial-error",
        "runtime-error",
        "value-error",
        "empty",
        "no-symlink",
    ],
)
def test_first_available_serial(
    tmp_path: Path,
    entries: list[str],
    error: Exception | None,
    expected: str | None,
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
    port = MagicMock()
    port.__enter__.side_effect = error

    with (
        patch("custom_components.amshan.config_flow.Path", return_value=by_id),
        patch(
            "custom_components.amshan.config_flow.serialx.serial_for_url",
            return_value=port,
        ) as serial_for_url,
    ):
        result = AmsHanConfigFlow._try_get_first_available_serial()  # noqa: SLF001

    assert result == (str(by_id / expected) if expected else None)
    if expected:
        # Opened with a lock, as making the port object does not open it
        serial_for_url.assert_called_once_with(str(by_id / expected), exclusive=True)
        port.__enter__.assert_called_once_with()
        port.__exit__.assert_called_once_with(None, None, None)


def test_first_available_serial_skips_busy_port(tmp_path: Path) -> None:
    """A busy port is skipped, and the next one that opens is suggested and closed."""
    by_id = tmp_path / "by-id"
    by_id.mkdir()
    for name in ("usb-a", "usb-b"):
        (by_id / name).symlink_to(tmp_path)
    busy, free = MagicMock(), MagicMock()
    busy.__enter__.side_effect = OSError(errno.EBUSY, "Locked by another process")

    with (
        patch("custom_components.amshan.config_flow.Path", return_value=by_id),
        patch(
            "custom_components.amshan.config_flow.serialx.serial_for_url",
            side_effect=[busy, free],
        ) as serial_for_url,
    ):
        result = AmsHanConfigFlow._try_get_first_available_serial()  # noqa: SLF001

    # The folder order is not fixed, so the second device tried is the one to suggest
    assert serial_for_url.call_count == 2
    assert result == serial_for_url.call_args_list[1].args[0]
    free.__enter__.assert_called_once_with()
    free.__exit__.assert_called_once_with(None, None, None)


def test_first_available_serial_skips_port_that_does_not_close(
    tmp_path: Path,
) -> None:
    """A port that opens but fails when it is closed is not suggested."""
    by_id = tmp_path / "by-id"
    by_id.mkdir()
    (by_id / "usb-meter").symlink_to(tmp_path)
    port = MagicMock()
    port.__exit__.side_effect = OSError(errno.EIO, "Input/output error")

    with (
        patch("custom_components.amshan.config_flow.Path", return_value=by_id),
        patch(
            "custom_components.amshan.config_flow.serialx.serial_for_url",
            return_value=port,
        ),
    ):
        result = AmsHanConfigFlow._try_get_first_available_serial()  # noqa: SLF001

    assert result is None


@pytest.mark.skipif(
    sys.platform != "linux", reason="Counts the open files of the process on Linux"
)
def test_first_available_serial_leaves_no_file_open(
    tmp_path: Path, by_id: Path
) -> None:
    """A device that opens as a file but is no serial port is closed again."""
    not_a_port = tmp_path / "ttyUSB0"
    not_a_port.touch()
    (by_id / "usb-meter").symlink_to(not_a_port)
    # Keep the port objects, as serialx closes the file of one that is deleted
    ports = []

    def serial_for_url(*args: Any, **kwargs: Any) -> Any:
        ports.append(port := real_serial_for_url(*args, **kwargs))
        return port

    real_serial_for_url = serialx.serial_for_url
    open_files = set(Path("/proc/self/fd").iterdir())

    with patch(
        "custom_components.amshan.config_flow.serialx.serial_for_url", serial_for_url
    ):
        result = AmsHanConfigFlow._try_get_first_available_serial()  # noqa: SLF001

    assert result is None
    assert len(ports) == 1
    assert set(Path("/proc/self/fd").iterdir()) == open_files


@pytest.mark.parametrize(
    ("error", "level"),
    [
        (OSError(errno.EBUSY, "Locked by another process"), logging.DEBUG),
        (serialx.SerialException("Not a serial port"), logging.DEBUG),
        # An error that is not about the port, such as a changed serialx
        (TypeError("unexpected keyword argument 'exclusive'"), logging.WARNING),
    ],
    ids=["busy", "serial-error", "type-error"],
)
def test_first_available_serial_logs_an_unexpected_error_as_a_warning(
    by_id: Path, caplog: pytest.LogCaptureFixture, error: Exception, level: int
) -> None:
    """A port that cannot be opened is logged for debugging, other errors are shown."""
    caplog.set_level(logging.DEBUG)
    (by_id / "usb-meter").symlink_to(by_id)

    with patch(
        "custom_components.amshan.config_flow.serialx.serial_for_url",
        side_effect=error,
    ):
        result = AmsHanConfigFlow._try_get_first_available_serial()  # noqa: SLF001

    assert result is None
    [record] = [
        r for r in caplog.records if r.name == "custom_components.amshan.config_flow"
    ]
    assert record.levelno == level
    assert "usb-meter" in record.getMessage()


@pytest.mark.skipif(
    sys.platform != "linux" or os.geteuid() == 0,
    reason="Needs a port the user may not open, and root may open any port",
)
async def test_serial_port_without_access(pty: tuple[int, str], by_id: Path) -> None:
    """A real port the user may not open shows how to get access."""
    _, port = pty
    os.chmod(port, 0)  # noqa: PTH101
    (by_id / "usb-meter").symlink_to(port)
    validation = ConfigFlowValidation()

    result = await validation._async_validate_device_connection(  # noqa: SLF001
        {**SERIAL_CONFIG, "port": port}
    )

    assert result is None
    assert validation.errors == {"base": "serial_permission_denied"}
    assert AmsHanConfigFlow._try_get_first_available_serial() is None  # noqa: SLF001


@pytest.mark.skipif(
    sys.platform != "linux", reason="Opens a pseudo terminal, tried on Linux only"
)
def test_first_available_serial_suggests_a_port_that_opens(tmp_path: Path) -> None:
    """A port that is there and free is suggested, and one that is gone is not."""
    controller, device = os.openpty()
    by_id = tmp_path / "by-id"
    by_id.mkdir()
    gone = by_id / "usb-gone"
    gone.symlink_to(tmp_path / "ttyUSB0")
    try:
        with patch("custom_components.amshan.config_flow.Path", return_value=by_id):
            # Only a device that is unplugged, whose link udev has not removed yet
            assert AmsHanConfigFlow._try_get_first_available_serial() is None  # noqa: SLF001

            gone.unlink()
            (by_id / "usb-meter").symlink_to(os.ttyname(device))
            result = AmsHanConfigFlow._try_get_first_available_serial()  # noqa: SLF001

        assert result == str(by_id / "usb-meter")
        # The port is closed again, so that it can be opened and locked
        with serialx.serial_for_url(os.ttyname(device), exclusive=True):
            pass
    finally:
        os.close(device)
        os.close(controller)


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
    in_use = serialx.serial_for_url(os.ttyname(device), baudrate=2400, exclusive=True)
    in_use.open()
    try:
        with patch("custom_components.amshan.config_flow.Path", return_value=by_id):
            result = AmsHanConfigFlow._try_get_first_available_serial()  # noqa: SLF001

        assert result is None
        assert termios.tcgetattr(in_use.fileno())[4] == termios.B2400
    finally:
        in_use.close()
        os.close(device)
        os.close(controller)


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
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    with patch(
        "custom_components.amshan.config_flow.Path", return_value=Path("missing")
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": "serial_connection"}
        )
    assert result["step_id"] == "serial_connection"
    with patch(
        "custom_components.amshan.config_flow.get_connection_factory",
        _fake_connection_factory(None, error=error),
    ):
        return await hass.config_entries.flow.async_configure(
            result["flow_id"], {"port": port}
        )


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
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "network_connection"}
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
        result["flow_id"], {"next_step_id": "hass_mqtt_connection"}
    )
    assert result["step_id"] == "hass_mqtt_connection"
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {"mqtt_topics": topics}
    )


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
        entered=" han/b , ,han/a,han/b,",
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
    entered: str | None = None,
) -> dict:
    """Run the config flow for MQTT, and send payload once it has subscribed.

    The topics entered are subscribe_topic, unless entered is given.
    """
    flow = asyncio.create_task(_async_mqtt_flow(hass, entered or subscribe_topic))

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
    transport = MagicMock(spec=asyncio.Transport)

    def get_connection_factory(_config: object, _queue: asyncio.Queue) -> Connect:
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

    def get_connection_factory(_config: object, queue: asyncio.Queue) -> Connect:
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

    def get_connection_factory(config: dict[str, Any], queue: asyncio.Queue) -> Connect:
        configs.append(config)
        return fake(config, queue)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    with patch(
        "custom_components.amshan.config_flow.Path", return_value=Path("missing")
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": "serial_connection"}
        )
    with patch(
        "custom_components.amshan.config_flow.get_connection_factory",
        get_connection_factory,
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"port": " socket://meter.lan:3001\t"}
        )

    assert [config["port"] for config in configs] == ["socket://meter.lan:3001"]
    # A network URL, so the error is that of a connection
    assert result["errors"] == {"base": "cannot_connect"}


@pytest.mark.parametrize(
    ("baudrate", "errors"),
    [
        (49, {"baudrate": "voluptuous_baudrate"}),
        (50, {}),
        (2400, {}),
        (4_000_000, {}),
        (4_000_001, {"baudrate": "voluptuous_baudrate"}),
        (24_000_000_000, {"baudrate": "voluptuous_baudrate"}),
    ],
)
def test_baud_rate_schema(baudrate: int, errors: dict[str, str]) -> None:
    """The baud rate field takes a rate a serial port can have."""
    validation = ConfigFlowValidation()

    validation._validate_schema(  # noqa: SLF001
        ConnectionType.SERIAL, {"port": "/dev/ttyUSB0", "baudrate": baudrate}
    )

    assert validation.errors == errors


async def test_serial_flow_with_a_baud_rate_out_of_range(hass: HomeAssistant) -> None:
    """A baud rate out of range is an error of the field, before any port is opened."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    with patch(
        "custom_components.amshan.config_flow.Path", return_value=Path("missing")
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": "serial_connection"}
        )
    with patch(
        "custom_components.amshan.config_flow.get_connection_factory"
    ) as get_connection_factory:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"port": "/dev/ttyUSB0", "baudrate": 24_000_000_000}
        )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"baudrate": "voluptuous_baudrate"}
    get_connection_factory.assert_not_called()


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
            "baudrate",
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
    """The whole flow with a real port: found, tried, and opened by the new entry."""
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
        # The meter sends a frame
        os.write(controller, read_fixture_bytes(KAIFA_LONG))
        return result

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "serial_connection"}
    )
    suggested = result["data_schema"]({})["port"]
    assert suggested == str(by_id / "usb-meter")
    with patch(
        "custom_components.amshan.metercon.han_serial.create_serial_message_connection",
        side_effect=open_serial,
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"port": suggested}
        )
        try:
            assert result["type"] is FlowResultType.CREATE_ENTRY
            await asyncio.wait_for(opened_by_entry.wait(), 5)
        finally:
            # Unload before the pseudo terminal goes, also when the test fails
            for entry in hass.config_entries.async_entries(DOMAIN):
                assert await hass.config_entries.async_unload(entry.entry_id)
            await hass.async_block_till_done()

    # Tried by the setup, and then opened by the entry without waiting for the lock
    assert outcomes == ["opened", "opened"]


async def test_device_connection_that_does_not_close_is_not_waited_for() -> None:
    """A connection that is never reported closed does not stop the setup."""
    transport = MagicMock(spec=asyncio.Transport)
    never_done: asyncio.Future[None] = asyncio.get_running_loop().create_future()

    def get_connection_factory(_config: object, _queue: asyncio.Queue) -> Connect:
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

    def get_connection_factory(_config: object, _queue: asyncio.Queue) -> Connect:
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

    def get_connection_factory(_config: object, queue: asyncio.Queue) -> Connect:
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
    assert validation.errors == ({} if meter_found else {"base": "cannot_connect"})
    [record] = [r for r in caplog.records if "not closed" in r.getMessage()]
    assert record.levelno == level


async def test_mqtt_flow_mqtt_not_loaded(hass: HomeAssistant) -> None:
    """Choosing MQTT before the MQTT integration is loaded shows that it is missing."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "hass_mqtt_connection"}
    )

    # The form, so that it can be sent again once MQTT is set up
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "hass_mqtt_connection"
    assert result["errors"] == {"base": "mqtt_not_available"}

    # Sent while MQTT is still missing, it is not tried
    with patch("homeassistant.components.mqtt.async_subscribe") as subscribe:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_MQTT_TOPICS: "han/meter"}
        )

    assert result["errors"] == {"base": "mqtt_not_available"}
    subscribe.assert_not_called()


# The form gives the byte size and stop bits as text
SERIAL_INPUT = {**_serial_config("/dev/ttyUSB0"), "bytesize": "8", "stopbits": "1"}


async def _async_serial_flow_with_meter(
    hass: HomeAssistant,
    tmp_path: Path,
    fixture: str | list[str] | None,
    port: str = "/dev/ttyUSB0",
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
            result["flow_id"], {"next_step_id": "serial_connection"}
        )
    assert result["step_id"] == "serial_connection"
    with patch(
        "custom_components.amshan.config_flow.get_connection_factory",
        _fake_connection_factory(fixture),
    ):
        return await hass.config_entries.flow.async_configure(
            result["flow_id"], {**SERIAL_INPUT, "port": port}
        )


@pytest.mark.usefixtures("mock_meter_connection")
async def test_serial_flow_creates_entry(hass: HomeAssistant, tmp_path: Path) -> None:
    """A serial port that receives a meter frame creates an entry.

    The byte size and stop bits come from the form as text, and are stored as numbers.
    """
    result = await _async_serial_flow_with_meter(hass, tmp_path, KAIFA_LONG)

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
        result = await _async_mqtt_flow(hass, "han/meter")

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "timeout_read_messages"}


@pytest.mark.parametrize("topics", ["", " ", " , ,"])
async def test_mqtt_flow_rejects_no_topic(hass: HomeAssistant, topics: str) -> None:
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
            CONF_CONNECTION_CONFIG: {
                **_serial_config("/dev/ttyUSB0"),
                "baudrate": 9600,
            },
        },
    ).add_to_hass(hass)

    with patch("custom_components.amshan.config_flow.MAX_FRAME_WAIT_TIME", 0.01):
        result = await _async_serial_flow_with_meter(hass, tmp_path, KAIFA_SHORT)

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
    assert result["reason"] == "already_configured"


@pytest.mark.usefixtures("mock_meter_connection")
async def test_serial_flow_without_meter_id_on_a_network_connection_in_use(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    """A serial port URL to a host and port in use as a network entry is in use."""
    MockConfigEntry(domain=DOMAIN, version=3, data=tcp_data()).add_to_hass(hass)

    with patch("custom_components.amshan.config_flow.MAX_FRAME_WAIT_TIME", 0.01):
        result = await _async_serial_flow_with_meter(
            hass, tmp_path, KAIFA_SHORT, port="socket://192.0.2.10:3001"
        )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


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
        ConfigFlowValidation, "async_validate_connection_input", autospec=True
    ) as validate:
        result = await _async_network_flow(hass, KAIFA_LONG)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    validate.assert_not_called()


@pytest.mark.usefixtures("mock_meter_connection")
async def test_network_flow_can_be_tried_again_after_an_unexpected_error(
    hass: HomeAssistant,
) -> None:
    """After an unexpected error while reading, the same form can be sent again."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "network_connection"}
    )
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
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], tcp_data()[CONF_CONNECTION_CONFIG]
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
    tmp_path: Path,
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
        hass, tmp_path, KAIFA_LONG, port="socket://192.0.2.10:3001"
    )

    assert result["type"] is expected
    if expected is FlowResultType.ABORT:
        assert result["reason"] == "already_configured"


@pytest.mark.usefixtures("mock_meter_connection")
async def test_serial_flow_without_meter_id_on_a_network_connection_by_ipv6(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    """An IPv6 address in a serial port URL is the address of a network entry."""
    data = tcp_data()
    data[CONF_CONNECTION_CONFIG][CONF_TCP_HOST] = "2001:db8::1"
    MockConfigEntry(domain=DOMAIN, version=3, data=data).add_to_hass(hass)

    with patch("custom_components.amshan.config_flow.MAX_FRAME_WAIT_TIME", 0.01):
        result = await _async_serial_flow_with_meter(
            hass, tmp_path, KAIFA_SHORT, port="socket://[2001:DB8:0::1]:3001"
        )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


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
