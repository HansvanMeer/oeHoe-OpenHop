# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Part of the support for the oeHoe stack."""

from __future__ import annotations

import datetime
import json
import math
from typing import Optional

from . import records as r

FORMAT = 3

ACCEPTED, REFUSED, ERROR, UNCERTAIN = "accepted", "refused", "error", "uncertain"


RX_MODE_WORDS = {0: "off", 1: "fixed", 2: "automatic", 3: "advice_only"}
RX_MODE_REQUEST = {"fixed": 1, "automatic": 2, "advice_only": 3}
PROFILE_WORDS = {0: "progressive", 1: "normal", 2: "conservative"}
OFF_ON_WORDS = {0: "off", 1: "on"}
LEDS_MODE_WORDS = {0: "off", 1: "on", 2: "warnings", 3: "tx_and_warnings"}

FULL_POWER_WORDS = {0: "not_available", 1: "off", 2: "checking", 3: "on", 4: "held_back", 5: "blocked"}
FULL_POWER_REASONS = {
    1: ("no_record", "the setting for full power of this board has not been found yet"),
    2: ("guard_not_tested", "the fast antenna guard has not been tested on this board yet"),
    3: ("packet_cut", "the antenna sent almost everything back, and the packet was cut off"),
    4: ("too_much_reflection", "the antenna sends back more than it may at full power"),
    5: ("reflected_too_low", "the reflected power reads so low that a bad antenna might not show"),
    6: ("forward_off", "the forward power is not what this board gives"),
    7: ("tx_amplifier_level_off", "the level at the transmit amplifier is not what this board gives"),
    8: ("tx_amplifier_fault", "a fault switched the transmit amplifier off"),
}
FULL_POWER_METHOD_WORDS = {1: "amplifier_curve", 2: "power_meter"}
DAY_ZERO = datetime.date(2026, 1, 1)


def _invert(table: dict) -> dict:
    return {v: k for k, v in table.items()}


def dbm(v: Optional[float]) -> str:
    return "?" if v is None else f"{v:+.1f} dBm"


def fields(name: str, raw: dict) -> dict:
    return {f.name: r.value(f, raw[f.name]) for f in r.BY_NAME[name].fields}


def texts(name: str, raw: dict) -> dict:
    return {f.name: r.show(f, raw[f.name]) for f in r.BY_NAME[name].fields}


def record(name: str, data: bytes, read_utc: Optional[str]) -> dict:
    data = bytes(data)
    if name == "OTP_LABEL" and data == b"\xff" * len(data):
        return {"fields": None, "text": None, "bytes": data.hex(), "read_utc": read_utc}
    raw = r.decode(r.BY_NAME[name], data)
    return {"fields": fields(name, raw), "text": texts(name, raw), "bytes": data.hex(), "read_utc": read_utc}


def rx_settings_words(raw: dict) -> dict:
    v = fields("RX_SETTINGS", raw)
    v["mode"] = RX_MODE_WORDS.get(raw["mode"], raw["mode"])
    v["profile"] = PROFILE_WORDS.get(raw["profile"], raw["profile"])
    v["rx_amplifiers"] = OFF_ON_WORDS.get(raw["rx_amplifiers"], raw["rx_amplifiers"])
    return v


def leds_words(raw: dict) -> dict:
    return {"mode": LEDS_MODE_WORDS.get(raw["mode"], raw["mode"]), "brightness": raw["brightness"],
            "brightness_pct": round(raw["brightness"] * 100 / 255)}


def full_power(state: dict, rec: Optional[dict]) -> dict:
    s = fields("FULL_POWER_STATE", state)
    why = state["reason"]
    there = rec is not None and rec["layout"] == 1
    v = fields("FULL_POWER", rec) if there else {}
    return {
        "state": FULL_POWER_WORDS.get(state["state"], state["state"]),
        "reason": reason(*FULL_POWER_REASONS.get(why, ("unknown", f"reason {why}"))) if why else None,
        "tx_attenuation_min_db": s["tx_attenuation_min_db"],
        "guard_cuts": s["guard_cuts"],
        "last_cut": None if s["last_cut_ms"] is None else {
            "time_ms": s["last_cut_ms"], "forward_dbm": s["last_cut_forward_dbm"],
            "reflection_db": s["last_cut_reflection_db"], "tx_attenuation_db": s["last_cut_tx_attenuation_db"]},
        "board": None if not there else {
            "tx_attenuation_min_db": v["tx_attenuation_min_db"], "power_sma_dbm": v["power_sma_dbm"],
            "method": FULL_POWER_METHOD_WORDS.get(rec["method"], rec["method"]),
            "measured": (DAY_ZERO + datetime.timedelta(days=rec["measured_day"])).isoformat()},
    }


def reason(code: str, text: str, **keys) -> dict:
    d = {"code": code}
    d.update(keys)
    d["text"] = text
    return d


def faults_text(mask: int) -> str:
    return r.bit_names(r.FAULTS, mask)


def not_read_yet() -> dict:
    return reason("not_read_yet", "not read yet")


def bus_locked() -> dict:
    return reason("bus_locked", "the lock on the bus is taken or cannot be opened: an update of the RF board or "
                                "another program on the bus runs (0x56 not addressed)")


def update_unfinished(marker: str, state: str, recover: str) -> dict:
    return reason("update_unfinished", f"the update or the bootloader command is not finished ({state}): 0x56 not "
                                       f"addressed, because the bootloader may run there. Back to the firmware: "
                                       f"{recover}", marker=marker, recover=recover)


def controller_no_answer(error: str) -> dict:
    return reason("controller_no_answer", f"the controller on 0x56 does not answer ({error}): RF off, or no firmware",
                  error=error)


def not_our_firmware() -> dict:
    return reason("not_our_firmware", "no firmware for this board answers on 0x56 (IDENTITY without the magic LF)")


def identity_unreadable(error: str) -> dict:
    return reason("identity_unreadable", f"IDENTITY cannot be read: {error}", error=error)


def record_unreadable(record_name: str, error: str) -> dict:
    return reason("record_unreadable", f"{record_name} cannot be read: {error}", record=record_name, error=error)


def heartbeat_stale(age_s: Optional[float], limit_s: float) -> dict:
    when = "none received yet" if age_s is None else f"the last one {age_s:.1f} s ago"
    return reason("heartbeat_stale", f"no fresh heartbeat of oeHoe ({when}, at most {limit_s:g} s): the service "
                                     "writes nothing to 0x56", age_s=age_s, limit_s=limit_s)


def rf_int_low() -> dict:
    return reason("rf_int_low", "RF_INT low: the controller reports a fault or an event")


def rf_int_unreadable(error: str) -> dict:
    return reason("rf_int_unreadable", f"RF_INT cannot be read: {error}; the service still reads STATUS flag 2 "
                                       "every round", error=error)


def rf_int_off() -> dict:
    return reason("rf_int_off", "RF_INT is not read (switched off with --rf-int none); the service still reads STATUS "
                                "flag 2 every round")


def faults_now(mask: int) -> dict:
    return reason("faults_now", f"faults now: {faults_text(mask)}", faults=mask)


def host_write_failed(error: str) -> dict:
    return reason("host_write_failed", f"HOST not written: {error}", error=error)


def full_power_held_back(fp: dict) -> dict:
    code, why = (fp["reason"]["code"], fp["reason"]["text"]) if fp["reason"] else (None, "the reason is not known")
    if fp["state"] == "blocked":
        return reason("full_power_blocked", f"no full power ({why}): look at the antenna and its cable; full power "
                                            "comes back once you confirm that you did", cause=code,
                      guard_cuts=fp["guard_cuts"])
    return reason("full_power_held_back", f"no full power for now ({why}); the controller tries again by itself",
                  cause=code)


def shown(value) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError):
        return repr(value)


def echo(value):
    try:
        json.dumps(value, allow_nan=False)
    except (TypeError, ValueError):
        return None
    return value


def bad_message(detail: str) -> dict:
    return reason("bad_message", detail, detail=detail)


def unknown_format(fmt) -> dict:
    return reason("unknown_format", f"unknown format {shown(fmt)} (expected {FORMAT})", format=echo(fmt))


def unknown_request(request, known) -> dict:
    return reason("unknown_request", f"unknown request {shown(request)} (known: {', '.join(known)})",
                  request=echo(request), known=list(known))


def missing_key(key: str) -> dict:
    return reason("missing_key", f"{key} is missing", key=key)


def not_a_number(key: str) -> dict:
    return reason("not_a_number", f"{key} is not a number", key=key)


def out_of_range(key: str, value, lo, hi) -> dict:
    return reason("out_of_range", f"{key} {value} is outside {lo:g} to {hi:g}", key=key, value=value, min=lo, max=hi)


def not_a_step(key: str, value, step) -> dict:
    return reason("not_a_step", f"{key} {value} is not a multiple of {step:g}", key=key, value=value, step=step)


def unknown_choice(key: str, value, allowed) -> dict:
    return reason("unknown_choice", f"{key} {shown(value)} is not one of {', '.join(allowed)}", key=key,
                  value=echo(value), allowed=list(allowed))


def not_a_mask(key: str) -> dict:
    return reason("not_a_mask", f"{key} is not a bit mask from 0 to 0xFFFF", key=key)


def not_a_bool(key: str) -> dict:
    return reason("not_a_bool", f"{key} is not true or false", key=key)


def nothing_to_acknowledge() -> dict:
    return reason("nothing_to_acknowledge", "nothing to acknowledge: faults and events are both 0")


def sender_not_allowed(uid: int, group: str) -> dict:
    return reason("sender_not_allowed", f"the sender (uid {uid}) is not in the group {group}", uid=uid, group=group)


def heartbeat_refused(age_s: Optional[float], limit_s: float) -> dict:
    return reason("heartbeat_stale", "no fresh heartbeat: the service then writes nothing to the controller (send a "
                                     "heartbeat first)", age_s=age_s, limit_s=limit_s)


def controller_unavailable(cause: Optional[dict]) -> dict:
    why = cause["text"] if cause else "not read"
    return reason("controller_unavailable", f"0x56 cannot be addressed now: {why}", cause=cause)


def power_below_range(radio_dbm: float, min_sma_dbm: Optional[float], source: str = "typical") -> dict:
    least = (f"typically no less than {dbm(min_sma_dbm)} can be reached at the SMA" if source == "typical" else
             f"this board gives no less than {dbm(min_sma_dbm)} at the SMA")
    return reason("power_below_range", f"with the radio at {dbm(radio_dbm)}, {least} (transmit attenuator at most 31.5 "
                                       "dB): "
                                       "TX_SETTINGS not changed; set the radio lower and send the request again",
                  radio_dbm=radio_dbm, min_sma_dbm=min_sma_dbm)


def save_too_soon(interval_s: float, every_save: bool = False) -> dict:
    why = ("each save moves TX_SETTINGS to the lowest power and back, also when nothing is written" if every_save else
           "the flash wears out")
    return reason("save_too_soon", f"save at most once per {interval_s:.0f} s ({why})", interval_s=interval_s)


def save_daily_limit(per_day: int) -> dict:
    return reason("save_daily_limit", f"saved {per_day} times in 24 hours already: the service does not save any "
                                      "more today (the flash wears out)", per_day=per_day)


def controller_rejected(result: int) -> dict:
    text = r.RESULTS.get(result, "?")
    why = ": already saving, or less than 10 s after the last time" if result == 7 else ""
    return reason("controller_rejected", f"result {result} ({text}){why}", result=result, result_text=text)


def service_busy(wait_s: float) -> dict:
    return reason("service_busy", f"the service did not get to it within {wait_s:g} s (the bus is slow or taken): "
                                  "nothing was written", wait_s=wait_s)


def controller_refused_write(record_name: str, record_id: int) -> dict:
    error = f"record 0x{record_id:02X} refused by the controller (key, length or PEC)"
    return reason("controller_refused_write", f"{error}: {record_name} not changed; send the request again",
                  error=error,
                  record=record_name)


def command_not_processed(other_writer: bool = False) -> dict:
    why = "COMMAND only counted a command of another writer" if other_writer else "the counter of COMMAND did not move"
    return reason("command_not_processed", f"the command was not processed ({why})")


def controller_busy_writing() -> dict:
    return reason("controller_busy_writing", "the controller is still writing its flash or OTP (STATUS flag 7): "
                                             "nothing was "
                                        "written; send save again later")


def commands_overlapped(command: int) -> dict:
    text = r.COMMANDS.get(command, "?")
    return reason("commands_overlapped", f"a command of another writer ({command}, {text}) came right after the save "
                                         "command: whether the save was accepted is not known; look at save_count in "
                                         "state.json", command=command, command_text=text)


def _after(written: bool) -> str:
    return ("already written: look in state.json whether the request worked" if written
            else "nothing was written")


def controller_error(error: str, written: bool) -> dict:
    return reason("controller_error", f"the controller does not answer well: {error}; {_after(written)}", error=error,
                  written=written)


def service_error(error: str, written: bool) -> dict:
    return reason("service_error", f"error in the service: {error}; {_after(written)}", error=error, written=written)


def result_unknown(wait_s: float) -> dict:
    return reason("result_unknown", f"the service is carrying out the request, but the result did not come within "
                                    f"{wait_s:g} s: look in state.json whether it worked", wait_s=wait_s)


def noise_unknown(key: str, error: str) -> dict:
    return reason("noise_unknown", f"{error}: passed on as unknown", key=key, error=error)


def stuck_unknown(key: str, error: str) -> dict:
    return reason("stuck_unknown", f"{error}: passed on as unknown", key=key, error=error)


def power_above_range(radio_dbm: float, max_sma_dbm: Optional[float], tx_attenuation_min_db: float, limited_by: str,
                      source: str = "typical") -> dict:
    most = (f"more than typically {dbm(max_sma_dbm)} at the SMA cannot be reached" if source == "typical" else
            f"this board gives no more than {dbm(max_sma_dbm)} at the SMA")
    why = ", as long as the version of the firmware is not known" if limited_by == "unknown" else ""
    return reason("power_above_range", f"{most} with the radio at {dbm(radio_dbm)} (transmit attenuator at least "
                                       f"{tx_attenuation_min_db:.1f} dB{why})",
                  radio_dbm=radio_dbm, max_sma_dbm=max_sma_dbm, tx_attenuation_min_db=tx_attenuation_min_db,
                  limited_by=limited_by)


def controller_clipped() -> dict:
    return reason("controller_clipped", "the controller clipped the value (result 1)")


def uncalibrated() -> dict:
    return reason("uncalibrated", "uncalibrated: typical values")


def without_power_meter() -> dict:
    return reason("without_power_meter", "the values of this board, measured without a power meter: within about 1 dB")


def full_power_waits(fp: Optional[dict], tx_attenuation_db: float) -> dict:
    cause = fp["reason"]["code"] if fp and fp["reason"] else None
    why = f" ({fp['reason']['text']})" if cause else ""
    return reason("full_power_waits", "the next packet still goes out with the transmit attenuator at "
                                      f"{tx_attenuation_db:.1f} dB{why}: the controller "
                                      "gives more power only after a good packet", tx_attenuation_db=tx_attenuation_db,
                                      cause=cause)


def not_in_firmware(request: str, since: tuple) -> dict:
    text = f"{since[0]}.{since[1]}"
    return reason("not_in_firmware", f"{request} needs firmware with protocol {text} or newer", protocol=text)


def counters_rose(record_name: str) -> dict:
    return reason("counters_rose", f"the counters of refused writes rose (another writer on the bus?), but "
                                   f"{record_name} is as requested")


def save_accepted(max_wait_s: float) -> dict:
    return reason("save_accepted", f"accepted: the write starts when no radio transmits (at most {max_wait_s:g} s); "
                                   "watch STATUS flag 7 and save_count in state.json", max_wait_s=max_wait_s)


def tx_settings_lowest(tx_attenuation_db: float, why: str) -> dict:
    return reason("tx_settings_lowest", "TX_SETTINGS stay at the lowest power (mode 0, transmit attenuator "
                                        f"{tx_attenuation_db:.1f} dB) after "
                                        f"the save ({why}): send tx_power again", tx_attenuation_db=tx_attenuation_db)


def nothing_to_save() -> dict:
    return reason("nothing_to_save", "the flash already holds these settings (with TX_SETTINGS at the lowest power): "
                                     "nothing was written")


def radio_dbm_not_used(error: str) -> dict:
    return reason("radio_dbm_not_used", f"{error}: not used (the lowest power is set without it); the typical values "
                                        "are "
                                     "null", key="radio_dbm", error=error)


REQUESTS = ("heartbeat", "tx_power", "acknowledge", "save", "rx_settings", "leds", "antenna_checked")
POWER_SMA_DBM = (0.0, 30.0)
RADIO_DBM = (-9.0, 22.0)
NOISE_DBM = (-150.0, 0.0)

RX_KEYS = (("profile", None, None, _invert(PROFILE_WORDS)),
           ("mode", None, None, RX_MODE_REQUEST),
           ("rx_attenuation_fixed_db", (0.0, 31.5), 0.5, None),
           ("max_attenuation_db", (0.0, 31.5), 0.5, None),
           ("margin_db", (0.0, 20.0), 0.5, None),
           ("response_time_s", (1, 255), 1, None),
           ("hysteresis_db", (0.0, 10.0), 0.5, None))


class RequestError(Exception):
    def __init__(self, why: dict):
        super().__init__(why["text"])
        self.reason = why


def get_number(d: dict, key: str, bounds: tuple, step=None, required: bool = True) -> Optional[float]:
    v = d.get(key)
    if v is None:
        if required:
            raise RequestError(missing_key(key))
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or (isinstance(v, float) and not math.isfinite(v)):
        raise RequestError(not_a_number(key))
    lo, hi = bounds
    if not lo <= v <= hi:
        raise RequestError(out_of_range(key, v, lo, hi))
    if step is not None and abs(v / step - round(v / step)) > 1e-9:
        raise RequestError(not_a_step(key, v, step))
    return float(v)


def get_mask(d: dict, key: str) -> int:
    v = d.get(key)
    if v is None:
        return 0
    if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 0xFFFF:
        raise RequestError(not_a_mask(key))
    return v


def get_choice(d: dict, key: str, words: dict) -> Optional[int]:
    if key not in d or d[key] is None:
        return None
    v = d[key]
    if not isinstance(v, str) or v not in words:
        raise RequestError(unknown_choice(key, v, list(words)))
    return words[v]


def get_lowest(d: dict) -> bool:
    v = d.get("lowest", False)
    if v is None:
        return False
    if not isinstance(v, bool):
        raise RequestError(not_a_bool("lowest"))
    return v


def rx_settings_changes(d: dict) -> dict:
    out = {}
    for key, bounds, step, words in RX_KEYS:
        if words is not None:
            v = get_choice(d, key, words)
            if v is not None:
                out[key] = v
            continue
        v = get_number(d, key, bounds, step, required=False)
        if v is not None:
            out[key] = int(round(v / r.BY_NAME["RX_SETTINGS"].field(key).scale))
    if not out:
        raise RequestError(missing_key("profile"))
    return out


def brightness_raw(pct: float) -> int:
    return int(math.floor(pct * 255 / 100 + 0.5))


def leds_changes(d: dict) -> dict:
    out = {}
    mode = get_choice(d, "mode", _invert(LEDS_MODE_WORDS))
    if mode is not None:
        out["mode"] = mode
    pct = get_number(d, "brightness_pct", (0, 100), 1, required=False)
    if pct is not None:
        out["brightness"] = brightness_raw(pct)
    if not out:
        raise RequestError(missing_key("mode"))
    return out


def check(d: dict) -> dict:
    fmt = d.get("format")
    if isinstance(fmt, bool) or not isinstance(fmt, (int, float)) or fmt != FORMAT:
        raise RequestError(unknown_format(fmt))
    req = d.get("request")
    if not isinstance(req, str) or req not in REQUESTS:
        raise RequestError(unknown_request(req, REQUESTS))
    if req == "tx_power":
        if not get_lowest(d):
            get_number(d, "power_sma_dbm", POWER_SMA_DBM)
            get_number(d, "radio_dbm", RADIO_DBM)
    elif req == "acknowledge":
        if not get_mask(d, "faults") and not get_mask(d, "events"):
            raise RequestError(nothing_to_acknowledge())
    elif req == "rx_settings":
        rx_settings_changes(d)
    elif req == "leds":
        leds_changes(d)
    return d


def answer(request, result: str, why: Optional[dict] = None, notes=(), **extra) -> dict:
    a = {"format": FORMAT, "request": echo(request), "result": result, "reason": None if result == ACCEPTED else why,
         "notes": list(notes)}
    a.update(extra)
    return a
