# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""The frame log: one CSV line per received frame, also for a frame with a CRC error, and per check of the channel; with a
second receiver on a channel also a line for each frame of that receiver.

Meant for comparing the reception of this node with another node on the same antenna,
frame by frame; off by default (``frame_log`` in the configuration, a switch on the
plugin page). The column names are shared with the receiver of the node it is compared
with, so one script reads both files; they are Dutch for that reason:

- ``tijd_utc``, ``tijd_ms``: when the frame reached oeHoe, from the clock of the Pi (UTC;
  keep it synchronised with NTP). That is 0 to about 12 ms after the end of the frame,
  because lora_pkt_fwd looks for frames every 10 ms;
- ``soort``: ``frame`` (CRC good), ``crcfout`` (CRC error), ``headerfout`` (a header that
  failed its check, from a radio that reports it: no length, airtime or hash; the RSSI is the
  instantaneous RSSI right after the error, on an SX126x GetRssiInst, because its packet
  status still holds the previous frame; no SNR), ``cad`` (a check of the channel before a
  transmission: a CAD OpenHop asked for, or the CAD of the backend right before a packet; or a CAD
  that set a silent receiver up again; see below), ``frame2``, ``crcfout2`` and ``headerfout2`` (the
  same three from a second receiver of the channel; see below), ``begin`` (the log starts, with the settings in
  ``melding``), ``instelling`` (OpenHop changed the receiving settings of a channel, the
  RSSI correction of a channel changed because the board changed its gain, or the correction of the frequency of a receiver changed; in ``melding``), ``stand`` (every hour, with the counters) or ``stop`` (oeHoe
  stops, or the file is full);
- ``lengte``: the bytes of the frame, without the CRC; ``duur [ms]``: its airtime;
- ``rssi_radio [dBm]``: the RSSI as oeHoe reports it to OpenHop (the radio's, plus the RSSI
  offset of the receiver, and on a board that changes its gain while it runs that gain as last
  read); ``snr [dB]``; ``signaal_rssi_radio [dBm]`` when the radio gives it;
- ``hash``: SHA-256 over the bytes without the CRC, the first 8 bytes in hex;
- ``tmst [us]``: the microsecond counter of the concentrator; ``kanaal``: the letter of the
  channel on the board; ``modem``: the name of the radio in OpenHop; ``frequentie [Hz]``,
  ``bw [Hz]``, ``sf``, ``cr``: the settings of the channel, ``cr`` of a frame from its own header when
  the radio tells it (each node chooses its coding rate; the airtime is with this one);
- ``freq_afwijking [Hz]``: the frequency of the sender minus that of this receiver, when the radio measures it, with
  the correction of the frequency the receiver has then (an ``instelling`` line tells when that changes);
- ``ntp_afwijking [ms]``: on the ``begin`` and ``stand`` lines, the offset of the clock
  according to NTP (systemd-timesyncd, or chrony), so two logs can be put side by side;
- ``melding``: the text of a ``begin``, ``instelling``, ``stand`` or ``stop`` line; with
  ``frame_log.payload`` on (off by default) also the bytes of a ``frame`` or ``crcfout``
  line in hex, so a frame with a CRC error can be put next to a good copy of the same packet.

A backend with two receivers on one channel (a mirror: channel E of an SX1302 board on the channel of G, or the radio
that transmits, between its own packets) gives each transmission once: from the first receiver, or from the second when
the first did not report it. The lines ``frame``,
``crcfout`` and ``headerfout`` are of what it gave, and next to them every frame of the second receiver gets a line of
its own: ``frame2``, ``crcfout2`` or ``headerfout2``, with the time, the RSSI and the SNR of that receiver (its own
correction to the SMA is in the RSSI). In ``melding`` of a ``frame2`` line: ``the first receiver had it too``, or
``the first receiver did not report it`` (then the ``frame`` line of that transmission is this same frame). A
``frame`` line without a ``frame2`` line of the same ``hash`` and moment is a frame that the second receiver missed.
So the two receivers can be compared frame by frame: what each of them missed, and on the frames of both the
difference of the RSSI and the SNR. ``crcfout2`` lines hold their bytes like ``crcfout`` lines do.

A ``cad`` line lets the checks of the channel be put next to the frames that were on the air
then (how often a CAD misses a frame, in its preamble or after it). ``tijd_ms`` is when the
CAD began, as the backend reports it, else when oeHoe got its outcome less its duration;
``duur [ms]`` how long it took (empty when no CAD ran). When no outcome came from the radio
(``cad_timeout``, ``cad_error``), ``tijd_ms`` is when oeHoe asked for the CAD and ``duur [ms]``
how long oeHoe waited; the radio may still run that CAD later. A ``cad`` line is written when
its outcome is known, so the lines are not always in the order of ``tijd_ms``: sort them for a
comparison; ``kanaal``, ``modem`` and the settings
of the channel as for a frame; ``melding`` its outcome first (``clear``, ``busy``, or why it did
not finish, such as ``cad_timeout``), then what the backend tells of it, each part after "; ":
the radio that checked, the symbols with ``detPeak`` and ``detMin`` and where they come from
(OpenHop, or the default of oeHoe), and last what it was for: ``asked by OpenHop``, ``before a
packet`` or ``to set the receiver up again``. Busy without a CAD reads
``busy without a CAD: a frame comes in on radio B`` (a backend that saw a frame come in) or
``busy without a CAD: the transmitter of oeHoe was busy``.

After a restart the same file goes on, with a new ``begin`` line. A file whose header is
different (or damaged) is renamed first, and above ``max_bytes`` the log stops with a ``stop`` line.

When the file cannot be written (a full disk), lines are lost until it works again; each line is in the
file whole or not at all, and the ``stand`` line tells how many were lost.
"""
from __future__ import annotations

import contextlib
import csv
import datetime
import errno
import hashlib
import io
import logging
import os
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from ..backends.base import CadOutcome, ChannelSpec, RxFrame
from .airtime import airtime_ms

log = logging.getLogger("oehoe.frame_log")

SECOND_HAD = "the first receiver had it too"
SECOND_ONLY = "the first receiver did not report it"

COLUMNS = [
    "tijd_utc", "tijd_ms", "soort", "lengte", "duur [ms]", "rssi_radio [dBm]", "snr [dB]",
    "signaal_rssi_radio [dBm]", "hash", "tmst [us]", "kanaal", "modem", "frequentie [Hz]", "bw [Hz]", "sf", "cr",
    "freq_afwijking [Hz]", "ntp_afwijking [ms]", "melding",
]
DEFAULT_MAX_BYTES = 500 * 1024 * 1024
STAND_INTERVAL_S = 3600.0


def utc_text(ms: int) -> str:
    t = datetime.datetime.fromtimestamp(ms / 1000.0, tz=datetime.timezone.utc)
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{ms % 1000:03d}Z"


def frame_hash(payload: bytes) -> str:
    """SHA-256 over the bytes of the frame (without the CRC), the first 8 bytes in hex."""
    return hashlib.sha256(payload).digest()[:8].hex()


def _num(value: Optional[float], decimals: int) -> str:
    return "" if value is None else f"{value:.{decimals}f}"


def _lines(count: int) -> str:
    return "1 line" if count == 1 else f"{count} lines"


def ntp_offset_ms(run=subprocess.run) -> Optional[float]:
    """The offset of the clock according to NTP: systemd-timesyncd (``timedatectl timesync-status``)
    or chrony; None when neither answers."""
    try:
        out = run(["timedatectl", "timesync-status"], capture_output=True, text=True, timeout=5).stdout
        m = re.search(r"Offset:\s*([+-]?[\d.]+)\s*(us|µs|ms|s)\b", out)
        if m:
            return float(m.group(1)) * {"us": 0.001, "µs": 0.001, "ms": 1.0, "s": 1000.0}[m.group(2)]
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        out = run(["chronyc", "tracking"], capture_output=True, text=True, timeout=5).stdout
        m = re.search(r"System time\s*:\s*([\d.]+) seconds (fast|slow)", out)
        if m:
            return float(m.group(1)) * 1000.0 * (1 if m.group(2) == "fast" else -1)
    except (OSError, subprocess.SubprocessError):
        pass
    return None


@dataclass
class FrameLogStats:
    frames: int = 0
    crc_errors: int = 0
    header_errors: int = 0
    cads: int = 0
    second: int = 0  # lines of a second receiver: its frames, also with an error
    lost: int = 0  # lines that could not be written
    full: bool = False


class FrameLog:
    def __init__(self, path: Path | str, max_bytes: int = DEFAULT_MAX_BYTES,
                 clock: Callable[[], float] = time.time, payload: bool = False) -> None:
        self.path = Path(path)
        self.max_bytes = int(max_bytes)
        self.payload = payload  # also the bytes of each frame, in hex, in ``melding``
        self._clock = clock
        self._fh = None
        self._lost_now = 0  # lines lost since the last one that could be written
        self._lost_why = ""  # what the system said of the last line that was lost, while lines are being lost
        self.stats = FrameLogStats()

    # ------------------------------------------------------------------

    def open(self, note: str, ntp_ms: Optional[float] = None) -> None:
        """Opens the file (with the header when it is new) and writes a ``begin`` line. Raises when that does not
        work; there is no frame log then."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists() and self.path.stat().st_size > 0:
            if self._header() != COLUMNS:
                old = self.path.with_name(f"{self.path.stem}-{int(self._clock())}{self.path.suffix}")
                self.path.rename(old)
                log.warning("Frame log %s had other columns, or is damaged; kept as %s", self.path, old.name)
        new = not self.path.exists() or self.path.stat().st_size == 0
        # Without a buffer: every line is one write, so of a line that failed nothing comes into the file later.
        half = not new and not self._ends_a_line()
        self._fh = self.path.open("ab", buffering=0)
        try:
            if new:
                self._write(COLUMNS)
            elif half:  # the power went while a line was written: close it, so that the next line stands on its own
                self._fh.write(b"\r\n")
                log.info("Frame log %s ended with half a line (a power cut?); it is closed, the log goes on after it", self.path)
            self._write(self._values("begin", None, {"melding": note, "ntp_afwijking [ms]": _num(ntp_ms, 3)}))
        except OSError:
            self._close_file()
            raise
        log.info("Frame log: one line per received frame in %s", self.path)

    def _ends_a_line(self) -> bool:
        """Whether the last byte of the file ends a line."""
        with self.path.open("rb") as fh:
            fh.seek(-1, os.SEEK_END)
            return fh.read(1) == b"\n"

    def _header(self) -> list[str]:
        """The first line of the file. A file that a power cut damaged may hold bytes that are no text, or no end of a
        line at all: its header is another one then."""
        with self.path.open(newline="", encoding="utf-8", errors="replace") as fh:
            try:
                return next(csv.reader([fh.readline(4096)]), [])
            except csv.Error:
                return []

    def stand(self, ntp_ms: Optional[float]) -> None:
        """The hourly line: the offset of the clock according to NTP and the counters."""
        if self._fh is None or self.stats.full:
            return
        second = f"; {self.stats.second} frames of the mirror" if self.stats.second else ""
        lost = f"; {_lines(self.stats.lost)} lost" if self.stats.lost else ""
        self._row("stand", melding=f"{self.stats.frames} frames and {self.stats.crc_errors} CRC errors since the "
                                   f"start; {self.stats.header_errors} header errors; {self.stats.cads} checks of a "
                                   f"channel{second}{lost}",
                  **{"ntp_afwijking [ms]": _num(ntp_ms, 3)})

    def setting(self, note: str) -> None:
        """An ``instelling`` line: something changed in how the receivers receive."""
        if self._fh is None or self.stats.full:
            return
        self._row("instelling", melding=note)

    def close(self, note: str = "oeHoe stops") -> None:
        if self._fh is None:
            return
        if not self.stats.full:
            self._row("stop", melding=note)
        self._close_file()

    def _close_file(self) -> None:
        with contextlib.suppress(OSError):  # every line is already written: nothing is lost here
            self._fh.close()
        self._fh = None

    @property
    def size(self) -> int:
        try:
            return self.path.stat().st_size
        except OSError:
            return 0

    def status(self) -> dict:
        return {"path": str(self.path), "frames": self.stats.frames, "crc_errors": self.stats.crc_errors,
                "header_errors": self.stats.header_errors, "cads": self.stats.cads, "second": self.stats.second,
                "lost": self.stats.lost, "lost_now": self._lost_now, "lost_why": self._lost_why,
                "bytes": self.size, "max_bytes": self.max_bytes, "full": self.stats.full, "payload": self.payload}

    # ------------------------------------------------------------------

    def frame(self, frame: RxFrame, channel: ChannelSpec, label: str, modem: str, rssi_offset_db: float = 0.0) -> None:
        """One received frame on this channel, with a good CRC, a CRC error or a header error."""
        if self._fh is None or self.stats.full:
            return
        self._frame_row(frame, channel, label, modem, rssi_offset_db,
                        melding=frame.payload.hex() if self.payload and not frame.header_error else "")
        if frame.header_error:
            self.stats.header_errors += 1
        elif frame.crc_ok:
            self.stats.frames += 1
        else:
            self.stats.crc_errors += 1
        self._stop_when_full()

    def second(self, frame: RxFrame, other: Optional[bool], channel: ChannelSpec, label: str, modem: str,
               rssi_offset_db: float = 0.0) -> None:
        """One frame of a second receiver of this channel, in the same three kinds with a 2 after them. ``other``:
        whether the first receiver reported the same transmission (None: not known, a frame with an error)."""
        if self._fh is None or self.stats.full:
            return
        if other is not None:
            note = SECOND_HAD if other else SECOND_ONLY
        else:
            note = frame.payload.hex() if self.payload and not frame.header_error else ""
        self._frame_row(frame, channel, label, modem, rssi_offset_db, suffix="2", melding=note)
        self.stats.second += 1
        self._stop_when_full()

    def _frame_row(self, frame: RxFrame, channel: ChannelSpec, label: str, modem: str, rssi_offset_db: float, *,
                   melding: str, suffix: str = "") -> None:
        p = channel.params
        cr = frame.coding_rate or p.coding_rate
        rssi = frame.rssi + rssi_offset_db
        signal = None if frame.signal_rssi is None else frame.signal_rssi + rssi_offset_db
        header_error = frame.header_error
        self._row(
            ("headerfout" if header_error else "frame" if frame.crc_ok else "crcfout") + suffix,
            int(round(frame.received_utc * 1000)),
            lengte="" if header_error else str(len(frame.payload)),
            **{
                "duur [ms]": "" if header_error else _num(airtime_ms(len(frame.payload), p.spreading_factor,
                                                                     p.bandwidth, cr, p.preamble_length), 1),
                "rssi_radio [dBm]": _num(rssi, 1),
                "snr [dB]": _num(frame.snr, 2),
                "signaal_rssi_radio [dBm]": _num(signal, 1),
                "freq_afwijking [Hz]": _num(frame.freq_offset_hz, 0),
                "hash": "" if header_error else frame_hash(frame.payload),
                "tmst [us]": "" if frame.tmst is None else str(frame.tmst),
                "kanaal": label,
                "modem": modem,
                "frequentie [Hz]": str(p.frequency),
                "bw [Hz]": str(p.bandwidth),
                "sf": str(p.spreading_factor),
                "cr": f"4/{cr}",
                "melding": melding,
            },
        )

    def cad(self, outcome: CadOutcome, channel: ChannelSpec, label: str, modem: str, for_openhop: bool,
            rearm: bool = False) -> None:
        """One check of this channel before a transmission (a ``cad`` line): a CAD OpenHop asked for
        (``for_openhop``), also one answered without a CAD, or the CAD of the backend right before a packet.
        Or a CAD of oeHoe itself that set the receiver of this channel up again (``rearm``)."""
        if self._fh is None or self.stats.full:
            return
        p = channel.params
        duration = None if cad_without_cad(outcome) else outcome.duration_ms
        if outcome.started_utc is not None:
            t_ms = int(round(outcome.started_utc * 1000))
        else:
            t_ms = int(round(self._clock() * 1000 - (duration or 0.0)))
        self._row("cad", t_ms, **{
            "duur [ms]": _num(duration, 1),
            "kanaal": label,
            "modem": modem,
            "frequentie [Hz]": str(p.frequency),
            "bw [Hz]": str(p.bandwidth),
            "sf": str(p.spreading_factor),
            "cr": f"4/{p.coding_rate}",
            "melding": cad_note(outcome, for_openhop, rearm),
        })
        self.stats.cads += 1
        self._stop_when_full()

    def _stop_when_full(self) -> None:
        if self.size >= self.max_bytes:
            self.stats.full = True
            self._row("stop", melding=f"the file reached {self.max_bytes} bytes; the frame log stops")
            log.warning("Frame log %s is full (%d bytes); it stops", self.path, self.max_bytes)

    def _row(self, kind: str, t_ms: Optional[int] = None, **fields: str) -> None:
        """One line. It is lost when the file cannot be written (a full disk, a stick that is gone): that is said once,
        and once when it works again. This log is only an aid: it never stops what oeHoe was doing."""
        try:
            self._write(self._values(kind, t_ms, fields))
        except OSError as exc:
            self.stats.lost += 1
            self._lost_now += 1
            self._lost_why = exc.strerror or str(exc)
            if self._lost_now == 1:
                log.warning("Frame log: %s cannot be written (%s). Lines are lost until it works again: check that disk, "
                            "or switch the frame log off", self.path, exc.strerror or exc)
            return
        if self._lost_now:
            log.info("Frame log: %s can be written again; lost meanwhile: %s", self.path, _lines(self._lost_now))
            self._lost_now, self._lost_why = 0, ""

    def _values(self, kind: str, t_ms: Optional[int], fields: dict[str, str]) -> list[str]:
        t = int(round(self._clock() * 1000)) if t_ms is None else t_ms
        values = {"tijd_utc": utc_text(t), "tijd_ms": str(t), "soort": kind, **fields}
        return [values.get(c, "") for c in COLUMNS]

    def _write(self, values: list[str]) -> None:
        """One line in one write, whole or not at all: of a line that only half fits on the disk, the half goes off again."""
        text = io.StringIO(newline="")
        csv.writer(text).writerow(values)
        line = text.getvalue().encode("utf-8")
        written = self._fh.write(line)
        if written != len(line):
            os.ftruncate(self._fh.fileno(), os.fstat(self._fh.fileno()).st_size - written)
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))


def cad_without_cad(outcome: CadOutcome) -> bool:
    """A check answered busy without a CAD: a frame came in, or the transmitter of oeHoe was busy."""
    return bool(outcome.frame_on) or outcome.reason == "busy_own_tx"


def cad_note(outcome: CadOutcome, for_openhop: bool, rearm: bool = False) -> str:
    """The ``melding`` of a ``cad`` line: the outcome, then what the backend tells of the check, then what it was for."""
    if outcome.frame_on:
        parts = [f"busy without a CAD: a frame comes in on radio {outcome.frame_on}"]
    elif outcome.reason == "busy_own_tx":
        parts = ["busy without a CAD: the transmitter of oeHoe was busy"]
    else:
        parts = [outcome.reason or ("busy" if outcome.detected else "clear")]
    if outcome.radio:
        parts.append(f"radio {outcome.radio}")
    if outcome.symbols is not None and not cad_without_cad(outcome):
        source = f" from {outcome.settings_from}" if outcome.settings_from else ""
        parts.append(f"{outcome.symbols} symbols, detPeak {outcome.det_peak}, detMin {outcome.det_min}{source}")
    parts.append("to set the receiver up again" if rearm else "asked by OpenHop" if for_openhop else "before a packet")
    return "; ".join(parts)


def channel_note(label: str, modem: str, ch: ChannelSpec) -> str:
    """One channel in the ``melding`` of a ``begin`` or ``instelling`` line, with the RX boost when it is
    known."""
    p = ch.params
    text = f"{label} {modem} {p.frequency} Hz {p.bandwidth} Hz SF{p.spreading_factor} CR 4/{p.coding_rate}"
    return text if ch.rx_boost is None else text + f" RX boost {'on' if ch.rx_boost else 'off'}"


def begin_note(version: str, channels: list[tuple[str, str, ChannelSpec]]) -> str:
    """The ``melding`` of the ``begin`` line: the version and per channel its settings."""
    return f"oeHoe {version}; " + "; ".join(channel_note(label, modem, ch) for label, modem, ch in channels)
