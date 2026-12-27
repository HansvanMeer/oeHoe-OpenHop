# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Part of the support for the oeHoe stack."""
from __future__ import annotations

import asyncio
import calendar
import collections
import dataclasses
import errno
import json
import logging
import math
import os
import re
import struct
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from ..backends.base import ChannelSpec, RxFrame
from ..core.airtime import airtime_ms as airtime_of
from ..core.extension import BoardExtension
from ..core.packet import last_sender
from ..core.spectrum import spectrum_page
from ..core.waiting import wait_for
from . import antenna, checks, compare, english, health, layout, lora_rf, power, requests, strong
from . import settings as stack_settings
from .health import says
from .lora_pwr import limits as pwr_limits
from .lora_pwr import state as pwr_state

log = logging.getLogger("oehoe.stack")

READ_INTERVAL_S = 1.0
RF_CURRENT_HISTORY = 180
TX_WISH_CHECK_S = 1.0
TX_WISH_RETRY_S = {"refused": 60.0}
TX_WISH_RETRY_DEFAULT_S = 10.0
TX_WISH_RETRY_MAX_S = max(TX_WISH_RETRY_DEFAULT_S, *TX_WISH_RETRY_S.values())
TX_REST_LEVEL_DBM = 14
TX_LEVELS_DBM = (14, 22)
TX_QUIET_NOTES = ("uncalibrated", "without_power_meter")
TX_FILE_LAG_S = 1.5
TX_RF_MAX_AGE_S = 3.0
TX_PREPARE_MAX_S = 2.0
TX_PREPARE_ROUNDS = 3
HEARTBEAT_S = 3.0
SAVE_DELAY_S = 30.0
SAVE_RETRY_S = 30.0
SAVE_BUSY_S = 10.0
SAVE_LIMIT_RETRY_S = 1800.0
SAVE_TRIES = 5
SAVE_CHECK_S = 1.0
SAVE_POWER_UNTOUCHED = ("save_too_soon", "save_daily_limit", "controller_busy_writing")
SAVE_FILE = "stack_save.json"
SAVE_TX_QUIET_S = 0.5
SAVE_TX_WAIT_S = 10.0
SAVE_PAUSE_CHECK_S = 0.05
SAVE_HOLD_S = 5.0
SAVE_TX_START_S = 2.5
SAVE_TX_FACTOR = 1.5
SAVE_TX_AHEAD_MAX_S = 60.0
IDLE_GROUP = "radio_a"
IDLE_FILE = "radio_a.json"
FREQUENCY_GROUP = "frequency"
FREQUENCY_FILE = "radio_frequency.json"
FREQUENCY_STEP_HZ = 10
ANTENNA_GROUP = "antenna"
ANTENNA_AGAIN = "learn"
ANTENNA_FILE = "antenna.json"
ANTENNA_KEEP_S = 60.0
STRONG_FILE = "strong_signals.json"
STRONG_KEEP_S = 60.0
HANG_WAIT_S = 15.0
HEALTH_S = 2.0
HEALTH_FILE = "health.json"
HEALTH_KEEP_S = 60.0
EVENTS_SHOWN = 6
HISTORY_FILE = "history.json"
HISTORY_KEEP_S = 300.0
HEALTH_ANYWAY_S = 3600.0
HELD_BACK_S = 600.0
IDLE_CHOICES = (("receiver", "Mirror"), ("spectrum", "Spectrum"), ("off", "Standby"))
SETTLE_S = 1.5
HOUR_S = 3600.0

RAILS = (("15V", "15 V input"), ("5V_PI", "5 V Pi"), ("5V_RF", "5 V RF board"))
RAILS_NOTE = (
    "Measured on the power board. The 15 V input feeds both 5 V converters and the power board itself: "
    "what it takes beyond the two 5 V rails is lost in the converters or used by the board (3.3 V for its own chips, "
    "the LEDs, the fan when it runs). The board measures in steps of 8 mA (0.12 W at 15 V) and one rail after the "
    "other, so one reading of that difference can be off by a few tenths of a watt; the chart averages it.")


def _board_power(power: dict[str, Optional[float]]) -> Optional[float]:
    p_in, p_pi, p_rf = power.get("15V"), power.get("5V_PI"), power.get("5V_RF")
    return None if p_in is None or p_pi is None or p_rf is None else p_in - p_pi - p_rf


def _rail_range(rail: str, charger: dict[str, Any]) -> tuple[Optional[float], Optional[float]]:
    if rail == "15V":
        agreed = _num(charger.get("voltage_v"))
        return (None, None) if not agreed else (0.9 * agreed, 1.06 * agreed)
    return (4.8, 5.4) if rail == "5V_PI" else (4.6, 5.4)


RAIL_KEYS = (("15V", "15v"), ("5V_PI", "5v_pi"), ("5V_RF", "5v_rf"))
_C, _PCT = "\u00a0°C", "\u00a0%"
_FAN, _FAN_PA = pwr_limits.CURVE, pwr_limits.CURVE_RF_NTC
TEMPERATURES = (
    ("pi_converter", english.TEMP_NAMES["pi_converter"],
     "Power board, at the 5 V converter that feeds the Pi: the warmest spot of that board. lora-pwr sets the fan by "
     f"it ({_FAN[0][1]:g}{_PCT} up to {_FAN[0][0]:g}{_C}, {_FAN[1][1]:g}{_PCT} from {_FAN[1][0]:g}{_C}) and steps in"),
    ("usb_port", english.TEMP_NAMES["usb_port"],
     "Power board, at the USB-C input: the parts that carry all the current coming in. lora-pwr steps in"),
    ("tx_amplifier", english.TEMP_NAMES["tx_amplifier"],
     "RF board, next to the transmit amplifier of radio A, which warms up while it transmits; read by the controller, "
     f"passed on by lora-pwr. lora-pwr sets the fan by it too ({_FAN_PA[0][1]:g}{_PCT} up to {_FAN_PA[0][0]:g}{_C}, "
     f"{_FAN_PA[1][1]:g}{_PCT} from {_FAN_PA[1][0]:g}{_C}; the higher of the two counts)"),
)

HISTORY_KEYS = (("pi_converter", 1), ("usb_port", 1), ("tx_amplifier", 1), ("controller", 1), ("clock_chip", 2), ("fan_rpm", 0), ("p_15v", 2), ("p_5v_pi", 2),
                ("p_5v_rf", 2), ("p_board", 2), ("noise_a", 1), ("noise_b", 1), ("noise_med_a", 1), ("noise_med_b", 1),
                ("rx_attenuation", 1), ("antenna_vswr", 2), ("soc", 1), ("forward", 1))
NOISE_KEYS = {"A": ("noise_a", "noise_med_a"), "B": ("noise_b", "noise_med_b")}
POWER_CHART = {
    "title": "Transmit power", "unit": "dBm", "section": "Transmit",
    "note": "At the antenna connector, as the RF board measured it at the packets that went out: the average per period, within "
            "about 1 dB. A period without a packet is empty.",
    "series": [{"key": "forward", "label": "Transmit power"}]}

ANTENNA_CHART = {
    "title": "Antenna", "unit": "VSWR", "section": "Transmit",
    "note": "What the RF board measures of the antenna, the cable and the connectors at the packets of radio A with at least "
            f"+{antenna.MIN_FORWARD_DBM:g} dBm. 1.0 is perfect: nothing comes back. Up to 1.9 is good, from 3.0 bad; "
            f"{antenna.CHART_VSWR:g} here can also be more. The error of the meter stays the same, so a line that moves is the "
            "antenna, the cable or a connector.",
    "series": [{"key": "antenna_vswr", "label": "VSWR"}]}

NOISE_CHART = {
    "title": "Noise floor per radio", "unit": "dBm", "section": "Receive",
    "note": "At the antenna connector: what each radio measures itself between frames, once a second (over the "
            "last 30 s), with the gain of the board taken off and the receive attenuator added back. The noise floor is "
            "the 20th percentile (the quiet floor); a median above it means a source of interference that is on much of "
            "the time.",
    "series": [{"key": "noise_a", "label": "Radio A", "group": "a"}, {"key": "noise_b", "label": "Radio B", "group": "b"},
               {"key": "noise_med_a", "label": "Radio A (median)", "group": "a"},
               {"key": "noise_med_b", "label": "Radio B (median)", "group": "b"}]}

COPY_COUNTERS = ("both", "only_second", "only_first")
COPY_SERIES = (("copies_only_a", "only_second"), ("copies_only_b", "only_first"))
MIRROR_CHART = {
    "title": "Frames only one radio had", "unit": "frames", "section": "Receive", "type": "bars",
    "note": "Radio A also receives the channel of radio B between its own packets. Counted here is what only one of the two "
            "received: a frame that only radio A had would have been lost without it. A frame can also be a copy of a message that "
            "OpenHop already had through another repeater.",
    "series": [{"key": "copies_only_a", "label": "Only radio A had it"},
               {"key": "copies_only_b", "label": "Only radio B had it"}]}

ATTENUATOR_CHART = {
    "title": "Receive attenuator", "unit": "dB", "section": "Receive",
    "note": "For both radios, set by the controller of the RF board; 0 dB is the most sensitive.",
    "series": [{"key": "rx_attenuation", "label": "Receive attenuator"}]}

CHARTS = [
    {"title": "Power per rail", "unit": "W", "section": "Power",
     "series": [{"key": "p_15v", "label": "15 V input"}, {"key": "p_5v_pi", "label": "5 V Pi"},
                {"key": "p_5v_rf", "label": "5 V RF board"}, {"key": "p_board", "label": "Power board itself"}]},
    {"title": "Temperatures", "unit": "°C", "section": "Cooling",
     "series": [{"key": key, "label": name} for key, name, _ in TEMPERATURES]
     + [{"key": "controller", "label": "Controller (RF board)"}, {"key": "clock_chip", "label": english.TEMP_NAMES["clock_chip"]},
        {"key": "soc", "label": "Processor of the Pi"}]},
    {"title": "Fan", "unit": "rpm", "section": "Cooling", "series": [{"key": "fan_rpm", "label": "Speed"}]},
]

SECTIONS = ("Transmit", "Receive", "Power", "Cooling", "Controllers and services")

RAIL_NAMES = {"15v": "15 V input", "5v_pi": "5 V Pi", "5v_rf": "5 V RF board"}
TELEMETRY_TEMPERATURES = {**{k: english.TEMP_NAMES[k] for k in ("pi_converter", "usb_port", "tx_amplifier", "clock_chip")},
                          "controller": "Controller (RF board)"}
MESHCORE_SENSORS = {
    "input-15v": RAIL_NAMES["15v"], "rail-5v-pi": RAIL_NAMES["5v_pi"], "rail-5v-rf": RAIL_NAMES["5v_rf"],
    "temp-pi-converter": TELEMETRY_TEMPERATURES["pi_converter"], "temp-usb-c": TELEMETRY_TEMPERATURES["usb_port"],
    "temp-pa": TELEMETRY_TEMPERATURES["tx_amplifier"], "temp-clock": TELEMETRY_TEMPERATURES["clock_chip"],
    "temp-controller": TELEMETRY_TEMPERATURES["controller"],
}

CONTROLLER_STATE_TONES = {0: "warn", 1: "good", 2: "bad", 3: "warn", 4: "warn"}
TX_STATE_TONES = {0: "good", 1: "warn", 2: "bad", 3: "warn", 4: "muted"}
FULL_POWER_GROUP = "full_power"
FULL_POWER_SHOWN_S = 120.0
FULL_POWER_STATES = {"not_available": ("not available", None), "off": ("off", None),
                     "checking": ("starts after a good packet", None), "on": ("on", "good"),
                     "held_back": ("held back", "warn"), "blocked": ("blocked", "bad")}

_R = lora_rf
RF_NUMBERS = (
    ("controller_state", _R.STATUS, "state"), ("faults_now", _R.STATUS, "faults_now"),
    ("faults_arisen", _R.STATUS, "faults_latched"), ("uptime_s", _R.STATUS, "uptime_s"),
    ("counter_pec", _R.STATUS, "pec_error_count"), ("counter_refused", _R.STATUS, "refused_write_count"),
    ("counter_bus", _R.STATUS, "bus_error_count"), ("controller_temp_c", _R.NOW, "controller_temp_c"),
    ("supply_mv", _R.MEASUREMENTS, "supply_mv"), ("tx_state", _R.MEASUREMENTS, "tx_state"),
    ("tx_attenuation_db", _R.MEASUREMENTS, "tx_attenuation_db"), ("longest_packet_s", _R.MEASUREMENTS, "max_packet_s"),
    ("airtime_allowed_pct", _R.MEASUREMENTS, "airtime_allowed_pct"),
    ("airtime_a_pct", _R.MEASUREMENTS, "airtime_a_pct"), ("airtime_b_pct", _R.MEASUREMENTS, "airtime_b_pct"),
    ("forward_dbm", _R.MEASUREMENTS, "forward_dbm"), ("reflected_dbm", _R.MEASUREMENTS, "reflected_dbm"),
    ("reflected_min_forward_db", _R.MEASUREMENTS, "reflection_db"), ("tx_amplifier_level_mv", _R.MEASUREMENTS, "tx_amplifier_level_mv"),
    ("last_packet_s", _R.MEASUREMENTS, "last_packet_s"),
    ("rx_attenuation_db", _R.RX_LEVELS, "rx_attenuation_db"), ("rx_attenuation_advice_db", _R.RX_LEVELS, "rx_attenuation_advice_db"),
    ("level_wide_band_dbm", _R.RX_LEVELS, "wide_band_dbm"), ("level_in_band_dbm", _R.RX_LEVELS, "in_band_dbm"),
    ("noise_figure_db", _R.RX_LEVELS, "noise_figure_db"), ("iip3_dbm", _R.RX_LEVELS, "iip3_dbm"),
    ("packets_a", _R.COUNTERS, "packets_a"), ("packets_b", _R.COUNTERS, "packets_b"),
    ("rx_attenuation_switches", _R.COUNTERS, "rx_attenuation_changes"), ("peak_wide_band_dbm", _R.PEAKS, "wide_band_max_dbm"),
    ("peak_in_band_dbm", _R.PEAKS, "in_band_max_dbm"), ("peak_supply_min_mv", _R.PEAKS, "supply_min_mv"),
)
RF_FLAGS = (
    ("tx_amplifier_on", _R.STATUS, "flags", 0), ("controller_rf_fault", _R.STATUS, "flags", 1),
    ("receiver_overload", _R.RX_LEVELS, "flags", 0), ("interference", _R.RX_LEVELS, "flags", 1),
    ("rx_amplifiers_on", _R.RX_LEVELS, "flags", 3), ("rx_attenuation_differs", _R.RX_LEVELS, "flags", 4),
    ("tx_now_a", _R.NOW, "tx_now", 0), ("tx_now_b", _R.NOW, "tx_now", 1),
)
YES_NO = {True: "yes", False: "no"}

PWR_TODO = "On the Pi: sudo systemctl restart lora-pwr"
RF_TODO = "On the Pi: sudo systemctl restart lora-rf"
ONCE = checks.ONCE
TX_REFUSED_TODO = {"power_below_range": "Choose a higher TX power in OpenHop.", "out_of_range": "Choose another TX power in OpenHop.",
                   "not_a_step": "Choose another TX power in OpenHop.", "not_in_firmware": "Update the firmware of the RF board."}
PA_OFF = says("tx_off", "A fault keeps the transmit amplifier off: nothing is transmitted", checks.SEE_OTHERS,
              check=health.TRANSMITTER, tone="bad")
CALIBRATION_MODE = says("tx_off", "The controller is in its calibration mode: nothing is transmitted",
                        "Wait until the calibration is done. If none runs, switch the stack off and on once.",
                        check=health.TRANSMITTER, tone="bad")
CONTROLLER_UNREAD = {
    "not_read_yet": ("warn", "The controller on the RF board is not read yet", ONCE),
    "bus_locked": ("warn", "oeHoe cannot read the controller on the RF board now: an update of it runs, or a command of lora_rf",
                   "Wait until it is done, and leave the stack on meanwhile."),
    "update_unfinished": ("bad", "An update of the controller on the RF board stopped halfway, so it may have no firmware now",
                          "Leave the stack on, and run the update again on the Pi."),
    "not_our_firmware": ("bad", "The controller on the RF board does not run the firmware for this board",
                         "Put the firmware for the RF board on it with the update of lora_rf."),
    "controller_no_answer": ("bad", "The controller on the RF board does not answer",
                        "Switch the stack off and on once. If it stays, look at the connector between the two boards."),
}
ANTENNA_CAUSES = ("packet_cut", "too_much_reflection", "reflected_too_low")


def _unread_says(reason: Any) -> tuple[str, dict[str, Any]]:
    code = _dict(reason).get("code")
    tone, text, todo = CONTROLLER_UNREAD.get(code) or (
        "bad", "The controller on the RF board is not read" + (f": {why}" if (why := english.rf_reason(reason)) else ""),
        CONTROLLER_UNREAD["controller_no_answer"][2])
    return tone, says("controller", text, todo)


def _fault_says(bit: int) -> dict[str, Any]:
    check, key, _, text, todo = checks.FAULTS[bit]
    return says(key, text, todo, check=check)


def _num(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _objects(value: Any) -> list[dict[str, Any]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _listed(parts: list[str]) -> str:
    return parts[0] if len(parts) == 1 else f"{', '.join(parts[:-1])} and {parts[-1]}"


LED_LABELS = {"on": "On", stack_settings.TX_LEDS: "Transmit and warnings", "warnings": "Warnings only", "off": "Off"}


def _leds_dark(t: dict[str, Any]) -> bool:
    return t.get("leds") == "off" and t.get("state") == "normal" and _dict(t.get("led_settings")).get("mode") == "on"


def _utc(text: Any) -> Optional[float]:
    try:
        return float(calendar.timegm(time.strptime(text, "%Y-%m-%dT%H:%M:%SZ")))
    except (TypeError, ValueError):
        return None


def _age(measured: Optional[dict[str, Any]], now: float) -> Optional[float]:
    at = _utc(_dict(measured).get("measured_utc"))
    return None if at is None else max(0.0, now - at)


def _written_ago(state: Optional[dict[str, Any]], now: float) -> str:
    at = _num(_dict(state).get("time_unix_s"))
    ago = None if at is None else english.duration(now - at)
    return "" if ago is None else f"{ago} ago"


def _old_note(service: tuple[Optional[dict[str, Any]], str], now: float) -> Optional[str]:
    state, error = service
    if not error or not state:
        return None
    ago = "" if error.endswith(" s old)") else _written_ago(state, now)
    return f"Old values{f', from {ago}' if ago else ''}: {error}."


def _old_age(service: tuple[Optional[dict[str, Any]], str], now: float) -> Optional[str]:
    state, error = service
    return _written_ago(state, now).removesuffix(" ago") if error and state else None


def _last_known(figure: dict[str, Any], ago: str) -> dict[str, Any]:
    value, tone = figure["value"], figure["tone"]
    shown = f"{english.shown(value) if _num(value) is not None else value} {figure['unit'] or ''}".rstrip()
    was = "" if value is None else "; it was " + ", ".join(part for part in (shown, ago) if part)
    return {**figure, "value": None, "tone": "muted" if tone == "good" else tone, "note": f"not known now{was}"}


def _f32(value: float) -> float:
    return struct.unpack("<f", struct.pack("<f", value))[0]


def _as_meshcore(value: float, multiplier: int) -> float:
    whole = int(_f32(_f32(abs(value)) * _f32(multiplier)))
    return math.copysign(whole, value) / multiplier


def _in_rows(rows: list[tuple[str, list[tuple[str, Any]]]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for number, (row, values) in enumerate(rows, 1):
        present = {str(place): {name: value} for place, (name, value) in enumerate(values, 1) if value is not None}
        if present:
            out[f"{number:02d} {row}"] = present
    return {"measurements": out}


def _kind(error: str) -> str:
    return re.sub(r"\d+(\.\d+)?", "N", error)


def _text(value: Any, unit: str) -> str:
    number = _num(value)
    return "unknown" if number is None else f"{number:g} {unit}"


def _runs_text(samples: list[tuple[float, float]], text: Callable[[float], str]) -> str:
    out = []
    i = 0
    while i < len(samples):
        j = i
        while j + 1 < len(samples) and text(samples[j + 1][1]) == text(samples[i][1]):
            j += 1
        out.append(f"{time.strftime('%H:%M:%S', time.gmtime(samples[i][0]))} {text(samples[i][1])}"
                   + (f" x{j - i + 1}" if j > i else ""))
        i = j + 1
    return ", ".join(out)


RF_3V3_MV = (3000, 3600)
PI_SLOWS_C = 80.0


def _temperature_scale(value: Optional[float], limits: list[float]) -> Optional[dict[str, Any]]:
    return None if value is None else {"from": 0, "to": 100, "at": round(value, 1), "limits": limits}


def _copy_count(bucket: dict[str, list[float]], counter: str) -> str:
    total = bucket.get(f"copies_{counter}")
    return "" if total is None else f"{max(0.0, total[0]):.0f}"


def _whole(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _hz(value: float) -> str:
    hz = round(value)
    return (f"{hz:+,d}" if hz else "0").replace("-", "−") + "\u00a0Hz"


def _copies_line(copies: dict[str, int]) -> str:
    added, missed, busy = copies["only_second"], copies["only_first"], copies["while_busy"]
    received = copies["both"] + missed
    more = f" ({100.0 * added / received:.1f} % more)" if received > 0 else ""
    while_busy = f", {busy} of them while it was busy with another one" if busy else ""
    return (f"Since oeHoe started: {added} frame{'' if added == 1 else 's'} that radio B missed{more}{while_busy}; "
            f"{missed} that radio A missed.")


class History:
    def __init__(self, step_s: float, length: int, label: str) -> None:
        self.step_s, self.length, self.label = step_s, length, label
        self.buckets: collections.OrderedDict[int, dict[str, list[float]]] = collections.OrderedDict()
        self.points: dict[int, dict[str, list[Any]]] = {}
        self.points_until: Optional[float] = None
        self.own_from: Optional[int] = None

    def kept(self) -> dict[str, Any]:
        return {"step_s": self.step_s,
                "buckets": {str(i): {key: [round(total, 4), n] for key, (total, n) in bucket.items()}
                            for i, bucket in self.buckets.items()},
                "points": {str(i): kept for i, kept in self.points.items()}}

    def restore(self, data: Any, now: float, saved: Optional[float] = None) -> None:
        data, last = _dict(data), int(now // self.step_s)
        if data.get("step_s") != self.step_s:
            return

        def periods(name: str) -> list[tuple[int, dict[str, Any]]]:
            found = [(int(i), _dict(values)) for i, values in _dict(data.get(name)).items() if str(i).isascii() and str(i).isdigit()]
            return sorted(((i, values) for i, values in found if last - self.length < i <= last), key=lambda period: period[0])

        def pair(value: Any, least: int = 1) -> bool:
            return isinstance(value, list) and len(value) == 2 and _whole(value[1]) and value[1] >= least

        known = {key for key, _ in HISTORY_KEYS} | {f"copies_{name}" for name in COPY_COUNTERS}
        for index, values in periods("buckets"):
            bucket = {key: [_num(v[0]), v[1]] for key, v in values.items() if key in known and pair(v) and _num(v[0]) is not None}
            if bucket:
                self.buckets[index] = bucket
                self.own_from = index + 1
        if isinstance(data.get("points"), dict):
            self.points_until = saved
        for index, values in periods("points"):
            points = {key: [_num(v[0]), v[1]] for key, v in values.items()
                      if key in strong.SERIES and pair(v, 0) and (v[1] or _num(v[0]) is not None)}
            if points:
                self.points[index] = points

    def add(self, now: float, values: dict[str, Optional[float]]) -> None:
        index = int(now // self.step_s)
        bucket = self.buckets.setdefault(index, {})
        for key, value in values.items():
            if value is not None:
                total = bucket.setdefault(key, [0.0, 0])
                total[0] += value
                total[1] += 1
        while self.buckets and next(iter(self.buckets)) <= index - self.length:
            self.buckets.popitem(last=False)
        while self.points and min(self.points) <= index - self.length:
            del self.points[min(self.points)]

    def point(self, at: float, key: str, level: Optional[float], count: int, *, kept_over_restart: bool = False) -> None:
        index = int(at // self.step_s)
        if index not in self.buckets and not kept_over_restart:
            return
        kept = self.points.setdefault(index, {}).setdefault(key, [None, 0])
        kept[1] += count
        if level is not None:
            kept[0] = level if kept[0] is None else max(kept[0], level)

    def document(self, now: float) -> Optional[dict[str, Any]]:
        if not self.buckets:
            return None
        last = int(now // self.step_s)
        first = max(next(iter(self.buckets)), last - self.length + 1)
        values = {}
        for key, decimals in HISTORY_KEYS:
            cells = []
            for index in range(first, last + 1):
                total = self.buckets.get(index, {}).get(key)
                cells.append("" if not total else f"{total[0] / total[1]:.{decimals}f}")
            values[key] = ",".join(cells)
        for key, counter in COPY_SERIES:
            values[key] = ",".join(_copy_count(self.buckets.get(index, {}), counter) for index in range(first, last + 1))
        since = min([first, *(index for index in self.points if index > last - self.length)])
        for key in strong.SERIES:
            kept = [self.points.get(index, {}).get(key, (None, 0)) for index in range(since, last + 1)]
            values[key] = ",".join("" if level is None else f"{level:.1f}" for level, _ in kept)
            values[f"{key}_n"] = ",".join(str(count) if count else "" for _, count in kept)
        return {"label": self.label, "step_s": self.step_s, "length": self.length, "end": int((last + 1) * self.step_s),
                "values": values}


class _Reader:
    def __init__(self, read: Callable[[], dict[str, Any]]) -> None:
        self.read = read


class StackExtension(BoardExtension):
    def __init__(self, board: dict[str, Any], options: dict[str, Any], *, clock: Callable[[], float] = time.time,
                 read_pwr: Callable[..., tuple] = pwr_state.read,
                 read_rf: Callable[[Path, float], tuple] = lora_rf.read_state,
                 send: Callable[[str, dict], Awaitable[dict]] = requests.send) -> None:
        self.board = board
        self.path = Path(str(options.get("state_file") or pwr_state.PATH))
        self.max_age_s = float(options.get("max_age_s", pwr_limits.STALE_S))
        self.rf_path = Path(str(options.get("rf_state_file") or lora_rf.STATE_FILE))
        self.sockets = {target: str(options.get(f"{target}_socket") or path)
                        for target, path in requests.SOCKETS.items()}
        self.heartbeat_s = float(options.get("heartbeat_s", HEARTBEAT_S))
        self._clock = clock
        self._started = clock()
        self._read_pwr = read_pwr
        self._read_rf = read_rf
        self._send = send
        self._read_lock = asyncio.Lock()
        self._settings_lock: Optional[asyncio.Lock] = None
        self.save: dict[str, Any] = {"state": None, "due": None, "tries": 0, "why": "", "notes": [], "at": None,
                                     "sent": 0, "limited": False}
        self.last_change: Optional[dict[str, Any]] = None
        self._advice: dict[tuple[str, str], str] = {}
        self._save_task: Optional[asyncio.Task] = None
        self._saving: Optional[asyncio.Event] = None
        self._tx_active_until = 0.0
        self._wish_busy = False
        self._save_file: Optional[Path] = None
        self._idle_file: Optional[Path] = None
        self._frequency_file: Optional[Path] = None
        self._nodes = None
        self._rf: tuple[Optional[dict[str, Any]], str] = (None, "not read yet")
        self._rf_logged: Optional[str] = None
        self._rx_attenuation_seen: Optional[tuple[Any, Any]] = None
        self._rx_attenuation_given: Optional[float] = None
        self.heartbeat: dict[str, Any] = {"sent": 0, "accepted": 0, "outcome": None, "why": "not sent yet",
                                          "at": None, "accepted_at": None}
        self._heartbeat_logged: Optional[tuple[Optional[str], str]] = None
        self._heartbeat_task: Optional[asyncio.Task] = None
        self._tx_wanted: Optional[float] = None
        self._tx_confirmed: Optional[dict[str, Any]] = None
        self.tx_wish: dict[str, Any] = {"sent": 0, "accepted": 0, "outcome": None, "why": "not sent", "at": None,
                                        "code": None, "power_dbm": None, "level_dbm": None, "limited": None, "typical_dbm": None,
                                        "of_board": False,
                                        "tx_attenuation_db": None, "rest": False}
        self._tx_rest_done = False
        self._tx_rest_logged: Optional[tuple[Optional[str], str]] = None
        self._tx_rest_not_before = 0.0
        self._tx_retry: tuple[Optional[float], float] = (None, 0.0)
        self._tx_wish_logged: set[tuple[float, Optional[str], str]] = set()
        self._tx_kick: Optional[asyncio.Event] = None
        self._tx_round: Optional[asyncio.Event] = None
        self._tx_task: Optional[asyncio.Task] = None
        self._current: tuple[Optional[dict[str, Any]], str] = (None, "not read yet")
        self._airtime: collections.deque[tuple[float, float]] = collections.deque()
        self._airtime_lock = threading.Lock()
        self.held_back = 0
        self.last_held_back: Optional[str] = None
        self._held_for_save = 0
        self._held_why = ""
        self._task: Optional[asyncio.Task] = None
        self._backend = None
        self.minutes = History(60.0, 120, "last 2 hours")
        self.ten_minutes = History(600.0, 144, "last 24 hours")
        self.histories = (self.minutes, self.ten_minutes, History(7200.0, 84, "last 7 days"))
        self._history_file: Optional[Path] = None
        self._history_written: Optional[float] = None
        self._copies_last: Optional[dict[str, int]] = None
        self._antenna: Optional[antenna.Packet] = None
        self._antennas = antenna.Antennas()
        self._antenna_fault = False
        self._antenna_action: Optional[int] = None
        self._packets_a: Optional[float] = None
        self._packet_utc: Optional[str] = None
        self._packet_hz: Optional[int] = None
        self._sent_on: collections.deque[int] = collections.deque(maxlen=16)
        self._antenna_waits: Optional[tuple[antenna.Packet, float]] = None
        self._antenna_new: Optional[float] = None
        self._forward_new: Optional[float] = None
        self._antenna_file: Optional[Path] = None
        self._antenna_written: Optional[float] = None
        self._antenna_behind = False
        self._last_power: Optional[dict[str, Any]] = None
        self._rf_current: collections.deque = collections.deque(maxlen=RF_CURRENT_HISTORY)
        self._rf_peaks: collections.deque = collections.deque(maxlen=RF_CURRENT_HISTORY)
        self._stuck_logged: dict[tuple[str, str], Any] = {}
        self.strong = strong.StrongSignals()
        self._strong_file: Optional[Path] = None
        self._strong_written: Optional[float] = None
        self._strong_behind = False
        self._hang_seen: dict[str, float] = {}
        self.health = health.Health()
        self._health_at: Optional[float] = None
        self._health_failed = False
        self._reads = self._remembers = self._radios_known = True
        self._health_file: Optional[Path] = None
        self._health_written: Optional[float] = None
        self._health_behind = False
        self.same = compare.SameMessages()
        self.quiet = compare.Quiet()
        self.sent_power = compare.SentPower()
        self._setting: Optional[tuple[float, Any]] = None
        self._setting_of_packet: Optional[tuple[float, Any]] = None
        self._hangs: collections.defaultdict[str, compare.Rise] = collections.defaultdict(compare.Rise)
        self._rises = {name: compare.Rise(HELD_BACK_S if name == "held_back" else HOUR_S)
                       for name in ("tx_errors", "held_back", "bus_errors", "restarts")}
        self._last_logged_error: Optional[str] = None

    @property
    def state(self) -> Optional[dict[str, Any]]:
        return self._current[0]

    @property
    def error(self) -> str:
        return self._current[1]


    def attach(self, backend) -> None:
        self._backend = backend

    def watch_nodes(self, nodes) -> None:
        self._nodes = nodes

    def heard(self, frame: RxFrame, channel: ChannelSpec, rssi_dbm: float) -> None:
        p = channel.params

        def air_s(size: int, coding_rate: int, crc_on: bool = True) -> float:
            return airtime_of(size, p.spreading_factor, p.bandwidth, coding_rate, p.preamble_length, crc_on=crc_on) / 1000.0

        longest = air_s(255, p.coding_rate)
        if frame.header_error:
            start = frame.received_utc - air_s(0, p.coding_rate, False)
            end = start + longest
        else:
            start, end = frame.received_utc - air_s(len(frame.payload), frame.coding_rate or p.coding_rate), frame.received_utc
        good = frame.crc_ok and not frame.header_error
        if good:
            self.quiet.heard(frame.received_utc)
            self.same.heard(self._letter(frame.source), frame.received_utc, bytes(frame.payload), frame.snr)
        self.strong.frame(channel.id, self._letter(frame.source), start, end, rssi_dbm, longest_s=longest, good=good,
                          whole=not frame.header_error, sender=last_sender(frame.payload) if good else None)

    def _letter(self, receiver: str) -> str:
        return next((str(r.get("channel")) for r in self.board.get("receivers") or [] if r.get("id") == receiver), receiver)

    async def start(self) -> None:
        for step in (self._resume_history, self._resume_strong, self._resume_antenna, self._resume_health,
                     self.read_once):
            await self._try(step)
        self._tx_kick = asyncio.Event()
        self._tx_round = asyncio.Event()
        self._task = asyncio.create_task(self._run(), name="oehoe-lora-pwr")
        self._heartbeat_task = asyncio.create_task(self._heartbeats(), name="oehoe-lora-rf")
        self._tx_task = asyncio.create_task(self._tx_wishes(), name="oehoe-lora-rf-tx")
        self._settings_lock = asyncio.Lock()
        for step in (self._resume_save, self._resume_idle, self._resume_frequency):
            await self._try(step)
        self._save_task = asyncio.create_task(self._saves(), name="oehoe-stack-save")

    @staticmethod
    async def _try(step: Callable[[], Any]) -> None:
        try:
            running = step()
            if running is not None:
                await running
        except Exception:
            log.exception("%s failed: oeHoe starts without it", step.__name__.strip("_"))

    async def stop(self) -> None:
        for task in (self._task, self._heartbeat_task, self._tx_task, self._save_task):
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._task = self._heartbeat_task = self._tx_task = self._save_task = None
        if self._antenna_behind:
            self._keep_antenna()
        if self._strong_behind:
            self._keep_strong()
        self._keep_health()
        self._keep_history()

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(READ_INTERVAL_S)
            try:
                await self._read_files()
                self._reads = True
            except Exception:
                if self._reads:
                    log.exception("oeHoe could not follow the state of lora-pwr or lora-rf")
                self._reads = False
            try:
                self._remember(self._clock())
                self._remembers = True
            except Exception:
                if self._remembers:
                    log.exception("oeHoe could not keep the values of the boards")
                self._remembers = False

    def read_once(self) -> None:
        self._apply_pwr(*self._read_pwr_file())
        self._apply_rf(*self._read_rf_file())
        self._remember(self._clock())

    async def _read_files(self) -> None:
        async with self._read_lock:
            pwr, rf = await asyncio.to_thread(lambda: (self._read_pwr_file(), self._read_rf_file()))
            self._apply_pwr(*pwr)
            self._apply_rf(*rf)

    def _read_rf_file(self) -> tuple[Optional[dict[str, Any]], str]:
        try:
            state, error = self._read_rf(self.rf_path, self._clock())
        except Exception as exc:
            return None, f"the state file of lora-rf cannot be read: {type(exc).__name__}: {requests.error_text(exc)}"
        return state, str(error or "")

    def _apply_rf(self, state: Optional[dict[str, Any]], error: str) -> None:
        self._rf = (state if state is not None else self._rf[0], error)
        if _kind(error) != self._rf_logged:
            if error:
                log.warning("lora-rf: %s; the tab shows no new values of the controller", error)
            elif self._rf_logged is not None:
                log.info("lora-rf: the state file is read again")
            self._rf_logged = _kind(error)
        if not error and state is not None:
            self._watch_rx_attenuation(state)
            self._watch_antenna(state)
            self._watch_advice(state)
            self._watch_peaks(state)

    def _watch_antenna(self, state: dict[str, Any]) -> None:
        faults = _num(lora_rf.record(state, lora_rf.STATUS).get("faults_now"))
        if faults is not None:
            self._antenna_fault = bool(int(faults) & 1 << antenna.FAULT_BIT)
        self._antenna_action = lora_rf.record(state, lora_rf.TX_SETTINGS).get("antenna_action", self._antenna_action)
        count = _num(lora_rf.record(state, lora_rf.COUNTERS).get("packets_a"))
        meas = lora_rf.record(state, lora_rf.MEASUREMENTS)
        if count is None or not meas:
            return
        if int(_num(lora_rf.record(state, lora_rf.NOW).get("tx_now")) or 0) & 1:
            return
        first, new = self._packets_a is None, count != self._packets_a
        self._packets_a = count
        setting, self._setting = self._setting, self._setting_now(state)
        if new:
            self._judge_power()
            self._settle_antenna()
            self._packet_utc = None if first else time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self._clock()))
            sent, self._sent_on = set(self._sent_on), collections.deque(maxlen=self._sent_on.maxlen)
            self._packet_hz = sent.pop() if len(sent) == 1 else None
            self._setting_of_packet = None if first else setting
        forward, difference = _num(meas.get("forward_dbm")), _num(meas.get("reflection_db"))
        reflected = _num(meas.get("reflected_dbm"))
        power_now, tells = power.last_packet(meas), antenna.counts(forward, difference)
        if power_now is not None:
            exact = tells and not antenna.lower_limit(reflected)
            self._last_power = {**power_now, "return_loss_db": round(-difference, 1) if exact else None,
                                "measured_utc": self._packet_utc}
        if not tells:
            return
        self._antenna = packet = antenna.Packet(forward, reflected, difference, self._packet_utc, self._packet_hz)
        written = _num(state.get("time_unix_s")) or 0.0
        if new and not first:
            self._antenna_waits = (packet, written)
        elif self._antenna_waits is not None:
            before, at = self._antenna_waits
            if packet != before:
                self._antenna_waits = (packet, written)
            elif written > at:
                self._settle_antenna()

    def _setting_now(self, state: dict[str, Any]) -> Optional[tuple[float, Any]]:
        meas, tx = lora_rf.record(state, lora_rf.MEASUREMENTS), _dict(state.get("tx"))
        faults = _num(lora_rf.record(state, lora_rf.STATUS).get("faults_now")) or 0
        steady = _dict(tx.get("full_power")).get("state") not in ("checking", "held_back", "blocked")
        value = _num(tx.get("typical_sma_dbm"))
        if (value is None or not steady or meas.get("tx_state") != 0 or int(faults) & 1 << antenna.FAULT_BIT
                or len(set(self._plan_powers())) != 1):
            return None
        return value, tx.get("source")

    def _judge_power(self) -> None:
        sent, setting = self._last_power, self._setting_of_packet
        self._forward_new = None if sent is None or not sent["measured_utc"] else sent["sma_dbm"]
        if sent is not None and setting is not None and sent["measured_utc"]:
            self.sent_power.packet(sent["sma_dbm"], setting[0], sent["margin_db"], setting[1])

    def _settle_antenna(self) -> None:
        if self._antenna_waits is None:
            return
        packet, self._antenna_waits = self._antenna_waits[0], None
        if not packet.bound:
            self._antenna_new = packet.difference_db
        before = self._antennas.as_dict()
        learned = self._antennas.packet(packet)
        if learned is not None:
            log.info("The antenna: learned from %d packets what is normal on %.3f MHz: VSWR %s, a return loss of %g dB",
                     antenna.LEARN_PACKETS, packet.frequency_hz / 1e6, antenna.vswr_words(-learned.normal.return_loss_db),
                     learned.normal.return_loss_db)
            self._keep_antenna()
        elif self._antennas.as_dict() != before:
            self._antenna_behind = True

    def _watch_peaks(self, state: dict[str, Any]) -> None:
        at, peaks = _num(state.get("time_unix_s")), lora_rf.record(state, lora_rf.PEAKS)
        if at is None or not peaks:
            return
        window = _num(peaks.get("window_ms"))
        self.strong.reading(at, None if window is None else window / 1000.0, _num(peaks.get("in_band_max_dbm")),
                            _num(peaks.get("wide_band_max_dbm")),
                            _num(lora_rf.record(state, lora_rf.RX_LEVELS).get("rx_attenuation_db")))

    def _tx_frequencies(self) -> list[int]:
        frequencies = getattr(self._backend, "tx_channel_frequencies", None)
        return sorted(set(frequencies())) if callable(frequencies) else []

    def antenna_estimate(self) -> Optional[dict[str, Any]]:
        last = self._antenna
        if last is None:
            return None
        plan = self._tx_frequencies()
        several = len(plan) > 1
        hz = plan[0] if last.frequency_hz is None and len(plan) == 1 else last.frequency_hz
        found = [antenna.estimate(last, self._antennas.of(hz), self._antenna_fault, several)]
        found += [antenna.estimate(watch.last, watch, several=several) for other, watch in self._antennas.watches.items()
                  if other != hz and other in plan and watch.last is not None]
        worst = min(found, key=lambda e: {"bad": 0, "warn": 1}.get(e["tone"], 2))
        meanwhile = self._with_a_bad_antenna() if worst["verdict"] == "bad" else ""
        return {**worst, "todo": f"{worst['todo']} {meanwhile}"} if meanwhile else worst

    def _antenna_shown(self) -> Optional[dict[str, Any]]:
        e = self.antenna_estimate()
        now = self._clock()
        if e is None or e["tone"] != "good" or not checks.older(_age(e, now), self._runs(now)):
            return e
        return {**e, "tone": "muted"}

    def _runs(self, now: float) -> float:
        return max(0.0, now - self._started)

    def _with_a_bad_antenna(self) -> str:
        if self._antenna_action == 1:
            return "Until then the RF board lowers its transmit power by itself."
        if self._antenna_action == 0 and self._tx_state()[0]:
            return "Until then, switch on Receive only (Settings, Transmitting): the RF board does not lower its power by itself."
        return ""

    def _rf_good(self) -> Optional[dict[str, Any]]:
        state, error = self._rf
        return state if not error else None

    def _watch_rx_attenuation(self, state: dict[str, Any]) -> None:
        seen = (lora_rf.record(state, lora_rf.RX_LEVELS).get("rx_attenuation_db"),
                lora_rf.record(state, lora_rf.COUNTERS).get("rx_attenuation_changes"))
        rx_attenuation = _num(seen[0])
        if rx_attenuation is not None and rx_attenuation != self._rx_attenuation_given:
            setter = getattr(self._backend, "set_gain_offset", None)
            if setter is not None:
                setter(rx_attenuation)
                self._rx_attenuation_given = rx_attenuation
        if seen == (None, None):
            return
        before, self._rx_attenuation_seen = self._rx_attenuation_seen, seen
        if before is None or seen == before:
            return
        log.info("lora-rf: the receive attenuator switched (%s dB, %s switches; was %s dB, %s): the window of the noise "
                 "floor starts again", *seen, *before)
        restart = getattr(self._backend, "restart_noise", None)
        if restart is not None:
            try:
                restart()
            except Exception:
                log.exception("Starting the window of the noise floor again failed")

    def _watch_advice(self, state: dict[str, Any]) -> None:
        now = {(str(item.get("code")), str(item.get("radio"))): item for item in self._advice_of(state)
               if item.get("level") == "info"}
        before, self._advice = self._advice, {key: english.advice_name(item) for key, item in now.items()}
        for key, item in now.items():
            if key not in before:
                tip = english.told(item.get("tip"))
                log.info("lora-rf advises: %s: %s%s", english.advice_name(item),
                         english.told(item.get("text")) or english.advice_name(item), f"; tip: {tip}" if tip else "")
        for key, name in before.items():
            if key not in now:
                log.info("lora-rf no longer advises: %s", name)

    @staticmethod
    def _advice_of(state: Optional[dict[str, Any]]) -> list[dict[str, Any]]:
        return [item for item in _objects(_dict(state).get("advice")) if item.get("code") != "strong_station"]


    async def _ask(self, target: str, message: dict[str, Any]) -> requests.Answer:
        answer = await self._ask_once(target, message)
        if target == "rf" and answer.code == "heartbeat_stale" and message.get("request") != "heartbeat":
            await self.send_heartbeat()
            if self.heartbeat["outcome"] == "accepted":
                answer = await self._ask_once(target, message)
        return answer

    async def _ask_once(self, target: str, message: dict[str, Any]) -> requests.Answer:
        try:
            raw = await self._send(self.sockets[target], message)
        except (OSError, TimeoutError, ValueError) as exc:
            return requests.no_answer(exc, requests.SERVICES[target])
        return requests.read_answer(raw)


    async def _heartbeats(self) -> None:
        while True:
            try:
                await self.send_heartbeat()
            except Exception:
                log.exception("The heartbeat to lora-rf failed")
            await asyncio.sleep(self.heartbeat_s)

    async def send_heartbeat(self) -> None:
        radios = {str(r.get("channel")): r for r in self._radios()}
        a, b = radios.get("A") or {}, radios.get("B") or {}
        message = lora_rf.heartbeat(a.get("noise_floor_dbm"), b.get("noise_floor_dbm"), a.get("stuck"), b.get("stuck"))
        self.heartbeat["sent"] += 1
        answer = await self._ask("rf", message)
        outcome, why = answer.result, answer.why or "; ".join(answer.notes)
        now = self._clock()
        self.heartbeat.update(outcome=outcome, why=why, at=now)
        if outcome == "accepted":
            self.heartbeat["accepted"] += 1
            self.heartbeat["accepted_at"] = now
        logged = (outcome, "" if outcome == "accepted" else _kind(why))
        if logged != self._heartbeat_logged:
            if outcome == "accepted":
                log.info("lora-rf: the heartbeat is accepted%s", f" ({why})" if why else "")
            else:
                log.warning("lora-rf: the heartbeat is not accepted (%s): %s", outcome or "no answer", why)
            self._heartbeat_logged = logged


    def _transmits(self) -> bool:
        return getattr(self._backend, "transmit_on", False) is True

    def _kick(self) -> None:
        if self._tx_kick is not None:
            self._tx_kick.set()

    async def _tx_wishes(self) -> None:
        while True:
            try:
                await wait_for(self._tx_kick.wait(), TX_WISH_CHECK_S)
            except asyncio.TimeoutError:
                pass
            self._tx_kick.clear()
            try:
                await self.keep_tx_power()
            except Exception:
                log.exception("The wish to transmit to lora-rf failed")
            if self._tx_round is not None:
                self._tx_round.set()

    def _plan_powers(self) -> list[float]:
        powers = getattr(self._backend, "tx_channel_powers", None)
        return [float(p) for p in (powers() if callable(powers) else [])]

    def _wanted_power(self) -> Optional[float]:
        plan = self._plan_powers()
        if self._tx_wanted is not None and (not plan or self._tx_wanted in plan):
            return self._tx_wanted
        return plan[0] if plan else None

    def tx_confirmed(self, power: float) -> bool:
        done = self._tx_confirmed
        if done is None or done["power_dbm"] != power or getattr(self._backend, "tx_level_dbm", None) != done["level_dbm"]:
            return False
        state = self._rf_good()
        if state is None or lora_rf.restarts(state) != done["restarts"]:
            return False
        basis = lora_rf.basis(state)
        if basis is not None and basis != done["basis"]:
            return False
        written = _num(state.get("time_unix_s"))
        if written is not None and written > done["at"] + TX_FILE_LAG_S:
            if _num(_dict(state.get("tx")).get("radio_dbm")) != done["level_dbm"]:
                return False
        return True

    def _level_for(self, power: float) -> int:
        level = self._backend.tx_level_for(power)
        reach = lora_rf.reach(self._rf_good())
        most = reach[level][1] if level in reach else None
        if most is None or most >= power:
            return level
        return min((lv for lv in TX_LEVELS_DBM if lv > level and lv in reach and reach[lv][1] > most), default=level)

    def _waits(self, until: float, longest_s: float) -> bool:
        return 0.0 < until - self._clock() <= longest_s + 1.0

    async def keep_tx_power(self) -> None:
        backend = self._backend
        if backend is None or self._saving is not None:
            return
        if not self._transmits() or not self._plan_powers():
            await self._keep_rest(backend)
            return
        self._tx_rest_done, self._tx_rest_not_before = False, 0.0
        power = self._wanted_power()
        if power is None or self.tx_confirmed(power):
            return
        now = self._clock()
        asked, not_before = self._tx_retry
        if asked == power and self._waits(not_before, TX_WISH_RETRY_MAX_S):
            return
        level = self._level_for(power)
        current = backend.tx_level_dbm
        try:
            message = lora_rf.tx_power(power, level)
        except ValueError as exc:
            self.tx_wish.update(outcome="refused", why=f"oeHoe: {exc}", code="out_of_range", at=now)
            self._tx_retry = (power, now + TX_WISH_RETRY_S["refused"])
            return
        if current is not None and level < current:
            backend.set_tx_level(level)
        before, basis = lora_rf.restarts(self._rf_good()), lora_rf.basis(self._rf_good())
        self._tx_confirmed = None
        outcome, why = await self._send_wish(message, power, level)
        now = self._clock()
        if outcome == "accepted":
            if current is None or level > current:
                backend.set_tx_level(level)
            self.tx_wish["accepted"] += 1
            self._tx_confirmed = {"power_dbm": power, "level_dbm": level, "restarts": before, "basis": basis, "at": now}
            self._tx_retry = (None, 0.0)
            self._tx_wish_logged.clear()
            log.info("lora-rf: the wish to transmit %.1f dBm at the SMA with radio A at %d dBm is accepted%s",
                     power, level, f" ({why})" if why else "")
        else:
            self._tx_retry = (power, now + TX_WISH_RETRY_S.get(outcome or "", TX_WISH_RETRY_DEFAULT_S))
            logged = (power, outcome, _kind(why))
            if logged not in self._tx_wish_logged:
                self._tx_wish_logged.add(logged)
                log.warning("lora-rf: the wish to transmit %.1f dBm at the SMA with radio A at %d dBm is not accepted "
                            "(%s): %s; nothing is sent until it is; asked again in a while", power, level,
                            outcome or "no answer", why)

    async def _send_wish(self, message: dict[str, Any], power: Optional[float], level: int) -> tuple[Optional[str], str]:
        self.tx_wish["sent"] += 1
        self._wish_busy = True
        try:
            answer = await self._ask("rf", message)
        finally:
            self._wish_busy = False
        notes = [(code, note) for code, note in zip(answer.note_codes, answer.notes) if code not in TX_QUIET_NOTES]
        why = answer.why or "; ".join(note for _, note in notes)
        lasting = answer.why or "; ".join(note for code, note in notes if code != "full_power_waits")
        self.tx_wish.update(outcome=answer.result, why=lasting, code=answer.code, at=self._clock(), power_dbm=power, level_dbm=level,
                            limited=answer.raw.get("limited"), typical_dbm=_num(answer.raw.get("typical_sma_dbm")),
                            of_board="without_power_meter" in answer.note_codes,
                            tx_attenuation_db=_num(answer.raw.get("tx_attenuation_db")), rest=power is None)
        return answer.result, why

    def _worth_of_wish(self) -> str:
        return "about" if self.tx_wish["of_board"] else "typically"

    async def _keep_rest(self, backend) -> None:
        if getattr(backend, "transmitter", None) is None or self._tx_rest_done:
            return
        if self._waits(self._tx_rest_not_before, TX_WISH_RETRY_MAX_S):
            return
        level = TX_REST_LEVEL_DBM
        current = backend.tx_level_dbm
        if current is not None and level < current:
            backend.set_tx_level(level)
        self._tx_confirmed = None
        self._tx_wanted = None
        self._tx_retry = (None, 0.0)
        self._tx_wish_logged.clear()
        outcome, why = await self._send_wish(lora_rf.tx_lowest(level), None, level)
        logged = (outcome, "" if outcome == "accepted" else _kind(why))
        if outcome == "accepted":
            if current is None:
                backend.set_tx_level(level)
            self.tx_wish["accepted"] += 1
            self._tx_rest_done = True
            if logged != self._tx_rest_logged:
                typical, tx_attenuation = self.tx_wish["typical_dbm"], self.tx_wish["tx_attenuation_db"]
                log.info("lora-rf: transmitting is off: the wish for the lowest power is accepted (the transmit attenuator at "
                         "%s, %s %s at the SMA%s)", _text(tx_attenuation, "dB"), self._worth_of_wish(), _text(typical, "dBm"),
                         f"; {why}" if why else "")
        else:
            self._tx_rest_not_before = self._clock() + TX_WISH_RETRY_S.get(outcome or "", TX_WISH_RETRY_DEFAULT_S)
            if logged != self._tx_rest_logged:
                log.warning("lora-rf: transmitting is off, but the wish for the lowest power is not accepted (%s): %s;"
                            " again in a while", outcome or "no answer", why)
        self._tx_rest_logged = logged

    async def tx_prepare(self, channel: ChannelSpec, airtime_ms: float, wait_s: float) -> None:
        wait_s = max(wait_s, 0.0)
        until = self._clock() + min(wait_s, SAVE_HOLD_S + TX_PREPARE_MAX_S) + self._tx_end_s(airtime_ms / 1000.0)
        self._tx_active_until = max(self._tx_active_until, until)
        loop = asyncio.get_running_loop()
        end = loop.time() + wait_s
        saving = self._saving
        if saving is not None:
            hold = min(SAVE_HOLD_S, wait_s)
            if hold <= 0:
                return
            try:
                await wait_for(saving.wait(), hold)
            except asyncio.TimeoutError:
                return
        await self._prepare_power(channel, max(0.0, end - loop.time()))

    @staticmethod
    def _tx_end_s(seconds: float) -> float:
        return SAVE_TX_START_S + seconds * SAVE_TX_FACTOR + SAVE_TX_QUIET_S

    async def _prepare_power(self, channel: ChannelSpec, wait_s: float) -> None:
        if not self._transmits() or self._tx_kick is None or self._tx_round is None:
            return
        power = float(channel.params.tx_power)
        if self.tx_confirmed(power):
            return
        plan = self._plan_powers()
        if plan and power not in plan:
            return
        self._tx_wanted = power
        loop = asyncio.get_running_loop()
        end = loop.time() + min(max(wait_s, 0.0), TX_PREPARE_MAX_S)
        for _ in range(TX_PREPARE_ROUNDS):
            asked, not_before = self._tx_retry
            if asked == power and self._waits(not_before, TX_WISH_RETRY_MAX_S):
                return
            self._tx_round.clear()
            self._kick()
            remaining = end - loop.time()
            if remaining <= 0:
                return
            try:
                await wait_for(self._tx_round.wait(), remaining)
            except asyncio.TimeoutError:
                return
            if self.tx_confirmed(power):
                return

    def _controller_gate(self, channel: ChannelSpec, seconds: float) -> Optional[str]:
        power = float(channel.params.tx_power)
        if power != self._tx_wanted:
            self._tx_wanted = power
            self._kick()
        reason = self._controller_refuses(seconds)
        if reason is None and not self.tx_confirmed(power):
            self._kick()
            reason = f"lora-rf has not confirmed {power:g} dBm at the SMA yet (the wish to transmit)"
        return reason

    def _controller_refuses(self, seconds: float) -> Optional[str]:
        state, error = self._rf
        if error or state is None:
            return error or "the service lora-rf gives no state"
        written = _num(state.get("time_unix_s"))
        if written is None or self._clock() - written > TX_RF_MAX_AGE_S:
            return (f"the state of lora-rf is older than {TX_RF_MAX_AGE_S:g} s: a restart of the controller would not be "
                    "seen in time")
        if _dict(state.get("controller")).get("read") is not True:
            return "lora-rf did not read the controller in its last round"
        meas = lora_rf.record(state, lora_rf.MEASUREMENTS)
        mode = meas.get("tx_state")
        if mode is None:
            return "lora-rf did not read the measurements of the controller in its last round"
        if mode not in (0, 1):
            return f"the controller does not allow transmitting ({english.choice(english.RF_TX_STATES, mode)})"
        longest = _num(meas.get("max_packet_s"))
        if longest is None or seconds > longest:
            return f"a packet of {seconds:.1f} s is longer than the controller allows now ({_text(longest, 's')})"
        allowed = _num(meas.get("airtime_allowed_pct"))
        if allowed is None:
            return "the controller gives no airtime allowed per hour"
        own = self.airtime_last_hour_s()
        controller = (_num(meas.get("airtime_a_pct")) or 0.0) / 100.0 * HOUR_S
        used = max(own, controller)
        if used + seconds > HOUR_S * allowed / 100.0:
            return (f"{used + seconds:.1f} s of airtime in the last hour would be more than the {allowed:g} % the "
                    f"controller allows now ({HOUR_S * allowed / 100.0:.0f} s)")
        return None

    def _read_pwr_file(self) -> tuple[Optional[dict[str, Any]], str]:
        try:
            state, error = self._read_pwr(self.path, now=self._clock, max_age_s=self.max_age_s)
        except Exception as exc:
            return None, f"the state file of lora-pwr cannot be read: {type(exc).__name__}: {requests.error_text(exc)}"
        return state, english.pwr_read_error(error)

    def _apply_pwr(self, state: Optional[dict[str, Any]], error: str) -> None:
        self._current = (state if state is not None else self._current[0], error)
        if _kind(error) != self._last_logged_error:
            if error:
                log.warning("lora-pwr: %s; oeHoe limits transmitting itself (packets of at most %.0f s, at most "
                            "%.0f %% airtime per hour)", error, pwr_limits.MAX_PACKET_S, pwr_limits.MAX_AIRTIME_PCT)
            elif self._last_logged_error is not None:
                log.info("lora-pwr: the state file is read again")
            self._last_logged_error = _kind(error)
        good = self._good()
        if good is not None and isinstance(good.get("rf_en"), bool):
            self._pass_rf_power(good["rf_en"])

    def _pass_rf_power(self, on: bool) -> None:
        rf_power = getattr(self._backend, "rf_power", None)
        if rf_power is None:
            return
        try:
            rf_power(on)
        except Exception:
            log.exception("Passing RF_EN to the backend failed")

    def _good(self) -> Optional[dict[str, Any]]:
        state, error = self._current
        return state if not error else None

    def _remember(self, now: float) -> None:
        t = self._good() or {}
        temps = _dict(t.get("temperature"))
        rails = _dict(t.get("rails"))

        def power(rail: str) -> Optional[float]:
            r = _dict(rails.get(rail))
            v, a = _num(r.get("voltage_v")), _num(r.get("current_a"))
            return None if v is None or a is None else v * a

        noise = {}
        radios = self._radios()
        for radio in radios:
            keys = NOISE_KEYS.get(str(radio.get("channel")))
            if keys:
                floor, median = _num(radio.get("noise_floor_dbm")), _num(radio.get("noise_median_dbm"))
                connector = _num(radio.get("noise_floor_connector_dbm"))
                noise[keys[0]] = connector
                noise[keys[1]] = None if None in (floor, median, connector) else median + connector - floor
        current = _num(_dict(rails.get("5V_RF")).get("current_a"))
        if current is not None:
            self._rf_current.append((now, current))
        rf = self._rf_good()
        peaks = lora_rf.record(rf, lora_rf.PEAKS)
        highest = (_num(peaks.get("in_band_max_dbm")), _num(peaks.get("wide_band_max_dbm")))
        if highest != (None, None):
            self._rf_peaks.append((now, highest))
        self._log_stuck(radios)
        chain = lora_rf.record(rf, lora_rf.RX_LEVELS)
        new, self._antenna_new = self._antenna_new, None
        forward, self._forward_new = self._forward_new, None
        values = {"pi_converter": _num(temps.get("pi_converter_c")), "usb_port": _num(temps.get("usb_port_c")), "tx_amplifier": _num(temps.get("tx_amplifier_c")),
                  "controller": _num(lora_rf.record(rf, lora_rf.NOW).get("controller_temp_c")),
                  "clock_chip": _num(_dict(t.get("pi")).get("clock_temp_c")),
                  "fan_rpm": _num(_dict(t.get("fan")).get("speed_rpm")),
                  "p_15v": power("15V"), "p_5v_pi": power("5V_PI"), "p_5v_rf": power("5V_RF"),
                  "p_board": _board_power({rail: power(rail) for rail, _ in RAILS}), **noise,
                  "rx_attenuation": _num(chain.get("rx_attenuation_db")),
                  "antenna_vswr": None if new is None else antenna.chart_vswr(new), "forward": forward,
                  "soc": _num(_dict(t.get("pi")).get("soc_temp_c")), **self._copies_increase(radios)}
        for history in self.histories:
            history.add(now, values)
        self._settle_strong(now, radios)
        if self._health_at is None or not 0.0 <= now - self._health_at < HEALTH_S:
            self._health_at = now
            try:
                self._watch_health(now, radios)
                self._health_failed = False
            except Exception:
                if not self._health_failed:
                    log.exception("The overall state of the stack could not be made")
                self._health_failed = True
        self._keep_files(now)

    def _keep_files(self, now: float) -> None:
        def ago(written: Optional[float], least: float) -> bool:
            return written is None or not 0.0 <= now - written < least

        if self._antenna_behind and ago(self._antenna_written, ANTENNA_KEEP_S):
            self._keep_antenna()
        if self._strong_behind and ago(self._strong_written, STRONG_KEEP_S):
            self._keep_strong()
        if self._health_file is not None and ago(self._health_written, HEALTH_KEEP_S if self._health_behind else HEALTH_ANYWAY_S):
            self._keep_health()
        if self._history_file is not None and ago(self._history_written, HISTORY_KEEP_S):
            self._keep_history()

    def _keep_history(self) -> None:
        now = self._history_written = self._clock()
        if self._history_file is not None and self.minutes.buckets:
            self._write_json(self._history_file, {"saved": now, "histories": [history.kept() for history in self.histories]})

    def _resume_history(self) -> None:
        now = self._history_written = self._clock()
        if self._history_file is None:
            return
        try:
            data = _dict(json.loads(self._history_file.read_text(encoding="utf-8")))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            log.warning("%s cannot be read (%s): the charts begin again", self._history_file.name, type(exc).__name__)
            return
        histories = data.get("histories")
        for history, kept in zip(self.histories, histories if isinstance(histories, list) else ()):
            history.restore(kept, now, _num(data.get("saved")))


    def _watch_health(self, now: float, radios: list[dict[str, Any]]) -> None:
        groups = self._groups(now)
        snapshot = self._snapshot(now, radios)
        found = [*checks.antenna_findings(snapshot), *health.collect(groups, checks.GROUP_CHECK, checks.GROUP_SOURCE),
                 *checks.findings(snapshot), *self._settings_findings()]
        opened, over = self.health.update(now, found, checks.rows(snapshot), checks.silent(snapshot))
        for event in opened:
            log.warning("%s, %s: %s%s", health.WORDS[event.tone], health.NAMES[event.check].lower(), english.sentence(event.text),
                        f" {event.todo}" if event.todo else "")
        for event in over:
            log.info("%s after %s, %s: %s", "No longer measured" if event.lost else "Over",
                     english.duration(max(0.0, event.seen - event.since)), health.NAMES[event.check].lower(),
                     english.sentence(event.told))
        if opened or over:
            self._health_behind = True

    def _snapshot(self, now: float, radios: list[dict[str, Any]]) -> checks.Snapshot:
        pwr, rf = self._good(), self._rf_good()
        status, controller = lora_rf.record(rf, lora_rf.STATUS), _dict(_dict(rf).get("controller"))
        for radio in radios:
            self._hangs[str(radio.get("channel"))].see(now, _num(radio.get("hangs")))
        for name, value in (("tx_errors", sum(_num(r.get("tx_errors")) or 0 for r in radios) if radios else None),
                            ("held_back", self.held_back - self._held_for_save),
                            ("bus_errors", _num(status.get("bus_error_count"))),
                            ("restarts", _num(controller.get("restarts")))):
            self._rises[name].see(now, value)

        temps = _dict(_dict(pwr).get("temperature"))
        read = [(label, value) for key, label, _ in TEMPERATURES if (value := _num(temps.get(f"{key}_c"))) is not None]
        noise = [r.get("noise_floor_connector_dbm") for r in sorted(radios, key=lambda r: not r.get("receives"))]
        transmits, off = self._tx_state()
        stopped = self._tx_stopped() if transmits else None
        if stopped is not None:
            self._rises["held_back"].forget()
        listens_to = getattr(self._backend, "listens_to", None)
        self.quiet.listens(listens_to() if callable(listens_to) else None)
        receives = any(r.get("state") in ("receiving", "mirror") for r in radios)
        asked, estimate = sorted(set(self._plan_powers())), self.antenna_estimate()
        shares = compare.missed((self.minutes, self.ten_minutes), now)
        return checks.Snapshot(
            now=now, runs_s=self._runs(now), radios=radios, radios_known=self._radios_known, reads=self._reads, pwr=pwr, rf=rf,
            transmits=transmits, tx_off=str(off.get("note") or ""), tx_stopped=stopped,
            asked_dbm=asked[0] if len(asked) == 1 else None, antenna=estimate, antenna_age_s=_age(estimate, now),
            sent=self._last_power, sent_age_s=_age(self._last_power, now), fan=self._fan_words(_dict(pwr)),
            warmest=max(read, key=lambda r: r[1], default=None), noise_dbm=next((v for v in noise if _num(v) is not None), None),
            apart=self.same.difference(now), missed=shares, misses=compare.misses_too_much(shares),
            power_off_db=self.sent_power.off() if transmits else None, power_known=self.sent_power.knows(),
            quiet=self.quiet.look(now, receives), quiet_known=receives and self.quiet.known,
            hangs={letter: rise.within(now) for letter, rise in self._hangs.items()},
            tx_errors=self._rises["tx_errors"].within(now),
            tx_errors_why=next((str(e["error"]) for r in radios if (e := _dict(r.get("last_tx_error"))).get("error")), ""),
            held_back=self._rises["held_back"].within(now), held_back_why=self._held_why,
            bus_errors=self._rises["bus_errors"].within(now),
            restarts=self._rises["restarts"].within(now))

    @staticmethod
    def _fan_words(t: dict) -> str:
        fan, current = _dict(t.get("fan")), stack_settings.pwr_current(t)
        rpm = _num(fan.get("speed_rpm"))
        if rpm:
            return f"the fan runs at {rpm:,.0f} rpm"
        if current.get("fan_cold_stop"):
            return "the fan stands still: everything is cold"
        return "" if not fan else "the fan is off (Settings)" if current.get("fan_mode") == "off" else "the fan stands still"

    def _settings_findings(self) -> list[health.Finding]:
        out = []
        line = self._save_line(self._clock())
        if line is not None and line["tone"] in health.RANK:
            again = ("" if self.save["state"] == "waiting" else
                     "Set the receive attenuator or the LEDs again under Settings: oeHoe then saves them again.")
            out.append(health.Finding(health.CONTROLLERS, "settings_save", line["tone"], line["text"].rstrip("."), again))
        for radio, line in self._frequency_lines():
            if line["tone"] in health.RANK:
                out.append(health.Finding(health.RECEIVERS, f"frequency_{radio['channel']}", line["tone"], line["text"].rstrip("."),
                                          "Set it under Settings, Frequency correction."))
        return out

    def _keep_health(self) -> None:
        self._health_written = self._clock()
        self._health_behind = self._health_file is not None and self._write_json(
            self._health_file, {**self.health.kept(), "traffic": self.quiet.kept()}) is not None

    def _resume_health(self) -> None:
        now = self._clock()
        self.health.start(now)
        self._health_written = now
        if self._health_file is None:
            return
        try:
            data = json.loads(self._health_file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            log.warning("%s cannot be read (%s): what was found before this start is gone", self._health_file.name,
                        type(exc).__name__)
            return
        self.health.restore(data)
        self.quiet.restore(_dict(data).get("traffic"))

    def _settle_strong(self, now: float, radios: list[dict[str, Any]]) -> None:
        listening: dict[str, list[str]] = {}
        for radio in radios:
            channel = radio.get("modem") or radio.get("second_receiver_of")
            if channel:
                listening.setdefault(str(channel), []).append(str(radio.get("channel")))
        levels = getattr(self._backend, "channel_levels", None) or (lambda since, until: [])
        points, over = self.strong.settle(now, listening, levels, self._response_s())
        for at, key, level, count in points:
            for history in self.histories:
                history.point(at, key, level, count)
        changed = bool(over)
        for event in over:
            if event.group == "in":
                log.info("%s", strong.log_line(event))
        for radio in radios:
            letter, since = str(radio.get("channel")), radio.get("hang_since") or _dict(radio.get("last_hang")).get("utc")
            if since is None or since == self._hang_seen.get(letter):
                continue
            event = self.strong.hang(letter, since)
            if event is None and 0.0 <= now - since < HANG_WAIT_S:
                continue
            self._hang_seen[letter] = since
            if event is not None:
                changed = True
                log.warning("Radio %s began to hang within 2 s of a strong signal that was no message (%.1f dBm at the "
                            "antenna, %s)", letter, event.level_dbm, strong.where(event))
        self._strong_behind = self._strong_behind or changed

    def _keep_strong(self) -> None:
        self._strong_written, self._strong_behind = self._clock(), False
        if self._strong_file is not None:
            self._write_json(self._strong_file, {"events": self.strong.kept()})

    def _response_s(self) -> Optional[float]:
        return _num(lora_rf.record(self._rf_good(), lora_rf.RX_SETTINGS).get("response_time_s"))

    def _resume_strong(self) -> None:
        path = self._strong_file
        if path is None:
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            log.warning("%s cannot be read (%s): the strong signals of before this start are gone", path.name,
                        type(exc).__name__)
            return
        self.strong.restore(_dict(data).get("events"))
        now = self._clock()
        for group, key in strong.POINTS.items():
            for event in self.strong.recent(group, now):
                for history in self.histories:
                    if history.points_until is not None and event.utc <= history.points_until:
                        continue
                    if now - history.length * history.step_s < event.utc <= now:
                        history.point(event.utc, key, event.level_dbm, 1, kept_over_restart=True)

    @staticmethod
    def _copies(radios: list[dict[str, Any]]) -> Optional[dict[str, int]]:
        for radio in radios:
            copies = radio.get("copies")
            if isinstance(copies, dict) and all(isinstance(copies.get(name), int) for name in COPY_COUNTERS):
                return {name: int(copies.get(name) or 0) for name in (*COPY_COUNTERS, "while_busy")}
        return None

    def _copies_increase(self, radios: list[dict[str, Any]]) -> dict[str, float]:
        counters = self._copies(radios)
        if counters is None:
            return {}
        last, self._copies_last = self._copies_last, counters
        if last is None:
            return {}
        if (counters["both"] < last["both"] or counters["only_first"] < last["only_first"]
                or counters["both"] + counters["only_second"] < last["both"] + last["only_second"]):
            increase = {name: counters[name] for name in COPY_COUNTERS}
        else:
            increase = {name: counters[name] - last[name] for name in COPY_COUNTERS}
        return {f"copies_{name}": float(value) for name, value in increase.items()}

    def _log_stuck(self, radios: list[dict[str, Any]]) -> None:
        for radio in radios:
            stuck = radio.get("last_stuck")
            if not isinstance(stuck, dict) or stuck.get("logged") is False:
                continue
            key = str(radio.get("channel"))
            moments = []
            if stuck.get("first"):
                moments.append(("start", stuck.get("utc"), "seems to hang (its first step)"))
            if stuck.get("outcome"):
                moments.append(("end", stuck.get("outcome_utc"), f"after its steps: {stuck['outcome']}"))
            for kind, at, what in moments:
                if at is None or self._stuck_logged.get((key, kind)) == at:
                    continue
                self._stuck_logged[(key, kind)] = at
                peaks = ""
                if self._rf_peaks:
                    peaks = ("; the highest level in band/wide band per second (dBm at the antenna, as the controller measured it): "
                             + _runs_text(list(self._rf_peaks), lambda v: "/".join("-" if x is None else f"{x:g}"
                                                                                   for x in v)))
                log.warning("Radio %s %s; 5V_RF per second, the last %d s (mA): %s%s", key, what,
                            len(self._rf_current), _runs_text(list(self._rf_current), lambda a: f"{a * 1000:.0f}"),
                            peaks)

    def _radios(self) -> list[dict[str, Any]]:
        if self._backend is None:
            return []
        try:
            radios = list(self._backend.status().get("radios") or [])
        except Exception:
            if self._radios_known:
                log.exception("The state of the radios could not be read")
            self._radios_known = False
            return []
        self._radios_known = True
        return radios


    def limits(self) -> tuple[bool, Optional[float], Optional[float], str]:
        state, error = self._current
        if error:
            return False, pwr_limits.MAX_PACKET_S, pwr_limits.MAX_AIRTIME_PCT, f"oeHoe itself: {error}"
        t = state or {}
        rule = _dict(t.get("tx_limit"))
        level = t.get("state")
        if rule.get("stop_tx") is True or level in (pwr_limits.RF_OFF, pwr_limits.SHUTDOWN):
            return True, None, None, f"lora-pwr: {english.pwr_state(level)}, transmitting stopped"
        if rule.get("active") is True or level == pwr_limits.REDUCE:
            longest = _num(rule.get("max_packet_s")) or pwr_limits.MAX_PACKET_S
            share = _num(rule.get("max_airtime_pct")) or pwr_limits.MAX_AIRTIME_PCT
            return False, longest, share, f"lora-pwr: {english.pwr_state(level)}"
        return False, None, None, ""

    def airtime_last_hour_s(self, now: Optional[float] = None) -> float:
        now = self._clock() if now is None else now
        with self._airtime_lock:
            while self._airtime and self._airtime[0][0] < now - HOUR_S:
                self._airtime.popleft()
            return sum(seconds for _, seconds in self._airtime)

    def _limit_refuses(self, seconds: float) -> Optional[str]:
        stop, longest, share, why = self.limits()
        if stop:
            return why
        if longest is not None and seconds > longest:
            return f"a packet of {seconds:.1f} s is longer than {longest:g} s ({why})"
        if share is not None:
            used = self.airtime_last_hour_s()
            if used + seconds > HOUR_S * share / 100.0:
                return (f"{used + seconds:.1f} s of airtime in the last hour would be more than {share:g} % "
                        f"({HOUR_S * share / 100.0:.0f} s; {why})")
        return None

    def _tx_stopped(self) -> Optional[tuple[str, str]]:
        reason, tone = self._limit_refuses(0.0) or self._controller_refuses(0.0), "bad"
        power = self._wanted_power()
        if reason is None and power is not None and not self.tx_confirmed(power):
            reason = f"lora-rf has not confirmed {power:g} dBm at the SMA yet"
        controller = _dict(_dict(self._rf_good()).get("controller"))
        if controller and controller.get("read") is not True:
            tone = _unread_says(controller.get("reason"))[0]
        return None if reason is None else (tone, reason)

    def _tx_blocked(self) -> Optional[tuple[str, str]]:
        return self._tx_stopped() if self._limit_refuses(0.0) or self._controller_refuses(0.0) else None

    def tx_gate(self, channel: ChannelSpec, airtime_ms: float) -> Optional[str]:
        seconds = airtime_ms / 1000.0
        reason = self._limit_refuses(seconds)
        saves = reason is None and self._transmits() and self._saving is not None
        if saves:
            reason = "the controller is saving its settings, with the transmit power at its lowest"
        elif reason is None and self._transmits():
            reason = self._controller_gate(channel, seconds)
        now = self._clock()
        if reason:
            self.held_back += 1
            self.last_held_back = reason
            if saves:
                self._held_for_save += 1
            else:
                self._held_why = reason
            self._tx_active_until = now + SAVE_TX_QUIET_S
        else:
            self._tx_active_until = now + self._tx_end_s(seconds)
        return reason

    def tx_done(self, channel: ChannelSpec, airtime_ms: float) -> None:
        now = self._clock()
        with self._airtime_lock:
            self._airtime.append((now, airtime_ms / 1000.0))
        if channel is not None:
            self._sent_on.append(int(channel.params.frequency))
        self._tx_active_until = now + SAVE_TX_QUIET_S
        self.strong.own_packet(now - airtime_ms / 1000.0, now,
                               self._letter(str(getattr(self._backend, "transmitter", None) or "")))


    async def apply_settings(self, group: Any, values: Any) -> dict[str, Any]:
        if group == IDLE_GROUP:
            return self._changed(group, await self._apply_idle(values))
        if group == FREQUENCY_GROUP:
            return self._changed(group, await self._apply_frequency(values))
        if group == ANTENNA_GROUP:
            return self._changed(group, self._apply_antenna(values))
        if group == "leds" and isinstance(values, dict):
            values = self._leds_for_both(values)
        if group == "fan" and isinstance(values, dict) and "fan_fixed_pct" in values and "fan_mode" not in values:
            mode = stack_settings.pwr_current(self._good()).get("fan_mode")
            values = {**values, "fan_mode": mode} if mode is not None else values
        try:
            planned = stack_settings.plan(group, values)
        except stack_settings.SettingError as exc:
            return self._changed(group, {"state": "refused", "lines": [{"text": f"Not sent: {exc}.", "tone": "bad"}]})
        if any(message.get("mode") == stack_settings.TX_LEDS for _, message in planned if message["request"] == "leds"):
            older = stack_settings.tx_leds_missing(self._rf_good(), self._good())
            if older:
                return self._changed(group, {"state": "refused", "lines": [{
                    "text": f"Not sent: the boards do not know this mode of the LEDs yet. It needs {_listed(older)}.",
                    "tone": "bad"}]})
        lines: list[dict[str, Any]] = []
        done = taken = 0
        saving = False
        async with self._lock():
            for target, message in planned:
                answer = await self._ask(target, message)
                lines.append(self._answer_line(target, message, answer))
                if answer.result not in ("accepted", "uncertain"):
                    continue
                done += answer.result == "accepted"
                taken += 1
                if target == "rf" and message["request"] in ("rx_settings", "leds"):
                    saving = True
                    self.save.update(state="waiting", due=self._clock() + SAVE_DELAY_S, tries=0, why="", notes=[],
                                     limited=False)
        if saving:
            self._keep_save(True)
            lines.append({"text": f"The controller keeps it after a restart once it is saved, {SAVE_DELAY_S:g} s after the "
                                  "last change.", "tone": "muted"})
        await asyncio.sleep(SETTLE_S)
        await self._read_files()
        state = "done" if done == len(planned) else ("partly" if taken else "failed")
        return self._changed(group, {"state": state, "lines": lines})

    def _leds_for_both(self, values: dict[str, Any]) -> dict[str, Any]:
        rf, pwr = stack_settings.rf_current(self._rf_good()), stack_settings.pwr_current(self._good())
        if not stack_settings.leds_differ(rf, pwr):
            return values
        shown = {key: rf[key] for key in ("led_mode", "led_brightness_pct") if rf.get(key) is not None}
        if shown.get("led_mode") == stack_settings.TX_LEDS and stack_settings.tx_leds_missing(self._rf_good(),
                                                                                              self._good()):
            del shown["led_mode"]
        return {**shown, **values}

    def _lock(self) -> asyncio.Lock:
        if self._settings_lock is None:
            self._settings_lock = asyncio.Lock()
        return self._settings_lock

    def _changed(self, group: Any, result: dict[str, Any]) -> dict[str, Any]:
        self.last_change = dict(result, group=str(group)[:20], at=self._clock())
        text = "; ".join(line["text"] for line in result["lines"] if line.get("tone") != "muted")
        if result["state"] == "done":
            log.info("Settings changed on the page: %s", text)
        else:
            log.warning("Settings on the page, %s: %s", result["state"], text)
        return result

    @staticmethod
    def _what(message: dict[str, Any]) -> str:
        def value(key: str) -> str:
            v = message[key]
            if isinstance(v, str):
                return v.replace("_", " ")
            return f"{v:g}{english.unit(key)}"

        request = message.get("request")
        if request == "rx_settings":
            parts = [f"{english.label(k).removeprefix('the ')} {value(k)}"
                     for k in message if k not in ("format", "request")]
            return "the receive attenuator with " + ", ".join(parts)
        if request == "leds":
            mode = {"on": "on", "off": "off", "warnings": "on warnings only",
                    stack_settings.TX_LEDS: "on while transmitting and on warnings"}.get(message.get("mode"), "")
            brightness = f"at {value('brightness_pct')}" if "brightness_pct" in message else ""
            return " ".join(part for part in ("the LEDs", mode, brightness) if part)
        if request == "fan_mode":
            speed = f"{message['fan_fixed_pct']:g}{_PCT}" if "fan_fixed_pct" in message else ""
            if message["mode"] == "fixed":
                return "the fan at " + (f"a fixed {speed}" if speed else "its fixed speed")
            return f"the fan {value('mode')}" + (f", the fixed speed {speed}" if speed else "")
        if request == "fan_min":
            return f"the lowest fan speed {value('fan_min_pct')}"
        if request == "antenna_checked":
            return "the antenna and its cable were looked at"
        return str(request)

    def _answer_line(self, target: str, message: dict[str, Any], answer: requests.Answer) -> dict[str, Any]:
        board = {"rf": "RF board", "pwr": "Power board"}[target]
        what = self._what(message)
        notes = f" ({'; '.join(answer.notes)})" if answer.notes else ""
        answer.why = answer.why or "without a reason"
        if answer.result == "accepted":
            return {"text": f"{board}: {what}: done{notes}.", "tone": "good"}
        if answer.result == "uncertain":
            return {"text": f"{board}: {what}: sent, but the result is not certain ({answer.why}).", "tone": "warn"}
        if answer.result in ("refused", "error"):
            return {"text": f"{board}: {what}: {answer.result}, {answer.why}.", "tone": "bad"}
        return {"text": f"{board}: {what}: not sent, {answer.why}.", "tone": "bad"}

    async def _saves(self) -> None:
        while True:
            await asyncio.sleep(SAVE_CHECK_S)
            due = self.save["due"]
            if due is None or self._waits(due, SAVE_LIMIT_RETRY_S):
                continue
            try:
                await self.save_settings()
            except Exception as exc:
                log.exception("Saving the settings on the controller failed")
                self.save["tries"] += 1
                why = f"an error in oeHoe ({type(exc).__name__})"
                if self.save["tries"] < SAVE_TRIES:
                    self.save.update(state="waiting", due=self._clock() + SAVE_RETRY_S, why=why)
                else:
                    self.save.update(state="failed", due=None, why=why)

    async def save_settings(self) -> None:
        async with self._lock():
            due = self.save["due"]
            if due is None or self._waits(due, SAVE_LIMIT_RETRY_S):
                return
            self.save["state"] = "saving"
            if not await self._tx_pause():
                self.save.update(state="waiting", due=self._clock() + SAVE_BUSY_S,
                                 why=f"the transmitter had no pause in {SAVE_TX_WAIT_S:g} s")
                log.info("lora-rf: the settings of the controller are not saved yet: the transmitter had no pause in "
                         "%.0f s; again in %.0f s", SAVE_TX_WAIT_S, SAVE_BUSY_S)
                return
            saving = self._saving = asyncio.Event()
            self.save["sent"] += 1
            answer: Optional[requests.Answer] = None
            try:
                answer = await self._ask("rf", stack_settings.save())
            finally:
                if not self._power_untouched(answer):
                    self._tx_again()
                self._saving = None
                saving.set()
            now = self._clock()
            limited = self.save["limited"]
            self.save.update(at=now, why=answer.why, notes=answer.notes, limited=False)
            if answer.result == "accepted":
                self.save.update(state="saved", due=None, tries=0)
                self._keep_save(False)
                log.info("lora-rf: the settings of the controller are saved%s",
                         f" ({'; '.join(answer.notes)})" if answer.notes else "")
                return
            if answer.result == "uncertain":
                self.save.update(state="uncertain", due=None, tries=0)
                self._keep_save(False)
                log.warning("lora-rf: saving the settings of the controller is not certain: %s", answer.why)
                return
            if answer.code == "save_too_soon":
                wait = _num(answer.reason.get("interval_s")) or 60.0
                self.save.update(state="waiting", due=now + min(wait, SAVE_LIMIT_RETRY_S))
                return
            if answer.code == "save_daily_limit":
                self.save.update(state="waiting", due=now + SAVE_LIMIT_RETRY_S, limited=True)
                (log.info if limited else log.warning)(
                    "lora-rf: the settings of the controller are not saved yet: %s; again in %.0f minutes", answer.why,
                    SAVE_LIMIT_RETRY_S / 60)
                return
            self.save["tries"] += 1
            if self.save["tries"] < SAVE_TRIES:
                wait = SAVE_BUSY_S if answer.code == "controller_busy_writing" else SAVE_RETRY_S
                self.save.update(state="waiting", due=now + wait)
                log.info("lora-rf: the settings of the controller are not saved yet (%s); again in %.0f s",
                         answer.why, wait)
            else:
                self.save.update(state="failed", due=None)
                log.warning("lora-rf: the settings of the controller are not saved after %d tries: %s",
                            self.save["tries"], answer.why)

    @staticmethod
    def _power_untouched(answer: Optional[requests.Answer]) -> bool:
        if answer is None:
            return False
        if answer.result == "accepted":
            return "tx_settings_lowest" not in answer.note_codes
        return answer.result == "refused" and answer.code in SAVE_POWER_UNTOUCHED

    def keep_in(self, folder: Path) -> None:
        self._save_file = Path(folder) / SAVE_FILE
        self._idle_file = Path(folder) / IDLE_FILE
        self._frequency_file = Path(folder) / FREQUENCY_FILE
        self._antenna_file = Path(folder) / ANTENNA_FILE
        self._strong_file = Path(folder) / STRONG_FILE
        self._health_file = Path(folder) / HEALTH_FILE
        self._history_file = Path(folder) / HISTORY_FILE

    def _write_json(self, path: Path, data: dict[str, Any]) -> Optional[str]:
        tmp = None
        try:
            fd, tmp = tempfile.mkstemp(prefix=f".{path.stem}-", dir=str(path.parent))
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(dict(data, changed_utc=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self._clock()))), fh)
            os.replace(tmp, path)
            return None
        except OSError as exc:
            if tmp is not None:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
            why = errno.errorcode.get(exc.errno or 0, type(exc).__name__)
            log.warning("%s cannot be written: %s", path.name, why)
            return why

    def _keep_save(self, waiting: bool) -> None:
        path = self._save_file
        if path is None:
            return
        if waiting:
            self._write_json(path, {"waiting": True})
            return
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            log.warning("%s cannot be removed: %s", path.name, errno.errorcode.get(exc.errno or 0, type(exc).__name__))


    def _idle_info(self) -> Optional[dict[str, Any]]:
        idle_info = getattr(self._backend, "idle_info", None)
        if idle_info is None or getattr(self._backend, "set_idle", None) is None:
            return None
        try:
            return idle_info()
        except Exception:
            log.exception("The backend could not say what radio A does between its packets")
            return None

    async def _apply_idle(self, values: Any) -> dict[str, Any]:
        set_idle = getattr(self._backend, "set_idle", None)
        choices = dict(IDLE_CHOICES)
        if set_idle is None:
            return {"state": "refused", "lines": [{"text": "Not changed: this board runs no radio between packets.",
                                                    "tone": "bad"}]}
        if not isinstance(values, dict) or not values:
            return {"state": "refused", "lines": [{"text": "Not changed: no setting given.", "tone": "bad"}]}
        unknown = [english.shown(str(key)) for key in values if key != "idle"]
        if unknown:
            return {"state": "refused", "lines": [{"text": f"Not changed: {', '.join(unknown[:3])} is not a setting "
                                                            "of this group.", "tone": "bad"}]}
        mode = values["idle"]
        if not isinstance(mode, str) or mode not in choices:
            return {"state": "refused", "lines": [{"text": f"Not changed: {english.shown(mode)} is not one of "
                                                            f"{', '.join(choices)}.", "tone": "bad"}]}
        try:
            await set_idle(mode)
        except Exception as exc:
            log.exception("Radio A could not change what it does between its packets")
            return {"state": "failed", "lines": [{"text": f"Radio A: not changed, an error in oeHoe "
                                                           f"({type(exc).__name__}).", "tone": "bad"}]}
        lines = [{"text": f"Radio A between its packets: {choices[mode].lower()}: done.", "tone": "good"}]
        why = self._write_json(self._idle_file, {"idle": mode}) if self._idle_file is not None else None
        if why:
            lines.append({"text": f"oeHoe could not keep it for its next start ({why}): after a restart radio A does "
                                  "what the board profile says.", "tone": "warn"})
        info = self._idle_info() or {}
        if info.get("own_channel"):
            lines.append({"text": f"Radio A receives a channel of its own now ({info['own_channel']}): this applies "
                                  "once channel A is off (Radios, on the tab Settings).", "tone": "muted"})
        return {"state": "partly" if why else "done", "lines": lines}

    async def _resume_idle(self) -> None:
        path, set_idle = self._idle_file, getattr(self._backend, "set_idle", None)
        if path is None or set_idle is None:
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            log.warning("%s cannot be read (%s): radio A does what the board profile says between its packets",
                        path.name, type(exc).__name__)
            return
        mode = data.get("idle") if isinstance(data, dict) else None
        try:
            await set_idle(mode)
        except ValueError:
            log.warning("%s holds no mode oeHoe knows: radio A does what the board profile says between its packets",
                        path.name)
            return
        log.info("Radio A between its packets: %s (the choice on the tab)", dict(IDLE_CHOICES).get(mode, mode).lower())


    def _frequency_info(self) -> dict[str, dict[str, Any]]:
        info = getattr(self._backend, "frequency_info", None)
        if info is None or getattr(self._backend, "set_frequency_corrections", None) is None:
            return {}
        try:
            return info()
        except Exception:
            log.exception("The backend could not say how the frequency of its radios is corrected")
            return {}

    async def _apply_frequency(self, values: Any) -> dict[str, Any]:
        info = self._frequency_info()

        def refused(why: str) -> dict[str, Any]:
            return {"state": "refused", "lines": [{"text": f"Not changed: {why}.", "tone": "bad"}]}

        if not info:
            return refused("this board has no radio whose frequency oeHoe can correct")
        if not isinstance(values, dict) or not values:
            return refused("no setting given")
        unknown = [english.shown(str(key)) for key in values if key not in info]
        if unknown:
            return refused(f"{', '.join(unknown[:3])} is not a setting of this group")
        problem = None
        try:
            await self._backend.set_frequency_corrections(values)
        except ValueError:
            most = getattr(self._backend, "max_frequency_correction_hz", 0)
            return refused(f"a correction is a whole number of Hz from -{most} to {most}")
        except Exception as exc:
            log.exception("A radio could not be set up again with the correction of its frequency")
            problem = f"an error in oeHoe ({type(exc).__name__})"
        info = self._frequency_info()
        for receiver, radio in info.items():
            if self._nodes is not None:
                self._nodes.set_correction(receiver, radio["correction_hz"])
        lines = [{"text": f"Radio {info[r]['channel']}: frequency correction {_hz(info[r]['correction_hz'])}: "
                          f"{'done' if problem is None else problem}.", "tone": "good" if problem is None else "bad"}
                 for r in values if r in info]
        why = (self._write_json(self._frequency_file, {"hz": {r: radio["correction_hz"] for r, radio in info.items()}})
               if self._frequency_file is not None else None)
        if why:
            lines.append({"text": f"oeHoe could not keep it for its next start ({why}): after a restart the frequency "
                                  "is corrected as before.", "tone": "warn"})
        return {"state": "failed" if problem else "partly" if why else "done", "lines": lines}

    async def _resume_frequency(self) -> None:
        path, info = self._frequency_file, self._frequency_info()
        if path is None or not info:
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            log.warning("%s cannot be read (%s): the frequency of the radios is not corrected", path.name,
                        type(exc).__name__)
            return
        kept = data.get("hz") if isinstance(data, dict) else None
        values = {r: hz for r, hz in kept.items() if r in info} if isinstance(kept, dict) else {}
        try:
            await self._backend.set_frequency_corrections(values)
        except ValueError:
            log.warning("%s holds no corrections oeHoe can use: the frequency of the radios is not corrected", path.name)
            return
        for receiver, radio in self._frequency_info().items():
            if radio["correction_hz"]:
                log.info("Radio %s: frequency correction %s (set on the tab)", radio["channel"],
                         _hz(radio["correction_hz"]))

    def _frequency_group(self, num: Callable[..., dict[str, Any]]) -> Optional[dict[str, Any]]:
        info = self._frequency_info()
        if not info:
            return None
        most = self._backend.max_frequency_correction_hz
        fields = [num(receiver, f"Radio {radio['channel']}", -most, most, FREQUENCY_STEP_HZ, "Hz", radio["correction_hz"], "")
                  for receiver, radio in info.items()]
        return {"id": FREQUENCY_GROUP, "section": "Receive", "title": "Frequency correction", "available": True, "why": "",
                "note": "Every radio has a crystal of its own, and so has every node: each is a little beside the "
                        "frequency it is set to. This is added to the frequency of a radio, for receiving and for "
                        "transmitting. A radio receives without loss up to a quarter of the bandwidth beside its sender "
                        "(15.6 kHz at 62.5 kHz), so a difference of a few kHz costs no message; in the middle of its "
                        "nodes it has the most room on both sides. The difference per node is on the tab Radios.",
                "status": [line for _, line in self._frequency_lines()], "fields": fields}

    def _frequency_lines(self) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        out = []
        for receiver, radio in self._frequency_info().items():
            name = f"Radio {radio['channel']}"
            middle = self._nodes.middle(receiver) if self._nodes is not None else None
            if middle is None:
                out.append((radio, {"text": f"{name}: what it should be is not known yet; that takes five frames each of five "
                                            "nodes heard directly.", "tone": "muted"}))
                continue
            best = round(middle["hz"] / FREQUENCY_STEP_HZ) * FREQUENCY_STEP_HZ
            fits = middle["low_hz"] <= radio["correction_hz"] <= middle["high_hz"]
            far = abs(middle["hz"] - radio["correction_hz"]) > middle["tolerance_hz"] / 2
            out.append((radio, {
                "text": f"{name}: the {middle['nodes']} nodes it hears directly ask for {_hz(best)} (most likely between "
                        f"{_hz(middle['low_hz'])} and {_hz(middle['high_hz'])}){'; what is set now fits' if fits else ''}.",
                "tone": "good" if fits else "warn" if far else "muted"}))
        return out


    def _apply_antenna(self, values: Any) -> dict[str, Any]:
        if values != {"antenna": ANTENNA_AGAIN}:
            return {"state": "refused", "lines": [{"text": "Not changed: the only choice is to learn the antenna again.",
                                                    "tone": "bad"}]}
        self._antennas.watches.clear()
        self._antenna_waits = None
        why = self._keep_antenna()
        lines = [{"text": f"oeHoe learns again what is normal, from the next {antenna.LEARN_PACKETS} packets of radio A: done.",
                  "tone": "good"}]
        if why:
            lines.append({"text": f"oeHoe could not keep that for its next start ({why}).", "tone": "warn"})
        return {"state": "partly" if why else "done", "lines": lines}

    def _keep_antenna(self) -> Optional[str]:
        self._antenna_written = self._clock()
        why = None if self._antenna_file is None else self._write_json(self._antenna_file, self._antennas.as_dict())
        self._antenna_behind = why is not None
        return why

    def _resume_antenna(self) -> None:
        if self._antenna_file is None:
            return
        try:
            data = json.loads(self._antenna_file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            log.warning("%s cannot be read (%s): oeHoe learns again what is normal for the antenna", self._antenna_file.name,
                        type(exc).__name__)
            return
        self._antennas.read(data)

    def _antenna_group(self, pick: Callable[..., dict[str, Any]]) -> dict[str, Any]:
        e, now = self._antenna_shown(), self._clock()
        if e is not None:
            status = [{"text": antenna.sentence(e), "tone": e["tone"]}]
            if checks.older(_age(e, now), self._runs(now), checks.OLD_S):
                status.append({"text": english.sentence(checks.age_text(_age(e, now), self._runs(now))), "tone": "muted"})
            if e["todo"]:
                status.append({"text": e["todo"], "tone": "muted"})
        elif self._tx_state()[0]:
            status = [{"text": f"Not measured yet: radio A has not sent a packet with at least "
                               f"+{antenna.MIN_FORWARD_DBM:g} dBm since the RF board started.", "tone": "muted"}]
        else:
            status = [{"text": "Not measured: the board can only measure the antenna when radio A transmits, and "
                               "transmitting is off.", "tone": "muted"}]
        return {"id": ANTENNA_GROUP, "section": "Transmit", "title": "Antenna", "available": True, "why": "",
                "note": "The RF board measures the antenna by itself, at every packet that radio A sends: how much of the power "
                        "comes back. There is nothing to fill in. oeHoe learns from the first "
                        f"{antenna.LEARN_PACKETS} packets what is normal for the antenna on the board, and warns when "
                        "that changes.",
                "status": status,
                "fields": [dict(pick("antenna", "Another antenna", [(ANTENNA_AGAIN, "Learn again")], None,
                                     "Only after a change on purpose: another antenna, cable or filter. oeHoe forgets "
                                     "what was normal, and learns it again from the next "
                                     f"{antenna.LEARN_PACKETS} packets."),
                                ask="Is there another antenna, cable or filter on the board? oeHoe then forgets what was "
                                    f"normal, and learns it again from the next {antenna.LEARN_PACKETS} packets.",
                                yes="Learn again")]}

    def _resume_save(self) -> None:
        path = self._save_file
        if path is None:
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError):
            data = {"waiting": True}
        if isinstance(data, dict) and data.get("waiting") is True:
            self.save.update(state="waiting", due=self._clock() + SAVE_DELAY_S, tries=0, why="", notes=[],
                             limited=False)
            log.info("A change of the receive attenuator or the LEDs was not saved on the controller yet when oeHoe stopped: "
                     "it is saved in %.0f s", SAVE_DELAY_S)

    async def _tx_pause(self) -> bool:
        loop = asyncio.get_running_loop()
        end = loop.time() + SAVE_TX_WAIT_S
        while True:
            now = self._clock()
            if self._tx_active_until - now > SAVE_TX_AHEAD_MAX_S:
                self._tx_active_until = now
            if now >= self._tx_active_until and not self._wish_busy:
                return True
            if loop.time() >= end:
                return False
            await asyncio.sleep(SAVE_PAUSE_CHECK_S)

    def _tx_again(self) -> None:
        self._tx_confirmed = None
        self._tx_retry = (None, 0.0)
        self._kick()

    def _save_line(self, now: float) -> Optional[dict[str, Any]]:
        s = self.save
        at = None if s["at"] is None else time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(s["at"]))
        notes = f": {'; '.join(s['notes'])}" if s["notes"] else ""
        if s["state"] == "saving":
            return {"text": "Saving the receive attenuator and the LEDs on the controller now.", "tone": "muted"}
        if s["state"] == "waiting" and s["limited"]:
            left = max(0.0, (s["due"] or now) - now)
            when = f"{left:.0f} s" if left < 90 else f"{math.ceil(left / 60):.0f} min"
            return {"text": f"Not saved on the controller yet: {s['why']}. oeHoe tries again in {when}; until it is saved, "
                            "the receive attenuator and the LEDs keep their setting only until the controller restarts.",
                    "tone": "warn",
                    "at_utc": at}
        if s["state"] == "waiting":
            left = max(0.0, (s["due"] or now) - now)
            last = f"; the last try: {s['why']}" if s["why"] else ""
            return {"text": f"Saving the receive attenuator and the LEDs on the controller in {left:.0f} s{last}.", "tone": "muted"}
        if s["state"] == "saved":
            return {"text": f"The receive attenuator and the LEDs are saved on the controller{notes}.", "tone": "good", "at_utc": at}
        if s["state"] == "uncertain":
            return {"text": f"Saving on the controller is not certain: {s['why']}.", "tone": "warn", "at_utc": at}
        if s["state"] == "failed":
            return {"text": f"Not saved on the controller: {s['why']}. The receive attenuator and the LEDs keep their setting "
                            "until the controller restarts.", "tone": "bad", "at_utc": at}
        return None

    def _settings_page(self) -> dict[str, Any]:
        rf_why, pwr_why = self._rf[1], self.error
        rf, pwr = stack_settings.rf_current(self._rf_good()), stack_settings.pwr_current(self._good())
        now = self._clock()

        def num(key: str, label: str, low: float, high: float, step: float, unit: str, value: Any,
                note: str) -> dict[str, Any]:
            return {"key": key, "label": label, "type": "number", "min": low, "max": high, "step": step,
                    "unit": unit, "value": value, "note": note}

        def pick(key: str, label: str, options: list[tuple[str, str]], value: Any, note: str) -> dict[str, Any]:
            return {"key": key, "label": label, "type": "choice", "instant": True, "value": value, "note": note,
                    "options": [{"value": v, "label": text} for v, text in options]}

        rx_ok = rf.get("mode") is not None
        g = stack_settings.RX_NUMBERS
        off = " Now off (0 dB), which is set on the command line of lora-rf." if rf.get("mode") == "off" else ""
        rx = {"id": "rx", "section": "Receive", "title": "Receive attenuator", "available": rx_ok,
              "why": "" if rx_ok else rf_why or "lora-rf does not show the settings of the receive attenuator",
              "note": "For both radios, set by the controller of the RF board.",
              "status": self._rx_status() if rx_ok else [],
              "fields": [pick("profile", "Profile", [("progressive", "Progressive"), ("normal", "Normal"),
                                                     ("conservative", "Conservative")], rf.get("profile"),
                              "In automatic mode: progressive (sensitive) attenuates later, with the level minus the "
                              "margin; conservative (robust) sooner, with the level plus the margin; normal with the "
                              "level itself.")],
              "more_title": "More settings of the receive attenuator",
              "more": [
                  pick("mode", "Mode", [("automatic", "Automatic"), ("fixed", "Fixed"), ("advice_only", "Advice only")],
                       rf.get("mode"), "Automatic: by the level at the antenna, measured while no radio transmits. "
                       "Fixed: always the fixed setting. Advice only: the receive attenuator stays at 0 dB and the controller "
                       "only works out its advice." + off),
                  num("rx_attenuation_fixed_db", "Fixed setting", *g["rx_attenuation_fixed_db"], "dB", rf.get("rx_attenuation_fixed_db"),
                      "Only in mode fixed, also above the largest attenuation."),
                  num("max_attenuation_db", "Largest attenuation", *g["max_attenuation_db"], "dB",
                      rf.get("max_attenuation_db"), "Automatic never goes higher."),
                  num("margin_db", "Margin", *g["margin_db"], "dB", rf.get("margin_db"),
                      "How far the profile shifts the level."),
                  num("response_time_s", "Response time", *g["response_time_s"], "s", rf.get("response_time_s"),
                      "The receive attenuator follows the median level of each period of this length."),
                  num("hysteresis_db", "Hysteresis", *g["hysteresis_db"], "dB", rf.get("hysteresis_db"),
                      "A new setting only when it differs more than this."),
              ]}
        fan_ok = pwr.get("fan_mode") is not None
        fixed_known = pwr.get("fan_fixed_pct") is not None
        full = "it starts at full speed, a safety rule asks for it (until a minute after), or the fan did not turn at this speed"
        fixed_status = ([{"text": f"Runs at full speed now, not at the fixed {pwr['fan_fixed_pct']:g}{_PCT}: {full}.", "tone": "muted"}]
                        if pwr.get("fan_mode") == "fixed" and fixed_known and pwr["fan_fixed_pct"] < 100
                        and pwr.get("fan_pwm_pct") == 100 else [])
        cold = (f"Stands still: everything is cold (below {pwr_limits.COLD_OFF_C:g}{_C}, the Pi below "
                f"{pwr_limits.COLD_OFF_PI_C:g}{_C}, for {pwr_limits.COLD_STOP_AFTER_S / 60:g} minutes).")
        fan = {"id": "fan", "section": "Cooling", "title": "Fan", "available": fan_ok,
               "why": "" if fan_ok else pwr_why or "lora-pwr does not show the settings of the fan",
               "note": "lora-pwr keeps these settings. Its safety rules come first: when it is too warm the fan "
                       "runs at full speed, also when it is off" + (" or fixed." if fixed_known else "."),
               "status": [{"text": cold, "tone": "muted"}] if pwr.get("fan_cold_stop") else fixed_status,
               "fields": [
                   pick("fan_mode", "Mode", [("auto", "Auto"), *([("fixed", "Fixed")] if fixed_known else []), ("off", "Off")],
                        pwr.get("fan_mode"),
                        f"Auto: the higher of the two curves of lora-pwr, by the Pi 5 V converter and by the transmit "
                        f"amplifier, never slower than the lowest speed below; it stands still "
                        f"after {pwr_limits.COLD_STOP_AFTER_S / 60:g} minutes below {pwr_limits.COLD_OFF_C:g}{_C} (the Pi "
                        f"{pwr_limits.COLD_OFF_PI_C:g}{_C}) and starts again from {pwr_limits.COLD_ON_C:g}{_C} (the Pi "
                        f"{pwr_limits.COLD_ON_PI_C:g}{_C}), also by the transmit amplifier. "
                        + ("Fixed: always the fixed speed below. " if fixed_known else "")
                        + "Off: it stands still unless a safety rule needs it."),
                   *([num("fan_fixed_pct", "Fixed speed", *stack_settings.FAN_FIXED, "%", pwr.get("fan_fixed_pct"),
                          f"Only in fixed: the fan runs at exactly this speed, whatever the temperature, until a safety rule "
                          f"asks for full speed. From {stack_settings.FAN_FIXED[0]:g}{_PCT}: below that the speed of the fan is "
                          "not defined.")] if fixed_known else []),
                   num("fan_min_pct", "Lowest speed", *stack_settings.PERCENT, "%", pwr.get("fan_min_pct"),
                       f"Only in auto. 0 is only the curve; above 0 the fan also runs when it is cold (at least "
                       f"{pwr_limits.PWM_MIN:g}{_PCT})."),
               ]}
        rf_led, pwr_led = rf.get("led_mode") is not None, pwr.get("led_brightness_pct") is not None
        led_ok = rf_led or pwr_led
        mode = rf.get("led_mode") if rf_led else pwr.get("led_mode")
        brightness = rf.get("led_brightness_pct") if rf_led else pwr.get("led_brightness_pct")
        older = stack_settings.tx_leds_missing(self._rf_good(), self._good())
        offered = not older or mode == stack_settings.TX_LEDS
        status = []
        apart = stack_settings.leds_differ(rf, pwr)
        again = None
        if apart:
            both = not (older and mode == stack_settings.TX_LEDS)
            how = ("Choose a mode here, also the one that is shown, or a brightness: then both boards are set alike."
                   if both else "Choose another mode here: then both boards are set alike.")
            status.append({"text": f"The power board has {LED_LABELS[pwr['led_mode']]} at "
                                   f"{pwr['led_brightness_pct']:g}{_PCT}. {how}", "tone": "warn"})
            if both:
                at = "" if brightness is None else f" at {brightness:g}{_PCT}"
                again = {"ask": f"Set both boards to {LED_LABELS[mode]}{at}? It applies at once.", "yes": "Set both"}
        if not rf_led or not pwr_led:
            missing = "RF board" if not rf_led else "power board"
            newer = (lora_rf.record(self._rf_good(), lora_rf.LEDS).get("mode") is not None if not rf_led
                     else isinstance(_dict(_dict(self._good()).get("led_settings")).get("mode"), str))
            what = ("has a mode for its LEDs that this version of oeHoe does not know" if led_ok and newer
                    else "does not show its LEDs now")
            status.append({"text": f"The {missing} {what}; a change goes to both boards.", "tone": "muted"})
        if _leds_dark(self._good() or {}):
            status.append({"text": "The power board does not light its LEDs yet: for now this changes those of the RF board.",
                           "tone": "muted"})
        status.extend(self._led_note(stack_settings.strict_warnings(self._rf_good()), offered, older))
        about = "Warnings only: only warnings and faults light up."
        if offered:
            about = ("Transmit and warnings: all LEDs while a radio transmits, and otherwise only warnings and faults. "
                     + about)
        leds = {"id": "leds", "section": "Controllers and services", "title": "LEDs", "available": led_ok,
                "why": "" if led_ok else "; ".join(w for w in (rf_why, pwr_why) if w)
                       or "lora-rf and lora-pwr do not show the settings of the LEDs",
                "note": "One setting for both boards. When it is too warm they go dimmer or off, whatever is set "
                        "here.", "status": status if led_ok else [],
                "fields": [
                    {**pick("led_mode", "Mode", [(value, text) for value, text in LED_LABELS.items()
                                                 if offered or value != stack_settings.TX_LEDS], mode, about),
                     **({"again": again} if again else {})},
                    num("led_brightness_pct", "Brightness", *stack_settings.PERCENT, "%", brightness,
                        "Of the most each LED may give. A lower brightness does not weaken the radio signal of the LED "
                        "driver."),
                ]}
        saved = self._save_line(now)
        own = [group for group in (self._idle_group(pick), self._frequency_group(num)) if group]
        first = [group for group in (self._full_power_group(pick),) if group]
        return {"title": "Settings", "groups": [*first, self._antenna_group(pick), rx, *own, fan, leds],
                "status": [saved] if saved else [],
                "note": "A change applies at once, without a restart of oeHoe. The boards keep their settings "
                        "themselves; oeHoe keeps those of the radios."}

    @staticmethod
    def _led_note(strict: Optional[bool], offered: bool, older: list[str]) -> list[dict[str, Any]]:
        text = ("With this choice you keep a possible disturbance small: while any LED is on, the LED driver of the RF "
                "board makes a weak radio signal. On a warm board it can land on your channel and drown the weakest "
                "messages, on both radios. ")
        if strict:
            quiet = "Transmit and warnings or Warnings only" if offered else "Warnings only"
            text += f"With {quiet} that is only while a warning shows, with Off never."
        elif strict is None:
            text += "With Off it is gone."
        else:
            text += ("With Off it is gone. With this firmware, Warnings only also lights an LED for a while after each "
                     "packet at full power.")
        lines = [{"text": text, "tone": "muted"}]
        if older and not offered:
            lines.append({"text": "Newer software of the boards can also light the LEDs only while transmitting and for "
                                  f"warnings. That needs {_listed(older)}.", "tone": "muted"})
        return lines

    def _rx_status(self) -> list[dict[str, Any]]:
        level, half, _ = self._rx_attenuation_rule()
        now = _num(lora_rf.record(self._rf_good(), lora_rf.RX_LEVELS).get("rx_attenuation_db"))
        if level is None or half is None:
            return []
        acts = (f"The receive attenuator acts on a signal from {strong.dbm(level, 0)} (by the controller) that fills more than "
                f"{strong.seconds(half)} of {strong.seconds(2 * half)}")
        if now:
            return [{"text": f"{acts}. It attenuates {now:g} dB now, which costs sensitivity.", "tone": "warn"}]
        summary = self.strong.summary(self._clock())
        if not summary["messages"]:
            return [{"text": f"{acts}. No strong messages so far.", "tone": "muted"}]
        fits, switches = summary["most_s"] <= half, self._rx_attenuation_switches()
        text = f"{acts}. Strong messages filled at most {strong.seconds(summary['most_s'])}"
        if not fits:
            return [{"text": f"{text}: it can act on them.", "tone": "warn"}]
        if switches and not switches[0]:
            text += f", and it did not switch once in {switches[1]}"
        return [{"text": f"{text}: it stays at 0 dB, the most sensitive.", "tone": "good"}]

    def _idle_group(self, pick: Callable[..., dict[str, Any]]) -> Optional[dict[str, Any]]:
        info = self._idle_info()
        if info is None:
            return None
        band = getattr(self._backend, "spectrum_band", None)
        span = f"{band[0] / 1e6:g} to {band[1] / 1e6:g} MHz" if band else "the band"
        status = []
        if info.get("own_channel"):
            status.append({"text": f"Now radio A receives a channel of its own ({info['own_channel']}), with its "
                                   "settings from OpenHop: this choice applies once channel A is off (Radios, on the "
                                   "tab Settings).", "tone": "muted"})
        elif info.get("second_receiver_of"):
            status.append({"text": f"Now radio A mirrors the channel of radio B ({info['second_receiver_of']}).",
                           "tone": "muted"})
        elif info.get("now") == "spectrum":
            status.append({"text": "Now radio A measures the spectrum; it is shown below the settings.",
                           "tone": "muted"})
        elif info.get("now") is None:
            status.append({"text": "Radio A does not run now: nothing may transmit, and it is set to standby.",
                           "tone": "muted"})
        copies = self._copies(self._radios())
        if copies and any(copies.values()):
            status.append({"text": _copies_line(copies), "tone": "muted"})
        return {"id": IDLE_GROUP, "section": "Receive", "title": "Radio A between packets", "available": True, "why": "",
                "note": "Only when radio A has no channel of its own (one channel, on radio B): radio A transmits every "
                        "packet and does this in between. A packet always goes first. For a second channel with "
                        "settings of its own, switch on channel A under Radios on the tab Settings, and set its "
                        "frequency, SF and power in OpenHop: radio A then receives that channel between its packets, "
                        "and this choice waits until channel A is off again.",
                "status": status,
                "fields": [pick("idle", "Mode", list(IDLE_CHOICES), info.get("mode"),
                                "Mirror: it receives the channel of radio B along. When a stronger frame comes in over "
                                "another one, it takes the stronger one while radio B holds on to the first; a frame "
                                "that both received goes to OpenHop once. Spectrum: it receives no frames, and "
                                f"measures the level from {span} in steps of 62.5 kHz. Standby: its receiver is off: "
                                "it hears and measures nothing until it has a packet to send.")]}

    def sensor_reader(self, spec) -> Optional[_Reader]:
        make = SENSORS.get(spec.id)
        return _Reader(lambda: make(self)) if make is not None else None

    def values(self) -> dict[str, Any]:
        return {"pwr": self._pwr_values(), "rf": self._rf_values(), "health": self._health_values()}

    def _health_values(self) -> dict[str, Any]:
        verdict = self.health.verdict(self._clock())
        worst: dict[str, str] = {}
        for event in self.health.there():
            worst.setdefault(event.check, event.tone)
        tones, known = list(worst.values()), verdict not in ("checking", "stopped")
        return {"checking": verdict == "checking", "stopped": verdict == "stopped",
                "ok": None if verdict in ("checking", "muted") else verdict == "good",
                "attention": tones.count("warn") if known else None, "alarm": tones.count("bad") if known else None}

    def _pwr_values(self) -> dict[str, Any]:
        state, error = self._current
        stop, longest, _, _ = self.limits()
        out: dict[str, Any] = {"file_ok": not error, "tx_stopped": stop, "tx_limited": longest is not None,
                               "tx_held_back": self.held_back,
                               "airtime_last_hour_s": round(self.airtime_last_hour_s(), 1)}
        if state is not None and _num(state.get("time_unix_s")) is not None:
            out["file_age_s"] = round(self._clock() - float(state["time_unix_s"]), 1)
        t = state if not error else None
        if t is not None:
            level = t.get("state")
            out["state_level"] = pwr_limits.STATES.index(level) if level in pwr_limits.STATES else None
            out["reasons"] = len(_objects(t.get("reasons")))
            for key in ("rf_en", "rf_fault", "pg_5v"):
                if isinstance(t.get(key), bool):
                    out[key] = t[key]
            charger = _dict(t.get("charger"))
            for key, name in (("connected", "charger_connected"), ("pd", "charger_pd")):
                if isinstance(charger.get(key), bool):
                    out[name] = charger[key]
            for key, name in (("voltage_v", "charger_contract_v"), ("current_a", "charger_contract_a")):
                out[name] = _num(charger.get(key))
            for rail, key in RAIL_KEYS:
                r = _dict(_dict(t.get("rails")).get(rail))
                v, a = _num(r.get("voltage_v")), _num(r.get("current_a"))
                if v is not None and a is not None:
                    out.update({f"rail_{key}_v": round(v, 3), f"rail_{key}_ma": round(a * 1000.0, 1),
                                f"rail_{key}_mw": round(v * a * 1000.0, 1)})
            temps = _dict(t.get("temperature"))
            for key in ("pi_converter", "usb_port", "tx_amplifier"):
                value = _num(temps.get(f"{key}_c"))
                out[f"temp_{key}_c"] = None if value is None else round(value, 1)
            clock_chip = _num(_dict(t.get("pi")).get("clock_temp_c"))
            out["temp_clock_chip_c"] = None if clock_chip is None else round(clock_chip, 2)
            fan = _dict(t.get("fan"))
            out["fan_pwm_pct"], out["fan_rpm"] = _num(fan.get("pwm_pct")), _num(fan.get("speed_rpm"))
            if isinstance(fan.get("stalled"), bool):
                out["fan_stalled"] = fan["stalled"]
            current = stack_settings.pwr_current(t)
            for key in ("fan_mode", "fan_min_pct", "fan_fixed_pct", "fan_cold_stop"):
                out[key] = current.get(key)
        return {k: v for k, v in out.items() if v is not None}

    def _rf_values(self) -> dict[str, Any]:
        state, error = self._rf
        out: dict[str, Any] = {"file_ok": not error, "heartbeat_accepted": self.heartbeat["outcome"] == "accepted"}
        if state is not None and _num(state.get("time_unix_s")) is not None:
            out["file_age_s"] = round(self._clock() - float(state["time_unix_s"]), 1)
        t = state if not error else None
        if t is not None:
            controller, tx = _dict(t.get("controller")), _dict(t.get("tx"))
            flags = {"controller_read": controller.get("read"), "heartbeat_fresh": _dict(t.get("heartbeat")).get("fresh"),
                     "host_writing": _dict(t.get("host")).get("writing"), "rf_int_low": _dict(t.get("rf_int")).get("low"),
                     "tx_calibrated": tx.get("calibrated")}
            out.update({k: v for k, v in flags.items() if isinstance(v, bool)})
            out["controller_restarts"] = _num(controller.get("restarts"))
            out["typical_sma_dbm"] = _num(tx.get("typical_sma_dbm"))
            out["reasons"] = len(_objects(t.get("reasons")))
            full_power = lora_rf.full_power(t)
            if full_power:
                out["full_power_on"] = full_power.get("state") == "on"
                out["full_power_cuts"] = _num(full_power.get("guard_cuts"))
            for name, rec, field in RF_NUMBERS:
                out[name] = _num(lora_rf.record(t, rec).get(field))
            for name, rec, field, bit in RF_FLAGS:
                value = lora_rf.record(t, rec).get(field)
                if isinstance(value, int) and not isinstance(value, bool):
                    out[name] = bool(value >> bit & 1)
        return {k: v for k, v in out.items() if v is not None}

    def _power_board(self) -> dict[str, Any]:
        v = self._pwr_values()

        def rail(key: str, name: str) -> list[tuple[str, Any]]:
            volts, ma, mw = v.get(f"rail_{key}_v"), v.get(f"rail_{key}_ma"), v.get(f"rail_{key}_mw")
            return [(f"{name} voltage [V]", None if volts is None else round(volts, 2)),
                    (f"{name} current [A]", None if ma is None else round(ma / 1000.0, 3)),
                    (f"{name} power [W]", None if mw is None else round(mw / 1000.0, 2))]

        whole = self._health_values()
        return _in_rows([
            ("stack", [("Stack in order", whole["ok"]), ("Checks with attention", whole["attention"]),
                       ("Checks with an alarm", whole["alarm"])]),
            ("state", [("Readings up to date", v["file_ok"]), ("Transmitting stopped", v["tx_stopped"]),
                       ("Transmitting limited", v["tx_limited"])]),
            ("USB-C", [("USB-C connected", v.get("charger_connected")),
                       ("USB PD contract voltage [V]", v.get("charger_contract_v")),
                       ("USB PD contract current [A]", v.get("charger_contract_a"))]),
            ("15 V input", rail("15v", "15 V input")),
            ("5 V Pi", rail("5v_pi", "5 V Pi")),
            ("5 V RF board", rail("5v_rf", "5 V RF board")),
            ("signals", [("RF board powered", v.get("rf_en")), ("RF board fault", v.get("rf_fault")),
                         ("5 V power good", v.get("pg_5v"))]),
            ("fan", [("Fan setting [%]", v.get("fan_pwm_pct")), ("Fan speed [rpm]", v.get("fan_rpm")),
                     ("Fan stalled", v.get("fan_stalled"))]),
            ("temperatures", [(f"{english.TEMP_NAMES['pi_converter']} [°C]", v.get("temp_pi_converter_c")),
                              (f"{english.TEMP_NAMES['usb_port']} [°C]", v.get("temp_usb_port_c")),
                              (f"{english.TEMP_NAMES['clock_chip']} [°C]", v.get("temp_clock_chip_c"))]),
        ])

    def _rail_sensor(self, rail: str) -> dict[str, Any]:
        v = self._pwr_values()
        volts, ma, mw = v.get(f"rail_{rail}_v"), v.get(f"rail_{rail}_ma"), v.get(f"rail_{rail}_mw")
        if not v["file_ok"] or volts is None or ma is None or mw is None:
            raise RuntimeError(f"no up to date reading of the {RAIL_NAMES[rail]} from lora-pwr")
        return {"bus_voltage_v": volts, "current_ma": ma, "power_mw": mw}

    def _input_15v(self) -> dict[str, Any]:
        return self._rail_sensor("15v")

    def _temperature_sensor(self, key: str) -> dict[str, Any]:
        if key == "controller":
            v, source = self._rf_values(), "lora-rf"
            value = v.get("controller_temp_c") if v["file_ok"] and v.get("controller_read") is True else None
        else:
            v, source = self._pwr_values(), "lora-pwr"
            value = v.get(f"temp_{key}_c") if v["file_ok"] else None
        if value is None:
            raise RuntimeError(f"no up to date reading of the temperature {TELEMETRY_TEMPERATURES[key]} from {source}")
        return {"die_temperature_c": value}

    def _rf_board(self) -> dict[str, Any]:
        v = self._rf_values()
        mode = v.get("tx_state")
        faults = v.get("faults_now")
        estimate = self.antenna_estimate() or {}
        sent = (self._last_power or {}) if "forward_dbm" in v else {}
        return _in_rows([
            ("state", [("Readings up to date", v["file_ok"] and v.get("controller_read") is True),
                       ("Controller faults now", None if faults is None else bin(int(faults)).count("1")),
                       ("Transmitting blocked", None if mode is None else mode >= 2)]),
            ("transmit power", [("Transmit power [dBm]", v.get("typical_sma_dbm")),
                                ("Transmit power calibrated", v.get("tx_calibrated")),
                                ("Transmit attenuator [dB]", v.get("tx_attenuation_db"))]),
            ("transmit amplifier", [("Transmit amplifier on", v.get("tx_amplifier_on")),
                                    (f"{english.TEMP_NAMES['tx_amplifier']} [°C]", self._pwr_values().get("temp_tx_amplifier_c")),
                                    ("Transmitting limited by heat", None if mode is None else mode == 1)]),
            ("last packet", [("Last packet at the SMA [dBm]", sent.get("sma_dbm")),
                             ("Last packet at the amplifier [dBm]", sent.get("tx_amplifier_dbm")),
                             ("Last packet return loss [dB]", sent.get("return_loss_db"))]),
            ("antenna", [("Antenna VSWR", None if estimate.get("bound") else estimate.get("vswr")),
                         ("Antenna changed", None if not estimate else estimate["state"] in ("changed", "unsteady")),
                         ("Antenna bad", None if not estimate else estimate["state"] == "bad")]),
            ("airtime", [("Airtime radio A [%]", v.get("airtime_a_pct")),
                         ("Airtime allowed [%]", v.get("airtime_allowed_pct")),
                         ("Packets held back", self.held_back)]),
            ("receive", [("Receive amplifiers on", v.get("rx_amplifiers_on")), ("Receive attenuator [dB]", v.get("rx_attenuation_db")),
                         ("Receive attenuator switches", v.get("rx_attenuation_switches"))]),
            ("levels", [("Level, wide band [dBm]", v.get("level_wide_band_dbm")),
                        ("Level, in band [dBm]", v.get("level_in_band_dbm")),
                        ("Receiver overloaded", v.get("receiver_overload"))]),
            ("receiver", [("Noise figure [dB]", v.get("noise_figure_db")), ("IIP3 [dBm]", v.get("iip3_dbm")),
                          ("Interference or oscillation", v.get("interference"))]),
            ("controller", [("Controller [°C]", v.get("controller_temp_c")), ("Controller restarts", v.get("controller_restarts")),
                            ("Controller bus errors", v.get("counter_bus"))]),
        ])


    def status(self) -> dict[str, Any]:
        state, error = self._current
        stop, longest, share, why = self.limits()
        t = state or {}
        rf, rf_error = self._rf
        return {
            "error": error or None,
            "state": english.pwr_state(t.get("state")) if t else None, "reasons": self._pwr_reasons(t),
            "tx": {"stopped": stop, "longest_packet_s": longest, "airtime_pct_per_hour": share, "why": why or None,
                   "airtime_last_hour_s": round(self.airtime_last_hour_s(), 1), "held_back": self.held_back,
                   "transmits": self._transmits() and bool(self._plan_powers()),
                   "level_dbm": getattr(self._backend, "tx_level_dbm", None),
                   "wish": {k: self.tx_wish[k] for k in ("sent", "accepted", "outcome", "why", "power_dbm",
                                                         "level_dbm", "limited", "typical_dbm", "tx_attenuation_db",
                                                         "rest")},
                   "confirmed_dbm": (self._tx_confirmed or {}).get("power_dbm")},
            "lora_rf": {"error": rf_error or None, "controller_read": _dict(_dict(rf).get("controller")).get("read"),
                        "reasons": self._rf_reasons(),
                        "advice": [{k: v for k, v in item.items() if k not in ("text", "tip")}
                                   for item in _objects(_dict(self._rf_good()).get("advice"))],
                        "heartbeat": {k: self.heartbeat[k] for k in ("sent", "accepted", "outcome", "why")}},
            "strong_signals": self.strong.status(self._clock()),
            "settings": {"save": {k: self.save[k] for k in ("state", "tries", "why", "sent", "limited")},
                         "last_change": None if self.last_change is None else
                         {k: self.last_change[k] for k in ("group", "state", "lines")}},
        }

    @staticmethod
    def _pwr_reasons(t: dict) -> list[str]:
        return [english.pwr_reason(r) for r in _objects(t.get("reasons"))]

    def _rf_reasons(self) -> list[str]:
        state, error = self._rf
        if error:
            return [error]
        t = _dict(state)
        unread = _dict(t.get("controller")).get("reason")
        return [("the controller is not read: " if reason == unread else "") + english.rf_reason(reason)
                for reason in _objects(t.get("reasons"))]

    def page(self) -> dict[str, Any]:
        now = self._clock()
        state, error = self._current
        t = state or {}
        rf, rf_error = self._rf
        old = {"power board": t if error else None, "RF board": rf if rf_error and lora_rf.records(rf) else None}
        notes = [f"The values of the {board} below are from the last file that was read"
                 f"{f', {ago}' if (ago := _written_ago(last, now)) else ''}; they are old."
                 for board, last in old.items() if last]
        groups = self._groups(now)
        health.strip(groups)
        history = [h for h in (kept.document(now) for kept in self.histories) if h is not None]
        sections = self._section_figures(groups, t, now)
        rx_attenuation = self._rx_attenuation_used()
        how = self.board.get("rssi_offsets_note")
        radios_note = {"text": "At the antenna connector: with the gain of the board taken off "
                               f"{f'({how}) ' if how else ''}and the receive attenuator added back ({rx_attenuation['value']:g} dB, "
                               f"{rx_attenuation['note']}).",
                       "tone": rx_attenuation["tone"]}
        doc, places = self.health.document(now), {group["id"]: group["section"] for group in groups}
        for check in doc["checks"]:
            if group := check.pop("group", None):
                check["section"] = places.get(group)
        return {"title": "Stack", "health": doc, "notes": notes, "overview": self._overview(t, rx_attenuation, now, sections),
                "radios_note": radios_note, "settings": self._settings_page(), "spectrum": self._spectrum_page(),
                "groups": layout.arrange(groups), "figures": sections,
                "antenna": self._antenna_shown(), "power": self._last_power, "charts": self._charts(history), "history": history}

    def _charts(self, history: list[dict[str, Any]]) -> list[dict[str, Any]]:
        def has(chart: dict[str, Any], nothing: tuple[str, ...] = ("",)) -> bool:
            return any(cell not in nothing for doc in history for line in chart["series"]
                       for cell in doc["values"].get(line["key"], "").split(","))

        return [*(chart for chart in (POWER_CHART, ANTENNA_CHART) if has(chart)), NOISE_CHART,
                *([MIRROR_CHART] if has(MIRROR_CHART) else []), {**self._strong_chart(), "section": "Receive"},
                *([ATTENUATOR_CHART] if has(ATTENUATOR_CHART, ("", "0.0")) else []), *CHARTS]

    def _section_figures(self, groups: list[dict[str, Any]], t: dict, now: float) -> dict[str, list[dict[str, Any]]]:
        item, figure = layout.item, layout.figure
        have = {group["id"] for group in groups}
        out: dict[str, list[dict[str, Any]]] = {}
        transmits, _ = self._tx_state()
        used = item(groups, "tx", "Transmit airtime in the last hour")
        sent = self._last_power
        share = 100.0 * self.airtime_last_hour_s(now) / HOUR_S
        minutes = max(1, round((now - self._started) / 60.0))
        out["Transmit"] = [
            figure("Transmit power", None if sent is None else sent["sma_dbm"], "dBm",
                   "no packet measured yet" if sent is None else f"measured at the last packet, ±{sent['margin_db']:g} dB")
            if transmits else figure("Transmit power", "OFF", None, "nothing is transmitted", "muted"),
            self._antenna_figure(now),
            figure("Transmit airtime", round(share, 2), "%", f"{used.get('value', 0):g} s of sending in the last "
                   + ("hour" if minutes >= 60 else f"{minutes} min")),
            *([figure("Packets sent", _num(lora_rf.record(self._rf[0], lora_rf.COUNTERS).get("packets_a")), None,
                      "since the controller started")] if "tx_path" in have else [])]
        noise = {str(radio.get("channel")): _num(radio.get("noise_floor_connector_dbm")) for radio in self._radios()}
        events = [event for group in strong.SHOWN for event in self.strong.recent(group, now)]
        highest = max((event.level_dbm for event in events), default=None)
        more = any(self.strong.full(group, now) for group in strong.SHOWN)
        out["Receive"] = [
            *(figure(f"Noise floor radio {letter}", None if noise.get(letter) is None else round(noise[letter], 1), "dBm",
                     "at the antenna connector" if noise.get(letter) is not None else "not measured now") for letter in ("A", "B")),
            *([figure("Receive attenuator", item(groups, "rx_chain", "Receive attenuator").get("value"), "dB",
                      "for both radios; 0 dB is the most sensitive", item(groups, "rx_chain", "Receive attenuator").get("tone"))]
              if "rx_chain" in have else []),
            figure("Strong signals", f"{len(events)}+" if more else len(events), None, "that were no message, in the last 24 hours"
                   + ("" if highest is None else f"; the highest {strong.dbm(highest)}"))]
        out["Power"] = []
        for rail, label in RAILS:
            r = _dict(_dict(t.get("rails")).get(rail))
            v, a = _num(r.get("voltage_v")), _num(r.get("current_a"))
            out["Power"].append(figure(label, None if v is None or a is None else round(v * a, 2), "W",
                                       "not read" if v is None else f"{v:.2f} V" + ("" if a is None else f" · {a:.3f} A"),
                                       item(groups, "rails", label).get("tone")))
        rest = str(item(groups, "rails", "Power board itself").get("value") or "").removesuffix(" W")
        out["Power"] += [self._rf_3v3(now), figure("Power board itself", rest or None, "W", "what the 5 V rails do not take",
                                                               about=RAILS_NOTE)]
        temps, fan = _dict(t.get("temperature")), _dict(t.get("fan"))
        read = [(label, _num(temps.get(f"{key}_c")), self._first_limit(key)) for key, label, _ in TEMPERATURES]
        read = [(label, value, limit) for label, value, limit in read if value is not None]
        warmest = max(read, key=lambda row: row[1], default=None)
        nearest = min(read, key=lambda row: row[2] - row[1], default=None)
        stalled = item(groups, "fan", "Stalled")
        out["Cooling"] = [
            figure("Warmest", None if warmest is None else round(warmest[1], 1), "°C", None if warmest is None else warmest[0]),
            figure("Room to its limit", None if nearest is None else round(nearest[2] - nearest[1], 1), "°C",
                   None if nearest is None else f"{nearest[0]}: its first limit is {nearest[2]:g}{_C}"),
            figure("Fan", _num(fan.get("speed_rpm")), "rpm", self._fan_mode(t), stalled.get("tone") if stalled.get("tone") == "bad" else None),
            figure("Fan setting", _num(fan.get("pwm_pct")), "%", "what the fan is asked to do")]
        return out

    def _antenna_figure(self, now: float) -> dict[str, Any]:
        e, (state, error) = self._antenna_shown(), self._rf
        read = not error and bool(lora_rf.records(state))
        if e is None:
            return layout.figure("Antenna", None, "VSWR", "no packet measured yet" if read else "not known now", "muted")
        back = e["text"].split(";")[0].split(",")[0]
        shown = layout.figure("Antenna", e["shown"], "VSWR", f"return loss {'at least ' if e['bound'] else ''}"
                             f"{e['return_loss_db']:g} dB; {back}", e["tone"],
                             f"Of the last packet with at least +{antenna.MIN_FORWARD_DBM:g} dBm forward. The meter on "
                             f"the board has an error of its own: as calculated, the real VSWR is {antenna.band_text(e)}.")
        return shown if read else _last_known(shown, _written_ago(state, now) if error else "")

    def _rf_3v3(self, now: float) -> dict[str, Any]:
        state, error = self._rf
        volts = _num(lora_rf.record(state, lora_rf.MEASUREMENTS).get("supply_mv"))
        lowest = _num(lora_rf.record(state, lora_rf.PEAKS).get("supply_min_mv"))
        shown = layout.figure("3.3 V RF board", None if volts is None else round(volts / 1000, 2), "V",
                              "not read" if volts is None else "at its controller" + (
                                  "" if lowest is None else f"; lowest {lowest / 1000:.2f} V"),
                              "muted" if volts is None else "good" if RF_3V3_MV[0] <= volts <= RF_3V3_MV[1] else "bad",
                              "The controller of the RF board measures the line that feeds itself, and only its voltage. The two "
                              "radios have 3.3 V lines of their own, which nothing measures.")
        return _last_known(shown, _written_ago(state, now)) if error else shown

    @staticmethod
    def _first_limit(key: str) -> float:
        steps = pwr_limits.THRESHOLDS.get(key)
        return steps[0] if steps else pwr_limits.NTC_FULL_SPEED

    def _groups(self, now: float) -> list[dict[str, Any]]:
        state, error = self._current
        t = state or {}
        power_board = [self._group_temperatures(t), self._group_fan(t), self._group_rails(t), self._group_charger(t),
                       self._group_signals(t)]
        for group in power_board:
            group["stale"] = bool(error)
            if old := _old_note(self._current, now):
                group["note"] = " ".join(part for part in (old, group.get("note")) if part)
                group["old"] = _old_age(self._current, now)
        rf_board = self._groups_rf_board()
        details = rf_board.pop()["items"] if rf_board[-1]["id"] == "rf_details" else []
        service, more = self._group_rf_service(now)
        groups = [self._group_tx(now), *power_board, self._group_strong(now), self._group_strong_events(),
                  *rf_board, self._group_service(t, error, now), service, self._rf_details(details + more),
                  self._group_rf_settings(), self._group_meshcore()]
        for item in (item for group in groups if group and group.get("stale") for item in group["items"]):
            if item.get("tone") == "good":
                item["tone"] = "muted"
        return sorted((g for g in groups if g), key=lambda g: SECTIONS.index(g["section"]))

    def _rf_details(self, items: list[dict[str, Any]]) -> dict[str, Any]:
        return {"id": "rf_details", "section": "Controllers and services", "title": "Details of the controller",
                "note": self._rf_old_note(), "old": _old_age(self._rf, self._clock()), "stale": bool(self._rf[1]), "items": items}

    def _rx_attenuation_used(self) -> dict[str, Any]:
        rx_attenuation_now = _num(lora_rf.record(self._rf_good(), lora_rf.RX_LEVELS).get("rx_attenuation_db"))
        if rx_attenuation_now is not None:
            return {"value": rx_attenuation_now, "tone": "good", "note": "from the controller"}
        if self._rx_attenuation_given is not None:
            return {"value": self._rx_attenuation_given, "tone": "warn",
                    "note": "the last value from the controller: lora-rf does not give it now"}
        return {"value": 0.0, "tone": "warn", "note": "assumed at 0 dB: lora-rf does not give it now"}

    def _overview(self, t: dict, rx_attenuation: dict[str, Any], now: float, sections: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
        temps = _dict(t.get("temperature"))
        read = [(key, label, _num(temps.get(f"{key}_c"))) for key, label, _ in TEMPERATURES]
        read = [(key, label, value, self._tone_for(key, value)) for key, label, value in read if value is not None]
        if read:
            rank = {"warn": 1, "bad": 2}
            key, label, value, tone = max(read, key=lambda r: (rank.get(r[3], 0), r[2]))
            steps = pwr_limits.THRESHOLDS.get(key)
            limit = ("" if tone == "good" else f"; transmitting off from {steps[2]:g}{_C}" if steps and tone == "bad"
                     else f"; attention from {steps[0]:g}{_C}" if steps
                     else f"; the fan at full speed from {pwr_limits.NTC_FULL_SPEED:g}{_C}")
            warmest = len(read) > 1 and value == max(r[2] for r in read)
            temperature = {"value": round(value, 1), "tone": tone,
                           "note": label + (", the warmest" if warmest else "") + limit}
        else:
            temperature = {"value": None, "tone": "muted", "note": "not read"}
        transmits, state = self._tx_state()
        confirmed = (self._tx_confirmed or {}).get("power_dbm")
        blocked = self._tx_blocked() if transmits else None
        if blocked is not None:
            tx = {"label": "Transmitting", "value": "stopped", "tone": blocked[0], "note": blocked[1]}
        elif transmits:
            tx = {"label": "Transmit power", "value": confirmed, "unit": "dBm",
                  "tone": "good" if confirmed is not None else "warn",
                  "note": self._asked_note() if confirmed is not None else "not confirmed by lora-rf yet"}
        else:
            tx = {"label": "Transmitting", "value": "OFF", "tone": "muted", "note": state.get("note")}
        fan = _dict(t.get("fan"))
        stalled, rpm = fan.get("stalled"), _num(fan.get("speed_rpm"))
        antenna, airtime = sections["Transmit"][1:3]
        figures = [
            {"id": "tx", **tx},
            {"id": "antenna", **antenna},
            {"id": "airtime", **airtime},
            {"id": "rx_attenuation", "label": "Receive attenuator", "unit": "dB", **rx_attenuation},
            {"id": "temperature", "label": "Temperature", "unit": "°C", **temperature},
            *({"id": key, **shown} for key, shown in zip(("input", "pi", "rf_5v", "rf_3v3"), sections["Power"])),
            {"id": "fan", "label": "Fan", "value": "stalled" if stalled is True else rpm,
             "unit": None if stalled is True else "rpm",
             "tone": "bad" if stalled is True else ("good" if rpm else "muted"), "note": self._fan_mode(t)},
        ]
        if self._good() is not None:
            return figures
        ago = _written_ago(t, now)
        return [_last_known(f, ago) if f["id"] in ("temperature", "input", "pi", "rf_5v", "fan") else f for f in figures]

    def _spectrum_page(self) -> Optional[dict[str, Any]]:
        spectrum = getattr(self._backend, "spectrum", None)
        if spectrum is None:
            return None
        try:
            doc = spectrum()
        except Exception:
            log.exception("The backend could not give its spectrum")
            return None
        if not doc or not doc.get("measuring"):
            return None
        band_note = self.board.get("spectrum_note")
        band_note = f" {str(band_note).strip()}" if band_note else ""
        channels = [{**ch, "label": f"{ch['id']} (radio {ch['radio']})" if ch.get("radio") else str(ch["id"])}
                    for ch in doc.get("channels") or []]
        return spectrum_page(
            {**doc, "channels": channels}, title=f"Spectrum (radio {doc['radio']})",
            who=f"Radio {doc['radio']} measures the level between its packets", unit="dBm at the SMA",
            scale=("At the SMA: the gain of the board taken off and the receive attenuator added back. The shaded bands "
                   f"are the channels of the plan.{band_note}"))

    def _group_tx(self, now: float) -> dict[str, Any]:
        stop, longest, share, why = self.limits()
        if stop:
            rule, tone = "nothing is transmitted", "bad"
        elif longest is not None:
            rule, tone = f"packets of at most {longest:g} s, at most {share:g} % airtime per hour", "warn"
        else:
            rule, tone = "no limit from the power board", "good"
        used = self.airtime_last_hour_s(now)
        since = now - self._started
        backend = self._backend
        transmits, state = self._tx_state()
        blocked = self._tx_blocked() if transmits else None
        if blocked is not None:
            state = {"value": "on, but nothing goes out now", "tone": blocked[0], "note": blocked[1], "findings": False}
        items = [{"label": "Transmitting", **state},
                 {"label": "Limit", "value": rule, "tone": tone if transmits else None, "note": why or None,
                  "findings": self._limit_says(stop, longest, share)},
                 {"label": "Transmit airtime in the last hour", "value": round(used, 1), "unit": "s",
                  "note": f"{100.0 * used / HOUR_S:.2f} %"
                          + (f"; counted since oeHoe started, {max(0.0, since) / 60.0:.0f} min ago" if since < HOUR_S else "")},
                 {"label": "Held back", "value": self.held_back, "note": self.last_held_back}]
        if transmits:
            wish = self.tx_wish
            level = getattr(backend, "tx_level_dbm", None)
            confirmed = (self._tx_confirmed or {}).get("power_dbm")
            age = None if wish["at"] is None else english.duration(self._clock() - wish["at"])
            answered = f"answered {age} ago" if age else ""
            if wish["sent"] and wish["rest"]:
                answer, note = f"{wish['outcome'] or 'no answer'}: the lowest power, from while transmitting was off", None
            elif wish["sent"]:
                answer = wish["outcome"] or "no answer"
                asked = f"{wish['power_dbm']:g} dBm at the SMA with radio A at {wish['level_dbm']} dBm"
                note = "; ".join(x for x in (wish["why"], "less than wished" if wish["limited"] else "",
                                             f"transmit attenuator {wish['tx_attenuation_db']:g} dB" if wish["tx_attenuation_db"] is not None else "",
                                             f"{self._worth_of_wish()} {wish['typical_dbm']:g} dBm at the SMA"
                                             if wish["typical_dbm"] is not None else "") if x)
                note = "; ".join(x for x in (asked, ": ".join(x for x in (answered, note) if x)) if x)
            else:
                answer, note = "not sent yet", None
            powers = sorted(set(self._plan_powers()))
            if len(powers) > 1:
                items.append({"label": "TX power of the channels", "value": ", ".join(f"{p:g}" for p in powers),
                              "unit": "dBm",
                              "note": "every channel transmits through radio A: each switch between these powers "
                                      f"needs a new wish first; the packet waits for it, at most {TX_PREPARE_MAX_S:g} s"})
            items += [{"label": "Level of radio A", "value": level, "unit": "dBm",
                       "note": f"14 dBm up to {self._low_level_up_to():g} dBm at the SMA, 22 dBm above it"},
                      {"label": "Power confirmed by lora-rf", "value": confirmed, "unit": "dBm",
                       "tone": "warn" if confirmed is None else "good" if blocked is None else "muted",
                       "findings": says("tx_off", "Nothing is transmitted until lora-rf has confirmed the transmit power"
                                        + (f": {wish['why']}" if wish["sent"] and wish["why"] and wish["outcome"] != "accepted"
                                           else ""), RF_TODO if wish["outcome"] != "refused" else
                                        TX_REFUSED_TODO.get(wish["code"], ""), tone="bad") if self._tx_ready() else False},
                      {"label": "Last wish to transmit", "value": answer, "note": note or None}]
        if not transmits and self.tx_wish["sent"] and self.tx_wish["rest"]:
            wish = self.tx_wish
            items.append({"label": "Last wish to transmit",
                          "value": f"{wish['outcome'] or 'no answer'}: the lowest power, as transmitting is off",
                          "tone": "good" if wish["outcome"] == "accepted" else None,
                          "note": "; ".join(x for x in (wish["why"],
                                                        f"transmit attenuator {wish['tx_attenuation_db']:g} dB"
                                                        if wish["tx_attenuation_db"] is not None else "") if x) or None})
        if transmits:
            note = "Every packet goes out through radio A; radio B does not receive meanwhile."
        else:
            note = "Nothing is transmitted now. The limit applies as soon as transmitting is on."
        return {"id": "tx", "section": "Transmit", "title": "Packets and airtime", "note": note, "items": items}

    def _tx_ready(self) -> bool:
        return self._controller_refuses(0.0) is None

    def _limit_says(self, stop: bool, longest: Optional[float], share: Optional[float]) -> dict[str, Any]:
        why = "as long as the temperatures are not known" if self._current[1] else "because the power board asks for it"
        if stop:
            return says("tx_off", f"Nothing is transmitted, {why}", checks.SEE_OTHERS)
        return says("limit", f"Transmitting is limited to packets of at most {longest or 0:g} s and {share or 0:g}{_PCT} of the time, "
                             f"{why}", checks.SEE_OTHERS)

    def _tx_state(self) -> tuple[bool, dict[str, Any]]:
        backend = self._backend
        transmits = self._transmits() and bool(self._plan_powers())
        option = (getattr(backend, "options", None) or {}).get("transmit")
        if transmits:
            state = {"value": "on, through radio A", "tone": "good"}
        elif self._transmits():
            state = {"value": "off", "tone": "muted", "note": "Receive only is on (Settings, Transmitting)"}
        elif getattr(backend, "transmitter", None) and option is False:
            state = {"value": "off", "tone": "muted", "note": "switched off by hand (backend option transmit: false)"}
        elif getattr(backend, "transmitter", None):
            state = {"value": "off", "tone": "muted", "note": "the backend option transmit is not set"}
        else:
            state = {"value": "off", "tone": "muted", "note": "built, but this board profile has no transmitter yet"}
        return transmits, state

    @staticmethod
    def _tone_for(key: str, value: Optional[float]) -> str:
        if value is None:
            return "muted"
        steps = pwr_limits.THRESHOLDS.get(key)
        if steps:
            if value >= steps[2]:
                return "bad"
            return "warn" if value >= steps[0] else "good"
        if key == "tx_amplifier":
            return "warn" if value >= pwr_limits.NTC_FULL_SPEED else "good"
        return "good"

    def _group_temperatures(self, t: dict) -> dict[str, Any]:
        temps = _dict(t.get("temperature"))
        items = []
        for key, label, where in TEMPERATURES:
            value = _num(temps.get(f"{key}_c"))
            steps = pwr_limits.THRESHOLDS.get(key)
            stops = steps[2] if steps else self._rf_stops_at() if key == "tx_amplifier" else None
            if steps:
                shutdown = "" if steps[3] is None else f", shutdown from {steps[3]:g}{_C}"
                note = (f"{where}: attention from {steps[0]:g}{_C}, reduced from {steps[1]:g}{_C}, transmitting off "
                        f"from {steps[2]:g}{_C}{shutdown}.")
            else:
                note = f"{where}. Fan at full speed from {pwr_limits.NTC_FULL_SPEED:g}{_C}" + (
                    "." if stops is None else f", transmitting off from {stops:g}{_C}.")
            items.append({"label": label, "value": None if value is None else round(value, 1), "unit": "°C",
                          "tone": self._tone_for(key, value), "note": note,
                          "scale": _temperature_scale(value, [self._first_limit(key), *(() if stops is None else (stops,))]),
                          "findings": says(f"temp_{key}", f"{label} is at {value:.1f}{_C}: {self._heat(key, value)}", checks.AIR)
                          if value is not None else None})
        pi = _dict(t.get("pi"))
        slow = _dict(pi.get("now"))
        hot = (slow.get("throttled") is True or slow.get("soft_temp_limit") is True) and slow.get("under_voltage") is not True
        soc = _num(pi.get("soc_temp_c"))
        if soc is not None:
            items.append({"label": "Processor of the Pi", "value": round(soc, 1), "unit": "°C", "tone": "warn" if hot else "good",
                          "scale": _temperature_scale(soc, [PI_SLOWS_C]),
                          "note": "The Pi itself. When it gets too hot it slows itself down, and lora-pwr helps with the fan.",
                          "findings": says("pi_hot", f"The Pi is so hot ({soc:.0f}{_C}) that it slows itself down", checks.AIR)})
        clock = _num(_dict(t.get("pi")).get("clock_temp_c"))
        items.append({"label": english.TEMP_NAMES["clock_chip"], "value": None if clock is None else round(clock, 2),
                      "unit": "°C", "tone": "", "scale": _temperature_scale(clock, []), "note": "Power board, the clock chip that keeps the time of the "
                      "Pi: its own temperature, which it measures every 64 s. Only shown; lora-pwr does not act on it."})
        return {"id": "temperatures", "section": "Cooling", "title": "Temperatures", "items": items}

    def _rf_stops_at(self) -> Optional[float]:
        return _num(lora_rf.record(self._rf[0], lora_rf.TX_SETTINGS).get("temp_off_c"))

    @staticmethod
    def _heat(key: str, value: float) -> str:
        steps = pwr_limits.THRESHOLDS.get(key)
        if not steps:
            return f"the fan is at full speed from {pwr_limits.NTC_FULL_SPEED:g}{_C}"
        said = (f"too warm from {steps[0]:g}{_C}", f"transmitting is limited from {steps[1]:g}{_C}",
                f"transmitting is off from {steps[2]:g}{_C}",
                f"the stack shuts down from {steps[3]:g}{_C}" if steps[3] is not None else "")
        return next((text for step, text in reversed(list(zip(steps, said))) if step is not None and value >= step), said[0])

    @staticmethod
    def _fan_mode(t: dict) -> Optional[str]:
        current = stack_settings.pwr_current(t)
        mode = current.get("fan_mode")
        if mode == "fixed" and current.get("fan_fixed_pct") is not None:
            return f"fixed at {current['fan_fixed_pct']:g}{_PCT}"
        return f"{mode}, stands still: cold" if mode is not None and current.get("fan_cold_stop") else mode

    def _group_fan(self, t: dict) -> dict[str, Any]:
        fan = _dict(t.get("fan"))
        stalled, rpm = fan.get("stalled"), _num(fan.get("speed_rpm"))
        return {"id": "fan", "section": "Cooling", "title": "Fan", "items": [
            {"label": "Mode", "value": self._fan_mode(t)},
            {"label": "Setting", "value": _num(fan.get("pwm_pct")), "unit": "%"},
            {"label": "Speed", "value": rpm, "unit": "rpm", "findings": False,
             "tone": "bad" if stalled is True else ("good" if rpm else "muted")},
            {"label": "Stalled", "value": "yes" if stalled is True else ("no" if stalled is False else None),
             "tone": "bad" if stalled is True else "good",
             "findings": says("fan", "The fan has stopped, while it should turn"
                              + ("" if _num(fan.get("pwm_pct")) is None else f" (set at {_num(fan.get('pwm_pct')):g}{_PCT})"),
                              checks.FAN)},
        ]}

    def _group_rails(self, t: dict) -> dict[str, Any]:
        rails = _dict(t.get("rails"))
        items, power = [], {}
        for rail, label in RAILS:
            r = _dict(rails.get(rail))
            v, a = _num(r.get("voltage_v")), _num(r.get("current_a"))
            value = None if v is None else f"{v:.2f} V" + ("" if a is None else f" · {a:.3f} A · {v * a:.2f} W")
            power[rail] = None if v is None or a is None else v * a
            found = []
            low, high = _rail_range(rail, _dict(t.get("charger")))
            if v is not None and low is not None and not low <= v <= high:
                found.append(says(f"volts_{rail}", f"{checks.RAIL_WORDS[rail]} is at {v:.2f} V; it should be {low:.1f} to {high:.1f} V",
                                  checks.CHARGER))
            if rail == "5V_PI" and a is not None and a > pwr_limits.PI_MAX_A:
                found.append(says("pi_current", f"The Pi takes {a:.1f} A, more than the {pwr_limits.PI_MAX_A:g} A that the board is "
                                                "made for", checks.USB))
            items.append({"label": label, "value": value, "tone": "warn" if found else "muted" if v is None else "good",
                          "findings": found or None})
        board = _board_power(power)
        items.append({"label": "Power board itself", "value": None if board is None else f"{board:.2f} W",
                      "note": "the 15 V input minus both 5 V rails"})
        return {"id": "rails", "section": "Power", "title": "Rails", "note": RAILS_NOTE, "items": items}

    def _group_charger(self, t: dict) -> dict[str, Any]:
        c = _dict(t.get("charger"))
        connected, pd = c.get("connected"), c.get("pd")
        v, a = _num(c.get("voltage_v")), _num(c.get("current_a"))
        return {"id": "charger", "section": "Power", "title": "Charger (USB PD contract)", "items": [
            {"label": "Connected", "value": {True: "yes", False: "no"}.get(connected)},
            {"label": "USB PD", "value": {True: "yes", False: "no"}.get(pd)},
            {"label": "Contract",
             "value": None if v is None else f"{v:g} V" + ("" if a is None else f", {a:g} A ({v * a:.0f} W)")},
        ]}

    def _rf_board_off(self) -> bool:
        return _dict(self._good()).get("rf_en") is False

    def _group_signals(self, t: dict) -> dict[str, Any]:
        def flag(key: str, good_when: bool, on: str = "on", off: str = "off") -> dict[str, Any]:
            value = t.get(key)
            if not isinstance(value, bool):
                return {"value": None, "tone": "muted"}
            return {"value": on if value else off, "tone": "good" if value == good_when else "bad"}

        pi = _dict(t.get("pi"))
        low, before = _dict(pi.get("now")).get("under_voltage"), _dict(pi.get("seen")).get("under_voltage")
        known = lora_rf.record(self._rf_good(), lora_rf.STATUS).get("faults_now")
        return {"id": "signals", "section": "Power", "title": "Signals", "items": [
            {"label": "RF_EN (power of the RF board)", **flag("rf_en", True),
             "findings": says("no_power", "The RF board is switched off: nothing is received or transmitted",
                              "The power board does that by itself when it gets too hot: see Cooling.", check=health.RECEIVERS)},
            {"label": "RF_FAULT", **flag("rf_fault", False, "fault", "no fault"),
             "findings": False if known else says("rf_fault", "The RF board reports a fault that keeps its transmit amplifier off "
                                                              "(RF_FAULT)", ONCE, check=health.CONTROLLERS)},
            {"label": "PG_5V", **flag("pg_5v", True, "good", "low"),
             "findings": says("pg_5v", "The 5 V supply is not good (PG_5V is low)", checks.CHARGER)},
            {"label": "Supply of the Pi", "value": {True: "too low", False: "good"}.get(low),
             "tone": {True: "bad", False: "good"}.get(low, "muted"),
             "note": "by the Pi itself" + ("; it was too low a moment since the Pi started" if before is True and low is False
                                           else ""),
             "findings": says("pi_under_voltage", "The Pi says that its supply is too low: it can stop or damage its card",
                              "Take USB devices off the Pi, and look at the charger and its cable.")},
            {"label": "LEDs of this board", "value": None if t.get("leds") is None else english.PWR_LEDS.get(t["leds"], "unknown"),
             "note": "lora-pwr does not light them yet, whatever is set" if _leds_dark(t) else None},
            {"label": "CPU governor",
             "value": None if t.get("cpu") is None else english.PWR_CPU.get(t["cpu"], "unknown")},
        ]}


    def _advice_items(self, now: float) -> list[dict[str, Any]]:
        state = self._rf_good()
        if state is None or not isinstance(state.get("advice"), list) or not (state["advice"] or lora_rf.records(state)):
            return [{"label": "Advice (controller)", "value": "unknown", "tone": "muted", "note": "lora-rf gives no advice now"}]
        items = []
        for item in self._advice_of(state):
            info, since = item.get("level") == "info", _utc(item.get("since_utc"))
            text, tip = english.told(item.get("text")), english.told(item.get("tip"))
            lines = ([english.sentence(text)] if text else []) + ([english.sentence(f"Tip: {tip}")] if tip else [])
            items.append({"label": english.advice_name(item), "tone": "" if info else "warn", "full": True,
                          "value": "now" if since is None else f"for {english.duration(max(0.0, now - since))}",
                          "note": "\n".join(lines) or None,
                          "findings": None if info else self._advice_finding(item, text or english.advice_name(item), tip)})
        return items or [{"label": "Advice (controller)", "value": "nothing to change", "tone": "good",
                          "note": "no overload, no lasting interference, no high noise floor"}]

    @staticmethod
    def _advice_finding(item: dict[str, Any], text: str, tip: str) -> dict[str, Any]:
        code, radio = str(item.get("code")), str(item.get("radio") or "").upper()
        said = says({"receiver_overload": "receiver_overload", "in_band_interference": "interference"}.get(code, f"advice_{code}_{radio}"),
                    english.sentence(text).rstrip("."), english.sentence(tip) if tip else "")
        return {**said, "key": f"stuck_{radio}", "check": health.RECEIVERS} if code == "noise_floor_frozen" and radio else said

    def _rx_attenuation_rule(self) -> tuple[Optional[int], Optional[float], str]:
        settings, response = stack_settings.rf_current(self._rf_good()), self._response_s()
        now = _num(lora_rf.record(self._rf_good(), lora_rf.RX_LEVELS).get("rx_attenuation_db"))
        mode = settings.get("mode")
        if mode is None or not response:
            return None, None, "the settings of the receive attenuator are not known now"
        if mode != "automatic":
            at = "" if now is None else f" at {now:g} dB"
            return None, None, {"fixed": f"the receive attenuator is fixed{at}",
                                "off": f"the receive attenuator is off{at}"}.get(
                mode, f"the receive attenuator only gives advice and stays{at or ' as it is'}")
        level = strong.acts_from(settings.get("profile"), settings.get("margin_db"), settings.get("hysteresis_db"),
                                 settings.get("max_attenuation_db"))
        half = response / 2.0
        if level is None:
            return None, None, "the receive attenuator does not act with these settings"
        if now:
            return level, half, f"the receive attenuator attenuates {now:g} dB now"
        if self.strong.summary(self._clock())["most_s"] <= half:
            return level, half, (f"too short for the receive attenuator: it acts on more than {strong.seconds(half)} of "
                                 f"{strong.seconds(response)}")
        return level, half, f"long enough for the receive attenuator to act, from {strong.dbm(level, 0)} by the controller"

    def _rx_attenuation_switches(self) -> Optional[tuple[int, str, str]]:
        counters = lora_rf.record(self._rf_good(), lora_rf.COUNTERS)
        switches = _num(counters.get("rx_attenuation_changes"))
        period = english.duration(lora_rf.record(self._rf_good(), lora_rf.STATUS).get("uptime_s"))
        if switches is None or period is None:
            return None
        since = _num(counters.get("since_rx_attenuation_change_ms"))
        return int(switches), period, "" if since is None else f"{english.duration(since / 1000.0)} ago"

    def _rx_attenuation_switched_item(self) -> list[dict[str, Any]]:
        switches = self._rx_attenuation_switches()
        if switches is None or stack_settings.rf_current(self._rf_good()).get("mode") != "automatic":
            return []
        n, period, last = switches
        return [{"label": "Receive attenuator switched", "value": "not once" if not n else "once" if n == 1 else f"{n} times",
                 "tone": "" if n else "good",
                 "note": f"in {period}, since the controller started" + (f"; the last time {last}" if n and last else "")}]

    def _strong_chart(self) -> dict[str, Any]:
        level, half, _ = self._rx_attenuation_rule()
        return strong.chart(level, half)

    def _group_strong(self, now: float) -> Optional[dict[str, Any]]:
        summary, in_band, outside = self.strong.summary(now), self.strong.recent("in", now), self.strong.recent("out", now)
        if self._rf_good() is None and not (summary["messages"] or in_band or outside):
            return None
        return {"id": "strong", "section": "Receive", "title": "Strong signals", "note": strong.ABOUT,
                "items": [*self._advice_items(now), *strong.message_items(summary, self._rx_attenuation_rule()[2]),
                          *self._rx_attenuation_switched_item(),
                          *strong.signal_items(in_band, outside, now, self.strong.measured(now), summary["heard_twice"]),
                          *strong.detector_item(summary, self.board.get("rssi_offsets_note"))]}

    def _group_strong_events(self) -> Optional[dict[str, Any]]:
        items = strong.event_items(self.strong.events)[:EVENTS_SHOWN]
        if rest := sum(len(self.strong.events[group]) for group in strong.SHOWN) - len(items):
            items.append({"label": "Earlier", "value": f"{rest} more", "note": "their level and time are in the chart"})
        return {"id": "strong_events", "section": "Receive", "title": "Strong signals that were no message",
                "chart": strong.CHART_TITLE, "note": strong.ABOUT_EVENTS, "items": items} if items else None

    def _rf_old_note(self) -> Optional[str]:
        return _old_note(self._rf, self._clock())

    def _groups_rf_board(self) -> list[dict[str, Any]]:
        state, error = self._rf
        controller = _dict(_dict(state).get("controller"))
        if not lora_rf.records(state):
            why = error or english.rf_reason(controller.get("reason")) or "the controller was not read"
            tone, said = _unread_says(controller.get("reason"))
            return [{"id": "rf_board", "section": "Controllers and services", "title": "Controller of the RF board", "stale": bool(error),
                     "items": [{"label": "Controller", "value": "not read", "tone": tone if state is not None else "muted", "note": why,
                                "findings": False if self._rf_board_off() else said}]}]
        old = self._rf_old_note()
        status, meas = lora_rf.record(state, lora_rf.STATUS), lora_rf.record(state, lora_rf.MEASUREMENTS)
        chain, counters = lora_rf.record(state, lora_rf.RX_LEVELS), lora_rf.record(state, lora_rf.COUNTERS)
        now_rec, peaks = lora_rf.record(state, lora_rf.NOW), lora_rf.record(state, lora_rf.PEAKS)
        board = lora_rf.record(state, lora_rf.BOARD)
        chain_flags = chain.get("flags") if isinstance(chain.get("flags"), int) else None

        def bit(n: int) -> Optional[bool]:
            return None if chain_flags is None else bool(chain_flags >> n & 1)

        def count(value: Any, what: str) -> str:
            return f"{value} {what}" if _num(value) else ""

        def level(value: Any, floor: float) -> dict[str, Any]:
            number = _num(value)
            if number is None or number > floor + 0.05:
                return {"value": number, "unit": "dBm"}
            return {"value": f"below {strong.dbm(floor)}"}

        def highest(value: Any, floor: float) -> str:
            number = _num(value)
            return "" if number is None or number <= floor + 0.05 else f"; highest in the last seconds {strong.dbm(number)}"

        restarts, events = controller.get("restarts"), english.bits(english.RF_EVENTS, status.get("events"), "")
        faults = [checks.FAULTS.get(bit) or (health.CONTROLLERS, f"fault_{bit}", "warn", f"The controller reports fault {bit}, which "
                                             "oeHoe does not know", checks.NEW_VERSION)
                  for bit in range(int(_num(status.get("faults_now")) or 0).bit_length())
                  if int(status["faults_now"]) >> bit & 1]
        controller_items = [
            {"label": "State", "value": english.choice(english.RF_STATES, status.get("state")),
             "tone": CONTROLLER_STATE_TONES.get(status["state"], "warn") if "state" in status else "muted",
             "findings": {0: says("controller_state", "The controller is still starting", ONCE), 2: PA_OFF, 3: CALIBRATION_MODE,
                          4: _fault_says(6)}.get(status.get("state"), says(
                              "controller_state", "The controller gives a state that oeHoe does not know", checks.NEW_VERSION))},
            {"label": "Faults now", "value": english.bits(english.RF_FAULTS, status.get("faults_now")),
             "tone": "bad" if any(tone == "bad" for _, _, tone, _, _ in faults) else "warn" if faults else "good" if status else
             "muted",
             "findings": [says(key, text, todo, check=check, tone=tone) for check, key, tone, text, todo in faults] or None},
            {"label": "Running for", "value": english.duration(status.get("uptime_s"))},
            {"label": "Firmware", "value": controller.get("firmware"),
             "note": "; ".join(part for part in (
                 f"protocol {controller['protocol']}" if controller.get("protocol") else "",
                 f"board {english.board_name(board['name'])}" if board.get("name") else "") if part) or None},
        ]
        details = [
            {"label": "Faults since the last confirmation",
             "value": english.bits(english.RF_FAULTS, status.get("faults_latched")),
             "tone": None if status.get("faults_latched") else "good",
             "note": f"events: {events}" if events else None},
            {"label": "Temperature", "value": _num(now_rec.get("controller_temp_c")), "unit": "°C"},
            {"label": "Last restart by", "value": english.bits(english.RF_RESET_CAUSES, status.get("reset_cause"), "unknown"),
             "note": f"restarts seen by lora-rf: {restarts}" if restarts else None},
            {"label": "Bus errors", "value": _num(status.get("bus_error_count")),
             "tone": None if status.get("bus_error_count") else "good",
             "note": ", ".join(part for part in (count(status.get("pec_error_count"), "writes with a wrong check value"),
                                                 count(status.get("refused_write_count"), "other writes refused"))
                               if part) or None},
        ]
        rx_attenuation = _num(chain.get("rx_attenuation_db"))
        advice = _num(chain.get("rx_attenuation_advice_db"))
        since = _num(counters.get("since_rx_attenuation_change_ms"))
        receive = [
            {"label": "Receive attenuator", "value": rx_attenuation, "unit": "dB",
             "tone": "warn" if bit(4) else "good",
             "findings": says("rx_attenuation", "The receive attenuator is not at the setting it should have: the sensitivity and the levels can "
                                      "be off", ONCE),
             "note": "; ".join(part for part in (
                 "differs from the setting it should have, or is not known yet" if bit(4) else "",
                 f"advice {advice:g} dB" if advice is not None else "",
                 f"switched {counters['rx_attenuation_changes']} times" if counters.get("rx_attenuation_changes") is not None else "",
                 f"last switch {since / 1000:.0f} s ago" if since is not None else "")
                 if part) or None},
            {"label": "Receive amplifiers", "value": None if bit(3) is None else ("on" if bit(3) else "off"),
             "tone": "good" if bit(3) else "muted" if bit(3) is None else "warn",
             "findings": says("rx_amplifiers", "The receive amplifiers are off: weak messages do not come in", ONCE)},
            {"label": "Level, wide band", **level(chain.get("wide_band_dbm"), strong.WIDE_FLOOR_DBM),
             "tone": "warn" if bit(0) else "good", "findings": _fault_says(3),
             "note": "at the antenna; overloaded from −33 dBm" + highest(peaks.get("wide_band_max_dbm"), strong.WIDE_FLOOR_DBM)},
            {"label": "Level, in band", **level(chain.get("in_band_dbm"), strong.RX_FLOOR_DBM + (rx_attenuation or 0.0)),
             "note": "at the antenna" + highest(peaks.get("in_band_max_dbm"), strong.RX_FLOOR_DBM + (rx_attenuation or 0.0))},
            {"label": "Noise figure at this setting", "value": _num(chain.get("noise_figure_db")), "unit": "dB"},
            {"label": "IIP3 at this setting", "value": _num(chain.get("iip3_dbm")), "unit": "dBm"},
            {"label": "Interference or oscillation", "value": YES_NO.get(bit(1)),
             "tone": {True: "warn", False: "good"}.get(bit(1)), "findings": _fault_says(4)},
        ]
        mode = meas.get("tx_state")
        tx = _dict(_dict(state).get("tx"))
        if tx.get("calibrated") is True:
            worth = "at the SMA; calibrated"
        elif tx.get("source") == "board":
            worth = "at the SMA, as measured on this board without a power meter: within about 1 dB"
        else:
            worth = "at the SMA, by the design of the board; not measured"
        measured = _num(meas.get("forward_dbm")) is not None
        difference = _num(meas.get("reflection_db"))
        last = [
            {"label": "Reflected", "value": _num(meas.get("reflected_dbm")), "unit": "dBm",
             "note": "What comes back from the antenna, as the controller measured it at the last packet, at the SMA."},
            {"label": "Return loss", "value": None if difference is None else round(-difference, 1), "unit": "dB",
             "note": "How much weaker that is than what went out: a higher number is better."},
            {"label": "Time on the air", "value": _num(meas.get("last_packet_s")), "unit": "s", "note": "the last packet"},
        ] if measured else [{"label": "Last packet", "value": "none measured yet"}]
        transmit = [
            {"label": "State", "value": english.choice(english.RF_TX_STATES, mode),
             "tone": TX_STATE_TONES.get(mode, "warn") if "tx_state" in meas else "muted",
             "findings": {1: says("controller_tx", "The controller limits transmitting, because the transmit amplifier is hot", checks.AIR),
                          2: PA_OFF, 3: CALIBRATION_MODE}.get(
                              mode, says("controller_tx", "The controller gives a state of transmitting that oeHoe does not know",
                                         checks.NEW_VERSION))},
            {"label": "On the air now", "value": english.bits(english.RF_TX_NOW, now_rec.get("tx_now"), "no")},
            {"label": "Transmit attenuator", "value": _num(meas.get("tx_attenuation_db")), "unit": "dB",
             "note": "for the next packet"},
            {"label": "Power of this setting", "value": _num(tx.get("typical_sma_dbm")), "unit": "dBm", "note": worth},
            *self._full_power_items(),
            *self._power_items(),
            {"label": "Antenna (VSWR)", **self._antenna_item()},
            *last,
            {"label": "Longest packet allowed now", "value": _num(meas.get("max_packet_s")), "unit": "s"},
            {"label": "Airtime allowed per hour", "value": _num(meas.get("airtime_allowed_pct")), "unit": "%",
             "note": f"used in the last hour: radio A {_text(meas.get('airtime_a_pct'), '%')}, "
                     f"radio B {_text(meas.get('airtime_b_pct'), '%')}"},
            {"label": "Packets sent",
             "value": f"A {counters.get('packets_a')}, B {counters.get('packets_b')}" if counters else None,
             "note": "counted by the controller, since its start"},
        ]
        age = _old_age(self._rf, self._clock())
        return [{"id": "rf_board", "section": "Controllers and services", "title": "Controller of the RF board", "note": old, "old": age,
                 "stale": bool(error), "items": controller_items},
                {"id": "rx_chain", "section": "Receive", "title": "Sensitivity and levels", "note": old, "old": age,
                 "stale": bool(error), "items": receive},
                {"id": "tx_path", "section": "Transmit", "title": "Power and antenna", "note": old, "old": age,
                 "stale": bool(error), "items": transmit},
                {"id": "rf_details", "items": details}]

    def _asked_note(self) -> str:
        sent = self._last_power
        return "asked; no packet measured yet" if sent is None else f"asked; measured {sent['sma_dbm']:g} dBm, ±{sent['margin_db']:g} dB"

    def _low_level_up_to(self) -> float:
        switch = float(getattr(self._backend, "tx_level_switch_dbm", 20.0))
        reach = lora_rf.reach(self._rf_good())
        return min(switch, reach[TX_LEVELS_DBM[0]][1]) if TX_LEVELS_DBM[0] in reach else switch

    @staticmethod
    def _guard_cuts(fp: dict[str, Any]) -> str:
        cuts = _num(fp.get("guard_cuts"))
        if not cuts:
            return ""
        last = _dict(fp.get("last_cut"))
        seen = [f"{text} {_num(last.get(key)):g} {unit}" for key, text, unit in
                (("time_ms", "after", "ms"), ("forward_dbm", "at", "dBm forward"), ("reflection_db", "with a return of", "dB"))
                if _num(last.get(key)) is not None]
        return (f"the fast antenna guard cut {cuts:g} packet{'' if cuts == 1 else 's'}"
                + (f", the last {' '.join(seen)}" if seen else ""))

    def _full_power_items(self) -> list[dict[str, Any]]:
        fp = lora_rf.full_power(self._rf_good())
        if not fp:
            return []
        state = fp.get("state")
        value, tone = FULL_POWER_STATES.get(state, (str(state), "warn"))
        parts = [english.full_power_cause(_dict(fp.get("reason")).get("code"))]
        if state == "off":
            parts.append("no channel asks for so much power")
        elif state == "held_back":
            parts.append("the controller tries again by itself")
        elif state == "blocked":
            parts.append("look at the antenna and its cable, and then confirm it under Full power on the tab Settings")
        board = _dict(fp.get("board"))
        most, lowest = _num(board.get("power_sma_dbm")), _num(board.get("tx_attenuation_min_db"))
        if most is not None and state in ("off", "checking", "on"):
            how = ("measured with a power meter" if board.get("method") == "power_meter"
                   else "within about 1 dB, measured without a power meter")
            day = board.get("measured") if isinstance(board.get("measured"), str) else None
            parts.append(f"at its most {most + power.AMPLIFIER_TO_SMA_DB:.1f} dBm out of the transmit amplifier and {most:.1f} dBm at the SMA"
                         + (f", with the transmit attenuator at {lowest:g} dB" if lowest is not None else "")
                         + f" ({how}{f', {day}' if day else ''})")
        parts.append(self._guard_cuts(fp))
        cause = _dict(fp.get("reason")).get("code")
        why = english.full_power_cause(cause) or "the controller does not say why"
        return [{"label": "Full power", "value": value, "tone": tone, "note": "; ".join(p for p in parts if p) or None,
                 "findings": says("full_power", f"The board transmits at a lower power: {why}",
                                  "Look at the antenna and its cable, and then confirm it under Settings, Full power."
                                  if state == "blocked" else "The controller tries full power again by itself.",
                                  check=health.ANTENNA if cause in ANTENNA_CAUSES else health.TRANSMITTER)}]

    def _full_power_group(self, pick: Callable[..., dict[str, Any]]) -> Optional[dict[str, Any]]:
        fp = lora_rf.full_power(self._rf_good())
        blocked, last = fp.get("state") == "blocked", self.last_change or {}
        answered = last.get("group") == FULL_POWER_GROUP and self._clock() - last["at"] <= FULL_POWER_SHOWN_S
        if not blocked and not answered:
            return None
        value, tone = FULL_POWER_STATES.get(fp.get("state"), ("not known now", None))
        why = english.full_power_cause(_dict(fp.get("reason")).get("code"))
        status = [{"text": f"Full power: {value}{f'; {why}' if why else ''}.", "tone": tone or "muted"}]
        cuts = self._guard_cuts(fp)
        if cuts:
            status.append({"text": f"{cuts[0].upper()}{cuts[1:]}.", "tone": "muted"})
        fields = []
        if blocked:
            fields.append(dict(
                pick("antenna", "Antenna and cable", [(stack_settings.ANTENNA_CHECKED, "I looked at them")], None,
                     "Look at the antenna, the filter and every connector first: with a loose or broken cable almost all of "
                     "the power comes back into the transmitter."),
                ask="Are the antenna, the filter and the cable in order? The controller then sends one packet at the lower power, "
                    "and goes back to full power when that one is good.", yes="They are in order"))
        return {"id": FULL_POWER_GROUP, "section": "Transmit", "title": "Full power", "available": True, "why": "",
                "note": "The fast antenna guard cut two packets off, because the antenna sent almost everything back. Until "
                        "someone looked at the antenna, the board transmits at the lower power.",
                "status": status, "fields": fields}

    def _power_items(self) -> list[dict[str, Any]]:
        sent = self._last_power
        if sent is None:
            return [{"label": "Power at the SMA, measured", "value": "no packet yet"}]
        at = f"seen at {sent['measured_utc']}" if sent["measured_utc"] else "measured before oeHoe started"
        tx_amplifier_level = "" if sent["tx_amplifier_level_mv"] is None else f"; the second meter reads {sent['tx_amplifier_level_mv']:g} mV"
        return [
            {"label": "Power at the SMA, measured", "value": sent["sma_dbm"], "unit": "dBm",
             "note": f"±{sent['margin_db']:g} dB, not checked with a power meter; the last packet, {at}"},
            {"label": "Power out of the transmit amplifier", "value": sent["tx_amplifier_dbm"], "unit": "dBm",
             "note": f"±{sent['margin_db']:g} dB: the power at the SMA plus the {power.AMPLIFIER_TO_SMA_DB:g} dB that the board itself "
                     f"takes (calculated){tx_amplifier_level}"}]

    def _antenna_item(self) -> dict[str, Any]:
        e = self._antenna_shown()
        if e is None:
            return {"value": f"no packet with at least +{antenna.MIN_FORWARD_DBM:g} dBm forward yet"}
        parts = [e["text"], f"return loss {'at least ' if e['bound'] else ''}{e['return_loss_db']:g} dB at "
                            f"{e['forward_dbm']:g} dBm forward",
                 f"the meter on the board has an error of its own: as calculated, the real VSWR is {antenna.band_text(e)}",
                 f"seen at {e['measured_utc']}" if e["measured_utc"] else "measured before oeHoe started"]
        return {"value": f"{e['shown']}, {e['word']}", "tone": e["tone"], "note": "; ".join(parts),
                "findings": False}

    def _group_rf_settings(self) -> Optional[dict[str, Any]]:
        state, _ = self._rf
        if not lora_rf.records(state):
            return None
        tx_set, rx_set = lora_rf.record(state, lora_rf.TX_SETTINGS), lora_rf.record(state, lora_rf.RX_SETTINGS)
        leds, host = lora_rf.record(state, lora_rf.LEDS), lora_rf.record(state, lora_rf.HOST)
        notify, command = lora_rf.record(state, lora_rf.NOTIFICATIONS), lora_rf.record(state, lora_rf.COMMAND)
        saved = lora_rf.record(state, lora_rf.STATUS).get("save_count")
        limits = ("temp_warn_c", "temp_reduce_c", "temp_off_c")
        known = all(_num(tx_set.get(key)) is not None for key in limits)

        def part(label: str, record: dict, key: str, unit: str) -> str:
            number = _num(record.get(key))
            return "" if number is None else f"{label} {number:g} {unit}"

        def joined(*parts: str) -> Optional[str]:
            return ", ".join(p for p in parts if p) or None

        tx_mode, rx_mode = tx_set.get("mode"), rx_set.get("mode")
        longest = _num(tx_set.get("max_packet_s"))
        timeout = _num(host.get("timeout_s"))
        power = _num(tx_set.get("power_sma_dbm"))
        items = [
            {"label": "Transmit power", "value": english.choice(english.RF_TX_MODES, tx_mode),
             "note": (part("transmit attenuator at", tx_set, "tx_attenuation_fixed_db", "dB") if tx_mode == 0 else
                      f"{power:g} dBm at the SMA" if tx_mode == 1 and power is not None else None) or None},
            {"label": "Longest packet", "value": None if longest is None else (longest or 30.0), "unit": "s"},
            {"label": "Antenna watch", "value": english.choice(english.RF_ANTENNA_ACTIONS, tx_set.get("antenna_action")),
             "note": part("when the return is above", tx_set, "antenna_limit_db", "dB") or None},
            {"label": "Amplifier limits",
             "value": " / ".join(f"{_num(tx_set.get(key)):g}" for key in limits) + " °C" if known else None,
             "note": "it warns, reduces the power and switches off from these temperatures" if known else None},
            {"label": "Receive attenuator", "value": english.choice(english.RF_RX_MODES, rx_mode),
             "note": joined(part("fixed at", rx_set, "rx_attenuation_fixed_db", "dB") if rx_mode == 1 else "",
                            "" if _num(rx_set.get("profile")) is None
                            else f"profile {english.choice(english.RF_PROFILES, rx_set['profile'])}",
                            part("margin", rx_set, "margin_db", "dB"), part("at most", rx_set, "max_attenuation_db", "dB"),
                            part("response time", rx_set, "response_time_s", "s"),
                            part("hysteresis", rx_set, "hysteresis_db", "dB"),
                            {0: "receive amplifiers off", 1: "receive amplifiers on"}.get(rx_set.get("rx_amplifiers"), ""))},
            {"label": "LEDs", "value": english.choice(english.RF_LED_MODES, leds.get("mode")),
             "note": part("brightness", leds, "brightness", "of 255") or None},
            {"label": "Host", "value": english.choice(english.RF_HOST_KINDS, host.get("kind")),
             "note": joined(f"noise floor radio A {_text(host.get('noise_a_dbm'), 'dBm')}, "
                            f"radio B {_text(host.get('noise_b_dbm'), 'dBm')}" if host else "",
                            "" if timeout is None else f"time-out {timeout or 10:g} s")},
            {"label": "Events that pull RF_INT low",
             "value": english.bits(english.RF_EVENTS, notify.get("events"))},
            {"label": "Last command", "value": english.choice(english.RF_COMMANDS, command.get("command")),
             "note": None if _num(command.get("result")) is None or not command.get("command")
                     else f"result: {english.choice(english.RF_RESULTS, command.get('result'))}"},
            {"label": "Saved in flash", "value": None if _num(saved) is None else f"{saved} time{'' if saved == 1 else 's'}"},
        ]
        return {"id": "rf_settings", "section": "Controllers and services", "title": "Settings of the controller",
                "note": self._rf_old_note(), "old": _old_age(self._rf, self._clock()),
                "items": [item for item in items if item["value"] is not None]}

    def _group_rf_service(self, now: float) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        state, error = self._rf
        t = _dict(state)
        service, controller = _dict(t.get("service")), _dict(t.get("controller"))
        beat, host, rf_int = _dict(t.get("heartbeat")), _dict(t.get("host")), _dict(t.get("rf_int"))
        hb = self.heartbeat
        if hb["outcome"] == "accepted":
            heartbeat = {"value": "accepted", "tone": "good"}
        elif hb["sent"]:
            heartbeat = {"value": hb["outcome"] or "no answer", "tone": "bad", "findings": False if error else says(
                "heartbeat", "The service lora-rf does not take the heartbeat of oeHoe, so it changes nothing on the RF board"
                             + (f": {hb['why']}" if hb["why"] else ""), RF_TODO)}
        else:
            heartbeat = {"value": "not sent yet", "tone": "muted"}
        seen = (f"; lora-rf has it as {'fresh' if beat.get('fresh') else 'not fresh'}"
                + (f" ({beat['age_s']:g} s old)" if _num(beat.get("age_s")) is not None else "")
                + f", noise floor radio A {_text(beat.get('noise_a_dbm'), 'dBm')}, "
                  f"radio B {_text(beat.get('noise_b_dbm'), 'dBm')}") if beat and not error else ""
        low = rf_int.get("low")
        unread, (not_read, said) = english.rf_reason(controller.get("reason")), _unread_says(controller.get("reason"))
        failed = list(dict.fromkeys(english.record_name(name) for name in _dict(controller.get("read_errors"))))
        if controller.get("read") is True and failed:
            not_read, said = "warn", says("records_read", f"Some values of the RF board are missing: the controller does not give its "
                                                          f"{'record' if len(failed) == 1 else 'records'} {', '.join(failed)}", RF_TODO)

        def tone(of_now: Optional[str]) -> Optional[str]:
            return "muted" if error else of_now

        absent = controller.get("not_in_firmware")
        missing = list(dict.fromkeys(english.record_name(name) for name in absent)) if isinstance(absent, list) else []
        items = [
            self._file_item(state, error, now, says("lora_rf", f"{english.sentence(error)} Without it nothing is transmitted, and "
                                                               "the controller is not read", RF_TODO)),
            {"label": "Reads the controller", "value": YES_NO.get(controller.get("read")),
             "tone": tone("good" if controller.get("read") and not failed else not_read),
             "findings": False if error or self._rf_board_off() else said,
             "note": "; ".join(([unread] if unread else [])
                               + ([f"reading failed: {', '.join(failed)}"] if failed else [])) or None},
            {"label": "Link with oeHoe", **heartbeat,
             "note": f"{hb['accepted']} of {hb['sent']} accepted" + (f"; {hb['why']}" if hb["why"] else "") + seen},
            {"label": "Running since", "value": service.get("start_utc")},
            {"label": "Version", "value": service.get("version")},
        ]
        more = [
            {"label": "Sees that oeHoe runs", "value": YES_NO.get(host.get("writing")),
             "tone": tone("good" if host.get("writing") else "warn"),
             "findings": False if error or hb["outcome"] != "accepted" or not controller.get("read") else says(
                 "host", "The service lora-rf does not write to the controller for oeHoe, so the controller thinks that nobody "
                         "uses the radios",
                 RF_TODO),
             "note": english.rf_reason(host.get("error")) or (f"last at {host['last_utc']}" if host.get("last_utc")
                                                              else None)},
            {"label": "Signal line to the Pi (RF_INT)", "value": {True: "low: the controller reports something", False: "high"}.get(low),
             "tone": tone(None if low else "good"),
             "note": english.rf_reason(rf_int.get("reason")) or None},
        ]
        if missing:
            lost = [name for name in absent if str(name) in lora_rf.USED]
            more.append({"label": "Records not in this firmware", "value": ", ".join(missing),
                          "tone": tone("warn" if lost else "muted"),
                          "findings": says("records", "The firmware of the controller is older than oeHoe needs, so some values "
                                                      "are missing",
                                           "Update the firmware of the RF board."),
                          "note": "the page misses the values of these records" if lost
                          else "lora-rf knows them from a newer firmware; nothing is wrong"})
        return {"id": "service_rf", "section": "Controllers and services", "title": "Service lora-rf",
                "note": self._rf_old_note(), "items": items}, more

    def _group_meshcore(self) -> Optional[dict[str, Any]]:
        ids = [str(s.get("id")) for s in self.board.get("sensors") or []
               if isinstance(s, dict) and s.get("id") in MESHCORE_SENSORS]
        if not ids:
            return None
        items: list[dict[str, Any]] = []
        node: Optional[tuple[int, str]] = None
        channel = 2
        for sid in ids:
            try:
                doc = SENSORS[sid](self)
            except Exception as exc:
                items.append({"label": "Left out", "value": "no reading", "tone": "muted", "counts": False,
                              "note": f"{MESHCORE_SENSORS[sid]}: {exc}; the channels after it move up by one"})
                continue
            if "bus_voltage_v" in doc:
                mv = round(doc["bus_voltage_v"] * 1000)
                if node is None and 0 < mv <= 0xFFFF:
                    node = (mv, MESHCORE_SENSORS[sid])
                parts = [f"{_as_meshcore(doc['bus_voltage_v'], 100):.2f} V",
                         f"{_as_meshcore(doc['current_ma'] / 1000.0, 1000):.3f} A"]
                if doc["power_mw"] >= 0:
                    parts.append(f"{int(doc['power_mw'] / 1000.0)} W")
                value = " · ".join(parts)
            else:
                value = f"{_as_meshcore(doc['die_temperature_c'], 10):.1f} °C"
            items.append({"label": f"Channel {channel}", "value": value, "note": MESHCORE_SENSORS[sid]})
            channel += 1
        items.insert(0, {"label": "Channel 1", "value": "0.00 V" if node is None else
                         f"{_as_meshcore(node[0] / 1000.0, 100):.2f} V", "tone": "muted" if node is None else "",
                         "note": f"Voltage of the node: the {node[1]}" if node is not None else
                         "Voltage of the node: none of the rails reads, so OpenHop sends 0 V"})
        return {"id": "meshcore", "section": "Controllers and services", "title": "Telemetry for MeshCore",
                "note": "What OpenHop sends when a MeshCore client asks this repeater for its telemetry, with Sensors in "
                        "OpenHop on (Settings): the voltage of the node, then a channel per sensor of oeHoe that reads, "
                        "in the order of OpenHop's sensor list. A sensor without a reading is left out, and the channels "
                        "after it move up by one. Another sensor in OpenHop with such values takes a channel too, so the "
                        "numbers then move up. Guests get channel 1 only.",
                "items": items}

    @staticmethod
    def _file_item(state: Optional[dict[str, Any]], error: str, now: float, found: dict[str, Any]) -> dict[str, Any]:
        written = _num(_dict(state).get("time_unix_s"))
        age = None if written is None else f"last values {now - written:.1f} s ago"
        if state is None:
            return {"label": "Service", "value": "gives no values", "tone": "bad", "note": error or None, "findings": found}
        if error:
            return {"label": "Service", "value": "gives no good values", "tone": "bad", "note": error, "findings": found}
        return {"label": "Service", "value": "running", "tone": "good", "note": age}

    def _group_service(self, t: dict, error: str, now: float) -> dict[str, Any]:
        service = _dict(t.get("service"))
        name, tone = english.PWR_STATES.get(t.get("state"), (english.pwr_state(t.get("state")), "warn"))
        reasons = _objects(t.get("reasons"))
        known = lora_rf.record(self._rf_good(), lora_rf.STATUS).get("faults_now")
        found = [self._pwr_reason_says(r) for r in reasons if not (known and r.get("code") == "rf_fault")]
        state = {"label": "Power board", "value": name if t else None, "tone": "muted" if error or not t else tone,
                 "note": "; ".join(self._pwr_reasons(t)) or None,
                 "findings": found or (False if reasons else says("pwr_state", f"The service lora-pwr is in the state {name}"))}
        return {"id": "service_pwr", "section": "Controllers and services", "title": "Service lora-pwr",
                "note": _old_note(self._current, now), "items": [
            self._file_item(t or None, error, now, says("lora_pwr", f"{english.sentence(error)} Without it nobody watches the "
                                                                    "temperatures, so oeHoe transmits only short packets", PWR_TODO)),
            state,
            {"label": "Running since", "value": service.get("start_utc")},
            {"label": "Version", "value": service.get("version")},
        ]}

    PWR_REASONS = {"no_temperature": (health.COOLING, "no_temperature", ONCE), "fan_stalled": (health.COOLING, "fan", checks.FAN),
                   "fan_pwm_failed": (health.COOLING, "fan_pwm", PWR_TODO), "rf_fault": (health.CONTROLLERS, "rf_fault", ONCE),
                   "pg_5v_low": (health.POWER, "pg_5v", checks.CHARGER), "pi_overcurrent": (health.POWER, "pi_current", checks.USB),
                   "tx_amplifier_temp_unreadable": (health.COOLING, "temp_tx_amplifier", ONCE),
                   "tx_amplifier_hot": (health.COOLING, "temp_tx_amplifier", checks.AIR)}

    def _pwr_reason_says(self, reason: dict[str, Any]) -> dict[str, Any]:
        code = str(reason.get("code"))
        check, key, todo = self.PWR_REASONS.get(code) or (
            (health.COOLING, f"temp_{str(reason.get('sensor')).lower()}", ONCE if code == "sensor_unreadable" else checks.AIR)
            if code.startswith("temp_") or code == "sensor_unreadable" else (health.CONTROLLERS, f"pwr_{code}", ""))
        return says(key, english.sentence(english.pwr_reason(reason)).rstrip("."), todo, check=check)


SENSORS: dict[str, Callable[[StackExtension], dict[str, Any]]] = {
    "power-board": lambda x: x._power_board(),
    "rf-board": lambda x: x._rf_board(),
    "input-15v": lambda x: x._input_15v(),
    "rail-5v-pi": lambda x: x._rail_sensor("5v_pi"),
    "rail-5v-rf": lambda x: x._rail_sensor("5v_rf"),
    "temp-pi-converter": lambda x: x._temperature_sensor("pi_converter"),
    "temp-usb-c": lambda x: x._temperature_sensor("usb_port"),
    "temp-pa": lambda x: x._temperature_sensor("tx_amplifier"),
    "temp-clock": lambda x: x._temperature_sensor("clock_chip"),
    "temp-controller": lambda x: x._temperature_sensor("controller"),
}


def create_extension(board: dict[str, Any], options: dict[str, Any]) -> StackExtension:
    return StackExtension(board, options)
