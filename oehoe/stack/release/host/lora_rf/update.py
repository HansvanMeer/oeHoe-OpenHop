# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Part of the support for the oeHoe stack."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import zlib
from dataclasses import dataclass, field
from pathlib import Path

from . import lock
from . import protocol as p
from .board import (BOOTLOADER_ARG, CAP_TX_ENABLED, CAP_WDT_TEST, CMD_BOOTLOADER, CMD_CALIBRATION_OFF, CMD_RESTART,
                    CMD_SAVE, FAULT_SETTINGS, RESULTS, STATE_CALIBRATION, BoardError, RfBoard, SETTINGS_RECORDS,
                    find_active_label)
from .flasher import PAGE, FlashError
from .records import build_text

CODE_START = 0x08000000
CODE_MAX = 0xE000
CONFIG_START = 0x0800E000
CONFIG_LEN = 0x2000
SETTINGS_MAGIC = b"LFIN"
STORE_PAGE = 0x800
STORE_HEADER = 16
STORE_FORMAT = 1
HEADER_OFFSET = 0xC0
HEADER_MAGIC = b"LFHD"
HEADER_LEN = 48
FIND_FIRMWARE_S = 2.0
FIRST_PAUSES_S = (0.0, 0.5)
AFTER_COMMAND_PAUSES_S = (1.0, 1.0, 2.0, 4.0, 8.0)
AGAIN_PAUSES_S = (1.0, 2.0, 4.0, 8.0)
CANARY_LEN = 256
START_S = 3.0
SAVE_WAIT_S = 45.0
ALIVE_COUNTS_PER_S = 10


class UpdateError(Exception):
    pass


@dataclass
class FirmwareFile:
    data: bytes
    board_kind: int
    board_rev_code: int
    rev: tuple
    radios: int
    id_expected: int
    fw: tuple
    proto: tuple
    tx_enabled: bool
    build: int
    name: str
    wdt_test: bool = False
    flags: int = 0


@dataclass
class Outcome:
    fw_before: tuple | None = None
    fw_after: tuple | None = None
    backup: Path | None = None
    settings_json: Path | None = None
    config_restored: bool = False
    written_back: list = field(default_factory=list)
    saved: bool = False
    clipped: list = field(default_factory=list)
    not_saved: list = field(default_factory=list)
    notes: list = field(default_factory=list)


def parse_firmware(data: bytes) -> FirmwareFile:
    if len(data) > CODE_MAX:
        raise UpdateError(f"the file is {len(data)} bytes, more than {CODE_MAX}: it would overwrite the settings and "
                          "the calibration values")
    h = data[HEADER_OFFSET:HEADER_OFFSET + HEADER_LEN]
    if len(h) != HEADER_LEN or h[0:4] != HEADER_MAGIC or h[4] != 1:
        raise UpdateError("no firmware for the RF board: the header LFHD at 0xC0 is missing")
    name = h[24:48].split(b"\0")[0].decode("ascii", "replace")
    return FirmwareFile(data=bytes(data), board_kind=h[5], board_rev_code=h[6],
                        rev=(h[7], h[8], chr(h[9]) if h[9] else ""), radios=h[10], id_expected=h[11],
                        fw=(h[12], h[13], h[14]), proto=(h[15], h[16]), tx_enabled=bool(h[17] & 1),
                        build=int.from_bytes(h[20:24], "little"), name=name, wdt_test=bool(h[17] & 2), flags=h[17])


def _v(t: tuple) -> str:
    return ".".join(map(str, t))


def _wait(cond, timeout_s: float, sleep, now, step: float = 0.1) -> bool:
    end = now() + timeout_s
    while True:
        if cond():
            return True
        if now() >= end:
            return False
        sleep(step)


def _confirmed(fw: FirmwareFile, board_name: str | None, why: str) -> None:
    if board_name != fw.name:
        raise UpdateError(f"{why}; not written. If you are sure that this is a {fw.name}, confirm it with --board "
                          f"'{fw.name}'")


def check_board(fw: FirmwareFile, label, id_pin: int | None, board_kind_rev: tuple | None, board_name: str | None,
                log=print) -> None:
    if label is not None:
        if (label.board_kind, label.board_rev_code) != (fw.board_kind, fw.board_rev_code):
            raise UpdateError(f"the OTP label says {label.name} (kind {label.board_kind}, revision code "
                              f"{label.board_rev_code}), the file is for {fw.name} (kind {fw.board_kind}, revision "
                              f"code {fw.board_rev_code}); not written")
        log(f"board according to the OTP label: {label.name}")
        return
    if id_pin is None:
        _confirmed(fw, board_name, "no firmware and no OTP label: it is not possible to tell which board this is")
        return
    if id_pin != fw.id_expected:
        raise UpdateError(f"the id pin reads {id_pin}, the file expects {fw.id_expected}: another board; not written")
    if board_kind_rev != (fw.board_kind, fw.board_rev_code):
        _confirmed(fw, board_name, f"the firmware on the board says kind {board_kind_rev[0]}, revision code "
                                   f"{board_kind_rev[1]}, the file is for kind {fw.board_kind}, revision code "
                                   f"{fw.board_rev_code}, and there is no OTP label")


def _busy(board: RfBoard) -> bool:
    try:
        return board.status().busy_saving
    except BoardError:
        return True


def _save(board: RfBoard, sleep, now) -> None:
    st0 = board.status()
    board.command(CMD_SAVE)
    code, _, result, _ = board.last_command()
    if code != CMD_SAVE or result != 0:
        raise UpdateError(f"saving refused: result {result} ({RESULTS.get(result, '?')})")

    def done() -> bool:
        try:
            st = board.status()
        except BoardError:
            return False
        if _restarted(st0, st):
            raise UpdateError("the controller restarted while saving (the watchdog?): the settings may not have been "
                              "saved; "
                              "try again")
        return not st.busy_saving and (st.save_count != st0.save_count or st.last_write_result == 10)

    if not _wait(done, SAVE_WAIT_S, sleep, now, step=0.2):
        raise UpdateError("saving stays busy")
    st = board.status()
    if st.save_count == st0.save_count or not st.from_flash:
        raise UpdateError(f"saving failed: result {st.last_write_result} ({RESULTS.get(st.last_write_result, '?')})")


def _restarted(st0, st1) -> bool:
    return st1.uptime_s < st0.uptime_s or ((st1.alive_counter - st0.alive_counter) & 0xFFFF) > 0x8000


def _check_clock(board: RfBoard, sleep, now) -> None:
    for attempt in range(2):
        t0, st0 = now(), board.status()
        sleep(1.0)
        t1, st1 = now(), board.status()
        if not _restarted(st0, st1):
            break
        if attempt == 1:
            raise UpdateError("the controller restarted twice during the clock check (the watchdog?); try again, and "
                              "otherwise switch the board off and on once (RF_EN)")
    h0, h1 = st0.alive_counter, st1.alive_counter
    want = (t1 - t0) * ALIVE_COUNTS_PER_S
    got = (h1 - h0) & 0xFFFF
    if not 0.7 * want <= got <= 1.3 * want:
        raise UpdateError(f"the clock of the controller is not right: {got} counts in {t1 - t0:.1f} s, expected about "
                          f"{want:.0f}. Switch the board off and on once (RF_EN)")


def _short(e: Exception) -> str:
    lines = [r for r in str(e).strip().splitlines() if r.strip()]
    return lines[-1].strip() if lines else type(e).__name__


def ask_bootloader(flasher, pauses, sleep) -> tuple:
    error = ""
    for pause in pauses:
        if pause:
            sleep(pause)
        try:
            return flasher.read_otp(), ""
        except FlashError as e:
            error = _short(e)
    return None, error


class Marker:
    def __init__(self, path, log, notes: list, who: str = "update"):
        self.path, self.log, self.notes, self.who = path, log, notes, who
        self.not_set = False

    def _write(self, state: str, why: str) -> str:
        try:
            done = lock.set_marker(self.path, f"{state}: {why} ({self.who}, since "
                                             f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}, pid "
                                             f"{os.getpid()})")
            return "" if done else f"the directory {Path(self.path).parent} is missing"
        except OSError as e:
            return str(e)

    def set(self, why: str, must: bool, keep: bool = False) -> None:
        if self.path is None:
            return
        if keep and lock.marker_state(self.path) is not None:
            return
        why_not = self._write(BOOTLOADER, why)
        if not why_not:
            return
        if must:
            raise UpdateError(f"the marker {self.path} cannot be set ({why_not}). Without a marker the services would "
                              "confuse a bootloader that stays. Nothing has changed. Set up the directory with "
                              "systemd/lora-rf.conf and put the user in the group i2c; when the "
                              "services do not run here, it can be done with --marker none")
        self.not_set = True
        self._note(f"the marker {self.path} cannot be set ({why_not}): the services can then confuse the bootloader "
                   "when this stops")

    def writing(self) -> None:
        if self.path is None or self.not_set:
            return
        why_not = self._write(WRITING, "the firmware is being written; going back is only possible with the update")
        if why_not:
            raise UpdateError(f'the marker {self.path} cannot be set to "{WRITING}" ({why_not}), so nothing was '
                              "erased: without that state --back could start half a firmware after an interrupted "
                              "write. Put the user in the group i2c and set up the directory with "
                              "systemd/lora-rf.conf")

    def text(self) -> str | None:
        if self.path is None:
            return None
        try:
            return lock.marker_text(self.path)
        except OSError as e:
            raise UpdateError(f"the marker {self.path} cannot be read ({e}). When no update is running, remove it by "
                              "hand; then run the update with the file") from e

    def clear(self) -> None:
        if self.path is None:
            return
        try:
            lock.clear_marker(self.path)
        except OSError as e:
            self._note(f"the marker {self.path} cannot be cleared ({e}): the services then leave the controller alone; "
                       "remove it by hand")

    def _note(self, text: str) -> None:
        self.log(f"note: {text}")
        self.notes.append(text)


RF_OFF_AND_ON = "python3 -m lora_pwr rf-en restart --nothing-transmits"
BOOTLOADER = "bootloader"
WRITING = "writing"
STOP_SERVICES = ("When the services lora-pwr and lora-rf run, stop them first (sudo systemctl stop lora-rf, then sudo "
                 "systemctl stop lora-pwr) and start them only when the firmware runs again: RF can only be switched "
                 "off and on by hand without lora-pwr")
FRESH_BOARD = ("Is it a fresh board (that never had firmware), then it is in the bootloader without a marker, "
               "and the running services lora-pwr and lora-rf confuse it every second")
RECOVER = lock.RECOVER


def _why_no_bootloader(board: RfBoard, count_before: int, sent: bool, marker: Marker) -> tuple:
    if not board.answers():
        return ("silent", "after the command neither a bootloader nor firmware answers on 0x56. Nothing was erased or "
                          f"written: switch RF off and on once ({RF_OFF_AND_ON}; then the firmware that is there "
                          f"starts), go back with {RECOVER} (which also clears the marker) and try again. "
                          f"{STOP_SERVICES}. If stm32flash never works on this bus, use the software I2C (i2c-gpio)",
                          None)
    try:
        code, _, result, count = board.last_command()
    except BoardError as e:
        return ("unreadable", "after the command no bootloader answers; the firmware answers, but COMMAND cannot be "
                              f"read ({e}). Nothing was erased or written: switch RF off and on once "
                              f"({RF_OFF_AND_ON}), go back with {RECOVER} and try again. {STOP_SERVICES}", None)
    if (code, count) == (0, 0) and count_before != 0:
        marker.clear()
        return ("restart", "the controller restarted, but in the firmware and not in the bootloader. Nothing has "
                           "changed; "
                           "try again", None)
    if count == count_before:
        marker.clear()
        return ("not received", "the bootloader command did not arrive" +
                ("" if sent else " (NACK or timeout)") +
                (", or the controller restarted in the firmware" if count == 0 else "") +
                "; the firmware runs and nothing has changed: try again", None)
    if code == CMD_BOOTLOADER and result != 0:
        marker.clear()
        return ("refused", f"the firmware does not go to the bootloader: result {result} ({RESULTS.get(result, '?')}); "
                           "is radio A transmitting (stop meshtasticd or openHop), is calibration mode on, or is the "
                           "controller busy saving? Nothing has changed; try again", result)
    return ("accepted", "the firmware accepted the command but did not go to the bootloader; it may still do so (after "
                        "saving). Nothing was erased or written. The marker stays: switch RF off and on once "
                        f"({RF_OFF_AND_ON}), go back with {RECOVER} and try again. {STOP_SERVICES}", result)


def to_bootloader(board: RfBoard, flasher, marker: Marker, log, sleep, host: bool = True) -> tuple:
    if host:
        board.host_alive()
    count_before = board.last_command()[3]
    marker.set("to the bootloader", must=True)
    sent = board.command_once(CMD_BOOTLOADER, *BOOTLOADER_ARG)
    if not sent:
        log("the bootloader command got no ACK; it may have arrived after all: not sent again")
    otp, error = ask_bootloader(flasher, AFTER_COMMAND_PAUSES_S, sleep)
    if otp is not None:
        return otp, None
    log(f"no bootloader answers after the command, not even after {len(AFTER_COMMAND_PAUSES_S)} attempts ({error})")
    return None, _why_no_bootloader(board, count_before, sent, marker)


def _back_to_firmware(board: RfBoard, flasher, marker: Marker, sleep, now) -> str:
    try:
        flasher.go(CODE_START)
    except FlashError as e:
        return (f"going back to the old firmware failed ({_short(e)}); it is still there: switch RF off and on once, "
                "or run the update again")
    if _wait(board.answers, START_S, sleep, now):
        marker.clear()
        return "the old firmware runs again (nothing had been erased yet)"
    return "after Go the old firmware does not answer; switch RF off and on once (nothing had been erased yet)"


def saved_settings(config: bytes | None) -> dict | None:
    if config is None:
        return None
    best = None
    for start in (0, STORE_PAGE):
        page = bytes(config[start:start + STORE_PAGE])
        if len(page) < STORE_HEADER:
            continue
        seq = int.from_bytes(page[4:8], "little")
        form = int.from_bytes(page[8:10], "little")
        n = int.from_bytes(page[10:12], "little")
        if (page[0:4] != SETTINGS_MAGIC or seq in (0, 0xFFFFFFFF) or form != STORE_FORMAT
                or n > STORE_PAGE - STORE_HEADER):
            continue
        content = page[STORE_HEADER:STORE_HEADER + n]
        if len(content) != n or zlib.crc32(page[0:12] + content) != int.from_bytes(page[12:16], "little"):
            continue
        if best is None or seq > best[0]:
            best = (seq, content)
    if best is None:
        return None
    content, records, pos = best[1], {}, 0
    while pos < len(content):
        if len(content) - pos < 2:
            return None
        rid, n = content[pos], content[pos + 1]
        pos += 2
        if len(content) - pos < n:
            return None
        if rid in SETTINGS_RECORDS and n == p.record_length(rid):
            records[rid] = content[pos:pos + n]
        pos += n
    return records


def backup_uid(path: Path) -> str | None:
    m = re.match(r"config-([0-9a-f]{24})-", path.name)
    return m[1] if m else None


def _of_another_board(restore_uid: str | None, uid: bytes) -> str:
    if restore_uid in (None, uid.hex()):
        return ""
    return f"the backup is of another board: {restore_uid}, and this is {uid.hex()}"


def _backup(flasher, restore, no_backup, before, backup_dir: Path, uid, stamp, out, log):
    if restore is not None:
        log("the given backup will be put back")
        return bytes(restore)
    if no_backup:
        log("note: no backup of the settings and calibration values")
        out.notes.append("no backup")
        return None
    try:
        config = flasher.read(CONFIG_START, CONFIG_LEN)
    except Exception as e:
        raise UpdateError(f"pages 28 to 31 cannot be read ({e}). A save that was interrupted can cause that (an ECC "
                          "error in the bootloader). Nothing was written; to go on without a backup on purpose: "
                          "--no-backup") from e
    if before is not None and (before[0].from_flash or before[0].save_count > 0):
        if config[0:4] != SETTINGS_MAGIC and config[0x800:0x804] != SETTINGS_MAGIC:
            raise UpdateError("the backup holds no record with settings, while the firmware did save them: not written")
    out.backup = backup_dir / f"config-{uid.hex() if uid else 'unknown'}-{stamp}.bin"
    out.backup.write_bytes(config)
    log(f"backup of the settings and calibration values: {out.backup}")
    return config


def _write(flasher, image: bytes, erase_len: int, log, out) -> None:
    flasher.erase(CODE_START, PAGE)
    rest = len(image) - PAGE
    if rest > 0:
        flasher.write(image[PAGE:], CODE_START + PAGE, erase_len=max(erase_len, len(image)) - PAGE)
    flasher.write(image[:PAGE], CODE_START)
    if rest > 0:
        n = min(CANARY_LEN, rest)
        if flasher.read(CODE_START + PAGE, n) != image[PAGE:PAGE + n]:
            text = "stm32flash erased more than asked: everything written in one go, without page 0 last"
            log(f"note: {text}")
            if text not in out.notes:
                out.notes.append(text)
            flasher.write(image, CODE_START, erase_len=max(erase_len, len(image)))


def _start(board: RfBoard, flasher, fw: FirmwareFile, m: Marker, out: Outcome, sleep, now) -> None:
    flasher.go(CODE_START)
    if not _wait(board.answers, START_S, sleep, now):
        raise UpdateError("the firmware does not answer after the start (Go); switch the board off and on once (RF_EN)")
    m.clear()

    def check_identity() -> None:
        ident = board.identity()
        out.fw_after = ident.fw
        if ident.fw != fw.fw or ident.build != fw.build:
            raise UpdateError(f"the firmware reports {_v(ident.fw)} (build {build_text(ident.build)}), the file is "
                              f"{_v(fw.fw)} (build {build_text(fw.build)})")
        tx_now_enabled = bool(ident.capabilities & CAP_TX_ENABLED)
        if fw.proto >= (1, 3) and tx_now_enabled != fw.tx_enabled:
            def text(on: bool) -> str:
                return "on" if on else "off"
            raise UpdateError(f"the firmware reports {_v(ident.fw)} with the transmit amplifier {text(tx_now_enabled)} "
                              "(IDENTITY "
                              f"capability bit 3), the file is {_v(fw.fw)} with the transmit amplifier "
                              f"{text(fw.tx_enabled)} (flag in the header): the "
                              "same version and build, but not the file; run the update again with the same file")

    check_identity()
    board.command(CMD_RESTART)
    sleep(0.2)
    if not _wait(board.answers, START_S, sleep, now):
        raise UpdateError("the firmware does not answer after the restart; switch the board off and on once (RF_EN)")
    code, _, result, _ = board.last_command()
    if code == CMD_RESTART and result == 7:
        raise UpdateError("the firmware refuses to restart (result 7): it is busy saving or writing a label; try again "
                          "in a moment")
    if code == CMD_RESTART:
        raise UpdateError(f"the firmware accepted the restart but did not restart (result {result}, "
                          f"{RESULTS.get(result, '?')}); switch the board off and on once (RF_EN)")
    check_identity()
    _check_clock(board, sleep, now)


def update(board: RfBoard, flasher, data: bytes, backup_dir: Path, *, restore: bytes | None = None,
           restore_uid: str | None = None, no_backup: bool = False, board_name: str | None = None,
           test_build: bool = False, marker=lock.MARKER, log=print, sleep=time.sleep, now=time.monotonic) -> Outcome:
    fw = parse_firmware(data)
    out = Outcome()
    if restore is not None and len(restore) != CONFIG_LEN:
        raise UpdateError(f"the backup is {len(restore)} bytes, not {CONFIG_LEN}")
    if fw.wdt_test and not test_build:
        raise UpdateError("this file is a test build for the watchdog: with it the controller restarts "
                          "about every 10 s, and it is never shipped. Only with --test-build")
    if fw.flags & ~0x03 and not test_build:
        raise UpdateError(f"this file has build flags 0x{fw.flags:02X} that the tool does not know (a test build?): "
                          "only with --test-build")
    flasher.check_version()
    log(f"file: firmware {_v(fw.fw)} for {fw.name}, {len(data)} bytes"
        + ("" if fw.tx_enabled else " (transmitting off in this firmware)")
        + (" (test build for the watchdog)" if fw.wdt_test else ""))
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")

    m = Marker(marker, log, out.notes)
    before = None
    uid = None
    from_firmware = False
    otp, error = ask_bootloader(flasher, FIRST_PAUSES_S, sleep)
    firmware = False
    if otp is None:
        log(f"stm32flash finds no bootloader ({error}); now the firmware. If it runs, it refused the commands of "
            "stm32flash and only counted them (STATUS, refused_write_count)")
        firmware = _wait(board.answers, FIND_FIRMWARE_S, sleep, now, step=0.5)
    if otp is not None:
        log("the controller is in the bootloader already (empty, or an earlier attempt that was not finished): the "
            "firmware "
            "was asked nothing")
        m.set("the controller was in the bootloader already", must=False, keep=True)
    elif firmware:
        info = board.board_info()
        check_board(fw, board.otp_label(), info.id_pin, (info.board_kind, info.board_rev_code), board_name, log)
        ident = board.identity()
        out.fw_before = ident.fw
        if ident.capabilities & CAP_WDT_TEST:
            log("there is a test build for the watchdog on the board (restarts about every 10 s): when such a restart "
                "falls in a step, the tool stops; then just start again")
        uid = board.uid()
        if restore is not None and _of_another_board(restore_uid, uid):
            raise UpdateError(f"{_of_another_board(restore_uid, uid)}. Nothing was written")
        status_before = board.status()
        settings_before = board.settings()
        before = (status_before, settings_before)
        out.settings_json = backup_dir / f"settings-{uid.hex()}-{stamp}.json"
        out.settings_json.write_text(json.dumps({
            "uid": uid.hex(), "board": info.name, "firmware": _v(ident.fw), "build": build_text(ident.build),
            "from_flash": status_before.from_flash, "save_count": status_before.save_count,
            "records": {f"0x{r:02X}": settings_before[r].hex() for r in SETTINGS_RECORDS},
        }, indent=1) + "\n", encoding="utf-8")
        log(f"board: {info.name}, firmware {_v(ident.fw)}; settings in {out.settings_json}")
        if _busy(board):
            log("the controller is busy saving: waiting until that is done")
            if not _wait(lambda: not _busy(board), SAVE_WAIT_S, sleep, now, step=0.2):
                raise UpdateError("the controller stays busy saving; try again later")
        if board.status().state == STATE_CALIBRATION:
            log("calibration mode is on: switched off (after the update the controller starts without it anyway)")
        board.command(CMD_CALIBRATION_OFF)
        otp, why = to_bootloader(board, flasher, m, log, sleep)
        if otp is None:
            raise UpdateError(why[1])
        from_firmware = True
        log("the bootloader answers")
    else:
        log("no bootloader and no firmware that answers: a few more times with stm32flash")
        otp, error = ask_bootloader(flasher, AGAIN_PAUSES_S, sleep)
        if otp is None:
            raise UpdateError(f"neither a bootloader ({error}) nor firmware answers on 0x56. Is RF on (RF_EN)? "
                              f"{FRESH_BOARD}. Otherwise switch RF off and on once ({RF_OFF_AND_ON}) and run the "
                              f"update again. {STOP_SERVICES}. If stm32flash never works on this bus, use the software "
                              "I2C (i2c-gpio)")
        log("the bootloader answers")
        m.set("the controller was in the bootloader", must=False, keep=True)
    if before is None:
        out.notes.append("no settings from before the update")
        check_board(fw, find_active_label(otp), None, None, board_name, log)
    if restore is not None and before is not None:
        before = (before[0], None)
    if restore is not None and restore_uid is None:
        out.notes.append("the name of the backup does not say of which board it is (config-<uid>-<time>.bin): its "
                         "calibration values and its record for full power only count for the board that they were "
                         "measured on")

    try:
        config = _backup(flasher, restore, no_backup, before, backup_dir, uid, stamp, out, log)
        m.writing()
    except BaseException as e:
        if not from_firmware:
            raise
        sentence = _back_to_firmware(board, flasher, m, sleep, now)
        log(sentence)
        if isinstance(e, UpdateError):
            raise UpdateError(f"{e}. {sentence[0].upper()}{sentence[1:]}") from e
        raise

    log("writing: from now on the old firmware is erased. If it stops, leave the power on and run the update again "
        "with the same file")
    try:
        _write(flasher, fw.data, CODE_MAX, log, out)
        log("firmware written and read back (page 0 last)")

        if config is not None and flasher.read(CONFIG_START, CONFIG_LEN) != config:
            log("the settings and calibration values are not equal to the backup: the whole flash again, with the "
                "backup")
            full = fw.data + b"\xff" * (CONFIG_START - CODE_START - len(fw.data)) + config
            _write(flasher, full, len(full), log, out)
            if flasher.read(CONFIG_START, CONFIG_LEN) != config or flasher.read(CODE_START, len(fw.data)) != fw.data:
                raise UpdateError(f"putting back the backup failed; it is in {out.backup}. The firmware was not "
                                  "started: leave the power on and try again with --restore")
            out.config_restored = True
    except FlashError as e:
        where = f"; the backup of the settings is in {out.backup}" if out.backup else ""
        raise UpdateError(f"{e}. The writing is not finished, and the old firmware is erased: leave the power on and "
                          f"run the update again with the same file{where} (--back is no longer possible)") from e

    _start(board, flasher, fw, m, out, sleep, now)

    saved = saved_settings(config)
    status = board.status()
    if not status.from_flash and saved:
        log("the new firmware did not load the saved settings (STATUS flag 6 off): write the saved values from the "
            "backup and save them again")
        for r in SETTINGS_RECORDS:
            if r in saved:
                if board.write_checked(r, saved[r]) == 1:
                    out.clipped.append(r)
                out.written_back.append(r)
        _save(board, sleep, now)
        out.saved = True
        status = board.status()
    if before is not None and before[1] is not None:
        settings_before = before[1]
        current = board.settings()
        for r in SETTINGS_RECORDS:
            if current[r] == settings_before[r] or r in out.clipped:
                continue
            if saved is not None and saved.get(r) == settings_before[r]:
                out.clipped.append(r)
            else:
                out.not_saved.append(r)
        if out.not_saved:
            why = ("not saved" if saved is not None or not before[0].from_flash
                   else "not saved, or clipped differently (cannot be told without a backup)")
            out.notes.append(f"different from before the update and {why}, so not put back, just like "
                             "after a restart: " + ", ".join(f"0x{r:02X}" for r in out.not_saved)
                             + f" (the values from before the update are in {out.settings_json})")
    if out.clipped:
        out.notes.append("the new firmware clips " + ", ".join(f"0x{r:02X}" for r in sorted(out.clipped))
                         + " differently from the previous one")
    if status.faults_now & FAULT_SETTINGS:
        where = f"; the values from before the update are in {out.settings_json}" if out.settings_json else ""
        raise UpdateError("fault 6: the new firmware does not load the saved settings (not valid), and without a "
                          "backup with a valid record they cannot be put back: the controller runs with the default "
                          "values. "
                          f"Set them again and save them{where}")
    if restore is not None and _of_another_board(restore_uid, board.uid()):
        raise UpdateError(f"the new firmware runs, but {_of_another_board(restore_uid, board.uid())}. Put back the "
                          "backup of this board with --restore")
    expect_flash = (before is not None and before[0].from_flash) or out.saved or restore is not None
    if expect_flash and not status.from_flash:
        out.notes.append("the settings are not in the flash (STATUS flag 6 off)")
    if fw.wdt_test:
        out.notes.append("test build for the watchdog: the controller now restarts about every 10 s (STATUS reset "
                         "cause bit "
                         "3, event 5); go back with the normal firmware")
    log(f"firmware {_v(fw.fw)} runs; settings " + ("from the flash" if status.from_flash else "at their defaults"))
    return out


def back(board: RfBoard, flasher, *, marker=lock.MARKER, log=print, sleep=time.sleep,
         now=time.monotonic) -> Outcome:
    out = Outcome()
    m = Marker(marker, log, out.notes, who="update --back")
    flasher.check_version()
    state = m.text()
    after_erase = state is not None and not state.startswith(BOOTLOADER)
    how_far = (f"the update stopped while writing ({state})" if after_erase and state.startswith(WRITING)
               else f'the marker does not say how far the update came ("{state}")')
    otp, error = ask_bootloader(flasher, FIRST_PAUSES_S, sleep)
    if otp is None:
        log(f"stm32flash finds no bootloader ({error}); now the firmware")
        if _wait(board.answers, FIND_FIRMWARE_S, sleep, now, step=0.5):
            ident = board.identity()
            out.fw_after = ident.fw
            if after_erase:
                raise UpdateError(f"firmware {_v(ident.fw)} answers, but {how_far}: maybe half a firmware is running. "
                                  "Run the update again with the file; until then the marker stays")
            m.clear()
            log(f"firmware {_v(ident.fw)} runs "
                "already: nothing started" + ("" if marker is None else ", the marker is cleared"))
            return out
        log("no bootloader and no firmware that answers: a few more times with stm32flash")
        otp, error = ask_bootloader(flasher, AGAIN_PAUSES_S, sleep)
        if otp is None:
            raise UpdateError(f"neither a bootloader ({error}) nor firmware answers on 0x56. Is RF on (RF_EN)? "
                              f"{FRESH_BOARD}. Otherwise switch RF off and on once ({RF_OFF_AND_ON}) and try again. "
                              f"{STOP_SERVICES}")
    log("the bootloader answers")
    if after_erase:
        raise UpdateError(f"{how_far}: there can be half a firmware in the flash, so nothing was started. The "
                          "controller "
                          "stays in the bootloader: leave the power on and run the update again with the file")
    m.set("the controller is in the bootloader", must=False, keep=True)
    try:
        fw = parse_firmware(flasher.read(CODE_START, HEADER_OFFSET + HEADER_LEN))
    except UpdateError:
        raise UpdateError("there is no firmware in the flash: the header LFHD at 0xC0 is missing (it is empty, or "
                          "the update stopped after the erase). The controller stays in the bootloader: run the update "
                          "with "
                          "the file") from None
    log(f"in the flash is firmware {_v(fw.fw)} for {fw.name}: starting it (Go)")
    _start(board, flasher, fw, m, out, sleep, now)
    log(f"firmware {_v(fw.fw)} runs again" + ("" if marker is None else "; the marker is cleared"))
    return out


def _after_ctrl_c(marker) -> str:
    if marker is None or lock.marker_state(marker) is None:
        return ""
    try:
        state = lock.marker_text(marker) or ""
    except OSError:
        state = ""
    if state.startswith(WRITING):
        return (". It stopped while writing: the old firmware is erased. Leave the power on and run the update again "
                "with the same file")
    if not state.startswith(BOOTLOADER):
        return (". The marker is still there, and it does not say how far the update came: leave the power on and run "
                "the update again with the file")
    return (f". The marker is still there: the controller can be in the bootloader. Back to the firmware: {RECOVER}, "
            "or run "
            "the update again")


def main(argv=None, bus_factory=None, flasher_factory=None, sleep=None, now=None, bus_lock=None) -> int:
    ap = argparse.ArgumentParser(description="Updates the firmware of the controller of the RF board.")
    ap.add_argument("firmware", type=Path, nargs="?", help="the .bin file")
    ap.add_argument("--back", action="store_true",
                    help="write nothing: back to the firmware that is in the flash, and clear the marker (after "
                         "a command to the bootloader, or when the update stopped before the erase)")
    ap.add_argument("--i2c", default="/dev/i2c-1", help="the I2C bus (on a Pi 4 or Zero 2 W: the bus of i2c-gpio)")
    ap.add_argument("--backup", type=Path, default=Path.home() / "lora-rf-backups", help="directory for the backups")
    ap.add_argument("--stm32flash", default="stm32flash", help="the program stm32flash (0.7 or newer)")
    ap.add_argument("--restore", type=Path, help="put back an earlier backup (config-*.bin) instead of reading")
    ap.add_argument("--no-backup", action="store_true",
                    help="do not read pages 28 to 31 (only when they are unreadable)")
    ap.add_argument("--board", dest="board_name",
                    help="confirm for which board the file is, when the tool cannot tell")
    ap.add_argument("--marker", default=str(lock.MARKER),
                    help="the marker for the services as long as the bootloader can run "
                         f"(default {lock.MARKER}; systemd-tmpfiles makes the directory with "
                         "systemd/lora-rf.conf). 'none': no marker, only when the services do not run here")
    ap.add_argument("--test-build", action="store_true",
                    help="load a test build for the watchdog anyway")
    args = ap.parse_args(argv)
    if args.back:
        options = (("a file", args.firmware), ("--restore", args.restore), ("--no-backup", args.no_backup),
                   ("--board", args.board_name), ("--test-build", args.test_build))
        not_together = [name for name, value in options if value]
        if not_together:
            ap.error("--back writes nothing: not together with " + ", ".join(not_together))
    elif args.firmware is None:
        ap.error("give the .bin file, or --back")

    from .bus import LinuxI2C
    from .flasher import Stm32Flash

    bus_factory = bus_factory or LinuxI2C
    flasher_factory = flasher_factory or (lambda dev: Stm32Flash(dev, exe=args.stm32flash))
    marker = None if args.marker == "none" else Path(args.marker)
    sleep, now = sleep or time.sleep, now or time.monotonic
    try:
        data = None if args.back else args.firmware.read_bytes()
        restore = args.restore.read_bytes() if args.restore else None
        with (bus_lock or (lambda: lock.exclusive(args.i2c, sleep=sleep, now=now)))(), bus_factory(args.i2c) as bus:
            if args.back:
                out = back(RfBoard(bus), flasher_factory(args.i2c), marker=marker, sleep=sleep, now=now)
            else:
                out = update(RfBoard(bus), flasher_factory(args.i2c), data, args.backup, restore=restore,
                             restore_uid=backup_uid(args.restore) if args.restore else None,
                             no_backup=args.no_backup, board_name=args.board_name,
                             test_build=args.test_build, marker=marker, sleep=sleep, now=now)
    except (UpdateError, BoardError, FlashError, OSError) as e:
        print(f"stopped: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print(f"stopped with Ctrl-C; see above for what was done already{_after_ctrl_c(marker)}", file=sys.stderr)
        return 130
    if out.config_restored:
        print("the settings and calibration values were put back from the backup")
    if out.written_back:
        print("written back from the backup (the new firmware did not load the saved settings): "
              + ", ".join(f"0x{r:02X}" for r in out.written_back))
    if out.saved:
        print("settings saved again")
    for m in out.notes:
        print(f"note: {m}")
    print("done")
    return 0


if __name__ == "__main__":
    sys.exit(main())
