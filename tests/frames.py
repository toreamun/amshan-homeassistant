"""Build synthetic meter frames and Tibber Pulse envelopes for tests.

The frames are built from scratch with made-up values, so tests do not depend on
captured consumption data. with_replaced changes a part of a captured frame.
"""

import zlib

from han.fastframecheck import FastFrameCheckSequence16, crc16_x25

FLAG = b"\x7e"
LLC = bytes.fromhex("e6e700")

# What a wrong baud rate or parity can make of a message
NOISE = bytes.fromhex("7e032d17") * 10


def checksum(data: bytes) -> bytes:
    """Return HDLC check sequence (HCS/FCS) as transmitted (little endian)."""
    return FastFrameCheckSequence16.compute_checksum(data, 0, len(data)).to_bytes(
        2, "little"
    )


def with_bad_fcs(raw: bytes) -> bytes:
    """Return the frame with one octet of its frame check sequence changed."""
    return raw[:-3] + bytes([raw[-3] ^ 0xFF]) + raw[-2:]


def with_replaced(raw: bytes, old: bytes, new: bytes) -> bytes:
    """Return the frame with old, found once, replaced, and its FCS made again.

    Only the FCS is made again, so new must be as long as old, after the header.
    """
    body = raw[1:-3]
    assert len(new) == len(old)
    assert body.count(old) == 1
    body = body.replace(old, new)
    return FLAG + body + checksum(body) + FLAG


# The addresses and the control field of the frames built here
ADDRESS_CONTROL = b"\x41\x08\x83\x13"


def hdlc_frame(information: bytes) -> bytes:
    """Build a HDLC frame (type 3 format) with flags and correct HCS and FCS."""
    length = 2 + len(ADDRESS_CONTROL) + 2 + len(information) + 2
    header = (0xA000 | length).to_bytes(2, "big") + ADDRESS_CONTROL
    header += checksum(header)
    body = header + information
    return FLAG + body + checksum(body) + FLAG


def frame_without_information() -> bytes:
    """Build a HDLC frame with no information field, so with only an FCS.

    Such a frame, as some supervisory frames are, has no HCS either (Green Book
    Ed. 9, 8.4.1.6).
    """
    header = (0xA000 | 2 + len(ADDRESS_CONTROL) + 2).to_bytes(2, "big")
    body = header + ADDRESS_CONTROL
    return FLAG + body + checksum(body) + FLAG


def data_notification(body: bytes) -> bytes:
    """Build LLC + DLMS data-notification APDU with the given notification body."""
    return LLC + b"\x0f" + b"\x40\x00\x00\x00" + b"\x00" + body


def octet_string(text: str) -> bytes:
    """Encode ASCII text as a COSEM octet-string."""
    data = text.encode("ascii")
    return b"\x09" + bytes([len(data)]) + data


def frame(n: int) -> bytes:
    """A valid HDLC frame with flags, made unique by n."""
    return hdlc_frame(data_notification(octet_string(f"f{n}")))


def frame_with_last_octet(value: int) -> bytes:
    """A valid HDLC frame whose last octet before the closing flag is ``value``.

    The last octet is the high byte of the frame check sequence.
    """
    for n in range(100_000):
        candidate = frame(n)
        if candidate[-2] == value:
            return candidate
    msg = "no such frame found"
    raise AssertionError(msg)


def p1_readout(ident: str, lines: list[str]) -> bytes:
    """Build a P1 (IEC 62056-21 mode D) readout with correct CRC16."""
    body = f"/{ident}\r\n\r\n" + "".join(f"{line}\r\n" for line in lines) + "!"
    crc = 0
    for byte in body.encode("ascii"):
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return (body + f"{crc:04X}\r\n").encode("ascii")


def varint(value: int) -> bytes:
    """Encode a protobuf varint."""
    out = bytearray()
    while True:
        low = value & 0x7F
        value >>= 7
        if not value:
            out.append(low)
            return bytes(out)
        out.append(low | 0x80)


def protobuf_field(
    number: int, value: int | bytes, *, fixed64: bool = False, fixed32: bool = False
) -> bytes:
    """Encode one protobuf field: bytes as length-delimited, int as varint or fixed."""
    if isinstance(value, bytes):
        return varint(number << 3 | 2) + varint(len(value)) + value
    if fixed64:
        return varint(number << 3 | 1) + value.to_bytes(8, "little")
    if fixed32:
        return varint(number << 3 | 5) + value.to_bytes(4, "little")
    return varint(number << 3) + varint(value)


def pulse_record(kind: bytes, data: bytes, uptime_ms: int = 1_000) -> bytes:
    """Build a record of a Tibber Pulse envelope: uptime, kind and data."""
    return (
        protobuf_field(1, uptime_ms, fixed64=True)
        + protobuf_field(2, kind)
        + protobuf_field(3, data)
    )


def han_record(data: bytes, uptime_ms: int = 1_000) -> bytes:
    """Build a record of HDLC frames."""
    return pulse_record(b"HAN", data, uptime_ms)


def pulse_envelope(*records: bytes, field_3: int | None = None) -> bytes:
    """Build a Tibber Pulse envelope (field 1 = 44252) around the given records."""
    top = protobuf_field(1, 44252)
    if field_3 is not None:
        top += protobuf_field(3, field_3)
    return top + b"".join(protobuf_field(2, r) for r in records)


def p1_compressed(*datas: bytes) -> list[bytes]:
    """Compress datas the way a Tibber Pulse does for the P1 records of an envelope.

    All datas are one zlib stream with a window of 2 kB (header 38 4F), flushed but
    not ended after each data.
    """
    compressor = zlib.compressobj(2, zlib.DEFLATED, 11)
    return [compressor.compress(d) + compressor.flush(zlib.Z_SYNC_FLUSH) for d in datas]


def p1_records(*datas: bytes) -> list[bytes]:
    """Build P1 records the way a Tibber Pulse does.

    The data is compressed by ``p1_compressed``, and field 4 of a record is the
    length of its data before compression.
    """
    return [
        pulse_record(b"P1", compressed) + protobuf_field(4, len(data))
        for data, compressed in zip(datas, p1_compressed(*datas), strict=True)
    ]


def p1_envelope(*telegrams: bytes) -> bytes:
    """Build a Tibber Pulse envelope of P1 telegrams, with field 3 = 1 as the Pulse."""
    return pulse_envelope(*p1_records(*telegrams), field_3=1)


# Made-up keys and system title for encrypted frames
ENCRYPTION_KEY = bytes.fromhex("000102030405060708090a0b0c0d0e0f")
AUTHENTICATION_KEY = bytes.fromhex("d0d1d2d3d4d5d6d7d8d9dadbdcdddedf")
SYSTEM_TITLE = b"KAM\x00\x00\x00\x00\x01"
# The keys as entered in the setup and stored, written out, as they must not change
KEYS_INPUT = {
    "encryption_key": ENCRYPTION_KEY.hex(),
    "authentication_key": AUTHENTICATION_KEY.hex(),
}
WRONG_KEY = "ff" * 16


def ciphered(
    apdu: bytes,
    *,
    security_control: int = 0x30,
    encryption_key: bytes = ENCRYPTION_KEY,
    authentication_key: bytes = AUTHENTICATION_KEY,
    invocation_counter: int = 1,
    system_title: bytes = SYSTEM_TITLE,
) -> bytes:
    """Protect an APDU as a general-glo-ciphering APDU (tag 0xDB), without LLC.

    Built with cryptography directly (Green Book Ed. 11, 9.2.7.2.4): the
    initialization vector is the system title and the invocation counter. An
    encrypted and authenticated APDU is AES-GCM with the first 12 octets of the tag,
    over the security control octet and the authentication key; only encrypted is
    GCM without tag, which is AES-CTR from counter 2. Other security control octets
    are kept, with the APDU encrypted and authenticated, so that a test can give one
    that is not read. A system title of no octets, as Stoen P1 meters send, gives an
    initialization vector of 8 zero octets and the invocation counter.
    """
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes  # noqa: PLC0415
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: PLC0415

    counter = invocation_counter.to_bytes(4, "big")
    iv = (system_title or bytes(8)) + counter
    sc = bytes([security_control])
    if security_control & 0x30 == 0x20:
        cipher = Cipher(algorithms.AES(encryption_key), modes.CTR(iv + b"\0\0\0\2"))
        encryptor = cipher.encryptor()
        body = encryptor.update(apdu) + encryptor.finalize()
    else:
        sealed = AESGCM(encryption_key).encrypt(iv, apdu, sc + authentication_key)
        body = sealed[:-16] + sealed[-16:-4]
    content = sc + counter + body
    length = len(content)
    encoded_length = (
        bytes([length]) if length < 0x80 else bytes([0x82]) + length.to_bytes(2, "big")
    )
    return (
        b"\xdb" + bytes([len(system_title)]) + system_title + encoded_length + content
    )


def p1_protected_readout(
    ident: str, lines: list[str], *, with_crc: bool = True
) -> bytes:
    """Build an encrypted P1 readout, as Stoen meters send it.

    The identification line, an empty line, the general-glo-ciphering APDU of the
    data lines without its tag octet and with a system title of no octets, then
    the end line with CRC-16/X-25 over the readout from "/" to "!", low byte first.
    """
    plaintext = "".join(f"{line}\r\n" for line in lines).encode("ascii")
    apdu = ciphered(plaintext, system_title=b"")
    body = f"/{ident}\r\n\r\n".encode("ascii") + apdu[1:] + b"!"
    if not with_crc:
        return body + b"\r\n"
    crc = crc16_x25(body)
    return body + f"{crc & 0xFF:02X}{crc >> 8:02X}\r\n".encode("ascii")
