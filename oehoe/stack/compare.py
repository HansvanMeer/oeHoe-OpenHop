# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Part of the support for the oeHoe stack."""
from __future__ import annotations

import collections
from typing import Any, Iterable, Optional

HOUR_S = 3600.0
DAY_S = 24 * HOUR_S


class SameMessages:
    PAIR_S = 0.5
    KEEP, FEW = 500, 100
    TELLS_BELOW_DB = 8.0
    WEAKER_DB = 1.5

    def __init__(self) -> None:
        self._waiting: collections.deque[tuple[str, float, bytes, float]] = collections.deque(maxlen=64)
        self._pairs: collections.deque[tuple[float, float]] = collections.deque(maxlen=self.KEEP)

    def heard(self, letter: str, at: float, payload: bytes, snr: Optional[float]) -> None:
        if snr is None or letter not in ("A", "B"):
            return
        for other in self._waiting:
            if other[0] != letter and other[2] == payload and abs(other[1] - at) <= self.PAIR_S:
                self._waiting.remove(other)
                if min(snr, other[3]) < self.TELLS_BELOW_DB:
                    self._pairs.append((at, snr - other[3] if letter == "A" else other[3] - snr))
                return
        self._waiting.append((letter, at, payload, snr))

    def difference(self, now: float) -> Optional[tuple[float, int, float]]:
        fresh = [(at, value) for at, value in self._pairs if now - DAY_S < at <= now + HOUR_S]
        if len(fresh) < self.FEW:
            return None
        return sum(value for _, value in fresh) / len(fresh), len(fresh), max(0.0, now - max(at for at, _ in fresh))


MISSED_SHARE, MISSED_TIMES = 0.30, 2.0
MISSED_OVER = ((HOUR_S, 200), *((hours * HOUR_S, 100) for hours in (2, 3, 6, 12, 24)))


def missed(histories: Iterable[Any], now: float) -> Optional[dict[str, Any]]:
    histories = list(histories)
    for period, least in MISSED_OVER:
        history = next((h for h in histories if h.step_s * h.length >= period), None)
        if history is None:
            break
        first = int((now - period) // history.step_s)
        total = {name: 0.0 for name in ("both", "only_second", "only_first")}
        since = None
        for index, bucket in history.buckets.items():
            if index > first and "copies_both" in bucket and index >= (history.own_from or 0):
                since = index if since is None else min(since, index)
                for name in total:
                    total[name] += bucket.get(f"copies_{name}", (0.0, 0))[0]
        of = sum(total.values())
        if of >= least:
            counted = now - since * history.step_s
            return {"A": total["only_first"] / of, "B": max(0.0, total["only_second"]) / of, "of": round(of),
                    "period_s": period if counted >= period - history.step_s else counted}
    return None


def misses_too_much(shares: Optional[dict[str, Any]]) -> Optional[str]:
    for letter, other in (("A", "B"), ("B", "A")) if shares else ():
        if shares[letter] >= MISSED_SHARE and shares[letter] >= MISSED_TIMES * shares[other]:
            return letter
    return None


class SentPower:
    KEEP, OFF = 5, 3
    BEYOND_DB = {"board": 1.5}
    BEYOND_DESIGN_DB = 3.0

    def __init__(self) -> None:
        self._last: collections.deque[tuple[float, bool]] = collections.deque(maxlen=self.KEEP)

    def packet(self, sent_dbm: float, setting_dbm: float, margin_db: float, source: Any) -> None:
        difference = sent_dbm - setting_dbm
        beyond = self.BEYOND_DB.get(source, self.BEYOND_DESIGN_DB)
        self._last.append((difference, abs(difference) > margin_db + beyond))

    def knows(self) -> bool:
        return len(self._last) >= self.OFF

    def off(self) -> Optional[float]:
        wrong = [difference for difference, far in self._last if far]
        if len(wrong) < self.OFF or not (min(wrong) > 0 or max(wrong) < 0):
            return None
        return sum(wrong) / len(wrong)


class Quiet:
    LEAST_S = 1800.0
    FEW, MANY = 40.0, 400.0
    MOMENT_S = 10.0
    DAYS = 7
    LEARN_S, LEARN_FEW = HOUR_S, 20
    KNOWN_S = HOUR_S / 4
    NEW_HOUR = 0.1
    STEP_S = 60.0

    def __init__(self) -> None:
        self.channels: Optional[list[str]] = None
        self.quiet_s = 0.0
        self.missed = 0.0
        self._hours: dict[int, list[float]] = {}
        self._open: dict[int, float] = {}
        self._looked: Optional[float] = None
        self._counted: Optional[float] = None

    def listens(self, channels: Optional[list[str]]) -> None:
        if channels is None or channels == self.channels:
            return
        if self.channels is not None:
            self._hours.clear()
            self._open.clear()
            self.quiet_s, self.missed, self._counted = 0.0, 0.0, None
        self.channels = channels

    def heard(self, now: float) -> None:
        self.quiet_s = self.missed = 0.0
        for hour, seconds in self._open.items():
            self._hours.setdefault(hour, [0.0, 0.0])[1] += seconds
        self._open.clear()
        if self._counted is None or not 0.0 <= now - self._counted < self.MOMENT_S:
            self._counted = now
            self._hours.setdefault(int(now // HOUR_S), [0.0, 0.0])[0] += 1
        for hour in [h for h in self._hours if not 0 <= now // HOUR_S - h < 24 * self.DAYS]:
            del self._hours[hour]

    @property
    def known(self) -> bool:
        messages, seconds = self._sum(self._hours.values())
        return messages >= self.LEARN_FEW and seconds >= self.LEARN_S

    @staticmethod
    def _sum(hours: Iterable[list[float]]) -> tuple[float, float]:
        hours = list(hours)
        return sum(h[0] for h in hours), sum(h[1] for h in hours)

    def usual(self, now: float) -> float:
        if not self.known:
            return 0.0
        of_day = int(now // HOUR_S) % 24
        messages, seconds = self._sum(h for hour, h in self._hours.items() if hour % 24 == of_day)
        if seconds >= self.KNOWN_S:
            return messages / seconds
        messages, seconds = self._sum(self._hours.values())
        return self.NEW_HOUR * messages / seconds

    def look(self, now: float, receives: bool = True) -> Optional[tuple[float, float]]:
        step = 0.0 if self._looked is None else min(max(0.0, now - self._looked), self.STEP_S)
        self._looked = now
        if receives and step:
            hour = int(now // HOUR_S)
            self._open[hour] = self._open.get(hour, 0.0) + step
            self.quiet_s += step
            self.missed += step * self.usual(now)
        return (self.quiet_s, self.missed) if self.quiet_s > self.LEAST_S and self.missed >= self.FEW else None

    def kept(self) -> dict[str, Any]:
        return {"channels": self.channels, "quiet_s": round(self.quiet_s), "missed": round(self.missed, 1),
                "hours": {str(hour): [round(messages), round(seconds)] for hour, (messages, seconds) in self._hours.items()}}

    def restore(self, raw: Any) -> None:
        data = raw if isinstance(raw, dict) else {}
        channels, hours = data.get("channels"), data.get("hours")
        if not (isinstance(channels, list) and all(isinstance(channel, str) for channel in channels)):
            return
        self.channels = channels
        for hour, both in hours.items() if isinstance(hours, dict) else ():
            if str(hour).isdecimal() and isinstance(both, list) and len(both) == 2 and all(map(_amount, both)):
                self._hours[int(hour)] = [float(both[0]), float(both[1])]
        if _amount(data.get("quiet_s")) and _amount(data.get("missed")):
            self.quiet_s, self.missed = float(data["quiet_s"]), float(data["missed"])


def _amount(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value < 1e9


class Rise:
    def __init__(self, period_s: float = HOUR_S) -> None:
        self.period_s = period_s
        self._last: Optional[float] = None
        self._rises: collections.deque[tuple[float, float]] = collections.deque()

    def see(self, now: float, value: Optional[float]) -> None:
        if value is None:
            return
        if self._last is not None:
            more = value - self._last if value >= self._last else value
            if more > 0:
                self._rises.append((now, more))
        self._last = value

    def forget(self) -> None:
        self._rises.clear()

    def within(self, now: float) -> int:
        while self._rises and not now - self.period_s < self._rises[0][0] <= now:
            self._rises.popleft()
        return int(sum(more for _, more in self._rises))
