# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Part of the support for the oeHoe stack."""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Optional

from .english import file_format
from .requests import FORMAT, error_text

STATE_FILE = "/run/lora-rf/state.json"
MAX_AGE_S = 10.0
NOISE_RANGE_DBM = (-150.0, 0.0)

IDENTITY, STATUS, MEASUREMENTS, RX_LEVELS, BOARD = "IDENTITY", "STATUS", "MEASUREMENTS", "RX_LEVELS", "BOARD"
COUNTERS, NOW, PEAKS, TX_SETTINGS, RX_SETTINGS = "COUNTERS", "NOW", "PEAKS", "TX_SETTINGS", "RX_SETTINGS"
LEDS, HOST, NOTIFICATIONS, COMMAND = "LEDS", "HOST", "NOTIFICATIONS", "COMMAND"
USED = {IDENTITY, STATUS, MEASUREMENTS, RX_LEVELS, BOARD, COUNTERS, NOW, PEAKS, TX_SETTINGS, RX_SETTINGS, LEDS, HOST,
        NOTIFICATIONS, COMMAND}


def read_state(path: str | Path, now: float) -> tuple[Optional[dict[str, Any]], str]:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, "the service lora-rf does not run (no state file)"
    except OSError as exc:
        return None, f"the state file of lora-rf cannot be read: {error_text(exc)}"
    try:
        state = json.loads(text)
    except ValueError as exc:
        return None, f"the state file of lora-rf is not JSON: {exc}"
    if not isinstance(state, dict):
        return None, "the state file of lora-rf does not hold a JSON object"
    if state.get("format") != FORMAT:
        return None, f"the state file of lora-rf has {file_format(state.get('format'))}; oeHoe knows format {FORMAT}"
    written = state.get("time_unix_s")
    if isinstance(written, bool) or not isinstance(written, (int, float)) or not math.isfinite(written):
        return state, "the state file of lora-rf has no valid time"
    age = now - float(written)
    if age > MAX_AGE_S:
        return state, f"the service lora-rf does not run (its state file is {age:.0f} s old)"
    if age < -MAX_AGE_S:
        return state, "the service lora-rf does not run (its state file has a time that is still to come)"
    return state, ""


def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def records(state: Optional[dict[str, Any]]) -> dict[str, Any]:
    return _dict(_dict(_dict(state).get("controller")).get("records"))


def record(state: Optional[dict[str, Any]], name: str) -> dict[str, Any]:
    return _dict(_dict(records(state).get(name)).get("fields"))


def noise_value(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    if not NOISE_RANGE_DBM[0] <= value <= NOISE_RANGE_DBM[1]:
        return None
    return round(float(value), 1)


def stuck_value(value: Any) -> Optional[bool]:
    return value if isinstance(value, bool) else None


def heartbeat(noise_a_dbm: Any, noise_b_dbm: Any, stuck_a: Any = None, stuck_b: Any = None) -> dict[str, Any]:
    return {"format": FORMAT, "request": "heartbeat", "noise_a_dbm": noise_value(noise_a_dbm),
            "noise_b_dbm": noise_value(noise_b_dbm), "stuck_a": stuck_value(stuck_a), "stuck_b": stuck_value(stuck_b)}


def tx_power(power_dbm: float, radio_dbm: int) -> dict[str, Any]:
    power = round(float(power_dbm), 1)
    if not 0.0 <= power <= 30.0 or not -9 <= int(radio_dbm) <= 22:
        raise ValueError(f"a wish of {power} dBm with radio A at {radio_dbm} dBm")
    return {"format": FORMAT, "request": "tx_power", "power_sma_dbm": power, "radio_dbm": int(radio_dbm)}


def tx_lowest(radio_dbm: int) -> dict[str, Any]:
    return {"format": FORMAT, "request": "tx_power", "lowest": True, "radio_dbm": int(radio_dbm)}


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def reach(state: Optional[dict[str, Any]]) -> dict[int, tuple[float, float]]:
    if "FULL_POWER" in _dict(_dict(_dict(state).get("controller")).get("read_errors")):
        return {}
    rows = _dict(_dict(state).get("tx")).get("reach")
    out: dict[int, tuple[float, float]] = {}
    for row in rows if isinstance(rows, list) else []:
        level, low, high = (_number(_dict(row).get(key)) for key in ("radio_dbm", "min_sma_dbm", "max_sma_dbm"))
        if level is not None and low is not None and high is not None:
            out[int(level)] = (low, high)
    return out


def basis(state: Optional[dict[str, Any]]) -> Optional[tuple[Any, tuple]]:
    rows = reach(state)
    return (_dict(_dict(state).get("tx")).get("source"), tuple(sorted(rows.items()))) if rows else None


def full_power(state: Optional[dict[str, Any]]) -> dict[str, Any]:
    return _dict(_dict(_dict(state).get("tx")).get("full_power"))


def restarts(state: Optional[dict[str, Any]]) -> tuple[Any, Any]:
    return _dict(_dict(state).get("controller")).get("restarts"), _dict(_dict(state).get("service")).get("start_utc")
