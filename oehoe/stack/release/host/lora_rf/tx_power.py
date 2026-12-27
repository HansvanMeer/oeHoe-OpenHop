# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Part of the support for the oeHoe stack."""

from __future__ import annotations

import math
from typing import Optional

from . import records as r

SMA_OVER_RADIO_DB = 17.9
TX_ATTENUATION_MAX = 63
RADIO_DBM = (14.0, 22.0)
RADIO_FULL_DBM = 22.0
FULL_POWER_DBM = 30.0
GUARD_TEST_MIN_DB10 = -80


def tx_attenuation_setting(power_dbm: float, radio_dbm: float, lowest: int) -> tuple:
    half = math.ceil(round((radio_dbm + SMA_OVER_RADIO_DB - power_dbm) * 2, 6))
    if half < lowest:
        return lowest, "above"
    if half > TX_ATTENUATION_MAX:
        return TX_ATTENUATION_MAX, "below"
    return half, ""


def typical_dbm(radio_dbm: Optional[float], tx_attenuation_half: Optional[int]) -> Optional[float]:
    if radio_dbm is None or tx_attenuation_half is None:
        return None
    return round(radio_dbm + SMA_OVER_RADIO_DB - tx_attenuation_half / 2, 1)


class Typical:
    source = "typical"

    def __init__(self, lowest: int):
        self._lowest = lowest

    def lowest(self, radio_dbm: float) -> int:
        return self._lowest

    def power(self, radio_dbm: Optional[float], tx_attenuation_half: Optional[int]) -> Optional[float]:
        return typical_dbm(radio_dbm, tx_attenuation_half)

    def setting(self, power_dbm: float, radio_dbm: float) -> tuple:
        return tx_attenuation_setting(power_dbm, radio_dbm, self._lowest)


class Board:
    source = "board"

    def __init__(self, raw: dict):
        self._smallest = raw["tx_attenuation_min_db"]
        shift = raw["power_sma_dbm"] - raw["forward_full_dbm"]
        self._points = tuple((half, (raw[f] + shift) / 10) for half, f in
                             ((self._smallest, "forward_full_dbm"), (20, "forward_10db_dbm"), (30, "forward_15db_dbm"),
                              (40, "forward_20db_dbm")))

    def lowest(self, radio_dbm: float) -> int:
        return self._smallest if self._full(radio_dbm) else r.TX_ATTENUATION_MIN

    @staticmethod
    def _full(radio_dbm: float) -> bool:
        return radio_dbm > RADIO_FULL_DBM - 0.05

    def power(self, radio_dbm: Optional[float], tx_attenuation_half: Optional[int]) -> Optional[float]:
        if radio_dbm is None or tx_attenuation_half is None:
            return None
        x = tx_attenuation_half + 2 * (RADIO_FULL_DBM - radio_dbm)
        points = self._points
        if x <= points[0][0]:
            return round(points[0][1], 1)
        for (x0, y0), (x1, y1) in zip(points, points[1:]):
            if x <= x1:
                return round(y0 + (y1 - y0) * (x - x0) / (x1 - x0), 1)
        return round(points[-1][1] - (x - points[-1][0]) / 2, 1)

    def setting(self, power_dbm: float, radio_dbm: float) -> tuple:
        lowest = self.lowest(radio_dbm)
        if power_dbm >= FULL_POWER_DBM and self._full(radio_dbm):
            return lowest, "above" if self.power(radio_dbm, lowest) < power_dbm else ""
        for half in range(lowest, TX_ATTENUATION_MAX + 1):
            if self.power(radio_dbm, half) <= power_dbm:
                above = half == lowest and self.power(radio_dbm, half) < power_dbm
                return half, "above" if above else ""
        return TX_ATTENUATION_MAX, "below"


def usable(raw: Optional[dict]) -> bool:
    return raw is not None and raw["layout"] == 1 and raw["guard_test_db"] != r.NONE_S16 and \
        raw["guard_test_db"] >= GUARD_TEST_MIN_DB10


def model(full_power: Optional[dict], proto: Optional[tuple]):
    return Board(full_power) if usable(full_power) else Typical(r.tx_attenuation_min(proto))


def reach(m) -> list:
    return [{"radio_dbm": radio, "min_sma_dbm": m.power(radio, TX_ATTENUATION_MAX),
             "max_sma_dbm": m.power(radio, m.lowest(radio))}
            for radio in RADIO_DBM]
