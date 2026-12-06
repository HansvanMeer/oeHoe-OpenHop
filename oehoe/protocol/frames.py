# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""The openHop Modem protocol: framing, CRC and the fixed structures.

Frame on the wire::

    SYNC (0xAA) | CMD (1 B) | LEN (2 B LE) | PAYLOAD (LEN B) | CRC-16 (2 B LE)

The CRC is CRC-16/CCITT-FALSE (polynomial 0x1021, init 0xFFFF) over
CMD + LEN + PAYLOAD; the SYNC byte is not included. This follows the openHop
Modem firmware and ``openhop_core/hardware/protocol_constants.py``.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Iterator, Optional

PROTO_SYNC = 0xAA
MAX_LORA_PAYLOAD = 255
# The OpenHop client treats a LEN above 287 as a loss of synchronisation.
MAX_FRAME_PAYLOAD = 287

# Host to modem
CMD_TX_REQUEST = 0x01
CMD_SET_CONFIG = 0x10
CMD_GET_CONFIG = 0x11
CMD_GET_RF_CAPS = 0x14
CMD_SET_AGC_INTERVAL = 0x16
CMD_GET_AGC_INTERVAL = 0x17
CMD_SET_FEM_STATE = 0x19
CMD_GET_FEM_STATE = 0x1A
CMD_SET_RX_BOOST = 0x1C
CMD_GET_RX_BOOST = 0x1D
CMD_STATUS_REQ = 0x20
CMD_NOISE_REQ = 0x22
CMD_CAD_REQUEST = 0x30
CMD_RX_START = 0x31
CMD_SET_CAD_PARAMS = 0x34
CMD_SET_WIFI = 0x41
CMD_AUTH = 0x50
CMD_WIFI_RESET = 0x60
CMD_GET_WIFI = 0x61
CMD_GET_VERSION = 0x70
CMD_PING = 0xFF

# Modem to host
CMD_TX_DONE = 0x02
CMD_TX_FAIL = 0x03
CMD_RX_PACKET = 0x04
CMD_CONFIG_RESP = 0x12
CMD_RF_CAPS_RESP = 0x15
CMD_AGC_INTERVAL_RESP = 0x18
CMD_FEM_STATE_RESP = 0x1B
CMD_RX_BOOST_RESP = 0x1E
CMD_STATUS_RESP = 0x21
CMD_NOISE_RESP = 0x23
CMD_CAD_RESP = 0x32
CMD_RX_STARTED = 0x33
CMD_CAD_PARAMS_RESP = 0x35
CMD_AUTH_OK = 0x51
CMD_WIFI_STATUS = 0x62
CMD_VERSION_RESP = 0x71
CMD_ERROR = 0xFE
CMD_PONG = 0xFF

# Error codes (payload[0] of CMD_ERROR)
ERR_CRC_MISMATCH = 0x01
ERR_INVALID_CMD = 0x02
ERR_RADIO_BUSY = 0x03
ERR_TX_TIMEOUT = 0x04
ERR_PAYLOAD_TOO_BIG = 0x05
ERR_INVALID_CONFIG = 0x06
ERR_CAD_FAILED = 0x07
ERR_RADIO_INIT = 0x08
ERR_UNAUTHORIZED = 0x09
ERR_NO_RADIO = 0x0B
ERR_CHANNEL_BUSY = 0x0E
ERR_UNSUPPORTED = 0x0F
ERR_RADIO_FAULT = 0x10

# RF capability bits in CMD_RF_CAPS_RESP (u32 LE), as in openhop_core (dev).
RF_CAP_RX_BOOSTED_GAIN = 1 << 3

# RadioConfig, 14 B: freq_hz u32 | bandwidth_hz u32 | sf u8 | cr u8 | power i8 | syncword u16 | preamble u8
RADIO_CONFIG_FMT = "<IIBBbHB"
RADIO_CONFIG_SIZE = struct.calcsize(RADIO_CONFIG_FMT)

# StatusResp, 24 B (the firmware sends 26: plus battery_mv u16):
# uptime u32 | rx_count u32 | tx_count u32 | crc_errors u32 | last_rssi i16 | snr x10 i16 | noise x10 i16 | temp i8 | state u8
STATUS_RESP_FMT = "<IIIIhhhbB"
STATUS_RESP_SIZE = struct.calcsize(STATUS_RESP_FMT)

RADIO_STATE_IDLE_RX = 0
RADIO_STATE_TX = 1
RADIO_STATE_ERROR = 2

TEMP_UNAVAILABLE = -128  # INT8_MIN in the firmware
BATTERY_UNAVAILABLE = 0xFFFF


def crc16_ccitt(data: bytes) -> int:
    """CRC-16/CCITT-FALSE, as used by the firmware and openhop_core."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return crc


def build_frame(cmd: int, payload: bytes = b"") -> bytes:
    """Build a frame: SYNC | CMD | LEN | PAYLOAD | CRC."""
    if len(payload) > 0xFFFF:
        raise ValueError(f"payload of {len(payload)} B does not fit in LEN")
    header = struct.pack("<BH", cmd & 0xFF, len(payload))
    crc = crc16_ccitt(header + payload)
    return bytes([PROTO_SYNC]) + header + payload + struct.pack("<H", crc)


@dataclass(frozen=True)
class Frame:
    cmd: int
    payload: bytes


class FrameParser:
    """Reads frames from a byte stream and recovers from errors.

    A frame with a bad CRC is skipped; the parser then looks for the next
    SYNC byte. ``crc_errors`` counts how often that happened.
    """

    def __init__(self, max_payload: int = MAX_FRAME_PAYLOAD) -> None:
        self._buf = bytearray()
        self._max_payload = max_payload
        self.crc_errors = 0
        self.desyncs = 0

    def feed(self, data: bytes) -> Iterator[Frame]:
        self._buf.extend(data)
        while True:
            frame = self._next()
            if frame is None:
                return
            yield frame

    def _next(self) -> Optional[Frame]:
        buf = self._buf
        while True:
            start = buf.find(bytes([PROTO_SYNC]))
            if start < 0:
                buf.clear()
                return None
            if start > 0:
                del buf[:start]
            if len(buf) < 4:
                return None
            cmd = buf[1]
            length = buf[2] | (buf[3] << 8)
            if length > self._max_payload:
                # Not a valid frame: skip this SYNC byte and keep looking.
                self.desyncs += 1
                del buf[0]
                continue
            total = 1 + 3 + length + 2
            if len(buf) < total:
                return None
            payload = bytes(buf[4 : 4 + length])
            (crc_rx,) = struct.unpack_from("<H", buf, 4 + length)
            if crc16_ccitt(bytes(buf[1 : 4 + length])) != crc_rx:
                self.crc_errors += 1
                del buf[0]
                continue
            del buf[:total]
            return Frame(cmd, payload)


@dataclass(frozen=True)
class RadioConfig:
    """The RadioConfig of ``SET_CONFIG`` and ``CONFIG_RESP``."""

    frequency: int
    bandwidth: int
    spreading_factor: int
    coding_rate: int
    tx_power: int
    sync_word: int
    preamble_length: int

    def pack(self) -> bytes:
        power = max(-128, min(127, int(self.tx_power)))
        return struct.pack(
            RADIO_CONFIG_FMT,
            int(self.frequency) & 0xFFFFFFFF,
            int(self.bandwidth) & 0xFFFFFFFF,
            int(self.spreading_factor) & 0xFF,
            int(self.coding_rate) & 0xFF,
            power,
            int(self.sync_word) & 0xFFFF,
            int(self.preamble_length) & 0xFF,
        )

    @classmethod
    def unpack(cls, payload: bytes) -> "RadioConfig":
        if len(payload) != RADIO_CONFIG_SIZE:
            raise ValueError(f"RadioConfig must be {RADIO_CONFIG_SIZE} B, not {len(payload)}")
        freq, bw, sf, cr, power, sync, preamble = struct.unpack(RADIO_CONFIG_FMT, payload)
        return cls(freq, bw, sf, cr, power, sync, preamble)


def pack_status(
    *,
    uptime_s: int,
    rx_count: int,
    tx_count: int,
    crc_errors: int,
    last_rssi: float,
    last_snr: float,
    noise_floor: float,
    temp_c: Optional[float],
    radio_state: int,
    battery_mv: int = BATTERY_UNAVAILABLE,
) -> bytes:
    """Build the STATUS_RESP payload (26 B, like the firmware)."""

    def i16(value: float) -> int:
        return max(-32768, min(32767, int(round(value))))

    temp = TEMP_UNAVAILABLE if temp_c is None else max(-127, min(127, int(round(temp_c))))
    body = struct.pack(
        STATUS_RESP_FMT,
        max(0, int(uptime_s)) & 0xFFFFFFFF,
        int(rx_count) & 0xFFFFFFFF,
        int(tx_count) & 0xFFFFFFFF,
        int(crc_errors) & 0xFFFFFFFF,
        i16(last_rssi),
        i16(last_snr * 10),
        i16(noise_floor * 10),
        temp,
        radio_state & 0xFF,
    )
    return body + struct.pack("<H", battery_mv & 0xFFFF)


def pack_rx_packet(data: bytes, rssi: float, snr: float, signal_rssi: Optional[float] = None) -> bytes:
    """Build the RX_PACKET payload: RSSI i16 (dBm) | SNR i16 (dB x10) | SIG_RSSI i16 | data."""
    if not 1 <= len(data) <= MAX_LORA_PAYLOAD:
        raise ValueError(f"LoRa data of {len(data)} B is outside 1 to {MAX_LORA_PAYLOAD}")

    def i16(value: float) -> int:
        return max(-32768, min(32767, int(round(value))))

    sig = rssi if signal_rssi is None else signal_rssi
    return struct.pack("<hhh", i16(rssi), i16(snr * 10), i16(sig)) + bytes(data)


def pack_noise(noise_floor_dbm: float) -> bytes:
    """Build the NOISE_RESP payload: i16 LE, dBm x 10."""
    return struct.pack("<h", max(-32768, min(32767, int(round(noise_floor_dbm * 10)))))


def pack_airtime_us(airtime_ms: float) -> bytes:
    """Build the TX_DONE payload: u32 LE, airtime in µs."""
    return struct.pack("<I", max(0, min(0xFFFFFFFF, int(round(airtime_ms * 1000)))))
