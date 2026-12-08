# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""The TX scheduler: one transmitter for all channels.

Behaviour:

- one queue per channel (``queue_size``, 15 slots by default) with a separate
  lane for ACKs and CAD requests that is drained first. Both lanes share the
  slots. On overflow the oldest bulk job goes; an ACK may also push out the
  oldest ACK or CAD, a bulk job never does (it is refused then). A CAD request
  that finds the queue full pushes out nothing: it is answered busy at once
  (``busy_own_tx``, counted in ``cad_late``). Each packet that goes or is
  refused gets its answer at once and counts in ``dropped_overflow``;
- one transmission at a time, channel by channel, with a rotating start
  index so no channel starves;
- a TTL per job, and at most two retries after ``dropped``;
- no random delay and no CAD of its own: OpenHop asks for a CAD
  (``CAD_REQUEST``) and does the waiting when the channel is busy.
  A CAD request goes through the same queue, ahead of the waiting packets.
  After a clear CAD the channel is held for ``cad_hold_s`` for the packet
  that follows, so no other job gets in between.

Further:

- a job can cover several channels at once (a channel group). The addon then
  transmits on all channels of the group one after the other, the origin
  channel first, and only then reports the job as done;
- no duty cycle and no power limit of its own: OpenHop keeps the duty cycle
  and the TX power is the user's responsibility;
- a deadline per job, so OpenHop gets an answer within its 10 s.
"""

from __future__ import annotations

import asyncio
import collections
import dataclasses
import logging
import time
from typing import Callable, Optional

from ..backends.base import (
    TX_BLOCKED,
    TX_DROPPED,
    TX_ERROR,
    TX_SENT,
    CadOutcome,
    CadParams,
    ChannelSpec,
    RadioBackend,
    TxResult,
)
from .config import TxSettings
from .packet import is_priority

log = logging.getLogger("oehoe.tx")


CAD_FAILED_REASONS = frozenset({"cad_timeout", "cad_error", "scan_error", "no_answer"})

@dataclasses.dataclass
class TxOutcome:
    """Outcome of one job, possibly over several channels."""

    status: str  # TX_SENT when at least one channel was transmitted
    airtime_ms: float = 0.0
    per_channel: list[tuple[str, TxResult]] = dataclasses.field(default_factory=list)
    error: Optional[str] = None

    @property
    def ok(self) -> bool:
        return self.status == TX_SENT


@dataclasses.dataclass
class _Job:
    targets: list[ChannelSpec]
    payload: bytes
    future: asyncio.Future
    enqueued_at: float
    expires_at: float  # TTL
    deadline: float  # latest time to still start (answer to OpenHop)
    priority: bool
    seq: int
    kind: str = "tx"  # "tx" or "cad"
    cad_params: Optional[CadParams] = None


@dataclasses.dataclass
class ChannelStats:
    enqueued: int = 0
    sent: int = 0
    priority_sent: int = 0
    dropped_ttl: int = 0
    dropped_overflow: int = 0
    dropped_deadline: int = 0
    dropped_hw: int = 0
    retries: int = 0
    blocked_lbt: int = 0
    errors: int = 0
    # CAD at OpenHop's request
    cad_requests: int = 0
    cad_clear: int = 0
    cad_busy: int = 0
    cad_failed: int = 0  # CAD did not finish (time-out, error, no answer): no statement about the channel
    cad_skipped: int = 0  # no CAD on this channel or hardware: answered as clear
    cad_late: int = 0  # our own transmitter was busy (no start within cad_deadline_s, or a full queue): answered as busy
    airtime_ms_total: float = 0.0
    last_tx_at: Optional[float] = None
    last_cad_at: Optional[float] = None  # the last CAD that ran on the hardware and finished (clear or busy)

    def as_dict(self) -> dict:
        return dataclasses.asdict(self)


class _ChannelQueue:
    def __init__(self, size: int) -> None:
        self.size = size
        self.bulk: collections.deque[_Job] = collections.deque()
        self.priority: collections.deque[_Job] = collections.deque()

    def __len__(self) -> int:
        return len(self.bulk) + len(self.priority)

    def pop(self) -> Optional[_Job]:
        if self.priority:
            return self.priority.popleft()
        if self.bulk:
            return self.bulk.popleft()
        return None


class TxScheduler:
    """Schedules all transmissions; there is always at most one in flight."""

    def __init__(
        self,
        backend: RadioBackend,
        channels: list[ChannelSpec],
        settings: TxSettings = TxSettings(),
        on_transmit: Optional[Callable[[ChannelSpec, bytes], None]] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.backend = backend
        self.settings = settings
        self._on_transmit = on_transmit
        self._clock = clock
        self._channels = {ch.id: ch for ch in channels}
        self._order = [ch.id for ch in channels]
        self._queues = {ch.id: _ChannelQueue(settings.queue_size) for ch in channels}
        self.stats = {ch.id: ChannelStats() for ch in channels}
        self._round_index = 0
        self._seq = 0
        self._hold: Optional[tuple[str, float]] = None  # (channel, until): held after a clear CAD
        self._wake = asyncio.Event()
        self._task: Optional[asyncio.Task] = None
        self._running = False
        self.in_flight: Optional[str] = None  # channel transmitting right now

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._loop(), name="oehoe-tx-planner")

    async def stop(self) -> None:
        self._running = False
        self._wake.set()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        for q in self._queues.values():
            while True:
                job = q.pop()
                if job is None:
                    break
                self._finish(job, self._failed(job, "stopped"))

    def update_channels(self, channels: list[ChannelSpec]) -> None:
        """New channel settings (for example TX power); the queues are kept."""
        for ch in channels:
            if ch.id in self._channels:
                self._channels[ch.id] = ch

    def last_tx_or_cad_at(self) -> Optional[float]:
        """Wall time of the last transmission or finished hardware CAD, on any channel."""
        times = [t for st in self.stats.values() for t in (st.last_tx_at, st.last_cad_at) if t]
        return max(times) if times else None

    def pending(self, channel_id: Optional[str] = None) -> int:
        if channel_id is not None:
            return len(self._queues[channel_id])
        return sum(len(q) for q in self._queues.values())

    # ------------------------------------------------------------------
    # Jobs
    # ------------------------------------------------------------------

    def submit(
        self,
        channel_ids: list[str],
        payload: bytes,
        *,
        deadline_s: Optional[float] = None,
    ) -> asyncio.Future:
        """Queue a job; returns a future with a TxOutcome.

        ``channel_ids`` in transmit order: the first channel (for a channel
        group the origin channel) goes first. The job goes into the queue of
        that first channel.
        """
        loop = asyncio.get_running_loop()
        future: asyncio.Future = loop.create_future()
        targets = []
        for cid in channel_ids:
            ch = self._channels.get(cid)
            if ch is None:
                future.set_result(TxOutcome(TX_ERROR, error=f"unknown channel {cid}"))
                return future
            if ch.tx_enabled:
                targets.append(ch)
        if not targets:
            future.set_result(TxOutcome(TX_ERROR, error="no channel allows transmitting"))
            return future
        now = self._clock()
        self._seq += 1
        job = _Job(
            targets=targets,
            payload=bytes(payload),
            future=future,
            enqueued_at=now,
            expires_at=now + self.settings.ttl_s,
            deadline=now + (self.settings.deadline_s if deadline_s is None else deadline_s),
            priority=is_priority(payload),
            seq=self._seq,
        )
        head = targets[0].id
        if not self._admit(head, job):
            return future
        self.stats[head].enqueued += 1
        if self._on_transmit:
            # Remember right away: our own transmission can come back while
            # another channel of the group is still transmitting.
            for ch in targets:
                self._on_transmit(ch, job.payload)
        self._wake.set()
        return future

    def submit_cad(self, channel_id: str, params: Optional[CadParams] = None) -> asyncio.Future:
        """Queue a CAD on this channel; returns a future with a CadOutcome.

        The CAD goes into the priority lane of the channel: OpenHop waits for
        the answer at most 1 s, and sends its packet right after a clear CAD.
        With the queue of the channel full it is answered busy at once (``_admit``).
        """
        loop = asyncio.get_running_loop()
        future: asyncio.Future = loop.create_future()
        ch = self._channels.get(channel_id)
        if ch is None:
            future.set_result(CadOutcome(enabled=False, reason="unknown_channel"))
            return future
        now = self._clock()
        self._seq += 1
        job = _Job(
            targets=[ch],
            payload=b"",
            future=future,
            enqueued_at=now,
            expires_at=now + self.settings.cad_deadline_s,
            deadline=now + self.settings.cad_deadline_s,
            priority=True,
            seq=self._seq,
            kind="cad",
            cad_params=params,
        )
        self.stats[ch.id].cad_requests += 1
        if self._admit(ch.id, job):
            self._wake.set()
        return future

    def _admit(self, head: str, job: _Job) -> bool:
        """Put a job in the queue of its channel; False when it was refused (and answered).

        All lanes of a channel share ``queue_size`` slots. When they are full a
        CAD request is answered busy at once and pushes out nothing: our own
        transmitter is busy, and a CAD is only a question that may not even be
        followed by a packet. Otherwise the oldest bulk job goes; without one an
        ACK pushes out the oldest ACK or CAD, and a bulk job is refused.
        """
        queue = self._queues[head]
        if len(queue) >= queue.size:
            if job.kind == "cad":
                self._overflow(head, job, "answering a CAD request busy")
                return False
            if queue.bulk:
                self._overflow(head, queue.bulk.popleft(), "dropping the oldest job")
            elif job.priority:
                self._overflow(head, queue.priority.popleft(), "dropping the oldest ACK or CAD")
            else:
                self._overflow(head, job, "refusing a new job: the queue holds only ACKs and CADs")
                return False
        (queue.priority if job.priority else queue.bulk).append(job)
        return True

    def _overflow(self, head: str, job: _Job, what: str) -> None:
        """Answer a job that does not fit right away, and count it.

        A CAD is answered busy, as when our transmitter is busy for too long
        (``busy_own_tx``, counted in ``cad_late``): OpenHop then waits and asks
        again. Only a packet counts in ``dropped_overflow``.
        """
        size = self._queues[head].size
        if job.kind == "cad":
            self.stats[head].cad_late += 1
            log.info("TX queue of channel %s is full (%d); %s", head, size, what)
            self._finish(job, CadOutcome(enabled=True, detected=True, reason="busy_own_tx"))
        else:
            self.stats[head].dropped_overflow += 1
            log.warning("TX queue of channel %s is full (%d); %s", head, size, what)
            self._finish(job, TxOutcome(TX_DROPPED, error="queue full"))

    # ------------------------------------------------------------------
    # The loop
    # ------------------------------------------------------------------

    def _hold_remaining(self) -> float:
        """Seconds the channel is still held after a clear CAD (0 when not held)."""
        if self._hold is None:
            return 0.0
        remaining = self._hold[1] - self._clock()
        if remaining <= 0:
            self._hold = None
            return 0.0
        return remaining

    def _next_job(self) -> Optional[tuple[str, _Job]]:
        if self._hold_remaining() > 0:
            # Only the held channel: its packet comes right after the clear CAD.
            held = self._hold[0]
            job = self._queues[held].pop()
            if job is not None:
                return held, job
            return None
        n = len(self._order)
        for i in range(n):
            idx = (self._round_index + i) % n
            cid = self._order[idx]
            job = self._queues[cid].pop()
            if job is not None:
                self._round_index = (idx + 1) % n
                return cid, job
        return None

    async def _loop(self) -> None:
        while self._running:
            picked = self._next_job()
            if picked is None:
                self._wake.clear()
                hold = self._hold_remaining()
                if hold > 0:
                    # Wait for the packet of the held channel, at most until the hold ends.
                    try:
                        await asyncio.wait_for(self._wake.wait(), hold)
                    except asyncio.TimeoutError:
                        pass
                elif self.pending() == 0:
                    await self._wake.wait()
                continue
            _, job = picked
            if job.kind == "tx" and self._hold is not None and self._hold[0] == job.targets[0].id:
                self._hold = None  # the packet after the clear CAD
            try:
                outcome = await (self._run_cad(job) if job.kind == "cad" else self._run_job(job))
            except asyncio.CancelledError:
                self._finish(job, self._failed(job, "stopped"))
                raise
            except Exception as exc:  # the loop must never stop
                log.exception("Error in the TX scheduler")
                outcome = self._failed(job, str(exc))
            self._finish(job, outcome)

    @staticmethod
    def _failed(job: _Job, error: str):
        if job.kind == "cad":
            return CadOutcome(enabled=True, reason="cad_error")
        return TxOutcome(TX_ERROR, error=error)

    async def _run_cad(self, job: _Job) -> CadOutcome:
        ch = job.targets[0]
        stats = self.stats[ch.id]
        if self._clock() > job.deadline:
            # Our own transmitter was busy all this time; OpenHop gives up after 1 s.
            stats.cad_late += 1
            log.info("CAD on channel %s answered busy: our transmitter was busy for %.1f s",
                     ch.id, self._clock() - job.enqueued_at)
            return CadOutcome(enabled=True, detected=True, reason="busy_own_tx")
        outcome = await self.backend.cad(ch, job.cad_params)
        if outcome.enabled and outcome.reason in ("clear", "busy"):
            stats.last_cad_at = time.time()
        if not outcome.enabled:
            stats.cad_skipped += 1
        elif outcome.reason in CAD_FAILED_REASONS or not outcome.finished:
            stats.cad_failed += 1
        elif outcome.detected:
            stats.cad_busy += 1
        else:
            stats.cad_clear += 1
            self._hold = (ch.id, self._clock() + self.settings.cad_hold_s)
        return outcome

    async def _run_job(self, job: _Job) -> TxOutcome:
        results: list[tuple[str, TxResult]] = []
        total_airtime = 0.0
        for ch in job.targets:
            result = await self._run_on_channel(job, ch)
            results.append((ch.id, result))
            if result.status == TX_SENT:
                total_airtime += result.airtime_ms
        if any(r.status == TX_SENT for _, r in results):
            status = TX_SENT
            error = None
        else:
            last = results[-1][1] if results else TxResult(TX_ERROR, error="no channel")
            status = last.status
            error = last.error
        return TxOutcome(status, total_airtime, results, error)

    async def _run_on_channel(self, job: _Job, ch: ChannelSpec) -> TxResult:
        stats = self.stats[ch.id]
        attempts = 0
        while True:
            now = self._clock()
            if now > job.expires_at:
                stats.dropped_ttl += 1
                log.warning("TX on channel %s expired: older than %.0f s", ch.id, self.settings.ttl_s)
                return TxResult(TX_DROPPED, error="ttl")
            if now > job.deadline:
                stats.dropped_deadline += 1
                log.warning("TX on channel %s expired: too late for the answer to OpenHop", ch.id)
                return TxResult(TX_DROPPED, error="deadline")
            self.in_flight = ch.id
            try:
                result = await self.backend.transmit(ch, job.payload)
            finally:
                self.in_flight = None
            self._count(stats, result, job)
            if result.status == TX_DROPPED and attempts < self.settings.max_retries:
                attempts += 1
                stats.retries += 1
                log.info("TX on channel %s dropped (%s); retry %d", ch.id, result.error or "", attempts)
                continue
            return result

    def _count(self, stats: ChannelStats, result: TxResult, job: _Job) -> None:
        if result.status == TX_SENT:
            stats.sent += 1
            if job.priority:
                stats.priority_sent += 1
            stats.airtime_ms_total += result.airtime_ms
            stats.last_tx_at = time.time()
        elif result.status == TX_BLOCKED:
            stats.blocked_lbt += 1
        elif result.status == TX_DROPPED:
            stats.dropped_hw += 1
        else:
            stats.errors += 1

    @staticmethod
    def _finish(job: _Job, outcome: TxOutcome) -> None:
        if not job.future.done():
            job.future.set_result(outcome)
