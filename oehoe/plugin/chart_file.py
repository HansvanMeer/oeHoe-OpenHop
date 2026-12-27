# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""What went over each channel in the last hours and days, for the tab Charts of the plugin page, in a file of its own.

runtime.json is written again every few seconds, and that wears the SD card of the Pi: these charts would double it, while
they hardly change. So they are in a file in the folder of the page, once a minute, and the page reads it when its charts are
open. OpenHop gives the files of that folder to anyone who can reach it, so the file has a name of 128 random bits that only
runtime.json tells, as with a download of the frame log (frame_download.py). There are only counts in it.
"""
from __future__ import annotations

import json
import logging
import os
import secrets
import time
from pathlib import Path
from typing import Any, Callable, Optional

log = logging.getLogger("oehoe.plugin")

PREFIX = "oehoe-traffic-"
EVERY_S = 60.0


class ChartFile:
    def __init__(self, folder: Path, make: Callable[[], dict[str, Any]], *, steady: Callable[[], float] = time.monotonic) -> None:
        # OpenHop lets a browser keep a file for good when its name ends in a dash and eight characters: this one changes
        self.path = Path(folder) / f"{PREFIX}{secrets.token_hex(16)}.json"
        self._make, self._steady = make, steady
        self._written: Optional[float] = None  # by the steady clock: the last attempt
        self._number = 0
        self._failed = ""

    def status(self) -> Optional[dict[str, Any]]:
        """For runtime.json: the name of the file and the number of its last version; None while there is none."""
        now = self._steady()
        if self._written is None or now - self._written >= EVERY_S:
            self._written = now
            self._write()
        return {"file": self.path.name, "number": self._number} if self._number else None

    def _write(self) -> None:
        half = self.path.with_suffix(".half")
        try:
            half.write_text(json.dumps(self._make(), separators=(",", ":")), encoding="utf-8")
            os.replace(half, self.path)
        except Exception as exc:  # the page has no such charts then; the state is written as ever
            why = type(exc).__name__
            if why != self._failed:
                log.warning("The charts of the traffic cannot be written: %s", why)
            self._failed = why
            self.remove()
            self._number = 0
            return
        self._failed = ""
        self._number += 1

    def remove(self) -> None:
        for path in (self.path, self.path.with_suffix(".half")):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
