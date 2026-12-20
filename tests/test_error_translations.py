"""Tests that the errors shown on the card of an entry are translated."""

from unittest.mock import patch

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.amshan.const import DOMAIN
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from . import LANGUAGES, async_setup_mqtt_entry, tcp_data, translations

ENTRY_ERRORS = ["config_version_too_old", "mqtt_no_topic", "mqtt_not_available"]

pytestmark = pytest.mark.xfail(
    reason="The errors of an entry are not translated", strict=True
)


@pytest.mark.usefixtures("mock_meter_connection")
async def test_entry_too_old_to_migrate_has_a_translated_reason(
    hass: HomeAssistant,
) -> None:
    """An entry from before version 3 tells why it is not migrated, translated."""
    entry = MockConfigEntry(domain=DOMAIN, version=2, data=tcp_data())
    entry.add_to_hass(hass)

    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.MIGRATION_ERROR
    assert entry.error_reason_translation_key == "config_version_too_old"


@pytest.mark.usefixtures("mqtt_mock")
async def test_mqtt_entry_without_topic_has_a_translated_reason(
    hass: HomeAssistant,
) -> None:
    """An MQTT entry without a topic tells why it is not set up, translated."""
    entry = await async_setup_mqtt_entry(hass, " , ")

    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert entry.error_reason_translation_key == "mqtt_no_topic"


async def test_mqtt_entry_waiting_for_mqtt_has_a_translated_reason(
    hass: HomeAssistant,
) -> None:
    """An MQTT entry that waits for MQTT tells why, translated."""
    entry = await async_setup_mqtt_entry(hass, "han/meter")

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert entry.error_reason_translation_key == "mqtt_not_available"


async def test_mqtt_entry_that_cannot_subscribe_has_a_translated_reason(
    hass: HomeAssistant,
) -> None:
    """An MQTT entry that cannot subscribe tells why, translated."""
    with (
        patch(
            "homeassistant.components.mqtt.async_wait_for_mqtt_client",
            return_value=True,
        ),
        patch(
            "homeassistant.components.mqtt.async_subscribe",
            side_effect=HomeAssistantError("MQTT is not enabled"),
        ),
    ):
        entry = await async_setup_mqtt_entry(hass, "han/meter")

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert entry.error_reason_translation_key == "mqtt_not_available"


@pytest.mark.parametrize("language", LANGUAGES)
def test_entry_errors_have_a_text_in_each_language(language: str) -> None:
    """Each error an entry can end with has a text in each language."""
    exceptions = translations(language).get("exceptions", {})

    missing = [
        error for error in ENTRY_ERRORS if not exceptions.get(error, {}).get("message")
    ]

    assert missing == []
