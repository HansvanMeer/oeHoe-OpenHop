# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Part of the support for the oeHoe stack."""

from __future__ import annotations

import ctypes
import fcntl
import os

I2C_FUNCS = 0x0705
I2C_RDWR = 0x0707
I2C_M_RD = 0x0001
I2C_FUNC_I2C = 0x00000001


class _Msg(ctypes.Structure):
    _fields_ = [
        ("addr", ctypes.c_uint16),
        ("flags", ctypes.c_uint16),
        ("len", ctypes.c_uint16),
        ("buf", ctypes.POINTER(ctypes.c_uint8)),
    ]


class _RdwrData(ctypes.Structure):
    _fields_ = [("msgs", ctypes.POINTER(_Msg)), ("nmsgs", ctypes.c_uint32)]


class LinuxI2C:
    def __init__(self, path: str, ioctl=fcntl.ioctl, opener=os.open, closer=os.close) -> None:
        self.path = path
        self._ioctl = ioctl
        self._close = closer
        try:
            self._fd = opener(path, os.O_RDWR)
        except PermissionError as e:
            raise PermissionError(f"no permission on {path}: put the user in the group i2c") from e
        funcs = ctypes.c_ulong(0)
        try:
            self._ioctl(self._fd, I2C_FUNCS, funcs)
        except OSError:
            self.close()
            raise
        if not funcs.value & I2C_FUNC_I2C:
            self.close()
            raise OSError(f"{path} can only do SMBus, not plain I2C: not usable for the controller")

    def close(self) -> None:
        if self._fd >= 0:
            self._close(self._fd)
            self._fd = -1

    def __enter__(self) -> "LinuxI2C":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _transfer(self, msgs: list) -> None:
        arr = (_Msg * len(msgs))(*msgs)
        self._ioctl(self._fd, I2C_RDWR, _RdwrData(arr, len(msgs)))

    def write(self, addr: int, data: bytes) -> None:
        buf = (ctypes.c_uint8 * len(data)).from_buffer_copy(bytes(data))
        self._transfer([_Msg(addr, 0, len(data), buf)])

    def write_read(self, addr: int, data: bytes, n: int) -> bytes:
        wbuf = (ctypes.c_uint8 * len(data)).from_buffer_copy(bytes(data))
        rbuf = (ctypes.c_uint8 * n)()
        self._transfer([_Msg(addr, 0, len(data), wbuf), _Msg(addr, I2C_M_RD, n, rbuf)])
        return bytes(rbuf)
