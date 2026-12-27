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
  and the TX power is the user's responsibility. A board extension can hold a
  packet back (``gate``), for example while the board is too hot; such a packet
  is not transmitted, is counted in ``blocked_limit`` and gets an error. Before
  that gate the extension may get its transmitter ready for the packet
  (``prepare``, for example the TX power of the channel), waiting at most until
  the deadline of the job; before a CAD it is only told which channel comes, so
  that the packet after a clear CAD finds the transmitter ready;
- a deadline per job, so OpenHop gets an answer within its 10 s.

``in_flight`` is the channel whose packet is with the radio right now: from the
moment the packet goes to the backend until the backend reports it done (or its
time-out), else None.
"""

from __future__ import annotations

import asyncio
import collections
import dataclasses
import logging
import time
from typing import Awaitable, Callable, Optional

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
from .airtime import airtime_ms
from .config import TxSettings
from .packet import is_priority
from .waiting import wait_for

log = logging.getLogger("oehoe.tx")


CAD_FAILED_REASONS = frozenset({"cad_timeout", "cad_error", "scan_error", "no_answer"})
# What a transmission takes beyond its airtime before its outcome is there: the CAD of the backend before the packet, and
# the driver that polls the radio. The scheduler measures it with each packet (ChannelStats.overhead_ms) and counts with
# the middle one of the last TX_OVERHEADS_KEPT (of two the lower, so that one packet that hung does not count for long),
# and with this much at least. A packet that the backend only assumes sent is not a measurement.
TX_OVERHEAD_S = 0.3
TX_OVERHEADS_KEPT = 5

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
    answer_by: Optional[float] = None  # the one who asked waits for the outcome until then; None: as long as it takes
    kind: str = "tx"  # "tx" or "cad"
    cad_params: Optional[CadParams] = None
    rearm: bool = False  # a CAD that sets the receiver up again, for the RX watchdog: OpenHop did not ask for it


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
    blocked_limit: int = 0  # held back by the board (its extension), not transmitted
    errors: int = 0
    # CAD at OpenHop's request
    cad_requests: int = 0
    cad_clear: int = 0
    cad_busy: int = 0
    cad_failed: int = 0  # CAD did not finish (time-out, error, no answer): no statement about the channel
    cad_skipped: int = 0  # no CAD on this channel or hardware: answered as clear
    cad_late: int = 0  # our own transmitter was busy (no start within cad_deadline_s, or a full queue): answered as busy
    airtime_ms_total: float = 0.0
    overhead_ms: Optional[int] = None  # what the last packet took beyond its airtime, measured (see TX_OVERHEAD_S)
    last_tx_at: Optional[float] = None
    last_cad_at: Optional[float] = None  # the last CAD that ran on the hardware and finished (clear or busy)
    # The same two moments on the clock that never jumps (time.monotonic), to calculate with; not in the status.
    last_tx_mono: Optional[float] = None
    last_cad_mono: Optional[float] = None

    def as_dict(self) -> dict:
        return {k: v for k, v in dataclasses.asdict(self).items() if k not in ("last_tx_mono", "last_cad_mono")}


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
        gate: Optional[Callable[[ChannelSpec, float], Optional[str]]] = None,
        on_sent: Optional[Callable[[ChannelSpec, float], None]] = None,
        prepare: Optional[Callable[[ChannelSpec, float, float], Awaitable[None]]] = None,
        on_cad: Optional[Callable[[ChannelSpec, CadOutcome, bool], None]] = None,
    ) -> None:
        self.backend = backend
        self.settings = settings
        self._on_transmit = on_transmit
        # gate(channel, airtime_ms): None when the packet may go out now, else why not.
        self._gate = gate
        # prepare(channel, airtime_ms, wait_s): before the gate, gets the transmitter of the board ready for the
        # packet, waiting at most wait_s (0 before a CAD: only which channel comes).
        self._prepare = prepare
        # on_sent(channel, airtime_ms): after every packet that the radio said it sent. Not after one that is only
        # assumed sent (TxResult.assumed): it is counted, but when it went out is not known.
        self._on_sent = on_sent
        # on_cad(channel, outcome, for_openhop): after every check of a channel that did something: a CAD OpenHop asked
        # for (for_openhop True; also one answered busy without a CAD), and the CAD of the backend before a packet.
        self._on_cad = on_cad
        self._clock = clock
        self._channels = {ch.id: ch for ch in channels}
        self._order = [ch.id for ch in channels]
        self._queues = {ch.id: _ChannelQueue(settings.queue_size) for ch in channels}
        self.stats = {ch.id: ChannelStats() for ch in channels}
        self._overheads = {ch.id: collections.deque(maxlen=TX_OVERHEADS_KEPT) for ch in channels}  # in s, see overhead_s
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
        """When the last transmission or finished hardware CAD was, on any channel (``time.monotonic``)."""
        times = [t for st in self.stats.values() for t in (st.last_tx_mono, st.last_cad_mono) if t]
        return max(times) if times else None

    def overhead_s(self, channel_id: str) -> float:
        """What a transmission on this channel takes beyond its airtime: the middle one of the last ones measured (from
        two on, one that hung does not move it), and ``TX_OVERHEAD_S`` at least."""
        kept = sorted(self._overheads.get(channel_id) or ())
        return max(TX_OVERHEAD_S, kept[(len(kept) - 1) // 2]) if kept else TX_OVERHEAD_S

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
        answer_s: Optional[float] = None,
    ) -> asyncio.Future:
        """Queue a job; returns a future with a TxOutcome.

        ``channel_ids`` in transmit order: the first channel (for a channel
        group the origin channel) goes first. The job goes into the queue of
        that first channel.

        ``answer_s``: how long the one who asked waits for the outcome, from now on (OpenHop: 10 s, then it counts the
        packet as failed). A packet that can no longer end within that time does not go out (dropped, "deadline"),
        unless it is too long for it even when it starts at once: that one goes out as before.
        """
        loop = asyncio.get_running_loop()
        future: asyncio.Future = loop.create_future()
        targets = []
        cannot = ""  # why a channel on which transmitting is on cannot send what it is set to (RadioBackend.tx_problem)
        for cid in channel_ids:
            ch = self._channels.get(cid)
            if ch is None:
                future.set_result(TxOutcome(TX_ERROR, error=f"unknown channel {cid}"))
                return future
            if not ch.tx_enabled:
                continue
            problem = self.backend.tx_problem(ch)
            if problem:
                cannot = cannot or f"channel '{cid}' cannot transmit: {problem}"
                continue
            targets.append(ch)
        if not targets:
            future.set_result(TxOutcome(TX_ERROR, error=cannot or "no channel allows transmitting"))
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
            answer_by=None if answer_s is None else now + answer_s,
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

    def submit_cad(self, channel_id: str, params: Optional[CadParams] = None, *, rearm: bool = False) -> asyncio.Future:
        """Queue a CAD on this channel; returns a future with a CadOutcome.

        The CAD goes into the priority lane of the channel: OpenHop waits for
        the answer at most 1 s, and sends its packet right after a clear CAD.
        With the queue of the channel full it is answered busy at once (``_admit``).

        ``rearm``: set the receiver of the channel up again (``RadioBackend.rearm``), for the RX watchdog. That is no
        question of OpenHop: it is not counted as one, and the channel is not held for a packet.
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
            rearm=rearm,
        )
        if not rearm:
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
            log.info("TX queue of channel %s is full (%d); %s", head, size, what)
            busy = CadOutcome(enabled=True, detected=True, reason="busy_own_tx")
            if not job.rearm:
                self.stats[head].cad_late += 1
                self._cad_done(job.targets[0], busy, True)
            self._finish(job, busy)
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
                        await wait_for(self._wake.wait(), hold)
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
                if job.kind == "cad":
                    self._cad_done(job.targets[0], outcome, True)
            self._finish(job, outcome)

    @staticmethod
    def _failed(job: _Job, error: str):
        if job.rearm:
            return CadOutcome(enabled=False, reason="error")  # not done
        if job.kind == "cad":
            return CadOutcome(enabled=True, reason="cad_error")
        return TxOutcome(TX_ERROR, error=error)

    async def _run_cad(self, job: _Job) -> CadOutcome:
        ch = job.targets[0]
        stats = self.stats[ch.id]
        if job.rearm:
            if self._clock() > job.deadline:  # our transmitter was busy, and that sets the receiver up again as well
                return CadOutcome(enabled=True, detected=True, reason="busy_own_tx")
            return await self.backend.rearm(ch)
        if self._clock() > job.deadline:
            # Our own transmitter was busy all this time; OpenHop gives up after 1 s.
            stats.cad_late += 1
            log.info("CAD on channel %s answered busy: our transmitter was busy for %.1f s",
                     ch.id, self._clock() - job.enqueued_at)
            late = CadOutcome(enabled=True, detected=True, reason="busy_own_tx")
            self._cad_done(ch, late, True)
            return late
        await self._prepare_for(ch, 0.0, 0.0)  # a packet often follows a clear CAD: let the board get ready
        outcome = await self.backend.cad(ch, job.cad_params)
        self._cad_done(ch, outcome, True)
        if outcome.enabled and outcome.reason in ("clear", "busy") and not outcome.frame_on:  # busy without a CAD: no
            stats.last_cad_at, stats.last_cad_mono = time.time(), time.monotonic()  # CAD ran, the chip was not touched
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
            p = ch.params
            airtime = airtime_ms(len(job.payload), p.spreading_factor, p.bandwidth, p.coding_rate, p.preamble_length)
            latest = min(job.expires_at, job.deadline)  # the board may wait until then, and no longer than is of use
            if job.answer_by is not None:
                need = airtime / 1000.0 + self.overhead_s(ch.id)
                if job.enqueued_at + need <= job.answer_by:  # the rule below holds for this packet
                    latest = min(latest, job.answer_by - need)
            await self._prepare_for(ch, airtime, latest - self._clock())
            now = self._clock()
            if now > job.expires_at:
                stats.dropped_ttl += 1
                log.warning("TX on channel %s expired: older than %.0f s", ch.id, self.settings.ttl_s)
                return TxResult(TX_DROPPED, error="ttl")
            if now > job.deadline:
                stats.dropped_deadline += 1
                log.warning("TX on channel %s expired: too late for the answer to OpenHop", ch.id)
                return TxResult(TX_DROPPED, error="deadline")
            if job.answer_by is not None:
                need = airtime / 1000.0 + self.overhead_s(ch.id)
                # A packet that goes out now and ends after OpenHop gave it up: OpenHop books no airtime for it and sends
                # a packet of its own once more. Not one that is too long for the answer anyway: no start is early enough.
                if now + need > job.answer_by and job.enqueued_at + need <= job.answer_by:
                    stats.dropped_deadline += 1
                    log.warning("TX on channel %s expired: it would end %.1f s after OpenHop stops waiting for its answer",
                                ch.id, now + need - job.answer_by)
                    return TxResult(TX_DROPPED, error="deadline")
            if self._gate is not None:
                reason = self._gate(ch, airtime)
                if reason:
                    stats.blocked_limit += 1
                    log.warning("TX on channel %s held back by the board: %s", ch.id, reason)
                    return TxResult(TX_ERROR, error=reason)
            started = self._clock()
            self.in_flight = ch.id
            try:
                result = await self.backend.transmit(ch, job.payload)
            finally:
                self.in_flight = None
            if result.status == TX_SENT and not result.assumed:  # sent for sure: what it took beyond the airtime
                beyond = max(0.0, self._clock() - started - (result.airtime_ms or airtime) / 1000.0)
                self._overheads[ch.id].append(beyond)
                stats.overhead_ms = round(beyond * 1000)
            if result.cad is not None:
                self._cad_done(ch, result.cad, False)
            self._count(stats, result, job)
            if result.status == TX_SENT and not result.assumed and self._on_sent is not None:
                try:
                    self._on_sent(ch, result.airtime_ms or airtime)  # a backend that gives no airtime: computed
                except Exception:  # bookkeeping of the board may never stop the transmitter
                    log.exception("The board extension failed after a transmission")
            if result.status == TX_DROPPED and attempts < self.settings.max_retries:
                attempts += 1
                stats.retries += 1
                log.info("TX on channel %s dropped (%s); retry %d", ch.id, result.error or "", attempts)
                continue
            return result

    def _cad_done(self, ch: ChannelSpec, outcome: CadOutcome, for_openhop: bool) -> None:
        if self._on_cad is None or not outcome.enabled:
            return
        try:
            self._on_cad(ch, outcome, for_openhop)
        except Exception:  # bookkeeping may never stop the transmitter
            log.exception("Recording a check of channel %s failed", ch.id)

    async def _prepare_for(self, ch: ChannelSpec, airtime: float, wait_s: float) -> None:
        if self._prepare is None:
            return
        try:
            await self._prepare(ch, airtime, max(0.0, wait_s))
        except Exception:  # the gate still decides; the transmitter must never stop
            log.exception("The board extension failed to get ready for channel %s", ch.id)

    def _count(self, stats: ChannelStats, result: TxResult, job: _Job) -> None:
        if result.status == TX_SENT:
            stats.sent += 1
            if job.priority:
                stats.priority_sent += 1
            stats.airtime_ms_total += result.airtime_ms
            stats.last_tx_at, stats.last_tx_mono = time.time(), time.monotonic()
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
