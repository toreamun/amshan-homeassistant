"""Tests for reading meter messages from MQTT payloads."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from han import autodecoder

from custom_components.amshan.metercon import get_meter_message

from . import read_fixture_bytes, read_hdlc_fixture

FIXTURE = "issue055_kaifa_hdlc_15.hex"
FRAME = read_fixture_bytes(FIXTURE)
DLMS = read_hdlc_fixture(FIXTURE).payload


def _message(payload: bytes) -> SimpleNamespace:
    """Return the parts of an MQTT message that get_meter_message uses."""
    return SimpleNamespace(payload=payload, topic="han/meter")


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(FRAME, id="hdlc"),
        pytest.param(FRAME[1:-1], id="hdlc-without-flags"),
        pytest.param(FRAME.hex().encode(), id="hdlc-as-hex"),
        pytest.param(DLMS, id="dlms"),
        pytest.param(DLMS.hex().encode(), id="dlms-as-hex"),
    ],
)
def test_payload_formats(payload: bytes) -> None:
    """HDLC frames and DLMS messages are read, binary or as hex text."""
    message = get_meter_message(_message(payload))

    assert message is not None
    decoder = autodecoder.AutoDecoder()
    decoded = decoder.decode_message(message)
    assert decoded["active_power_import"] == 5419
    assert decoded == decoder.decode_message(read_hdlc_fixture(FIXTURE))


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(b'{"power": 1}', id="json"),
        pytest.param(FRAME[:-3] + bytes([FRAME[-3] ^ 0xFF]) + FRAME[-2:], id="bad-fcs"),
    ],
)
def test_ignored_payloads(payload: bytes) -> None:
    """JSON objects and frames with a bad checksum give no message."""
    assert get_meter_message(_message(payload)) is None
