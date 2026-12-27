# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Part of the support for the oeHoe stack."""

from __future__ import annotations

import argparse
import collections
import contextlib
import datetime
import grp
import json
import logging
import math
import os
import pwd
import queue
import select
import signal
import socket
import stat
import struct
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from . import advice as adv
from . import format3 as f3
from . import gpio, lock, systemd
from . import records as r
from . import tx_power as tp
from .board import (CMD_ANTENNA_CHECKED, CMD_SAVE, HOST_OPENHOP, REC_STATUS, REC_TX_SETTINGS, BoardError, Refused,
                    RfBoard)
from .tx_power import TX_ATTENUATION_MAX

log = logging.getLogger("lora_rf.service")
log.addHandler(logging.NullHandler())

VERSION = "0.7.0"
DIRECTORY = Path("/run/lora-rf")
STATE = DIRECTORY / "state.json"
SOCKET = DIRECTORY / "request.sock"
GROUP = "lora-rf"

ROUND_S = 1.0
HEARTBEAT_FRESH_S = 10.0
HOST_TIMEOUT_S = 10
LINE_MAX = 4096
LINE_WAIT_S = 1.0
REQUEST_WAIT_S = 3.0
REQUEST_GAP_S = 0.2
RF_INT_GAP_S = 0.2
STATIC_S = 60.0
SAVE_INTERVAL_S = 60.0
SAVES_PER_DAY = 20
SAVE_ATTEMPT_INTERVAL_S = 10.0
SAVE_WAIT_S = 35
COPY_COUNTS = 8
COPY_MAX_COUNTS = 600
COPY_WAIT_S = 2.0
COPY_STEP_S = 0.1

STATIC = ("IDENTITY", "BOARD", "UID", "OTP_LABEL")
EVERY_ROUND = ("STATUS", "MEASUREMENTS", "RX_LEVELS", "COUNTERS", "NOW", "PEAKS", "FULL_POWER_STATE", "TX_SETTINGS",
               "RX_SETTINGS", "LEDS", "NOTIFICATIONS", "HOST", "FULL_POWER", "COMMAND")
FLAG_RF_INT, FLAG_HOST, FLAG_CALIBRATED, FLAG_BUSY = 1 << 2, 1 << 3, 1 << 4, 1 << 7


def utc(t: Optional[float]) -> Optional[str]:
    if t is None:
        return None
    return datetime.datetime.fromtimestamp(t, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _r1(v: Optional[float]) -> Optional[float]:
    return None if v is None else round(v, 1)


def read_json(line: bytes) -> dict:
    try:
        d = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise f3.RequestError(f3.bad_message("no valid JSON in UTF-8")) from None
    if not isinstance(d, dict):
        raise f3.RequestError(f3.bad_message("no JSON object"))
    return d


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


class Heartbeat:
    def __init__(self, mono=time.monotonic):
        self.mono = mono
        self.lock = threading.Lock()
        self.time: Optional[float] = None
        self.noise = (None, None)
        self.sender: Optional[dict] = None
        self.stuck = (None, None)

    def set(self, noise_a, noise_b, sender: dict, stuck: tuple = (None, None)) -> None:
        with self.lock:
            self.time, self.noise, self.sender, self.stuck = self.mono(), (noise_a, noise_b), sender, tuple(stuck)

    def get(self) -> tuple:
        with self.lock:
            age = None if self.time is None else self.mono() - self.time
            return age, self.noise[0], self.noise[1], self.sender, self.stuck

    def fresh(self) -> bool:
        age = self.get()[0]
        return age is not None and age <= HEARTBEAT_FRESH_S


class Request:
    def __init__(self, name: str, data: dict, sender: dict):
        self.name, self.data, self.sender = name, data, sender
        self.lock = threading.Lock()
        self.status = "waiting"
        self.answer: Optional[dict] = None
        self.done = threading.Event()

    def take(self) -> bool:
        with self.lock:
            if self.status != "waiting":
                return False
            self.status = "taken"
            return True

    def finish(self, answer: dict) -> None:
        with self.lock:
            self.answer, self.status = answer, "done"
        self.done.set()

    def give_up(self) -> bool:
        with self.lock:
            if self.status != "waiting":
                return False
            self.status = "given up"
            return True


class Listener(threading.Thread):
    def __init__(self, service: "Service", path: Path, group: str, line_wait_s: float = LINE_WAIT_S,
                 request_wait_s: float = REQUEST_WAIT_S):
        super().__init__(name="socket", daemon=True)
        self.service, self.path, self.group = service, Path(path), group
        self.line_wait_s, self.request_wait_s = line_wait_s, request_wait_s
        self.stop = threading.Event()
        self.sock: Optional[socket.socket] = None

    def open(self) -> None:
        try:
            st = os.lstat(self.path)
        except FileNotFoundError:
            st = None
        if st is not None:
            if not stat.S_ISSOCK(st.st_mode):
                raise OSError(f"{self.path} exists and is not a socket: left alone")
            os.unlink(self.path)
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old = os.umask(0o117)
        try:
            s.bind(str(self.path))
        finally:
            os.umask(old)
        os.chmod(self.path, 0o660)
        try:
            gid = grp.getgrnam(self.group).gr_gid
        except KeyError:
            log.warning(f"the group {self.group} does not exist: only root and the service itself can send requests")
        else:
            try:
                os.chown(self.path, -1, gid)
            except OSError as e:
                log.warning(f"the group of {self.path} cannot be set to {self.group}: {e}")
        s.listen(4)
        s.settimeout(0.5)
        self.sock = s

    def close(self) -> None:
        self.stop.set()
        if self.sock is not None:
            self.sock.close()
        try:
            if stat.S_ISSOCK(os.lstat(self.path).st_mode):
                os.unlink(self.path)
        except OSError:
            pass

    def run(self) -> None:
        while not self.stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                if self.stop.is_set():
                    return
                raise
            try:
                self.connection(conn)
            except Exception:
                log.exception("error on a connection of the socket")
            finally:
                conn.close()

    def read_line(self, conn: socket.socket) -> bytes:
        end = time.monotonic() + self.line_wait_s

        def bad(detail: str) -> f3.RequestError:
            return f3.RequestError(f3.bad_message(detail))
        buf = b""
        while b"\n" not in buf:
            if len(buf) > LINE_MAX:
                raise bad(f"message longer than {LINE_MAX} bytes")
            left = end - time.monotonic()
            if left <= 0:
                raise bad(f"no whole line within {self.line_wait_s:g} s")
            conn.settimeout(left)
            try:
                chunk = conn.recv(LINE_MAX + 1 - len(buf))
            except socket.timeout:
                raise bad(f"no whole line within {self.line_wait_s:g} s") from None
            if not chunk:
                break
            buf += chunk
        line = buf.split(b"\n", 1)[0]
        if len(line) > LINE_MAX:
            raise bad(f"message longer than {LINE_MAX} bytes")
        if not line.strip():
            raise bad("empty message")
        return line

    def connection(self, conn: socket.socket) -> None:
        pid, uid, gid = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                                             struct.calcsize("3i")))
        if not sender_allowed(uid, gid, self.group):
            with contextlib.suppress(f3.RequestError, OSError):
                self.read_line(conn)
            a = f3.answer(None, f3.REFUSED, f3.sender_not_allowed(uid, self.group))
            log.warning(f"request refused: uid {uid} (pid {pid}) is not in the group {self.group}")
        else:
            a = self.answer_to(conn, {"uid": uid, "pid": pid})
        conn.settimeout(1.0)
        try:
            conn.sendall((json.dumps(a, ensure_ascii=False) + "\n").encode("utf-8"))
        except OSError:
            pass

    def answer_to(self, conn: socket.socket, sender: dict) -> dict:
        try:
            d = read_json(self.read_line(conn))
        except f3.RequestError as e:
            return f3.answer(None, f3.ERROR, e.reason)
        try:
            f3.check(d)
        except f3.RequestError as e:
            return f3.answer(d.get("request"), f3.ERROR, e.reason)
        return self.handle(d, sender)

    def handle(self, d: dict, sender: dict) -> dict:
        name = d["request"]
        if name == "heartbeat":
            return self.service.heartbeat(d, sender)
        if not self.service.last_heartbeat.fresh():
            return f3.answer(name, f3.REFUSED, f3.heartbeat_refused(_r1(self.service.last_heartbeat.get()[0]),
                                                                    HEARTBEAT_FRESH_S))
        request = Request(name, d, sender)
        self.service.requests.put(request)
        self.service.wake()
        if request.done.wait(self.request_wait_s):
            return request.answer
        if request.give_up():
            return f3.answer(name, f3.ERROR, f3.service_busy(self.request_wait_s))
        if request.done.wait(2 * self.request_wait_s):
            return request.answer
        return f3.answer(name, f3.UNCERTAIN, f3.result_unknown(3 * self.request_wait_s))


class Service:
    def __init__(self, bus, lock_shared: Callable, marker, path: Path = STATE, socket_path: Path = SOCKET,
                 group: str = GROUP, rf_int=None, rf_int_reason: Optional[dict] = None, mono=time.monotonic,
                 wall=time.time, sleep=time.sleep):
        self.board = RfBoard(bus, retries=3, sleep=sleep)
        self.lock_shared, self.marker = lock_shared, marker
        self.path, self.socket_path, self.group = Path(path), Path(socket_path), group
        self.rf_int = rf_int
        self.rf_int_reason = None if rf_int is not None else (rf_int_reason or f3.rf_int_unreadable("not requested"))
        self.rf_int_error = ""
        self.advice = adv.Advice()
        self.mono, self.wall, self.sleep = mono, wall, sleep
        self.last_heartbeat = Heartbeat(mono)
        self.requests: queue.Queue = queue.Queue()
        self.wake_r, self.wake_w = os.pipe()
        os.set_blocking(self.wake_r, False)
        os.set_blocking(self.wake_w, False)
        self.wake_lock = threading.Lock()
        self.listener: Optional[Listener] = None
        self.start_time = wall()
        self.reported: dict = {}
        self.recs: dict = {}
        self.proto: Optional[tuple] = None
        self.static_t: Optional[float] = None
        self.last_uptime: Optional[tuple] = None
        self.controller_start: Optional[float] = None
        self.restarts = 0
        self.last_restart: Optional[float] = None
        self.set_read(False, f3.not_read_yet())
        self.errors: dict = {}
        self.not_in_firmware: list = []
        self.host_t: Optional[float] = None
        self.host_error = ""
        self.host_writing = False
        self.radio_dbm: Optional[float] = None
        self.saved: collections.deque = collections.deque()
        self.save_attempt: Optional[float] = None
        self.rf_int_low: Optional[bool] = None
        self.written = False
        self.tx_lowest = False

    def set_read(self, read: bool, reason: Optional[dict]) -> None:
        self.controller = (read, reason)

    @property
    def read_ok(self) -> bool:
        return self.controller[0]


    def report(self, key: str, text: str, recovered: str = "") -> None:
        old = self.reported.get(key, "")
        if text == old:
            return
        self.reported[key] = text
        if text:
            log.warning(text)
        elif recovered:
            log.info(recovered)


    def start(self, listener: Optional[Listener] = None) -> None:
        log.info(f"lora-rf {VERSION} starts; state file {self.path}, requests on {self.socket_path}")
        if self.rf_int is None:
            log.warning(self.rf_int_reason["text"])
        self.listener = listener or Listener(self, self.socket_path, self.group)
        self.listener.open()
        self.listener.start()

    def stop(self) -> None:
        if self.listener is not None:
            self.listener.close()
        if self.rf_int is not None:
            self.rf_int.close()
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass
        except OSError as e:
            log.warning(f"{self.path} not removed: {e}")
        with self.wake_lock:
            fds, self.wake_r, self.wake_w = (self.wake_r, self.wake_w), -1, -1
        for fd in fds:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
        log.info("lora-rf stopped: the state file and the socket are gone")

    def wake(self) -> None:
        with self.wake_lock:
            if self.wake_w < 0:
                return
            try:
                os.write(self.wake_w, b"w")
            except (BlockingIOError, OSError):
                pass

    def wait(self, timeout: float) -> set:
        if self.wake_r < 0:
            return set()
        fds = [self.wake_r]
        if self.rf_int is not None and self.rf_int.fileno() >= 0:
            fds.append(self.rf_int.fileno())
        ready, _, _ = select.select(fds, [], [], max(0.0, timeout))
        what = set()
        if self.wake_r in ready:
            try:
                while os.read(self.wake_r, 64):
                    pass
            except BlockingIOError:
                pass
            what.add("request")
        if self.rf_int is not None and self.rf_int.fileno() in ready:
            try:
                if self.rf_int.edges():
                    what.add("rf_int")
            except OSError as e:
                self.report("rf_int", f"RF_INT cannot be read: {e}")
        return what


    def do_round(self) -> dict:
        self.errors = {}
        with self.lock_shared() as free:
            reason = self.why_not(free)
            if reason is not None:
                self.not_read(reason)
                self.refuse_requests(reason)
            else:
                self.read_all()
                if self.read_ok:
                    self.write_host()
                self.carry_out_requests()
        self.read_rf_int()
        now = self.wall()
        hb = self.last_heartbeat.get()
        self.update_advice(hb)
        s = self.state(now, hb)
        self.write_state(s)
        return s

    def do_requests(self) -> None:
        if self.requests.empty():
            return
        with self.lock_shared() as free:
            reason = self.why_not(free)
            if reason is not None:
                self.refuse_requests(reason)
            else:
                self.carry_out_requests()

    def why_not(self, free: bool) -> Optional[dict]:
        if not free:
            return f3.bus_locked()
        state = lock.marker_state(self.marker) if self.marker is not None else None
        if state:
            return f3.update_unfinished(str(self.marker), state, lock.RECOVER)
        return None

    def not_read(self, reason: dict) -> None:
        self.set_read(False, reason)
        self.recs = {}
        self.report("controller", reason["text"])

    def read_record(self, name: str) -> Optional[bytes]:
        rec = r.BY_NAME[name]
        try:
            data = self.board.read(rec.id)
        except BoardError as e:
            self.errors[name] = str(e)
            self.recs.pop(name, None)
            return None
        self.recs[name] = (data, self.wall())
        return data

    def read_all(self) -> None:
        t = self.mono()
        try:
            status = self.board.read(REC_STATUS)
        except BoardError as e:
            self.not_read(f3.controller_no_answer(str(e)))
            return
        st = r.decode(r.BY_NAME["STATUS"], status)
        uptime_s = st["uptime_s"]
        if self.restarted(uptime_s, t):
            self.restarts += 1
            self.last_restart = self.wall()
            cause = r.show(r.BY_NAME["STATUS"].field("reset_cause"), st["reset_cause"])
            log.warning(f"the controller restarted (cause {cause}); oeHoe sends its tx_power again")
            self.static_t = None
        if self.controller_start is None or self.static_t is None:
            self.controller_start = round(self.wall() - uptime_s)
        if self.static_t is None or t - self.static_t >= STATIC_S or self.proto is None:
            ident = self.read_record("IDENTITY")
            if ident is None or ident[0:2] != b"LF":
                self.not_read(f3.not_our_firmware() if ident is not None else
                              f3.identity_unreadable(self.errors["IDENTITY"]))
                self.proto = None
                return
            self.proto = (ident[2], ident[3])
            for name in STATIC[1:]:
                if r.supported(r.BY_NAME[name], self.proto):
                    self.read_record(name)
            self.static_t = t
        self.recs["STATUS"] = (status, self.wall())
        self.not_in_firmware = [n for n in STATIC + EVERY_ROUND if not r.supported(r.BY_NAME[n], self.proto)]
        for name in self.not_in_firmware:
            self.recs.pop(name, None)
        for name in EVERY_ROUND[1:]:
            if name not in self.not_in_firmware:
                self.read_record(name)
        self.set_read(True, None)
        self.report("controller", "", "the controller on 0x56 can be read again")
        self.report("records", "; ".join(f"{n}: {e}" for n, e in self.errors.items()), "all records can be read again")

    def restarted(self, uptime_s: int, t: float) -> bool:
        last, self.last_uptime = self.last_uptime, (uptime_s, t)
        if last is None:
            return False
        between = max(0.0, t - last[1])
        return uptime_s < last[0] or uptime_s + 2 + 0.02 * between < last[0] + between

    def write_host(self) -> None:
        age, noise_a, noise_b, _, _ = self.last_heartbeat.get()
        self.host_writing = age is not None and age <= HEARTBEAT_FRESH_S
        if not self.host_writing:
            self.report("heartbeat", "no fresh heartbeat of oeHoe: the service writes nothing to 0x56"
                        if age is not None else "", "")
            return
        self.report("heartbeat", "", "heartbeat of oeHoe: HOST is written again")

        def tenths(v):
            return None if v is None else round(v * 10)
        try:
            self.board.host_alive(HOST_TIMEOUT_S, tenths(noise_a), tenths(noise_b), kind=HOST_OPENHOP)
            self.host_t, self.host_error = self.wall(), ""
            self.report("host", "", "HOST written again")
        except BoardError as e:
            self.host_error = str(e)
            self.report("host", f"HOST not written: {e}")

    def read_rf_int(self) -> None:
        if self.rf_int is None:
            self.rf_int_low = None
            return
        try:
            self.rf_int_low = self.rf_int.value() == 0
            self.rf_int_error = ""
            self.report("rf_int", "", "RF_INT can be read again")
        except OSError as e:
            self.rf_int_low = None
            self.rf_int_error = str(e)
            self.report("rf_int", f"RF_INT cannot be read: {e}")


    def heartbeat(self, d: dict, sender: dict) -> dict:
        noise, stuck, notes = [], [], []
        for key in ("noise_a_dbm", "noise_b_dbm"):
            try:
                noise.append(f3.get_number(d, key, f3.NOISE_DBM, required=False))
            except f3.RequestError as e:
                noise.append(None)
                notes.append(f3.noise_unknown(key, str(e)))
        for key in ("stuck_a", "stuck_b"):
            v = d.get(key)
            known = v is None or isinstance(v, bool)
            stuck.append(v if known else None)
            if not known:
                notes.append(f3.stuck_unknown(key, f"{key} is not true, false or null"))
        self.last_heartbeat.set(noise[0], noise[1], sender, tuple(stuck))
        read, reason = self.controller
        return f3.answer("heartbeat", f3.ACCEPTED, notes=notes, controller={"read": read, "reason": reason},
                         fresh_for_s=HEARTBEAT_FRESH_S)

    def next_request(self) -> Optional[Request]:
        try:
            return self.requests.get_nowait()
        except queue.Empty:
            return None

    def carry_out_requests(self) -> None:
        while True:
            request = self.next_request()
            if request is None:
                return
            if not request.take():
                continue
            self.written = False
            self.tx_lowest = False
            try:
                a = self.carry_out(request)
            except BoardError as e:
                a = self.failed(request, f3.controller_error(str(e), self.written))
            except Exception as e:
                log.exception(f"error in the request {request.name}")
                a = self.failed(request, f3.service_error(str(e), self.written))
            else:
                self.tx_lowest = False
            if self.tx_lowest:
                a["notes"].append(f3.tx_settings_lowest(TX_ATTENUATION_MAX / 2, "the outcome of the save is not known"))
            why = "; ".join(o["text"] for o in ([a["reason"]] if a["reason"] else []) + a["notes"])
            (log.info if a["result"] == f3.ACCEPTED else log.warning)(
                f"request {request.name} of uid {request.sender.get('uid')}: {a['result']}"
                + (f" ({why})" if why else ""))
            request.finish(a)

    def failed(self, request: Request, reason: dict) -> dict:
        return f3.answer(request.name, f3.UNCERTAIN if self.written else f3.ERROR, reason)

    def write_record(self, record_id: int, payload: bytes) -> int:
        def now_written():
            self.written = True
        return self.board.write_checked(record_id, payload, on_write=now_written)

    def refuse_requests(self, reason: dict) -> None:
        while True:
            request = self.next_request()
            if request is None:
                return
            if request.take():
                request.finish(f3.answer(request.name, f3.REFUSED, f3.controller_unavailable(reason)))

    def carry_out(self, request: Request) -> dict:
        if not self.last_heartbeat.fresh():
            return f3.answer(request.name, f3.REFUSED, f3.heartbeat_refused(_r1(self.last_heartbeat.get()[0]),
                                                                            HEARTBEAT_FRESH_S))
        read, reason = self.controller
        if not read:
            return f3.answer(request.name, f3.REFUSED, f3.controller_unavailable(reason))
        return {"tx_power": self.tx_power, "acknowledge": self.acknowledge, "save": self.save,
                "rx_settings": self.rx_settings, "leds": self.leds,
                "antenna_checked": self.antenna_checked}[request.name](request.data)

    def tx_power(self, d: dict) -> dict:
        name = "tx_power"
        lowest = f3.get_lowest(d)
        notes = []
        if lowest:
            power = None
            try:
                radio = f3.get_number(d, "radio_dbm", f3.RADIO_DBM, required=False)
            except f3.RequestError as e:
                radio = None
                notes.append(f3.radio_dbm_not_used(str(e)))
        else:
            power = f3.get_number(d, "power_sma_dbm", f3.POWER_SMA_DBM)
            radio = f3.get_number(d, "radio_dbm", f3.RADIO_DBM)
        tx = r.BY_NAME["TX_SETTINGS"]
        raw = r.decode(tx, self.board.read(REC_TX_SETTINGS))
        before = dict(raw)
        calibrated = bool(r.decode(r.BY_NAME["STATUS"], self.board.read(REC_STATUS))["flags"] & FLAG_CALIBRATED)
        if not (lowest or calibrated) and self.proto and r.supported(r.BY_NAME["FULL_POWER"], self.proto):
            self.read_again("FULL_POWER")
        model = self.power_model()
        tx_attenuation_min = None if radio is None else model.lowest(radio)
        min_dbm = None if calibrated or radio is None else model.power(radio, TX_ATTENUATION_MAX)
        max_dbm = None if calibrated or radio is None else model.power(radio, tx_attenuation_min)
        limit = ""
        if lowest:
            raw["mode"], raw["tx_attenuation_fixed_db"] = 0, TX_ATTENUATION_MAX
        elif calibrated:
            raw["mode"], raw["power_sma_dbm"] = 1, round(power * 10)
        else:
            raw["mode"] = 0
            raw["tx_attenuation_fixed_db"], limit = model.setting(power, radio)
            if limit == "below":
                return f3.answer(name, f3.REFUSED, f3.power_below_range(radio, min_dbm, model.source),
                                 min_sma_dbm=min_dbm, max_sma_dbm=max_dbm, calibrated=False)
        payload = r.pack(tx, raw)
        try:
            result = self.write_record(REC_TX_SETTINGS, payload)
        except Refused:
            now = r.decode(tx, self.board.read(REC_TX_SETTINGS))
            if now == before and now != raw:
                return f3.answer(name, f3.ERROR, f3.controller_refused_write("TX_SETTINGS", REC_TX_SETTINGS),
                                 tx_settings=f3.fields("TX_SETTINGS", now), calibrated=calibrated)
            if now != raw:
                raise
            result = 0
            notes.append(f3.counters_rose("TX_SETTINGS"))
        self.radio_dbm = radio
        self.sleep(0.03)
        after = r.decode(tx, self.board.read(REC_TX_SETTINGS))
        tx_attenuation = r.decode(r.BY_NAME["MEASUREMENTS"],
                                  self.board.read(r.BY_NAME["MEASUREMENTS"].id))["tx_attenuation_db"]
        if calibrated and not lowest:
            typical = r.value(tx.field("power_sma_dbm"), after["power_sma_dbm"])
        else:
            typical = model.power(radio, tx_attenuation)
        if limit == "above":
            notes.append(f3.power_above_range(radio, max_dbm, tx_attenuation_min / 2,
                                              self.limited_by(tx_attenuation_min), model.source))
        if result == 1:
            notes.append(f3.controller_clipped())
        if not calibrated:
            notes.append(f3.uncalibrated() if model.source == tp.Typical.source else f3.without_power_meter())
            if not lowest and after["tx_attenuation_fixed_db"] < r.TX_ATTENUATION_MIN <= tx_attenuation:
                notes.append(f3.full_power_waits(self.full_power(fresh=True), tx_attenuation / 2))
        return f3.answer(name, f3.ACCEPTED, notes=notes, tx_settings=f3.fields("TX_SETTINGS", after),
                         tx_attenuation_db=tx_attenuation / 2,
                         typical_sma_dbm=typical, limited=bool(limit) or result == 1, min_sma_dbm=min_dbm,
                         max_sma_dbm=max_dbm, calibrated=calibrated, controller_result=result)

    def read_again(self, name: str) -> None:
        self.recs[name] = (self.board.read(r.BY_NAME[name].id), self.wall())
        self.errors.pop(name, None)

    def decoded(self, record: str) -> Optional[dict]:
        return r.decode(r.BY_NAME[record], self.recs[record][0]) if self.read_ok and record in self.recs else None

    def power_model(self):
        return tp.model(self.decoded("FULL_POWER"), self.proto)

    def limited_by(self, tx_attenuation_min: int) -> str:
        if self.proto is None:
            return "unknown"
        if tx_attenuation_min < r.TX_ATTENUATION_MIN:
            return "board"
        return "firmware" if tx_attenuation_min == r.TX_ATTENUATION_MIN else "old_firmware"

    def full_power(self, fresh: bool = False) -> Optional[dict]:
        name = "FULL_POWER_STATE"
        if fresh:
            try:
                self.read_again(name)
            except BoardError:
                return None
        state = self.decoded(name)
        return None if state is None else f3.full_power(state, self.decoded("FULL_POWER"))

    def antenna_checked(self, d: dict) -> dict:
        name = "antenna_checked"
        rec = r.BY_NAME["FULL_POWER_STATE"]
        if not r.supported(rec, self.proto):
            return f3.answer(name, f3.REFUSED, f3.not_in_firmware(name, r.SINCE[rec.name]))
        before = self.board.last_command()
        self.written = True
        self.board.command(CMD_ANTENNA_CHECKED)
        code, _, res, counter = self.board.last_command()
        n = (counter - before[3]) & 0xFF
        if n == 0 or (n == 1 and code != CMD_ANTENNA_CHECKED):
            return f3.answer(name, f3.ERROR, f3.command_not_processed(other_writer=n != 0))
        if code == CMD_ANTENNA_CHECKED and res != 0:
            return f3.answer(name, f3.REFUSED, f3.controller_rejected(res))
        self.sleep(0.03)
        return f3.answer(name, f3.ACCEPTED, full_power=self.full_power(fresh=True))

    def acknowledge(self, d: dict) -> dict:
        rec = r.BY_NAME["ACKNOWLEDGE"]
        self.write_record(rec.id, r.pack(rec, {"faults": f3.get_mask(d, "faults"), "events": f3.get_mask(d, "events")}))
        st = r.decode(r.BY_NAME["STATUS"], self.board.read(REC_STATUS))
        return f3.answer("acknowledge", f3.ACCEPTED, faults_latched=st["faults_latched"], events=st["events"],
                         faults_now=st["faults_now"], rf_int_reported=bool(st["flags"] & FLAG_RF_INT))

    def save(self, d: dict) -> dict:
        name = "save"
        t = self.mono()
        while self.saved and t - self.saved[0] > 86400:
            self.saved.popleft()
        if self.saved and t - self.saved[-1] < SAVE_INTERVAL_S:
            return f3.answer(name, f3.REFUSED, f3.save_too_soon(SAVE_INTERVAL_S))
        if len(self.saved) >= SAVES_PER_DAY:
            return f3.answer(name, f3.REFUSED, f3.save_daily_limit(SAVES_PER_DAY))
        if self.save_attempt is not None and t - self.save_attempt < SAVE_ATTEMPT_INTERVAL_S:
            return f3.answer(name, f3.REFUSED, f3.save_too_soon(SAVE_ATTEMPT_INTERVAL_S, every_save=True))
        st_before = r.decode(r.BY_NAME["STATUS"], self.board.read(REC_STATUS))
        if st_before["flags"] & FLAG_BUSY:
            return f3.answer(name, f3.REFUSED, f3.controller_busy_writing())
        tx = r.BY_NAME["TX_SETTINGS"]
        tx_before = r.decode(tx, self.board.read(REC_TX_SETTINGS))
        tx_low = dict(tx_before, mode=0, tx_attenuation_fixed_db=TX_ATTENUATION_MAX)
        put_back = None
        if tx_low != tx_before:
            try:
                self.write_record(REC_TX_SETTINGS, r.pack(tx, tx_low))
            except Refused:
                now = r.decode(tx, self.board.read(REC_TX_SETTINGS))
                if now == tx_before:
                    return f3.answer(name, f3.ERROR, f3.controller_refused_write("TX_SETTINGS", REC_TX_SETTINGS))
                if now != tx_low:
                    raise
            put_back = tx_before
            self.tx_lowest = True
        cmd_before = self.board.last_command()
        self.written = True
        self.saved.append(t)
        self.save_attempt = t
        self.board.command(CMD_SAVE)
        code, _, res, counter = self.board.last_command()
        st = r.decode(r.BY_NAME["STATUS"], self.board.read(REC_STATUS))
        n = (counter - cmd_before[3]) & 0xFF
        if n == 0 or (n == 1 and code != CMD_SAVE):
            self.saved.pop()
            notes = self.tx_back_after_copy(put_back, st)
            return f3.answer(name, f3.ERROR, f3.command_not_processed(other_writer=n != 0), notes)
        if n >= 2 and code != CMD_SAVE:
            notes = self.tx_back_after_copy(put_back, st)
            return f3.answer(name, f3.UNCERTAIN, f3.commands_overlapped(code), notes)
        runs = bool(st["flags"] & FLAG_BUSY) or st["save_count"] != st_before["save_count"]
        if res == 7 and n >= 2 and runs:
            res = 0
        if res != 0:
            self.saved.pop()
            notes = self.tx_back_after_copy(put_back, st)
            return f3.answer(name, f3.REFUSED, f3.controller_rejected(res), notes)
        saving = bool(st["flags"] & FLAG_BUSY)
        if not saving and st["save_count"] == st_before["save_count"]:
            self.saved.pop()
            notes = [f3.nothing_to_save()]
        else:
            notes = [f3.save_accepted(SAVE_WAIT_S)]
        return f3.answer(name, f3.ACCEPTED, notes=notes + self.tx_back_after_copy(put_back, st),
                         save_count=st["save_count"], saving=saving)

    def tx_back_after_copy(self, put_back: Optional[dict], st_after: dict) -> list:
        if put_back is None:
            return []
        if not self.wait_for_copy(st_after):
            return [f3.tx_settings_lowest(TX_ATTENUATION_MAX / 2, f"the controller did not surely take its copy within "
                                                        f"{COPY_WAIT_S:g} s")]
        return self.tx_back(put_back)

    def wait_for_copy(self, st_after: dict) -> bool:
        if not st_after["flags"] & FLAG_BUSY:
            return True
        start = self.mono()
        while self.mono() - start < COPY_WAIT_S:
            self.sleep(COPY_STEP_S)
            try:
                st = r.decode(r.BY_NAME["STATUS"], self.board.read(REC_STATUS))
            except BoardError:
                continue
            if st["uptime_s"] < st_after["uptime_s"]:
                return False
            if st["save_count"] != st_after["save_count"] or not st["flags"] & FLAG_BUSY:
                return True
            if COPY_COUNTS <= (st["alive_counter"] - st_after["alive_counter"]) & 0xFFFF <= COPY_MAX_COUNTS:
                return True
        return False

    def tx_back(self, put_back: dict) -> list:
        tx = r.BY_NAME["TX_SETTINGS"]
        try:
            try:
                self.board.write_checked(REC_TX_SETTINGS, r.pack(tx, put_back))
            except Refused:
                pass
            if r.decode(tx, self.board.read(REC_TX_SETTINGS)) == put_back:
                self.tx_lowest = False
                return []
            error = "TX_SETTINGS are not as they were"
        except BoardError as e:
            error = str(e)
        log.warning(f"TX_SETTINGS cannot be put back after the save ({error}): they stay at the lowest power")
        return [f3.tx_settings_lowest(TX_ATTENUATION_MAX / 2, f"putting it back failed: {error}")]

    def change_settings(self, request: str, record: str, changes: dict, words: Callable) -> dict:
        rec = r.BY_NAME[record]
        raw = r.decode(rec, self.board.read(rec.id))
        before = dict(raw)
        raw.update(changes)
        notes = []
        try:
            result = self.write_record(rec.id, r.pack(rec, raw))
        except Refused:
            now = r.decode(rec, self.board.read(rec.id))
            if now == before and now != raw:
                return f3.answer(request, f3.ERROR, f3.controller_refused_write(record, rec.id),
                                 **{request: words(now)})
            if now != raw:
                raise
            result = 0
            notes.append(f3.counters_rose(record))
        after = r.decode(rec, self.board.read(rec.id))
        if result == 1:
            notes.append(f3.controller_clipped())
        return f3.answer(request, f3.ACCEPTED, notes=notes, **{request: words(after), "controller_result": result})

    def rx_settings(self, d: dict) -> dict:
        return self.change_settings("rx_settings", "RX_SETTINGS", f3.rx_settings_changes(d), f3.rx_settings_words)

    def leds(self, d: dict) -> dict:
        changes = f3.leds_changes(d)
        since = r.LEDS_MODE_SINCE.get(changes.get("mode"))
        if since is not None and tuple(self.proto) < since:
            return f3.answer("leds", f3.REFUSED, f3.not_in_firmware(f"leds with mode {d['mode']}", since))
        return self.change_settings("leds", "LEDS", changes, f3.leds_words)


    def value(self, record: str, field: str):
        if not self.read_ok or record not in self.recs:
            return None
        rec = r.BY_NAME[record]
        return r.value(rec.field(field), r.decode(rec, self.recs[record][0])[field])

    def update_advice(self, hb: tuple) -> None:
        age, noise_a, noise_b, _, stuck = hb
        fresh = age is not None and age <= HEARTBEAT_FRESH_S
        try:
            reading = None
            if self.read_ok:
                reading = adv.Reading(t=self.mono(), wide_band_peak=self.value("PEAKS", "wide_band_max_dbm"),
                                      in_band_peak=self.value("PEAKS", "in_band_max_dbm"),
                                      rx_attenuation_db=self.value("RX_LEVELS", "rx_attenuation_db"),
                                      rx_mode=self.value("RX_SETTINGS", "mode"),
                                      faults=self.value("STATUS", "faults_now"),
                                      noise_figure_db=self.value("RX_LEVELS", "noise_figure_db"))
            stuck_a, stuck_b = stuck if fresh else (None, None)
            self.advice.update(self.mono(), self.wall(), reading, noise_a if fresh else None,
                               noise_b if fresh else None, stuck_a=stuck_a, stuck_b=stuck_b)
            self.report("advice", "", "the advice runs again")
        except Exception as e:
            log.exception("error in the advice")
            self.report("advice", f"the advice does not run: {e}")

    def state(self, now: Optional[float] = None, hb: Optional[tuple] = None) -> dict:
        now = self.wall() if now is None else now
        age, noise_a, noise_b, sender, _ = self.last_heartbeat.get() if hb is None else hb
        read, controller_reason = self.controller
        recs = {}
        if read:
            for name in STATIC + EVERY_ROUND:
                if name in self.recs:
                    data, t = self.recs[name]
                    recs[name] = f3.record(name, data, utc(t))
        tx_attenuation_half = None
        if read and "MEASUREMENTS" in self.recs:
            tx_attenuation_half = r.decode(r.BY_NAME["MEASUREMENTS"], self.recs["MEASUREMENTS"][0])["tx_attenuation_db"]
        flags = self.value("STATUS", "flags")
        faults_now = self.value("STATUS", "faults_now")
        model = self.power_model() if read else None
        full_power = self.full_power()
        ident = recs.get("IDENTITY", {}).get("fields") or {}
        fresh = age is not None and age <= HEARTBEAT_FRESH_S
        read_errors = {n: f3.record_unreadable(n, e) for n, e in self.errors.items()}
        host_error = f3.host_write_failed(self.host_error) if self.host_error else None
        reasons = []
        if not read:
            reasons.append(controller_reason)
        reasons += list(read_errors.values())
        if not fresh:
            reasons.append(f3.heartbeat_stale(_r1(age), HEARTBEAT_FRESH_S))
        if self.rf_int_low:
            reasons.append(f3.rf_int_low())
        if faults_now:
            reasons.append(f3.faults_now(faults_now))
        if full_power is not None and full_power["state"] in ("held_back", "blocked"):
            reasons.append(f3.full_power_held_back(full_power))
        if host_error is not None and read and self.host_writing:
            reasons.append(host_error)
        if self.rf_int is None:
            rf_int_reason = self.rf_int_reason
        else:
            rf_int_reason = f3.rf_int_unreadable(self.rf_int_error) if self.rf_int_error else None
        return {
            "format": f3.FORMAT,
            "time_unix_s": round(now, 3),
            "time_utc": utc(now),
            "service": {"version": VERSION, "start_utc": utc(self.start_time), "socket": str(self.socket_path)},
            "controller": {
                "read": read,
                "reason": controller_reason,
                "protocol": f"{self.proto[0]}.{self.proto[1]}" if self.proto and read else None,
                "firmware": f"{ident['fw_major']}.{ident['fw_minor']}.{ident['fw_patch']}" if ident else None,
                "start_utc": utc(self.controller_start) if read else None,
                "restarts": self.restarts,
                "last_restart_utc": utc(self.last_restart),
                "not_in_firmware": list(self.not_in_firmware) if read else [],
                "read_errors": read_errors,
                "records": recs,
            },
            "tx": {
                "calibrated": bool(flags & FLAG_CALIBRATED) if flags is not None else None,
                "tx_attenuation_db": tx_attenuation_half / 2 if tx_attenuation_half is not None else None,
                "radio_dbm": self.radio_dbm,
                "typical_sma_dbm": None if model is None else model.power(self.radio_dbm, tx_attenuation_half),
                "source": None if model is None else model.source,
                "reach": [] if model is None else tp.reach(model),
                "full_power": full_power,
            },
            "heartbeat": {"fresh": fresh, "age_s": _r1(age), "noise_a_dbm": noise_a, "noise_b_dbm": noise_b,
                          "sender": sender},
            "host": {"writing": self.host_writing and read, "kind": HOST_OPENHOP, "timeout_s": HOST_TIMEOUT_S,
                     "last_utc": utc(self.host_t), "error": host_error},
            "rf_int": {"low": self.rf_int_low, "reason": rf_int_reason},
            "reasons": reasons,
            "advice": self.advice.items(),
        }

    def write_state(self, s: dict) -> None:
        tmp = self.path.with_name(self.path.name + ".new")
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(s, fh, ensure_ascii=False, indent=1)
            os.chmod(tmp, 0o644)
            os.replace(tmp, self.path)
            self.report("state", "", f"{self.path} can be written again")
        except OSError as e:
            self.report("state", f"{self.path} cannot be written: {e}")


def run(service: Service, stop: threading.Event, mono=time.monotonic, notify=systemd.sd_notify,
        round_s: float = ROUND_S) -> None:
    service.start()
    ready = False
    try:
        due = mono()
        last = last_requests = -1e9
        while not stop.is_set():
            if mono() >= due:
                try:
                    service.do_round()
                except Exception:
                    log.exception("error in a round of the service")
                if not ready:
                    notify("READY=1")
                    ready = True
                notify("WATCHDOG=1")
                last = mono()
                due = max(due + round_s, last)
                if not service.listener.is_alive():
                    raise OSError("the thread of the socket stopped")
            what = service.wait(due - mono())
            if "rf_int" in what:
                due = min(due, last + RF_INT_GAP_S)
            if "request" in what and not stop.is_set():
                left = last_requests + REQUEST_GAP_S - mono()
                if left > 0:
                    stop.wait(left)
                try:
                    service.do_requests()
                except Exception:
                    log.exception("error in a request")
                last_requests = mono()
    finally:
        notify("STOPPING=1")
        service.stop()


def read_state(path=STATE, now=time.time, max_age_s: float = 10.0) -> tuple:
    try:
        with open(path, encoding="utf-8") as fh:
            t = json.load(fh)
    except FileNotFoundError:
        return None, f"{path} is missing: is the service lora-rf running?"
    except (OSError, ValueError) as e:
        return None, f"{path} cannot be read: {e}"
    if not isinstance(t, dict):
        return None, f"{path} is not a JSON object"
    if t.get("format") != f3.FORMAT:
        return t, f"unknown format {json.dumps(t.get('format'))} (expected {f3.FORMAT})"
    written = t.get("time_unix_s")
    if isinstance(written, bool) or not isinstance(written, (int, float)) or not math.isfinite(written):
        return None, f"{path}: time_unix_s is not a number"
    if now() - written > max_age_s:
        return t, f"the file is {now() - written:.0f} s old: the service does not run"
    return t, ""


def show_state(t: Optional[dict], error: str, out) -> None:
    if error:
        print(f"note: {error}", file=out)
    if not t:
        return

    def text_of(reason) -> str:
        return (reason or {}).get("text", "?")
    s = t.get("controller") or {}
    print(f"service lora-rf {(t.get('service') or {}).get('version')}, at {t.get('time_utc')}", file=out)
    if s.get("read"):
        st = ((s.get("records") or {}).get("STATUS") or {}).get("text") or {}
        print(f"controller: firmware {s.get('firmware')}, protocol {s.get('protocol')}, started {s.get('start_utc')}, "
              f"restarts {s.get('restarts')}", file=out)
        print(f"  state {st.get('state')}; faults now {st.get('faults_now')}; flags {st.get('flags')}", file=out)
    else:
        print(f"controller: not read: {text_of(s.get('reason'))}", file=out)
    tx = t.get("tx") or {}
    print(f"transmitting: attenuator {tx.get('tx_attenuation_db')} dB, typically {tx.get('typical_sma_dbm')} dBm at "
          "the SMA "
          f"({'calibrated' if tx.get('calibrated') else 'uncalibrated'})", file=out)
    hb = t.get("heartbeat") or {}
    print(f"heartbeat: {'fresh' if hb.get('fresh') else 'not fresh'} ({hb.get('age_s')} s); HOST "
          f"{'is written' if (t.get('host') or {}).get('writing') else 'not written'}", file=out)
    ri = t.get("rf_int") or {}
    print("RF_INT: " + ({True: "low (report)", False: "high"}.get(ri.get("low")) or
                        f"unknown ({text_of(ri.get('reason'))})"), file=out)
    for reason in t.get("reasons") or []:
        print(f"  - {text_of(reason)}", file=out)
    for item in t.get("advice") or []:
        print(f"advice: {text_of(item)}", file=out)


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


def _marker(text: str) -> Path:
    if text == "none":
        raise argparse.ArgumentTypeError("'none' is not possible here: the service always checks the marker")
    return Path(text)


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="python3 -m lora_rf.service",
                                 description="The service lora-rf: reads the controller of the RF board and passes on "
                                             "the "
                                             "requests of oeHoe.")
    ap.add_argument("--state", type=Path, default=STATE, help=f"the state file (default {STATE})")
    ap.add_argument("--socket", type=Path, default=SOCKET, help=f"the socket for requests (default {SOCKET})")
    sub = ap.add_subparsers(dest="action", required=True, title="actions", metavar="action")
    d = sub.add_parser("run", help="the service (through systemd: systemd/lora-rf.service)")
    d.add_argument("--i2c", default="/dev/i2c-1", help="the I2C bus of the controller; the same as of lora-pwr (the "
                                                       "lock)")
    d.add_argument("--marker", type=_marker, default=lock.MARKER,
                   help=f"the marker of the update (default {lock.MARKER}): as long as it is there, the service leaves "
                        "0x56 alone")
    d.add_argument("--group", default=GROUP, help=f"who may send requests (default {GROUP})")
    d.add_argument("--rf-int", default="GPIO6",
                   help="the line of RF_INT: a name (default GPIO6), /dev/gpiochipN:OFFSET, or 'none'")
    t = sub.add_parser("state", help="show the state file of the service")
    t.add_argument("--json", action="store_true", help="the file as it is")
    s = sub.add_parser("send", help="send one message to the service (to try it), for example "
                                    "'{\"format\":3,\"request\":\"heartbeat\"}'")
    s.add_argument("message", help="one JSON object")
    return ap


def open_rf_int(text: str) -> tuple:
    if text == "none":
        return None, f3.rf_int_off()
    try:
        if ":" in text:
            chip, _, offset = text.rpartition(":")
            chip, offset = Path(chip), int(offset, 0)
        else:
            chip, offset = gpio.find_line(text, hint="give --rf-int /dev/gpiochipN:OFFSET, or --rf-int none")
        line = gpio.InputLine(chip, offset, b"lora-rf RF_INT")
        line.open()
    except (OSError, ValueError) as e:
        return None, f3.rf_int_unreadable(f"the line {text} cannot be requested ({e})")
    return line, None


def main(argv=None, out=None, err=None, bus_factory=None) -> int:
    out, err = out or sys.stdout, err or sys.stderr
    args = parser().parse_args(argv)
    if args.action == "state":
        t, error = read_state(args.state)
        if args.json and t is not None:
            print(json.dumps(t, ensure_ascii=False, indent=1), file=out)
        else:
            show_state(t, error, out)
        return 0 if t is not None and not error else 1
    if args.action == "send":
        try:
            print(json.dumps(send(args.socket, args.message), ensure_ascii=False, indent=1), file=out)
        except (OSError, ValueError) as e:
            print(f"stopped: {e}", file=err)
            return 1
        return 0
    systemd.set_up_log("lora_rf.service", err)
    if bus_factory is None:
        from .bus import LinuxI2C
        bus_factory = LinuxI2C
    try:
        systemd.single_instance(Path(args.state).parent / "service.lock", "lora-rf")
        rf_int, reason = open_rf_int(args.rf_int)
        with bus_factory(args.i2c) as bus:
            service = Service(bus, lambda: lock.shared(args.i2c), args.marker, path=args.state,
                              socket_path=args.socket, group=args.group, rf_int=rf_int, rf_int_reason=reason)
            stop = threading.Event()

            def on_signal(*_):
                stop.set()
                service.wake()
            for sig in (signal.SIGTERM, signal.SIGINT):
                signal.signal(sig, on_signal)
            run(service, stop)
        return 0
    except OSError as e:
        print(f"stopped: {e}", file=err)
        return 1


if __name__ == "__main__":
    sys.exit(main())
