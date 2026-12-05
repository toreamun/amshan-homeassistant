"""Fixtures for AMS HAN meter integration tests."""

from __future__ import annotations

from collections.abc import Generator
from unittest.mock import MagicMock, create_autospec, patch

import pytest
from han import meter_connection
from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import MockConfigEntry

from . import async_setup_tcp_entry


@pytest.fixture
def mock_meter_connection() -> Generator[MagicMock]:
    """Replace the serial/TCP connection with a mock that never connects."""
    manager = create_autospec(meter_connection.ConnectionManager, instance=True)
    with patch(
        "custom_components.amshan.setup_meter_connection",
        autospec=True,
        return_value=manager,
    ):
        yield manager


@pytest.fixture
async def tcp_entry(
    hass: HomeAssistant, mock_meter_connection: MagicMock
) -> MockConfigEntry:
    """Set up a TCP config entry with a mocked connection."""
    return await async_setup_tcp_entry(hass)
