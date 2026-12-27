# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""The download of the frame log on the plugin page.

OpenHop gives a plugin no way to offer a file of its data folder. What it does serve is the folder of the plugin page,
to anyone who can reach OpenHop, also without a login. So the page asks for a download (``frame_log_download`` in
config.json: ``{"id": ..., "hours": ...}``, the way ``BoardRequests`` works), oeHoe puts zip files in that folder under a
name of 128 random bits, and tells that name only in runtime.json, which OpenHop gives only after a login. After
``KEEP_S`` the files are gone again; also when oeHoe stops, and what a crash or an update left behind when it starts
(``remove_leftovers``).
"""
from __future__ import annotations

import asyncio
import datetime as _dt
import json
import logging
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from ..core.frame_export import PREFIX
from ..core.waiting import wait_for
from .chart_file import PREFIX as CHART_PREFIX

log = logging.getLogger("oehoe.plugin")

DOWNLOAD_KEY = "frame_log_download"
ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
HOURS = (1, 24, 168, 0)  # what the page offers; 0: everything
KEEP_S = 600.0
MAX_S = 900.0


def _remove(paths: Iterable[Path]) -> None:
    for path in paths:
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            log.warning("A download of the frame log could not be removed: %s", exc.strerror or exc)


def remove_leftovers(plugin_dir: Path) -> None:
    """At the start of the plugin: what a crash left behind, and an update in the folder of the version before; also the
    file of the charts (chart_file.py)."""
    _remove(path for folder in ("current", "releases/*") for name in (f"{PREFIX}*.zip", f"{CHART_PREFIX}*")
            for path in plugin_dir.glob(f"{folder}/ui/{name}"))


class FrameLogDownloads:
    def __init__(self, config_file: Path, source: Path, page_folder: Path, *,
                 clock: Callable[[], float] = time.time,
                 monotonic: Callable[[], float] = time.monotonic) -> None:
        self.config_file, self.source, self.folder = config_file, Path(source), Path(page_folder)
        self._clock = clock  # what the page shows
        self._monotonic = monotonic  # when the files go: a correction of the clock changes nothing in that
        self._expires = 0.0
        self._seen: Optional[tuple[int, ...]] = None
        self._handled: Optional[str] = None
        self._task: Optional[asyncio.Task] = None
        self.last: Optional[dict[str, Any]] = None

    # ------------------------------------------------------------------ what the page reads

    def status(self) -> Optional[dict[str, Any]]:
        """None when there is no frame log to download."""
        try:
            size = self.source.stat().st_size
        except OSError:
            return None
        if not size or not self.folder.is_dir():
            return None
        return {"bytes": size, "hours": list(HOURS), "last": self.last}

    # ------------------------------------------------------------------ requests

    def _look(self) -> Optional[tuple[int, ...]]:
        try:
            st = self.config_file.stat()
        except OSError:
            return None
        return st.st_ino, st.st_mtime_ns, st.st_size

    def _request(self) -> Optional[dict[str, Any]]:
        try:
            data = json.loads(self.config_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        request = data.get(DOWNLOAD_KEY) if isinstance(data, dict) else None
        if not isinstance(request, dict) or not isinstance(request.get("id"), str) or not ID_RE.fullmatch(request["id"]):
            return None
        return request

    def start(self) -> None:
        """At the start of the plugin: a request that is already there is old."""
        self._seen = self._look()
        self._handled = (self._request() or {}).get("id")

    async def poll(self, changed: Callable[[], None]) -> None:
        """One look: takes files away that are over their time, and starts on a new request. ``changed``: the page
        has something new to read."""
        if self._task is not None:
            return  # one at a time; a request that came meanwhile is seen after it
        if self.last is not None and self.last["state"] == "ready" and self._monotonic() >= self._expires:
            self._remove_files()
            self.last = dict(self.last, state="gone", files=[])
            changed()
        seen = self._look()
        if seen == self._seen:
            return
        self._seen = seen
        request = self._request()
        if request is None or request["id"] == self._handled:
            return
        self._handled = request["id"]
        hours = request.get("hours")
        if type(hours) is not int or hours not in HOURS:
            self._remove_files()
            self.last = {"id": request["id"], "state": "failed", "error": "This period is not known", "files": []}
            changed()
            return
        # what was ready before stays until the new files are there: another window may be fetching it
        self.last = {"id": request["id"], "hours": hours, "state": "busy", "files": []}
        changed()
        self._task = asyncio.create_task(self._make(request["id"], hours, changed))

    async def _make(self, request_id: str, hours: int, changed: Callable[[], None]) -> None:
        answer: dict[str, Any] = {"error": "oeHoe could not make the file; the log has the details"}
        try:
            answer = await self._export(hours)
        except asyncio.CancelledError:
            self._remove_files()
            raise
        except asyncio.TimeoutError:
            answer = {"error": f"It took more than {MAX_S / 60:.0f} minutes. Choose a shorter period"}
        except Exception:
            log.exception("The download of the frame log could not be made")
        finally:
            self._task = None
        if "error" in answer:
            self._remove_files()
            log.warning("The download of the frame log failed: %s", answer["error"])
            self.last = {"id": request_id, "hours": hours, "state": "failed", "error": answer["error"], "files": []}
        else:
            self._remove_files(keep={f["name"] for f in answer["files"]})
            until = self._clock() + KEEP_S
            self._expires = self._monotonic() + KEEP_S
            # never the names in the log: who has a name has the file
            log.info("Frame log ready to download: %d lines in %d file(s), %d bytes", answer["lines"],
                     len(answer["files"]), sum(f["bytes"] for f in answer["files"]))
            self.last = {"id": request_id, "hours": hours, "state": "ready" if answer["files"] else "empty", **answer,
                         "until": until, "until_utc": _dt.datetime.fromtimestamp(until, _dt.timezone.utc).isoformat(timespec="seconds")}
        changed()

    async def _export(self, hours: int) -> dict[str, Any]:
        idle = [ionice, "-c", "3"] if (ionice := shutil.which("ionice")) else []  # the disk too: others go first
        process = await asyncio.create_subprocess_exec(
            *idle, sys.executable, "-P", "-m", "oehoe.core.frame_export", str(self.source), str(self.folder),
            "--hours", str(hours), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            out, err = await wait_for(process.communicate(), MAX_S)
        except BaseException:
            if process.returncode is None:
                process.kill()
                await process.wait()
            raise
        if process.returncode < 0:  # oeHoe itself is being stopped, or the Pi ran out of memory: no error of the export
            return {"error": f"Making the file was broken off (signal {-process.returncode}). Try again"}
        if process.returncode:
            raise RuntimeError(f"exit {process.returncode}: {err.decode('utf-8', 'replace')[-500:]}")
        return json.loads(out)

    def _remove_files(self, keep: Iterable[str] = ()) -> None:
        _remove(p for p in list(self.folder.glob(PREFIX + "*.zip")) if p.name not in keep)

    async def stop(self) -> None:
        task = self._task
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._remove_files()
