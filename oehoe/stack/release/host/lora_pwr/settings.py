# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Part of the support for the oeHoe stack."""

from __future__ import annotations

import dataclasses
import json
import math
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from .limits import PWM_MIN

PATH = Path("/var/lib/lora-pwr/settings.json")
DEFAULT_FAN_MIN_PCT = 0
FAN_MODES = ("auto", "fixed", "off")
FAN_FIXED_LOW_PCT = int(PWM_MIN)
DEFAULT_FAN_FIXED_PCT = 50
DEFAULT_FAN_MODE = "auto"
LED_MODES = ("off", "on", "warnings", "tx_and_warnings")
DEFAULT_LED_MODE = "on"
DEFAULT_LED_BRIGHTNESS_PCT = 25


def pct_problem(value, low: int = 0) -> Optional[str]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "not_a_number"
    if isinstance(value, float) and not math.isfinite(value):
        return "not_a_number"
    if not low <= value <= 100:
        return "out_of_range"
    if value != int(value):
        return "not_a_step"
    return None


@dataclass(frozen=True)
class Settings:
    fan_min_pct: int = DEFAULT_FAN_MIN_PCT
    led_mode: str = DEFAULT_LED_MODE
    led_brightness_pct: int = DEFAULT_LED_BRIGHTNESS_PCT
    fan_mode: str = DEFAULT_FAN_MODE
    fan_fixed_pct: int = DEFAULT_FAN_FIXED_PCT

    def led_settings(self) -> dict:
        return {"mode": self.led_mode, "brightness_pct": self.led_brightness_pct}

    def as_json(self) -> dict:
        return {"fan_mode": self.fan_mode, "fan_min_pct": self.fan_min_pct, "fan_fixed_pct": self.fan_fixed_pct,
                "led_settings": self.led_settings()}

    def describe(self) -> str:
        fan = f"fixed at {self.fan_fixed_pct} %" if self.fan_mode == "fixed" else self.fan_mode
        if self.fan_mode != "fixed" and self.fan_fixed_pct != DEFAULT_FAN_FIXED_PCT:
            fan += f" (fixed speed {self.fan_fixed_pct} %)"
        return f"fan {fan}, lower limit {self.fan_min_pct} %, LEDs {self.led_mode} at {self.led_brightness_pct} %"

    def changed(self, **changes) -> "Settings":
        return dataclasses.replace(self, **changes)


def load(path=PATH) -> tuple:
    path = Path(path)
    defaults = Settings()
    try:
        with open(path, encoding="utf-8") as fh:
            d = json.load(fh)
    except FileNotFoundError:
        return defaults, f"no settings file {path} yet: the defaults ({defaults.describe()})", False
    except Exception as e:
        return defaults, f"the settings file {path} is not usable ({e}): the defaults ({defaults.describe()})", True
    if not isinstance(d, dict):
        return defaults, (f"the settings file {path} is not usable (no JSON object): the defaults "
                          f"({defaults.describe()})"), True
    bad = []
    fan_mode = d.get("fan_mode", DEFAULT_FAN_MODE)
    if not isinstance(fan_mode, str) or fan_mode not in FAN_MODES:
        bad.append(f"fan_mode {fan_mode!r}")
        fan_mode = DEFAULT_FAN_MODE
    fan = d.get("fan_min_pct", DEFAULT_FAN_MIN_PCT)
    if pct_problem(fan) is not None:
        bad.append(f"fan_min_pct {fan!r}")
        fan = DEFAULT_FAN_MIN_PCT
    fixed = d.get("fan_fixed_pct", DEFAULT_FAN_FIXED_PCT)
    if pct_problem(fixed, FAN_FIXED_LOW_PCT) is not None:
        bad.append(f"fan_fixed_pct {fixed!r}")
        fixed = DEFAULT_FAN_FIXED_PCT
        if fan_mode == "fixed":
            fan_mode = DEFAULT_FAN_MODE
    elif fan_mode == "fixed" and "fan_fixed_pct" not in d:
        bad.append("fan_mode 'fixed' without fan_fixed_pct")
        fan_mode = DEFAULT_FAN_MODE
    leds = d.get("led_settings", {})
    if not isinstance(leds, dict):
        bad.append(f"led_settings {leds!r}")
        leds = {}
    mode = leds.get("mode", DEFAULT_LED_MODE)
    if not isinstance(mode, str) or mode not in LED_MODES:
        bad.append(f"led_settings.mode {mode!r}")
        mode = DEFAULT_LED_MODE
    brightness = leds.get("brightness_pct", DEFAULT_LED_BRIGHTNESS_PCT)
    if pct_problem(brightness) is not None:
        bad.append(f"led_settings.brightness_pct {brightness!r}")
        brightness = DEFAULT_LED_BRIGHTNESS_PCT
    s = Settings(int(fan), mode, int(brightness), fan_mode, int(fixed))
    if bad:
        return s, f"the settings file {path}: not valid: {', '.join(bad)}; defaults for those: {s.describe()}", True
    return s, f"settings from {path}: {s.describe()}", False


def save(settings: Settings, path=PATH) -> None:
    path = Path(path)
    tmp = path.with_name(path.name + ".new")
    try:
        if not path.parent.is_dir():
            path.parent.mkdir(parents=True, exist_ok=True)
            os.chmod(path.parent, 0o755)
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(settings.as_json(), ensure_ascii=False) + "\n")
            fh.flush()
            os.fchmod(fh.fileno(), 0o644)
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    try:
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass
