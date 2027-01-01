"""The sensors of a meter, and the loop that updates them.

MeterMeasureProcessor takes the messages of the meter from a queue and decodes them.
MeterSensors adds the sensors from the long lists, and sends each list to the sensors of
the entry with a dispatcher signal. A sensor writes its state when the list has its
measure. The live energy sensors take the power and the register of each list, and
write at an interval.
"""

import asyncio
from dataclasses import dataclass
import datetime as dt
import logging
import math
import traceback
from typing import TYPE_CHECKING, Any, Self, override

from han import autodecoder, common as han_type, obis_map

from homeassistant import const as ha_const
from homeassistant.components.sensor import (
    DOMAIN as SENSOR_DOMAIN,
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorExtraStoredData,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    EntityCategory,
    UnitOfApparentPower,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfFrequency,
    UnitOfPower,
    UnitOfReactiveEnergy,
    UnitOfReactivePower,
)
from homeassistant.core import HomeAssistant, State, callback
from homeassistant.helpers import dispatcher, entity_registry as er, restore_state
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.event import async_track_utc_time_change
from homeassistant.util import dt as dt_util
from homeassistant.util.signal_type import SignalTypeFormat

from . import (
    AmsHanConfigEntry,
    MeasureData,
    StopMessage,
    is_scale_factor,
    live_energy_interval,
    log_task_error,
)
from .always_zero import always_zero_measures, async_ask_about_sensors
from .const import (
    CONF_METER_INFO,
    CONF_OPTIONS_ENERGY_RESOLUTION,
    CONF_OPTIONS_SCALE_FACTOR,
    DOMAIN,
)
from .energy_resolution import (
    ENERGY_REGISTERS,
    async_ask_about_resolution,
    energy_resolution,
    register_factor,
)
from .live_energy import MAX_GAP, LiveEnergyEstimator
from .meter_info import MeterInfo, stored_meter_info
from .security_keys import security_keys_of
from .watchdog import NoDataWatchdog

if TYPE_CHECKING:
    from collections.abc import Sequence

    from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

_LOGGER: logging.Logger = logging.getLogger(__name__)

# The live energy warns once when it has used no register for this long, whether they
# are left out or do not come, as it then does not follow the meter
NO_REGISTER_USED_WARNING = dt.timedelta(hours=3).total_seconds()

# Power samples further apart than MAX_GAP this many times in a row: the live energy
# warns that it only follows the hourly register. One gap is missing data.
POWER_GAPS_WARNING = 3

# No limit: the meter pushes its data, and the sensors have no update or action
PARALLEL_UPDATES = 0

# Broken messages in a row before a warning, so that noise now and then gives none
BROKEN_MESSAGES_WARNING = 10


# Signals per config entry, formatted with the entry id. A meter id cannot tell the
# meters apart, as meters that do not send one would share the signal.
SIGNAL_MEASURE: SignalTypeFormat[MeasureData] = SignalTypeFormat(
    f"{DOMAIN}_measure_{{}}"
)
SIGNAL_AVAILABILITY: SignalTypeFormat[bool] = SignalTypeFormat(
    f"{DOMAIN}_availability_{{}}"
)


# The P1 fields of each tariff and quadrant, in their order, and the counts
ACTIVE_IMPORT_TARIFFS = (
    obis_map.FIELD_ACTIVE_POWER_IMPORT_TOTAL_TARIFF_1,
    obis_map.FIELD_ACTIVE_POWER_IMPORT_TOTAL_TARIFF_2,
    obis_map.FIELD_ACTIVE_POWER_IMPORT_TOTAL_TARIFF_3,
    obis_map.FIELD_ACTIVE_POWER_IMPORT_TOTAL_TARIFF_4,
)
ACTIVE_EXPORT_TARIFFS = (
    obis_map.FIELD_ACTIVE_POWER_EXPORT_TOTAL_TARIFF_1,
    obis_map.FIELD_ACTIVE_POWER_EXPORT_TOTAL_TARIFF_2,
    obis_map.FIELD_ACTIVE_POWER_EXPORT_TOTAL_TARIFF_3,
    obis_map.FIELD_ACTIVE_POWER_EXPORT_TOTAL_TARIFF_4,
)
REACTIVE_IMPORT_TARIFFS = (
    obis_map.FIELD_REACTIVE_POWER_IMPORT_TOTAL_TARIFF_1,
    obis_map.FIELD_REACTIVE_POWER_IMPORT_TOTAL_TARIFF_2,
    obis_map.FIELD_REACTIVE_POWER_IMPORT_TOTAL_TARIFF_3,
    obis_map.FIELD_REACTIVE_POWER_IMPORT_TOTAL_TARIFF_4,
)
REACTIVE_EXPORT_TARIFFS = (
    obis_map.FIELD_REACTIVE_POWER_EXPORT_TOTAL_TARIFF_1,
    obis_map.FIELD_REACTIVE_POWER_EXPORT_TOTAL_TARIFF_2,
    obis_map.FIELD_REACTIVE_POWER_EXPORT_TOTAL_TARIFF_3,
    obis_map.FIELD_REACTIVE_POWER_EXPORT_TOTAL_TARIFF_4,
)
REACTIVE_QUADRANT_TOTALS = (
    obis_map.FIELD_REACTIVE_POWER_Q1_TOTAL,
    obis_map.FIELD_REACTIVE_POWER_Q2_TOTAL,
    obis_map.FIELD_REACTIVE_POWER_Q3_TOTAL,
    obis_map.FIELD_REACTIVE_POWER_Q4_TOTAL,
)
P1_COUNTS = (
    obis_map.FIELD_POWER_FAILURES,
    obis_map.FIELD_LONG_POWER_FAILURES,
    obis_map.FIELD_VOLTAGE_SAGS_L1,
    obis_map.FIELD_VOLTAGE_SAGS_L2,
    obis_map.FIELD_VOLTAGE_SAGS_L3,
    obis_map.FIELD_VOLTAGE_SWELLS_L1,
    obis_map.FIELD_VOLTAGE_SWELLS_L2,
    obis_map.FIELD_VOLTAGE_SWELLS_L3,
)


@dataclass(frozen=True)
class AmsHanSensorEntityDescription(SensorEntityDescription):
    """A class that describes sensor entities."""

    scale: float | None = None
    """Scaling, if any, to be done on the measured value to be in correct unit."""

    decimals: int | None = None
    """Specify a number to round the measure source value to that number of decimals."""

    use_configured_scaling: bool = False
    """Use custom configured scaling."""

    is_hour_sensor: bool = False
    """Is the sensor updated only each hour."""

    numbers_only: bool = False
    """Show only a number. han keeps a value with a unit it does not know as text,
    which would be read in another scale."""

    enabled_without: tuple[str, ...] = ()
    """Enabled by default only when the list the sensor is made from has none of
    these measures, which make it needless: the total beside the energy of a tariff,
    and the register or the tariffs beside the live energy."""

    def is_needless_with(self, measure_data: MeasureData) -> bool:
        """Return whether the list has a measure that makes the sensor needless.

        Only a number does: han keeps a value without a unit as text, which shows
        nothing.
        """
        return any(
            isinstance(value, int | float) and not isinstance(value, bool)
            for value in map(measure_data.get, self.enabled_without)
        )


SENSOR_TYPES: dict[str, AmsHanSensorEntityDescription] = {
    sensor.key: sensor
    for sensor in [
        AmsHanSensorEntityDescription(
            key=obis_map.FIELD_METER_ID,
            translation_key=obis_map.FIELD_METER_ID,
            entity_category=EntityCategory.DIAGNOSTIC,
            entity_registry_enabled_default=False,
        ),
        AmsHanSensorEntityDescription(
            key=obis_map.FIELD_METER_MANUFACTURER,
            translation_key=obis_map.FIELD_METER_MANUFACTURER,
            entity_category=EntityCategory.DIAGNOSTIC,
            entity_registry_enabled_default=False,
        ),
        AmsHanSensorEntityDescription(
            key=obis_map.FIELD_METER_MANUFACTURER_ID,
            translation_key=obis_map.FIELD_METER_MANUFACTURER_ID,
            entity_category=EntityCategory.DIAGNOSTIC,
            entity_registry_enabled_default=False,
        ),
        AmsHanSensorEntityDescription(
            key=obis_map.FIELD_METER_TYPE,
            translation_key=obis_map.FIELD_METER_TYPE,
            entity_category=EntityCategory.DIAGNOSTIC,
            entity_registry_enabled_default=False,
        ),
        AmsHanSensorEntityDescription(
            key=obis_map.FIELD_OBIS_LIST_VER_ID,
            translation_key=obis_map.FIELD_OBIS_LIST_VER_ID,
            entity_category=EntityCategory.DIAGNOSTIC,
            entity_registry_enabled_default=False,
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
            key=obis_map.FIELD_ACTIVE_POWER_IMPORT_L1,
            translation_key=obis_map.FIELD_ACTIVE_POWER_IMPORT_L1,
            device_class=SensorDeviceClass.POWER,
            native_unit_of_measurement=UnitOfPower.WATT,
            state_class=SensorStateClass.MEASUREMENT,
            decimals=0,
            use_configured_scaling=True,
        ),
        AmsHanSensorEntityDescription(
            key=obis_map.FIELD_ACTIVE_POWER_IMPORT_L2,
            translation_key=obis_map.FIELD_ACTIVE_POWER_IMPORT_L2,
            device_class=SensorDeviceClass.POWER,
            native_unit_of_measurement=UnitOfPower.WATT,
            state_class=SensorStateClass.MEASUREMENT,
            decimals=0,
            use_configured_scaling=True,
        ),
        AmsHanSensorEntityDescription(
            key=obis_map.FIELD_ACTIVE_POWER_IMPORT_L3,
            translation_key=obis_map.FIELD_ACTIVE_POWER_IMPORT_L3,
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
            key=obis_map.FIELD_ACTIVE_POWER_EXPORT_L1,
            translation_key=obis_map.FIELD_ACTIVE_POWER_EXPORT_L1,
            device_class=SensorDeviceClass.POWER,
            native_unit_of_measurement=UnitOfPower.WATT,
            state_class=SensorStateClass.MEASUREMENT,
            decimals=0,
            use_configured_scaling=True,
        ),
        AmsHanSensorEntityDescription(
            key=obis_map.FIELD_ACTIVE_POWER_EXPORT_L2,
            translation_key=obis_map.FIELD_ACTIVE_POWER_EXPORT_L2,
            device_class=SensorDeviceClass.POWER,
            native_unit_of_measurement=UnitOfPower.WATT,
            state_class=SensorStateClass.MEASUREMENT,
            decimals=0,
            use_configured_scaling=True,
        ),
        AmsHanSensorEntityDescription(
            key=obis_map.FIELD_ACTIVE_POWER_EXPORT_L3,
            translation_key=obis_map.FIELD_ACTIVE_POWER_EXPORT_L3,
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
            key=obis_map.FIELD_REACTIVE_POWER_IMPORT_L1,
            translation_key=obis_map.FIELD_REACTIVE_POWER_IMPORT_L1,
            entity_registry_enabled_default=False,
            device_class=SensorDeviceClass.REACTIVE_POWER,
            native_unit_of_measurement=UnitOfReactivePower.VOLT_AMPERE_REACTIVE,
            state_class=SensorStateClass.MEASUREMENT,
            decimals=0,
            use_configured_scaling=True,
        ),
        AmsHanSensorEntityDescription(
            key=obis_map.FIELD_REACTIVE_POWER_IMPORT_L2,
            translation_key=obis_map.FIELD_REACTIVE_POWER_IMPORT_L2,
            entity_registry_enabled_default=False,
            device_class=SensorDeviceClass.REACTIVE_POWER,
            native_unit_of_measurement=UnitOfReactivePower.VOLT_AMPERE_REACTIVE,
            state_class=SensorStateClass.MEASUREMENT,
            decimals=0,
            use_configured_scaling=True,
        ),
        AmsHanSensorEntityDescription(
            key=obis_map.FIELD_REACTIVE_POWER_IMPORT_L3,
            translation_key=obis_map.FIELD_REACTIVE_POWER_IMPORT_L3,
            entity_registry_enabled_default=False,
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
            key=obis_map.FIELD_REACTIVE_POWER_EXPORT_L1,
            translation_key=obis_map.FIELD_REACTIVE_POWER_EXPORT_L1,
            entity_registry_enabled_default=False,
            device_class=SensorDeviceClass.REACTIVE_POWER,
            native_unit_of_measurement=UnitOfReactivePower.VOLT_AMPERE_REACTIVE,
            state_class=SensorStateClass.MEASUREMENT,
            decimals=0,
            use_configured_scaling=True,
        ),
        AmsHanSensorEntityDescription(
            key=obis_map.FIELD_REACTIVE_POWER_EXPORT_L2,
            translation_key=obis_map.FIELD_REACTIVE_POWER_EXPORT_L2,
            entity_registry_enabled_default=False,
            device_class=SensorDeviceClass.REACTIVE_POWER,
            native_unit_of_measurement=UnitOfReactivePower.VOLT_AMPERE_REACTIVE,
            state_class=SensorStateClass.MEASUREMENT,
            decimals=0,
            use_configured_scaling=True,
        ),
        AmsHanSensorEntityDescription(
            key=obis_map.FIELD_REACTIVE_POWER_EXPORT_L3,
            translation_key=obis_map.FIELD_REACTIVE_POWER_EXPORT_L3,
            entity_registry_enabled_default=False,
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
        # A power factor from 0 to 1, as han reads it, which the device class takes
        # without a unit. The ratio of a current transformer does not change it
        AmsHanSensorEntityDescription(
            key=obis_map.FIELD_POWER_FACTOR,
            translation_key=obis_map.FIELD_POWER_FACTOR,
            device_class=SensorDeviceClass.POWER_FACTOR,
            state_class=SensorStateClass.MEASUREMENT,
            decimals=2,
            numbers_only=True,
        ),
        AmsHanSensorEntityDescription(
            key=obis_map.FIELD_POWER_FACTOR_L1,
            translation_key=obis_map.FIELD_POWER_FACTOR_L1,
            device_class=SensorDeviceClass.POWER_FACTOR,
            state_class=SensorStateClass.MEASUREMENT,
            decimals=2,
            numbers_only=True,
            entity_registry_enabled_default=False,
        ),
        AmsHanSensorEntityDescription(
            key=obis_map.FIELD_POWER_FACTOR_L2,
            translation_key=obis_map.FIELD_POWER_FACTOR_L2,
            device_class=SensorDeviceClass.POWER_FACTOR,
            state_class=SensorStateClass.MEASUREMENT,
            decimals=2,
            numbers_only=True,
            entity_registry_enabled_default=False,
        ),
        AmsHanSensorEntityDescription(
            key=obis_map.FIELD_POWER_FACTOR_L3,
            translation_key=obis_map.FIELD_POWER_FACTOR_L3,
            device_class=SensorDeviceClass.POWER_FACTOR,
            state_class=SensorStateClass.MEASUREMENT,
            decimals=2,
            numbers_only=True,
            entity_registry_enabled_default=False,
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
        # The energy of each phase, sent with every list by the meters that have it.
        # Not hourly sensors, which are made for every meter before the hourly list
        AmsHanSensorEntityDescription(
            key=obis_map.FIELD_ACTIVE_POWER_IMPORT_TOTAL_L1,
            translation_key=obis_map.FIELD_ACTIVE_POWER_IMPORT_TOTAL_L1,
            device_class=SensorDeviceClass.ENERGY,
            native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
            state_class=SensorStateClass.TOTAL_INCREASING,
            scale=0.001,
            decimals=3,
            suggested_display_precision=2,
            use_configured_scaling=True,
            entity_registry_enabled_default=False,
        ),
        AmsHanSensorEntityDescription(
            key=obis_map.FIELD_ACTIVE_POWER_IMPORT_TOTAL_L2,
            translation_key=obis_map.FIELD_ACTIVE_POWER_IMPORT_TOTAL_L2,
            device_class=SensorDeviceClass.ENERGY,
            native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
            state_class=SensorStateClass.TOTAL_INCREASING,
            scale=0.001,
            decimals=3,
            suggested_display_precision=2,
            use_configured_scaling=True,
            entity_registry_enabled_default=False,
        ),
        AmsHanSensorEntityDescription(
            key=obis_map.FIELD_ACTIVE_POWER_IMPORT_TOTAL_L3,
            translation_key=obis_map.FIELD_ACTIVE_POWER_IMPORT_TOTAL_L3,
            device_class=SensorDeviceClass.ENERGY,
            native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
            state_class=SensorStateClass.TOTAL_INCREASING,
            scale=0.001,
            decimals=3,
            suggested_display_precision=2,
            use_configured_scaling=True,
            entity_registry_enabled_default=False,
        ),
        AmsHanSensorEntityDescription(
            key=obis_map.FIELD_ACTIVE_POWER_EXPORT_TOTAL_L1,
            translation_key=obis_map.FIELD_ACTIVE_POWER_EXPORT_TOTAL_L1,
            device_class=SensorDeviceClass.ENERGY,
            native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
            state_class=SensorStateClass.TOTAL_INCREASING,
            scale=0.001,
            decimals=3,
            suggested_display_precision=2,
            use_configured_scaling=True,
            entity_registry_enabled_default=False,
        ),
        AmsHanSensorEntityDescription(
            key=obis_map.FIELD_ACTIVE_POWER_EXPORT_TOTAL_L2,
            translation_key=obis_map.FIELD_ACTIVE_POWER_EXPORT_TOTAL_L2,
            device_class=SensorDeviceClass.ENERGY,
            native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
            state_class=SensorStateClass.TOTAL_INCREASING,
            scale=0.001,
            decimals=3,
            suggested_display_precision=2,
            use_configured_scaling=True,
            entity_registry_enabled_default=False,
        ),
        AmsHanSensorEntityDescription(
            key=obis_map.FIELD_ACTIVE_POWER_EXPORT_TOTAL_L3,
            translation_key=obis_map.FIELD_ACTIVE_POWER_EXPORT_TOTAL_L3,
            device_class=SensorDeviceClass.ENERGY,
            native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
            state_class=SensorStateClass.TOTAL_INCREASING,
            scale=0.001,
            decimals=3,
            suggested_display_precision=2,
            use_configured_scaling=True,
            entity_registry_enabled_default=False,
        ),
        # The fields below are sent in P1 telegrams of countries outside the Nordics.
        # Meters that send the energy of each tariff and no total get the tariffs
        # enabled
        *(
            AmsHanSensorEntityDescription(
                key=key,
                translation_key=key,
                device_class=SensorDeviceClass.ENERGY,
                native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
                state_class=SensorStateClass.TOTAL_INCREASING,
                scale=0.001,
                decimals=3,
                suggested_display_precision=2,
                use_configured_scaling=True,
                numbers_only=True,
                enabled_without=(total,),
            )
            for total, keys in (
                (
                    obis_map.FIELD_ACTIVE_POWER_IMPORT_TOTAL,
                    ACTIVE_IMPORT_TARIFFS,
                ),
                (
                    obis_map.FIELD_ACTIVE_POWER_EXPORT_TOTAL,
                    ACTIVE_EXPORT_TARIFFS,
                ),
            )
            for key in keys
        ),
        *(
            AmsHanSensorEntityDescription(
                key=key,
                translation_key=key,
                entity_registry_enabled_default=False,
                device_class=SensorDeviceClass.REACTIVE_ENERGY,
                native_unit_of_measurement=UnitOfReactiveEnergy.KILO_VOLT_AMPERE_REACTIVE_HOUR,
                state_class=SensorStateClass.TOTAL_INCREASING,
                scale=0.001,
                decimals=3,
                suggested_display_precision=2,
                use_configured_scaling=True,
                numbers_only=True,
            )
            for key in (
                *REACTIVE_IMPORT_TARIFFS,
                *REACTIVE_EXPORT_TARIFFS,
                *REACTIVE_QUADRANT_TOTALS,
            )
        ),
        *(
            AmsHanSensorEntityDescription(
                key=key,
                translation_key=key,
                entity_registry_enabled_default=False,
                device_class=SensorDeviceClass.REACTIVE_POWER,
                native_unit_of_measurement=UnitOfReactivePower.VOLT_AMPERE_REACTIVE,
                state_class=SensorStateClass.MEASUREMENT,
                decimals=0,
                use_configured_scaling=True,
                numbers_only=True,
            )
            for key in (
                obis_map.FIELD_REACTIVE_POWER_Q1,
                obis_map.FIELD_REACTIVE_POWER_Q2,
                obis_map.FIELD_REACTIVE_POWER_Q3,
                obis_map.FIELD_REACTIVE_POWER_Q4,
            )
        ),
        AmsHanSensorEntityDescription(
            key=obis_map.FIELD_ACTIVE_POWER_ABSOLUTE_TOTAL,
            translation_key=obis_map.FIELD_ACTIVE_POWER_ABSOLUTE_TOTAL,
            entity_registry_enabled_default=False,
            device_class=SensorDeviceClass.ENERGY,
            native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
            state_class=SensorStateClass.TOTAL_INCREASING,
            scale=0.001,
            decimals=3,
            suggested_display_precision=2,
            use_configured_scaling=True,
            numbers_only=True,
        ),
        *(
            AmsHanSensorEntityDescription(
                key=key,
                translation_key=key,
                entity_registry_enabled_default=False,
                device_class=SensorDeviceClass.APPARENT_POWER,
                native_unit_of_measurement=UnitOfApparentPower.VOLT_AMPERE,
                state_class=SensorStateClass.MEASUREMENT,
                decimals=0,
                use_configured_scaling=True,
                numbers_only=True,
            )
            for key in (
                obis_map.FIELD_APPARENT_POWER_IMPORT,
                obis_map.FIELD_APPARENT_POWER_EXPORT,
            )
        ),
        # The current average demand, as Belgian and Swiss meters send it
        AmsHanSensorEntityDescription(
            key=obis_map.FIELD_ACTIVE_POWER_IMPORT_CURRENT_AVERAGE,
            translation_key=obis_map.FIELD_ACTIVE_POWER_IMPORT_CURRENT_AVERAGE,
            device_class=SensorDeviceClass.POWER,
            native_unit_of_measurement=UnitOfPower.WATT,
            state_class=SensorStateClass.MEASUREMENT,
            decimals=0,
            use_configured_scaling=True,
            numbers_only=True,
        ),
        AmsHanSensorEntityDescription(
            key=obis_map.FIELD_FREQUENCY,
            translation_key=obis_map.FIELD_FREQUENCY,
            entity_category=EntityCategory.DIAGNOSTIC,
            entity_registry_enabled_default=False,
            device_class=SensorDeviceClass.FREQUENCY,
            native_unit_of_measurement=UnitOfFrequency.HERTZ,
            state_class=SensorStateClass.MEASUREMENT,
            decimals=2,
            numbers_only=True,
        ),
        AmsHanSensorEntityDescription(
            key=obis_map.FIELD_ACTIVE_TARIFF,
            translation_key=obis_map.FIELD_ACTIVE_TARIFF,
            entity_category=EntityCategory.DIAGNOSTIC,
            entity_registry_enabled_default=False,
        ),
        *(
            AmsHanSensorEntityDescription(
                key=key,
                translation_key=key,
                entity_category=EntityCategory.DIAGNOSTIC,
                entity_registry_enabled_default=False,
                state_class=SensorStateClass.TOTAL_INCREASING,
            )
            for key in P1_COUNTS
        ),
    ]
}

_HOUR_SENSORS = frozenset(
    key for key, description in SENSOR_TYPES.items() if description.is_hour_sensor
)


@dataclass(frozen=True)
class AmsHanLiveEnergyDescription(AmsHanSensorEntityDescription):
    """A sensor with the energy as it is used, from the power and the register."""

    device_class: SensorDeviceClass | None = SensorDeviceClass.ENERGY
    native_unit_of_measurement: str | None = UnitOfEnergy.KILO_WATT_HOUR
    state_class: SensorStateClass | None = SensorStateClass.TOTAL_INCREASING
    suggested_display_precision: int | None = 2

    power_key: str = ""
    """The power that is integrated."""

    register_key: str = ""
    """The hourly register that corrects the integrated power."""


# Long lists that all have the register or the tariffs before the live sensors are
# made disabled
LISTS_WITH_REGISTER = 3

LIVE_ENERGY_TYPES: dict[str, AmsHanLiveEnergyDescription] = {
    sensor.register_key: sensor
    for sensor in [
        AmsHanLiveEnergyDescription(
            key="active_energy_import_estimated",
            translation_key="active_energy_import_estimated",
            power_key=obis_map.FIELD_ACTIVE_POWER_IMPORT,
            register_key=obis_map.FIELD_ACTIVE_POWER_IMPORT_TOTAL,
            enabled_without=(
                obis_map.FIELD_ACTIVE_POWER_IMPORT_TOTAL,
                *ACTIVE_IMPORT_TARIFFS,
            ),
        ),
        AmsHanLiveEnergyDescription(
            key="active_energy_export_estimated",
            translation_key="active_energy_export_estimated",
            power_key=obis_map.FIELD_ACTIVE_POWER_EXPORT,
            register_key=obis_map.FIELD_ACTIVE_POWER_EXPORT_TOTAL,
            enabled_without=(
                obis_map.FIELD_ACTIVE_POWER_EXPORT_TOTAL,
                *ACTIVE_EXPORT_TARIFFS,
            ),
        ),
    ]
}


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: AmsHanConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Start the loop that reads the meter and adds the sensors."""
    _LOGGER.debug("Sensor async_setup_entry starting")

    processor = MeterMeasureProcessor(
        hass,
        config_entry,
        config_entry.runtime_data.integration.measure_queue,
        MeterSensors(hass, config_entry, async_add_entities),
    )

    # Home Assistant cancels it when the entry is unloaded, and when it stops
    config_entry.async_create_background_task(
        hass,
        processor.async_process_measures_loop(),
        f"{DOMAIN} readings {config_entry.title}",
    ).add_done_callback(log_task_error)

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
        # For the registers of a meter whose resolution the list does not tell
        self._register_factor = register_factor(config_entry.options, meter_info)
        self._config_entry_id = config_entry.entry_id
        manufacturer = meter_info.manufacturer or meter_info.manufacturer_id
        self.entity_id = f"sensor.{manufacturer}_{entity_description.key}".lower()

        self._attr_unique_id = meter_info.sensor_unique_id(
            entity_description.key, config_entry.entry_id
        )

        if entity_description.is_needless_with(measure_data):
            self._attr_entity_registry_enabled_default = False
        if entity_description.key in always_zero_measures(meter_info):
            self._attr_entity_registry_enabled_default = False

        info = stored_meter_info(config_entry) or meter_info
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

    @override
    async def async_added_to_hass(self) -> None:
        """Run when entity about to be added to hass."""
        await super().async_added_to_hass()

        # subscribe to update events for this config entry
        self.async_on_remove(
            dispatcher.async_dispatcher_connect(
                self.hass,
                SIGNAL_MEASURE.format(self._config_entry_id),
                self._handle_measure,
            )
        )
        self.async_on_remove(
            dispatcher.async_dispatcher_connect(
                self.hass,
                SIGNAL_AVAILABILITY.format(self._config_entry_id),
                self._handle_availability,
            )
        )

    @callback
    def _handle_measure(self, measure_data: MeasureData) -> None:
        """Write the state when the list has the measure of this sensor."""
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
    def _handle_availability(self, available: bool) -> None:  # noqa: FBT001
        """Write the state when data from the meter stops or comes again."""
        # Every sensor writes its state, also those not in the next message
        self._attr_available = available
        self.async_write_ha_state()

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
            return None if self.entity_description.numbers_only else measure

        if isinstance(measure, dt.datetime):
            return measure.isoformat()

        measure = self._scaled(self.entity_description, measure)

        if self.entity_description.decimals is not None:
            measure = (
                round(measure)
                if self.entity_description.decimals == 0
                else round(measure, self.entity_description.decimals)
            )

        return measure

    def _scaled(
        self, description: AmsHanSensorEntityDescription, measure: float
    ) -> float:
        """Return a number from a list in the unit of the sensor it describes."""
        if description.scale is not None:
            measure = measure * description.scale
        return measure * self._factor_of(description)

    def _factor_of(self, description: AmsHanSensorEntityDescription) -> float:
        """Return what a number is scaled with beyond its unit: what the user set.

        1 when nothing is set, so that a whole number stays whole.
        """
        factor = self._register_factor if description.key in ENERGY_REGISTERS else 1
        if description.use_configured_scaling:
            factor = factor * self._scale_factor
        return factor


@dataclass
class HourlyExtraStoredData(SensorExtraStoredData):
    """The stored value of an hourly sensor, with the time it came and its factor.

    Versions before read the value and the unit, and store them again without
    the time and the factor.
    """

    reported: dt.datetime | None = None
    factor: float | None = None
    """What the value was scaled with, beyond its unit. 0 if it cannot be read."""

    @override
    def as_dict(self) -> dict[str, Any]:
        """Return the stored data, with the time it came in seconds since 1970."""
        reported = None if self.reported is None else self.reported.timestamp()
        return {**super().as_dict(), "reported": reported, "factor": self.factor}

    @classmethod
    @override
    def from_dict(cls, restored: dict[str, Any]) -> Self | None:
        """Return the stored data, without a time if none can be read."""
        data = super().from_dict(restored)
        if data is not None:
            reported = _finite(restored.get("reported"))
            if reported is not None and _is_timestamp(reported):
                data.reported = dt_util.utc_from_timestamp(reported)
            if restored.get("factor") is not None:
                factor = _finite(restored["factor"])
                # One that cannot be read is no factor of a sensor, so the value is
                # not restored
                data.factor = factor if factor is not None and factor > 0 else 0.0
        return data


async def _async_last_stored(
    entity: restore_state.RestoreEntity,
) -> dict[str, Any] | None:
    """Return the extra data the entity stored, if any.

    Home Assistant stores a dict, but reads whatever JSON the file has, and data
    that is no dict is taken as none.
    """
    extra = await entity.async_get_last_extra_data()
    restored: object = None if extra is None else extra.as_dict()
    return restored if isinstance(restored, dict) else None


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
        self._restored_value: str | int | float | None = None
        # When the value came, stored with it. Home Assistant caches the dict of
        # a state the first time it is made, and a write of the same value
        # updates only last_reported. The stored state then has the last_reported
        # of that time, so a register that stands still would look too old.
        self._reported: dt.datetime | None = (
            dt_util.utcnow() if self.measure_id in measure_data else None
        )

    @override
    async def async_added_to_hass(self) -> None:
        """Run when entity about to be added to hass."""
        last_state = await self.async_get_last_state()
        # Unavailable is stored and restored like any state, but is no value
        if last_state and last_state.state in {
            ha_const.STATE_UNKNOWN,
            ha_const.STATE_UNAVAILABLE,
        }:
            _LOGGER.debug(
                "Restored state from %s for sensor %s is %s. No need to keep",
                last_state.last_updated,
                self.unique_id,
                last_state.state,
            )
            last_state = None
        if last_state is not None:
            data = await self._async_last_hourly_data()
            self._restored_value = self._restored_native_value(last_state, data)
            # Not when the sensor was made with its value, which is newer
            if self._restored_value is not None and self._reported is None:
                self._reported = None if data is None else data.reported
                if self._reported is None:
                    # As from versions before, or a time that cannot be read
                    _LOGGER.debug(
                        "No stored time of the value of %s, last reported %s is used",
                        self.entity_id,
                        last_state.last_reported,
                    )
                    self._reported = last_state.last_reported

        await super().async_added_to_hass()

    @callback
    @override
    def _handle_measure(self, measure_data: MeasureData) -> None:
        """Note when the value came, also while the sensor is unavailable."""
        if self.measure_id in measure_data:
            self._reported = dt_util.utcnow()
        super()._handle_measure(measure_data)

    @property
    @override
    def extra_restore_state_data(self) -> HourlyExtraStoredData:
        """Return the value and its unit, with the time it came and its factor."""
        return HourlyExtraStoredData(
            self.native_value,
            self.native_unit_of_measurement,
            self._reported,
            float(self._factor_of(self.entity_description)),
        )

    async def _async_last_hourly_data(self) -> HourlyExtraStoredData | None:
        """Return the stored value, unit, time and factor, if any."""
        restored = await _async_last_stored(self)
        return None if restored is None else HourlyExtraStoredData.from_dict(restored)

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

    def _restored_native_value(
        self, last_state: State, data: HourlyExtraStoredData | None
    ) -> str | int | float | None:
        """Return the stored native value, or the state if in the native unit.

        Only a value that can be a reading, scaled as the sensor is now, is returned.
        The state is in the unit users chose. Versions before stored only the state,
        and then also no factor.
        """
        factor = self._factor_of(self.entity_description)
        stored_factor = None if data is None else data.factor
        if stored_factor is None:
            # Versions before stored no factor, and read the registers in 10 Wh.
            # Their value was scaled by the scale factor alone, and a change of it
            # is taken as none, as before.
            stored_factor = self._scale_factor
        if not math.isclose(stored_factor, factor):
            # Shown as unknown until the next register, so told as the live energy
            _LOGGER.info(
                "Stored value of %s scaled with %s, not %s, is not restored",
                self.entity_id,
                stored_factor,
                factor,
            )
            return None
        if data is None:
            unit = last_state.attributes.get(ha_const.ATTR_UNIT_OF_MEASUREMENT)
            if unit != self.native_unit_of_measurement:
                return None
            stored: object = last_state.state
        elif data.native_unit_of_measurement != self.native_unit_of_measurement:
            _LOGGER.debug(
                "Stored value of %s in %s, not %s, is not restored",
                self.entity_id,
                data.native_unit_of_measurement,
                self.native_unit_of_measurement,
            )
            return None
        else:
            stored = data.native_value
        value = _register_reading(stored)
        if value is None:
            _LOGGER.debug(
                "Stored value %r of %s cannot be a reading, and is not restored",
                stored,
                self.entity_id,
            )
        return value

    @property
    @override
    def native_value(self) -> str | int | float | None:
        """Return native value from current measure or cache if current hour."""
        measured_value = super().native_value
        if measured_value is not None:
            self._restored_value = None  # no need for restored value anymore
            return measured_value

        if self._restored_value is not None:
            if self._reported is not None and _is_current_hour(self._reported):
                _LOGGER.debug(
                    "Use restored value from %s for sensor %s",
                    self._reported,
                    self.unique_id,
                )
                return self._restored_value

            _LOGGER.debug(
                "Restored value from %s for sensor %s is too old to be used",
                self._reported,
                self.unique_id,
            )

            self._restored_value = None
            self._reported = None

        return None


def _is_current_hour(reported: dt.datetime) -> bool:
    """Return whether a time is in the hour that is now, and not after now."""
    now = dt_util.utcnow()
    return now.hour == reported.hour and dt.timedelta(
        0
    ) <= now - reported < dt.timedelta(hours=1)


def _register_reading(value: object) -> str | int | float | None:
    """Return a stored energy register as it was, if a meter can have sent it.

    The hourly sensors are energy registers, which count up from 0, so a negative
    value is no reading. Home Assistant does not add the sensor with a value that
    is not a finite number.
    """
    if isinstance(value, str):
        try:
            number: object = float(value)
        except ValueError:
            return None
    elif isinstance(value, int | float):
        number = value
    else:
        return None
    reading = _finite(number)
    return value if reading is not None and reading >= 0 else None


def _finite(value: object) -> float | None:
    """Return a stored number that can be energy or a time, else None."""
    if isinstance(value, int | float) and not isinstance(value, bool):
        number = float(value)
        if math.isfinite(number):
            return number
    return None


def _is_timestamp(value: float | None) -> bool:
    """Return whether a stored number can be shown as a time."""
    if value is None:
        return False
    try:
        dt_util.utc_from_timestamp(value)
    except OverflowError, OSError, ValueError:
        return False
    return True


class AmsHanLiveEnergyEntity(AmsHanEntity, restore_state.RestoreEntity):
    """The energy as it is used: the integrated power, corrected by each register."""

    entity_description: AmsHanLiveEnergyDescription

    def __init__(
        self,
        entity_description: AmsHanLiveEnergyDescription,
        measure_data: MeasureData,
        scale_factor: float,
        meter_info: MeterInfo,
        config_entry: AmsHanConfigEntry,
    ) -> None:
        """Initialize AmsHanLiveEnergyEntity class.

        Enabled by default only when the list it is made from has no register, nor
        the tariffs. With the register in each list, the register sensor is already
        in the hour it was used. With the tariffs, they are the counter of the meter,
        and the live sensor, which waits for the register, would show nothing.
        """
        super().__init__(
            entity_description, measure_data, scale_factor, meter_info, config_entry
        )
        # How often the value is written while the power comes. The statistics only
        # need the writes before each five minutes and at each register.
        self._write_interval = live_energy_interval(config_entry.options)
        self._estimator = LiveEnergyEstimator()
        self._value: float | None = None
        self._last_write = 0.0
        # When a register was last used, or the sensor was added, and whether no
        # register used since was warned about
        self._register_used: float | None = None
        self._last_register: float | None = None
        self._warned_no_register = False
        # The gaps in a row in the power, to warn once
        self._power_gaps = 0
        self._warned_power_gaps = False

    @override
    async def async_added_to_hass(self) -> None:
        """Restore the last value and follow the power and the register."""
        # Restored before the lists are followed, so none comes before it
        await self._async_restore()
        await super().async_added_to_hass()
        # Also warned when no register comes at all
        self._register_used = dt_util.utcnow().timestamp()

        @callback
        def before_period_ends(now: dt.datetime) -> None:
            # The statistics take the last state of each five minutes, so the value
            # just before the end puts the energy in the period it was used
            if self.available:
                # Also when no register comes at all any more
                self._warn_if_no_register_used(now.timestamp())
                self._write(now.timestamp())

        self.async_on_remove(
            async_track_utc_time_change(
                self.hass,
                before_period_ends,
                minute=list(range(4, 60, 5)),
                second=59,
            )
        )

    @callback
    @override
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Keep the entity when its entity id changes; see AmsHanHourlyEntity."""
        super().async_entity_id_changed(old_entity_id)

    @callback
    @override
    def _handle_measure(self, measure_data: MeasureData) -> None:
        """Add the power and the register, and write the value when it is time."""
        now = dt_util.utcnow().timestamp()
        description = self.entity_description
        power = measure_data.get(description.power_key)
        if isinstance(power, int | float):
            power_description = SENSOR_TYPES[description.power_key]
            watts = self._scaled(power_description, power)
            gap = self._estimator.add_power(now, watts)
            # A sample that is not a number is left out, and ends no gaps
            if math.isfinite(watts):
                self._follow_power_gaps(gap)
        used = False
        register = measure_data.get(description.register_key)
        if isinstance(register, int | float):
            register_description = SENSOR_TYPES[description.register_key]
            kwh = self._scaled(register_description, register)
            used = self._estimator.add_register(now, kwh)
            self._follow_register_use(now, kwh, used=used)
        if self.available and (used or now - self._last_write >= self._write_interval):
            shown = self._value
            self._write(now)
            if shown is not None and self._value is not None and self._value < shown:
                _LOGGER.info(
                    "%s follows a new or reset meter, from %s to %s kWh",
                    self.entity_id,
                    shown,
                    self._value,
                )

    def _follow_power_gaps(self, gap: float | None) -> None:
        """Warn once when the power comes too seldom to be integrated."""
        self._power_gaps = self._power_gaps + 1 if gap is not None else 0
        if self._power_gaps < POWER_GAPS_WARNING or self._warned_power_gaps:
            return
        self._warned_power_gaps = True
        _LOGGER.warning(
            "Power for %s comes only every %.0f s, further apart than the %.0f s it "
            "is integrated over: between the hourly readings it does not follow use",
            self.entity_id,
            gap,
            MAX_GAP,
        )

    def _follow_register_use(self, now: float, kwh: float, *, used: bool) -> None:
        """Log a register left out, and warn once when none is used for long."""
        self._last_register = kwh
        if used:
            if self._warned_no_register:
                _LOGGER.info("Readings used again for %s", self.entity_id)
            self._register_used = now
            self._warned_no_register = False
            return
        _LOGGER.debug(
            "Reading %s kWh for %s left out, or waiting for the next",
            kwh,
            self.entity_id,
        )
        self._warn_if_no_register_used(now)

    def _warn_if_no_register_used(self, now: float) -> None:
        """Warn once when no register is used for long, left out or not coming."""
        if (
            self._register_used is None
            or self._warned_no_register
            or now - self._register_used < NO_REGISTER_USED_WARNING
        ):
            return
        self._warned_no_register = True
        since = dt_util.utc_from_timestamp(self._register_used).isoformat()
        if self._last_register is None:
            _LOGGER.warning(
                "No reading for %s since %s: it does not follow the meter",
                self.entity_id,
                since,
            )
            return
        _LOGGER.warning(
            "No reading used for %s since %s, the last %s kWh: it no longer "
            "follows the meter. The sensor with the hourly reading shows the meter",
            self.entity_id,
            since,
            self._last_register,
        )

    @callback
    @override
    def _handle_availability(self, available: bool) -> None:
        """Stop integrating while data is missing, and write the state."""
        self._attr_available = available
        if not available:
            self._estimator.mark_gap()
        self._write(dt_util.utcnow().timestamp())

    async def _async_restore(self) -> None:
        stored = await _async_last_stored(self) or {}
        shown = _finite(stored.get("shown"))
        if shown is None:
            return
        # Versions before read the registers in 10 Wh, and the first ones stored no
        # scale factor, which is taken as unchanged, as before
        scale_factor = _finite(stored.get("scale_factor"))
        # One that cannot be read is no factor of a sensor, so it starts again
        register_factor = (
            1.0
            if stored.get("register_factor") is None
            else _finite(stored["register_factor"]) or 0.0
        )
        stored_factor = (
            self._scale_factor if scale_factor is None else scale_factor
        ) * register_factor
        factor = self._factor_of(SENSOR_TYPES[self.entity_description.register_key])
        if not math.isclose(stored_factor, factor):
            # The register is followed from the next reading, as its sensor is
            _LOGGER.info(
                "%s starts again from the next reading, as the scale of the register "
                "changed from %s to %s",
                self.entity_id,
                stored_factor,
                factor,
            )
            return
        register = _finite(stored.get("register"))
        register_time = _finite(stored.get("register_time"))
        if register is None or not _is_timestamp(register_time):
            register_time = None
        self._estimator.restore(shown, register, register_time)
        # The first state, written when the entity is added, before any list
        self._value = round(shown, 3)

    @property
    @override
    def extra_restore_state_data(self) -> restore_state.RestoredExtraData:
        """Return what is needed to go on after a restart, in the scale it is in.

        Read when the states are stored, as at stop and reload: the value then has
        the power since it was last written.
        """
        value = self._estimator.value(dt_util.utcnow().timestamp())
        return restore_state.RestoredExtraData(
            {
                "shown": None if value is None else round(value, 3),
                "register": self._estimator.register,
                "register_time": self._estimator.register_time,
                "scale_factor": float(self._scale_factor),
                "register_factor": float(self._register_factor),
            }
        )

    @property
    @override
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the last reading used, and the time it is valid for.

        The time is the whole hour, or when it came for a meter that sends it in each
        list. The value follows the power from the reading, kept up to 10 Wh above it.
        """
        register = self._estimator.register
        if register is None:
            return None
        register_time = self._estimator.register_time
        return {
            "last_reading": round(register, 3),
            "last_reading_time": None
            if register_time is None
            else dt_util.utc_from_timestamp(register_time),
        }

    def _write(self, now: float) -> None:
        """Compute the value at now once, and write it."""
        if self.hass.is_stopping:
            # The states are stored as the stop begins, so a value written after
            # would be higher in the recorder than the one restored
            return
        self._last_write = now
        value = self._estimator.value(now)
        self._value = None if value is None else round(value, 3)
        self.async_write_ha_state()

    @property
    @override
    def native_value(self) -> float | None:
        """Return the estimate when it was last written, in kWh."""
        return self._value


class MeterMeasureProcessor:
    """Take the messages of the meter from the queue, and decode them.

    Lists from the meter of the entry are given to MeterSensors. The processor keeps
    the counts for the diagnostics, and tells the watchdog that data comes.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: AmsHanConfigEntry,
        measure_queue: asyncio.Queue[han_type.MeterMessageBase],
        sensors: MeterSensors,
    ) -> None:
        """Initialize MeterMeasureProcessor class."""
        self._measure_queue = measure_queue
        self._decoder: autodecoder.AutoDecoder = autodecoder.AutoDecoder(
            security_keys=security_keys_of(config_entry.data)
        )
        self._config_entry = config_entry
        self._sensors = sensors
        self._counts = config_entry.runtime_data.integration.counts
        self._warned_about_another_meter = False
        self._last_meter_id_was_another = False
        self._broken_in_a_row = 0
        self._warned_about_not_decoded = False
        self._kinds_of_error: set[tuple[object, ...]] = set()
        self._watchdog = NoDataWatchdog(
            hass,
            sensors.set_available,
            config_entry.runtime_data.integration.drop_connection,
        )

    async def async_process_measures_loop(self) -> None:
        """Process the meter messages of the queue, until a StopMessage or a cancel.

        A cancel is passed on.
        """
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

                measure_data, is_p1 = decoded
                # The sensors are removed first when unloading, so nothing would
                # remove one added now
                if self._config_entry.state is ConfigEntryState.UNLOAD_IN_PROGRESS:
                    continue
                _LOGGER.debug("Received meter measures: %s", measure_data)
                if self._is_from_another_meter(measure_data, is_p1=is_p1):
                    self._counts.ignored_from_another_meter()
                    continue
                # The sensors first, as list_used makes them available, and then
                # they write the values of this list. The counts last, as they are
                # only for the diagnostics.
                self._sensors.update(measure_data, is_p1=is_p1)
                self._watchdog.list_used()
                clock = measure_data.get(obis_map.FIELD_METER_DATETIME)
                self._counts.used(clock if isinstance(clock, dt.datetime) else None)
            # Only to log it, as the cancel is passed on
            except asyncio.CancelledError:
                _LOGGER.debug("Processing loop cancelled")
                raise
            except Exception as error:  # noqa: BLE001
                self._log_error("Error processing meter readings", error)

    async def _async_decode_next_valid_message(
        self,
    ) -> tuple[MeasureData, bool] | None:
        """Return the list of the next valid message and whether it is P1.

        None is to stop.
        """
        while True:
            message = await self._measure_queue.get()
            if isinstance(message, StopMessage):
                return None
            self._watchdog.message_received()

            # The library also passes on messages with a wrong checksum, such as from
            # noise on the line. Many can be decoded, but with wrong values.
            if not message.is_valid:
                self._note_broken_message(message)
                continue

            self._broken_in_a_row = 0

            try:
                decoded_measure = self._decoder.decode_message(message)
                if decoded_measure:
                    _LOGGER.debug("Decoded meter message: %s", decoded_measure)
                    return (
                        decoded_measure,
                        message.message_type == han_type.MeterMessageType.P1,
                    )
                self._warn_about_not_decoded()
            except Exception as error:  # noqa: BLE001
                self._log_error("Error decoding a meter message", error)

            self._counts.not_decoded()
            _LOGGER.debug(
                "Could not decode meter message: %s",
                message.as_bytes.hex() if message.as_bytes else b"",
            )

    def _log_error(self, text: str, error: Exception) -> None:
        """Log an error the first time one of its kind comes, and then for debugging.

        Messages come every few seconds, and the same error often comes with each. An
        error from another place in the code is of another kind.
        """
        place = traceback.extract_tb(error.__traceback__)[-1]
        kind = (text, type(error), place.filename, place.lineno)
        level = logging.DEBUG if kind in self._kinds_of_error else logging.ERROR
        self._kinds_of_error.add(kind)
        _LOGGER.log(level, text, exc_info=error)

    def _warn_about_not_decoded(self) -> None:
        """Warn once about messages that cannot be decoded.

        The warning also comes when others are decoded: a meter can have one kind of
        list that is never decoded.
        """
        if not self._warned_about_not_decoded:
            self._warned_about_not_decoded = True
            # Without the message, which can have the meter ID and the consumption
            _LOGGER.warning(
                "A message from the meter could not be decoded, and was not used. "
                "This is logged once. Turn on debug logging to see each such message"
            )

    def _note_broken_message(self, message: han_type.MeterMessageBase) -> None:
        """Log a broken message, and warn once when there are many in a row."""
        _LOGGER.debug(
            "Ignored a broken meter message: %s",
            message.as_bytes.hex() if message.as_bytes else b"",
        )

        self._broken_in_a_row += 1
        if self._broken_in_a_row == BROKEN_MESSAGES_WARNING:
            # Without the message, which can have the meter ID and the consumption
            _LOGGER.warning(
                "%d messages in a row from the meter were broken, such as with a "
                "wrong checksum, and were not used. Check the cable or the network "
                "connection, and the settings of the serial port",
                self._broken_in_a_row,
            )

    def _is_from_another_meter(self, measure_data: MeasureData, *, is_p1: bool) -> bool:
        """Return whether a list has another meter id than the stored one.

        Such a list comes from another meter on the same connection or topic, or from
        a meter that has replaced it. A list without a meter id, such as the short
        list with the power, goes with the last list that had one.

        P1 is checked by the id of the electricity meter instead, see
        MeterInfo.is_another_electricity_meter, and only when both the stored meter
        info and the list have it. A P1 list without it is used, and does not go with
        the last list.
        """
        stored = self._sensors.stored_meter_info
        if stored is None:
            # Nothing to compare with until MeterSensors has stored the meter
            return False

        if is_p1:
            read = MeterInfo.from_measure_data(measure_data)
            is_another = bool(read.is_another_electricity_meter(stored))
        else:
            if not stored.meter_id:
                return False
            meter_id = measure_data.get(obis_map.FIELD_METER_ID)
            if not meter_id:
                return self._last_meter_id_was_another
            is_another = self._last_meter_id_was_another = meter_id != stored.meter_id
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


class MeterSensors:
    """The sensors of a meter, made from the first long list with their measure.

    The hourly sensors are made with the first long list, and the live energy sensors
    once it is known whether the lists have the register. An entry from a version that
    did not store the meter info gets it stored here.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: AmsHanConfigEntry,
        async_add_entities: AddConfigEntryEntitiesCallback,
    ) -> None:
        """Initialize MeterSensors class."""
        self._hass = hass
        self._config_entry = config_entry
        self._async_add_entities = async_add_entities
        self._known_measures: set[str] = set()

        # Long lists with the register, for each live sensor not yet made
        self._lists_with_register: dict[str, int] = {}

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

        resolution = config_entry.options.get(CONF_OPTIONS_ENERGY_RESOLUTION)
        if resolution is not None and energy_resolution(config_entry.options) is None:
            _LOGGER.warning(
                "The resolution %r of the energy registers is not 10 or 1 Wh, so "
                "10 Wh is used. Set it in the options of the integration",
                resolution,
            )

        # The meter info the unique ids come from, once the first sensors are made
        self._meter_info: MeterInfo | None = None
        self._stored_meter_info = stored_meter_info(config_entry)

        # Measures of the lists that have no sensor, logged once
        self._ignored_measures: set[str] = set()

    @property
    def stored_meter_info(self) -> MeterInfo | None:
        """Return the meter info stored in the entry.

        For an entry of a version that did not store it, None until the first
        sensors are made, which store it.
        """
        return self._stored_meter_info

    def update(self, measure_data: MeasureData, *, is_p1: bool) -> None:
        """Add the sensors of new measures in a list, and send it to all sensors."""
        # A short list has too little to make unique ids from, and no voltage. A P1
        # telegram is the whole list each time, also from meters without voltage
        if is_p1 or obis_map.FIELD_VOLTAGE_L1 in measure_data:
            self._add_sensors_of_long_list(measure_data, is_p1=is_p1)

        if self._known_measures:
            dispatcher.async_dispatcher_send(
                self._hass,
                SIGNAL_MEASURE.format(self._config_entry.entry_id),
                measure_data,
            )

    def set_available(self, available: bool) -> None:  # noqa: FBT001
        """Tell the sensors whether they are available."""
        dispatcher.async_dispatcher_send(
            self._hass,
            SIGNAL_AVAILABILITY.format(self._config_entry.entry_id),
            available,
        )

    def _add_sensors_of_long_list(
        self, measure_data: MeasureData, *, is_p1: bool
    ) -> None:
        """Add the sensors of the new measures, the hourly sensors and the live ones."""
        if new_measures := self._new_measures(measure_data, is_p1=is_p1):
            if self._meter_info is None:
                self._meter_info = self._meter_info_of(measure_data, is_p1=is_p1)
                # Before the sensors are made, which name the device from the entry
                self._store_meter_info(self._meter_info)
                async_ask_about_resolution(
                    self._hass, self._config_entry, self._meter_info
                )

            new_entities = [
                self._new_entity(SENSOR_TYPES[measure], measure_data, self._meter_info)
                for measure in new_measures
            ]
            # Before they are added, as new ones are added disabled
            self._ask_about_always_zero_sensors(new_entities, self._meter_info)
            self._add_entities(new_entities)

        self._ensure_live_entities_are_created(measure_data)

    def _new_measures(self, measure_data: MeasureData, *, is_p1: bool) -> set[str]:
        """Return the measures of a long list that have a sensor not yet made.

        The hourly sensors are made with the first long list, so that they are there
        before the hourly list comes. A P1 telegram has every register the meter
        sends, and no hourly list comes, so only those are made.
        """
        hourly = frozenset() if is_p1 else _HOUR_SENSORS
        new_measures = (measure_data.keys() | hourly) - self._known_measures
        for measure in new_measures - SENSOR_TYPES.keys() - self._ignored_measures:
            _LOGGER.debug("Ignore unhandled measure_id %s", measure)
            self._ignored_measures.add(measure)
        return new_measures & SENSOR_TYPES.keys()

    def _ensure_live_entities_are_created(self, measure_data: MeasureData) -> None:
        """Make the live sensors, enabled unless each list has the register or tariffs.

        A list with the register may be the hourly list of a meter that sends other
        lists without it, which is the meter the live sensors are for. New sensors
        are made from the next list without the register or the tariffs, or disabled
        after a few lists that all had them, as from P1 and Swedish meters. Enabled
        or not is kept by Home Assistant from when an entity is first made, so one
        list must not decide it. Sensors Home Assistant already has are made at once.
        """
        if self._meter_info is None:
            return
        registry = er.async_get(self._hass)
        new_entities: list[AmsHanEntity] = []
        for description in LIVE_ENERGY_TYPES.values():
            if description.key in self._known_measures:
                continue
            entity = AmsHanLiveEnergyEntity(
                description,
                measure_data,
                self._scale_factor,
                self._meter_info,
                self._config_entry,
            )
            known = entity.unique_id is not None and registry.async_get_entity_id(
                SENSOR_DOMAIN, DOMAIN, entity.unique_id
            )
            if not known and description.is_needless_with(measure_data):
                lists = self._lists_with_register.get(description.key, 0) + 1
                self._lists_with_register[description.key] = lists
                if lists < LISTS_WITH_REGISTER:
                    continue
            new_entities.append(entity)
        if new_entities:
            self._add_entities(new_entities)

    def _add_entities(self, entities: Sequence[AmsHanEntity]) -> None:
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
        reload the entry, only changing its options or connection does. From now on,
        lists with another meter id are ignored.
        """
        entry = self._config_entry
        if CONF_METER_INFO not in entry.data:
            self._hass.config_entries.async_update_entry(
                entry, data={**entry.data, CONF_METER_INFO: meter_info.as_dict()}
            )
            self._stored_meter_info = meter_info

    def _meter_info_of(self, measure_data: MeasureData, *, is_p1: bool) -> MeterInfo:
        """Return the meter info the unique ids come from.

        For P1, the stored meter id is kept: see MeterInfo.with_stored_p1_meter_id.
        """
        meter_info = MeterInfo.from_measure_data(measure_data)
        if is_p1:
            return meter_info.with_stored_p1_meter_id(self._stored_meter_info)
        return meter_info

    def _new_entity(
        self,
        description: AmsHanSensorEntityDescription,
        measure_data: MeasureData,
        meter_info: MeterInfo,
    ) -> AmsHanEntity:
        entity_class = (
            AmsHanHourlyEntity if description.is_hour_sensor else AmsHanEntity
        )
        return entity_class(
            description,
            measure_data,
            self._scale_factor,
            meter_info,
            self._config_entry,
        )

    def _ask_about_always_zero_sensors(
        self, entities: list[AmsHanEntity], meter_info: MeterInfo
    ) -> None:
        """Ask about sensors of values that are always 0, if they are enabled."""
        always_zero = always_zero_measures(meter_info)
        if any(entity.entity_description.key in always_zero for entity in entities):
            async_ask_about_sensors(self._hass, self._config_entry, meter_info)
