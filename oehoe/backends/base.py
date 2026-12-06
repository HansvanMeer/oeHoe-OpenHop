# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Contract between the addon core and a radio backend.

The core (modem servers, TX scheduler, RX pipeline) knows nothing about the
hardware. A backend (for example ``sx1302`` for the SenseCAP M1, or later
``sx126x`` for the lora-pcbs boards) drives the hardware and follows this
contract:

- ``start()`` powers up the hardware with a channel plan and reports every
  received frame through ``on_rx`` and every health event through
  ``on_event``. Both callbacks must be called from the asyncio event loop
  thread (use ``loop.call_soon_threadsafe`` from other threads).
- ``transmit()`` sends one packet on one channel, with the energy threshold
  (RSSI) when configured, and only returns once the transmission has
  finished.
- ``cad()`` does one CAD on a channel, at OpenHop's request (``CAD_REQUEST``):
  OpenHop waits and retries when the channel is busy, the backend
  does not. A backend without CAD answers "unsupported".
- The core never calls ``transmit()`` and ``cad()`` concurrently: there is at
  most one action in flight.
- Own-echo detection, deduplication and mapping a frame to a channel are done
  by the core. A backend therefore reports every frame, including frames with
  a CRC error (``crc_ok`` false), so the core can count CRC errors per channel.
"""

from __future__ import annotations

import abc
import dataclasses
import time
from typing import Any, Callable, Optional

# Supported LoRa bandwidths in Hz.
BANDWIDTHS_HZ = (62500, 125000, 250000, 500000)

# Outcome of a transmission.
TX_SENT = "sent"  # transmitted
TX_BLOCKED = "blocked"  # not transmitted: channel busy (LBT) or duty cycle
TX_DROPPED = "dropped"  # not transmitted: too late or displaced; may be retried
TX_ERROR = "error"  # not transmitted: hardware or configuration error


@dataclasses.dataclass(frozen=True)
class LoRaParams:
    """Air settings of one channel."""

    frequency: int  # Hz
    bandwidth: int  # Hz, one of BANDWIDTHS_HZ
    spreading_factor: int  # 5 to 12
    coding_rate: int  # 5 to 8, meaning 4/5 to 4/8
    preamble_length: int = 16
    sync_word: int = 0x12  # PHY sync word; 0x12 is private (MeshCore)
    tx_power: int = 14  # dBm

    def problems(self) -> list[str]:
        """Return a list of problems with the values (empty when valid)."""
        out: list[str] = []
        if not 100_000_000 <= self.frequency <= 1_100_000_000:
            out.append(f"frequency {self.frequency} Hz is outside 100 to 1100 MHz")
        if self.bandwidth not in BANDWIDTHS_HZ:
            out.append(f"bandwidth {self.bandwidth} Hz is not supported")
        if not 5 <= self.spreading_factor <= 12:
            out.append(f"spreading factor {self.spreading_factor} is outside 5 to 12")
        if not 5 <= self.coding_rate <= 8:
            out.append(f"coding rate {self.coding_rate} is outside 5 to 8")
        if not 6 <= self.preamble_length <= 65535:
            out.append(f"preamble length {self.preamble_length} is outside 6 to 65535")
        if not -9 <= self.tx_power <= 30:
            out.append(f"TX power {self.tx_power} dBm is outside -9 to 30")
        return out


@dataclasses.dataclass(frozen=True)
class ChannelSpec:
    """One channel of the channel plan, as given to the backend."""

    id: str
    params: LoRaParams
    # Which receiver the channel uses. Backend specific:
    # sx1302: "multisf" (SX1302 multi-SF chain, 125 kHz), "lora_std"
    # (SX1302 LoRa standard chain, 125/250/500 kHz) or "sx1261" (the side radio).
    rx_path: str
    cad_enabled: bool = True  # CAD before every transmission on this channel
    # Energy threshold: right before transmitting, the HAL measures the RSSI
    # on the channel and does not transmit when it is above this level (dBm).
    # None: off. Built on the "LBT" of the Semtech HAL; in oeHoe LBT only means
    # OpenHop's CAD-and-wait.
    energy_threshold_dbm: Optional[int] = None
    tx_enabled: bool = True  # transmitting on this channel is allowed
    # RX boosted gain on an SX126x receiver (SX1261/SX1262): None = backend default.
    rx_boost: Optional[bool] = None
    # Correction added to the RSSI (and noise floor) of this channel before it is
    # reported to OpenHop. The receivers on one board differ (for example the
    # SX1302 chains versus the SX1261 side radio, or an external LNA); this
    # makes their values comparable. Applied by the core, not by the backend.
    rssi_offset_db: float = 0.0


@dataclasses.dataclass
class RxFrame:
    """One received frame, as reported by the hardware."""

    payload: bytes
    frequency: int  # Hz
    bandwidth: int  # Hz
    spreading_factor: int
    rssi: float  # dBm
    snr: float  # dB
    crc_ok: bool = True
    coding_rate: Optional[int] = None
    source: str = ""  # for example "sx1302" or "sx1261"
    tmst: Optional[int] = None  # concentrator counter in µs, when known
    received_at: float = dataclasses.field(default_factory=time.monotonic)
    signal_rssi: Optional[float] = None  # dBm, when the radio gives it apart from the channel RSSI
    received_utc: float = dataclasses.field(default_factory=time.time)  # when it reached oeHoe, UTC


@dataclasses.dataclass(frozen=True)
class CadParams:
    """CAD settings from OpenHop's ``SET_CAD_PARAMS`` (for example from its CAD calibration)."""

    symbol_code: int = 0x02  # number of symbols as RadioLib code: 0x00=1, 0x01=2, 0x02=4, 0x03=8, 0x04=16
    det_peak: int = 0  # cadDetPeak; 0 = the backend's default for the SF
    det_min: int = 0  # cadDetMin; 0 = the backend's default
    exit_mode: int = 0  # always 0 from OpenHop; not used


@dataclasses.dataclass
class CadOutcome:
    """Outcome of a CAD (``RadioBackend.cad()``), or the CAD part of a TX ACK."""

    enabled: bool  # False: no CAD ran (unsupported, disabled)
    detected: bool = False  # activity found: the channel is busy
    retries: int = 0
    reason: str = ""  # "clear", "busy", "unsupported", "disabled", "busy_own_tx",
    # or, when the CAD did not finish: "cad_timeout", "cad_error", "scan_error", "no_answer"
    duration_ms: Optional[float] = None
    noisefloor_dbm: Optional[float] = None

    @property
    def finished(self) -> bool:
        """True when the CAD ran to the end and says something about the channel."""
        return self.enabled and self.reason in ("clear", "busy", "busy_own_tx")


@dataclasses.dataclass
class LbtOutcome:
    """Outcome of the LBT before a transmission."""

    enabled: bool
    passed: bool = True
    rssi_dbm: Optional[float] = None
    threshold_dbm: Optional[float] = None


@dataclasses.dataclass
class TxResult:
    """Result of ``RadioBackend.transmit()``."""

    status: str  # one of TX_SENT, TX_BLOCKED, TX_DROPPED, TX_ERROR
    airtime_ms: float = 0.0
    cad: Optional[CadOutcome] = None
    lbt: Optional[LbtOutcome] = None
    error: Optional[str] = None

    @property
    def ok(self) -> bool:
        return self.status == TX_SENT


@dataclasses.dataclass
class HealthEvent:
    """A health event of the hardware."""

    kind: str  # for example "pktfwd_restart", "cad_timeout", "sx1261_deep_reset"
    severity: str = "info"  # "info", "warning" or "error"
    detail: str = ""
    at: float = dataclasses.field(default_factory=time.time)


RxCallback = Callable[[RxFrame], None]
EventCallback = Callable[[HealthEvent], None]


class RadioBackend(abc.ABC):
    """Base class for a radio backend.

    Every board has several radios or channels and one antenna connector for
    receiving and transmitting. The core sends one packet at a time over
    all channels, CAD included. A backend must make sure that no radio
    and no channel of the board receives while a transmission is on the air:
    from the start of ``transmit()`` until the transmitter is done.
    """

    #: Short name, for example "sx1302" or "sim".
    name: str = "backend"

    @abc.abstractmethod
    async def start(
        self,
        channels: list[ChannelSpec],
        on_rx: RxCallback,
        on_event: EventCallback,
    ) -> None:
        """Power up the hardware with this channel plan and start receiving."""

    @abc.abstractmethod
    async def stop(self) -> None:
        """Shut the hardware down cleanly."""

    @abc.abstractmethod
    async def reconfigure(self, channels: list[ChannelSpec]) -> None:
        """Apply a new channel plan (may restart the hardware)."""

    @abc.abstractmethod
    async def transmit(self, channel: ChannelSpec, payload: bytes) -> TxResult:
        """Send one packet on one channel, with the energy threshold as configured.

        Only returns once the transmission has finished (or failed). The core
        never calls this concurrently. No radio or channel of the board may
        receive while the packet is on the air (one antenna).
        """

    async def cad(self, channel: ChannelSpec, params: Optional[CadParams] = None) -> CadOutcome:
        """One CAD on this channel, at OpenHop's request.

        No retries: OpenHop waits and asks again when the channel is busy.
        The core never calls this concurrently with ``transmit()``.
        """
        return CadOutcome(enabled=False, reason="unsupported")

    def validate_channels(self, channels: list[ChannelSpec]) -> list[str]:
        """Check whether the channel plan fits this hardware; return the problems."""
        return []

    def supports_rx_boost(self, channel: ChannelSpec) -> bool:
        """Whether the receiver of this channel has a boosted RX gain (SET_RX_BOOST)."""
        return False

    def rx_boost_default(self, channel: ChannelSpec) -> bool:
        """The RX boost of this channel when nothing chose it (``rx_boost`` None)."""
        return True

    def noise_floor_dbm(self, channel_id: str) -> Optional[float]:
        """Best estimate of the noise floor of a channel, or None."""
        return None

    def temperature_c(self) -> Optional[float]:
        """Temperature of the radio or concentrator, or None."""
        return None

    def status(self) -> dict[str, Any]:
        """Backend state for the API and monitoring."""
        return {}

    def rx_watchdog_channels(self, channels: list[ChannelSpec]) -> list[str]:
        """The channels whose receiver can stop receiving on its own and is set up again by a
        CAD; the core watches them. Empty: none."""
        return []

    def rx_diagnostics(self) -> list[str]:
        """Recent lines about the state of the receivers, for the log when a channel stays silent."""
        return []
