# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Part of the support for the oeHoe stack."""
from __future__ import annotations

import collections
import dataclasses
import math
import statistics
import time
from typing import Any, Callable, Iterable, Optional

from . import english
from .health import RECEIVERS, says

BAND_MHZ = "868 to 870 MHz"

RX_FLOOR_DBM = -65.2
WIDE_FLOOR_DBM = -52.1
ABOVE_FLOOR_DB = 0.2
WIDE_LIMIT_DBM = -33.0
STRONG_DBM = -60.0

READ_LAG_S = 1.2
EARLY_S = 0.3
REPORT_S = 1.0
GAP_S = 5.0
OLD_S = 30.0
SWITCH_S = 5.0
NEXT_S = 1.0
CUT_S = 0.6
SAME_S = 0.1

LEARN_KEEP = 200
LEARN_MIN = 10
LEARN_ABOVE_DB = 5.0
SPREAD_DB = 4.5
UNKNOWN_DB = 5.0
WIDE_ABOVE_DB = 4.0
FOLLOWS_DB = 3.0
LEAKS_DB = 15.0
FRAME_DB = 3.0
BETWEEN_DB = 16.0

PERIOD_S = 24 * 3600.0
BUCKET_S = 600.0
KEEP = {"in": 100, "out": 60}
SHOWN = {"in": 15, "out": 5}
FEW = 50
GOOD_PCT = 90.0
LATELY_S = 3600.0
NEAR_DB = 6.0

MESSAGE, BAND, OUTSIDE = "strong_message", "strong_band", "strong_outside"
SERIES = (MESSAGE, BAND, OUTSIDE)
POINTS = {"in": BAND, "out": OUTSIDE}
OWN, OTHER = "own_packet", "other_message"
PERHAPS = {OWN: "perhaps a message that began during a packet of this board",
           OTHER: "perhaps a message that came over a weaker one"}

TABLE_FROM_DBM = -59.0
TABLE_FROM_DB = 4.0
SEEN_MARGIN_DB = 1.5


def acts_from(profile: Optional[str], margin_db: Optional[float], hysteresis_db: Optional[float],
              max_db: Optional[float]) -> Optional[int]:
    if None in (margin_db, hysteresis_db, max_db) or profile not in ("progressive", "normal", "conservative"):
        return None
    shift = {"progressive": -margin_db, "normal": 0.0, "conservative": margin_db}[profile]
    for level in range(-70, -9):
        above = level + shift - TABLE_FROM_DBM
        best = 0.0 if above < 0 else TABLE_FROM_DB + math.floor(above * 2) / 2
        if level < WIDE_FLOOR_DBM:
            best = min(best, max(0.0, level - RX_FLOOR_DBM - SEEN_MARGIN_DB))
        if math.floor(min(best, max_db) * 2) / 2 > hysteresis_db:
            return level
    return None


@dataclasses.dataclass
class Event:
    utc: float
    level_dbm: float
    group: str
    in_channel: Optional[bool] = None
    at_most_s: Optional[float] = None
    perhaps: Optional[str] = None
    hung: list[str] = dataclasses.field(default_factory=list)
    before: float = 0.0
    last: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {"utc": round(self.utc, 1), "level_dbm": self.level_dbm, "group": self.group,
                "in_channel": self.in_channel, "at_most_s": self.at_most_s, "perhaps": self.perhaps,
                "hung": list(self.hung)}

    @classmethod
    def read(cls, raw: Any) -> Optional["Event"]:
        if not isinstance(raw, dict) or raw.get("group") not in KEEP:
            return None
        utc, level, lasted = (raw.get(key) for key in ("utc", "level_dbm", "at_most_s"))
        for value in (utc, level) if lasted is None else (utc, level, lasted):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                return None
        seen, hung = raw.get("in_channel"), raw.get("hung")
        return cls(utc=float(utc), level_dbm=float(level), group=raw["group"], in_channel=seen if isinstance(seen, bool)
                   else None, at_most_s=None if lasted is None else float(lasted),
                   perhaps=raw["perhaps"] if raw.get("perhaps") in PERHAPS else None,
                   hung=[str(radio)[:8] for radio in hung][:4] if isinstance(hung, list) else [])


@dataclasses.dataclass
class _Sent:
    channel: str
    start: float
    end: float
    rssi: float
    whole: bool
    sender: Optional[str] = None
    good: set[str] = dataclasses.field(default_factory=set)
    level: Optional[float] = None
    alone: bool = True
    twice: bool = False
    counted: bool = False


@dataclasses.dataclass(frozen=True)
class _Reading:
    at: float
    window: float
    before: float
    rx: Optional[float]
    wide_band: Optional[float]


@dataclasses.dataclass
class _Totals:
    messages: int = 0
    seconds: float = 0.0
    most_s: float = 0.0
    highest: Optional[float] = None
    twice: int = 0
    senders: collections.Counter = dataclasses.field(default_factory=collections.Counter)
    chances: collections.Counter = dataclasses.field(default_factory=collections.Counter)
    good: collections.Counter = dataclasses.field(default_factory=collections.Counter)
    both: int = 0
    got: int = 0


class StrongSignals:
    def __init__(self) -> None:
        self.events = {group: collections.deque(maxlen=keep) for group, keep in KEEP.items()}
        self._open: dict[str, Event] = {}
        self._air: list[_Sent] = []
        self._own: collections.deque = collections.deque(maxlen=100)
        self._readings: collections.deque[_Reading] = collections.deque()
        self._last_reading: Optional[tuple[float, Optional[float]]] = None
        self._measured_at: Optional[float] = None
        self._blind_until = 0.0
        self._longest_s = 1.0
        self._differences: collections.deque = collections.deque(maxlen=LEARN_KEEP)
        self._totals: collections.OrderedDict[int, _Totals] = collections.OrderedDict()
        self._started: Optional[float] = None
        self._response_s: Optional[float] = None


    def frame(self, channel: str, radio: str, start: float, end: float, rssi_dbm: float, *, longest_s: float,
              good: bool, whole: bool = True, sender: Optional[str] = None) -> None:
        self._longest_s = max(self._longest_s, longest_s)
        for sent in reversed(self._air):
            if sent.channel != channel:
                continue
            both = whole and sent.whole
            if abs(sent.end - end if both else sent.start - start) <= SAME_S:
                if whole and not sent.whole:
                    sent.start, sent.end, sent.whole = start, end, True
                sent.rssi = max(sent.rssi, rssi_dbm)
                sent.sender = sent.sender or sender
                break
        else:
            sent = _Sent(channel, start, end, rssi_dbm, whole, sender)
            self._air.append(sent)
        if good:
            sent.good.add(radio)

    def own_packet(self, start: float, end: float, radio: str) -> None:
        self._own.append((start, end, radio))

    def reading(self, at: float, window_s: Optional[float], in_band_dbm: Optional[float], wide_band_dbm: Optional[float],
                rx_attenuation_db: Optional[float]) -> None:
        last = self._last_reading
        if last is not None and at <= last[0]:
            if at > last[0] - GAP_S:
                return
            self._readings.clear()
            last, self._blind_until = None, 0.0
        if last is not None and rx_attenuation_db != last[1]:
            self._blind_until = at + SWITCH_S
        self._last_reading = (at, rx_attenuation_db)
        if in_band_dbm is None or wide_band_dbm is None:
            return
        self._measured_at = at
        if at < self._blind_until:
            return
        window = window_s if window_s else 4.0
        before = last[0] if last is not None and at - last[0] <= GAP_S else at - window - READ_LAG_S
        rx_floor = RX_FLOOR_DBM + (rx_attenuation_db or 0.0)
        self._readings.append(_Reading(at, window, before, in_band_dbm if in_band_dbm > rx_floor + ABOVE_FLOOR_DB else None,
                                       wide_band_dbm if wide_band_dbm > WIDE_FLOOR_DBM + ABOVE_FLOOR_DB else None))


    def settle(self, now: float, listening: dict[str, Iterable[str]],
               levels: Callable[[float, float], list[tuple[float, float]]],
               response_s: Optional[float]) -> tuple[list[tuple[float, str, Optional[float], int]], list[Event]]:
        if self._started is None:
            self._started = now
        if response_s and response_s != self._response_s:
            if self._response_s is not None:
                for totals in self._totals.values():
                    totals.most_s = 0.0
            self._response_s = response_s
        points: list[tuple[float, str, Optional[float], int]] = []
        over: list[Event] = []
        for sent in self._air:
            if not sent.counted and sent.end <= now - REPORT_S - self._longest_s:
                sent.counted = True
                if sent.rssi >= STRONG_DBM and not self._under(sent):
                    self._count(sent, listening.get(sent.channel, ()))
                    points.append((sent.end, MESSAGE, None, 1))
        while self._readings and self._readings[0].at + NEXT_S + self._longest_s + REPORT_S <= now:
            self._decide(self._readings.popleft(), levels, points, over)
        self._forget(now)
        return points, over

    def _under(self, sent: _Sent) -> bool:
        return not sent.good and any(
            other.good and other.rssi >= STRONG_DBM and other.channel == sent.channel and other.start < sent.end
            and other.end > sent.start for other in self._air)

    def _count(self, sent: _Sent, listening: Iterable[str]) -> None:
        totals = self._totals.setdefault(int(sent.end // BUCKET_S), _Totals())
        totals.messages += 1
        totals.seconds += sent.end - sent.start
        totals.highest = sent.rssi if totals.highest is None else max(totals.highest, sent.rssi)
        if sent.sender:
            totals.senders[sent.sender] += 1
        listened = 0
        for radio in listening:
            if radio not in sent.good and any(
                    own == radio and start < sent.end and end > sent.start for start, end, own in self._own):
                continue
            listened += 1
            totals.chances[radio] += 1
            totals.good[radio] += radio in sent.good
        if listened > 1:
            totals.both += 1
            totals.got += bool(sent.good)
        if self._response_s:
            since = sent.end - self._response_s
            totals.most_s = max(totals.most_s, sum(
                other.end - max(other.start, since) for other in self._air
                if other.rssi >= STRONG_DBM and since < other.end <= sent.end))

    def difference(self) -> Optional[float]:
        return statistics.median(self._differences) if len(self._differences) >= LEARN_MIN else None

    def _decide(self, r: _Reading, levels: Callable[[float, float], list[tuple[float, float]]],
                points: list, over: list[Event]) -> None:
        since, until = r.at - r.window - READ_LAG_S, r.at + EARLY_S
        air = [sent for sent in self._air if sent.end >= since and sent.start <= until]
        loudest = max(air, key=lambda sent: sent.rssi, default=None)
        in_band = outside = None
        above = self._above()
        if r.rx is not None:
            if any(self._explains(sent, r.rx, above) for sent in air):
                points.append((r.at, MESSAGE, r.rx, 0))
                loudest.level = r.rx if loudest.level is None else max(loudest.level, r.rx)
                loudest.alone &= bool(loudest.good) and not any(
                    sent.rssi > loudest.rssi - 10.0 for sent in air if sent is not loudest)
            else:
                after = None if self._came_over(r.rx, air) else self._right_after(r, above)
                if after is not None and not self._in_channel(r.rx, levels(since, until), above):
                    points.append((r.at, MESSAGE, r.rx, 0))
                    loudest = max(filter(None, (loudest, after)), key=lambda sent: sent.rssi)
                    if not after.twice:
                        after.twice = True
                        self._totals.setdefault(int(r.at // BUCKET_S), _Totals()).twice += 1
                else:
                    in_band = r.rx
        if r.wide_band is not None:
            follows = r.rx is not None and r.wide_band <= r.rx + FOLLOWS_DB
            if not follows and (loudest is None or r.wide_band > loudest.rssi + WIDE_ABOVE_DB):
                outside = r.wide_band
                if in_band is not None and outside >= in_band + LEAKS_DB:
                    in_band = None
        self._follow("in", in_band, r, r.rx is None, points, over)
        self._follow("out", outside, r, r.wide_band is None, points, over)
        event = self._open.get("in")
        if event is not None:
            high = self._in_channel(event.level_dbm, levels(since, until), above)
            if high is not None:
                event.in_channel = event.in_channel or bool(high)
                if any(end <= t <= end + CUT_S for t in high for _, end, _ in self._own):
                    event.perhaps = OWN
            if self._came_over(event.level_dbm, air):
                event.in_channel = True
            if event.perhaps is None and event.in_channel is not False and any(not sent.good for sent in air):
                event.perhaps = OTHER

    def _above(self) -> float:
        difference = self.difference()
        return UNKNOWN_DB if difference is None else min(UNKNOWN_DB, difference + SPREAD_DB)

    @staticmethod
    def _explains(sent: _Sent, level: float, above: float) -> bool:
        return level <= sent.rssi + (above if sent.good else UNKNOWN_DB)

    @staticmethod
    def _came_over(level: float, air: list[_Sent]) -> bool:
        return any(not sent.good and sent.rssi >= level - BETWEEN_DB for sent in air)

    def _right_after(self, r: _Reading, above: float) -> Optional[_Sent]:
        difference = self.difference()
        least = -math.inf if difference is None else difference - SPREAD_DB
        return next((sent for sent in self._air if r.at + EARLY_S < sent.start <= r.at + NEXT_S
                     and self._explains(sent, r.rx, above) and r.rx >= sent.rssi + least), None)

    def _in_channel(self, level_dbm: float, seen: list[tuple[float, float]], above: float) -> Optional[list[float]]:
        seen = [(t, level) for t, level in seen if not any(start - SAME_S <= t <= end for start, end, _ in self._own)]
        if not seen:
            return None
        return [t for t, level in seen if level + above >= level_dbm and not any(
            sent.start - SAME_S <= t <= sent.end + SAME_S and level <= sent.rssi + FRAME_DB for sent in self._air)]

    def _follow(self, group: str, level: Optional[float], r: _Reading, nothing: bool, points: list,
                over: list[Event]) -> None:
        event = self._open.get(group)
        gap = event is not None and r.at - event.last > GAP_S
        if event is not None and (level is None or gap):
            end = event.last if gap else r.at - r.window if nothing else r.at
            event.at_most_s = float(max(1, math.ceil(end - event.before + READ_LAG_S / 2)))
            del self._open[group]
            over.append(event)
            event = None
        if level is None:
            return
        if event is None:
            event = Event(utc=r.at, level_dbm=level, group=group, before=r.before)
            self._open[group] = event
            self.events[group].append(event)
            points.append((r.at, POINTS[group], level, 1))
        else:
            event.level_dbm = max(event.level_dbm, level)
            points.append((r.at, POINTS[group], level, 0))
        event.last = r.at

    def _forget(self, now: float) -> None:
        oldest = self._readings[0].at if self._readings else now
        horizon = min(oldest - 4.0 - READ_LAG_S, now - max(30.0, self._response_s or 0.0)) - 5.0
        kept = []
        for sent in self._air:
            if sent.end >= horizon:
                kept.append(sent)
            elif sent.level is not None and sent.alone and sent.rssi >= RX_FLOOR_DBM + LEARN_ABOVE_DB:
                self._differences.append(sent.level - sent.rssi)
        self._air = kept
        while self._totals and next(iter(self._totals)) <= int((now - PERIOD_S) // BUCKET_S):
            self._totals.popitem(last=False)

    def hang(self, radio: str, since: float) -> Optional[Event]:
        for event in reversed(self.events["in"]):
            if event.before - READ_LAG_S - 2.0 <= since <= event.utc + 2.0 and event.before:
                if radio in event.hung:
                    return None
                event.hung.append(radio)
                return event
        return None


    def kept(self) -> list[dict[str, Any]]:
        return [event.as_dict() for group in KEEP for event in self.events[group] if event.at_most_s is not None]

    def restore(self, raw: Any) -> int:
        events = [event for event in map(Event.read, raw if isinstance(raw, list) else []) if event is not None]
        for event in sorted(events, key=lambda e: e.utc):
            if event.at_most_s is not None:
                self.events[event.group].append(event)
        return sum(len(kept) for kept in self.events.values())


    def measured(self, now: float) -> bool:
        return self._measured_at is not None and now - self._measured_at <= OLD_S

    def recent(self, group: str, now: float) -> list[Event]:
        return [event for event in self.events[group] if event.utc > now - PERIOD_S]

    def full(self, group: str, now: float) -> bool:
        return len(self.recent(group, now)) >= KEEP[group]

    def summary(self, now: float) -> dict[str, Any]:
        period = max(1.0, min(PERIOD_S, now - (now if self._started is None else self._started)))
        everything = _Totals()
        for totals in self._totals.values():
            everything.messages += totals.messages
            everything.seconds += totals.seconds
            everything.most_s = max(everything.most_s, totals.most_s)
            everything.twice += totals.twice
            everything.both += totals.both
            everything.got += totals.got
            for name in ("senders", "chances", "good"):
                getattr(everything, name).update(getattr(totals, name))
        senders = _merged(everything.senders).most_common(3)
        difference = self.difference()
        return {
            "period_s": round(period), "messages": everything.messages,
            "highest_dbm": max((t.highest for t in self._totals.values() if t.highest is not None), default=None),
            "time_pct": round(100.0 * everything.seconds / period, 2),
            "most_s": round(everything.most_s, 2), "response_s": self._response_s,
            "senders": [{"node": node, "messages": n} for node, n in senders],
            "heard_twice": everything.twice,
            "received": {radio: {"of": everything.chances[radio], "good": everything.good[radio]}
                         for radio in sorted(everything.chances)},
            "received_by_one": {"of": everything.both, "good": everything.got},
            "detector_minus_rssi_db": None if difference is None else round(difference, 1),
        }

    def status(self, now: float) -> dict[str, Any]:
        return {**self.summary(now), "events": {group: [event.as_dict() for event in list(self.events[group])[-count:]]
                                                for group, count in SHOWN.items()}}


def _merged(senders: collections.Counter) -> collections.Counter:
    out: collections.Counter = collections.Counter()
    for node in sorted(senders, key=len, reverse=True):
        longer = [known for known in out if known.startswith(node)]
        out[longer[0] if len(longer) == 1 else node] += senders[node]
    return out


CHART_TITLE = "Strong signals"
WIFI = ("Often it is the wifi of the Pi: through the antenna, or straight onto the board, where a filter in the antenna "
        "cable does not help.")
ABOUT = ("What comes in strongly, with levels as at the antenna connector. The radios measure the messages (counted since "
         "oeHoe started, for at most 24 hours). The controller of the RF board also measures what is no message (the "
         "last 24 hours, also from before a restart), with two level detectors. One is wide band: it also hears what is "
         f"far outside {BAND_MHZ}. The other is in band: it hears only what the radios can hear too. The receive "
         "attenuator is there for a strong signal that stays: the controller goes by the median level of each period of "
         "its response time. A message does not move it, because it is over sooner, and attenuating for it would cost "
         "weak messages. The controller hears every channel, the radios only their own: a message on another channel is a "
         "signal here. Not right before a message of about the same level: then it is most likely that node, which sends "
         "on two channels.")
ABOUT_EVENTS = ("Strong signals that became no message, newest first, with levels as at the antenna connector. In the "
                "channel: a radio saw it in its channel, so most likely a message that no radio of this board could "
                "receive. Not seen in the channel: another transmitter, or a message on another channel (a radio looks five "
                f"times a second, so it can miss a short one). Outside {BAND_MHZ}: the radios do not hear it. {WIFI} "
                "The time is right to about a second. The list is kept over a restart of oeHoe.")


def dbm(value: float, decimals: int = 1) -> str:
    return f"{value:.{decimals}f} dBm".replace("-", "−")


def seconds(value: float) -> str:
    return f"{value:.1f}".removesuffix(".0") + " s"


def chart(acts_from_dbm: Optional[int], half_s: Optional[float]) -> dict[str, Any]:
    lines = [{"y": WIDE_LIMIT_DBM, "label": f"The receiver is overloaded from {dbm(WIDE_LIMIT_DBM, 0)}"}]
    if acts_from_dbm is not None and half_s:
        lines.append({"y": acts_from_dbm, "label": f"The receive attenuator acts from {dbm(acts_from_dbm, 0)}, only on "
                                                   f"more than {seconds(half_s)}"})
    return {
        "title": CHART_TITLE, "unit": "dBm", "type": "points",
        "note": "A point is the highest level in that period, as the controller measures it while no radio of the board "
                "transmits (as at the antenna connector), and its kind says what it was. Messages: a radio received a "
                "frame at that moment, or right after it (a node that sends on two channels). "
                f"On {BAND_MHZ}, no message: a message that no radio could receive, or another transmitter. "
                f"Outside {BAND_MHZ}: the radios do not hear it. {WIFI} "
                "After a restart of oeHoe the messages begin anew; the other signals are kept. "
                f"The detectors see nothing below {dbm(RX_FLOOR_DBM)} on {BAND_MHZ} and {dbm(WIDE_FLOOR_DBM)} outside it.",
        "series": [{"key": MESSAGE, "label": "Messages", "one": "message"},
                   {"key": BAND, "label": f"On {BAND_MHZ}, no message", "one": "signal"},
                   {"key": OUTSIDE, "label": f"Outside {BAND_MHZ}", "one": "signal"}],
        "lines": lines, "from": -68, "to": -30}


def message_items(summary: dict[str, Any], rx_attenuation: str) -> list[dict[str, Any]]:
    n, label = summary["messages"], f"Strong messages ({dbm(STRONG_DBM, 0)} or more)"
    if not n:
        return [{"label": label, "value": f"none in {english.duration(summary['period_s'])}"}]
    note = f"up to {dbm(summary['highest_dbm'])}"
    if summary["senders"]:
        first = summary["senders"][0]
        share = 100.0 * first["messages"] / n
        note += f"; {'all' if share > 99.5 else f'{share:.0f} %'} from node {first['node']}"
    out = [{"label": label, "value": f"{n:,} in {english.duration(summary['period_s'])}", "note": note}]
    shares = {radio: 100.0 * got["good"] / got["of"] for radio, got in summary["received"].items() if got["of"]}
    if shares:
        each = ", ".join(f"radio {radio} {_share(share)}" for radio, share in shares.items())
        together, item = summary["received_by_one"], {"label": "Received without an error", "value": each}
        poor = False
        if together["of"]:
            share = 100.0 * together["good"] / together["of"]
            poor = together["of"] >= FEW and share < GOOD_PCT
            item.update(value=f"{_share(share)} by at least one radio", tone="warn" if poor else "good",
                        findings=says("strong_received", f"Only {_share(share)} of the strongest messages came in without an error on "
                                                         "at least one of the two radios, while nearly all should",
                                      "Look for a transmitter close to the antenna: it can disturb them.", check=RECEIVERS))
        why = ("too few: the strongest messages should come in" if poor
               else "a radio that is busy with an earlier message misses the one that comes over it"
               if min(shares.values()) < 99 else "")
        item["note"] = "; ".join(part for part in (each if together["of"] else "", why) if part) or None
        out.append(item)
    if summary["response_s"]:
        out.append({"label": "Time they fill", "note": rx_attenuation,
                    "value": f"{summary['time_pct']:.1f} %, at most {seconds(summary['most_s'])} of any "
                             f"{seconds(summary['response_s'])}"})
    return out


def signal_items(in_band: list[Event], outside: list[Event], now: float, measured: bool,
                 twice: int = 0) -> list[dict[str, Any]]:
    none = {"value": "none", "tone": "good"} if measured else {"value": "not measured now", "tone": "muted"}
    lately = now - LATELY_S
    out: list[dict[str, Any]] = [{"label": f"On {BAND_MHZ}, but no message", **none},
                                 {"label": f"Signals outside {BAND_MHZ}", **none}]
    if in_band:
        last, hung = in_band[-1], sorted({radio for event in in_band for radio in event.hung})
        places = collections.Counter(event.in_channel for event in in_band)
        note = "; ".join(part for part in (
            f"{_radios(hung)} began to hang at one" if hung else "",
            f"{places[True]} seen in the channel, {places[False]} not" if places[True] or places[False] else "",
            "the last one now" if last.at_most_s is None else f"the last one {_ago(now - last.utc)}") if part)
        just = sorted({radio for event in in_band if event.utc > lately for radio in event.hung})
        out[0].update(value=_how_many(in_band), tone="warn" if just else "", note=note, full=bool(hung), findings=says(
            "hang_at_signal", f"{_radios(just).capitalize()} began to hang at a strong signal in the last hour; oeHoe set it up again",
            "Look for a transmitter close to the antenna.", check=RECEIVERS))
    if twice:
        out[0]["about"] = (f"Not counted: {twice:,} right before a message of about the same level, most likely that node on "
                           "another channel.")
    if outside:
        below = WIDE_LIMIT_DBM - max(event.level_dbm for event in outside)
        loud = max((event.level_dbm for event in outside if event.utc > lately), default=None)
        near = loud is not None and WIDE_LIMIT_DBM - loud <= NEAR_DB
        out[1].update(value=_how_many(outside), tone="warn" if near else "", findings=says(
                          "outside_strong", f"A signal outside {BAND_MHZ} came in at {dbm(loud)} in the last hour; from "
                                            f"{dbm(WIDE_LIMIT_DBM, 0)} it overloads the receiver, and weak messages get lost",
                          "Move the antenna away from the Pi and from other transmitters, or use a network cable instead of wifi.")
                      if near else None,
                      note=f"{below:.0f} dB below the level that overloads the receiver" if below >= 0.5 else
                      "they overload the receiver: weak messages can get lost then",
                      about=f"The radios do not hear them. {WIFI}")
    return out


def detector_item(summary: dict[str, Any], rssi_note: Optional[str] = None) -> list[dict[str, Any]]:
    difference = summary["detector_minus_rssi_db"]
    if difference is None:
        return []
    more = "lower" if difference < 0 else "higher"
    return [{"label": "Detector against the radios", "value": f"{abs(difference):.1f} dB {more}",
             "note": "What the detector of the controller reads for a message, against its RSSI in the radios (the median of "
                     f"the last messages). The receive attenuator goes by the detector, so its levels are that much {more} "
                     "than an RSSI. "
                     + (f"The RSSI is {rssi_note}, so it is the detector that reads too {more[:-2]}."
                        if rssi_note else "Which of the two is right only a calibration can tell.")}]


def _how_many(events: list[Event]) -> str:
    return f"{len(events)}, up to {dbm(max(event.level_dbm for event in events))}"


def _share(share: float) -> str:
    return "100 %" if share >= 99.95 else f"{min(share, 99.9):.1f} %"


def _radios(letters: list[str]) -> str:
    return f"radio{'s' if len(letters) > 1 else ''} {' and '.join(letters)}"


def _ago(seconds_ago: float) -> str:
    s = max(0.0, seconds_ago)
    return f"{s // 60:.0f} min ago" if 600 <= s < 3600 else f"{english.duration(s)} ago"


def where(event: Event) -> str:
    if event.group == "out":
        return f"outside {BAND_MHZ}"
    return {True: "in the channel", False: f"on {BAND_MHZ}, not seen in the channel",
            None: f"on {BAND_MHZ}"}[event.in_channel]


def event_items(events: dict[str, collections.deque]) -> list[dict[str, Any]]:
    last = [event for group, count in SHOWN.items() for event in list(events[group])[-count:]]
    out = []
    for event in sorted(last, key=lambda e: e.utc, reverse=True):
        notes = [where(event), "still there" if event.at_most_s is None else f"at most {english.duration(event.at_most_s)}"]
        if event.perhaps:
            notes.append(PERHAPS[event.perhaps])
        if event.hung:
            notes.append(f"radio {' and '.join(event.hung)} began to hang then")
        out.append({"label": "", "at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(event.utc)),
                    "value": dbm(event.level_dbm), "note": ", ".join(notes), "full": True})
    return out


def log_line(event: Event) -> str:
    more = f"; {PERHAPS[event.perhaps]}" if event.perhaps else ""
    return (f"A strong signal that was no message: {event.level_dbm:.1f} dBm at the antenna, "
            f"{where(event)}, at most {event.at_most_s:g} s, seen at "
            f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(event.utc))}{more}")
