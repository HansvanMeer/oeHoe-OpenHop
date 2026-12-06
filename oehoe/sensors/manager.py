# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Polls the sensors of the board and keeps the latest reading of each.

OpenHop asks for a reading over HTTP (``/api/sensors/<id>``); the answer comes
from this cache, so a slow or broken sensor never holds up OpenHop.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Optional

from .drivers import Reader, SensorSpec

log = logging.getLogger("oehoe.sensors")


class SensorReading:
    __slots__ = ("ok", "data", "error", "at")

    def __init__(self, ok: bool, data: Optional[dict[str, Any]] = None, error: str = "", at: float = 0.0) -> None:
        self.ok = ok
        self.data = data or {}
        self.error = error
        self.at = at


class SensorManager:
    def __init__(self, specs: tuple[SensorSpec, ...], readers: dict[str, Reader], poll_interval_s: float = 30.0) -> None:
        self.specs = specs
        self.readers = readers
        self.poll_interval_s = max(1.0, float(poll_interval_s))
        self.readings: dict[str, SensorReading] = {}
        self._failures: dict[str, int] = {}  # failed rounds in a row
        self._ok_once: set[str] = set()
        self._warned: set[str] = set()
        self._task: Optional[asyncio.Task] = None

    def spec(self, sensor_id: str) -> Optional[SensorSpec]:
        return next((s for s in self.specs if s.id == sensor_id), None)

    async def start(self) -> None:
        await self.poll_once()
        self._task = asyncio.create_task(self._loop(), name="sensors")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self.poll_interval_s)
            await self.poll_once()

    async def poll_once(self) -> None:
        for spec in self.specs:
            reader = self.readers.get(spec.id)
            if reader is None:
                continue
            try:
                data = await asyncio.to_thread(reader.read)
                reading = SensorReading(True, data, at=time.monotonic())
            except Exception as exc:  # a sensor must never stop the others or the addon
                reading = SensorReading(False, error=f"{type(exc).__name__}: {exc}", at=time.monotonic())
            before = self.readings.get(spec.id)
            failures = 0 if reading.ok else self._failures.get(spec.id, 0) + 1
            self._failures[spec.id] = failures
            # Warn once when a working sensor fails, or after three failed rounds
            # for one that never worked (the concentrator reports its temperature
            # only some 30 s after the start of lora_pkt_fwd).
            warn = not reading.ok and (
                (failures == 1 and before is not None and before.ok)
                or (failures == 3 and spec.id not in self._ok_once)
            )
            if warn:
                log.warning("sensor %s (%s): %s", spec.id, spec.type, reading.error)
                self._warned.add(spec.id)
            elif reading.ok and spec.id in self._warned:
                log.info("sensor %s (%s) reads again", spec.id, spec.type)
                self._warned.discard(spec.id)
            if reading.ok:
                self._ok_once.add(spec.id)
            self.readings[spec.id] = reading

    def current(self, sensor_id: str) -> SensorReading:
        """The latest reading; one older than three poll rounds counts as missing."""
        reading = self.readings.get(sensor_id)
        if reading is None:
            return SensorReading(False, error="not read yet")
        if reading.ok and time.monotonic() - reading.at > 3 * self.poll_interval_s:
            return SensorReading(False, error="reading is too old", at=reading.at)
        return reading

    def summary(self) -> list[dict[str, Any]]:
        out = []
        now = time.monotonic()
        for spec in self.specs:
            reading = self.current(spec.id)
            entry: dict[str, Any] = {"id": spec.id, "type": spec.type, "label": spec.label, "ok": reading.ok}
            if reading.ok:
                entry["data"] = dict(reading.data)
            else:
                entry["error"] = reading.error
            if reading.at:
                entry["age_s"] = round(now - reading.at, 1)
            out.append(entry)
        return out
