# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Part of the support for the oeHoe stack."""
from __future__ import annotations

import math
from typing import Any, Optional

AMPLIFIER_TO_SMA_DB = 1.23
FULL_POWER_DBM = 30.0
MARGIN_DB = 1.0
LOW_MARGIN_DB = 2.0
LOW_FROM_DB = 10.0


def _num(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def margin(sma_dbm: float) -> float:
    return MARGIN_DB if sma_dbm > FULL_POWER_DBM - LOW_FROM_DB else LOW_MARGIN_DB


def last_packet(measurements: dict[str, Any]) -> Optional[dict[str, Any]]:
    sma = _num(measurements.get("forward_dbm"))
    if sma is None:
        return None
    return {"sma_dbm": round(sma, 1), "tx_amplifier_dbm": round(sma + AMPLIFIER_TO_SMA_DB, 1), "margin_db": margin(sma),
            "tx_amplifier_level_mv": _num(measurements.get("tx_amplifier_level_mv"))}
