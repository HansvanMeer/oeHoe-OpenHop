# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Contract between the addon core and a radio backend.

The core (modem servers, TX scheduler, RX pipeline) knows nothing about the
hardware. A backend (for example ``sx1302`` for the SenseCAP M1) drives the
hardware and follows this contract:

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
import math
import time
from typing import Any, Callable, Optional

# Supported LoRa bandwidths in Hz.
BANDWIDTHS_HZ = (62500, 125000, 250000, 500000)
# What a channel of any board takes, as (lowest, highest): LoRaParams.problems checks with these, and the plugin page
# shows them next to the fields of OpenHop (receiver_caps in runtime.json). A board narrows them for its own receivers.
SF_RANGE = (5, 12)
CODING_RATE_RANGE = (5, 8)  # 4/5 to 4/8
PREAMBLE_RANGE = (6, 65535)  # symbols
TX_POWER_RANGE_DBM = (-9, 30)


def mhz_text(hz: float) -> str:
    """A frequency as OpenHop and the plugin page write it: three decimals, more only when it has them
    (869618000 -> '869.618 MHz', 869462500 -> '869.4625 MHz'). For what a user reads: why a setting is refused."""
    whole, _, decimals = f"{hz / 1e6:.6f}".rstrip("0").partition(".")
    return f"{whole}.{decimals.ljust(3, '0')} MHz"


def khz_text(hz: float) -> str:
    """A bandwidth or a distance in kHz, without needless zeros: 62500 -> '62.5 kHz', 125000 -> '125 kHz'."""
    return f"{hz / 1e3:.3f}".rstrip("0").rstrip(".") + " kHz"


def khz_list(hz_values) -> str:
    """Bandwidths in words: (125000, 250000, 500000) -> '125, 250 or 500 kHz'."""
    names = [khz_text(hz)[:-4] for hz in hz_values]
    return (", ".join(names[:-1]) + " or " + names[-1] if len(names) > 1 else names[0]) + " kHz"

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
            out.append(f"frequency {mhz_text(self.frequency)} is outside 100 to 1100 MHz")
        if self.bandwidth not in BANDWIDTHS_HZ:
            out.append(f"bandwidth {khz_text(self.bandwidth)} is not one of {khz_list(BANDWIDTHS_HZ)}")
        for value, (low, high), what, unit in (
                (self.spreading_factor, SF_RANGE, "spreading factor", ""),
                (self.coding_rate, CODING_RATE_RANGE, "coding rate", ""),
                (self.preamble_length, PREAMBLE_RANGE, "preamble length", ""),
                (self.tx_power, TX_POWER_RANGE_DBM, "TX power", " dBm")):
            if not low <= value <= high:
                out.append(f"{what} {value}{unit} is outside {low} to {high}")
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

    @property
    def noise_key(self) -> tuple:
        """What the noise floor of the channel depends on: when one of these changes, what was measured before does not count
        any more."""
        return self.rx_path, self.params.frequency, self.params.bandwidth, self.rssi_offset_db


# The SNR that a chip reports stops at 4 to 13 dB, however strong the frame is, so the noise that follows from a strong frame
# is tens of dB too high. Below this SNR the noise from the median frame stays the same within 1.5 dB (measured with 108,000
# frames on an SX1250, an SX1261 and two SX1262; and 640 strong ones on an SX1302 at 125 kHz, with an SNR of 4 to 8 dB).
NOISE_BELOW_SNR_DB = 4.0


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
    coding_rate: Optional[int] = None  # of the sender, from the header of the frame; None when the radio does not tell it
    source: str = ""  # for example "sx1302" or "sx1261"
    tmst: Optional[int] = None  # concentrator counter in µs, when known
    received_at: float = dataclasses.field(default_factory=time.monotonic)
    signal_rssi: Optional[float] = None  # dBm, when the radio gives it apart from the channel RSSI
    received_utc: float = dataclasses.field(default_factory=time.time)  # when it reached oeHoe, UTC
    # A header that failed its check: no payload (crc_ok False), the RSSI as the radio measured it right after
    # the error (instantaneous), the SNR None when the radio gives none. Only counted and logged, never passed on.
    header_error: bool = False
    # The frequency of the sender minus that of this receiver, in Hz, when the radio measures it, and the correction of
    # the frequency of this receiver (Hz) that it was measured with.
    freq_offset_hz: Optional[float] = None
    freq_correction_hz: int = 0
    # From a second receiver of the channel: it goes to ``on_second_rx`` too, so what is counted per receiver counts it
    # there (oehoe/core/nodes.py).
    second: bool = False

    @property
    def noise_dbm(self) -> Optional[float]:
        """The noise in the channel during this frame, on the scale of its RSSI; None for a frame that is too strong to tell
        (NOISE_BELOW_SNR_DB). The RSSI of a frame is its signal and the noise together, the SNR their ratio."""
        if self.snr is None or self.snr >= NOISE_BELOW_SNR_DB:
            return None
        return self.rssi - 10.0 * math.log10(1.0 + 10.0 ** (self.snr / 10.0))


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
    # What a backend knows of how it checked, for the frame log and the status (empty when it does not say):
    started_utc: Optional[float] = None  # when the CAD began (time.time())
    symbols: Optional[int] = None  # the symbols it listened for, and its cadDetPeak and cadDetMin
    det_peak: Optional[int] = None
    det_min: Optional[int] = None
    settings_from: str = ""  # "OpenHop" (its SET_CAD_PARAMS) or "oeHoe" (the default of the backend)
    radio: str = ""  # the radio that checked, on a board with a radio per channel
    frame_on: str = ""  # busy without a CAD: a frame came in on this radio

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
    assumed: bool = False  # TX_SENT without a word from the radio: counted as sent, but its timing says nothing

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
    # A line of normal working that comes again and again (the mirror that received a frame the first receiver missed):
    # for the log, where it helps a search, and not for the list of events on the page. Only for "info".
    routine: bool = False


RxCallback = Callable[[RxFrame], None]
EventCallback = Callable[[HealthEvent], None]
# A frame of a second receiver, and whether the first receiver of its channel reported the same transmission (None: not
# known, for a frame with a CRC or header error)
SecondRxCallback = Callable[[RxFrame, Optional[bool]], None]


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

    #: Set by the core before :meth:`start`: every frame of a second receiver, also with an error, for the frame log and
    #: for what is counted per receiver. A backend with a second radio on the channel of the first gives each transmission
    #: once through ``on_rx``, and calls this (in the event loop) for each frame that second radio received.
    on_second_rx: Optional[SecondRxCallback] = None

    def first_frames(self) -> list[tuple[RxFrame, bool]]:
        """For a backend with a second receiver on a channel: the frames that went through ``on_rx`` from the first one, and of
        which it became known since the last call whether the second receiver had the same transmission too."""
        return []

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

    def update_channels(self, channels: list[ChannelSpec]) -> None:
        """The channel plan changed without a need to restart the hardware, for example a new TX power or
        preamble, which go with each packet: keep it, so that what the backend reports about its channels
        follows OpenHop at once. The core calls it instead of :meth:`reconfigure` for such a change."""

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

    async def rearm(self, channel: ChannelSpec) -> CadOutcome:
        """Set the receiver of this channel up again with a CAD, for the watchdog of the core
        (:meth:`rx_watchdog_channels`): also on a channel that has no CAD before its transmissions.

        ``enabled`` False or the reason ``no_answer`` says that it was not done. The core never
        calls this concurrently with ``transmit()``.
        """
        return await self.cad(channel)

    def validate_channels(self, channels: list[ChannelSpec]) -> list[str]:
        """Check whether the channel plan fits this hardware; return the problems."""
        return []

    def tx_problem(self, channel: ChannelSpec) -> Optional[str]:
        """Why this hardware cannot transmit on this channel with the settings it has now, or None.

        For settings that the hardware receives but cannot send: the plan is good and the channel receives, and the
        core refuses the transmissions with this reason (in words for the log and the page). Not for a channel on which
        transmitting is switched off (``tx_enabled``): that is the choice of the user.
        """
        return None

    def supports_rx_boost(self, channel: ChannelSpec) -> bool:
        """Whether the receiver of this channel has a boosted RX gain (SET_RX_BOOST)."""
        return False

    def rx_boost_default(self, channel: ChannelSpec) -> bool:
        """The RX boost of this channel when nothing chose it (``rx_boost`` None)."""
        return True

    def noise_floor_dbm(self, channel_id: str) -> Optional[float]:
        """Best estimate of the noise floor of a channel, or None."""
        return None

    def second_noise_floor_dbm(self, channel_id: str) -> Optional[float]:
        """The noise floor of the second receiver of this channel (``on_second_rx``), at the antenna connector as that of
        the channel; None: it has none, or its noise is not measured apart."""
        return None

    def rx_extra_offset_db(self, channel: ChannelSpec) -> float:
        """dB to add to every RSSI of this channel on top of its ``rssi_offset_db``: a gain that
        the board changes itself while it runs. 0 by default."""
        return 0.0

    def temperature_c(self) -> Optional[float]:
        """Temperature of the radio or concentrator, or None."""
        return None

    def spectrum_page(self) -> Optional[dict[str, Any]]:
        """The chart of the level across the band for the plugin page (``core/spectrum.py``), while a radio of this backend
        measures it and the board has no extension that shows it; else None."""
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
