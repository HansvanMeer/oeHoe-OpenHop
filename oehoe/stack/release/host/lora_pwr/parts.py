# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Part of the support for the oeHoe stack."""

from __future__ import annotations

from typing import Optional

from lora_rf import lock, records
from lora_rf.board import RfBoard


def s16(v: int) -> int:
    return v - 0x10000 if v & 0x8000 else v


def read8(bus, addr: int, reg: int) -> int:
    return bus.write_read(addr, bytes([reg]), 1)[0]


def read16(bus, addr: int, reg: int) -> int:
    b = bus.write_read(addr, bytes([reg]), 2)
    return (b[0] << 8) | b[1]


class TemperatureSensor:
    TEMP, DIEID = 0x00, 0x0F
    ID = 0x7500

    def __init__(self, bus, addr: int):
        self.bus, self.addr = bus, addr

    def recognized(self) -> bool:
        return read16(self.bus, self.addr, self.DIEID) == self.ID

    def temperature(self) -> float:
        return (s16(read16(self.bus, self.addr, self.TEMP)) >> 4) * 0.0625


class RailMonitor:
    ADDRESS = 0x42
    CONFIG = 0x00
    CONFIG_RESET = 0x7127
    CONFIG_SERVICE = 0x7527
    MANUFACTURER, DIE = 0xFE, 0xFF
    RAILS = ("15V", "5V_PI", "5V_RF")
    SHUNT_OHM = 0.005
    SHUNT_LSB_V = 40e-6
    BUS_LSB_V = 0.008
    FILTER_OHM = 10.0
    INPUT_OHM = 670e3

    def __init__(self, bus, addr: int = ADDRESS):
        self.bus, self.addr = bus, addr

    def recognized(self) -> bool:
        return (read16(self.bus, self.addr, self.MANUFACTURER) == 0x5449
                and read16(self.bus, self.addr, self.DIE) == 0x3220)

    def configure(self, only_after_reset: bool = False) -> bool:
        now = read16(self.bus, self.addr, self.CONFIG)
        if now == self.CONFIG_SERVICE or (only_after_reset and now != self.CONFIG_RESET):
            return False
        self.bus.write(self.addr, bytes([self.CONFIG, self.CONFIG_SERVICE >> 8, self.CONFIG_SERVICE & 0xFF]))
        return True

    def rail(self, i: int) -> tuple:
        shunt = s16(read16(self.bus, self.addr, 0x01 + 2 * i)) >> 3
        bus = s16(read16(self.bus, self.addr, 0x02 + 2 * i)) >> 3
        v = bus * self.BUS_LSB_V
        current = shunt * self.SHUNT_LSB_V / self.SHUNT_OHM - v * self.FILTER_OHM / self.INPUT_OHM / self.SHUNT_OHM
        return round(v, 3), round(current, 3)


class PinExpander:
    ADDRESS = 0x24
    IN0, IN1, OUT0, OUT1, POL0, POL1, DIR0, DIR1 = range(8)
    RF_EN, RF_FAULT, PG_5V = 0x01, 0x02, 0x04
    LED_EN = 0x80

    def __init__(self, bus, addr: int = ADDRESS):
        self.bus, self.addr = bus, addr

    def inputs(self) -> int:
        return read8(self.bus, self.addr, self.IN1)

    @classmethod
    def rf_fault(cls, port1: int) -> bool:
        return not port1 & cls.RF_FAULT

    @classmethod
    def pg_5v(cls, port1: int) -> bool:
        return bool(port1 & cls.PG_5V)

    @classmethod
    def rf_en(cls, port1: int) -> bool:
        return bool(port1 & cls.RF_EN)

    def set_rf_en(self, on: bool) -> None:
        out = read8(self.bus, self.addr, self.OUT1)
        out = out | self.RF_EN if on else out & ~self.RF_EN & 0xFF
        self.bus.write(self.addr, bytes([self.OUT1, out]))
        direction = read8(self.bus, self.addr, self.DIR1)
        if direction & self.RF_EN:
            self.bus.write(self.addr, bytes([self.DIR1, direction & ~self.RF_EN & 0xFF]))


class ChargerInput:
    ADDRESSES = (0x08, 0x04)
    PD_STATUS0, PD_STATUS1 = 0x00, 0x01
    VOLTAGE = {1: 5.0, 2: 9.0, 3: 12.0, 4: 15.0, 5: 18.0, 6: 20.0}
    CURRENT = (0.5, 0.7, 1.0, 1.25, 1.5, 1.75, 2.0, 2.25, 2.5, 2.75, 3.0, 3.25, 3.5, 4.0, 4.5, 5.0)
    CURRENT_5V = {1: 1.5, 2: 2.4, 3: 3.0}

    def __init__(self, bus, addr: Optional[int] = None):
        self.bus, self.addr = bus, addr

    def _read(self, reg: int) -> int:
        if self.addr is not None:
            return read8(self.bus, self.addr, reg)
        error = None
        for a in self.ADDRESSES:
            try:
                v = read8(self.bus, a, reg)
            except OSError as e:
                error = e
                continue
            self.addr = a
            return v
        raise error

    def contract(self) -> dict:
        s0 = self._read(self.PD_STATUS0)
        s1 = self._read(self.PD_STATUS1)
        connected = bool(s1 & 0x40)
        code = s0 >> 4
        if code in self.VOLTAGE:
            return {"connected": connected, "pd": True, "voltage_v": self.VOLTAGE[code],
                    "current_a": self.CURRENT[s0 & 0x0F]}
        return {"connected": connected, "pd": False, "voltage_v": 5.0 if s1 & 0x04 else None,
                "current_a": self.CURRENT_5V.get(s1 & 0x03)}


NO_ANSWER = "the controller on 0x56 does not answer"


class TxAmplifierTemp:
    MAX_AGE_MS = 5000
    QUIET_MS = 100

    def __init__(self, bus, lock_shared, marker=None):
        self.board = RfBoard(bus)
        self.lock_shared = lock_shared
        self.marker = marker
        self.rec = records.RECORDS[0x03]
        self.now = records.BY_NAME["NOW"]

    def _read(self, rec) -> tuple:
        with self.lock_shared() as free:
            if not free:
                return None, "the lock on the bus is taken (an update of the controller?) or cannot be opened"
            there = lock.marker_state(self.marker) if self.marker is not None else None
            if there:
                return None, (f"the update or the bootloader command is not finished ({there}): 0x56 not addressed, "
                              f"because the bootloader may run there. Back to the firmware: {lock.RECOVER}, or run the "
                              "update again")
            data = self.board.read_once(rec.id)
        if data is None:
            return None, NO_ANSWER
        return data, ""

    def read(self) -> tuple:
        data, why = self._read(self.rec)
        if data is None:
            return None, why
        raw = records.decode(self.rec, data)
        age = records.value(self.rec.field("age_ms"), raw["age_ms"])
        temp = records.value(self.rec.field("tx_amplifier_temp_c"), raw["tx_amplifier_temp_c"])
        if temp is None:
            return None, "no valid reading"
        if age is None or age > self.MAX_AGE_MS:
            return None, f"the reading is too old ({age} ms)"
        return float(temp), ""

    def radio_quiet(self) -> tuple:
        data, why = self._read(self.now)
        if data is None:
            if why == NO_ANSWER:
                why = "no answer on record NOW (off, or firmware with protocol 1.7 or older)"
            return None, why
        raw = records.decode(self.now, data)
        bits = raw["tx_now"] & 0x03
        if bits:
            return False, {0x01: "radio A transmits", 0x02: "radio B transmits"}.get(bits, "radios A and B transmit")
        since = records.value(self.now.field("tx_since_ms"), raw["tx_since_ms"])
        if since is not None and since < self.QUIET_MS:
            return False, f"a packet has just ended ({since} ms ago)"
        return True, ""
