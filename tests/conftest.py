"""Fixtures for AMS HAN meter integration tests."""

from collections.abc import AsyncGenerator, Callable, Generator
import os
from pathlib import Path
from unittest.mock import MagicMock, create_autospec, patch

from han import meter_connection
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.amshan import connecting, tibber_pulse
from custom_components.amshan.const import DOMAIN
from custom_components.amshan.serial_settings import Found, LineSettings
from homeassistant.core import HomeAssistant

from . import async_setup_tcp_entry


@pytest.fixture(autouse=True)
def warn_again_about_tibber_pulse_envelopes() -> None:
    """Let each test see the first warning about envelopes not understood."""
    tibber_pulse._NOT_UNDERSTOOD.logged = False  # noqa: SLF001


@pytest.fixture(autouse=True)
def log_connection_errors_again() -> None:
    """Let each test see the first error logged for a port."""
    connecting._last_logged.clear()  # noqa: SLF001


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Take usb as set up in the tests with Home Assistant."""
    for item in items:
        # Right after hass, before fixtures that set up an entry, and not in an
        # autouse fixture, which would make hass before the recorder fixtures that
        # must come first. A usefixtures marker added now would not be used. The
        # tests list hass before the fixtures that set up an entry.
        fixturenames = getattr(item, "fixturenames", None)
        if fixturenames is not None and "hass" in fixturenames:
            fixturenames.insert(fixturenames.index("hass") + 1, "usb_set_up")


@pytest.fixture
def usb_set_up(hass: HomeAssistant) -> None:
    """Take usb, a dependency of amshan, as set up.

    Setting it up would set up http, which opens a socket. The tests use nothing
    of usb that needs it set up.
    """
    hass.config.components.add("usb")


@pytest.fixture(autouse=True)
def port_events() -> Generator[list[Callable[..., None]]]:
    """Keep the callbacks for USB port events, as usb is not set up in the tests.

    A test sends an event by calling them with the ports added and removed.
    """
    callbacks: list[Callable[..., None]] = []

    def register(_: HomeAssistant, callback: Callable[..., None]) -> Callable[[], None]:
        callbacks.append(callback)
        return lambda: callbacks.remove(callback)

    with patch(
        "homeassistant.components.usb.async_register_port_event_callback",
        side_effect=register,
    ):
        yield callbacks


@pytest.fixture(autouse=True)
def no_by_id_links() -> Generator[None]:
    """Find no by-id link, whatever links the host running the tests has.

    A test that needs a link patches get_serial_by_id itself.
    """
    with patch(
        "homeassistant.components.usb.get_serial_by_id", side_effect=lambda port: port
    ):
        yield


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
        "custom_components.amshan.async_setup_meter_connection",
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


@pytest.fixture
def pty() -> Generator[tuple[int, str]]:
    """Open a pseudo terminal, and return its controller and the name of its port."""
    controller, device = os.openpty()
    try:
        yield controller, os.ttyname(device)
    finally:
        os.close(device)
        os.close(controller)


@pytest.fixture
def by_id(tmp_path: Path) -> Path:
    """Make an empty folder for links to serial ports, as /dev/serial/by-id."""
    folder = tmp_path / "by-id"
    folder.mkdir()
    return folder


@pytest.fixture
def first_settings_work() -> Generator[None]:
    """Let the first baud rate and parity that are tried be the ones found.

    For tests that put messages in the queue, and not bytes in the reader.
    """

    async def find(
        _port: object,
        _reader: object,
        _queue: object,
        candidates: list[LineSettings],
        on_try: Callable[[LineSettings, int], None],
    ) -> Found:
        on_try(candidates[0], 1)
        return Found(candidates[0], got_data=True)

    with patch("custom_components.amshan.config_flow.async_find_settings", find):
        yield


@pytest.fixture
async def skip_entry_setup(hass: HomeAssistant) -> AsyncGenerator[None]:
    """Neither set up nor unload the entry the flow creates.

    The entry is unloaded here, while unloading is still patched, as Home Assistant
    unloads entries left loaded only after this fixture ends.
    """
    with (
        patch("custom_components.amshan.async_setup_entry", return_value=True),
        patch("custom_components.amshan.async_unload_entry", return_value=True),
    ):
        yield
        for entry in hass.config_entries.async_entries(DOMAIN):
            await hass.config_entries.async_unload(entry.entry_id)
