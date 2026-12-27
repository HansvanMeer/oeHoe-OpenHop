# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Radio backend ``sx1302``: SX1302/SX1303 concentrators through lora_pkt_fwd.

The hardware is driven by ``lora_pkt_fwd`` built from Hans' HAL fork with the
oeHoe overlay (``hal/``). The C side does: the CAD on the SX1261 when OpenHop
asks for one (``cadreq``; OpenHop does the waiting), the energy
threshold (HAL LBT), one TX path through ``rfch 0`` for every channel (also
channel E on 62.5 kHz), and the post-TX ACK. This module is the Python side:
the Semtech UDP link, the HAL configuration, the process watchdog, the RF guard
between transmissions, noise floor and temperature.

While channel E is off, the side radio can receive channel G too (its mirror) or
measure the level across the band: ``hal_config.side_radio``, the option
``channel_e``. Each transmission still goes to oeHoe once (``_SideCopies``).

Construction: ``Sx1302Backend(board, region="EU868", options=None)`` with the
board profile as a dict (``oehoe/boards/*.yaml``). The options are listed in
:data:`DEFAULT_OPTIONS`.
"""

from __future__ import annotations

import asyncio
import collections
import dataclasses
import contextlib
import logging
import re
import statistics
import time
from pathlib import Path
from typing import Any, Optional, Sequence

from ...core.airtime import airtime_ms as lora_airtime_ms
from ...core.airtime import snr_limit_db
from ...core.copies import Copies, Copy
from ...core.spectrum import SAMPLES as SPECTRUM_SAMPLES
from ...core.spectrum import STEP_HZ as SPECTRUM_STEP_HZ
from ...core.spectrum import Spectrum, spectrum_page
from ...core.waiting import wait_for
from ..base import (
    TX_BLOCKED,
    TX_DROPPED,
    TX_ERROR,
    TX_SENT,
    CadOutcome,
    CadParams,
    ChannelSpec,
    EventCallback,
    HealthEvent,
    LbtOutcome,
    RadioBackend,
    RxCallback,
    RxFrame,
    TxResult,
)
from . import hal_config, pktfwd, regions
from .semtech_udp import (
    PULL_DATA,
    PUSH_DATA,
    TX_ACK,
    ProtocolError,
    CadAck,
    TokenRegistry,
    TxAck,
    build_cad_request,
    build_pull_ack,
    build_pull_resp,
    build_push_ack,
    build_txpk,
    params_airtime_ms,
    parse_cad_ack,
    parse_datagram,
    parse_tx_ack,
    rxpk_to_frame,
)

log = logging.getLogger(__name__)

DEFAULT_OPTIONS: dict[str, Any] = {
    # Process and files
    "manage_process": True,  # False: lora_pkt_fwd is started by someone else (tests, debugging)
    "pktfwd_binary": "/opt/oehoe/bin/lora_pkt_fwd",
    "pktfwd_command": None,  # argv list used instead of pktfwd_binary ("-c <conf>" is appended)
    "workdir": "/var/lib/oehoe/sx1302",  # bridge_conf.json, reset scripts; cwd of lora_pkt_fwd
    "udp_host": "127.0.0.1",
    "udp_port": 1730,  # 0: pick a free port (tests)
    # HAL configuration (hal_config.generate_hal_config)
    "rf_center_hz": None,
    "channel_e": None,  # what the side radio does while channel E is off: mirror, spectrum or standby (None: hal_config)
    "radio_b_sx1261_restart_s": None,  # channel G: light restart of the SX1261 RX every N s (None or 0: off)
    "rx_preamble": None,  # for a test: the preamble channel E or G looks for, as in {"sx1261": 32} (None: 16)
    "agc_step_fix": None,  # for a test: the receivers (sx1261, radio_b) with register 0x08A3 as ST (None: hal_config)
    "agc_lock_fix": None,  # for a test: those with bit 0 of 0x08B5 (None: hal_config)
    "meshcore_sync_word": regions.SYNC_WORD_PRIVATE,
    "region_tx_freq_min": None,
    "region_tx_freq_max": None,
    "agc_reload_interval_s": 30,
    "gateway_id": hal_config.DEFAULT_GATEWAY_ID,
    "keepalive_interval_s": 10,
    "stat_interval_s": 30,
    "push_timeout_ms": 100,
    "capture_conf": None,
    # TX timing
    "tx_ack_margin_s": 2.0,  # post-TX ACK time-out = airtime + margin ...
    "tx_ack_min_timeout_s": 3.0,  # ... and at least this
    "rf_guard_after_ack_s": 0.05,  # _last_tx_end = now + 50 ms after the post-TX ACK
    "rf_guard_no_ack_s": 2.0,  # _last_tx_end = now + airtime + 2 s without it
    "cad_ack_timeout_s": 0.5,  # answer to a CAD request; the CAD itself takes about 35 ms
    # Noise floor and temperature
    "noise_floor_window_s": 300.0,  # from received frames
    "noise_floor_tx_max_age_s": 900.0,  # TX noise floor and LBT samples
    "temperature_max_age_s": 120.0,
    "temperature_file": hal_config.CONCENTRATOR_TEMP_PATH,
}
_KNOWN_OPTIONS = set(DEFAULT_OPTIONS) | set(pktfwd.DEFAULTS)
# lora_pkt_fwd sends a keep-alive (PULL_DATA) every keepalive_interval_s. The link counts as down after this many
# seconds without one, and never sooner than after this many intervals; the same number of intervals is the least
# the watchdog waits before it takes lora_pkt_fwd for hanging (keepalive_timeout_s).
LINK_STALE_S = 60.0
KEEPALIVE_MISSES = 3
# Options of earlier versions that are gone: ignored without a warning.
_RETIRED_OPTIONS = {"cad_reset_after_tx"}  # the reset of the SX1261 during the TX (on trial, gave silences)

# Valid noise floor samples.
# Below about -126 dBm is impossible even for 62.5 kHz (thermal noise plus noise figure);
# the C code uses -127 and -128 as "no measurement".
NF_VALID_MIN_DBM = -126.0
NF_VALID_MAX_DBM = -60.0
NF_BUFFER = 20
NF_RX_BUFFER = 100
# Share of the highest and of the lowest samples left out of the noise floor
# estimate: a sample taken while someone transmits is too high (a sample is
# also taken right before each CAD), and the mean of the rest gives tenths of a dB.
NF_TRIM = 0.2


# A mirror (channel E on the channel of G) that goes deaf shows nowhere else: channel G still gives every packet. So when
# channel G had this many packets in a row that the mirror did not report, each at least this far above the lowest SNR of its
# SF, its receiver is set up again with a CAD: at most once per MIRROR_REARM_S, and twice as long after each time that did
# not help.
MIRROR_DEAF_PACKETS = 10
MIRROR_DEAF_MARGIN_DB = 10.0  # the side radio is less sensitive (on the SenseCAP M1 its SNR is 2 dB lower)
MIRROR_REARM_S = 300.0
MIRROR_REARM_MAX_S = 3600.0
# What the mirror counts itself, in its SX1261-DIAG line since the start of lora_pkt_fwd, and the names in the status.
FOLLOW_COUNTERS = {"jumps": "follow_jumps", "stronger": "follow_frames", "holds": "follow_held"}
JUMPS_KEPT = 50  # the last times the mirror let go of a packet, in the status
_FOLLOW_THEN = re.compile(r"\bthen=([a-z-]+)")
_SWEEP = re.compile(r"from=(\d+) step=(\d+) steps=(\d+) samples=(\d+) ms=(\d+) data=([0-9A-Fa-f]+)$")


def trimmed_mean(values: Sequence[float], trim: float = NF_TRIM) -> float:
    """Mean without the highest and lowest ``trim`` share of the values."""
    ordered = sorted(values)
    k = int(len(ordered) * trim)
    kept = ordered[k:len(ordered) - k] or ordered
    return sum(kept) / len(kept)


class _UdpProtocol(asyncio.DatagramProtocol):
    def __init__(self, backend: "Sx1302Backend") -> None:
        self.backend = backend

    def datagram_received(self, data: bytes, addr: tuple) -> None:
        try:
            self.backend._handle_datagram(data, addr)
        except Exception:  # pragma: no cover - never let one datagram stop the link
            log.exception("error while handling a datagram from %s", addr)

    def error_received(self, exc: Exception) -> None:
        log.debug("UDP error: %s", exc)


class _SideCopies(Copies):
    """Each transmission once to oeHoe while the side radio receives channel G too, as its mirror."""

    kind = "sx1302"
    same_s = 0.07  # lora_pkt_fwd reads the side radio every 10 to 15 ms, and radio B every 10 to 50 ms

    def __init__(self, backend: "Sx1302Backend") -> None:
        super().__init__()
        self.backend = backend

    def first_receiver(self) -> Optional[str]:
        return None if self.backend.mirrored is None else hal_config.RX_PATH_RADIO_B

    def preamble(self) -> int:
        channel = self.backend.mirrored
        return hal_config.SX126X_RX_PREAMBLE if channel is None else channel.params.preamble_length

    def longest_frame_s(self) -> float:
        channel = self.backend.mirrored
        if channel is None:
            return 0.0
        p = channel.params
        return lora_airtime_ms(hal_config.MAX_PAYLOAD, p.spreading_factor, p.bandwidth, 8, p.preamble_length) / 1000.0

    def names(self) -> Optional[tuple[str, str]]:
        return None if self.backend.mirrored is None else ("channel E", "channel G")

    def first_state(self) -> str:
        channel = self.backend.mirrored
        floor = None if channel is None else self.backend.noise_floor_dbm(channel.id)
        return f"noise floor of channel G {'unknown' if floor is None else f'{floor:.1f} dBm'}"

    def as_first(self, frame: RxFrame) -> RxFrame:
        """The RSSI moved by the correction of the side radio minus that of channel G: oeHoe adds the correction of the
        channel, so it ends at that of the side radio."""
        channel = self.backend.mirrored
        diff = self.backend._side_offset_db - (0.0 if channel is None else channel.rssi_offset_db or 0.0)
        if channel is None or not diff:
            return frame
        signal = None if frame.signal_rssi is None else round(frame.signal_rssi + diff, 2)
        return dataclasses.replace(frame, rssi=round(frame.rssi + diff, 2), signal_rssi=signal)

    def second_missed(self, entry: Copy) -> None:
        self.backend._mirror_missed(entry.snr)

    def second_had(self) -> None:
        self.backend._mirror_had()

    @property
    def loop(self) -> Optional[asyncio.AbstractEventLoop]:
        return self.backend._loop

    @property
    def on_rx(self) -> Optional[RxCallback]:
        return self.backend._on_rx

    @property
    def on_second_rx(self) -> Any:
        return self.backend.on_second_rx

    def event(self, event: HealthEvent) -> None:
        self.backend._emit(event)


@dataclasses.dataclass
class _MirrorStats:
    """What the side radio received as a mirror, also the packets that channel G had too."""

    frames: int = 0
    crc_errors: int = 0
    last_rssi_dbm: Optional[float] = None  # on the scale of the SX1302
    last_snr_db: Optional[float] = None
    last_frame_utc: Optional[float] = None
    rearms: int = 0  # how often its receiver was set up again, as it missed what channel G had


class Sx1302Backend(RadioBackend):
    """Backend for SX1302/SX1303 boards (first the SenseCAP M1)."""

    name = "sx1302"

    def __init__(self, board: dict, region: str = "EU868", options: Optional[dict] = None) -> None:
        if not isinstance(board, dict):
            raise TypeError("board must be a dict (a parsed board profile)")
        self.board = board
        self.region = regions.normalize_region(region)
        if not regions.is_known_region(self.region):
            raise ValueError(f"unknown region '{region}' (known: {', '.join(regions.list_region_codes())})")
        options = dict(options or {})
        unknown = sorted(set(options) - _KNOWN_OPTIONS - _RETIRED_OPTIONS)
        if unknown:
            log.warning("unknown sx1302 options ignored: %s", ", ".join(unknown))
        self.options: dict[str, Any] = dict(DEFAULT_OPTIONS)
        self.options.update(pktfwd.DEFAULTS)
        self.options.update({k: v for k, v in options.items() if k in _KNOWN_OPTIONS})

        self._channels: list[ChannelSpec] = []
        self._by_id: dict[str, ChannelSpec] = {}
        self._on_rx: Optional[RxCallback] = None
        self._on_event: Optional[EventCallback] = None
        self._running = False
        self._transport: Optional[asyncio.DatagramTransport] = None
        self._udp_port: Optional[int] = None
        self._pull_addr: Optional[tuple] = None
        self._last_pull_at: Optional[float] = None
        self._ready = asyncio.Event()
        self._tokens = TokenRegistry()
        self._tx_lock = asyncio.Lock()
        self._last_tx_end = 0.0
        self._last_tx_at: Optional[float] = None
        self._pktfwd: Optional[pktfwd.PktFwdManager] = None
        self._conf: Optional[dict] = None
        self._center_hz: Optional[int] = None
        self._pending_warnings: dict[int, TxAck] = {}

        self._temp_c: Optional[float] = None
        self._temp_at: Optional[float] = None
        self._last_stat: Optional[dict] = None
        self._nf_tx: dict[str, collections.deque] = {}
        self._nf_lbt: dict[str, collections.deque] = {}
        self._nf_rx: dict[str, collections.deque] = {}
        # Added to every reading of the side radio (CAD noise floor, LBT RSSI), as the core adds
        # it to its frames: on the scale of the SX1302 (hal_config.side_radio_rssi_offset_db).
        self._side_offset_db = hal_config.side_radio_rssi_offset_db(board)
        self.counters: collections.Counter = collections.Counter()
        # What the side radio does with this plan, and what it does while channel E is off.
        self.side_radio: Optional[hal_config.SideRadio] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._copies = _SideCopies(self)
        self._mirror = _MirrorStats()
        self._mirror_deaf = 0  # packets in a row that only channel G had (MIRROR_DEAF_PACKETS)
        self._rearm_after: Optional[float] = None  # not again before this moment (monotonic)
        self._rearm_wait_s = MIRROR_REARM_S
        self._rearm_task: Optional[asyncio.Task] = None
        self._follow: collections.Counter = collections.Counter()  # FOLLOW_COUNTERS since oeHoe started
        self._follow_seen: dict[str, int] = {}  # ... as lora_pkt_fwd gave them last, since its own start
        self._jumps: collections.deque[dict[str, Any]] = collections.deque(maxlen=JUMPS_KEPT)
        self._spectrum: Optional[Spectrum] = None

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    def first_frames(self) -> list[tuple[RxFrame, bool]]:
        return self._copies.first_frames()

    @property
    def udp_port(self) -> Optional[int]:
        """The bound UDP port (useful with ``udp_port: 0``)."""
        return self._udp_port

    @property
    def pktfwd(self) -> Optional[pktfwd.PktFwdManager]:
        """The process manager (None without ``manage_process``)."""
        return self._pktfwd

    @property
    def workdir(self) -> Path:
        return Path(str(self.options["workdir"]))

    @property
    def channels(self) -> list[ChannelSpec]:
        return list(self._channels)

    @property
    def mirrored(self) -> Optional[ChannelSpec]:
        """The channel (G) that the side radio receives too, as a mirror; None when it does something else."""
        side = self.side_radio
        return side.channel if side is not None and side.mode == hal_config.CHANNEL_E_MIRROR else None

    @property
    def hal_conf(self) -> Optional[dict]:
        """The configuration last written for lora_pkt_fwd."""
        return self._conf

    @property
    def connected(self) -> bool:
        """True once lora_pkt_fwd has sent a PULL_DATA (TX is possible)."""
        return self._pull_addr is not None

    @property
    def link_up(self) -> bool:
        """Whether lora_pkt_fwd still talks to oeHoe: its last keep-alive is not longer ago than a few of its
        intervals. ``connected`` stays true for a process that hangs; this does not."""
        if self._pull_addr is None or self._last_pull_at is None:
            return False
        limit = max(LINK_STALE_S, KEEPALIVE_MISSES * float(self.options["keepalive_interval_s"]))
        return time.monotonic() - self._last_pull_at <= limit

    def _pktfwd_options(self) -> dict[str, Any]:
        """The options for the manager of lora_pkt_fwd, with a keep-alive limit that fits the interval it is told to
        keep: a long interval in the settings must not make every start look like a process that hangs."""
        options = dict(self.options)
        limit = float(options["keepalive_timeout_s"])
        if limit > 0:
            options["keepalive_timeout_s"] = max(limit, KEEPALIVE_MISSES * float(options["keepalive_interval_s"]))
        return options

    # ------------------------------------------------------------------
    # Contract
    # ------------------------------------------------------------------

    def validate_channels(self, channels: list[ChannelSpec]) -> list[str]:
        return hal_config.validate_plan(channels, self.board, self.region, self.options)

    def tx_problem(self, channel: ChannelSpec) -> Optional[str]:
        return hal_config.tx_problem(channel)

    async def start(self, channels: list[ChannelSpec], on_rx: RxCallback, on_event: EventCallback) -> None:
        if self._running:
            raise RuntimeError("the sx1302 backend is already running")
        problems = self.validate_channels(channels)
        if problems:
            raise ValueError("channel plan does not fit the SX1302: " + "; ".join(problems))
        self._loop = asyncio.get_running_loop()
        self._on_rx = on_rx
        self._on_event = on_event
        self._set_channels(channels)
        await self._open_udp()
        self._check_board()
        conf = self._make_conf()
        try:
            if self.options["manage_process"]:
                self._pktfwd = pktfwd.PktFwdManager(
                    command=self._command(),
                    workdir=self.workdir,
                    board=self.board,
                    options=self._pktfwd_options(),
                    on_event=self._emit,
                    on_stopped=self._on_pktfwd_stopped,
                    on_side_radio=self._on_side_radio_line,
                    ready=self._ready,
                )
                self._pktfwd.write_files(conf, self._channels)
                await self._pktfwd.start()
                self._pktfwd.start_watchdog()
            else:
                pktfwd.write_runtime_files(
                    self.workdir, conf, self.board, self._channels,
                    sleep_scale=float(self.options["gpio_sleep_scale"]),
                )
                log.info("lora_pkt_fwd is managed externally; configuration written to %s", self.workdir)
        except BaseException:
            if self._pktfwd is not None:
                with contextlib.suppress(Exception):
                    await self._pktfwd.stop()
            self._close_udp()
            raise
        self._running = True
        log.info("sx1302 backend running: %d channels, RF centre %d Hz, UDP %s:%d",
                 len(self._channels), self._center_hz or 0, self.options["udp_host"], self._udp_port or 0)

    async def stop(self) -> None:
        self._running = False
        if self._rearm_task is not None:
            self._rearm_task.cancel()
            await asyncio.wait({self._rearm_task})
        if self._pktfwd is not None:
            await self._pktfwd.stop()
        self._tokens.fail_all(ConnectionError("the sx1302 backend stopped"))
        self._pull_addr = None
        self._close_udp()
        self._copies.stop()

    async def reconfigure(self, channels: list[ChannelSpec]) -> None:
        problems = self.validate_channels(channels)
        if problems:
            raise ValueError("channel plan does not fit the SX1302: " + "; ".join(problems))
        if not self._running:
            self._set_channels(channels)
            return
        async with self._tx_lock:
            # The files first, while the radio still runs on the plan it has: when they cannot be written (a card that
            # is full or read-only) nothing has changed yet. This raises then, lora_pkt_fwd and its watchdog go on as
            # they were, and the caller tries again later. Before, the process was stopped first: a write that failed
            # left the node without lora_pkt_fwd and without a watchdog until oeHoe was restarted.
            conf = self._hal_conf(channels)
            if self._pktfwd is not None:
                self._pktfwd.write_files(conf, channels)
            else:
                pktfwd.write_runtime_files(
                    self.workdir, conf, self.board, channels,
                    sleep_scale=float(self.options["gpio_sleep_scale"]),
                )
            # From here on this backend is on the new plan, whatever the restart does: the caller may take it too.
            self._set_channels(channels)
            self._take_conf(conf)
            self._emit(HealthEvent("pktfwd_reconfigure", "info", f"{len(channels)} channels"))
            if self._pktfwd is not None:
                try:
                    await self._pktfwd.stop()
                    await self._pktfwd.start()
                except pktfwd.PktFwdError as exc:
                    # Not raised: the watchdog starts lora_pkt_fwd again with the new files, so the radio comes back on
                    # the new plan. A caller that heard of a failure kept the old plan, and dropped every frame after that.
                    self._emit(HealthEvent(
                        "pktfwd_reconfigure", "warning",
                        f"lora_pkt_fwd did not start with the new settings; oeHoe keeps starting it. {exc}"))
                finally:
                    # Also after a failed start or stop: the watchdog keeps retrying.
                    self._pktfwd.start_watchdog()

    async def transmit(self, channel: ChannelSpec, payload: bytes) -> TxResult:
        if not self._running:
            return self._tx_error("the sx1302 backend is not running")
        planned = self._by_id.get(channel.id)
        if planned is None:
            return self._tx_error(f"channel '{channel.id}' is not in the channel plan")
        if planned != channel:
            pp, cp = planned.params, channel.params
            same_air = (pp.frequency, pp.bandwidth, pp.spreading_factor, pp.coding_rate, pp.sync_word) == (
                cp.frequency, cp.bandwidth, cp.spreading_factor, cp.coding_rate, cp.sync_word)
            if same_air:
                # OpenHop may choose TX power and preamble length (SET_CONFIG); the air
                # settings stay those of the plan. The power is mapped onto the TX gain
                # table the same way the HAL does it.
                channel = dataclasses.replace(
                    planned,
                    params=dataclasses.replace(pp, tx_power=self._lut_power(cp.tx_power),
                                               preamble_length=cp.preamble_length),
                )
            else:
                log.warning("transmit on '%s' with air settings that differ from the plan; using the plan",
                            channel.id)
                channel = planned
        else:
            channel = planned
        if not channel.tx_enabled:
            return self._tx_error(f"transmitting is switched off on channel '{channel.id}'")
        problem = hal_config.tx_problem(channel)
        if problem:  # the last guard: the HAL would send it in a form that no receiver can read
            return self._tx_error(f"channel '{channel.id}' cannot transmit: {problem}")
        if not 1 <= len(payload) <= 255:
            return self._tx_error(f"payload of {len(payload)} bytes; LoRa allows 1 to 255")

        async with self._tx_lock:
            # RF guard: wait until the previous transmission has cleared the air.
            wait_s = self._last_tx_end - time.monotonic()
            if wait_s > 0:
                await asyncio.sleep(wait_s)
            addr = self._pull_addr
            if addr is None or self._transport is None:
                return self._tx_error("lora_pkt_fwd is not connected (no PULL_DATA yet)")

            txpk = build_txpk(channel.params, payload)
            airtime_ms = params_airtime_ms(channel.params, len(payload))
            token = self._tokens.new_token()
            fut = self._tokens.register(token)  # before sendto: the ACK can be faster
            try:
                self._transport.sendto(build_pull_resp(token, txpk), addr)
            except OSError as exc:
                self._tokens.discard(token)
                return self._tx_error(f"PULL_RESP could not be sent: {exc}")
            sent_at = time.monotonic()
            self._last_tx_at = sent_at
            # Conservative guard in case the post-TX ACK never comes.
            self._last_tx_end = sent_at + airtime_ms / 1000.0 + float(self.options["rf_guard_no_ack_s"])
            timeout_s = max((airtime_ms / 1000.0) + float(self.options["tx_ack_margin_s"]),
                            float(self.options["tx_ack_min_timeout_s"]))
            try:
                ack: TxAck = await wait_for(fut, timeout_s)
            except asyncio.TimeoutError:
                self._tokens.discard(token)
                self._pending_warnings.pop(token, None)
                self.counters["tx_ack_timeout"] += 1
                if self._pktfwd is not None:
                    self._pktfwd.note_ack_timeout()
                self._emit(HealthEvent("tx_ack_timeout", "warning",
                                       f"channel {channel.id}: no post-TX ACK within {timeout_s:.1f} s"))
                self.counters["tx_sent"] += 1
                # Without an ACK the packet is assumed sent.
                return TxResult(TX_SENT, airtime_ms=airtime_ms, assumed=True,
                                error=f"no post-TX ACK within {timeout_s:.1f} s; assumed sent")
            except ConnectionError as exc:
                self._pending_warnings.pop(token, None)
                return self._tx_error(str(exc))
            except asyncio.CancelledError:
                # The caller gave up; a late ACK for this token ends up in the cache.
                self._tokens.discard(token)
                self._pending_warnings.pop(token, None)
                raise
            warning = self._pending_warnings.pop(token, None)
            if self._pktfwd is not None:
                self._pktfwd.note_ack_ok()
            result = self._result_from_ack(ack, warning, airtime_ms)
            if ack.is_post_tx:
                self._last_tx_end = time.monotonic() + float(self.options["rf_guard_after_ack_s"])
            else:
                # Classic error ACK: nothing went on the air.
                self._last_tx_end = time.monotonic()
            self._record_tx_measurements(channel, result)
            self.counters[f"tx_{result.status}"] += 1
            return result

    async def cad(self, channel: ChannelSpec, params: Optional[CadParams] = None) -> CadOutcome:
        """One CAD on the SX1261 for this channel, at OpenHop's request.

        lora_pkt_fwd answers right after the CAD, before the reset the SX1261
        needs afterwards. No retries here: OpenHop waits when it is busy.
        """
        if not self._running:
            return CadOutcome(enabled=False, reason="not_running")
        planned = self._by_id.get(channel.id)
        if planned is None:
            return CadOutcome(enabled=False, reason="unknown_channel")
        if not planned.cad_enabled:
            return CadOutcome(enabled=False, reason="disabled")
        return await self._cad_with_noise(planned, params)

    async def rearm(self, channel: ChannelSpec) -> CadOutcome:
        """Set the SX1261 up again: lora_pkt_fwd resets it after every CAD and starts its RX again. The CAD switch of the
        channel does not matter here: that one is about its transmissions."""
        planned = self._by_id.get(channel.id)
        if not self._running or planned is None:
            return CadOutcome(enabled=False, reason="not_running")
        return await self._cad_with_noise(planned)

    async def _cad_with_noise(self, planned: ChannelSpec, params: Optional[CadParams] = None) -> CadOutcome:
        """One CAD on the channel of ``planned``; the noise floor that comes with it is kept for that channel."""
        outcome, measured_dbm = await self._ask_cad(planned, params)
        if outcome.noisefloor_dbm is not None and NF_VALID_MIN_DBM <= measured_dbm <= NF_VALID_MAX_DBM:
            self._nf_tx.setdefault(planned.id, collections.deque(maxlen=NF_BUFFER)).append(
                (time.monotonic(), outcome.noisefloor_dbm))
        return outcome

    async def _ask_cad(self, planned: ChannelSpec, params: Optional[CadParams] = None) -> tuple[CadOutcome, Optional[float]]:
        """One CAD on the channel of ``planned``: its outcome, and the noise floor as the side radio measured it."""
        async with self._tx_lock:
            # RF guard, as for a transmission: our own signal must be off the air.
            wait_s = self._last_tx_end - time.monotonic()
            if wait_s > 0:
                await asyncio.sleep(wait_s)
            addr = self._pull_addr
            if addr is None or self._transport is None:
                return CadOutcome(enabled=True, reason="no_answer"), None
            token = self._tokens.new_token()
            fut = self._tokens.register(token)  # before sendto: the answer can be faster
            try:
                self._transport.sendto(build_cad_request(token, planned.params, params), addr)
            except OSError as exc:
                self._tokens.discard(token)
                log.warning("CAD request could not be sent: %s", exc)
                return CadOutcome(enabled=True, reason="no_answer"), None
            timeout_s = float(self.options["cad_ack_timeout_s"])
            try:
                ack: CadAck = await wait_for(fut, timeout_s)
            except asyncio.TimeoutError:
                self._tokens.discard(token)
                self.counters["cad_no_answer"] += 1
                log.warning("no answer to the CAD request on channel %s within %.1f s", planned.id, timeout_s)
                return CadOutcome(enabled=True, reason="no_answer"), None
            except ConnectionError:
                return CadOutcome(enabled=True, reason="no_answer"), None
            except asyncio.CancelledError:
                self._tokens.discard(token)
                raise
        self.counters[f"cad_{ack.result}"] += 1
        return CadOutcome(
            enabled=ack.result not in ("unsupported", "invalid"),
            detected=ack.result == "busy",
            reason=ack.result,
            duration_ms=ack.duration_ms,
            noisefloor_dbm=self._side_dbm(ack.noisefloor_dbm),
        ), ack.noisefloor_dbm

    def _side_dbm(self, dbm: Optional[float]) -> Optional[float]:
        """A reading of the side radio in dBm on the scale of the SX1302 (see ``_side_offset_db``)."""
        return None if dbm is None else round(float(dbm) + self._side_offset_db, 1)

    def _lut_power(self, requested: int) -> int:
        """The TX gain table power the HAL would use for ``requested`` dBm."""
        powers = sorted({e["rf_power"] for e in hal_config.board_tx_gain_lut(self.board)})
        if not powers:
            return int(requested)
        lower = [p for p in powers if p <= requested]
        return lower[-1] if lower else powers[0]

    def supports_rx_boost(self, channel: ChannelSpec) -> bool:
        # The SX1261 side radio and radio B as a separate LoRa receiver (channel G) are SX126x
        # receivers with a boosted RX gain; the SX1302 chains work through the SX1250 radios.
        return channel.rx_path in (hal_config.RX_PATH_SX1261, hal_config.RX_PATH_RADIO_B)

    def rx_watchdog_channels(self, channels: list[ChannelSpec]) -> list[str]:
        # The LoRa RX of the SX1261 (channel E) runs on its own; a CAD resets the SX1261 and
        # starts its RX again, as after every transmission.
        return [ch.id for ch in channels if ch.rx_path == "sx1261"]

    def rx_diagnostics(self) -> list[str]:
        # The last three state lines (once a second) and the last two with the error flags,
        # the RSSI of the moment and the RX gain (about every 10 s), in the order they came.
        tail = list(self._pktfwd.output_tail) if self._pktfwd is not None else []
        keep = set(i for i, line in enumerate(tail) if line.startswith("SX1261-DBG"))
        keep = set(sorted(keep)[-3:]) | set(sorted(i for i, line in enumerate(tail) if line.startswith("SX1261-DIAG"))[-2:])
        return [tail[i] for i in sorted(keep)]

    def rx_boost_default(self, channel: ChannelSpec) -> bool:
        section = "radio_b_lora" if channel.rx_path == hal_config.RX_PATH_RADIO_B else "sx1261"
        side = self.board.get(section) if isinstance(self.board.get(section), dict) else {}
        return bool(side.get("rx_boost_default", True))

    def noise_floor_dbm(self, channel_id: str) -> Optional[float]:
        now = time.monotonic()
        tx_age = float(self.options["noise_floor_tx_max_age_s"])
        for store in (self._nf_tx, self._nf_lbt):
            values = [v for (t, v) in store.get(channel_id, ()) if now - t <= tx_age]
            if values:
                return round(trimmed_mean(values), 1)
        window = float(self.options["noise_floor_window_s"])
        values = [v for (t, v) in self._nf_rx.get(channel_id, ()) if now - t <= window]
        return round(statistics.median(values), 1) if values else None

    def temperature_c(self) -> Optional[float]:
        now = time.monotonic()
        if self._temp_c is not None and self._temp_at is not None:
            if now - self._temp_at <= float(self.options["temperature_max_age_s"]):
                return self._temp_c
        path = Path(str(self.options["temperature_file"]))
        try:
            age = time.time() - path.stat().st_mtime
            if age <= float(self.options["temperature_max_age_s"]):
                return float(path.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            pass
        return None

    def status(self) -> dict[str, Any]:
        now = time.monotonic()
        return {
            "backend": self.name,
            "running": self._running,
            "board": self.board.get("id", self.board.get("name")),
            "region": self.region,
            "connected": self.connected,
            "link_up": self.link_up,
            "last_pull_data_age_s": round(now - self._last_pull_at, 1) if self._last_pull_at else None,
            "udp": {"host": self.options["udp_host"], "port": self._udp_port},
            "workdir": str(self.workdir),
            "rf_center_hz": self._center_hz,
            "channels": [ch.id for ch in self._channels],
            "pktfwd": self._pktfwd.status() if self._pktfwd is not None else {"managed": False},
            "pending_tx": self._tokens.pending,
            "late_tx_acks": self._tokens.late_count,
            "rf_guard_remaining_ms": round(max(0.0, self._last_tx_end - now) * 1000.0, 1),
            "temperature_c": self.temperature_c(),
            "last_stat": self._last_stat,
            "side_radio": self.side_radio_status(),
            "noise_floor_dbm": {ch.id: self.noise_floor_dbm(ch.id) for ch in self._channels},
            "counters": dict(self.counters),
        }

    def side_radio_status(self) -> Optional[dict[str, Any]]:
        """What the side radio does (``hal_config.side_radio``), with what it counted; None on a board without one."""
        side = self.side_radio
        if side is None:
            return None
        out: dict[str, Any] = {"receiver": hal_config.RX_PATH_SX1261, "mode": side.mode, "wanted": side.wanted,
                               "why": side.why, "second_receiver_of": None}
        if self.mirrored is not None:
            out.update(second_receiver_of=self.mirrored.id, first_receiver=hal_config.RX_PATH_RADIO_B,
                       copies=self._copies.counters(), **dataclasses.asdict(self._mirror), follow_stronger=True,
                       **{name: self._follow[name] for name in FOLLOW_COUNTERS.values()}, last_jumps=list(self._jumps))
        elif side.mode == hal_config.CHANNEL_E_SPECTRUM and self._spectrum is not None:
            out["spectrum"] = self._spectrum.brief()
        return out

    def spectrum_page(self) -> Optional[dict[str, Any]]:
        spectrum = self._spectrum
        if spectrum is None or self.side_radio is None or self.side_radio.mode != hal_config.CHANNEL_E_SPECTRUM:
            return None
        channels = [{"label": ch.id, "frequency_hz": ch.params.frequency, "bandwidth_hz": ch.params.bandwidth,
                     "transmits": ch.tx_enabled} for ch in self._channels]
        return spectrum_page(
            {**spectrum.document(self._side_offset_db), "channels": channels}, title="Spectrum (channel E)",
            who="The side radio measures the level while channel E is off", unit="dBm",
            scale=("With the RSSI correction of the side radio. A strong packet nearby also lifts the steps that are "
                   "measured while it is on the air. The shaded bands are the channels that are on."))

    # ------------------------------------------------------------------
    # Internals: setup
    # ------------------------------------------------------------------

    def _set_channels(self, channels: Sequence[ChannelSpec]) -> None:
        before = {ch.id: ch.noise_key for ch in self._channels}
        self._channels = list(channels)
        for ch in self._channels:
            if before.get(ch.id) != ch.noise_key:  # another frequency, bandwidth or receiver, or not in the plan just before
                for store in (self._nf_tx, self._nf_lbt, self._nf_rx):
                    store.pop(ch.id, None)
        self._by_id = {ch.id: ch for ch in self._channels}
        self.side_radio = hal_config.side_radio(self._channels, self.board, self.options)
        self._mirror_deaf = 0
        if self.side_radio is not None and self.side_radio.mode == hal_config.CHANNEL_E_SPECTRUM:
            if self._spectrum is None:  # kept across a change of the channels: the band of the board stays the same
                low, steps = hal_config.spectrum_range(self.board)
                self._spectrum = Spectrum(low, low + steps * SPECTRUM_STEP_HZ, SPECTRUM_STEP_HZ)
        else:
            self._spectrum = None

    def _command(self) -> list[str]:
        cmd = self.options.get("pktfwd_command")
        if cmd:
            if isinstance(cmd, str):
                raise ValueError("pktfwd_command must be a list of arguments")
            return [str(c) for c in cmd]
        return [str(self.options["pktfwd_binary"])]

    def _hal_conf(self, channels: Sequence[ChannelSpec]) -> dict:
        """The HAL configuration for a channel plan, without taking it."""
        opts = dict(self.options)
        opts["udp_port"] = self._udp_port
        return hal_config.generate_hal_config(list(channels), self.board, self.region, opts)

    def _take_conf(self, conf: dict) -> dict:
        self._conf = conf
        self._center_hz = int(conf["SX130x_conf"]["radio_0"]["freq"])
        return conf

    def _make_conf(self) -> dict:
        return self._take_conf(self._hal_conf(self._channels))

    async def _open_udp(self) -> None:
        if self._transport is not None:
            return
        loop = asyncio.get_running_loop()
        transport, _protocol = await loop.create_datagram_endpoint(
            lambda: _UdpProtocol(self),
            local_addr=(str(self.options["udp_host"]), int(self.options["udp_port"])),
        )
        self._transport = transport
        self._udp_port = int(transport.get_extra_info("sockname")[1])
        log.info("listening for lora_pkt_fwd on UDP %s:%d", self.options["udp_host"], self._udp_port)

    def _close_udp(self) -> None:
        if self._transport is not None:
            self._transport.close()
            self._transport = None

    def _check_board(self) -> None:
        """Warn about board settings the C code cannot follow."""
        gpio = hal_config.board_gpio(self.board)
        sx61 = gpio.get("sx1261_reset") or {}
        if isinstance(sx61, dict) and not sx61.get("active_low", True):
            self._emit(HealthEvent(
                "board_sx1261_reset_polarity", "warning",
                "the HAL pulses the SX1261 reset low after every CAD (0 then 1); this board says active high",
            ))
        if not hal_config.has_gpio_line(self.board, "sx1261_reset"):
            self._emit(HealthEvent(
                "board_sx1261_reset_missing", "warning",
                "the board profile has no reset line for the side radio; the HAL resets it after every CAD",
            ))
        chip = str((self.board.get("sx1261") or {}).get("chip", "SX1261")).upper()
        if chip == "SX1262":
            # Same receiver and digital core as the SX1261 (only the PA differs);
            # the PRAM patch and the CAD flow of the HAL are tested on the SX1261.
            # A note for who maintains oeHoe, at every start: for the log, not for the list of events on the page.
            self._emit(HealthEvent(
                "board_side_radio", "info",
                "the side radio is an SX1262: the same receiver as the SX1261, which the patch of the chip and the CAD "
                "of the HAL were written for",
                routine=True,
            ))
        elif chip != "SX1261":
            self._emit(HealthEvent(
                "board_side_radio", "warning",
                f"the side radio of this board is {chip}, not an SX1261 or SX1262, which oeHoe was made for: the check "
                "before sending (CAD) and the energy threshold may not work",
            ))
        if "rssi_offset" in (self.board.get("sx1261") or {}):
            # Earlier profiles set the HAL value here; it now follows from rssi_offsets_db.sx1261.
            self._emit(HealthEvent(
                "board_sx1261_rssi_offset", "warning",
                "sx1261.rssi_offset in the board profile is ignored: the correction of the side radio is "
                "rssi_offsets_db.sx1261 (the HAL value is minus that)",
            ))

    # ------------------------------------------------------------------
    # Internals: the side radio while channel E is off
    # ------------------------------------------------------------------

    def _on_side_radio_line(self, line: str) -> None:
        """A line of lora_pkt_fwd about the side radio (pktfwd.SIDE_RADIO_LINES)."""
        if line.startswith(pktfwd.SPECTRUM_LINE):
            self._take_sweep(line)
        elif line.startswith(pktfwd.FOLLOW_LINE):
            jump = pktfwd.parse_diag(line) or {}
            then = _FOLLOW_THEN.search(line)
            self._jumps.append({
                "utc": round(time.time(), 3), "from_dbm": self._side_dbm(jump.get("from")),
                "to_dbm": self._side_dbm(jump.get("to")), "then": then.group(1) if then else None,
                "began_ms": jump.get("began_ms"), "stronger": bool(jump.get("stronger"))})
        else:
            counts = pktfwd.parse_diag(line) or {}
            for key, name in FOLLOW_COUNTERS.items():
                count, seen = counts.get(key), self._follow_seen.get(key, 0)
                if isinstance(count, int):
                    self._follow[name] += count - seen if count >= seen else count
                    self._follow_seen[key] = count

    def _take_sweep(self, line: str) -> None:
        spectrum, sweep = self._spectrum, _SWEEP.search(line)
        if spectrum is None or sweep is None:
            return
        first, step, steps, samples, ms = (int(sweep.group(i)) for i in range(1, 6))
        if (first, step, steps, samples) != (spectrum.frequencies[0], spectrum.step_hz, len(spectrum.frequencies),
                                             SPECTRUM_SAMPLES) or len(sweep.group(6)) % 2:
            return
        spectrum.add_sweep(bytes.fromhex(sweep.group(6)), ms / 1000.0)

    def _mirror_had(self) -> None:
        """The mirror received a packet: it is not deaf."""
        self._mirror_deaf = 0
        self._rearm_wait_s = MIRROR_REARM_S

    def _mirror_missed(self, snr: Optional[float]) -> None:
        """Channel G had a packet that the mirror did not report."""
        channel = self.mirrored
        if channel is None or snr is None or snr < self._deaf_snr_db(channel):
            return  # a weak one says little: the side radio is less sensitive on these boards
        self._mirror_deaf += 1
        now = time.monotonic()
        if (self._mirror_deaf < MIRROR_DEAF_PACKETS or self._loop is None or not self._running
                or (self._rearm_after is not None and now < self._rearm_after)
                or (self._rearm_task is not None and not self._rearm_task.done())):
            return
        missed, self._mirror_deaf = self._mirror_deaf, 0
        self._rearm_after = now + self._rearm_wait_s
        self._rearm_wait_s = min(2 * self._rearm_wait_s, MIRROR_REARM_MAX_S)
        self._rearm_task = self._loop.create_task(self._rearm_mirror(missed), name="sx1302-mirror-rearm")

    @staticmethod
    def _deaf_snr_db(channel: ChannelSpec) -> float:
        """From this SNR at channel G on, the mirror should have the packet too."""
        return snr_limit_db(channel.params.spreading_factor) + MIRROR_DEAF_MARGIN_DB

    async def _rearm_mirror(self, missed: int) -> None:
        """Set the receiver of the mirror up again: lora_pkt_fwd resets the side radio after every CAD that it did, also
        after one that failed."""
        channel = self.mirrored
        if channel is None:
            return
        outcome, _ = await self._ask_cad(channel)
        done = outcome.reason not in ("no_answer", "unsupported", "invalid")
        self._mirror.rearms += done
        what = "was set up again with a CAD" if done else "could not be set up again, as the CAD for that was not done"
        self._emit(HealthEvent(
            "sx1302_mirror_rearm", "info" if done else "warning",
            f"channel E (mirror) did not report {missed} packets in a row that channel G received with an SNR of at least "
            f"{self._deaf_snr_db(channel):g} dB: its receiver {what} ({outcome.reason})"))

    def _on_pktfwd_stopped(self) -> None:
        self._follow_seen.clear()  # its counters start again
        self._pull_addr = None
        self._tokens.fail_all(ConnectionError("lora_pkt_fwd stopped before the transmission was acknowledged"))

    # ------------------------------------------------------------------
    # Internals: UDP
    # ------------------------------------------------------------------

    def _send(self, data: bytes, addr: tuple) -> None:
        if self._transport is not None:
            try:
                self._transport.sendto(data, addr)
            except OSError as exc:
                log.debug("sendto %s failed: %s", addr, exc)

    def _handle_datagram(self, data: bytes, addr: tuple) -> None:
        try:
            dg = parse_datagram(data)
        except ProtocolError as exc:
            self.counters["udp_invalid"] += 1
            log.warning("ignoring datagram from %s: %s", addr, exc)
            if len(data) >= 4 and data[0] == 2 and data[3] == PUSH_DATA:
                # Acknowledge on the header, even if the JSON is
                # broken (lora_pkt_fwd writes "stat":? for an unknown CRC status).
                self._send(build_push_ack((data[1] << 8) | data[2]), addr)
            return
        if dg.kind == PUSH_DATA:
            self._send(build_push_ack(dg.token), addr)
            self._handle_push_data(dg.body or {})
        elif dg.kind == PULL_DATA:
            if self._pull_addr != addr:
                log.info("lora_pkt_fwd downstream at %s:%d", addr[0], addr[1])
            self._pull_addr = addr
            self._last_pull_at = time.monotonic()
            if self._pktfwd is not None:
                self._pktfwd.note_pull()
            self.counters["pull_data"] += 1
            self._send(build_pull_ack(dg.token), addr)
            self._ready.set()
        elif dg.kind == TX_ACK:
            cad_ack = parse_cad_ack(dg)
            if cad_ack is not None:
                if not self._tokens.resolve(cad_ack.token, cad_ack):
                    log.info("late or unknown CAD answer for token 0x%04x (%s)", cad_ack.token, cad_ack.result)
            else:
                self._handle_tx_ack(parse_tx_ack(dg))
        else:
            log.debug("ignoring %s from %s", dg.kind_name, addr)

    def _handle_push_data(self, body: dict) -> None:
        rxpks = body.get("rxpk") or []
        if isinstance(rxpks, list):
            for rxpk in rxpks:
                self._handle_rxpk(rxpk)
        stat = body.get("stat")
        if isinstance(stat, dict):
            self._handle_stat(stat)

    def _handle_rxpk(self, rxpk: Any) -> None:
        try:
            frame = rxpk_to_frame(rxpk)
        except ProtocolError as exc:
            self.counters["rx_invalid"] += 1
            log.warning("invalid rxpk ignored: %s", exc)
            return
        if frame is None:
            self.counters["rx_non_lora"] += 1
            return
        self.counters["rx_frames"] += 1
        self.counters[f"rx_{frame.source}"] += 1
        stat = rxpk.get("stat") if isinstance(rxpk, dict) else None
        if frame.crc_ok:
            self.counters["rx_crc_ok"] += 1
        elif stat == 0:
            self.counters["rx_no_crc"] += 1
        else:
            self.counters["rx_crc_error"] += 1
        if self._pktfwd is not None:
            self._pktfwd.note_rx(valid=frame.crc_ok)
        if frame.crc_ok:
            self._record_rx_noise(frame)
        if self._on_rx is not None:
            try:
                self._give(frame)
            except Exception:
                log.exception("on_rx callback failed")

    def _give(self, frame: RxFrame) -> None:
        """A received frame to oeHoe: of channel G and its mirror each transmission once, every other one as it is."""
        if frame.source == hal_config.RX_PATH_SX1261 and self.mirrored is not None:
            frame = dataclasses.replace(frame, second=True)
            seen = self._mirror
            seen.frames += frame.crc_ok
            seen.crc_errors += not frame.crc_ok
            seen.last_rssi_dbm, seen.last_snr_db = self._side_dbm(frame.rssi), frame.snr
            seen.last_frame_utc = round(frame.received_utc, 1)
            self._copies.take(frame, second=True)
        elif frame.source == hal_config.RX_PATH_RADIO_B:
            self._copies.take(frame, second=False)
        else:
            self._on_rx(frame)

    def _handle_stat(self, stat: dict) -> None:
        self._last_stat = dict(stat)
        temp = stat.get("temp")
        if isinstance(temp, (int, float)) and not isinstance(temp, bool):
            self._temp_c = float(temp)
            self._temp_at = time.monotonic()
        if self._pktfwd is not None:
            try:
                rxnb = int(stat.get("rxnb", 0))
                txnb = int(stat.get("txnb", 0))
            except (TypeError, ValueError):
                return
            tx_recent = self._last_tx_at is not None and time.monotonic() - self._last_tx_at < 60.0
            self._pktfwd.note_stat(rxnb, txnb, tx_recent)

    def _handle_tx_ack(self, ack: TxAck) -> None:
        if ack.warning is not None and not ack.is_final:
            # Classic TX_POWER warning: the transmission goes on.
            self.counters["tx_warning"] += 1
            if self._tokens.is_pending(ack.token):
                self._pending_warnings[ack.token] = ack
            log.warning("TX_ACK warning %s (value %s) for token 0x%04x", ack.warning, ack.warning_value, ack.token)
            return
        if not ack.is_final:
            return  # plain enqueue ACK: wait for the post-TX ACK
        if not self._tokens.resolve(ack.token, ack):
            log.info("late or unknown TX_ACK for token 0x%04x (%s, %s)", ack.token, ack.error, ack.tx_result)

    # ------------------------------------------------------------------
    # Internals: TX results and measurements
    # ------------------------------------------------------------------

    def _tx_error(self, message: str) -> TxResult:
        self.counters["tx_error"] += 1
        log.warning("TX not possible: %s", message)
        return TxResult(TX_ERROR, error=message)

    def _cad_outcome(self, cad: dict) -> Optional[CadOutcome]:
        if not cad:
            return None
        enabled = bool(cad.get("enabled", False))
        noisefloor = cad.get("tx_noisefloor_dbm")
        nf: Optional[float] = None
        if enabled and isinstance(noisefloor, (int, float)) and -128 < noisefloor < 0:
            nf = self._side_dbm(noisefloor)  # measured by the side radio
        duration = cad.get("duration_ms")
        return CadOutcome(
            enabled=enabled,
            detected=bool(cad.get("detected", False)),
            retries=int(cad.get("retries", 0) or 0),
            reason=str(cad.get("reason", "")),
            duration_ms=float(duration) if isinstance(duration, (int, float)) else None,
            noisefloor_dbm=nf,
        )

    def _lbt_outcome(self, lbt: dict) -> Optional[LbtOutcome]:
        if not lbt:
            return None
        rssi = lbt.get("rssi_dbm")  # measured by the side radio; the threshold is on the SX1302 scale
        threshold = lbt.get("threshold_dbm")
        return LbtOutcome(
            enabled=bool(lbt.get("enabled", False)),
            passed=bool(lbt.get("pass", True)),
            rssi_dbm=self._side_dbm(rssi) if isinstance(rssi, (int, float)) and -127 < rssi < 0 else None,
            threshold_dbm=float(threshold) if isinstance(threshold, (int, float)) else None,
        )

    def _result_from_ack(self, ack: TxAck, warning: Optional[TxAck], airtime_ms: float) -> TxResult:
        cad = self._cad_outcome(ack.cad)
        lbt = self._lbt_outcome(ack.lbt)
        notes: list[str] = []
        if warning is not None:
            notes.append(f"{warning.warning}: TX power not in the gain table, used {warning.warning_value} dBm")
        if ack.is_post_tx:
            if ack.error not in ("NONE", "") and ack.error is not None:
                notes.append(f"post-TX ACK error {ack.error}")
            if ack.tx_result == "sent":
                return TxResult(TX_SENT, airtime_ms=airtime_ms, cad=cad, lbt=lbt,
                                error="; ".join(notes) or None)
            if ack.tx_result == "blocked":
                why = "LBT: channel busy" if lbt is not None and lbt.enabled and not lbt.passed else "channel busy"
                return TxResult(TX_BLOCKED, airtime_ms=0.0, cad=cad, lbt=lbt, error="; ".join([why] + notes))
            if ack.tx_result == "dropped":
                return TxResult(TX_DROPPED, airtime_ms=0.0, cad=cad, lbt=lbt,
                                error="; ".join([ack.error or "dropped"] + notes))
            if ack.tx_result == "send_failed":
                return TxResult(TX_ERROR, airtime_ms=0.0, cad=cad, lbt=lbt,
                                error="; ".join(["lgw_send() failed in the HAL"] + notes))
            return TxResult(TX_ERROR, airtime_ms=0.0, cad=cad, lbt=lbt,
                            error="; ".join([f"unknown tx_result {ack.tx_result!r}"] + notes))
        if ack.is_drop:
            return TxResult(TX_DROPPED, error="; ".join([f"{ack.error}: packet dropped by lora_pkt_fwd"] + notes))
        if ack.error == "TX_FREQ":
            return TxResult(TX_ERROR, error="TX_FREQ: frequency outside the TX range of RF0")
        return TxResult(TX_ERROR, error="; ".join([f"{ack.error}: rejected by lora_pkt_fwd"] + notes))

    def _record_tx_measurements(self, channel: ChannelSpec, result: TxResult) -> None:
        # The values are already on the SX1302 scale; the window applies to what the radio measured.
        now = time.monotonic()
        if result.cad is not None and result.cad.noisefloor_dbm is not None:
            nf = result.cad.noisefloor_dbm
            if NF_VALID_MIN_DBM <= nf - self._side_offset_db <= NF_VALID_MAX_DBM:
                self._nf_tx.setdefault(channel.id, collections.deque(maxlen=NF_BUFFER)).append((now, nf))
        if result.lbt is not None and result.lbt.rssi_dbm is not None:
            # A real RSSI on the TX frequency (the HAL ran LBT); -127 means no scan.
            rssi = result.lbt.rssi_dbm
            if NF_VALID_MIN_DBM <= rssi - self._side_offset_db <= NF_VALID_MAX_DBM:
                self._nf_lbt.setdefault(channel.id, collections.deque(maxlen=NF_BUFFER)).append((now, rssi))

    def _match_channel(self, frame: RxFrame) -> Optional[ChannelSpec]:
        """The plan channel a frame belongs to (for the RX noise floor only)."""
        side_paths = {"sx1261": hal_config.RX_PATH_SX1261, "radio_b": hal_config.RX_PATH_RADIO_B}
        for ch in self._channels:
            p = ch.params
            if frame.source in side_paths:
                if ch.rx_path == side_paths[frame.source] and abs(frame.frequency - p.frequency) <= 100_000:
                    return ch
                continue
            if ch.rx_path in side_paths.values():
                continue
            if (abs(frame.frequency - p.frequency) <= 50_000 and frame.bandwidth == p.bandwidth
                    and frame.spreading_factor == p.spreading_factor):
                return ch
        return None

    def _record_rx_noise(self, frame: RxFrame) -> None:
        ch, noise = self._match_channel(frame), frame.noise_dbm
        if ch is None or noise is None:
            return
        self._nf_rx.setdefault(ch.id, collections.deque(maxlen=NF_RX_BUFFER)).append(
            (time.monotonic(), noise + (ch.rssi_offset_db or 0.0)))  # with the correction of its receiver

    def _emit(self, event: HealthEvent) -> None:
        if self._on_event is None:  # nobody takes the events yet: then at least the log has them
            log.log(logging.WARNING if event.severity in ("warning", "error") else logging.INFO,
                    "health event %s (%s): %s", event.kind, event.severity, event.detail)
            return
        try:
            self._on_event(event)  # the receiver writes it to the log too, once
        except Exception:
            log.exception("on_event callback failed")


__all__ = ["DEFAULT_OPTIONS", "Sx1302Backend"]
