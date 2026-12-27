# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Part of the support for the oeHoe stack."""

from __future__ import annotations

import fcntl
import logging
import os
import socket
from pathlib import Path


def sd_notify(text: str, env=os.environ) -> bool:
    address = env.get("NOTIFY_SOCKET", "")
    if not address:
        return False
    if address.startswith("@"):
        address = "\0" + address[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.connect(address)
            s.sendall(text.encode("ascii"))
    except OSError:
        return False
    return True


class JournalFormatter(logging.Formatter):
    PRIO = {logging.CRITICAL: 2, logging.ERROR: 3, logging.WARNING: 4, logging.INFO: 6, logging.DEBUG: 7}

    def format(self, record: logging.LogRecord) -> str:
        return f"<{self.PRIO.get(record.levelno, 6)}>{super().format(record)}"


def set_up_log(name: str, err, env=os.environ) -> logging.Logger:
    h = logging.StreamHandler(err)
    h.setFormatter(JournalFormatter("%(message)s") if env.get("JOURNAL_STREAM")
                   else logging.Formatter("%(asctime)s %(message)s"))
    lg = logging.getLogger(name)
    lg.handlers[:] = [h]
    lg.setLevel(logging.INFO)
    lg.propagate = False
    return lg


def single_instance(path, name: str) -> int:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise OSError(f"the service {name} already runs") from None
    return fd
