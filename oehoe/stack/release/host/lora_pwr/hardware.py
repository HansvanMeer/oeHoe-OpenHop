# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Part of the support for the oeHoe stack."""

from __future__ import annotations

import errno
import fcntl
import math
import os
import time
from pathlib import Path
from typing import Optional

from lora_rf import gpio as _gpio
from lora_rf.gpio import (EVENT_SIZE, FLAG_BIAS_PULL_UP, FLAG_EDGE_FALLING, FLAG_INPUT,
                          GPIO_GET_CHIPINFO_IOCTL, GPIO_V2_GET_LINE_IOCTL, GPIO_V2_GET_LINEINFO_IOCTL, _ChipInfo,
                          _Config, _Event, _LineInfo, _Request)

from . import limits as li


def pi_model(proc=Path("/proc/device-tree/model")) -> str:
    try:
        return proc.read_bytes().rstrip(b"\0").decode("ascii", "replace")
    except OSError:
        return ""


def pwm_choice(model: str) -> tuple:
    if "Raspberry Pi 5" in model or "Compute Module 5" in model:
        return "pwm@98000", 2
    return "pwm@7e20c000", 0


def find_pwmchip(model: str, sys_class=Path("/sys/class/pwm")) -> Path:
    node, _ = pwm_choice(model)
    chips = sorted(sys_class.glob("pwmchip*"))
    for chip in chips:
        try:
            name = os.path.basename(os.path.realpath(chip / "device" / "of_node"))
        except OSError:
            continue
        if name == node:
            return chip
    found = ", ".join(c.name for c in chips) or "none"
    raise OSError(f"no pwmchip with {node} for GPIO18 (found: {found}). Is dtoverlay=pwm,pin=18,func=2 in config.txt? "
                  "Otherwise choose it yourself with --pwmchip.")


class Pwm:
    def __init__(self, chip: Path, channel: int, hz: int = li.PWM_HZ, sleep=time.sleep):
        self.chip, self.channel = Path(chip), channel
        self.dir = self.chip / f"pwm{channel}"
        self.period = round(1e9 / hz)
        self.sleep = sleep
        self.pct: Optional[float] = None

    def _write(self, name: str, value) -> None:
        (self.dir / name).write_text(f"{value}\n")

    def open(self) -> None:
        if not self.dir.exists():
            try:
                (self.chip / "export").write_text(f"{self.channel}\n")
            except OSError as e:
                if e.errno != errno.EBUSY:
                    raise
            for _ in range(50):
                if (self.dir / "enable").exists():
                    break
                self.sleep(0.02)
        if int((self.dir / "period").read_text().strip() or 0) > 0:
            self._write("duty_cycle", 0)
        self._write("period", self.period)
        self._write("duty_cycle", 0)
        if (self.dir / "polarity").exists() and (self.dir / "polarity").read_text().strip() != "normal":
            self._write("enable", 0)
            self._write("polarity", "normal")
        self._write("enable", 1)
        self.pct = 100.0

    def set(self, pct: float) -> None:
        if not math.isfinite(pct):
            pct = 100.0
        pct = min(100.0, max(0.0, pct))
        self._write("duty_cycle", round(self.period * (100.0 - pct) / 100.0))
        self.pct = pct

    def full(self) -> None:
        self.set(100.0)


def find_line(name: str, dev=Path("/dev"), ioctl=fcntl.ioctl, opener=os.open, closer=os.close) -> tuple:
    return _gpio.find_line(name, dev, ioctl=ioctl, opener=opener, closer=closer,
                           hint="give --tach-chip and --tach-line")


class Tachometer:
    def __init__(self, chip: Path, offset: int, ioctl=fcntl.ioctl, opener=os.open, reader=os.read, closer=os.close,
                 now_ns=time.monotonic_ns):
        self.chip, self.offset = chip, offset
        self._ioctl, self._open, self._read, self._close, self.now_ns = ioctl, opener, reader, closer, now_ns
        self.fd = -1
        self.last: Optional[tuple] = None

    def open(self) -> None:
        fd = self._open(str(self.chip), os.O_RDONLY | os.O_CLOEXEC)
        try:
            req = _Request()
            req.offsets[0] = self.offset
            req.consumer = b"lora-pwr FAN_TACH"
            req.config.flags = FLAG_INPUT | FLAG_EDGE_FALLING | FLAG_BIAS_PULL_UP
            req.num_lines = 1
            req.event_buffer_size = 1024
            self._ioctl(fd, GPIO_V2_GET_LINE_IOCTL, req)
        finally:
            self._close(fd)
        self.fd = req.fd
        os.set_blocking(self.fd, False)

    def close(self) -> None:
        if self.fd >= 0:
            self._close(self.fd)
            self.fd = -1

    def _edges(self) -> list:
        out = []
        while True:
            try:
                data = self._read(self.fd, EVENT_SIZE * 64)
            except BlockingIOError:
                break
            if not data:
                break
            for i in range(0, len(data) - EVENT_SIZE + 1, EVENT_SIZE):
                ev = _Event.from_buffer_copy(data[i:i + EVENT_SIZE])
                out.append((ev.timestamp_ns, ev.line_seqno))
            if len(data) < EVENT_SIZE * 64:
                break
        return out

    def read(self) -> Optional[float]:
        edges = self._edges()
        if not edges:
            if self.last is not None and self.now_ns() - self.last[0] > 1_000_000_000:
                return 0.0
            return None if self.last is None else self._last_rpm
        begin = self.last or edges[0]
        end = edges[-1]
        self.last = end
        count = (end[1] - begin[1]) & 0xFFFFFFFF
        dt = (end[0] - begin[0]) / 1e9
        if count == 0 or dt <= 0:
            return None
        self._last_rpm = count / dt * 60.0 / li.PULSES_PER_REVOLUTION
        return self._last_rpm

    _last_rpm: Optional[float] = None


class Governor:
    MODES = {"powersave": ("conservative", "powersave"), "minimum": ("powersave",)}
    NORMAL = ("ondemand", "schedutil")

    def __init__(self, root=Path("/sys/devices/system/cpu/cpufreq")):
        self.policies = sorted(Path(root).glob("policy*"))
        self.old = {}
        self.mode = "normal"

    def remember(self) -> None:
        own = {x for governors in self.MODES.values() for x in governors}
        for p in self.policies:
            now = (p / "scaling_governor").read_text().strip()
            if now in own:
                available = (p / "scaling_available_governors").read_text().split()
                now = next((x for x in self.NORMAL if x in available), now)
            self.old[p] = now

    def set(self, mode: str) -> str:
        done = ""
        for p in self.policies:
            if mode == "normal":
                target = self.old.get(p)
            else:
                available = (p / "scaling_available_governors").read_text().split()
                target = next((x for x in self.MODES[mode] if x in available), None)
            if target:
                (p / "scaling_governor").write_text(target + "\n")
                done = done or target
        self.mode = mode
        return done
