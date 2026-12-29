# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Part of the support for the oeHoe stack."""
from __future__ import annotations

import contextlib
import grp
import hashlib
import json
import os
import pwd
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Optional

from ..plugin.setup import SetupStop, one_at_a_time
from . import lora_rf
from .requests import FORMAT

RELEASE = Path(__file__).parent / "release"
HOME = Path("/opt/lora-firmware")
UNITS, SYSUSERS, TMPFILES = Path("/etc/systemd/system"), Path("/etc/sysusers.d"), Path("/etc/tmpfiles.d")
MARKER = Path("/var/lib/lora-rf/bootloader")
KEEP = Path("/var/lib/oehoe-stack")
KEPT = "before"
SERVICES = ("lora-pwr", "lora-rf")
STATES = {"lora-pwr": Path("/run/lora-pwr/state.json"), "lora-rf": Path(lora_rf.STATE_FILE)}
OPENHOP = "openhop-repeater"
I2C = Path("/dev/i2c-1")
WAIT_S = 15.0
READ_S = 75.0
FLASH_TOOL = "stm32flash"
SILENT = "the controller of the RF board does not answer"
SYSTEM_FILES = {"systemd/lora-pwr.service": lambda: UNITS / "lora-pwr.service",
                "systemd/lora-rf.service": lambda: UNITS / "lora-rf.service",
                "systemd/lora-pwr.sysusers": lambda: SYSUSERS / "lora-pwr.conf",
                "systemd/lora-rf.sysusers": lambda: SYSUSERS / "lora-rf.conf",
                "systemd/lora-rf.conf": lambda: TMPFILES / "lora-rf.conf"}


def _run(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(args, check=check, capture_output=True, text=True)


def _version(text: Any) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", str(text or "").split("-")[0]))


def manifest() -> dict[str, Any]:
    try:
        found = json.loads((RELEASE / "manifest.json").read_text(encoding="utf-8"))
        wrong = [name for name, file in found["files"].items()
                 if hashlib.sha256((RELEASE / name).read_bytes()).hexdigest() != file["sha256"]]
        _firmware_of(found)
    except (OSError, ValueError, KeyError, AttributeError, TypeError, AssertionError) as exc:
        raise SetupStop(f"The services of the stack are not whole in this oeHoe ({exc}). Install oeHoe again.") from exc
    if wrong:
        raise SetupStop(f"The services of the stack are not whole in this oeHoe ({', '.join(sorted(wrong))}). Install oeHoe again.")
    return found


def _firmware_of(found: dict[str, Any]) -> dict[str, Any]:
    (firmware_,) = found["firmware"]
    assert firmware_["file"] in found["files"], "a firmware without a checksum"
    return firmware_


def installed() -> Optional[dict[str, Any]]:
    if not (HOME / "lora_pwr").is_dir():
        return None
    try:
        found = json.loads((HOME / "manifest.json").read_text(encoding="utf-8"))
        return found if isinstance(found, dict) else {}
    except (OSError, ValueError):
        return {}


def _home_files(found: dict[str, Any]) -> dict[str, str]:
    out = {name: name[len("host/"):] for name in found["files"] if name.startswith("host/")}
    out.update({name: name for name in found["files"] if name.startswith("licenses/")})
    return dict(out, **{"manifest.json": "manifest.json"})


def _same(path: Path, name: str) -> bool:
    try:
        return path.read_bytes() == (RELEASE / name).read_bytes()
    except OSError:
        return False


def up_to_date(found: dict[str, Any]) -> bool:
    return (all(_same(HOME / target, name) for name, target in _home_files(found).items())
            and all(_same(place(), name) for name, place in SYSTEM_FILES.items()))


def _older(found: dict[str, Any], there: dict[str, Any]) -> list[str]:
    have, ours = there.get("services") or {}, found["services"]
    return [f"{name} {have[name]}" for name in SERVICES if name in have and _version(have[name]) > _version(ours[name])]


def _active(unit: str) -> bool:
    return _run("systemctl", "is-active", "--quiet", unit, check=False).returncode == 0


def _runs_well(name: str, since: float) -> bool:
    try:
        state = json.loads(STATES[name].read_text(encoding="utf-8"))
        return _active(name) and state["format"] == FORMAT and float(state["time_unix_s"]) >= since
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _wait(since: float) -> list[str]:
    until = time.monotonic() + WAIT_S
    while True:
        bad = [name for name in SERVICES if not _runs_well(name, since)]
        if not bad or time.monotonic() >= until:
            return bad
        time.sleep(0.5)


def _say(text: str) -> None:
    with contextlib.suppress(OSError):
        print(text, end="", flush=True)


@contextlib.contextmanager
def _undisturbed() -> Iterator[None]:
    before = {number: signal.signal(number, signal.SIG_IGN)
              for number in (signal.SIGHUP, signal.SIGINT, signal.SIGQUIT, signal.SIGTERM)}
    openhop = _active(OPENHOP)
    try:
        if openhop:
            _run("systemctl", "stop", OPENHOP)
        yield
    finally:
        if openhop:
            _run("systemctl", "start", OPENHOP, check=False)
        for number, handler in before.items():
            signal.signal(number, handler)


def _put(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    new = path.with_name(path.name + ".oehoe-new")
    new.write_bytes(data)
    new.chmod(0o644)
    os.replace(new, path)


def _beside(name: str) -> Path:
    return HOME.with_name(f"{HOME.name}.{name}")


def _stage(found: dict[str, Any]) -> Path:
    new = _beside("new")
    shutil.rmtree(new, ignore_errors=True)
    for name, target in _home_files(found).items():
        place = new / target
        place.parent.mkdir(parents=True, exist_ok=True)
        place.write_bytes((RELEASE / name).read_bytes())
    for path in [new, *new.rglob("*")]:
        path.chmod(0o755 if path.is_dir() else 0o644)
    os.sync()
    return new


def _stop() -> None:
    for name in reversed(SERVICES):
        _run("systemctl", "stop", name, check=False)


def _start() -> None:
    _enable()
    for name in SERVICES:
        _run("systemctl", "restart", name, check=False)


def _swap(new: Path) -> None:
    if HOME.exists():
        kept = HOME / KEPT
        shutil.rmtree(kept, ignore_errors=True)
        kept.mkdir()
        for name, place in SYSTEM_FILES.items():
            if place().exists():
                (kept / Path(name).name).write_bytes(place().read_bytes())
        os.sync()
        HOME.rename(_beside("old"))
    new.rename(HOME)
    for name, place in SYSTEM_FILES.items():
        _put(place(), (RELEASE / name).read_bytes())
    os.sync()


def _back() -> None:
    _stop()
    if HOME.exists():
        shutil.rmtree(HOME)
    _beside("old").rename(HOME)
    for name, place in SYSTEM_FILES.items():
        kept = HOME / KEPT / Path(name).name
        if kept.exists():
            _put(place(), kept.read_bytes())
        else:
            place().unlink(missing_ok=True)
    shutil.rmtree(HOME / KEPT, ignore_errors=True)
    os.sync()
    _start()


def _settle() -> None:
    if not _wait(time.time()):
        shutil.rmtree(_beside("old"), ignore_errors=True)
        return
    print("An earlier installation of the services was cut off: first the version of before comes back")
    try:
        with _undisturbed():
            _back()
    except (OSError, subprocess.CalledProcessError) as exc:
        raise SetupStop(f"That did not work ({_why(exc)}). Reboot the Pi (sudo reboot), then run this again.") from exc


def _why(exc: Exception) -> str:
    return f"{getattr(exc, 'stderr', None) or exc}".strip()


def _users() -> None:
    _run("systemd-sysusers", str(SYSUSERS / "lora-pwr.conf"), str(SYSUSERS / "lora-rf.conf"))
    _run("systemd-tmpfiles", "--create", str(TMPFILES / "lora-rf.conf"))


def _enable() -> None:
    _run("systemctl", "daemon-reload")
    for name in SERVICES:
        _run("systemctl", "enable", name)


def _lacking() -> list[str]:
    def there(what: Any, name: str) -> Any:
        try:
            return what(name)
        except KeyError:
            return None

    out = []
    for name in ("systemd/lora-pwr.sysusers", "systemd/lora-rf.sysusers", "systemd/lora-rf.conf"):
        for line in (RELEASE / name).read_text(encoding="utf-8").splitlines():
            kind, what, *more = shlex.split(line, comments=True) or ("", "")
            if kind == "g" and not there(grp.getgrnam, what):
                out.append(f"the group {what}")
            elif kind == "u" and not there(pwd.getpwnam, what):
                out.append(f"the user {what}")
            elif kind == "m" and what not in getattr(there(grp.getgrnam, more[0]), "gr_mem", ()):
                out.append(f"{what} in the group {more[0]}")
            elif kind == "d" and not Path(what).is_dir():
                out.append(f"the folder {what}")
    return out + [f"the start of {name} with the Pi" for name in SERVICES
                  if _run("systemctl", "is-enabled", "--quiet", name, check=False).returncode]


def _finish(later: bool) -> None:
    print("OpenHop stops for a moment: nothing may be sent meanwhile. This can take two minutes; Ctrl-C does not stop it")
    with _undisturbed():
        bad: list[str] = []
        try:
            _users()
            _enable()
            os.sync()
            lacking = _lacking()
            if not (lacking or later):
                since = time.time()
                _start()
                bad = _wait(since)
        except (OSError, subprocess.CalledProcessError) as exc:
            lacking = [_why(exc)]
        if lacking:
            raise SetupStop(f"The installation of the services is not finished: {', '.join(lacking)}. Run this again.")
        _check(bad)


def install(dry_run: bool, reboot: bool, waiting: bool = False) -> bool:
    found = manifest()
    versions = ", ".join(f"{name} {found['services'][name]}" for name in SERVICES)
    if MARKER.exists() and not up_to_date(found):
        raise SetupStop("An update of the firmware of the RF board is not finished. Finish it first: "
                        f"sudo {sys.argv[0]} firmware")
    if _beside("old").exists() and not (dry_run or reboot or waiting or MARKER.exists()):
        _settle()
    there = installed()
    idle = [name for name in SERVICES if not _active(name)]
    if up_to_date(found):
        if lacking := _lacking():
            print(f"+ finish the installation of the services; still missing: {', '.join(lacking)}")
            if not dry_run:
                _finish(reboot or waiting or not I2C.exists())
            return True
        if not idle or reboot or waiting:
            return False
        print(f"+ start {' and '.join(idle)}")
        if not dry_run:
            since = time.time()
            _start()
            _check(_wait(since))
        return True
    if there and (newer := _older(found, there)):
        print(f"Check the services of the stack: this Pi has {' and '.join(newer)}, newer than this oeHoe ({versions}). Not changed.")
        return False
    if there is None and HOME.exists():
        raise SetupStop(f"{HOME} is there, but it does not hold the services of the stack. Move it away, then run this again.")
    print(f"+ {HOME}: {versions}" + ("" if there is None else " (instead of the version that is there)"))
    if dry_run:
        return True
    try:
        new = _stage(found)
        shutil.rmtree(_beside("old"), ignore_errors=True)
    except OSError as exc:
        raise SetupStop(f"The services could not be put on the card ({exc}). Nothing was changed.") from exc
    print("OpenHop stops for a moment: nothing may be sent meanwhile. This can take two minutes; Ctrl-C does not stop it")
    with _undisturbed():
        bad: list[str] = []
        try:
            _stop()
            _swap(new)
            _users()
            if reboot or not I2C.exists() or (waiting and idle):
                _enable()
                os.sync()
                return True
            since = time.time()
            _start()
            bad = _wait(since)
        except (OSError, subprocess.CalledProcessError) as exc:
            bad = [_why(exc)]
        if bad and there is not None:
            try:
                _back() if _beside("old").exists() else _start()
            except (OSError, subprocess.CalledProcessError) as exc:
                raise SetupStop(f"The new version of the services does not run well ({', '.join(bad)}), and the version that was there "
                                f"could not be put back ({_why(exc)}). Reboot the Pi (sudo reboot), then run this again.") from exc
            raise SetupStop(f"The new version of the services does not run well ({', '.join(bad)}). The version that was there is back. "
                            "See why: journalctl -u lora-pwr -u lora-rf"
                            + (". Or reboot the Pi first (sudo reboot): that was still to be done" if waiting else ""))
        _check(bad)
        shutil.rmtree(_beside("old"), ignore_errors=True)
    print("The services of the stack run")
    return True


def look(path: Any = str) -> list[tuple[str, str, str, str, str]]:
    try:
        text = (RELEASE / "manifest.json").read_text(encoding="utf-8")
        found = json.loads(text)
        ours, firmware_ours = found["services"], _firmware_of(found)["version"]
    except (OSError, ValueError, KeyError, TypeError, AssertionError):
        return []
    try:
        there = json.loads(theirs := Path(path(HOME / "manifest.json")).read_text(encoding="utf-8"))
        same = theirs == text or bool(_older(found, there))
        ours = there["services"] if same else ours
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        same = False
    versions = " and ".join(f"{name} {ours[name]}" for name in SERVICES)
    out = [("services_version", "Services of the stack", "" if same else f"not those of this oeHoe ({versions})", versions, "setup")]
    board, _ = _board_firmware(Path(path(STATES["lora-rf"])))
    if board is not None:
        older = _version(board) < _version(firmware_ours)
        out.append(("firmware_version", "Firmware of the RF board",
                    f"{board}; this oeHoe has {firmware_ours}" if older else "", board, "firmware"))
    return out


def _check(bad: list[str]) -> None:
    if bad:
        raise SetupStop(f"Not running well: {', '.join(bad)}. See why: journalctl -u lora-pwr -u lora-rf")


def _board_firmware(path: Optional[Path] = None) -> tuple[Optional[str], str]:
    state, why = lora_rf.read_state(path or STATES["lora-rf"], time.time())
    if why:
        return None, why
    fields = lora_rf.record(state, lora_rf.IDENTITY)
    parts = [fields.get(key) for key in ("fw_major", "fw_minor", "fw_patch")]
    if not all(isinstance(part, int) for part in parts):
        return None, SILENT
    return ".".join(map(str, parts)), ""


def _wait_for_version() -> str:
    until = time.monotonic() + READ_S
    there, why = _board_firmware()
    if there is None and why == SILENT:
        _say("Waiting until lora-rf has read the version of the firmware on the RF board: at most a minute\n")
        while there is None and why == SILENT and time.monotonic() < until:
            time.sleep(0.5)
            there, why = _board_firmware()
    if there is None:
        raise SetupStop(f"The firmware on the RF board is not known: {why}. Nothing was changed.")
    return there


def _unfinished() -> Optional[str]:
    try:
        return MARKER.read_text(encoding="utf-8", errors="replace").strip()
    except FileNotFoundError:
        return None
    except OSError:
        return ""


def _tool(*args: str) -> int:
    log = KEEP / "firmware.log"
    with log.open("ab") as out, log.open("rb") as seen:
        seen.seek(0, os.SEEK_END)
        job = subprocess.Popen(["/usr/bin/python3", "-u", "-sE", "-m", "lora_rf.update", "--i2c", str(I2C), *args], cwd=HOME,
                               stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        while True:
            ended = job.poll()
            _say(seen.read().decode("utf-8", "replace"))
            if ended is not None:
                return ended
            time.sleep(0.2)


def _backups() -> list[str]:
    return sorted(path.name for path in (KEEP / "backups").glob("config-*.bin") if re.match(r"config-[0-9a-f]{24}-", path.name))


def _backup_of_this_update() -> Optional[Path]:
    try:
        before = json.loads((KEEP / "started.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    made = [name for name in _backups() if name not in before]
    return KEEP / "backups" / made[0] if made else None


def _to_do(there: str, ours: str) -> bool:
    _say(f"On the RF board: firmware {there}. In this oeHoe: {ours}.\n")
    if _version(there) > _version(ours):
        raise SetupStop("The board has a newer version. Nothing was changed.")
    return _version(there) < _version(ours)


def _load(found: dict[str, Any], image: Path, unfinished: Optional[str]) -> bool:
    ours = _firmware_of(found)
    args = ["--backup", str(KEEP / "backups")]
    writing = unfinished is not None and not unfinished.startswith("bootloader")
    if unfinished is not None and not writing:
        if _tool("--back"):
            return False
        if not _to_do(_wait_for_version(), ours["version"]):
            return True
    if writing:
        args += ["--board", ours["board"]]
        if backup := _backup_of_this_update():
            args += ["--restore", str(backup)]
    else:
        _put(KEEP / "started.json", json.dumps(_backups()).encode())
        os.sync()
    if _tool(*args, str(image)):
        return False
    (KEEP / "started.json").unlink(missing_ok=True)
    return True


def firmware(*, yes: bool = False, ask: Any = input) -> int:
    if os.geteuid() != 0:
        print("Run this with sudo.")
        return 1
    again = f"sudo {sys.argv[0]} firmware"
    try:
        with one_at_a_time():
            there = installed()
            if there is None:
                raise SetupStop("This is for the RF board of the oeHoe stack, and its services are not on this Pi. Is the stack on it? "
                                "Choose its board profile in the settings of oeHoe, and run the command that the page gives.")
            found = manifest()
            ours = _firmware_of(found)
            if not up_to_date(found):
                raise SetupStop("The services on this Pi are newer than this oeHoe. Update oeHoe first." if _older(found, there) else
                                f"The services on this Pi are not those of this oeHoe. First: sudo {sys.argv[0]} setup")
            unfinished = _unfinished()
            if unfinished is None:
                if not _to_do(_wait_for_version(), ours["version"]):
                    print("Nothing to do.")
                    return 0
            if shutil.which(FLASH_TOOL) is None:
                raise SetupStop("The program that writes the firmware is missing. Install it, then run this again: "
                                f"sudo apt install {FLASH_TOOL}")
            data = (RELEASE / ours["file"]).read_bytes()
            if hashlib.sha256(data).hexdigest() != found["files"][ours["file"]]["sha256"]:
                raise SetupStop("The firmware in this oeHoe changed just now. Run this again.")
            KEEP.mkdir(mode=0o700, parents=True, exist_ok=True)
            image = KEEP / "firmware.bin"
            image.write_bytes(data)
            print("An update was cut off. It goes on now." if unfinished is not None else
                  "The settings and the measurements of the board stay. OpenHop stops meanwhile, for about a minute.")
            print("Keep the power on until this is done. Without power at the wrong moment, only the maker can repair the board.")
            if not yes and ask("Type yes to go on: ").strip().lower() != "yes":
                print("Nothing was changed.")
                return 1
            print("Ctrl-C does not stop it from here")
            with _undisturbed():
                done = _load(found, image, unfinished)
    except (SetupStop, OSError) as exc:
        _say(f"{exc}\n")
        return 1
    _say(f"The firmware of the RF board is up to date. What was done: {KEEP}/firmware.log\n" if done else
         f"The update did not finish. Leave the power on and run this again: {again}\n")
    return 0 if done else 1
