"""What the meter tells of itself, which says which meter an entry is for."""

from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields, replace
from typing import TYPE_CHECKING, Any

from han import obis_map

from .const import CONF_METER_INFO, DEFAULT_METER_NAME

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

    from . import MeasureData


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

    def differs_from(self, other: MeterInfo) -> bool:
        """Return whether what is known of the two tells that the meters differ.

        A value only one of them has tells nothing, as a short list leaves out the type
        and the meter id. The list version is not compared.
        """
        return any(
            mine and theirs and mine != theirs
            for mine, theirs in (
                (self.manufacturer, other.manufacturer),
                (self.manufacturer_id, other.manufacturer_id),
                (self.type, other.type),
                (self.type_id, other.type_id),
                (self.meter_id, other.meter_id),
            )
        )

    def is_another_electricity_meter(self, other: MeterInfo) -> bool | None:
        """For P1: return whether the electricity meter is another than in other.

        The meter id of P1 may be that of a device on the M-Bus of the meter, such as
        a gas meter, which can be replaced: han keys such a 0-n:96.1.0 as the meter
        id. The id of the electricity meter itself, 0-0:96.1.1, is keyed as the meter
        type. None when one of them does not have it, such as a telegram without
        0-0:96.1.1.
        """
        if not self.type or not other.type:
            return None
        return self.type != other.type

    def with_stored_p1_meter_id(self, stored: MeterInfo | None) -> MeterInfo:
        """For P1: return this meter info with the meter id stored before, if any.

        The unique ids of the entities are made with the first meter id, which may be
        that of a device on the M-Bus that has since been replaced.
        """
        if stored and stored.meter_id:
            return replace(self, meter_id=stored.meter_id)
        return self


def stored_meter_info(entry: ConfigEntry) -> MeterInfo | None:
    """Return the meter info stored in the entry, or None for an older entry.

    Versions before it was stored at setup store it with the first sensors.
    """
    stored = entry.data.get(CONF_METER_INFO)
    return MeterInfo.from_dict(stored) if isinstance(stored, Mapping) else None


def _text(value: object) -> str | None:
    """Return a value that is text, and None for any other value."""
    return value if isinstance(value, str) else None
