# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Part of the support for the oeHoe stack."""
from __future__ import annotations

import collections
import dataclasses
import time
from typing import Any, Collection, Iterable, Optional

from . import english

ANTENNA, TRANSMITTER, RECEIVERS, INTERFERENCE = "antenna", "transmitter", "receivers", "interference"
POWER, COOLING, CONTROLLERS = "power", "cooling", "controllers"
CHECKS = ((ANTENNA, "Antenna"), (TRANSMITTER, "Transmitter"), (RECEIVERS, "Receivers"), (INTERFERENCE, "Interference"),
          (POWER, "Power supply"), (COOLING, "Cooling"), (CONTROLLERS, "Controllers"))
NAMES = dict(CHECKS)

START_S = 60.0
STOPPED_S = 30.0
LASTS_S = 10.0
AGAIN_S = 600.0
KEEP = 20
RANK = {"warn": 1, "bad": 2}
WORDS = {"warn": "Attention", "bad": "Alarm"}
ABOUT = ("Everything that is orange or red on this tab counts here, and also what only shows when measurements are put side by side: "
         "the two radios, the power that goes out and its setting, how long nothing came in. Orange (attention): it still works, but "
         f"look at it. Red (alarm): something does not work, or can do damage. It counts once it lasts {LASTS_S:g} s.")


@dataclasses.dataclass(frozen=True)
class Finding:
    check: str
    key: str
    tone: str
    text: str
    todo: str = ""
    source: str = ""


def says(key: str, text: str, todo: str = "", **more: Any) -> dict[str, Any]:
    return {"key": key, "text": text, "todo": todo, **more}


def collect(groups: Iterable[dict[str, Any]], check_of: dict[str, str], source_of: dict[str, str]) -> list[Finding]:
    found = []
    for group in groups:
        for item in () if group.get("stale") else group.get("items") or []:
            said, tone = item.get("findings"), item.get("tone")
            if said is False or tone not in RANK:
                continue
            for one in ([{}] if not said else [said] if isinstance(said, dict) else said):
                found.append(Finding(one.get("check") or check_of[group["id"]],
                                     one.get("key") or f"{group['id']}: {item.get('label')}", one.get("tone") or tone,
                                     one.get("text") or _as_it_reads(item), one.get("todo") or "",
                                     one.get("source") or source_of.get(group["id"], "")))
    return found


def _as_it_reads(item: dict[str, Any]) -> str:
    value, unit, note = item.get("value"), item.get("unit"), item.get("note")
    said = "" if value is None else f": {value}{f' {unit}' if unit else ''}"
    return f"{item.get('label')}{said}{f'; {note}' if note else ''}"


def strip(groups: Iterable[dict[str, Any]]) -> None:
    for group in groups:
        group.pop("stale", None)
        for item in group.get("items") or []:
            item.pop("findings", None)


@dataclasses.dataclass
class Event:
    check: str
    key: str
    tone: str
    text: str
    todo: str
    since: float
    seen: float
    times: int = 1
    counts: bool = False
    logged: bool = False
    worst: str = ""
    told: str = ""
    source: str = ""
    lost: bool = False

    def now(self, finding: Finding) -> None:
        self.tone, self.text, self.todo, self.source = finding.tone, finding.text, finding.todo, finding.source
        self.lost = False
        if RANK.get(finding.tone, 0) >= RANK.get(self.worst, 0):
            self.worst, self.told = finding.tone, finding.text


class Health:
    def __init__(self) -> None:
        self.started: Optional[float] = None
        self._at: Optional[float] = None
        self._events: dict[tuple[str, str], Event] = {}
        self._there: tuple[Event, ...] = ()
        self._before: dict[tuple[str, str], Event] = {}
        self.log: collections.deque[Event] = collections.deque(maxlen=KEEP)
        self._rows: dict[str, dict[str, Any]] = {}

    def start(self, now: float) -> None:
        self.started = now

    def update(self, now: float, findings: Iterable[Finding], rows: dict[str, dict[str, Any]],
               silent: Collection[str] = ()) -> tuple[list[Event], list[Event]]:
        previous = self._at
        if previous is not None and now < previous:
            self._move(now - previous)
            previous = now
        elif self.started is None or self.started > now:
            self.started = now
        self._at, self._rows = now, rows
        worst: dict[tuple[str, str], Finding] = {}
        for finding in findings:
            place = (finding.check, finding.key)
            if place not in worst or RANK[finding.tone] > RANK[worst[place].tone]:
                worst[place] = finding
        opened, over = [], []
        for place, finding in worst.items():
            event = self._events.get(place)
            if event is None:
                event = self._events[place] = Event(finding.check, finding.key, finding.tone, finding.text, finding.todo, now, now)
            event.now(finding)
            event.seen = now
            if not event.counts and now - event.since >= LASTS_S and not self.starting(now):
                event.counts = True
                self._same_as_before(event)
                if not event.logged:
                    event.logged = True
                    opened.append(event)
        for place, event in list(self._events.items()):
            if place in worst:
                continue
            event.lost = event.source in silent and (event.lost or event.seen > previous - 0.001)
            if event.counts and now - event.seen < LASTS_S:
                continue
            del self._events[place]
            if event.counts:
                over.append(event)
        if self._before and not self.starting(now - LASTS_S):
            for event in self._before.values():
                event.lost = event.source in silent
                if not event.lost:
                    event.seen = max(event.since, self.started)
                over.append(event)
            self._before.clear()
        for event in sorted(over, key=lambda e: e.seen):
            self.log.append(event)
        self._there = tuple(sorted((e for e in self._events.values() if e.counts), key=lambda e: (-RANK[e.tone], e.since)))
        return opened, over

    def _move(self, seconds: float) -> None:
        self.started += seconds
        for event in self._events.values():
            event.since += seconds
            event.seen += seconds

    def _same_as_before(self, event: Event) -> None:
        old = self._before.pop((event.check, event.key), None)
        if old is None:
            old = next((e for e in reversed(self.log) if (e.check, e.key) == (event.check, event.key)), None)
            if old is None or not 0.0 <= event.since - old.seen <= AGAIN_S:
                return
            self.log.remove(old)
            event.times = old.times + (0 if old.lost else 1)
        else:
            event.times = old.times
        event.since, event.logged = old.since, True
        if RANK.get(old.worst, 0) > RANK.get(event.worst, 0):
            event.worst, event.told = old.worst, old.told

    def starting(self, now: float) -> bool:
        return self.started is None or now - self.started < START_S

    def stopped(self, now: float) -> bool:
        last = self.started if self._at is None else self._at
        return last is not None and now - last > STOPPED_S


    def there(self, check: Optional[str] = None) -> list[Event]:
        return [event for event in self._there if check in (None, event.check)]

    def verdict(self, now: float) -> str:
        if self.stopped(now):
            return "stopped"
        if self.starting(now):
            return "checking"
        found = self.there()
        if found:
            return found[0].tone
        return "muted" if self._rows and all(row.get("tone") == "muted" for row in self._rows.values()) else "good"

    def document(self, now: float) -> dict[str, Any]:
        verdict, found = self.verdict(now), self.there()
        unknown = verdict in ("checking", "stopped")
        since = max([now if self.started is None else self.started, *(e.seen for e in self.log)]) if verdict == "good" else (
            min(e.since for e in found if e.tone == verdict) if verdict in RANK else
            (self.started if self._at is None else self._at) if verdict == "stopped" else None)
        checks = []
        for check, name in CHECKS:
            row, mine = self._rows.get(check) or {}, [] if unknown else self.there(check)
            if verdict == "stopped":
                row = {**row, "value": None, "note": "not known now"}
            tone = mine[0].tone if mine else "muted" if unknown else row.get("tone") or "good"
            checks.append({"id": check, "label": name, "tone": tone, "value": row.get("value"),
                           "note": row.get("note"), **{k: row[k] for k in ("group", "tab") if row.get(k)},
                           "findings": [{"tone": e.tone, "text": e.text, "todo": e.todo, "since_utc": _utc(e.since),
                                         "times": e.times} for e in mine]})
        return {"tone": {"checking": "muted", "stopped": "warn"}.get(verdict, verdict), "text": self._text(verdict, found),
                "about": ABOUT, "detail": self._detail(now, verdict, found, checks),
                "since_utc": None if since is None else _utc(since), "checks": checks,
                "log": [{"check": NAMES.get(e.check, e.check), "tone": e.worst, "text": e.told, "from_utc": _utc(e.since),
                         "to_utc": _utc(e.seen), "times": e.times, **({"lost": True} if e.lost else {})}
                        for e in reversed(self.log)]}

    def _text(self, verdict: str, found: list[Event]) -> str:
        if verdict in WORDS:
            return f"{WORDS[verdict]}: {_names(e.check for e in found if e.tone == verdict)}"
        return {"checking": "Checking", "good": "All good", "stopped": f"{WORDS['warn']}: the checks of the stack stopped"}.get(
            verdict, "Nothing to measure")

    def _detail(self, now: float, verdict: str, found: list[Event], checks: list[dict[str, Any]]) -> str:
        if verdict == "checking":
            ago = max(0.0, now - (now if self.started is None else self.started))
            return f"oeHoe started {english.duration(ago)} ago; after a minute it says here how the stack is doing."
        if verdict == "stopped":
            return "An error in oeHoe: it no longer puts the values together. The log says why (tab Log)."
        also = _names(e.check for e in found if e.tone == "warn") if verdict == "bad" else ""
        grey = _names(c["id"] for c in checks if c["tone"] == "muted")
        return " ".join(part for part in (f"Also attention: {also}." if also else "",
                                          f"Not measured now: {grey}." if grey else "") if part)


    def kept(self) -> dict[str, Any]:
        return {"there": [_as_dict(e) for e in [*self._before.values(), *self.there()]], "log": [_as_dict(e) for e in self.log]}

    def restore(self, raw: Any) -> None:
        data = raw if isinstance(raw, dict) else {}
        for event in filter(None, map(_event, _list(data.get("log")))):
            self.log.append(event)
        for event in filter(None, map(_event, _list(data.get("there")))):
            self._before[(event.check, event.key)] = event


def _names(checks: Iterable[str]) -> str:
    these = set(checks)
    names = [name.lower() for check, name in CHECKS if check in these]
    return " and ".join(part for part in (", ".join(names[:-1]), names[-1] if names else "") if part)


def _utc(at: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _as_dict(event: Event) -> dict[str, Any]:
    return {"check": event.check, "key": event.key, "tone": event.worst, "text": event.told, "since": round(event.since, 1),
            "seen": round(event.seen, 1), "times": event.times, "source": event.source, "lost": event.lost}


def _event(raw: Any) -> Optional[Event]:
    if not isinstance(raw, dict) or not all(isinstance(raw.get(key), str) for key in ("check", "tone")):
        return None
    if raw["check"] not in NAMES or raw["tone"] not in RANK:
        return None
    times = [raw.get(key) for key in ("since", "seen")]
    if not all(isinstance(at, (int, float)) and not isinstance(at, bool) and 0 < at < 1e11 for at in times):
        return None
    count = raw.get("times")
    text = str(raw.get("text") or "")[:500]
    return Event(raw["check"], str(raw.get("key"))[:100], raw["tone"], text, "", float(times[0]), float(times[1]),
                 count if isinstance(count, int) and count > 0 else 1, counts=True, logged=True, worst=raw["tone"], told=text,
                 source=str(raw.get("source") or "")[:20], lost=raw.get("lost") is True)
