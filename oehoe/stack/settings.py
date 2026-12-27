# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Part of the support for the oeHoe stack."""
from __future__ import annotations

import math
import re
from typing import Any, Optional

from . import lora_rf
from .english import label, shown, unit
from .requests import FORMAT

PROFILES = ("progressive", "normal", "conservative")
RX_MODES = ("off", "fixed", "automatic", "advice_only")
RX_MODES_SET = RX_MODES[1:]
LED_MODES = ("off", "on", "warnings", "tx_and_warnings")
TX_LEDS = "tx_and_warnings"
TX_LEDS_NEEDS = (("the firmware of the RF board with protocol", (1, 11)), ("lora-rf", (0, 6, 0)), ("lora-pwr", (0, 7, 0)))
FAN_MODES = ("auto", "fixed", "off")
FAN_FIXED = (20, 100, 1)
RX_NUMBERS = {"rx_attenuation_fixed_db": (0.0, 31.5, 0.5), "max_attenuation_db": (0.0, 31.5, 0.5),
              "margin_db": (0.0, 20.0, 0.5), "response_time_s": (1, 255, 1), "hysteresis_db": (0.0, 10.0, 0.5)}
PERCENT = (0, 100, 1)

GROUPS = {
    "rx": {"profile": "profile", "mode": "mode", "rx_attenuation_fixed_db": "rx_attenuation_fixed_db",
           "max_attenuation_db": "max_attenuation_db", "margin_db": "margin_db",
           "response_time_s": "response_time_s", "hysteresis_db": "hysteresis_db"},
    "fan": {"fan_mode": "mode", "fan_fixed_pct": "fan_fixed_pct", "fan_min_pct": "fan_min_pct"},
    "leds": {"led_mode": "mode", "led_brightness_pct": "brightness_pct"},
    "full_power": {"antenna": "antenna"},
}
ANTENNA_CHECKED = "checked"


class SettingError(ValueError):
    pass


def number(key: str, value: Any, low: float, high: float, step: float) -> float | int:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise SettingError(f"{label(key)} is not a number")
    if not low <= value <= high:
        raise SettingError(f"{label(key)} {value:g}{unit(key)} is outside {low:g} to {high:g}{unit(key)}")
    steps = value / step
    if abs(steps - round(steps)) > 1e-9:
        raise SettingError(f"{label(key)} {value:g}{unit(key)} is not a step of {step:g}{unit(key)}")
    return int(round(value)) if float(step).is_integer() else round(round(steps) * step, 3)


def choice(key: str, value: Any, allowed: tuple[str, ...]) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise SettingError(f"{label(key)} {shown(value)} is not one of {', '.join(allowed)}")
    return value


def rx_settings(values: dict[str, Any]) -> dict[str, Any]:
    message: dict[str, Any] = {"format": FORMAT, "request": "rx_settings"}
    for key, value in values.items():
        if key == "profile":
            message[key] = choice(key, value, PROFILES)
        elif key == "mode":
            message[key] = choice(key, value, RX_MODES_SET)
        elif key in RX_NUMBERS:
            message[key] = number(key, value, *RX_NUMBERS[key])
        else:
            raise SettingError(f"{label(key)} is not a setting of the receive attenuator")
    if len(message) == 2:
        raise SettingError("no setting of the receive attenuator given")
    return message


def version(text: Any) -> Optional[tuple[int, ...]]:
    found = re.match(r"\d{1,6}(?:\.\d{1,6}){0,5}", text) if isinstance(text, str) else None
    return tuple(int(part) for part in found.group().split(".")) if found else None


def at_least(text: Any, needed: tuple[int, ...]) -> bool:
    have = version(text)
    if have is None:
        return False
    width = max(len(have), len(needed))
    return have + (0,) * (width - len(have)) >= needed + (0,) * (width - len(needed))


def tx_leds_missing(rf_state: Optional[dict[str, Any]], pwr_state: Optional[dict[str, Any]]) -> list[str]:
    rf, pwr = _dict(rf_state), _dict(pwr_state)
    now = (_dict(rf.get("controller")).get("protocol"), _dict(rf.get("service")).get("version"),
           _dict(pwr.get("service")).get("version"))
    out = []
    for (name, needed), text in zip(TX_LEDS_NEEDS, now):
        if not at_least(text, needed):
            have = version(text)
            has = "not known now" if have is None else f"now {'.'.join(str(part) for part in have)}"
            out.append(f"{name} {'.'.join(str(part) for part in needed)} or newer ({has})")
    return out


def strict_warnings(rf_state: Optional[dict[str, Any]]) -> Optional[bool]:
    protocol = _dict(_dict(rf_state).get("controller")).get("protocol")
    return None if version(protocol) is None else at_least(protocol, TX_LEDS_NEEDS[0][1])


def leds(values: dict[str, Any]) -> dict[str, Any]:
    message: dict[str, Any] = {"format": FORMAT, "request": "leds"}
    for key, value in values.items():
        if key == "mode":
            message[key] = choice(key, value, LED_MODES)
        elif key == "brightness_pct":
            message[key] = number(key, value, *PERCENT)
        else:
            raise SettingError(f"{label(key)} is not a setting of the LEDs")
    if len(message) == 2:
        raise SettingError("no setting of the LEDs given")
    return message


def leds_differ(rf: dict[str, Any], pwr: dict[str, Any]) -> bool:
    if rf.get("led_mode") is None or pwr.get("led_brightness_pct") is None:
        return False
    return (rf["led_mode"], rf.get("led_brightness_pct")) != (pwr.get("led_mode"), pwr["led_brightness_pct"])


def fan_mode(mode: Any, fixed_pct: Any = None) -> dict[str, Any]:
    message = {"format": FORMAT, "request": "fan_mode", "mode": choice("mode", mode, FAN_MODES)}
    if fixed_pct is not None:
        message["fan_fixed_pct"] = number("fan_fixed_pct", fixed_pct, *FAN_FIXED)
    return message


def fan_min(pct: Any) -> dict[str, Any]:
    return {"format": FORMAT, "request": "fan_min", "fan_min_pct": number("fan_min_pct", pct, *PERCENT)}


def antenna_checked(value: Any) -> dict[str, Any]:
    choice("antenna", value, (ANTENNA_CHECKED,))
    return {"format": FORMAT, "request": "antenna_checked"}


def save() -> dict[str, Any]:
    return {"format": FORMAT, "request": "save"}


def plan(group: Any, values: Any) -> list[tuple[str, dict[str, Any]]]:
    keys = GROUPS.get(group) if isinstance(group, str) else None
    if keys is None:
        raise SettingError(f"there is no group of settings {shown(group)}")
    if not isinstance(values, dict) or not values:
        raise SettingError("no setting given")
    unknown = [shown(str(key)) for key in values if key not in keys]
    if unknown:
        more = f" and {len(unknown) - 3} more" if len(unknown) > 3 else ""
        raise SettingError(f"{', '.join(unknown[:3])}{more} is not a setting of this group")
    renamed = {keys[key]: value for key, value in values.items()}
    if group == "rx":
        return [("rf", rx_settings(renamed))]
    if group == "leds":
        message = leds(renamed)
        return [("rf", message), ("pwr", dict(message))]
    if group == "full_power":
        return [("rf", antenna_checked(renamed["antenna"]))]
    out: list[tuple[str, dict[str, Any]]] = []
    if "fan_fixed_pct" in renamed and "mode" not in renamed:
        raise SettingError("the mode of the fan is not known now")
    if "mode" in renamed:
        out.append(("pwr", fan_mode(renamed["mode"], renamed.get("fan_fixed_pct"))))
    if "fan_min_pct" in renamed:
        out.append(("pwr", fan_min(renamed["fan_min_pct"])))
    return out


def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _num(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _word(words: tuple[str, ...], value: Any) -> Optional[str]:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value < len(words):
        return None
    return words[value]


def rf_current(state: Optional[dict[str, Any]]) -> dict[str, Any]:
    rx, led = lora_rf.record(state, lora_rf.RX_SETTINGS), lora_rf.record(state, lora_rf.LEDS)
    out: dict[str, Any] = {}
    if rx:
        out.update(profile=_word(PROFILES, rx.get("profile")), mode=_word(RX_MODES, rx.get("mode")),
                   rx_amplifiers=_word(("off", "on"), rx.get("rx_amplifiers")))
        for key in RX_NUMBERS:
            out[key] = _num(rx.get(key))
    if led:
        brightness = _num(led.get("brightness"))
        out.update(led_mode=_word(LED_MODES, led.get("mode")),
                   led_brightness_pct=None if brightness is None else round(brightness * 100.0 / 255.0))
    return out


def pwr_current(state: Optional[dict[str, Any]]) -> dict[str, Any]:
    t = _dict(state)
    fan, led = _dict(t.get("fan")), _dict(t.get("led_settings"))
    out: dict[str, Any] = {}
    if fan.get("mode") in FAN_MODES:
        out.update(fan_mode=fan["mode"], fan_min_pct=_num(fan.get("min_pct")), fan_pwm_pct=_num(fan.get("pwm_pct")),
                   fan_cold_stop=fan.get("cold_stop") if isinstance(fan.get("cold_stop"), bool) else None)
        if _num(fan.get("fixed_pct")) is not None:
            out["fan_fixed_pct"] = _num(fan["fixed_pct"])
    if led.get("mode") in LED_MODES:
        out.update(led_mode=led["mode"], led_brightness_pct=_num(led.get("brightness_pct")))
    return out
