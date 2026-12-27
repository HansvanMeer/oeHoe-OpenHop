# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""The addon as a whole: backend, RX pipeline, TX scheduler, modems and API."""

from __future__ import annotations

import asyncio
import collections
import dataclasses
import inspect
import logging
import os
import socket
import time
from pathlib import Path
from typing import Any, Callable, Optional

from . import __version__
from .backends import backend_module
from .backends.base import CadOutcome, ChannelSpec, HealthEvent, LoRaParams, RadioBackend
from .core.config import AddonConfig, ConfigError
from .core.extension import BoardExtension, load_extension
from .core.frame_log import STAND_INTERVAL_S, FrameLog, begin_note, channel_note, ntp_offset_ms
from .core.nodes import Nodes
from .core.recent import Recent
from .core.traffic import Traffic
from .core.modem_state import ModemState
from .core.rx_pipeline import RxPipeline
from .core.tx_scheduler import TxScheduler
from .core.waiting import wait_for
from .protocol.modem_server import ModemServer
from .sensors import LinuxI2CBus, SensorManager, build_reader

log = logging.getLogger("oehoe")

# OpenHop pushes a live change as one SET_CONFIG per setting; they are applied
# together this long after the last one.
APPLY_DELAY_S = 1.5
# After a change that failed in the backend (the hardware did not come back, the card is full): the next attempt.
APPLY_RETRY_S = 30.0

# How long a stop waits for the tasks it cancelled; they end at their next wait, so this is only for one that hangs. The
# whole stop has 5 s: after that OpenHop ends the plugin by force.
TASK_END_S = 1.5

# The RX watchdog waits longer on a channel where no good packet arrives: after each attempt that
# brings no good packet the wait doubles, up to this (or rx_watchdog_s, when that is longer).
RX_WATCHDOG_MAX_S = 3600.0

# oeHoe goes on after an error in a check that runs by itself or in a part of the status. The same error comes again every
# few seconds then: the log gets it at most once in this time.
FAILURE_REPEAT_S = 3600.0

# The list of events for the page. An event of the same kind and severity within this time of the last one is
# counted on that one's line: something that happens every minute takes one line, not all of them.
EVENT_REPEAT_S = 600.0
# The status carries this many of the last lines, and as many of the last warnings and errors before those: a
# warning does not leave the page because other things happened after it.
EVENTS_SHOWN = 10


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
    module = backend_module(kind)
    if module is not None:
        return module.create_backend(cfg.board, cfg.region, cfg.backend_options)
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
        apply_retry_s: float = APPLY_RETRY_S,
        bus_for=None,
    ) -> None:
        self.cfg = cfg
        # The rest of the board (sensors, a limit on transmitting, a tab on the plugin page), when
        # the board profile names an extension.
        self.extension: Optional[BoardExtension] = load_extension(cfg.board)
        self.backend = backend if backend is not None else make_backend(cfg)
        # What the header of each frame says of the node that transmitted it: its frequency and its coding rate.
        self.nodes = Nodes()
        self.recent = Recent()  # the last frames and transmissions with their moment, for the live strip of the page
        self.traffic = Traffic()  # what went over each channel in the last hours and days, for the charts of the page
        if cfg.state_file:
            self.traffic.keep_in(Path(cfg.state_file).parent)
        if self.extension is not None:
            self.extension.attach(self.backend)
            self.extension.watch_nodes(self.nodes)
            if cfg.state_file:  # next to the state file: kept across restarts and updates
                self.extension.keep_in(Path(cfg.state_file).parent)
        self.state = ModemState(cfg.state_file)
        self.state.load()
        # The applied channel per modem; the modem servers share this dict.
        self.channels = {ch.id: ch for ch in self._start_channels()}
        radio_of_channel = {cid: radio.id for radio in cfg.radios for cid in radio.channels}
        self.servers: dict[str, ModemServer] = {}
        # One CSV line per received frame, when switched on (for comparing with another node).
        self.frame_log: Optional[FrameLog] = (
            FrameLog(cfg.frame_log.path, cfg.frame_log.max_mb * 1024 * 1024, payload=cfg.frame_log.payload)
            if cfg.frame_log.enabled else None)
        self._frame_log_error = ""  # why there is none, when it is switched on but could not be opened
        self._frame_log_task: Optional[asyncio.Task] = None
        self.rx = RxPipeline(
            list(self.channels.values()),
            radio_of_channel,
            self._deliver,
            dedup_window_s=cfg.dedup_window_s,
            on_frame=self._on_frame,
            # a gain that the board changes itself while it runs
            extra_offset=getattr(self.backend, "rx_extra_offset_db", None),
        )
        self._logged_offset: dict[str, float] = {}  # the RSSI correction per channel in the frame log
        self._logged_correction: dict[str, int] = {}  # the correction of the frequency per receiver there
        self.backend.on_second_rx = self._on_second_frame  # what a second receiver of a channel received
        self.scheduler = TxScheduler(
            self.backend,
            list(self.channels.values()),
            cfg.tx,
            gate=self.extension.tx_gate if self.extension is not None else None,
            on_sent=self._on_sent,
            prepare=self.extension.tx_prepare if self.extension is not None else None,
            on_cad=self._log_cad if self.frame_log is not None else None,
        )
        # Changes from OpenHop that are accepted but not applied yet.
        self._pending: dict[str, ChannelSpec] = {}
        # ... and those the backend is taking right now: a change that comes meanwhile builds on them.
        self._applying: dict[str, ChannelSpec] = {}
        # Per channel: the reason it cannot send what it is set to, as the last event said it (_say_tx_problems).
        self._tx_problems: dict[str, str] = {}
        self._apply_lock = asyncio.Lock()
        self._apply_wake = asyncio.Event()  # a change came: the wait for the next attempt starts anew
        self._apply_delay_s = apply_delay_s
        self._apply_retry_s = apply_retry_s
        self._apply_failures = 0  # attempts in a row that failed in the backend
        self._apply_error = ""  # why the last of them failed
        self._apply_due = 0.0
        self._apply_task: Optional[asyncio.Task] = None
        self.config_changes_applied = 0
        self.events: collections.deque[HealthEvent] = collections.deque(maxlen=200)
        # The same events as lines for the page, in the order of time: one line for an event and its repeats
        self.event_lines: collections.deque[dict[str, Any]] = collections.deque(maxlen=200)
        self.event_counts: collections.Counter[str] = collections.Counter()
        self._failure_logged: dict[tuple[str, type], float] = {}  # when an error after which oeHoe went on was last logged
        self._rx_silence_task: Optional[asyncio.Task] = None
        self._rx_silence_warned = False
        self._rx_channel_silent: set[str] = set()  # receivers with a standing silence warning
        self._rx_watchdog_task: Optional[asyncio.Task] = None
        self._rx_rearmed_at: dict[str, float] = {}
        self._rx_rearm_wait: dict[str, float] = {}  # the wait after the last attempt, per channel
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

        try:
            readers = {spec.id: build_reader(spec, temperature=self.backend.temperature_c, bus_for=bus,
                                             extension=self.extension) for spec in specs}
        except ValueError as exc:
            raise ConfigError(str(exc)) from exc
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
        """The channel of a modem, with an accepted change that is still waiting or is being applied."""
        return self._pending.get(channel_id) or self._applying.get(channel_id) or self.channels[channel_id]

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
        if not self._applying and channel_id not in self._pending and not _needs_restart(self.channels[channel_id], new):
            # Only TX power or preamble: they go with each packet, so they apply at once. Not while the backend is
            # taking another change: then this one waits its turn, so that the backend never gets two plans at once.
            self._apply_now(channel_id, new)
            return []
        self._pending[channel_id] = new
        self._apply_due = asyncio.get_running_loop().time() + self._apply_delay_s
        self._apply_wake.set()  # also when the task waits for the next attempt after a failure: this one comes first
        self._ensure_apply_task()
        return []

    def _say_tx_problems(self, channels) -> None:
        """An event for each of these channels on which transmitting is on, with settings that the hardware receives but
        cannot send (``RadioBackend.tx_problem``): the channel receives and its packets are refused. Once, until the
        settings change."""
        for ch in channels:
            problem = self.backend.tx_problem(ch) if ch.tx_enabled else None
            if not problem:
                self._tx_problems.pop(ch.id, None)
            elif self._tx_problems.get(ch.id) != problem:
                self._tx_problems[ch.id] = problem
                modem = next((radio.id for radio in self.cfg.radios if ch.id in radio.channels), ch.id)
                self._on_event(HealthEvent(
                    "tx_not_possible", "warning", f"{modem} receives, but cannot transmit with these settings: {problem}"))

    def _ensure_apply_task(self) -> None:
        if self._apply_task is None or self._apply_task.done():
            self._apply_task = asyncio.create_task(self._apply_when_quiet(), name="oehoe-apply-settings")

    def _apply_now(self, channel_id: str, new: ChannelSpec) -> None:
        self.channels[channel_id] = new
        plan = list(self.channels.values())
        self.backend.update_channels(plan)  # no restart: the backend still needs the new TX power
        self.scheduler.update_channels(plan)
        self.rx.update_channels(plan)
        self.state.remember(new)
        self.state.save()
        log.info("Modem '%s': %s", channel_id, _describe(new))
        self._say_tx_problems([new])

    async def _apply_when_quiet(self) -> None:
        loop = asyncio.get_running_loop()
        while self._pending:
            wait = self._apply_due - loop.time()
            if wait > 0:
                self._apply_wake.clear()
                try:
                    await wait_for(self._apply_wake.wait(), wait)
                except asyncio.TimeoutError:
                    pass
                continue
            try:
                await self.apply_pending()
            except Exception:  # the next change must still work
                log.exception("Applying the settings from OpenHop failed")

    async def apply_pending(self) -> None:
        """Apply the accepted changes now (normally done by the delay).

        The core and the backend must end on the same plan, whatever goes wrong: a plan the backend refuses stays
        unapplied (ValueError: nothing changed), and after any other failure (the hardware did not come back, the
        files could not be written) the change stays and is applied again every ``APPLY_RETRY_S`` until it works.
        Without that a radio that came back on the new channel by itself left the core on the old one, and every
        frame it received was dropped as one of no channel."""
        async with self._apply_lock:
            pending, self._pending = self._pending, {}
            changed = {cid: ch for cid, ch in pending.items() if ch != self.channels.get(cid)}
            if not changed:
                return
            plan = [changed.get(cid, ch) for cid, ch in self.channels.items()]
            restart = any(_needs_restart(self.channels[cid], ch) for cid, ch in changed.items())
            self._applying = changed
            try:
                if restart:
                    await self.backend.reconfigure(plan)
                else:
                    self.backend.update_channels(plan)
            except ValueError as exc:  # the plan does not fit after all: the backend keeps what it had
                self._apply_failures = 0
                self._on_event(HealthEvent("modem_config_failed", "error", str(exc)))
                return
            except Exception as exc:  # the hardware or the card: the backend may be on either plan
                self._retry_apply(changed, exc)
                return
            finally:
                self._applying = {}
            self._apply_failures = 0
            self.channels.update(changed)  # the modem servers share this dict
            plan = list(self.channels.values())
            self.scheduler.update_channels(plan)
            self.rx.update_channels(plan)
            for ch in changed.values():
                self.state.remember(ch)
            self.state.save()
            self.config_changes_applied += 1
            detail = "; ".join(f"{cid}: {_describe(ch)}" for cid, ch in changed.items())
            self._on_event(HealthEvent(
                "modem_config_applied", "info", detail + (" (receiver restarted)" if restart else "")))
            if restart and self.frame_log is not None:
                self.frame_log.setting("; ".join(channel_note(*self._frame_log_channel(ch)) for ch in changed.values()))
            self._say_tx_problems(changed.values())

    def _retry_apply(self, changed: dict[str, ChannelSpec], exc: Exception) -> None:
        """A change failed in the backend: keep it, and apply it again later. One event for a row of failures."""
        newer = bool(self._pending)  # OpenHop sent another change meanwhile: that one is applied after its own delay
        for cid, ch in changed.items():
            self._pending.setdefault(cid, ch)  # a newer change of the same channel wins
        if not newer:
            self._apply_due = asyncio.get_running_loop().time() + self._apply_retry_s
        self._apply_failures += 1
        why = str(exc) or type(exc).__name__
        self._apply_error = why
        if self._apply_failures == 1:
            self._on_event(HealthEvent(
                "modem_config_failed", "error",
                f"the settings from OpenHop could not be applied: {why}; oeHoe tries again every "
                f"{self._apply_retry_s:g} s until it works"))
            if not isinstance(exc, (OSError, RuntimeError, asyncio.TimeoutError)):  # not the hardware or the card: a fault of oeHoe
                log.error("Applying the settings from OpenHop failed", exc_info=exc)
        elif self._apply_failures & (self._apply_failures - 1) == 0:  # the 2nd, 4th, 8th, ... time: the log stays short
            log.warning("The settings from OpenHop could still not be applied (%d attempts): %s", self._apply_failures, why)
        self._ensure_apply_task()

    def _frame_log_channel(self, ch: ChannelSpec, radio=None) -> tuple[str, str, ChannelSpec]:
        """(label, modem, channel with the RX boost it really has) for a line of the frame log."""
        radio = radio or self.cfg.radio_for_channel(ch.id)
        if ch.rx_boost is None and self.backend.supports_rx_boost(ch):
            ch = dataclasses.replace(ch, rx_boost=self.backend.rx_boost_default(ch))
        return (radio.label if radio else "") or ch.id, radio.id if radio else "", ch

    # ------------------------------------------------------------------

    async def _every(self, seconds: float, what: str, *work: Callable[[], Any]) -> None:
        """Do each ``work`` every ``seconds``. An error in one of them is logged and does not end the task: nobody would
        notice that a check no longer runs."""
        while True:
            await asyncio.sleep(seconds)
            for do in work:
                try:
                    outcome = do()
                    if inspect.isawaitable(outcome):
                        await outcome
                except Exception as exc:
                    self.log_failure(what, exc)

    def log_failure(self, what: str, exc: Exception) -> None:
        """An error after which oeHoe goes on, with its traceback; the same one at most once in ``FAILURE_REPEAT_S``."""
        key, now = (what, type(exc)), time.monotonic()
        last = self._failure_logged.get(key)
        if last is None or now - last >= FAILURE_REPEAT_S:
            self._failure_logged[key] = now
            log.error("Error in %s; oeHoe goes on. The same error is in this log at most once an hour.", what, exc_info=exc)

    def _deliver(self, radio_id: str, channel, frame) -> bool:
        server = self.servers.get(radio_id)
        return server.deliver(channel, frame) if server else False

    def _on_event(self, event: HealthEvent) -> None:
        self.events.append(event)
        if not (event.routine and event.severity == "info"):  # normal working is for the log, not for the page
            self.event_counts[event.severity] += 1
            self._to_event_line(event)
        level = {"error": logging.ERROR, "warning": logging.WARNING}.get(event.severity, logging.INFO)
        log.log(level, "Hardware: %s %s", event.kind, event.detail)

    def _to_event_line(self, event: HealthEvent) -> None:
        """Put an event in the list for the page: on the line of the last one of its kind and severity when that
        was at most ``EVENT_REPEAT_S`` ago (the line then says how many times and since when, and shows the last
        one), else on a line of its own."""
        for line in reversed(self.event_lines):
            if line["kind"] != event.kind or line["severity"] != event.severity:
                continue
            if event.at - line["at"] > EVENT_REPEAT_S:
                break  # the last one is long ago: this is a new occurrence
            line.setdefault("first_at", line["at"])
            line.update(detail=event.detail, at=event.at, count=line.get("count", 1) + 1)
            self.event_lines.remove(line)  # to the end: the list stays in the order of time
            self.event_lines.append(line)
            return
        self.event_lines.append({"kind": event.kind, "severity": event.severity, "detail": event.detail, "at": event.at})

    def event_list(self) -> list[dict[str, Any]]:
        """The events for the page, oldest first: the last ``EVENTS_SHOWN`` lines, and before them the last
        ``EVENTS_SHOWN`` warnings and errors that are older than those. A line of repeats has ``count`` and
        ``first_at`` beside the detail and the time of the last one."""
        lines = list(self.event_lines)
        serious = [line for line in lines[:-EVENTS_SHOWN] if line["severity"] in ("warning", "error")]
        return [dict(line) for line in serious[-EVENTS_SHOWN:] + lines[-EVENTS_SHOWN:]]

    async def start(self) -> None:
        problems = self.backend.validate_channels(list(self.channels.values()))
        if problems:
            raise ConfigError("the channel plan does not fit this hardware: " + "; ".join(problems))
        if self.extension is not None:
            await self.extension.start()  # before the radios: its limit on transmitting applies at once
        await self.backend.start(list(self.channels.values()), self.rx.handle, self._on_event)
        self._say_tx_problems(self.channels.values())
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
            labelled = [self._frame_log_channel(self.channels[cid], radio)
                        for radio in self.cfg.radios for cid in radio.channels if cid in self.channels]
            try:
                self.frame_log.open(begin_note(__version__, labelled), await asyncio.to_thread(ntp_offset_ms))
                self._frame_log_task = asyncio.create_task(self._frame_log_stand(), name="oehoe-frame-log")
            except Exception as exc:  # it is only an aid for measuring: the radios work without it
                if not isinstance(exc, OSError):  # not the disk: a fault of oeHoe
                    log.error("The frame log could not be opened", exc_info=exc)
                why = getattr(exc, "strerror", None) or str(exc) or type(exc).__name__
                self._frame_log_error = f"{self.frame_log.path} cannot be written ({why})"
                self.frame_log = None
                self._on_event(HealthEvent(  # a warning: the radios work, only this aid does not
                    "frame_log_failed", "warning", f"{self._frame_log_error}; oeHoe runs without the frame log. "
                    "Check that disk or folder, then restart oeHoe"))
        self.started_at = time.monotonic()
        _sd_notify("READY=1")
        self._watchdog_task = asyncio.create_task(self._systemd_watchdog())
        if self.cfg.rx_silence_warn_s > 0:
            self._rx_silence_task = asyncio.create_task(self._rx_silence_monitor())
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
        tasks = {task for task in (self._watchdog_task, self._rx_silence_task, self._apply_task, self._frame_log_task,
                                   self._rx_watchdog_task) if task is not None}
        for task in tasks:
            task.cancel()
        if tasks:
            # First these: a change of the channels that is still being applied starts the radio again, and that must not
            # happen after the backend has stopped.
            _, pending = await asyncio.wait(tasks, timeout=TASK_END_S)
            for task in pending:
                log.warning("Stopping: %s did not end within %g s", task.get_name(), TASK_END_S)
        # Then the rest at the same time, so that nothing takes the time the radio needs: a client that does not read, for
        # example. The modems come first: OpenHop sees its connection close, and no errors for the packets still waiting.
        await asyncio.gather(*(self._stop_parts(server) for server in self.servers.values()),
                             self._stop_parts(self.api), self._stop_parts(self.sensors),
                             self._stop_parts(self.scheduler, self.backend, self.extension))
        if self.frame_log is not None:
            self.frame_log.close()
        self.traffic.keep()

    @staticmethod
    async def _stop_parts(*parts) -> None:
        """Stop these parts, one after the other (None: not there). An error in one does not keep the next one running."""
        for part in parts:
            if part is None:
                continue
            try:
                await part.stop()
            except Exception:
                log.exception("Stopping: error in %s; oeHoe goes on with the rest", type(part).__name__)

    def _on_frame(self, frame, channel: ChannelSpec, rssi_offset_db: float) -> None:
        """Every frame on a channel of the plan, once. One that a second receiver gave comes to _on_second_frame too."""
        if not frame.second:
            self.nodes.take(frame)
            self._tell_board(frame, channel, rssi_offset_db)
        if self.frame_log is not None:
            self._log_frame(frame, channel, rssi_offset_db)
        if not frame.second:  # one of the second receiver comes to _on_second_frame, as every frame of that receiver
            self._note_recent(frame, channel, rssi_offset_db)

    def _on_second_frame(self, frame, other: Optional[bool]) -> None:
        """A frame of a second receiver (``RadioBackend.on_second_rx``), on the channel of the first."""
        self.nodes.take(frame)
        channel = self.rx.match_channel(frame)
        if channel is None:
            return
        offset = self.rx.rssi_offset(channel)
        self._tell_board(frame, channel, offset)
        if self.frame_log is not None:
            self._log_second_frame(frame, other, channel, offset)
        self._note_recent(frame, channel, offset, second=True, other=other)

    def _note_recent(self, frame, channel: ChannelSpec, rssi_offset_db: float, **which) -> None:
        """A frame of one receiver, for the live strip and the charts of the page; an error there never stops the reception."""
        try:
            airtime = self.recent.frame(frame, channel, rssi_offset_db, **which)
            if not which.get("second") or which.get("other") is False:  # what both receivers heard was on the air once
                self.traffic.on_air(channel.id, airtime, frame.received_at, frame.crc_ok, second=bool(which.get("second")))
        except Exception as exc:
            self.log_failure("the last frames for the page", exc)

    def _recent_snapshot(self, floors: dict[str, Optional[float]]) -> Optional[dict[str, Any]]:
        """The last frames for the page, with for each hash in them the node of the list ``nodes`` it belongs to now
        (``node_keys``; None: two nodes begin with it, or none is known by it): a path holds short hashes, and only the
        list of the nodes knows whose they are. ``floors``: the noise floor of each channel now."""
        try:
            for frame, other in self.backend.first_frames():
                channel = self.rx.match_channel(frame)
                if channel is not None:
                    self.recent.copy_of(channel, frame, other)
            self.recent.noise([(cid, False, dbm) for cid, dbm in floors.items()]
                              + [(cid, True, self.backend.second_noise_floor_dbm(cid)) for cid in floors])
            doc = self.recent.as_dict()
        except Exception as exc:  # the page shows no strip then; the rest of the state is written as ever
            self.log_failure("the last frames for the page", exc)
            return None
        try:
            at = doc["fields"].index("node")
            doc["node_keys"] = {key: self.nodes.key_of(key) for key in sorted({e[at] for e in doc["entries"] if e[at]})}
        except Exception as exc:
            self.log_failure("the nodes of the last frames for the page", exc)
        return doc

    def _count_traffic(self, channels: dict[str, dict[str, Any]]) -> None:
        """What went over each channel since the last look; an error there stops nothing."""
        try:
            self.traffic.look({cid: {"ok": ch["rx"]["received"], "crc": ch["rx"]["crc_errors"], "header": ch["rx"]["header_errors"],
                                     "sent": ch["tx"]["sent"], "busy": ch["tx"]["cad_busy"], "clear": ch["tx"]["cad_clear"],
                                     "tx_ms": ch["tx"]["airtime_ms_total"], "noise": ch["noise_floor_dbm"]}
                               for cid, ch in channels.items()})
        except Exception as exc:
            self.log_failure("the traffic for the charts", exc)

    def _on_sent(self, channel: ChannelSpec, airtime_ms: float) -> None:
        """A packet went out: for the live strip of the page, and for the extension of the board."""
        try:
            self.recent.sent(channel, airtime_ms)
        except Exception as exc:  # an error here is not one of the board, and stops nothing
            self.log_failure("the last frames for the page", exc)
        if self.extension is not None:
            self.extension.tx_done(channel, airtime_ms)

    def _tell_board(self, frame, channel: ChannelSpec, rssi_offset_db: float) -> None:
        """What each receiver of the board heard, for its extension; an error there never stops the reception."""
        if self.extension is None:
            return
        try:
            self.extension.heard(frame, channel, frame.rssi + rssi_offset_db)
        except Exception:
            log.exception("The board extension failed on a received frame")

    def _log_correction(self, frame) -> None:
        """The correction of the frequency of a receiver changed: what a frame says of its sender moves with it."""
        before = self._logged_correction.get(frame.source, 0)
        if frame.freq_correction_hz != before:
            self.frame_log.setting(f"receiver {frame.source}: frequency correction {frame.freq_correction_hz:+d} Hz "
                                   f"(was {before:+d} Hz)")
            self._logged_correction[frame.source] = frame.freq_correction_hz

    def _log_frame(self, frame, channel: ChannelSpec, rssi_offset_db: float) -> None:
        self._log_correction(frame)
        radio = self.cfg.radio_for_channel(channel.id)
        label, modem = (radio.label if radio else "") or channel.id, radio.id if radio else ""
        before = self._logged_offset.get(channel.id)
        if before is not None and abs(rssi_offset_db - before) > 0.005:
            # the board changed its gain while running: from this
            # frame on the RSSI at the SMA has another correction
            self.frame_log.setting(f"{label} {modem}: RSSI correction {rssi_offset_db:+.2f} dB (was {before:+.2f} dB), "
                                   "the board changed its gain")
        self._logged_offset[channel.id] = rssi_offset_db
        self.frame_log.frame(frame, channel, label, modem, rssi_offset_db)

    def _log_second_frame(self, frame, other: Optional[bool], channel: ChannelSpec, rssi_offset_db: float) -> None:
        self._log_correction(frame)
        radio = self.cfg.radio_for_channel(channel.id)
        label, modem = (radio.label if radio else "") or channel.id, radio.id if radio else ""
        self.frame_log.second(frame, other, channel, label, modem, rssi_offset_db)

    def _log_cad(self, channel: ChannelSpec, outcome: CadOutcome, for_openhop: bool, rearm: bool = False) -> None:
        if self.frame_log is None:  # it could not be opened
            return
        radio = self.cfg.radio_for_channel(channel.id)
        label, modem = (radio.label if radio else "") or channel.id, radio.id if radio else ""
        self.frame_log.cad(outcome, channel, label, modem, for_openhop, rearm)

    async def _frame_log_stand(self) -> None:
        async def line() -> None:
            self.frame_log.stand(await asyncio.to_thread(ntp_offset_ms))

        await self._every(STAND_INTERVAL_S, "the hourly line of the frame log", line)

    async def _rx_watchdog(self) -> None:
        period = max(0.05, min(30.0, self.cfg.rx_watchdog_s / 4))
        await self._every(period, "the watchdog of the receivers", self.check_rx_watchdog)

    async def check_rx_watchdog(self, now: Optional[float] = None) -> list[str]:
        """Set up again, with a CAD, the receivers that got no good packet for ``rx_watchdog_s``:
        nothing at all, or only frames with a CRC error. Returns the channels that got one.
        ``now`` is a moment of ``time.monotonic``: the clock of a Pi can jump by hours when NTP sets it.

        Only CRC errors is no proof that the receiver works: on 13-12-2026 the side radio of a
        WM1302 heard no node at all for 16 minutes, with one CRC error a minute, and those kept
        the watchdog quiet.

        Every transmission and every CAD on the hardware, on any channel, already sets the side
        radio up again (lora_pkt_fwd stops its RX for each transmission and resets it after each
        CAD), so the wait counts from the last of those too: on a node that transmits, the watchdog
        only steps in when that has stopped as well.

        On a channel where no good packet arrives (no traffic with its settings, only weak
        packets, or a receiver that the CAD does not bring back) another attempt every
        ``rx_watchdog_s`` only fills the log: after each attempt without a good packet since, the
        wait doubles, up to ``RX_WATCHDOG_MAX_S``. The first good packet brings it back to
        ``rx_watchdog_s``. Only the first attempt of a silence is a warning; the ones after it are
        info, unless the receiver could not be set up again."""
        now = time.monotonic() if now is None else now
        base = self.cfg.rx_watchdog_s
        start = self.started_at or now
        set_up = self.scheduler.last_tx_or_cad_at() or 0.0
        done = []
        for cid in self.backend.rx_watchdog_channels(list(self.channels.values())):
            st = self.rx.stats.get(cid)
            if st is None:
                continue
            last_good = st.last_rx_mono or 0.0
            rearmed = self._rx_rearmed_at.get(cid)
            if rearmed is not None and last_good > rearmed:
                # a good packet after the last attempt: the receiver works, back to the normal wait
                del self._rx_rearmed_at[cid]
                self._rx_rearm_wait.pop(cid, None)
                rearmed = None
            wait = self._rx_rearm_wait.get(cid, base)
            if now - max(last_good, rearmed or 0.0, set_up, start) < wait:
                continue
            try:
                state = " | ".join(self.backend.rx_diagnostics()) or "no lines"  # before the CAD changes it
            except Exception as exc:  # it is only for the text below
                self.log_failure("the last state of the receivers", exc)
                state = "not known"
            outcome = await self.scheduler.submit_cad(cid, rearm=True)
            if outcome.reason == "busy_own_tx":
                continue  # oeHoe transmits now: that sets the receiver up again as well
            next_wait = min(wait * 2, max(RX_WATCHDOG_MAX_S, base))
            self._rx_rearmed_at[cid] = now
            self._rx_rearm_wait[cid] = next_wait
            if outcome.enabled:
                self._log_cad(self.channels[cid], outcome, False, rearm=True)
            radio = self.cfg.radio_for_channel(cid)
            label = (radio.label if radio else "") or cid
            silent_for = now - max(last_good, start)
            crc = st.crc_errors - st.crc_errors_at_last_rx
            got = (f"received nothing for {_duration(silent_for)}, not even a CRC error" if crc <= 0 else
                   f"received no good packet for {_duration(silent_for)}, only {crc} CRC error{'' if crc == 1 else 's'}")
            if outcome.enabled and outcome.reason != "no_answer":
                st.rearms += 1
                done.append(cid)
                what = (f"was set up again with a CAD ({outcome.reason}, {'once' if st.rearms == 1 else f'{st.rearms} times'}); "
                        f"if no good packet comes, again in {_duration(next_wait)}")
            else:
                why = "no answer from the radio" if outcome.reason == "no_answer" else outcome.reason.replace("_", " ")
                what = f"could not be set up again ({why}); oeHoe tries again in {_duration(next_wait)}"
            self._on_event(HealthEvent(
                "rx_rearm", "warning" if rearmed is None or cid not in done else "info",
                f"channel {label} {got}: its receiver {what}; last state: {state}"))
        return done

    def check_rx_silence(self, now: Optional[float] = None) -> None:
        """Raise one warning when no packet arrived for ``rx_silence_warn_s`` (``now``: ``time.monotonic``)."""
        now = time.monotonic() if now is None else now
        last = max((st.last_rx_mono for st in self.rx.stats.values() if st.last_rx_mono), default=self.started_at or now)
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
        and only when there are at least two. Returns the channels that got a warning now.
        ``now``: ``time.monotonic``."""
        now = time.monotonic() if now is None else now
        limit = self.cfg.rx_silence_warn_s
        watched = [cid for cid in self.channels if self.cfg.radio_for_channel(cid) is not None]
        if limit <= 0 or len(watched) < 2:
            return []
        start = self.started_at or now

        def last_frame(cid: str) -> Optional[float]:
            st = self.rx.stats.get(cid)
            return st.last_frame_mono if st is not None else None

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
        await self._every(60, "the check for silent receivers", self.check_rx_silence, self.check_rx_channel_silence)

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
            # why the hardware cannot send what this channel is set to, while transmitting is on (it receives)
            tx_problem = (self.backend.tx_problem(ch) or None) if ch.tx_enabled else None
            channels[cid] = {
                "frequency_hz": ch.params.frequency,
                "bandwidth_hz": ch.params.bandwidth,
                "spreading_factor": ch.params.spreading_factor,
                "coding_rate": ch.params.coding_rate,
                "tx_power_dbm": ch.params.tx_power,
                "preamble_length": ch.params.preamble_length,
                "sync_word": ch.params.sync_word,
                "rx_boost": ch.rx_boost if ch.rx_boost is not None else self.backend.rx_boost_default(ch),
                "rx_path": ch.rx_path,
                "cad_enabled": ch.cad_enabled,
                "energy_threshold_dbm": ch.energy_threshold_dbm,
                "transmits": ch.tx_enabled and tx_problem is None,
                "tx_problem": tx_problem,
                "noise_floor_dbm": noise,
                # as long as the warning of check_rx_channel_silence stands: how long this receiver got no frame at all
                "rx_silent_s": (time.monotonic() - max(rx.last_frame_mono or 0.0, self.started_at or time.monotonic())
                                if cid in self._rx_channel_silent else None),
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
                "unauthorized_age_s": server.unauthorized_age_s,
                "change_waiting": server.radio.primary_channel in self._pending or server.radio.primary_channel in self._applying,
                **server.stats.as_dict(),
            }
        self._count_traffic(channels)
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
                          else {"enabled": False, "error": self._frame_log_error} if self._frame_log_error
                          else {"enabled": False}),
            "nodes": self.nodes.as_dict(),
            "recent": self._recent_snapshot({cid: ch["noise_floor_dbm"] for cid, ch in channels.items()}),
            "backend_status": self.backend.status(),
            # The channel whose packet is with the radio now (from the moment it goes to the radio
            # until the radio reports it done or its time-out), else None. A service that switches
            # the power of the radios off asks this first.
            "tx_in_flight": self.scheduler.in_flight,
            "extension": self._extension_status(),
            "events": self.event_list(),
            # A change from OpenHop that the backend could not take and that is tried again: for as long as it is so.
            **({"change_failed": {"attempts": self._apply_failures, "reason": self._apply_error,
                                  "retry_s": self._apply_retry_s, "channels": sorted({*self._pending, *self._applying})}}
               if self._apply_failures and (self._pending or self._applying) else {}),
        }

    def _extension_status(self) -> Optional[dict[str, Any]]:
        """What the extension of the board tells of itself, or None."""
        if self.extension is None:
            return None
        try:
            return self.extension.status()
        except Exception as exc:  # an error there may never stop the status report
            self.log_failure("the status of the board", exc)
            return None

    def board_page(self) -> Optional[dict[str, Any]]:
        """The tab of the board on the plugin page (from its extension), or None."""
        if self.extension is None:
            return None
        try:
            return self.extension.page()
        except Exception:  # the page may never stop the status report
            log.exception("The board extension could not make its page")
            return None

    def spectrum_page(self) -> Optional[dict[str, Any]]:
        """The chart of the level across the band, while a radio of the backend measures it, or None."""
        try:
            return self.backend.spectrum_page()
        except Exception:  # the page may never stop the status report
            log.exception("The backend could not give its spectrum")
            return None

    async def apply_board_settings(self, group: Any, values: Any) -> dict[str, Any]:
        """A change of the settings of the board on the plugin page (through its extension)."""
        if self.extension is None:
            return {"state": "refused", "lines": [{"text": "This board has no settings that oeHoe can change.",
                                                   "tone": "bad"}]}
        try:
            return await self.extension.apply_settings(group, values)
        except Exception as exc:
            log.exception("The board extension could not change its settings")
            return {"state": "failed", "lines": [{"text": f"oeHoe could not change it: {type(exc).__name__}.",
                                                  "tone": "bad"}]}

    def board_values(self) -> Optional[dict[str, Any]]:
        """The measured values of the board with plain keys (from its extension), for tools, or None."""
        if self.extension is None:
            return None
        try:
            return self.extension.values()
        except Exception:  # the values may never stop the status report
            log.exception("The board extension could not give its values")
            return None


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
