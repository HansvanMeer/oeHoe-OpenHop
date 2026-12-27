# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Two receivers on one channel: each transmission once to oeHoe.

A second receiver (the mirror) receives the channel of another one, and what only the mirror had goes on too. Which two
receivers those are, and how they are looked at, is up to the backend: a subclass of ``Copies`` says that.
"""

from __future__ import annotations

import collections
import dataclasses
import hashlib
import logging
import threading
import time
from typing import Any, Optional

from ..backends.base import HealthEvent, RxFrame
from .airtime import airtime_ms, symbol_time_ms

log = logging.getLogger("oehoe.copies")

WAIT_S = 0.25  # a frame of the second receiver waits this long for the same frame of the first
WINDOW_S = 2.0  # the frames of both are kept this long for a copy that comes late
MATCH_S = 0.2  # two frames with the same bytes are one transmission when they were read out within this long
HEARD = 20  # the last receptions of the first receiver, for what it was busy with
STREAK = 3  # this many frames in a row that only the second receiver reported: the first may be deaf
TOLD = 300  # the last frames of the first receiver with what is known of their copy, until they are asked for
REPORT_S = 60.0  # at most one line per this long about a frame that only the second receiver reported


@dataclasses.dataclass(eq=False)
class Copy:
    """A frame in a table of Copies: when its receiver read it out (monotonic) and its bytes; while a frame of the second
    receiver waits, also the frame and its timer; the frame of one of the first receiver too. For a frame of the second receiver also when it began, and whether the
    first receiver was busy with another one in that time."""
    at: float
    payload: bytes
    frame: Optional[RxFrame] = None
    timer: Any = None
    began: float = 0.0
    busy: bool = False
    counted: bool = False  # in the streak of Copies
    snr: Optional[float] = None  # of a frame of the first receiver


class Copies:
    """Each transmission once to oeHoe while a second receiver also receives the channel of the first. Two frames are one
    transmission when their bytes are the same and they were read out within MATCH_S of each other (another transmission
    with the same bytes comes at least its airtime later, and the pipeline drops the same bytes within its own window
    anyway). A frame of the first receiver goes on at once; the same frame of the second only when the first did not
    report it within WAIT_S (it missed it), with the RSSI as the first would read it, and a frame of the first that comes
    after it is dropped (late). This also holds after the mode or the channel changed, so that no transmission goes on
    twice. Frames of the second receiver with a CRC or header error are only counted by that receiver itself. Runs in the
    loop of oeHoe; the lock is for the counters, which the status reads."""

    # Without the bytes (an error) two frames are one when they are as long and were read out within this long.
    same_s = 0.02
    kind = "rx"  # the first word of the events: <kind>_mirror and <kind>_first_receiver_missed

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._first: collections.deque[Copy] = collections.deque()  # frames of the first receiver, not matched
        self._waiting: list[Copy] = []  # frames of the second receiver that wait for the same frame of the first
        self._given: collections.deque[Copy] = collections.deque()  # frames the second receiver gave to oeHoe
        self.both = 0  # transmissions that both receivers reported
        self.only_second = 0  # transmissions that only the second reported: the first missed them
        self.while_busy = 0  # ... of them, while the first was busy with another one
        self.only_first = 0  # transmissions that only the first reported: the second missed them
        self.late = 0  # transmissions the first reported after the wait (the second gave them)
        # transmissions in a row that only the second reported, without those while the first was busy
        self.streak = 0
        # the last receptions of the first receiver, also those with an error, and when each began (monotonic)
        self._heard: collections.deque[tuple[RxFrame, float]] = collections.deque(maxlen=HEARD)
        # frames of the first receiver since first_frames was asked last: whether the second had the transmission too
        self._told: collections.deque[tuple[RxFrame, bool]] = collections.deque(maxlen=TOLD)
        self._reported_at: Optional[float] = None
        self._unreported = 0

    # ------------------------------------------------------------ what the backend says

    def first_receiver(self) -> Optional[str]:
        """``RxFrame.source`` of the receiver whose channel the second one receives now; None when it receives none."""
        raise NotImplementedError

    def preamble(self) -> int:
        """Symbols of the preamble of that channel."""
        raise NotImplementedError

    def longest_frame_s(self) -> float:
        """The airtime of the longest frame on that channel; 0 when no second receiver runs."""
        raise NotImplementedError

    def first_busy(self) -> bool:
        """Whether the first receiver receives a frame right now, when the backend can see that."""
        return False

    def names(self) -> Optional[tuple[str, str]]:
        """The second and the first receiver, for a line in the log; None: no line."""
        raise NotImplementedError

    def first_state(self) -> str:
        """How the first receiver is doing, for that line."""
        raise NotImplementedError

    def as_first(self, frame: RxFrame) -> RxFrame:
        """A frame of the second receiver as the first would report it (its RSSI)."""
        raise NotImplementedError

    def second_missed(self, entry: Copy) -> None:
        """The first receiver had a frame that the second did not report. Called with the lock held, as second_had()."""

    def second_had(self) -> None:
        """The second receiver had a frame."""

    @property
    def loop(self) -> Any:
        """The loop of oeHoe while the backend runs, else None."""
        raise NotImplementedError

    @property
    def on_rx(self) -> Any:
        """Where a frame goes on to oeHoe, or None."""
        raise NotImplementedError

    @property
    def on_second_rx(self) -> Any:
        """Where every frame of the second receiver goes too, for what is counted per receiver, or None."""
        raise NotImplementedError

    def event(self, event: HealthEvent) -> None:
        raise NotImplementedError

    # ------------------------------------------------------------ the frames

    @staticmethod
    def _find(table, frame: RxFrame) -> Optional[Copy]:
        """The entry of the same transmission as ``frame`` in ``table``, or None."""
        for entry in table:
            if entry.payload == frame.payload and abs(entry.at - frame.received_at) <= MATCH_S:
                return entry
        return None

    def _began(self, frame: RxFrame) -> float:
        """When the transmission of a frame began (monotonic), with the preamble of its channel; a header error comes at the
        end of the header."""
        preamble = self.preamble()
        if frame.header_error:
            ms = (preamble + 4.25 + 8) * symbol_time_ms(frame.spreading_factor, frame.bandwidth)
        else:
            ms = airtime_ms(len(frame.payload), frame.spreading_factor, frame.bandwidth, frame.coding_rate or 5, preamble)
        return frame.received_at - ms / 1000.0

    def _another(self, entry: Copy, frame: RxFrame, began: float) -> bool:
        """Whether ``frame`` of the first receiver was on the air together with the frame of the second in ``entry``, and
        is another transmission: not that same one with an error."""
        if began >= entry.at or frame.received_at <= entry.began:
            return False
        if frame.header_error:
            return abs(began - entry.began) > self.same_s
        return len(frame.payload) != len(entry.payload) or abs(frame.received_at - entry.at) > self.same_s

    def _note(self, frame: RxFrame) -> None:
        """A reception of the first receiver ended, also one with an error: what the second had alone in that time, came
        while the first was busy with another one."""
        began = self._began(frame)
        self._heard.append((frame, began))
        for entry in self._given:
            if not entry.busy and self._another(entry, frame, began):
                self.streak = max(0, self.streak - entry.counted)
                entry.busy, entry.counted = True, False
                self.while_busy += 1

    def take(self, frame: RxFrame, second: bool) -> None:
        """A frame of a receiver (``second``: of the second one), in the loop of oeHoe."""
        on_rx = self.on_rx
        if on_rx is None:
            return
        if second:
            self._second(frame)
        elif not self._had(frame):
            on_rx(frame)

    def _had(self, frame: RxFrame) -> bool:
        """A frame of another receiver than the second: True when oeHoe has it already, from the second one; else it goes on
        (and is kept a while for the copy of the second)."""
        listening = frame.source == self.first_receiver()
        with self._lock:
            self._prune(time.monotonic())
            if listening:
                self._note(frame)
            if not frame.crc_ok or frame.header_error:
                return False
            if not listening and not self._waiting and not self._given:
                return False
            waiting = self._find(self._waiting, frame)
            if waiting is not None:  # the second receiver had it first: this frame goes on, its copy not
                self._waiting.remove(waiting)
                waiting.timer.cancel()
                self.both += 1
                self.streak = 0
                self._told.append((frame, True))
            else:
                given = self._find(self._given, frame)
                if given is not None:  # later than the wait: oeHoe has the copy of the second receiver
                    self._given.remove(given)
                    self.only_second -= 1
                    self.while_busy -= given.busy
                    self.both += 1
                    self.late += 1
                    self.streak = 0
                    return True
                if listening:
                    self._first.append(Copy(frame.received_at, bytes(frame.payload), frame, snr=frame.snr))
                    self.streak = 0
        if waiting is not None:
            self._tell(waiting.frame, True)
        return False

    def _second(self, frame: RxFrame) -> None:
        loop = self.loop
        if loop is None:
            return
        frame = self.as_first(frame)  # now: the channel can change while it waits
        if not frame.crc_ok or frame.header_error:
            self._tell(frame, None)  # counted by the second receiver itself, never on the channel
            return
        with self._lock:
            self._prune(time.monotonic())
            self.second_had()  # after what it missed before this frame
            first = self._find(self._first, frame)
            if first is not None:  # the first receiver had it: oeHoe has it
                self._first.remove(first)
                self.both += 1
                self._told.append((first.frame, True))
            elif self._find(self._waiting, frame) is not None or self._find(self._given, frame) is not None:
                return  # the same frame twice from the second receiver
            else:
                entry = Copy(frame.received_at, bytes(frame.payload), frame, began=self._began(frame))
                entry.timer = loop.call_later(WAIT_S, self._give, entry)
                self._waiting.append(entry)
        if first is not None:
            self._tell(frame, True)

    def _tell(self, frame: RxFrame, other: Optional[bool]) -> None:
        """Every frame of the second receiver (as_first), for the frame log (``on_second_rx``); ``other``: whether the first
        reported the same transmission in time."""
        on_second = self.on_second_rx
        if on_second is None:
            return
        try:
            on_second(frame, other)
        except Exception:  # a log may never stop the reception
            log.exception("A frame of the second receiver could not be logged")

    def _give(self, entry: Copy) -> None:
        with self._lock:
            if entry not in self._waiting:  # the first receiver reported it after all, or oeHoe stops
                return
            self._waiting.remove(entry)
            frame, entry.frame, entry.timer = entry.frame, None, None
            self._given.append(entry)
            self.only_second += 1
            entry.busy = any(self._another(entry, heard, began) for heard, began in self._heard)
            self.while_busy += entry.busy
            # A receiver that is busy with another frame, also one that comes in now and ends later (_note), misses this one
            # without being deaf.
            busy = entry.busy or self.first_busy()
            entry.counted = not busy
            self.streak += entry.counted
            streak = self.streak if entry.counted else 0
        self._tell(frame, False)
        on_rx = self.on_rx
        if on_rx is not None:
            on_rx(frame)
        try:
            self._report(frame, streak, busy)
        except Exception:  # a line in the log may never stop the reception
            log.exception("The report of a frame of the second receiver failed")

    def _prune(self, now: float) -> None:
        """Forget what is older than WINDOW_S: a frame of the first receiver without its copy counts as one that the second
        missed. A frame of the second stays for the time of the longest frame too: until then the first can be busy with
        another one that began before it."""
        horizon = now - WINDOW_S
        while self._first and self._first[0].at < horizon:
            entry = self._first.popleft()
            self.only_first += 1
            self._told.append((entry.frame, False))
            self.second_missed(entry)
        longest = self.longest_frame_s()
        if longest:
            horizon = min(horizon, now - longest)
        while self._given and self._given[0].at < horizon:
            self._given.popleft()

    def _report(self, frame: RxFrame, streak: int, busy: bool) -> None:
        names = self.names()
        if names is None:
            return
        second, first = names
        state = self.first_state()
        if streak == STREAK:
            self.event(HealthEvent(
                f"{self.kind}_first_receiver_missed", "warning",
                f"{first} missed {streak} frames in a row that {second} received as its mirror, and was not "
                f"busy with another one: {first} may be deaf; {state}"))
        now = time.monotonic()
        if self._reported_at is not None and now - self._reported_at < REPORT_S:
            self._unreported += 1
            return
        more = f" ({self._unreported} more since the last line)" if self._unreported else ""
        self._reported_at, self._unreported = now, 0
        snr = "" if frame.snr is None else f", SNR {frame.snr:.2f} dB"
        self.event(HealthEvent(
            f"{self.kind}_mirror", "info",
            f"{second} (mirror) received a frame that {first} did not report within {WAIT_S:g} s"
            f"{', busy with another one' if busy else ''}{more}: {len(frame.payload)} bytes, "
            f"RSSI {frame.rssi:.1f} dBm at {first}{snr}, hash "
            f"{hashlib.sha256(frame.payload).hexdigest()[:16]}; {state}",
            routine=True))  # this is how a mirror should work: the counters of the channel say how often

    # ------------------------------------------------------------ the counters

    def counters(self) -> dict[str, int]:
        """The counters as they are now; reading them changes nothing."""
        with self._lock:
            horizon = time.monotonic() - WINDOW_S
            missed = sum(1 for entry in self._first if entry.at < horizon)
            return {"both": self.both, "only_second": self.only_second, "while_busy": self.while_busy,
                    "only_first": self.only_first + missed, "late": self.late, "streak": self.streak}

    def first_frames(self) -> list[tuple[RxFrame, bool]]:
        """The frames of the first receiver of which it became known, since the last time this was asked, whether the second
        receiver had the same transmission too: at once when it had, WINDOW_S after the frame when it had not."""
        with self._lock:
            self._prune(time.monotonic())
            told = list(self._told)
            self._told.clear()
        return told

    def stop(self) -> None:
        with self._lock:
            for entry in self._waiting:
                entry.timer.cancel()
            self._waiting.clear()
