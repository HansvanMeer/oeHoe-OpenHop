# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Part of the support for the oeHoe stack."""

from __future__ import annotations

import fcntl
import os
import struct
import time
from pathlib import Path
from typing import Optional

BITS = {"under_voltage": 0, "freq_capped": 1, "throttled": 2, "soft_temp_limit": 3}
VCIO = Path("/dev/vcio")
TAG_GET_THROTTLED = 0x00030046
RESPONSE_OK = 0x80000000
IOCTL_MBOX_PROPERTY = (3 << 30) | (struct.calcsize("P") << 16) | (100 << 8) | 0
CLOCK_DRIVER = "ds3231"
CLOCK_S = 60.0
SEARCH_S = 60.0


def _text(path: Optional[Path]) -> Optional[str]:
    if path is None:
        return None
    try:
        return path.read_text(encoding="ascii", errors="replace").strip()
    except OSError:
        return None


def _milli(path: Optional[Path]) -> Optional[float]:
    t = _text(path)
    try:
        return round(int(t) / 1000.0, 2) if t is not None else None
    except ValueError:
        return None


def get_throttled(path=VCIO, opener=os.open, ioctl=fcntl.ioctl, closer=os.close) -> int:
    buf = bytearray(struct.pack("<7I", 28, 0, TAG_GET_THROTTLED, 4, 0, 0, 0))
    fd = opener(str(path), os.O_RDONLY | os.O_CLOEXEC)
    try:
        ioctl(fd, IOCTL_MBOX_PROPERTY, buf, True)
    finally:
        closer(fd)
    _, code, tag, _, tag_code, value, _ = struct.unpack("<7I", bytes(buf))
    if code != RESPONSE_OK or tag != TAG_GET_THROTTLED or not tag_code & RESPONSE_OK:
        raise OSError(f"the firmware gave no get_throttled (code 0x{code:08X}, tag 0x{tag:08X}, "
                      f"code of the tag 0x{tag_code:08X})")
    return value


class Pi:
    def __init__(self, sys=Path("/sys"), mono=time.monotonic, throttled=get_throttled):
        self.sys, self.mono, self.ask_throttled = Path(sys), mono, throttled
        self.soc = self.clock = self.volt = None
        self.vcio_error: Optional[str] = ""
        self.vcio_t: Optional[float] = None
        self.searched = self.mono()
        self.search()
        self.seen = {name: False for name in BITS}
        self.ds_value: Optional[float] = None
        self.ds_time: Optional[float] = None

    def search(self) -> None:
        self.searched = self.mono()
        if self.soc is None:
            self.soc = self._zone("cpu-thermal")
        if self.clock is None:
            self.clock = self._hwmon(CLOCK_DRIVER, "temp1_input")
        if self.volt is None:
            self.volt = self._hwmon("rpi_volt", "in0_lcrit_alarm")

    def _zone(self, kind: str) -> Optional[Path]:
        for zone in sorted(self.sys.glob("class/thermal/thermal_zone*")):
            if _text(zone / "type") == kind:
                return zone / "temp"
        return None

    def _hwmon(self, name: str, file: str) -> Optional[Path]:
        for h in sorted(self.sys.glob("class/hwmon/hwmon*")):
            if _text(h / "name") == name and (h / file).exists():
                return h / file
        return None

    def sources(self) -> str:
        self._throttled()
        vcio = "via /dev/vcio" if self.vcio_error is None else f"cannot be read ({self.vcio_error})"
        return "; ".join([f"{name} {path if path else 'not found'}" for name, path in
                          (("SoC", self.soc), ("clock", self.clock), ("rpi_volt", self.volt))]
                         + [f"get_throttled {vcio}"])

    def error(self) -> str:
        return self.vcio_error or ""

    def _clock_temp(self) -> Optional[float]:
        t = self.mono()
        if self.ds_time is None or t - self.ds_time >= CLOCK_S:
            self.ds_value, self.ds_time = _milli(self.clock), t
        return self.ds_value

    def _throttled(self) -> Optional[int]:
        t = self.mono()
        if self.vcio_error and self.vcio_t is not None and t - self.vcio_t < SEARCH_S:
            return None
        self.vcio_t = t
        try:
            value = self.ask_throttled()
        except OSError as e:
            self.vcio_error = str(e) or type(e).__name__
            return None
        self.vcio_error = None
        return value

    def read(self) -> dict:
        if None in (self.soc, self.clock, self.volt) and self.mono() - self.searched >= SEARCH_S:
            self.search()
        value = self._throttled()
        alarm = _text(self.volt)
        alarm = None if alarm not in ("0", "1") else alarm == "1"
        now, seen = {}, {}
        for name, bit in BITS.items():
            if value is not None:
                now[name] = bool(value & (1 << bit))
                ever = now[name] or bool(value & (1 << (bit + 16)))
            else:
                now[name] = alarm if name == "under_voltage" else None
                ever = bool(now[name])
            if name == "under_voltage" and alarm:
                ever = True
            if ever:
                self.seen[name] = True
            known = value is not None or (name == "under_voltage" and alarm is not None)
            seen[name] = True if self.seen[name] else (False if known else None)
        return {"soc_temp_c": _milli(self.soc), "clock_temp_c": self._clock_temp(),
                "get_throttled": f"0x{value:X}" if value is not None else None, "now": now, "seen": seen}
