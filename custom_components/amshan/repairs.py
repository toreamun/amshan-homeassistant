"""Repairs of the integration: questions to the user about the sensors."""

from typing import TYPE_CHECKING, Any, cast

from homeassistant.components.repairs import RepairsFlow, RepairsFlowResult
from homeassistant.helpers import entity_registry as er

from .always_zero import (
    NOT_DISABLED_BY_ITSELF,
    async_set_handled,
    describe,
    registered_sensors,
)
from .const import CONF_OPTIONS_ENERGY_RESOLUTION
from .energy_resolution import (
    ENERGY_RESOLUTION_SCHEMA,
    RESOLUTION_STANDARD,
    TRANSLATION_KEY as ENERGY_RESOLUTION,
    energy_resolution,
)
from .meter_info import stored_meter_info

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


class EnergyResolutionFlow(RepairsFlow):
    """Ask what the display of a Kamstrup meter shows, which gives the resolution."""

    def __init__(self, entry_id: str) -> None:
        """Initialize EnergyResolutionFlow class."""
        self._entry_id = entry_id

    async def async_step_init(
        self,
        user_input: dict[str, Any] | None = None,  # noqa: ARG002
    ) -> RepairsFlowResult:
        """Go to the question. Repairs gives the issue id as the input, not used."""
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Show the question, and store the answer as the option."""
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None:
            return self.async_abort(reason="entry_removed")
        if energy_resolution(entry.options) is not None:
            # Answered in the options while this was open: that answer is kept
            return self.async_abort(reason="already_answered")
        if user_input is not None:
            resolution = int(user_input[CONF_OPTIONS_ENERGY_RESOLUTION])
            self.hass.config_entries.async_update_entry(
                entry,
                options={**entry.options, CONF_OPTIONS_ENERGY_RESOLUTION: resolution},
            )
            # The sensors read the option when they are made
            self.hass.config_entries.async_schedule_reload(entry.entry_id)
            return self.async_create_entry(data={})

        meter_info = stored_meter_info(entry)
        return self.async_show_form(
            step_id="confirm",
            data_schema=self.add_suggested_values_to_schema(
                ENERGY_RESOLUTION_SCHEMA,
                # The question is only open while it is not answered
                {CONF_OPTIONS_ENERGY_RESOLUTION: str(RESOLUTION_STANDARD)},
            ),
            description_placeholders={
                "meter": meter_info.name if meter_info else entry.title
            },
        )


async def async_create_fix_flow(
    hass: HomeAssistant,  # noqa: ARG001
    issue_id: str,  # noqa: ARG001
    data: dict[str, str | int | float | None] | None,
) -> RepairsFlow:
    """Return the flow of an issue, by its kind.

    Issues about sensors that are always 0 have no kind, as they came first.
    """
    issue_data = cast("dict[str, str]", data)
    if issue_data.get("kind") == ENERGY_RESOLUTION:
        return EnergyResolutionFlow(issue_data["entry_id"])
    return AlwaysZeroFlow(
        issue_data["entry_id"], issue_data["meter"], issue_data["measures"].split(",")
    )
