# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""The addon as a whole: backend, RX pipeline, TX scheduler, modems and API."""

from __future__ import annotations

import asyncio
import collections
import dataclasses
import logging
import os
import socket
import time
from typing import Any, Optional

from . import __version__
from .backends.base import ChannelSpec, HealthEvent, LoRaParams, RadioBackend
from .core.config import AddonConfig, ConfigError
from .core.frame_log import STAND_INTERVAL_S, FrameLog, begin_note, ntp_offset_ms
from .core.modem_state import ModemState
from .core.rx_pipeline import RxPipeline
from .core.tx_scheduler import TxScheduler
from .protocol.modem_server import ModemServer
from .sensors import LinuxI2CBus, SensorManager, build_reader

log = logging.getLogger("oehoe")

# OpenHop pushes a live change as one SET_CONFIG per setting; they are applied
# together this long after the last one.
APPLY_DELAY_S = 1.5

# The RX watchdog waits longer on a channel where nothing arrives: after each attempt that brings
# no frame the wait doubles, up to this (or rx_watchdog_s, when that is longer).
RX_WATCHDOG_MAX_S = 3600.0


def _duration(seconds: float) -> str:
    """A duration for a message: seconds below 2 minutes, minutes below 2 hours, then hours."""
    if seconds < 120:
        return f"{int(seconds)} s"
    if seconds < 7200:
        return f"{int(seconds // 60)} minutes"
    return f"{int(seconds // 3600)} hours"


def _needs_restart(old: ChannelSpec, new: ChannelSpec) -> bool:
    """Does the receiving side change? TX power and preamble go with each packet."""
    a, b = old.params, new.params
    return (
        (a.frequency, a.bandwidth, a.spreading_factor, a.coding_rate, a.sync_word, old.rx_boost)
        != (b.frequency, b.bandwidth, b.spreading_factor, b.coding_rate, b.sync_word, new.rx_boost)
    )


def _describe(ch: ChannelSpec) -> str:
    p = ch.params
    text = (f"{p.frequency / 1e6:.3f} MHz, BW {p.bandwidth / 1000:g} kHz, SF{p.spreading_factor}, "
            f"CR 4/{p.coding_rate}, {p.tx_power} dBm, preamble {p.preamble_length}")
    if ch.rx_boost is not None:
        text += f", RX boost {'on' if ch.rx_boost else 'off'}"
    return text


def make_backend(cfg: AddonConfig) -> RadioBackend:
    """Create the backend named in the configuration."""
    kind = cfg.backend_type
    if kind == "sim":
        from .backends.sim import SimBackend

        return SimBackend(cfg.board, cfg.region, cfg.backend_options)
    if kind == "sx1302":
        from .backends.sx1302.backend import Sx1302Backend

        return Sx1302Backend(cfg.board, cfg.region, cfg.backend_options)
    raise ConfigError(f"unknown backend '{kind}' (known: sim, sx1302)")


def _sd_notify(message: str) -> None:
    """Notify systemd (Type=notify), when it is listening."""
    address = os.environ.get("NOTIFY_SOCKET")
    if not address:
        return
    if address.startswith("@"):
        address = "\0" + address[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.connect(address)
            sock.sendall(message.encode())
    except OSError:
        pass


class Addon:
    def __init__(
        self,
        cfg: AddonConfig,
        backend: Optional[RadioBackend] = None,
        *,
        apply_delay_s: float = APPLY_DELAY_S,
        bus_for=None,
    ) -> None:
        self.cfg = cfg
        self.backend = backend if backend is not None else make_backend(cfg)
        self.state = ModemState(cfg.state_file)
        self.state.load()
        # The applied channel per modem; the modem servers share this dict.
        self.channels = {ch.id: ch for ch in self._start_channels()}
        radio_of_channel = {cid: radio.id for radio in cfg.radios for cid in radio.channels}
        self.servers: dict[str, ModemServer] = {}
        # One CSV line per received frame, when switched on (for comparing with another node).
        self.frame_log: Optional[FrameLog] = (
            FrameLog(cfg.frame_log.path, cfg.frame_log.max_mb * 1024 * 1024) if cfg.frame_log.enabled else None)
        self._frame_log_task: Optional[asyncio.Task] = None
        self.rx = RxPipeline(
            list(self.channels.values()),
            radio_of_channel,
            self._deliver,
            dedup_window_s=cfg.dedup_window_s,
            on_frame=self._log_frame if self.frame_log is not None else None,
        )
        self.scheduler = TxScheduler(
            self.backend,
            list(self.channels.values()),
            cfg.tx,
        )
        # Changes from OpenHop that are accepted but not applied yet.
        self._pending: dict[str, ChannelSpec] = {}
        self._apply_delay_s = apply_delay_s
        self._apply_due = 0.0
        self._apply_task: Optional[asyncio.Task] = None
        self.config_changes_applied = 0
        self.events: collections.deque[HealthEvent] = collections.deque(maxlen=200)
        self.event_counts: collections.Counter[str] = collections.Counter()
        self._rx_silence_task: Optional[asyncio.Task] = None
        self._rx_silence_warned = False
        self._rx_channel_silent: set[str] = set()  # receivers with a standing silence warning
        self._rx_watchdog_task: Optional[asyncio.Task] = None
        self._rx_rearmed_at: dict[str, float] = {}
        self._rx_rearm_wait: dict[str, float] = {}  # the wait after the last attempt, per channel
        self.started_wall: Optional[float] = None
        self.api = None
        self.started_at: Optional[float] = None
        self._watchdog_task: Optional[asyncio.Task] = None
        self.sensors: Optional[SensorManager] = self._make_sensors(bus_for)

    def _make_sensors(self, bus_for) -> Optional[SensorManager]:
        """The sensors of the board, or None when there are none or they are off."""
        specs = self.cfg.board_sensors
        if not self.cfg.sensors.enabled or not specs:
            return None
        buses: dict[int, Any] = {}

        def bus(number: int):
            if number not in buses:
                buses[number] = (bus_for or LinuxI2CBus)(number)
            return buses[number]

        readers = {spec.id: build_reader(spec, temperature=self.backend.temperature_c, bus_for=bus) for spec in specs}
        return SensorManager(specs, readers, self.cfg.sensors.poll_interval_s)

    # ------------------------------------------------------------------
    # Settings from OpenHop
    # ------------------------------------------------------------------

    def _start_channels(self) -> list[ChannelSpec]:
        """The configured channels, with the settings OpenHop chose last time."""
        channels = list(self.cfg.channels)
        if not self.state.modems:
            return channels
        restored = [self.state.apply_to(ch) for ch in channels]
        problems = [f"{ch.id}: {p}" for ch in restored for p in ch.params.problems()]
        if not problems:
            problems = self.backend.validate_channels(restored)
        if problems:
            log.warning("The saved settings from OpenHop do not fit (%s); starting with the configuration.",
                        "; ".join(problems))
            return channels
        for old, new in zip(channels, restored):
            if new != old:
                log.info("Modem '%s' starts with the settings from OpenHop: %s", new.id, _describe(new))
        return restored

    def effective_channel(self, channel_id: str) -> ChannelSpec:
        """The channel of a modem, with an accepted change that is still waiting."""
        return self._pending.get(channel_id) or self.channels[channel_id]

    def request_change(
        self, channel_id: str, *, params: Optional[LoRaParams] = None, rx_boost: Optional[bool] = None
    ) -> list[str]:
        """Check a change from OpenHop against the hardware; plan it when it fits.

        Returns the problems; empty means accepted. The change is applied
        ``APPLY_DELAY_S`` after the last one, all together.
        """
        current = self.effective_channel(channel_id)
        new = current
        if params is not None:
            new = dataclasses.replace(new, params=params)
        if rx_boost is not None:
            new = dataclasses.replace(new, rx_boost=bool(rx_boost))
        if new == current:
            return []
        problems = new.params.problems()
        if not problems:
            plan = [new if cid == channel_id else self.effective_channel(cid) for cid in self.channels]
            problems = self.backend.validate_channels(plan)
        if problems:
            return problems
        if channel_id not in self._pending and not _needs_restart(self.channels[channel_id], new):
            # Only TX power or preamble: they go with each packet, so they apply at once.
            self._apply_now(channel_id, new)
            return []
        self._pending[channel_id] = new
        loop = asyncio.get_running_loop()
        self._apply_due = loop.time() + self._apply_delay_s
        if self._apply_task is None or self._apply_task.done():
            self._apply_task = asyncio.create_task(self._apply_when_quiet(), name="oehoe-apply-settings")
        return []

    def _apply_now(self, channel_id: str, new: ChannelSpec) -> None:
        self.channels[channel_id] = new
        plan = list(self.channels.values())
        self.scheduler.update_channels(plan)
        self.rx.update_channels(plan)
        self.state.remember(new)
        self.state.save()
        log.info("Modem '%s': %s", channel_id, _describe(new))

    async def _apply_when_quiet(self) -> None:
        loop = asyncio.get_running_loop()
        while self._pending:
            wait = self._apply_due - loop.time()
            if wait > 0:
                await asyncio.sleep(wait)
                continue
            try:
                await self.apply_pending()
            except Exception:  # the next change must still work
                log.exception("Applying the settings from OpenHop failed")

    async def apply_pending(self) -> None:
        """Apply the accepted changes now (normally done by the delay)."""
        pending, self._pending = self._pending, {}
        changed = {cid: ch for cid, ch in pending.items() if ch != self.channels.get(cid)}
        if not changed:
            return
        new_channels = dict(self.channels)
        new_channels.update(changed)
        plan = list(new_channels.values())
        restart = any(_needs_restart(self.channels[cid], ch) for cid, ch in changed.items())
        if restart:
            try:
                await self.backend.reconfigure(plan)
            except ValueError as exc:
                self._on_event(HealthEvent("modem_config_failed", "error", str(exc)))
                return
        self.channels.update(changed)  # the modem servers share this dict
        self.scheduler.update_channels(plan)
        self.rx.update_channels(plan)
        for ch in changed.values():
            self.state.remember(ch)
        self.state.save()
        self.config_changes_applied += 1
        detail = "; ".join(f"{cid}: {_describe(ch)}" for cid, ch in changed.items())
        self._on_event(HealthEvent(
            "modem_config_applied", "info", detail + (" (receiver restarted)" if restart else "")))

    # ------------------------------------------------------------------

    def _deliver(self, radio_id: str, channel, frame) -> bool:
        server = self.servers.get(radio_id)
        return server.deliver(channel, frame) if server else False

    def _on_event(self, event: HealthEvent) -> None:
        self.events.append(event)
        self.event_counts[event.severity] += 1
        level = {"error": logging.ERROR, "warning": logging.WARNING}.get(event.severity, logging.INFO)
        log.log(level, "Hardware: %s %s", event.kind, event.detail)

    async def start(self) -> None:
        problems = self.backend.validate_channels(list(self.channels.values()))
        if problems:
            raise ConfigError("the channel plan does not fit this hardware: " + "; ".join(problems))
        await self.backend.start(list(self.channels.values()), self.rx.handle, self._on_event)
        await self.scheduler.start()
        for radio in self.cfg.radios:
            server = ModemServer(
                radio,
                self.channels,
                self.scheduler,
                self.rx,
                self.backend,
                host=self.cfg.listen,
                version=f"oeHoe {__version__}",
                controller=self,
            )
            await server.start()
            self.servers[radio.id] = server
        if self.sensors is not None:
            await self.sensors.start()
        if self.cfg.api.enabled:
            from .api.http import ApiServer

            self.api = ApiServer(self, self.cfg.api)
            await self.api.start()
        if self.frame_log is not None:
            labelled = [(radio.label or cid, radio.id, self.channels[cid])
                        for radio in self.cfg.radios for cid in radio.channels if cid in self.channels]
            self.frame_log.open(begin_note(__version__, labelled), await asyncio.to_thread(ntp_offset_ms))
            self._frame_log_task = asyncio.create_task(self._frame_log_stand(), name="oehoe-frame-log")
        self.started_at = time.monotonic()
        _sd_notify("READY=1")
        self._watchdog_task = asyncio.create_task(self._systemd_watchdog())
        if self.cfg.rx_silence_warn_s > 0:
            self._rx_silence_task = asyncio.create_task(self._rx_silence_monitor())
        self.started_wall = time.time()
        if self.cfg.rx_watchdog_s > 0 and self.backend.rx_watchdog_channels(list(self.channels.values())):
            self._rx_watchdog_task = asyncio.create_task(self._rx_watchdog(), name="oehoe-rx-watchdog")
        log.info(
            "oeHoe %s running: backend %s, %d channels, %d virtual modems",
            __version__,
            self.backend.name,
            len(self.channels),
            len(self.servers),
        )

    async def stop(self) -> None:
        _sd_notify("STOPPING=1")
        for task in (self._watchdog_task, self._rx_silence_task, self._apply_task, self._frame_log_task,
                     self._rx_watchdog_task):
            if task:
                task.cancel()
        if self.api is not None:
            await self.api.stop()
        if self.sensors is not None:
            await self.sensors.stop()
        for server in self.servers.values():
            await server.stop()
        await self.scheduler.stop()
        await self.backend.stop()
        if self.frame_log is not None:
            self.frame_log.close()

    def _log_frame(self, frame, channel: ChannelSpec, rssi_offset_db: float) -> None:
        radio = self.cfg.radio_for_channel(channel.id)
        self.frame_log.frame(frame, channel, (radio.label if radio else "") or channel.id,
                             radio.id if radio else "", rssi_offset_db)

    async def _frame_log_stand(self) -> None:
        while True:
            await asyncio.sleep(STAND_INTERVAL_S)
            self.frame_log.stand(await asyncio.to_thread(ntp_offset_ms))

    async def _rx_watchdog(self) -> None:
        period = max(0.05, min(30.0, self.cfg.rx_watchdog_s / 4))
        while True:
            await asyncio.sleep(period)
            await self.check_rx_watchdog()

    async def check_rx_watchdog(self, now: Optional[float] = None) -> list[str]:
        """Set up again the receivers that got no frame at all for ``rx_watchdog_s`` (not even
        with a CRC error), with a CAD. Returns the channels that got one.

        Every transmission and every CAD on the hardware, on any channel, already sets the side
        radio up again (lora_pkt_fwd stops its RX for each transmission and resets it after each
        CAD), so the wait counts from the last of those too: on a node that transmits, the watchdog
        only steps in when that has stopped as well.

        On a channel where nothing arrives (no traffic with its settings, or a receiver that the
        CAD does not bring back) another attempt every ``rx_watchdog_s`` only fills the log: after
        each attempt without a frame since, the wait doubles, up to ``RX_WATCHDOG_MAX_S``. The
        first frame brings it back to ``rx_watchdog_s``. Only the first attempt of a silence is a
        warning; the ones after it are info."""
        now = time.time() if now is None else now
        base = self.cfg.rx_watchdog_s
        set_up = self.scheduler.last_tx_or_cad_at() or 0.0
        done = []
        for cid in self.backend.rx_watchdog_channels(list(self.channels.values())):
            st = self.rx.stats.get(cid)
            if st is None:
                continue
            last_frame = st.last_frame_at or 0.0
            rearmed = self._rx_rearmed_at.get(cid)
            if rearmed is not None and last_frame > rearmed:
                # a frame after the last attempt: the receiver works, back to the normal wait
                del self._rx_rearmed_at[cid]
                self._rx_rearm_wait.pop(cid, None)
                rearmed = None
            wait = self._rx_rearm_wait.get(cid, base)
            if now - max(last_frame, rearmed or 0.0, set_up, self.started_wall or now) < wait:
                continue
            next_wait = min(wait * 2, max(RX_WATCHDOG_MAX_S, base))
            self._rx_rearmed_at[cid] = now
            self._rx_rearm_wait[cid] = next_wait
            st.rearms += 1
            state = " | ".join(self.backend.rx_diagnostics()) or "no lines"  # before the CAD changes it
            outcome = await self.scheduler.submit_cad(cid)
            radio = self.cfg.radio_for_channel(cid)
            label = (radio.label if radio else "") or cid
            silent_for = now - max(last_frame, self.started_wall or now)
            self._on_event(HealthEvent(
                "rx_rearm", "warning" if rearmed is None else "info",
                f"channel {label} received nothing for {_duration(silent_for)}, not even a CRC error: its receiver "
                f"was set up again with a CAD ({outcome.reason}, {'once' if st.rearms == 1 else f'{st.rearms} times'}); "
                f"if it stays silent, again in {_duration(next_wait)}; last state: {state}"))
            done.append(cid)
        return done

    def last_rx_at(self) -> Optional[float]:
        times = [st.last_rx_at for st in self.rx.stats.values() if st.last_rx_at]
        return max(times) if times else None

    def check_rx_silence(self, now: Optional[float] = None) -> None:
        """Raise one warning when no packet arrived for ``rx_silence_warn_s``."""
        now = time.time() if now is None else now
        last = self.last_rx_at()
        if last is None:
            last = time.time() - (time.monotonic() - (self.started_at or time.monotonic()))
        silent_for = now - last
        if silent_for >= self.cfg.rx_silence_warn_s:
            if not self._rx_silence_warned:
                self._rx_silence_warned = True
                self._on_event(
                    HealthEvent("rx_silence", "warning", f"no packet received for {int(silent_for // 60)} minutes")
                )
        elif self._rx_silence_warned:
            self._rx_silence_warned = False
            self._on_event(HealthEvent("rx_resumed", "info", "packets are being received again"))

    def check_rx_channel_silence(self, now: Optional[float] = None) -> list[str]:
        """Raise one warning for each receiver that got no frame at all for ``rx_silence_warn_s``
        (not even with a CRC error) while another receiver did.

        ``check_rx_silence`` looks at all receivers together, so one deaf receiver goes unnoticed
        as long as another one still receives. Only receivers with a virtual modem are watched,
        and only when there are at least two. Returns the channels that got a warning now."""
        now = time.time() if now is None else now
        limit = self.cfg.rx_silence_warn_s
        watched = [cid for cid in self.channels if self.cfg.radio_for_channel(cid) is not None]
        if limit <= 0 or len(watched) < 2:
            return []
        start = self.started_wall or now

        def last_frame(cid: str) -> Optional[float]:
            st = self.rx.stats.get(cid)
            return st.last_frame_at if st is not None else None

        def label(cid: str) -> str:
            radio = self.cfg.radio_for_channel(cid)
            return (radio.label if radio else "") or cid

        warned = []
        for cid in watched:
            silent_for = now - max(last_frame(cid) or 0.0, start)
            if silent_for < limit:
                if cid in self._rx_channel_silent:
                    self._rx_channel_silent.discard(cid)
                    self._on_event(HealthEvent("rx_channel_resumed", "info", f"channel {label(cid)} receives again"))
                continue
            if cid in self._rx_channel_silent:
                continue
            others = [label(o) for o in watched
                      if o != cid and last_frame(o) is not None and now - last_frame(o) < limit]
            if not others:
                continue  # all receivers are quiet: check_rx_silence reports that
            self._rx_channel_silent.add(cid)
            p = self.channels[cid].params
            self._on_event(HealthEvent(
                "rx_channel_silence", "warning",
                f"channel {label(cid)} received nothing for {_duration(silent_for)}, not even "
                f"a CRC error, while channel {', '.join(others)} did: nothing arrives with its settings "
                f"({p.frequency / 1e6:.3f} MHz, {p.bandwidth / 1000:g} kHz, SF{p.spreading_factor}), "
                f"or this receiver is deaf"))
            warned.append(cid)
        return warned

    async def _rx_silence_monitor(self) -> None:
        while True:
            await asyncio.sleep(60)
            self.check_rx_silence()
            self.check_rx_channel_silence()

    async def _systemd_watchdog(self) -> None:
        usec = os.environ.get("WATCHDOG_USEC")
        if not usec:
            return
        interval = max(1.0, int(usec) / 1_000_000 / 2)
        while True:
            await asyncio.sleep(interval)
            _sd_notify("WATCHDOG=1")

    # ------------------------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        """All state and counters, for the API."""
        channels = {}
        for cid, ch in self.channels.items():
            tx = self.scheduler.stats[cid]
            rx = self.rx.stats[cid]
            noise = self.backend.noise_floor_dbm(cid)
            if noise is None:
                noise = rx.noise_floor_estimate()
            channels[cid] = {
                "frequency_hz": ch.params.frequency,
                "bandwidth_hz": ch.params.bandwidth,
                "spreading_factor": ch.params.spreading_factor,
                "coding_rate": ch.params.coding_rate,
                "tx_power_dbm": ch.params.tx_power,
                "preamble_length": ch.params.preamble_length,
                "rx_boost": ch.rx_boost if ch.rx_boost is not None else self.backend.rx_boost_default(ch),
                "rx_path": ch.rx_path,
                "cad_enabled": ch.cad_enabled,
                "energy_threshold_dbm": ch.energy_threshold_dbm,
                "noise_floor_dbm": noise,
                "pending": self.scheduler.pending(cid),
                "rx": rx.as_dict(),
                "tx": tx.as_dict(),
            }
        radios = {}
        for rid, server in self.servers.items():
            radios[rid] = {
                "port": server.radio.port,
                "channels": list(server.radio.channels),
                "connected": server.connected,
                "change_waiting": server.radio.primary_channel in self._pending,
                **server.stats.as_dict(),
            }
        return {
            "version": __version__,
            "board": self.cfg.board.get("name", self.cfg.board_id),
            "backend": self.backend.name,
            "uptime_s": int(time.monotonic() - self.started_at) if self.started_at else 0,
            "temperature_c": self.backend.temperature_c(),
            "region": self.cfg.region,
            "sensors": self.sensors.summary() if self.sensors is not None else [],
            "rx_unmatched": self.rx.unmatched,
            "rx_unmatched_crc": self.rx.unmatched_crc,
            "rx_sf_mismatch": self.rx.sf_mismatch,
            "hw_events": dict(self.event_counts),
            "channels": channels,
            "radios": radios,
            "frame_log": ({"enabled": True, **self.frame_log.status()} if self.frame_log is not None
                          else {"enabled": False}),
            "backend_status": self.backend.status(),
            "events": [
                {"kind": e.kind, "severity": e.severity, "detail": e.detail, "at": e.at} for e in list(self.events)[-20:]
            ],
        }


async def run(cfg: AddonConfig) -> None:
    """Run the addon until SIGTERM or SIGINT."""
    import signal

    addon = Addon(cfg)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            pass
    await addon.start()
    try:
        await stop.wait()
    finally:
        log.info("oeHoe stopping")
        await addon.stop()
