from __future__ import annotations


def decode_bit_boolean(value: object) -> bool | None:
    """Decode the binary representation of a single BIT value."""
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        if raw in (b"\x00", b"\x01"):
            return raw == b"\x01"
    return None
