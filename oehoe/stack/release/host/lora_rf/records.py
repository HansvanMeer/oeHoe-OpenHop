# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Part of the support for the oeHoe stack."""

from __future__ import annotations

from dataclasses import dataclass

from . import protocol as p

U8, S8, U16, S16, U32, CHAR, TEXT, RAW = "u8", "s8", "u16", "s16", "u32", "char", "text", "raw"
_SIZE = {U8: 1, S8: 1, U16: 2, S16: 2, U32: 4, CHAR: 1}
_RANGE = {U8: (0, 0xFF), S8: (-0x80, 0x7F), U16: (0, 0xFFFF), S16: (-0x8000, 0x7FFF), U32: (0, 0xFFFFFFFF)}

NONE_U16, NONE_S16, NONE_U8 = 0x8000, -0x8000, 0xFF

RESET_CAUSE = {0: "power on", 1: "NRST pin", 2: "software", 3: "watchdog", 4: "option bytes", 5: "low power"}
STATE = {0: "starting", 1: "normal", 2: "fault, transmitter off", 3: "calibration mode", 4: "default settings (flash "
                                                                                            "not valid)"}
FAULTS = {0: "transmit amplifier too hot", 1: "transmitted too long", 2: "antenna", 3: "receiver overloaded",
          4: "interference or oscillation", 5: "supply", 6: "settings not valid", 7: "calibration not valid",
          8: "temperature reading not valid", 9: "board does not match the firmware"}
EVENTS = {0: "settings changed", 1: "settings saved", 2: "receive attenuator changed", 3: "host gone", 4: "host back",
          5: "watchdog reset seen", 6: "OTP label written"}
STATUS_FLAGS = {0: "transmit amplifier on", 1: "RF_FAULT", 2: "RF_INT", 3: "host present", 4: "TX path calibrated",
                5: "receiver calibrated", 6: "settings from flash", 7: "saving"}
CAPABILITIES = {0: "TX power control", 1: "RX attenuator control", 2: "calibration record",
                3: "transmitting allowed", 4: "watchdog test build, never ship"}
BOARD_KIND = {1: "RF with two radios", 2: "RF with one radio", 3: "RF with four radios"}
REV_CODE = {1: "v1.4a"}
TX_STATE = {0: "allowed", 1: "limited by heat", 2: "blocked: fault", 3: "blocked: calibration mode",
            4: "blocked: the transmit amplifier is off in this firmware"}
RX_FLAGS = {0: "receiver overloaded", 1: "interference or oscillation", 2: "measured with the LEDs off",
            3: "receive amplifiers on",
            4: "the receive attenuator differs from the wanted setting or is unknown"}
ID_PIN = {0: "open", 1: "to GND", 2: "to 3.3 V", 3: "impossible"}
ID_FLAGS = {0: "id pin matches", 1: "OTP label present", 2: "label matches the firmware"}
TX_NOW = {0: "radio A", 1: "radio B"}
TX_MODE = {0: "fixed attenuation", 1: "set to the requested power"}
ANTENNA_ACTION = {0: "report only", 1: "reduce power"}
RX_MODE = {0: "off (0 dB)", 1: "fixed", 2: "automatic", 3: "advice only"}
PROFILE = {0: "progressive (sensitive)", 1: "normal", 2: "conservative (robust)"}
OFF_ON = {0: "off", 1: "on"}
LEDS_MODE = {0: "off", 1: "on", 2: "warnings and faults only",
             3: "while transmitting, and warnings and faults"}
HOST_KIND = {1: "Pi with meshtasticd", 2: "Pi with openHop", 3: "ESP32 with Meshtastic", 4: "ESP32 with MeshCore",
             0xFE: "own software", 0xFF: "unknown"}
COMMANDS = {0: "none yet", 1: "save settings", 2: "default settings", 3: "restart", 4: "calibration mode on",
            5: "calibration mode off", 6: "to the bootloader", 7: "the antenna has been looked at"}
FULL_POWER_STATE = {0: "not available", 1: "off", 2: "checking", 3: "on", 4: "held back", 5: "blocked"}
FULL_POWER_REASON = {0: "none", 1: "no record FULL_POWER",
                     2: "the fast antenna guard has not been tested on this board",
                     3: "the fast antenna guard cut a packet", 4: "too much reflection",
                     5: "the detector for reflected reads its lower end", 6: "forward is off",
                     7: "the level at the transmit amplifier is not as it was",
                     8: "a fault kept the transmit amplifier off"}
FULL_POWER_FLAGS = {0: "the fast antenna guard runs at every setting",
                    1: "the fast antenna guard runs in the next packet"}
FULL_POWER_METHOD = {1: "the curve of the transmit amplifier", 2: "a power meter"}
RESULTS = {0: "done", 1: "clipped", 2: "unknown record", 3: "read only", 4: "wrong length", 5: "wrong check value",
           6: "wrong or missing key", 7: "not in this state", 8: "unknown command", 9: "not valid",
           10: "failed afterwards"}


class RecordError(ValueError):
    pass


@dataclass(frozen=True)
class Field:
    name: str
    offset: int
    kind: str
    label: str
    scale: float = 1
    unit: str = ""
    none: int | None = None
    choices: dict | None = None
    bits: dict | None = None
    size: int = 0
    writable: bool = False
    hint: str = ""
    hex: bool = False
    zero: str = ""

    @property
    def length(self) -> int:
        return self.size if self.kind in (TEXT, RAW) else _SIZE[self.kind]

    @property
    def decimals(self) -> int:
        return {1: 0, 0.1: 1, 0.5: 1, 0.01: 2}[self.scale]


@dataclass(frozen=True)
class Record:
    id: int
    name: str
    title: str
    fields: tuple

    @property
    def length(self) -> int:
        return p.RECORDS[self.id][1]

    @property
    def access(self) -> int:
        return p.RECORDS[self.id][2]

    @property
    def readable(self) -> bool:
        return self.access != p.WRITE_ONLY

    def field(self, name: str) -> Field:
        for f in self.fields:
            if f.name == name:
                return f
        raise RecordError(f"{self.name} has no field {name!r}; it has: {', '.join(f.name for f in self.fields)}")


def _f(name, offset, kind, label, **kw) -> Field:
    return Field(name, offset, kind, label, **kw)


def _w(name, offset, kind, label, **kw) -> Field:
    return Field(name, offset, kind, label, writable=True, **kw)


_RECORDS = (
    Record(0x00, "IDENTITY", "what is running", (
        _f("magic", 0, TEXT, "mark of the firmware", size=2),
        _f("protocol_major", 2, U8, "version of the protocol, major number"),
        _f("protocol_minor", 3, U8, "version of the protocol, minor number"),
        _f("board_kind", 4, U8, "kind of board", choices=BOARD_KIND),
        _f("board_rev_code", 5, U8, "revision code of the board", choices=REV_CODE),
        _f("fw_major", 6, U8, "version of the firmware, major number"),
        _f("fw_minor", 7, U8, "version of the firmware, minor number"),
        _f("fw_patch", 8, U8, "version of the firmware, patch number"),
        _f("build", 10, U32, "build: the first four bytes of the git commit", hex=True),
        _f("capabilities", 14, U16, "capabilities", bits=CAPABILITIES),
    )),
    Record(0x01, "UID", "unique number of the controller", (
        _f("uid", 0, RAW, "unique number of the controller (96 bits)", size=12),
    )),
    Record(0x02, "STATUS", "state, faults and counters", (
        _f("alive_counter", 0, U16, "alive counter: +1 every 100 ms"),
        _f("uptime_s", 2, U32, "time since the start", unit="s"),
        _f("reset_cause", 6, U8, "cause of the last reset", bits=RESET_CAUSE),
        _f("state", 7, U8, "state", choices=STATE),
        _f("faults_now", 8, U16, "faults now", bits=FAULTS),
        _f("faults_latched", 10, U16, "faults raised since the last acknowledge", bits=FAULTS),
        _f("events", 12, U16, "events since the last acknowledge", bits=EVENTS),
        _f("flags", 14, U8, "flags", bits=STATUS_FLAGS),
        _f("last_write_result", 15, U8, "result of the last valid write", choices=RESULTS),
        _f("pec_error_count", 16, U16, "writes with a wrong check value"),
        _f("refused_write_count", 18, U16, "other refused writes (unknown, read only, length, key)"),
        _f("bus_error_count", 20, U16, "bus errors and timeouts"),
        _f("save_count", 22, U16, "number of saves in flash"),
    )),
    Record(0x03, "MEASUREMENTS", "TX path and general", (
        _f("age_ms", 0, U16, "age of the measurements (temperature and supply)", unit="ms", none=NONE_U16),
        _f("tx_amplifier_temp_c", 2, S16, "temperature at the transmit amplifier", scale=0.1, unit="°C", none=NONE_S16),
        _f("supply_mv", 4, U16, "supply of the controller", unit="mV", none=NONE_U16),
        _f("forward_dbm", 6, S16, "forward power at the SMA, last packet", scale=0.1, unit="dBm", none=NONE_S16),
        _f("reflected_dbm", 8, S16, "reflected power at the SMA, last packet", scale=0.1, unit="dBm", none=NONE_S16),
        _f("reflection_db", 10, S16, "reflected minus forward, last packet", scale=0.1, unit="dB", none=NONE_S16),
        _f("tx_amplifier_level_mv", 12, U16, "level at the transmit amplifier, last packet", unit="mV", none=NONE_U16),
        _f("tx_attenuation_db", 14, U8, "setting of the transmit attenuator for the next packet", scale=0.5, unit="dB"),
        _f("tx_state", 15, U8, "transmitting now", choices=TX_STATE),
        _f("max_packet_s", 16, U16, "the longest packet that may start now", scale=0.1, unit="s"),
        _f("airtime_allowed_pct", 18, U16, "airtime that is still allowed now, per hour", scale=0.01, unit="%"),
        _f("airtime_a_pct", 20, U16, "airtime of radio A in the last hour", scale=0.01, unit="%"),
        _f("airtime_b_pct", 22, U16, "airtime of radio B in the last hour", scale=0.01, unit="%"),
        _f("last_packet_s", 24, U16, "duration of the last packet", scale=0.1, unit="s"),
    )),
    Record(0x04, "RX_LEVELS", "levels at the receiver", (
        _f("age_ms", 0, U16, "age of the measurements", unit="ms", none=NONE_U16),
        _f("wide_band_dbm", 2, S16, "level, wide band, at the antenna", scale=0.1, unit="dBm", none=NONE_S16),
        _f("in_band_dbm", 4, S16, "level, in band, at the antenna", scale=0.1, unit="dBm", none=NONE_S16),
        _f("rx_attenuation_db", 6, U8, "setting of the receive attenuator", scale=0.5, unit="dB", none=NONE_U8),
        _f("rx_attenuation_advice_db", 7, U8, "advice for the receive attenuator", scale=0.5, unit="dB"),
        _f("noise_figure_db", 8, U16, "noise figure at this setting (model)", scale=0.1, unit="dB", none=NONE_U16),
        _f("iip3_dbm", 10, S16, "IIP3 at this setting (model)", scale=0.1, unit="dBm", none=NONE_S16),
        _f("flags", 12, U8, "flags", bits=RX_FLAGS),
    )),
    Record(0x05, "BOARD", "which board the firmware was built for", (
        _f("kind", 0, U8, "kind of board", choices=BOARD_KIND),
        _f("rev_code", 1, U8, "revision code", choices=REV_CODE),
        _f("rev_major", 2, U8, "revision of the board, major number"),
        _f("rev_minor", 3, U8, "revision of the board, minor number"),
        _f("rev_letter", 4, CHAR, "revision of the board, letter"),
        _f("radio_count", 5, U8, "number of radios"),
        _f("tx_amplifier_count", 6, U8, "number of transmit amplifiers"),
        _f("id_pin", 7, U8, "id pin, measured", choices=ID_PIN),
        _f("id_flags", 8, U8, "identification", bits=ID_FLAGS),
        _f("name", 9, TEXT, "name of the board", size=23),
    )),
    Record(0x06, "COUNTERS", "what the controller counts since the start (protocol 1.7)", (
        _f("packets_a", 0, U16, "packets of radio A, wraps"),
        _f("packets_b", 2, U16, "packets of radio B, wraps"),
        _f("rx_attenuation_changes", 4, U8, "new settings in the receive attenuator, wraps"),
        _f("since_rx_attenuation_change_ms", 6, U16, "time since the last new setting in the receive attenuator",
           unit="ms", none=NONE_U16),
    )),
    Record(0x07, "NOW", "what happens now (protocol 1.8)", (
        _f("tx_now", 0, U8, "transmits now", bits=TX_NOW),
        _f("tx_since_ms", 2, U16, "time since tx_now changed (no value: never yet, or longer than 32.8 s)", unit="ms",
           none=NONE_U16),
        _f("controller_temp_c", 4, S16, "temperature of the controller (the sensor in the chip)", scale=0.1, unit="°C",
           none=NONE_S16),
    )),
    Record(0x08, "PEAKS", "the extremes of the last 2 to 4 s (protocol 1.8)", (
        _f("window_ms", 0, U16, "the time that the peaks cover", unit="ms"),
        _f("wide_band_max_dbm", 2, S16, "highest level, wide band, at the antenna", scale=0.1, unit="dBm",
           none=NONE_S16),
        _f("in_band_max_dbm", 4, S16, "highest level, in band, at the antenna", scale=0.1, unit="dBm",
           none=NONE_S16),
        _f("supply_min_mv", 6, U16, "lowest supply of the controller", unit="mV", none=NONE_U16),
        _f("tx_amplifier_temp_max_c", 8, S16, "highest temperature at the transmit amplifier", scale=0.1, unit="°C",
           none=NONE_S16),
        _f("forward_max_dbm", 10, S16, "highest forward power at the SMA, per packet", scale=0.1, unit="dBm",
           none=NONE_S16),
        _f("reflection_max_db", 12, S16, "highest reflected minus forward, per packet", scale=0.1, unit="dB",
           none=NONE_S16),
    )),
    Record(0x09, "FULL_POWER_STATE", "transmit attenuator below 10 dB, and the fast antenna guard (protocol 1.10)", (
        _f("state", 0, U8, "full power", choices=FULL_POWER_STATE),
        _f("reason", 1, U8, "why not, or why less", choices=FULL_POWER_REASON),
        _f("tx_attenuation_min_db", 2, U8, "lowest setting of the transmit attenuator for the next packet (mode 0)",
           scale=0.5, unit="dB"),
        _f("guard_cuts", 3, U8, "packets cut by the fast antenna guard, since the antenna was looked at"),
        _f("guard_cuts_total", 4, U16, "packets cut by the fast antenna guard since the start (wraps)"),
        _f("last_cut_ms", 6, U16, "last cut: time from the start of the packet until the transmit amplifier was off, "
                                  "at most",
           scale=0.1, unit="ms", none=NONE_U16),
        _f("last_cut_forward_dbm", 8, S16, "last cut: forward power at the SMA", scale=0.1, unit="dBm", none=NONE_S16),
        _f("last_cut_reflection_db", 10, S16, "last cut: reflected minus forward", scale=0.1, unit="dB", none=NONE_S16),
        _f("last_cut_tx_attenuation_db", 12, U8, "last cut: setting of the transmit attenuator", scale=0.5, unit="dB",
           none=NONE_U8),
        _f("flags", 13, U8, "flags", bits=FULL_POWER_FLAGS),
        _f("forward_limit_dbm", 14, S16, "the most that forward may read now (mode 0)", scale=0.1, unit="dBm",
           none=NONE_S16),
    )),
    Record(0x10, "TX_SETTINGS", "settings of the TX path (writing needs the key)", (
        _w("mode", 0, U8, "mode", choices=TX_MODE, hint="default 0"),
        _w("tx_attenuation_fixed_db", 1, U8, "fixed setting of the transmit attenuator", scale=0.5, unit="dB",
           hint="10 to 31.5 dB (protocol 1.9; before that from 12 dB), or from the lowest setting in FULL_POWER; less "
                "becomes the lowest setting; default 31.5 dB (firmware 0.4.1; 0.4.0 the lowest setting)"),
        _w("power_sma_dbm", 2, S16, "requested power at the SMA (with mode 1)", scale=0.1, unit="dBm",
           hint="0 to 30.0 dBm; the firmware never goes above the technical limit (+30.0 dBm at the SMA since "
                "protocol 1.9; before that +28.9 dBm)"),
        _w("max_packet_s", 4, U16, "longest packet", scale=0.1, unit="s", hint="0 to 30.0 s; 0 = 30.0 s",
           zero="30.0 s"),
        _w("antenna_action", 6, U8, "antenna guard", choices=ANTENNA_ACTION, hint="default 1"),
        _w("antenna_limit_db", 7, S8, "threshold of reflected minus forward", unit="dB",
           hint="-30 to 0 dB; default -6 dB"),
        _w("temp_warn_c", 8, S16, "temperature: warn", scale=0.1, unit="°C", hint="30.0 to 75.0 °C; default 75.0"),
        _w("temp_reduce_c", 10, S16, "temperature: reduce", scale=0.1, unit="°C",
           hint="30.0 to 80.0 °C; default 80.0"),
        _w("temp_off_c", 12, S16, "temperature: transmitter off", scale=0.1, unit="°C", hint="30.0 to 80.0 °C; default "
                                                                                             "80.0"),
    )),
    Record(0x11, "RX_SETTINGS", "settings of the receiver", (
        _w("mode", 0, U8, "mode", choices=RX_MODE, hint="default 2"),
        _w("rx_attenuation_fixed_db", 1, U8, "fixed setting of the receive attenuator (with mode 1)", scale=0.5,
           unit="dB", hint="0 to 31.5 dB"),
        _w("profile", 2, U8, "profile", choices=PROFILE, hint="default 1"),
        _w("margin_db", 3, U8, "margin", scale=0.5, unit="dB", hint="0 to 20 dB; default 6 dB"),
        _w("max_attenuation_db", 4, U8, "highest attenuation", scale=0.5, unit="dB",
           hint="0 to 31.5 dB; default 31.5"),
        _w("response_time_s", 5, U8, "response time", unit="s", hint="1 to 255 s; default 10 s"),
        _w("hysteresis_db", 6, U8, "hysteresis", scale=0.5, unit="dB", hint="0 to 10 dB; default 2 dB"),
        _w("rx_amplifiers", 7, U8, "receive amplifiers", choices=OFF_ON, hint="default 1"),
    )),
    Record(0x12, "LEDS", "status LEDs", (
        _w("mode", 0, U8, "mode", choices=LEDS_MODE, hint="default 1"),
        _w("brightness", 1, U8, "brightness", hint="0 to 255; default 64"),
    )),
    Record(0x13, "HOST", "the host is alive", (
        _w("kind", 0, U8, "kind of host", choices=HOST_KIND),
        _w("sequence", 1, U8, "sequence number"),
        _w("noise_a_dbm", 2, S16, "noise floor of radio A", scale=0.1, unit="dBm", none=NONE_S16,
           hint="'none' = unknown"),
        _w("noise_b_dbm", 4, S16, "noise floor of radio B", scale=0.1, unit="dBm", none=NONE_S16,
           hint="'none' = unknown"),
        _w("timeout_s", 6, U8, "timeout", unit="s", hint="1 to 255 s; 0 = 10 s", zero="10 s"),
    )),
    Record(0x14, "ACKNOWLEDGE", "clear faults and events (write only)", (
        _w("faults", 0, U16, "which latched faults to clear", bits=FAULTS),
        _w("events", 2, U16, "which events to clear", bits=EVENTS),
    )),
    Record(0x15, "NOTIFICATIONS", "which events RF_INT reports", (
        _w("events", 0, U16, "events that also pull RF_INT low", bits=EVENTS,
           hint="only bits 0 to 6; default 0"),
    )),
    Record(0x16, "OTP_LABEL", "the OTP label (written with the action otp-label)", (
        _f("magic", 0, TEXT, "mark", size=4),
        _f("layout", 4, U8, "layout"),
        _f("kind", 5, U8, "kind of board", choices=BOARD_KIND),
        _f("rev_code", 6, U8, "revision code", choices=REV_CODE),
        _f("rev_major", 7, U8, "revision of the board, major number"),
        _f("rev_minor", 8, U8, "revision of the board, minor number"),
        _f("rev_letter", 9, CHAR, "revision of the board, letter"),
        _f("radio_count", 10, U8, "number of radios"),
        _f("tx_amplifier_count", 11, U8, "number of transmit amplifiers"),
        _f("name", 12, TEXT, "name", size=16),
        _f("crc", 31, U8, "CRC-8 over bytes 0 to 30", hex=True),
    )),
    Record(0x22, "FULL_POWER", "the lowest setting of the transmit attenuator of this board, for full power (protocol "
                               "1.10)", (
        _f("layout", 0, U8, "layout (0: no record)"),
        _f("method", 1, U8, "how the setting was found", choices=FULL_POWER_METHOD),
        _f("tx_attenuation_min_db", 2, U8, "lowest setting of the transmit attenuator", scale=0.5, unit="dB"),
        _f("power_sma_dbm", 4, S16, "power at the SMA at that setting", scale=0.1, unit="dBm"),
        _f("forward_20db_dbm", 6, S16, "forward with the transmit attenuator at 20 dB", scale=0.1, unit="dBm"),
        _f("forward_15db_dbm", 8, S16, "forward with the transmit attenuator at 15 dB", scale=0.1, unit="dBm"),
        _f("forward_10db_dbm", 10, S16, "forward with the transmit attenuator at 10 dB", scale=0.1, unit="dBm"),
        _f("forward_full_dbm", 12, S16, "forward at the lowest setting", scale=0.1, unit="dBm"),
        _f("tx_amplifier_level_10db_mv", 14, U16, "level at the transmit amplifier with the transmit attenuator at 10 "
                                                  "dB", unit="mV"),
        _f("tx_amplifier_level_full_mv", 16, U16, "level at the transmit amplifier at the lowest setting", unit="mV"),
        _f("tx_amplifier_temp_c", 18, S16, "temperature at the transmit amplifier meanwhile", scale=0.1, unit="°C"),
        _f("guard_test_db", 20, S16, "test of the fast antenna guard: reflected minus forward with (almost) everything "
                                     "reflected", scale=0.1, unit="dB", none=NONE_S16),
        _f("measured_day", 22, U16, "when, in days since 01-01-2026"),
    )),
    Record(0x7F, "COMMAND", "the last command", (
        _f("command", 0, U8, "last command", choices=COMMANDS),
        _f("argument", 1, U8, "argument", hex=True),
        _f("result", 2, U8, "result", choices=RESULTS),
        _f("count", 3, U8, "commands processed (wraps, refused ones too)"),
    )),
)

RECORDS = {r.id: r for r in _RECORDS}
BY_NAME = {r.name: r for r in _RECORDS}

READ_ORDER = ("IDENTITY", "BOARD", "UID", "STATUS", "MEASUREMENTS", "RX_LEVELS", "COUNTERS", "NOW", "PEAKS",
              "FULL_POWER_STATE", "TX_SETTINGS", "RX_SETTINGS", "LEDS", "NOTIFICATIONS", "HOST", "OTP_LABEL",
              "FULL_POWER", "COMMAND")

TX_ATTENUATION_MIN = 20
TX_ATTENUATION_MIN_BEFORE_1_9 = 24


def tx_attenuation_min(proto) -> int:
    return TX_ATTENUATION_MIN if proto is not None and tuple(proto) >= (1, 9) else TX_ATTENUATION_MIN_BEFORE_1_9


SINCE = {"BOARD": (1, 1), "OTP_LABEL": (1, 2), "COUNTERS": (1, 7), "NOW": (1, 8), "PEAKS": (1, 8),
         "FULL_POWER_STATE": (1, 10), "FULL_POWER": (1, 10)}


LEDS_MODE_SINCE = {3: (1, 11)}


def supported(rec: Record, proto: tuple) -> bool:
    return tuple(proto) >= SINCE.get(rec.name, (1, 0))


def find(name_or_id) -> Record:
    if isinstance(name_or_id, int):
        rid = name_or_id
    else:
        key = str(name_or_id).strip()
        if key.upper() in BY_NAME:
            return BY_NAME[key.upper()]
        try:
            rid = int(key, 0)
        except ValueError:
            raise RecordError(f"unknown record {key!r}; known: {', '.join(BY_NAME)}") from None
    if rid not in RECORDS:
        raise RecordError(f"unknown record 0x{rid:02X}")
    return RECORDS[rid]


def _get(f: Field, data: bytes):
    chunk = bytes(data[f.offset:f.offset + f.length])
    if f.kind == TEXT:
        return chunk.split(b"\0")[0].decode("ascii", "replace")
    if f.kind == CHAR:
        return chr(chunk[0]) if chunk[0] else ""
    if f.kind == RAW:
        return chunk
    return int.from_bytes(chunk, "little", signed=f.kind in (S8, S16))


def decode(rec: Record, data: bytes) -> dict:
    data = bytes(data)
    if len(data) != rec.length:
        raise RecordError(f"{rec.name} is {rec.length} bytes, not {len(data)}")
    return {f.name: _get(f, data) for f in rec.fields}


def pack(rec: Record, raw: dict) -> bytes:
    out = bytearray(rec.length)
    for f in rec.fields:
        v = raw[f.name]
        if f.kind == TEXT:
            b = v.encode("ascii")
            if len(b) > f.size:
                raise RecordError(f"{f.name}: at most {f.size} characters")
            out[f.offset:f.offset + len(b)] = b
        elif f.kind == CHAR:
            out[f.offset] = ord(v) if v else 0
        elif f.kind == RAW:
            out[f.offset:f.offset + f.size] = bytes(v)
        else:
            lo, hi = _RANGE[f.kind]
            if not lo <= v <= hi:
                raise RecordError(f"{f.name}: {v} does not fit in {f.kind}")
            out[f.offset:f.offset + f.length] = int(v).to_bytes(f.length, "little", signed=f.kind in (S8, S16))
    return bytes(out)


def build_text(build: int) -> str:
    return int(build).to_bytes(4, "little").hex()


def value(f: Field, raw):
    if f.kind == RAW:
        return raw.hex()
    if f.hex and f.kind == U32:
        return build_text(raw)
    if f.kind in (TEXT, CHAR):
        return raw
    if f.none is not None and raw == f.none:
        return None
    return _scaled(f, raw)


def _scaled(f: Field, raw: int):
    return raw if f.scale == 1 else round(raw * f.scale, f.decimals)


def number(v, decimals: int) -> str:
    return f"{v:.{decimals}f}" if isinstance(v, float) else str(v)


def bit_names(table: dict, raw: int) -> str:
    return ", ".join(table.get(bit, f"bit {bit}") for bit in range(32) if raw & (1 << bit))


def _duration(s: int) -> str:
    d, rest = divmod(s, 86400)
    h, rest = divmod(rest, 3600)
    m, sec = divmod(rest, 60)
    parts = ([f"{d} d"] if d else []) + ([f"{h} h"] if d or h else []) + ([f"{m} min"] if d or h or m else [])
    return " ".join(parts + [f"{sec} s"])


def show(f: Field, raw) -> str:
    if f.kind == RAW:
        return raw.hex()
    if f.kind in (TEXT, CHAR):
        return f'"{raw}"' if raw else "(empty)"
    if f.none is not None and raw == f.none:
        return "no value"
    if f.bits is not None:
        width = 2 * f.length
        return f"0x{raw:0{width}X}" + (f": {bit_names(f.bits, raw)}" if raw else " (none)")
    if f.choices is not None:
        return f"{raw} ({f.choices.get(raw, 'unknown')})"
    if f.hex:
        return build_text(raw) if f.kind == U32 else f"0x{raw:02X}"
    text = number(value(f, raw), f.decimals) + (f" {f.unit}" if f.unit else "")
    if f.kind == U32 and f.unit == "s":
        text += f" ({_duration(raw)})"
    if raw == 0 and f.zero:
        text += f" (0 = {f.zero})"
    return text


def parse(f: Field, text: str) -> int:
    if not f.writable:
        raise RecordError(f"{f.name} cannot be written")
    t = text.strip()
    if t.lower() == "none" and f.none is not None:
        return f.none
    unit = f" {f.unit}" if f.unit else ""
    whole = f.bits is not None or f.choices is not None or f.hex
    try:
        x = int(t, 0) if whole else float(t.replace(",", ".")) / f.scale
    except ValueError:
        raise RecordError(f"{f.name}: {t!r} is not a number") from None
    raw = round(x)
    if abs(x - raw) > 1e-6:
        raise RecordError(f"{f.name}: {t} is not a multiple of {number(f.scale, f.decimals)}{unit}")
    lo, hi = _RANGE[f.kind]
    if not lo <= raw <= hi:
        span = " to ".join(number(_scaled(f, r), f.decimals) for r in (lo, hi))
        raise RecordError(f"{f.name}: {t} does not fit in the field ({span}{unit})")
    return raw


def change(rec: Record, current: bytes, changes: dict) -> bytes:
    raw = decode(rec, current)
    for name, text in changes.items():
        raw[name] = parse(rec.field(name), text)
    return pack(rec, raw)


def label_state(data: bytes) -> str:
    data = bytes(data)
    if data == b"\xff" * len(data):
        return "no label yet (32 times 0xFF)"
    ok = data[0:4] == b"LFOT" and data[4] == 1 and p.crc8(data[:31]) == data[31]
    return "valid" if ok else "not valid (magic, layout or CRC does not match)"
