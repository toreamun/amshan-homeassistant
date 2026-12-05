"""Tests for the config flow and options flow."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant.common import MockConfigEntry

from custom_components.amshan.const import CONF_OPTIONS_SCALE_FACTOR, DOMAIN

from . import tcp_data


@pytest.mark.xfail(
    raises=ImportError,
    strict=True,
    reason="config_flow.py imports async_timeout, not a Home Assistant dependency",
)
def test_config_flow_imports_without_async_timeout() -> None:
    """The config flow can be imported when async_timeout is not installed."""
    # A separate process, so a fresh import does not replace the registered flow handler
    code = """
import sys
sys.modules["async_timeout"] = None
try:
    import custom_components.amshan.config_flow
except ModuleNotFoundError as ex:
    sys.exit(3 if ex.name == "async_timeout" else 1)
"""
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code],
        capture_output=True,
        check=False,
        cwd=Path(__file__).parents[1],
        text=True,
    )
    if result.returncode == 3:
        msg = "config_flow.py needs async_timeout"
        raise ImportError(msg)
    assert result.returncode == 0, result.stderr


@pytest.mark.xfail(
    raises=AttributeError,
    strict=True,
    reason="AmsHanOptionsFlowHandler assigns the read-only OptionsFlow.config_entry",
)
async def test_options_flow_sets_scale_factor(hass: HomeAssistant) -> None:
    """Options flow stores the scale factor."""
    entry = MockConfigEntry(domain=DOMAIN, version=3, data=tcp_data())
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={CONF_OPTIONS_SCALE_FACTOR: 2.5}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {CONF_OPTIONS_SCALE_FACTOR: 2.5}
