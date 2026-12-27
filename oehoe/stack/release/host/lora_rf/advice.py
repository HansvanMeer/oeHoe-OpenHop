# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Part of the support for the oeHoe stack."""

from __future__ import annotations

import collections
import datetime
import statistics
from dataclasses import dataclass
from typing import Optional

WINDOW_S = 300.0
HOLD_S = 300.0
MIN_READINGS = 60
FULL_WINDOW_S = 290.0

WIDE_BAND_FLOOR_DBM = -52.1
IN_BAND_FLOOR_DBM = -65.2
ABOVE_FLOOR_DB = 3.0

STRONG_MIN_READINGS = 3
OUT_OF_BAND_DBM = -48.0
OUT_OF_BAND_SHARE = 0.10
QUIET_SHARE = 0.10
UNATTENUATED_SHARE = 0.10
OVERLOAD_DBM = -33.0
FAULT_OVERLOAD = 1 << 3
FAULT_INTERFERENCE = 1 << 4
RX_MODE_AUTOMATIC = 2
NOISE_FIGURE_0_DB = 1.0

NOISE_HIGH_DB = 6.0
NOISE_FROZEN_DB = 10.0
NOISE_FROZEN_S = 60.0
NOISE_FROZEN_SPREAD_DB = 1.0
NOISE_MAX_GAP_S = 5.0
NORMAL_START_DBM = -102.0
NORMAL_HISTORY_S = 86400.0
NORMAL_STEP_S = 10.0
NORMAL_MIN_S = 3600.0
NORMAL_EVERY_S = 60.0
RADIOS = ("a", "b")

TIP_ANTENNA = ("move the antenna away from the Pi and other transmitters; use a network cable instead of wifi; a band "
               "filter in front of the board helps")

CODES = ("strong_station", "out_of_band_signal", "receiver_overload", "in_band_interference", "rx_attenuating",
         "noise_floor_high", "noise_floor_frozen")
LEVELS = {"strong_station": "info", "out_of_band_signal": "warning", "receiver_overload": "warning",
          "in_band_interference": "warning", "rx_attenuating": "info", "noise_floor_high": "warning",
          "noise_floor_frozen": "warning"}


@dataclass
class Reading:
    t: float
    wide_band_peak: Optional[float]
    in_band_peak: Optional[float]
    rx_attenuation_db: Optional[float]
    rx_mode: Optional[int]
    faults: Optional[int]
    noise_figure_db: Optional[float] = None


def _attenuating(x: Reading) -> bool:
    return x.rx_mode == RX_MODE_AUTOMATIC and x.rx_attenuation_db is not None and x.rx_attenuation_db > 0


def utc(t: float) -> str:
    return datetime.datetime.fromtimestamp(t, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _r1(v: Optional[float]) -> Optional[float]:
    return None if v is None else round(v, 1)


def _median(values: list) -> Optional[float]:
    return _r1(statistics.median(values)) if values else None


def _max(values: list) -> Optional[float]:
    return _r1(max(values)) if values else None


def in_band_floor(rx_attenuation_db: Optional[float]) -> Optional[float]:
    return None if rx_attenuation_db is None else IN_BAND_FLOOR_DBM + rx_attenuation_db


def in_band_above(reading: Reading) -> Optional[bool]:
    floor = in_band_floor(reading.rx_attenuation_db)
    if reading.in_band_peak is None or floor is None:
        return None
    return reading.in_band_peak >= floor + ABOVE_FLOOR_DB


def wide_band_above(reading: Reading) -> Optional[bool]:
    if reading.wide_band_peak is None:
        return None
    return reading.wide_band_peak >= WIDE_BAND_FLOOR_DBM + ABOVE_FLOOR_DB


def overloaded(reading: Reading) -> bool:
    if reading.faults is not None and reading.faults & FAULT_OVERLOAD:
        return True
    return reading.wide_band_peak is not None and reading.wide_band_peak > OVERLOAD_DBM


class Advice:
    def __init__(self):
        self.readings: collections.deque = collections.deque()
        self.noise: dict = {x: collections.deque() for x in RADIOS}
        self.history: dict = {x: collections.deque() for x in RADIOS}
        self.normal_cache: dict = {x: (None, NORMAL_START_DBM) for x in RADIOS}
        self.run: dict = {x: None for x in RADIOS}
        self.stuck: dict = {x: None for x in RADIOS}
        self.stuck_since: dict = {x: None for x in RADIOS}
        self.stuck_last: dict = {x: None for x in RADIOS}
        self.attenuating_since: Optional[float] = None
        self.noise_figure_0_db = NOISE_FIGURE_0_DB
        self.active: dict = {}
        self.t: Optional[float] = None


    def update(self, t: float, wall: float, reading: Optional[Reading], noise_a: Optional[float],
               noise_b: Optional[float], stuck_a: Optional[bool] = None, stuck_b: Optional[bool] = None) -> None:
        gap = self.t is not None and not t - self.t <= NOISE_MAX_GAP_S
        self.t = t
        at_0_db = reading is not None and reading.rx_attenuation_db == 0
        if at_0_db and reading.noise_figure_db is not None:
            self.noise_figure_0_db = reading.noise_figure_db
        if reading is not None:
            self.readings.append(reading)
            if _attenuating(reading):
                if self.attenuating_since is None:
                    self.attenuating_since = t
            else:
                self.attenuating_since = None
        for radio, value, stuck in zip(RADIOS, (noise_a, noise_b), (stuck_a, stuck_b)):
            self.noise[radio].append((t, value))
            if gap:
                self.run[radio] = None
            self.run[radio] = self._flat_run(radio, t, value)
            self.stuck[radio] = stuck
            if stuck is not True:
                self.stuck_since[radio] = None
            else:
                self.stuck_last[radio] = t
                if gap or self.stuck_since[radio] is None:
                    self.stuck_since[radio] = t
            hist = self.history[radio]
            if value is not None and at_0_db and (not hist or t - hist[-1][0] >= NORMAL_STEP_S):
                hist.append((t, value))
            while hist and t - hist[0][0] > NORMAL_HISTORY_S:
                hist.popleft()
        while self.readings and t - self.readings[0].t > WINDOW_S:
            self.readings.popleft()
        for radio in RADIOS:
            q = self.noise[radio]
            while q and t - q[0][0] > WINDOW_S:
                q.popleft()
        self.judge(t, wall)

    def _flat_run(self, radio: str, t: float, value: Optional[float]) -> Optional[tuple]:
        if value is None:
            return None
        run = self.run[radio]
        if run is not None:
            lo, hi = min(run[1], value), max(run[2], value)
            if hi - lo <= NOISE_FROZEN_SPREAD_DB:
                return run[0], lo, hi
        since, lo, hi = t, value, value
        for when, v in reversed(self.noise[radio]):
            if v is None or since - when > NOISE_MAX_GAP_S or max(hi, v) - min(lo, v) > NOISE_FROZEN_SPREAD_DB:
                break
            since, lo, hi = when, min(lo, v), max(hi, v)
        return since, lo, hi

    def normal(self, radio: str) -> float:
        when, value = self.normal_cache[radio]
        t = self.t if self.t is not None else 0.0
        if when is not None and t - when < NORMAL_EVERY_S:
            return value
        hist = self.history[radio]
        if len(hist) >= NORMAL_MIN_S / NORMAL_STEP_S and hist[-1][0] - hist[0][0] >= NORMAL_MIN_S:
            values = sorted(v for _, v in hist)
            value = round(values[int(0.1 * (len(values) - 1))], 1)
        else:
            value = NORMAL_START_DBM
        self.normal_cache[radio] = (t, value)
        return value


    def conditions(self, t: float) -> dict:
        out = {}
        rs = list(self.readings)
        covered = bool(rs) and t - rs[0].t >= FULL_WINDOW_S
        wide_band_peaks = [x.wide_band_peak for x in rs if x.wide_band_peak is not None]
        fault4_seen = any(x.faults is not None and x.faults & FAULT_INTERFERENCE for x in rs)

        judged = [x for x in rs if in_band_above(x) is not None]
        strong = [x for x in judged if in_band_above(x)]
        if len(judged) >= MIN_READINGS and len(strong) >= STRONG_MIN_READINGS and not fault4_seen:
            out[("strong_station", None)] = {"in_band_max_dbm": _max([x.in_band_peak for x in strong]),
                                             "windows_pct": round(100.0 * len(strong) / len(judged), 1)}

        judged = [x for x in rs if x.wide_band_peak is not None and in_band_above(x) is not None]
        oob = [x.wide_band_peak for x in judged if x.wide_band_peak >= OUT_OF_BAND_DBM and not in_band_above(x)]
        if len(judged) >= MIN_READINGS and len(oob) >= OUT_OF_BAND_SHARE * len(judged):
            out[("out_of_band_signal", None)] = {"wide_band_median_dbm": _median(oob), "wide_band_max_dbm": _max(oob),
                                                 "windows_pct": round(100.0 * len(oob) / len(judged), 1)}

        if any(overloaded(x) for x in rs):
            out[("receiver_overload", None)] = {"wide_band_max_dbm": _max(wide_band_peaks), "limit_dbm": OVERLOAD_DBM}

        hits = [x.in_band_peak for x in rs
                if x.faults is not None and x.faults & FAULT_INTERFERENCE and in_band_above(x)]
        if hits:
            out[("in_band_interference", None)] = {"in_band_median_dbm": _median(hits), "in_band_max_dbm": _max(hits)}

        if (covered and len(rs) >= MIN_READINGS and self.attenuating_since is not None
                and all(_attenuating(x) for x in rs)):
            figure = rs[-1].noise_figure_db
            out[("rx_attenuating", None)] = {
                "rx_attenuation_db": rs[-1].rx_attenuation_db,
                "sensitivity_loss_db": None if figure is None else _r1(max(0.0, figure - self.noise_figure_0_db)),
                "for_s": round(t - self.attenuating_since)}

        loud = [x for x in rs if wide_band_above(x) or in_band_above(x)]
        quiet = bool(rs) and len(loud) <= QUIET_SHARE * len(rs)
        at_0_db = sum(1 for x in rs if x.rx_attenuation_db == 0)
        for radio in RADIOS:
            normal = self.normal(radio)
            stuck = self.stuck[radio]
            if stuck is None:
                run = self.run[radio]
                frozen = run is not None and t - run[0] >= NOISE_FROZEN_S and run[1] >= normal + NOISE_FROZEN_DB
                since = run[0] if run is not None else None
            else:
                since = self.stuck_since[radio]
                frozen = since is not None and t - since >= NOISE_FROZEN_S
            if frozen:
                noise = next((v for _, v in reversed(self.noise[radio]) if v is not None), None)
                out[("noise_floor_frozen", radio)] = {"radio": radio, "noise_dbm": _r1(noise),
                                                      "for_s": round(t - since), "by_oehoe": stuck is not None}
            last = self.stuck_last[radio]
            if frozen or (last is not None and t - last <= WINDOW_S) or ("noise_floor_frozen", radio) in self.active:
                continue
            q = self.noise[radio]
            values = [v for _, v in q if v is not None]
            if len(values) == len(q) >= MIN_READINGS and quiet and at_0_db >= (1.0 - UNATTENUATED_SHARE) * len(q):
                med = statistics.median(values)
                if med >= normal + NOISE_HIGH_DB:
                    out[("noise_floor_high", radio)] = {"radio": radio, "noise_dbm": _r1(med), "normal_dbm": normal}
        return out

    def judge(self, t: float, wall: float) -> None:
        now = self.conditions(t)
        for key, numbers in now.items():
            item = self.active.get(key)
            if item is None:
                self.active[key] = {"since_utc": utc(wall), "last": t, "numbers": numbers}
            else:
                item["last"], item["numbers"] = t, numbers
        for radio in RADIOS:
            if self.stuck[radio] is False:
                self.active.pop(("noise_floor_frozen", radio), None)
            if self.stuck[radio] or ("noise_floor_frozen", radio) in self.active:
                self.active.pop(("noise_floor_high", radio), None)
        for key in [k for k, v in self.active.items() if k not in now and t - v["last"] >= HOLD_S]:
            del self.active[key]


    def items(self) -> list:
        def order(key):
            return CODES.index(key[0]), key[1] or ""
        out = []
        for key in sorted(self.active, key=order):
            code, radio = key
            item = self.active[key]
            text, tip = describe(code, item["numbers"])
            d = {"code": code, "level": LEVELS[code], "since_utc": item["since_utc"]}
            d.update(item["numbers"])
            d["text"], d["tip"] = text, tip
            out.append(d)
        return out


def _f(v: Optional[float]) -> str:
    return "?" if v is None else f"{v:.1f}"


def describe(code: str, n: dict) -> tuple:
    if code == "strong_station":
        return (f"strong signals in the band, probably from a station close by: up to {_f(n['in_band_max_dbm'])} "
                f"dBm in {n['windows_pct']:.0f} % of the readings (each the highest level of 2 to 4 s). The receive "
                "attenuator does not "
                "react to single packets: in automatic mode it only attenuates when a signal fills more than half of "
                "its response time", None)
    if code == "out_of_band_signal":
        return (f"a strong signal outside the band reaches the receiver in {n['windows_pct']:.0f} % of the readings: "
                f"median {_f(n['wide_band_median_dbm'])} dBm, up to {_f(n['wide_band_max_dbm'])} dBm, while the band "
                "itself stays quiet", TIP_ANTENNA)
    if code == "receiver_overload":
        return (f"the receiver is overloaded (fault 3): up to {_f(n['wide_band_max_dbm'])} dBm, the limit is "
                f"{_f(n['limit_dbm'])} dBm", TIP_ANTENNA + "; check with a 50 ohm termination on the antenna connector "
                                                           "whether it comes "
                                                         "in through the antenna")
    if code == "in_band_interference":
        return (f"interference in the band (fault 4): median {_f(n['in_band_median_dbm'])} dBm, up to "
                f"{_f(n['in_band_max_dbm'])} dBm, without received packets",
                "find the source; if it stays with a 50 ohm termination on the antenna connector, it is on the board "
                "(oscillation)")
    if code == "rx_attenuating":
        loss = n["sensitivity_loss_db"]
        return (f"the receive attenuator is at {_f(n['rx_attenuation_db'])} dB for {n['for_s'] / 60:.0f} min because "
                "of strong signals in the "
                "band; that costs " + ("sensitivity" if loss is None else
                                       f"up to {_f(loss)} dB of sensitivity (model)"),
                "remove the source of the strong signals, or place the antenna elsewhere")
    if code == "noise_floor_high":
        return (f"the noise floor of radio {n['radio'].upper()} is {_f(n['noise_dbm'])} dBm, "
                f"{n['noise_dbm'] - n['normal_dbm']:.1f} dB above its normal {_f(n['normal_dbm'])} dBm, while the "
                "levels "
                "at the receiver stay low: a weak noise source close by, or the antenna indoors",
                "put the antenna outside and free, away from computers, USB 3 and power supplies")
    if code == "noise_floor_frozen" and n.get("by_oehoe"):
        return (f"oeHoe has seen radio {n['radio'].upper()} as hanging for {n['for_s']} s (noise floor "
                f"{_f(n['noise_dbm'])} dBm): its steps to recover the receiver did not help yet; the radio itself, "
                "not the antenna", "if this stays, restart oeHoe; if that does not help, switch the stack off and on")
    if code == "noise_floor_frozen":
        return (f"the noise floor of radio {n['radio'].upper()} has stayed at {_f(n['noise_dbm'])} dBm (within "
                f"{NOISE_FROZEN_SPREAD_DB:g} dB) for {n['for_s']} s: probably a stuck state of the radio itself, not "
                "the antenna", "oeHoe already tries to recover the receiver; if this stays, restart oeHoe")
    raise KeyError(code)
