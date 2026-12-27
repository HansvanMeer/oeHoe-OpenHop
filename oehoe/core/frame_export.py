# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""A copy of the frame log to download: a chosen period, with English names, in one or more zip files.

The frame log itself keeps its Dutch column names (see ``frame_log.py``: they are shared with another receiver). For
who downloads it they are translated here, and so are the kinds of lines.

It runs as a process of its own at the lowest priority (``python -m oehoe.core.frame_export``): going through 500 MB
takes a while on a Pi, and the radios may not wait for it. The answer is one line of JSON on stdout.

One file holds at most ``PART_BYTES``: OpenHop reads a file into its memory as a whole to send it, and its service may
use 256 MB.
"""
from __future__ import annotations

import argparse
import contextlib
import csv
import io
import json
import os
import secrets
import shutil
import sys
import time
import zipfile
from pathlib import Path
from typing import Any, Optional

from .frame_log import COLUMNS

PART_BYTES = 24 * 1024 * 1024
PART_LINES_BYTES = 1024 * 1024 * 1024  # and of the CSV in it: above 2 GB a zip file needs an extension not every program reads
PREFIX = "oehoe-frames-"
KEEP_FREE_BYTES = 200 * 1024 * 1024  # what stays free on the disk

ENGLISH = {
    "tijd_utc": "time_utc", "tijd_ms": "time_ms", "soort": "kind", "lengte": "length", "duur [ms]": "airtime [ms]",
    "rssi_radio [dBm]": "rssi [dBm]", "snr [dB]": "snr [dB]", "signaal_rssi_radio [dBm]": "signal_rssi [dBm]",
    "hash": "hash", "tmst [us]": "tmst [us]", "kanaal": "channel", "modem": "modem", "frequentie [Hz]": "frequency [Hz]",
    "bw [Hz]": "bandwidth [Hz]", "sf": "sf", "cr": "cr", "freq_afwijking [Hz]": "freq_offset [Hz]",
    "ntp_afwijking [ms]": "ntp_offset [ms]", "melding": "note",
}
KINDS = {b"crcfout": b"crc_error", b"headerfout": b"header_error", b"crcfout2": b"crc_error2",
         b"headerfout2": b"header_error2", b"instelling": b"setting", b"stand": b"hourly"}

ABOUT = """The frame log of oeHoe: one line for every frame that was received, and for what happened around it.

time_utc, time_ms    when the frame reached oeHoe, by the clock of the Pi (UTC; time_ms counts from 1970)
kind                 frame          received without an error
                     crc_error      received damaged
                     header_error   only its beginning came in, damaged
                     frame2, crc_error2, header_error2
                                    the same three, from the second receiver of the channel (the mirror)
                     cad            a check whether the channel was free
                     begin, stop    oeHoe started or stopped writing the log
                     setting        a setting of the reception changed
                     hourly         the counters, once an hour
length               the bytes of the frame, without its CRC
airtime [ms]         how long the frame was on the air; for cad how long the check took
rssi [dBm]           its strength, as oeHoe reports it to OpenHop
snr [dB]             how far it was above the noise
signal_rssi [dBm]    the strength of the signal alone, when the radio gives it
hash                 the same for the same frame on every node: to put two logs next to each other
tmst [us]            the counter of the concentrator
channel, modem       the channel on the board, and the name of its radio in OpenHop
frequency, bandwidth, sf, cr
                     the settings; cr is that of the sender when the radio tells it
freq_offset [Hz]     the frequency of the sender minus that of this receiver, when the radio measures it
ntp_offset [ms]      how far the clock of the Pi was off, on the lines begin and hourly
note                 the text of the other kinds of lines; for frame2 whether the first receiver had the packet too;
                     and the bytes of a frame, only when oeHoe was set to log those too

To open the CSV in Excel: Data, From Text/CSV, with the comma as the delimiter and a point as the decimal separator.
"""


class ExportError(Exception):
    """Something the user can read as it is."""


def _header(line: bytes) -> bytes:
    """The first line of the log in English. A file that an earlier version wrote has fewer columns (up to 0.17.5 no
    frequency offset); it stays under this name while the frame log is off."""
    columns = line.decode("utf-8", "replace").rstrip("\r\n").split(",")
    if columns[:3] != COLUMNS[:3] or columns != [c for c in COLUMNS if c in columns]:
        raise ExportError("The frame log on the Pi is damaged. Switch it on, or off and on again: oeHoe then starts a new file")
    text = io.StringIO(newline="")
    csv.writer(text).writerow([ENGLISH[c] for c in columns])
    return text.getvalue().encode("utf-8")


class _Parts:
    """The zip files, one after another; the next begins when one is full. Nothing half stays behind."""

    def __init__(self, folder: Path, name: str, part_bytes: int) -> None:
        self.folder, self.name, self.part_bytes = folder, name, part_bytes
        self.header = b""
        self.done: list[Path] = []
        self._zip: Optional[zipfile.ZipFile] = None
        self._raw: Any = None
        self._csv: Any = None
        self._held = 0  # the bytes of the CSV of this part

    def _open(self) -> None:
        number = len(self.done) + 1
        path = self.folder / f"{self.name}-{number}.zip"
        if shutil.disk_usage(self.folder).free < self.part_bytes + KEEP_FREE_BYTES:
            raise ExportError("Not enough room on the disk of the Pi to prepare the download")
        self.done.append(path)
        self._raw = path.open("xb")
        self._zip = zipfile.ZipFile(self._raw, "w", zipfile.ZIP_DEFLATED)
        self._zip.writestr("about-this-file.txt", ABOUT)
        self._csv = self._zip.open(f"oehoe-frames-{number}.csv", "w")
        self._csv.write(self.header)
        self._held = 0

    def write(self, data: bytes) -> None:
        if self._zip is None:
            self._open()
        self._csv.write(data)
        self._held += len(data)
        if self._raw.tell() >= self.part_bytes or self._held >= PART_LINES_BYTES:
            self.close()

    def close(self) -> None:
        if self._zip is not None:
            self._csv.close()
            self._zip.close()
            self._raw.close()
            self._zip = None

    def remove(self) -> None:
        for thing in (self._csv, self._zip, self._raw):
            with contextlib.suppress(Exception):
                thing.close()
        for path in self.done:
            path.unlink(missing_ok=True)


def export(source: Path, folder: Path, name: str, since_ms: Optional[int] = None,
           part_bytes: int = PART_BYTES) -> dict[str, Any]:
    """Writes the lines from ``since_ms`` on (None: all of them) to ``folder/name-1.zip`` and on, and tells what is in
    them. oeHoe goes on writing the log meanwhile: a last line that is not whole yet stays out."""
    parts = _Parts(folder, name, part_bytes)
    lines = 0
    first = last = None
    try:
        with source.open("rb") as fh:
            parts.header = _header(fh.readline(4096))
            batch: list[bytes] = []
            held = 0
            for line in fh:
                if not line.endswith(b"\n"):
                    break  # oeHoe is writing it now
                fields = line.split(b",", 3)
                if len(fields) < 4 or len(fields[1]) != 13 or not fields[1].isdigit():  # 13 digits: until the year 2286
                    continue  # damaged by a power cut
                t = int(fields[1])
                if since_ms is not None and t < since_ms:
                    continue
                fields[2] = KINDS.get(fields[2], fields[2])
                batch.append(b",".join(fields))
                held += len(line)
                lines += 1
                first = t if first is None else min(first, t)
                last = t if last is None else max(last, t)
                if held >= 262144:
                    parts.write(b"".join(batch))
                    batch, held = [], 0
            if batch:
                parts.write(b"".join(batch))
        parts.close()
    except BaseException:
        parts.remove()
        raise
    return {"files": [{"name": p.name, "bytes": p.stat().st_size} for p in parts.done], "lines": lines,
            "first_ms": first, "last_ms": last}


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="oehoe.core.frame_export")
    parser.add_argument("source", type=Path)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--hours", type=int, default=0, help="only the last hours (0: everything)")
    args = parser.parse_args(argv)
    with contextlib.suppress(OSError):
        os.nice(19)
    # chosen here, and told only on stdout: on the command line every user of the Pi could read it
    name = PREFIX + secrets.token_hex(16)
    since = int((time.time() - args.hours * 3600) * 1000) if args.hours else None
    try:
        answer = export(args.source, args.folder, name, since)
    except ExportError as exc:
        answer = {"error": str(exc)}
    except OSError as exc:
        answer = {"error": exc.strerror or str(exc)}
    print(json.dumps(answer))
    return 0


if __name__ == "__main__":
    sys.exit(main())
