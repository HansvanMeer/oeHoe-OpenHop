# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""The nodes this board hears directly, by what a radio reads from the header of their frames: how far the frequency of
the node is from that of the radio, and its coding rate. OpenHop does not get these two, so it cannot show them.

- Which node transmitted a frame: ``last_sender`` in ``packet.py``. A path holds hashes of 1, 2 or 3 bytes, so one node
  comes with several; a shorter hash belongs to the longer one that begins with it, when there is only one such node.
- One frame does not tell which of the two is off, the node or this radio. The middle of many nodes does: each has a
  crystal of its own, some too high and some too low. So per receiver: the median of the last offsets of each node, and
  the median of those over the nodes (each node counts once, however often it transmits), with the range that holds the
  true middle with a chance of at least 90 % (from the order of the nodes alone: no assumption about their spread).
- A radio can have a correction of its frequency (``RxFrame.freq_correction_hz``). An offset is kept without it: the
  frequency of the node minus that of the radio without a correction. So a change of the correction does not make the
  frames before it useless, and that same middle over the nodes is the correction that puts the radio in the middle.

Only good frames count. Runs in the event loop of oeHoe; :meth:`Nodes.as_dict` is its part of the snapshot.
"""

from __future__ import annotations

import collections
import dataclasses
import math
import statistics
import time
from typing import Any, Callable, Optional

from ..backends.base import RxFrame
from .packet import last_sender

KEEP_OFFSETS = 50  # per node and receiver: the last ones
NODE_MIN_FRAMES = 5  # frames of a node at a receiver before its median counts
MIDDLE_MIN_NODES = 5  # nodes before a receiver has a middle
MIDDLE_CONFIDENCE = 0.90
FORGET_S = 24 * 3600.0  # a node not heard for this long is forgotten
KEEP_NODES = 500
SHOWN_NODES = 40  # in the snapshot: those heard most
TOLERANCE = 0.25  # of the bandwidth: so far beside its frequency an SX126x receives without loss (data sheet, FERR_L)


@dataclasses.dataclass
class _Heard:
    """One node at one receiver."""

    offsets: collections.deque = dataclasses.field(default_factory=lambda: collections.deque(maxlen=KEEP_OFFSETS))
    frames: int = 0

    @property
    def middle(self) -> Optional[float]:
        return statistics.median(self.offsets) if self.offsets else None


@dataclasses.dataclass
class _Node:
    heard: dict[str, _Heard] = dataclasses.field(default_factory=dict)
    coding_rate: Optional[int] = None  # of its last frame
    last_utc: float = 0.0

    @property
    def frames(self) -> int:
        """The most frames one receiver had of it: two receivers of one channel hear the same frames."""
        return max((h.frames for h in self.heard.values()), default=0)


@dataclasses.dataclass
class _Receiver:
    correction_hz: int = 0
    bandwidth: int = 0
    frames: int = 0
    offsets: int = 0  # frames that told the frequency of their sender: 0 for a radio that does not measure it
    coding_rates: collections.Counter = dataclasses.field(default_factory=collections.Counter)  # of all good frames

    @property
    def tolerance_hz(self) -> int:
        return round(self.bandwidth * TOLERANCE)


def middle_range(values: list[float], confidence: float = MIDDLE_CONFIDENCE) -> tuple[float, float]:
    """The range between two of the values in order, as far from both ends, that holds the median they come from with at
    least this chance (the smallest such range; the whole range when there are too few values for it)."""
    ordered = sorted(values)
    n = len(ordered)
    cut, outside = 0, 0.0
    while cut < (n - 1) // 2:
        outside += 2 * math.comb(n, cut) / 2 ** n
        if 1 - outside - 2 * math.comb(n, cut + 1) / 2 ** n < confidence:
            break
        cut += 1
    return ordered[cut], ordered[n - 1 - cut]


class Nodes:
    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._nodes: dict[str, _Node] = {}  # the longest hash known (hex) -> the node
        self._receivers: dict[str, _Receiver] = {}

    def take(self, frame: RxFrame) -> None:
        """One frame of one receiver (``frame.source``)."""
        if frame.header_error or not frame.crc_ok or (frame.coding_rate is None and frame.freq_offset_hz is None):
            return
        receiver = self._receivers.setdefault(frame.source, _Receiver())
        receiver.correction_hz, receiver.bandwidth = frame.freq_correction_hz, frame.bandwidth
        receiver.frames += 1
        receiver.offsets += frame.freq_offset_hz is not None
        if frame.coding_rate is not None:
            receiver.coding_rates[frame.coding_rate] += 1
        node = self._node(last_sender(frame.payload))
        if node is None:
            return
        node.last_utc = self._clock()
        if frame.coding_rate is not None:
            node.coding_rate = frame.coding_rate
        heard = node.heard.setdefault(frame.source, _Heard())
        heard.frames += 1
        if frame.freq_offset_hz is not None:
            heard.offsets.append(frame.freq_offset_hz + frame.freq_correction_hz)

    def set_correction(self, receiver: str, hz: int) -> None:
        """The correction of a radio changed: what is shown follows at once, not only from its next frame."""
        if receiver in self._receivers:
            self._receivers[receiver].correction_hz = int(hz)

    def key_of(self, key: Optional[str]) -> Optional[str]:
        """The name in the snapshot of the node this hash belongs to now (the longest hash known of it); None without a
        hash, when two nodes begin with it, or when no node is known by it. It changes nothing."""
        if key is None or key in self._nodes:
            return key
        longer = [k for k in self._nodes if k.startswith(key)]
        if longer:
            return longer[0] if len(longer) == 1 else None
        return max((k for k in self._nodes if key.startswith(k)), key=len, default=None)

    def _node(self, key: Optional[str]) -> Optional[_Node]:
        """The node of this hash, new when it is not known yet; None without a hash, or when two nodes begin with it."""
        if key is None:
            return None
        if key in self._nodes:
            return self._nodes[key]
        longer = [k for k in self._nodes if k.startswith(key)]
        if longer:
            return self._nodes[longer[0]] if len(longer) == 1 else None
        shorter = max((k for k in self._nodes if key.startswith(k)), key=len, default=None)
        node = self._nodes.pop(shorter) if shorter is not None else _Node()
        if len(self._nodes) >= KEEP_NODES:
            del self._nodes[min(self._nodes, key=lambda k: self._nodes[k].last_utc)]
        self._nodes[key] = node
        return node

    def _forget(self) -> None:
        horizon = self._clock() - FORGET_S
        for key in [k for k, node in self._nodes.items() if node.last_utc < horizon]:
            del self._nodes[key]

    # ------------------------------------------------------------------

    def middle(self, receiver: str) -> Optional[dict[str, Any]]:
        """The middle of the nodes at this receiver, without its correction: the correction that puts the receiver
        there (``hz``), the range it lies in (``low_hz``, ``high_hz``), the number of nodes, and how far beside its
        sender the receiver still receives without loss (``tolerance_hz``). None with fewer than MIDDLE_MIN_NODES nodes
        that have NODE_MIN_FRAMES offsets."""
        values = [h.middle for h in (node.heard.get(receiver) for node in self._nodes.values())
                  if h is not None and len(h.offsets) >= NODE_MIN_FRAMES]
        if len(values) < MIDDLE_MIN_NODES:
            return None
        low, high = middle_range(values)
        return {"hz": round(statistics.median(values)), "low_hz": round(low), "high_hz": round(high),
                "nodes": len(values), "tolerance_hz": self._receivers[receiver].tolerance_hz}

    def as_dict(self) -> dict[str, Any]:
        """For the snapshot. Every offset here is with the correction the radio has now: its node minus the radio."""
        self._forget()
        receivers = {}
        for name, receiver in self._receivers.items():
            correction = receiver.correction_hz
            middle = self.middle(name)
            receivers[name] = {
                "frames": receiver.frames,
                "offsets": receiver.offsets,
                "coding_rates": {str(rate): n for rate, n in sorted(receiver.coding_rates.items())},
                "correction_hz": correction,
                "tolerance_hz": receiver.tolerance_hz,
                "middle": None if middle is None else {
                    "offset_hz": middle["hz"] - correction, "low_hz": middle["low_hz"] - correction,
                    "high_hz": middle["high_hz"] - correction, "nodes": middle["nodes"]},
            }
        shown = sorted(self._nodes.items(), key=lambda item: (-item[1].frames, item[0]))[:SHOWN_NODES]
        nodes = [{
            "node": key,
            "frames": node.frames,
            "coding_rate": node.coding_rate,
            "last_utc": round(node.last_utc, 1),
            "heard": {name: {"frames": heard.frames,
                             "offset_hz": (None if heard.middle is None else
                                           round(heard.middle - self._receivers[name].correction_hz))}
                      for name, heard in sorted(node.heard.items())},
        } for key, node in shown]
        return {"receivers": receivers, "nodes": nodes, "count": len(self._nodes)}
