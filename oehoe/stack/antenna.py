# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Part of the support for the oeHoe stack."""
from __future__ import annotations

import collections
import dataclasses
import math
import statistics
from typing import Any, Iterable, Optional

SIM_02 = ((1.0, -22.8, -13.1), (1.5, -34.5, -8.2), (2.0, -20.6, -6.0), (3.0, -11.6, -3.9), (6.0, -6.3, -1.8),
          (math.inf, -2.2, 0.6))
MIN_FORWARD_DBM = 10.0
FAULT_BIT = 2
REFLECTED_SURE_DBM = -10.0
FAIR_FROM_DB, BAD_FROM_DB = -10.0, -6.0
HIGHEST_VSWR = 6.0
CHART_VSWR = 10.0

LEARN_PACKETS = 20
LEARN_AGREE = 16
CHANGED = 0.05
STEADY = CHANGED / 2
LAST_PACKETS, CHANGED_PACKETS = 5, 3
FOLLOW_STEP, FOLLOW_MOST = 0.005, 0.10
KEEP_FREQUENCIES = 8


def gamma(vswr: float) -> float:
    return 1.0 if math.isinf(vswr) else (vswr - 1.0) / (vswr + 1.0)


def gamma_of(difference_db: float) -> float:
    return min(1.0, 10.0 ** (difference_db / 20.0))


def vswr_of(g: float) -> float:
    return math.inf if g >= 1.0 else (1.0 + g) / (1.0 - g)


_LOWER = [(gamma(v), low) for v, low, _ in SIM_02]
_LOWER[0] = (_LOWER[0][0], min(low for _, low, _ in SIM_02[:2]))
_UPPER = [(gamma(v), high) for v, _, high in SIM_02]
_LOWEST, _HIGHEST = _LOWER[0][1], _UPPER[-1][1]


def _first_reaching(points: list[tuple[float, float]], value: float) -> float:
    if value <= points[0][1]:
        return points[0][0]
    for (g0, d0), (g1, d1) in zip(points, points[1:]):
        if value <= d1:
            return g0 + (g1 - g0) * (value - d0) / (d1 - d0)
    return points[-1][0]


def _last_within(points: list[tuple[float, float]], value: float) -> float:
    if value >= points[-1][1]:
        return points[-1][0]
    for (g0, d0), (g1, d1) in reversed(list(zip(points, points[1:]))):
        if value >= d0:
            return g0 + (g1 - g0) * (value - d0) / (d1 - d0)
    return points[0][0]


def _down(x: float) -> float:
    return math.floor(x * 10.0 + 1e-9) / 10.0


def _up(x: float) -> float:
    return math.ceil(x * 10.0 - 1e-9) / 10.0


def band(difference_db: float, upper_limit: bool = False) -> tuple[float, float, bool]:
    m = min(max(difference_db, _LOWEST), _HIGHEST)
    low = 0.0 if upper_limit else _first_reaching(_UPPER, m)
    high = _last_within(_LOWER, m)
    top = gamma(HIGHEST_VSWR) - 1e-9
    vswr_low = HIGHEST_VSWR if low >= top else max(1.0, _down(vswr_of(low)))
    vswr_high = HIGHEST_VSWR if high >= top else _up(vswr_of(high))
    return vswr_low, vswr_high, high >= top


def apparent_vswr(difference_db: float) -> Optional[float]:
    vswr = vswr_of(gamma_of(difference_db))
    return None if math.isinf(vswr) else round(vswr, 2)


def chart_vswr(difference_db: float) -> float:
    return min(CHART_VSWR, vswr_of(gamma_of(difference_db)))


def back_pct(difference_db: float) -> float:
    return 100.0 * gamma_of(difference_db) ** 2


def verdict(difference_db: float, fault: bool = False) -> str:
    m = round(difference_db, 1)
    if fault or m >= BAD_FROM_DB:
        return "bad"
    return "fair" if m >= FAIR_FROM_DB else "good"


def counts(forward_dbm: Optional[float], difference_db: Optional[float]) -> bool:
    return forward_dbm is not None and difference_db is not None and forward_dbm >= MIN_FORWARD_DBM


def lower_limit(reflected_dbm: Optional[float]) -> bool:
    return reflected_dbm is not None and reflected_dbm <= REFLECTED_SURE_DBM


@dataclasses.dataclass(frozen=True)
class Packet:
    forward_dbm: float
    reflected_dbm: Optional[float]
    difference_db: float
    utc: Optional[str] = None
    frequency_hz: Optional[int] = None

    @property
    def bound(self) -> bool:
        return lower_limit(self.reflected_dbm)


@dataclasses.dataclass(frozen=True)
class Normal:
    return_loss_db: float
    since_utc: str
    learned_db: Optional[float] = None

    def toward(self, mean: float) -> "Normal":
        learned_db = self.return_loss_db if self.learned_db is None else self.learned_db
        now, learned = gamma_of(-self.return_loss_db), gamma_of(-learned_db)
        there = now + min(max(mean - now, -FOLLOW_STEP), FOLLOW_STEP)
        there = max(0.001, min(max(there, learned - FOLLOW_MOST), learned + FOLLOW_MOST))
        loss = round(-20.0 * math.log10(there), 2)
        return self if verdict(-loss) == "bad" else dataclasses.replace(self, return_loss_db=loss, learned_db=learned_db)


class Watch:
    def __init__(self, normal: Optional[Normal] = None, learning: Iterable[float] = (), recent: Iterable[Packet] = ()) -> None:
        self.normal = normal
        self.learning: collections.deque[float] = collections.deque(learning, maxlen=LEARN_PACKETS)
        self.recent: collections.deque[Packet] = collections.deque(recent, maxlen=LAST_PACKETS)
        self.last: Optional[Packet] = self.recent[-1] if self.recent else None
        self._steady: tuple[str, float, int] = ("", 0.0, 0)

    def packet(self, packet: Packet) -> bool:
        self.last = packet
        if self.normal is None:
            if packet.bound or verdict(packet.difference_db) == "bad":
                return False
            self.learning.append(round(-packet.difference_db, 2))
            middle = statistics.median(self.learning)
            if len(self.learning) < LEARN_PACKETS or self._agree(middle) < LEARN_AGREE:
                return False
            self.normal = Normal(round(middle, 1), packet.utc or "")
            self.learning.clear()
            return True
        self.recent.append(packet)
        if not self.side(packet) and not packet.bound and self.changed is None:
            self._follow(gamma_of(packet.difference_db), (packet.utc or "")[:10])
        return False

    def side(self, packet: Packet) -> int:
        if self.normal is None:
            return 0
        moved = gamma_of(packet.difference_db) - gamma_of(-self.normal.return_loss_db)
        return -1 if moved < -CHANGED else 1 if moved > CHANGED and not packet.bound else 0

    def _follow(self, coefficient: float, day: str) -> None:
        since, total, count = self._steady
        if count >= LEARN_PACKETS and day != since:
            self.normal = self.normal.toward(total / count)
            since, total, count = day, 0.0, 0
        self._steady = (since if count else day, total + coefficient, count + 1)

    def _agree(self, middle: float) -> int:
        return sum(abs(gamma_of(-loss) - gamma_of(-middle)) <= STEADY for loss in self.learning)

    @property
    def unsteady(self) -> bool:
        return len(self.learning) == LEARN_PACKETS and self._agree(statistics.median(self.learning)) < LEARN_AGREE

    @property
    def changed(self) -> Optional[str]:
        sides = [self.side(packet) for packet in self.recent]
        if len(sides) - sides.count(0) < CHANGED_PACKETS:
            return None
        if sides[-1] == 0 or -sides[-1] in sides:
            return "jumps"
        return "more" if sides[-1] > 0 else "less"

    @property
    def spread(self) -> tuple[float, float]:
        read = [-loss for loss in self.learning] or [packet.difference_db for packet in self.recent]
        return (min(read), max(read)) if read else (0.0, 0.0)

    def as_dict(self) -> dict[str, Any]:
        return {"normal": self.normal and dataclasses.asdict(self.normal), "learning": list(self.learning),
                "last": [dataclasses.asdict(p) for p in self.recent] if any(map(self.side, self.recent)) else []}


class Antennas:
    def __init__(self) -> None:
        self.watches: collections.OrderedDict[int, Watch] = collections.OrderedDict()

    def packet(self, packet: Packet) -> Optional[Watch]:
        if packet.frequency_hz is None:
            return None
        watch = self.watches.setdefault(packet.frequency_hz, Watch())
        self.watches.move_to_end(packet.frequency_hz)
        while len(self.watches) > KEEP_FREQUENCIES:
            self.watches.popitem(last=False)
        return watch if watch.packet(packet) else None

    def of(self, frequency_hz: Optional[int]) -> Optional[Watch]:
        if frequency_hz is None:
            return next(iter(self.watches.values())) if len(self.watches) == 1 else None
        return self.watches.get(frequency_hz)

    def as_dict(self) -> dict[str, Any]:
        return {"frequencies": {str(hz): watch.as_dict() for hz, watch in self.watches.items()}}

    def read(self, raw: Any) -> None:
        self.watches.clear()
        frequencies = raw.get("frequencies") if isinstance(raw, dict) else None
        for hz, kept in (frequencies.items() if isinstance(frequencies, dict) else ()):
            if not (isinstance(hz, str) and hz.isdecimal() and isinstance(kept, dict)):
                continue
            normal, learning, last = (kept.get(key) for key in ("normal", "learning", "last"))
            known = (Normal(float(normal["return_loss_db"]), str(normal.get("since_utc") or "")[:20],
                            float(normal["learned_db"]) if _loss(normal.get("learned_db")) else None)
                     if isinstance(normal, dict) and _loss(normal.get("return_loss_db")) else None)
            self.watches[int(hz)] = (
                Watch(known, recent=filter(None, map(_packet, last if isinstance(last, list) else []))) if known else
                Watch(None, [float(x) for x in learning if _loss(x)] if isinstance(learning, list) else []))
        while len(self.watches) > KEEP_FREQUENCIES:
            self.watches.popitem(last=False)


def _packet(raw: Any) -> Optional[Packet]:
    if not isinstance(raw, dict):
        return None
    forward, reflected, difference, utc, hz = (raw.get(field.name) for field in dataclasses.fields(Packet))
    numbers = (forward, difference) if reflected is None else (forward, difference, reflected)
    if any(isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x) for x in numbers):
        return None
    return Packet(float(forward), None if reflected is None else float(reflected), float(difference),
                  utc[:20] if isinstance(utc, str) else None, hz if isinstance(hz, int) else None)


def _loss(value: Any) -> bool:
    return (not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)
            and verdict(-value) != "bad")


STATES = {"bad": ("bad", "bad"), "changed": ("changed", "warn"), "unsteady": ("not steady", "warn"),
          "fair": ("not good", "warn"), "learning": ("good", "good"), "good": ("good", "good")}
LOOK = "Look at the antenna, the cable and the connectors."
LOOSE = "Look for a loose connector or a damaged cable."
LESS = "Less than normal comes back: that can be water in the cable, or a connector that loses power."
ANOTHER = "Is it another antenna or cable? Then let oeHoe learn it again: Settings, Antenna."


def _state(packet: Packet, watch: Optional[Watch], fault: bool) -> str:
    judged = verdict(packet.difference_db, fault)
    if judged == "bad":
        return "bad"
    if watch is not None and (watch.unsteady or watch.changed == "jumps"):
        return "unsteady"
    if watch is not None and watch.changed:
        return "changed"
    if judged == "fair":
        return "fair"
    return "good" if watch is None or watch.normal is not None or packet.bound else "learning"


def _words(packet: Packet, watch: Optional[Watch], state: str, fault: bool) -> tuple[str, str]:
    difference = packet.difference_db
    text = f"{'at most ' if packet.bound else ''}{_pct(difference)} of the power comes back"
    normal = watch.normal if watch is not None else None
    usual = "" if normal is None else (f"{_pct(-normal.return_loss_db)} is usual "
                                       f"(VSWR {vswr_words(-normal.return_loss_db)})")
    if state == "bad":
        parts = [text, usual, "the RF board reports the antenna as bad" if fault else ""]
        return "; ".join(part for part in parts if part), LOOK
    if state == "unsteady":
        low, high = watch.spread
        jumps = f"{text}, but it jumps from packet to packet, between VSWR {vswr_words(low)} and {vswr_words(high)}"
        return f"{jumps}; {usual}" if usual else jumps, LOOSE
    if state == "changed":
        return f"{text}; {usual}", f"{LOOK if watch.changed == 'more' else LESS} {ANOTHER}"
    if state == "fair":
        return f"{text}, which is more than it should be", LOOK
    if state == "learning":
        return (f"{text}; oeHoe is learning what is usual ({len(watch.learning)} of {LEARN_PACKETS} "
                "packets)"), ""
    if packet.bound:
        return f"{text}, too little to measure it exactly at this transmit power", ""
    if usual:
        return f"{text}; {usual}" if watch.side(packet) else f"{text}, the same as usual", ""
    return text, ""


def estimate(packet: Packet, watch: Optional[Watch] = None, fault: bool = False, several: bool = False) -> dict[str, Any]:
    difference, bound = packet.difference_db, packet.bound
    low, high, high_open = band(difference, bound)
    normal = watch.normal if watch is not None else None
    state = _state(packet, watch, fault)
    word, tone = STATES[state]
    text, todo = _words(packet, watch, state, fault)
    if several and packet.frequency_hz:
        text += f" (on {packet.frequency_hz / 1e6:.3f} MHz)"
    usual = None if normal is None else {"return_loss_db": normal.return_loss_db, "since_utc": normal.since_utc,
                                         "vswr": apparent_vswr(-normal.return_loss_db)}
    return {"return_loss_db": round(-difference, 1), "forward_dbm": packet.forward_dbm,
            "reflected_dbm": packet.reflected_dbm, "bound": bound, "vswr": apparent_vswr(difference), "vswr_low": low,
            "vswr_high": high, "vswr_high_open": high_open, "back_pct": float(f"{back_pct(difference):.2g}"),
            "verdict": verdict(difference, fault), "state": state, "word": word, "tone": tone, "normal": usual,
            "learned": None if watch is None or normal is not None else len(watch.learning),
            "frequency_hz": packet.frequency_hz, "measured_utc": packet.utc, "shown": vswr_words(difference, bound),
            "text": text, "todo": todo}


def _pct(difference_db: float) -> str:
    share = back_pct(difference_db)
    if share < 0.1:
        return "less than 0.1\u00a0%"
    return f"{share:.1f}\u00a0%" if share < 9.95 else f"{share:.0f}\u00a0%"


def vswr_words(difference_db: float, bound: bool = False) -> str:
    vswr = vswr_of(gamma_of(difference_db))
    if vswr > CHART_VSWR:
        return f"more than {CHART_VSWR:g}"
    return f"{'at most ' if bound else ''}{vswr:.{2 if vswr < 2.995 else 1}f}"


def band_text(value: dict[str, Any]) -> str:
    high = f"{HIGHEST_VSWR:g} or more" if value["vswr_high_open"] else f"{value['vswr_high']:.1f}"
    if value["vswr_high_open"] and value["vswr_low"] >= HIGHEST_VSWR:
        return high
    return f"{value['vswr_low']:.1f} to {high}"


def sentence(value: dict[str, Any]) -> str:
    return f"VSWR {value['shown']}, {value['word']}: {value['text']}."
