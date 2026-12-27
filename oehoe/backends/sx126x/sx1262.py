# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Part of the support for the oeHoe stack."""
from __future__ import annotations

import time
from typing import Callable, Optional, Protocol

from ...core.airtime import low_data_rate_optimize

RESET_STATS = 0x00
CLEAR_IRQ_STATUS = 0x02
CLEAR_DEVICE_ERRORS = 0x07
SET_DIO_IRQ_PARAMS = 0x08
WRITE_REGISTER = 0x0D
WRITE_BUFFER = 0x0E
GET_STATS = 0x10
GET_IRQ_STATUS = 0x12
GET_RX_BUFFER_STATUS = 0x13
GET_PACKET_STATUS = 0x14
GET_RSSI_INST = 0x15
GET_DEVICE_ERRORS = 0x17
READ_REGISTER = 0x1D
READ_BUFFER = 0x1E
SET_STANDBY = 0x80
SET_RX = 0x82
SET_RF_FREQUENCY = 0x86
CALIBRATE = 0x89
SET_PACKET_TYPE = 0x8A
SET_MODULATION_PARAMS = 0x8B
SET_PACKET_PARAMS = 0x8C
SET_TX_PARAMS = 0x8E
SET_BUFFER_BASE_ADDRESS = 0x8F
SET_CAD_PARAMS = 0x88
SET_RX_TX_FALLBACK_MODE = 0x93
SET_PA_CONFIG = 0x95
SET_REGULATOR_MODE = 0x96
SET_DIO3_AS_TCXO_CTRL = 0x97
CALIBRATE_IMAGE = 0x98
SET_DIO2_AS_RF_SWITCH_CTRL = 0x9D
GET_STATUS = 0xC0
SET_CAD = 0xC5
SET_TX = 0x83

TX_OPCODES = {SET_TX: "SetTx", 0xD1: "SetTxContinuousWave", 0xD2: "SetTxInfinitePreamble",
              WRITE_BUFFER: "WriteBuffer"}
TEST_SIGNAL_OPCODES = {0xD1, 0xD2}

REG_SYNC_WORD = 0x0740
REG_IQ_POLARITY = 0x0736
REG_RX_GAIN = 0x08AC
REG_TX_CLAMP = 0x08D8
REG_TX_MODULATION = 0x0889
REG_OCP = 0x08E7
OCP_140_MA = 0x38
RX_GAIN_BOOSTED = 0x96
RX_GAIN_POWER_SAVING = 0x94
RX_PREAMBLE_MIN = 16
REG_AGC_LOCK_FIX = 0x08B5
AGC_LOCK_FIX_BIT = 0x01
REG_AGC_STATE = 0x08BF
REG_AGC_CFG = 0x08A3
AGC_STEP_FIX_MASK = 0x01
GAIN_STEP_LOWEST = 1
REG_HEADER_CR = 0x0749
REG_FREQUENCY_ERROR = 0x076B
FREQUENCY_ERROR_STEP = 1 / (1 << 20)
FREQUENCY_TOLERANCE = 0.25
AGC_FIX_TRIES = 3
AGC_FIX_RETRY_S = 0.02
CALIBRATE_IMAGE_SETTLE_S = 0.05
AGC_FIX_PATHS = ("setup", "another mode", "LBT", "after TX or CAD", "after a hold", "after a stronger frame", "stuck step", "check")

IRQ_TX_DONE = 1 << 0
IRQ_RX_DONE = 1 << 1
IRQ_PREAMBLE_DETECTED = 1 << 2
IRQ_HEADER_VALID = 1 << 4
IRQ_HEADER_ERR = 1 << 5
IRQ_CRC_ERR = 1 << 6
IRQ_CAD_DONE = 1 << 7
IRQ_CAD_DETECTED = 1 << 8
IRQ_TIMEOUT = 1 << 9
IRQ_ALL = 0x03FF
IRQ_DIO1 = IRQ_RX_DONE | IRQ_HEADER_ERR | IRQ_CRC_ERR | IRQ_TIMEOUT
IRQ_MASK = IRQ_DIO1 | IRQ_PREAMBLE_DETECTED | IRQ_HEADER_VALID
IRQ_TX = IRQ_TX_DONE | IRQ_TIMEOUT
IRQ_CAD = IRQ_CAD_DONE | IRQ_CAD_DETECTED

DEVICE_ERRORS = {
    0: "RC64K_CALIB_ERR", 1: "RC13M_CALIB_ERR", 2: "PLL_CALIB_ERR", 3: "ADC_CALIB_ERR",
    4: "IMG_CALIB_ERR", 5: "XOSC_START_ERR", 6: "PLL_LOCK_ERR", 8: "PA_RAMP_ERR",
}
XOSC_START_ERR = 1 << 5

CHIP_MODES = {2: "STBY_RC", 3: "STBY_XOSC", 4: "FS", 5: "RX", 6: "TX"}
CHIP_MODE_STBY_RC = 2
CHIP_MODE_STBY_XOSC = 3
CHIP_MODE_FS = 4
CHIP_MODE_RX = 5
COMMAND_ERRORS = {3: "command time-out", 4: "command processing error", 5: "failure to execute command"}

BANDWIDTH_CODES = {7800: 0x00, 10400: 0x08, 15600: 0x01, 20800: 0x09, 31250: 0x02, 41700: 0x0A,
                   62500: 0x03, 125000: 0x04, 250000: 0x05, 500000: 0x06}
IMAGE_BANDS = (
    (430_000_000, 440_000_000, 0x6B, 0x6F),
    (470_000_000, 510_000_000, 0x75, 0x81),
    (779_000_000, 787_000_000, 0xC1, 0xC5),
    (863_000_000, 870_000_000, 0xD7, 0xDB),
    (902_000_000, 928_000_000, 0xE1, 0xE9),
)
TCXO_VOLTAGES = {1.6: 0x00, 1.7: 0x01, 1.8: 0x02, 2.2: 0x03, 2.4: 0x04, 2.7: 0x05, 3.0: 0x06, 3.3: 0x07}
FALLBACK_STDBY_XOSC = 0x30
TX_POWER_PA = 22
RAMP_200_US = 0x04
TIMEOUT_STEP_S = 15.625e-6

FREQ_STEP = 32_000_000 / (1 << 25)


class TransmitRefused(RuntimeError):
    pass


class ChipError(RuntimeError):
    pass


class Pins(Protocol):
    def busy(self) -> int: ...
    def dio1(self) -> int: ...
    def reset(self, value: int) -> None: ...
    def wait_dio1(self, timeout_s: float) -> Optional[int]: ...


def frequency_word(frequency_hz: int) -> int:
    return (int(frequency_hz) << 25) // 32_000_000


def image_band(frequency_hz: int) -> Optional[tuple[int, int]]:
    for lo, hi, f1, f2 in IMAGE_BANDS:
        if lo <= frequency_hz <= hi:
            return f1, f2
    return None


def sync_word_registers(sync_word: int) -> tuple[int, int]:
    if sync_word > 0xFF:
        return (sync_word >> 8) & 0xFF, sync_word & 0xFF
    return (sync_word & 0xF0) | 0x04, ((sync_word & 0x0F) << 4) | 0x04


def chip_mode(status: int) -> int:
    return (status >> 4) & 0x07


def command_status(status: int) -> int:
    return (status >> 1) & 0x07


def agc_gain_step(state: str) -> int:
    return int(state.split()[0], 16) >> 3


def device_error_names(errors: int) -> list[str]:
    return [name for bit, name in DEVICE_ERRORS.items() if errors & (1 << bit)]


class Sx1262:
    def __init__(self, transfer: Callable[[bytes], bytes], pins: Pins, *, tcxo_voltage: Optional[float] = 3.0,
                 tcxo_delay_ms: float = 5.0, dcdc: bool = True, busy_timeout_s: float = 0.2,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
                 tx_allowed: bool = False, agc_lock_fix: bool = False, agc_step_fix: bool = False,
                 rx_preamble: Optional[int] = None, frequency_correction: Callable[[], float] = lambda: 0) -> None:
        self._transfer = transfer
        self.pins = pins
        self.tx_allowed = bool(tx_allowed)
        self.agc_lock_fix = bool(agc_lock_fix)
        self.agc_step_fix = bool(agc_step_fix)
        self.rx_preamble = rx_preamble
        self._frequency_correction = frequency_correction
        self.correction_hz = 0
        self.agc_fix_found_clear = {path: 0 for path in AGC_FIX_PATHS}
        self.agc_fix_failed = 0
        self.agc_step_found = {path: 0 for path in AGC_FIX_PATHS}
        self.agc_step_failed = 0
        self.tcxo_voltage = tcxo_voltage
        self.tcxo_delay_ms = float(tcxo_delay_ms)
        self.dcdc = bool(dcdc)
        self.busy_timeout_s = busy_timeout_s
        self._sleep = sleep
        self._clock = clock
        self.last_status = 0


    def wait_busy(self, timeout_s: Optional[float] = None) -> None:
        deadline = self._clock() + (self.busy_timeout_s if timeout_s is None else timeout_s)
        while self.pins.busy():
            if self._clock() > deadline:
                raise ChipError("BUSY stays high")
            self._sleep(0.0002)

    def _check_tx(self, opcode: int) -> None:
        if opcode in TX_OPCODES and (opcode in TEST_SIGNAL_OPCODES or not self.tx_allowed):
            why = "a test signal is never sent" if opcode in TEST_SIGNAL_OPCODES else "this radio only receives"
            raise TransmitRefused(f"{TX_OPCODES[opcode]} (0x{opcode:02X}) is refused: {why}")

    def command(self, opcode: int, params: bytes = b"", *, busy_timeout_s: Optional[float] = None) -> int:
        self._check_tx(opcode)
        self.wait_busy(busy_timeout_s)
        reply = self._transfer(bytes([opcode]) + bytes(params))
        self.last_status = reply[1] if len(reply) > 1 else reply[0]
        return self.last_status

    def read(self, opcode: int, length: int, params: bytes = b"") -> bytes:
        self._check_tx(opcode)
        self.wait_busy()
        head = 1 + len(params)
        reply = self._transfer(bytes([opcode]) + bytes(params) + bytes(1 + length))
        self.last_status = reply[head]
        return reply[head + 1:head + 1 + length]

    def write_register(self, address: int, data: bytes) -> None:
        self.command(WRITE_REGISTER, bytes([(address >> 8) & 0xFF, address & 0xFF]) + bytes(data))

    def read_register(self, address: int, length: int = 1) -> bytes:
        return self.read(READ_REGISTER, length, bytes([(address >> 8) & 0xFF, address & 0xFF]))


    def hard_reset(self) -> None:
        self.pins.reset(0)
        self._sleep(0.001)
        self.pins.reset(1)
        self._sleep(0.005)
        self.wait_busy(0.1)

    def start(self) -> list[str]:
        self.hard_reset()
        self.command(SET_STANDBY, b"\x00")
        if self.tcxo_voltage is not None:
            code = TCXO_VOLTAGES[float(self.tcxo_voltage)]
            delay = max(1, round(self.tcxo_delay_ms * 1000 / 15.625))
            self.command(SET_DIO3_AS_TCXO_CTRL, bytes([code, (delay >> 16) & 0xFF, (delay >> 8) & 0xFF, delay & 0xFF]))
            self.command(CLEAR_DEVICE_ERRORS, b"\x00\x00")
        self.command(CALIBRATE, b"\x7F")
        self.wait_busy(0.05 + self.tcxo_delay_ms / 1000)
        errors = self.device_errors()
        self.command(CLEAR_DEVICE_ERRORS, b"\x00\x00")
        self.command(SET_REGULATOR_MODE, b"\x01" if self.dcdc else b"\x00")
        self.set_rf_switch()
        self.command(SET_PACKET_TYPE, b"\x01")
        if self.tx_allowed:
            self.command(SET_RX_TX_FALLBACK_MODE, bytes([FALLBACK_STDBY_XOSC]))
        return device_error_names(errors)

    def set_rf_switch(self) -> None:
        self.command(SET_DIO2_AS_RF_SWITCH_CTRL, b"\x01")

    def set_frequency(self, frequency: int) -> None:
        self.correction_hz = round(self._frequency_correction())
        self.command(SET_RF_FREQUENCY, frequency_word(int(frequency) + self.correction_hz).to_bytes(4, "big"))

    def set_rx_gain(self, rx_boost: bool) -> None:
        self.write_register(REG_RX_GAIN, bytes([RX_GAIN_BOOSTED if rx_boost else RX_GAIN_POWER_SAVING]))

    def _listen_for(self, preamble_length: int) -> None:
        symbols = max(preamble_length, RX_PREAMBLE_MIN) if self.rx_preamble is None else self.rx_preamble
        self.command(SET_PACKET_PARAMS, int(symbols).to_bytes(2, "big") + b"\x00\xFF\x01\x00")

    def configure(self, *, frequency: int, bandwidth: int, spreading_factor: int, coding_rate: int,
                  preamble_length: int, sync_word: int, rx_boost: bool = True, reset_stats: bool = True) -> None:
        if bandwidth not in BANDWIDTH_CODES:
            raise ValueError(f"bandwidth {bandwidth} Hz")
        if not 5 <= spreading_factor <= 12 or not 5 <= coding_rate <= 8:
            raise ValueError("spreading factor 5-12 and coding rate 5-8")
        band = image_band(frequency)
        if band is None:
            raise ValueError(f"{frequency} Hz is in no band of CalibrateImage")
        self.command(SET_STANDBY, b"\x00")
        self.command(SET_PACKET_TYPE, b"\x01")
        self.command(CALIBRATE_IMAGE, bytes(band))
        self.wait_busy(0.05)
        self.set_frequency(frequency)
        self.command(SET_BUFFER_BASE_ADDRESS, b"\x00\x00")
        ldro = 1 if low_data_rate_optimize(spreading_factor, bandwidth) else 0
        self.command(SET_MODULATION_PARAMS, bytes([spreading_factor, BANDWIDTH_CODES[bandwidth], coding_rate - 4, ldro]))
        self._listen_for(preamble_length)
        self.write_register(REG_SYNC_WORD, bytes(sync_word_registers(sync_word)))
        iq = self.read_register(REG_IQ_POLARITY)[0]
        if not iq & 0x04:
            self.write_register(REG_IQ_POLARITY, bytes([iq | 0x04]))
        self.set_rx_gain(rx_boost)
        clamp = self.read_register(REG_TX_CLAMP)[0]
        if clamp & 0x1E != 0x1E:
            self.write_register(REG_TX_CLAMP, bytes([clamp | 0x1E]))
        self.command(SET_DIO_IRQ_PARAMS, IRQ_MASK.to_bytes(2, "big") + IRQ_DIO1.to_bytes(2, "big") + b"\x00\x00\x00\x00")
        self.command(CLEAR_IRQ_STATUS, IRQ_ALL.to_bytes(2, "big"))
        if reset_stats:
            self.command(RESET_STATS, bytes(6))

    def recalibrate(self, frequency: int, *, rx_boost: bool) -> list[str]:
        band = image_band(frequency)
        if band is None:
            raise ValueError(f"{frequency} Hz is in no band of CalibrateImage")
        self.command(SET_STANDBY, b"\x00")
        self.command(CLEAR_DEVICE_ERRORS, b"\x00\x00")
        self.command(CALIBRATE, b"\x7F")
        self.wait_busy(0.05 + self.tcxo_delay_ms / 1000)
        errors = self.device_errors()
        self.command(CLEAR_DEVICE_ERRORS, b"\x00\x00")
        self.command(CALIBRATE_IMAGE, bytes(band))
        self.wait_busy(0.05)
        self._sleep(CALIBRATE_IMAGE_SETTLE_S)
        self.set_frequency(frequency)
        self.set_rf_switch()
        self.set_rx_gain(rx_boost)
        return device_error_names(errors)

    def receive(self, path: str = "setup") -> None:
        self.set_agc_lock_fix(path)
        self.set_agc_step_fix(path)
        self.command(SET_RX, b"\xFF\xFF\xFF")

    def configure_scan(self, *, frequency: int, bandwidth: int, rx_boost: bool = True) -> None:
        self.configure(frequency=frequency, bandwidth=bandwidth, spreading_factor=7, coding_rate=5, preamble_length=8,
                       sync_word=0x12, rx_boost=rx_boost, reset_stats=False)
        self.quiet()

    def scan_to(self, frequency: int) -> None:
        self.command(SET_STANDBY, b"\x01")
        self.set_frequency(frequency)
        self.command(SET_RX, b"\xFF\xFF\xFF")

    def standby(self) -> None:
        self.command(SET_STANDBY, b"\x00")

    def standby_xosc(self) -> None:
        self.command(SET_STANDBY, b"\x01")

    def quiet(self) -> None:
        self.command(SET_DIO_IRQ_PARAMS, bytes(8))
        self.command(CLEAR_IRQ_STATUS, IRQ_ALL.to_bytes(2, "big"))


    def start_tx(self, payload: bytes, *, bandwidth: int, preamble_length: int, pa_duty_cycle: int, hp_max: int,
                 timeout_s: float) -> None:
        if not self.tx_allowed:
            raise TransmitRefused("this radio only receives")
        if not 1 <= len(payload) <= 255:
            raise ValueError(f"a packet of {len(payload)} bytes")
        self.command(SET_STANDBY, b"\x01")
        modulation = self.read_register(REG_TX_MODULATION)[0]
        wanted = modulation & ~0x04 if bandwidth == 500_000 else modulation | 0x04
        if wanted != modulation:
            self.write_register(REG_TX_MODULATION, bytes([wanted]))
        clamp = self.read_register(REG_TX_CLAMP)[0]
        if clamp & 0x1E != 0x1E:
            self.write_register(REG_TX_CLAMP, bytes([clamp | 0x1E]))
        self.command(SET_PA_CONFIG, bytes([pa_duty_cycle & 0x07, hp_max & 0x07, 0x00, 0x01]))
        self.write_register(REG_OCP, bytes([OCP_140_MA]))
        self.command(SET_TX_PARAMS, bytes([TX_POWER_PA, RAMP_200_US]))
        self.command(SET_PACKET_PARAMS, int(preamble_length).to_bytes(2, "big") + bytes([0x00, len(payload), 0x01, 0x00]))
        self.command(SET_BUFFER_BASE_ADDRESS, b"\x00\x00")
        self.command(WRITE_BUFFER, b"\x00" + bytes(payload))
        self.command(SET_DIO_IRQ_PARAMS, IRQ_TX.to_bytes(2, "big") + IRQ_TX.to_bytes(2, "big") + b"\x00\x00\x00\x00")
        self.command(CLEAR_IRQ_STATUS, IRQ_ALL.to_bytes(2, "big"))
        steps = max(1, min(0xFFFFFE, int(timeout_s / TIMEOUT_STEP_S)))
        self.command(SET_TX, steps.to_bytes(3, "big"))

    def start_cad(self, *, symbol_code: int, det_peak: int, det_min: int) -> None:
        self.command(SET_STANDBY, b"\x01")
        self.command(SET_CAD_PARAMS, bytes([symbol_code & 0x07, det_peak & 0xFF, det_min & 0xFF, 0x00, 0, 0, 0]))
        self.command(SET_DIO_IRQ_PARAMS, IRQ_CAD.to_bytes(2, "big") + IRQ_CAD.to_bytes(2, "big") + b"\x00\x00\x00\x00")
        self.command(CLEAR_IRQ_STATUS, IRQ_ALL.to_bytes(2, "big"))
        self.command(SET_CAD)

    def back_to_rx(self, preamble_length: int) -> None:
        self.command(SET_STANDBY, b"\x01")
        self._listen_for(preamble_length)
        self.command(SET_DIO_IRQ_PARAMS, IRQ_MASK.to_bytes(2, "big") + IRQ_DIO1.to_bytes(2, "big") + b"\x00\x00\x00\x00")
        self.command(CLEAR_IRQ_STATUS, IRQ_ALL.to_bytes(2, "big"))
        self.receive("after TX or CAD")


    def set_agc_lock_fix(self, path: str) -> Optional[bool]:
        if not self.agc_lock_fix:
            return None
        value = self.read_register(REG_AGC_LOCK_FIX)[0]
        if value & AGC_LOCK_FIX_BIT:
            return True
        self.agc_fix_found_clear[path] = self.agc_fix_found_clear.get(path, 0) + 1
        for attempt in range(AGC_FIX_TRIES):
            if attempt:
                self._sleep(AGC_FIX_RETRY_S)
                value = self.read_register(REG_AGC_LOCK_FIX)[0]
            self.write_register(REG_AGC_LOCK_FIX, bytes([value | AGC_LOCK_FIX_BIT]))
            if self.read_register(REG_AGC_LOCK_FIX)[0] & AGC_LOCK_FIX_BIT:
                return True
        self.agc_fix_failed += 1
        return False

    def set_agc_step_fix(self, path: str) -> Optional[bool]:
        if not self.agc_step_fix:
            return None
        value = self.read_register(REG_AGC_CFG)[0]
        if not value & ~AGC_STEP_FIX_MASK & 0xFF:
            return True
        self.agc_step_found[path] = self.agc_step_found.get(path, 0) + 1
        for attempt in range(AGC_FIX_TRIES):
            if attempt:
                self._sleep(AGC_FIX_RETRY_S)
            self.write_register(REG_AGC_CFG, bytes([value & AGC_STEP_FIX_MASK]))
            if not self.read_register(REG_AGC_CFG)[0] & ~AGC_STEP_FIX_MASK & 0xFF:
                return True
        self.agc_step_failed += 1
        return False

    def agc_registers(self) -> dict[str, str]:
        fix = self.read_register(REG_AGC_LOCK_FIX)[0]
        state = self.read_register(REG_AGC_STATE, 2)
        cfg = self.read_register(REG_AGC_CFG)[0]
        return {"0x08B5": f"0x{fix:02X}", "0x08BF": f"{state[0]:02X} {state[1]:02X}", "0x08A3": f"0x{cfg:02X}"}


    def status(self) -> int:
        self.read(GET_STATUS, 0)
        return self.last_status

    def irq_status(self) -> int:
        return int.from_bytes(self.read(GET_IRQ_STATUS, 2), "big")

    def clear_irq(self, mask: int = IRQ_ALL) -> None:
        self.command(CLEAR_IRQ_STATUS, (mask & IRQ_ALL).to_bytes(2, "big"))

    def rx_buffer(self) -> bytes:
        length, start = self.read(GET_RX_BUFFER_STATUS, 2)
        if not length:
            return b""
        return self.read(READ_BUFFER, length, bytes([start]))

    def packet_status(self) -> tuple[float, float, float]:
        rssi, snr, signal = self.read(GET_PACKET_STATUS, 3)
        return -rssi / 2.0, (snr - 256 if snr > 127 else snr) / 4.0, -signal / 2.0

    def frame_header(self, bandwidth: int) -> tuple[Optional[int], float]:
        rate = (self.read_register(REG_HEADER_CR)[0] >> 4) & 0x07
        raw = int.from_bytes(self.read_register(REG_FREQUENCY_ERROR, 3), "big") & 0x0FFFFF
        if raw & 0x80000:
            raw -= 1 << 20
        return (rate + 4 if 1 <= rate <= 4 else None), -raw * bandwidth * FREQUENCY_ERROR_STEP

    def rssi_inst(self) -> float:
        return -self.read(GET_RSSI_INST, 1)[0] / 2.0

    def stats(self) -> tuple[int, int, int]:
        data = self.read(GET_STATS, 6)
        return (int.from_bytes(data[0:2], "big"), int.from_bytes(data[2:4], "big"), int.from_bytes(data[4:6], "big"))

    def device_errors(self) -> int:
        return int.from_bytes(self.read(GET_DEVICE_ERRORS, 2), "big")

    def clear_device_errors(self) -> None:
        self.command(CLEAR_DEVICE_ERRORS, b"\x00\x00")
