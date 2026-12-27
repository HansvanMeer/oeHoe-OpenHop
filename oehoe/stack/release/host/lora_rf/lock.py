# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Part of the support for the oeHoe stack."""

from __future__ import annotations

import contextlib
import datetime
import fcntl
import os
import stat
import tempfile
import time
from pathlib import Path

_FLAGS = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
MARKER = Path("/var/lib/lora-rf/bootloader")
RECOVER = "python3 -m lora_rf.update --back"


def _open(path) -> int:
    try:
        fd = os.open(path, _FLAGS)
    except PermissionError as e:
        raise PermissionError(f"no permission on {path} (for the lock): put the user in the group i2c") from e
    try:
        mode = os.fstat(fd).st_mode
        if not (stat.S_ISCHR(mode) or stat.S_ISREG(mode)):
            raise OSError(f"{path} is not the device of a bus: no lock")
    except BaseException:
        os.close(fd)
        raise
    return fd


@contextlib.contextmanager
def exclusive(path, wait_s: float = 10.0, sleep=time.sleep, now=time.monotonic):
    fd = _open(path)
    try:
        end = now() + wait_s
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if now() >= end:
                    raise OSError(f"the lock on {path} stays taken: another program uses the controller, for "
                                  "example an update of the RF board") from None
                sleep(0.05)
        yield
    finally:
        os.close(fd)


@contextlib.contextmanager
def shared(path):
    try:
        fd = _open(path)
    except OSError:
        yield False
        return
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True
    finally:
        os.close(fd)


@contextlib.contextmanager
def shared_or_error(path):
    fd = _open(path)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            raise OSError(f"the lock on {path} is taken: the update or the bootloader command runs. Try again when "
                          "that is done") from None
        yield
    finally:
        os.close(fd)


def marker_state(path) -> str | None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as e:
        return f"marker {path} cannot be checked ({e})"
    since = datetime.datetime.fromtimestamp(st.st_mtime, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return f"marker {path} since {since}"


def set_marker(path, text: str) -> bool:
    path = Path(path)
    if not path.parent.is_dir():
        return False
    fd, new = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}-")
    try:
        try:
            os.fchmod(fd, 0o664)
            os.write(fd, (text.rstrip("\n") + "\n").encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(new, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(new)
        raise
    with contextlib.suppress(OSError):
        d = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.fsync(d)
        finally:
            os.close(d)
    return True


MARKER_TEXT_MAX = 200


def marker_text(path) -> str | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
    except FileNotFoundError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"{path} is not a regular file")
        lines = os.read(fd, 4096).decode("utf-8", "replace").splitlines()
    finally:
        os.close(fd)
    if not lines:
        return ""
    return "".join(c if c.isprintable() else "?" for c in lines[0].strip()[:MARKER_TEXT_MAX])


def clear_marker(path) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
