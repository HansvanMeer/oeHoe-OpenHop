# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Part of the support for the oeHoe stack."""

from __future__ import annotations

I2C_ADDR = 0x56
ADDR_W = 0xAC
ADDR_R = 0xAD
KEY = bytes([0x52, 0x46])
MAX_RECORD = 32
MAX_WRITE = 1 + 2 + MAX_RECORD + 1

READ_ONLY, WRITE_PEC, WRITE_KEY, WRITE_ONLY, COMMAND = range(5)

RECORDS = {
    0x00: ("IDENTITY", 16, READ_ONLY),
    0x01: ("UID", 12, READ_ONLY),
    0x02: ("STATUS", 24, READ_ONLY),
    0x03: ("MEASUREMENTS", 28, READ_ONLY),
    0x04: ("RX_LEVELS", 16, READ_ONLY),
    0x05: ("BOARD", 32, READ_ONLY),
    0x06: ("COUNTERS", 8, READ_ONLY),
    0x07: ("NOW", 8, READ_ONLY),
    0x08: ("PEAKS", 16, READ_ONLY),
    0x09: ("FULL_POWER_STATE", 16, READ_ONLY),
    0x10: ("TX_SETTINGS", 16, WRITE_KEY),
    0x11: ("RX_SETTINGS", 10, WRITE_PEC),
    0x12: ("LEDS", 4, WRITE_PEC),
    0x13: ("HOST", 8, WRITE_PEC),
    0x14: ("ACKNOWLEDGE", 4, WRITE_ONLY),
    0x15: ("NOTIFICATIONS", 4, WRITE_PEC),
    0x16: ("OTP_LABEL", 32, WRITE_KEY),
    0x22: ("FULL_POWER", 28, WRITE_KEY),
    0x7F: ("COMMAND", 4, COMMAND),
}

COMMANDS_WITHOUT_KEY = {0x05}

(OK, CLAMPED, ERR_UNKNOWN, ERR_READ_ONLY, ERR_LENGTH, ERR_PEC, ERR_KEY, ERR_STATE, ERR_COMMAND, ERR_CONTENT,
 ERR_FAILED) = range(11)
POINTER, EMPTY = 0x80, 0x81


class ProtocolError(ValueError):
    pass


def crc8(data: bytes, crc: int = 0) -> int:
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = ((crc << 1) ^ 0x07) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc


def record_length(record_id: int) -> int:
    try:
        return RECORDS[record_id][1]
    except KeyError:
        raise ProtocolError(f"unknown record 0x{record_id:02X}") from None


def _needs_key(access: int, payload: bytes) -> bool:
    return access == WRITE_KEY or (access == COMMAND and payload[0] not in COMMANDS_WITHOUT_KEY)


def build_write(record_id: int, payload: bytes, key: bool | None = None, allow_invalid: bool = False) -> bytes:
    if record_id not in RECORDS:
        raise ProtocolError(f"unknown record 0x{record_id:02X}")
    name, length, access = RECORDS[record_id]
    if access == READ_ONLY:
        raise ProtocolError(f"{name} is read only")
    payload = bytes(payload)
    if len(payload) != length:
        raise ProtocolError(f"{name} is {length} bytes, not {len(payload)}")
    needs_key = _needs_key(access, payload)
    if key is None:
        key = needs_key
    if key and access in (WRITE_PEC, WRITE_ONLY):
        raise ProtocolError(f"{name} has no key")
    if needs_key and not key and not allow_invalid:
        raise ProtocolError(f"{name} needs a key")
    body = bytes([record_id]) + (KEY if key else b"") + payload
    return body + bytes([crc8(bytes([ADDR_W]) + body)])


def check_write(rx: bytes) -> int:
    rx = bytes(rx)
    n = len(rx)
    if n == 0:
        return EMPTY
    if n == 1:
        return POINTER
    if n > MAX_WRITE:
        return ERR_LENGTH
    if rx[0] not in RECORDS:
        return ERR_UNKNOWN
    _, length, access = RECORDS[rx[0]]
    if access == READ_ONLY:
        return ERR_READ_ONLY
    plain, keyed = length + 2, length + 4
    if access in (WRITE_PEC, WRITE_ONLY):
        if n != plain:
            return ERR_LENGTH
        with_key = False
    elif n in (plain, keyed):
        with_key = n == keyed
    else:
        return ERR_LENGTH
    if crc8(bytes([ADDR_W]) + rx[:-1]) != rx[-1]:
        return ERR_PEC
    if with_key and rx[1:3] != KEY:
        return ERR_KEY
    payload = rx[3:-1] if with_key else rx[1:-1]
    if not with_key and _needs_key(access, payload):
        return ERR_KEY
    return OK


def read_pec(record_id: int, data: bytes) -> int:
    return crc8(bytes([ADDR_W, record_id, ADDR_R]) + bytes(data))


def build_read_response(record_id: int, data: bytes) -> bytes:
    return bytes(data) + bytes([read_pec(record_id, data)])


def check_read(record_id: int, response: bytes) -> bytes:
    length = record_length(record_id)
    if len(response) != length + 1:
        raise ProtocolError(f"answer of {len(response)} bytes, expected {length + 1}")
    data, pec = bytes(response[:length]), response[length]
    if read_pec(record_id, data) != pec:
        raise ProtocolError(f"wrong PEC in record 0x{record_id:02X}")
    return data
