# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""The level of a band, measured by a receiver that has nothing else to do: steps next to each other, over and over."""

from __future__ import annotations

import collections
import math
import time
from typing import Any, Iterable, Optional

STEP_HZ = 62_500  # the bandwidth of each step
SAMPLES = 2  # readings of the level per step
WINDOW_S = 300.0  # the floor, the median and the highest of a step: from about the last 5 minutes
FLOOR = 0.2  # the floor of a step: the 20th percentile, as the noise floor of a receiver
DOCUMENT_S = 1.0  # the summary for the page is made at most this often
STOPPED_S = 30.0  # without a whole sweep for this long, or for this many times the last one: the measurement stands still
STOPPED_SWEEPS = 10
NO_LEVEL = 0xFE  # a byte of GetRssiInst from here on (-127 dBm) is no level yet


class Spectrum:
    """Per step of ``step_hz`` the last samples of GetRssiInst at the radio, as the chip gives them (-2 x dBm, one byte
    each). Step i is centred on ``low_hz + (i + 0.5) x step_hz``. The thread of a radio may add to it while the loop of
    oeHoe reads it (a deque appends and copies atomically)."""

    step_s = 0.0108  # how long a step takes (an SX1261 beside an SX1302: 112 in 1.21 s): it gives the samples in WINDOW_S

    def __init__(self, low_hz: int, high_hz: int, step_hz: int = STEP_HZ, window: Optional[int] = None) -> None:
        count = max(1, int((int(high_hz) - int(low_hz)) // step_hz))
        self.low_hz, self.high_hz, self.step_hz = int(low_hz), int(high_hz), int(step_hz)
        self.frequencies = [int(self.low_hz + (i + 0.5) * step_hz) for i in range(count)]
        if window is None:  # the samples of about WINDOW_S per step, however wide the band
            window = SAMPLES * max(1, math.ceil(WINDOW_S / (count * self.step_s)))
        self.window = int(window)
        self.samples = [collections.deque(maxlen=self.window) for _ in range(count)]
        self.now_raw: list[Optional[float]] = [None] * count  # the last sweep: the mean of its samples in power
        self.index = 0  # the next step
        self.sweeps = 0  # whole sweeps of the band
        self.sweep_s: Optional[float] = None  # how long the last whole sweep took (with the packets in it)
        self.began_utc = time.time()
        self._sweep_began: Optional[float] = None
        self._last_at = time.monotonic()  # the end of the last whole sweep; before the first one: the start
        self._document: Optional[tuple[float, float, dict[str, Any]]] = None  # (monotonic, offset, summary)

    def next(self) -> tuple[int, int]:
        """(index, frequency in Hz) of the next step."""
        if self.index == 0:
            self._sweep_began = time.monotonic()
        return self.index, self.frequencies[self.index]

    def _store(self, index: int, raw: list[int]) -> None:
        self.samples[index].extend(raw)
        # the level of the last sweep: the mean of its samples in power (in mW), so that a short peak counts
        self.now_raw[index] = (-20.0 * math.log10(sum(10.0 ** (-r / 20.0) for r in raw) / len(raw))
                               if raw else None)

    def add(self, index: int, values: Iterable[float]) -> None:
        """The levels (dBm at the radio) of one step; the next one is ``index`` + 1."""
        self._store(index, [min(255, max(0, int(round(-2.0 * v)))) for v in values])
        self.index = index + 1
        if self.index >= len(self.frequencies):
            self.index = 0
            self.sweeps += 1
            self._last_at = time.monotonic()
            if self._sweep_began is not None:
                self.sweep_s = time.monotonic() - self._sweep_began

    def add_sweep(self, raw: bytes, took_s: float) -> bool:
        """A whole sweep as the chip gave it: SAMPLES bytes per step, NO_LEVEL and up for a reading without a level. False
        when it is not as long as the band."""
        if len(raw) != SAMPLES * len(self.frequencies):
            return False
        for i in range(len(self.frequencies)):
            self._store(i, [b for b in raw[SAMPLES * i:SAMPLES * (i + 1)] if b < NO_LEVEL])
        self.sweeps += 1
        self._last_at = time.monotonic()
        self.sweep_s = took_s
        return True

    def clear(self) -> None:
        """Start again: the gain of the board changed."""
        for ring in self.samples:
            ring.clear()
        self.now_raw = [None] * len(self.frequencies)
        self._document = None

    def brief(self) -> dict[str, Any]:
        """What is measured and how far it is, for the status. ``stopped_s``: for how long no whole sweep came, once that
        is longer than it can take, also with packets in between; else None."""
        since = time.monotonic() - self._last_at
        stopped = since > max(STOPPED_S, STOPPED_SWEEPS * (self.sweep_s or 0.0))
        return {"from_hz": self.low_hz, "to_hz": self.high_hz, "step_hz": self.step_hz, "steps": len(self.frequencies),
                "sweeps": self.sweeps, "sweep_s": None if self.sweep_s is None else round(self.sweep_s, 2),
                "stopped_s": round(since) if stopped else None}

    def document(self, offset_db: float) -> dict[str, Any]:
        """The summary with ``offset_db`` added to every level: per step the level of the last sweep, and the floor, the
        median and the highest of its last samples. Made at most every DOCUMENT_S."""
        now = time.monotonic()
        cached = self._document
        if cached is not None and now - cached[0] < DOCUMENT_S and cached[1] == offset_db:
            return cached[2]

        def dbm(raw: Optional[float]) -> Optional[float]:
            return None if raw is None else round(-raw / 2.0 + offset_db, 1)

        floors: list[Optional[float]] = []
        medians: list[Optional[float]] = []
        highs: list[Optional[float]] = []
        least: Optional[int] = None
        for ring in self.samples:
            data = sorted(ring)  # the bytes: the strongest level (the smallest byte) first
            n = len(data)
            least = n if least is None else min(least, n)
            if not n:
                floors.append(None)
                medians.append(None)
                highs.append(None)
                continue
            # the k-th lowest level (from 0) is the k-th largest byte
            floors.append(dbm(data[n - 1 - int(round(FLOOR * (n - 1)))]))
            medians.append(dbm(data[n - 1 - (n - 1) // 2]))
            highs.append(dbm(data[0]))
        sweep_s = self.sweep_s
        least = least or 0
        doc = {**self.brief(), "samples": least,
               "window_s": None if sweep_s is None else round(least / SAMPLES * sweep_s),
               "began_utc": self.began_utc, "offset_db": round(offset_db, 2),
               "now_dbm": [dbm(v) for v in self.now_raw], "floor_dbm": floors, "median_dbm": medians,
               "max_dbm": highs}
        self._document = (now, offset_db, doc)
        return doc


def spectrum_page(doc: dict[str, Any], title: str, who: str, unit: str, scale: str) -> dict[str, Any]:
    """The chart of a measurement for the page: ``doc`` from ``Spectrum.document`` with the ``channels`` of the plan
    ({label, frequency_hz, bandwidth_hz, transmits}); ``who`` measures it ("Radio A measures the level between its
    packets"), in ``unit``, and ``scale`` says what that scale is."""
    start, step, steps = doc["from_hz"], doc["step_hz"], doc["steps"]
    sweeps = (f"{doc['sweeps']} sweeps of {doc['sweep_s']:.1f} s so far"
              if doc.get("sweeps") and doc.get("sweep_s") is not None else "the first sweep is still running")
    if doc.get("stopped_s"):
        sweeps = f"no sweep came in the last {doc['stopped_s']} s, {doc.get('sweeps') or 0} before that"
    window = doc.get("window_s")
    span = f"the last {window / 60:.0f} minutes" if window and window >= 90 else (
        f"the last {window:.0f} s" if window else "the samples so far")
    return {
        "title": title,
        "note": (f"{who}, every {step / 1000:g} kHz from {start / 1e6:g} to {doc['to_hz'] / 1e6:g} MHz: {sweeps}. Last "
                 f"sweep, and the highest, the median and the floor (20th percentile) of {span}. {scale}"),
        "unit": unit, "from_mhz": start / 1e6, "to_mhz": doc["to_hz"] / 1e6,
        "frequencies_mhz": [round((start + (i + 0.5) * step) / 1e6, 5) for i in range(steps)],
        "series": [{"key": "now", "label": "Last sweep", "values": doc["now_dbm"]},
                   {"key": "max", "label": "Highest", "values": doc["max_dbm"]},
                   {"key": "median", "label": "Median", "values": doc["median_dbm"]},
                   {"key": "floor", "label": "Floor", "values": doc["floor_dbm"]}],
        "channels": [{"label": ch["label"], "from_mhz": (ch["frequency_hz"] - ch["bandwidth_hz"] / 2) / 1e6,
                      "to_mhz": (ch["frequency_hz"] + ch["bandwidth_hz"] / 2) / 1e6,
                      "transmits": bool(ch.get("transmits"))} for ch in doc.get("channels") or []],
    }
