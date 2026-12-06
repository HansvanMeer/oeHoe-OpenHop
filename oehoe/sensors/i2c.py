# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Reading registers over I2C with the Linux i2c-dev interface, standard library only.

A register is read in one combined transfer (``I2C_RDWR``: write the pointer,
repeated start, read), so another program on the same bus cannot move the
register pointer in between. Meshtastic and OpenHop may read the same chips.
"""

from __future__ import annotations

import ctypes
import fcntl
import os
import threading
from typing import Protocol

I2C_RDWR = 0x0707
I2C_M_RD = 0x0001


class I2CBus(Protocol):
    def read_register(self, address: int, register: int, length: int) -> bytes:
        """Read ``length`` bytes starting at ``register`` of the chip at ``address``."""


class _Msg(ctypes.Structure):
    _fields_ = [
        ("addr", ctypes.c_uint16),
        ("flags", ctypes.c_uint16),
        ("len", ctypes.c_uint16),
        ("buf", ctypes.POINTER(ctypes.c_uint8)),
    ]


class _RdwrData(ctypes.Structure):
    _fields_ = [("msgs", ctypes.POINTER(_Msg)), ("nmsgs", ctypes.c_uint32)]


class LinuxI2CBus:
    """``/dev/i2c-<number>``; the device is opened per read and closed again."""

    def __init__(self, number: int = 1) -> None:
        self.path = f"/dev/i2c-{int(number)}"
        self._lock = threading.Lock()

    def read_register(self, address: int, register: int, length: int) -> bytes:
        pointer = (ctypes.c_uint8 * 1)(register & 0xFF)
        data = (ctypes.c_uint8 * length)()
        msgs = (_Msg * 2)(
            _Msg(address, 0, 1, ctypes.cast(pointer, ctypes.POINTER(ctypes.c_uint8))),
            _Msg(address, I2C_M_RD, length, ctypes.cast(data, ctypes.POINTER(ctypes.c_uint8))),
        )
        transfer = _RdwrData(ctypes.cast(msgs, ctypes.POINTER(_Msg)), 2)
        with self._lock:
            fd = os.open(self.path, os.O_RDWR)
            try:
                fcntl.ioctl(fd, I2C_RDWR, transfer)
            finally:
                os.close(fd)
        return bytes(data)
