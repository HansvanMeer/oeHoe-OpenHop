# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Part of the support for the oeHoe stack."""
from __future__ import annotations

import json
import math
import re
from typing import Any, Callable, Optional

from .lora_pwr import limits

Texts = dict[str, Callable[[dict[str, Any]], str]]


def _int(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _fixed(value: Any, decimals: int = 1) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "?"
    return f"{value:.{decimals}f}"


def shown(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return json.dumps(value, ensure_ascii=False)[:40]
    return f"{value:g}"


def file_format(value: Any) -> str:
    return "no format" if value is None else f"format {shown(value)}"


TEMP_NAMES = {
    "pi_converter": "Pi 5 V converter (U11)",
    "usb_port": "USB-C input (U12)",
    "tx_amplifier": "Transmit amplifier (RT601)",
    "clock_chip": "Real-time clock (U13)",
}


def told(text: Any) -> str:
    line = " ".join(text[:4000].split()) if isinstance(text, str) else ""
    line = re.sub(r"\boehoe\b", "oeHoe", re.sub(r" ?\([BE]\d+\)", "", line))
    return line if len(line) <= 400 else line[:399] + "…"


def sentence(text: str) -> str:
    start = text[:1] if text.startswith("oeHoe") else text[:1].upper()
    return start + text[1:] + ("" if text[-1:] in ".!?…" else ".")


def _by_code(texts: Texts, obj: Any, kind: str) -> str:
    if not isinstance(obj, dict):
        return ""
    code = obj.get("code")
    make = texts.get(code) if isinstance(code, str) else None
    return make(obj) if make is not None else told(obj.get("text")) or f"{kind} {shown(code)}"


def _error(obj: dict[str, Any]) -> str:
    error = obj.get("error")
    return f" ({error})" if isinstance(error, str) and re.match(r"^\[Errno \d+\] [ -~]*$", error) else ""


def choice(table: dict[int, str], value: Any) -> Optional[str]:
    number = _int(value)
    if number is None:
        return None
    return table.get(number, f"unknown ({number})")


def bits(table: dict[int, str], value: Any, empty: str = "none") -> Optional[str]:
    number = _int(value)
    if number is None:
        return None
    names = [table.get(bit, f"bit {bit}") for bit in range(number.bit_length()) if number >> bit & 1]
    return ", ".join(names) or empty


def duration(seconds: Any) -> Optional[str]:
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not 0 <= seconds < math.inf:
        return None
    s = int(seconds)
    days, s = divmod(s, 86400)
    hours, s = divmod(s, 3600)
    minutes, s = divmod(s, 60)
    for whole, part, text in ((days, hours, f"{days} d {hours} h"), (hours, minutes, f"{hours} h {minutes} min"),
                              (minutes, s, f"{minutes} min {s} s")):
        if whole:
            return text if part else text.rsplit(" ", 2)[0]
    return f"{s} s"


PWR_STATES = {
    limits.NORMAL: ("normal", "good"),
    limits.ATTENTION: ("attention", "warn"),
    limits.REDUCE: ("reduced", "warn"),
    limits.RF_OFF: ("transmitting off", "bad"),
    limits.SHUTDOWN: ("shutting down", "bad"),
}
PWR_LEDS = {"on": "on", "off": "off"}
PWR_CPU = {"normal": "normal", "powersave": "power saving", "minimum": "minimum"}


def pwr_state(word: Any) -> str:
    return PWR_STATES[word][0] if isinstance(word, str) and word in PWR_STATES else f"unknown state ({word})"


def _temp(reason: dict[str, Any]) -> str:
    sensor = str(reason.get("sensor"))
    return TEMP_NAMES.get(sensor.lower(), "A temperature that oeHoe does not know")


def _temp_at(state: str) -> Callable[[dict[str, Any]], str]:
    return lambda r: (f"{_temp(r)} at {_fixed(r.get('value_c'))} °C ({pwr_state(state)} from "
                      f"{_fixed(r.get('limit_c'))} °C)")


_PWR_REASONS: Texts = {
    "sensor_unreadable": lambda r: f"{_temp(r)}: no reading"
                                   + (f" (last level: {pwr_state(r['last_state'])})" if r.get("last_state") else ""),
    "temp_shutdown_pending": lambda r: f"{_temp(r)} at {_fixed(r.get('value_c'))} °C (shutting down from "
                                       f"{_fixed(r.get('limit_c'))} °C, after a second reading)",
    "temp_attention": _temp_at(limits.ATTENTION),
    "temp_reduce": _temp_at(limits.REDUCE),
    "temp_rf_off": _temp_at(limits.RF_OFF),
    "temp_shutdown": _temp_at(limits.SHUTDOWN),
    "no_temperature": lambda r: "no temperature of the power board can be read: the heat is not watched",
    "fan_stalled": lambda r: "the fan has stopped ("
                             + ("no speed" if r.get("speed_rpm") is None else f"{_fixed(r['speed_rpm'], 0)} rpm")
                             + f" at {_fixed(r.get('pwm_pct'), 0)} %)",
    "rf_fault": lambda r: "RF_FAULT: the controller on the RF board reports a fault",
    "pg_5v_low": lambda r: "PG_5V low: the 5 V rail is not good",
    "pi_overcurrent": lambda r: f"current on +5V_PI {_fixed(r.get('value_a'))} A (above {_fixed(r.get('limit_a'))} A)",
    "tx_amplifier_temp_unreadable": lambda r: f"{TEMP_NAMES['tx_amplifier']}: no reading for {_fixed(r.get('for_s'), 0)} s or more, fan "
                                   "at full speed",
    "fan_pwm_failed": lambda r: "the fan cannot be controlled: its PWM cannot be set"
                                + ("" if r.get("for_s") is None else f" (for {_fixed(r['for_s'], 0)} s)"),
    "tx_amplifier_hot": lambda r: f"{TEMP_NAMES['tx_amplifier']} at {_fixed(r.get('value_c'))} °C: fan at full speed",
}

_PWR_READ_ERRORS: Texts = {
    "missing": lambda e: "the service lora-pwr does not run (no state file)",
    "unreadable": lambda e: "the state file of lora-pwr cannot be read: "
                            + re.sub(r": '[^']*'$", "", str(e.get("error") or "no reason given")),
    "not_object": lambda e: "the state file of lora-pwr does not hold a JSON object",
    "unknown_format": lambda e: f"the state file of lora-pwr has {file_format(e.get('format'))}; oeHoe knows format 3",
    "no_valid_time": lambda e: "the state file of lora-pwr has no valid time",
    "stale": lambda e: f"the service lora-pwr does not run (its state file is {_fixed(e.get('age_s'), 0)} s old)",
    "unknown_state": lambda e: f"lora-pwr gives an unknown state {shown(e.get('state'))}",
}


def pwr_reason(reason: Any) -> str:
    return _by_code(_PWR_REASONS, reason, "reason")


def pwr_read_error(error: Any) -> str:
    return _by_code(_PWR_READ_ERRORS, error, "the state file of lora-pwr is not good:")


RF_RECORDS = {
    "IDENTITY": "identity", "UID": "UID", "STATUS": "status", "MEASUREMENTS": "measurements",
    "RX_LEVELS": "receive levels", "BOARD": "board", "COUNTERS": "counters", "NOW": "now", "PEAKS": "peaks",
    "TX_SETTINGS": "transmit settings", "RX_SETTINGS": "receive settings", "LEDS": "LEDs", "HOST": "host",
    "NOTIFICATIONS": "notifications", "OTP_LABEL": "OTP label", "COMMAND": "command",
    "FULL_POWER_STATE": "full power state", "FULL_POWER": "full power",
}
RF_STATES = {0: "starting", 1: "normal", 2: "fault, transmit amplifier off", 3: "calibration mode",
             4: "default settings (flash not valid)"}
RF_FAULTS = {0: "transmit amplifier too hot", 1: "transmitted too long", 2: "antenna", 3: "receiver overloaded",
             4: "interference or oscillation", 5: "supply", 6: "settings not valid", 7: "calibration not valid",
             8: "temperature reading not valid", 9: "board does not match the firmware"}
RF_EVENTS = {0: "settings changed", 1: "settings saved", 2: "receive attenuator changed", 3: "host gone", 4: "host back",
             5: "watchdog reset seen", 6: "OTP label written"}
RF_RESET_CAUSES = {0: "power on", 1: "reset line", 2: "software", 3: "watchdog", 4: "configuration reloaded", 5: "low power"}
RF_TX_STATES = {0: "allowed", 1: "limited by heat", 2: "blocked: fault", 3: "blocked: calibration mode",
                4: "blocked: the transmit amplifier is off in this firmware"}
RF_TX_NOW = {0: "radio A", 1: "radio B"}
RF_TX_MODES = {0: "fixed transmit attenuator", 1: "set to the requested power"}
RF_ANTENNA_ACTIONS = {0: "report only", 1: "reduce power"}
RF_RX_MODES = {0: "off (0 dB)", 1: "fixed", 2: "automatic", 3: "advice only"}
RF_PROFILES = {0: "progressive (sensitive)", 1: "normal", 2: "conservative (robust)"}
RF_LED_MODES = {0: "off", 1: "on", 2: "warnings and faults only", 3: "while transmitting, and warnings and faults"}
RF_HOST_KINDS = {1: "Pi with meshtasticd", 2: "Pi with openHop", 3: "ESP32 with Meshtastic",
                 4: "ESP32 with MeshCore", 0xFE: "own software", 0xFF: "unknown"}
RF_COMMANDS = {0: "none yet", 1: "save settings", 2: "default settings", 3: "restart", 4: "calibration mode on",
               5: "calibration mode off", 6: "to the bootloader", 7: "the antenna was looked at"}
RF_RESULTS = {0: "done", 1: "clipped", 2: "unknown record", 3: "read only", 4: "wrong length",
              5: "wrong check value", 6: "wrong or missing key", 7: "not in this state", 8: "unknown command",
              9: "not valid", 10: "failed afterwards"}


UNKNOWN_RECORD = "one that oeHoe does not know"


def _the_record(name: Any, before: str = "the record") -> str:
    known = record_name(name)
    return "a record that oeHoe does not know" if known == UNKNOWN_RECORD else f"{before} {known}"


def record_name(name: Any) -> str:
    return RF_RECORDS.get(str(name), UNKNOWN_RECORD)


def board_name(name: Any) -> str:
    return re.sub(r"^(?:[\w-]+ )?RF dual\b", "Dual-RF", str(name))


FULL_POWER_CAUSES = {
    "no_record": "the setting for it on this board has not been found yet",
    "guard_not_tested": "the fast antenna guard has not been tested on this board yet",
    "packet_cut": "the antenna sent almost everything back, and the packet was cut off",
    "too_much_reflection": "the antenna sends back more than it may at full power",
    "reflected_too_low": "the reflected power reads so low that a bad antenna might not show",
    "forward_off": "the forward power is not what this board gives",
    "tx_amplifier_level_off": "the detector in the transmit amplifier does not read what it does on this board",
    "tx_amplifier_fault": "a fault switched the transmit amplifier off",
}


def full_power_cause(code: Any) -> str:
    if not isinstance(code, str) or not code:
        return ""
    return FULL_POWER_CAUSES.get(code) or "a cause that oeHoe does not know"


def _no_full_power(obj: dict[str, Any]) -> str:
    cause = full_power_cause(obj.get("cause"))
    return f" ({cause})" if cause else ""


_RF_REASONS: Texts = {
    "not_read_yet": lambda r: "not read yet",
    "bus_locked": lambda r: "the bus is locked: an update or the bootloader command of lora_rf is running",
    "update_unfinished": lambda r: "an update or the bootloader command did not finish: the controller is left alone",
    "controller_no_answer": lambda r: f"the controller does not answer{_error(r)}: the RF board is off, or has no firmware",
    "not_our_firmware": lambda r: "the controller does not run the firmware of the oeHoe stack",
    "identity_unreadable": lambda r: f"the identity of the controller cannot be read{_error(r)}",
    "record_unreadable": lambda r: f"reading {_the_record(r.get('record'))} failed{_error(r)}",
    "heartbeat_stale": lambda r: "no fresh heartbeat of oeHoe: lora-rf writes nothing to the controller",
    "rf_int_low": lambda r: "RF_INT low: the controller reports a fault or an event",
    "rf_int_unreadable": lambda r: f"RF_INT cannot be read{_error(r)}",
    "rf_int_off": lambda r: "lora-rf does not read it: switched off when it was started",
    "faults_now": lambda r: f"faults now: {bits(RF_FAULTS, r.get('faults'))}",
    "host_write_failed": lambda r: f"writing the record host failed{_error(r)}",
    "full_power_held_back": lambda r: f"no full power for now{_no_full_power(r)}: the controller tries again by itself",
    "full_power_blocked": lambda r: f"no full power{_no_full_power(r)}: look at the antenna and its cable, and then "
                                    "confirm it under Full power on the tab Settings",
}


def rf_reason(reason: Any) -> str:
    return _by_code(_RF_REASONS, reason, "reason")


ADVICE_NAMES = {
    "strong_station": "Strong station in the band",
    "out_of_band_signal": "Strong signal outside the band",
    "receiver_overload": "Receiver overloaded",
    "in_band_interference": "Interference in the band",
    "rx_attenuating": "Receive attenuator is on",
    "noise_floor_high": "Noise floor high",
    "noise_floor_frozen": "Receiver seems stuck",
}


def advice_name(item: dict[str, Any]) -> str:
    code = str(item.get("code"))
    name = ADVICE_NAMES.get(code) or "New advice"
    radio = item.get("radio")
    return f"{name} (radio {radio.upper()})" if isinstance(radio, str) and radio else name


LABELS = {"profile": "the profile", "mode": "the mode", "rx_attenuation_fixed_db": "the fixed setting",
          "max_attenuation_db": "the largest attenuation", "margin_db": "the margin",
          "response_time_s": "the response time", "hysteresis_db": "the hysteresis",
          "antenna": "the antenna",
          "brightness_pct": "the brightness", "fan_min_pct": "the lowest speed", "fan_fixed_pct": "the fixed speed",
          "power_sma_dbm": "the power at the SMA", "radio_dbm": "the level of radio A",
          "noise_a_dbm": "the noise floor of radio A", "noise_b_dbm": "the noise floor of radio B",
          "stuck_a": "whether radio A hangs", "stuck_b": "whether radio B hangs", "format": "the format",
          "request": "the request", "lowest": "lowest"}
UNITS = {"_db": " dB", "_s": " s", "_pct": " %", "_dbm": " dBm"}


def unit(key: Any) -> str:
    return next((text for suffix, text in UNITS.items() if str(key).endswith(suffix)), "")


def label(key: Any) -> str:
    return LABELS.get(str(key)) or shown(str(key))


def _value(obj: dict[str, Any]) -> str:
    value = obj.get("value")
    number = isinstance(value, (int, float)) and not isinstance(value, bool)
    return f"{label(obj.get('key'))} {shown(value)}{unit(obj.get('key')) if number else ''}"


def _choices(allowed: Any) -> str:
    items = allowed if isinstance(allowed, list) else []
    words = [str(a) if isinstance(a, str) and re.fullmatch(r"[a-z0-9_]{1,30}", a) else shown(a) for a in items[:6]]
    return ", ".join(words) + (f" and {len(items) - 6} more" if len(items) > 6 else "") if words else "the list"


def _cause(obj: dict[str, Any]) -> str:
    cause = rf_reason(obj.get("cause"))
    return f": {cause}" if cause else ""


_REFUSALS: Texts = {
    "bad_message": lambda r: "the service could not read the request",
    "unknown_format": lambda r: "the service does not know format 3",
    "unknown_request": lambda r: f"the service does not know the request {shown(r.get('request'))}",
    "missing_key": lambda r: f"{label(r.get('key'))} is missing",
    "not_a_number": lambda r: f"{label(r.get('key'))} is not a number",
    "out_of_range": lambda r: f"{_value(r)} is outside {shown(r.get('min'))} to {shown(r.get('max'))}{unit(r.get('key'))}",
    "not_a_step": lambda r: f"{_value(r)} is not a step of {shown(r.get('step'))}{unit(r.get('key'))}",
    "unknown_choice": lambda r: f"{_value(r)} is not one of {_choices(r.get('allowed'))}",
    "not_a_bool": lambda r: f"{label(r.get('key'))} is not true or false",
    "sender_not_allowed": lambda r: "oeHoe may not send to this service: its user is not in the group of the service",
    "heartbeat_stale": lambda r: "lora-rf has no fresh heartbeat of oeHoe",
    "controller_unavailable": lambda r: f"the controller cannot be reached now{_cause(r)}",
    "power_below_range": lambda r: f"with radio A at {shown(r.get('radio_dbm'))} dBm the SMA gets no less than "
                                   f"{shown(r.get('min_sma_dbm'))} dBm, as lora-rf calculates it",
    "not_in_firmware": lambda r: "the firmware of the controller does not know it yet: it needs protocol "
                                 f"{shown(r.get('protocol'))} or newer",
    "save_too_soon": lambda r: f"saving is allowed once per {shown(r.get('interval_s'))} s",
    "save_daily_limit": lambda r: f"the settings were saved {shown(r.get('per_day'))} times in 24 hours, the limit",
    "controller_rejected": lambda r: "the controller refused it ("
                                f"{choice(RF_RESULTS, r.get('result')) or 'result ' + shown(r.get('result'))})",
    "controller_busy_writing": lambda r: "the controller is still writing its flash",
    "service_busy": lambda r: f"the service did not get to it within {shown(r.get('wait_s'))} s",
    "controller_refused_write": lambda r: f"the controller refused to write {_the_record(r.get('record'), 'its')}",
    "command_not_processed": lambda r: "the controller did not process the command",
    "controller_error": lambda r: "the controller did not answer well" + ("; something was written" if r.get("written") else ""),
    "service_error": lambda r: "an error in the service" + ("; something was written" if r.get("written") else ""),
    "result_unknown": lambda r: f"the result did not come within {shown(r.get('wait_s'))} s",
    "commands_overlapped": lambda r: "a command of another writer came right after it",
}

_NOTES: Texts = {
    "controller_clipped": lambda n: "the controller clipped the value",
    "counters_rose": lambda n: "the counters of refused writes rose",
    "save_accepted": lambda n: "the controller writes its flash when no radio transmits",
    "nothing_to_save": lambda n: "the flash already held these settings",
    "tx_settings_lowest": lambda n: "the transmit power stayed at its lowest; oeHoe sends its wish again",
    "uncalibrated": lambda n: "uncalibrated: typical values",
    "without_power_meter": lambda n: "the values of this board, measured without a power meter: within about 1 dB",
    "full_power_waits": lambda n: f"the next packet still goes out with the transmit attenuator at {shown(n.get('tx_attenuation_db'))} dB"
                                  f"{_no_full_power(n)}: the controller gives more power only after a good packet",
    "power_above_range": lambda n: f"with radio A at {shown(n.get('radio_dbm'))} dBm the SMA gets no more than "
                                   f"{shown(n.get('max_sma_dbm'))} dBm, as lora-rf calculates it",
    "radio_dbm_not_used": lambda n: "the level of radio A was not used",
    "noise_unknown": lambda n: f"{label(n.get('key'))} passed on as unknown",
    "stuck_unknown": lambda n: f"{label(n.get('key'))} passed on as unknown",
}


def refusal(reason: Any) -> str:
    return _by_code(_REFUSALS, reason, "reason")


def note(remark: Any) -> str:
    return _by_code(_NOTES, remark, "note")
