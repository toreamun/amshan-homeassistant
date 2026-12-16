"""Tests for errors that could be logged for each message from the meter."""

import logging
from unittest.mock import patch

import pytest
from pytest_homeassistant.common import MockConfigEntry

from homeassistant.core import HomeAssistant

from . import async_receive
from .test_availability import UndecodableMessage

KAIFA_LONG = "issue055_kaifa_hdlc_15.hex"
KAIFA_SHORT = "issue055_kaifa_hdlc_3.hex"
NOT_DECODED = "could not be decoded"


def _records(
    caplog: pytest.LogCaptureFixture, text: str, level: int
) -> list[logging.LogRecord]:
    return [r for r in caplog.records if text in r.getMessage() and r.levelno == level]


async def _async_put_undecodable(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.runtime_data.integration.measure_queue.put_nowait(UndecodableMessage())
    await hass.async_block_till_done()


async def test_one_warning_for_messages_that_cannot_be_decoded(
    hass: HomeAssistant, tcp_entry: MockConfigEntry, caplog: pytest.LogCaptureFixture
) -> None:
    """Also when others are decoded, as when one kind of list is unknown."""
    for _ in range(3):
        await _async_put_undecodable(hass, tcp_entry)
        await async_receive(hass, tcp_entry, KAIFA_LONG)

    [warning] = _records(caplog, NOT_DECODED, logging.WARNING)
    assert "debug" in warning.getMessage()
    assert hass.states.get("sensor.kaifa_active_power_import").state == "5419"


async def test_message_is_only_in_the_debug_log(
    hass: HomeAssistant, tcp_entry: MockConfigEntry, caplog: pytest.LogCaptureFixture
) -> None:
    """It can have the meter ID and the consumption."""
    await _async_put_undecodable(hass, tcp_entry)
    await _async_put_undecodable(hass, tcp_entry)

    assert {r.levelno for r in caplog.records if "0102" in r.getMessage()} == {
        logging.DEBUG
    }
    assert len(_records(caplog, "Could not decode", logging.DEBUG)) == 2


async def test_warning_again_after_a_reload(
    hass: HomeAssistant, tcp_entry: MockConfigEntry, caplog: pytest.LogCaptureFixture
) -> None:
    """A reload is often a try to fix it."""
    await _async_put_undecodable(hass, tcp_entry)
    assert await hass.config_entries.async_reload(tcp_entry.entry_id)
    await _async_put_undecodable(hass, tcp_entry)

    assert len(_records(caplog, NOT_DECODED, logging.WARNING)) == 2


@pytest.mark.parametrize(
    ("target", "text"),
    [
        ("han.autodecoder.AutoDecoder.decode_message", "Error decoding"),
        (
            "custom_components.amshan.sensor.MeterMeasureProcessor._update_entities",
            "Error processing",
        ),
    ],
)
async def test_unexpected_error_is_logged_once_for_each_kind(
    hass: HomeAssistant,
    tcp_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
    target: str,
    text: str,
) -> None:
    """The reading goes on, and an error of another kind is seen too."""
    errors = [ValueError("a"), ValueError("b"), KeyError("c"), KeyError("d")]
    with patch(target, side_effect=errors):
        for _ in errors:
            await async_receive(hass, tcp_entry, KAIFA_SHORT)
    await async_receive(hass, tcp_entry, KAIFA_LONG)

    logged = _records(caplog, text, logging.ERROR)
    assert [r.exc_info[0] for r in logged] == [ValueError, KeyError]
    assert all(r.exc_info[2] for r in logged)
    assert not _records(caplog, NOT_DECODED, logging.WARNING)
    assert len(_records(caplog, text, logging.DEBUG)) == 2
    assert hass.states.get("sensor.kaifa_active_power_import").state == "5419"


async def test_error_of_the_same_kind_from_another_place_is_logged(
    hass: HomeAssistant, tcp_entry: MockConfigEntry, caplog: pytest.LogCaptureFixture
) -> None:
    """It is another fault, and is not hidden by the first."""

    def first(*_: object) -> None:
        raise ValueError

    def second(*_: object) -> None:
        raise ValueError

    target = "custom_components.amshan.sensor.MeterMeasureProcessor._update_entities"
    for fail in (first, second, first, second):
        with patch(target, fail):
            await async_receive(hass, tcp_entry, KAIFA_SHORT)

    assert len(_records(caplog, "Error processing", logging.ERROR)) == 2
