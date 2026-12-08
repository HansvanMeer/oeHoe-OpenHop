# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""oeHoe as a plugin of OpenHop.

OpenHop's plugin manager installs the wheel in a venv of its own and starts the
console script ``oehoe-plugin`` as the user ``repeater``. The working directory
and ``OPENHOP_PLUGIN_DATA`` are the data directory of the plugin, which holds:

- ``config.json``: the settings, with the same keys as ``/etc/oehoe/config.yaml``
  plus ``plugin``; edited in OpenHop's plugin settings or on the plugin page;
- ``runtime.json``: the status, rewritten every few seconds and read by the
  plugin page through ``GET /api/plugins/runtime?id=oehoe``;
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
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any, Optional

from .. import __version__
from ..core.config import (MAX_ACTIVE_MODEMS, AddonConfig, ConfigError, board_receivers, board_slots,
                           openhop_radios_block, openhop_sensor_endpoint, parse_config)

log = logging.getLogger("oehoe.plugin")

PLUGIN_ID = "oehoe"
OPENHOP_CONFIG = Path("/etc/openhop_repeater/config.yaml")
STATUS_INTERVAL_S = 5.0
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


def load_settings(paths: PluginPaths) -> dict[str, Any]:
    """config.json, or the defaults when there is none (yet)."""
    if not paths.config_file.exists():
        return copy.deepcopy(DEFAULT_SETTINGS)
    data = json.loads(paths.config_file.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ConfigError("config.json must hold a JSON object")
    return data


def to_oehoe_config(settings: dict[str, Any], paths: PluginPaths, pktfwd: Optional[Path]) -> tuple[dict[str, Any], dict[str, Any]]:
    """The settings as an oeHoe configuration (paths inside the plugin data) and the plugin part."""
    data = copy.deepcopy(settings)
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
    return data, plugin


# ---------------------------------------------------------------------------
# What the Pi must offer (the one root step)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Problem:
    problem: str
    fix: str
    group: str = "gps"  # for notices: the heading they go under on the page

    def as_dict(self) -> dict[str, str]:
        return {"problem": self.problem, "fix": self.fix, "group": self.group}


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
    board_arg = f" --board {cfg.board_id}" if cfg.board_id != DEFAULT_SETTINGS["board"] else ""
    setup = f"sudo {paths.command} setup{board_arg}, then reboot the Pi"
    out: list[Problem] = []
    device = gps["device"]
    if not os.path.exists(device):
        out.append(Problem(f"the GPS of the board needs the UART: {device} does not exist", setup))
    elif not os.access(device, os.R_OK | os.W_OK):
        out.append(Problem(f"no access to {device} for this user (group dialout), so OpenHop cannot read the GPS", setup))
    cmdline = next((p for p in cmdlines if p.exists()), None)
    if cmdline is not None:
        try:
            if without_serial_console(cmdline.read_text(encoding="utf-8"))[1]:
                out.append(Problem("the serial console of the Pi is on the UART of the GPS", setup))
        except OSError:
            pass
    return out


def preflight(cfg: AddonConfig, paths: PluginPaths, pktfwd: Optional[str],
              dt_root: str = "/proc/device-tree") -> list[Problem]:
    """Everything the hardware needs from the Pi and that the plugin cannot do itself."""
    board_arg = f" --board {cfg.board_id}" if cfg.board_id != DEFAULT_SETTINGS["board"] else ""
    setup = f"sudo {paths.command} setup{board_arg}, then reboot the Pi"
    problems: list[Problem] = []
    ports = [r.port for r in cfg.radios] + ([cfg.api.port] if cfg.api.enabled else [])
    busy = [p for p in ports if _port_in_use("127.0.0.1", p)]
    if busy:
        problems.append(Problem(
            f"TCP port {', '.join(map(str, busy))} is in use, probably by oeHoe as a system service",
            "sudo systemctl disable --now oehoe-radio, then restart this plugin",
        ))
    if cfg.backend_type != "sx1302":
        return problems
    spi = cfg.board.get("spi") or {}
    devices = [str(spi[k]) for k in ("sx1302", "sx1261") if spi.get(k)]
    temp = cfg.board.get("temperature_sensor") or {}
    if temp.get("i2c_bus"):
        devices.append(str(temp["i2c_bus"]))
    for dev in devices:
        if not os.path.exists(dev):
            problems.append(Problem(f"{dev} does not exist (SPI or I2C is off)", setup))
        elif not os.access(dev, os.R_OK | os.W_OK):
            problems.append(Problem(f"no access to {dev} for this user", setup))
    gpio = (cfg.board.get("gpio") or {}).get("sysfs_root", "/sys/class/gpio")
    if not os.access(os.path.join(str(gpio), "export"), os.W_OK):
        problems.append(Problem(f"no write access to {gpio}/export (group gpio)", setup))
    from .setup import side_radio_cs_gpio

    want_cs = side_radio_cs_gpio(cfg.board)
    if want_cs is not None:
        selects = spi0_chip_selects(dt_root)
        if selects is not None and (len(selects) < 2 or selects[1] != want_cs):
            now = f"GPIO{selects[1]}" if len(selects) >= 2 else "missing"
            problems.append(Problem(
                f"the chip select of the side radio ({spi.get('sx1261', '/dev/spidev0.1')}) is {now}; "
                f"this board needs GPIO{want_cs}",
                setup,
            ))
    if not pktfwd:
        problems.append(Problem("lora_pkt_fwd is not in this release", "install the wheel for this platform (linux_aarch64)"))
    else:
        try:
            out = subprocess.run([pktfwd, "-h"], capture_output=True, text=True, timeout=10)
            text = (out.stdout or "") + (out.stderr or "")
            if "GLIBC" in text or "error while loading shared libraries" in text:
                problems.append(Problem(
                    f"lora_pkt_fwd does not run here: {text.strip().splitlines()[-1]}",
                    "this release needs a 64-bit Raspberry Pi OS bookworm or newer (glibc 2.34 or newer)",
                ))
        except OSError as exc:
            problems.append(Problem(f"lora_pkt_fwd does not run here: {exc}", "install the wheel for this platform"))
        except subprocess.TimeoutExpired:
            problems.append(Problem("lora_pkt_fwd -h did not return", "report this"))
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
    return "requested"


def manage_openhop(cfg: AddonConfig, mode: str, paths: PluginPaths, openhop_config: Path = OPENHOP_CONFIG,
                   restart=restart_openhop) -> dict[str, Any]:
    """Write (``auto``) or restore (``restore``) oeHoe's part of OpenHop's configuration."""
    from ..core import openhop_config as oc

    info: dict[str, Any] = {"config": mode, "path": str(openhop_config)}
    if mode == "off":
        return info
    if mode == "restore":
        api = openhop_sensor_endpoint(cfg)
        try:
            first = oc.first_backup(paths.backups)
            if first is None:
                info["error"] = "no backup from before the plugin"
                return info
            oc.restore_managed_keys(first, openhop_config, paths.backups,
                                    sensor_endpoints={oc.endpoint_key(api["host"], api["port"])} - {None})
        except (OSError, ValueError) as exc:  # reported on the page, as for "auto"
            info["error"] = f"{type(exc).__name__}: {exc}"
            return info
        info.update(restored_from=str(first), restart=restart())
        return info
    try:
        _, saved = oc.apply(openhop_radios_block(cfg), openhop_config, paths.backups)
    except (OSError, ValueError) as exc:
        info["error"] = f"{type(exc).__name__}: {exc}"
        return info
    info["changed"] = saved is not None
    if saved is not None:
        info.update(backup=str(saved), restart=restart())
    return info


# ---------------------------------------------------------------------------
# runtime.json
# ---------------------------------------------------------------------------


def write_runtime(paths: PluginPaths, doc: dict[str, Any]) -> None:
    doc = dict(doc, updated=_dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"), version=__version__)
    text = json.dumps(doc, indent=1, default=str)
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


def available_boards() -> list[dict[str, Any]]:
    """The board profiles: the regions and frequencies their hardware is built for, and the TX powers it can send."""
    from ..backends.sx1302.hal_config import board_tx_gain_lut
    from ..core.config import board_gps_source, board_regions, load_board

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
        side = board.get("sx1261") if isinstance(board.get("sx1261"), dict) else {}
        out.append({"id": name, "name": board.get("name", name), "regions": allowed,
                    "side_radio": side.get("chip", "SX1261") if side.get("present", True) else None,
                    "default_region": board.get("default_region") or (allowed[0] if allowed else None),
                    "frequency_range_hz": board.get("frequency_range_hz"),
                    "gps": board_gps_source(board) is not None,
                    "slots": board_slots(board),  # the channels the page lists
                    # The only limit on the TX power is the hardware (the TX gain table)
                    "tx_powers_dbm": sorted({e["rf_power"] for e in board_tx_gain_lut(board)})})
    return out


def available_regions() -> list[dict[str, Any]]:
    from ..core import regions

    return regions.list_region_summaries()


def board_info(cfg: AddonConfig) -> dict[str, Any]:
    """What the board offers, for the settings on the plugin page."""
    board = cfg.board
    side = board.get("sx1261") or {}
    return {
        "id": cfg.board_id,
        "name": board.get("name", cfg.board_id),
        "concentrator": board.get("concentrator"),
        "side_radio": side.get("chip") if side.get("present", True) else None,
        "receivers": board_receivers(board),
        "slots": board_slots(board),
        "sensors": [{"id": s.id, "type": s.type, "label": s.label} for s in cfg.board_sensors],
        "gps": (board.get("gps") or {}).get("type") if isinstance(board.get("gps"), dict) else None,
    }


_DIAG_FIELD_RE = re.compile(r"\b([a-z_][a-z0-9_]*)=(0x[0-9A-Fa-f]+|-?[0-9]+(?:\.[0-9]+)?)")


def parse_diag(line: Optional[str]) -> Optional[dict[str, Any]]:
    """The fields of a diagnosis line of lora_pkt_fwd (RADIOB-DIAG, SX1261-DIAG) as a dict: numbers
    as int or float, register values (0x..) as text. None without a line."""
    if not line:
        return None
    out: dict[str, Any] = {}
    for key, value in _DIAG_FIELD_RE.findall(line):
        if value.lower().startswith("0x"):
            out[key] = value
        else:
            out[key] = float(value) if "." in value else int(value)
    return out or None


def hardware_document(snapshot: dict[str, Any]) -> dict[str, Any]:
    """lora_pkt_fwd and the link to it: what OpenHop cannot show."""
    backend = snapshot.get("backend_status") or {}
    pktfwd = backend.get("pktfwd") or {}
    return {
        "backend": backend.get("backend"),
        "pktfwd_running": pktfwd.get("running"),
        "pktfwd_pid": pktfwd.get("pid"),
        "pktfwd_uptime_s": pktfwd.get("uptime_s"),
        "restarts_last_hour": pktfwd.get("restarts_last_hour"),
        "restart_total": pktfwd.get("restart_total"),
        "last_restart_reason": pktfwd.get("last_restart_reason"),
        "last_exit_code": pktfwd.get("last_exit_code"),
        "link_up": backend.get("connected"),
        "last_pull_data_age_s": backend.get("last_pull_data_age_s"),
        "rf_center_hz": backend.get("rf_center_hz"),
        "radio_b_silent_s": pktfwd.get("radio_b_silent_s"),
        "overlay_id": pktfwd.get("overlay_id"),
        # the last diagnosis lines of radio B (channel G) and of the SX1261 (channel E), about every 10 s
        "radio_b": parse_diag(pktfwd.get("radio_b_diag")),
        "sx1261": parse_diag(pktfwd.get("sx1261_diag")),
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
            "last_rssi_dbm": rx.get("last_rssi"),
            "last_snr_db": rx.get("last_snr"),
            "tx": tx.get("sent", 0),
            "tx_refused": conn.get("tx_refused", 0),
            "cad_requests": tx.get("cad_requests", 0),
            "cad_busy": tx.get("cad_busy", 0),
            "noise_floor_dbm": ch.get("noise_floor_dbm"),
            "preamble_length": ch.get("preamble_length"),
            "rx_boost": ch.get("rx_boost"),
            "cad_enabled": ch.get("cad_enabled"),
            "energy_threshold_dbm": ch.get("energy_threshold_dbm"),
            "change_waiting": bool(conn.get("change_waiting")),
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
        "sensors": snapshot.get("sensors") or [],
        "events": (snapshot.get("events") or [])[-10:],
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


async def _idle(paths: PluginPaths, doc: dict[str, Any], stop: asyncio.Event) -> int:
    """Report a problem and wait for the plugin manager to stop or restart us."""
    write_runtime(paths, doc)
    log.error("%s: %s", doc.get("state"), doc.get("error") or doc.get("problems"))
    await stop.wait()
    return 0


async def run_plugin(paths: PluginPaths, *, openhop_config: Path = OPENHOP_CONFIG, backend=None,
                     restart=restart_openhop, check=True, stop: Optional[asyncio.Event] = None) -> int:
    from ..app import Addon

    stop = stop or _stop_event()
    # max_active_modems: the page takes the limit on active modems from here (one place to change);
    # receiver_caps: bandwidths and spreading factors per receiver, from the backend that checks them.
    from ..backends.sx1302.hal_config import receiver_capabilities

    common = {"board_id": None, "boards": available_boards(), "regions": available_regions(),
              "max_active_modems": MAX_ACTIVE_MODEMS, "receiver_caps": receiver_capabilities(),
              "plugin_command": paths.command}
    pktfwd = bundled_pktfwd()
    try:
        settings = load_settings(paths)
        data, plugin = to_oehoe_config(settings, paths, pktfwd)
        cfg = parse_config(data)
    except (ConfigError, ValueError) as exc:
        return await _idle(paths, dict(common, state="config_error", error=str(exc)), stop)
    common.update(board_id=cfg.board_id, board=cfg.board.get("name", cfg.board_id), board_info=board_info(cfg),
                  notices=[p.as_dict() for p in gps_notices(cfg, paths)] if check else [])
    mode = str(plugin.get("openhop_config", "auto"))
    if mode == "restore":
        info = manage_openhop(cfg, mode, paths, openhop_config, restart)
        if "error" in info:
            return await _idle(paths, dict(common, state="restore_failed", openhop=info,
                                           error="OpenHop's radio settings were not restored; the hardware is not used"),
                               stop)
        return await _idle(paths, dict(common, state="restored", openhop=info,
                                       error="OpenHop got its radio settings back; the hardware is not used"), stop)
    if check:
        problems = preflight(cfg, paths, cfg.backend_options.get("pktfwd_binary"))
        if problems:
            return await _idle(paths, dict(common, state="setup_needed", problems=[p.as_dict() for p in problems]), stop)
    openhop = manage_openhop(cfg, mode, paths, openhop_config, restart)
    write_runtime(paths, dict(common, state="starting", openhop=openhop))
    addon = Addon(cfg, backend)
    try:
        await addon.start()
    except ConfigError as exc:  # the channel plan does not fit the hardware: the settings must change
        try:
            await addon.stop()
        except Exception:  # pragma: no cover
            pass
        return await _idle(paths, dict(common, state="config_error", error=str(exc), openhop=openhop), stop)
    except Exception as exc:
        log.exception("oeHoe could not start")
        write_runtime(paths, dict(common, state="start_failed", error=f"{type(exc).__name__}: {exc}", openhop=openhop))
        try:
            await addon.stop()
        except Exception:  # pragma: no cover
            pass
        try:  # then exit: the plugin manager starts us again
            await asyncio.wait_for(stop.wait(), START_RETRY_S)
            return 0
        except asyncio.TimeoutError:
            return 1

    async def report() -> None:
        while True:
            doc = status_document(addon.snapshot(), cfg)
            # Notices that do not stop the radio: the GPS of the board (at start), the RF centre and
            # channel G (now).
            doc["notices"] = list(common.get("notices") or []) + rf_center_notices(doc) + channel_g_notices(doc)
            write_runtime(paths, dict(common, **doc, openhop=openhop))
            await asyncio.sleep(STATUS_INTERVAL_S)

    reporter = asyncio.create_task(report())
    try:
        await stop.wait()
    finally:
        reporter.cancel()
        log.info("oeHoe stopping")
        await addon.stop()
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
    data = args.data or os.environ.get("OPENHOP_PLUGIN_DATA")
    if not data:
        parser.error("no data directory: set OPENHOP_PLUGIN_DATA or give --data")
    log.info("oeHoe %s as OpenHop plugin, data in %s", __version__, data)
    return asyncio.run(run_plugin(PluginPaths(Path(data))))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
