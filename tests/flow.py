"""Helpers for tests of the config flow.

Most inner names of the config flow that the tests depend on are here, so that they
are changed in one place.
"""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager
from typing import Any
from unittest.mock import MagicMock, patch

from han.common import MeterMessageBase
import probatio
import pytest
from pytest_homeassistant.common import async_fire_mqtt_message
from pytest_homeassistant.typing import MqttMockHAClient

from custom_components.amshan.config_flow import (
    _READING_LOCKS,
    ERROR_BASE,
    READ_METER_TASK,
    FormError,
    MeterReader,
    Phase,
    ReadResult,
)
from custom_components.amshan.const import (
    CONF_CONNECTION_CONFIG,
    CONF_MQTT_TOPICS,
    CONF_SERIAL_PORT,
    CONF_TCP_HOST,
    DOMAIN,
    ConnectionType,
)
from custom_components.amshan.counting_reader import CountingReader
from custom_components.amshan.meter_info import MeterInfo
from homeassistant.config_entries import ConfigFlowResult
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, section

from . import SERIAL_CONFIG, read_hdlc_fixture, tcp_data

MENU_OPTIONS = ["serial_connection", "network_connection", "hass_mqtt_connection"]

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


type Connect = Callable[[], Awaitable[tuple[MagicMock, MagicMock]]]


def closed_protocol() -> MagicMock:
    """Return a protocol whose connection is lost as soon as it is closed."""
    done: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    done.set_result(None)
    return MagicMock(done=done)


# A message from the meter: the name of an HDLC fixture, or the message itself
Sent = str | MeterMessageBase


def fake_connection_factory(
    fixture: Sent | list[Sent | tuple[float, Sent]] | None,
    delay: float = 0,
    error: Exception | None = None,
    *,
    transport: MagicMock | None = None,
    protocol: MagicMock | None = None,
    hangs: bool = False,
    on_connect: Callable[[], None] = lambda: None,
) -> Callable[..., Connect]:
    """Return a get_connection_factory that fails with error or queues frames.

    The frames are read from HDLC fixtures, or a message is given as it is. Each
    comes delay seconds after connecting, or at its own time when given as a pair
    of time and message. With the default transport, those not yet sent when it
    is closed do not come.

    The connection gives the transport and the protocol. By default these are a
    new transport and a protocol whose connection is lost as soon as it is closed.
    With hangs, it never connects. on_connect is called when it connects.
    """

    def get_connection_factory(
        _config: object, measure_queue: asyncio.Queue, *_: object
    ) -> Connect:
        async def connect() -> tuple[MagicMock, MagicMock]:
            if hangs:
                await asyncio.Event().wait()
            if error is not None:
                raise error
            on_connect()
            sent = [fixture] if isinstance(fixture, Sent) else fixture or []
            coming = []
            for item in sent:
                at, message = item if isinstance(item, tuple) else (delay, item)
                if isinstance(message, str):
                    message = read_hdlc_fixture(message)
                coming.append(
                    asyncio.get_running_loop().call_later(
                        at, measure_queue.put_nowait, message
                    )
                )

            # A closed connection sends no more
            def close() -> None:
                for timer in coming:
                    timer.cancel()

            used = transport
            if used is None:
                used = MagicMock(spec=asyncio.Transport)
                used.close.side_effect = close
            return used, protocol or closed_protocol()

        return connect

    return get_connection_factory


def patch_connection(*factory: Callable[..., Connect], **mock: Any) -> Any:
    """Patch how the flow connects, with the factory, or else with a mock."""
    return patch(
        "custom_components.amshan.config_flow.get_connection_factory",
        *factory,
        **mock,
    )


def patch_frame_wait(seconds: float) -> AbstractContextManager[Any]:
    """Let the flow wait this long for a message from the meter."""
    return patch("custom_components.amshan.config_flow.MAX_FRAME_WAIT_TIME", seconds)


async def async_read(
    config: dict[str, Any],
    *,
    hass: HomeAssistant | None = None,
    on_phase: Callable[[Phase], None] | None = None,
) -> tuple[MeterInfo | None, dict[str, str]]:
    """Read the meter as the flow does. Return the meter info and the errors.

    Only MQTT needs hass.
    """
    if CONF_MQTT_TOPICS in config:
        connection_type = ConnectionType.MQTT
    elif CONF_SERIAL_PORT in config and CONF_TCP_HOST not in config:
        connection_type = ConnectionType.SERIAL
    else:
        connection_type = ConnectionType.NETWORK
    result = await MeterReader(on_phase).async_read(hass, connection_type, config)
    errors = {ERROR_BASE: result.error} if result.error else {}
    return result.meter_info, errors


def patch_read(**mock: Any) -> AbstractContextManager[MagicMock]:
    """Let the flow read the meter with a mock, called as the method of the reader."""
    return patch.object(MeterReader, "async_read", autospec=True, **mock)


def read_result(
    meter_info: MeterInfo | None = None,
    error: FormError | None = None,
    *,
    is_p1: bool = False,
) -> ReadResult:
    """Return what a reading gives, with no settings found."""
    return ReadResult(meter_info, error, is_p1=is_p1, found_settings={})


async def async_wait_for_reading(hass: HomeAssistant) -> None:
    """Wait until the meter is read, and the flow has noted it.

    Not for all background tasks: those of a loaded entry go on until it is unloaded.
    """
    if reading := [t for t in asyncio.all_tasks() if t.get_name() == READ_METER_TASK]:
        await asyncio.wait(reading)
    await hass.async_block_till_done()


def is_reading_locked(hass: HomeAssistant, entry_id: str | None = None) -> bool:
    """Return whether a reading holds the lock of the entry, or of any entry.

    Raises KeyError if no flow has made the locks, so that a test of a reading
    that never got as far does not pass.
    """
    locks = hass.data[_READING_LOCKS]
    if entry_id is not None:
        return locks[entry_id].locked()
    return any(lock.locked() for lock in locks.values())


async def async_submit(
    hass: HomeAssistant, flow_id: str, user_input: dict[str, Any] | None = None
) -> dict:
    """Send a form, and if the meter is read, wait for it and return what comes."""
    result = await hass.config_entries.flow.async_configure(flow_id, user_input)
    if result["type"] is FlowResultType.SHOW_PROGRESS:
        await async_wait_for_reading(hass)
        result = await hass.config_entries.flow.async_configure(flow_id)
    return result


def suggested_value(result: ConfigFlowResult, key: str) -> Any:
    """Return the suggested value of a field of the form."""
    return suggested_values(result["data_schema"])[key]


def shown_in_form(schema: probatio.Schema) -> dict[str, Any]:
    """Return what the frontend shows in a form when it opens.

    As computeInitialHaFormData of the frontend: the suggested value of a field, else
    its default. A section with neither gets what is shown of the fields in it.
    """
    shown: dict[str, Any] = {}
    for key, value in schema.schema.items():
        suggested = (key.description or {}).get("suggested_value")
        if suggested is not None:
            shown[str(key)] = suggested
        elif not isinstance(key.default, probatio.Undefined):
            shown[str(key)] = key.default()
        elif isinstance(value, section):
            shown[str(key)] = shown_in_form(value.schema)
    return shown


def suggested_values(schema: probatio.Schema) -> dict[str, Any]:
    """Return the suggested value of each field of a form, None for no value."""
    return {
        str(key): (key.description or {}).get("suggested_value")
        for key in schema.schema
    }


async def async_form(hass: HomeAssistant, step: str) -> ConfigFlowResult:
    """Choose a connection type in the menu, and return the form of it."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": step}
    )


def only_once(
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


async def async_network_flow(
    hass: HomeAssistant,
    fixture: str | list[str] | None,
    delay: float = 0,
    error: Exception | None = None,
) -> dict:
    """Run the config flow for a network connection to a meter."""
    result = await async_form(hass, "network_connection")
    assert result["step_id"] == "network_connection"
    with patch_connection(fake_connection_factory(fixture, delay, error)):
        return await async_submit(
            hass, result["flow_id"], tcp_data()[CONF_CONNECTION_CONFIG]
        )


def serial_config(port: str) -> dict[str, Any]:
    """Return serial connection data for the port."""
    return {**SERIAL_CONFIG, "port": port}


async def async_serial_flow(
    hass: HomeAssistant, error: Exception, port: str = "/dev/ttyUSB0"
) -> dict:
    """Run the config flow for a serial port that fails with error."""
    result = await async_form(hass, "serial_connection")
    assert result["step_id"] == "serial_connection"
    with patch_connection(fake_connection_factory(None, error=error)):
        return await async_submit(hass, result["flow_id"], {"port": port})


async def async_mqtt_flow(hass: HomeAssistant, topics: list[str]) -> dict:
    """Run the config flow for MQTT.

    MQTT is marked as loaded. It is set up only with the mqtt_mock fixture.
    """
    hass.config.components.add("mqtt")
    result = await async_form(hass, "hass_mqtt_connection")
    assert result["step_id"] == "hass_mqtt_connection"
    return await async_submit(hass, result["flow_id"], {"mqtt_topics": topics})


async def async_mqtt_flow_receiving(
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
    flow = asyncio.create_task(async_mqtt_flow(hass, entered or [subscribe_topic]))

    # Polled, so that a flow that ends without subscribing does not hang the test
    async with asyncio.timeout(5):
        while not mqtt_mock.is_active_subscription(subscribe_topic):
            if flow.done():
                return flow.result()
            await asyncio.sleep(0)
    async_fire_mqtt_message(hass, topic or subscribe_topic, payload)
    return await flow


async def async_serial_flow_with_meter(
    hass: HomeAssistant,
    fixture: str | list[str] | None,
    port: str = "/dev/ttyUSB0",
) -> dict:
    """Run the config flow for a serial port, with a fake connection to a meter."""
    result = await async_form(hass, "serial_connection")
    assert result["step_id"] == "serial_connection"
    with patch_connection(fake_connection_factory(fixture)):
        return await async_submit(
            hass, result["flow_id"], {**SERIAL_INPUT, "port": port}
        )


BY_ID = "/dev/serial/by-id/usb-FTDI_FT232R_USB_UART_A10K1234-if00-port0"


def by_id_of_usb0(dev_path: str) -> str:
    """Stand in for usb.get_serial_by_id with a by-id link to /dev/ttyUSB0 only."""
    return BY_ID if dev_path == "/dev/ttyUSB0" else dev_path


def meter_on_port(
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
            return transport, closed_protocol()

        return connect

    return get_connection_factory
