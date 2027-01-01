"""Tests for the flow that sets up an entry."""

import asyncio
from contextlib import nullcontext
import errno
import logging
from pathlib import Path
import re
import socket
import subprocess
import sys
from unittest.mock import MagicMock, patch

from han import autodecoder
import probatio
import pytest
from pytest_homeassistant.common import async_capture_events, async_fire_mqtt_message
from pytest_homeassistant.typing import MqttMockHAClient

from custom_components.amshan import config_flow
from custom_components.amshan.config_flow import FormError, MeterReader, ReadResult
from custom_components.amshan.connecting import ConnectError, connection_error
from custom_components.amshan.const import (
    CONF_CONNECTION_CONFIG,
    CONF_CONNECTION_TYPE,
    CONF_METER_INFO,
    CONF_MQTT_TOPICS,
    CONF_SERIAL_PORT,
    CONF_TCP_HOST,
    CONF_TCP_PORT,
    DOMAIN,
    ConnectionType,
)
from homeassistant.components import mqtt
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import (
    EVENT_DATA_ENTRY_FLOW_PROGRESS_UPDATE,
    FlowResultType,
    UnknownFlow,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import selector, typing as typing_helpers

from . import (
    COMPONENT,
    KAIFA_LONG,
    KAIFA_METER_INFO,
    KAIFA_SHORT,
    LANGUAGES,
    frames,
    read_fixture_bytes,
    read_hdlc_fixture,
    tcp_data,
    translations,
)
from .flow import (
    MENU_OPTIONS,
    READ_METER_TASK,
    SERIAL_INPUT,
    Connect,
    async_form,
    async_mqtt_flow,
    async_mqtt_flow_receiving,
    async_network_flow,
    async_submit,
    async_wait_for_reading,
    fake_connection_factory,
    only_once,
    patch_connection,
    patch_frame_wait,
    patch_read,
    read_result,
    serial_config,
    suggested_value,
    suggested_values,
)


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


def _amshan_deprecations(code: str) -> tuple[list[str], str]:
    """Run the code in a new Python; return the deprecations told of amshan, and all.

    Warnings of other packages, such as those Home Assistant itself imports, are
    left out, also when their path has amshan in it.
    """
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", f"import logging; logging.basicConfig(); {code}"],
        capture_output=True,
        check=False,
        cwd=Path(__file__).parents[1],
        text=True,
    )
    assert result.returncode == 0, result.stderr
    # "was used from amshan", or the module for deprecated members of a class,
    # whichever issue tracker Home Assistant then points to
    told = re.compile(r"\bfrom amshan\b|\bcustom_components\.amshan\b")
    lines = result.stderr.splitlines()
    return [line for line in lines if "deprecated" in line and told.search(line)], (
        result.stderr
    )


def test_config_flow_uses_no_deprecated_constants() -> None:
    """Importing the integration makes Home Assistant log no deprecation of amshan.

    The platforms too, as a deprecated member of an entity is told of when its
    class is made.
    """
    modules = ("config_flow", "diagnostics", "repairs", "sensor")
    code = "; ".join(f"import custom_components.amshan.{name}" for name in modules)
    told, stderr = _amshan_deprecations(code)
    assert not told, stderr


@pytest.mark.skipif(
    not hasattr(typing_helpers, "Undefined"),
    reason="UNDEFINED is deprecated from Home Assistant 2026.12",
)
def test_a_deprecation_told_of_amshan_is_found() -> None:
    """A deprecated alias used from a module of amshan is found by the test above."""
    code = (
        "import pathlib, custom_components.amshan as amshan; "
        "path = str(pathlib.Path(amshan.__file__).with_name('_probe.py')); "
        "probe = 'import homeassistant.helpers.typing as t; t.UNDEFINED'; "
        "module = {'__name__': 'custom_components.amshan._probe'}; "
        "exec(compile(probe, path, 'exec'), module)"
    )
    told, stderr = _amshan_deprecations(code)
    assert [line for line in told if "UNDEFINED" in line], stderr


async def test_network_form_has_a_host_and_a_port(hass: HomeAssistant) -> None:
    """The host is text, and the port a whole number from 1 to 65535."""
    result = await async_form(hass, "network_connection")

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
    result = await async_form(hass, "network_connection")

    [port] = [key for key in result["data_schema"].schema if key == "port"]
    assert isinstance(port, probatio.Optional)
    assert port.default is probatio.UNDEFINED
    assert port.description is None


async def test_network_flow_refuses_a_missing_port(hass: HomeAssistant) -> None:
    """The form does not require it, so it is checked when the form is sent."""
    result = await async_form(hass, "network_connection")
    with patch_connection() as get_connection_factory:
        result = await async_submit(hass, result["flow_id"], {"host": "192.0.2.10"})

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"port": "voluptuous_port"}
    assert suggested_values(result["data_schema"]) == {
        "host": "192.0.2.10",
        "port": None,
    }
    get_connection_factory.assert_not_called()


@pytest.mark.usefixtures("mock_meter_connection")
async def test_network_flow_stores_the_port_as_a_whole_number(
    hass: HomeAssistant,
) -> None:
    """The number field gives a float, which is stored as the whole number."""
    result = await async_form(hass, "network_connection")
    with patch_connection(fake_connection_factory(KAIFA_LONG)):
        result = await async_submit(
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
    result = await async_form(hass, "network_connection")
    with patch_connection() as get_connection_factory:
        result = await async_submit(
            hass, result["flow_id"], {"host": "192.0.2.10", "port": port}
        )

    assert result["errors"] == {"port": "voluptuous_port"}
    get_connection_factory.assert_not_called()


async def test_network_form_keeps_what_was_entered_after_an_error(
    hass: HomeAssistant,
) -> None:
    """The form shown again with an error has the host and port entered."""
    result = await async_form(hass, "network_connection")
    with patch_connection(
        fake_connection_factory(
            None, error=ConnectionRefusedError(errno.ECONNREFUSED, "Refused")
        ),
    ):
        result = await async_submit(
            hass, result["flow_id"], {"host": "192.0.2.10", "port": 3002}
        )

    assert result["errors"] == {"base": "cannot_connect"}
    assert suggested_values(result["data_schema"]) == {
        "host": "192.0.2.10",
        "port": 3002,
    }


@pytest.mark.parametrize("language", LANGUAGES)
def test_network_form_explains_what_to_enter(language: str) -> None:
    """The step names ser2net, and that a URL such as rfc2217:// is a serial port."""
    step = translations(language)["config"]["step"]["network_connection"]

    assert "ser2net" in step["description"]
    assert "rfc2217://" in step["description"]


@pytest.mark.parametrize("delay", [0, 0.05], ids=["at-once", "while-waiting"])
@pytest.mark.usefixtures("mock_meter_connection")
async def test_network_flow_creates_entry(hass: HomeAssistant, delay: float) -> None:
    """A network connection that receives a meter frame creates an entry."""
    result = await async_network_flow(hass, KAIFA_LONG, delay)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Kaifa MA304H3E (network)"
    assert result["data"] == {**tcp_data(), CONF_METER_INFO: KAIFA_METER_INFO}
    assert result["result"].unique_id == "kaifa-ma304h3e-7359992890941742"


@pytest.mark.usefixtures("mock_meter_connection")
async def test_network_flow_waits_for_the_meter_id(hass: HomeAssistant) -> None:
    """A short list with the manufacturer but no meter id is not enough."""
    # A Kaifa meter sends a short list every two seconds and its id every ten
    result = await async_network_flow(hass, [KAIFA_SHORT, KAIFA_LONG])

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Kaifa MA304H3E (network)"
    assert result["result"].unique_id == "kaifa-ma304h3e-7359992890941742"


@pytest.mark.usefixtures("mock_meter_connection")
async def test_network_flow_waits_for_the_meter_id_past_many_short_lists(
    hass: HomeAssistant,
) -> None:
    """The meter id is found also after more short lists than the search count."""
    # More short lists than MAX_FRAME_SEARCH_COUNT, as when some cannot be decoded
    result = await async_network_flow(hass, [KAIFA_SHORT] * 7 + [KAIFA_LONG])

    assert result["result"].unique_id == "kaifa-ma304h3e-7359992890941742"


@pytest.mark.usefixtures("mock_meter_connection")
async def test_network_flow_without_meter_id_uses_the_manufacturer(
    hass: HomeAssistant,
) -> None:
    """A meter that sends no meter id is set up from the manufacturer alone."""
    with patch_frame_wait(0.01):
        result = await async_network_flow(hass, KAIFA_SHORT)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Kaifa (network)"
    assert result["result"].unique_id is None


async def test_network_flow_no_frames(hass: HomeAssistant) -> None:
    """A connection without meter frames shows an error after waiting."""
    with patch_frame_wait(0.01):
        result = await async_network_flow(hass, None)

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "timeout_read_messages"}


async def test_network_flow_connection_refused(hass: HomeAssistant) -> None:
    """A refused connection shows the connection error, without waiting for frames."""
    with patch.object(
        MeterReader, "_async_get_meter_info", autospec=True
    ) as get_meter_info:
        result = await async_network_flow(hass, None, error=ConnectionRefusedError())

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
    result = await async_network_flow(hass, None, error=error)

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}


async def _async_network_flow_with_host(hass: HomeAssistant, host: str) -> dict:
    """Run the config flow for a network connection to the given host."""
    result = await async_form(hass, "network_connection")
    config = {**tcp_data()[CONF_CONNECTION_CONFIG], "host": host}
    with patch_connection(fake_connection_factory(KAIFA_LONG)):
        return await async_submit(hass, result["flow_id"], config)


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


async def test_mqtt_form_takes_one_topic_in_each_field(hass: HomeAssistant) -> None:
    """The topics are a list of text fields."""
    hass.config.components.add("mqtt")
    result = await async_form(hass, "hass_mqtt_connection")

    topics = result["data_schema"].schema["mqtt_topics"]
    assert isinstance(topics, selector.TextSelector)
    assert topics.config["multiple"] is True
    with pytest.raises(probatio.Invalid):
        result["data_schema"]({"mqtt_topics": "han/a,han/b"})


async def test_mqtt_form_keeps_what_was_entered_after_an_error(
    hass: HomeAssistant,
) -> None:
    """The form shown again with an error has the topics entered."""
    result = await async_mqtt_flow(hass, ["han/meter", "han/#/meter"])

    assert result["errors"] == {"mqtt_topics": "invalid_subscribe_topic"}
    [key] = result["data_schema"].schema
    assert key.description == {"suggested_value": ["han/meter", "han/#/meter"]}


@pytest.mark.parametrize("language", LANGUAGES)
def test_mqtt_form_explains_what_to_enter(language: str) -> None:
    """The description of the topics has an example."""
    step = translations(language)["config"]["step"]["hass_mqtt_connection"]

    assert "pulse/publish" in step["data_description"]["mqtt_topics"]
    assert step["description"]


async def test_user_step_is_a_menu_of_the_connection_types(hass: HomeAssistant) -> None:
    """The first step is a menu of the three connection types, in this order."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )

    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == "user"
    assert result["menu_options"] == MENU_OPTIONS


@pytest.mark.usefixtures("skip_entry_setup")
async def test_mqtt_flow_creates_entry(
    hass: HomeAssistant, mqtt_mock: MqttMockHAClient
) -> None:
    """MQTT topics that receive a meter frame create an entry.

    The topics are stored without blanks, empty ones and repeats, in the order
    they were entered.
    """
    result = await async_mqtt_flow_receiving(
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
    result = await async_mqtt_flow(hass, ["han/meter", "han/#/meter"])

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"mqtt_topics": "invalid_subscribe_topic"}


async def test_mqtt_flow_mqtt_not_set_up(hass: HomeAssistant) -> None:
    """MQTT that is loaded but not set up shows that MQTT is not available."""
    with patch(
        "homeassistant.components.mqtt.async_subscribe",
        wraps=mqtt.async_subscribe,
    ) as subscribe:
        result = await async_mqtt_flow(hass, ["han/meter"])

    # The error comes from Home Assistant when subscribing, not from an earlier check
    subscribe.assert_called_once()
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "mqtt_not_available"}


async def test_mqtt_form_keeps_the_topics_when_mqtt_is_gone_after_reading(
    hass: HomeAssistant, mqtt_mock: MqttMockHAClient
) -> None:
    """MQTT gone while the meter is read shows the form with the topics entered."""

    async def read_meter(
        _reader: MeterReader, hass: HomeAssistant, *_args: object
    ) -> ReadResult:
        hass.config.components.remove(mqtt.DOMAIN)
        return read_result(error=FormError.MQTT_NOT_AVAILABLE)

    result = await async_form(hass, "hass_mqtt_connection")
    try:
        with patch_read(side_effect=read_meter):
            result = await async_submit(
                hass, result["flow_id"], {CONF_MQTT_TOPICS: ["han/a"]}
            )
    finally:
        hass.config.components.add(mqtt.DOMAIN)

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "mqtt_not_available"}
    assert suggested_value(result, CONF_MQTT_TOPICS) == ["han/a"]


async def test_mqtt_flow_failed_subscription_unsubscribes(hass: HomeAssistant) -> None:
    """Topics already subscribed are unsubscribed when a later one fails."""
    unsubscribe = MagicMock()
    with patch(
        "homeassistant.components.mqtt.async_subscribe",
        side_effect=[unsubscribe, HomeAssistantError("MQTT is not enabled")],
    ) as subscribe:
        result = await async_mqtt_flow(hass, ["han/a, han/b"])

    assert subscribe.await_count == 2
    assert result["errors"] == {"base": "mqtt_not_available"}
    unsubscribe.assert_called_once_with()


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
    result = await async_mqtt_flow_receiving(hass, mqtt_mock, "pulse/publish", envelope)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Kaifa MA304H3E (mqtt)"
    assert result["result"].unique_id == "kaifa-ma304h3e-7359992890941742"


@pytest.mark.usefixtures("skip_entry_setup")
async def test_mqtt_flow_reads_p1_telegrams_of_a_tibber_pulse_envelope(
    hass: HomeAssistant, mqtt_mock: MqttMockHAClient
) -> None:
    """A Tibber Pulse for P1 meters sends its telegrams in a compressed envelope."""
    telegram = frames.p1_readout("ABC5XYZ", ["1-0:1.8.0(000001.000*kWh)"])
    with patch_frame_wait(0.01):
        result = await async_mqtt_flow_receiving(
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
    with patch_frame_wait(0.01):
        result = await async_mqtt_flow_receiving(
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
    try_get_message = MeterReader._async_try_get_message  # noqa: SLF001
    with (
        patch_frame_wait(0.01),
        patch.object(
            MeterReader,
            "_async_try_get_message",
            autospec=True,
            side_effect=try_get_message,
        ) as get_message,
    ):
        result = await async_mqtt_flow_receiving(hass, mqtt_mock, "han/meter", telegram)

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
        result = await async_mqtt_flow_receiving(
            hass, mqtt_mock, "han/#", telegram, "han/meter"
        )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert not mqtt_mock.is_active_subscription("han/#")
    delays = [
        call.args[0] if call.args else call.kwargs.get("delay", 0)
        for call in sleep.call_args_list
    ]
    assert all(delay == 0 for delay in delays)


def test_port_error_names_the_ports_that_are_valid() -> None:
    """The error text in each language names the ports from 1 to 65535."""
    paths = sorted((COMPONENT / "translations").glob("*.json"))
    assert [path.stem for path in paths] == LANGUAGES
    for language in LANGUAGES:
        text = translations(language)["config"]["error"]["voluptuous_port"]
        assert re.findall(r"\d+", text) == ["1", "65535"], language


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

from custom_components.amshan import config_flow  # noqa: F401
from custom_components.amshan.connecting import connection_error

print(connection_error(Moved("unknown"), {"port": "hwgrep://0403:6001"}))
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


async def test_form_sent_again_while_the_port_closes_shows_the_error_of_the_reading(
    hass: HomeAssistant,
) -> None:
    """The error of the reading is shown when the port is closed.

    The form is sent again while the first is checked, and is still checked when the
    reading has failed and waits for the port to close.
    """
    result = await async_form(hass, "network_connection")
    flow_id = result["flow_id"]
    lookups: dict[str, asyncio.Event] = {
        "a.lan": asyncio.Event(),
        "b.lan": asyncio.Event(),
    }
    looking_up = {host: asyncio.Event() for host in lookups}

    async def getaddrinfo(host: str, *_args: object, **_kwargs: object) -> list:
        looking_up[host].set()
        await lookups[host].wait()
        return [object()]

    closed: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    close_called = asyncio.Event()
    transport = MagicMock(spec=asyncio.Transport)
    transport.close.side_effect = close_called.set

    get_connection_factory = fake_connection_factory(
        None, transport=transport, protocol=MagicMock(done=closed)
    )

    def send(host: str) -> asyncio.Task:
        return asyncio.create_task(
            hass.config_entries.flow.async_configure(
                flow_id, {CONF_TCP_HOST: host, CONF_TCP_PORT: 3001}
            )
        )

    with (
        patch.object(hass.loop, "getaddrinfo", getaddrinfo),
        patch_connection(get_connection_factory),
        patch_frame_wait(0.01),
    ):
        first = send("a.lan")
        await looking_up["a.lan"].wait()
        second = send("b.lan")
        await looking_up["b.lan"].wait()

        lookups["a.lan"].set()
        assert (await first)["type"] is FlowResultType.SHOW_PROGRESS
        async with asyncio.timeout(1):
            await close_called.wait()

        lookups["b.lan"].set()
        assert (await second)["type"] is FlowResultType.SHOW_PROGRESS

        closed.set_result(None)
        await async_wait_for_reading(hass)
        result = await hass.config_entries.flow.async_configure(flow_id)

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "timeout_read_messages"}


async def test_mqtt_flow_mqtt_not_loaded(hass: HomeAssistant) -> None:
    """Choosing MQTT before the MQTT integration is loaded shows that it is missing."""
    result = await async_form(hass, "hass_mqtt_connection")

    # The form, so that it can be sent again once MQTT is set up
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "hass_mqtt_connection"
    assert result["errors"] == {"base": "mqtt_not_available"}

    # Sent while MQTT is still missing, it is not tried
    with patch("homeassistant.components.mqtt.async_subscribe") as subscribe:
        result = await async_submit(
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
    result = await async_form(hass, "hass_mqtt_connection")
    assert result["errors"] == {"base": "mqtt_not_available"}

    hass.config.components.add("mqtt")
    flow = asyncio.create_task(
        async_submit(hass, result["flow_id"], {CONF_MQTT_TOPICS: ["han/a"]})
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


@pytest.mark.usefixtures("mock_meter_connection")
async def test_flow_loaded_again_while_the_meter_is_read_reads_it_once(
    hass: HomeAssistant,
) -> None:
    """The form is answered with progress, also when loaded again, and read once."""
    tried: list[object] = []
    result = await async_form(hass, "serial_connection")
    with patch_connection(
        only_once(
            fake_connection_factory(KAIFA_LONG, delay=0.05),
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

        await async_wait_for_reading(hass)
        result = await hass.config_entries.flow.async_configure(result["flow_id"])

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Kaifa MA304H3E (serial)"


async def test_mqtt_flow_tells_the_topics_it_waits_on(
    hass: HomeAssistant, mqtt_mock: MqttMockHAClient
) -> None:
    """The progress of MQTT tells the topics, and there is nothing to connect to.

    It shows them as the aborts do, said to be MQTT and in backticks.
    """
    result = await async_form(hass, "hass_mqtt_connection")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_MQTT_TOPICS: ["han/a", "han/b"]}
    )

    assert result["type"] is FlowResultType.SHOW_PROGRESS
    assert result["progress_action"] == "wait_for_data"
    assert result["description_placeholders"] == {"connection": "MQTT `han/a`, `han/b`"}
    hass.config_entries.flow.async_abort(result["flow_id"])
    await async_wait_for_reading(hass)


async def test_closing_the_mqtt_flow_while_the_meter_is_read_unsubscribes(
    hass: HomeAssistant, mqtt_mock: MqttMockHAClient
) -> None:
    """A flow closed while it waits for MQTT data lets go of the topics."""
    result = await async_form(hass, "hass_mqtt_connection")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_MQTT_TOPICS: ["han/a"]}
    )
    await asyncio.sleep(0.01)
    assert mqtt_mock.is_active_subscription("han/a")

    hass.config_entries.flow.async_abort(result["flow_id"])
    async with asyncio.timeout(2):
        await async_wait_for_reading(hass)

    assert not mqtt_mock.is_active_subscription("han/a")


@pytest.mark.usefixtures("mock_meter_connection")
async def test_progress_has_a_spinner_and_no_percent(hass: HomeAssistant) -> None:
    """No progress value is sent, so the frontend shows a spinner and no percent."""
    sent = async_capture_events(hass, EVENT_DATA_ENTRY_FLOW_PROGRESS_UPDATE)
    result = await async_form(hass, "serial_connection")
    with (
        patch_connection(fake_connection_factory(None)),
        # The waiting for data then takes 1.5 seconds, long enough for a progress
        # value sent each second to be seen
        patch_frame_wait(0.25),
    ):
        result = await async_submit(hass, result["flow_id"], SERIAL_INPUT)

    assert result["errors"] == {"base": "timeout_read_messages"}
    assert sent == []


@pytest.mark.parametrize(
    "error", [RuntimeError("Broken"), OSError(errno.EIO, "Close failed")]
)
async def test_unexpected_error_while_reading_shows_the_form(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture, error: Exception
) -> None:
    """An error not handled in the reading shows the form, and is logged."""
    result = await async_form(hass, "serial_connection")
    with patch_read(side_effect=error):
        result = await async_submit(hass, result["flow_id"], SERIAL_INPUT)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "serial_connection"
    assert result["errors"] == {"base": "unknown"}
    assert "Unexpected error when reading the meter on /dev/ttyUSB0" in caplog.text


async def test_reading_without_meter_or_error_shows_an_error(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A reading that gives no meter shows an error, also if it set none."""
    result = await async_form(hass, "serial_connection")
    with patch_read(return_value=read_result()):
        result = await async_submit(hass, result["flow_id"], SERIAL_INPUT)

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "unknown"}
    assert "Reading the meter gave neither a meter nor an error" in caplog.text


@pytest.mark.usefixtures("mock_meter_connection")
async def test_the_meter_is_read_in_a_background_task(hass: HomeAssistant) -> None:
    """The reading is a background task, which Home Assistant stops early."""
    result = await async_form(hass, "serial_connection")
    with patch_connection(fake_connection_factory(KAIFA_LONG, delay=0.05)):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], SERIAL_INPUT
        )
        await asyncio.sleep(0)
        assert any(
            task.get_name() == READ_METER_TASK
            for task in hass._background_tasks  # noqa: SLF001
        )
        await async_wait_for_reading(hass)


async def test_closing_the_flow_while_the_meter_is_read_closes_the_port(
    hass: HomeAssistant,
) -> None:
    """A flow closed while it waits for the meter closes the port."""
    transport = MagicMock(spec=asyncio.Transport)
    opened = asyncio.Event()

    get_connection_factory = fake_connection_factory(
        None, transport=transport, on_connect=opened.set
    )

    result = await async_form(hass, "serial_connection")
    with patch_connection(get_connection_factory):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], SERIAL_INPUT
        )
        assert result["type"] is FlowResultType.SHOW_PROGRESS
        await asyncio.wait_for(opened.wait(), 1)

        hass.config_entries.flow.async_abort(result["flow_id"])

        # At once, not when the reading would have given up
        async with asyncio.timeout(2):
            await async_wait_for_reading(hass)

    transport.close.assert_called_once()


@pytest.mark.usefixtures("mock_meter_connection")
async def test_unexpected_error_on_a_port_with_secrets_logs_no_secrets(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """An error text that may hold the key of the port URL is not logged."""
    port = "esphome://meter.lan/?port_name=han&key=SECRET"
    result = await async_form(hass, "serial_connection")
    with patch_read(side_effect=OSError(errno.EIO, f"Failed on {port}")):
        result = await async_submit(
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
    result = await async_form(hass, "serial_connection")
    with patch_connection(
        only_once(fake_connection_factory(None), tried, "The meter is read again")
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], SERIAL_INPUT
        )
        await asyncio.sleep(0.01)
        flow = hass.config_entries.flow._progress[result["flow_id"]]  # noqa: SLF001
        flow.async_get_progress_task().cancel()
        result = await async_submit(hass, result["flow_id"])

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

    factory = MagicMock(side_effect=fake_connection_factory(KAIFA_LONG))
    result = await async_form(hass, "serial_connection")
    with (
        patch.object(config_flow.AmsHanConfigFlow, "_async_port_by_id", port_by_id),
        patch_connection(factory),
    ):
        submit = asyncio.create_task(
            hass.config_entries.flow.async_configure(result["flow_id"], SERIAL_INPUT)
        )
        await checking.wait()
        hass.config_entries.flow.async_abort(result["flow_id"])
        go_on.set()
        with pytest.raises(UnknownFlow):
            await submit
        await async_wait_for_reading(hass)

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

    meter = fake_connection_factory(KAIFA_LONG, delay=0.05)
    read: list[str] = []

    def get_connection_factory(
        config: dict, queue: asyncio.Queue, *_: object
    ) -> Connect:
        read.append(config[CONF_SERIAL_PORT])
        return meter(config, queue)

    result = await async_form(hass, "serial_connection")
    flow_id = result["flow_id"]
    with (
        patch.object(config_flow.AmsHanConfigFlow, "_async_port_by_id", port_by_id),
        patch_connection(get_connection_factory),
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
        result = await async_submit(hass, flow_id)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert len(read) == 1
    assert result["data"][CONF_CONNECTION_CONFIG][CONF_SERIAL_PORT] == read[0]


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
        result = await async_network_flow(hass, [KAIFA_LONG, KAIFA_LONG])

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
        result = await async_network_flow(hass, KAIFA_LONG)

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
        result = await async_mqtt_flow_receiving(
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
    with patch_frame_wait(0.01):
        result = await async_mqtt_flow(hass, ["han/meter"])

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "timeout_read_messages"}


@pytest.mark.parametrize(
    "topics", [[], [""], [" ", " , ,"]], ids=["none", "empty", "blank"]
)
async def test_mqtt_flow_rejects_no_topic(
    hass: HomeAssistant, topics: list[str]
) -> None:
    """Input without a topic is shown as an error on the topic field."""
    result = await async_mqtt_flow(hass, topics)

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"mqtt_topics": "voluptuous_mqtt_topics"}


@pytest.mark.usefixtures("mock_meter_connection")
async def test_network_flow_shows_a_timeout_error_of_the_decoder_as_unexpected(
    hass: HomeAssistant,
) -> None:
    """A TimeoutError raised while decoding is an unexpected error, not no data."""
    with patch.object(
        autodecoder.AutoDecoder, "decode_message", side_effect=TimeoutError
    ):
        result = await async_network_flow(hass, KAIFA_LONG)

    assert result["errors"] == {"base": "unknown"}


@pytest.mark.usefixtures("mock_meter_connection")
async def test_network_flow_can_be_tried_again_after_an_unexpected_error(
    hass: HomeAssistant,
) -> None:
    """After an unexpected error while reading, the same form can be sent again."""
    result = await async_form(hass, "network_connection")
    for fail in (True, False):
        with (
            patch_connection(fake_connection_factory(KAIFA_LONG)),
            patch.object(
                autodecoder.AutoDecoder,
                "decode_message",
                side_effect=RuntimeError("unexpected"),
            )
            if fail
            else nullcontext(),
        ):
            result = await async_submit(
                hass, result["flow_id"], tcp_data()[CONF_CONNECTION_CONFIG]
            )
        if fail:
            assert result["errors"] == {"base": "unknown"}

    assert result["type"] is FlowResultType.CREATE_ENTRY


def test_a_timeout_of_rfc2217_negotiation_is_a_failed_connection() -> None:
    """rfc2217:// to raw TCP gives a failed connection, as the README says.

    serialx 1.15.1 gave up on the negotiation with a TimeoutError after 5 s, when
    tried against a server that does not answer, which is before the time limit
    of connecting. A TimeoutError is an OSError, and on a network connection
    that is a failed connection.
    """
    config = serial_config("rfc2217://192.0.2.10:3001")

    assert connection_error(TimeoutError(), config) == "cannot_connect"


@pytest.mark.parametrize("error", list(ConnectError))
def test_config_flow_has_each_reason_of_the_setup(error: ConnectError) -> None:
    """The config flow shows the same reasons as the setup, by the same keys."""
    assert FormError(error) == error.value


async def test_error_of_a_reading_that_ends_while_the_form_is_checked_is_kept(
    hass: HomeAssistant,
) -> None:
    """A form sent again shows the error, and reads no meter.

    The reading of the form sent first ends while the host is looked up.
    """
    result = await async_form(hass, "network_connection")
    flow = hass.config_entries.flow._progress[result["flow_id"]]  # noqa: SLF001

    async def look_up_host(*_: object) -> dict[str, str]:
        flow._errors["base"] = "timeout_read_messages"  # noqa: SLF001
        return {}

    with (
        patch(
            "custom_components.amshan.config_flow.async_connection_errors",
            side_effect=look_up_host,
        ),
        patch_connection(side_effect=fake_connection_factory(KAIFA_LONG)) as connection,
    ):
        result = await async_submit(
            hass, result["flow_id"], tcp_data()[CONF_CONNECTION_CONFIG]
        )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "timeout_read_messages"}
    connection.assert_not_called()


async def test_errors_of_a_form_sent_again_while_the_host_is_looked_up_are_kept(
    hass: HomeAssistant,
) -> None:
    """The meter is not read for the form sent first, as the form sent again has errors.

    The host of the form sent again is not found while that of the first one is
    looked up. Both forms are shown with the error.
    """
    result = await async_form(hass, "network_connection")
    flow_id = result["flow_id"]
    looking_up = asyncio.Event()
    go_on = asyncio.Event()

    async def getaddrinfo(host: str, *_args: object, **_kwargs: object) -> list:
        if host != "meter.lan":
            raise OSError
        looking_up.set()
        await go_on.wait()
        return [object()]

    with (
        patch.object(hass.loop, "getaddrinfo", getaddrinfo),
        patch_connection(side_effect=fake_connection_factory(KAIFA_LONG)) as connection,
    ):
        first = asyncio.create_task(
            hass.config_entries.flow.async_configure(
                flow_id, {CONF_TCP_HOST: "meter.lan", CONF_TCP_PORT: 3001}
            )
        )
        await looking_up.wait()
        second = await hass.config_entries.flow.async_configure(
            flow_id, {CONF_TCP_HOST: "no.such.host", CONF_TCP_PORT: 3001}
        )
        go_on.set()
        result = await first

    assert second["errors"] == {"host": "host_check"}
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"host": "host_check"}
    connection.assert_not_called()
