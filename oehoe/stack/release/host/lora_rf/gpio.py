# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Part of the support for the oeHoe stack."""

from __future__ import annotations

import ctypes
import fcntl
import os
from pathlib import Path

GPIO_MAX_NAME_SIZE = 32
GPIO_V2_LINES_MAX = 64
GPIO_V2_LINE_NUM_ATTRS_MAX = 10
FLAG_INPUT = 1 << 2
FLAG_EDGE_RISING = 1 << 4
FLAG_EDGE_FALLING = 1 << 5
FLAG_BIAS_PULL_UP = 1 << 8


class _Attr(ctypes.Structure):
    _fields_ = [("id", ctypes.c_uint32), ("padding", ctypes.c_uint32), ("value", ctypes.c_uint64)]


class _ConfigAttr(ctypes.Structure):
    _fields_ = [("attr", _Attr), ("mask", ctypes.c_uint64)]


class _Config(ctypes.Structure):
    _fields_ = [("flags", ctypes.c_uint64), ("num_attrs", ctypes.c_uint32), ("padding", ctypes.c_uint32 * 5),
                ("attrs", _ConfigAttr * GPIO_V2_LINE_NUM_ATTRS_MAX)]


class _Request(ctypes.Structure):
    _fields_ = [("offsets", ctypes.c_uint32 * GPIO_V2_LINES_MAX), ("consumer", ctypes.c_char * GPIO_MAX_NAME_SIZE),
                ("config", _Config), ("num_lines", ctypes.c_uint32), ("event_buffer_size", ctypes.c_uint32),
                ("padding", ctypes.c_uint32 * 5), ("fd", ctypes.c_int32)]


class _LineInfo(ctypes.Structure):
    _fields_ = [("name", ctypes.c_char * GPIO_MAX_NAME_SIZE), ("consumer", ctypes.c_char * GPIO_MAX_NAME_SIZE),
                ("offset", ctypes.c_uint32), ("num_attrs", ctypes.c_uint32), ("flags", ctypes.c_uint64),
                ("attrs", _Attr * GPIO_V2_LINE_NUM_ATTRS_MAX), ("padding", ctypes.c_uint32 * 4)]


class _ChipInfo(ctypes.Structure):
    _fields_ = [("name", ctypes.c_char * GPIO_MAX_NAME_SIZE), ("label", ctypes.c_char * GPIO_MAX_NAME_SIZE),
                ("lines", ctypes.c_uint32)]


class _Event(ctypes.Structure):
    _fields_ = [("timestamp_ns", ctypes.c_uint64), ("id", ctypes.c_uint32), ("offset", ctypes.c_uint32),
                ("seqno", ctypes.c_uint32), ("line_seqno", ctypes.c_uint32), ("padding", ctypes.c_uint32 * 6)]


class _Values(ctypes.Structure):
    _fields_ = [("bits", ctypes.c_uint64), ("mask", ctypes.c_uint64)]


def _ioc(direction: int, nr: int, size: int) -> int:
    return (direction << 30) | (size << 16) | (0xB4 << 8) | nr


GPIO_GET_CHIPINFO_IOCTL = _ioc(2, 0x01, ctypes.sizeof(_ChipInfo))
GPIO_V2_GET_LINEINFO_IOCTL = _ioc(3, 0x05, ctypes.sizeof(_LineInfo))
GPIO_V2_GET_LINE_IOCTL = _ioc(3, 0x07, ctypes.sizeof(_Request))
GPIO_V2_LINE_GET_VALUES_IOCTL = _ioc(3, 0x0E, ctypes.sizeof(_Values))
EVENT_SIZE = ctypes.sizeof(_Event)


def find_line(name: str, dev=Path("/dev"), ioctl=fcntl.ioctl, opener=os.open, closer=os.close, hint: str = "") -> tuple:
    for chip in sorted(dev.glob("gpiochip*")):
        try:
            fd = opener(str(chip), os.O_RDONLY | os.O_CLOEXEC)
        except OSError:
            continue
        try:
            info = _ChipInfo()
            ioctl(fd, GPIO_GET_CHIPINFO_IOCTL, info)
            for i in range(info.lines):
                li = _LineInfo()
                li.offset = i
                ioctl(fd, GPIO_V2_GET_LINEINFO_IOCTL, li)
                if li.name.decode("ascii", "replace") == name:
                    return chip, i
        except OSError:
            continue
        finally:
            closer(fd)
    raise OSError(f"no GPIO line named {name} found in {dev}/gpiochip*" + (f": {hint}" if hint else ""))


def request_input(chip, offset: int, flags: int, consumer: bytes, ioctl=fcntl.ioctl, opener=os.open,
                  closer=os.close) -> int:
    if not flags & FLAG_INPUT:
        raise ValueError("only inputs: this module never drives a line")
    fd = opener(str(chip), os.O_RDONLY | os.O_CLOEXEC)
    try:
        req = _Request()
        req.offsets[0] = offset
        req.consumer = consumer[:GPIO_MAX_NAME_SIZE - 1]
        req.config.flags = flags
        req.num_lines = 1
        req.event_buffer_size = 64
        ioctl(fd, GPIO_V2_GET_LINE_IOCTL, req)
    finally:
        closer(fd)
    os.set_blocking(req.fd, False)
    return req.fd


class InputLine:
    def __init__(self, chip, offset: int, consumer: bytes, ioctl=fcntl.ioctl, opener=os.open, reader=os.read,
                 closer=os.close):
        self.chip, self.offset, self.consumer = chip, offset, consumer
        self._ioctl, self._open, self._read, self._close = ioctl, opener, reader, closer
        self.fd = -1

    def open(self) -> None:
        self.fd = request_input(self.chip, self.offset, FLAG_INPUT | FLAG_EDGE_RISING | FLAG_EDGE_FALLING |
                                FLAG_BIAS_PULL_UP, self.consumer, self._ioctl, self._open, self._close)

    def close(self) -> None:
        if self.fd >= 0:
            self._close(self.fd)
            self.fd = -1

    def fileno(self) -> int:
        return self.fd

    def value(self) -> int:
        v = _Values()
        v.mask = 1
        self._ioctl(self.fd, GPIO_V2_LINE_GET_VALUES_IOCTL, v)
        return int(v.bits & 1)

    def edges(self) -> int:
        n = 0
        while True:
            try:
                data = self._read(self.fd, EVENT_SIZE * 16)
            except BlockingIOError:
                break
            if not data:
                break
            n += len(data) // EVENT_SIZE
            if len(data) < EVENT_SIZE * 16:
                break
        return n
