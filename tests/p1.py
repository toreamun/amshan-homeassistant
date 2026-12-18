"""A P1 meter, with a gas meter on its M-Bus, that several tests use."""

from han import dlde

from .frames import p1_readout

# A P1 meter with a gas meter on its M-Bus. The electricity meter's own id is in
# 0-0:96.1.1, which han keys as the meter type, and han keys the gas meter's
# 0-1:96.1.0 as the meter id.
P1_IDENT = "ISK5\\2M550T-1012"
ELECTRICITY_METER_ID = "4530303533303037353137303531353139"
OTHER_ELECTRICITY_METER_ID = "4530303533303037353137303531353230"
GAS_METER_ID = "4730303339303031"
NEW_GAS_METER_ID = "4730303339303032"

# As set up from the first telegram
P1_STORED = {
    "manufacturer": None,
    "manufacturer_id": "ISK",
    "type": ELECTRICITY_METER_ID,
    "type_id": "M550T-1012",
    "list_version_id": None,
    "meter_id": GAS_METER_ID,
}


def p1_with_gas_meter(
    gas_meter_id: str, volts: float, meter_id: str = ELECTRICITY_METER_ID
) -> dlde.DataReadout:
    """Return a telegram of the P1 meter, with the voltage of L1 and the gas meter."""
    readout = dlde.DataReadout(
        p1_readout(
            P1_IDENT,
            [
                f"0-0:96.1.1({meter_id})",
                f"1-0:32.7.0({volts:05.1f}*V)",
                "1-0:1.7.0(01.234*kW)",
                f"0-1:96.1.0({gas_meter_id})",
            ],
        )
    )
    assert readout.is_valid
    return readout
