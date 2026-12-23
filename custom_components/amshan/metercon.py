"""The connection to the meter, over a serial port or the network."""

import logging
import os
import re
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, unquote_plus, urlparse

from han import (
    common as han_type,
    meter_connection,
    serial_connection_factory as han_serial,
    tcp_connection_factory as han_tcp,
)
import serialx

from .const import (
    CONF_SERIAL_BAUDRATE,
    CONF_SERIAL_BYTESIZE,
    CONF_SERIAL_DSRDTR,
    CONF_SERIAL_PARITY,
    CONF_SERIAL_PORT,
    CONF_SERIAL_RTSCTS,
    CONF_SERIAL_STOPBITS,
    CONF_SERIAL_XONXOFF,
    CONF_TCP_HOST,
    CONF_TCP_PORT,
)

if TYPE_CHECKING:
    import asyncio
    from collections.abc import Mapping


_LOGGER: logging.Logger = logging.getLogger(__name__)

# The URL types of serialx that carry only the data, and not the settings of the
# port, which are set in the device at the other end
RAW_TCP_URL_SCHEMES = frozenset({"socket", "tcp"})

# The URL types of serialx that connect to a host and port over TCP
TCP_SERIAL_URL_SCHEMES = RAW_TCP_URL_SCHEMES | {"rfc2217"}

# The URL types of serialx that go over the network. esphome:// is only there
# when aioesphomeapi is installed. esphome-hass:// is an ESPHome serial proxy as
# Home Assistant lists it in the port selector, through its ESPHome integration.
NETWORK_SERIAL_URL_SCHEMES = TCP_SERIAL_URL_SCHEMES | {"esphome", "esphome-hass"}

# The user name and password before the host of a URL, as in
# rfc2217://user:password@host:2217. It ends at the last @ before the path.
_URL_USER_INFO = re.compile(r"^(\s*[A-Za-z][A-Za-z0-9+.-]*://)[^/?#]*@")


def is_network_connection(config: Mapping[str, Any]) -> bool:
    """Return whether the connection goes over the network.

    That is a TCP connection, or a serial port over the network: a socket://,
    tcp://, rfc2217:// or esphome:// URL. Such a connection can die without being
    closed, and its errors are those of the network, not of a serial port. A local
    serial port, also one given as a URL such as device://, reports a lost device
    as an error.
    """
    if CONF_TCP_HOST in config:
        return True
    return _serial_url_scheme(config) in NETWORK_SERIAL_URL_SCHEMES


def is_raw_tcp_serial(config: Mapping[str, Any]) -> bool:
    """Return whether the serial port is a URL whose settings are not used."""
    return _serial_url_scheme(config) in RAW_TCP_URL_SCHEMES


def _serial_url_scheme(config: Mapping[str, Any]) -> str:
    """Return the type of the URL of a serial port, or nothing if it is no URL."""
    try:
        # As serialx finds the type of a URL, so blanks before it are skipped
        return urlparse(str(config.get(CONF_SERIAL_PORT, ""))).scheme
    except ValueError:
        return ""


def redact_serial_port(port: str) -> str:
    """Return the serial port without the secrets a URL can have, for logging.

    serialx hides the values of the parameters it knows as secrets, such as the
    key of esphome://, but not a user name and password before the host.
    """
    return _URL_USER_INFO.sub(r"\1REDACTED@", serialx.redact_uri(port))


def redact_serial_port_secrets(text: str, port: str) -> str:
    """Return the text with the secrets of the serial port URL taken out, for logging.

    The user name and password, and the parameters serialx hides, such as key=,
    are taken out wherever they are in the text, as typed in the URL and decoded,
    so the rest of the text is kept.
    """
    for secret in sorted(_serial_port_secrets(port), key=len, reverse=True):
        text = text.replace(secret, "REDACTED")
    return text


def _serial_port_secrets(port: str) -> set[str]:
    """Return the secrets of a serial port URL, as typed and decoded."""
    secrets: list[str] = []
    if match := _URL_USER_INFO.match(port):
        user_info = match.group(0)[len(match.group(1)) : -1]
        secrets += [user_info, *user_info.split(":", 1)]
    query = port.partition("#")[0].partition("?")[2]
    for pair in query.split("&") if query else []:
        # A parameter serialx hides: it does not list them, so it is asked to hide it
        if serialx.redact_uri(f"x:?{pair}") != f"x:?{pair}":
            secrets.append(pair.partition("=")[2])
    # A plus is a blank in a query, but not in a user name or password
    decoded = [
        decode(secret) for secret in secrets for decode in (unquote, unquote_plus)
    ]
    return {secret for secret in [*secrets, *decoded] if secret}


def _stop_bits(config: Mapping[str, Any]) -> float:
    """Return the stop bits to ask serialx for.

    A local port on POSIX has no 1.5 stop bits. pyserial, which opened the ports
    before serialx, used 2 there, while serialx refuses to open the port. 2 keeps
    a port set up with 1.5 working. A port over the network gets 1.5, as the port
    at the other end may have it.
    """
    stop_bits = float(config[CONF_SERIAL_STOPBITS])
    if (
        stop_bits == 1.5  # noqa: PLR2004
        and os.name == "posix"
        and not is_network_connection(config)
    ):
        _LOGGER.debug(
            "Using 2 stop bits for %s, as a local port has no 1.5 stop bits",
            redact_serial_port(str(config[CONF_SERIAL_PORT])),
        )
        return 2.0
    return stop_bits


def get_connection_factory(
    config: Mapping[str, Any],
    measure_queue: asyncio.Queue[han_type.MeterMessageBase],
    reader: han_type.MeterReaderBase[Any] | None = None,
) -> meter_connection.AsyncConnectionFactory:
    """Get connection factory based on configured connection type.

    The messages are read by the reader, or by those of the library.
    """
    readers = [reader] if reader else None

    async def tcp_connection_factory() -> meter_connection.MeterTransportProtocol:
        return await han_tcp.create_tcp_message_connection(
            measure_queue,
            host=config[CONF_TCP_HOST],
            port=config[CONF_TCP_PORT],
            readers=readers,
        )

    async def serial_connection_factory() -> meter_connection.MeterTransportProtocol:
        return await han_serial.create_serial_message_connection(
            measure_queue,
            url=config[CONF_SERIAL_PORT],
            baudrate=config[CONF_SERIAL_BAUDRATE],
            parity=config[CONF_SERIAL_PARITY],
            bytesize=config[CONF_SERIAL_BYTESIZE],
            stopbits=_stop_bits(config),
            xonxoff=config[CONF_SERIAL_XONXOFF],
            rtscts=config[CONF_SERIAL_RTSCTS],
            dsrdtr=config[CONF_SERIAL_DSRDTR],
            # Two readers of one port would each get only part of the data
            exclusive=True,
            readers=readers,
        )

    # select tcp or serial connection factory
    return (
        tcp_connection_factory if CONF_TCP_HOST in config else serial_connection_factory
    )
