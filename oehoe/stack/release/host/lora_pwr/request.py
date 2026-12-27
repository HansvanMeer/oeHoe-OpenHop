# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Part of the support for the oeHoe stack."""

from __future__ import annotations

import grp
import json
import logging
import os
import pwd
import queue
import socket
import stat
import struct
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from .settings import FAN_FIXED_LOW_PCT, FAN_MODES, LED_MODES, Settings, pct_problem

log = logging.getLogger("lora_pwr")

SOCKET = Path("/run/lora-pwr/request.sock")
GROUP = "lora-pwr"
FORMAT = 3
KNOWN = ("fan_min", "fan_mode", "leds")
LINE_MAX = 4096
LINE_WAIT_S = 1.0
REQUEST_WAIT_S = 3.0
ACCEPTED, REFUSED, ERROR, UNCERTAIN = "accepted", "refused", "error", "uncertain"


def shown(value) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError):
        return repr(value)


def echo(value):
    try:
        json.dumps(value, allow_nan=False)
    except (TypeError, ValueError):
        return None
    return value


def reason(code: str, text: str, **keys) -> dict:
    return {"code": code, **keys, "text": text}


def answer(request, result: str, why: Optional[dict] = None, **extra) -> dict:
    return {"format": FORMAT, "request": echo(request), "result": result, "reason": why, "notes": [], **extra}


def accepted(name: str, settings: Settings, pwm_pct: Optional[float], cold_stop: bool = False) -> dict:
    if name in ("fan_min", "fan_mode"):
        return answer(name, ACCEPTED, fan={"pwm_pct": pwm_pct, "min_pct": settings.fan_min_pct,
                                           "mode": settings.fan_mode, "cold_stop": cold_stop,
                                           "fixed_pct": settings.fan_fixed_pct})
    return answer(name, ACCEPTED, led_settings=settings.led_settings())


def failed(name: str, error: BaseException, written: bool) -> dict:
    text = f"{type(error).__name__}: {error}" if str(error) else type(error).__name__
    if written:
        return answer(name, UNCERTAIN, reason("service_error", f"error in the service: {text}; the setting is stored, "
                                                               "the result is not certain: look in state.json",
                                              error=text, written=True))
    return answer(name, ERROR, reason("service_error", f"error in the service: {text}; nothing changed", error=text,
                                      written=False))


class Invalid(Exception):
    def __init__(self, request, why: dict):
        super().__init__(why["text"])
        self.request, self.reason = request, why


def bad_message(detail: str) -> Invalid:
    return Invalid(None, reason("bad_message", f"bad message: {detail}", detail=detail))


def parse(line: bytes) -> dict:
    try:
        d = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise bad_message("no valid JSON in UTF-8") from None
    if not isinstance(d, dict):
        raise bad_message("no JSON object")
    fmt, name = d.get("format"), d.get("request")
    if isinstance(fmt, bool) or not isinstance(fmt, (int, float)) or fmt != FORMAT:
        raise Invalid(name, reason("unknown_format", f"unknown format {shown(fmt)}: this socket knows format 3 only",
                                   format=echo(fmt)))
    if not isinstance(name, str) or name not in KNOWN:
        raise Invalid(name, reason("unknown_request", f"unknown request {shown(name)} (known: {', '.join(KNOWN)})",
                                   request=echo(name), known=list(KNOWN)))
    return d


def whole_pct(d: dict, key: str, low: int = 0) -> int:
    name, v = d["request"], d.get(key)
    if v is None:
        raise Invalid(name, reason("missing_key", f"{key} is missing", key=key))
    problem = pct_problem(v, low)
    if problem == "not_a_number":
        raise Invalid(name, reason("not_a_number", f"{key} is not a number", key=key))
    if problem == "out_of_range":
        raise Invalid(name, reason("out_of_range", f"{key} {shown(v)} lies outside {low} to 100", key=key, value=v,
                                   min=low, max=100))
    if problem == "not_a_step":
        raise Invalid(name, reason("not_a_step", f"{key} {shown(v)} is not a whole percent", key=key, value=v, step=1))
    return int(v)


def choice(d: dict, key: str, allowed: tuple) -> Optional[str]:
    v = d.get(key)
    if v is not None and (not isinstance(v, str) or v not in allowed):
        raise Invalid(d["request"], reason("unknown_choice", f"{key} {shown(v)} is not one of {', '.join(allowed)}",
                                           key=key, value=echo(v), allowed=list(allowed)))
    return v


def check(d: dict) -> dict:
    name = d["request"]
    if name == "fan_min":
        return {"fan_min_pct": whole_pct(d, "fan_min_pct")}
    if name == "fan_mode":
        mode = choice(d, "mode", FAN_MODES)
        if mode is None:
            raise Invalid(name, reason("missing_key", "mode is missing", key="mode"))
        changes = {"fan_mode": mode}
        if d.get("fan_fixed_pct") is not None:
            changes["fan_fixed_pct"] = whole_pct(d, "fan_fixed_pct", FAN_FIXED_LOW_PCT)
        return changes
    changes = {}
    mode = choice(d, "mode", LED_MODES)
    if mode is not None:
        changes["led_mode"] = mode
    if d.get("brightness_pct") is not None:
        changes["led_brightness_pct"] = whole_pct(d, "brightness_pct")
    if not changes:
        raise Invalid(name, reason("missing_key", "mode is missing (send mode, brightness_pct or both)", key="mode"))
    return changes


def sender_allowed(uid: int, gid: int, group: str, own_uid: Optional[int] = None) -> bool:
    if uid in (0, os.getuid() if own_uid is None else own_uid):
        return True
    try:
        g = grp.getgrnam(group)
    except KeyError:
        return False
    if gid == g.gr_gid:
        return True
    try:
        pw = pwd.getpwuid(uid)
    except KeyError:
        return False
    return pw.pw_name in g.gr_mem or pw.pw_gid == g.gr_gid


class Request:
    def __init__(self, name: str, changes: dict, sender: dict):
        self.name, self.changes, self.sender = name, changes, sender
        self._lock = threading.Lock()
        self.status = "waiting"
        self.answer: Optional[dict] = None
        self.done = threading.Event()

    def take(self) -> bool:
        with self._lock:
            if self.status != "waiting":
                return False
            self.status = "taken"
            return True

    def finish(self, a: dict) -> None:
        with self._lock:
            self.answer, self.status = a, "done"
        self.done.set()

    def give_up(self) -> bool:
        with self._lock:
            if self.status != "waiting":
                return False
            self.status = "given up"
            return True


def peer(conn: socket.socket) -> tuple:
    return struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))


class Listener(threading.Thread):
    def __init__(self, requests: queue.Queue, path=SOCKET, group: str = GROUP, line_wait_s: float = LINE_WAIT_S,
                 request_wait_s: float = REQUEST_WAIT_S, allowed: Callable = sender_allowed):
        super().__init__(name="request.sock", daemon=True)
        self.requests, self.path, self.group = requests, Path(path), group
        self.line_wait_s, self.request_wait_s, self.allowed = line_wait_s, request_wait_s, allowed
        self.stop = threading.Event()
        self.sock: Optional[socket.socket] = None
        self.last_error = ""

    def open(self) -> None:
        try:
            st = os.lstat(self.path)
        except FileNotFoundError:
            st = None
        if st is not None:
            if not stat.S_ISSOCK(st.st_mode):
                raise OSError(f"{self.path} exists and is not a socket: left alone")
            os.unlink(self.path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            old = os.umask(0o117)
            try:
                s.bind(str(self.path))
            finally:
                os.umask(old)
            os.chmod(self.path, 0o660)
            try:
                gid = grp.getgrnam(self.group).gr_gid
            except KeyError:
                log.warning(f"the group {self.group} does not exist: only root can send requests to {self.path}. "
                            "Install systemd/lora-pwr.sysusers and restart lora-pwr")
            else:
                try:
                    os.chown(self.path, -1, gid)
                except OSError as e:
                    log.warning(f"the group of {self.path} cannot be set to {self.group}: {e}")
            s.listen(4)
            s.settimeout(0.5)
        except BaseException:
            s.close()
            raise
        self.sock = s

    def close(self) -> None:
        self.stop.set()
        if self.sock is None:
            return
        self.sock.close()
        try:
            if stat.S_ISSOCK(os.lstat(self.path).st_mode):
                os.unlink(self.path)
        except OSError:
            pass

    def run(self) -> None:
        if self.sock is None:
            log.error(f"the request socket {self.path} was not opened: no requests")
            return
        while not self.stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except Exception as e:
                if self.stop.is_set():
                    return
                if str(e) != self.last_error:
                    log.warning(f"the request socket cannot take a connection: {e}")
                    self.last_error = str(e)
                self.stop.wait(1.0)
                continue
            self.last_error = ""
            try:
                self.connection(conn)
            except Exception:
                log.exception("error on a connection of the request socket")
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    def read_line(self, conn: socket.socket) -> bytes:
        end = time.monotonic() + self.line_wait_s
        buf = b""
        while b"\n" not in buf:
            if len(buf) > LINE_MAX:
                raise bad_message(f"message longer than {LINE_MAX} bytes")
            left = end - time.monotonic()
            if left <= 0:
                raise bad_message(f"no whole line within {self.line_wait_s:g} s")
            conn.settimeout(left)
            try:
                chunk = conn.recv(LINE_MAX + 1 - len(buf))
            except socket.timeout:
                raise bad_message(f"no whole line within {self.line_wait_s:g} s") from None
            if not chunk:
                break
            buf += chunk
        line = buf.split(b"\n", 1)[0]
        if len(line) > LINE_MAX:
            raise bad_message(f"message longer than {LINE_MAX} bytes")
        if not line.strip():
            raise bad_message("empty message")
        return line

    def connection(self, conn: socket.socket) -> None:
        try:
            a = self.decide(conn)
        except Exception as e:
            log.exception("error on a connection of the request socket")
            a = failed(None, e, written=False)
        conn.settimeout(1.0)
        try:
            conn.sendall((json.dumps(a, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8"))
        except OSError:
            pass

    def decide(self, conn: socket.socket) -> dict:
        pid, uid, gid = peer(conn)
        sender = {"uid": uid, "pid": pid}
        try:
            line, bad = self.read_line(conn), None
        except Invalid as e:
            line, bad = None, e
        except OSError as e:
            line, bad = None, bad_message(f"cannot be read: {e}")
        if not self.allowed(uid, gid, self.group):
            log.warning(f"request refused: uid {uid} (pid {pid}) is not in the group {self.group}")
            return answer(None, REFUSED, reason("sender_not_allowed",
                                                f"the sender (uid {uid}) is not in the group {self.group}",
                                                uid=uid, group=self.group))
        if bad is not None:
            return answer(bad.request, ERROR, bad.reason)
        try:
            return self.handle(parse(line), sender)
        except Invalid as e:
            return answer(e.request, ERROR, e.reason)

    def handle(self, d: dict, sender: dict) -> dict:
        name = d["request"]
        req = Request(name, check(d), sender)
        self.requests.put(req)
        wait = self.request_wait_s
        if req.done.wait(wait):
            return req.answer
        if req.give_up():
            return answer(name, ERROR, reason("service_busy", f"the service did not get to the request within "
                                                              f"{wait:g} s (the bus is slow or busy): nothing changed",
                                              wait_s=wait))
        if req.done.wait(2 * wait):
            return req.answer
        return answer(name, UNCERTAIN, reason("result_unknown", f"the service is carrying out the request, but the "
                                                                f"result did not come within {3 * wait:g} s: look in "
                                                                "state.json", wait_s=3 * wait))


def send(path, message: str, timeout: float = 20.0) -> dict:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        s.connect(str(path))
        s.sendall(message.encode("utf-8").rstrip(b"\n") + b"\n")
        buf = b""
        while b"\n" not in buf:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    return json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
