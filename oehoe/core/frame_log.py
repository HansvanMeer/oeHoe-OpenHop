# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""The frame log: one CSV line per received frame, also for a frame with a CRC error.

Meant for comparing the reception of this node with another node on the same antenna,
frame by frame; off by default (``frame_log`` in the configuration, a switch on the
plugin page). The column names are shared with the receiver of the node it is compared
with, so one script reads both files; they are Dutch for that reason:

- ``tijd_utc``, ``tijd_ms``: when the frame reached oeHoe, from the clock of the Pi (UTC;
  keep it synchronised with NTP). That is 0 to about 12 ms after the end of the frame,
  because lora_pkt_fwd looks for frames every 10 ms;
- ``soort``: ``frame`` (CRC good), ``crcfout`` (CRC error), ``begin`` (the log starts,
  with the settings in ``melding``), ``stand`` (every hour, with the counters) or ``stop``
  (oeHoe stops, or the file is full);
- ``lengte``: the bytes of the frame, without the CRC; ``duur [ms]``: its airtime;
- ``rssi_radio [dBm]``: the RSSI as oeHoe reports it to OpenHop (the radio's, plus the RSSI
  offset of the receiver); ``snr [dB]``; ``signaal_rssi_radio [dBm]`` when the radio gives it;
- ``hash``: SHA-256 over the bytes without the CRC, the first 8 bytes in hex;
- ``tmst [us]``: the microsecond counter of the concentrator; ``kanaal``: the letter of the
  channel on the board; ``modem``: the name of the radio in OpenHop; ``frequentie [Hz]``,
  ``bw [Hz]``, ``sf``, ``cr``: the settings of the channel;
- ``ntp_afwijking [ms]``: on the ``begin`` and ``stand`` lines, the offset of the clock
  according to NTP (systemd-timesyncd, or chrony), so two logs can be put side by side.

After a restart the same file goes on, with a new ``begin`` line. A file whose header is
different is renamed first, and above ``max_bytes`` the log stops with a ``stop`` line.
"""
from __future__ import annotations

import csv
import datetime
import hashlib
import logging
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from ..backends.base import ChannelSpec, RxFrame
from .airtime import airtime_ms

log = logging.getLogger("oehoe.frame_log")

COLUMNS = [
    "tijd_utc", "tijd_ms", "soort", "lengte", "duur [ms]", "rssi_radio [dBm]", "snr [dB]",
    "signaal_rssi_radio [dBm]", "hash", "tmst [us]", "kanaal", "modem", "frequentie [Hz]", "bw [Hz]", "sf", "cr",
    "ntp_afwijking [ms]", "melding",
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
    full: bool = False


class FrameLog:
    def __init__(self, path: Path | str, max_bytes: int = DEFAULT_MAX_BYTES,
                 clock: Callable[[], float] = time.time) -> None:
        self.path = Path(path)
        self.max_bytes = int(max_bytes)
        self._clock = clock
        self._fh = None
        self._writer = None
        self.stats = FrameLogStats()

    # ------------------------------------------------------------------

    def open(self, note: str, ntp_ms: Optional[float] = None) -> None:
        """Opens the file (with the header when it is new) and writes a ``begin`` line."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists() and self.path.stat().st_size > 0:
            with self.path.open(newline="", encoding="utf-8") as fh:
                header = next(csv.reader(fh), [])
            if header != COLUMNS:
                old = self.path.with_name(f"{self.path.stem}-{int(self._clock())}{self.path.suffix}")
                self.path.rename(old)
                log.warning("Frame log %s had other columns; kept as %s", self.path, old.name)
        new = not self.path.exists() or self.path.stat().st_size == 0
        self._fh = self.path.open("a", newline="", encoding="utf-8")
        self._writer = csv.writer(self._fh)
        if new:
            self._writer.writerow(COLUMNS)
        self._row("begin", melding=note, **{"ntp_afwijking [ms]": _num(ntp_ms, 3)})
        log.info("Frame log: one line per received frame in %s", self.path)

    def stand(self, ntp_ms: Optional[float]) -> None:
        """The hourly line: the offset of the clock according to NTP and the counters."""
        if self._writer is None or self.stats.full:
            return
        self._row("stand", melding=f"{self.stats.frames} frames and {self.stats.crc_errors} CRC errors since the start",
                  **{"ntp_afwijking [ms]": _num(ntp_ms, 3)})

    def close(self, note: str = "oeHoe stops") -> None:
        if self._fh is None:
            return
        if not self.stats.full:
            self._row("stop", melding=note)
        self._fh.close()
        self._fh = self._writer = None

    @property
    def size(self) -> int:
        try:
            return self.path.stat().st_size
        except OSError:
            return 0

    def status(self) -> dict:
        return {"path": str(self.path), "frames": self.stats.frames, "crc_errors": self.stats.crc_errors,
                "bytes": self.size, "full": self.stats.full}

    # ------------------------------------------------------------------

    def frame(self, frame: RxFrame, channel: ChannelSpec, label: str, modem: str, rssi_offset_db: float = 0.0) -> None:
        """One received frame on this channel, with a good CRC or with a CRC error."""
        if self._writer is None or self.stats.full:
            return
        p = channel.params
        cr = frame.coding_rate or p.coding_rate
        rssi = frame.rssi + rssi_offset_db
        signal = None if frame.signal_rssi is None else frame.signal_rssi + rssi_offset_db
        self._row(
            "frame" if frame.crc_ok else "crcfout",
            int(round(frame.received_utc * 1000)),
            lengte=str(len(frame.payload)),
            **{
                "duur [ms]": _num(airtime_ms(len(frame.payload), p.spreading_factor, p.bandwidth, cr,
                                             p.preamble_length), 1),
                "rssi_radio [dBm]": _num(rssi, 1),
                "snr [dB]": _num(frame.snr, 2),
                "signaal_rssi_radio [dBm]": _num(signal, 1),
                "hash": frame_hash(frame.payload),
                "tmst [us]": "" if frame.tmst is None else str(frame.tmst),
                "kanaal": label,
                "modem": modem,
                "frequentie [Hz]": str(p.frequency),
                "bw [Hz]": str(p.bandwidth),
                "sf": str(p.spreading_factor),
                "cr": f"4/{cr}",
            },
        )
        if frame.crc_ok:
            self.stats.frames += 1
        else:
            self.stats.crc_errors += 1
        if self.size >= self.max_bytes:
            self.stats.full = True
            self._row("stop", melding=f"the file reached {self.max_bytes} bytes; the frame log stops")
            log.warning("Frame log %s is full (%d bytes); it stops", self.path, self.max_bytes)

    def _row(self, kind: str, t_ms: Optional[int] = None, **fields: str) -> None:
        t = int(round(self._clock() * 1000)) if t_ms is None else t_ms
        values = {"tijd_utc": utc_text(t), "tijd_ms": str(t), "soort": kind, **fields}
        self._writer.writerow([values.get(c, "") for c in COLUMNS])
        self._fh.flush()


def begin_note(version: str, channels: list[tuple[str, str, ChannelSpec]]) -> str:
    """The ``melding`` of the ``begin`` line: the version and per channel its settings."""
    parts = [f"{label} {modem} {ch.params.frequency} Hz {ch.params.bandwidth} Hz SF{ch.params.spreading_factor} "
             f"CR 4/{ch.params.coding_rate}" for label, modem, ch in channels]
    return f"oeHoe {version}; " + "; ".join(parts)
