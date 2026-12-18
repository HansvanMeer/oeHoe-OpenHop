# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""The one root step of the plugin: ``sudo .../oehoe-plugin setup``, then reboot.

What the plugin cannot do as the user ``repeater``:

- SPI and I2C on in ``config.txt`` (the concentrator and its temperature sensor;
  without that sensor ``lgw_start`` fails), and a fixed VPU clock (``core_freq_min``)
  for a stable SPI clock on the Pi 4, in a ``[pi4]`` section: a Pi 3 keeps its own
  core clock;
- on a board whose side radio has its chip select on another pin than CE1,
  the overlay that moves CS1 there (``dtoverlay=spi0-2cs,cs1_pin=6``, for
  example), so ``/dev/spidev0.1`` reaches it;
- on a board with a GPS on the UART (the WM1302 Pi Hat): the UART on
  (``enable_uart=1``), no serial console on it (``cmdline.txt``), and the user
  in the group ``dialout``, so OpenHop can read the GPS;
- ``i2c-dev`` loaded at boot, and polling for short SPI transfers;
- the SPI tuning at every boot (``oehoe-tune.service``: CPU governor
  ``performance``, SPI polling, real-time priority for the ``spi0`` thread),
  which the system service did as root at every start;
- the user ``repeater`` in the groups ``spi``, ``i2c`` and ``gpio``.

``spidev.bufsiz`` is no longer needed: every SPI message of the HAL fits the
default buffer of 4096 bytes. Each change is shown; nothing is
changed twice. The Pi needs a reboot afterwards when a boot setting changed.
Before the first change, ``config.txt`` and ``cmdline.txt`` are copied next to
them as ``config.txt.before-oehoe`` and ``cmdline.txt.before-oehoe`` (up to
0.17.2 named ``.voor-oehoe``; such a copy counts as well).

The board comes from ``--board``, otherwise from the plugin's ``config.json``
(the data directory next to this release), otherwise the default board.
"""

from __future__ import annotations

import grp
import json
import os
import pwd
import re
import shutil
import subprocess
import sys
from importlib import resources
from pathlib import Path
from typing import Any, Optional

BOOT_CONFIGS = (Path("/boot/firmware/config.txt"), Path("/boot/config.txt"))
CMDLINES = (Path("/boot/firmware/cmdline.txt"), Path("/boot/cmdline.txt"))
SERIAL_CONSOLES = ("serial0", "serial1", "ttyAMA0", "ttyS0")
BOOT_SETTINGS = (
    ("dtparam=spi", "on", "oeHoe: SPI for the concentrator"),
    ("dtparam=i2c_arm", "on", "oeHoe: I2C for the temperature sensor of the concentrator"),
)
# Settings for one family of models only: (section of config.txt, key, value, comment).
# core_freq_min=500 is the VPU clock of a Pi 4 (BCM2711); the SPI clock is derived from it.
# A Pi 3 keeps its own core clock: with the CPU governor "performance" (oehoe-tune) it stays
# at its maximum (400 MHz on a Pi 3B+, measured), and 500 is more than its VPU is made for.
MODEL_BOOT_SETTINGS = (
    ("pi4", "core_freq_min", "500", "oeHoe: fixed VPU clock for a stable SPI clock (Pi 4 only)"),
)
# The comment above core_freq_min=500 for every model, as setup wrote it up to 0.17.3.
OLD_CORE_FREQ_COMMENT = re.compile(r"#\s*oehoe:\s*fixed VPU clock for a stable SPI clock\s*$", re.I)
BACKUP_SUFFIX = ".before-oehoe"  # the copy of a boot file from before oeHoe's first change
OLD_BACKUP_SUFFIXES = (".voor-oehoe",)  # the name of that copy up to 0.17.2
MODULES_LOAD = Path("/etc/modules-load.d/oehoe.conf")
MODPROBE_SPI = Path("/etc/modprobe.d/oehoe-spi-bcm2835.conf")
TUNE_SCRIPT = Path("/usr/local/sbin/oehoe-tune")
TUNE_UNIT = Path("/etc/systemd/system/oehoe-tune.service")
TUNE_UNIT_TEXT = """[Unit]
Description=oeHoe: SPI tuning for the LoRa concentrator (OpenHop plugin)
Before=openhop-plugin-manager.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/sbin/oehoe-tune

[Install]
WantedBy=multi-user.target
"""
GROUPS = ("spi", "i2c", "gpio")
DEFAULT_BOARD = "sensecap_m1"
SPI0_DEFAULT_CS1 = 7  # CE1


def plugin_data_dir() -> Optional[Path]:
    """The data directory of the plugin: ``<plugin>/data`` next to ``<plugin>/releases/<version>/venv``."""
    try:
        return Path(sys.prefix).resolve().parents[2] / "data"
    except IndexError:  # not run from an installed release
        return None


def setup_board(board_id: Optional[str] = None, data: Optional[Path] = None) -> tuple[str, dict[str, Any]]:
    """(board id, board profile) for the setup: ``--board``, else config.json, else the default."""
    from ..core.config import load_board

    base = data or plugin_data_dir()
    if not board_id and base is not None:
        try:
            board_id = str(json.loads((base / "config.json").read_text(encoding="utf-8")).get("board") or "").strip()
        except (OSError, ValueError, AttributeError):
            board_id = ""
    board_id = board_id or DEFAULT_BOARD
    return board_id, load_board(board_id)


def board_gps(board: dict[str, Any]) -> Optional[dict[str, Any]]:
    """The GPS section of the board profile, or None when the board has no GPS."""
    gps = board.get("gps")
    return gps if isinstance(gps, dict) and gps.get("device") else None


def without_serial_console(cmdline: str) -> tuple[str, bool]:
    """cmdline.txt without ``console=`` on a serial port (the GPS needs the UART); other consoles stay.

    Only the first line counts for the firmware, so only that line is changed; any further lines stay as they are.
    """
    first, _, rest = cmdline.partition("\n")
    words = first.split()
    kept = [w for w in words if not (w.startswith("console=") and w[8:].split(",")[0] in SERIAL_CONSOLES)]
    if kept == words:
        return cmdline, False
    return " ".join(kept) + "\n" + rest, True


def side_radio_cs_gpio(board: dict[str, Any]) -> Optional[int]:
    """The GPIO of the side radio's chip select when the board moves it off CE1, else None."""
    cs = (board.get("spi") or {}).get("sx1261_cs_gpio")
    if cs is None or int(cs) == SPI0_DEFAULT_CS1:
        return None
    return int(cs)


def ensure_line(path: Path, line: str, dry_run: bool) -> bool:
    """Add ``line`` to a small configuration file unless it is there; other lines stay."""
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    if line in (entry.strip() for entry in lines):
        return False
    print(f"+ {path}: {line}")
    if not dry_run:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines + [line]) + "\n", encoding="utf-8")
    return True


def backup_once(path: Path) -> Optional[Path]:
    """Copy ``path`` to ``<name>.before-oehoe`` next to it, before oeHoe changes it for the first time.

    Only once: a copy that is already there keeps the file as it was before oeHoe, also a copy
    under the name used up to 0.17.2 (``.voor-oehoe``). Returns the new copy, or None.
    """
    if any(path.with_name(path.name + suffix).exists() for suffix in (BACKUP_SUFFIX, *OLD_BACKUP_SUFFIXES)):
        return None
    backup = path.with_name(path.name + BACKUP_SUFFIX)
    shutil.copy2(path, backup)
    print(f"+ {backup}: a copy of {path} as it was before oeHoe")
    return backup


def install_tune(dry_run: bool) -> bool:
    """The tuning script and its boot unit; run it now as well. True when something changed."""
    script = resources.files("oehoe.plugin").joinpath("oehoe-tune.sh").read_bytes()
    current = TUNE_SCRIPT.read_bytes() if TUNE_SCRIPT.exists() else None
    unit = TUNE_UNIT.read_text(encoding="utf-8") if TUNE_UNIT.exists() else None
    if current == script and unit == TUNE_UNIT_TEXT:
        return False
    print(f"+ {TUNE_SCRIPT} and {TUNE_UNIT} (SPI tuning at every boot)")
    if dry_run:
        return True
    TUNE_SCRIPT.parent.mkdir(parents=True, exist_ok=True)
    TUNE_SCRIPT.write_bytes(script)
    TUNE_SCRIPT.chmod(0o755)
    TUNE_UNIT.write_text(TUNE_UNIT_TEXT, encoding="utf-8")
    subprocess.run(["systemctl", "daemon-reload"], check=False)
    subprocess.run(["systemctl", "enable", "--now", "oehoe-tune.service"], check=False)
    return True


_SECTION = re.compile(r"^\s*\[([^\]]*)\]")


def _for_every_model(lines: list[str]) -> list[bool]:
    """Per line of config.txt: whether it applies to every model.

    That holds before the first conditional section (such as ``[pi4]`` or
    ``[pi5]``) and after an ``[all]``, which ends the conditions. A line in a
    conditional section only counts for the models of that section.
    """
    out = []
    every = True
    for raw in lines:
        match = _SECTION.match(raw)
        if match:
            every = match.group(1).strip().lower() == "all"
            out.append(False)  # the section line itself sets nothing
        else:
            out.append(every)
    return out


def conditional_conflicts(text: str, key: str, value: str) -> list[tuple[str, str]]:
    """Lines in a conditional section (such as ``[pi4]``) that set ``key`` otherwise than ``value``.

    On those models such a line applies too, after oeHoe's line for every model, so
    oeHoe's choice may not hold there; oeHoe leaves it alone and only reports it, as
    (section, line). ``key`` is a setting (``core_freq_min``), ``dtparam=<name>`` or
    ``dtoverlay=<name>`` (``value``: its parameters).
    """
    if key.startswith("dtparam="):
        name = key[len("dtparam="):]

        def differs(line: str) -> bool:
            if not line.startswith("dtparam="):
                return False
            items = [item.partition("=") for item in line[len("dtparam="):].split(",")]
            return any(k.strip() == name and v.strip() != value for k, _, v in items)
    elif key.startswith("dtoverlay="):
        same = re.compile(rf"dtoverlay={re.escape(key[len('dtoverlay='):])}(,|$)")
        wanted = key + (f",{value}" if value else "")

        def differs(line: str) -> bool:
            return bool(same.match(line)) and line != wanted
    else:
        def differs(line: str) -> bool:
            return line.startswith(f"{key}=") and line != f"{key}={value}"
    found = []
    section = None
    for raw in text.split("\n"):
        match = _SECTION.match(raw)
        if match:
            name_ = match.group(1).strip()
            section = None if name_.lower() == "all" else name_
        elif section is not None and differs(raw.strip()):
            found.append((section, raw.strip()))
    return found


def _set_dtparam(text: str, name: str, value: str) -> Optional[tuple[str, bool]]:
    """Set ``name=value`` in an existing ``dtparam=`` line for every model (also a combined
    one such as ``dtparam=audio=on,spi=off``); None when no such line has the name."""
    lines = text.split("\n")
    for i, (raw, every) in enumerate(zip(lines, _for_every_model(lines))):
        if not every or not raw.startswith("dtparam="):
            continue
        items = raw[len("dtparam="):].strip().split(",")
        for j, item in enumerate(items):
            key, _, val = item.partition("=")
            if key.strip() != name:
                continue
            if val.strip() == value:
                return text, False
            items[j] = f"{name}={value}"
            lines[i] = "dtparam=" + ",".join(items)
            return "\n".join(lines), True
    return None


def boot_set(text: str, key: str, value: str, comment: str) -> tuple[str, bool]:
    """Put ``key=value`` in config.txt, before the first ``dtoverlay=`` line and the first
    [section]: so it applies to every model, and a ``dtparam=`` cannot be read as a
    parameter of an overlay above it. Only a line for every model counts as already set
    (``_for_every_model``): the same line in, say, ``[pi5]`` leaves a Pi 4 without it."""
    line = f"{key}={value}"
    lines = text.split("\n")
    every = _for_every_model(lines)
    if any(e and re.fullmatch(rf"{re.escape(line)}\s*", raw) for raw, e in zip(lines, every)):
        return text, False
    if key.startswith("dtparam="):
        done = _set_dtparam(text, key[len("dtparam="):], value)
        if done is not None:
            return done
    else:
        for i, (raw, e) in enumerate(zip(lines, every)):
            if e and raw.startswith(f"{key}="):
                lines[i] = line
                return "\n".join(lines), True
    block = f"# {comment}\n{line}\n"
    match = re.search(r"^(dtoverlay=|\[)", text, re.M)
    if match:
        return text[: match.start()] + block + "\n" + text[match.start():], True
    return text.rstrip("\n") + "\n\n" + block, True


def boot_overlay(text: str, name: str, params: str, comment: str) -> tuple[str, bool]:
    """Put ``dtoverlay=name,params`` before the first [section], followed by an empty
    ``dtoverlay=`` so that later ``dtparam=`` lines are not read as its parameters. In an
    earlier line for the same overlay only these parameters change; its others stay."""
    line = f"dtoverlay={name}" + (f",{params}" if params else "")
    lines = text.split("\n")
    every = _for_every_model(lines)
    if any(e and re.fullmatch(rf"{re.escape(line)}\s*", raw) for raw, e in zip(lines, every)):
        return text, False
    same = re.compile(rf"^dtoverlay={re.escape(name)}(,[^\n]*)?[ \t]*$", re.M)
    # Only a line for every model is changed; one in a conditional section stays as it is.
    match = None
    offset = 0
    for raw, e in zip(lines, every):
        if e and same.match(raw):
            match = same.match(text, offset)
            break
        offset += len(raw) + 1
    if match:
        current = [p for p in (match.group(1) or "").strip().strip(",").split(",") if p]
        wanted = {}
        for item in params.split(","):
            if item:
                key, _, val = item.partition("=")
                wanted[key] = val
        merged = []
        for item in current:
            key = item.partition("=")[0]
            merged.append(f"{key}={wanted.pop(key)}" if key in wanted else item)
        merged += [f"{key}={val}" for key, val in wanted.items()]
        new = f"dtoverlay={name}" + ("," + ",".join(merged) if merged else "")
        return text[: match.start()] + new + text[match.end():], new != match.group(0).rstrip()
    block = f"# {comment}\n{line}\ndtoverlay=\n"
    match = re.search(r"^\[", text, re.M)
    if match:
        return text[: match.start()] + block + "\n" + text[match.start():], True
    return text.rstrip("\n") + "\n\n" + block, True


def replace_file(path: Path, text: str) -> None:
    """Write ``text`` to a new file next to ``path`` and rename it over ``path``: a full disk or another
    error leaves the old file whole (and the new one is removed)."""
    tmp = path.with_name(path.name + ".oehoe-new")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def set_in_section(text: str, section: str, key: str, value: str) -> bool:
    """Whether config.txt already has ``key=value`` in a ``[section]`` (such as ``[pi4]``)."""
    line = f"{key}={value}"
    current = None
    for raw in text.split("\n"):
        match = _SECTION.match(raw)
        if match:
            current = match.group(1).strip().lower()
        elif current == section.lower() and re.fullmatch(rf"{re.escape(line)}\s*", raw):
            return True
    return False


def boot_set_for_model(text: str, section: str, key: str, value: str, comment: str) -> tuple[str, bool]:
    """Put ``key=value`` in config.txt for the models of ``[section]`` only, in a block at the end:
    ``[section]``, the comment and the line, then ``[all]``, so that what follows applies to every
    model again. The same line for every model with oeHoe's old comment above it (setup up to
    0.17.3) goes first, also when ``[section]`` already has the line: then only that changes. A
    line of someone else stays, and on these models the block applies after it. Nothing changes
    when the line is already in such a section and oeHoe's old line is not there."""
    line = f"{key}={value}"
    lines = text.split("\n")
    removed = False
    every = _for_every_model(lines)
    for i, (raw, e) in enumerate(zip(lines, every)):
        if e and re.fullmatch(rf"{re.escape(line)}\s*", raw) and i > 0 and OLD_CORE_FREQ_COMMENT.match(lines[i - 1].strip()):
            end = i + 1
            if end < len(lines) and not lines[end].strip():
                # also the empty line after it: setup up to 0.17.3 put one there whenever it put the block
                # before the first dtoverlay= or [section] (at the end of the file, this is the last newline)
                end += 1
            del lines[i - 1:end]
            removed = True
            break
    if set_in_section(text, section, key, value):
        return ("\n".join(lines), True) if removed else (text, False)
    body = "\n".join(lines).rstrip("\n")
    # Is a filter still open at the end? After an [all] not; after another section, or after an include
    # (the included file can leave a filter open), it may be: then [all] first, so [section] stands alone.
    open_filter = False
    for raw in body.split("\n"):
        match = _SECTION.match(raw)
        if match:
            open_filter = match.group(1).strip().lower() != "all"
        elif re.match(r"\s*include\s", raw):
            open_filter = True
    reset = "[all]\n" if open_filter else ""
    return body + f"\n\n{reset}[{section}]\n# {comment}\n{line}\n\n[all]\n", True


def run_setup(*, dry_run: bool = False, user: str = "repeater", board_id: Optional[str] = None,
              data: Optional[Path] = None) -> int:
    if os.geteuid() != 0 and not dry_run:
        print("Run this with sudo.")
        return 1
    try:
        board_id, board = setup_board(board_id, data)
    except Exception as exc:  # an unknown board id
        print(f"Board profile '{board_id}' not found: {exc}")
        return 1
    print(f"Board profile: {board_id} ({board.get('name', board_id)})")
    cs_gpio = side_radio_cs_gpio(board)
    gps = board_gps(board)
    reboot = False
    checks = 0  # lines "Check ...": something oeHoe leaves to the owner
    config = next((p for p in BOOT_CONFIGS if p.exists()), None)
    if config is None:
        print("No config.txt found: switch on SPI and I2C yourself.")
        if cs_gpio is not None:
            print(f"This board needs the chip select of the side radio on GPIO{cs_gpio}: dtoverlay=spi0-2cs,cs1_pin={cs_gpio}")
    else:
        text = original = config.read_text(encoding="utf-8")
        for key, value, comment in BOOT_SETTINGS:
            text, changed = boot_set(text, key, value, comment)
            if changed:
                print(f"+ {config}: {key}={value}")
        for section, key, value, comment in MODEL_BOOT_SETTINGS:
            already = set_in_section(text, section, key, value)
            text, changed = boot_set_for_model(text, section, key, value, comment)
            if changed and already:
                print(f"- {config}: oeHoe's old {key}={value} for every model (under [{section}] it was already set)")
            elif changed:
                print(f"+ {config}: {key}={value} under [{section}] (only for those models)")
            for where, line in conditional_conflicts(text, key, value):
                if where.lower() == section:
                    checks += 1
                    print(f"Check {config}: under [{where}] there is also '{line}'; "
                          "on those models the last of these lines applies")
            lines = text.split("\n")
            if any(e and re.fullmatch(rf"{re.escape(key)}={re.escape(value)}\s*", raw)
                   for raw, e in zip(lines, _for_every_model(lines))):
                checks += 1
                print(f"Check {config}: '{key}={value}' also applies to every model there; "
                      f"oeHoe only needs it under [{section}]")
        if cs_gpio is not None:
            text, changed = boot_overlay(
                text, "spi0-2cs", f"cs1_pin={cs_gpio}",
                f"oeHoe: the chip select of the side radio is on GPIO{cs_gpio} ({board.get('name', board_id)})",
            )
            if changed:
                print(f"+ {config}: dtoverlay=spi0-2cs,cs1_pin={cs_gpio}")
        if gps is not None:
            text, changed = boot_set(text, "enable_uart", "1", "oeHoe: the UART for the GPS of the board")
            if changed:
                print(f"+ {config}: enable_uart=1")
        wanted = [(key, value) for key, value, _ in BOOT_SETTINGS]
        if cs_gpio is not None:
            wanted.append(("dtoverlay=spi0-2cs", f"cs1_pin={cs_gpio}"))
        if gps is not None:
            wanted.append(("enable_uart", "1"))
        for key, value in wanted:
            for section, line in conditional_conflicts(text, key, value):
                checks += 1
                print(f"Check {config}: under [{section}] there is also '{line}'; "
                      "on those models that line applies too, after oeHoe's")
        if text != original:
            reboot = True
            if not dry_run:
                backup_once(config)
                replace_file(config, text)
    if gps is not None:
        cmdline = next((p for p in CMDLINES if p.exists()), None)
        if cmdline is not None:
            old = cmdline.read_text(encoding="utf-8")
            new, changed = without_serial_console(old)
            if changed:
                print(f"+ {cmdline}: no serial console (the GPS is on the UART)")
                reboot = True
                if not dry_run:
                    backup_once(cmdline)
                    replace_file(cmdline, new)
        if not dry_run:
            for unit in ("serial-getty@ttyS0.service", "serial-getty@ttyAMA0.service", "serial-getty@serial0.service"):
                subprocess.run(["systemctl", "disable", "--now", unit], check=False, capture_output=True)
    for path, line in ((MODULES_LOAD, "i2c-dev"), (MODPROBE_SPI, "options spi_bcm2835 polling_limit_us=250")):
        if ensure_line(path, line, dry_run):
            reboot = True
    changed = install_tune(dry_run)
    try:
        pwd.getpwnam(user)
    except KeyError:
        print(f"User {user} does not exist: is OpenHop installed?")
        return 1
    for group in GROUPS + (("dialout",) if gps is not None else ()):
        try:
            members = grp.getgrnam(group).gr_mem
        except KeyError:
            print(f"Group {group} does not exist on this system; skipped")
            continue
        if user not in members and pwd.getpwnam(user).pw_gid != grp.getgrnam(group).gr_gid:
            print(f"+ user {user} into group {group}")
            reboot = True
            if not dry_run:
                subprocess.run(["usermod", "-a", "-G", group, user], check=True)
    if reboot:
        print("Done. Reboot the Pi to finish: sudo reboot")
    elif changed:
        print("Done; no reboot needed.")
    elif checks:
        # not "this Pi is ready" right after a line that asks to check something (review of 0.17.4)
        print(f"Nothing changed; see the {'check' if checks == 1 else 'checks'} above.")
    else:
        print("Nothing to do: this Pi is ready for oeHoe.")
    return 0
