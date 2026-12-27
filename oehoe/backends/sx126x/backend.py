# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Part of the support for the oeHoe stack."""
from __future__ import annotations

import asyncio
import collections
import concurrent.futures
import dataclasses
import logging
import math
import os
import queue
import re
import statistics
import threading
import time
from typing import Any, Callable, Optional

from ...core.airtime import airtime_ms, symbol_time_ms
from ...core.copies import Copies
from ...core.spectrum import SAMPLES as SPECTRUM_SAMPLES
from ...core.spectrum import STEP_HZ as SPECTRUM_STEP_HZ
from ...core.spectrum import Spectrum
from ...core.waiting import wait_for
from ..base import (
    BANDWIDTHS_HZ,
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
    khz_list,
    khz_text,
)
from . import sx1262 as chip

log = logging.getLogger("oehoe.sx126x")

NOISE_SAMPLE_S = 1.0
NOISE_WINDOW = 30
NOISE_MIN_SAMPLES = 10
NOISE_PERCENTILE = 20
NOISE_BLOCK_DB = 1.0
POWER_WAIT_S = 0.2
HEALTH_S = 10.0
TX_ONLY = "transmit only"
MIRROR = "mirror"
SPECTRUM = "spectrum"
READY_STATES = ("receiving", TX_ONLY, MIRROR, SPECTRUM)
IDLE_MODES = ("receiver", "spectrum", "off")
IDLE_STATES = {"receiver": MIRROR, "spectrum": SPECTRUM, "off": TX_ONLY}
RETRY_FIRST_S = 1.0
RETRY_S = 30.0
RETRY_AGAIN_S = 300.0
ANSWER_S = 0.2
STANDBY_MODES = (chip.CHIP_MODE_STBY_RC, chip.CHIP_MODE_STBY_XOSC)
REPEAT_S = (60.0, 600.0, 3600.0)
REPEAT_OVER_S = 600.0
APPLY_WAIT_S = 3.0
STUCK_RISE_DB = 15.0
STUCK_RUN = 10
STUCK_SPREAD_DB = 3.0
STUCK_SAME_DB = 3.0
STUCK_REPORT_S = 30.0
STUCK_NORMAL_WINDOW = 60
STUCK_NORMAL_MIN = 6
RADIO_NOISE_FIGURE_DB = 6.0
STUCK_LEVEL_MIN = 5
STUCK_SAMPLES = 5
STUCK_SAMPLE_GAP_S = 0.05
STUCK_STANDBY_S = 0.01
STUCK_STEPS = ("STDBY_RC and SetRx", "calibration and SetRx", "reset")
STUCK_RETRY_S = (300.0, 600.0, 1200.0, 2400.0)
STUCK_HISTORY = 120
AGC_HISTORY = 12
FINE_S = 0.2
FINE_KEEP = 200
FINE_BEFORE_S = 8.0
FINE_AFTER_S = 2.0
FINE_FLAGS = ((chip.IRQ_PREAMBLE_DETECTED, "P"), (chip.IRQ_HEADER_VALID, "H"))
HANG_LEVEL_DBM = (-79.0, -74.0)
HANG_LEVEL_BANDWIDTH = 62500
HANG_LOOK_AGAIN = 5
HANG_RETRY_S = (30.0, 60.0, 120.0, 300.0)
RSSI_NONE_DBM = -127.0
HANG_LOG_MAX = 40
HANG_LOG_S = 600.0
HANG_LOG_QUIET_S = 60.0
MAX_FREQUENCY_CORRECTION_HZ = 20_000
FRAME_SAMPLE_AGE_S = 0.5
FOLLOW_S = 0.005
FOLLOW_RISE_DB = 4.0
FOLLOW_SAMPLES = 2
FOLLOW_BEFORE = (3, 8)
FOLLOW_PREAMBLE = 32
FOLLOW_SHORT_PREAMBLE = 16
FOLLOW_BEGAN_MS = 25.0
FOLLOW_MISSES = 20
FOLLOW_REST_S = 600.0
FOLLOW_KEEP = 20
BOARD_EVENTS_KEEP = 50
CAD_DURATIONS_KEEP = 200
NOISE_AFTER_TX_S = 0.5
DEFAULT_SPI_SPEED_HZ = 2_000_000
DEFAULT_GPIO_CHIP = "/dev/gpiochip0"
RECEIVE_ONLY = "this board only receives with oeHoe: transmitting is not built for it yet"
TRANSMIT_OFF = "transmitting is switched off for this board (backend option transmit)"

PA_SETTINGS = {14: (3, 2), 22: (4, 7)}
DEFAULT_TX_LEVEL_SWITCH_DBM = 20.0
TX_POWERS_DBM = tuple(range(1, 31))
SYNC_WORD_RANGE = (0x00, 0xFF)
SYNC_WORDS_TWO_BYTES = (0x1424, 0x3444)
TX_TIMEOUT_FACTOR = 1.5
TX_TIMEOUT_MARGIN_S = 0.2
TX_WAIT_MARGIN_S = 0.5
TX_START_S = 1.0
HOLD_WAIT_S = 0.5
HOLD_FRESH_S = 0.05
HOLD_MARGIN_S = 2.0
OFF_AIR_LOOK_S = 0.01
CAD_SYMBOLS = {0x00: 1, 0x01: 2, 0x02: 4, 0x03: 8, 0x04: 16}
CAD_DET_PEAK = {5: 22, 6: 22, 7: 22, 8: 22, 9: 23, 10: 24, 11: 25, 12: 26}
CAD_DET_MIN = 10
CAD_START_S = 0.5
LBT_SETTLE_S = 0.005
TUNE_S = 0.2
SPECTRUM_SETTLE_S = LBT_SETTLE_S
SPECTRUM_SAMPLE_GAP_S = 0.001
SPECTRUM_STEP_S = SPECTRUM_SETTLE_S + (SPECTRUM_SAMPLES - 1) * SPECTRUM_SAMPLE_GAP_S + 0.001


@dataclasses.dataclass(frozen=True)
class RadioEntry:
    receiver: str
    channel: str
    label: str
    spi: str
    busy_gpio: int
    dio1_gpio: int
    reset_gpio: int
    tx_path: bool = False


def radio_entries(board: dict[str, Any]) -> list[RadioEntry]:
    out = []
    for i, raw in enumerate(board.get("receivers") or []):
        if not isinstance(raw, dict):
            raise ValueError(f"receivers[{i}] must be a mapping")
        try:
            out.append(RadioEntry(str(raw["id"]), str(raw.get("channel") or ""), str(raw.get("label") or ""),
                                  str(raw["spi"]), int(raw["busy_gpio"]), int(raw["dio1_gpio"]),
                                  int(raw["reset_gpio"]), raw.get("tx_path") is True))
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"receiver {raw.get('id', i)}: needs spi, busy_gpio, dio1_gpio and reset_gpio ({exc})")
    return out


class _LinuxPins:
    def __init__(self, lines, entry: RadioEntry) -> None:
        self.lines, self.entry = lines, entry

    def busy(self) -> int:
        return self.lines.get(self.entry.busy_gpio)

    def dio1(self) -> int:
        return self.lines.get(self.entry.dio1_gpio)

    def reset(self, value: int) -> None:
        self.lines.set(self.entry.reset_gpio, value)

    def wait_dio1(self, timeout_s: float) -> Optional[int]:
        return self.lines.wait_edge(timeout_s)

    def set_wake(self, fd: int) -> None:
        self.lines.add_wake(fd)


def linux_opener(board: dict[str, Any]) -> Callable[[RadioEntry], tuple[Callable[[bytes], bytes], Any, Callable[[], None]]]:
    from .linux import GpioLines, SpiDevice

    gpio_chip = str(board.get("gpio_chip") or DEFAULT_GPIO_CHIP)
    speed = int(board.get("spi_speed_hz") or DEFAULT_SPI_SPEED_HZ)

    def open_radio(entry: RadioEntry):
        spi = SpiDevice(entry.spi, speed)
        try:
            lines = GpioLines(gpio_chip, [entry.busy_gpio, entry.dio1_gpio, entry.reset_gpio], f"oehoe-{entry.channel}",
                              outputs={entry.reset_gpio: 1}, rising=[entry.dio1_gpio])
        except OSError:
            spi.close()
            raise

        def close() -> None:
            lines.close()
            spi.close()

        return spi.transfer, _LinuxPins(lines, entry), close

    return open_radio


class _PowerOff(Exception):
    pass


class NotReceiving(RuntimeError):
    pass


def _utc_text(t: float) -> str:
    return f"{time.strftime('%H:%M:%S', time.gmtime(t))}.{int(t % 1 * 1000):03d}Z"


def _utc_day(t: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%SZ", time.gmtime(t))


def _dbm_list(values: list[float]) -> str:
    return " ".join(f"{v:.1f}" for v in values)


def _durations(values: Any) -> Optional[dict[str, Any]]:
    ordered = sorted(values)
    if not ordered:
        return None
    middle = len(ordered) // 2
    median = ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2
    return {"count": len(ordered), "mean": round(sum(ordered) / len(ordered), 1), "median": round(median, 1),
            "max": ordered[-1]}


def _look_text(look: dict[str, Any]) -> str:
    return (f"status {look['status']} ({look['chip_mode']}), device errors {', '.join(look['device_errors']) or 'none'}, "
            f"IRQ {look['irq']}, GetStats {'/'.join(str(n) for n in look['stats'])}, preambles without a frame since "
            f"the last frame {look['preambles_without_frame']}, GetRssiInst {_dbm_list(look['rssi_inst_dbm'])}, "
            f"AGC registers {_agc_text(look['agc'])}")


def _agc_text(agc: Optional[dict[str, str]]) -> str:
    return ", ".join(f"{k} {v}" for k, v in agc.items()) if agc else "unknown"


def _power_of_ten(n: int) -> bool:
    while n >= 10 and n % 10 == 0:
        n //= 10
    return n == 1


def runs_text(samples: list[tuple[float, float]], text: Callable[[float], str]) -> str:
    out = []
    i = 0
    while i < len(samples):
        j = i
        while j + 1 < len(samples) and text(samples[j + 1][1]) == text(samples[i][1]):
            j += 1
        out.append(f"{time.strftime('%H:%M:%S', time.gmtime(samples[i][0]))} {text(samples[i][1])}"
                   + (f" x{j - i + 1}" if j > i else ""))
        i = j + 1
    return ", ".join(out)


def _fine_text(fine: list[tuple[float, float, int]], low: float, high: float) -> str:
    out: list[str] = []
    last, count = None, 0
    for t, value, irq in fine:
        if not low <= t <= high:
            continue
        text = f"{value:.1f}" + "".join(mark for bit, mark in FINE_FLAGS if irq & bit)
        if text == last:
            count += 1
            continue
        if count > 1:
            out[-1] += f" x{count}"
        stamp = f"{time.strftime('%H:%M:%S', time.gmtime(t))}.{int(t % 1 * 10)}"
        out.append(f"{stamp} {text}")
        last, count = text, 1
    if count > 1:
        out[-1] += f" x{count}"
    return ", ".join(out)


def floor_behind(floor_dbm: float, attenuation_db: float, bandwidth_hz: float) -> float:
    if attenuation_db <= 0:
        return floor_dbm - attenuation_db
    own = 10 ** (min(-174.0 + 10 * math.log10(bandwidth_hz) + RADIO_NOISE_FIGURE_DB, floor_dbm) / 10)
    return 10 * math.log10((10 ** (floor_dbm / 10) - own) * 10 ** (-attenuation_db / 10) + own)


def block_quantile(samples: list[float], q: float, width: float = NOISE_BLOCK_DB) -> float:
    n = len(samples)
    half = width / 2.0
    edges = sorted({v - half for v in samples} | {v + half for v in samples})

    def share(x: float) -> float:
        return sum(min(max((x - v + half) / width, 0.0), 1.0) for v in samples) / n

    x0, f0 = edges[0], 0.0
    for x1 in edges[1:]:
        f1 = share(x1)
        if f1 >= q:
            return x0 + (q - f0) * (x1 - x0) / (f1 - f0)
        x0, f0 = x1, f1
    return edges[-1]


def _rx_boost(channel: ChannelSpec) -> bool:
    return True if channel.rx_boost is None else bool(channel.rx_boost)


def _same_air(a: ChannelSpec, b: ChannelSpec) -> bool:
    p, q = a.params, b.params
    return (p.frequency, p.bandwidth, p.spreading_factor, p.coding_rate, p.sync_word) == (
        q.frequency, q.bandwidth, q.spreading_factor, q.coding_rate, q.sync_word)


class _Spectrum(Spectrum):
    step_s = SPECTRUM_STEP_S


class _Copies(Copies):
    kind = "sx126x"

    def __init__(self, backend: "Sx126xBackend") -> None:
        super().__init__()
        self.backend = backend

    def _first_radio(self) -> Optional["_Radio"]:
        listen = self.backend.listen_channel
        return None if listen is None else self.backend.radios.get(listen.rx_path)

    def first_receiver(self) -> Optional[str]:
        spare, listen = self.backend._spare(), self.backend.listen_channel
        return listen.rx_path if spare is not None and spare.idle == "receiver" and listen is not None else None

    def preamble(self) -> int:
        listen = self.backend.listen_channel
        return 16 if listen is None else listen.params.preamble_length

    def longest_frame_s(self) -> float:
        spare = self.backend._spare()
        return 0.0 if spare is None else spare._longest_frame_s()

    def first_busy(self) -> bool:
        first = self._first_radio()
        return first is not None and first._header_fresh(time.time())

    def names(self) -> Optional[tuple[str, str]]:
        spare, first = self.backend._spare(), self._first_radio()
        return None if spare is None or first is None else (f"radio {spare.entry.channel}", f"radio {first.entry.channel}")

    def first_state(self) -> str:
        first = self._first_radio()
        floor = first.noise_floor()
        return (f"radio {first.entry.channel} {first.state}, noise floor "
                f"{'unknown' if floor is None else f'{floor:.1f} dBm'}, {first._context()}")

    def as_first(self, frame: RxFrame) -> RxFrame:
        return self.backend._as_first(frame)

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
        self.backend._event(event)


class _Repeats:
    def __init__(self, send: Callable[[HealthEvent], None]) -> None:
        self._send = send
        self._seen: dict[tuple[str, str], dict[str, Any]] = {}

    def event(self, event: HealthEvent) -> None:
        now = time.time()
        seen = self._seen.setdefault((event.kind, re.sub(r"\d+(\.\d+)?", "N", event.detail)),
                                     {"detail": event.detail, "since": now, "count": 0, "lines": 0, "told": now})
        seen["count"] += 1
        seen["last"] = now
        if seen["lines"] and 0.0 <= now - seen["told"] < REPEAT_S[min(seen["lines"], len(REPEAT_S)) - 1]:
            return
        seen["lines"] += 1
        seen["told"] = now
        if seen["count"] > 1:
            event = dataclasses.replace(event, detail=f"{event.detail} ({seen['count']} times since {_utc_day(seen['since'])})")
        self._send(event)

    def over(self) -> None:
        now = time.time()
        for key, seen in list(self._seen.items()):
            if 0.0 <= now - seen["last"] < REPEAT_OVER_S:
                continue
            del self._seen[key]
            if seen["count"] > 1:
                self._send(HealthEvent(key[0], "info", f"{seen['detail']}: not again since {_utc_day(seen['last'])} "
                                                       f"({seen['count']} times from {_utc_day(seen['since'])})"))


class _Radio:
    def __init__(self, backend: "Sx126xBackend", entry: RadioEntry, channel: ChannelSpec,
                 receives: bool = True) -> None:
        self.backend = backend
        self.entry = entry
        self.channel = channel
        self.receives = receives
        self._wanted: Optional[ChannelSpec] = None
        self.target = channel
        self._applied = threading.Event()
        self._apply_error: Optional[str] = None
        self._stop = threading.Event()
        self._powered = threading.Event()
        if backend.rf_powered:
            self._powered.set()
        self._thread: Optional[threading.Thread] = None
        self.chip: Optional[chip.Sx1262] = None
        self._close: Optional[Callable[[], None]] = None
        self.state = "starting"
        self.error = ""
        self.frames = 0
        self.crc_errors = 0
        self.header_errors = 0
        self.irqs = 0
        self.restarts = 0
        self._failed_at: Optional[float] = None
        self.chip_mode = ""
        self.chip_stats: Optional[tuple[int, int, int]] = None
        self._stats_last = (0, 0, 0)
        self.rx_gain: Optional[str] = None
        self.agc: Optional[dict[str, str]] = None
        self.agc_utc: Optional[float] = None
        self.agc_history: collections.deque = collections.deque(maxlen=AGC_HISTORY)
        self._repeats = _Repeats(lambda event: self.backend._event(event))
        self.device_errors: list[str] = []
        self.device_error_reports = 0
        self.last_rssi: Optional[float] = None
        self.last_snr: Optional[float] = None
        self.last_coding_rate: Optional[int] = None
        self.last_freq_offset: Optional[float] = None
        self.last_frame_utc: Optional[float] = None
        self.noise = collections.deque(maxlen=NOISE_WINDOW)
        self.last_noise_sample: Optional[float] = None
        self._receiving_since: Optional[float] = None
        self.preambles_without_frame = 0
        self._lonely_preambles = 0
        self._header_since: Optional[float] = None
        self._follow_levels: collections.deque[float] = collections.deque(maxlen=FOLLOW_BEFORE[1] + FOLLOW_SAMPLES)
        self._preamble_since: Optional[float] = None
        self.follow_jumps = 0
        self.follow_frames = 0
        self.follow_log: collections.deque[dict[str, Any]] = collections.deque(maxlen=FOLLOW_KEEP)
        self._jumped_at: Optional[float] = None
        self._follow_misses = 0
        self._follow_rest_until = 0.0
        self.follow_held = 0
        self.recent: collections.deque = collections.deque(maxlen=STUCK_HISTORY)
        self.fine: collections.deque = collections.deque(maxlen=FINE_KEEP)
        self._normal_floors: collections.deque = collections.deque(maxlen=STUCK_NORMAL_WINDOW)
        self._normal_base: Optional[tuple[float, float]] = None
        self._floors_lock = threading.Lock()
        self._quiet_until = 0.0
        self._streak_since: Optional[float] = None
        self._high_since: Optional[float] = None
        self._stuck_done = 0
        self._judging = False
        self._level_before: Optional[float] = None
        self._stuck_rounds = 0
        self._stuck_next = 0.0
        self._incident_steps = 0
        self._real_signal = False
        self._stuck_flag = False
        self._came_back = False
        self._hang_lines: collections.deque[float] = collections.deque()
        self._hang_lines_left_out: dict[str, Any] = {}
        self.stuck_steps = 0
        self.last_stuck: Optional[dict[str, Any]] = None
        self._high_run: Optional[dict[str, Any]] = None
        self.hangs = 0
        self.last_hang: Optional[dict[str, Any]] = None
        self.transmitter = entry.receiver == backend.transmitter
        self._requests: queue.SimpleQueue = queue.SimpleQueue()
        self._wake_lock = threading.Lock()
        self._wake_r = self._wake_w = -1
        self._held_until: Optional[float] = None
        self.holds = 0
        self.hold_timeouts = 0
        self.tx_sent = 0
        self.tx_errors = 0
        self.tx_blocked = 0
        self.tx_dropped = 0
        self.cads = 0
        self.cad_busy = 0
        self.busy_by_frame = 0
        self.busy_by_own_frame = 0
        self.last_cad: Optional[dict[str, Any]] = None
        self.cad_durations: collections.deque = collections.deque(maxlen=CAD_DURATIONS_KEEP)
        self.last_tx: Optional[dict[str, Any]] = None
        self.last_tx_error: Optional[dict[str, Any]] = None
        self.idle = "off"
        self._listen: Optional[ChannelSpec] = None
        self._idle_flag = threading.Event()
        self._scan_band: Optional[tuple[int, int]] = None
        self.spectrum: Optional[_Spectrum] = None


    def start(self) -> None:
        read, write = os.pipe()
        os.set_blocking(read, False)
        os.set_blocking(write, False)
        self._wake_r, self._wake_w = read, write
        self._thread = threading.Thread(target=self._run, name=f"oehoe-sx126x-{self.entry.channel}", daemon=True)
        self._thread.start()

    def submit(self, work: Callable[[], Any], deadline: Optional[float] = None) -> concurrent.futures.Future:
        future: concurrent.futures.Future = concurrent.futures.Future()
        if self.state not in READY_STATES or self._stop.is_set():
            future.set_exception(NotReceiving(f"radio {self.entry.channel} does not receive ({self.state})"))
            return future
        self._requests.put((work, future, deadline))
        self._wake()
        return future

    def _wake(self) -> None:
        with self._wake_lock:
            if self._wake_w >= 0:
                try:
                    os.write(self._wake_w, b"x")
                except OSError:
                    pass

    def idle_changed(self) -> None:
        self._idle_flag.set()
        self._wake()

    def _run_requests(self) -> None:
        while True:
            try:
                work, future, deadline = self._requests.get_nowait()
            except queue.Empty:
                return
            if not future.set_running_or_notify_cancel():
                continue
            if deadline is not None and time.monotonic() > deadline:
                future.set_exception(TimeoutError(f"radio {self.entry.channel} came to it too late"))
                continue
            try:
                future.set_result(work())
            except Exception as exc:
                future.set_exception(exc)
                if isinstance(exc, (chip.ChipError, OSError)):
                    raise

    def _fail_requests(self, why: str) -> None:
        while True:
            try:
                _, future, _ = self._requests.get_nowait()
            except queue.Empty:
                return
            if future.set_running_or_notify_cancel():
                future.set_exception(NotReceiving(why))

    def _close_wake(self) -> None:
        with self._wake_lock:
            for fd in (self._wake_r, self._wake_w):
                if fd >= 0:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
            self._wake_r = self._wake_w = -1

    def stop(self, timeout_s: float = 3.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout_s)

    def set_power(self, on: bool) -> None:
        if on:
            self._powered.set()
        else:
            self._powered.clear()

    def set_channel(self, channel: ChannelSpec) -> None:
        self.target = channel
        self._apply_error = None
        self._applied.clear()
        if self.state in ("error", "no power"):
            self.channel = channel
            self._applied.set()
            return
        self._wanted = channel

    def wait_applied(self, timeout_s: float) -> Optional[str]:
        if not self._applied.wait(timeout_s):
            return "the radio did not take the new settings in time"
        return self._apply_error

    def _run(self) -> None:
        while not self._stop.is_set():
            if not self._powered.is_set():
                self._wait_for_power()
                continue
            try:
                self._open()
                self.state = "receiving" if self.receives else TX_ONLY
                self._wait_off_the_air()
                self._configure(self.channel, receive=self.receives)
                self._high_run = None
                self._reset_stuck()
                if not self.receives:
                    self._idle_flag.clear()
                    self._apply_idle()
                self._must_be(self._modes())
                self.error = ""
                self._loop()
            except _PowerOff:
                continue
            except Exception as exc:
                if not self._powered.is_set():
                    continue
                self._shutdown()
                self.state = "error"
                self.error = f"{type(exc).__name__}: {exc}"
                self.restarts += 1
                now, before = time.monotonic(), self._failed_at
                self._failed_at = now
                wait = RETRY_S if before is not None and now - before < RETRY_AGAIN_S else min(RETRY_FIRST_S, RETRY_S)
                self._repeats.event(HealthEvent(
                    "sx126x_radio_error", "error",
                    f"radio {self.entry.channel} ({self.entry.receiver}): {self.error}; set up again in {wait:.0f} s"))
                self._fail_requests(f"radio {self.entry.channel}: {self.error}")
                if self._wanted is not None:
                    self.channel, self._wanted = self._wanted, None
                    self._applied.set()
                self._pause(wait)
        self.state = "off"
        self._fail_requests(f"radio {self.entry.channel} stopped")
        self._shutdown()
        self._close_wake()

    def _pause(self, seconds: float) -> None:
        deadline = time.monotonic() + seconds
        while not self._stop.is_set() and self._powered.is_set():
            left = deadline - time.monotonic()
            if left <= 0:
                return
            self._stop.wait(min(left, POWER_WAIT_S))

    def _wait_off_the_air(self) -> None:
        while (left := self.backend.on_air_until - time.monotonic()) > 0 and self._requests.empty() and self._powered.is_set():
            if self._stop.wait(min(left, OFF_AIR_LOOK_S)):
                return
            self._quiet_until = time.monotonic() + NOISE_AFTER_TX_S

    def _wait_for_power(self) -> None:
        self.state = "no power"
        self._fail_requests(f"radio {self.entry.channel}: the RF board has no power")
        self._shutdown()
        self.error = "RF_EN is low: the RF board has no power"
        self.chip_mode = ""
        self.rx_gain = None
        self.agc = self.agc_utc = None
        self.agc_history.clear()
        self.noise.clear()
        self.last_noise_sample = None
        self._receiving_since = None
        self._high_run = None
        if self._wanted is not None:
            self.channel, self._wanted = self._wanted, None
            self._applied.set()
        while not self._stop.is_set() and not self._powered.wait(POWER_WAIT_S):
            pass

    def _open(self) -> None:
        transfer, pins, close = self.backend._opener(self.entry)
        self._close = close
        set_wake = getattr(pins, "set_wake", None)
        if set_wake is not None and self._wake_r >= 0:
            set_wake(self._wake_r)
        self.chip = chip.Sx1262(transfer, pins, tcxo_voltage=self.backend.tcxo_voltage,
                                tcxo_delay_ms=self.backend.tcxo_delay_ms,
                                dcdc=self.backend.regulator_of(self.entry.receiver) == "DC-DC",
                                tx_allowed=self.transmitter and self.backend.transmit_on,
                                agc_lock_fix=self.entry.receiver in self.backend.agc_fix_radios,
                                agc_step_fix=self.entry.receiver in self.backend.agc_step_radios,
                                rx_preamble=self.backend.rx_preambles.get(self.entry.receiver),
                                frequency_correction=lambda: self.backend.frequency_corrections[self.entry.receiver])
        errors = self.chip.start()
        self._must_be(STANDBY_MODES)
        if self.chip.agc_lock_fix:
            self.backend._event(HealthEvent(
                "sx126x_agc_lock_fix", "info",
                f"radio {self.entry.channel} sets bit 0 of register 0x08B5 against an AGC that hangs "
                f"(backend option agc_lock_fix, a test)"))
        if not self.chip.agc_step_fix:
            self.backend._event(HealthEvent(
                "sx126x_agc_step_fix", "info",
                f"radio {self.entry.channel} leaves register 0x08A3 as it is after a reset, so its AGC can hang (backend "
                f"option agc_step_fix, a test)"))
        if "follow_stronger" in self.backend.options and (self.transmitter or self._may_follow):
            what = ("holds on to a frame when a stronger one comes over it, as it has a channel of its own" if self.receives
                    else "lets go of a frame when a stronger one comes over it, as the mirror" if self._may_follow
                    else "holds on to a frame when a stronger one comes over it, also as the mirror")
            self.backend._event(HealthEvent(
                "sx126x_follow_stronger", "info",
                f"radio {self.entry.channel} {what} (backend option follow_stronger, a test)"))
        if self.chip.rx_preamble is not None:
            self.backend._event(HealthEvent(
                "sx126x_rx_preamble", "info",
                f"radio {self.entry.channel} listens for a preamble of {self.chip.rx_preamble} symbols, whatever its channel "
                f"says (backend option rx_preamble, a test)"))
        if self.entry.receiver not in self.backend.fine_radios:
            self.backend._event(HealthEvent(
                "sx126x_fine_samples", "info",
                f"radio {self.entry.channel} takes no fine samples (backend option fine_samples, a test)"))
        if self.backend.dcdc and self.entry.receiver in self.backend.ldo_radios:
            self.backend._event(HealthEvent(
                "sx126x_regulator", "info",
                f"radio {self.entry.channel} runs on the LDO, not the DC-DC (backend option ldo, a test)"))
        if errors:
            self._repeats.event(HealthEvent(
                "sx126x_device_errors", "warning",
                f"radio {self.entry.channel}: device errors after the calibration: {', '.join(errors)}"))
        self.device_errors = errors

    def _modes(self) -> tuple[int, ...]:
        if self._rx_channel is not None:
            return (chip.CHIP_MODE_RX,)
        return STANDBY_MODES + ((chip.CHIP_MODE_FS, chip.CHIP_MODE_RX) if self.idle == "spectrum" else ())

    def _must_be(self, modes: tuple[int, ...]) -> None:
        until = time.monotonic() + ANSWER_S
        while (mode := chip.chip_mode(self.chip.status())) not in modes:
            if self._stop.wait(ANSWER_S / 20):
                return
            if time.monotonic() >= until:
                self.chip_mode = chip.CHIP_MODES.get(mode, str(mode))
                if mode not in chip.CHIP_MODES:
                    raise chip.ChipError("the chip does not answer over SPI: is the RF board seated and powered?")
                wanted = " or ".join(chip.CHIP_MODES[m] for m in modes)
                raise chip.ChipError(f"the chip is in mode {self.chip_mode} right after its setup, not {wanted}")

    def _configure(self, channel: ChannelSpec, *, receive: bool = True) -> None:
        p = channel.params
        rx_boost = _rx_boost(channel)
        self.chip.configure(frequency=p.frequency, bandwidth=p.bandwidth, spreading_factor=p.spreading_factor,
                            coding_rate=p.coding_rate, preamble_length=p.preamble_length, sync_word=p.sync_word,
                            rx_boost=rx_boost)
        if not _same_air(channel, self.channel):
            self._forget_normal()
        self.channel = channel
        self._stats_last = (0, 0, 0)
        self.noise.clear()
        self._receiving_since = None
        if receive:
            self.chip.receive()
            self._held_until = None

    def _shutdown(self) -> None:
        if self.chip is not None:
            for step in (self.chip.standby, lambda: self.chip.pins.reset(0)):
                try:
                    step()
                except Exception:
                    pass
            self.chip = None
        if self._close is not None:
            try:
                self._close()
            except Exception:
                pass
            self._close = None

    def _loop(self) -> None:
        clock = time.monotonic
        next_noise = clock() + NOISE_SAMPLE_S
        next_health = clock() + HEALTH_S
        next_fine = clock()
        next_follow = clock()
        while not self._stop.is_set():
            if not self._powered.is_set():
                raise _PowerOff()
            self._run_requests()
            wanted = self._wanted
            if wanted is not None:
                self._wanted = None
                try:
                    self._configure(wanted, receive=self.receives and self._held_until is None)
                except Exception as exc:
                    if not _same_air(wanted, self.channel):
                        self._forget_normal()
                    self.channel = wanted
                    self._apply_error = f"{type(exc).__name__}: {exc}"
                    self._applied.set()
                    raise
                self._applied.set()
                if not self.receives:
                    self._idle_flag.set()
            if self._idle_flag.is_set():
                self._idle_flag.clear()
                self._apply_idle()
            if self._held_until is not None:
                left = self._held_until - clock()
                if left > 0:
                    self.chip.pins.wait_dio1(min(left, 0.05))
                    continue
                self.hold_timeouts += 1
                self.backend._event(HealthEvent(
                    "sx126x_hold_timeout", "warning",
                    f"radio {self.entry.channel} receives again by itself: the transmitter did not let it go in time"))
                self._release()
            if self.idle == "spectrum" and not self.receives:
                self._scan_step()
            else:
                follow = self.follows
                edge = self.chip.pins.wait_dio1(FOLLOW_S if follow else 0.2)
                if edge is not None or self.chip.pins.dio1():
                    self._service(edge)
                if follow and clock() >= next_follow:
                    next_follow = clock() + FOLLOW_S
                    self._follow_sample()
                fine = self.entry.receiver in self.backend.fine_radios
                if fine and self._rx_channel is not None and clock() >= next_fine:
                    next_fine = clock() + FINE_S
                    self._fine_sample()
            now = clock()
            if now >= next_noise:
                next_noise = now + NOISE_SAMPLE_S
                if self._rx_channel is not None:
                    self._sample_noise(now)
            if now >= next_health:
                next_health = now + HEALTH_S
                self._health()


    def _service(self, edge_ns: Optional[int]) -> None:
        irq = self.chip.irq_status()
        if irq & ~chip.IRQ_ALL:
            self._must_be(self._modes())
            irq = self.chip.irq_status() & chip.IRQ_ALL
        if not irq:
            return
        self.irqs += 1
        self._follow_levels.clear()
        if irq & chip.IRQ_HEADER_ERR:
            self.header_errors += 1
            self._after_jump("header error", edge_ns)
            if not irq & chip.IRQ_RX_DONE:
                rssi = self.chip.rssi_inst()
                self.backend._frame(self._rx_frame(b"", rssi, None, None, edge_ns, crc_ok=False, header_error=True),
                                    second=not self.receives)
        if irq & chip.IRQ_CRC_ERR and not irq & chip.IRQ_RX_DONE:
            self.crc_errors += 1
        if irq & chip.IRQ_RX_DONE:
            payload = self.chip.rx_buffer()
            rssi, snr, signal = self.chip.packet_status()
            rate, offset = self.chip.frame_header((self._rx_channel or self.channel).params.bandwidth)
            crc_ok = not irq & chip.IRQ_CRC_ERR
            if crc_ok:
                self.frames += 1
            else:
                self.crc_errors += 1
            self.last_rssi, self.last_snr, self.last_frame_utc = rssi, snr, time.time()
            self.last_coding_rate, self.last_freq_offset = rate, offset
            self._lonely_preambles = 0
            self._after_jump("frame" if crc_ok else "CRC error", edge_ns, len(payload), rate)
            self.backend._frame(self._rx_frame(payload, rssi, snr, signal, edge_ns, crc_ok=crc_ok, coding_rate=rate,
                                               freq_offset=offset), second=not self.receives)
        self.chip.clear_irq(irq)
        self._receiving_since = None
        self._header_since = None

    def _service_pending(self) -> None:
        if self.chip.irq_status() & chip.IRQ_DIO1:
            self._service(None)


    def hold(self, until: float, deadline: Optional[float] = None) -> concurrent.futures.Future:
        return self.submit(lambda: self._hold(until),
                           deadline=time.monotonic() + HOLD_WAIT_S if deadline is None else deadline)

    def release(self) -> None:
        self.submit(self._release)

    def _hold(self, until: float) -> None:
        self._service_pending()
        self.chip.standby_xosc()
        self._held_until = until
        self._header_since = None
        self.holds += 1

    def _release(self) -> None:
        if self._held_until is None:
            return
        self._held_until = None
        self.chip.clear_irq()
        self.chip.receive("after a hold")
        self._receiving_since = None
        self._header_since = None
        self._quiet_until = time.monotonic() + NOISE_AFTER_TX_S

    @property
    def _may_follow(self) -> bool:
        return self.entry.receiver in self.backend.follow_radios

    @property
    def follows(self) -> bool:
        return self._may_follow and not self.receives and self._rx_channel is not None

    @property
    def rssi_offset_db(self) -> float:
        if self.receives:
            return self.channel.rssi_offset_db or 0.0
        return float((self.backend.board.get("rssi_offsets_db") or {}).get(self.entry.receiver, 0.0))

    @property
    def _rx_channel(self) -> Optional[ChannelSpec]:
        if self.receives:
            return self.channel
        return self._listen if self.idle == "receiver" else None

    def _listens(self, ch: ChannelSpec) -> bool:
        rx = self._rx_channel
        return rx is not None and _same_air(ch, rx)

    def _tune(self, ch: ChannelSpec) -> None:
        p = ch.params
        self.chip.configure(frequency=p.frequency, bandwidth=p.bandwidth, spreading_factor=p.spreading_factor,
                            coding_rate=p.coding_rate, preamble_length=p.preamble_length, sync_word=p.sync_word,
                            rx_boost=_rx_boost(self._rx_channel or self.channel), reset_stats=False)

    def _restore(self, tuned: bool) -> None:
        self._header_since = None
        self._follow_levels.clear()
        rx = self._rx_channel
        if rx is None:
            self.chip.standby()
            self.chip.quiet()
            self._scan_band = None
            return
        if tuned:
            self._tune(rx)
            self.chip.receive("after TX or CAD")
        else:
            self.chip.back_to_rx(rx.params.preamble_length)
        self._quiet_until = time.monotonic() + NOISE_AFTER_TX_S


    def _apply_idle(self) -> None:
        mode = self.backend.idle_mode
        listen = self.backend.listen_channel if mode == "receiver" else None
        band = self.backend.spectrum_band if mode == "spectrum" else None
        if (mode == "receiver" and listen is None) or (mode == "spectrum" and band is None):
            mode, listen = "off", None
        before = self._listen if self.idle == "receiver" else None
        if listen is None or before is None or not _same_air(listen, before):
            self._forget_normal()
        self.noise.clear()
        self._receiving_since = None
        self._streak_since = None
        self._high_run = None
        self._reset_stuck()
        if band is not None and (self.idle != "spectrum" or self.spectrum is None
                                 or (self.spectrum.low_hz, self.spectrum.high_hz) != band):
            self.spectrum = _Spectrum(*band)
        self.idle, self._listen = mode, listen
        self._enter_idle()
        self.state = IDLE_STATES[mode]

    def _enter_idle(self) -> None:
        self.chip.standby()
        self.chip.quiet()
        self._scan_band = None
        if self.idle == "receiver" and self._listen is not None:
            self._tune(self._listen)
            self.chip.receive("another mode")

    def _setup_again(self) -> list[str]:
        errors = self.chip.start()
        self.device_errors = errors
        self._configure(self.channel, receive=self.receives)
        if not self.receives:
            self._enter_idle()
        return errors

    def _scan_step(self) -> None:
        spectrum = self.spectrum
        if spectrum is None:
            return
        index, frequency = spectrum.next()
        band = chip.image_band(frequency)
        if band is None:
            spectrum.add(index, [])
            return
        if band != self._scan_band:
            self.chip.configure_scan(frequency=frequency, bandwidth=spectrum.step_hz, rx_boost=_rx_boost(self.channel))
            self._scan_band = band
        self.chip.scan_to(frequency)
        self.chip.wait_busy()
        if self._stop.wait(SPECTRUM_SETTLE_S):
            return
        values = []
        for i in range(SPECTRUM_SAMPLES):
            if i:
                time.sleep(SPECTRUM_SAMPLE_GAP_S)
            values.append(self.chip.rssi_inst())
        spectrum.add(index, values)

    def _wait_irq(self, mask: int, deadline: float) -> int:
        while True:
            irq = self.chip.irq_status()
            if irq & mask:
                return irq
            left = deadline - time.monotonic()
            if left <= 0 or self._stop.is_set():
                return irq
            self.chip.pins.wait_dio1(min(left, 0.05))

    @staticmethod
    def cad_settings(ch: ChannelSpec, params: Optional[CadParams]) -> tuple[int, int, int, float]:
        p = ch.params
        params = params or CadParams()
        code = params.symbol_code if params.symbol_code in CAD_SYMBOLS else 0x02
        det_peak = params.det_peak or CAD_DET_PEAK.get(p.spreading_factor, 22)
        det_min = params.det_min or CAD_DET_MIN
        symbol_s = (1 << p.spreading_factor) / p.bandwidth
        return code, det_peak, det_min, 2 * CAD_SYMBOLS[code] * symbol_s + 0.1

    def _note_header(self, irq: int, now: float) -> None:
        if not irq & chip.IRQ_HEADER_VALID:
            self._header_since = None
        elif self._header_since is None:
            self._header_since = now


    def _header_time_s(self) -> float:
        p = (self._rx_channel or self.channel).params
        return (max(p.preamble_length, FOLLOW_PREAMBLE) + 4.25 + 8 + 4) * symbol_time_ms(p.spreading_factor, p.bandwidth) / 1000.0

    def _reception_under_way(self, irq: int, now: float) -> bool:
        if irq & chip.IRQ_HEADER_VALID:
            self._preamble_since = None
            return self._header_fresh(time.time())
        if not irq & chip.IRQ_PREAMBLE_DETECTED:
            self._preamble_since = None
            return False
        if self._preamble_since is None:
            self._preamble_since = now
        if now - self._preamble_since <= self._header_time_s():
            return True
        self.chip.clear_irq(chip.IRQ_PREAMBLE_DETECTED)
        self._preamble_since = self._receiving_since = None
        self.preambles_without_frame += 1
        self._lonely_preambles += 1
        return False

    def _follow_sample(self) -> None:
        irq = self.chip.irq_status()
        if irq & chip.IRQ_DIO1:
            self._follow_levels.clear()
            return
        now = time.monotonic()
        self._note_header(irq, time.time())
        if not self._reception_under_way(irq, now):
            self._follow_levels.clear()
            return
        value = self.chip.rssi_inst()
        if value <= RSSI_NONE_DBM:
            return
        levels = self._follow_levels
        levels.append(value)
        if len(levels) < FOLLOW_BEFORE[0] + FOLLOW_SAMPLES:
            return
        before = statistics.median(list(levels)[:-FOLLOW_SAMPLES])
        after = min(list(levels)[-FOLLOW_SAMPLES:])
        if after < before + FOLLOW_RISE_DB:
            return
        if self._holds_on(now):
            levels.clear()
            self.follow_held += 1
            return
        self.chip.standby_xosc()
        ended = self.chip.irq_status() & chip.IRQ_DIO1
        if ended:
            self._service_pending()
        self.chip.clear_irq()
        self.chip.receive("after a stronger frame")
        levels.clear()
        self._preamble_since = self._receiving_since = self._header_since = None
        if ended:
            return
        self._jumped_at = now
        self._follow_misses += 1
        self.follow_jumps += 1
        self.follow_log.append({"utc": round(time.time(), 3), "before_dbm": before, "after_dbm": after,
                                "header": bool(irq & chip.IRQ_HEADER_VALID), "then": None, "began_ms": None})

    def _holds_on(self, now: float) -> bool:
        if self._follow_misses >= FOLLOW_MISSES:
            self._follow_misses = 0
            self._follow_rest_until = now + FOLLOW_REST_S
            self.backend._event(HealthEvent(
                "sx126x_follow_held", "info",
                f"radio {self.entry.channel} let go of a frame {FOLLOW_MISSES} times in a row without a stronger one after it: "
                f"something else makes the level rise, so for {FOLLOW_REST_S / 60:g} minutes it holds on to what it receives "
                f"(since the start: let go {self.follow_jumps} times, {self.follow_frames} stronger frames)"))
        return now < self._follow_rest_until

    def _after_jump(self, what: str, edge_ns: Optional[int], length: int = 0, rate: Optional[int] = None) -> None:
        if self._jumped_at is None:
            return
        after_s = (edge_ns / 1e9 if edge_ns else time.monotonic()) - self._jumped_at
        self._jumped_at = None
        if after_s > self._longest_frame_s():
            return
        p = (self._rx_channel or self.channel).params
        symbol = symbol_time_ms(p.spreading_factor, p.bandwidth)
        if what == "header error":
            took = (p.preamble_length + 4.25 + 8) * symbol
        else:
            took = airtime_ms(length, p.spreading_factor, p.bandwidth, rate or p.coding_rate, p.preamble_length)
        began = after_s * 1000.0 - took
        self.follow_log[-1].update(then=what, began_ms=round(began))
        shorter = max(0, p.preamble_length - FOLLOW_SHORT_PREAMBLE) * symbol
        longer = max(0, FOLLOW_PREAMBLE - p.preamble_length) * symbol
        if -(shorter + FOLLOW_BEGAN_MS) <= began <= longer + FOLLOW_BEGAN_MS:
            self._follow_misses = 0
            self.follow_frames += what == "frame"

    def _header_fresh(self, now: float) -> bool:
        since = self._header_since
        return since is not None and now - since <= self._longest_frame_s()

    def _frame_coming_in(self, ch: ChannelSpec, tuned: bool) -> Optional["_Radio"]:
        now = time.time()
        if not tuned:
            irq = self.chip.irq_status()
            if irq & chip.IRQ_DIO1:
                self._service(None)
                irq = self.chip.irq_status()
            self._note_header(irq, now)
            if irq & chip.IRQ_HEADER_VALID and not self.stuck and self._header_fresh(now):
                return self
        for radio in list(self.backend.radios.values()):
            if radio is self or radio.stuck:
                continue
            rx = radio._rx_channel
            if rx is None or not _same_air(ch, rx):
                continue
            try:
                utc, _, irq = radio.fine[-1]
            except IndexError:
                continue
            if irq & chip.IRQ_HEADER_VALID and now - utc <= FRAME_SAMPLE_AGE_S and radio._header_fresh(now):
                return radio
        return None

    def _busy_by_frame(self, ch: ChannelSpec, tuned: bool) -> Optional[CadOutcome]:
        radio = self._frame_coming_in(ch, tuned)
        if radio is None:
            return None
        self.busy_by_frame += 1
        if radio is self:
            self.busy_by_own_frame += 1
        return CadOutcome(enabled=True, detected=True, reason="busy", duration_ms=0.0,
                          noisefloor_dbm=self.backend.noise_floor_dbm(self.channel.id), started_utc=time.time(),
                          radio=self.entry.channel, frame_on=radio.entry.channel)

    def _cad_steps(self, ch: ChannelSpec, params: Optional[CadParams]) -> CadOutcome:
        code, det_peak, det_min, longest = self.cad_settings(ch, params)
        began, began_utc = time.monotonic(), time.time()
        self.chip.start_cad(symbol_code=code, det_peak=det_peak, det_min=det_min)
        irq = self._wait_irq(chip.IRQ_CAD_DONE, began + longest)
        self.backend.board_events.append((began_utc, time.time(), "CAD"))
        duration = round((time.monotonic() - began) * 1000.0, 1)
        self.cads += 1
        noise = self.backend.noise_floor_dbm(self.channel.id)
        how = {"started_utc": began_utc, "symbols": CAD_SYMBOLS[code], "det_peak": det_peak, "det_min": det_min,
               "settings_from": "oeHoe" if params is None else "OpenHop", "radio": self.entry.channel}
        if not irq & chip.IRQ_CAD_DONE:
            outcome = CadOutcome(enabled=True, reason="cad_timeout", duration_ms=duration, noisefloor_dbm=noise, **how)
        else:
            detected = bool(irq & chip.IRQ_CAD_DETECTED)
            if detected:
                self.cad_busy += 1
            outcome = CadOutcome(enabled=True, detected=detected, reason="busy" if detected else "clear",
                                 duration_ms=duration, noisefloor_dbm=noise, **how)
        self.cad_durations.append(duration)
        self.last_cad = {"utc": began_utc, "outcome": outcome.reason, "duration_ms": duration, "channel": ch.id,
                         **{k: how[k] for k in ("symbols", "det_peak", "det_min", "settings_from")}}
        return outcome

    def _cad(self, ch: ChannelSpec, params: Optional[CadParams]) -> CadOutcome:
        self._service_pending()
        tuned = not self._listens(ch)
        busy = self._busy_by_frame(ch, tuned)
        if busy is not None:
            return busy
        try:
            if tuned:
                self._tune(ch)
            return self._cad_steps(ch, params)
        finally:
            self._restore(tuned)

    def _lbt(self, ch: ChannelSpec, tuned: bool) -> LbtOutcome:
        if tuned:
            self.chip.receive("LBT")
            self.chip.wait_busy()
            time.sleep(LBT_SETTLE_S)
        rssi = self.chip.rssi_inst() + self.rssi_offset_db + self.backend.gain_offset_db
        threshold = float(ch.energy_threshold_dbm)
        return LbtOutcome(enabled=True, passed=rssi <= threshold, rssi_dbm=round(rssi, 1), threshold_dbm=threshold)

    def _dropped(self, error: str, cad: Optional[CadOutcome], lbt: Optional[LbtOutcome]) -> TxResult:
        self.tx_dropped += 1
        return TxResult(TX_DROPPED, cad=cad, lbt=lbt, error=error)

    def _transmit(self, ch: ChannelSpec, payload: bytes, level: int, others: list["_Radio"], start_by: float,
                  cad_params: Optional[CadParams] = None, checks: Optional[dict[str, Any]] = None) -> TxResult:
        checks = {} if checks is None else checks
        p = ch.params
        airtime = airtime_ms(len(payload), p.spreading_factor, p.bandwidth, p.coding_rate, p.preamble_length)
        chip_timeout = airtime / 1000.0 * TX_TIMEOUT_FACTOR + TX_TIMEOUT_MARGIN_S
        tuned = False
        moved = False
        lbt: Optional[LbtOutcome] = None
        cad: Optional[CadOutcome] = None
        asked: list[tuple[_Radio, concurrent.futures.Future]] = []
        try:
            self._service_pending()
            tuned = not self._listens(ch)
            if ch.cad_enabled:
                cad = self._busy_by_frame(ch, tuned)
                if cad is not None:
                    self.tx_blocked += 1
                    return TxResult(TX_BLOCKED, cad=cad, error=f"CAD: {cad.reason}, a frame comes in")
            if tuned:
                moved = True
                self._tune(ch)
            if ch.energy_threshold_dbm is not None:
                lbt = checks["lbt"] = self._lbt(ch, tuned)
                if not lbt.passed:
                    self.tx_blocked += 1
                    return TxResult(TX_BLOCKED, lbt=lbt, error=f"energy {lbt.rssi_dbm} dBm above {lbt.threshold_dbm:g} dBm")
            if ch.cad_enabled:
                moved = True
                cad = checks["cad"] = self._cad_steps(ch, cad_params)
                if cad.reason != "clear":
                    self.tx_blocked += 1
                    return TxResult(TX_BLOCKED, cad=cad, lbt=lbt, error=f"CAD: {cad.reason}")
            checked = time.monotonic() if (lbt is not None or cad is not None) else None
            if time.monotonic() > start_by or self._stop.is_set():
                return self._dropped("too late to start the transmitter", cad, lbt)
            limit = time.monotonic() + HOLD_WAIT_S if checked is None else checked + HOLD_FRESH_S
            until = time.monotonic() + HOLD_WAIT_S + chip_timeout + TX_WAIT_MARGIN_S + HOLD_MARGIN_S
            self.backend.on_air_until = until
            asked = [(radio, radio.hold(until, deadline=limit)) for radio in others]
            stale = (f"the other radios did not stop receiving within {HOLD_FRESH_S * 1000:.0f} ms of the "
                     f"{'CAD' if cad is not None else 'LBT'}: that check is too old, nothing sent")
            for radio, future in asked:
                try:
                    future.result(max(0.0, limit - time.monotonic()))
                except NotReceiving:
                    continue
                except Exception as exc:
                    for _, waiting in asked:
                        waiting.cancel()
                    late = isinstance(exc, (concurrent.futures.TimeoutError, TimeoutError))
                    if late and checked is not None:
                        return self._dropped(stale, cad, lbt)
                    self.tx_errors += 1
                    why = "no answer" if late else exc
                    return TxResult(TX_ERROR, cad=cad, lbt=lbt,
                                    error=f"radio {radio.entry.channel} did not stop receiving ({why}): nothing sent")
            if checked is not None and time.monotonic() > checked + HOLD_FRESH_S:
                return self._dropped(stale, cad, lbt)
            if time.monotonic() > start_by or self._stop.is_set():
                return self._dropped("too late to start the transmitter", cad, lbt)
            duty, hp_max = PA_SETTINGS[level]
            tx_began_utc = time.time()
            moved = True
            self.chip.start_tx(payload, bandwidth=p.bandwidth, preamble_length=p.preamble_length,
                               pa_duty_cycle=duty, hp_max=hp_max, timeout_s=chip_timeout)
            began = time.monotonic()
            irq = self._wait_irq(chip.IRQ_TX, began + chip_timeout + TX_WAIT_MARGIN_S)
            took = round((time.monotonic() - began) * 1000.0, 1)
            if not irq & chip.IRQ_TX:
                self.chip.standby_xosc()
            self.backend.last_tx_utc = time.time()
            self.backend.board_events.append((tx_began_utc, self.backend.last_tx_utc, "transmission"))
            self.backend.on_air_until = 0.0
            for radio, _ in asked:
                radio.release()
            asked = []
            self.last_tx = {"channel": ch.id, "bytes": len(payload), "level_dbm": level,
                            "tx_power_dbm": p.tx_power, "airtime_ms": round(airtime, 1), "took_ms": took,
                            "utc": time.time(), "done": bool(irq & chip.IRQ_TX_DONE)}
            if irq & chip.IRQ_TX_DONE:
                self.tx_sent += 1
                return TxResult(TX_SENT, airtime_ms=airtime, cad=cad, lbt=lbt)
            self.tx_errors += 1
            if irq & chip.IRQ_TIMEOUT:
                return TxResult(TX_ERROR, cad=cad, lbt=lbt, error=f"the chip ended the transmission at its "
                                                                  f"time-out ({chip_timeout:.2f} s)")
            if self._stop.is_set():
                return TxResult(TX_ERROR, cad=cad, lbt=lbt, error="oeHoe stopped during the transmission")
            raise chip.ChipError(f"no end of the transmission within {chip_timeout + TX_WAIT_MARGIN_S:.2f} s")
        finally:
            try:
                if moved:
                    self._restore(tuned)
            finally:
                self.backend.on_air_until = 0.0
                for radio, _ in asked:
                    radio.release()

    def _rx_frame(self, payload: bytes, rssi: float, snr: Optional[float], signal: Optional[float],
                  edge_ns: Optional[int], *, crc_ok: bool, header_error: bool = False,
                  coding_rate: Optional[int] = None, freq_offset: Optional[float] = None) -> RxFrame:
        p = (self._rx_channel or self.channel).params
        received_at = edge_ns / 1e9 if edge_ns else time.monotonic()
        return RxFrame(payload=payload, frequency=p.frequency, bandwidth=p.bandwidth,
                       spreading_factor=p.spreading_factor, rssi=rssi, snr=snr, crc_ok=crc_ok,
                       coding_rate=coding_rate, source=self.entry.receiver, received_at=received_at,
                       signal_rssi=signal, received_utc=time.time() - (time.monotonic() - received_at),
                       header_error=header_error, freq_offset_hz=freq_offset,
                       freq_correction_hz=self.chip.correction_hz, second=not self.receives)

    def _sample_noise(self, now: float) -> None:
        irq = self.chip.irq_status()
        if irq & chip.IRQ_DIO1:
            self._service(None)
            return
        self._note_header(irq, time.time())
        if irq & (chip.IRQ_PREAMBLE_DETECTED | chip.IRQ_HEADER_VALID):
            if self._receiving_since is None:
                self._receiving_since = now
            elif now - self._receiving_since > self._longest_frame_s():
                self.chip.clear_irq(chip.IRQ_PREAMBLE_DETECTED | chip.IRQ_HEADER_VALID)
                self._receiving_since = None
                self._header_since = None
                self.preambles_without_frame += 1
                self._lonely_preambles += 1
            return
        if now < self._quiet_until:
            return
        value = self.chip.rssi_inst()
        self.noise.append(value)
        self.recent.append((time.time(), value))
        self.last_noise_sample = value
        self._check_stuck(now)

    def _fine_sample(self) -> None:
        irq = self.chip.irq_status()
        now, mono = time.time(), time.monotonic()
        value = self.chip.rssi_inst()
        self.fine.append((now, value, irq))
        self._note_header(irq, now)
        self._watch_fine(now, value, mono)

    def _watch_fine(self, now: float, value: float, mono: float) -> None:
        normal = self._normal_floor()
        run = self._high_run
        if normal is None or value < normal + STUCK_RISE_DB:
            self._high_run = None
            if normal is not None and self._judging:
                self._came_back = True
            if normal is not None and run is not None and run["hangs"]:
                self._hang_over(run, now)
            return
        if run is None:
            need = math.ceil(self._longest_frame_s() / FINE_S)
            run = self._high_run = {"since": now, "samples": 0, "fresh": 0, "window": collections.deque(maxlen=need),
                                    "hangs": False, "stepped": False}
        run["last"] = now
        run["samples"] += 1
        run["fresh"] += 1
        run["window"].append(value)
        if run["hangs"]:
            run["lowest"] = min(run["lowest"], value)
        more = run["fresh"] - run["window"].maxlen
        if more >= 0 and more % HANG_LOOK_AGAIN == 0 and (self._judging or not run["hangs"]):
            agc, lowest = self.chip.agc_registers(), min(run["window"])
            if self._hang_signs(lowest, agc) and self._hang_signs(statistics.median(run["window"]), agc):
                if not run["hangs"]:
                    run["hangs"], run["lowest"] = True, lowest
                    self.hangs += 1
                    self._hang_event(HealthEvent(
                        "sx126x_receiver_hangs", "info",
                        f"radio {self.entry.channel}: its fine samples show a receiver that hangs: {run['samples']} in a "
                        f"row at least {STUCK_RISE_DB:g} dB above its normal {normal:.1f} dBm, the lowest "
                        f"{run['lowest']:.1f} dBm, AGC registers {_agc_text(agc)}; {self._context()}. "
                        f"{self._fine_note(normal)}"))
                if self._judging and not self._header_fresh(now):
                    self._judge(mono, lowest, normal)
        if run["hangs"]:
            self._fast_step(run, now, mono, normal)

    def _fast_step(self, run: dict[str, Any], now: float, mono: float, normal: float) -> None:
        if run["stepped"] or self._judging or self._header_fresh(now):
            return
        if self._real_signal:
            self._reset_stuck()
        if self._stuck_done:
            return
        if self._high_since is None:
            self._high_since = mono - (now - run["since"])
        run["stepped"] = self._stuck_step(mono, run["lowest"], normal, seen=f", seen in {run['samples']} fine samples",
                                          unless_frame=True)

    def _hang_over(self, run: dict[str, Any], now: float) -> None:
        mine = [(a, b, what) for a, b, what in list(self.backend.board_events)
                if what == "transmission" or self.transmitter]
        ended = [what for a, b, what in mine if b >= run["last"] and a <= now]
        through = collections.Counter(what for a, b, what in mine if a >= run["since"] and b < run["last"])
        if self.last_stuck is not None and run["last"] <= self.last_stuck["utc"] <= now:
            by = f"after {self.last_stuck['step']}"
        else:
            by = f"after a {ended[-1]}" if ended else "by itself"
        went = " and ".join(f"{n} {what}{'' if n == 1 else 's'}" for what, n in sorted(through.items()))
        lasted = round(now - run["since"], 1)
        self.last_hang = {"utc": run["since"], "lasted_s": lasted, "samples": run["samples"],
                          "lowest_dbm": run["lowest"], "ended": by, "went_through": dict(through)}
        self._hang_event(HealthEvent(
            "sx126x_receiver_hang_over", "info",
            f"radio {self.entry.channel} no longer hangs, {by}: {lasted:.1f} s after the rise at "
            f"{_utc_text(run['since'])} ({run['samples']} fine samples, the lowest {run['lowest']:.1f} dBm)"
            f"{f'; it went on through {went}' if went else ''}; AGC registers {_agc_text(self.chip.agc_registers())}"))

    def _hang_since(self) -> Optional[float]:
        run = self._high_run
        return run["since"] if run is not None and run["hangs"] else None

    def _longest_frame_s(self) -> float:
        p = (self._rx_channel or self.channel).params
        return airtime_ms(255, p.spreading_factor, p.bandwidth, p.coding_rate, p.preamble_length) / 1000.0 + 1.0

    def _health(self) -> None:
        status = self.chip.status()
        mode = chip.chip_mode(status)
        self.chip_mode = chip.CHIP_MODES.get(mode, str(mode))
        if mode in chip.CHIP_MODES:
            self._add_stats(self.chip.stats(), mode in self._modes())
        self._repeats.over()
        if self._rx_channel is None:
            self._health_standby(mode)
            return
        if mode != chip.CHIP_MODE_RX:
            self._repeats.event(HealthEvent(
                "sx126x_not_receiving", "warning",
                f"radio {self.entry.channel} was in chip mode {self.chip_mode}, not RX: set up again"))
            self.restarts += 1
            self._setup_again()
            self._must_be(self._modes())
            self._read_rx_gain()
            self._read_agc()
            return
        self._read_rx_gain()
        self._read_agc(check=True)
        self._learn_normal()
        self._tell_left_out()
        errors = self.chip.device_errors()
        self.device_errors = chip.device_error_names(errors) if errors else []
        if errors:
            self.device_error_reports += 1
            self._repeats.event(HealthEvent(
                "sx126x_device_errors", "warning",
                f"radio {self.entry.channel}: device errors {', '.join(self.device_errors)}"))
            self.chip.clear_device_errors()

    def _health_standby(self, mode: int) -> None:
        if mode not in self._modes():
            what = "measuring the spectrum" if self.idle == "spectrum" else "transmitter only"
            self._repeats.event(HealthEvent(
                "sx126x_not_standby", "warning",
                f"radio {self.entry.channel} ({what}) was in chip mode {self.chip_mode}, not "
                f"{'standby or RX' if self.idle == 'spectrum' else 'standby'}: set up again"))
            self.restarts += 1
            self._setup_again()
            self._must_be(self._modes())
            return
        errors = self.chip.device_errors()
        self.device_errors = chip.device_error_names(errors) if errors else []
        if errors:
            self.device_error_reports += 1
            self._repeats.event(HealthEvent(
                "sx126x_device_errors", "warning",
                f"radio {self.entry.channel}: device errors {', '.join(self.device_errors)}"))
            self.chip.clear_device_errors()

    def _add_stats(self, counts: tuple[int, int, int], runs: bool) -> None:
        steps = ((now - last) % 65536 if runs or now >= last else now for now, last in zip(counts, self._stats_last))
        self.chip_stats = tuple(total + step for total, step in zip(self.chip_stats or (0, 0, 0), steps))
        self._stats_last = counts

    def _read_rx_gain(self) -> None:
        value = self.chip.read_register(chip.REG_RX_GAIN, 1)[0]
        self.rx_gain = f"0x{value:02X}"
        if value == chip.RX_GAIN_POWER_SAVING and _rx_boost(self._rx_channel or self.channel):
            self._repeats.event(HealthEvent(
                "sx126x_rx_gain", "warning",
                f"radio {self.entry.channel}: the register of its RX gain (0x08AC) is {self.rx_gain}, not "
                f"0x{chip.RX_GAIN_BOOSTED:02X} as it was set: until its next setup it can hear less"))

    def _read_agc(self, *, check: bool = False) -> None:
        if check and self.chip.agc_lock_fix:
            clear, failed = self.chip.agc_fix_found_clear["check"], self.chip.agc_fix_failed
            self.chip.set_agc_lock_fix("check")
            if self.chip.agc_fix_failed > failed:
                self.backend._event(HealthEvent(
                    "sx126x_agc_lock_fix_failed", "warning",
                    f"radio {self.entry.channel}: bit 0 of register 0x08B5 did not hold after "
                    f"{chip.AGC_FIX_TRIES} writes ({self.chip.agc_fix_failed} times since the start)"))
            elif self.chip.agc_fix_found_clear["check"] > clear and _power_of_ten(self.chip.agc_fix_found_clear["check"]):
                self.backend._event(HealthEvent(
                    "sx126x_agc_lock_fix_gone", "info",
                    f"radio {self.entry.channel}: bit 0 of register 0x08B5 was gone at the check and is set again "
                    f"({self.chip.agc_fix_found_clear['check']} times since the start)"))
        if check:
            self.chip.set_agc_step_fix("check")
        self.agc = self.chip.agc_registers()
        self.agc_utc = time.time()
        if check:
            self.agc_history.append((self.agc_utc, self.agc["0x08BF"]))


    def _normal_floor(self) -> Optional[float]:
        floors = list(self._normal_floors)
        return round(statistics.median(floors), 1) if len(floors) >= STUCK_NORMAL_MIN else None

    @property
    def stuck(self) -> Optional[bool]:
        if self.state not in READY_STATES or self._rx_channel is None or self._normal_floor() is None:
            return None
        return self._stuck_flag

    def _reset_stuck(self) -> None:
        self._high_since = self._level_before = None
        self._stuck_done = self._stuck_rounds = self._incident_steps = 0
        self._stuck_next = 0.0
        self._judging = self._real_signal = self._stuck_flag = False

    def _learn_normal(self) -> None:
        floor = self.noise_floor()
        normal = self._normal_floor()
        if normal is None:
            self._reset_stuck()
            if floor is not None:
                with self._floors_lock:
                    self._normal_floors.append(floor)
            return
        if floor is not None and self._high_since is None and not self._judging and floor < normal + STUCK_RISE_DB:
            with self._floors_lock:
                self._normal_floors.append(floor)

    def _forget_normal(self) -> None:
        with self._floors_lock:
            self._normal_floors.clear()
            self._normal_base = None

    def move_normal(self, before_db: float, after_db: float) -> tuple[Optional[float], Optional[float]]:
        with self._floors_lock:
            before = self._normal_floor()
            floors = list(self._normal_floors)
            if floors and after_db != before_db:
                level = statistics.median(floors)
                if self._normal_base is None or before_db <= self._normal_base[0]:
                    self._normal_base = (before_db, level)
                base_db, base = self._normal_base
                bandwidth = (self._rx_channel or self.channel).params.bandwidth
                move = floor_behind(base, after_db - base_db, bandwidth) - level
                self._normal_floors = collections.deque((round(f + move, 1) for f in floors), maxlen=STUCK_NORMAL_WINDOW)
            return before, self._normal_floor()

    def _check_stuck(self, now: float) -> None:
        normal = self._normal_floor()
        if normal is None:
            self._streak_since = None
            return
        samples = list(self.noise)
        if samples and samples[-1] >= normal + STUCK_RISE_DB:
            if self._streak_since is None:
                self._streak_since = now
        else:
            self._streak_since = None
        if self._judging:
            if len(samples) >= STUCK_LEVEL_MIN:
                self._judge(now, statistics.median(samples), normal)
            return
        run = samples[-STUCK_RUN:]
        if len(run) < STUCK_RUN:
            return
        if min(run) < normal + STUCK_RISE_DB:
            level = statistics.median(run[-STUCK_LEVEL_MIN:])
            if self._high_since is not None and level < normal + STUCK_RISE_DB:
                lasted = now - self._high_since
                if self._incident_steps or lasted >= STUCK_REPORT_S:
                    self._stuck_end("is normal again by itself", level, normal, lasted)
                self._reset_stuck()
            return
        if self._high_since is None:
            self._high_since = now if self._streak_since is None else self._streak_since
        spread = max(run) - min(run)
        if spread <= STUCK_SPREAD_DB and now >= self._stuck_next:
            self._stuck_step(now, statistics.median(run), normal, spread=spread)

    def _judge(self, now: float, level: float, normal: float) -> None:
        self._judging = False
        action = STUCK_STEPS[self._stuck_done - 1]
        lasted = now - (self._high_since if self._high_since is not None else now)
        if level < normal + STUCK_RISE_DB:
            self._stuck_end(f"receives again after {action}", level, normal, lasted)
            self._reset_stuck()
            return
        if self._hang_signs(level, self.chip.agc_registers()):
            self._still_hangs(now, level, normal, lasted, action)
            return
        before = level if self._level_before is None else self._level_before
        same = abs(level - before) <= STUCK_SAME_DB
        if same or self._real_signal:
            wait = self._next_round(now)
            self._stuck_done %= len(STUCK_STEPS)
            self._stuck_flag = False
            self._real_signal = True
            why = (f"Before the step {before:.1f} dBm, so most likely a real signal, not a receiver that hangs" if same
                   else f"Before the step {before:.1f} dBm; most likely still the real signal found before")
            self._stuck_end(f"keeps its noise after {action}", level, normal, lasted, kind="sx126x_real_signal",
                            note=f"{why}; {STUCK_STEPS[self._stuck_done]} only after {wait:.0f} s if it stays high",
                            outcome=f"keeps its noise after {action}: most likely a real signal")
            return
        if self._stuck_done < len(STUCK_STEPS):
            self._stuck_step(now, level, normal)
            return
        wait = self._next_round(now)
        self._stuck_end(f"still does not receive after all {len(STUCK_STEPS)} steps", level, normal, lasted,
                        kind="sx126x_stuck_receiver", severity="warning", note=f"They start again in {wait:.0f} s")
        self._stuck_done = 0

    def _still_hangs(self, now: float, level: float, normal: float, lasted: float, action: str) -> None:
        self._real_signal = False
        if not self._came_back and self._stuck_done < len(STUCK_STEPS) and now >= self._stuck_next:
            self._stuck_step(now, level, normal)
            return
        if self._came_back:
            self._stuck_end(f"hangs again after {action}", level, normal, lasted, kind="sx126x_stuck_receiver",
                            note=f"The step had brought it back; {STUCK_STEPS[0]} again as long as it hangs")
        elif self._stuck_done == len(STUCK_STEPS):
            wait = self._next_round(now, HANG_RETRY_S)
            self._stuck_end(f"still does not receive after all {len(STUCK_STEPS)} steps", level, normal, lasted,
                            kind="sx126x_stuck_receiver", severity="warning",
                            note=f"{STUCK_STEPS[0]} again as long as it hangs, the other steps not within {wait:.0f} s")
        else:
            self._stuck_end(f"still hangs after {action}", level, normal, lasted, kind="sx126x_stuck_receiver",
                            note=f"{STUCK_STEPS[0]} again as long as it hangs")
        self._stuck_done = 0
        if self._high_run is not None:
            self._high_run["stepped"] = False

    def _hang_signs(self, level: float, agc: dict[str, str]) -> bool:
        low, high = HANG_LEVEL_DBM
        wider = 10 * math.log10((self._rx_channel or self.channel).params.bandwidth / HANG_LEVEL_BANDWIDTH)
        return low <= level - wider <= high and chip.agc_gain_step(agc["0x08BF"]) == chip.GAIN_STEP_LOWEST

    def _next_round(self, now: float, waits: tuple[float, ...] = STUCK_RETRY_S) -> float:
        self._stuck_rounds += 1
        wait = waits[min(self._stuck_rounds, len(waits)) - 1]
        self._stuck_next = now + wait
        return wait

    def _stuck_step(self, now: float, level: float, normal: float, *, spread: Optional[float] = None,
                    seen: str = "", unless_frame: bool = False) -> bool:
        step = self._stuck_done
        action = STUCK_STEPS[step]
        first = not self._incident_steps
        irq = self.chip.irq_status() if unless_frame else 0
        before = self._look()
        if unless_frame and self._frame_began(irq):
            return False
        context = self._context()
        rose = self._rise_note(normal) if first else ""
        fine = self._fine_note(normal) if first else ""
        history = runs_text(list(self.recent), lambda v: f"{v:.1f}") if first else ""
        agc_history = runs_text(list(self.agc_history), str) if first else ""
        errors = self._stuck_action(step)
        after = self._rssi_series()
        agc_after = self.chip.agc_registers()
        self._came_back = any(RSSI_NONE_DBM < v < normal + STUCK_RISE_DB for v in after)
        self.noise.clear()
        run = self._high_run
        if run is not None:
            run["fresh"] = 0
            run["window"].clear()
        self._receiving_since = None
        self._stuck_done = step + 1
        self._judging = True
        self._level_before = level
        self._incident_steps += 1
        self.stuck_steps += 1
        if not self._real_signal:
            self._stuck_flag = True
        what = "keeps a high noise, most likely a real signal" if self._real_signal else "seems to hang"
        flat = seen if spread is None else f", the last {STUCK_RUN} samples within {spread:.1f} dB"
        text = (f"radio {self.entry.channel} {what}: noise {level:.1f} dBm, {level - normal:.1f} dB above its normal "
                f"{normal:.1f} dBm{flat}; {context}; step {step + 1} of {len(STUCK_STEPS)}: {action}. "
                f"Before: {_look_text(before)}. After: GetRssiInst {_dbm_list(after)}, AGC registers {_agc_text(agc_after)}")
        if errors:
            text += f"; device errors after it: {', '.join(errors)}"
        if rose:
            text += f". {rose}"
        if fine:
            text += f". {fine}"
        if history:
            text += f". GetRssiInst per sample (about 1 s), the last {len(self.recent)}: {history}"
        if agc_history:
            text += f". The state of the AGC (0x08BF-0x08C0) at the last {len(self.agc_history)} checks: {agc_history}"
        logged = self._hang_event(HealthEvent("sx126x_real_signal", "info", text) if self._real_signal else
                                  HealthEvent("sx126x_stuck_receiver", "warning", text))
        self.last_stuck = {"utc": time.time(), "step": action, "step_number": step + 1, "first": first,
                           "noise_dbm": level, "normal_dbm": normal, "spread_db": spread, "context": context,
                           "before": before, "after": after, "agc_after": agc_after, "errors": errors,
                           "rose": rose or None,
                           "fine": fine or None, "outcome": None, "logged": logged}
        return True

    def _context(self) -> str:
        now = time.time()
        parts = [f"regulator {self.backend.regulator_of(self.entry.receiver)}"
                 + ("" if self.entry.receiver in self.backend.fine_radios else ", no fine samples")
                 + (", bit 0 of 0x08B5 set (agc_lock_fix)" if self.entry.receiver in self.backend.agc_fix_radios
                    else "")
                 + ("" if self.entry.receiver in self.backend.agc_step_radios
                    else ", 0x08A3 not as ST sets it (agc_step_fix)"),
                 f"receive attenuator {self.backend.gain_offset_db:g} dB",
                 f"last frame {now - self.last_frame_utc:.0f} s ago" if self.last_frame_utc else
                 "no frame since the start"]
        tx = self.backend.last_tx_utc
        parts.append(f"last transmission of the board {now - tx:.1f} s ago" if tx else
                     "no transmission of the board since the start")
        p = (self._rx_channel or self.channel).params
        for other in list(self.backend.radios.values()):
            rx = other._rx_channel
            if other is self or rx is None:
                continue
            floor, normal = other.noise_floor(), other._normal_floor()
            role = "" if other.receives else " (mirror)"
            text = (f"radio {other.entry.channel}{role}: noise floor "
                    f"{'unknown' if floor is None else f'{floor:.1f} dBm'}, "
                    f"normal {'unknown' if normal is None else f'{normal:.1f} dBm'}")
            q = rx.params
            if (q.frequency, q.bandwidth) != (p.frequency, p.bandwidth):
                text += " (another frequency or bandwidth)"
            agc, when = other.agc, other.agc_utc
            if agc and when:
                text += f", AGC registers {_agc_text(agc)} ({now - when:.0f} s ago)"
            parts.append(text)
        return ", ".join(parts)

    def _stuck_action(self, step: int) -> list[str]:
        if step == 0:
            self.chip.standby()
            self._stop.wait(STUCK_STANDBY_S)
            self.chip.receive("stuck step")
            return []
        if step == 1:
            ch = self._rx_channel or self.channel
            errors = self.chip.recalibrate(ch.params.frequency, rx_boost=_rx_boost(ch))
            self.chip.receive("stuck step")
            self._read_rx_gain()
            return errors
        self.restarts += 1
        errors = self._setup_again()
        self._read_rx_gain()
        return errors

    def _stuck_end(self, what: str, level: float, normal: float, lasted: float, *, note: str = "",
                   outcome: Optional[str] = None, kind: str = "sx126x_receiver_back", severity: str = "info") -> None:
        text = (f"radio {self.entry.channel} {what}: noise {level:.1f} dBm, normal {normal:.1f} dBm; the floor high "
                f"for {lasted:.0f} s")
        self._hang_event(HealthEvent(kind, severity, f"{text}. {note}" if note else text))
        if self._incident_steps and self.last_stuck is not None:
            self.last_stuck = {**self.last_stuck, "outcome": outcome or what, "outcome_utc": time.time()}

    def _hang_event(self, event: HealthEvent) -> bool:
        now = time.time()
        while self._hang_lines and not 0.0 <= now - self._hang_lines[0] < HANG_LOG_S:
            self._hang_lines.popleft()
        if len(self._hang_lines) < HANG_LOG_MAX and not self._hang_lines_left_out:
            self._hang_lines.append(now)
            self.backend._event(event)
            return True
        if not self._hang_lines_left_out:
            self._hang_lines_left_out = {"lines": 0, "since": now, "hangs": self.hangs, "steps": self.stuck_steps}
        self._hang_lines_left_out["lines"] += 1
        self._hang_lines_left_out["last"] = now
        return False

    def _tell_left_out(self) -> None:
        left, now = self._hang_lines_left_out, time.time()
        if not left or (0.0 <= now - left["last"] < HANG_LOG_QUIET_S and 0.0 <= now - left["since"] < HANG_LOG_S):
            return
        self._hang_lines_left_out = {}
        self._hang_lines.clear()
        since, last = self._hang_since(), self.last_hang
        state = f"it still hangs, since {_utc_text(since)}" if since is not None else (
            f"no longer since {_utc_text(last['utc'] + last['lasted_s'])}, {last['ended']}" if last is not None else "")
        self._hang_event(HealthEvent(
            "sx126x_stuck_receiver", "warning",
            f"radio {self.entry.channel}: {left['lines']} lines about a receiver that hangs left out since "
            f"{_utc_text(left['since'])}: {self.hangs - left['hangs']} new hangs, "
            f"{self.stuck_steps - left['steps']} steps{f'; {state}' if state else ''}"))

    def _frame_began(self, irq_before: int) -> bool:
        until = time.monotonic() + self._header_time_s()
        while True:
            irq = self.chip.irq_status()
            self._note_header(irq, time.time())
            if irq & chip.IRQ_HEADER_VALID:
                return self._header_fresh(time.time())
            if not irq & ~irq_before & chip.IRQ_PREAMBLE_DETECTED or time.monotonic() >= until:
                return False
            if self._stop.wait(FOLLOW_S):
                return False

    def _look(self) -> dict[str, Any]:
        status = self.chip.status()
        mode = chip.chip_mode(status)
        return {"status": f"0x{status:02X}", "chip_mode": chip.CHIP_MODES.get(mode, str(mode)),
                "device_errors": chip.device_error_names(self.chip.device_errors()),
                "irq": f"0x{self.chip.irq_status():04X}", "stats": list(self.chip.stats()),
                "preambles_without_frame": self._lonely_preambles, "rssi_inst_dbm": self._rssi_series(),
                "agc": self.chip.agc_registers()}

    def _rssi_series(self) -> list[float]:
        values = []
        for i in range(STUCK_SAMPLES):
            if i:
                self._stop.wait(STUCK_SAMPLE_GAP_S)
            values.append(self.chip.rssi_inst())
        return values

    def _rise_note(self, normal: float) -> str:
        recent = list(self.recent)
        start = len(recent)
        while start > 0 and recent[start - 1][1] >= normal + STUCK_RISE_DB:
            start -= 1
        if start == len(recent):
            return ""
        if start == 0:
            return f"The noise was high since before {_utc_text(recent[0][0])}"
        before = _dbm_list([v for _, v in recent[max(0, start - 3):start]])
        return f"The noise rose at {_utc_text(recent[start][0])} (before it: {before})"

    def _fine_note(self, normal: float) -> str:
        fine = list(self.fine)
        start = len(fine)
        while start > 0 and fine[start - 1][1] >= normal + STUCK_RISE_DB:
            start -= 1
        if start == len(fine):
            return ""
        rise = fine[start][0]
        low, high = rise - FINE_BEFORE_S, rise + FINE_AFTER_S
        parts = [f"Fine samples (every {FINE_S:g} s; P a preamble, H a header under way) from "
                 f"{FINE_BEFORE_S:g} s before the rise at {_utc_text(rise)}: {_fine_text(fine, low, high)}"]
        for other in list(self.backend.radios.values()):
            if other is not self and other.fine:
                parts.append(f"radio {other.entry.channel}: {_fine_text(list(other.fine), low, high) or 'none'}")
        board = [f"{what} {_utc_text(a)[:-1]}-{_utc_text(b)[6:-1]}" for a, b, what in list(self.backend.board_events)
                 if b >= low and a <= high]
        parts.append(f"transmissions and CADs of the board then: {', '.join(board) or 'none'}")
        return "; ".join(parts)


    def _noise_samples(self) -> Optional[list[float]]:
        samples = list(self.noise)
        if self.state not in READY_STATES or self._rx_channel is None or len(samples) < NOISE_MIN_SAMPLES:
            return None
        return samples

    def noise_floor(self) -> Optional[float]:
        samples = self._noise_samples()
        return None if samples is None else round(block_quantile(samples, NOISE_PERCENTILE / 100), 1)

    def noise_floor_connector(self) -> Optional[float]:
        floor = self.noise_floor()
        return None if floor is None else round(floor + self.rssi_offset_db + self.backend.gain_offset_db, 1)

    @property
    def second_receiver_of(self) -> Optional[str]:
        return self._listen.id if self._rx_channel is not None and not self.receives else None

    def noise_median(self) -> Optional[float]:
        samples = self._noise_samples()
        return None if samples is None else round(block_quantile(samples, 0.5), 1)

    def as_dict(self) -> dict[str, Any]:
        stats = self.chip_stats
        floor = self.noise_floor()
        return {
            "receiver": self.entry.receiver,
            "channel": self.entry.channel,
            "label": self.entry.label,
            "modem": self.channel.id if self.receives else None,
            "receives": self.receives,
            "state": self.state,
            "error": self.error or None,
            "chip_mode": self.chip_mode or None,
            "frames": self.frames,
            "crc_errors": self.crc_errors,
            "header_errors": self.header_errors,
            "chip_frames": stats[0] if stats else None,
            "chip_crc_errors": stats[1] if stats else None,
            "chip_header_errors": stats[2] if stats else None,
            "rx_gain": self.rx_gain,
            "agc_registers": dict(self.agc) if self.agc else None,
            "agc_lock_fix": self.entry.receiver in self.backend.agc_fix_radios,
            "agc_fix_found_clear": dict(self.chip.agc_fix_found_clear) if self.chip is not None else None,
            "agc_fix_failed": self.chip.agc_fix_failed if self.chip is not None else None,
            "agc_step_fix": self.entry.receiver in self.backend.agc_step_radios,
            "agc_step_found": dict(self.chip.agc_step_found) if self.chip is not None else None,
            "agc_step_failed": self.chip.agc_step_failed if self.chip is not None else None,
            "rx_preamble": self.backend.rx_preambles.get(self.entry.receiver),
            "follow_stronger": self.follows,
            "follow_jumps": self.follow_jumps,
            "follow_frames": self.follow_frames,
            "follow_held": self.follow_held,
            "follow_log": [dict(jump) for jump in list(self.follow_log)],
            "device_errors": list(self.device_errors),
            "device_error_reports": self.device_error_reports,
            "restarts": self.restarts,
            "last_rssi_dbm": self.last_rssi,
            "last_snr_db": self.last_snr,
            "last_frame_utc": self.last_frame_utc,
            "last_coding_rate": self.last_coding_rate,
            "last_freq_offset_hz": None if self.last_freq_offset is None else round(self.last_freq_offset),
            "frequency_correction_hz": self.backend.frequency_corrections[self.entry.receiver],
            "noise_floor_dbm": floor,
            "noise_median_dbm": self.noise_median(),
            "rssi_offset_db": self.rssi_offset_db,
            "noise_floor_connector_dbm": self.noise_floor_connector(),
            "last_rssi_connector_dbm": None if self.last_rssi is None else round(
                self.last_rssi + self.rssi_offset_db + self.backend.gain_offset_db, 1),
            "rssi_inst_dbm": self.last_noise_sample,
            "noise_samples": len(self.noise),
            "preambles_without_frame": self.preambles_without_frame,
            "regulator": self.backend.regulator_of(self.entry.receiver),
            "fine_samples": self.entry.receiver in self.backend.fine_radios,
            "normal_floor_dbm": self._normal_floor(),
            "stuck": self.stuck,
            "stuck_steps": self.stuck_steps,
            "last_stuck": dict(self.last_stuck) if self.last_stuck else None,
            "hangs": self.hangs,
            "last_hang": dict(self.last_hang) if self.last_hang else None,
            "hang_since": self._hang_since(),
            "transmitter": self.transmitter,
            "held": self._held_until is not None,
            "holds": self.holds,
            "hold_timeouts": self.hold_timeouts,
            "tx_sent": self.tx_sent,
            "tx_errors": self.tx_errors,
            "tx_blocked": self.tx_blocked,
            "tx_dropped": self.tx_dropped,
            "cads": self.cads,
            "cad_busy": self.cad_busy,
            "busy_by_frame": self.busy_by_frame,
            "busy_by_own_frame": self.busy_by_own_frame,
            "last_cad": dict(self.last_cad) if self.last_cad else None,
            "cad_duration_ms": _durations(self.cad_durations),
            "last_tx": dict(self.last_tx) if self.last_tx else None,
            "last_tx_error": dict(self.last_tx_error) if self.last_tx_error else None,
            "idle": None if self.receives else self.idle,
            "second_receiver_of": self.second_receiver_of,
            "copies": None if self.receives else self.backend._copies.counters(),
            "spectrum": None if self.spectrum is None else {
                **self.spectrum.brief(), "measuring": self.idle == "spectrum" and self.state == SPECTRUM},
        }


class Sx126xBackend(RadioBackend):
    name = "sx126x"

    def __init__(self, board: Optional[dict] = None, region: str = "EU868", options: Optional[dict] = None,
                 *, opener=None) -> None:
        self.board = dict(board or {})
        self.region = region
        self.options = dict(options or {})
        self.entries = {e.receiver: e for e in radio_entries(self.board)}
        self.transmitter: Optional[str] = str(self.board.get("transmitter") or "") or None
        if self.transmitter is not None and self.transmitter not in self.entries:
            raise ValueError(f"transmitter {self.transmitter} is not one of the receivers of the board")
        if self.transmitter is not None and not self.entries[self.transmitter].tx_path:
            raise ValueError(f"transmitter {self.transmitter} may not transmit: the board profile gives it no tx_path")
        default = self.board.get("transmit_default", False)
        if not isinstance(default, bool):
            raise ValueError(f"transmit_default must be true or false, not {default!r}")
        self.transmit_default = default
        option = self.options.get("transmit")
        if option is not None and not isinstance(option, bool):
            raise ValueError(f"the backend option transmit must be true or false, not {option!r}")
        self.tx_level_switch_dbm = float(self.board.get("tx_level_switch_dbm", DEFAULT_TX_LEVEL_SWITCH_DBM))
        self.tx_level_dbm: Optional[int] = None
        self._cad_params: dict[str, CadParams] = {}
        self.tcxo_voltage = self.board.get("tcxo_voltage", 3.0)
        self.tcxo_delay_ms = float(self.board.get("tcxo_delay_ms", 5.0))
        self.dcdc = bool(self.board.get("dcdc", True))
        self.ldo_radios = self._radios_of("ldo")
        self.fine_radios = self._radios_of("fine_samples", list(self.entries))
        self.agc_fix_radios = self._radios_of("agc_lock_fix")
        self.agc_step_radios = self._radios_of("agc_step_fix", list(self.entries))
        self.rx_preambles = self._rx_preambles()
        self.follow_radios = self._radios_of("follow_stronger", [self.transmitter] if self.transmitter else [])
        self.frequency_corrections: dict[str, int] = dict.fromkeys(self.entries, 0)
        self.max_frequency_correction_hz = MAX_FREQUENCY_CORRECTION_HZ
        self.board_events: collections.deque = collections.deque(maxlen=BOARD_EVENTS_KEEP)
        self._opener = opener or linux_opener(self.board)
        self.radios: dict[str, _Radio] = {}
        self.last_tx_utc: Optional[float] = None
        self.rf_powered = True
        self.gain_offset_db = 0.0
        self._floors_gain_db: Optional[float] = None
        self._channels: dict[str, ChannelSpec] = {}
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._on_rx: Optional[RxCallback] = None
        self._on_event: Optional[EventCallback] = None
        self.idle_mode = self._idle_mode(self.board.get("transmitter_idle", "off"))
        self._spectrum_range = self._spectrum_range_of(self.board)
        self._spectrum_band = self._band_of(self._spectrum_range, self.board)
        self.listen_channel: Optional[ChannelSpec] = None
        self._copies = _Copies(self)
        self._tx_repeats = _Repeats(lambda event: self._event(event))
        self.on_air_until = 0.0
        self._change_lock: Optional[asyncio.Lock] = None
        self._running = False

    def first_frames(self) -> list[tuple[RxFrame, bool]]:
        return self._copies.first_frames()

    def _radios_of(self, option: str, default: Optional[list[str]] = None) -> frozenset[str]:
        names = self.options.get(option, default or [])
        if not isinstance(names, list) or not all(isinstance(r, str) and r in self.entries for r in names):
            raise ValueError(f"the backend option {option} must be a list of receivers of the board "
                             f"({', '.join(self.entries)}), not {names!r}")
        return frozenset(names)

    def _rx_preambles(self) -> dict[str, int]:
        given = self.options.get("rx_preamble") or {}
        if not isinstance(given, dict) or not all(r in self.entries and type(n) is int and 6 <= n <= 65535
                                                  for r, n in given.items()):
            raise ValueError(f"the backend option rx_preamble must give receivers of the board ({', '.join(self.entries)}) "
                             f"a length of 6 to 65535 symbols, not {given!r}")
        return dict(given)

    def regulator_of(self, receiver: str) -> str:
        return "DC-DC" if self.dcdc and receiver not in self.ldo_radios else "LDO"


    def _frame(self, frame: RxFrame, second: bool = False) -> None:
        if self._loop is not None and self._on_rx is not None:
            self._loop.call_soon_threadsafe(self._copies.take, frame, second)

    def _event(self, event: HealthEvent) -> None:
        if self._loop is not None and self._on_event is not None:
            self._loop.call_soon_threadsafe(self._on_event, event)
        else:
            log.warning("%s: %s", event.kind, event.detail)

    def rf_power(self, on: bool) -> None:
        on = bool(on)
        if on == self.rf_powered:
            return
        self.rf_powered = on
        for radio in list(self.radios.values()):
            radio.set_power(on)
        if on:
            self._event(HealthEvent("sx126x_power_back", "info",
                                    "RF_EN is high again: the radios are set up again"))
        else:
            self._event(HealthEvent("sx126x_no_power", "warning",
                                    "RF_EN is low: the RF board has no power; the radios wait for it"))

    @property
    def transmit_on(self) -> bool:
        option = self.options.get("transmit")
        return self.transmitter is not None and (option is True or (option is None and self.transmit_default))

    def _channels_transmit(self) -> bool:
        return any(ch.tx_enabled for ch in self._channels.values())

    def tx_level_for(self, power_dbm: float) -> int:
        return 14 if power_dbm <= self.tx_level_switch_dbm else 22

    def set_tx_level(self, dbm: Optional[int]) -> None:
        if dbm is not None and dbm not in PA_SETTINGS:
            raise ValueError(f"level {dbm} dBm: only {', '.join(str(k) for k in PA_SETTINGS)}")
        self.tx_level_dbm = dbm

    def tx_channel_powers(self) -> list[float]:
        return [float(ch.params.tx_power) for ch in self._channels.values() if ch.tx_enabled]

    def tx_channel_frequencies(self) -> list[int]:
        return [int(ch.params.frequency) for ch in self._channels.values() if ch.tx_enabled]

    def listens_to(self) -> Optional[list[str]]:
        if not self._running:
            return None
        return sorted({f"{p.frequency}/{p.bandwidth}/{p.spreading_factor}/{p.sync_word}"
                       for p in (ch.params for ch in self._channels.values())})

    def set_gain_offset(self, db: float) -> None:
        self.gain_offset_db = float(db)
        if self._floors_gain_db is None:
            self._floors_gain_db = self.gain_offset_db

    def restart_noise(self) -> None:
        was = self.gain_offset_db if self._floors_gain_db is None else self._floors_gain_db
        self._floors_gain_db = self.gain_offset_db
        for radio in list(self.radios.values()):
            radio.noise.clear()
            radio.recent.clear()
            before, after = radio.move_normal(was, self.gain_offset_db)
            if was != self.gain_offset_db and before is not None:
                log.info("Radio %s: the receive attenuator went from %g to %g dB, its normal floor moves with it: %.1f dBm at "
                         "the radio, was %.1f dBm", radio.entry.channel, was, self.gain_offset_db, after, before)
            if radio.spectrum is not None:
                radio.spectrum.clear()


    def validate_channels(self, channels: list[ChannelSpec]) -> list[str]:
        problems: list[str] = []
        used: dict[str, str] = {}
        rng = self.board.get("frequency_range_hz")
        for ch in channels:
            where = f"channel '{ch.id}'"
            p = ch.params
            if ch.rx_path not in self.entries:
                problems.append(f"{where}: receiver {ch.rx_path} is not on this board "
                                f"({', '.join(self.entries) or 'none'})")
                continue
            if ch.rx_path in used:
                problems.append(f"{where}: receiver {ch.rx_path} already receives channel '{used[ch.rx_path]}'")
            used[ch.rx_path] = ch.id
            half = max(int(p.bandwidth), 0) / 2
            if isinstance(rng, (list, tuple)) and len(rng) == 2 and not (
                    int(rng[0]) <= p.frequency - half and p.frequency + half <= int(rng[1])):
                problems.append(f"{where}: {p.frequency / 1e6:.3f} MHz at {p.bandwidth / 1e3:g} kHz does not lie within "
                                f"the band of this board ({int(rng[0]) / 1e6:g}-{int(rng[1]) / 1e6:g} MHz)")
            elif chip.image_band(p.frequency) is None:
                problems.append(f"{where}: {p.frequency / 1e6:.3f} MHz is in no band the radio can calibrate for")
            if p.bandwidth not in BANDWIDTHS_HZ:
                problems.append(f"{where}: bandwidth {khz_text(p.bandwidth)} is not one of {khz_list(BANDWIDTHS_HZ)}")
            if not (SYNC_WORD_RANGE[0] <= p.sync_word <= SYNC_WORD_RANGE[1] or p.sync_word in SYNC_WORDS_TWO_BYTES):
                problems.append(f"{where}: sync word 0x{p.sync_word:X} is not possible; this radio takes one byte "
                                f"(0x{SYNC_WORD_RANGE[0]:02X} to 0x{SYNC_WORD_RANGE[1]:02X}), or "
                                f"{' or '.join(f'0x{word:04X}' for word in SYNC_WORDS_TWO_BYTES)}")
            if ch.tx_enabled:
                if self.transmitter is None:
                    problems.append(f"{where}: {RECEIVE_ONLY}; switch on Receive only")
                elif p.tx_power < TX_POWERS_DBM[0]:
                    problems.append(f"{where}: TX power {p.tx_power} dBm is below what this board reaches "
                                    f"({TX_POWERS_DBM[0]} to {TX_POWERS_DBM[-1]} dBm at the SMA)")
        return problems

    def _spare_home(self, channels: list[ChannelSpec]) -> Optional[ChannelSpec]:
        if self.transmitter is None or any(ch.rx_path == self.transmitter for ch in channels):
            return None
        if self.transmit_on:
            home = next((ch for ch in channels if ch.tx_enabled), None)
            if home is not None:
                return home
        if self.idle_mode != "off":
            return self._listen_for(channels) or next(iter(channels), None)
        return None

    def _listen_for(self, channels: list[ChannelSpec]) -> Optional[ChannelSpec]:
        others = [ch for ch in channels if ch.rx_path in self.entries and ch.rx_path != self.transmitter]
        first = str(self.board.get("first_receiver") or "")
        return next((ch for ch in others if ch.rx_path == first), others[0] if others else None)

    def _spare(self) -> Optional[_Radio]:
        radio = self.radios.get(self.transmitter) if self.transmitter else None
        return radio if radio is not None and not radio.receives else None

    @staticmethod
    def _idle_mode(mode: Any) -> str:
        if mode not in IDLE_MODES:
            raise ValueError(f"what the transmitter does between its packets must be one of {', '.join(IDLE_MODES)}, "
                             f"not {mode!r}")
        return mode

    @staticmethod
    def _spectrum_range_of(board: dict) -> Optional[tuple[int, int]]:
        rng = board.get("spectrum_range_hz")
        if rng is None:
            return None
        whole = board.get("frequency_range_hz")
        try:
            low, high = (int(v) for v in rng)
            whole_low, whole_high = (int(v) for v in whole) if whole is not None else (low, high)
        except (TypeError, ValueError):
            raise ValueError(f"spectrum_range_hz must be [lowest, highest] in Hz, not {rng!r}") from None
        if high - low < SPECTRUM_STEP_HZ or low < whole_low or high > whole_high:
            raise ValueError(f"spectrum_range_hz {rng!r} must be at least {SPECTRUM_STEP_HZ} Hz wide and within "
                             f"frequency_range_hz {whole!r}")
        if not Sx126xBackend._calibrated(low, high):
            raise ValueError(f"spectrum_range_hz {rng!r} must lie in the bands the radio calibrates its image for")
        return low, high

    @staticmethod
    def _calibrated(low: int, high: int) -> bool:
        steps = int((high - low) // SPECTRUM_STEP_HZ)
        return steps >= 1 and all(chip.image_band(int(low + (i + 0.5) * SPECTRUM_STEP_HZ)) is not None
                                  for i in range(steps))

    @staticmethod
    def _band_of(spectrum_range: Optional[tuple[int, int]], board: dict) -> Optional[tuple[int, int]]:
        if spectrum_range is not None:
            return spectrum_range
        rng = board.get("frequency_range_hz")
        if not isinstance(rng, (list, tuple)) or len(rng) != 2:
            return None
        low, high = int(rng[0]), int(rng[1])
        return (low, high) if Sx126xBackend._calibrated(low, high) else None

    @property
    def spectrum_band(self) -> Optional[tuple[int, int]]:
        return self._spectrum_band

    def _lock_changes(self) -> asyncio.Lock:
        if self._change_lock is None:
            self._change_lock = asyncio.Lock()
        return self._change_lock

    def _as_first(self, frame: RxFrame) -> RxFrame:
        listen = self.listen_channel
        offsets = self.board.get("rssi_offsets_db") or {}
        if listen is None:
            return frame
        diff = float(offsets.get(frame.source, 0.0)) - float(listen.rssi_offset_db or 0.0)
        if not diff:
            return frame
        signal = None if frame.signal_rssi is None else round(frame.signal_rssi + diff, 2)
        return dataclasses.replace(frame, rssi=round(frame.rssi + diff, 2), signal_rssi=signal)

    async def start(self, channels: list[ChannelSpec], on_rx: RxCallback, on_event: EventCallback) -> None:
        problems = self.validate_channels(channels)
        if problems:
            raise ValueError("; ".join(problems))
        self._loop = asyncio.get_running_loop()
        self._on_rx, self._on_event = on_rx, on_event
        self._channels = {ch.id: ch for ch in channels}
        self.listen_channel = self._listen_for(channels)
        self._running = True
        for ch in channels:
            radio = _Radio(self, self.entries[ch.rx_path], ch)
            self.radios[ch.rx_path] = radio
            radio.start()
        home = self._spare_home(channels)
        if home is not None and self.transmitter is not None:
            radio = _Radio(self, self.entries[self.transmitter], home, receives=False)
            self.radios[self.transmitter] = radio
            radio.start()

    async def stop(self) -> None:
        self._running = False
        radios, self.radios = list(self.radios.values()), {}
        await asyncio.gather(*(asyncio.to_thread(r.stop) for r in radios))
        self._copies.stop()

    def update_channels(self, channels: list[ChannelSpec]) -> None:
        self._channels = {ch.id: ch for ch in channels}
        self.listen_channel = self._listen_for(channels)

    async def reconfigure(self, channels: list[ChannelSpec]) -> None:
        problems = self.validate_channels(channels)
        if problems:
            raise ValueError("; ".join(problems))
        async with self._lock_changes():
            await self._reconfigure(channels)

    async def _reconfigure(self, channels: list[ChannelSpec]) -> None:
        wanted = {ch.rx_path: ch for ch in channels}
        self.listen_channel = self._listen_for(channels)
        self._channels = {ch.id: ch for ch in channels}
        home = self._spare_home(channels)
        for receiver, radio in list(self.radios.items()):
            keep = (radio.receives and receiver in wanted) or (not radio.receives and home is not None)
            if not keep:
                await asyncio.to_thread(self.radios.pop(receiver).stop)
        late = []
        if home is not None and self.transmitter is not None:
            radio = self.radios.get(self.transmitter)
            if radio is None:
                radio = _Radio(self, self.entries[self.transmitter], home, receives=False)
                self.radios[self.transmitter] = radio
                radio.start()
            elif radio.target != home:
                radio.set_channel(home)
                error = await asyncio.to_thread(radio.wait_applied, APPLY_WAIT_S)
                if error:
                    late.append(f"radio {radio.entry.channel}: {error}")
            else:
                radio.idle_changed()
        for receiver, ch in wanted.items():
            radio = self.radios.get(receiver)
            if radio is None:
                radio = _Radio(self, self.entries[receiver], ch)
                self.radios[receiver] = radio
                radio.start()
                continue
            if radio.target == ch:
                continue
            radio.set_channel(ch)
            error = await asyncio.to_thread(radio.wait_applied, APPLY_WAIT_S)
            if error:
                late.append(f"radio {radio.entry.channel}: {error}")
        if late:
            self._event(HealthEvent(
                "sx126x_reconfigure", "warning",
                "; ".join(late) + ": the new settings stand, and that radio takes them at its next attempt"))

    async def set_idle(self, mode: str) -> None:
        mode = self._idle_mode(mode)
        async with self._lock_changes():
            self.idle_mode = mode
            if not self._running or self.transmitter is None:
                return
            radio = self.radios.get(self.transmitter)
            if radio is not None and radio.receives:
                return
            home = self._spare_home(list(self._channels.values()))
            if radio is not None and home is None:
                await asyncio.to_thread(self.radios.pop(self.transmitter).stop)
            elif radio is not None:
                radio.idle_changed()
            elif home is not None:
                radio = _Radio(self, self.entries[self.transmitter], home, receives=False)
                self.radios[self.transmitter] = radio
                radio.start()

    async def set_frequency_corrections(self, values: dict[str, int]) -> None:
        checked: dict[str, int] = {}
        for receiver, value in values.items():
            if receiver not in self.entries:
                raise ValueError(f"{receiver} is not a radio of this board ({', '.join(self.entries)})")
            if (isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)
                    or abs(value) > MAX_FREQUENCY_CORRECTION_HZ):
                raise ValueError(f"the correction of {receiver} must be a number of Hz from "
                                 f"-{MAX_FREQUENCY_CORRECTION_HZ} to {MAX_FREQUENCY_CORRECTION_HZ}, not {value!r}")
            checked[receiver] = round(value)
        async with self._lock_changes():
            changed = [r for r, value in checked.items() if value != self.frequency_corrections[r]]
            self.frequency_corrections.update(checked)
            errors = []
            for receiver in changed:
                radio = self.radios.get(receiver)
                if radio is None:
                    continue
                if not radio.receives:
                    radio.idle_changed()
                    continue
                radio.set_channel(radio.target)
                error = await asyncio.to_thread(radio.wait_applied, 3.0)
                if error:
                    errors.append(f"radio {radio.entry.channel}: {error}")
        if errors:
            raise RuntimeError("; ".join(errors))

    def frequency_info(self) -> dict[str, dict[str, Any]]:
        return {receiver: {"channel": entry.channel, "correction_hz": self.frequency_corrections[receiver]}
                for receiver, entry in self.entries.items()}

    def idle_info(self) -> dict[str, Any]:
        entry = self.entries.get(self.transmitter) if self.transmitter else None
        own = next((ch for ch in self._channels.values() if ch.rx_path == self.transmitter), None)
        radio = self._spare()
        return {"mode": self.idle_mode, "radio": entry.channel if entry else None,
                "own_channel": own.id if own is not None else None,
                "now": radio.idle if radio is not None else None,
                "state": radio.state if radio is not None else None,
                "second_receiver_of": radio._listen.id if radio is not None and radio._rx_channel is not None else None,
                "listen_channel": self.listen_channel.id if self.listen_channel is not None else None}

    def spectrum(self) -> Optional[dict[str, Any]]:
        radio = self._spare()
        spectrum = radio.spectrum if radio is not None else None
        if spectrum is None:
            return None
        doc = dict(spectrum.document(radio.rssi_offset_db + self.gain_offset_db))
        doc["radio"] = radio.entry.channel
        doc["measuring"] = radio.idle == "spectrum" and radio.state == SPECTRUM
        doc["channels"] = [{"id": ch.id, "radio": self.entries[ch.rx_path].channel if ch.rx_path in self.entries else "",
                            "frequency_hz": ch.params.frequency, "bandwidth_hz": ch.params.bandwidth,
                            "transmits": bool(ch.tx_enabled)} for ch in self._channels.values()]
        return doc

    def _tx_refusal(self, channel: ChannelSpec, payload: bytes) -> Optional[str]:
        if self.transmitter is None:
            return RECEIVE_ONLY
        if not self.transmit_on:
            return TRANSMIT_OFF
        if not channel.tx_enabled:
            return f"channel '{channel.id}' may not transmit"
        if self.tx_level_dbm not in PA_SETTINGS:
            return "the level of radio A is not set yet (the wish to the controller is not confirmed)"
        if not 1 <= len(payload) <= 255:
            return f"a packet of {len(payload)} bytes"
        radio = self.radios.get(self.transmitter)
        if radio is None:
            return f"the transmitter {self.transmitter} does not run"
        if radio.state not in READY_STATES:
            return f"the transmitter {self.transmitter} does not run ({radio.state})"
        return None

    async def transmit(self, channel: ChannelSpec, payload: bytes) -> TxResult:
        result = await self._send(channel, payload)
        if result.status != TX_ERROR:
            self._tx_repeats.over()
            return result
        radio, why = self.radios.get(self.transmitter), result.error or "the radio gives no reason"
        if radio is not None:
            radio.last_tx_error = {"utc": time.time(), "error": why}
        self._tx_repeats.event(HealthEvent("sx126x_tx_error", "warning", f"a packet on channel {channel.id} was not sent: {why}"))
        return result

    async def _send(self, channel: ChannelSpec, payload: bytes) -> TxResult:
        why = self._tx_refusal(channel, payload)
        if why:
            return TxResult(TX_ERROR, error=why)
        radio = self.radios[self.transmitter]
        others = [r for r in self.radios.values() if r is not radio]
        level, data = self.tx_level_dbm, bytes(payload)
        p = channel.params
        cad_params = self._cad_params.get(channel.id)
        air_s = airtime_ms(len(data), p.spreading_factor, p.bandwidth, p.coding_rate, p.preamble_length) / 1000.0
        now = time.monotonic()
        start_by = now + TX_START_S + HOLD_WAIT_S + TUNE_S + LBT_SETTLE_S + _Radio.cad_settings(channel, cad_params)[3]
        checks: dict[str, Any] = {}
        future = radio.submit(lambda: radio._transmit(channel, data, level, others, start_by, cad_params, checks),
                              deadline=now + TX_START_S)
        try:
            return await wait_for(asyncio.wrap_future(future), start_by - now + air_s * TX_TIMEOUT_FACTOR
                                  + TX_TIMEOUT_MARGIN_S + TX_WAIT_MARGIN_S + 5.0)
        except asyncio.TimeoutError:
            return TxResult(TX_ERROR, cad=checks.get("cad"), lbt=checks.get("lbt"),
                            error=f"the transmitter {self.transmitter} did not finish in time")
        except Exception as exc:
            return TxResult(TX_ERROR, cad=checks.get("cad"), lbt=checks.get("lbt"), error=f"{type(exc).__name__}: {exc}")

    async def cad(self, channel: ChannelSpec, params: Optional[CadParams] = None) -> CadOutcome:
        if not self.transmit_on:
            return CadOutcome(enabled=False, reason="unsupported")
        if not channel.cad_enabled:
            return CadOutcome(enabled=False, reason="disabled")
        if params is not None:
            self._cad_params[channel.id] = params
        radio = self.radios.get(self.transmitter)
        if radio is None or radio.state not in READY_STATES:
            return CadOutcome(enabled=True, reason="cad_error")
        asked, asked_utc = time.monotonic(), time.time()
        future = radio.submit(lambda: radio._cad(channel, params), deadline=asked + CAD_START_S)
        waited = {"started_utc": asked_utc, "radio": radio.entry.channel}
        try:
            return await wait_for(asyncio.wrap_future(future), 3.0)
        except asyncio.TimeoutError:
            return CadOutcome(enabled=True, reason="cad_timeout",
                              duration_ms=round((time.monotonic() - asked) * 1000.0, 1), **waited)
        except Exception:
            return CadOutcome(enabled=True, reason="cad_error", **waited)

    def supports_rx_boost(self, channel: ChannelSpec) -> bool:
        return channel.rx_path in self.entries

    def rx_boost_default(self, channel: ChannelSpec) -> bool:
        return True

    def _radio_of(self, channel_id: str) -> Optional[_Radio]:
        ch = self._channels.get(channel_id)
        return self.radios.get(ch.rx_path) if ch is not None else None

    def noise_floor_dbm(self, channel_id: str) -> Optional[float]:
        radio = self._radio_of(channel_id)
        value = radio.noise_floor() if radio is not None else None
        if value is None:
            return None
        ch = self._channels[channel_id]
        return round(value + (ch.rssi_offset_db or 0.0) + self.rx_extra_offset_db(ch), 1)

    def second_noise_floor_dbm(self, channel_id: str) -> Optional[float]:
        radio = next((r for r in list(self.radios.values()) if r.second_receiver_of == channel_id), None)
        return radio.noise_floor_connector() if radio is not None else None

    def rx_extra_offset_db(self, channel: ChannelSpec) -> float:
        return self.gain_offset_db if channel.rx_path in self.entries else 0.0

    def channel_levels(self, since: float, until: float) -> list[tuple[float, float]]:
        return [(t, value + radio.rssi_offset_db + self.gain_offset_db) for radio in list(self.radios.values())
                for t, value, _ in list(radio.fine) if since <= t <= until]

    def status(self) -> dict[str, Any]:
        radios = [r.as_dict() for r in sorted(self.radios.values(), key=lambda r: r.entry.channel)]
        states = {r["state"] for r in radios}
        if not radios:
            state = "stopped"
        elif states == {"error"}:
            state = "error"
        elif states == {"no power"}:
            state = "no power"
        else:
            state = "running"
        receive_only = not (self.transmit_on and self._channels_transmit())
        return {"backend": self.name, "state": state, "receive_only": receive_only,
                "rf_powered": self.rf_powered, "radios": radios, "idle": self.idle_info(),
                "transmit": {"transmitter": self.transmitter, "on": self.transmit_on, "level_dbm": self.tx_level_dbm,
                             "level_switch_dbm": self.tx_level_switch_dbm}}

    def rx_diagnostics(self) -> list[str]:
        out = []
        for r in sorted(self.radios.values(), key=lambda r: r.entry.channel):
            out.append(f"radio {r.entry.channel}: {r.state}, chip mode {r.chip_mode or '?'}, noise floor "
                       f"{r.noise_floor()} dBm (median {r.noise_median()} dBm), {r.frames} frames, "
                       f"{r.crc_errors} CRC errors, {r.header_errors} header errors")
        return out
