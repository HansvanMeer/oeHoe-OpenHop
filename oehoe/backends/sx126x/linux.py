# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Part of the support for the oeHoe stack."""
from __future__ import annotations

import ctypes
import fcntl
import os
import select
import struct
import time
from typing import Optional, Sequence

_IOC_WRITE = 1
_IOC_READ = 2


def _ioc(direction: int, kind: int, number: int, size: int) -> int:
    return (direction << 30) | (size << 16) | (kind << 8) | number


SPI_IOC_MAGIC = ord("k")
SPI_TRANSFER = struct.Struct("=QQIIHBBBBBB")
SPI_IOC_MESSAGE_1 = _ioc(_IOC_WRITE, SPI_IOC_MAGIC, 0, SPI_TRANSFER.size)
SPI_IOC_WR_MODE = _ioc(_IOC_WRITE, SPI_IOC_MAGIC, 1, 1)
SPI_IOC_WR_BITS_PER_WORD = _ioc(_IOC_WRITE, SPI_IOC_MAGIC, 3, 1)
SPI_IOC_WR_MAX_SPEED_HZ = _ioc(_IOC_WRITE, SPI_IOC_MAGIC, 4, 4)


class SpiDevice:
    def __init__(self, path: str, speed_hz: int = 2_000_000, mode: int = 0) -> None:
        self.path = path
        self.speed_hz = int(speed_hz)
        self.fd = os.open(path, os.O_RDWR | os.O_CLOEXEC)
        try:
            fcntl.ioctl(self.fd, SPI_IOC_WR_MODE, struct.pack("=B", mode))
            fcntl.ioctl(self.fd, SPI_IOC_WR_BITS_PER_WORD, struct.pack("=B", 8))
            fcntl.ioctl(self.fd, SPI_IOC_WR_MAX_SPEED_HZ, struct.pack("=I", self.speed_hz))
        except OSError:
            os.close(self.fd)
            raise

    def transfer(self, data: bytes) -> bytes:
        n = len(data)
        tx = ctypes.create_string_buffer(bytes(data), n)
        rx = ctypes.create_string_buffer(n)
        xfer = SPI_TRANSFER.pack(ctypes.addressof(tx), ctypes.addressof(rx), n, self.speed_hz, 0, 8, 0, 0, 0, 0, 0)
        fcntl.ioctl(self.fd, SPI_IOC_MESSAGE_1, xfer)
        return rx.raw[:n]

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1


GPIO_V2_LINES_MAX = 64
GPIO_V2_LINE_NUM_ATTRS_MAX = 10
GPIO_V2_LINE_FLAG_INPUT = 1 << 2
GPIO_V2_LINE_FLAG_OUTPUT = 1 << 3
GPIO_V2_LINE_FLAG_EDGE_RISING = 1 << 4
GPIO_V2_LINE_ATTR_ID_FLAGS = 1
GPIO_V2_LINE_ATTR_ID_OUTPUT_VALUES = 2
GPIO_V2_LINE_EVENT_RISING_EDGE = 1

LINE_REQUEST_SIZE = 592
_REQ_CONSUMER = 256
_REQ_CONFIG = 288
_REQ_ATTRS = _REQ_CONFIG + 32
_ATTR = struct.Struct("=IIQQ")
_REQ_NUM_LINES = 560
_REQ_FD = 588
LINE_VALUES = struct.Struct("=QQ")
LINE_EVENT = struct.Struct("=QIIII24x")

GPIO_V2_GET_LINE_IOCTL = _ioc(_IOC_READ | _IOC_WRITE, 0xB4, 0x07, LINE_REQUEST_SIZE)
GPIO_V2_LINE_GET_VALUES_IOCTL = _ioc(_IOC_READ | _IOC_WRITE, 0xB4, 0x0E, LINE_VALUES.size)
GPIO_V2_LINE_SET_VALUES_IOCTL = _ioc(_IOC_READ | _IOC_WRITE, 0xB4, 0x0F, LINE_VALUES.size)


def line_request(offsets: Sequence[int], consumer: str, *, outputs: dict[int, int],
                 rising: Sequence[int] = (), event_buffer_size: int = 16) -> bytearray:
    if not 1 <= len(offsets) <= GPIO_V2_LINES_MAX:
        raise ValueError("1 to 64 lines")
    index = {line: i for i, line in enumerate(offsets)}
    buf = bytearray(LINE_REQUEST_SIZE)
    struct.pack_into(f"={len(offsets)}I", buf, 0, *offsets)
    name = consumer.encode("ascii", "replace")[:31]
    buf[_REQ_CONSUMER:_REQ_CONSUMER + len(name)] = name
    attrs: list[tuple[int, int, int]] = []
    out_mask = sum(1 << index[line] for line in outputs)
    if out_mask:
        attrs.append((GPIO_V2_LINE_ATTR_ID_FLAGS, GPIO_V2_LINE_FLAG_OUTPUT, out_mask))
        values = sum(1 << index[line] for line, value in outputs.items() if value)
        attrs.append((GPIO_V2_LINE_ATTR_ID_OUTPUT_VALUES, values, out_mask))
    edge_mask = sum(1 << index[line] for line in rising)
    if edge_mask:
        attrs.append((GPIO_V2_LINE_ATTR_ID_FLAGS, GPIO_V2_LINE_FLAG_INPUT | GPIO_V2_LINE_FLAG_EDGE_RISING, edge_mask))
    struct.pack_into("=QI", buf, _REQ_CONFIG, GPIO_V2_LINE_FLAG_INPUT, len(attrs))
    for i, attr in enumerate(attrs):
        _ATTR.pack_into(buf, _REQ_ATTRS + _ATTR.size * i, attr[0], 0, attr[1], attr[2])
    struct.pack_into("=II", buf, _REQ_NUM_LINES, len(offsets), event_buffer_size if edge_mask else 0)
    return buf


class GpioLines:
    def __init__(self, chip: str, offsets: Sequence[int], consumer: str, *, outputs: dict[int, int],
                 rising: Sequence[int] = ()) -> None:
        self.offsets = list(offsets)
        self._index = {line: i for i, line in enumerate(self.offsets)}
        chip_fd = os.open(chip, os.O_RDWR | os.O_CLOEXEC)
        try:
            buf = line_request(self.offsets, consumer, outputs=outputs, rising=rising)
            fcntl.ioctl(chip_fd, GPIO_V2_GET_LINE_IOCTL, buf, True)
        finally:
            os.close(chip_fd)
        self.fd = struct.unpack_from("=i", buf, _REQ_FD)[0]
        self._poll = select.poll()
        self._poll.register(self.fd, select.POLLIN | select.POLLPRI)
        self._wake: Optional[int] = None

    def add_wake(self, fd: int) -> None:
        self._wake = fd
        self._poll.register(fd, select.POLLIN)

    def get(self, line: int) -> int:
        bit = 1 << self._index[line]
        buf = bytearray(LINE_VALUES.pack(0, bit))
        fcntl.ioctl(self.fd, GPIO_V2_LINE_GET_VALUES_IOCTL, buf, True)
        return 1 if LINE_VALUES.unpack(buf)[0] & bit else 0

    def set(self, line: int, value: int) -> None:
        bit = 1 << self._index[line]
        fcntl.ioctl(self.fd, GPIO_V2_LINE_SET_VALUES_IOCTL, LINE_VALUES.pack(bit if value else 0, bit))

    def wait_edge(self, timeout_s: float) -> Optional[int]:
        ready = {fd for fd, _ in self._poll.poll(max(0, int(timeout_s * 1000)))}
        if not ready:
            return None
        if self._wake is not None and self._wake in ready:
            try:
                while os.read(self._wake, 64):
                    pass
            except OSError:
                pass
        if self.fd not in ready:
            return None
        data = os.read(self.fd, LINE_EVENT.size * 16)
        last = None
        for off in range(0, len(data) - LINE_EVENT.size + 1, LINE_EVENT.size):
            ts, kind, _, _, _ = LINE_EVENT.unpack_from(data, off)
            if kind == GPIO_V2_LINE_EVENT_RISING_EDGE:
                last = ts
        return last if last is not None else time.monotonic_ns()

    def close(self) -> None:
        if self.fd >= 0:
            for fd in (self.fd, self._wake):
                if fd is None:
                    continue
                try:
                    self._poll.unregister(fd)
                except (KeyError, ValueError):
                    pass
            self._wake = None
            os.close(self.fd)
            self.fd = -1
