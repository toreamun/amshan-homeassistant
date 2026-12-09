"""Fixtures for AMS HAN meter integration tests."""

from collections.abc import Generator
from unittest.mock import MagicMock, create_autospec, patch

from han import meter_connection
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.amshan import tibber_pulse
from homeassistant.core import HomeAssistant

from . import async_setup_tcp_entry


@pytest.fixture(autouse=True)
def warn_again_about_tibber_pulse_envelopes() -> None:
    """Let each test see the first warning about envelopes not understood."""
    tibber_pulse._NOT_UNDERSTOOD.logged = False  # noqa: SLF001


@pytest.fixture
def expected_lingering_timers(request: pytest.FixtureRequest) -> bool:
    """Only warn about timers left behind in tests with MQTT.

    The mocked MQTT client never closes, so it leaves its periodic timer. Any other
    timer left behind in these tests is only warned about too, so timers of amshan
    are checked by the tests without MQTT.
    """
    return "mqtt_mock" in request.fixturenames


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
