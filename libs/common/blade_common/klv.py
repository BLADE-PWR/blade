"""Telemetry inside the MPEG-TS: one KLV packet per video frame (same PTS) holding the tel record as JSON."""

from __future__ import annotations

import json

TEL_KEY = bytes.fromhex("060e2b34010101010f0000005a504901")
PAD_KEY = bytes.fromhex("060e2b34010101010f0000005a504900")  # an empty packet after each frame: marks its end


def encode_ber_length(n: int) -> bytes:
    """Returns n as a BER length: one byte below 128, else a byte with the count of the bytes that follow."""
    if n < 0x80:
        return bytes([n])
    body = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(body)]) + body


def decode_ber_length(buf: bytes, i: int) -> tuple[int, int]:
    """Reads the BER length starting at buf[i]. Returns (the length, the index right after the length field)."""
    first = buf[i]
    if first < 0x80:
        return first, i + 1
    k = first & 0x7F
    return int.from_bytes(buf[i + 1 : i + 1 + k], "big"), i + 1 + k


def encode(key: bytes, value: bytes) -> bytes:
    """Returns one KLV packet: the 16-byte key, the value's length and the value."""
    return key + encode_ber_length(len(value)) + value


def decode(buf: bytes) -> list[tuple[bytes, bytes]]:
    """Returns every (key, value) pair in buf; a pair cut off at the end is left out."""
    out, i = [], 0
    while i + 17 <= len(buf):
        key = bytes(buf[i : i + 16])
        n, j = decode_ber_length(buf, i + 16)
        if j + n > len(buf):
            break
        out.append((key, bytes(buf[j : j + n])))
        i = j + n
    return out


def encode_tel(tel: dict) -> bytes:
    """Returns the KLV packet carrying a tel record as compact JSON."""
    return encode(TEL_KEY, json.dumps(tel, separators=(",", ":")).encode())


def decode_tel(buf: bytes) -> dict | None:
    """Returns the tel record in a KLV buffer, or None when it has none."""
    return next((json.loads(v) for k, v in decode(buf) if k == TEL_KEY), None)
