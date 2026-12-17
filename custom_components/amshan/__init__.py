"""The AMS HAN meter integration.

How a message gets from the meter to the sensors:

- metercon: the connection to the meter, and how to take messages out of MQTT. A Tibber
  Pulse packs several in one, which tibber_pulse unpacks.
- AmsHanIntegration, here: the connection of one config entry, and the queue the
  connection puts the messages in.
- sensor: takes the messages from the queue, decodes them with the library, and makes
  and updates the sensors. live_energy estimates the energy between the registers, and
  watchdog tells when the meter is silent.

The rest is around it:

- config_flow: sets up an entry, changes its connection, and sets its options. It
  reads the meter once to learn which it is. serial_settings finds the baud rate and
  parity by trying them.
- counting_reader: reads the messages of a connection and counts them, for
  config_flow, serial_settings and reading_counts.
- diagnostics: shows the entry, with the serial numbers hidden, and what
  reading_counts and broken_messages have noted: how many messages came, and the
  last ones that could not be decoded.
- always_zero and repairs: ask about sensors of values that the meter does not measure.

Words used in the code:

- message: what the meter sends at a time, as bytes. For most Norwegian meters it is an
  HDLC frame with DLMS in it. A P1 meter sends text, called a telegram.
- list: a decoded message, with a value for each measure (MeasureData). Most Norwegian
  meters send a short list with the power every few seconds, a long list with more
  values less often, and the registers once an hour. Kamstrup sends the long list every
  10 seconds and no short list. P1 and Swedish meters send the registers in each list.
- measure: one kind of value in a list, such as the voltage of phase L1. The library
  gives them names from their OBIS codes, in han.obis_map. A value that is wrong for one
  type of meter is most often decoded wrong in the library, in its module for the
  meter, and not here.
- register: the energy counted by the meter since it was new. The names of the library
  say active_power_import_total, though it is energy.
- P1: a port that sends the values as text, from the Dutch standard DSMR, and used in
  other countries too. The library keys the serial number of the electricity meter as
  the meter type, and the meter id can be that of a gas meter connected to it.
- entry: a config entry, one for each meter. The meter info stored in it says which
  meter it is.
"""

import asyncio
from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields
import logging
import math
from typing import TYPE_CHECKING, Any, TypeGuard, cast, override

from han import common as han_type, meter_connection, obis_map

from homeassistant.config_entries import SOURCE_RECONFIGURE, ConfigEntry
from homeassistant.const import CONF_DEVICE, Platform
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.entity_platform import async_get_platforms

from .const import (
    CONF_CONNECTION_CONFIG,
    CONF_CONNECTION_TYPE,
    CONF_METER_INFO,
    CONF_OPTIONS_LIVE_ENERGY_INTERVAL,
    CONF_SERIAL_PORT,
    CONFIG_VERSION,
    DEFAULT_METER_NAME,
    DOMAIN,
    LIVE_ENERGY_INTERVAL_DEFAULT,
    LIVE_ENERGY_INTERVAL_MAX,
    LIVE_ENERGY_INTERVAL_MIN,
    ConnectionType,
)
from .metercon import (
    async_setup_meter_mqtt_subscriptions,
    is_network_connection,
    redact_serial_port,
    setup_meter_connection,
)
from .reading_counts import ReadingCounts

if TYPE_CHECKING:
    from collections.abc import Callable
    import datetime as dt

    from homeassistant.core import CALLBACK_TYPE, HomeAssistant

# Seconds to wait for the meter connection to close when unloading
CONNECTION_CLOSE_TIMEOUT = 5

_LOGGER: logging.Logger = logging.getLogger(__name__)

type AmsHanConfigEntry = ConfigEntry[AmsHanData]
type MeasureData = dict[str, str | int | float | dt.datetime]


def is_scale_factor(value: object) -> TypeGuard[float]:
    """Return whether a value can be a scale factor: a finite number above 0.

    The scale factor is the ratio of a current transformer.
    """
    return (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value > 0
    )


def is_live_energy_interval(value: object) -> TypeGuard[int]:
    """Return whether a value can be the interval for writing the live energy."""
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and LIVE_ENERGY_INTERVAL_MIN <= value <= LIVE_ENERGY_INTERVAL_MAX
    )


def live_energy_interval(options: Mapping[str, Any]) -> int:
    """Return the stored interval for writing the live energy, or the default."""
    interval = options.get(CONF_OPTIONS_LIVE_ENERGY_INTERVAL)
    return (
        interval if is_live_energy_interval(interval) else LIVE_ENERGY_INTERVAL_DEFAULT
    )


@dataclass
class AmsHanData:
    """Integration runtime data."""

    integration: AmsHanIntegration


def with_serial_device(entry_data: Mapping[str, Any]) -> dict[str, Any]:
    """Return the data of an entry with its serial port also in CONF_DEVICE.

    Home Assistant looks there, and not in the connection, to show which entry uses
    a port. The copy is only for that. It has no password or key, as it is shown in
    the list of ports. An entry without a serial port has no copy.
    """
    data = {key: value for key, value in entry_data.items() if key != CONF_DEVICE}

    if data[CONF_CONNECTION_TYPE] == ConnectionType.SERIAL.value:
        port = data[CONF_CONNECTION_CONFIG][CONF_SERIAL_PORT]
        data[CONF_DEVICE] = redact_serial_port(port)
    return data


class AmsHanIntegration:
    """AMS HAN integration."""

    def __init__(self) -> None:
        """Initialize AmsHanIntegration."""
        self._connection_manager: meter_connection.ConnectionManager | None = None
        self._mqtt_unsubscribe: CALLBACK_TYPE | None = None
        self._transport: asyncio.BaseTransport | None = None
        # Set for a connection that may die without being closed
        self.drop_connection: Callable[[], bool] | None = None
        self.measure_queue: asyncio.Queue[han_type.MeterMessageBase] = asyncio.Queue()
        self.counts = ReadingCounts()

    async def async_setup_receiver(
        self, hass: HomeAssistant, config_entry: AmsHanConfigEntry
    ) -> None:
        """Set up MQTT or serial/tcp-ip receiver."""
        config_data = config_entry.data
        connection_type = ConnectionType(config_data[CONF_CONNECTION_TYPE])
        if connection_type == ConnectionType.MQTT:
            self._mqtt_unsubscribe = await async_setup_meter_mqtt_subscriptions(
                hass,
                config_data[CONF_CONNECTION_CONFIG],
                self.measure_queue,
                self.counts,
            )
        else:
            connection_config = config_data[CONF_CONNECTION_CONFIG]
            manager = setup_meter_connection(
                connection_config, self.measure_queue, self._connected, self.counts
            )
            self._connection_manager = manager
            if is_network_connection(connection_config):
                self.drop_connection = self._drop_connection

            # Home Assistant cancels the task when the entry is unloaded and when
            # Home Assistant stops, and connect_loop closes the connection when
            # cancelled
            config_entry.async_create_background_task(
                hass,
                manager.connect_loop(),
                f"{DOMAIN} connection {config_entry.title}",
            ).add_done_callback(log_task_error)

        _LOGGER.debug("Configured %s receiver", connection_type)

    @property
    def is_connected(self) -> bool | None:
        """Return whether there is an open connection, or None for MQTT."""
        if self._mqtt_unsubscribe is not None:
            return None
        return self._transport is not None and not self._transport.is_closing()

    def _connected(self, transport: asyncio.BaseTransport) -> None:
        self._transport = transport

    def _drop_connection(self) -> bool:
        """Drop the meter connection, so that the connection manager connects again.

        Return whether there was an open connection to drop.
        """
        if not self.is_connected:
            return False
        # Closes at once, also with data not sent
        cast("asyncio.Transport", self._transport).abort()
        return True

    async def async_close_all(self) -> None:
        """Stop receiving, and wait for the connection to close.

        The tasks of the entry are cancelled by Home Assistant.
        """
        connection_manager = self._connection_manager
        self.stop_receive()

        # A serial port is locked until it is closed, so wait before a reload opens
        # it again
        if connection_manager:
            try:
                async with asyncio.timeout(CONNECTION_CLOSE_TIMEOUT):
                    await connection_manager.wait_closed()
            except TimeoutError:
                _LOGGER.warning(
                    (
                        "The meter connection did not close within %s seconds. "
                        "A serial port may stay locked for a while, and connecting "
                        "is retried until it is free"
                    ),
                    CONNECTION_CLOSE_TIMEOUT,
                )

    def stop_receive(self) -> None:
        """Stop the receiver: the serial or TCP connection, or the MQTT topics."""
        # Ends the processing loop when it gets to it, if it is not cancelled first
        self.measure_queue.put_nowait(StopMessage())

        if self._connection_manager:
            self._connection_manager.close()
            self._connection_manager = None
        if self._mqtt_unsubscribe:
            self._mqtt_unsubscribe()
            self._mqtt_unsubscribe = None


async def async_setup_entry(
    hass: HomeAssistant, config_entry: AmsHanConfigEntry
) -> None:
    """Set up amshan from a config entry."""
    # An entry from an earlier version has no copy, or that of an earlier connection.
    # Nothing is changed or stored when the data is the same.
    hass.config_entries.async_update_entry(
        config_entry, data=with_serial_device(config_entry.data)
    )

    integration = AmsHanIntegration()

    await integration.async_setup_receiver(hass, config_entry)

    config_entry.runtime_data = AmsHanData(integration)

    try:
        await hass.config_entries.async_forward_entry_setups(
            config_entry, [Platform.SENSOR]
        )
    except BaseException:
        # Home Assistant cancels the tasks of the entry, but a serial port is free
        # only once the connection has closed. An error closing it is logged, so
        # that it does not hide why the setup failed.
        try:
            await integration.async_close_all()
        except Exception:
            _LOGGER.exception("Error closing the meter connection after a failed setup")
        raise

    _LOGGER.debug("async_setup_entry complete")


def log_task_error(task: asyncio.Task[Any]) -> None:
    """Log the error that ended a task no one awaits, when it ends."""
    if not task.cancelled() and (error := task.exception()) is not None:
        _LOGGER.error(
            "Task %s ended with an error: %s", task.get_name(), error, exc_info=error
        )


async def async_migrate_entry(
    hass: HomeAssistant,  # noqa: ARG001
    config_entry: AmsHanConfigEntry,
) -> None:
    """Refuse to migrate entries from before version 3."""
    if config_entry.version >= CONFIG_VERSION:
        # Only the minor version differs, which needs no migration
        return
    # Home Assistant logs the message and shows it on the integration card
    message = (
        f"The configuration entry has config version {config_entry.version}, "
        "created before release 2022.2 of the integration, and can no longer be "
        "migrated. Remove the integration and add it again"
    )
    raise ConfigEntryError(message)


async def async_unload_entry(
    hass: HomeAssistant, config_entry: AmsHanConfigEntry
) -> None:
    """Handle removal of an entry."""
    await hass.config_entries.async_unload_platforms_or_raise(
        config_entry, [Platform.SENSOR]
    )
    _LOGGER.debug("Integration is unloading")
    # Awaited here, and not with async_on_unload, so that an error fails the unload
    await config_entry.runtime_data.integration.async_close_all()


async def async_remove_config_entry_device(
    hass: HomeAssistant,
    config_entry: AmsHanConfigEntry,
    device_entry: dr.AnyDeviceEntry,
) -> bool:
    """Let the user delete a device that is not the meter, as from an older version.

    The meter is the device of the stored meter ID, and that of the sensors added
    since the entry was loaded. It can be two: a list without the meter ID gives the
    sensors another device. With neither, no device can be deleted.
    """
    in_use = {
        entity.device_entry.id
        for platform in async_get_platforms(hass, DOMAIN)
        if platform.config_entry is config_entry
        for entity in platform.entities.values()
        if entity.device_entry
    }
    stored = stored_meter_info(config_entry)
    if stored and (unique_id := stored.unique_id):
        in_use.update(
            device.id
            for device in dr.async_entries_for_config_entry(
                dr.async_get(hass), config_entry.entry_id
            )
            if (DOMAIN, unique_id) in device.identifiers
        )
    return bool(in_use) and device_entry.id not in in_use


async def async_remove_entry(hass: HomeAssistant, entry: AmsHanConfigEntry) -> None:
    """Close the flows that change the connection of an entry that is deleted."""
    for flow in hass.config_entries.flow.async_progress_by_handler(
        DOMAIN,
        include_uninitialized=True,
        match_context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
    ):
        hass.config_entries.flow.async_abort(flow["flow_id"])


@dataclass
class MeterInfo:
    """Info about meter."""

    manufacturer: str | None
    manufacturer_id: str | None
    type: str | None
    type_id: str | None
    list_version_id: str | None
    meter_id: str | None

    @property
    def name(self) -> str:
        """Return the manufacturer and type the meter sends.

        The names are used, else the ids. A meter that sends neither gets
        DEFAULT_METER_NAME.
        """
        parts = [
            self.manufacturer or self.manufacturer_id,
            self.type or self.type_id,
        ]
        return " ".join(part for part in parts if part) or DEFAULT_METER_NAME

    @property
    def unique_id(self) -> str | None:
        """Meter unique id."""
        if self.meter_id:
            return f"{self.manufacturer}-{self.type}-{self.meter_id}".lower()
        return None

    def sensor_unique_id(self, measure: str, entry_id: str) -> str:
        """Return the unique id of the sensor of a measure.

        It must not change, as Home Assistant would make a new sensor without the
        history. The entry id is used for a meter that does not send its meter id.
        """
        if self.meter_id:
            return f"{self.manufacturer}-{self.meter_id}-{measure}"

        # The set is written as in existing unique ids, such as "{'Aidon'}None"
        manufacturer_set = {self.manufacturer_id or self.manufacturer}
        return f"CEID-{entry_id}-{manufacturer_set}{self.type_id}-{measure}"

    @classmethod
    def from_measure_data(cls, measure_data: MeasureData) -> MeterInfo:
        """Create MeterInfo from measure_data dictionary."""
        return cls(
            *[
                _text(measure_data.get(key))
                for key in [
                    obis_map.FIELD_METER_MANUFACTURER,
                    obis_map.FIELD_METER_MANUFACTURER_ID,
                    obis_map.FIELD_METER_TYPE,
                    obis_map.FIELD_METER_TYPE_ID,
                    obis_map.FIELD_OBIS_LIST_VER_ID,
                    obis_map.FIELD_METER_ID,
                ]
            ]
        )

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> MeterInfo:
        """Create MeterInfo from what as_dict gave, as stored in a config entry."""
        return cls(**{field.name: _text(data.get(field.name)) for field in fields(cls)})

    def as_dict(self) -> dict[str, str | None]:
        """Return the meter info as a dictionary to store in a config entry."""
        return asdict(self)


def stored_meter_info(entry: ConfigEntry) -> MeterInfo | None:
    """Return the meter info stored in the entry, or None for an older entry.

    Versions before it was stored at setup store it with the first sensors.
    """
    stored = entry.data.get(CONF_METER_INFO)
    return MeterInfo.from_dict(stored) if isinstance(stored, Mapping) else None


def _text(value: object) -> str | None:
    """Return a value that is text, and None for any other value."""
    return value if isinstance(value, str) else None


class StopMessage(han_type.MeterMessageBase):
    """Special message top signal stop. No more messages."""

    @property
    @override
    def message_type(self) -> han_type.MeterMessageType:
        """Return MeterMessageType of message."""
        return han_type.MeterMessageType.UNKNOWN

    @property
    @override
    def is_valid(self) -> bool:
        """Return False for stop message."""
        return False

    @property
    @override
    def as_bytes(self) -> bytes | None:
        """Return None for stop message."""
        return None

    @property
    @override
    def payload(self) -> bytes | None:
        """Return None for stop message."""
        return None
