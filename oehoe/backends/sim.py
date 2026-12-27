# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Simulation backend: no hardware, but the behaviour of the contract.

Meant for tests and for running the addon without a radio
(``backend: {type: sim}``). Transmitting takes the computed airtime (scaled by
``time_scale``); receiving is done with ``inject()``. A CAD (``cad()``) is
clear, unless a test puts outcomes in ``next_cads``.
"""

from __future__ import annotations

import asyncio
import dataclasses
import time
from typing import Any, Optional

from ..core.airtime import airtime_ms
from .base import (
    TX_SENT,
    CadOutcome,
    CadParams,
    ChannelSpec,
    EventCallback,
    LbtOutcome,
    RadioBackend,
    RxCallback,
    RxFrame,
    TxResult,
)


@dataclasses.dataclass
class SimTransmission:
    channel_id: str
    payload: bytes
    started_at: float
    ended_at: float
    tx_power: int


class SimBackend(RadioBackend):
    name = "sim"

    def __init__(self, board: Optional[dict] = None, region: str = "EU868", options: Optional[dict] = None) -> None:
        options = dict(options or {})
        self.time_scale = float(options.get("time_scale", 1.0))
        self.noise_floor = options.get("noise_floor_dbm", -118.0)
        self.temperature = options.get("temperature_c", 35.0)
        self.channels: dict[str, ChannelSpec] = {}
        self.transmissions: list[SimTransmission] = []
        self.on_rx: Optional[RxCallback] = None
        self.on_event: Optional[EventCallback] = None
        self.started = False
        self._busy = False
        self.max_concurrency_seen = 0
        # Results for the next transmissions and CADs (for tests).
        self.next_results: list[TxResult] = []
        self.next_cads: list[CadOutcome] = []
        self.cads: list[tuple[str, Optional[CadParams]]] = []
        self.loopback = bool(options.get("loopback", False))
        self.reconfigure_count = 0

    async def start(self, channels: list[ChannelSpec], on_rx: RxCallback, on_event: EventCallback) -> None:
        self.channels = {ch.id: ch for ch in channels}
        self.on_rx = on_rx
        self.on_event = on_event
        self.started = True

    async def stop(self) -> None:
        self.started = False

    async def reconfigure(self, channels: list[ChannelSpec]) -> None:
        self.channels = {ch.id: ch for ch in channels}
        self.reconfigure_count += 1

    def update_channels(self, channels: list[ChannelSpec]) -> None:
        self.channels = {ch.id: ch for ch in channels}

    async def transmit(self, channel: ChannelSpec, payload: bytes) -> TxResult:
        if self._busy:
            # This must never happen: the TX scheduler sends one packet at a time.
            self.max_concurrency_seen = 2
            raise RuntimeError("SimBackend: second transmission while one is in flight")
        self._busy = True
        self.max_concurrency_seen = max(self.max_concurrency_seen, 1)
        try:
            p = channel.params
            ms = airtime_ms(len(payload), p.spreading_factor, p.bandwidth, p.coding_rate, p.preamble_length)
            start = time.monotonic()
            if self.next_results:
                result = self.next_results.pop(0)
                await asyncio.sleep(0)
            else:
                await asyncio.sleep(ms / 1000.0 * self.time_scale)
                result = TxResult(
                    TX_SENT,
                    airtime_ms=ms,
                    lbt=LbtOutcome(enabled=channel.energy_threshold_dbm is not None, threshold_dbm=channel.energy_threshold_dbm),
                )
            self.transmissions.append(SimTransmission(channel.id, bytes(payload), start, time.monotonic(), p.tx_power))
            if self.loopback and result.ok:
                self.inject(payload, channel.id)
            return result
        finally:
            self._busy = False

    async def cad(self, channel: ChannelSpec, params: Optional[CadParams] = None) -> CadOutcome:
        if self._busy:
            self.max_concurrency_seen = 2
            raise RuntimeError("SimBackend: CAD while a transmission is in flight")
        self._busy = True
        try:
            self.cads.append((channel.id, params))
            await asyncio.sleep(0)
            if self.next_cads:
                return self.next_cads.pop(0)
            if not channel.cad_enabled:
                return CadOutcome(enabled=False, reason="disabled")
            return CadOutcome(enabled=True, reason="clear", duration_ms=35.0)
        finally:
            self._busy = False

    def inject(
        self,
        payload: bytes,
        channel_id: Optional[str] = None,
        *,
        frequency: Optional[int] = None,
        bandwidth: Optional[int] = None,
        spreading_factor: Optional[int] = None,
        rssi: float = -90.0,
        snr: float = 7.5,
        crc_ok: bool = True,
        source: Optional[str] = None,
    ) -> None:
        """Pretend the hardware received a frame."""
        if self.on_rx is None:
            raise RuntimeError("SimBackend is not started")
        ch = self.channels.get(channel_id) if channel_id else None
        if ch is not None:
            frequency = frequency or ch.params.frequency
            bandwidth = bandwidth or ch.params.bandwidth
            spreading_factor = spreading_factor or ch.params.spreading_factor
            if source is None:
                source = ch.rx_path if ch.rx_path in ("sx1261", "radio_b") else "sx1302"
        self.on_rx(
            RxFrame(
                payload=bytes(payload),
                frequency=int(frequency or 0),
                bandwidth=int(bandwidth or 0),
                spreading_factor=int(spreading_factor or 0),
                rssi=rssi,
                snr=snr,
                crc_ok=crc_ok,
                source=source or "",
            )
        )

    def supports_rx_boost(self, channel: ChannelSpec) -> bool:
        return channel.rx_path in ("sx1261", "radio_b")

    def rx_watchdog_channels(self, channels: list[ChannelSpec]) -> list[str]:
        return [ch.id for ch in channels if ch.rx_path == "sx1261"]  # as the SX1302 backend

    def noise_floor_dbm(self, channel_id: str) -> Optional[float]:
        return None if self.noise_floor is None else float(self.noise_floor)

    def temperature_c(self) -> Optional[float]:
        return None if self.temperature is None else float(self.temperature)

    def status(self) -> dict[str, Any]:
        return {"state": "running" if self.started else "stopped", "transmissions": len(self.transmissions)}
