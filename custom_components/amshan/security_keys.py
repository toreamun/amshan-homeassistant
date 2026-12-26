"""The keys of an encrypted meter: as entered, as stored, and as han takes them."""

from typing import TYPE_CHECKING, Any

from han import protection as han_protection

from .const import CONF_AUTHENTICATION_KEY, CONF_ENCRYPTION_KEY, CONF_SECURITY_KEYS

if TYPE_CHECKING:
    from collections.abc import Mapping


def normalized_key_hex(value: str) -> str | None:
    """Return the key entered as lower case hex digits, or None if it is not a key.

    Spaces are left out, as a key may be copied from a letter in groups of digits.
    han checks the key, as it checks the keys it is given.
    """
    try:
        keys = han_protection.SecurityKeys.from_hex(value)
    except ValueError:
        return None
    return keys.encryption_key.hex()


def keys_to_store(
    encryption_key: str, authentication_key: str | None
) -> dict[str, str]:
    """Return the keys as the data of the entry stores them.

    The authentication key is left out when there is none.
    """
    keys = {CONF_ENCRYPTION_KEY: encryption_key}
    if authentication_key is not None:
        keys[CONF_AUTHENTICATION_KEY] = authentication_key
    return keys


def security_keys_of(data: Mapping[str, Any]) -> han_protection.SecurityKeys | None:
    """Return the keys in the data of an entry, or None for a meter without them."""
    stored = data.get(CONF_SECURITY_KEYS)
    if not stored:
        return None
    return han_protection.SecurityKeys.from_hex(
        stored[CONF_ENCRYPTION_KEY],
        authentication_key=stored.get(CONF_AUTHENTICATION_KEY),
    )
