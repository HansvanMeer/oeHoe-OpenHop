# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Part of the support for the oeHoe stack."""

from __future__ import annotations

import dataclasses
import math
from dataclasses import dataclass, field
from typing import NamedTuple, Optional

from . import limits as li


class Reason(NamedTuple):
    code: str
    keys: dict
    text: str

    def as_dict(self) -> dict:
        return {"code": self.code, **self.keys, "text": self.text}


@dataclass
class Measurement:
    t: float
    pi_converter: Optional[float] = None
    usb_port: Optional[float] = None
    tx_amplifier: Optional[float] = None
    speed_rpm: Optional[float] = None
    pi_a: Optional[float] = None
    rf_fault: bool = False
    pg_5v: Optional[bool] = None
    pwm_failed: bool = False
    pi_soc: Optional[float] = None


def known(v: Optional[float]) -> Optional[float]:
    return v if v is None or math.isfinite(v) else None


def known_values(m: Measurement) -> Measurement:
    return dataclasses.replace(m, pi_converter=known(m.pi_converter), usb_port=known(m.usb_port),
                               tx_amplifier=known(m.tx_amplifier),
                               speed_rpm=known(m.speed_rpm), pi_a=known(m.pi_a), pi_soc=known(m.pi_soc))


@dataclass
class Decision:
    state: str
    reasons: list = field(default_factory=list)
    pwm_pct: float = 100.0
    leds_allowed: bool = False
    rf_en: bool = True
    shutdown: bool = False
    stalled: bool = False
    cold_stop: bool = False

    @property
    def limit_tx(self) -> bool:
        return li.STATES.index(self.state) >= li.STATES.index(li.REDUCE)

    @property
    def stop_tx(self) -> bool:
        return li.STATES.index(self.state) >= li.STATES.index(li.RF_OFF)

    @property
    def cpu(self) -> str:
        if self.stop_tx:
            return "minimum"
        return "powersave" if self.limit_tx else "normal"


def curve(value: float, points=li.CURVE) -> float:
    (t0, p0), (t1, p1) = points
    if value <= t0:
        return p0
    if value >= t1:
        return p1
    return p0 + (p1 - p0) * (value - t0) / (t1 - t0)


def dec(v: float) -> str:
    return f"{v:.1f}"


class Control:
    def __init__(self):
        self.level = {name: 0 for name in li.THRESHOLDS}
        self.stall_since: Optional[float] = None
        self.shutdown_since: Optional[float] = None
        self.above_shutdown = 0
        self.ntc_gone_since: Optional[float] = None
        self.pwm_failed_since: Optional[float] = None
        self.pwm = 100.0
        self.full_until: Optional[float] = None
        self.stall_until: Optional[float] = None
        self.cold_since: Optional[float] = None
        self.cold = False
        self.cold_last_t: Optional[float] = None
        self.ntc_slow: Optional[float] = None
        self.ntc_slow_t: Optional[float] = None

    def sensor(self, name: str, value: Optional[float]) -> int:
        thresholds = li.THRESHOLDS[name]
        present = self.level[name]
        if value is None:
            return present
        raw = sum(1 for d in thresholds if d is not None and value >= d)
        new = present
        if raw >= present:
            new = raw
        else:
            while new > raw:
                hyst = li.HYSTERESIS_RF_OFF if new == li.STATES.index(li.RF_OFF) else li.HYSTERESIS
                if value < thresholds[new - 1] - hyst:
                    new -= 1
                else:
                    break
        self.level[name] = new
        return new

    def slow_ntc(self, m: Measurement) -> Optional[float]:
        if m.tx_amplifier is not None:
            value = min(m.tx_amplifier, li.CURVE_RF_NTC[-1][0])
            if self.ntc_slow is not None:
                fall = max(0.0, m.t - self.ntc_slow_t) * li.CURVE_RF_NTC_FALL_C_PER_S
                value = max(value, self.ntc_slow - fall)
            self.ntc_slow, self.ntc_slow_t = value, m.t
        return self.ntc_slow

    def reset_cold(self) -> None:
        self.cold_since, self.cold = None, False

    def step_cold_rule(self, m: Measurement, asks: bool, enabled: bool = True) -> bool:
        temps = ((m.pi_converter, li.COLD_OFF_C, li.COLD_ON_C), (m.usb_port, li.COLD_OFF_C, li.COLD_ON_C),
                 (m.tx_amplifier, li.COLD_OFF_C, li.COLD_ON_C), (m.pi_soc, li.COLD_OFF_PI_C, li.COLD_ON_PI_C))
        gap = self.cold_last_t is not None and not m.t - self.cold_last_t <= li.COLD_MAX_GAP_S
        self.cold_last_t = m.t
        if not enabled or asks or gap or any(v is None or not v < on for v, _, on in temps):
            self.reset_cold()
        elif not self.cold:
            if all(v < off for v, off, _ in temps):
                if self.cold_since is None:
                    self.cold_since = m.t
                self.cold = m.t - self.cold_since >= li.COLD_STOP_AFTER_S
            else:
                self.cold_since = None
        return self.cold

    def step(self, m: Measurement, fan_min_pct: float = 0.0, fan_mode: str = "auto",
             cold_rule: bool = True, fan_fixed_pct: float = 100.0) -> Decision:
        m = known_values(m)
        level, level_rules, reasons = 0, 0, []

        def add(n: int, reason: Reason) -> None:
            nonlocal level, level_rules
            level = max(level, n)
            if reason.code != "fan_stalled":
                level_rules = max(level_rules, n)
            reasons.append(reason)

        shutdown_level = li.STATES.index(li.SHUTDOWN)
        limit = li.THRESHOLDS["pi_converter"][shutdown_level - 1]
        if m.pi_converter is not None:
            if m.pi_converter >= limit:
                self.above_shutdown += 1
            elif m.pi_converter < limit - li.HYSTERESIS:
                self.above_shutdown = 0
        confirmed = self.above_shutdown >= li.SHUTDOWN_READINGS
        for name, value in (("pi_converter", m.pi_converter), ("usb_port", m.usb_port)):
            n = self.sensor(name, value)
            counts = shutdown_level - 1 if n == shutdown_level and not confirmed else n
            label = li.SENSORS[name]
            if value is None:
                last = li.STATES[n] if n > 1 else None
                add(max(counts, 1), Reason("sensor_unreadable", {"sensor": name, "last_state": last},
                                           f"{label} cannot be read" + (f" (last state {last})" if last else "")))
            elif counts < n and value >= limit:
                add(counts, Reason("temp_shutdown_pending", {"sensor": name, "value_c": value, "limit_c": limit},
                                   f"{label} at {dec(value)} °C (shutdown from {dec(limit)} °C, after a second "
                                   "reading)"))
            elif counts > 0:
                threshold = li.THRESHOLDS[name][counts - 1]
                add(counts, Reason(f"temp_{li.STATES[counts]}",
                                   {"sensor": name, "value_c": value, "limit_c": threshold},
                                   f"{label} at {dec(value)} °C ({li.STATES[counts]} from {dec(threshold)} °C)"))
        if m.pi_converter is None and m.usb_port is None:
            add(2, Reason("no_temperature", {},
                          "no temperature of the power board can be read: the heat is not watched"))
        if self.pwm >= li.PWM_MIN and (m.speed_rpm is None or m.speed_rpm < li.STALL_RPM):
            if self.stall_since is None:
                self.stall_since = m.t
        else:
            self.stall_since = None
        stalled = self.stall_since is not None and m.t - self.stall_since >= li.STALL_S
        if stalled:
            what = "no speed measured" if m.speed_rpm is None else f"{m.speed_rpm:.0f} rpm"
            add(2, Reason("fan_stalled", {"speed_rpm": None if m.speed_rpm is None else round(m.speed_rpm),
                                          "pwm_pct": round(self.pwm, 1)},
                          f"the fan has stopped ({what} at {self.pwm:.0f} %)"))
        if m.rf_fault:
            add(1, Reason("rf_fault", {}, "RF_FAULT: the controller of the RF board reports a fault"))
        if m.pg_5v is False:
            add(1, Reason("pg_5v_low", {}, "PG_5V low: the 5 V rail is not good"))
        if m.pi_a is not None and m.pi_a > li.PI_MAX_A:
            add(1, Reason("pi_overcurrent", {"value_a": m.pi_a, "limit_a": li.PI_MAX_A},
                          f"current on +5V_PI {dec(m.pi_a)} A (above {dec(li.PI_MAX_A)} A)"))
        if m.tx_amplifier is None:
            if self.ntc_gone_since is None:
                self.ntc_gone_since = m.t
            if m.t - self.ntc_gone_since >= li.NTC_UNREADABLE_S:
                add(1, Reason("tx_amplifier_temp_unreadable", {"for_s": li.NTC_UNREADABLE_S},
                              "the temperature of the transmit amplifier has not been read for "
                              f"{li.NTC_UNREADABLE_S:.0f} s or more: "
                              "fan at full speed"))
        else:
            self.ntc_gone_since = None
        if m.pwm_failed:
            if self.pwm_failed_since is None:
                self.pwm_failed_since = m.t
            long = m.t - self.pwm_failed_since >= li.STALL_S
            add(2 if long else 1, Reason("fan_pwm_failed", {"for_s": li.STALL_S if long else None},
                                         "the fan cannot be controlled: its PWM cannot be set"
                                         + (f" (for {li.STALL_S:.0f} s)" if long else "")))
        else:
            self.pwm_failed_since = None
        ntc_hot = m.tx_amplifier is not None and m.tx_amplifier > li.NTC_FULL_SPEED
        asks = level_rules >= 1 or m.pi_converter is None or ntc_hot
        if asks:
            self.full_until = m.t + li.OFF_HOLD_S
        if stalled:
            self.stall_until = m.t + li.OFF_HOLD_S
        held = self.full_until is not None and m.t < self.full_until
        cold = self.step_cold_rule(m, asks, cold_rule)
        ntc_slow = self.slow_ntc(m)
        if fan_mode == "off":
            pwm = 100.0 if asks or held else 0.0
        elif fan_mode == "fixed":
            full = asks or held or (self.stall_until is not None and m.t < self.stall_until)
            chosen = known(float(fan_fixed_pct))
            pwm = 100.0 if full or chosen is None else min(100.0, max(li.PWM_MIN, chosen))
        elif level >= 1 or m.pi_converter is None or ntc_hot:
            pwm = 100.0
        else:
            curves = curve(m.pi_converter)
            if ntc_slow is not None:
                curves = max(curves, curve(ntc_slow, li.CURVE_RF_NTC))
            pwm = max(0.0 if cold else curves, min(100.0, max(0.0, float(fan_min_pct))))
            if 0.0 < pwm < li.PWM_MIN:
                pwm = li.PWM_MIN
        cold_stop = fan_mode != "off" and cold and pwm == 0.0
        if 0.0 < pwm < 100.0 and self.pwm < li.PWM_MIN:
            pwm = 100.0
        if ntc_hot:
            reasons.append(Reason("tx_amplifier_hot", {"value_c": m.tx_amplifier, "limit_c": li.NTC_FULL_SPEED},
                                  f"the transmit amplifier at {dec(m.tx_amplifier)} °C: fan at full speed"))
        self.pwm = pwm
        leds = (level < li.STATES.index(li.REDUCE)
                and (m.pi_converter is not None and m.pi_converter < li.LEDS_OFF_PI_CONVERTER)
                and (m.tx_amplifier is not None and m.tx_amplifier < li.LEDS_OFF_NTC))
        if level >= shutdown_level:
            if self.shutdown_since is None:
                self.shutdown_since = m.t
        else:
            self.shutdown_since = None
        shutdown = self.shutdown_since is not None and m.t - self.shutdown_since >= li.SHUTDOWN_AFTER_S
        return Decision(state=li.STATES[level], reasons=reasons, pwm_pct=round(pwm, 1), leds_allowed=leds,
                        rf_en=level < li.STATES.index(li.RF_OFF), shutdown=shutdown, stalled=stalled,
                        cold_stop=cold_stop)
