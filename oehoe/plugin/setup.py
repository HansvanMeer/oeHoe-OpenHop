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
- ``i2c-dev`` loaded at boot;
- the SPI tuning at every boot (``oehoe-tune.service``: CPU governor
  ``performance``, real-time priority for the ``spi0`` thread), which the
  system service did as root at every start;
- the user ``repeater`` in the groups ``spi``, ``i2c`` and ``gpio``.

It also takes back what oeHoe should not have set: up to 0.17.5 it raised
``polling_limit_us`` of the SPI driver to 250, and then the kernel gives the
bytes of an earlier read back for some reads of 96 bytes or more, on every SPI
device of a Pi 4 with more than 1 GB of memory.
oeHoe itself reads around that (``lgw_spi_read_transfers`` in the HAL), so a Pi
where only the plugin was updated works as well.

``spidev.bufsiz`` is no longer needed: every SPI message of the HAL fits the
default buffer of 4096 bytes. Each change is shown; nothing is
changed twice. The Pi needs a reboot afterwards when a boot setting changed; a
next run says so as well, until that reboot (``REBOOT_STAMP``).
Before the first change, ``config.txt`` and ``cmdline.txt`` are copied next to
them as ``config.txt.before-oehoe`` and ``cmdline.txt.before-oehoe`` (up to
0.17.2 named ``.voor-oehoe``; such a copy counts as well).

The installer of the system service (``install/install.sh``) has its boot files
set by the same code (``service_boot_files``) and does the rest itself.

The board comes from ``--board``, otherwise from the plugin's ``config.json``
(the data directory next to this release; only the name of a profile of oeHoe,
not a file), otherwise the default board.

A board without an SX1302 can say in its profile what it needs instead (``setup:``):
``boot_config: false`` leaves ``config.txt`` and ``cmdline.txt`` as they are (the
board's own lines are there already), ``modules: false`` skips ``i2c-dev``,
``tune: false`` skips ``oehoe-tune.service`` (for example when another service sets
the CPU governor), and ``groups`` lists the groups of the user. The lines that such a board needs in ``config.txt``
(``check: config:``) are added at its end when they are not there. ``installer`` names a module of oeHoe with
``install(dry_run, reboot)``, for services that come with oeHoe.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import grp
import importlib
import json
import os
import pwd
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterator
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
I2C_DEV = Path("/sys/module/i2c_dev")  # there when the module is loaded
MODPROBE_SPI = Path("/etc/modprobe.d/oehoe-spi-bcm2835.conf")  # written up to 0.17.5, see drop_polling_limit
OLD_POLLING_LINE = "options spi_bcm2835 polling_limit_us=250"
POLLING_LIMIT = Path("/sys/module/spi_bcm2835/parameters/polling_limit_us")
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
SERVICE_BOOT_SETTINGS = (  # only with oeHoe as a system service (install/install.sh)
    ("gpu_mem", "16", "oeHoe: minimal GPU memory, the Pi runs headless"),
)
DEFAULT_BOARD = "sensecap_m1"
SPI0_DEFAULT_CS1 = 7  # CE1
# There from a change that only counts after a reboot until that reboot, which empties /run.
REBOOT_STAMP = Path("/run/oehoe-reboot")
LOCK = Path("/run/oehoe-setup.lock")
_BOARD_NAME = re.compile(r"[A-Za-z0-9_-]+")


class SetupStop(Exception):
    """The setup cannot go on; the text says to the user why, and what to do."""


@contextlib.contextmanager
def one_at_a_time() -> Iterator[None]:
    """A SetupStop when another run of these commands is still busy on this Pi."""
    with open(LOCK, "w", encoding="ascii") as held:
        try:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SetupStop("Another setup of oeHoe is still busy on this Pi. Wait until it is done, then run this again.") from None
        yield


def plugin_data_dir() -> Optional[Path]:
    """The data directory of the plugin: ``<plugin>/data`` next to ``<plugin>/releases/<version>/venv``."""
    try:
        return Path(sys.prefix).resolve().parents[2] / "data"
    except IndexError:  # not run from an installed release
        return None


def setup_board(board_id: Optional[str] = None, data: Optional[Path] = None) -> tuple[str, dict[str, Any]]:
    """(board id, board profile) for the setup: ``--board``, else config.json, else the default.

    The user of OpenHop can write config.json, and a profile names the groups that this user gets. So a file named
    there does not count for this step, which runs as root: only the owner of the Pi can give one, with ``--board``.
    """
    from ..core.config import load_board

    base = data or plugin_data_dir()
    if not board_id and base is not None:
        try:
            board_id = str(json.loads((base / "config.json").read_text(encoding="utf-8")).get("board") or "").strip()
        except (OSError, ValueError, AttributeError):
            board_id = ""
        if board_id and not _BOARD_NAME.fullmatch(board_id):
            raise SetupStop(f"The board in the settings of oeHoe is a file: {board_id}. This step runs as root and only "
                            "reads such a file when you name it yourself.\n"
                            f"Is it yours? Then run the same command with this behind it: --board {shlex.quote(board_id)}")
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
        _put_in_place(path, lambda tmp: tmp.write_text("\n".join(lines + [line]) + "\n", encoding="utf-8"))
    return True


def drop_polling_limit(dry_run: bool) -> bool:
    """Take back the ``polling_limit_us=250`` that oeHoe set up to 0.17.5, now and at the next boot.

    Only oeHoe's own line and its own value go; a line or a value of someone else stays.
    """
    changed = False
    lines = MODPROBE_SPI.read_text(encoding="utf-8").splitlines() if MODPROBE_SPI.exists() else []
    kept = [line for line in lines if line.strip() != OLD_POLLING_LINE]
    if kept != lines:
        changed = True
        print(f"- {MODPROBE_SPI}: {OLD_POLLING_LINE} (the kernel's own limit is back)")
        if not dry_run:
            if any(line.strip() for line in kept):
                MODPROBE_SPI.write_text("\n".join(kept) + "\n", encoding="utf-8")
            else:
                MODPROBE_SPI.unlink()
    try:
        ours = POLLING_LIMIT.read_text(encoding="ascii").strip() == "250"
    except OSError:  # another SPI driver, as on a Pi 5
        ours = False
    if ours:
        changed = True
        print(f"+ {POLLING_LIMIT}: 30")
        if not dry_run:
            POLLING_LIMIT.write_text("30\n", encoding="ascii")
    return changed


def _flush(path: Path) -> None:
    """Have a file or a directory written to the card now; otherwise Linux takes up to half a minute for that."""
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _put_in_place(path: Path, write: Callable[[Path], Any]) -> None:
    """Let ``write`` make a new file next to ``path``, and rename it over ``path`` once all of it is on the card.

    The boot partition is FAT, without a journal: when the rename reaches the card before the text, a power cut
    leaves an empty file, and without its cmdline.txt a Pi does not boot. An error (a full card) leaves the old
    file whole, and the new one is removed.
    """
    tmp = path.with_name(path.name + ".oehoe-new")
    try:
        write(tmp)
        _flush(tmp)
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(OSError):  # a card that went read-only: the error above says it
            tmp.unlink(missing_ok=True)
    # Now the new name. On FAT the entry in the directory says where the file starts, and Linux writes that part of it
    # with the file: with only the directory written, the name could still lead to the old file, which is gone.
    _flush(path)
    with contextlib.suppress(OSError):  # the old name of the new file; not every file system can do this
        _flush(path.parent)


def backup_once(path: Path, backups: Optional[Path] = None) -> Optional[Path]:
    """Copy ``path`` to ``<name>.before-oehoe`` next to it, before oeHoe changes it for the first time.

    Only once: a copy that is already there keeps the file as it was before oeHoe, also a copy
    under the name used up to 0.17.2 (``.voor-oehoe``). Returns the new copy, or None. With ``backups``
    the copy goes into that directory; one next to ``path`` counts too.
    """
    places = [path.parent, *([backups] if backups else [])]
    if any((place / (path.name + suffix)).exists() for place in places for suffix in (BACKUP_SUFFIX, *OLD_BACKUP_SUFFIXES)):
        return None
    backup = places[-1] / (path.name + BACKUP_SUFFIX)
    _put_in_place(backup, lambda tmp: shutil.copy2(path, tmp))  # a copy that was cut off never gets this name
    print(f"+ {backup}: a copy of {path} as it was before oeHoe")
    return backup


def install_tune(dry_run: bool) -> bool:
    """The tuning script and its boot unit; run it now as well, also when only what it sets was lost since
    (another program set the CPU governor, or the unit was switched off). True when something changed."""
    from .pi_check import Pi, tune_missing

    script = resources.files("oehoe.plugin").joinpath("oehoe-tune.sh").read_bytes()
    current = TUNE_SCRIPT.read_bytes() if TUNE_SCRIPT.exists() else None
    unit = TUNE_UNIT.read_text(encoding="utf-8") if TUNE_UNIT.exists() else None
    if current == script and unit == TUNE_UNIT_TEXT:
        lost = tune_missing(Pi())
        if not lost:
            return False
        print(f"+ the SPI tuning again: {'; '.join(lost)}")
    else:
        print(f"+ {TUNE_SCRIPT} and {TUNE_UNIT} (SPI tuning at every boot)")
    if dry_run:
        return True
    TUNE_SCRIPT.parent.mkdir(parents=True, exist_ok=True)
    TUNE_SCRIPT.write_bytes(script)
    TUNE_SCRIPT.chmod(0o755)
    TUNE_UNIT.write_text(TUNE_UNIT_TEXT, encoding="utf-8")
    subprocess.run(["systemctl", "daemon-reload"], check=False)
    subprocess.run(["systemctl", "enable", "oehoe-tune.service"], check=False)
    # restart, not start: the unit stays active after its run, so a start would skip a new script
    subprocess.run(["systemctl", "restart", "oehoe-tune.service"], check=False)
    if still := tune_missing(Pi()):
        print(f"Check the SPI tuning: {'; '.join(still)}. What it did: journalctl -u oehoe-tune")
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
    """Write ``text`` to a new file next to ``path`` and rename it over ``path``: a full disk, a power cut or
    another error leaves the old file whole (``_put_in_place``)."""
    _put_in_place(path, lambda tmp: tmp.write_text(text, encoding="utf-8", errors="surrogateescape"))


def read_boot_file(path: Path) -> str:
    """The text of a boot file. A byte that is not UTF-8 (a comment typed on an old PC) comes back as it was
    when the text is written again (``replace_file``)."""
    return path.read_text(encoding="utf-8", errors="surrogateescape")


@contextlib.contextmanager
def _boot_file(path: Path, place: Optional[Path] = None) -> Iterator[None]:
    """Turn an error on a boot file into a SetupStop: which file, why, and what to do. ``place``: where it is written."""
    try:
        yield
    except OSError as exc:
        place = place or path.parent
        if exc.errno in (errno.ENOSPC, errno.EDQUOT):
            todo = f"{path} is as it was. Make room on {place} (to see how full it is: df -h {place}), then run this again."
        elif exc.errno == errno.EROFS:
            todo = (f"{path} is as it was. Reboot the Pi (sudo reboot), then run this again. Still read-only? Then its write "
                    "protection is on (sudo raspi-config, Performance Options, Overlay File System), or the card is worn out.")
        else:
            todo = "Reboot the Pi (sudo reboot), then run this again. If that does not help, the card may be worn out."
        raise SetupStop(f"Could not change {path}: {exc.strerror or exc}.\n{todo}") from exc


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


def needs_reboot(dry_run: bool, stamp: Optional[Path] = None) -> bool:
    """Something changed that only counts after a reboot. Keep that until the reboot (``REBOOT_STAMP``), so that a
    next run does not call this Pi ready before it. Always True."""
    if not dry_run:
        with contextlib.suppress(OSError):  # only what a next run says depends on it
            (stamp or REBOOT_STAMP).touch()
    return True


def not_there_yet(board: dict[str, Any], gps: Optional[dict[str, Any]]) -> list[str]:
    """The devices of the board that config.txt gives and that the running Pi does not have."""
    spi = board.get("spi") or {}
    devices = (spi.get("sx1302"), spi.get("sx1261"), (board.get("temperature_sensor") or {}).get("i2c_bus"),
               (gps or {}).get("device"))
    return [str(device) for device in devices if device and not os.path.exists(str(device))]


def add_boot_lines(text: str, wanted: list[str], section: Optional[str], comment: str) -> tuple[str, list[str]]:
    """The lines of ``wanted`` that config.txt does not have yet, added at its end, and which those are. A line that only
    a model needs begins with its section ("[pi4] ..."); one for another model than ``section`` is left out."""
    from .pi_check import config_has

    parts = [(match.group(1), match.group(2)) if (match := re.fullmatch(r"\[(\w+)\]\s*(.+)", line)) else ("all", line)
             for line in wanted]
    missing = [(where, line) for where, line in parts if where in ("all", section) and not config_has(text, line, section)]
    if not missing:
        return text, []
    # A dtparam after a dtoverlay is read as one of its parameters: an empty dtoverlay ends that, before and after
    # these lines. The first [all] ends every filter that is still open, also one like [gpio4=1], which a section of
    # a model does not end.
    out = ["", f"# {comment}", "[all]"]
    for where in dict.fromkeys(["all", *(where for where, _ in missing)]):
        lines = [line for at, line in missing if at == where]
        if lines:
            out += [] if where == "all" else [f"[{where}]"]
            out += ["dtoverlay=", *sorted(lines, key=lambda line: not line.startswith("dtparam="))]
    out += ["[all]", "dtoverlay="]
    return text.rstrip("\n") + "\n" + "\n".join(out) + "\n", [line for _, line in missing]


# Overlays that take a pin or the fan of a board that has its own lines in config.txt
FOREIGN_OVERLAYS = ("gpio-fan", "pwm-gpio-fan", "w1-gpio")
# The other way round: GPIO18 is an output of the side radio on the concentrator boards
STACK_PIN = re.compile(r"\s*dtoverlay=pwm,(?:.*,)?pin=18(?:,|\s*$)")


def _own_boot_lines(config: Path, wanted: list[str], name: str, *, dry_run: bool, backups: Optional[Path],
                    stamp: Optional[Path]) -> tuple[bool, int]:
    from .pi_check import Pi

    with _boot_file(config):
        original = read_boot_file(config)
    text, added = add_boot_lines(original, wanted, Pi().section(), f"oeHoe: the pins, the fan and the clock of the {name}")
    foreign = [line.strip() for line in original.split("\n")
               if re.match(rf"\s*dtoverlay=(?:{'|'.join(FOREIGN_OVERLAYS)})(?:,|\s*$)", line)]
    for line in foreign:
        print(f"Check {config}: '{line}' takes a pin that this board needs; remove that line")
    for line in added:
        print(f"+ {config}: {line}")
    if not added:
        return False, len(foreign)
    if not dry_run:
        with _boot_file(config, backups):
            backup_once(config, backups)
        with _boot_file(config):
            replace_file(config, text)
    return needs_reboot(dry_run, stamp), len(foreign)


def set_boot_files(board_id: str, board: dict[str, Any], gps: Optional[dict[str, Any]], *, config: Optional[Path],
                   cmdline: Optional[Path], dry_run: bool, extra: tuple[tuple[str, str, str], ...] = (),
                   backups: Optional[Path] = None, stamp: Optional[Path] = None) -> tuple[bool, int]:
    """What the board needs in config.txt and cmdline.txt, for the plugin and for the system service alike.

    Returns whether the Pi needs a reboot now, and the number of lines "Check ...": something oeHoe leaves to the
    owner. ``gps``: the GPS of the board, None to leave the UART alone. ``extra``: more settings for every model.
    ``backups``: see ``backup_once``. A ``SetupStop`` when a file cannot be read or written.
    """
    plan = board.get("setup") if isinstance(board.get("setup"), dict) else {}
    cs_gpio = side_radio_cs_gpio(board)
    reboot = False
    checks = 0
    if not plan.get("boot_config", True):
        wanted = [str(line) for line in (plan.get("check") or {}).get("config") or ()]
        if not wanted:
            print("This board keeps its own config.txt: not changed.")
        elif config is None:
            print(f"No config.txt found. Put this in it yourself: {'  '.join(wanted)}")
        else:
            return _own_boot_lines(config, wanted, board.get("name", board_id), dry_run=dry_run, backups=backups, stamp=stamp)
        return reboot, checks
    if config is None:
        print("No config.txt found: switch on SPI and I2C yourself.")
        if cs_gpio is not None:
            print(f"This board needs the chip select of the side radio on GPIO{cs_gpio}: dtoverlay=spi0-2cs,cs1_pin={cs_gpio}")
    else:
        with _boot_file(config):
            text = original = read_boot_file(config)
        for line in filter(STACK_PIN.match, text.split("\n")):
            checks += 1
            print(f"Check {config}: '{line.strip()}' is for the fan of the oeHoe stack; this board uses that pin itself. Remove that line")
        for key, value, comment in (*BOOT_SETTINGS, *extra):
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
            if not dry_run:
                with _boot_file(config, backups):
                    backup_once(config, backups)
                with _boot_file(config):
                    replace_file(config, text)
            reboot = needs_reboot(dry_run, stamp)
    if gps is not None:
        if cmdline is not None:
            with _boot_file(cmdline):
                old = read_boot_file(cmdline)
            new, changed = without_serial_console(old)
            if changed:
                print(f"+ {cmdline}: no serial console (the GPS is on the UART)")
                if not dry_run:
                    with _boot_file(cmdline, backups):
                        backup_once(cmdline, backups)
                    with _boot_file(cmdline):
                        replace_file(cmdline, new)
                reboot = needs_reboot(dry_run, stamp)
        if not dry_run:
            for unit in ("serial-getty@ttyS0.service", "serial-getty@ttyAMA0.service", "serial-getty@serial0.service"):
                subprocess.run(["systemctl", "disable", "--now", unit], check=False, capture_output=True)
    return reboot, checks


def service_boot_files(settings: Path, board_id: str, config: Path, cmdline: Path, backups: Path, stamp: Path, *,
                       dry_run: bool) -> int:
    """The boot files for oeHoe as a system service: ``install/install.sh`` calls this, and does the rest itself.

    The board is the one in the configuration of the service (``settings``), which stays at an update, else
    ``board_id``. With ``gps: false`` there, the UART stays as it is. OpenHop's own installer puts its user in the
    group ``dialout``. Returns 0 when nothing had to change, 10 when the Pi needs a reboot now, and 1 when it went
    wrong; what happened is printed.
    """
    import yaml

    try:
        own = yaml.safe_load(settings.read_text(encoding="utf-8"))
    except (OSError, ValueError, yaml.YAMLError):  # not there yet (a dry run), or not valid: "oehoe-radio check" says so
        own = None
    own = own if isinstance(own, dict) else {}
    try:
        board_id, board = setup_board(str(own.get("board") or board_id))
    except Exception as exc:  # an unknown board id
        print(f"Board profile '{own.get('board') or board_id}' not found: {exc}")
        return 1
    try:
        reboot, _ = set_boot_files(board_id, board, None if own.get("gps") is False else board_gps(board),
                                   config=config if config.exists() else None, cmdline=cmdline if cmdline.exists() else None,
                                   dry_run=dry_run, extra=SERVICE_BOOT_SETTINGS, backups=backups, stamp=stamp)
    except SetupStop as exc:
        print(exc)
        return 1
    return 10 if reboot else 0


def _another_board(dry_run: bool, ask: Callable[[str], str]) -> bool:
    """The stack was chosen on a Pi that oeHoe set up for a concentrator board. Its lines in config.txt drive a pin that
    such a board drives too, so ask first. After a yes the SPI tuning goes: lora-pwr sets the CPU governor there."""
    print("This Pi was set up for another board. This step is only for the oeHoe stack: on another board it can do harm.")
    if dry_run:
        return True
    try:
        answer = ask("Is the oeHoe stack on this Pi now? Type yes to go on: ")
    except EOFError:
        answer = ""
    if answer.strip().lower() != "yes":
        print("Nothing was changed. Choose your own board in the settings of oeHoe.")
        return False
    print(f"- {TUNE_UNIT} (the SPI tuning of the other board)")
    subprocess.run(["systemctl", "disable", "--now", TUNE_UNIT.name], check=False, capture_output=True)
    TUNE_UNIT.unlink(missing_ok=True)
    return True


def run_setup(*, dry_run: bool = False, user: str = "repeater", board_id: Optional[str] = None,
              data: Optional[Path] = None, ask: Callable[[str], str] = input) -> int:
    if os.geteuid() != 0 and not dry_run:
        print("Run this with sudo.")
        return 1
    try:
        with contextlib.nullcontext() if dry_run else one_at_a_time():
            return _setup(dry_run, user, board_id, data, ask)
    except SetupStop as exc:
        print(exc)
        return 1


def _setup(dry_run: bool, user: str, board_id: Optional[str], data: Optional[Path], ask: Callable[[str], str]) -> int:
    try:
        board_id, board = setup_board(board_id, data)
    except SetupStop:
        raise
    except Exception as exc:  # an unknown board id
        print(f"Board profile '{board_id}' not found: {exc}")
        return 1
    print(f"Board profile: {board_id} ({board.get('name', board_id)})")
    plan = board.get("setup") if isinstance(board.get("setup"), dict) else {}
    if plan.get("installer") and TUNE_UNIT.exists() and not _another_board(dry_run, ask):
        return 1
    gps = board_gps(board) if plan.get("boot_config", True) else None
    reboot, checks = set_boot_files(board_id, board, gps, dry_run=dry_run,
                                    config=next((p for p in BOOT_CONFIGS if p.exists()), None),
                                    cmdline=next((p for p in CMDLINES if p.exists()), None))
    changed = False
    if plan.get("modules", True) and ensure_line(MODULES_LOAD, "i2c-dev", dry_run):
        # loaded already, by a line of someone else: nothing waits for a reboot
        changed, reboot = True, reboot if I2C_DEV.exists() else needs_reboot(dry_run)
    changed = drop_polling_limit(dry_run) or changed  # for every board: the setting is oeHoe's own
    if plan.get("tune", True):
        changed = install_tune(dry_run) or changed
    try:
        pwd.getpwnam(user)
    except KeyError:
        print(f"User {user} does not exist: is OpenHop installed?")
        return 1
    if plan.get("installer"):  # services that come with oeHoe; they make groups, so before the groups below
        changed = importlib.import_module(str(plan["installer"])).install(dry_run, reboot, REBOOT_STAMP.exists()) or changed
    elif plan.get("boot_config", True) and (
            extra := [name for name in ("lora-rf", "lora-pwr") if (TUNE_UNIT.parent / f"{name}.service").exists()]):
        checks += 1
        print(f"Check {' and '.join(extra)}: these services are for the oeHoe stack, not for this board. "
              f"Switch them off: sudo systemctl disable --now {' '.join(extra)}")
    groups = tuple(str(g) for g in plan.get("groups", GROUPS))
    for group in groups + (("dialout",) if gps is not None else ()):
        try:
            members = grp.getgrnam(group).gr_mem
        except KeyError:
            print(f"Group {group} does not exist on this system; skipped")
            continue
        if user not in members and pwd.getpwnam(user).pw_gid != grp.getgrnam(group).gr_gid:
            print(f"+ user {user} into group {group}")
            if not dry_run:
                subprocess.run(["usermod", "-a", "-G", group, user], check=True)
            reboot = needs_reboot(dry_run)
    missing = not_there_yet(board, gps) if plan.get("boot_config", True) and not checks else []
    if reboot:
        print("Done. Reboot the Pi to finish: sudo reboot")
    elif REBOOT_STAMP.exists():
        print("The Pi still has to be rebooted for what was set before: sudo reboot" if checks else
              "Everything is set, but the Pi still has to be rebooted: sudo reboot")
    elif missing:
        # set by an older oeHoe that left no word of the reboot, or the settings do not work on this Pi
        names = " and ".join(filter(None, (", ".join(missing[:-1]), missing[-1])))
        print(f"Nothing is left to set, but {names} {'is' if len(missing) == 1 else 'are'} not there. Reboot the Pi: sudo reboot")
        print("Not there after the reboot either? Then switch on SPI, I2C or the serial port yourself: sudo raspi-config, "
              "Interface Options.")
    elif changed:
        print("Done; no reboot needed.")
    elif checks:
        # not "this Pi is ready" right after a line that asks to check something (review of 0.17.4)
        print(f"Nothing changed; see the {'check' if checks == 1 else 'checks'} above.")
    else:
        print("Nothing to do: this Pi is ready for oeHoe. If the page still asks for this step, reboot the Pi: sudo reboot")
    return 0
