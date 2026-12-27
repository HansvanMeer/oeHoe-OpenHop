# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""oeHoe as a plugin of OpenHop.

OpenHop's plugin manager installs the wheel in a venv of its own and starts the
console script ``oehoe-plugin`` as the user ``repeater``. The working directory
and ``OPENHOP_PLUGIN_DATA`` are the data directory of the plugin, which holds:

- ``config.json``: the settings, with the same keys as ``/etc/oehoe/config.yaml``
  plus ``plugin``; edited in OpenHop's plugin settings or on the plugin page; and
  ``board_request``, a change of the settings of the board from the plugin page
  (``BoardRequests``), saved without a restart; and ``frame_log_download``, a download of the
  frame log that the page asked for (``frame_download.py``);
- ``runtime.json``: the status, rewritten every few seconds and read by the
  plugin page through ``GET /api/plugins/runtime?id=oehoe``;
- ``board_request.json``: the last change of the settings of the board and its outcome;
- ``state.json`` (what OpenHop chose per modem), ``sx1302/`` (configuration and
  scripts of lora_pkt_fwd) and ``backups/`` (OpenHop's configuration).

For the plugin manager every exit is a crash, and five within 60 s leave the
plugin FAILED. A problem that needs the user (the settings, or a setting of the
Pi) is therefore written to runtime.json, and the plugin waits for a restart.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import datetime as _dt
import errno
import json
import logging
import os
import re
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any, Optional

from .. import __version__
from ..backends.sx1302.pktfwd import parse_diag
from ..core.config import (MAX_ACTIVE_MODEMS, AddonConfig, ConfigError, board_receivers, board_slots,
                           first_receiver, openhop_radios_block, openhop_sensor_endpoint, parse_config, setting_limits)
from ..core.waiting import wait_for
from ..protocol.modem_server import UNAUTHORIZED_SHOWN_CONNECTED_S, UNAUTHORIZED_SHOWN_S
from .chart_file import ChartFile
from .frame_download import DOWNLOAD_KEY, FrameLogDownloads, remove_leftovers

log = logging.getLogger("oehoe.plugin")

PLUGIN_ID = "oehoe"
OPENHOP_CONFIG = Path("/etc/openhop_repeater/config.yaml")
STATUS_INTERVAL_S = 5.0
REQUEST_KEY = "board_request"  # in config.json: a change of the settings of the board from the plugin page
PI_LOOK_S = 60.0  # how often oeHoe looks whether the settings of the Pi are still active
REQUEST_POLL_S = 1.0
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
START_RETRY_S = 30.0
OPENHOP_CONFIG_MODES = ("auto", "off", "restore")

# The delayed restart that OpenHop's sudoers rule allows the user "repeater"
# (manage.sh, /etc/sudoers.d/openhop-repeater). The arguments must match it exactly.
RESTART_OPENHOP = [
    "sudo", "--non-interactive", "/usr/bin/systemd-run", "--quiet", "--collect",
    "--unit=openhop-repeater-restart", "--on-active=2s", "--timer-property=AccuracySec=100ms",
    "--timer-property=RemainAfterElapse=no", "/usr/bin/systemctl", "restart", "openhop-repeater",
]

# The same as "config.defaults" in plugin/openhop-plugin.json (a test keeps them equal).
DEFAULT_SETTINGS: dict[str, Any] = {
    "board": "sensecap_m1",
    "backend": {"type": "sx1302", "options": {}},
    "modems": [
        {
            "id": "narrow",
            "port": 5055,
            "receiver": "sx1261",
            "frequency": 869618000,
            "bandwidth": 62500,
            "spreading_factor": 8,
            "coding_rate": 8,
            "preamble_length": 16,
            "tx_power": 14,
            "cad": True,
        }
    ],
    "api": {"enabled": True, "listen": "127.0.0.1", "port": 5065},
    "sensors": {"enabled": True, "poll_interval_s": 30},
    "openhop": {"fabric": {}},
    "plugin": {"openhop_config": "auto"},
    "receive_only": False,
    "frame_log": {"enabled": False},
    "gps": True,
}


@dataclass(frozen=True)
class PluginPaths:
    data: Path

    @property
    def config_file(self) -> Path:
        return self.data / "config.json"

    @property
    def runtime_file(self) -> Path:
        return self.data / "runtime.json"

    @property
    def state_file(self) -> Path:
        return self.data / "state.json"

    @property
    def workdir(self) -> Path:
        return self.data / "sx1302"

    @property
    def backups(self) -> Path:
        return self.data / "backups"

    @property
    def page_folder(self) -> Path:
        """The folder of the plugin page of the current release, as OpenHop serves it."""
        return self.data.parent / "current" / "ui"

    @property
    def command(self) -> str:
        """The console script of the current release (stable across updates)."""
        return str(self.data.parent / "current" / "venv" / "bin" / "oehoe-plugin")


def bundled_pktfwd() -> Optional[Path]:
    """lora_pkt_fwd as built into the wheel (oehoe/bin), executable."""
    try:
        path = Path(str(resources.files("oehoe").joinpath("bin/lora_pkt_fwd")))
    except (ModuleNotFoundError, FileNotFoundError):
        return None
    if not path.is_file():
        return None
    if not os.access(path, os.X_OK):
        try:
            path.chmod(path.stat().st_mode | 0o111)
        except OSError:
            pass
    return path


class SettingsFileError(ConfigError):
    """config.json itself cannot be used. ``hint``: what to do about it."""

    def __init__(self, text: str, hint: str) -> None:
        super().__init__(text)
        self.hint = hint


def load_settings(paths: PluginPaths) -> dict[str, Any]:
    """config.json, or the defaults when there is none (yet)."""
    path = paths.config_file
    # The page cannot help here: OpenHop does not open such a file either.
    hint = "Correct the file, or delete it and restart oeHoe to begin with the default settings."
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return copy.deepcopy(DEFAULT_SETTINGS)
    except OSError as exc:
        raise SettingsFileError(f"the settings file {path} cannot be read: {exc.strerror or type(exc).__name__}",
                                "The user that runs OpenHop must own it. On the Pi: "
                                f"sudo chown repeater: {path}, then restart oeHoe.") from exc
    except json.JSONDecodeError as exc:
        what = f"is not valid JSON (line {exc.lineno}, column {exc.colno})" if exc.doc.strip() else "is empty"
        raise SettingsFileError(f"the settings file {path} {what}", hint) from exc
    except (ValueError, RecursionError) as exc:  # bytes that are no text, or brackets nested too deep
        raise SettingsFileError(f"the settings file {path} is damaged: {type(exc).__name__}", hint) from exc
    if not isinstance(data, dict):
        raise SettingsFileError(f"the settings file {path} must hold a JSON object (settings between {{ and }})", hint)
    return data


def settings_problem(exc: Exception) -> dict[str, Any]:
    """What the page says when the settings cannot be used: the error, and what to do. A ConfigError says what is wrong;
    anything else is a value that no check foresaw. The plugin may not stop on that either: OpenHop would start it again
    five times, and then give up without a reason on the page."""
    if isinstance(exc, ConfigError):
        doc: dict[str, Any] = {"error": str(exc), "hint": getattr(exc, "hint", "") or
                               "Change it on the tab Settings, or in OpenHop: Plugins, Config at oeHoe."}
        if exc.read_another_way:  # what oeHoe made of other settings before the error: that can be the reason for it
            fix = "oeHoe read this in another way than it is written, before the error above: it can be the reason for it."
            doc["notices"] = [Problem(note, fix, "settings").as_dict() for note in exc.read_another_way]
        return doc
    log.error("Unexpected error in the settings", exc_info=exc)
    return {"error": f"the settings hold something that oeHoe cannot use ({type(exc).__name__}: {exc})",
            "hint": "Undo the last change of the settings. The log has the details."}


def to_oehoe_config(settings: dict[str, Any], paths: PluginPaths, pktfwd: Optional[Path]) -> tuple[dict[str, Any], dict[str, Any]]:
    """The settings as an oeHoe configuration (paths inside the plugin data) and the plugin part."""
    data = copy.deepcopy(settings)
    data.pop(REQUEST_KEY, None)  # a change on the plugin page, not a setting (BoardRequests)
    data.pop(DOWNLOAD_KEY, None)  # nor is a download that was asked for (FrameLogDownloads)
    plugin = data.pop("plugin", None) or {}
    if not isinstance(plugin, dict):
        raise ConfigError("plugin must be a JSON object")
    mode = str(plugin.get("openhop_config", "auto"))
    if mode not in OPENHOP_CONFIG_MODES:
        raise ConfigError(f"plugin.openhop_config must be one of {', '.join(OPENHOP_CONFIG_MODES)}, not {mode!r}")
    data.setdefault("state_file", str(paths.state_file))
    frame_log = data.get("frame_log")
    if isinstance(frame_log, dict) and not frame_log.get("path"):
        frame_log["path"] = str(paths.data / "frames.csv")  # in the data of the plugin, kept across updates
    backend = data.setdefault("backend", {"type": "sx1302"})
    if not isinstance(backend, dict):
        raise ConfigError("backend must be a JSON object")
    options = backend.setdefault("options", {})
    if not isinstance(options, dict):
        raise ConfigError("backend.options must be a JSON object")
    if backend.get("type", "sx1302") == "sx1302":
        options.setdefault("workdir", str(paths.workdir))
        if pktfwd is not None:
            options.setdefault("pktfwd_binary", str(pktfwd))
        binary = options.get("pktfwd_binary")
        if binary is not None and (not isinstance(binary, str) or "\0" in binary):
            raise ConfigError("backend.options.pktfwd_binary must be the path of a program, in quotes")
    return data, plugin


# ---------------------------------------------------------------------------
# What the Pi must offer (the one root step)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Problem:
    problem: str
    fix: str  # a command for the command line of the Pi and nothing else ("sudo ..."), or a sentence
    group: str = "gps"  # for notices: the heading they go under on the page
    then: str = ""  # after the command: kept apart from it, as the page shows the command to copy

    def as_dict(self) -> dict[str, str]:
        return {"problem": self.problem, "fix": self.fix, "group": self.group, "then": self.then}


THEN_REBOOT = "then reboot the Pi"


def setup_command(cfg: AddonConfig, paths: PluginPaths) -> str:
    """The one-time step for this board, as the user runs it on the Pi."""
    board = f" --board {cfg.board_id}" if cfg.board_id != DEFAULT_SETTINGS["board"] else ""
    return f"sudo {paths.command} setup{board}"


def _port_in_use(host: str, port: int) -> bool:
    """True when something listens on the port. SO_REUSEADDR, as asyncio sets it
    for its servers: connections of an earlier run in TIME_WAIT do not count."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, port))
        except OSError as exc:
            return exc.errno == errno.EADDRINUSE
    return False


def _service_runs() -> bool:
    """Whether oeHoe also runs on this Pi as a system service (install/install.sh), or is about to."""
    try:
        out = subprocess.run(["systemctl", "show", "oehoe-radio.service", "--property=ActiveState", "--value"],
                             capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return out.stdout.strip() in ("active", "activating", "reloading")


def port_problems(cfg: AddonConfig) -> list[Problem]:
    """The TCP ports of oeHoe that something else on this Pi has: oeHoe itself as a system service, or another program."""
    ports = [(r.port, f"channel {r.label}" if r.label else f"modem '{r.id}'", "Choose another port for this channel on the "
              "Settings tab, then choose Save and restart.") for r in cfg.radios]
    if cfg.api.enabled:
        ports.append((cfg.api.port, "oeHoe's HTTP port", "Choose another HTTP port on the Settings tab, under Advanced, "
                                                         "then choose Save and restart."))
    busy = [item for item in ports if _port_in_use("127.0.0.1", item[0])]
    if busy and _service_runs():
        return [Problem(f"TCP port {', '.join(str(port) for port, _, _ in busy)} is in use: oeHoe also runs as a system "
                        "service on this Pi", "sudo systemctl disable --now oehoe-radio", then="then restart this plugin")]
    return [Problem(f"TCP port {port} ({what}) is in use by another program on this Pi", fix) for port, what, fix in busy]


SPI0_NATIVE_CS = (8, 7)  # CE0 and CE1: the pins of an entry without a GPIO


def spi0_chip_selects(dt_root: str = "/proc/device-tree") -> Optional[list[int]]:
    """The GPIOs of the chip selects of SPI0 (CS0, CS1, ...) in the device tree, or None when unknown.

    Each entry of cs-gpios is (phandle, gpio, flags), or a single 0 for the controller's
    own chip select (CE0 or CE1).
    """
    try:
        node = Path(dt_root, "aliases", "spi0").read_bytes().rstrip(b"\0").decode("ascii")
        raw = Path(dt_root + node, "cs-gpios").read_bytes()
    except (OSError, UnicodeDecodeError):
        return None
    if not raw or len(raw) % 4:
        return None
    cells = struct.unpack(f">{len(raw) // 4}I", raw)
    out: list[int] = []
    i = 0
    while i < len(cells):
        if cells[i] == 0:
            if len(out) >= len(SPI0_NATIVE_CS):
                return None
            out.append(SPI0_NATIVE_CS[len(out)])
            i += 1
        elif i + 2 < len(cells):
            out.append(cells[i + 1])
            i += 3
        else:
            return None  # an incomplete entry: unknown
    return out


def gps_notices(cfg: AddonConfig, paths: PluginPaths,
                cmdlines: tuple[Path, ...] = (Path("/boot/firmware/cmdline.txt"), Path("/boot/cmdline.txt"))) -> list[Problem]:
    """What the GPS of the board still needs from the Pi. These do not stop the radio."""
    from ..core.config import board_gps_source
    from .setup import without_serial_console

    gps = board_gps_source(cfg.board)
    if not cfg.gps or gps is None:
        return []
    setup = setup_command(cfg, paths)
    out: list[Problem] = []
    device = gps["device"]
    if not os.path.exists(device):
        out.append(Problem(f"the GPS of the board needs the UART: {device} does not exist", setup, then=THEN_REBOOT))
    elif not os.access(device, os.R_OK | os.W_OK):
        out.append(Problem(f"no access to {device} for this user (group dialout), so OpenHop cannot read the GPS",
                           setup, then=THEN_REBOOT))
    cmdline = next((p for p in cmdlines if p.exists()), None)
    if cmdline is not None:
        try:
            if without_serial_console(cmdline.read_text(encoding="utf-8"))[1]:
                out.append(Problem("the serial console of the Pi is on the UART of the GPS", setup, then=THEN_REBOOT))
        except OSError:
            pass
    return out


def settings_notices(cfg: AddonConfig) -> list[dict[str, str]]:
    """What oeHoe read in another way than the settings say (``AddonConfig.notes``), for the page. These do not stop
    the radio: an update must not, and a slip of the pen outside the radio settings must not either."""
    # The Settings tab writes the settings it has a field for and keeps the others as they are (tx or lbt of a channel,
    # dedup_window_s, rx_watchdog_s, api.listen, ...): those are put right in OpenHop's own editor for the settings.
    fix = ("Correct it on the Settings tab and save. What that tab has no field for is changed in OpenHop: Plugins, Config "
           "at oeHoe. Until then oeHoe goes on as it says here.")
    return [Problem(note, fix, "settings").as_dict() for note in cfg.notes]


def network_notices(cfg: AddonConfig) -> list[dict[str, str]]:
    """A modem that listens beyond this computer without a token: whoever reaches its port is OpenHop to oeHoe, gets
    what the channel receives and can transmit. oeHoe listens on 127.0.0.1 unless the settings say another address."""
    import ipaddress

    listen = str(cfg.listen or "")
    try:
        local = listen == "localhost" or ipaddress.ip_address(listen).is_loopback
    except ValueError:  # every address ("") or a name: not this computer only
        local = False
    names = [radio.id for radio in cfg.radios if not radio.token]
    if local or not names:
        return []
    who = f"The radio {names[0]} is" if len(names) == 1 else f"The radios {' and '.join(names)} are"
    fix = (f"oeHoe listens on {listen or 'every address'}, so any computer that reaches this one can connect as OpenHop: it "
           "gets what the channel receives and can transmit. Give each channel a token under More on the Settings tab and "
           "set the same token for its radio in OpenHop. With OpenHop on this computer, take \"listen\" out of the "
           "settings file instead: oeHoe then listens on 127.0.0.1 only.")
    return [Problem(f"{who} open to the network without a token", fix, "network").as_dict()]


def spi_notices(cfg: AddonConfig, paths: PluginPaths, limit_file: Optional[Path] = None) -> list[Problem]:
    """The SPI setting that oeHoe itself left on the Pi up to 0.17.5. It does not harm oeHoe, but it can harm others."""
    from .setup import POLLING_LIMIT

    try:
        if (limit_file or POLLING_LIMIT).read_text(encoding="ascii").strip() != "250":
            return []
    except OSError:  # another SPI driver, as on a Pi 5
        return []
    return [Problem("oeHoe set polling_limit_us to 250 up to version 0.17.5. oeHoe itself now reads around that, but the "
                    "software of another SPI device on this Pi can get wrong bytes. This needs no reboot.",
                    setup_command(cfg, paths), "spi")]


def radio_problems(cfg: AddonConfig) -> list[tuple[str, str]]:
    """What the backend of a board without an SX1302 says the Pi still lacks for its radios: (problem, fix) pairs."""
    from ..backends import backend_module

    check_board = getattr(backend_module(cfg.backend_type), "preflight_problems", None)
    return check_board(cfg.board) if callable(check_board) else []


def look_at_pi(cfg: AddonConfig, paths: PluginPaths) -> dict[str, Any]:
    """Whether everything of the one-time step is active now: the list for the page (``pi``), and as notices what is
    not active and what no other check says. A look that fails says nothing: the radio does not depend on it."""
    from ..core.config import board_gps_source
    from .pi_check import look

    sx1302 = cfg.backend_type == "sx1302"
    try:
        items = look(cfg.board, cfg.backend_type, board_gps_source(cfg.board) if cfg.gps else None,
                     setup_command(cfg, paths), None if sx1302 else [problem for problem, _ in radio_problems(cfg)])
    except Exception:
        log.exception("Could not look whether the settings of the Pi are active")
        return {"items": [], "notices": []}
    return {"items": [item.as_dict() for item in items],
            "notices": [Problem(f"{item.label}: {item.text}", item.fix, "pi", item.then).as_dict()
                        for item in items if not item.active and not item.told]}


def preflight(cfg: AddonConfig, paths: PluginPaths, pktfwd: Optional[str],
              dt_root: str = "/proc/device-tree") -> list[Problem]:
    """Everything the hardware needs from the Pi and that the plugin cannot do itself."""
    setup = setup_command(cfg, paths)
    problems = port_problems(cfg)
    if cfg.backend_type != "sx1302":
        return problems + [Problem(problem, fix.replace("{setup}", setup), "hardware", THEN_REBOOT if "{setup}" in fix else "")
                           for problem, fix in radio_problems(cfg)]
    spi = cfg.board.get("spi") or {}
    devices = [str(spi[k]) for k in ("sx1302", "sx1261") if spi.get(k)]
    temp = cfg.board.get("temperature_sensor") or {}
    if temp.get("i2c_bus"):
        devices.append(str(temp["i2c_bus"]))
    for dev in devices:
        if not os.path.exists(dev):
            problems.append(Problem(f"{dev} does not exist (SPI or I2C is off)", setup, then=THEN_REBOOT))
        elif not os.access(dev, os.R_OK | os.W_OK):
            problems.append(Problem(f"no access to {dev} for this user", setup, then=THEN_REBOOT))
    gpio = (cfg.board.get("gpio") or {}).get("sysfs_root", "/sys/class/gpio")
    if not os.access(os.path.join(str(gpio), "export"), os.W_OK):
        problems.append(Problem(f"no write access to {gpio}/export (group gpio)", setup, then=THEN_REBOOT))
    from .setup import side_radio_cs_gpio

    want_cs = side_radio_cs_gpio(cfg.board)
    if want_cs is not None:
        selects = spi0_chip_selects(dt_root)
        if selects is not None and (len(selects) < 2 or selects[1] != want_cs):
            now = f"GPIO{selects[1]}" if len(selects) >= 2 else "missing"
            problems.append(Problem(
                f"the chip select of the side radio ({spi.get('sx1261', '/dev/spidev0.1')}) is {now}; "
                f"this board needs GPIO{want_cs}",
                setup, then=THEN_REBOOT,
            ))
    if not pktfwd:
        problems.append(Problem("lora_pkt_fwd is not in this release", "Install the wheel for this platform (linux_aarch64)."))
    else:
        try:
            out = subprocess.run([pktfwd, "-h"], capture_output=True, text=True, timeout=10)
            text = (out.stdout or "") + (out.stderr or "")
            if "GLIBC" in text or "error while loading shared libraries" in text:
                problems.append(Problem(
                    f"lora_pkt_fwd does not run here: {text.strip().splitlines()[-1]}",
                    "This release needs a newer Raspberry Pi OS (glibc 2.34 or newer): install the latest 64-bit version.",
                ))
        except OSError as exc:
            problems.append(Problem(f"lora_pkt_fwd does not run here: {exc}", "Install the wheel for this platform."))
        except subprocess.TimeoutExpired:
            problems.append(Problem("lora_pkt_fwd -h did not return", "Report this, with the log."))
    return problems


# ---------------------------------------------------------------------------
# OpenHop's configuration (radios and sensors)
# ---------------------------------------------------------------------------


def restart_openhop() -> str:
    """Ask systemd to restart OpenHop in 2 s, through OpenHop's own sudo rule."""
    try:
        out = subprocess.run(RESTART_OPENHOP, capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"failed: {exc}"
    if out.returncode != 0:
        return f"failed: {(out.stderr or out.stdout).strip() or out.returncode}"
    return RESTART_REQUESTED


# In the backup directory. OpenHop's own radios were put back from the backup named here: not again at the next
# start, so what the user sets in OpenHop afterwards stays. Gone as soon as oeHoe manages the radios again.
RESTORED_FILE = "restored.json"
# In the backup directory. OpenHop's configuration changed, but the restart that loads it failed: asked again
# at the next start. Until then OpenHop runs on with its old radios, and saves them over the new ones as soon
# as the user saves anything there.
RESTART_DUE_FILE = "restart-due"
RESTART_BY_HAND = "sudo systemctl restart openhop-repeater"
# While that restart is due, oeHoe looks this often whether OpenHop was restarted outside it (by hand).
RESTART_CHECK_S = 30.0
# ``openhop.restart`` in runtime.json: asked by oeHoe; seen that it happened outside oeHoe; or "failed: ...".
RESTART_REQUESTED = "requested"
RESTART_SEEN = "restarted"


def _monotonic() -> float:
    """The clock that systemd's "...Monotonic" times are on: seconds since this boot of the Pi."""
    return time.clock_gettime(time.CLOCK_MONOTONIC)


def _boot_id() -> str:
    """Which boot of the Pi this is ("" when Linux does not say)."""
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    except OSError:
        return ""


def openhop_active_since() -> Optional[float]:
    """When OpenHop's service last started, on the clock of ``_monotonic`` [s]. None when systemd does not say."""
    try:
        out = subprocess.run(["systemctl", "show", "openhop-repeater", "--property=ActiveEnterTimestampMonotonic", "--value"],
                             capture_output=True, text=True, timeout=10)
        micros = int(out.stdout.strip())
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None
    return micros / 1e6 if micros > 0 else None


def restart_failed(info: Optional[dict[str, Any]]) -> bool:
    """Whether the restart of OpenHop that loads its configuration failed, by what ``manage_openhop`` reports."""
    return str((info or {}).get("restart") or "").startswith("failed")


def restart_due(paths: PluginPaths, active_since=openhop_active_since) -> bool:
    """Whether OpenHop still has to restart to load its configuration: a restart failed, and OpenHop did not start
    since then (by hand, or with a reboot of the Pi). When that cannot be told, it is still due."""
    due = paths.backups / RESTART_DUE_FILE
    try:
        text = due.read_text(encoding="utf-8")
    except FileNotFoundError:
        return False
    except (OSError, ValueError):  # not readable, or no text at all (a power cut while it was written): still due
        return True
    try:
        mark = json.loads(text)
    except ValueError:
        mark = None
    if not isinstance(mark, dict):
        return True
    boot, now = mark.get("boot_id"), _boot_id()
    if boot and now and boot != now:
        started = True  # the Pi rebooted since then, and OpenHop with it
    else:
        at, since = mark.get("monotonic"), active_since()
        started = isinstance(at, (int, float)) and since is not None and since > at
    if started:
        try:
            due.unlink(missing_ok=True)
        except OSError as exc:
            log.warning("cannot remove %s: %s", due, exc)
    return not started


def _write_note(path: Path, note: dict[str, Any]) -> None:
    """Write a small note of the plugin (JSON) whole or not at all: through a temporary file beside it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".note-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(note) + "\n")
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _ask_restart(info: dict[str, Any], paths: PluginPaths, restart) -> None:
    """Ask for the restart of OpenHop that loads its configuration, and keep whether it is still due."""
    before = _monotonic()  # OpenHop's configuration is as it must be by now: a start after this moment has read it
    answer = restart()
    info["restart"] = answer
    due = paths.backups / RESTART_DUE_FILE
    try:
        if restart_failed(info):
            log.error("OpenHop could not be restarted (%s): it runs on with its old radio settings. "
                      "Restart it on the command line of the Pi: %s", answer, RESTART_BY_HAND)
            _write_note(due, {"at": _utc_now(), "boot_id": _boot_id(), "monotonic": before})
        else:
            due.unlink(missing_ok=True)
    except OSError as exc:
        log.warning("cannot keep whether OpenHop still needs its restart (%s): %s", due, exc)


async def _watch_restart(info: dict[str, Any], paths: PluginPaths, active_since, changed=None) -> bool:
    """One look whether the restart that failed has happened outside oeHoe by now; True when it has."""
    if await asyncio.to_thread(restart_due, paths, active_since):
        return False
    info["restart"] = RESTART_SEEN
    log.info("OpenHop was restarted outside oeHoe: it runs with its new radio settings now")
    if changed is not None:
        changed()
    return True


def manage_openhop(cfg: AddonConfig, mode: str, paths: PluginPaths, openhop_config: Path = OPENHOP_CONFIG,
                   restart=restart_openhop, active_since=openhop_active_since) -> dict[str, Any]:
    """Write (``auto``) or restore (``restore``) oeHoe's part of OpenHop's configuration."""
    from ..core import openhop_config as oc

    info: dict[str, Any] = {"config": mode, "path": str(openhop_config)}
    if mode == "off":
        return info
    block = openhop_radios_block(cfg)
    due = restart_due(paths, active_since)
    marker = paths.backups / RESTORED_FILE
    if mode == "restore":
        api = openhop_sensor_endpoint(cfg)
        try:
            first = oc.first_backup(paths.backups)
            if first is None:
                info["error"] = "no backup from before the plugin"
                return info
            # OpenHop's radio from before oeHoe can be oeHoe's own modem (the choice in OpenHop's setup wizard).
            info["own_modem"] = oc.backup_points_at_oehoe(first, block)
            try:
                done = json.loads(marker.read_text(encoding="utf-8")).get("backup") == first.name
            except (OSError, ValueError, AttributeError):
                done = False
            if done:  # put back at an earlier start: what the user set in OpenHop since then stays
                info.update(restored_from=str(first), changed=False)
                if due:
                    _ask_restart(info, paths, restart)
                return info
            saved = oc.restore_managed_keys(first, openhop_config, paths.backups,
                                            sensor_endpoints={oc.endpoint_key(api["host"], api["port"])} - {None})
            _write_note(marker, {"backup": first.name, "at": _utc_now()})
        except (OSError, ValueError) as exc:  # reported on the page, as for "auto"
            info["error"] = f"{type(exc).__name__}: {exc}"
            return info
        info.update(restored_from=str(first), changed=saved is not None)
        if saved is not None or due:
            _ask_restart(info, paths, restart)
        return info
    told: dict[str, Any] = {}
    try:
        _, saved = oc.apply(block, openhop_config, paths.backups, info=told)
        marker.unlink(missing_ok=True)  # managed by oeHoe again: a later restore puts the radios back again
    except (OSError, ValueError) as exc:
        info["error"] = f"{type(exc).__name__}: {exc}"
        return info
    info["changed"] = saved is not None
    info["fabric"] = told.get("fabric")  # how OpenHop sends with two radios, for the page
    if saved is not None:
        info["backup"] = str(saved)
    if saved is not None or due:
        _ask_restart(info, paths, restart)
    return info


# ---------------------------------------------------------------------------
# runtime.json
# ---------------------------------------------------------------------------


def write_runtime(paths: PluginPaths, doc: dict[str, Any]) -> None:
    doc = dict(doc, updated=_dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"), version=__version__)
    # Compact: the file is rewritten every few seconds on the SD card, and only programs read it (about a
    # fifth smaller than with indentation).
    text = json.dumps(doc, separators=(",", ":"), default=str)
    tmp = None
    try:
        paths.data.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".runtime-", dir=str(paths.data))
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, paths.runtime_file)
    except OSError as exc:
        if tmp is not None:  # a failed write leaves no temporary file behind
            try:
                os.unlink(tmp)
            except OSError:
                pass
        log.warning("runtime.json cannot be written: %s", exc)


def _utc_now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")


class BoardRequests:
    """Changes of the settings of the board on the plugin page. The page cannot reach the plugin itself: it writes
    the change into config.json (``board_request``: ``{"id": ..., "group": ..., "values": {...}}``) without a
    restart, and reads the outcome in runtime.json (``board_request``, with the same id). The plugin looks at
    config.json every second and hands a request with a new id to the board extension, once.

    A request that is already there when the plugin starts is not carried out: it may be old. When it is not the
    last request handled (kept in ``board_request.json``), the page reads that it was not applied."""

    def __init__(self, paths: PluginPaths, apply, clock_utc=_utc_now) -> None:
        self.paths = paths
        self._apply = apply
        self._utc = clock_utc
        self._seen: Optional[tuple[int, ...]] = None  # (inode, mtime in ns, size) of config.json at the last look
        self.last: Optional[dict[str, Any]] = self._load()

    @property
    def file(self) -> Path:
        return self.paths.data / "board_request.json"

    def _load(self) -> Optional[dict[str, Any]]:
        try:
            data = json.loads(self.file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) and isinstance(data.get("id"), str) else None

    def _keep(self) -> None:
        tmp = None
        try:
            fd, tmp = tempfile.mkstemp(prefix=".board-request-", dir=str(self.paths.data))
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(self.last, fh, separators=(",", ":"), default=str)
            os.replace(tmp, self.file)
        except OSError as exc:
            if tmp is not None:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
            log.warning("board_request.json cannot be written: %s", exc)

    def _stat(self) -> Optional[tuple[int, ...]]:
        try:
            st = self.paths.config_file.stat()
        except OSError:
            return None
        return st.st_ino, st.st_mtime_ns, st.st_size  # OpenHop puts a new file in its place

    def _request(self) -> Optional[dict[str, Any]]:
        """The request in config.json, or None (also for one without a good id)."""
        try:
            data = json.loads(self.paths.config_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        request = data.get(REQUEST_KEY) if isinstance(data, dict) else None
        if not isinstance(request, dict) or not isinstance(request.get("id"), str):
            return None
        return request if REQUEST_ID_RE.match(request["id"]) else None

    def start(self) -> None:
        """At the start of the plugin: the request in config.json is not carried out now."""
        self._seen = self._stat()
        request = self._request()
        if request is not None and (self.last is None or self.last.get("id") != request["id"]):
            self.last = {"id": request["id"], "group": str(request.get("group"))[:20], "state": "not_applied",
                         "lines": [{"text": "Not applied: oeHoe was not running when this change came. Change it "
                                            "again.", "tone": "bad"}], "finished_utc": self._utc()}
            self._keep()

    async def poll(self, busy=None) -> bool:
        """One look at config.json: True when a new request was carried out. ``busy`` is called once it starts."""
        seen = self._stat()
        if seen == self._seen:
            return False
        self._seen = seen
        request = self._request()
        if request is None or (self.last is not None and self.last.get("id") == request["id"]):
            return False
        self.last = {"id": request["id"], "group": str(request.get("group"))[:20], "state": "busy", "lines": [],
                     "started_utc": self._utc()}
        if busy is not None:
            busy()
        try:
            result = await self._apply(request.get("group"), request.get("values"))
        except Exception as exc:  # the page must not wait for ever
            log.exception("A change of the settings of the board failed")
            result = {"state": "failed", "lines": [{"text": f"oeHoe could not change it: {type(exc).__name__}.",
                                                    "tone": "bad"}]}
        self.last = dict(self.last, state=result.get("state"), lines=list(result.get("lines") or []),
                         finished_utc=self._utc())
        self._keep()
        return True


def board_tx_powers(board: dict[str, Any]) -> list[int]:
    """The TX powers (dBm) the hardware of a board can set: for an SX1302 board its TX gain table,
    for another backend what that backend says."""
    backend = str(board.get("backend") or "sx1302")
    if backend == "sx1302":
        from ..backends.sx1302.hal_config import board_tx_gain_lut

        return sorted({e["rf_power"] for e in board_tx_gain_lut(board)})
    from ..backends import backend_module

    powers = getattr(backend_module(backend), "tx_powers_dbm", None)
    return sorted(set(powers(board))) if callable(powers) else []


def board_side_radio(board: dict[str, Any], default: Optional[str] = None) -> Optional[str]:
    """The side radio of an SX1302 board (its chip), or None: absent, or a board with receivers of its own."""
    if board.get("receivers") is not None:
        return None
    side = board.get("sx1261") if isinstance(board.get("sx1261"), dict) else {}
    return side.get("chip", default) if side.get("present", True) else None


def receiver_caps(boards: Optional[list[dict[str, Any]]] = None) -> dict[str, Any]:
    """What each receiver can receive: the SX1302 receivers, plus the receivers of the other boards
    as their backend gives them. And what a channel of any board takes (every_channel): the page shows both next
    to the fields of OpenHop's radio screen, so they are the limits oeHoe itself checks with."""
    from ..backends import backend_module
    from ..backends.base import CODING_RATE_RANGE, PREAMBLE_RANGE
    from ..backends.sx1302.hal_config import receiver_capabilities
    from ..core.config import load_board

    caps = receiver_capabilities()
    caps["every_channel"] = {"coding_rate": list(CODING_RATE_RANGE), "preamble": list(PREAMBLE_RANGE)}
    for entry in boards if boards is not None else available_boards():
        try:
            board = load_board(entry["id"])
        except Exception:  # pragma: no cover - a broken profile must not stop the page
            continue
        backend = str(board.get("backend") or "sx1302")
        own = getattr(backend_module(backend), "receiver_capabilities", None) if backend != "sx1302" else None
        if callable(own):
            caps["receivers"].update((own(board) or {}).get("receivers") or {})
    return caps


def available_boards() -> list[dict[str, Any]]:
    """The board profiles: the regions and frequencies their hardware is built for, and the TX powers it can send."""
    from ..core.config import board_allows_custom, board_gps_source, board_regions, load_board

    out = []
    try:
        names = sorted(p.name[:-5] for p in resources.files("oehoe.boards").iterdir() if p.name.endswith(".yaml"))
    except (ModuleNotFoundError, FileNotFoundError):
        return []
    for name in names:
        try:
            board = load_board(name)
        except Exception:  # pragma: no cover - a broken profile must not stop the page
            continue
        allowed = board_regions(board)
        powers = board_tx_powers(board)
        out.append({"id": name, "name": board.get("name", name), "regions": allowed,
                    "custom_region": board_allows_custom(board),  # CUSTOM in the list of regions
                    "backend": str(board.get("backend") or "sx1302"),
                    "side_radio": board_side_radio(board, "SX1261"),
                    "default_region": board.get("default_region") or (allowed[0] if allowed else None),
                    "frequency_range_hz": board.get("frequency_range_hz"),
                    "gps": board_gps_source(board) is not None,
                    "slots": board_slots(board),  # the channels the page lists
                    "first_receiver": first_receiver(board),  # used first: the others only for a second channel
                    # The only limit on the TX power is the hardware (the TX gain table)
                    "tx_powers_dbm": powers,
                    # a board without any TX power only receives ("Receive only" stays on)
                    "receive_only": not powers,
                    "tx_power_note": board.get("tx_power_note")})
    return out


def available_regions() -> list[dict[str, Any]]:
    from ..core import regions

    return regions.list_region_summaries()


def board_info(cfg: AddonConfig) -> dict[str, Any]:
    """What the board offers, for the settings on the plugin page."""
    board = cfg.board
    return {
        "id": cfg.board_id,
        "name": board.get("name", cfg.board_id),
        "backend": str(board.get("backend") or "sx1302"),
        "concentrator": board.get("concentrator"),
        "side_radio": board_side_radio(board),
        # a board without any TX power only receives; a note on its TX power (for example "at the SMA")
        "receive_only": not board_tx_powers(board),
        "tx_power_note": board.get("tx_power_note"),
        "receivers": board_receivers(board),
        "slots": board_slots(board),
        "first_receiver": first_receiver(board),  # the page falls back on this when the list of boards lacks it
        "sensors": [{"id": s.id, "type": s.type, "label": s.label} for s in cfg.board_sensors],
        "gps": (board.get("gps") or {}).get("type") if isinstance(board.get("gps"), dict) else None,
    }


def hardware_document(snapshot: dict[str, Any]) -> dict[str, Any]:
    """lora_pkt_fwd and the link to it: what OpenHop cannot show. For another backend: the state of
    each of its radios, as that backend reports it (``radios`` in its status), and what its transmitter
    does between its packets (``idle``): the page names a radio that does not run with it."""
    backend = snapshot.get("backend_status") or {}
    if isinstance(backend.get("radios"), list):  # a backend with radios of its own, without lora_pkt_fwd
        return {
            "backend": backend.get("backend") or snapshot.get("backend"),
            "radios": backend["radios"],
            "idle": backend.get("idle") if isinstance(backend.get("idle"), dict) else None,
            "rx_unmatched": snapshot.get("rx_unmatched"),
            "rx_sf_mismatch": snapshot.get("rx_sf_mismatch"),
        }
    pktfwd = backend.get("pktfwd") or {}
    side = backend.get("side_radio")
    return {
        "backend": backend.get("backend"),
        "pktfwd_running": pktfwd.get("running"),
        "pktfwd_pid": pktfwd.get("pid"),
        "pktfwd_uptime_s": pktfwd.get("uptime_s"),
        "restarts_last_hour": pktfwd.get("restarts_last_hour"),
        "restart_total": pktfwd.get("restart_total"),
        "last_restart_reason": pktfwd.get("last_restart_reason"),
        "last_restart_why": pktfwd.get("last_restart_why"),
        "last_fault_why": pktfwd.get("last_fault_why"),
        "restart_limit_per_hour": pktfwd.get("restart_limit_per_hour"),
        "restart_wait_s": pktfwd.get("restart_wait_s"),
        "last_exit_code": pktfwd.get("last_exit_code"),
        "link_up": backend.get("link_up", backend.get("connected")),
        "last_pull_data_age_s": backend.get("last_pull_data_age_s"),
        "rf_center_hz": backend.get("rf_center_hz"),
        "radio_b_silent_s": pktfwd.get("radio_b_silent_s"),
        "overlay_id": pktfwd.get("overlay_id"),
        # the last diagnosis lines of radio B (channel G) and of the SX1261 (channel E), about every 10 s
        "radio_b": parse_diag(pktfwd.get("radio_b_diag")),
        "sx1261": parse_diag(pktfwd.get("sx1261_diag")),
        # what the side radio does (Sx1302Backend.side_radio_status); its last jumps are for tests only
        "side_radio": {k: v for k, v in side.items() if k != "last_jumps"} if isinstance(side, dict) else None,
        "late_tx_acks": backend.get("late_tx_acks"),
        "rx_unmatched": snapshot.get("rx_unmatched"),
        "rx_sf_mismatch": snapshot.get("rx_sf_mismatch"),
    }


def _modem_host(cfg: AddonConfig) -> str:
    """The host OpenHop on this Pi uses for the modems (any address when they listen on all)."""
    return "127.0.0.1" if cfg.listen in ("", "0.0.0.0", "::") else cfg.listen


_SIDE_RADIO_NAMES = {"sx1261": "the SX1261", "radio_b": "radio B"}  # the side radio that can go deaf


def rf_center_notices(status: dict[str, Any]) -> list[dict[str, str]]:
    """A notice for the page when the RF centre of the SX1302 is closer than ``LO_MIN_DISTANCE_HZ`` to
    channel E or G, with the frequencies OpenHop set. The oscillators of the SX1250's sit on the RF
    centre; that close to the side radio they make it deaf within minutes (``compute_center_hz``)."""
    from ..backends.sx1302.hal_config import LO_MIN_DISTANCE_HZ

    center = (status.get("hardware") or {}).get("rf_center_hz")
    if not center:
        return []
    out = []
    for m in status.get("modems") or []:
        f = m.get("frequency_hz")
        if m.get("receiver") not in ("sx1261", "radio_b") or not f:
            continue
        distance = abs(int(f) - int(center))
        if distance < LO_MIN_DISTANCE_HZ:
            out.append(Problem(
                f"RF centre {int(center) / 1e6:.3f} MHz is {distance / 1000:.0f} kHz from channel {m.get('channel')} "
                f"({int(f) / 1e6:.3f} MHz); under {LO_MIN_DISTANCE_HZ // 1000} kHz "
                f"{_SIDE_RADIO_NAMES.get(m.get('receiver'))} can go deaf.",
                "Set the RF centre to automatic, or move channel E, G or A-D/F.", "rf").as_dict())
    return out


def channel_g_notices(status: dict[str, Any]) -> list[dict[str, str]]:
    """A notice for the page when channel G should run but radio B gives no RADIOB-DIAG line
    (``radio_b_diag_timeout_s`` in the manager of lora_pkt_fwd): then channel G receives nothing."""
    silent = (status.get("hardware") or {}).get("radio_b_silent_s")
    if silent is None:
        return []
    return [Problem(
        f"Channel G receives nothing: no status from radio B for {silent:.0f} s.",
        "Install the latest oeHoe (an old lora_pkt_fwd has no channel G); otherwise the log shows why.",
        "radio_b").as_dict()]


def _rounded(value: Any, decimals: int) -> Optional[float]:
    """A measured value for the page, rounded; ``None`` stays ``None``."""
    return None if value is None else round(float(value), decimals)


def _refused_for_token(conn: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Connections that oeHoe refused for the token of this modem, for the page: how many since OpenHop last connected,
    whether the last came without a token ("no token") or with another one ("wrong token"), and how long ago. Without
    OpenHop connected that is why it is not connected, for as long as OpenHop keeps trying; with OpenHop connected it is
    something else that tries. None when there is nothing to say (any more)."""
    why, age = conn.get("unauthorized_why"), conn.get("unauthorized_age_s")
    if not why or age is None:
        return None
    shown = UNAUTHORIZED_SHOWN_CONNECTED_S if conn.get("connected") else UNAUTHORIZED_SHOWN_S
    if age > shown:
        return None
    return {"count": conn.get("unauthorized_run", 0), "why": why, "age_s": int(age)}


def traffic_document(traffic: dict[str, Any], cfg: AddonConfig) -> dict[str, Any]:
    """What went over the channel of each modem in the last hours and days, for the charts of the page
    (oehoe/core/traffic.py), by the name of the modem instead of the channel on the board."""
    periods = []
    for period in traffic["periods"]:
        of, rest = period["channels"], {key: value for key, value in period.items() if key != "channels"}
        periods.append(dict(rest, modems={radio.id: of[radio.channels[0]] for radio in cfg.radios
                                          if radio.channels and radio.channels[0] in of}))
    return {"periods": periods}


def recent_document(snapshot: dict[str, Any], cfg: AddonConfig) -> Optional[dict[str, Any]]:
    """The last frames and transmissions for the live strip of the page (oehoe/core/recent.py), with for each the place
    of its modem in ``modems`` instead of its channel on the board: the page knows the modems. What came in on a channel
    without a modem is left out. ``period_s`` is how often oeHoe writes this document: the page reads it right after.
    None when the core gives none."""
    recent = snapshot.get("recent")
    if not recent:
        return None
    place: dict[str, int] = {}
    for i, radio in enumerate(cfg.radios):
        for cid in radio.channels:
            place.setdefault(cid, i)
    fields = list(recent["fields"])
    at = fields.index("channel")
    fields[at] = "modem"
    entries = [entry[:at] + [place[entry[at]]] + entry[at + 1:] for entry in recent["entries"] if entry[at] in place]
    # the noise floors in the same way
    names = list(recent.get("noise_fields") or [])
    noise = []
    if "channel" in names:
        col = names.index("channel")
        names[col] = "modem"
        noise = [value[:col] + [place[value[col]]] + value[col + 1:] for value in recent.get("noise") or [] if value[col] in place]
    return dict(recent, fields=fields, entries=entries, noise_fields=names, noise=noise, period_s=STATUS_INTERVAL_S)


def status_document(snapshot: dict[str, Any], cfg: AddonConfig) -> dict[str, Any]:
    """The part of the addon's snapshot that the plugin page shows."""
    modems = []
    for radio in cfg.radios:
        cid = radio.primary_channel
        ch = (snapshot.get("channels") or {}).get(cid) or {}
        conn = (snapshot.get("radios") or {}).get(radio.id) or {}
        rx, tx = ch.get("rx") or {}, ch.get("tx") or {}
        modems.append({
            "id": radio.id,
            "channel": radio.label,
            "port": radio.port,
            # Where OpenHop reaches this modem (modem_tcp host and port)
            "address": f"{_modem_host(cfg)}:{radio.port}",
            "receiver": ch.get("rx_path"),
            "connected": bool(conn.get("connected")),
            "frequency_hz": ch.get("frequency_hz"),
            "bandwidth_hz": ch.get("bandwidth_hz"),
            "spreading_factor": ch.get("spreading_factor"),
            "coding_rate": ch.get("coding_rate"),
            "tx_power_dbm": ch.get("tx_power_dbm"),
            "rx": rx.get("delivered", 0),
            "crc_errors": rx.get("crc_errors", 0),
            # the RSSI to 0.1 dB, as OpenHop gets it (api/http.py); the SNR to 0.01 dB, so that its step of
            # 0.25 dB on an SX126x stays visible
            "last_rssi_dbm": _rounded(rx.get("last_rssi"), 1),
            "last_snr_db": _rounded(rx.get("last_snr"), 2),
            # how long this receiver heard nothing at all while another one did; None when that is not so
            "silent_s": None if ch.get("rx_silent_s") is None else round(ch["rx_silent_s"]),
            "tx": tx.get("sent", 0),
            "tx_refused": conn.get("tx_refused", 0),
            # Whether packets go out on this channel, and why not while transmitting is on: settings that the board
            # receives but cannot send. The channel receives then, and the packets of OpenHop are refused.
            "transmits": ch.get("transmits", True) is not False,
            "tx_problem": ch.get("tx_problem") or None,
            "cad_requests": tx.get("cad_requests", 0),
            "cad_busy": tx.get("cad_busy", 0),
            "noise_floor_dbm": ch.get("noise_floor_dbm"),
            "preamble_length": ch.get("preamble_length"),
            "sync_word": ch.get("sync_word"),
            "rx_boost": ch.get("rx_boost"),
            "cad_enabled": ch.get("cad_enabled"),
            "energy_threshold_dbm": ch.get("energy_threshold_dbm"),
            "change_waiting": bool(conn.get("change_waiting")),
            "unauthorized": _refused_for_token(conn),
            # A setting from OpenHop this hardware cannot do; OpenHop keeps retrying it
            "refused": ({"request": conn.get("last_config_request") or None, "reason": conn.get("last_config_error"),
                         "reasons": list(conn.get("last_config_problems") or [conn.get("last_config_error")]),
                         "count": conn.get("config_rejected", 0)} if conn.get("last_config_error") else None),
            "rx_detail": {k: v for k, v in rx.items() if k != "last_rx_at"},
            "tx_detail": dict(tx),
        })
    return {
        "state": "running",
        "receive_only": cfg.receive_only,
        "gps": cfg.gps,
        "frame_log": snapshot.get("frame_log") or {"enabled": False},
        "region": snapshot.get("region"),
        "board": snapshot.get("board"),
        "uptime_s": snapshot.get("uptime_s"),
        "temperature_c": snapshot.get("temperature_c"),
        "modems": modems,
        "hardware": hardware_document(snapshot),
        # what the frames say of the nodes that sent them, per receiver (oehoe/core/nodes.py)
        "nodes": snapshot.get("nodes") or {},
        # the last frames and transmissions with their moment, for the live strip (oehoe/core/recent.py)
        "recent": recent_document(snapshot, cfg),
        "sensors": snapshot.get("sensors") or [],
        "events": snapshot.get("events") or [],  # the core chooses them: the last lines and the last warnings and errors
        "change_failed": snapshot.get("change_failed"),  # a change from OpenHop that is still tried again
        "hw_events": snapshot.get("hw_events") or {},
    }


# ---------------------------------------------------------------------------
# Running
# ---------------------------------------------------------------------------


def _stop_event() -> asyncio.Event:
    """Set on SIGTERM (the plugin manager stops the process group) or SIGINT."""
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):  # pragma: no cover
            pass
    return stop


async def _idle(paths: PluginPaths, doc: dict[str, Any], stop: asyncio.Event,
                active_since=openhop_active_since) -> int:
    """Report a problem and wait for the plugin manager to stop or restart us."""
    write_runtime(paths, doc)
    # "restored" is what the user asked for: no error
    log.log(logging.WARNING if doc.get("state") == "restored" else logging.ERROR,
            "%s: %s", doc.get("state"), ". ".join(filter(None, [doc.get("error"), doc.get("hint")])) or doc.get("problems"))
    openhop = doc.get("openhop")
    while restart_failed(openhop):  # the page asks for a restart of OpenHop by hand: say so when it happened
        try:
            await wait_for(stop.wait(), RESTART_CHECK_S)
            return 0
        except asyncio.TimeoutError:
            await _watch_restart(openhop, paths, active_since, lambda: write_runtime(paths, doc))
    await stop.wait()
    return 0


async def run_plugin(paths: PluginPaths, *, openhop_config: Path = OPENHOP_CONFIG, backend=None,
                     restart=restart_openhop, check=True, stop: Optional[asyncio.Event] = None,
                     active_since=openhop_active_since) -> int:
    from ..app import Addon

    stop = stop or _stop_event()
    remove_leftovers(paths.data.parent)
    # max_active_modems: the page takes the limit on active modems from here (one place to change);
    # receiver_caps: bandwidths and spreading factors per receiver, from the backend that checks them.
    boards = available_boards()
    common = {"board_id": None, "boards": boards, "regions": available_regions(),
              "max_active_modems": MAX_ACTIVE_MODEMS, "receiver_caps": receiver_caps(boards),
              "plugin_command": paths.command}
    pktfwd = bundled_pktfwd()
    common["setting_limits"] = setting_limits()  # what parse_config allows: the page checks the same before it saves
    try:
        settings = load_settings(paths)
        data, plugin = to_oehoe_config(settings, paths, pktfwd)
        cfg = parse_config(data)
    except Exception as exc:  # also what no check foresaw: said on the page, never a plugin that keeps stopping
        return await _idle(paths, dict(common, state="config_error", **settings_problem(exc)), stop)
    common.update(board_id=cfg.board_id, board=cfg.board.get("name", cfg.board_id), board_info=board_info(cfg),
                  notices=settings_notices(cfg) + network_notices(cfg)
                  + ([p.as_dict() for p in gps_notices(cfg, paths)] if check else []))
    mode = str(plugin.get("openhop_config", "auto"))
    if mode == "restore":
        info = manage_openhop(cfg, mode, paths, openhop_config, restart, active_since)
        if "error" in info:
            return await _idle(paths, dict(common, state="restore_failed", openhop=info,
                                           error="OpenHop's radio settings were not restored; the hardware is not used"),
                               stop)
        text, hint = "OpenHop got its radio settings back; the hardware is not used", None
        if info.get("own_modem"):
            text = ("OpenHop got its radio settings from before oeHoe back, and its radio then was the TCP modem of "
                    "oeHoe itself: OpenHop has no working radio now")
            hint = ("That was the choice in OpenHop's setup wizard. Choose another radio in OpenHop (Configuration, "
                    "Radio Hardware), or set \"Radios in OpenHop\" under Settings to \"Managed by oeHoe\" again.")
        doc = dict(common, state="restored", openhop=info, error=text)
        if hint:
            doc["hint"] = hint  # what to do about it, under the error on the page
        return await _idle(paths, doc, stop, active_since)
    on_pi = look_at_pi(cfg, paths) if check else {"items": [], "notices": []}
    common["pi"] = on_pi["items"]
    if check:
        problems = preflight(cfg, paths, cfg.backend_options.get("pktfwd_binary"))
        if problems:
            return await _idle(paths, dict(common, state="setup_needed", problems=[p.as_dict() for p in problems]), stop)
    try:
        addon = Addon(cfg, backend)
    except ConfigError as exc:  # an unknown backend, or a board extension that does not fit
        return await _idle(paths, dict(common, state="config_error", error=str(exc)), stop)
    openhop = manage_openhop(cfg, mode, paths, openhop_config, restart, active_since)
    write_runtime(paths, dict(common, state="starting", openhop=openhop))
    try:
        await addon.start()
    except ConfigError as exc:  # the channel plan does not fit the hardware: the settings must change
        try:
            await addon.stop()
        except Exception:  # pragma: no cover
            pass
        return await _idle(paths, dict(common, state="config_error", error=str(exc), openhop=openhop), stop, active_since)
    except Exception as exc:
        log.exception("oeHoe could not start")
        # An error that was written for the user (for_user) goes to the page as it is, another one with its kind.
        error = str(exc) if getattr(exc, "for_user", False) else f"{type(exc).__name__}: {exc}"
        write_runtime(paths, dict(common, state="start_failed", error=error, openhop=openhop))
        try:
            await addon.stop()
        except Exception:  # pragma: no cover
            pass
        try:  # then exit: the plugin manager starts us again
            await wait_for(stop.wait(), START_RETRY_S)
            return 0
        except asyncio.TimeoutError:
            return 1

    requests = BoardRequests(paths, addon.apply_board_settings)
    requests.start()
    downloads = FrameLogDownloads(paths.config_file, Path(cfg.frame_log.path), paths.page_folder)
    downloads.start()
    charts = ChartFile(paths.page_folder, lambda: traffic_document(addon.traffic.as_dict(), cfg))
    wake = asyncio.Event()  # write runtime.json now (a change of the settings of the board started or ended)

    def write_state() -> None:
        doc = status_document(addon.snapshot(), cfg)
        # Notices that do not stop the radio: the GPS of the board (at start); the SPI setting, the RF centre
        # and channel G (now: setup puts the SPI setting right without a restart of oeHoe).
        spi = [p.as_dict() for p in spi_notices(cfg, paths)] if check else []
        doc["notices"] = (list(common.get("notices") or []) + spi + on_pi["notices"] + rf_center_notices(doc)
                          + channel_g_notices(doc))
        # The tab of the board on the page, when its profile has an extension (measured values, charts).
        doc["board_page"] = addon.board_page()
        # Its measured values with plain keys, for tools that read runtime.json.
        values = addon.board_values()
        if values is not None:
            doc["board_values"] = values
        # The spectrum that a radio of a board without a tab of its own measures, for the chart on the tab Radios.
        spectrum = addon.spectrum_page()
        if spectrum is not None:
            doc["spectrum"] = spectrum
        if requests.last is not None:
            doc[REQUEST_KEY] = requests.last
        download = downloads.status()
        if download is not None:
            doc[DOWNLOAD_KEY] = download
        doc["traffic"] = charts.status()
        write_runtime(paths, dict(common, **doc, openhop=openhop))

    failed: set[str] = set()  # each kind of failure of the report once in the log

    async def report() -> None:
        while True:
            wake.clear()
            try:
                write_state()
            except Exception as exc:  # may never stop: the page would stand still while the radios work
                kind = f"{type(exc).__name__}: {exc}"
                if kind not in failed:
                    failed.add(kind)
                    log.exception("The state for the page could not be made; oeHoe goes on and tries again every %g s",
                                  STATUS_INTERVAL_S)
            try:
                await wait_for(wake.wait(), STATUS_INTERVAL_S)
            except asyncio.TimeoutError:
                pass

    async def watch() -> None:
        while True:
            await asyncio.sleep(REQUEST_POLL_S)
            try:
                if await requests.poll(wake.set):
                    wake.set()
            except Exception:  # may never stop: the next change is picked up again
                log.exception("A change of the settings of the board failed")
            try:
                await downloads.poll(wake.set)
            except Exception:
                log.exception("Looking for a download of the frame log failed")

    async def watch_pi() -> None:
        # The settings of the one-time step: another program or an update can take them away while oeHoe runs, and
        # the command that puts them back needs no restart of oeHoe.
        said = None
        while check:
            now = [notice["problem"] for notice in on_pi["notices"]]
            if now != said and (now or said):
                log.log(logging.WARNING if now else logging.INFO, "The settings of the Pi: %s",
                        "; ".join(now) or "everything is active again")
            said = now
            await asyncio.sleep(PI_LOOK_S)
            on_pi.update(await asyncio.to_thread(look_at_pi, cfg, paths))
            common["pi"] = on_pi["items"]

    async def watch_restart() -> None:
        # The page asks for a restart of OpenHop by hand: take that away as soon as it happened.
        while restart_failed(openhop):
            await asyncio.sleep(RESTART_CHECK_S)
            try:
                await _watch_restart(openhop, paths, active_since, wake.set)
            except Exception:  # a look that fails is done again
                log.exception("Looking whether OpenHop restarted failed")

    reporter = asyncio.create_task(report())
    watcher = asyncio.create_task(watch())
    restart_watcher = asyncio.create_task(watch_restart())
    pi_watcher = asyncio.create_task(watch_pi())
    try:
        await stop.wait()
    finally:
        reporter.cancel()
        watcher.cancel()
        restart_watcher.cancel()
        pi_watcher.cancel()
        log.info("oeHoe stopping")
        try:
            await addon.stop()
        finally:  # after the radios: OpenHop gives the plugin five seconds
            await downloads.stop()
            charts.remove()
        write_runtime(paths, dict(common, state="stopped", openhop=openhop))
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="oehoe-plugin", description="oeHoe as a plugin of OpenHop")
    parser.add_argument("--data", help="data directory (default: $OPENHOP_PLUGIN_DATA)")
    parser.add_argument("--log-level", default="info")
    sub = parser.add_subparsers(dest="command")
    setup = sub.add_parser("setup", help="the one root step: SPI, I2C and groups (run with sudo, then reboot)")
    setup.add_argument("--dry-run", action="store_true")
    setup.add_argument("--user", default="repeater")
    setup.add_argument("--board", help="board profile (default: the board in config.json of the plugin)")
    firmware = sub.add_parser("firmware", help="the firmware of this oeHoe on the RF board of the oeHoe stack (run with sudo)")
    firmware.add_argument("--yes", action="store_true", help="do not ask first")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    if args.command == "setup":
        from .setup import run_setup

        data_dir = args.data or os.environ.get("OPENHOP_PLUGIN_DATA")
        return run_setup(dry_run=args.dry_run, user=args.user, board_id=args.board,
                         data=Path(data_dir) if data_dir else None)
    if args.command == "firmware":
        from ..stack.installer import firmware as load_firmware

        return load_firmware(yes=args.yes)
    data = args.data or os.environ.get("OPENHOP_PLUGIN_DATA")
    if not data:
        parser.error("no data directory: set OPENHOP_PLUGIN_DATA or give --data")
    log.info("oeHoe %s as OpenHop plugin, data in %s", __version__, data)
    return asyncio.run(run_plugin(PluginPaths(Path(data))))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
