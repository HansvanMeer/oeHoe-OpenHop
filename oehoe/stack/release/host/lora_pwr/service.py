# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Part of the support for the oeHoe stack."""

from __future__ import annotations

import datetime
import json
import logging
import queue
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Optional

from lora_rf import systemd
from lora_rf.systemd import sd_notify

from . import VERSION, request, settings
from . import limits as li
from . import state as st
from .control import Control, Decision, Measurement, known_values
from .parts import ChargerInput, RailMonitor, PinExpander, TxAmplifierTemp, TemperatureSensor

log = logging.getLogger("lora_pwr")
log.addHandler(logging.NullHandler())

OEHOE_STATUS = "http://127.0.0.1:5065/api/status"
OEHOE_MAX_S = 1.0
OEHOE_MAX_BYTES = 65536


def utc(t: float) -> str:
    return datetime.datetime.fromtimestamp(t, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def oehoe_radio_quiet(url: str = OEHOE_STATUS, timeout: float = 0.5) -> Optional[bool]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=timeout) as r:
            d = json.loads(r.read(OEHOE_MAX_BYTES))
    except urllib.error.HTTPError as e:
        e.close()
        return None
    except (OSError, ValueError):
        return None
    if not isinstance(d, dict) or "tx_in_flight" not in d:
        return None
    return not d["tx_in_flight"]


class OehoeQuery:
    def __init__(self, url: str = OEHOE_STATUS, max_s: float = OEHOE_MAX_S):
        self.url, self.max_s = url, max_s
        self.thread: Optional[threading.Thread] = None

    def __call__(self) -> Optional[bool]:
        if self.thread is not None and self.thread.is_alive():
            return None
        result = []
        self.thread = threading.Thread(target=lambda: result.append(oehoe_radio_quiet(self.url, self.max_s)),
                                       name="oehoe", daemon=True)
        self.thread.start()
        self.thread.join(self.max_s)
        return result[0] if result else None


def power_off_pi() -> None:
    subprocess.run(["systemctl", "poweroff"], check=False)


def reason_texts(reasons: list) -> list:
    return [r.text for r in reasons]


def gist(reasons: list) -> list:
    return [re.sub(r"\d+(\.\d+)?", "#", text) for text in reason_texts(reasons)]


def soc_temperature(pi: Optional[dict]) -> Optional[float]:
    v = pi.get("soc_temp_c") if isinstance(pi, dict) else None
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def cold_temperatures(m: Measurement) -> str:
    def c(v: Optional[float]) -> str:
        return "unknown" if v is None else f"{v:.1f} °C"
    return (f"Pi converter {c(m.pi_converter)}, USB-C port {c(m.usb_port)}, transmit amplifier {c(m.tx_amplifier)}, "
            f"SoC of the Pi {c(m.pi_soc)}")


def twice(fn: Callable):
    try:
        return fn()
    except OSError:
        return fn()


class Parts:
    def __init__(self, bus, lock_shared, marker=None):
        self.pi_converter = TemperatureSensor(bus, 0x49)
        self.usb_port = TemperatureSensor(bus, 0x4B)
        self.rails = RailMonitor(bus)
        self.io = PinExpander(bus)
        self.charger = ChargerInput(bus)
        self.tx_amplifier = TxAmplifierTemp(bus, lock_shared, marker)


class Service:
    def __init__(self, parts: Parts, pwm=None, tach=None, governor=None, radio_quiet=None, path: Path = st.PATH,
                 poweroff=power_off_pi, mono=time.monotonic, wall=time.time, controller_quiet=None, pi=None,
                 socket_path=None, settings_path=None, group: str = request.GROUP):
        self.parts, self.pwm, self.tach, self.governor = parts, pwm, tach, governor
        self.pi = pi
        self.radio_quiet = radio_quiet if radio_quiet is not None else OehoeQuery()
        self.controller_quiet = controller_quiet if controller_quiet is not None else parts.tx_amplifier.radio_quiet
        self.path, self.poweroff, self.mono, self.wall = Path(path), poweroff, mono, wall
        self.socket_path = Path(socket_path) if socket_path is not None else None
        self.settings_path = Path(settings_path) if settings_path is not None else None
        self.group = group
        self.settings = settings.Settings()
        self.requests: queue.Queue = queue.Queue()
        self.listener: Optional[request.Listener] = None
        self.listener_gone = False
        self.control = Control()
        self.start_time = wall()
        self.reported = {}
        self.stop_since: Optional[float] = None
        self.rf_en: Optional[bool] = None
        self.cpu = "normal"
        self.pwm_failed = False
        self.powered_off = False
        self.last: Optional[Decision] = None


    def report(self, key: str, text: str, recovered: str = "") -> None:
        old = self.reported.get(key, "")
        if text == old:
            return
        self.reported[key] = text
        if text:
            log.warning(text)
        elif recovered:
            log.info(recovered)

    def attempt(self, key: str, what: str, fn: Callable):
        try:
            v = twice(fn)
        except OSError as e:
            self.report(key, f"{what} cannot be read: {e}")
            return None
        self.report(key, "", f"{what} can be read again")
        return v


    def start(self, listener: Optional[request.Listener] = None) -> None:
        log.info(f"lora-pwr {VERSION} starts; state file {self.path}")
        if self.pwm is not None:
            try:
                self.pwm.open()
            except OSError as e:
                log.warning(f"the PWM cannot be controlled ({e}): the fan runs at full speed")
                self.pwm = None
        if self.tach is not None:
            try:
                self.tach.open()
            except OSError as e:
                log.warning(f"the speed of the fan cannot be measured ({e}): the state becomes reduce after "
                            f"{li.STALL_S:.0f} s")
                self.tach = None
        if self.governor is not None:
            try:
                self.governor.remember()
            except OSError as e:
                log.warning(f"the governor cannot be read ({e}): it stays as it is")
                self.governor = None
        try:
            twice(self.parts.rails.configure)
        except OSError as e:
            log.warning(f"the rail monitor cannot be configured: {e}")
        self.attempt("pins", "the pins", self.parts.io.inputs)
        log.info("LEDs: this version leaves LED_EN low (the LED driver off)")
        if self.pi is not None:
            try:
                log.info(f"the Pi: {self.pi.sources()}")
                self.reported["pi_vcio"] = self.vcio_text()
            except Exception as e:
                self.report("pi", f"the Pi cannot be read: {e}")
        self.load_settings()
        self.open_socket(listener)

    def load_settings(self) -> None:
        if self.settings_path is None:
            return
        self.settings, line, wrong = settings.load(self.settings_path)
        (log.warning if wrong else log.info)(line)

    def open_socket(self, listener: Optional[request.Listener] = None) -> None:
        if listener is None:
            if self.socket_path is None:
                return
            listener = request.Listener(self.requests, self.socket_path, self.group)
        try:
            listener.open()
        except Exception as e:
            log.error(f"the request socket {listener.path} cannot be opened ({e}): fan_min, fan_mode and leds are not "
                      "served; the rest runs as always")
            return
        listener.start()
        self.listener = listener
        log.info(f"requests (fan_min, fan_mode, leds) on {listener.path}; {self.settings.describe()}")

    def stop(self) -> None:
        if self.listener is not None:
            self.listener.close()
        if self.pwm is not None:
            try:
                self.pwm.full()
            except OSError as e:
                log.warning(f"the fan was not set to full speed: {e}")
        if self.governor is not None and self.cpu != "normal":
            try:
                self.governor.set("normal")
            except OSError as e:
                log.warning(f"the governor was not put back: {e}")
        if self.tach is not None:
            self.tach.close()
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass
        except OSError as e:
            log.warning(f"{self.path} not removed: {e}")
        log.info("lora-pwr stopped: the fan at full speed, the state file gone")


    def measure(self, t: float) -> tuple:
        d = self.parts
        pi_converter = self.attempt("pi_converter", "the temperature at the Pi converter (0x49)",
                                    d.pi_converter.temperature)
        usb_port = self.attempt("usb_port", "the temperature at the USB-C port (0x4B)", d.usb_port.temperature)
        rails = {}
        for i, name in enumerate(RailMonitor.RAILS):
            v = self.attempt(f"rail{i}", f"rail {name}", lambda i=i: d.rails.rail(i))
            rails[name] = {"voltage_v": v[0] if v else None, "current_a": v[1] if v else None}
        if not self.reported.get("rail0"):
            try:
                if d.rails.configure(only_after_reset=True):
                    log.info("the rail monitor had restarted: configured again (16 readings)")
            except OSError:
                pass
        port1 = self.attempt("pins", "the pins", d.io.inputs)
        charger = self.attempt("charger", "the charger", d.charger.contract)
        try:
            ntc, why = d.tx_amplifier.read()
        except Exception as e:
            ntc, why = None, f"MEASUREMENTS cannot be decoded: {e}"
        self.report("ntc", f"transmit amplifier: {why}" if why else "", "the temperature of the transmit amplifier can "
                                                                        "be read again")
        speed = None
        if self.tach is not None:
            try:
                speed = self.tach.read()
            except OSError as e:
                self.report("tach", f"the speed of the fan cannot be read: {e}")
        self.rf_en = PinExpander.rf_en(port1) if port1 is not None else None
        pi = self.read_pi()
        m = known_values(Measurement(t=t, pi_converter=pi_converter, usb_port=usb_port, tx_amplifier=ntc,
                                     speed_rpm=speed,
                                     pi_a=rails["5V_PI"]["current_a"],
                                     rf_fault=PinExpander.rf_fault(port1) if port1 is not None else False,
                                     pg_5v=PinExpander.pg_5v(port1) if port1 is not None else None,
                                     pwm_failed=self.pwm_failed,
                                     pi_soc=soc_temperature(pi)))
        return m, {"rails": rails, "charger": charger, "port1": port1, "pi": pi}

    def vcio_text(self) -> str:
        error = self.pi.error()
        return f"get_throttled cannot be read via /dev/vcio: {error}" if error else ""

    def read_pi(self) -> Optional[dict]:
        if self.pi is None:
            return None
        try:
            pi = self.pi.read()
        except Exception as e:
            self.report("pi", f"the Pi cannot be read: {e}")
            return None
        self.report("pi", "", "the Pi can be read again")
        self.report("pi_vcio", self.vcio_text(), "get_throttled can be read again via /dev/vcio")
        now = [name for name, on in pi["now"].items() if on]
        self.report("pi_now", f"the Pi reports now: {', '.join(now)}" if now else "",
                    "the Pi no longer reports under-voltage or throttling")
        return pi


    def apply_rf_en(self, b: Decision, t: float) -> None:
        io = self.parts.io
        if b.rf_en:
            self.stop_since = None
            self.reported.pop("transmits", None)
            if self.rf_en is False:
                try:
                    twice(lambda: io.set_rf_en(True))
                    self.rf_en = True
                    log.warning("RF_EN high again: the RF board is on (the radios have to start again)")
                except OSError as e:
                    self.report("rf_en", f"RF_EN cannot be set high: {e}")
            return
        if self.stop_since is None:
            self.stop_since = t
        if self.rf_en is False:
            return
        waited = t - self.stop_since
        quiet, source = None, ""
        if waited >= li.RADIO_QUIET_MIN_S:
            quiet, source = self.no_transmission()
        if quiet is True or waited >= li.RADIO_QUIET_MAX_S:
            why = source if quiet is True else f"waited {waited:.0f} s"
            try:
                twice(lambda: io.set_rf_en(False))
                self.rf_en = False
                log.warning(f"RF_EN low: the RF board is off ({why})")
            except OSError as e:
                self.report("rf_en", f"RF_EN cannot be set low: {e}")

    def no_transmission(self) -> tuple:
        try:
            now, now_why = self.controller_quiet()
        except Exception as e:
            now, now_why = None, f"NOW cannot be decoded: {e}"
        if now is None:
            self.report("now", f"record NOW cannot be read ({now_why}): only oeHoe asked whether a radio transmits")
        else:
            self.report("now", "", "record NOW can be read again")
        if now is False:
            self.report("transmits", f"RF_EN waits: {now_why} (record NOW)")
            return False, ""
        oehoe = self.radio_quiet()
        if oehoe is False:
            self.report("transmits", "RF_EN waits: oeHoe still reports a transmission"
                                     + (" (record NOW sees none)" if now is True else ""))
            return False, ""
        self.report("transmits", "")
        if now is True:
            return True, ("the controller sees no transmission (record NOW) and oeHoe reports none" if oehoe is True
                          else "the controller sees no transmission (record NOW); oeHoe says nothing")
        return oehoe, "oeHoe reports no transmission"

    def apply(self, b: Decision, t: float) -> None:
        if self.pwm is not None:
            try:
                self.pwm.set(b.pwm_pct)
                self.pwm_failed = False
                self.report("pwm", "", "the PWM can be controlled again")
            except OSError as e:
                self.pwm_failed = True
                self.report("pwm", f"the PWM cannot be set: {e}")
        self.apply_rf_en(b, t)
        if self.governor is not None and b.cpu != self.cpu:
            try:
                done = self.governor.set(b.cpu)
                log.warning(f"governor of the Pi: {b.cpu} ({done or 'none'})")
                self.cpu = b.cpu
            except OSError as e:
                self.report("cpu", f"the governor cannot be set: {e}")
        if b.shutdown and not self.powered_off:
            ready = self.rf_en is False or (self.stop_since is not None and t - self.stop_since >= li.RADIO_QUIET_MAX_S)
            if ready:
                log.critical("shutting down: " + "; ".join(reason_texts(b.reasons)))
                self.powered_off = True
                self.poweroff()


    def state(self, m: Measurement, rest: dict, b: Decision, now: float) -> dict:
        port1 = rest["port1"]
        charger = rest["charger"] or {"connected": None, "pd": None, "voltage_v": None, "current_a": None}
        return {
            "format": st.FORMAT,
            "time_unix_s": round(now, 3),
            "time_utc": utc(now),
            "state": b.state,
            "reasons": [r.as_dict() for r in b.reasons],
            "tx_limit": {"active": b.limit_tx, "max_packet_s": li.MAX_PACKET_S, "max_airtime_pct": li.MAX_AIRTIME_PCT,
                         "stop_tx": b.stop_tx},
            "temperature": {"pi_converter_c": m.pi_converter, "usb_port_c": m.usb_port,
                            "tx_amplifier_c": m.tx_amplifier},
            "fan": {"pwm_pct": self.pwm.pct if self.pwm is not None else None,
                    "speed_rpm": round(m.speed_rpm) if m.speed_rpm is not None else None, "stalled": b.stalled,
                    "min_pct": self.settings.fan_min_pct, "mode": self.settings.fan_mode, "cold_stop": b.cold_stop,
                    "fixed_pct": self.settings.fan_fixed_pct},
            "rails": rest["rails"],
            "charger": charger,
            "rf_en": self.rf_en,
            "rf_fault": PinExpander.rf_fault(port1) if port1 is not None else None,
            "pg_5v": PinExpander.pg_5v(port1) if port1 is not None else None,
            "leds": "off",
            "led_settings": self.settings.led_settings(),
            "cpu": self.cpu,
            "service": {"version": VERSION, "start_utc": utc(self.start_time)},
            "pi": rest["pi"],
        }

    def step(self) -> dict:
        self.check_listener()
        taken = self.take_requests()
        try:
            state = self._step()
        except BaseException as e:
            for r in taken:
                r.finish(request.failed(r.name, e, written=True))
            raise
        self.answer_requests(taken)
        return state

    def _step(self) -> dict:
        t = self.mono()
        m, rest = self.measure(t)
        mode = self.settings.fan_mode if self.pwm is not None else "auto"
        b = self.control.step(m, self.settings.fan_min_pct, mode, cold_rule=self.pwm is not None,
                              fan_fixed_pct=self.settings.fan_fixed_pct)
        if self.last is None or (b.state, gist(b.reasons)) != (self.last.state, gist(self.last.reasons)):
            text = f"state {b.state}" + (": " + "; ".join(reason_texts(b.reasons)) if b.reasons else "")
            (log.info if b.state == li.NORMAL else log.warning)(text)
        was_cold = self.last is not None and self.last.cold_stop
        if b.cold_stop and not was_cold:
            log.info(f"the fan stands still: everything is cold ({cold_temperatures(m)})")
        elif was_cold and not b.cold_stop and b.pwm_pct > 0.0:
            if mode == "fixed":
                log.info(f"the fan runs again: mode fixed, at {self.settings.fan_fixed_pct} %")
            elif self.control.cold:
                log.info(f"the fan runs at the lower limit of {self.settings.fan_min_pct} %, although everything is "
                         f"cold ({cold_temperatures(m)})")
            else:
                log.info(f"the fan runs again ({cold_temperatures(m)})")
        self.last = b
        try:
            state = self.state(m, rest, b, self.wall())
            self.write_state(state)
        finally:
            self.apply(b, t)
        if (state["rf_en"], state["cpu"]) != (self.rf_en, self.cpu):
            state["rf_en"], state["cpu"] = self.rf_en, self.cpu
            self.write_state(state)
        return state

    def full_speed_after_failure(self) -> None:
        self.control.pwm = 100.0
        self.control.reset_cold()
        if self.pwm is None:
            return
        try:
            self.pwm.full()
        except OSError as e:
            self.pwm_failed = True
            self.report("pwm", f"the PWM cannot be set: {e}")

    def write_state(self, state: dict) -> None:
        try:
            st.write(state, self.path)
            self.report("state_file", "", f"{self.path} can be written again")
        except OSError as e:
            self.report("state_file", f"{self.path} cannot be written: {e}")


    def take_requests(self) -> list:
        taken = []
        while True:
            try:
                r = self.requests.get_nowait()
            except queue.Empty:
                return taken
            if not r.take():
                continue
            who = f"request {r.name} of uid {r.sender.get('uid')}"
            try:
                new = self.settings.changed(**r.changes)
                if new != self.settings:
                    if self.settings_path is not None:
                        settings.save(new, self.settings_path)
                    log.info(f"{who}: {new.describe()} (was: {self.settings.describe()})")
                self.settings = new
            except Exception as e:
                log.warning(f"{who} not carried out: the settings cannot be stored ({e})")
                r.finish(request.failed(r.name, e, written=False))
                continue
            taken.append(r)

    def answer_requests(self, taken: list) -> None:
        pwm = self.pwm.pct if self.pwm is not None and not self.pwm_failed else None
        cold_stop = self.last is not None and self.last.cold_stop
        for r in taken:
            r.finish(request.accepted(r.name, self.settings, pwm, cold_stop))

    def check_listener(self) -> None:
        if self.listener is not None and not self.listener_gone and not self.listener.is_alive():
            self.listener_gone = True
            log.error(f"the thread of the request socket {self.listener.path} stopped: requests are not served until "
                      "lora-pwr restarts; the rest runs as always")


def run(service: Service, stop, mono=time.monotonic, watchdog=lambda: sd_notify("WATCHDOG=1")) -> None:
    service.start()
    try:
        following = mono()
        while not stop.is_set():
            try:
                service.step()
            except Exception:
                log.exception("error in a step of the service")
                try:
                    service.full_speed_after_failure()
                except Exception:
                    log.exception("the fan was not set to full speed after the failed step")
            watchdog()
            following += 1.0
            wait = following - mono()
            if wait < 0:
                following, wait = mono(), 0.0
            stop.wait(wait)
    finally:
        service.stop()


def single_instance(path=Path("/run/lora-pwr/service.lock")) -> int:
    return systemd.single_instance(path, "lora-pwr")
