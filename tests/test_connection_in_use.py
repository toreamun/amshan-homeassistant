"""Tests for setting up a meter on a connection that an entry has."""

import logging
from typing import Any
from unittest.mock import patch

import pytest
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.typing import MqttMockHAClient

from custom_components.amshan.config_flow import _connection_key
from custom_components.amshan.const import (
    CONF_CONNECTION_CONFIG,
    CONF_CONNECTION_TYPE,
    CONF_MQTT_TOPICS,
    CONF_SERIAL_PORT,
    CONF_TCP_HOST,
    CONF_TCP_PORT,
    DOMAIN,
    ConnectionType,
)

# The real function, imported before the tests patch it
from homeassistant.config_entries import SOURCE_IGNORE
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from . import KAIFA_LONG, KAIFA_SHORT, read_fixture_bytes, tcp_data
from .flow import (
    BY_ID,
    SERIAL_INPUT,
    async_form,
    async_mqtt_flow_receiving,
    async_network_flow,
    async_serial_flow,
    async_serial_flow_with_meter,
    async_submit,
    by_id_of_usb0,
    fake_connection_factory,
    patch_connection,
    patch_frame_wait,
    patch_read,
    serial_config,
)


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
            CONF_CONNECTION_CONFIG: serial_config("socket://192.0.2.10:3001"),
        },
    ).add_to_hass(hass)

    result = await async_serial_flow(
        hass, AssertionError("The URL is tried"), port="socket://192.0.2.10:3001"
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "connection_in_use"


async def test_network_flow_already_configured(hass: HomeAssistant) -> None:
    """The same meter cannot be added twice.

    The entry has no connection that can be read, and is still named in the abort.
    """
    MockConfigEntry(
        domain=DOMAIN, title="Kaifa", unique_id="kaifa-ma304h3e-7359992890941742"
    ).add_to_hass(hass)

    result = await async_network_flow(hass, KAIFA_LONG)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert result["description_placeholders"] == {"title": "Kaifa", "connection": "?"}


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
                CONF_CONNECTION_CONFIG: serial_config("/dev/ttyUSB0"),
            },
        ).add_to_hass(hass)
    result = await async_form(hass, "serial_connection")
    with patch_connection(fake_connection_factory(meter, delay=0.05)):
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
                CONF_CONNECTION_CONFIG: serial_config("/dev/ttyUSB0"),
            },
        ).add_to_hass(hass)
        result = await async_submit(hass, result["flow_id"])

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "connection_in_use"
    assert result["description_placeholders"] == {
        "title": "Kaifa (serial)",
        "connection": "`/dev/ttyUSB0`",
    }


@pytest.mark.usefixtures("mock_meter_connection")
async def test_network_flow_without_meter_id_on_a_connection_in_use(
    hass: HomeAssistant,
) -> None:
    """A meter without a meter id is not added again on the same host and port."""
    MockConfigEntry(domain=DOMAIN, version=3, data=tcp_data()).add_to_hass(hass)

    with patch_frame_wait(0.01):
        result = await async_network_flow(hass, KAIFA_SHORT)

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
                **serial_config("/dev/ttyUSB0"),
                "baudrate": 9600,
            },
        },
    ).add_to_hass(hass)

    with patch_frame_wait(0.01):
        result = await async_serial_flow_with_meter(hass, KAIFA_SHORT)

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

    with patch_frame_wait(0.01):
        result = await async_mqtt_flow_receiving(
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

    with patch_frame_wait(0.01):
        result = await async_network_flow(hass, KAIFA_SHORT)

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
            CONF_CONNECTION_CONFIG: serial_config("/dev/ttyUSB0"),
        },
    ).add_to_hass(hass)

    with patch_frame_wait(0.01):
        result = await async_network_flow(hass, KAIFA_SHORT)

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
            CONF_CONNECTION_CONFIG: serial_config(port),
        },
    ).add_to_hass(hass)

    with patch_frame_wait(0.01):
        result = await async_network_flow(hass, KAIFA_SHORT)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "connection_in_use"


@pytest.mark.usefixtures("mock_meter_connection")
async def test_serial_flow_without_meter_id_on_a_network_connection_in_use(
    hass: HomeAssistant,
) -> None:
    """A serial port URL to a host and port in use as a network entry is in use."""
    MockConfigEntry(domain=DOMAIN, version=3, data=tcp_data()).add_to_hass(hass)

    with patch_frame_wait(0.01):
        result = await async_serial_flow_with_meter(
            hass, KAIFA_SHORT, port="socket://192.0.2.10:3001"
        )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "connection_in_use"


@pytest.mark.usefixtures("mock_meter_connection")
@pytest.mark.parametrize(
    "data",
    [
        tcp_data(),
        {
            CONF_CONNECTION_TYPE: ConnectionType.SERIAL.value,
            CONF_CONNECTION_CONFIG: serial_config("socket://192.0.2.10:3001"),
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

    with patch_read() as validate:
        result = await async_network_flow(hass, KAIFA_LONG)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "connection_in_use"
    validate.assert_not_called()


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

    result = await async_serial_flow_with_meter(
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

    with patch_frame_wait(0.01):
        result = await async_serial_flow_with_meter(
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

    with patch_frame_wait(0.01):
        result = await async_network_flow(hass, KAIFA_SHORT)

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

    result = await async_network_flow(hass, KAIFA_LONG)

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

    result = await async_network_flow(hass, KAIFA_LONG)

    assert result["type"] is FlowResultType.CREATE_ENTRY


@pytest.mark.usefixtures("mock_meter_connection")
async def test_network_flow_without_meter_id_on_another_port(
    hass: HomeAssistant,
) -> None:
    """A meter without a meter id is added on another port of the same host."""
    data = tcp_data()
    data[CONF_CONNECTION_CONFIG]["port"] = 3002
    MockConfigEntry(domain=DOMAIN, version=3, data=data).add_to_hass(hass)

    with patch_frame_wait(0.01):
        result = await async_network_flow(hass, KAIFA_SHORT)

    assert result["type"] is FlowResultType.CREATE_ENTRY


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
            CONF_CONNECTION_CONFIG: serial_config(BY_ID),
        },
    ).add_to_hass(hass)

    with patch(
        "homeassistant.components.usb.get_serial_by_id", side_effect=by_id_of_usb0
    ):
        result = await async_serial_flow_with_meter(hass, KAIFA_LONG)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "connection_in_use"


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

    result = await async_network_flow(hass, KAIFA_LONG)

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

    result = await async_network_flow(hass, KAIFA_LONG)

    assert result["reason"] == "already_configured"
    assert result["description_placeholders"]["connection"] == "?"
