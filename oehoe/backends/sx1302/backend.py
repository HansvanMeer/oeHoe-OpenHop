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
import time
from pathlib import Path
from typing import Any, Optional, Sequence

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
    "radio_b_sx1261_restart_s": None,  # channel G: light restart of the SX1261 RX every N s (None or 0: off)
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
    "noise_floor_window_s": 300.0,  # RX based estimate
    "noise_floor_tx_max_age_s": 900.0,  # TX noise floor and LBT samples
    "temperature_max_age_s": 120.0,
    "temperature_file": hal_config.CONCENTRATOR_TEMP_PATH,
}
_KNOWN_OPTIONS = set(DEFAULT_OPTIONS) | set(pktfwd.DEFAULTS)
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

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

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
    def hal_conf(self) -> Optional[dict]:
        """The configuration last written for lora_pkt_fwd."""
        return self._conf

    @property
    def connected(self) -> bool:
        """True once lora_pkt_fwd has sent a PULL_DATA (TX is possible)."""
        return self._pull_addr is not None

    # ------------------------------------------------------------------
    # Contract
    # ------------------------------------------------------------------

    def validate_channels(self, channels: list[ChannelSpec]) -> list[str]:
        return hal_config.validate_plan(channels, self.board, self.region, self.options)

    async def start(self, channels: list[ChannelSpec], on_rx: RxCallback, on_event: EventCallback) -> None:
        if self._running:
            raise RuntimeError("the sx1302 backend is already running")
        problems = self.validate_channels(channels)
        if problems:
            raise ValueError("channel plan does not fit the SX1302: " + "; ".join(problems))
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
                    options=self.options,
                    on_event=self._emit,
                    on_stopped=self._on_pktfwd_stopped,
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
        if self._pktfwd is not None:
            await self._pktfwd.stop()
        self._tokens.fail_all(ConnectionError("the sx1302 backend stopped"))
        self._pull_addr = None
        self._close_udp()

    async def reconfigure(self, channels: list[ChannelSpec]) -> None:
        problems = self.validate_channels(channels)
        if problems:
            raise ValueError("channel plan does not fit the SX1302: " + "; ".join(problems))
        if not self._running:
            self._set_channels(channels)
            return
        async with self._tx_lock:
            self._set_channels(channels)
            conf = self._make_conf()
            self._emit(HealthEvent("pktfwd_reconfigure", "info", f"{len(channels)} channels"))
            if self._pktfwd is not None:
                await self._pktfwd.stop()
                self._pktfwd.write_files(conf, self._channels)
                try:
                    await self._pktfwd.start()
                finally:
                    # Also after a failed start: the watchdog keeps retrying.
                    self._pktfwd.start_watchdog()
            else:
                pktfwd.write_runtime_files(
                    self.workdir, conf, self.board, self._channels,
                    sleep_scale=float(self.options["gpio_sleep_scale"]),
                )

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
                ack: TxAck = await asyncio.wait_for(fut, timeout_s)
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
                return TxResult(TX_SENT, airtime_ms=airtime_ms,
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
        async with self._tx_lock:
            # RF guard, as for a transmission: our own signal must be off the air.
            wait_s = self._last_tx_end - time.monotonic()
            if wait_s > 0:
                await asyncio.sleep(wait_s)
            addr = self._pull_addr
            if addr is None or self._transport is None:
                return CadOutcome(enabled=True, reason="no_answer")
            token = self._tokens.new_token()
            fut = self._tokens.register(token)  # before sendto: the answer can be faster
            try:
                self._transport.sendto(build_cad_request(token, planned.params, params), addr)
            except OSError as exc:
                self._tokens.discard(token)
                log.warning("CAD request could not be sent: %s", exc)
                return CadOutcome(enabled=True, reason="no_answer")
            timeout_s = float(self.options["cad_ack_timeout_s"])
            try:
                ack: CadAck = await asyncio.wait_for(fut, timeout_s)
            except asyncio.TimeoutError:
                self._tokens.discard(token)
                self.counters["cad_no_answer"] += 1
                log.warning("no answer to the CAD request on channel %s within %.1f s", channel.id, timeout_s)
                return CadOutcome(enabled=True, reason="no_answer")
            except ConnectionError:
                return CadOutcome(enabled=True, reason="no_answer")
            except asyncio.CancelledError:
                self._tokens.discard(token)
                raise
        self.counters[f"cad_{ack.result}"] += 1
        noisefloor = self._side_dbm(ack.noisefloor_dbm)
        if noisefloor is not None and NF_VALID_MIN_DBM <= ack.noisefloor_dbm <= NF_VALID_MAX_DBM:
            self._nf_tx.setdefault(channel.id, collections.deque(maxlen=NF_BUFFER)).append(
                (time.monotonic(), noisefloor))
        return CadOutcome(
            enabled=ack.result not in ("unsupported", "invalid"),
            detected=ack.result == "busy",
            reason=ack.result,
            duration_ms=ack.duration_ms,
            noisefloor_dbm=noisefloor,
        )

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
        values = sorted(v for (t, v) in self._nf_rx.get(channel_id, ()) if now - t <= window)
        if values:
            # 10th percentile
            return round(values[max(0, int(len(values) * 0.1))], 1)
        return None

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
            "noise_floor_dbm": {ch.id: self.noise_floor_dbm(ch.id) for ch in self._channels},
            "counters": dict(self.counters),
        }

    # ------------------------------------------------------------------
    # Internals: setup
    # ------------------------------------------------------------------

    def _set_channels(self, channels: Sequence[ChannelSpec]) -> None:
        self._channels = list(channels)
        self._by_id = {ch.id: ch for ch in self._channels}

    def _command(self) -> list[str]:
        cmd = self.options.get("pktfwd_command")
        if cmd:
            if isinstance(cmd, str):
                raise ValueError("pktfwd_command must be a list of arguments")
            return [str(c) for c in cmd]
        return [str(self.options["pktfwd_binary"])]

    def _make_conf(self) -> dict:
        opts = dict(self.options)
        opts["udp_port"] = self._udp_port
        conf = hal_config.generate_hal_config(self._channels, self.board, self.region, opts)
        self._conf = conf
        self._center_hz = int(conf["SX130x_conf"]["radio_0"]["freq"])
        return conf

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
            self._emit(HealthEvent(
                "board_side_radio", "info",
                "side radio is an SX1262: the same receiver as the SX1261; the PRAM patch and the CAD of the HAL "
                "were tested on the SX1261",
            ))
        elif chip != "SX1261":
            self._emit(HealthEvent(
                "board_side_radio", "warning",
                f"side radio is {chip}; the PRAM patch, LBT and the CAD flow of the HAL were made for the SX1261",
            ))
        if "rssi_offset" in (self.board.get("sx1261") or {}):
            # Earlier profiles set the HAL value here; it now follows from rssi_offsets_db.sx1261.
            self._emit(HealthEvent(
                "board_sx1261_rssi_offset", "warning",
                "sx1261.rssi_offset in the board profile is ignored: the correction of the side radio is "
                "rssi_offsets_db.sx1261 (the HAL value is minus that)",
            ))

    def _on_pktfwd_stopped(self) -> None:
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
                self._on_rx(frame)
            except Exception:
                log.exception("on_rx callback failed")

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
        ch = self._match_channel(frame)
        if ch is None:
            return
        # Noise floor ~ RSSI - SNR when SNR > 0, with the correction of the channel's receiver.
        estimate = (frame.rssi - frame.snr if frame.snr > 0 else frame.rssi) + (ch.rssi_offset_db or 0.0)
        self._nf_rx.setdefault(ch.id, collections.deque(maxlen=NF_RX_BUFFER)).append((time.monotonic(), estimate))

    def _emit(self, event: HealthEvent) -> None:
        log.log(logging.WARNING if event.severity in ("warning", "error") else logging.INFO,
                "health event %s (%s): %s", event.kind, event.severity, event.detail)
        if self._on_event is not None:
            try:
                self._on_event(event)
            except Exception:
                log.exception("on_event callback failed")


__all__ = ["DEFAULT_OPTIONS", "Sx1302Backend"]
