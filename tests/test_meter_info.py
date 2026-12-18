"""Tests for which meter a reading is of, and which meter id P1 keeps."""

from dataclasses import replace

import pytest

from custom_components.amshan.meter_info import MeterInfo

KAIFA = MeterInfo("Kaifa", "KFM", "MA304H3E", "6841", "KFM_001", "7359992890941742")
# What a short list tells: neither the type nor the meter id
SHORT = MeterInfo(None, None, None, None, None, None)
P1 = MeterInfo(None, "ISK", "4530303533303037", "M550T-1012", None, "4730303339303031")


@pytest.mark.parametrize(
    ("other", "differs"),
    [
        pytest.param(KAIFA, False, id="same"),
        pytest.param(SHORT, False, id="nothing-known"),
        pytest.param(
            MeterInfo("Kaifa", None, None, None, None, None), False, id="part"
        ),
        pytest.param(
            MeterInfo("Aidon", None, None, None, None, None), True, id="maker"
        ),
        pytest.param(
            MeterInfo("Kaifa", None, "MA105H2E", None, None, "7359992890941742"),
            True,
            id="type",
        ),
        pytest.param(
            MeterInfo("Kaifa", None, "MA304H3E", None, None, "7359992890941743"),
            True,
            id="meter-id",
        ),
        pytest.param(
            MeterInfo("Kaifa", "KAI", None, None, None, None), True, id="maker-code"
        ),
        pytest.param(
            MeterInfo("Kaifa", None, None, "6842", None, None), True, id="type-code"
        ),
        # The list version is not compared
        pytest.param(
            MeterInfo("Kaifa", None, "MA304H3E", None, "KFM_002", None),
            False,
            id="list-version",
        ),
    ],
)
def test_only_a_value_both_have_tells_that_the_meters_differ(
    other: MeterInfo, *, differs: bool
) -> None:
    """A value only one of them has tells nothing, and it goes both ways."""
    assert KAIFA.differs_from(other) is differs
    assert other.differs_from(KAIFA) is differs


@pytest.mark.parametrize(
    ("other", "another"),
    [
        pytest.param(P1, False, id="same"),
        pytest.param(
            MeterInfo(None, "ISK", "4530303533303037", None, None, "4730303339303032"),
            False,
            id="new-gas-meter",
        ),
        pytest.param(
            MeterInfo(None, "ISK", "4530303533303038", None, None, "4730303339303031"),
            True,
            id="new-electricity-meter",
        ),
        pytest.param(SHORT, None, id="unknown"),
        # Without a device on the M-Bus, so without a meter id
        pytest.param(
            MeterInfo(None, "ISK", "4530303533303037", None, None, None),
            False,
            id="no-gas-meter",
        ),
        pytest.param(
            MeterInfo(None, "ISK", "4530303533303038", None, None, None),
            True,
            id="no-gas-meter-another",
        ),
    ],
)
def test_p1_is_compared_by_the_electricity_meter(
    other: MeterInfo, *, another: bool | None
) -> None:
    """The meter id of P1 can be that of a gas meter, which can be replaced."""
    assert other.is_another_electricity_meter(P1) is another
    assert P1.is_another_electricity_meter(other) is another


def test_p1_keeps_the_meter_id_stored_before() -> None:
    """The unique ids of the entities are made with the first meter id."""
    new_gas_meter = MeterInfo(
        None, "ISK", P1.type, "M550T-1013", None, "4730303339303032"
    )

    read = replace(new_gas_meter)

    # Only the meter id is from the stored meter info, and what was read is kept
    assert read.with_stored_p1_meter_id(P1) == replace(
        new_gas_meter, meter_id=P1.meter_id
    )
    assert read == new_gas_meter
    assert read.with_stored_p1_meter_id(None) == new_gas_meter
    assert read.with_stored_p1_meter_id(SHORT) == new_gas_meter
