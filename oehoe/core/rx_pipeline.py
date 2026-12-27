# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""The RX pipeline: from a hardware frame to the right virtual modem.

Behaviour:

1. frames with a CRC error are counted per channel (with their SNR band) and
   not passed on;
2. a frame that is byte for byte the same as one less than 0.5 s earlier (one
   transmission read out by two demodulators) is not passed on again. Repeats
   by neighbours and echoes of our own packets do go to OpenHop: it recognises
   its own echo and learns return paths and neighbour links from the copies;
3. mapping to a channel is strict: frequency (multi-SF and LoRa standard
   ±50 kHz, SX1261 ±100 kHz), bandwidth and spreading factor must match.

The RX pipeline also remembers on which channel a packet arrived first. For a
channel group the TX scheduler then repeats it on that channel first.
"""

from __future__ import annotations

import collections
import dataclasses
import hashlib
import logging
import statistics
import time
from typing import Callable, Optional

from ..backends.base import ChannelSpec, RxFrame
from .packet import stable_hash

log = logging.getLogger("oehoe.rx")

# Frequency tolerance per receiver.
FREQ_TOLERANCE_HZ = {"multisf": 50_000, "lora_std": 50_000, "sx1261": 100_000, "radio_b": 100_000}
DEFAULT_FREQ_TOLERANCE_HZ = 50_000

# Which receivers belong to a source. A source that is the receiver of a channel in the plan
# (a backend that names the receiver of each frame) only goes to that receiver; a backend that
# reports another source is not restricted.
SOURCE_RX_PATHS = {"sx1302": {"multisf", "lora_std"}, "sx1261": {"sx1261"}, "radio_b": {"radio_b"}}
# ... and of a frame that a second receiver took (RxFrame.second): the receiver whose channel it receives too.
SECOND_RX_PATHS = {"sx1261": {"radio_b"}}


# SNR bands (dB) of received frames, with a good and with a bad CRC. SF7 cannot
# be decoded below about -7.5 dB (SF8 -10, SF9 -12.5, ...). A bad CRC at a low
# SNR points to a weak signal or a false detection, a bad CRC at a good SNR to a
# collision or interference.
# Bands of 2.5 dB from -20 to +10 dB, as on the Charts tab of the plugin page.
SNR_BAND_STEP_DB = 2.5
SNR_BAND_LOW_DB = -20.0
SNR_BAND_HIGH_DB = 10.0
SNR_BANDS = (
    (f"<{SNR_BAND_LOW_DB:g}",)
    + tuple(
        f"{SNR_BAND_LOW_DB + i * SNR_BAND_STEP_DB:g}..{SNR_BAND_LOW_DB + (i + 1) * SNR_BAND_STEP_DB:g}"
        for i in range(int((SNR_BAND_HIGH_DB - SNR_BAND_LOW_DB) / SNR_BAND_STEP_DB))
    )
    + (f">={SNR_BAND_HIGH_DB:g}",)
)


NOISE_MAX_AGE_S = 3600.0  # a packet that came longer ago says nothing of the noise now


def snr_band(snr: float) -> str:
    if snr < SNR_BAND_LOW_DB:
        return SNR_BANDS[0]
    if snr >= SNR_BAND_HIGH_DB:
        return SNR_BANDS[-1]
    return SNR_BANDS[1 + int((snr - SNR_BAND_LOW_DB) // SNR_BAND_STEP_DB)]


@dataclasses.dataclass
class RxChannelStats:
    received: int = 0
    delivered: int = 0
    crc_errors: int = 0
    header_errors: int = 0  # only from a backend that reports them as frames (header_error)
    duplicate_dropped: int = 0
    undelivered: int = 0  # no OpenHop connected
    last_rssi: Optional[float] = None
    last_snr: Optional[float] = None
    last_rx_at: Optional[float] = None
    last_frame_at: Optional[float] = None  # any frame, also with a CRC error (UTC)
    # The same two moments on the clock that never jumps (time.monotonic), to calculate with; not in the status.
    last_rx_mono: Optional[float] = None
    last_frame_mono: Optional[float] = None
    crc_errors_at_last_rx: int = 0  # crc_errors when the last good packet came (for the watchdog)
    rearms: int = 0  # how often the core set the receiver up again after a silence
    snr_bands_ok: dict = dataclasses.field(default_factory=lambda: dict.fromkeys(SNR_BANDS, 0))
    snr_bands_crc_error: dict = dataclasses.field(default_factory=lambda: dict.fromkeys(SNR_BANDS, 0))
    # The noise during the last weak packets (RxFrame.noise_dbm), as (when, dBm): the noise floor when the hardware does not
    # measure it.
    noise_samples: collections.deque = dataclasses.field(default_factory=lambda: collections.deque(maxlen=20))
    clock: dataclasses.InitVar[Callable[[], float]] = time.monotonic

    def __post_init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock

    def noise_seen(self, noise_dbm: float) -> None:
        self.noise_samples.append((self._clock(), noise_dbm))

    def noise_floor_estimate(self) -> Optional[float]:
        """The median of the noise during the last weak packets; None when none came in the last NOISE_MAX_AGE_S."""
        now = self._clock()
        noise = [dbm for at, dbm in self.noise_samples if now - at <= NOISE_MAX_AGE_S]
        return round(statistics.median(noise), 2) if noise else None

    def as_dict(self) -> dict:
        inside = ("noise_samples", "crc_errors_at_last_rx", "last_rx_mono", "last_frame_mono")
        out = {k: v for k, v in dataclasses.asdict(self).items() if k not in inside}
        out["noise_floor_estimate"] = self.noise_floor_estimate()
        return out


class _TimedSet:
    """Keys with a timestamp that expire after a window."""

    def __init__(self, window_s: float, clock: Callable[[], float]) -> None:
        self.window_s = window_s
        self._clock = clock
        self._items: "collections.OrderedDict[object, tuple[float, object]]" = collections.OrderedDict()

    def _prune(self, now: float) -> None:
        horizon = now - self.window_s
        while self._items:
            key, (t, _) = next(iter(self._items.items()))
            if t >= horizon:
                break
            self._items.popitem(last=False)

    def add(self, key: object, value: object = None) -> None:
        now = self._clock()
        self._prune(now)
        self._items.pop(key, None)
        self._items[key] = (now, value)

    def get(self, key: object) -> Optional[tuple[float, object]]:
        self._prune(self._clock())
        return self._items.get(key)

    def __contains__(self, key: object) -> bool:
        return self.get(key) is not None

    def __len__(self) -> int:
        self._prune(self._clock())
        return len(self._items)


DeliverCallback = Callable[[str, ChannelSpec, RxFrame], bool]
# Every frame on a channel of the plan, once: with a CRC error, or good and not a double.
# Gets the frame as the hardware gave it and the RSSI offset of the channel.
FrameCallback = Callable[[RxFrame, ChannelSpec, float], None]
# dB on top of the rssi_offset_db of a channel that can change while running (a gain that the board changes).
ExtraOffset = Callable[[ChannelSpec], float]


class RxPipeline:
    def __init__(
        self,
        channels: list[ChannelSpec],
        radio_of_channel: dict[str, str],
        deliver: DeliverCallback,
        *,
        dedup_window_s: float = 0.5,
        origin_window_s: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
        on_frame: Optional[FrameCallback] = None,
        extra_offset: Optional[ExtraOffset] = None,
    ) -> None:
        self._channels = list(channels)
        self._on_frame = on_frame
        self._extra_offset = extra_offset
        self._radio_of_channel = dict(radio_of_channel)
        self._deliver = deliver
        self._clock = clock
        self._seen = _TimedSet(dedup_window_s, clock)
        self._origin = _TimedSet(origin_window_s, clock)
        self.stats = {ch.id: RxChannelStats(clock=clock) for ch in channels}
        self.unmatched = 0
        self.unmatched_crc = 0
        self.sf_mismatch = 0

    def update_channels(self, channels: list[ChannelSpec]) -> None:
        before = {ch.id: ch.noise_key for ch in self._channels}
        self._channels = list(channels)
        for ch in channels:
            stats = self.stats.setdefault(ch.id, RxChannelStats(clock=self._clock))
            if before.get(ch.id) != ch.noise_key:
                stats.noise_samples.clear()  # another frequency, bandwidth or receiver, or not in the plan just before

    # ------------------------------------------------------------------

    def rssi_offset(self, ch: ChannelSpec) -> float:
        """The correction of every RSSI on this channel: its ``rssi_offset_db`` and what the hardware adds
        while running (``extra_offset``, for example a gain that the board changes)."""
        extra = 0.0
        if self._extra_offset is not None:
            try:
                extra = float(self._extra_offset(ch) or 0.0)
            except Exception:  # a correction may never stop the reception
                log.exception("The extra RSSI correction of channel %s failed; 0 dB used", ch.id)
        return (ch.rssi_offset_db or 0.0) + extra

    def _frame(self, frame: RxFrame, ch: ChannelSpec, offset: Optional[float] = None) -> None:
        if self._on_frame is not None:
            try:
                self._on_frame(frame, ch, self.rssi_offset(ch) if offset is None else offset)
            except Exception:  # the frame log may never stop the reception
                log.exception("Frame log failed for a frame on channel %s", ch.id)

    def origin_channel(self, radio_id: str, payload: bytes) -> Optional[str]:
        """On which channel of this radio did this packet arrive first?"""
        hit = self._origin.get((radio_id, stable_hash(payload)))
        return hit[1] if hit else None  # type: ignore[return-value]

    def match_channel(self, frame: RxFrame) -> Optional[ChannelSpec]:
        allowed_paths = (SECOND_RX_PATHS if frame.second else SOURCE_RX_PATHS).get(frame.source)
        if allowed_paths is None and frame.source and any(ch.rx_path == frame.source for ch in self._channels):
            allowed_paths = {frame.source}  # two radios on one frequency: each frame to its own radio
        freq_only = None
        for ch in self._channels:
            if allowed_paths is not None and ch.rx_path not in allowed_paths:
                continue
            tolerance = FREQ_TOLERANCE_HZ.get(ch.rx_path, DEFAULT_FREQ_TOLERANCE_HZ)
            if abs(frame.frequency - ch.params.frequency) > tolerance:
                continue
            if frame.bandwidth and frame.bandwidth != ch.params.bandwidth:
                continue
            if frame.spreading_factor and frame.spreading_factor != ch.params.spreading_factor:
                freq_only = ch
                continue
            return ch
        if freq_only is not None:
            self.sf_mismatch += 1
            log.debug(
                "RX on %.3f MHz with SF%d does not match channel %s (SF%d); not passed on",
                frame.frequency / 1e6,
                frame.spreading_factor,
                freq_only.id,
                freq_only.params.spreading_factor,
            )
        return None

    def handle(self, frame: RxFrame) -> None:
        ch = self.match_channel(frame)
        raw = frame
        if frame.header_error:
            # A header that failed its check: only for the frame log (the backend counts it itself).
            if ch is not None:
                self.stats[ch.id].header_errors += 1
                self._frame(raw, ch)
            return
        if not frame.crc_ok:
            if ch is not None:
                self.stats[ch.id].last_frame_at = time.time()
                self.stats[ch.id].last_frame_mono = time.monotonic()
                self.stats[ch.id].crc_errors += 1
                self.stats[ch.id].snr_bands_crc_error[snr_band(frame.snr)] += 1
                self._frame(raw, ch)
            else:
                self.unmatched_crc += 1
            return
        if ch is None:
            self.unmatched += 1
            return
        offset = self.rssi_offset(ch)
        if offset:
            # Make the receivers comparable before anything is reported. Rounded to 0.01 dB, the step of the
            # corrections: a sum of two floats otherwise carries a binary tail into every report
            # (-37.0 + -19.48 = -56.480000000000004).
            frame = dataclasses.replace(frame, rssi=round(frame.rssi + offset, 2))
        stats = self.stats[ch.id]
        stats.received += 1
        stats.snr_bands_ok[snr_band(frame.snr)] += 1
        stats.last_rssi = frame.rssi
        stats.last_snr = frame.snr
        stats.last_rx_at = stats.last_frame_at = time.time()
        stats.last_rx_mono = stats.last_frame_mono = time.monotonic()
        stats.crc_errors_at_last_rx = stats.crc_errors
        noise = frame.noise_dbm
        if noise is not None and not frame.second:  # the noise of the receiver of this channel, not of another one
            stats.noise_seen(noise)

        payload = frame.payload
        radio_id = self._radio_of_channel.get(ch.id)
        if radio_id is None:
            # Channel belongs to no virtual modem: only measure.
            self._frame(raw, ch, offset)
            return
        # Only a frame that is byte for byte the same within a short window is a
        # double: one transmission read out by two demodulators. Repeats by
        # neighbours (another path) and echoes of our own packets go to OpenHop:
        # it recognises its own echo itself and learns return paths and
        # neighbour links from the copies (repeater/engine.py _is_own_echo,
        # the companion's note_flood_copy).
        key = (radio_id, hashlib.sha256(payload).hexdigest()[:16])
        if key in self._seen:
            stats.duplicate_dropped += 1
            return
        self._seen.add(key)
        self._frame(raw, ch, offset)
        origin_key = (radio_id, stable_hash(payload))
        if origin_key not in self._origin:
            self._origin.add(origin_key, ch.id)
        if self._deliver(radio_id, ch, frame):
            stats.delivered += 1
        else:
            stats.undelivered += 1
