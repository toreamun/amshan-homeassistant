"""Repairs of the integration: questions to the user about the sensors."""

from typing import TYPE_CHECKING, cast

from homeassistant.components.repairs import RepairsFlow, RepairsFlowResult
from homeassistant.helpers import entity_registry as er

from .always_zero import (
    NOT_DISABLED_BY_ITSELF,
    async_set_handled,
    describe,
    registered_sensors,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


class AlwaysZeroFlow(RepairsFlow):
    """Ask whether to disable the sensors of values that are always 0."""

    def __init__(self, entry_id: str, meter: str, measures: list[str]) -> None:
        """Initialize AlwaysZeroFlow class."""
        self._entry_id = entry_id
        self._meter = meter
        self._measures = measures

    async def async_step_init(
        self,
        user_input: dict[str, str] | None = None,  # noqa: ARG002
    ) -> RepairsFlowResult:
        """Show the two answers, if there still is a sensor to disable."""
        sensors = self._sensors_to_disable()
        if not sensors:
            return self._finish()

        return self.async_show_menu(
            step_id="init",
            menu_options=["disable", "keep"],
            description_placeholders={
                "meter": self._meter,
                "sensors": describe(sensors),
            },
        )

    async def async_step_disable(
        self,
        user_input: dict[str, str] | None = None,  # noqa: ARG002
    ) -> RepairsFlowResult:
        """Disable the sensors. Their history is kept."""
        registry = er.async_get(self.hass)
        for sensor in self._sensors_to_disable():
            registry.async_update_entity(
                sensor.entity_id, disabled_by=er.RegistryEntryDisabler.USER
            )
        return self._finish()

    async def async_step_keep(
        self,
        user_input: dict[str, str] | None = None,  # noqa: ARG002
    ) -> RepairsFlowResult:
        """Leave the sensors as they are."""
        return self._finish()

    def _sensors_to_disable(self) -> list[er.RegistryEntry]:
        """Return the sensors as they are now; they can be renamed at any time."""
        return [
            sensor
            for sensor in registered_sensors(self.hass, self._entry_id, self._measures)
            if sensor.disabled_by in NOT_DISABLED_BY_ITSELF
        ]

    def _finish(self) -> RepairsFlowResult:
        """Remember the answer. Home Assistant deletes the issue."""
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None:
            return self.async_abort(reason="entry_removed")
        async_set_handled(self.hass, entry)
        return self.async_create_entry(data={})


async def async_create_fix_flow(
    hass: HomeAssistant,  # noqa: ARG001
    issue_id: str,  # noqa: ARG001
    data: dict[str, str | int | float | None] | None,
) -> RepairsFlow:
    """Return the flow of an issue. There is only one kind."""
    issue_data = cast("dict[str, str]", data)
    return AlwaysZeroFlow(
        issue_data["entry_id"], issue_data["meter"], issue_data["measures"].split(",")
    )
