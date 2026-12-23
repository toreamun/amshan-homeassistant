"""Tests for setting up a meter on a serial port."""

import asyncio
from contextlib import AbstractContextManager, ExitStack
import errno
import inspect
import os
from pathlib import Path
import socket
import sys
from typing import Any
from unittest.mock import MagicMock, patch

from han.serial_connection_factory import create_serial_message_connection
import probatio
import pytest
from pytest_homeassistant.common import MockConfigEntry
import serialx

from custom_components.amshan import config_flow
from custom_components.amshan.config_flow import _form_input, _stored_form
from custom_components.amshan.const import (
    CONF_CONNECTION_CONFIG,
    CONF_CONNECTION_TYPE,
    CONF_METER_INFO,
    CONF_TCP_HOST,
    CONF_TCP_PORT,
    DOMAIN,
    ConnectionType,
)

# The real function, imported before the tests patch it
from homeassistant.components.usb import get_serial_by_id as real_get_serial_by_id
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.data_entry_flow import (
    EVENT_DATA_ENTRY_FLOW_PROGRESSED,
    FlowResultType,
    section,
)
from homeassistant.helpers import config_validation as cv, selector

from . import (
    KAIFA_LONG,
    KAIFA_METER_INFO,
    KAIFA_SHORT,
    SERIAL_CONFIG,
    read_fixture_bytes,
)
from .flow import (
    ADVANCED_DEFAULTS,
    BY_ID,
    SERIAL_INPUT,
    Connect,
    async_form,
    async_serial_flow,
    async_serial_flow_with_meter,
    async_submit,
    async_wait_for_reading,
    by_id_of_usb0,
    fake_connection_factory,
    meter_on_port,
    only_once,
    patch_connection,
    patch_frame_wait,
    serial_config,
    shown_in_form,
    suggested_value,
    suggested_values,
)
from .frames import NOISE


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
        result = await async_serial_flow_with_meter(hass, KAIFA_LONG, port=port)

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
    result = await async_serial_flow_with_meter(hass, KAIFA_LONG, port=port)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Kaifa MA304H3E (serial)"
    assert result["data"][CONF_CONNECTION_TYPE] == ConnectionType.SERIAL.value
    assert result["data"][CONF_CONNECTION_CONFIG] == serial_config(port)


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
        result = await async_serial_flow_with_meter(hass, KAIFA_LONG, port=port)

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
    result = await async_form(hass, "serial_connection")
    with patch_connection(
        fake_connection_factory(None, error=ValueError("Invalid port"))
    ):
        result = await async_submit(
            hass, result["flow_id"], {**SERIAL_INPUT, "port": port}
        )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "serial_exception_general"}
    assert suggested_value(result, "port") == port


async def test_serial_flow_shows_errors_of_both_host_and_port_once_on_the_port(
    hass: HomeAssistant,
) -> None:
    """Errors in both the host and the port of the URL give one error on the port."""
    result = await async_serial_flow_with_meter(
        hass, KAIFA_LONG, port="socket://meter lan:0"
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"port": "voluptuous_serial_port"}


async def test_serial_flow_shows_the_socket_url_again_after_an_error(
    hass: HomeAssistant,
) -> None:
    """The form shown again has the URL as entered, not a host and port."""
    result = await async_serial_flow_with_meter(
        hass, KAIFA_LONG, port="socket://192.0.2.10:0"
    )

    assert result["errors"] == {"port": "voluptuous_serial_port"}
    assert suggested_value(result, "port") == "socket://192.0.2.10:0"


@pytest.mark.usefixtures("mock_meter_connection")
async def test_serial_flow_stores_a_plain_socket_url_without_the_advanced_settings(
    hass: HomeAssistant,
) -> None:
    """The settings of the serial port are not used, so they are not checked.

    The server at the host sets the baud rate and parity of the meter.
    """
    result = await async_form(hass, "serial_connection")
    with patch_connection(fake_connection_factory(KAIFA_LONG)):
        result = await async_submit(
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


async def test_serial_flow_shows_a_failed_connection_of_a_plain_socket_url(
    hass: HomeAssistant,
) -> None:
    """A plain socket:// URL that cannot connect shows the network error."""
    result = await async_serial_flow(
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
    result = await async_serial_flow(hass, error, port)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "serial_connection"
    assert result["errors"] == {"base": expected}


async def test_serial_flow_removes_blanks_around_the_port(hass: HomeAssistant) -> None:
    """Blanks around the port, as from a paste, are not part of the port."""
    configs: list[dict[str, Any]] = []
    fake = fake_connection_factory(None, error=FileNotFoundError(errno.ENOENT, "Gone"))

    def get_connection_factory(
        config: dict[str, Any], queue: asyncio.Queue, *_: object
    ) -> Connect:
        configs.append(config)
        return fake(config, queue)

    result = await async_form(hass, "serial_connection")
    with patch_connection(get_connection_factory):
        result = await async_submit(
            hass, result["flow_id"], {"port": " rfc2217://meter.lan:3001\t"}
        )

    assert [config["port"] for config in configs] == ["rfc2217://meter.lan:3001"]
    # A network URL, so the error is that of a connection
    assert result["errors"] == {"base": "cannot_connect"}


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

    result = await async_form(hass, "serial_connection")
    entered = str(by_id / "usb-meter")
    with patch(
        "custom_components.amshan.metercon.han_serial.create_serial_message_connection",
        side_effect=open_serial,
    ):
        # No parity, as it cannot be set on a pseudo terminal
        result = await async_submit(
            hass, result["flow_id"], {"port": entered, "advanced": {"parity": "n"}}
        )
        try:
            assert result["type"] is FlowResultType.CREATE_ENTRY
            await asyncio.wait_for(opened_by_entry.wait(), 5)
        finally:
            # Unload before the pseudo terminal goes, also when the test fails
            for entry in hass.config_entries.async_entries(DOMAIN):
                assert await hass.config_entries.async_unload(entry.entry_id)
            await async_wait_for_reading(hass)

    # Tried by the setup, and then opened by the entry without waiting for the lock
    assert outcomes == ["opened", "opened"]


async def test_serial_flow_that_fails_at_once_tries_once_and_shows_the_form(
    hass: HomeAssistant,
) -> None:
    """A connection that fails at once is tried once, and the form shows the error.

    Home Assistant sends the input to the form step again if the reading step
    returns progress_done at once, so the reading must not be done before it.
    """
    tried: list[object] = []
    result = await async_form(hass, "serial_connection")
    with patch_connection(
        only_once(
            fake_connection_factory(
                None, error=FileNotFoundError(errno.ENOENT, "Gone")
            ),
            tried,
            "The port is tried again",
        ),
    ):
        result = await async_submit(hass, result["flow_id"], SERIAL_INPUT)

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


@pytest.mark.usefixtures("mock_meter_connection")
async def test_serial_flow_tells_what_it_waits_for(hass: HomeAssistant) -> None:
    """The progress tells that it connects, waits for data, and for the meter id."""
    result = await async_form(hass, "serial_connection")
    with patch_connection(
        fake_connection_factory([(0.2, KAIFA_SHORT), (0.6, KAIFA_LONG)])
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
    result = await async_form(hass, "serial_connection")
    with patch_connection(fake_connection_factory(KAIFA_LONG, delay=0.05)):
        seen, _ = await _async_progress_seen(
            hass, result["flow_id"], {**SERIAL_INPUT, "port": port}
        )

    assert seen
    assert all("SECRET" not in str(placeholders) for _, placeholders in seen)
    assert seen[0][1]["connection"] == (
        "`esphome://meter.lan/?port_name=han&key=REDACTED`"
    )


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
    result = await async_form(hass, "serial_connection")
    with patch_connection(fake_connection_factory(KAIFA_LONG)):
        result = await async_submit(hass, result["flow_id"], user_input)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_CONNECTION_CONFIG] == {
        **serial_config("/dev/ttyUSB0"),
        "parity": parity,
    }


async def test_serial_form_has_a_port_selector_and_the_advanced_settings(
    hass: HomeAssistant,
) -> None:
    """The port is chosen or entered, and the rest are in a collapsed section.

    The section has the defaults an earlier version suggested, except for the baud
    rate and parity, which are found by trying.
    """
    result = await async_form(hass, "serial_connection")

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


@pytest.mark.xfail(
    strict=True, reason="The field shows the value auto, not the text of the option"
)
@pytest.mark.parametrize("entered", ["Auto", "auto", "AUTO"])
def test_automatic_baud_rate_is_shown_as_auto(entered: str) -> None:
    """The field of a baud rate of one's own shows the value, not the option text.

    It is stored in lower case, as before.
    """
    advanced = config_flow.SERIAL_SCHEMA.schema[config_flow.SECTION_ADVANCED].schema
    baudrate = advanced.schema["baudrate"]
    stored = _stored_form(
        ConnectionType.SERIAL,
        {"port": "/dev/ttyUSB0", "advanced": {"baudrate": entered}},
    ).config

    assert baudrate.config["options"][0] == "Auto"
    assert advanced({})["baudrate"] == "Auto"
    assert stored["baudrate"] == "auto"
    assert _form_input(ConnectionType.SERIAL, stored)["advanced"]["baudrate"] == "Auto"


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
        await async_form(hass, "serial_connection")

    serial_for_url.assert_not_called()


@pytest.mark.usefixtures("mock_meter_connection")
async def test_serial_flow_stores_the_advanced_settings_as_before(
    hass: HomeAssistant,
) -> None:
    """The settings of the section are stored next to the port, as numbers.

    An entry has the same data as one set up by an earlier version.
    """
    result = await async_form(hass, "serial_connection")
    advanced = {
        "baudrate": "115200",
        "parity": "e",
        "bytesize": "7",
        "stopbits": "1.5",
        "xonxoff": True,
        "rtscts": True,
        "dsrdtr": True,
    }
    with patch_connection(fake_connection_factory(KAIFA_LONG)):
        result = await async_submit(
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
    result = await async_form(hass, "serial_connection")
    with patch_connection(fake_connection_factory(KAIFA_LONG)):
        result = await async_submit(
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
    result = await async_form(hass, "serial_connection")
    with patch_connection() as get_connection_factory:
        result = await async_submit(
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
    result = await async_form(hass, "serial_connection")
    # Not the default parity, so that the form shows what was chosen
    advanced = {**ADVANCED_DEFAULTS, "baudrate": "115200", "parity": "o"}
    with patch_connection(
        fake_connection_factory(None, error=FileNotFoundError(errno.ENOENT, "Gone"))
    ):
        result = await async_submit(
            hass, result["flow_id"], {"port": "/dev/ttyUSB7", "advanced": advanced}
        )

    assert result["errors"] == {"base": "serial_exception_errno_2"}
    assert suggested_value(result, "port") == "/dev/ttyUSB7"
    assert suggested_values(result["data_schema"].schema["advanced"].schema) == (
        advanced
    )


async def test_serial_form_shows_the_defaults_in_the_section(
    hass: HomeAssistant,
) -> None:
    """The fields of the section show their defaults, as the section has none.

    The frontend shows the default of a section before what is in its fields.
    """
    result = await async_form(hass, "serial_connection")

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
    result = await async_form(hass, "serial_connection")
    with patch_connection(fake_connection_factory(KAIFA_LONG)):
        result = await async_submit(hass, result["flow_id"], {"port": "/dev/ttyUSB0"})

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_CONNECTION_CONFIG] == {
        **SERIAL_CONFIG,
        "port": "/dev/ttyUSB0",
        "parity": "E",
    }


@pytest.mark.usefixtures("mock_meter_connection")
async def test_serial_flow_creates_entry(hass: HomeAssistant) -> None:
    """A serial port that receives a meter frame creates an entry.

    The byte size and stop bits come from the form as text, and are stored as numbers.
    """
    result = await async_serial_flow_with_meter(hass, KAIFA_LONG)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Kaifa MA304H3E (serial)"
    assert result["data"] == {
        "device": "/dev/ttyUSB0",
        CONF_CONNECTION_TYPE: ConnectionType.SERIAL.value,
        CONF_CONNECTION_CONFIG: serial_config("/dev/ttyUSB0"),
        CONF_METER_INFO: KAIFA_METER_INFO,
    }
    assert result["result"].unique_id == "kaifa-ma304h3e-7359992890941742"


@pytest.mark.usefixtures("mock_meter_connection")
async def test_serial_flow_stores_a_typed_port_by_id(
    hass: HomeAssistant,
) -> None:
    """A port typed as /dev/ttyUSB0 is stored by the link that does not change.

    The number of a USB adapter can change when it is plugged in again or the
    host starts, and the by-id link follows the adapter.
    """
    with patch(
        "homeassistant.components.usb.get_serial_by_id", side_effect=by_id_of_usb0
    ):
        result = await async_serial_flow_with_meter(hass, KAIFA_LONG)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_CONNECTION_CONFIG]["port"] == BY_ID


@pytest.mark.usefixtures("mock_meter_connection")
async def test_serial_flow_stores_a_typed_port_without_a_link_as_typed(
    hass: HomeAssistant,
) -> None:
    """A port with no by-id link, as in a container without it, is kept."""
    with patch(
        "homeassistant.components.usb.get_serial_by_id", side_effect=by_id_of_usb0
    ):
        result = await async_serial_flow_with_meter(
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
        result = await async_serial_flow_with_meter(
            hass, KAIFA_LONG, port="rfc2217://192.0.2.10:2217"
        )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_CONNECTION_CONFIG]["port"] == "rfc2217://192.0.2.10:2217"
    get_serial_by_id.assert_not_called()


def _old_serial_entry(hass: HomeAssistant, port: str) -> None:
    """Add an entry without a unique id, so its port is its own."""
    MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data={
            CONF_CONNECTION_TYPE: ConnectionType.SERIAL.value,
            CONF_CONNECTION_CONFIG: serial_config(port),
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
            side_effect=by_id_of_usb0,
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
        result = await async_serial_flow(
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
        result = await async_serial_flow_with_meter(hass, KAIFA_SHORT)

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
        result = await async_serial_flow_with_meter(hass, KAIFA_LONG)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_CONNECTION_CONFIG]["port"] == "/dev/ttyUSB0"


@pytest.mark.usefixtures("mock_meter_connection")
async def test_serial_flow_stores_a_port_with_blanks_by_id(
    hass: HomeAssistant,
) -> None:
    """The blanks are removed before the link is looked up."""
    with patch(
        "homeassistant.components.usb.get_serial_by_id", side_effect=by_id_of_usb0
    ):
        result = await async_serial_flow_with_meter(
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


async def test_serial_form_shows_the_advanced_settings_after_an_error(
    hass: HomeAssistant,
) -> None:
    """The section shows what was entered, and not its defaults, after an error."""
    result = await async_form(hass, "serial_connection")
    assert shown_in_form(result["data_schema"])["advanced"] == ADVANCED_DEFAULTS
    entered = {**ADVANCED_DEFAULTS, "baudrate": "115200", "parity": "o"}

    with patch_connection(
        fake_connection_factory(None, error=FileNotFoundError(errno.ENOENT, "Gone"))
    ):
        result = await async_submit(
            hass, result["flow_id"], {"port": "/dev/ttyUSB0", "advanced": entered}
        )

    assert result["errors"] == {"base": "serial_exception_errno_2"}
    assert shown_in_form(result["data_schema"])["advanced"] == entered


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

    result = await async_form(hass, "serial_connection")
    with (
        _short_search,
        patch_connection(meter_on_port(sends, opened)),
        patch.object(config_flow.AmsHanConfigFlow, "_phase_changed", phase_changed),
    ):
        result = await async_submit(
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
    result = await async_form(hass, "serial_connection")
    with (
        _short_search,
        patch_connection(meter_on_port(sends, [])),
    ):
        result = await async_submit(
            hass, result["flow_id"], {"port": "/dev/ttyUSB0", "advanced": {}}
        )

    assert result["errors"] == {"base": error}
    assert shown_in_form(result["data_schema"])["advanced"] == ADVANCED_DEFAULTS


async def test_chosen_settings_that_do_not_work_are_not_replaced(
    hass: HomeAssistant,
) -> None:
    """Only what is automatic is tried."""
    sends = {(9600, "N"): NOISE, (2400, "E"): read_fixture_bytes(KAIFA_LONG)}
    advanced = {"baudrate": "9600", "parity": "n"}
    result = await async_form(hass, "serial_connection")
    with (
        patch_frame_wait(0.05),
        patch_connection(meter_on_port(sends, [])),
        patch(
            "custom_components.amshan.config_flow.async_find_settings"
        ) as find_settings,
    ):
        result = await async_submit(
            hass, result["flow_id"], {"port": "/dev/ttyUSB0", "advanced": advanced}
        )

    assert result["errors"] == {"base": "unreadable_data"}
    find_settings.assert_not_called()


async def test_a_port_that_cannot_be_changed_is_an_error_and_is_closed(
    hass: HomeAssistant,
) -> None:
    """An adapter that is unplugged during the search ends it."""
    result = await async_form(hass, "serial_connection")
    transport = MagicMock(spec=asyncio.Transport)

    get_connection_factory = fake_connection_factory(None, transport=transport)

    with (
        patch_connection(get_connection_factory),
        patch(
            "custom_components.amshan.config_flow.async_find_settings",
            side_effect=OSError(errno.EIO, "Input/output error"),
        ),
    ):
        result = await async_submit(hass, result["flow_id"], {"port": "/dev/ttyUSB0"})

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
