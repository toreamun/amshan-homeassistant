"""Tests of the brand images Home Assistant shows for the integration."""

from pathlib import Path
import struct

from pytest_homeassistant.typing import ClientSessionGenerator

import custom_components.amshan
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

ICON = Path(custom_components.amshan.__file__).parent / "brand" / "icon.png"


async def test_icon_is_served_from_the_brand_folder(
    hass: HomeAssistant, hass_client: ClientSessionGenerator
) -> None:
    """Home Assistant serves the icon in the brand folder of the integration.

    Without it, Home Assistant would look for the icon in the brands repository.
    """
    assert await async_setup_component(hass, "brands", {})
    client = await hass_client()

    response = await client.get(
        "/api/brands/integration/amshan/icon.png", params={"placeholder": "no"}
    )

    assert response.status == 200
    assert await response.read() == ICON.read_bytes()


def test_icon_is_a_square_png_of_256_pixels() -> None:
    """The brands repository asks for a square PNG of 256 by 256 pixels."""
    data = ICON.read_bytes()

    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    width, height = struct.unpack(">II", data[16:24])
    assert (width, height) == (256, 256)
