# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Part of the support for the oeHoe stack."""

from __future__ import annotations

import os
import re
import subprocess
import tempfile

from . import protocol as p
from .board import OTP_AREA, OTP_SIZE

MIN_VERSION = (0, 7)
PAGE = 2048
TIME_FIXED_S = 10.0
TIME_PER_KB_S = 2.0


class FlashError(Exception):
    pass


def time_limit(nbytes: int) -> float:
    return TIME_FIXED_S + TIME_PER_KB_S * nbytes / 1024


class Stm32Flash:
    def __init__(self, device: str, address: int = p.I2C_ADDR, exe: str = "stm32flash", run=subprocess.run):
        self.device = device
        self.address = address
        self.exe = exe
        self.run = run

    def _exec(self, cmd: list, timeout_s: float):
        try:
            return self.run(cmd, capture_output=True, text=True, timeout=timeout_s)
        except FileNotFoundError:
            raise FlashError(f"{self.exe} not found: sudo apt install stm32flash") from None
        except subprocess.TimeoutExpired:
            raise FlashError(f"{' '.join(cmd)}: no answer within {timeout_s:.0f} s; stm32flash was stopped") from None

    def _call(self, args: list, timeout_s: float) -> None:
        cmd = [self.exe, "-a", f"0x{self.address:02X}"] + args + [self.device]
        r = self._exec(cmd, timeout_s)
        if r.returncode != 0:
            raise FlashError(f"{' '.join(cmd)}: {(r.stderr or r.stdout).strip()}")

    def check_version(self) -> tuple:
        r = self._exec([self.exe, os.devnull], TIME_FIXED_S)
        m = re.search(r"stm32flash (\d+)\.(\d+)", (r.stdout or "") + (r.stderr or ""))
        if not m:
            raise FlashError(f"the version of {self.exe} cannot be read")
        version = (int(m.group(1)), int(m.group(2)))
        if version < MIN_VERSION:
            raise FlashError(f"{self.exe} {version[0]}.{version[1]} is too old: 0.7 or newer needed")
        return version

    def read(self, addr: int, length: int) -> bytes:
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "read.bin")
            self._call(["-S", f"0x{addr:08X}:{length}", "-r", path], time_limit(length))
            with open(path, "rb") as f:
                data = f.read()
        if len(data) != length:
            raise FlashError(f"{len(data)} bytes read, expected {length}")
        return data

    def read_otp(self) -> bytes:
        return self.read(OTP_AREA, OTP_SIZE)

    def erase(self, addr: int, length: int) -> None:
        if addr % PAGE or length % PAGE or length <= 0:
            raise ValueError("only whole pages of 2 kB can be erased")
        self._call(["-S", f"0x{addr:08X}:{length}", "-o"], time_limit(0))

    def write(self, data: bytes, addr: int, erase_len: int | None = None) -> None:
        length = len(data) if erase_len is None else erase_len
        if length < len(data):
            raise ValueError("the erased range is smaller than the data")
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "write.bin")
            with open(path, "wb") as f:
                f.write(data)
            self._call(["-S", f"0x{addr:08X}:{length}", "-f", "-w", path, "-v"], time_limit(2 * len(data)))

    def go(self, addr: int) -> None:
        self._call(["-g", f"0x{addr:08X}"], TIME_FIXED_S)
