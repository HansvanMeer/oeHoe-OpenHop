# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Part of the support for the oeHoe stack."""

from __future__ import annotations

import argparse
import functools
import json
import logging
import signal
import sys
import threading
import time
from pathlib import Path

from lora_rf import lock, systemd
from lora_rf.board import FLAG_BUSY_SAVING, BoardError, RfBoard

from . import limits as li
from . import request, settings
from . import state as st
from .control import Control, Measurement
from .parts import PinExpander, RailMonitor
from .service import OEHOE_STATUS, OehoeQuery, Parts, Service, reason_texts, run, single_instance


def dec(v, n: int = 1) -> str:
    return "?" if v is None else f"{v:.{n}f}"


def set_up_log(err) -> None:
    systemd.set_up_log("lora_pwr", err)


def _marker(text: str) -> Path:
    if text == "none":
        raise argparse.ArgumentTypeError("'none' is not possible here: lora_pwr always checks the marker")
    return Path(text)


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="python3 -m lora_pwr",
                                 description="The service for the PWR board: fan, temperature and current.")
    ap.add_argument("--i2c", default="/dev/i2c-1", help="the I2C bus of PWR")
    ap.add_argument("--marker", type=_marker, default=lock.MARKER,
                    help=f"the marker of an update of the RF board (default {lock.MARKER}): "
                         "when it is there, this program does not address the controller of the RF board (0x56), "
                         "because the "
                         "bootloader may run there")
    sub = ap.add_subparsers(dest="action", required=True, title="actions", metavar="action")
    d = sub.add_parser("service", help="measure every second, control the fan and write the state file")
    d.add_argument("--tach-chip", type=Path, help="the gpiochip of FAN_TACH (default: look for the line GPIO4)")
    d.add_argument("--tach-line", type=int, help="the offset of FAN_TACH on that gpiochip")
    d.add_argument("--state", type=Path, default=st.PATH, help="the state file")
    d.add_argument("--oehoe", default=OEHOE_STATUS,
                   help="the status API of oeHoe, for 'does a radio still transmit?'; 'none' to not ask it")
    d.add_argument("--socket", type=Path,
                   help="the request socket (fan_min, fan_mode, leds); default request.sock next to --state")
    d.add_argument("--group", default=request.GROUP, help=f"who may send requests (default {request.GROUP})")
    d.add_argument("--settings", type=Path, default=settings.PATH,
                   help=f"the file with the settings of the requests (default {settings.PATH})")
    v = sub.add_parser("fan-full", help="set the fan to full speed (after the service has stopped)")
    for x in (d, v):
        x.add_argument("--pwmchip", type=Path, help="the pwmchip of GPIO18, for example /sys/class/pwm/pwmchip0 "
                                                    "(default: look for it)")
        x.add_argument("--pwm-channel", type=int, help="the channel on that pwmchip (default 2 on the Pi 5, else 0)")
    le = sub.add_parser("read", help="read everything once and show it, without controlling anything")
    le.add_argument("--json", action="store_true", help="as JSON")
    le.add_argument("--no-rf", action="store_true",
                    help="do not address the controller of the RF board (0x56), for example while the bootloader runs "
                         "there")
    t = sub.add_parser("state", help="show the state file of the service")
    t.add_argument("--path", type=Path, default=st.PATH, help="the state file")
    t.add_argument("--json", action="store_true", help="the file as it is")
    r = sub.add_parser("rf-en", help="switch RF_EN by hand: only when the service does not run and no radio "
                                     "transmits")
    r.add_argument("mode", choices=("on", "off", "restart"), help="restart: off, wait --wait seconds, on again")
    r.add_argument("--wait", type=float, default=2.0, help="how long RF stays off at restart (default 2 s)")
    r.add_argument("--nothing-transmits", action="store_true",
                   help="confirm that no radio transmits (the radio software has stopped); needed for RF_EN low when "
                        "the transmit amplifier is on (STATUS flag 0)")
    r.add_argument("--state", type=Path, default=st.PATH, help="the state file of the service (to see whether it runs)")
    se = sub.add_parser("send", help="send one request to the service (format 3), for example "
                                     "'{\"format\": 3, \"request\": \"fan_min\", \"fan_min_pct\": 40}'")
    se.add_argument("message", help="one JSON object")
    se.add_argument("--socket", type=Path, default=request.SOCKET,
                    help=f"the request socket (default {request.SOCKET})")
    return ap


FLAG_TX_AMPLIFIER_ON = 0x01


def rf_may_go_off(board: RfBoard, nothing_transmits: bool, out, marker=None) -> None:
    there = lock.marker_state(marker) if marker is not None else None
    if there:
        if not nothing_transmits:
            raise OSError(f"the update or the bootloader command is not finished ({there}): STATUS not read, because "
                          "the bootloader may run there. If the firmware runs after all, the transmit amplifier may be "
                          "on. Stop the "
                          "radio software first (meshtasticd, openHop) and then confirm with --nothing-transmits")
        print(f"note: the update or the bootloader command is not finished ({there}): STATUS not read; according to "
              "--nothing-transmits no radio transmits", file=out)
        return
    try:
        status = board.status()
    except BoardError:
        print("the controller does not answer (empty, in the bootloader or RF off already): the transmit amplifier is "
              "off "
              "then", file=out)
        return
    if status.flags & FLAG_BUSY_SAVING:
        raise OSError("the controller is writing its flash (STATUS flag 7): RF_EN only goes low when that is done")
    if status.flags & FLAG_TX_AMPLIFIER_ON:
        if not nothing_transmits:
            raise OSError("the transmit amplifier is on (STATUS flag 0): the RF board must not lose its supply in the "
                          "middle of a packet. Stop the radio software first (meshtasticd, openHop) and then confirm "
                          "with --nothing-transmits")
        print("note: the transmit amplifier is on; according to --nothing-transmits no radio transmits", file=out)
    else:
        print("the transmit amplifier is off (STATUS flag 0 low)", file=out)


def rf_en(args, bus_factory, out, sleep, now) -> int:
    t, error = st.read(args.state)
    if t is not None and error is None:
        raise OSError("the service lora-pwr runs: it is the only owner of RF_EN; stop it first "
                      "(sudo systemctl stop lora-pwr)")
    steps = {"on": (True,), "off": (False,), "restart": (False, True)}[args.mode]
    with lock.exclusive(args.i2c, sleep=sleep, now=now), bus_factory(args.i2c) as bus:
        io = PinExpander(bus)
        if not steps[0]:
            rf_may_go_off(RfBoard(bus, sleep=sleep), args.nothing_transmits, out, args.marker)
        for i, on in enumerate(steps):
            if i:
                sleep(args.wait)
            io.set_rf_en(on)
            p1 = io.inputs()
            if PinExpander.rf_en(p1) != on:
                raise OSError(f"RF_EN is not {'high' if on else 'low'} (port 1 = 0x{p1:02X})")
            print(f"RF_EN {'high: RF on' if on else 'low: RF off'} (port 1 = 0x{p1:02X})", file=out)
    return 0


def read_all(parts: Parts, rf: bool = True) -> dict:
    out = {}

    def part(name, fn):
        try:
            out[name] = fn()
        except OSError as e:
            out[name] = f"cannot be read: {e}"

    part("pi_converter_recognized", parts.pi_converter.recognized)
    part("pi_converter", parts.pi_converter.temperature)
    part("usb_port_recognized", parts.usb_port.recognized)
    part("usb_port", parts.usb_port.temperature)
    part("rail_monitor_recognized", parts.rails.recognized)
    for i, name in enumerate(RailMonitor.RAILS):
        part(name, lambda i=i: parts.rails.rail(i))
    part("port1", parts.io.inputs)
    part("charger", parts.charger.contract)
    if not rf:
        out["tx_amplifier"], out["tx_amplifier_why"] = None, "not read (--no-rf)"
        return out
    try:
        out["tx_amplifier"], out["tx_amplifier_why"] = parts.tx_amplifier.read()
    except Exception as e:
        out["tx_amplifier"], out["tx_amplifier_why"] = None, f"MEASUREMENTS cannot be decoded: {e}"
    return out


def number(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def show_read(r: dict, out) -> None:
    def recognized(key):
        v = r.get(key)
        return "" if v is True else (" (NOT RECOGNIZED)" if v is False else f" ({v})")

    for name, address in (("pi_converter", "0x49"), ("usb_port", "0x4B")):
        v = r[name]
        text = f"{dec(v)} °C" if number(v) is not None else v
        print(f"{li.SENSORS[name]} (at {address}): {text}{recognized(name + '_recognized')}", file=out)
    print(f"rails at 0x42{recognized('rail_monitor_recognized')}:", file=out)
    for name in RailMonitor.RAILS:
        v = r[name]
        text = f"{dec(v[0], 2)} V, {dec(v[1], 3)} A" if isinstance(v, tuple) else v
        print(f"  {name}: {text}", file=out)
    p1 = r["port1"]
    if isinstance(p1, int):
        print(f"pins at 0x24: RF_EN {'high' if PinExpander.rf_en(p1) else 'low'}, "
              f"RF_FAULT {'YES' if PinExpander.rf_fault(p1) else 'no'}, PG_5V "
              f"{'good' if PinExpander.pg_5v(p1) else 'LOW'} "
              f"(port 1 = 0x{p1:02X})", file=out)
    else:
        print(f"pins at 0x24: {p1}", file=out)
    ch = r["charger"]
    if isinstance(ch, dict):
        if ch["pd"]:
            text = f"PD contract {dec(ch['voltage_v'], 0)} V, {dec(ch['current_a'], 2)} A"
        else:
            text = "no PD contract" + (f" (5 V, {dec(ch['current_a'], 1)} A)" if ch["current_a"] else "")
        text += "" if ch["connected"] else "; not connected"
    else:
        text = ch
    print(f"charger: {text}", file=out)
    amplifier = f"{dec(r['tx_amplifier'])} °C" if r["tx_amplifier"] is not None else r["tx_amplifier_why"]
    print(f"transmit amplifier: {amplifier}", file=out)
    p1 = p1 if isinstance(p1, int) else None
    m = Measurement(t=0.0, pi_converter=number(r["pi_converter"]), usb_port=number(r["usb_port"]),
                    tx_amplifier=r["tx_amplifier"], speed_rpm=None,
                    pi_a=r["5V_PI"][1] if isinstance(r["5V_PI"], tuple) else None,
                    rf_fault=PinExpander.rf_fault(p1) if p1 is not None else False,
                    pg_5v=PinExpander.pg_5v(p1) if p1 is not None else None)
    b = Control().step(m)
    print(f"The control would now: state {b.state}, fan {dec(b.pwm_pct, 0)} %"
          + (f" ({'; '.join(reason_texts(b.reasons))})" if b.reasons else "") + " (without the speed of the fan)",
          file=out)


def show_state(t: dict, error, out) -> None:
    if error:
        print(f"note: {error['text']}", file=out)
    if not t:
        return
    print(f"state: {t.get('state')} (at {t.get('time_utc')})", file=out)
    for r in t.get("reasons") or []:
        print(f"  - {r.get('text')}", file=out)
    tx = t.get("tx_limit") or {}
    if tx.get("stop_tx"):
        print("transmitting: stopped", file=out)
    elif tx.get("active"):
        print(f"transmitting: limited (packets at most {dec(tx.get('max_packet_s'), 0)} s, "
              f"airtime at most {dec(tx.get('max_airtime_pct'))} % per hour)", file=out)
    te = t.get("temperature") or {}
    print(f"temperature: Pi converter {dec(te.get('pi_converter_c'))} °C, USB-C port {dec(te.get('usb_port_c'))} °C, "
          "transmit amplifier "
          f"{dec(te.get('tx_amplifier_c'))} °C", file=out)
    fan = t.get("fan") or {}
    print(f"fan: {dec(fan.get('pwm_pct'), 0)} %, {dec(fan.get('speed_rpm'), 0)} rpm"
          + (" (STALLED)" if fan.get("stalled") else ""), file=out)
    for name, s in (t.get("rails") or {}).items():
        print(f"  {name}: {dec(s.get('voltage_v'), 2)} V, {dec(s.get('current_a'), 3)} A", file=out)
    print(f"RF_EN: {'high' if t.get('rf_en') else ('low' if t.get('rf_en') is False else '?')}; "
          f"governor: {t.get('cpu')}; service {((t.get('service') or {}).get('version'))}", file=out)
    pi = t.get("pi")
    if isinstance(pi, dict):
        def names(key):
            d = pi.get(key)
            return [n for n, v in d.items() if v] if isinstance(d, dict) else []

        now, seen = names("now"), names("seen")
        soc, ds = number(pi.get("soc_temp_c")), number(pi.get("clock_temp_c"))
        print(f"the Pi: SoC {dec(soc)} °C, clock {dec(ds)} °C; "
              + (f"NOW: {', '.join(now)}" if now else "no under-voltage or throttling now")
              + (f"; since the start of the service: {', '.join(seen)}" if seen else "")
              + (f" (get_throttled {pi.get('get_throttled')})" if pi.get("get_throttled") else ""), file=out)


def make_pwm(args, sysfs=Path("/sys/class/pwm"), proc=Path("/proc/device-tree/model")):
    from .hardware import Pwm, find_pwmchip, pi_model, pwm_choice

    model = pi_model(proc)
    chip = args.pwmchip or find_pwmchip(model, sysfs)
    channel = args.pwm_channel if args.pwm_channel is not None else pwm_choice(model)[1]
    return Pwm(chip, channel)


def fan_full(args, out, err, sysfs=Path("/sys/class/pwm"), proc=Path("/proc/device-tree/model")) -> int:
    try:
        pwm = make_pwm(args, sysfs, proc)
        if (pwm.dir / "duty_cycle").exists():
            pwm.full()
            print("the fan is at full speed", file=out)
        else:
            print(f"{pwm.dir} does not exist: GPIO18 is not driven, the fan runs at full speed", file=out)
    except OSError as e:
        print(f"the fan was not set to full speed: {e}", file=err)
        return 1
    return 0


def make_service(args, bus, err):
    from .hardware import Governor, Tachometer, find_line
    from .pi import Pi

    lg = logging.getLogger("lora_pwr")
    pwm = tach = None
    try:
        pwm = make_pwm(args)
    except OSError as e:
        lg.warning(f"no PWM for the fan: {e}")
    try:
        if args.tach_chip is not None and args.tach_line is not None:
            chip, line = args.tach_chip, args.tach_line
        else:
            chip, line = find_line("GPIO4")
        tach = Tachometer(chip, line)
    except OSError as e:
        lg.warning(f"no speed of the fan: {e}")
    radio_quiet = (lambda: None) if args.oehoe == "none" else OehoeQuery(args.oehoe)
    socket_path = args.socket or Path(args.state).with_name(request.SOCKET.name)
    return Service(Parts(bus, functools.partial(lock.shared, args.i2c), args.marker), pwm=pwm, tach=tach,
                   governor=Governor(), radio_quiet=radio_quiet, path=args.state, pi=Pi(), socket_path=socket_path,
                   settings_path=args.settings, group=args.group)


def main(argv=None, out=None, err=None, bus_factory=None, sleep=time.sleep, now=time.monotonic) -> int:
    out, err = out or sys.stdout, err or sys.stderr
    args = parser().parse_args(argv)
    if args.action == "state":
        t, error = st.read(args.path)
        if args.json and t is not None:
            print(json.dumps(t, ensure_ascii=False, indent=1), file=out)
        else:
            show_state(t, error, out)
        return 0 if t is not None and error is None else 1
    if args.action == "fan-full":
        return fan_full(args, out, err)
    if args.action == "send":
        try:
            print(json.dumps(request.send(args.socket, args.message), ensure_ascii=False, indent=1), file=out)
        except (OSError, ValueError) as e:
            print(f"stopped: {e}", file=err)
            return 1
        return 0
    from lora_rf.bus import LinuxI2C

    bus_factory = bus_factory or LinuxI2C
    try:
        if args.action == "rf-en":
            return rf_en(args, bus_factory, out, sleep, now)
        if args.action == "read":
            with bus_factory(args.i2c) as bus:
                r = read_all(Parts(bus, functools.partial(lock.shared, args.i2c), args.marker), rf=not args.no_rf)
            if args.json:
                print(json.dumps(r, ensure_ascii=False, indent=1, default=list), file=out)
            else:
                show_read(r, out)
            return 0
        set_up_log(err)
        single_instance(Path(args.state).parent / "service.lock")
        with bus_factory(args.i2c) as bus:
            service = make_service(args, bus, err)
            stop = threading.Event()
            for sig in (signal.SIGTERM, signal.SIGINT):
                signal.signal(sig, lambda *a: stop.set())
            run(service, stop)
        return 0
    except OSError as e:
        print(f"stopped: {e}", file=err)
        return 1


if __name__ == "__main__":
    sys.exit(main())
