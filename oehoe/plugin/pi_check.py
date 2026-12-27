# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Whether what the one-time step set on the Pi is still active, for the plugin page.

``setup.py`` sets it, once, as root. This only reads, as the user of OpenHop, and looks again every
minute: an update of the system, another program or a card that was set up again can take a part of it
away. The page shows the list on the tab Settings, and what is not active under what needs attention, with the
command that puts it right.

A board without an SX1302 says in its profile what it needs instead (``setup: check:``): ``config`` lists lines of
config.txt (one that only a model needs begins with its section, "[pi4] ..."), ``services`` the services that must run and start with the Pi, and ``groups`` the groups that oeHoe
itself must be in. With an ``installer`` in ``setup:``, its ``look`` says whether the services and the firmware on this
Pi are those of this oeHoe.
"""

from __future__ import annotations

import glob
import grp
import importlib
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from . import setup

WANTS = "/etc/systemd/system/multi-user.target.wants/"  # systemd links a unit here that starts with the Pi
MODEL_SECTIONS = (("Raspberry Pi 4", "pi4"), ("Raspberry Pi Compute Module 4", "pi4"), ("Raspberry Pi 400", "pi4"))
REAL_TIME = (1, 2)  # SCHED_FIFO and SCHED_RR


@dataclass(frozen=True)
class Item:
    """One setting of the Pi. ``told``: the page says it in another place already when it is not active."""

    id: str
    label: str
    active: bool
    text: str
    fix: str = ""  # a command for the Pi and nothing else ("sudo ..."), or a sentence
    then: str = ""
    told: bool = False
    words: tuple[str, str] = ("active", "not active")  # what the list says when it is right, and when it is not

    def as_dict(self) -> dict[str, Any]:
        return {"id": self.id, "label": self.label, "tone": "good" if self.active else "warn",
                "value": self.words[not self.active], "note": self.text}


class Pi:
    """The files of the running Pi. ``root`` is another place in the tests."""

    def __init__(self, root: str = "/", scheduler: Callable[[int], int] = getattr(os, "sched_getscheduler", lambda pid: 0)) -> None:
        self.root, self.scheduler = root, scheduler

    def path(self, name: Any) -> str:
        return os.path.join(self.root, str(name).lstrip("/"))

    def text(self, name: Any) -> Optional[str]:
        try:
            return Path(self.path(name)).read_text(encoding="utf-8", errors="replace").rstrip("\0\n ")
        except OSError:
            return None

    def there(self, name: Any) -> bool:
        return os.path.lexists(self.path(name))  # a link of systemd counts, whatever it points to

    def usable(self, device: str) -> str:
        """What is wrong with a device, or an empty text."""
        path = self.path(device)
        if not os.path.exists(path):
            return f"{device} is not there"
        return "" if os.access(path, os.R_OK | os.W_OK) else f"no access to {device}"

    def governors(self) -> set[str]:
        found = glob.glob(self.path("/sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_governor"))
        return {Path(p).read_text(encoding="ascii").strip() for p in found}

    def spi_thread_real_time(self) -> Optional[bool]:
        """Whether the thread of the kernel for SPI0 has real-time priority; None when it is not there."""
        for path in glob.glob(self.path("/proc/[0-9]*/comm")):
            try:
                if Path(path).read_text(encoding="utf-8", errors="replace").strip() == "spi0":
                    return self.scheduler(int(Path(path).parent.name)) in REAL_TIME
            except OSError:  # a process that just ended
                continue
        return None

    def runs(self, service: str) -> bool:
        """Whether a service of systemd has a process now."""
        return bool(self.text(f"/sys/fs/cgroup/system.slice/{service}.service/cgroup.procs"))

    def section(self) -> Optional[str]:
        """The section of config.txt for this model, as far as oeHoe needs it."""
        model = self.text("/proc/device-tree/model") or ""
        return next((section for start, section in MODEL_SECTIONS if model.startswith(start)), None)


def tune_missing(pi: Pi) -> list[str]:
    """What of the SPI tuning is not in effect now, or will not be after the next start of the Pi."""
    out = []
    others = sorted(pi.governors() - {"performance"})
    if others:
        out.append(f"the CPU governor is {' and '.join(others)}, not performance")
    if pi.spi_thread_real_time() is False and (os.cpu_count() or 1) > 1:  # the script leaves a single core alone
        out.append("the SPI thread has no real-time priority")
    if not pi.there(WANTS + setup.TUNE_UNIT.name) or not pi.there(setup.TUNE_SCRIPT):
        out.append("it does not start with the Pi")
    return out


def _config_lines(text: str, section: Optional[str]) -> list[str]:
    """The lines of config.txt that count on this model."""
    lines, current, out = text.split("\n"), None, []
    for raw, every in zip(lines, setup._for_every_model(lines)):
        match = setup._SECTION.match(raw)
        if match:
            current = match.group(1).strip().lower()
        elif every or (section is not None and current == section):
            out.append(raw.split("#")[0].strip())
    return [line for line in out if line]


def config_has(text: str, wanted: str, section: Optional[str] = None) -> bool:
    """Whether config.txt says ``wanted``. The order of pins and of parameters does not matter, and for a pin the
    last line that names it counts."""
    lines = _config_lines(text, section)
    if wanted.startswith("gpio="):
        pins, how = wanted[len("gpio="):].split("=")
        state: dict[str, set[str]] = {}
        for line in lines:
            match = re.fullmatch(r"gpio=([0-9,\-]+)=(\S+)", line)
            for part in match.group(1).split(",") if match else ():
                first, _, last = part.partition("-")
                for pin in range(int(first or 0), int(last or first or 0) + 1):
                    state[str(pin)] = set(match.group(2).split(","))
        return all(state.get(pin) == set(how.split(",")) for pin in pins.split(","))
    key, _, rest = wanted.partition("=")
    parts = set(rest.split(","))
    found = [set(line[len(key) + 1:].split(",")) for line in lines if line.startswith(key + "=")]
    return any(parts <= one for one in found)


def _boot_text(pi: Pi) -> Optional[str]:
    return next((text for text in map(pi.text, setup.BOOT_CONFIGS) if text is not None), None)


def _concentrator_items(board: dict[str, Any], gps: Optional[dict[str, Any]], command: str, pi: Pi) -> list[Item]:
    from .main import THEN_REBOOT, spi0_chip_selects

    def device(id_: str, label: str, names: list[str], good: str) -> Item:
        wrong = [text for text in map(pi.usable, names) if text]
        return Item(id_, label, not wrong, "; ".join(wrong) or good, command, THEN_REBOOT, told=True)

    spi = board.get("spi") or {}
    radios = [str(spi[key]) for key in ("sx1302", "sx1261") if spi.get(key)]
    items = [device("spi", "SPI", radios, "the bus of the radios is on, and oeHoe may use it")]
    want = setup.side_radio_cs_gpio(board)
    if want is not None:
        selects = spi0_chip_selects(pi.path("/proc/device-tree"))
        good = selects is None or (len(selects) > 1 and selects[1] == want)
        items.append(Item("chip_select", "Chip select of the side radio", good, f"on GPIO{want}" if good else f"not on GPIO{want}",
                          command, THEN_REBOOT, told=True))
    bus = (board.get("temperature_sensor") or {}).get("i2c_bus")
    if bus:
        items.append(device("i2c", "I2C", [str(bus)], "the bus of the temperature sensor is on, and oeHoe may use it"))
    section = pi.section()
    text = _boot_text(pi)
    for name, key, value, _ in setup.MODEL_BOOT_SETTINGS:
        if section != name or text is None:  # another model, or no config.txt to look in
            continue
        good = config_has(text, f"{key}={value}", section)
        items.append(Item("clock", "Fixed clock for SPI", good, f"the line {key}={value} is {'' if good else 'not '}in config.txt",
                          command, THEN_REBOOT))
    missing = tune_missing(pi)
    items.append(Item("tuning", "SPI tuning", not missing, "; ".join(missing) or
                      "the CPU runs at full speed and the SPI thread goes first, from every start of the Pi", command))
    limit = pi.text(setup.POLLING_LIMIT)
    if limit is not None:
        good = limit != "250"
        items.append(Item("polling", "Old SPI setting", good,
                          "oeHoe up to 0.17.5 set polling_limit_us to 250, which can give another SPI device wrong bytes",
                          command, told=True, words=("gone", "still there")))
    if gps is not None:
        items.append(device("gps", "Serial port of the GPS", [str(gps["device"])], "on, and OpenHop may read it"))
        line = next((t for t in map(pi.text, setup.CMDLINES) if t is not None), "")
        busy = setup.without_serial_console(line)[1]
        items.append(Item("console", "Serial console", not busy, "the console of the Pi is still on the port of the GPS" if busy
                          else "the port is free for the GPS", command, THEN_REBOOT, told=True,
                          words=("off", "on")))
    return items


def _own_items(board: dict[str, Any], radios: list[str], command: str, pi: Pi) -> list[Item]:
    """The Pi of a board that says itself what it needs. ``radios``: what its own check says is wrong."""
    from .main import THEN_REBOOT

    plan = (board.get("setup") or {}).get("check")
    if not isinstance(plan, dict):
        return []
    items = [Item("spi", "SPI and GPIO", not radios, "; ".join(radios) or "on, and oeHoe may use them", told=True)]
    text = _boot_text(pi)
    wanted = []
    for line in map(str, plan.get("config") or ()):
        match = re.fullmatch(r"\[(\w+)\]\s*(.+)", line)
        if match is None or match.group(1) == pi.section():
            wanted.append(match.group(2) if match else line)
    if wanted and text is not None:
        missing = [line for line in wanted if not config_has(text, line, pi.section())]
        items.append(Item("config", "Settings in config.txt", not missing,
                          f"not there: {', '.join(missing)}" if missing else "the pins, the fan and the clock of the stack are set",
                          command, THEN_REBOOT))
    for name in map(str, plan.get("services") or ()):
        now, boot = pi.runs(name), pi.there(f"{WANTS}{name}.service")
        items.append(Item(f"service_{name}", f"Service {name}", now and boot,
                          "runs, and starts with the Pi" if now and boot else "runs, but does not start with the Pi" if now
                          else "does not run" + ("" if boot else ", and does not start with the Pi"),
                          command, told=not now))
    groups = [str(group) for group in plan.get("groups") or ()]
    if groups:
        missing = [group for group in groups if not _in_group(group)]
        items.append(Item("groups", "Access to the services", not missing,
                          f"oeHoe is not in the group {' and '.join(missing)}" if missing else "oeHoe may send them its requests",
                          command, THEN_REBOOT))
    if board["setup"].get("installer"):  # what comes with this oeHoe, next to what is on the Pi
        found = importlib.import_module(str(board["setup"]["installer"])).look(pi.path)
        items += [Item(id_, label, not text, text or good, command.split(" setup")[0] + f" {verb}" if verb != "setup" else command,
                       words=("up to date", "older")) for id_, label, text, good, verb in found]
    return items


def _in_group(name: str) -> bool:
    """Whether this process has the group; one that was given to the user since its start does not count yet."""
    try:
        return grp.getgrnam(name).gr_gid in {*os.getgroups(), os.getegid()}
    except KeyError:
        return False


def look(board: dict[str, Any], backend_type: str, gps: Optional[dict[str, Any]], command: str,
         radios: Optional[list[str]] = None, pi: Optional[Pi] = None) -> list[Item]:
    """Every setting of the Pi that this board needs, and whether it is active now."""
    pi = pi or Pi()
    items = _concentrator_items(board, gps, command, pi) if backend_type == "sx1302" else _own_items(board, radios or [], command, pi)
    if items and pi.there(setup.REBOOT_STAMP):
        items.append(Item("reboot", "Reboot", False, "something was set that only counts after a reboot", "sudo reboot"))
    return items
