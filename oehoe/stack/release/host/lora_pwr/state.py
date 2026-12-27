# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Part of the support for the oeHoe stack."""

from __future__ import annotations

import json
import math
import os
import time
from pathlib import Path

from . import limits

PATH = Path("/run/lora-pwr/state.json")
FORMAT = 3
STATES = limits.STATES
STALE_S = limits.STALE_S


def write(state: dict, path=PATH) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".new")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=1)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def _error(code: str, text: str, **keys) -> dict:
    return {"code": code, **keys, "text": text}


def _shown(value) -> str:
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return repr(value)


def read(path=PATH, now=time.time, max_age_s: float = STALE_S) -> tuple:
    path = Path(path)
    try:
        with open(path, encoding="utf-8") as fh:
            state = json.load(fh)
    except FileNotFoundError:
        return None, _error("missing", f"{path} is missing: is the service lora-pwr running?", path=str(path))
    except (OSError, ValueError) as e:
        return None, _error("unreadable", f"{path} cannot be read: {e}", path=str(path), error=str(e))
    if not isinstance(state, dict):
        return None, _error("not_object", f"{path} is not a JSON object", path=str(path))
    fmt = state.get("format")
    if isinstance(fmt, bool) or fmt != FORMAT:
        return state, _error("unknown_format", f"{path} has format {_shown(fmt)}, not {FORMAT}", format=fmt)
    t = state.get("time_unix_s")
    if isinstance(t, bool) or not isinstance(t, (int, float)) or not math.isfinite(t):
        return None, _error("no_valid_time", f"{path} has no valid time_unix_s ({_shown(t)})", path=str(path))
    age = now() - t
    if age > max_age_s:
        return state, _error("stale", f"{path} is {age:.0f} s old (more than {max_age_s:g} s): the service does not "
                                      "run, and the fan may not be controlled; reduce yourself",
                             age_s=round(age, 1), limit_s=max_age_s)
    if state.get("state") not in STATES:
        return state, _error("unknown_state", f"unknown state {_shown(state.get('state'))} in {path}",
                             state=state.get("state"))
    return state, None
