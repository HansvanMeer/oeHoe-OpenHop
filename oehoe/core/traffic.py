# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""What went over each channel in the last hours and days, for the charts of the plugin page.

The counters of a channel tell how much happened since oeHoe started. This keeps when: per period how many frames came in
(good, with a CRC error, without a valid header), how many packets went out, how often the channel was busy when oeHoe
looked before sending (CAD), which share of the time frames were on the air, and the noise floor.

- Three histories: the last 2 hours per minute, the last 24 hours per 10 minutes and the last 7 days per 2 hours.
- :meth:`Traffic.look` gets the counters now and then (every few seconds) and counts what they rose since the last look. So
  a history has only what oeHoe saw itself, and a period without oeHoe is empty, not zero.
- The time on the air of what came in is what the receiver could tell: a frame without a valid header has no known length,
  and what the receiver did not notice is not in it. So it is a lower limit of how busy the channel was. A frame that both
  receivers of a channel heard counts once, also when the first one had it with a CRC error.
- Kept in a file next to the state of oeHoe, so that the charts go on after a restart (:meth:`Traffic.keep_in`).

Runs in the event loop of oeHoe.
"""

from __future__ import annotations

import collections
import json
import logging
import math
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Optional

log = logging.getLogger("oehoe.core")

FILE = "traffic.json"
KEEP_EVERY_S = 300.0  # how often the file is written while oeHoe runs; also when it stops
SAME_S = 0.2  # a frame that both receivers read out within this long is one transmission (as in copies.py)
ERRORS_KEPT = 20
LONGEST_LOOK_S = 60.0  # after a longer time without a look (the computer slept, the clock was set) that time is not counted

PERIODS = ((60.0, 120, "last 2 hours"), (600.0, 144, "last 24 hours"), (7200.0, 84, "last 7 days"))  # step, how many, name

# The counters of each channel, which only rise; rx_ms and tx_ms are times on the air.
# saved: of the frames with a CRC error those that the second receiver of the channel had whole.
COUNTS = ("ok", "crc", "saved", "header", "sent", "busy", "clear")
COUNTERS = (*COUNTS, "rx_ms", "tx_ms")
# What a period keeps: the rise of each counter, and the sum and number of the values of the noise floor.
_SUMS = (*COUNTERS, "noise", "noise_n")


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


class _Ring:
    """One history: per period the time oeHoe was looking and, for each channel, the sums of _SUMS."""

    def __init__(self, step_s: float, length: int, label: str) -> None:
        self.step_s, self.length, self.label = step_s, length, label
        self.periods: dict[int, dict[str, Any]] = {}  # number of the period -> {"s": seconds, "ch": {channel: [sums]}}

    def index(self, now: float) -> int:
        return int(now // self.step_s)

    def add(self, now: float, seconds: float, rises: dict[str, list[float]]) -> None:
        last = self.index(now)
        period = self.periods.setdefault(last, {"s": 0.0, "ch": {}})
        period["s"] += seconds
        for channel, rise in rises.items():
            sums = period["ch"].setdefault(channel, [0.0] * len(_SUMS))
            for i, value in enumerate(rise):
                sums[i] += value
        self.prune(last)

    def prune(self, last: int) -> None:
        """Without what is too old, and what lies after now: the clock was set back."""
        for index in [i for i in self.periods if not last - self.length < i <= last]:
            del self.periods[index]

    def document(self, now: float, channels: list[str]) -> dict[str, Any]:
        """Per channel a comma-separated text for each value, the last one of the period that ends at ``end``; empty for a
        period in which oeHoe did not look. Periods before the first one it has are left out."""
        last = self.index(now)
        self.prune(last)
        first = min(self.periods, default=last)
        out: dict[str, Any] = {}
        for channel in channels:
            cells: dict[str, list[str]] = {key: [] for key in (*COUNTS, "rx_pct", "tx_pct", "noise")}
            for index in range(first, last + 1):
                period = self.periods.get(index)
                sums = period["ch"].get(channel) if period else None
                if not period or sums is None:
                    for column in cells.values():
                        column.append("")
                    continue
                value = dict(zip(_SUMS, sums))
                for key in COUNTS:
                    cells[key].append(f"{value[key]:.0f}")
                for key in ("rx", "tx"):
                    share = 0.1 * value[f"{key}_ms"] / period["s"] if period["s"] > 0 else None  # ms of s, in percent
                    cells[f"{key}_pct"].append("" if share is None else f"{min(100.0, share):.1f}")
                cells["noise"].append(f"{value['noise'] / value['noise_n']:.1f}" if value["noise_n"] else "")
            out[channel] = {key: ",".join(column) for key, column in cells.items()}
        return {"label": self.label, "step_s": self.step_s, "length": self.length, "end": int((last + 1) * self.step_s),
                "channels": out}

    def kept(self) -> dict[str, Any]:
        return {"step_s": self.step_s, "periods": {
            str(i): {"s": round(p["s"], 1), "ch": {c: [round(v, 1) for v in sums] for c, sums in p["ch"].items()}}
            for i, p in self.periods.items()}}

    def restore(self, data: Any) -> None:
        """What ``kept`` gave; what cannot be used is left out (another version, or a file changed by hand)."""
        if not isinstance(data, dict) or data.get("step_s") != self.step_s or not isinstance(data.get("periods"), dict):
            return
        for name, period in data["periods"].items():
            if not (isinstance(name, str) and name.isascii() and name.isdigit() and isinstance(period, dict)):
                continue
            seconds, channels = _number(period.get("s")), period.get("ch")
            if seconds is None or seconds < 0 or not isinstance(channels, dict):
                continue
            kept = {}
            for channel, sums in channels.items():
                numbers = [_number(v) for v in sums] if isinstance(sums, list) and len(sums) == len(_SUMS) else [None]
                if None not in numbers:
                    kept[str(channel)] = numbers
            self.periods[int(name)] = {"s": seconds, "ch": kept}


class Traffic:
    def __init__(self, clock: Callable[[], float] = time.time, steady: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._steady = steady  # a clock that only runs: setting the time of the computer does not move it
        self._rings = [_Ring(*period) for period in PERIODS]
        self._saved: dict[str, int] = {}
        self._errors: dict[str, collections.deque] = {}  # per channel the last frames with a CRC error: (when, time on the air)
        self._air_ms: dict[str, float] = {}  # per channel the time on the air of what came in, since oeHoe started
        self._last: dict[str, dict[str, float]] = {}  # the counters of each channel at the last look
        self._looked = steady()  # by the steady clock; the first look counts from here
        self._written = steady()
        self._file: Optional[Path] = None
        self._failed = ""  # why the file could not be written, as the log has it

    def on_air(self, channel: str, airtime_ms: Optional[float], at: float = 0.0, crc_ok: bool = True,
               second: bool = False) -> None:
        """A frame that came in on this channel was on the air for this long (None: not known) and was read out at this moment
        (monotonic). ``second``: only the second receiver of the channel had it whole. When the first had it with a CRC error,
        it was on the air already, and it is not lost."""
        if not airtime_ms:
            return
        errors = self._errors.setdefault(channel, collections.deque(maxlen=ERRORS_KEPT))
        if second:
            same = next((e for e in errors if abs(e[0] - at) <= SAME_S and abs(e[1] - airtime_ms) < 1.0), None)
            if same is not None:
                errors.remove(same)
                self._saved[channel] = self._saved.get(channel, 0) + 1
                return
        elif not crc_ok:
            errors.append((at, airtime_ms))
        self._air_ms[channel] = self._air_ms.get(channel, 0.0) + airtime_ms

    def look(self, channels: dict[str, dict[str, Any]]) -> None:
        """The counters of each channel now (COUNTERS without rx_ms and saved), and ``noise``: its noise floor in dBm or None. What
        they rose since the last look goes into the period of now."""
        steady = self._steady()
        seconds, first = steady - self._looked, not self._last
        self._looked = steady
        rises = {}
        for channel, now in channels.items():
            counters = {key: _number(now.get(key)) or 0.0 for key in COUNTERS}
            counters["rx_ms"], counters["saved"] = self._air_ms.get(channel, 0.0), float(self._saved.get(channel, 0))
            last = self._last.get(channel)
            self._last[channel] = counters
            noise = _number(now.get("noise"))
            # a channel that is new began at 0 when oeHoe started, or was added since: all of it is of this moment
            rise = [max(0.0, counters[key] - (last[key] if last is not None else 0.0)) for key in COUNTERS]
            rises[channel] = [*rise, noise or 0.0, 0.0 if noise is None else 1.0]
        if first:  # what a slow start of the radios counted is not left out
            seconds = min(seconds, LONGEST_LOOK_S)
        if seconds <= LONGEST_LOOK_S:
            for ring in self._rings:
                ring.add(self._clock(), seconds, rises)
        if self._file is not None and steady - self._written >= KEEP_EVERY_S:
            self.keep()

    def as_dict(self) -> dict[str, Any]:
        """The histories of the channels there are now."""
        now = self._clock()
        return {"periods": [ring.document(now, list(self._last)) for ring in self._rings]}

    # ------------------------------------------------------------------ over a restart

    def keep_in(self, folder: Path) -> None:
        """Take over what was kept in this folder, and keep it there from now on."""
        self._file = Path(folder) / FILE
        try:
            data = json.loads(self._file.read_text(encoding="utf-8"))
            histories = data.get("histories") if isinstance(data, dict) else None
            for ring, kept in zip(self._rings, histories if isinstance(histories, list) else ()):
                ring.restore(kept)
                ring.prune(ring.index(self._clock()))
        except FileNotFoundError:
            return
        except Exception as exc:  # whatever is in it: the radios start without these charts too
            for ring in self._rings:
                ring.periods.clear()
            log.warning("%s cannot be read (%s): the charts of the traffic begin again", FILE, type(exc).__name__)

    def keep(self) -> None:
        """Write the histories, whole or not at all; a failure is once in the log and stops nothing."""
        self._written = self._steady()
        if self._file is None:
            return
        tmp = None
        try:
            fd, tmp = tempfile.mkstemp(prefix=".traffic-", dir=str(self._file.parent))
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"histories": [ring.kept() for ring in self._rings]}, fh, separators=(",", ":"))
            os.replace(tmp, self._file)
            self._failed = ""
        except OSError as exc:
            if tmp is not None:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
            why = type(exc).__name__
            if why != self._failed:
                self._failed = why
                log.warning("%s cannot be written: %s", FILE, why)
