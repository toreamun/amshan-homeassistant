"""amshan platform."""

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, replace
import datetime as dt
import logging
import math
from typing import TYPE_CHECKING, override

from han import autodecoder, common as han_type, obis_map

from homeassistant import const as ha_const
from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    EntityCategory,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfPower,
    UnitOfReactiveEnergy,
    UnitOfReactivePower,
)
from homeassistant.core import HomeAssistant, State, callback
from homeassistant.helpers import dispatcher
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.util import dt as dt_util
from homeassistant.util.signal_type import SignalTypeFormat

from . import AmsHanConfigEntry, MeasureData, MeterInfo, StopMessage, is_scale_factor
from .const import CONF_METER_INFO, CONF_OPTIONS_SCALE_FACTOR, DOMAIN
from .watchdog import NoDataWatchdog

if TYPE_CHECKING:
    from collections.abc import Iterable

    from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

_LOGGER: logging.Logger = logging.getLogger(__name__)

# No limit: the meter pushes its data, and the sensors have no update or action
PARALLEL_UPDATES = 0


# Signals per config entry, formatted with the entry id. A meter id cannot tell the
# meters apart, as meters that do not send one would share the signal.
SIGNAL_MEASURE: SignalTypeFormat[MeasureData] = SignalTypeFormat(
    f"{DOMAIN}_measure_{{}}"
)
SIGNAL_AVAILABILITY: SignalTypeFormat[bool] = SignalTypeFormat(
    f"{DOMAIN}_availability_{{}}"
)


@dataclass(frozen=True)
class AmsHanSensorEntityDescription(SensorEntityDescription):
    """A class that describes sensor entities."""

    scale: float | None = None
    """Scaling, if any, to be done one the measured value to be in correct unit."""

    decimals: int | None = None
    """Specify a number to round the measure source value to that number of decimals."""

    use_configured_scaling: bool = False
    """Use custom configured scaling."""

    is_hour_sensor: bool = False
    """Is the sensor updated only each hour."""


SENSOR_TYPES: dict[str, AmsHanSensorEntityDescription] = {
    sensor.key: sensor
    for sensor in [
        AmsHanSensorEntityDescription(
            key=obis_map.FIELD_METER_ID,
            translation_key=obis_map.FIELD_METER_ID,
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
        AmsHanSensorEntityDescription(
            key=obis_map.FIELD_METER_MANUFACTURER,
            translation_key=obis_map.FIELD_METER_MANUFACTURER,
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
        AmsHanSensorEntityDescription(
            key=obis_map.FIELD_METER_MANUFACTURER_ID,
            translation_key=obis_map.FIELD_METER_MANUFACTURER_ID,
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
        AmsHanSensorEntityDescription(
            key=obis_map.FIELD_METER_TYPE,
            translation_key=obis_map.FIELD_METER_TYPE,
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
        AmsHanSensorEntityDescription(
            key=obis_map.FIELD_OBIS_LIST_VER_ID,
            translation_key=obis_map.FIELD_OBIS_LIST_VER_ID,
            entity_category=EntityCategory.DIAGNOSTIC,
        ),
        AmsHanSensorEntityDescription(
            key=obis_map.FIELD_ACTIVE_POWER_IMPORT,
            translation_key=obis_map.FIELD_ACTIVE_POWER_IMPORT,
            device_class=SensorDeviceClass.POWER,
            native_unit_of_measurement=UnitOfPower.WATT,
            state_class=SensorStateClass.MEASUREMENT,
            decimals=0,
            use_configured_scaling=True,
        ),
        AmsHanSensorEntityDescription(
            key=obis_map.FIELD_ACTIVE_POWER_EXPORT,
            translation_key=obis_map.FIELD_ACTIVE_POWER_EXPORT,
            device_class=SensorDeviceClass.POWER,
            native_unit_of_measurement=UnitOfPower.WATT,
            state_class=SensorStateClass.MEASUREMENT,
            decimals=0,
            use_configured_scaling=True,
        ),
        AmsHanSensorEntityDescription(
            key=obis_map.FIELD_REACTIVE_POWER_IMPORT,
            translation_key=obis_map.FIELD_REACTIVE_POWER_IMPORT,
            device_class=SensorDeviceClass.REACTIVE_POWER,
            native_unit_of_measurement=UnitOfReactivePower.VOLT_AMPERE_REACTIVE,
            state_class=SensorStateClass.MEASUREMENT,
            decimals=0,
            use_configured_scaling=True,
        ),
        AmsHanSensorEntityDescription(
            key=obis_map.FIELD_REACTIVE_POWER_EXPORT,
            translation_key=obis_map.FIELD_REACTIVE_POWER_EXPORT,
            device_class=SensorDeviceClass.REACTIVE_POWER,
            native_unit_of_measurement=UnitOfReactivePower.VOLT_AMPERE_REACTIVE,
            state_class=SensorStateClass.MEASUREMENT,
            decimals=0,
            use_configured_scaling=True,
        ),
        AmsHanSensorEntityDescription(
            key=obis_map.FIELD_CURRENT_L1,
            translation_key=obis_map.FIELD_CURRENT_L1,
            device_class=SensorDeviceClass.CURRENT,
            native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
            state_class=SensorStateClass.MEASUREMENT,
            decimals=3,
            use_configured_scaling=True,
        ),
        AmsHanSensorEntityDescription(
            key=obis_map.FIELD_CURRENT_L2,
            translation_key=obis_map.FIELD_CURRENT_L2,
            device_class=SensorDeviceClass.CURRENT,
            native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
            state_class=SensorStateClass.MEASUREMENT,
            decimals=3,
            use_configured_scaling=True,
        ),
        AmsHanSensorEntityDescription(
            key=obis_map.FIELD_CURRENT_L3,
            translation_key=obis_map.FIELD_CURRENT_L3,
            device_class=SensorDeviceClass.CURRENT,
            native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
            state_class=SensorStateClass.MEASUREMENT,
            decimals=3,
            use_configured_scaling=True,
        ),
        AmsHanSensorEntityDescription(
            key=obis_map.FIELD_VOLTAGE_L1,
            translation_key=obis_map.FIELD_VOLTAGE_L1,
            device_class=SensorDeviceClass.VOLTAGE,
            native_unit_of_measurement=UnitOfElectricPotential.VOLT,
            state_class=SensorStateClass.MEASUREMENT,
            decimals=1,
        ),
        AmsHanSensorEntityDescription(
            key=obis_map.FIELD_VOLTAGE_L2,
            translation_key=obis_map.FIELD_VOLTAGE_L2,
            device_class=SensorDeviceClass.VOLTAGE,
            native_unit_of_measurement=UnitOfElectricPotential.VOLT,
            state_class=SensorStateClass.MEASUREMENT,
            decimals=1,
        ),
        AmsHanSensorEntityDescription(
            key=obis_map.FIELD_VOLTAGE_L3,
            translation_key=obis_map.FIELD_VOLTAGE_L3,
            device_class=SensorDeviceClass.VOLTAGE,
            native_unit_of_measurement=UnitOfElectricPotential.VOLT,
            state_class=SensorStateClass.MEASUREMENT,
            decimals=1,
        ),
        # Energy is rounded to whole Wh and shown with two decimals, which users can
        # change. The other sensors are shown as Home Assistant shows their device
        # class, with fewer decimals than they keep
        AmsHanSensorEntityDescription(
            key=obis_map.FIELD_ACTIVE_POWER_IMPORT_TOTAL,
            translation_key=obis_map.FIELD_ACTIVE_POWER_IMPORT_TOTAL,
            device_class=SensorDeviceClass.ENERGY,
            native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
            state_class=SensorStateClass.TOTAL_INCREASING,
            scale=0.001,
            decimals=3,
            suggested_display_precision=2,
            use_configured_scaling=True,
            is_hour_sensor=True,
        ),
        AmsHanSensorEntityDescription(
            key=obis_map.FIELD_ACTIVE_POWER_EXPORT_TOTAL,
            translation_key=obis_map.FIELD_ACTIVE_POWER_EXPORT_TOTAL,
            device_class=SensorDeviceClass.ENERGY,
            native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
            state_class=SensorStateClass.TOTAL_INCREASING,
            scale=0.001,
            decimals=3,
            suggested_display_precision=2,
            use_configured_scaling=True,
            is_hour_sensor=True,
        ),
        AmsHanSensorEntityDescription(
            key=obis_map.FIELD_REACTIVE_POWER_IMPORT_TOTAL,
            translation_key=obis_map.FIELD_REACTIVE_POWER_IMPORT_TOTAL,
            device_class=SensorDeviceClass.REACTIVE_ENERGY,
            native_unit_of_measurement=UnitOfReactiveEnergy.KILO_VOLT_AMPERE_REACTIVE_HOUR,
            state_class=SensorStateClass.TOTAL_INCREASING,
            scale=0.001,
            decimals=3,
            suggested_display_precision=2,
            use_configured_scaling=True,
            is_hour_sensor=True,
        ),
        AmsHanSensorEntityDescription(
            key=obis_map.FIELD_REACTIVE_POWER_EXPORT_TOTAL,
            translation_key=obis_map.FIELD_REACTIVE_POWER_EXPORT_TOTAL,
            device_class=SensorDeviceClass.REACTIVE_ENERGY,
            native_unit_of_measurement=UnitOfReactiveEnergy.KILO_VOLT_AMPERE_REACTIVE_HOUR,
            state_class=SensorStateClass.TOTAL_INCREASING,
            scale=0.001,
            decimals=3,
            suggested_display_precision=2,
            use_configured_scaling=True,
            is_hour_sensor=True,
        ),
    ]
}


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: AmsHanConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add hantest sensor platform from a config_entry."""
    _LOGGER.debug("Sensor async_setup_entry starting")

    processor: MeterMeasureProcessor = MeterMeasureProcessor(
        hass,
        config_entry,
        async_add_entities,
        config_entry.runtime_data.integration.measure_queue,
    )

    # start processing loop task
    config_entry.runtime_data.integration.add_task(
        hass.loop.create_task(processor.async_process_measures_loop())
    )

    _LOGGER.debug("Sensor async_setup_entry ended")


class AmsHanEntity(SensorEntity):
    """Representation of a AmsHan sensor."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self,
        entity_description: AmsHanSensorEntityDescription,
        measure_data: MeasureData,
        scale_factor: float,
        meter_info: MeterInfo,
        config_entry: AmsHanConfigEntry,
    ) -> None:
        """Initialize AmsHanEntity class.

        The unique id comes from the meter info of the list, as it always has. The
        device is named from the meter info stored in the config entry, if any.
        """
        if obis_map.FIELD_METER_ID not in measure_data and (
            obis_map.FIELD_METER_MANUFACTURER not in measure_data
            and obis_map.FIELD_METER_MANUFACTURER_ID not in measure_data
        ):
            msg = (
                f"Expected element {obis_map.FIELD_METER_ID} or "
                f"{obis_map.FIELD_METER_MANUFACTURER} / "
                f"{obis_map.FIELD_METER_MANUFACTURER_ID} not in measure_data."
            )
            raise ValueError(msg)

        self.entity_description: AmsHanSensorEntityDescription = entity_description
        self._measure_data = measure_data
        self._scale_factor = (
            int(scale_factor)
            if scale_factor == math.floor(scale_factor)
            else scale_factor
        )
        self._config_entry_id = config_entry.entry_id
        manufacturer = meter_info.manufacturer or meter_info.manufacturer_id
        self.entity_id = f"sensor.{manufacturer}_{entity_description.key}".lower()

        if meter_info.meter_id:
            self._attr_unique_id = (
                f"{meter_info.manufacturer}-{meter_info.meter_id}-"
                f"{entity_description.key}"
            )
        else:
            # The set is written as in existing unique ids, such as "{'Aidon'}None"
            manufacturer_set = {meter_info.manufacturer_id or meter_info.manufacturer}
            self._attr_unique_id = (
                f"CEID-{config_entry.entry_id}-"
                f"{manufacturer_set}{meter_info.type_id}"
                f"-{entity_description.key}"
            )

        stored = config_entry.data.get(CONF_METER_INFO)
        info = (
            MeterInfo.from_dict(stored) if isinstance(stored, Mapping) else meter_info
        )
        self._attr_device_info = DeviceInfo(
            name=info.name,
            identifiers={(DOMAIN, meter_info.unique_id or config_entry.entry_id)},
            manufacturer=info.manufacturer or info.manufacturer_id,
            model=info.type or info.type_id,
            serial_number=info.meter_id,
            # Home Assistant keeps a field DeviceInfo leaves out, so None clears
            # the list version that earlier versions showed as firmware
            sw_version=None,
        )

    @staticmethod
    def is_measure_id_supported(measure_id: str) -> bool:
        """Check if an entity can be created for measure id."""
        return measure_id in SENSOR_TYPES

    @override
    async def async_added_to_hass(self) -> None:
        """Run when entity about to be added to hass."""
        await super().async_added_to_hass()

        @callback
        def on_new_measure(
            measure_data: MeasureData,
        ) -> None:
            if self.measure_id in measure_data:
                self._measure_data = measure_data
                if not self.available:
                    # Written when available again, so no old value comes first
                    return
                if _LOGGER.isEnabledFor(logging.DEBUG):
                    _LOGGER.debug(
                        "Update sensor %s with state %s",
                        self.unique_id,
                        self.state,
                    )
                self.async_write_ha_state()

        @callback
        def on_availability(available: bool) -> None:  # noqa: FBT001
            # Every sensor writes its state, also those not in the next message
            self._attr_available = available
            self.async_write_ha_state()

        # subscribe to update events for this config entry
        self.async_on_remove(
            dispatcher.async_dispatcher_connect(
                self.hass,
                SIGNAL_MEASURE.format(self._config_entry_id),
                on_new_measure,
            )
        )
        self.async_on_remove(
            dispatcher.async_dispatcher_connect(
                self.hass,
                SIGNAL_AVAILABILITY.format(self._config_entry_id),
                on_availability,
            )
        )

    @callback
    @override
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Keep the entity when its entity id changes.

        Defining the hook lets Home Assistant change the id in place. Nothing here
        depends on the entity id, so there is nothing to move.
        """
        super().async_entity_id_changed(old_entity_id)

    @property
    def measure_id(self) -> str:
        """Return the measure_id handled by this entity."""
        return self.entity_description.key

    @property
    @override
    def native_value(self) -> str | int | float | None:
        """Return the native value of the entity."""
        measure = self._measure_data.get(self.measure_id)

        if measure is None:
            return None

        if isinstance(measure, str):
            return measure

        if isinstance(measure, dt.datetime):
            return measure.isoformat()

        if self.entity_description.scale is not None:
            measure = measure * self.entity_description.scale

        if self.entity_description.use_configured_scaling:
            measure = measure * self._scale_factor

        if self.entity_description.decimals is not None:
            measure = (
                round(measure)
                if self.entity_description.decimals == 0
                else round(measure, self.entity_description.decimals)
            )

        return measure


class AmsHanHourlyEntity(AmsHanEntity, RestoreSensor):
    """Representation of a AmsHan sensor each hour."""

    def __init__(
        self,
        entity_description: AmsHanSensorEntityDescription,
        measure_data: MeasureData,
        scale_factor: float,
        meter_info: MeterInfo,
        config_entry: AmsHanConfigEntry,
    ) -> None:
        """Initialize AmsHanHourlyEntity class."""
        super().__init__(
            entity_description,
            measure_data,
            scale_factor,
            meter_info,
            config_entry,
        )
        self._restored_last_state: State | None = None
        self._restored_value: str | int | float | None = None

    @override
    async def async_added_to_hass(self) -> None:
        """Run when entity about to be added to hass."""
        self._restored_last_state = await self.async_get_last_state()
        # Unavailable is stored and restored like any state, but is no value
        if self._restored_last_state and self._restored_last_state.state in {
            ha_const.STATE_UNKNOWN,
            ha_const.STATE_UNAVAILABLE,
        }:
            _LOGGER.debug(
                "Restored state from %s for sensor %s is %s. No need to keep",
                self._restored_last_state.last_updated,
                self.unique_id,
                self._restored_last_state.state,
            )
            self._restored_last_state = None
        if self._restored_last_state is not None:
            self._restored_value = await self._async_restored_native_value(
                self._restored_last_state
            )
            if self._restored_value is None:
                self._restored_last_state = None

        await super().async_added_to_hass()

    @callback
    @override
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Keep the entity when its entity id changes, as the base class does.

        Home Assistant removes and adds again an entity of a custom integration
        unless each of its classes that defines async_added_to_hass, or another
        add or remove hook, has this hook itself or in a subclass. That fallback
        can be removed in Home Assistant 2027.11, and this override when the
        oldest supported version no longer has it.
        """
        super().async_entity_id_changed(old_entity_id)

    async def _async_restored_native_value(
        self, last_state: State
    ) -> str | int | float | None:
        """Return the stored native value, or the state if in the native unit.

        The state is in the unit users chose. Versions before stored only the state.
        """
        data = await self.async_get_last_sensor_data()
        if data is None:
            unit = last_state.attributes.get(ha_const.ATTR_UNIT_OF_MEASUREMENT)
            return last_state.state if unit == self.native_unit_of_measurement else None
        if data.native_unit_of_measurement != self.native_unit_of_measurement:
            _LOGGER.debug(
                "Stored value of %s in %s, not %s, is not restored",
                self.entity_id,
                data.native_unit_of_measurement,
                self.native_unit_of_measurement,
            )
            return None
        value = data.native_value
        if isinstance(value, str | int | float) and not isinstance(value, bool):
            return value
        return None

    @property
    @override
    def native_value(self) -> str | int | float | None:
        """Return native value from current measure or cache if current hour."""
        measured_value = super().native_value
        if measured_value is not None:
            self._restored_last_state = None  # no need for restored state anymore
            return measured_value

        if self._restored_last_state:
            if self._is_restored_state_from_current_hour():
                _LOGGER.debug(
                    "Use restored state from %s for sensor %s",
                    self._restored_last_state.last_reported,
                    self.unique_id,
                )
                return self._restored_value

            _LOGGER.debug(
                "Restored state from %s for sensor %s is too old to be used",
                self._restored_last_state.last_reported,
                self.unique_id,
            )

            self._restored_last_state = None

        return None

    def _is_restored_state_from_current_hour(self) -> bool:
        if not self._restored_last_state:
            return False
        # Last reported, as last updated is when the value last changed, which
        # can be hours ago for a register that stands still
        reported = self._restored_last_state.last_reported
        now = dt_util.utcnow()
        return now.hour == reported.hour and now - reported < dt.timedelta(hours=1)


class MeterMeasureProcessor:
    """Process meter measures from queue and setup/update entities."""

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: AmsHanConfigEntry,
        async_add_entities: AddConfigEntryEntitiesCallback,
        measure_queue: asyncio.Queue[han_type.MeterMessageBase],
    ) -> None:
        """Initialize MeterMeasureProcessor class."""
        self._hass = hass
        self._async_add_entities = async_add_entities
        self._measure_queue = measure_queue
        self._decoder: autodecoder.AutoDecoder = autodecoder.AutoDecoder()
        self._known_measures: set[str] = set()
        scale_factor = config_entry.options.get(CONF_OPTIONS_SCALE_FACTOR, 1.0)
        if not is_scale_factor(scale_factor):
            # Older versions stored 0 and infinity, which is read back as None
            _LOGGER.warning(
                "The scale factor %s is not a number above 0, so 1 is used. "
                "Set it in the options of the integration",
                scale_factor,
            )
            scale_factor = 1.0
        self._scale_factor = float(scale_factor)
        self._config_entry = config_entry
        self._config_entry_id: str = config_entry.entry_id
        stored = config_entry.data.get(CONF_METER_INFO)
        self._stored_meter_info = (
            MeterInfo.from_dict(stored) if isinstance(stored, Mapping) else None
        )
        self._stored_meter_id = (
            self._stored_meter_info.meter_id if self._stored_meter_info else None
        )
        self._warned_about_another_meter = False
        self._last_meter_id_was_another = False
        self._meter_info: MeterInfo | None = None
        self._is_p1 = False
        self._watchdog = NoDataWatchdog(
            hass,
            self._availability_changed,
            config_entry.runtime_data.integration.drop_connection,
        )

    async def async_process_measures_loop(self) -> None:
        """Start processing loop. Exits on StopMessage from queue."""
        _LOGGER.debug("Processing loop starting")
        stop_watchdog = self._watchdog.async_start()
        try:
            await self._async_process_measures()
        finally:
            stop_watchdog()

    async def _async_process_measures(self) -> None:
        while True:
            try:
                decoded = await self._async_decode_next_valid_message()
                if decoded is None:
                    _LOGGER.debug("Received stop signal. Exit processing")
                    return

                message, is_p1 = decoded
                _LOGGER.debug("Received meter measures: %s", message)
                if self._is_from_another_meter(message, is_p1=is_p1):
                    continue
                self._is_p1 = is_p1
                self._update_entities(message)
                self._watchdog.data_received()
            except asyncio.CancelledError:
                _LOGGER.debug("Processing loop cancelled")
                return
            except Exception:
                _LOGGER.exception("Error processing meter readings")

    async def _async_decode_next_valid_message(
        self,
    ) -> tuple[MeasureData, bool] | None:
        """Return the next decoded message and whether it is P1, or None to stop."""
        while True:
            message = await self._measure_queue.get()
            if isinstance(message, StopMessage):
                # stop signal reveived
                return None
            self._watchdog.message_received()

            try:
                decoded_measure = self._decoder.decode_message(message)
                if decoded_measure:
                    _LOGGER.debug("Decoded meter message: %s", decoded_measure)
                    return (
                        decoded_measure,
                        message.message_type == han_type.MeterMessageType.P1,
                    )

                _LOGGER.warning(
                    "Could not decode meter message: %s",
                    message.as_bytes.hex() if message.as_bytes else b"",
                )
            except Exception:
                _LOGGER.exception(
                    "Exception when decoding meter message: %s",
                    message.as_bytes.hex() if message.as_bytes else b"",
                )

    def _is_from_another_meter(self, measure_data: MeasureData, *, is_p1: bool) -> bool:
        """Return whether a list has another meter id than the stored one.

        Such a list comes from another meter on the same connection or topic, or from
        a meter that has replaced it. A list without a meter id, such as the short
        list with the power, goes with the last list that had one.

        The meter id of a P1 telegram may be that of a device on the meter's M-Bus,
        such as a gas meter, which can be replaced: han keys such a 0-n:96.1.0 as the
        meter id. The id of the electricity meter itself, 0-0:96.1.1, is keyed as the
        meter type, and P1 is checked by that, when it is stored and sent.
        """
        if is_p1:
            # Only when both are there, and without the lists after it
            stored = self._stored_meter_info and self._stored_meter_info.type
            meter_id = measure_data.get(obis_map.FIELD_METER_TYPE)
            if not stored or not meter_id:
                return False
            is_another = meter_id != stored
        else:
            if not self._stored_meter_id:
                return False
            meter_id = measure_data.get(obis_map.FIELD_METER_ID)
            if not meter_id:
                return self._last_meter_id_was_another
            is_another = self._last_meter_id_was_another = (
                meter_id != self._stored_meter_id
            )
        if is_another and not self._warned_about_another_meter:
            self._warned_about_another_meter = True
            # Without the meter ids, which are serial numbers
            _LOGGER.warning(
                "Data from a meter with another meter ID than the one set up for %s "
                "is ignored, and so is data without a meter ID that comes after it. "
                "Several meters on one connection or MQTT topic are not supported. If "
                "the meter has been replaced, remove the entry and set it up again",
                self._config_entry.title,
            )
        return is_another

    def _availability_changed(self, available: bool) -> None:  # noqa: FBT001
        dispatcher.async_dispatcher_send(
            self._hass, SIGNAL_AVAILABILITY.format(self._config_entry_id), available
        )

    def _update_entities(self, measure_data: MeasureData) -> None:
        self._ensure_entities_are_created(measure_data)

        # signal all entities to update with new measure data
        if self._known_measures:
            dispatcher.async_dispatcher_send(
                self._hass, SIGNAL_MEASURE.format(self._config_entry_id), measure_data
            )

    def _ensure_entities_are_created(self, measure_data: MeasureData) -> None:
        # Norwegian short message does not have enough data to register
        # entities with unique_id. Check for voltage to detect if this
        # is not a short message
        if obis_map.FIELD_VOLTAGE_L1 in measure_data:
            missing_measures = measure_data.keys() - self._known_measures

            if missing_measures:
                # Add hourly sensors before measurement is available to avoid long delay
                hour_sensors = {
                    s.key for s in SENSOR_TYPES.values() if s.is_hour_sensor
                }
                missing_hour_sensors = hour_sensors - self._known_measures
                if missing_hour_sensors:
                    missing_measures.update(missing_hour_sensors)

                new_enitities = self._create_entities(missing_measures, measure_data)
                if new_enitities:
                    self._add_entities(new_enitities)

    def _add_entities(self, entities: list[AmsHanEntity]) -> None:
        new_measures = [x.measure_id for x in entities]
        self._known_measures.update(new_measures)
        _LOGGER.debug(
            "Register new entities for measures: %s",
            new_measures,
        )
        self._async_add_entities(entities)

    def _store_meter_info(self, meter_info: MeterInfo) -> None:
        """Store the meter info in an entry from a version that did not store it.

        This is the meter info the unique ids come from. Changing the data does not
        reload the entry, only the options flow does. From now on, lists with another
        meter id are ignored.
        """
        entry = self._config_entry
        if CONF_METER_INFO not in entry.data:
            self._hass.config_entries.async_update_entry(
                entry, data={**entry.data, CONF_METER_INFO: meter_info.as_dict()}
            )
            self._stored_meter_info = meter_info
            self._stored_meter_id = meter_info.meter_id

    def _meter_info_of(self, measure_data: MeasureData) -> MeterInfo:
        """Return the meter info the unique ids come from.

        For P1, the stored meter id is kept: it may be that of a device on the M-Bus
        that has since been replaced, and the unique ids are made with it.
        """
        meter_info = MeterInfo.from_measure_data(measure_data)
        if self._is_p1 and self._stored_meter_id:
            return replace(meter_info, meter_id=self._stored_meter_id)
        return meter_info

    def _create_entities(
        self,
        new_measures: Iterable[str],
        measure_data: MeasureData,
    ) -> list[AmsHanEntity]:
        new_enitities: list[AmsHanEntity] = []
        for measure_id in new_measures:
            if AmsHanEntity.is_measure_id_supported(measure_id):
                if not self._meter_info:
                    self._meter_info = self._meter_info_of(measure_data)
                    self._store_meter_info(self._meter_info)

                entity_description = SENSOR_TYPES[measure_id]
                new_entity = (
                    AmsHanHourlyEntity(
                        entity_description,
                        measure_data,
                        self._scale_factor,
                        self._meter_info,
                        self._config_entry,
                    )
                    if entity_description.is_hour_sensor
                    else AmsHanEntity(
                        entity_description,
                        measure_data,
                        self._scale_factor,
                        self._meter_info,
                        self._config_entry,
                    )
                )
                new_enitities.append(new_entity)
            else:
                _LOGGER.debug("Ignore unhandled measure_id %s", measure_id)
        return new_enitities
