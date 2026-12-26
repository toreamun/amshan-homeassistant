"""Tests of encrypted meters: the keys asked for in the setup, stored and used.

The frames are the hourly Kamstrup list of the fixtures, encrypted with made-up keys.
"""

from collections.abc import Callable
from typing import Any

from han import hdlc
import probatio
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.amshan.const import DOMAIN
from custom_components.amshan.diagnostics import async_get_config_entry_diagnostics
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from . import (
    KAIFA_LONG,
    KAIFA_SHORT,
    KAMSTRUP_WH_HOURLY,
    LANGUAGES,
    async_receive_message,
    read_hdlc_fixture,
    tcp_data,
    translations,
)
from .flow import (
    async_network_flow,
    async_submit,
    fake_connection_factory,
    patch_connection,
    patch_frame_wait,
)
from .frames import AUTHENTICATION_KEY, ENCRYPTION_KEY, LLC, ciphered, hdlc_frame

pytest.importorskip("cryptography")

# Written out, as the stored keys must not change
STORED_KEYS = "security_keys"
KEYS_INPUT = {
    "encryption_key": ENCRYPTION_KEY.hex(),
    "authentication_key": AUTHENTICATION_KEY.hex(),
}
WRONG_KEY = "ff" * 16
IMPORT_TOTAL = "sensor.kamstrup_active_power_import_total"
NEW_ADDRESS = {"host": "192.0.2.20", "port": 3002}


def encrypted_frame(security_control: int = 0x30, **keys: bytes) -> hdlc.HdlcFrame:
    """Return the hourly Kamstrup list, encrypted, in an HDLC frame."""
    payload = read_hdlc_fixture(KAMSTRUP_WH_HOURLY).payload
    assert payload is not None
    assert payload.startswith(LLC)
    information = LLC + ciphered(
        payload[len(LLC) :], security_control=security_control, **keys
    )
    return _frame(information)


def _frame(information: bytes) -> hdlc.HdlcFrame:
    """Return the information in a valid HDLC frame, as read."""
    frames = hdlc.HdlcFrameReader(
        use_octet_stuffing=False, use_abort_sequence=False
    ).read(hdlc_frame(information))
    assert len(frames) == 1
    assert frames[0].is_valid
    return frames[0]


async def _async_flow_to_keys(
    hass: HomeAssistant, frame: hdlc.HdlcFrame | None = None
) -> dict[str, Any]:
    with patch_frame_wait(0.05):
        return await async_network_flow(hass, [frame or encrypted_frame()] * 3)


async def _async_send_keys(
    hass: HomeAssistant,
    flow_id: str,
    keys: dict[str, str],
    frame: hdlc.HdlcFrame | None = None,
) -> dict[str, Any]:
    sent = [frame or encrypted_frame()] * 3
    with patch_frame_wait(0.05), patch_connection(fake_connection_factory(sent)):
        result = await async_submit(hass, flow_id, keys)
    if result.get("step_id") == "energy_resolution":
        # Asked of the Norwegian Kamstrup list after it is read
        result = await async_submit(hass, flow_id, {"energy_resolution": "10"})
    return result


@pytest.mark.usefixtures("mock_meter_connection")
async def test_encrypted_meter_asks_for_the_keys(hass: HomeAssistant) -> None:
    """Not the error of a meter that sends nothing."""
    result = await _async_flow_to_keys(hass)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "security_keys"
    assert not result["errors"]
    assert result["description_placeholders"]["manufacturer_id"] == "KAM"


@pytest.mark.parametrize(
    ("security_control", "asks_authentication_key"),
    [(0x30, True), (0x20, False)],
)
@pytest.mark.usefixtures("mock_meter_connection")
async def test_authentication_key_is_asked_for_when_the_meter_uses_it(
    hass: HomeAssistant, security_control: int, *, asks_authentication_key: bool
) -> None:
    """The field is shown only for a meter that authenticates its messages."""
    result = await _async_flow_to_keys(hass, encrypted_frame(security_control))

    fields = [str(key) for key in result["data_schema"].schema]
    assert "encryption_key" in fields
    assert ("authentication_key" in fields) is asks_authentication_key


@pytest.mark.usefixtures("mock_meter_connection")
async def test_meter_read_with_the_keys_is_set_up_with_them(
    hass: HomeAssistant,
) -> None:
    """The keys are stored beside the connection, as hex digits."""
    result = await _async_flow_to_keys(hass)

    result = await _async_send_keys(hass, result["flow_id"], KEYS_INPUT)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"].startswith("Kamstrup")
    assert result["data"][STORED_KEYS] == KEYS_INPUT


@pytest.mark.usefixtures("mock_meter_connection")
async def test_keys_with_spaces_and_upper_case_are_stored_as_lower_hex(
    hass: HomeAssistant,
) -> None:
    """As a key may be copied from a letter of the grid company."""
    result = await _async_flow_to_keys(hass)
    entered = {
        "encryption_key": " ".join(
            ENCRYPTION_KEY.hex().upper()[i : i + 4] for i in range(0, 32, 4)
        ),
        "authentication_key": AUTHENTICATION_KEY.hex().upper(),
    }

    result = await _async_send_keys(hass, result["flow_id"], entered)

    assert result["data"][STORED_KEYS] == KEYS_INPUT


def _octets(key: bytes) -> list[str]:
    digits = key.hex().upper()
    return [digits[i : i + 2] for i in range(0, len(digits), 2)]


@pytest.mark.parametrize(
    "write",
    [
        # As some grid companies send the keys, and others tell to write them
        lambda key: "0x" + key.hex().upper(),
        lambda key: "0X" + key.hex(),
        # Octets separated, as some tools show them
        lambda key: ":".join(_octets(key)),
        lambda key: "-".join(_octets(key)),
        # Each octet with 0x, as in a list of octets
        lambda key: ", ".join("0x" + octet for octet in _octets(key)),
        # Copied with a non-breaking space, and a line break after
        lambda key: "\u00a0".join(_octets(key)) + "\r\n",
        lambda key: "  0x" + key.hex() + "\n",
    ],
    ids=["0x", "0X", "colons", "hyphens", "0x each", "nbsp", "around"],
)
@pytest.mark.usefixtures("mock_meter_connection")
async def test_keys_written_with_0x_or_separated_octets_are_stored_as_lower_hex(
    hass: HomeAssistant, write: Callable[[bytes], str]
) -> None:
    """As a key may be copied from a letter, or a page, that writes it so."""
    result = await _async_flow_to_keys(hass)
    entered = {
        "encryption_key": write(ENCRYPTION_KEY),
        "authentication_key": write(AUTHENTICATION_KEY),
    }

    result = await _async_send_keys(hass, result["flow_id"], entered)

    assert result["data"][STORED_KEYS] == KEYS_INPUT


@pytest.mark.usefixtures("mock_meter_connection")
async def test_meter_that_only_encrypts_is_set_up_without_authentication_key(
    hass: HomeAssistant,
) -> None:
    """A meter that does not authenticate needs no authentication key."""
    frame = encrypted_frame(0x20)
    result = await _async_flow_to_keys(hass, frame)

    result = await _async_send_keys(
        hass, result["flow_id"], {"encryption_key": ENCRYPTION_KEY.hex()}, frame
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][STORED_KEYS] == {"encryption_key": ENCRYPTION_KEY.hex()}


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("encryption_key", "00" * 15),
        ("encryption_key", "zz" * 16),
        ("encryption_key", "0x"),
        ("encryption_key", "0x0x" + "00" * 16),
        ("encryption_key", "0x0X" + "00" * 16),
        ("encryption_key", "00" * 16 + "0x"),
        ("encryption_key", "0x" + "00" * 17),
        ("authentication_key", "-"),
        ("authentication_key", "00" * 17),
    ],
)
@pytest.mark.usefixtures("mock_meter_connection")
async def test_key_that_is_not_16_octets_of_hex_is_refused_on_its_field(
    hass: HomeAssistant, field: str, value: str
) -> None:
    """The meter is not read again with a key that cannot be one."""
    result = await _async_flow_to_keys(hass)

    result = await _async_send_keys(
        hass, result["flow_id"], {**KEYS_INPUT, field: value}
    )

    assert result["step_id"] == "security_keys"
    assert result["errors"] == {field: "invalid_key"}


@pytest.mark.parametrize(
    ("security_control", "keys", "error"),
    [
        # The tag does not match
        (0x30, {**KEYS_INPUT, "encryption_key": WRONG_KEY}, "wrong_keys"),
        (0x30, {**KEYS_INPUT, "authentication_key": WRONG_KEY}, "wrong_keys"),
        # Without a tag, a wrong key gives content that no decoder takes
        (0x20, {"encryption_key": WRONG_KEY}, "keys_not_verified"),
    ],
)
@pytest.mark.usefixtures("mock_meter_connection")
async def test_wrong_keys_are_asked_for_again(
    hass: HomeAssistant, security_control: int, keys: dict[str, str], error: str
) -> None:
    """The error tells whether the key is surely wrong, or only likely."""
    frame = encrypted_frame(security_control)
    result = await _async_flow_to_keys(hass, frame)

    result = await _async_send_keys(hass, result["flow_id"], keys, frame)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "security_keys"
    assert result["errors"] == {"base": error}


@pytest.mark.usefixtures("mock_meter_connection")
async def test_keys_can_be_entered_again_after_wrong_ones(
    hass: HomeAssistant,
) -> None:
    """The form of the keys can be sent again."""
    result = await _async_flow_to_keys(hass)
    result = await _async_send_keys(
        hass, result["flow_id"], {**KEYS_INPUT, "encryption_key": WRONG_KEY}
    )

    result = await _async_send_keys(hass, result["flow_id"], KEYS_INPUT)

    assert result["type"] is FlowResultType.CREATE_ENTRY


@pytest.mark.usefixtures("mock_meter_connection")
async def test_encryption_that_is_not_read_is_shown_in_the_connection_form(
    hass: HomeAssistant,
) -> None:
    """No keys would help: security suite 2 is AES-256."""
    result = await _async_flow_to_keys(hass, encrypted_frame(0x32))

    assert result["step_id"] == "network_connection"
    assert result["errors"] == {"base": "unsupported_protection"}


def _entry(keys: dict[str, str | None] | None = None) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data={**tcp_data(), STORED_KEYS: keys or KEYS_INPUT},
        entry_id="01JAMSHANTESTENTRY00000000",
    )


@pytest.mark.usefixtures("mock_meter_connection")
async def test_entry_with_keys_decrypts_the_messages(hass: HomeAssistant) -> None:
    """The sensors get the values of the encrypted list."""
    entry = _entry()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    await async_receive_message(hass, entry, encrypted_frame())

    state = hass.states.get(IMPORT_TOTAL)
    assert state is not None
    assert state.state == "250369.33"


@pytest.mark.usefixtures("mock_meter_connection")
async def test_keys_are_left_out_of_the_diagnostics(hass: HomeAssistant) -> None:
    """The diagnostics are shared in issues."""
    entry = _entry()
    entry.add_to_hass(hass)

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    text = str(diagnostics)
    assert ENCRYPTION_KEY.hex() not in text
    assert AUTHENTICATION_KEY.hex() not in text
    assert diagnostics["config_entry"]["data"][STORED_KEYS] == {
        "encryption_key": "**REDACTED**",
        "authentication_key": "**REDACTED**",
    }


@pytest.mark.usefixtures("mock_meter_connection")
async def test_keys_are_not_logged_in_the_setup(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Neither right nor wrong keys come in the log."""
    caplog.set_level("DEBUG")
    result = await _async_flow_to_keys(hass)
    result = await _async_send_keys(
        hass, result["flow_id"], {**KEYS_INPUT, "encryption_key": WRONG_KEY}
    )
    await _async_send_keys(hass, result["flow_id"], KEYS_INPUT)

    for key in (ENCRYPTION_KEY.hex(), AUTHENTICATION_KEY.hex(), WRONG_KEY):
        assert key not in caplog.text
        assert key.upper() not in caplog.text


async def _async_set_up_with_flow(
    hass: HomeAssistant,
    keys: dict[str, str] = KEYS_INPUT,
    frame: hdlc.HdlcFrame | None = None,
) -> ConfigEntry:
    """Set up the encrypted meter with the keys, as a user would."""
    result = await _async_flow_to_keys(hass, frame)
    result = await _async_send_keys(hass, result["flow_id"], keys, frame)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry: ConfigEntry = result["result"]
    await hass.async_block_till_done()
    return entry


async def _async_reconfigure(
    hass: HomeAssistant,
    entry: ConfigEntry,
    frame: hdlc.HdlcFrame,
    address: dict[str, Any] = NEW_ADDRESS,
) -> dict[str, Any]:
    """Change the address of the entry, to a meter that sends the frame."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "reconfigure", "entry_id": entry.entry_id}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "network_connection"}
    )
    sent = [frame] * 3
    with patch_frame_wait(0.05), patch_connection(fake_connection_factory(sent)):
        result = await async_submit(hass, result["flow_id"], address)
    await hass.async_block_till_done()
    return result


@pytest.mark.usefixtures("mock_meter_connection")
async def test_new_connection_is_read_with_the_keys_of_the_entry(
    hass: HomeAssistant,
) -> None:
    """The keys are not asked for again when the connection is changed."""
    entry = await _async_set_up_with_flow(hass)

    result = await _async_reconfigure(hass, entry, encrypted_frame())

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data["connection"] == NEW_ADDRESS
    assert entry.data[STORED_KEYS] == KEYS_INPUT


@pytest.mark.usefixtures("mock_meter_connection")
async def test_new_keys_are_asked_for_and_stored_when_the_old_do_not_work(
    hass: HomeAssistant,
) -> None:
    """As when the grid company gives the meter new keys."""
    entry = await _async_set_up_with_flow(hass)
    new_key = bytes(range(16, 32))
    frame = encrypted_frame(encryption_key=new_key)

    result = await _async_reconfigure(hass, entry, frame)
    assert result["step_id"] == "security_keys"
    assert result["errors"] == {"base": "wrong_keys"}
    new_keys = {**KEYS_INPUT, "encryption_key": new_key.hex()}
    result = await _async_send_keys(hass, result["flow_id"], new_keys, frame)
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data["connection"] == NEW_ADDRESS
    assert entry.data[STORED_KEYS] == new_keys


@pytest.mark.usefixtures("mock_meter_connection")
async def test_new_keys_are_asked_for_also_with_the_same_connection(
    hass: HomeAssistant,
) -> None:
    """The meter of an entry with keys is read, though the connection is the same."""
    entry = await _async_set_up_with_flow(hass)
    address = dict(entry.data["connection"])
    new_key = bytes(range(16, 32))
    frame = encrypted_frame(encryption_key=new_key)

    result = await _async_reconfigure(hass, entry, frame, address)
    assert result["step_id"] == "security_keys"
    assert result["errors"] == {"base": "wrong_keys"}
    new_keys = {**KEYS_INPUT, "encryption_key": new_key.hex()}
    result = await _async_send_keys(hass, result["flow_id"], new_keys, frame)
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data["connection"] == address
    assert entry.data[STORED_KEYS] == new_keys


@pytest.mark.usefixtures("mock_meter_connection")
async def test_new_keys_for_a_meter_without_meter_id_with_the_same_connection(
    hass: HomeAssistant,
) -> None:
    """As a Danish meter, whose list has no meter id: the entry has no unique id."""
    payload = read_hdlc_fixture("kamstrup_dlms_push_1.hex").payload
    assert payload is not None
    assert payload.startswith(LLC)
    old = _frame(LLC + ciphered(payload[len(LLC) :]))
    entry = await _async_set_up_with_flow(hass, frame=old)
    assert entry.unique_id is None
    address = dict(entry.data["connection"])
    new_key = bytes(range(16, 32))
    new = _frame(LLC + ciphered(payload[len(LLC) :], encryption_key=new_key))

    result = await _async_reconfigure(hass, entry, new, address)
    assert result["step_id"] == "security_keys"
    new_keys = {**KEYS_INPUT, "encryption_key": new_key.hex()}
    result = await _async_send_keys(hass, result["flow_id"], new_keys, new)
    if result.get("step_id") == "confirm_meter":
        result = await async_submit(hass, result["flow_id"], {})
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data["connection"] == address
    assert entry.data[STORED_KEYS] == new_keys


@pytest.mark.usefixtures("mock_meter_connection")
async def test_list_that_is_not_known_is_told_when_the_keys_are_right(
    hass: HomeAssistant,
) -> None:
    """Checked by its tag, the content is right: the keys are not the matter."""
    unknown = _frame(LLC + ciphered(bytes.fromhex("0f0000000100") + b"\x12\x00\x01"))
    result = await _async_flow_to_keys(hass, unknown)
    assert result["step_id"] == "security_keys"

    result = await _async_send_keys(hass, result["flow_id"], KEYS_INPUT, unknown)

    assert result["step_id"] == "network_connection"
    assert result["errors"] == {"base": "encrypted_list_not_known"}


@pytest.mark.usefixtures("mock_meter_connection")
async def test_keys_are_entered_in_password_fields(hass: HomeAssistant) -> None:
    """Hidden as they are typed; the authentication key may be left out."""
    result = await _async_flow_to_keys(hass)

    schema = result["data_schema"].schema
    for key, field in schema.items():
        assert field.config["type"] == "password", key
    authentication = next(k for k in schema if str(k) == "authentication_key")
    assert isinstance(authentication, probatio.Optional)


@pytest.mark.usefixtures("mock_meter_connection")
async def test_authenticating_meter_is_set_up_with_the_encryption_key_alone(
    hass: HomeAssistant,
) -> None:
    """The messages are then read without their tag checked."""
    result = await _async_flow_to_keys(hass)

    result = await _async_send_keys(
        hass, result["flow_id"], {"encryption_key": ENCRYPTION_KEY.hex()}
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][STORED_KEYS] == {"encryption_key": ENCRYPTION_KEY.hex()}


@pytest.mark.usefixtures("mock_meter_connection")
async def test_list_not_known_does_not_stop_the_reading(hass: HomeAssistant) -> None:
    """Another list of the meter may be one that is known."""
    result = await _async_flow_to_keys(hass)
    unknown = _frame(LLC + ciphered(bytes.fromhex("0f0000000100") + b"\x12\x00\x01"))
    sent = [unknown, encrypted_frame(), encrypted_frame()]

    with patch_frame_wait(0.05), patch_connection(fake_connection_factory(sent)):
        result = await async_submit(hass, result["flow_id"], KEYS_INPUT)

    assert result["step_id"] == "energy_resolution"


@pytest.mark.usefixtures("mock_meter_connection")
async def test_keys_of_another_meter_are_not_stored(hass: HomeAssistant) -> None:
    """Keys entered for a meter that was not read are not kept for the next."""
    result = await _async_flow_to_keys(hass)
    with patch_frame_wait(0.05), patch_connection(fake_connection_factory([])):
        result = await async_submit(hass, result["flow_id"], KEYS_INPUT)
    assert result["step_id"] == "network_connection"
    assert result["errors"] == {"base": "timeout_read_messages"}

    with (
        patch_frame_wait(0.05),
        patch_connection(fake_connection_factory(KAMSTRUP_WH_HOURLY)),
    ):
        result = await async_submit(hass, result["flow_id"], NEW_ADDRESS)
    if result.get("step_id") == "energy_resolution":
        result = await async_submit(
            hass, result["flow_id"], {"energy_resolution": "10"}
        )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert STORED_KEYS not in result["data"]


@pytest.mark.usefixtures("mock_meter_connection")
async def test_message_with_a_wrong_authentication_key_is_not_shown(
    hass: HomeAssistant,
) -> None:
    """The sensors take nothing from a message whose tag does not match."""
    entry = _entry({**KEYS_INPUT, "authentication_key": WRONG_KEY})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    await async_receive_message(hass, entry, encrypted_frame())

    assert hass.states.get(IMPORT_TOTAL) is None


@pytest.mark.parametrize("language", LANGUAGES)
def test_keys_not_verified_does_not_say_the_meter_does_not_authenticate(
    language: str,
) -> None:
    """Also an authenticating meter, read without its authentication key, gets it."""
    text = translations(language)["config"]["error"]["keys_not_verified"]

    assert {
        "en": "does not authenticate",
        "nb": "autentiserer ikke",
        "nn": "autentiserer ikkje",
        "sv": "autentiserar inte",
        "da": "autentificerer ikke",
    }[language] not in text


@pytest.mark.usefixtures("mock_meter_connection")
async def test_meter_whose_lists_are_not_all_encrypted_is_read_on(
    hass: HomeAssistant,
) -> None:
    """After a list without the meter id, an encrypted one does not stop the reading.

    The long list with the id may still come.
    """
    sent = [KAIFA_SHORT, encrypted_frame(), KAIFA_LONG]
    with patch_frame_wait(0.05):
        result = await async_network_flow(hass, sent)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == "kaifa-ma304h3e-7359992890941742"
