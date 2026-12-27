# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Part of the support for the oeHoe stack."""

from __future__ import annotations

import time
from dataclasses import dataclass

from . import protocol as p
from .records import RESULTS

REC_IDENTITY, REC_UID, REC_STATUS, REC_BOARD = 0x00, 0x01, 0x02, 0x05
REC_TX_SETTINGS, REC_RX_SETTINGS, REC_LEDS, REC_HOST, REC_NOTIFICATIONS, REC_OTP_LABEL, REC_COMMAND = (
    0x10, 0x11, 0x12, 0x13, 0x15, 0x16, 0x7F)

SETTINGS_RECORDS = (REC_TX_SETTINGS, REC_RX_SETTINGS, REC_LEDS, REC_NOTIFICATIONS)

CMD_SAVE, CMD_RESTART, CMD_BOOTLOADER = 0x01, 0x03, 0x06
CMD_CALIBRATION_ON, CMD_CALIBRATION_OFF = 0x04, 0x05
CMD_ANTENNA_CHECKED = 0x07
STATE_CALIBRATION = 3
BOOTLOADER_ARG = (0xB0, 0x0B)
HOST_OWN_SOFTWARE = 0xFE
HOST_OPENHOP = 2

CAP_TX_ENABLED = 1 << 3
CAP_WDT_TEST = 1 << 4
FAULT_SETTINGS = 1 << 6
FLAG_FROM_FLASH = 1 << 6
FLAG_BUSY_SAVING = 1 << 7

OTP_AREA = 0x1FFF7000
OTP_SIZE = 1024
LABEL_SIZE = 32


class BoardError(Exception):
    pass


class Refused(BoardError):
    pass


@dataclass
class Identity:
    proto: tuple
    board_kind: int
    board_rev_code: int
    fw: tuple
    build: int
    capabilities: int


@dataclass
class Status:
    alive_counter: int
    state: int
    faults_now: int
    faults_latched: int
    events: int
    flags: int
    last_write_result: int
    pec_error_count: int
    refused_write_count: int
    save_count: int
    uptime_s: int = 0

    @property
    def from_flash(self) -> bool:
        return bool(self.flags & FLAG_FROM_FLASH)

    @property
    def busy_saving(self) -> bool:
        return bool(self.flags & FLAG_BUSY_SAVING)


@dataclass
class BoardInfo:
    board_kind: int
    board_rev_code: int
    rev: tuple
    radios: int
    id_pin: int
    flags: int
    name: str


@dataclass
class OtpLabel:
    board_kind: int
    board_rev_code: int
    rev: tuple
    radios: int
    name: str


@dataclass(frozen=True)
class Variant:
    name: str
    long_name: str
    kind: int
    rev_code: int
    rev: tuple
    radios: int
    tx_amplifiers: int


VARIANTS = {v.name: v for v in (
    Variant("rf-dual-v1.4a", "lora-pcbs RF dual v1.4a", kind=1, rev_code=1, rev=(1, 4, "a"), radios=2, tx_amplifiers=1),
)}


def build_label(v: Variant) -> bytes:
    name = v.name.encode("ascii")
    if len(name) > 16:
        raise ValueError(f"{v.name}: the name on the label is at most 16 characters")
    b = bytearray(LABEL_SIZE)
    b[0:4] = b"LFOT"
    b[4:12] = bytes([1, v.kind, v.rev_code, v.rev[0], v.rev[1], ord(v.rev[2]) if v.rev[2] else 0, v.radios,
                     v.tx_amplifiers])
    b[12:12 + len(name)] = name
    b[31] = p.crc8(bytes(b[:31]))
    return bytes(b)


def parse_label(b: bytes):
    b = bytes(b)
    if len(b) != LABEL_SIZE or b[0:4] != b"LFOT" or b[4] != 1 or p.crc8(b[:31]) != b[31]:
        return None
    return OtpLabel(board_kind=b[5], board_rev_code=b[6], rev=(b[7], b[8], chr(b[9]) if b[9] else ""), radios=b[10],
                    name=b[12:28].split(b"\0")[0].decode("ascii", "replace"))


def find_active_label(area: bytes):
    best = None
    for i in range(0, len(area) - LABEL_SIZE + 1, LABEL_SIZE):
        label = parse_label(area[i:i + LABEL_SIZE])
        if label is not None:
            best = label
    return best


def _u16(b: bytes, i: int) -> int:
    return b[i] | (b[i + 1] << 8)


class RfBoard:
    def __init__(self, bus, addr: int = p.I2C_ADDR, retries: int = 5, delay: float = 0.02, sleep=time.sleep):
        self.bus = bus
        self.addr = addr
        self.retries = retries
        self.delay = delay
        self.sleep = sleep
        self._host_seq = 0

    def _again(self, action):
        last = None
        for _ in range(self.retries):
            try:
                return action()
            except (OSError, p.ProtocolError) as e:
                last = e
                self.sleep(self.delay)
        raise BoardError(f"no valid answer from 0x{self.addr:02X}: {last}")

    def read(self, record_id: int) -> bytes:
        n = p.record_length(record_id) + 1
        return self._again(lambda: p.check_read(record_id, self.bus.write_read(self.addr, bytes([record_id]), n)))

    def write(self, record_id: int, payload: bytes) -> None:
        self.write_frame(p.build_write(record_id, payload))

    def write_frame(self, frame: bytes) -> None:
        frame = bytes(frame)
        self._again(lambda: self.bus.write(self.addr, frame))

    def write_once(self, frame: bytes) -> bool:
        try:
            self.bus.write(self.addr, bytes(frame))
        except OSError:
            return False
        return True

    def read_once(self, record_id: int):
        n = p.record_length(record_id) + 1
        try:
            return p.check_read(record_id, self.bus.write_read(self.addr, bytes([record_id]), n))
        except (OSError, p.ProtocolError):
            return None

    def answers(self) -> bool:
        d = self.read_once(REC_IDENTITY)
        return d is not None and d[0:2] == b"LF"

    def identity(self) -> Identity:
        d = self.read(REC_IDENTITY)
        if d[0:2] != b"LF":
            raise BoardError("IDENTITY without the magic LF")
        return Identity(proto=(d[2], d[3]), board_kind=d[4], board_rev_code=d[5], fw=(d[6], d[7], d[8]),
                        build=int.from_bytes(d[10:14], "little"), capabilities=_u16(d, 14))

    def uid(self) -> bytes:
        return self.read(REC_UID)

    def status(self) -> Status:
        d = self.read(REC_STATUS)
        return Status(alive_counter=_u16(d, 0), state=d[7], faults_now=_u16(d, 8), faults_latched=_u16(d, 10),
                      events=_u16(d, 12), flags=d[14], last_write_result=d[15], pec_error_count=_u16(d, 16),
                      refused_write_count=_u16(d, 18), save_count=_u16(d, 22),
                      uptime_s=int.from_bytes(d[2:6], "little"))

    def board_info(self) -> BoardInfo:
        d = self.read(REC_BOARD)
        return BoardInfo(board_kind=d[0], board_rev_code=d[1], rev=(d[2], d[3], chr(d[4]) if d[4] else ""), radios=d[5],
                         id_pin=d[7], flags=d[8], name=d[9:32].split(b"\0")[0].decode("ascii", "replace"))

    def otp_label(self):
        return parse_label(self.read(REC_OTP_LABEL))

    def settings(self) -> dict:
        return {r: self.read(r) for r in SETTINGS_RECORDS}

    def write_checked(self, record_id: int, payload: bytes, on_write=None) -> int:
        before = self.status()
        if on_write is not None:
            on_write()
        self.write(record_id, payload)
        after = self.status()
        if (after.refused_write_count != before.refused_write_count or
                after.pec_error_count != before.pec_error_count):
            raise Refused(f"record 0x{record_id:02X} refused (key, length or PEC)")
        if after.last_write_result not in (0, 1):
            raise BoardError(f"record 0x{record_id:02X}: result {after.last_write_result} "
                             f"({RESULTS.get(after.last_write_result, '?')})")
        return after.last_write_result

    def host_alive(self, timeout_s: int = 0, noise_a_dbm10: int | None = None, noise_b_dbm10: int | None = None,
                   kind: int = HOST_OWN_SOFTWARE) -> None:
        self._host_seq = (self._host_seq + 1) & 0xFF

        def s16(v):
            return (0x8000 if v is None else int(v) & 0xFFFF).to_bytes(2, "little")
        self.write(REC_HOST, bytes([kind, self._host_seq]) + s16(noise_a_dbm10) + s16(noise_b_dbm10) +
                   bytes([timeout_s, 0]))

    def command(self, code: int, arg: int = 0, arg2: int = 0) -> None:
        self.write(REC_COMMAND, bytes([code, arg, arg2, 0]))

    def command_once(self, code: int, arg: int = 0, arg2: int = 0) -> bool:
        return self.write_once(p.build_write(REC_COMMAND, bytes([code, arg, arg2, 0])))

    def last_command(self) -> tuple:
        d = self.read(REC_COMMAND)
        return d[0], d[1], d[2], d[3]
