# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""The last frames and transmissions with their moment, for the live strip on the plugin page.

The page reads the state every few seconds. The counters there tell how much happened since the last look, not when.
This keeps what the page needs to show each frame at its own moment: when it ended, how long it was on the air, on
which channel and from which of its receivers, its RSSI and SNR, its length, and the node that sent it when the frame
says so. Never its bytes.

- One entry per frame of each receiver: a transmission that both receivers of a channel heard gives two, one of each,
  and each says whether the other receiver had it too. For one of the second receiver that is known when it is noted (as
  in the lines ``frame2`` of the frame log); for one of the first it is filled in when it is known, up to about two
  seconds after the frame (``copy_of``), so the page looks at ``other`` again in an entry it has already.
- One entry per packet that went out, at the moment the radio was done with it. A packet that is only assumed sent
  (the radio did not say so) has none: when it went out is not known.
- Each entry has a number that counts up, so the page knows which ones it has already. ``since_ms`` is the moment this
  list began: another value tells the page to begin again too. The list begins when oeHoe starts, and again when the
  clock of the computer is set back (a Pi gets the time from the network after it started): the moments from before
  that say nothing any more. A frame that was timed before the clock was set and is noted after it is left out.
- At most ``KEEP`` entries, none older than ``KEEP_S``: enough to fill the strip of a page that opens, and small enough
  to write every few seconds (about 60 bytes an entry). ``second`` is 0 or 1, ``other`` 1, 0 or None (not known).
- Beside the entries, ``noise``: the noise floor of each receiver of each channel over the same time, one value per
  ``NOISE_EVERY_S`` at most, for the scale of the noise floor under the strip.

Runs in the event loop of oeHoe; :meth:`Recent.as_dict` is its part of the snapshot.
"""

from __future__ import annotations

import collections
import time
from typing import Any, Callable, Iterable, Optional

from ..backends.base import ChannelSpec, RxFrame
from .airtime import airtime_ms
from .packet import last_sender

KEEP = 300
KEEP_S = 120.0
NOISE_EVERY_S = 4.0  # a little under the time between two looks of the plugin, so each of its looks gives one
CLOCK_BACK_S = 2.0  # the clock lost this much against the steady one between two looks: it was set back
AHEAD_S = 5.0  # a moment this far after the clock of now was timed before the clock was set back (the page: AHEAD_MS)

# The kinds, as the page gets them.
FRAME = "frame"  # received, CRC good
CRC_ERROR = "crc"
HEADER_ERROR = "header"
SENT = "sent"

# The order of the values of an entry in the snapshot (FIELDS goes along, so a reader does not have to know it).
FIELDS = ("seq", "t_ms", "kind", "channel", "second", "other", "rssi_dbm", "snr_db", "bytes", "airtime_ms", "node")

NOISE_FIELDS = ("t_ms", "channel", "second", "dbm")


def _rounded(value: Optional[float], decimals: int) -> Optional[float]:
    return None if value is None else round(float(value), decimals)


class Recent:
    def __init__(self, clock: Callable[[], float] = time.time, keep: int = KEEP, keep_s: float = KEEP_S,
                 steady: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._steady = steady  # a clock that only runs: setting the time of the computer does not move it
        self._keep_s = keep_s
        self._entries: collections.deque = collections.deque(maxlen=keep)
        self._noise: collections.deque = collections.deque()
        self._noise_at: Optional[float] = None  # by the steady clock
        self._seq = 0
        self._since_ms = int(round(clock() * 1000))
        self._ahead = clock() - steady()

    def _watch_clock(self) -> None:
        """Was the clock of the computer set back since the last look? Then the list begins again, with a new
        ``since_ms``: the moments in it lie after now, and the page would show them at the wrong place for minutes.

        Seen in the clock itself, against the steady one, not in the entries: a frame that comes in after the clock was
        set would hide it there. A clock that is set forward needs nothing: what is too old goes by itself."""
        ahead = self._clock() - self._steady()
        if ahead < self._ahead - CLOCK_BACK_S:
            self._entries.clear()
            self._noise.clear()
            self._since_ms = int(round(self._clock() * 1000))
        self._ahead = ahead

    def _add(self, t: float, kind: str, channel: str, second: bool, other: Optional[bool], rssi: Optional[float],
             snr: Optional[float], length: Optional[int], airtime: Optional[float], node: Optional[str]) -> None:
        self._watch_clock()
        if t > self._clock() + AHEAD_S:
            # Timed before the clock was set back, and noted after it: its moment lies after now. The page could not
            # place it, and at the head of the list it would keep the entries behind it from going when they are old.
            return
        self._seq += 1
        self._entries.append((self._seq, int(round(t * 1000)), kind, channel, int(second),
                              None if other is None else int(other), _rounded(rssi, 1), _rounded(snr, 2), length,
                              _rounded(airtime, 1), node))

    def frame(self, frame: RxFrame, channel: ChannelSpec, rssi_offset_db: float = 0.0, *, second: bool = False,
              other: Optional[bool] = None) -> Optional[float]:
        """One frame of one receiver of this channel: a good one, one with a CRC error or a header that failed its check.

        ``second``: it is of the second receiver of the channel; ``other``: whether the first receiver reported the same
        transmission (None: not known; for a frame of the first one it comes later, copy_of). The RSSI gets the correction of the channel, as everywhere else.
        Returns how long it was on the air in ms (None: not known, its header was not valid)."""
        p = channel.params
        header_error = frame.header_error
        length = None if header_error else len(frame.payload)
        airtime = None if header_error else airtime_ms(length, p.spreading_factor, p.bandwidth,
                                                       frame.coding_rate or p.coding_rate, p.preamble_length)
        good = frame.crc_ok and not header_error
        self._add(frame.received_utc, HEADER_ERROR if header_error else FRAME if frame.crc_ok else CRC_ERROR, channel.id,
                  second, other if second else None, frame.rssi + rssi_offset_db, frame.snr, length, airtime,
                  last_sender(frame.payload) if good else None)
        return airtime

    def copy_of(self, channel: ChannelSpec, frame: RxFrame, other: bool) -> None:
        """Now it is known whether the second receiver of this channel had this good frame of the first one too."""
        t = int(round(frame.received_utc * 1000))
        for i in range(len(self._entries) - 1, -1, -1):
            e = self._entries[i]
            if e[1] == t and e[2] == FRAME and e[3] == channel.id and not e[4]:
                self._entries[i] = (*e[:5], int(other), *e[6:])
                return

    def sent(self, channel: ChannelSpec, airtime: float) -> None:
        """One packet that went out on this channel; called when the radio is done with it."""
        self._add(self._clock(), SENT, channel.id, False, None, None, None, None, airtime, None)

    def noise(self, floors: Iterable[tuple[str, bool, Optional[float]]]) -> None:
        """The noise floor of each receiver now, as (channel, second receiver?, dBm at the antenna connector); None is
        left out. Called at each look at the state, by whoever looks: a look too soon after the last one adds nothing."""
        steady = self._steady()
        if self._noise_at is not None and steady - self._noise_at < NOISE_EVERY_S:
            return
        self._watch_clock()
        t = int(round(self._clock() * 1000))
        values = [(t, channel, int(second), _rounded(dbm, 1)) for channel, second, dbm in floors if dbm is not None]
        self._noise_at = steady
        self._noise.extend(values)

    def as_dict(self) -> dict[str, Any]:
        self._watch_clock()
        now = self._clock()
        horizon = int((now - self._keep_s) * 1000)
        while self._entries and self._entries[0][1] < horizon:
            self._entries.popleft()
        while self._noise and self._noise[0][0] < horizon:
            self._noise.popleft()
        # How far back the list goes: all of keep_s, or to its oldest entry when it is full (very busy air).
        full = len(self._entries) == self._entries.maxlen
        covers = min(self._keep_s, max(0.0, now - self._entries[0][1] / 1000)) if full else self._keep_s
        return {
            "now_ms": int(round(now * 1000)),  # the clock of this computer now: the page puts the moments next to it
            "since_ms": self._since_ms,
            "keep_s": self._keep_s,
            "covers_s": round(covers, 1),
            "fields": list(FIELDS),
            "entries": [list(entry) for entry in self._entries],
            "noise_fields": list(NOISE_FIELDS),
            "noise": [list(value) for value in self._noise],
        }
