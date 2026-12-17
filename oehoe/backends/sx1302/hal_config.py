# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""HAL configuration for lora_pkt_fwd (``bridge_conf.json``) from the channel plan.

The input is the channel plan (``list[ChannelSpec]``), the board profile, the
region and the backend options:

- channels with ``rx_path: multisf`` become ``chan_multiSF_N`` (in plan order);
- the channel with ``rx_path: lora_std`` becomes ``chan_Lora_std``;
- the channel with ``rx_path: sx1261`` becomes ``sx1261_conf.lora_rx``;
- the channel with ``rx_path: radio_b`` (channel G, experimental) becomes
  ``SX130x_conf.radio_b_lora``: radio B, the second SX1250, as a separate LoRa
  receiver (HAL overlay ``loragw_sx1250_lora.c``); only on a board whose profile
  has ``radio_b_lora.present: true``;
- the board profile gives the SPI paths, radios, RSSI offsets and temperature
  compensation, the TX gain table and the GPIO paths;
- ``options``: manual RF centre, MeshCore sync word, CUSTOM region bounds,
  UDP port.

Notes:

- the ``lora_std`` channel is also added to ``sx1261_conf.lbt.channels`` and
  ``custom_lbt.channels`` (with HAL LBT on, every TX frequency
  must be in the LBT list, otherwise ``lgw_send`` fails with "wrong channel";
  and its ``cad_enabled`` must reach the C code);
- ``transmit_time_ms`` of the LBT channels is at least 4000 ms, and higher
  when the longest packet of the plan needs it
  (the HAL refuses a TX whose airtime exceeds it, also on
  permit-all channels);
- ``SX130x_conf.gpio_paths`` comes from the board profile; a line the board
  does not have (``power_enable: null``, for example) gets the path ``none``,
  which the HAL keeps but never opens;
- no ``fine_timestamp`` (and not the old ``precision_timestamp``, which
  lora_pkt_fwd never read): ``sx1302_arb_start()`` in the HAL overlay sets
  the double demodulation for operation without fine timestamping, and an
  SX1302 (not an SX1303) cannot start with it;
- ``capture_conf`` is always written (disabled unless asked for), so that
  lora_pkt_fwd does not fall back to ``capture_conf.json`` in its work directory;
- ``cad_enabled`` per channel comes from ``ChannelSpec.cad_enabled`` and is
  always written explicitly. Since the CAD runs on request, the C code no longer
  reads ``custom_lbt.channels``, only ``custom_lbt.cad_enable``: whether a
  channel gets a CAD is decided by oeHoe (``Sx1302Backend.cad``). The list
  stays until the HAL configuration is reworked for channels set in OpenHop.

Files that lora_pkt_fwd uses at run time are listed in :data:`RUNTIME_FILES`.
"""

from __future__ import annotations

import dataclasses
import functools
import logging
import math
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence

from ..base import ChannelSpec, LoRaParams
from . import regions

log = logging.getLogger(__name__)

RX_PATH_MULTISF = "multisf"
RX_PATH_LORA_STD = "lora_std"
RX_PATH_SX1261 = "sx1261"
RX_PATH_RADIO_B = "radio_b"  # channel G: radio B (the second SX1250) as a separate LoRa receiver
RX_PATHS = (RX_PATH_MULTISF, RX_PATH_LORA_STD, RX_PATH_SX1261, RX_PATH_RADIO_B)

# Hardware limits of the SX1302 as used by this backend.
MAX_MULTISF_CHANNELS = 4  # four multi-SF channels (A-D)
MULTISF_SLOTS = 8  # chan_multiSF_0 .. chan_multiSF_7 in the HAL config
RF_RX_BANDWIDTH_HZ = 1_600_000  # loragw_hal.c LGW_RF_RX_BANDWIDTH_125KHZ
IF_SAFETY_MARGIN_HZ = 7_500  # margin inside the IF range
MULTISF_BANDWIDTH_HZ = 125_000
LORA_STD_BANDWIDTHS_HZ = (125_000, 250_000, 500_000)
SX1261_BANDWIDTHS_HZ = (62_500, 125_000, 250_000, 500_000)
LBT_BANDWIDTHS_HZ = (62_500, 125_000, 250_000)  # sx1261_set_rx_params()
CAD_MIN_SF = 7  # sx1261_cad_scan() rejects SF5/SF6
# Spreading factors per receiver (shown on the plugin page as well).
MULTISF_SF_RANGE = (5, 12)  # a multi-SF chain receives all of them at once
LORA_STD_SF_RANGE = (5, 12)
SX1261_RX_SF_RANGE = (7, 12)  # LoRa RX on the SX1261: the HAL turns SF5/SF6 into SF8
# Channel G, radio B as an SX126x LoRa receiver (HAL overlay loragw_sx1250_lora.c, experimental).
# Tested on a WM1302 with 62.5 kHz and SF7 only; the SX126x can do the rest of this range too.
RADIO_B_BANDWIDTHS_HZ = (62_500, 125_000, 250_000, 500_000)
RADIO_B_SF_RANGE = (7, 12)
# The fixed gain of the AGC firmware while channel G is on (analog, decimation): what the AGC
# chose itself on the WM1302 at rest (05-12-2026). The board profile can set its own.
RADIO_B_AGC_GAINS = (13, 4)
RADIO_B_POLL_MS = (10, 50)  # the HAL looks at radio B every half shortest packet, within this range
RADIO_B_RX_PREAMBLE = 16  # as the LoRa RX of the SX1261 (tested with packets of 16 and 17 symbols)
# Light restart of the LoRa RX of the SX1261 every N s while channel G is on: no longer needed since radio B
# is reset before its setup (channel E stayed good for 12 minutes without it, with G on its own frequency, no
# CAD and no transmission, 06-12-2026). Off; the backend option radio_b_sx1261_restart_s switches it on.
RADIO_B_SX1261_RESTART_S = 0
# The RF centre is where the oscillators of the SX1250's sit in the I/Q mode (radio A always, radio B
# unless it is channel G). An SX1250 in that mode with its oscillator on the frequency of the side radio
# made the SX1261/SX1262 deaf within minutes (WM1302, 06-12-2026: radio B after 1.5 min, radio A after
# 15 min; 100 kHz away nothing in 8 minutes; the 182 kHz of channel A on 869.8 MHz next to channel E has
# worked for days). So the centre keeps at least this distance from channel E and G; a plan that leaves
# no such centre is refused (validate_plan). The option lo_min_distance_hz only exists for the tests
# against the reference output from before this rule; the backend does not pass it on (_KNOWN_OPTIONS).
LO_MIN_DISTANCE_HZ = 180_000
LO_FREE_RANGE_HZ = 1_000_000  # without SX1302 channels the centre may move this far
TX_SF_RANGE = (5, 12)  # every transmission goes through the SX1302 (one antenna)
TX_62K5_SF_RANGE = (7, 9)  # on 62.5 kHz SF10-SF12 lack LDRO when transmitting (the HAL patch for that is still open)
PHY_SYNC_WORD = 0x12  # lorawan_public is always false
MAX_PAYLOAD = 255

# LBT channel defaults.
LBT_PERMIT_ALL_DBM = 127  # threshold for a channel with LBT off (AGC handshake still runs)
LBT_DEFAULT_THRESHOLD_DBM = -80
LBT_SCAN_TIME_US = 128
LBT_TRANSMIT_TIME_MS = 4000
LBT_TRANSMIT_TIME_MAX_MS = 65_535  # uint16_t in lgw_conf_chan_lbt_s
LBT_TOA_GUARD_MS = 1.5  # lgw_lbt_start(): toa must stay below transmit_time_ms - 1.5 ms

# Defaults when the plan has no channel E.
SX1261_LORA_RX_DEFAULT = {
    "freq_hz": 869_618_000,
    "bandwidth": 62_500,
    "spreading_factor": 8,
    "coding_rate": 1,
}
LORA_STD_DEFAULT = {"bandwidth": 250_000, "spread_factor": 9}

DEFAULT_GATEWAY_ID = "AA555A0000000000"
DEFAULT_UDP_PORT = 1730

# Paths fixed in the C code (HAL overlay), see RUNTIME_FILES.
CAD_CONFIG_PATH = "/tmp/oehoe_cad_config.json"
CONCENTRATOR_TEMP_PATH = "/tmp/concentrator_temp"
SPECTRAL_RESULTS_PATH = "/tmp/oehoe_spectral_results.json"
SPECTRAL_DEBUG_LOG_PATH = "/tmp/spectral_debug.log"
CAPTURE_CONF_FALLBACK_PATH = "capture_conf.json"  # in the work directory of lora_pkt_fwd
HAL_DEFAULT_SX1261_RESET_PATH = "/sys/class/gpio/gpio517/value"

#: Files lora_pkt_fwd reads or writes while it runs. "work dir" is its
#: current directory (``options["workdir"]`` of the backend).
RUNTIME_FILES: tuple[tuple[str, str, str], ...] = (
    ("work dir/bridge_conf.json", "read at start (-c)", "this configuration, written by the backend"),
    ("work dir/global_conf.json", "read if started without -c", "copy of bridge_conf.json"),
    ("work dir/reset_lgw.sh", "run as ./reset_lgw.sh start|stop", "GPIO reset at start and at exit, written by the backend"),
    (CONCENTRATOR_TEMP_PATH, "written every stat_interval", "concentrator temperature in degrees C (fixed path)"),
    (CAD_CONFIG_PATH, "read by the spectral scan thread", "only with spectral_scan.enable; then written by the backend"),
    (SPECTRAL_RESULTS_PATH, "written by the spectral scan thread", "only with spectral_scan.enable (off)"),
    (SPECTRAL_DEBUG_LOG_PATH, "written by the spectral scan thread", "only with spectral_scan.enable (off)"),
    (CAPTURE_CONF_FALLBACK_PATH, "read if bridge_conf.json has no capture_conf", "never: capture_conf is always written"),
    ("SX130x_conf.gpio_paths.sx1261_reset", "written after every CAD", "SX1261 GPIO reset (default " + HAL_DEFAULT_SX1261_RESET_PATH + ")"),
    ("/dev/i2c-1", "read", "STTS751 temperature sensor, fixed in the HAL (loragw_i2c.h)"),
    ("SX130x_conf.com_path, sx1261_conf.spi_path", "read/write", "SPI devices of the SX1302 and the SX1261"),
)

_DEFAULT_TX_GAIN_LUT = (
    # Semtech reference TX gain LUT for SX1250 + SKY66420 FEM
    (12, 0, 15), (13, 0, 16), (14, 0, 17), (15, 0, 19), (16, 0, 20), (17, 0, 22),
    (18, 1, 1), (19, 1, 2), (20, 1, 3), (21, 1, 4), (22, 1, 5), (23, 1, 6),
    (24, 1, 7), (25, 1, 9), (26, 1, 11), (27, 1, 14),
)
DEFAULT_TX_GAIN_LUT = [{"rf_power": p, "pa_gain": g, "pwr_idx": i} for p, g, i in _DEFAULT_TX_GAIN_LUT]
_DEFAULT_RSSI_TCOMP = {"coeff_a": 0, "coeff_b": 0, "coeff_c": 20.41, "coeff_d": 2162.56, "coeff_e": 0}
_DEFAULT_GPIO = {
    "sysfs_root": "/sys/class/gpio",
    "sysfs_base": 512,
    "sx1302_reset": {"bcm": 17, "active_low": False},
    "power_enable": {"bcm": 18, "active_low": False},
    "sx1261_reset": {"bcm": 5, "active_low": True},
    "ad5338r_reset": {"bcm": 13, "active_low": True},
}
# ``sysfs_base: auto``: the base of the Raspberry Pi's own GPIO controller, read
# from sysfs. The 40-pin header is on the RP1 on a Pi 5 and on the SoC on a Pi 3
# or 4 (the BCM2712 controller of a Pi 5 is not on the header).
GPIO_BASE_AUTO = "auto"
PI_GPIO_LABELS = ("pinctrl-rp1", "pinctrl-bcm2711", "pinctrl-bcm2835")
FALLBACK_GPIO_BASE = 512  # Pi 3 and Pi 4 with a kernel of 6.6 or newer
# The HAL path of a line the board does not have: kept by the HAL, never opened.
NO_GPIO_PATH = "none"
# SPI clock of the HAL overlay (loragw_spi.h SPI_SPEED); a board profile with another
# spi.speed_hz gets SX130x_conf.spi_speed_hz.
HAL_DEFAULT_SPI_SPEED_HZ = 4_000_000


# ---------------------------------------------------------------------------
# Board profile access
# ---------------------------------------------------------------------------


def _section(board: dict, name: str) -> dict:
    value = (board or {}).get(name) or {}
    return value if isinstance(value, dict) else {}


def board_spi_paths(board: dict) -> tuple[str, str]:
    spi = _section(board, "spi")
    return str(spi.get("sx1302", "/dev/spidev0.0")), str(spi.get("sx1261", "/dev/spidev0.1"))


def side_radio_rssi_offset_db(board: dict) -> float:
    """The correction for every reading of the side radio (dB): ``rssi_offsets_db.sx1261`` of the board.

    It puts the RSSI of the side radio on the scale of the SX1302 (whose RSSI the HAL calibrates with
    ``radio_N.rssi_offset``). The side radio is coupled to the RF path differently from the SX1250's,
    so on each board it reads its own number of dB too high or too low. The core adds this value to
    every frame of the side radio; the backend adds it to the CAD noise floor and the LBT RSSI.
    """
    offsets = (board or {}).get("rssi_offsets_db") or {}
    value = offsets.get(RX_PATH_SX1261, 0)
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0


def sx1261_hal_rssi_offset(board: dict) -> int:
    """``sx1261_conf.rssi_offset`` for the HAL, from :func:`side_radio_rssi_offset_db`.

    The HAL adds it to every energy threshold (dBm, on the scale of the SX1302) to get the threshold
    on the side radio's own scale, so it is minus the correction. A side radio that reads 4 dB too
    high has the correction -4 and needs a threshold 4 dB higher. The HAL takes whole dB.
    """
    return int(round(-side_radio_rssi_offset_db(board)))


def board_tx_gain_lut(board: dict) -> list[dict]:
    lut = (board or {}).get("tx_gain_lut")
    if not lut:
        return [dict(entry) for entry in DEFAULT_TX_GAIN_LUT]
    return [
        {"rf_power": int(e["rf_power"]), "pa_gain": int(e["pa_gain"]), "pwr_idx": int(e["pwr_idx"])}
        for e in lut
    ]


def board_gpio(board: dict) -> dict:
    """GPIO section with SenseCAP M1 defaults for missing keys.

    A line set to null in the profile (``power_enable: null``) is a line the
    board does not have: it stays None here (see :func:`has_gpio_line`).
    """
    gpio = dict(_DEFAULT_GPIO)
    gpio.update(_section(board, "gpio"))
    return gpio


def has_gpio_line(board: dict, line: str) -> bool:
    spec = board_gpio(board).get(line)
    return isinstance(spec, dict) and "bcm" in spec


def detect_gpio_base(sysfs_root: str = "/sys/class/gpio") -> Optional[int]:
    """The sysfs number of GPIO0 on the 40-pin header, or None when no Raspberry Pi controller is found."""
    found: dict[str, int] = {}
    try:
        chips = list(Path(sysfs_root).glob("gpiochip*"))
    except OSError:
        return None
    for chip in chips:
        try:
            label = (chip / "label").read_text(encoding="utf-8").strip()
            base = int((chip / "base").read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            continue
        found[label] = min(base, found.get(label, base))  # the same label twice: the lowest base
    for label in PI_GPIO_LABELS:
        if label in found:
            return found[label]
    return None


@functools.lru_cache(maxsize=8)
def _auto_gpio_base(sysfs_root: str) -> int:
    found = detect_gpio_base(sysfs_root)
    if found is None:
        log.warning("GPIO base: no Raspberry Pi GPIO controller under %s; using %d", sysfs_root, FALLBACK_GPIO_BASE)
        return FALLBACK_GPIO_BASE
    log.info("GPIO base: %d (from %s)", found, sysfs_root)
    return found


def gpio_sysfs_base(board: dict) -> int:
    """``sysfs_base`` of the profile; with ``auto`` the base of the Pi this runs on (read once)."""
    gpio = board_gpio(board)
    base = gpio.get("sysfs_base", 0)
    if base is not None and str(base).strip().lower() != GPIO_BASE_AUTO:  # null in the profile: as "auto"
        return int(base)
    return _auto_gpio_base(str(gpio.get("sysfs_root", "/sys/class/gpio")))


def gpio_sysfs_number(board: dict, line: str) -> int:
    gpio = board_gpio(board)
    spec = gpio.get(line)
    if not isinstance(spec, dict) or "bcm" not in spec:
        raise ValueError(f"board profile has no GPIO line '{line}'")
    return gpio_sysfs_base(board) + int(spec["bcm"])


def hal_gpio_path(board: dict, line: str) -> str:
    """The sysfs value path for the HAL, or ``none`` for a line the board does not have."""
    return gpio_value_path(board, line) if has_gpio_line(board, line) else NO_GPIO_PATH



def gpio_value_path(board: dict, line: str) -> str:
    gpio = board_gpio(board)
    root = str(gpio.get("sysfs_root", "/sys/class/gpio")).rstrip("/")
    return f"{root}/gpio{gpio_sysfs_number(board, line)}/value"


def _radio_conf(board: dict, index: int) -> dict:
    radios = _section(board, "radios")
    raw = radios.get(f"radio_{index}") or {}
    if not isinstance(raw, dict):
        raw = {}
    tcomp = dict(_DEFAULT_RSSI_TCOMP)
    tcomp.update(raw.get("rssi_tcomp") or {})
    return {
        "type": str(raw.get("type", "SX1250")),
        "rssi_offset": float(raw.get("rssi_offset", -215.4)),
        "rssi_tcomp": tcomp,
        "tx_enable": bool(raw.get("tx_enable", index == 0)),
    }


# ---------------------------------------------------------------------------
# Channel plan helpers
# ---------------------------------------------------------------------------


def split_plan(channels: Iterable[ChannelSpec]) -> tuple[list[ChannelSpec], Optional[ChannelSpec], Optional[ChannelSpec]]:
    """(multi-SF channels in order, the lora_std channel, the sx1261 channel)."""
    multisf: list[ChannelSpec] = []
    lora_std: Optional[ChannelSpec] = None
    sx1261: Optional[ChannelSpec] = None
    for ch in channels:
        if ch.rx_path == RX_PATH_MULTISF:
            multisf.append(ch)
        elif ch.rx_path == RX_PATH_LORA_STD and lora_std is None:
            lora_std = ch
        elif ch.rx_path == RX_PATH_SX1261 and sx1261 is None:
            sx1261 = ch
    return multisf, lora_std, sx1261


def radio_b_channel(channels: Iterable[ChannelSpec]) -> Optional[ChannelSpec]:
    """The channel of radio B (channel G), if the plan has one."""
    return next((ch for ch in channels if ch.rx_path == RX_PATH_RADIO_B), None)


def board_has_radio_b(board: dict) -> bool:
    """Can radio B of this board be a separate LoRa receiver (``radio_b_lora.present: true``)?

    Only a profile that says so: the SX1302/SX1303 boards with two SX1250's that were tested (the
    WM1302; the SenseCAP M1 has the same design). Off by default for every other profile.
    """
    return _section(board, "radio_b_lora").get("present") is True


def radio_b_poll_interval_ms(params: LoRaParams) -> int:
    """How often the HAL looks at radio B: half the shortest possible packet (1 byte, with the
    preamble of the channel and at least 8 symbols), within RADIO_B_POLL_MS. The SX126x keeps one
    packet, so no two packets can end within one interval. 62.5 kHz, SF7, preamble 16: 34 ms."""
    preamble = max(8, int(params.preamble_length))
    shortest = hal_time_on_air_ms(dataclasses.replace(params, preamble_length=preamble), 1)
    lo, hi = RADIO_B_POLL_MS
    return max(lo, min(hi, shortest // 2))


def receiver_capabilities() -> dict[str, Any]:
    """What each receiver can receive, and what the transmitter can send (for the plugin page)."""
    return {
        "receivers": {
            RX_PATH_MULTISF: {"bandwidths_hz": [MULTISF_BANDWIDTH_HZ], "sf": list(MULTISF_SF_RANGE),
                              "all_sf_at_once": True},
            RX_PATH_LORA_STD: {"bandwidths_hz": list(LORA_STD_BANDWIDTHS_HZ), "sf": list(LORA_STD_SF_RANGE)},
            RX_PATH_SX1261: {"bandwidths_hz": list(SX1261_BANDWIDTHS_HZ), "sf": list(SX1261_RX_SF_RANGE),
                             "cad_min_sf": CAD_MIN_SF, "rx_boost": True},
            RX_PATH_RADIO_B: {"bandwidths_hz": list(RADIO_B_BANDWIDTHS_HZ), "sf": list(RADIO_B_SF_RANGE),
                              "rx_boost": True, "experimental": True},
        },
        "tx": {"sf": list(TX_SF_RANGE), "sf_62k5": list(TX_62K5_SF_RANGE)},
        # The multi-SF chains and the LoRa standard chain all receive through radio 0,
        # so together they must fit around one RF centre.
        "shared_radio": {
            "receivers": [RX_PATH_MULTISF, RX_PATH_LORA_STD],
            "max_offset_hz": {str(bw): max_if_offset_hz(bw) for bw in LORA_STD_BANDWIDTHS_HZ},
        },
        # The RF centre keeps this distance from the channels of these receivers (compute_center_hz).
        "rf_center": {"min_distance_hz": LO_MIN_DISTANCE_HZ, "keep_away_from": [RX_PATH_SX1261, RX_PATH_RADIO_B]},
    }


def max_if_offset_hz(bandwidth_hz: int) -> int:
    """Largest allowed |frequency - RF centre| for an IF chain of this bandwidth."""
    return RF_RX_BANDWIDTH_HZ // 2 - int(bandwidth_hz) // 2 - IF_SAFETY_MARGIN_HZ


def _center_inputs(channels: Sequence[ChannelSpec]) -> list[int]:
    multisf, lora_std, sx1261 = split_plan(channels)
    freqs = [ch.params.frequency for ch in multisf]
    if not freqs:
        # Without A-D the centre comes from channel E and F.
        if sx1261 is not None:
            freqs.append(sx1261.params.frequency)
        if lora_std is not None:
            freqs.append(lora_std.params.frequency)
    return freqs


def compute_center_hz(channels: Sequence[ChannelSpec], region: str = regions.DEFAULT_REGION,
                      rf_center_hz: Optional[int] = None, lo_min_distance_hz: int = LO_MIN_DISTANCE_HZ) -> int:
    """RF centre of radio_0 and radio_1, chosen as the generator does.

    1. ``rf_center_hz`` (manual);
    2. the integer mean of the multi-SF channel frequencies (or, without
       multi-SF channels, of channel E and F). When that leaves an SX1302
       channel (multi-SF or LoRa standard) outside its IF range, the middle of
       the range in which all of them fit, if there is one (for example the
       Australian presets 915.075 MHz/125 kHz and 915.8 MHz/250 kHz together);
    3. the region default (a plan with only channel G, for example).

    Then, if it can, the centre moves to at least ``lo_min_distance_hz`` from channel E and G
    (``LO_MIN_DISTANCE_HZ``): the oscillators of the SX1250's sit there, and on the frequency of
    the side radio they make it deaf. The SX1302 channels stay within their IF range; without them
    the centre moves at most ``LO_FREE_RANGE_HZ``.
    """
    if rf_center_hz:
        return int(rf_center_hz)
    freqs = _center_inputs(channels)
    if not freqs:
        default = regions.default_center_hz(region)
        return lo_away_from_side_channels(default, channels, default - LO_FREE_RANGE_HZ, default + LO_FREE_RANGE_HZ,
                                          lo_min_distance_hz)
    center = sum(freqs) // len(freqs)
    multisf, lora_std, _ = split_plan(channels)
    chains = multisf + ([lora_std] if lora_std is not None else [])
    if chains:
        lo = max(c.params.frequency - max_if_offset_hz(c.params.bandwidth) for c in chains)
        hi = min(c.params.frequency + max_if_offset_hz(c.params.bandwidth) for c in chains)
        if any(abs(c.params.frequency - center) > max_if_offset_hz(c.params.bandwidth) for c in chains) and lo <= hi:
            center = (lo + hi) // 2
    else:
        lo, hi = center - LO_FREE_RANGE_HZ, center + LO_FREE_RANGE_HZ
    return lo_away_from_side_channels(center, channels, lo, hi, lo_min_distance_hz)


def lo_away_from_side_channels(center: int, channels: Sequence[ChannelSpec], lo: int, hi: int,
                               distance_hz: int = LO_MIN_DISTANCE_HZ) -> int:
    """The centre nearest to ``center``, within ``lo``..``hi``, at least ``distance_hz`` from channel E
    and G; ``center`` itself when it already is, or when no such centre exists."""
    avoid = sorted({int(ch.params.frequency) for ch in channels if ch.rx_path in (RX_PATH_SX1261, RX_PATH_RADIO_B)})
    if distance_hz <= 0 or not avoid:
        return center
    far = lambda f: all(abs(f - a) >= distance_hz for a in avoid)  # noqa: E731
    if far(center):
        return center
    kandidaten = [a + s * distance_hz for a in avoid for s in (-1, 1)]
    ok = [f for f in kandidaten if lo <= f <= hi and far(f)]
    if not ok:
        log.warning("RF centre %d Hz is within %d Hz of channel E or G and cannot move with the SX1302 channels "
                    "in range; the side radio may go deaf", center, distance_hz)
        return center
    return min(ok, key=lambda f: (abs(f - center), f))


def hal_time_on_air_ms(params: LoRaParams, size: int) -> int:
    """Time on air as the HAL computes it (``lgw_time_on_air``, with the oeHoe fix against the overflow at SF12/BW62.5).

    Used for the LBT ``transmit_time_ms`` check, which compares against this
    value: low data rate optimisation when the symbol time exceeds 16 ms,
    explicit header, CRC on.
    """
    bw_pow = {62_500: 1, 125_000: 2, 250_000: 4, 500_000: 8}[int(params.bandwidth)]
    sf = int(params.spreading_factor)
    t_symbol_us = ((1 << sf) * 16) // bw_pow
    de = 1 if t_symbol_us > 16_000 else 0
    header = 1
    n_bit_crc = 16
    numerator = 8 * int(size) + n_bit_crc - 4 * sf + (8 if sf >= 7 else 0) + 20 * header
    n_symbol_payload = math.ceil(max(numerator, 0) / (4 * (sf - 2 * de))) * int(params.coding_rate)
    n_symbol = int(params.preamble_length) + (4.25 if sf >= 7 else 6.25) + 8.0 + n_symbol_payload
    toa_us = int(n_symbol * t_symbol_us)
    return int(toa_us / 1000.0 + 0.5)


def lbt_transmit_time_ms(channels: Sequence[ChannelSpec]) -> int:
    """``transmit_time_ms`` for the LBT channels: above the longest packet of the plan."""
    longest = 0
    for ch in channels:
        if ch.tx_enabled:
            longest = max(longest, hal_time_on_air_ms(ch.params, MAX_PAYLOAD))
    needed = math.floor(longest + LBT_TOA_GUARD_MS) + 1
    return min(LBT_TRANSMIT_TIME_MAX_MS, max(LBT_TRANSMIT_TIME_MS, needed))


def _normalized_sync_word(value: Any) -> int:
    """MeshCore network identifier, normalised."""
    try:
        sw = int(value) & 0xFFFF
    except (TypeError, ValueError):
        return regions.SYNC_WORD_PRIVATE
    return regions.SYNC_WORD_PUBLIC if sw == regions.SYNC_WORD_PUBLIC else regions.SYNC_WORD_PRIVATE


def _if_in_range(freq_hz: int, bandwidth_hz: int, center_hz: int) -> bool:
    return abs(int(freq_hz) - int(center_hz)) <= max_if_offset_hz(bandwidth_hz)


# ---------------------------------------------------------------------------
# Generator
# ---------------------------------------------------------------------------


def generate_hal_config(
    channels: Sequence[ChannelSpec],
    board: dict,
    region: str = regions.DEFAULT_REGION,
    options: Optional[dict] = None,
) -> dict:
    """The lora_pkt_fwd configuration for this plan (see the module docstring)."""
    options = dict(options or {})
    region = regions.normalize_region(region)
    multisf, lora_std, sx1261 = split_plan(channels)
    board_conf = _section(board, "board_conf")
    sx1261_board = _section(board, "sx1261")

    sync_word = _normalized_sync_word(options.get("meshcore_sync_word", regions.SYNC_WORD_PRIVATE))
    # The on-air LoRa sync word is always 0x12.
    lorawan_public = False

    active_freqs = _center_inputs(channels)
    center = compute_center_hz(channels, region, options.get("rf_center_hz"),
                               int(options.get("lo_min_distance_hz", LO_MIN_DISTANCE_HZ)))
    if not active_freqs and not options.get("rf_center_hz"):
        log.warning("no channels: using the default RF centre %d Hz of region %s", center, region)

    # Multi-SF channels outside the IF range are switched off
    # (validate_plan() reports them as an error before it gets this far).
    multisf_active: list[bool] = []
    for ch in multisf:
        ok = _if_in_range(ch.params.frequency, ch.params.bandwidth, center)
        if not ok:
            log.warning(
                "channel %s: %d Hz is %d Hz from the RF centre %d Hz (max %d Hz for %d Hz) - disabled",
                ch.id, ch.params.frequency, abs(ch.params.frequency - center), center,
                max_if_offset_hz(ch.params.bandwidth), ch.params.bandwidth,
            )
        multisf_active.append(ok)

    # --- HAL LBT -----------------------------------------------------------
    transmit_time_ms = lbt_transmit_time_ms(channels)
    lbt_channels: list[dict] = []
    lbt_seen: set[tuple[int, int]] = set()
    lbt_thresholds: list[int] = []
    lbt_any_enabled = False

    def add_lbt_channel(ch: ChannelSpec, fallback_bw: int) -> None:
        nonlocal lbt_any_enabled
        bw = int(ch.params.bandwidth)
        if bw not in LBT_BANDWIDTHS_HZ:
            log.warning("LBT: channel %s has unsupported bandwidth %d Hz, using %d Hz", ch.id, bw, fallback_bw)
            bw = fallback_bw
        if ch.energy_threshold_dbm is not None:
            threshold = int(ch.energy_threshold_dbm)
            lbt_thresholds.append(threshold)
            lbt_any_enabled = True
        else:
            threshold = LBT_PERMIT_ALL_DBM
        key = (int(ch.params.frequency), bw)
        if key not in lbt_seen:
            lbt_channels.append({
                "enable": ch.energy_threshold_dbm is not None,
                "freq_hz": int(ch.params.frequency),
                "bandwidth": bw,
                "scan_time_us": LBT_SCAN_TIME_US,
                "transmit_time_ms": transmit_time_ms,
                "rssi_target": threshold,
            })
            lbt_seen.add(key)

    for ch, active in zip(multisf, multisf_active):
        if active:
            add_lbt_channel(ch, 125_000)
    if sx1261 is not None:
        add_lbt_channel(sx1261, 62_500)
    if lora_std is not None:
        add_lbt_channel(lora_std, 125_000)  # every TX frequency must be in the LBT list
    radio_b = radio_b_channel(channels) if board_has_radio_b(board) else None
    if radio_b is not None:
        add_lbt_channel(radio_b, 62_500)

    lbt_enabled = lbt_any_enabled
    lbt_rssi_target = min(lbt_thresholds) if lbt_thresholds else LBT_DEFAULT_THRESHOLD_DBM
    if not lbt_enabled:
        lbt_channels = []  # nb_channel 0: the HAL skips LBT

    # --- Spectral scan (always off, values kept for a manual re-enable) -------
    scan_start = ((center - 800_000) // 200_000) * 200_000
    scan_stop = ((center + 800_000 + 199_999) // 200_000) * 200_000
    spectral_scan = {
        "enable": False,
        "freq_start": scan_start,
        "nb_chan": int((scan_stop - scan_start) // 200_000),
        "nb_scan": 100,
        "pace_s": 300,
    }

    # --- IF chains -----------------------------------------------------------
    chan_configs: dict[str, dict] = {}
    for idx, (ch, active) in enumerate(zip(multisf, multisf_active)):
        if idx >= MULTISF_SLOTS:
            log.warning("more than %d multi-SF channels; channel %s and later are ignored", MULTISF_SLOTS, ch.id)
            break
        chan_configs[f"chan_multiSF_{idx}"] = {"enable": active, "radio": 0, "if": int(ch.params.frequency) - center}
    for idx in range(MULTISF_SLOTS):
        chan_configs.setdefault(f"chan_multiSF_{idx}", {"enable": False, "radio": 0, "if": 0})

    # --- Channel E: LoRa RX on the SX1261 --------------------------------------
    rx_boost_default = bool(sx1261_board.get("rx_boost_default", True))
    if sx1261 is not None:
        lora_rx = {
            "enable": True,
            "freq_hz": int(sx1261.params.frequency),
            "bandwidth": int(sx1261.params.bandwidth),
            "spreading_factor": int(sx1261.params.spreading_factor),
            "coding_rate": int(sx1261.params.coding_rate) - 4,
            "boosted": rx_boost_default if sx1261.rx_boost is None else bool(sx1261.rx_boost),
            "sync_word": sync_word,
        }
    else:
        lora_rx = {"enable": False, **SX1261_LORA_RX_DEFAULT, "boosted": rx_boost_default, "sync_word": sync_word}

    # --- Channel F: chan_Lora_std ---------------------------------------------
    if lora_std is not None:
        f_bw = int(lora_std.params.bandwidth)
        if f_bw not in LORA_STD_BANDWIDTHS_HZ:
            f_bw = 125_000
        f_sf = int(lora_std.params.spreading_factor)
        if not 5 <= f_sf <= 12:
            f_sf = 9
        f_enabled = _if_in_range(lora_std.params.frequency, f_bw, center)
        if not f_enabled:
            log.warning(
                "channel %s: %d Hz is %d Hz from the RF centre %d Hz (max %d Hz for %d Hz) - Lora_std disabled",
                lora_std.id, lora_std.params.frequency, abs(lora_std.params.frequency - center), center,
                max_if_offset_hz(f_bw), f_bw,
            )
        chan_lora_std = {
            "enable": f_enabled,
            "radio": 0,
            "if": int(lora_std.params.frequency) - center if f_enabled else 0,
            "bandwidth": f_bw,
            "spread_factor": f_sf,
            "sync_word": sync_word,
        }
    else:
        chan_lora_std = {"enable": False, "radio": 0, "if": 0, **LORA_STD_DEFAULT, "sync_word": sync_word}

    # --- Channel G: radio B as a separate LoRa receiver ---------------------------
    radio_b_board = _section(board, "radio_b_lora")
    if radio_b is not None:
        agc = radio_b_board.get("agc_gains") or {}
        radio_b_lora = {
            "enable": True,
            "freq_hz": int(radio_b.params.frequency),
            "bandwidth": int(radio_b.params.bandwidth),
            "spreading_factor": int(radio_b.params.spreading_factor),
            "coding_rate": int(radio_b.params.coding_rate) - 4,
            "preamble": RADIO_B_RX_PREAMBLE,
            "boosted": (bool(radio_b_board.get("rx_boost_default", True)) if radio_b.rx_boost is None
                        else bool(radio_b.rx_boost)),
            "poll_interval_ms": radio_b_poll_interval_ms(radio_b.params),
            "agc_ana_gain": int(agc.get("analog", RADIO_B_AGC_GAINS[0])),
            "agc_dec_gain": int(agc.get("decimation", RADIO_B_AGC_GAINS[1])),
            # Only while channel E receives on the SX1261 as well; the option can switch it off (0).
            "sx1261_restart_s": (int(options["radio_b_sx1261_restart_s"])
                                 if options.get("radio_b_sx1261_restart_s") is not None
                                 else RADIO_B_SX1261_RESTART_S) if sx1261 is not None else 0,
        }
    else:
        radio_b_lora = {"enable": False}

    # --- Per-channel CAD switch (custom_lbt.channels) ------------------------------
    custom_lbt_channels = [
        {"freq_hz": int(ch.params.frequency), "lbt_enabled": False, "cad_enabled": bool(ch.cad_enabled)}
        for ch, active in zip(multisf, multisf_active)
        if active and ch.params.frequency > 0
    ]
    if sx1261 is not None and sx1261.params.frequency > 0:
        custom_lbt_channels.append(
            {"freq_hz": int(sx1261.params.frequency), "lbt_enabled": False, "cad_enabled": bool(sx1261.cad_enabled)}
        )
    if lora_std is not None and lora_std.params.frequency > 0:
        # The cad_enabled of channel F must reach the C code as well.
        custom_lbt_channels.append(
            {"freq_hz": int(lora_std.params.frequency), "lbt_enabled": False, "cad_enabled": bool(lora_std.cad_enabled)}
        )
    if radio_b is not None and radio_b.params.frequency > 0:
        custom_lbt_channels.append(
            {"freq_hz": int(radio_b.params.frequency), "lbt_enabled": False, "cad_enabled": bool(radio_b.cad_enabled)}
        )

    # --- Regulatory TX bounds ---------------------------------------------------
    tx_freq_min, tx_freq_max = regions.get_tx_bounds(
        region,
        custom_min=options.get("region_tx_freq_min"),
        custom_max=options.get("region_tx_freq_max"),
        fallback_channels=active_freqs,
    )

    com_path, spi_path = board_spi_paths(board)
    radio_0 = _radio_conf(board, 0)
    radio_1 = _radio_conf(board, 1)
    radio_0_conf = {
        "enable": True,
        "type": radio_0["type"],
        "freq": center,
        "rssi_offset": radio_0["rssi_offset"],
        "rssi_tcomp": radio_0["rssi_tcomp"],
        "tx_enable": radio_0["tx_enable"],
    }
    if radio_0["tx_enable"]:
        radio_0_conf.update({
            "tx_freq_min": tx_freq_min,
            "tx_freq_max": tx_freq_max,
            "tx_gain_lut": board_tx_gain_lut(board),
        })
    radio_1_conf = {
        # Radio B only runs as the LoRa receiver of channel G; no other channel uses radio 1. Left on in
        # the I/Q mode of the HAL, with the fixed AGC gain the SX1302 leaves in it, an SX1250 oscillator
        # near channel E can make the side radio deaf within minutes: the noise it measures goes up about
        # 20 dB until it is reset. That was seen with radio A and B 182 kHz from channel E as well.
        # It stays on where the board needs it otherwise: as the clock of the SX1302 (clksrc 1, then
        # lgw_start fails without it) or to transmit (tx_enable). None of the current profiles does.
        "enable": (bool(radio_b_lora.get("enable")) or bool(radio_1["tx_enable"])
                   or int(board_conf.get("clksrc", 0)) == 1),
        "type": radio_1["type"],
        "freq": center,
        "rssi_offset": radio_1["rssi_offset"],
        "rssi_tcomp": radio_1["rssi_tcomp"],
        "tx_enable": radio_1["tx_enable"],
    }

    gpio_paths = {
        "sx1302_reset": gpio_value_path(board, "sx1302_reset"),
        "sx1302_power_en": hal_gpio_path(board, "power_enable"),
        "sx1261_reset": hal_gpio_path(board, "sx1261_reset"),
        "ad5338r_reset": hal_gpio_path(board, "ad5338r_reset"),
    }

    conf: dict[str, Any] = {
        "SX130x_conf": {
            "com_type": "SPI",
            "com_path": com_path,
            "lorawan_public": lorawan_public,
            "clksrc": int(board_conf.get("clksrc", 0)),
            "antenna_gain": int(board_conf.get("antenna_gain", 0)),
            "full_duplex": bool(board_conf.get("full_duplex", False)),
            "agc_reload_interval_s": int(options.get("agc_reload_interval_s", 30)),  # read but unused by the HAL
            "radio_0": radio_0_conf,
            "radio_1": radio_1_conf,
            "radio_b_lora": radio_b_lora,
            **chan_configs,
            "chan_Lora_std": chan_lora_std,
            "chan_FSK": {"enable": False, "radio": 0, "if": 0, "bandwidth": 125000, "datarate": 50000},
            "sx1261_conf": {
                "spi_path": spi_path,
                "rssi_offset": sx1261_hal_rssi_offset(board),  # see sx1261_hal_rssi_offset
                # Clock source of the SX1261: true = TCXO powered through DIO3,
                # false = crystal (the state after every reset). See the board profile.
                "tcxo": bool(sx1261_board.get("tcxo", False)),
                "lora_rx": lora_rx,
                "spectral_scan": spectral_scan,
                "lbt": {
                    "enable": lbt_enabled,
                    "rssi_target": lbt_rssi_target,
                    "nb_channel": len(lbt_channels),
                    "channels": lbt_channels,
                },
                "custom_lbt": {
                    "enable": False,  # custom LBT is gone; HAL LBT is used
                    "cad_enable": True,  # CAD available, on request (cadreq)
                    "rssi_target": lbt_rssi_target,
                    "channels": custom_lbt_channels,
                },
            },
            "gpio_paths": gpio_paths,
        },
        "gateway_conf": {
            "gateway_ID": str(options.get("gateway_id", DEFAULT_GATEWAY_ID)),
            "server_address": str(options.get("udp_host", "127.0.0.1")),
            "serv_port_up": int(options.get("udp_port", DEFAULT_UDP_PORT)),
            "serv_port_down": int(options.get("udp_port", DEFAULT_UDP_PORT)),
            "keepalive_interval": int(options.get("keepalive_interval_s", 10)),
            "stat_interval": int(options.get("stat_interval_s", 30)),
            "push_timeout_ms": int(options.get("push_timeout_ms", 100)),
            "forward_crc_valid": True,
            "forward_crc_error": True,
            "forward_crc_disabled": True,
        },
    }

    capture = options.get("capture_conf")
    if isinstance(capture, dict) and capture.get("enable"):
        conf["capture_conf"] = {
            "enable": True,
            "source": int(capture.get("source", 2)),
            "period": int(capture.get("period", 511)),
        }
        # The capture thread reads enable, source, period and udp_port, nothing else.
        if "udp_port" in capture:
            conf["capture_conf"]["udp_port"] = capture["udp_port"]
    else:
        conf["capture_conf"] = {"enable": False}

    # The SPI clock of the board, only when it is not the HAL's default.
    spi_speed = int(_section(board, "spi").get("speed_hz") or HAL_DEFAULT_SPI_SPEED_HZ)
    if spi_speed != HAL_DEFAULT_SPI_SPEED_HZ:
        conf["SX130x_conf"]["spi_speed_hz"] = spi_speed

    log.info(
        "HAL config: centre %d Hz, %d multi-SF, lora_std %s, sx1261 %s, LBT %s (%d channels), sync word 0x%04X",
        center, len(multisf), "on" if chan_lora_std["enable"] else "off", "on" if lora_rx["enable"] else "off",
        "on" if lbt_enabled else "off", len(lbt_channels), sync_word,
    )
    return conf


def build_cad_config(channels: Sequence[ChannelSpec]) -> dict:
    """Contents of /tmp/oehoe_cad_config.json.

    Only read by the spectral scan thread of lora_pkt_fwd; the CAD before a
    TX does not use it. Only the multi-SF channels with CAD
    on are listed.
    """
    bw_map = {125_000: 0, 250_000: 1, 500_000: 2}
    multisf, _lora_std, _sx1261 = split_plan(channels)
    return {
        "channels": [
            {
                "id": ch.id,
                "freq_hz": int(ch.params.frequency),
                "sf": int(ch.params.spreading_factor),
                "bw": bw_map.get(int(ch.params.bandwidth), 0),
            }
            for ch in multisf
            if ch.cad_enabled and ch.params.frequency and ch.params.spreading_factor
        ]
    }


def spectral_scan_enabled(conf: dict) -> bool:
    try:
        return bool(conf["SX130x_conf"]["sx1261_conf"]["spectral_scan"]["enable"])
    except (KeyError, TypeError):
        return False


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def validate_plan(
    channels: Sequence[ChannelSpec],
    board: dict,
    region: str = regions.DEFAULT_REGION,
    options: Optional[dict] = None,
) -> list[str]:
    """Problems that keep this plan from working on an SX1302 board."""
    options = dict(options or {})
    problems: list[str] = []
    channels = list(channels)
    if not channels:
        return ["the channel plan is empty"]

    code = regions.normalize_region(region)
    if not regions.is_known_region(code):
        problems.append(f"unknown region '{region}' (known: {', '.join(regions.list_region_codes())})")

    seen_ids: set[str] = set()
    counts = {path: 0 for path in RX_PATHS}
    for ch in channels:
        where = f"channel '{ch.id}'"
        if ch.id in seen_ids:
            problems.append(f"{where}: duplicate channel id")
        seen_ids.add(ch.id)
        problems.extend(f"{where}: {p}" for p in ch.params.problems())
        if ch.rx_path not in RX_PATHS:
            problems.append(f"{where}: rx_path '{ch.rx_path}' is not one of {', '.join(RX_PATHS)}")
            continue
        counts[ch.rx_path] += 1
        bw, sf = ch.params.bandwidth, ch.params.spreading_factor
        if ch.rx_path == RX_PATH_MULTISF and bw != MULTISF_BANDWIDTH_HZ:
            problems.append(f"{where}: a multi-SF chain only receives 125 kHz, not {bw} Hz")
        if ch.rx_path == RX_PATH_LORA_STD and bw not in LORA_STD_BANDWIDTHS_HZ:
            problems.append(f"{where}: the Lora_std chain receives 125, 250 or 500 kHz, not {bw} Hz")
        if ch.rx_path == RX_PATH_RADIO_B:
            if bw not in RADIO_B_BANDWIDTHS_HZ:
                problems.append(f"{where}: radio B receives 62.5 to 500 kHz, not {bw} Hz")
            lo, hi = RADIO_B_SF_RANGE
            if not lo <= sf <= hi:
                problems.append(f"{where}: radio B needs SF{lo} to SF{hi}, not SF{sf}")
        if ch.rx_path == RX_PATH_SX1261:
            if bw not in SX1261_BANDWIDTHS_HZ:
                problems.append(f"{where}: the SX1261 receives 62.5 to 500 kHz, not {bw} Hz")
            lo, hi = SX1261_RX_SF_RANGE
            if not lo <= sf <= hi:
                problems.append(f"{where}: LoRa RX on the SX1261 needs SF{lo} to SF{hi} (the HAL turns SF{sf} into SF8)")
        if ch.params.sync_word != PHY_SYNC_WORD:
            problems.append(
                f"{where}: sync word 0x{ch.params.sync_word:02X} is not possible; the SX1302 and SX1261 always "
                f"use 0x{PHY_SYNC_WORD:02X} (lorawan_public is off)"
            )
        if ch.energy_threshold_dbm is not None and not -127 <= int(ch.energy_threshold_dbm) <= 0:
            problems.append(f"{where}: energy threshold {ch.energy_threshold_dbm} dBm is outside -127 to 0 dBm")
        if ch.tx_enabled and ch.cad_enabled and sf < CAD_MIN_SF:
            problems.append(f"{where}: CAD on the SX1261 needs SF7 or higher; switch CAD off or use SF7 to SF12")

    if counts[RX_PATH_MULTISF] > MAX_MULTISF_CHANNELS:
        problems.append(
            f"{counts[RX_PATH_MULTISF]} multi-SF channels; the SX1302 backend supports at most {MAX_MULTISF_CHANNELS}"
        )
    if counts[RX_PATH_LORA_STD] > 1:
        problems.append(f"{counts[RX_PATH_LORA_STD]} lora_std channels; the SX1302 has one Lora_std chain")
    if counts[RX_PATH_SX1261] > 1:
        problems.append(f"{counts[RX_PATH_SX1261]} sx1261 channels; there is one SX1261")
    if counts[RX_PATH_RADIO_B] > 1:
        problems.append(f"{counts[RX_PATH_RADIO_B]} radio_b channels; there is one radio B")
    if counts[RX_PATH_RADIO_B] and not board_has_radio_b(board):
        problems.append(
            f"{board.get('name', 'this board')} has no radio B as LoRa receiver (channel G): the board profile "
            "needs radio_b_lora.present: true, which only tested boards have"
        )
    elif counts[RX_PATH_RADIO_B] and str(_radio_conf(board, 1).get("type", "")).upper() != "SX1250":
        problems.append("channel G needs radio_1 of type SX1250 in the board profile")
    elif counts[RX_PATH_RADIO_B] and int(_section(board, "board_conf").get("clksrc", 0)) == 1:
        problems.append("channel G is not possible on this board: radio B gives the clock of the SX1302 (clksrc 1)")
    elif counts[RX_PATH_RADIO_B] and _radio_conf(board, 1)["tx_enable"]:
        problems.append("channel G is not possible on this board: radio_1 has tx_enable, and a transmission there "
                        "would use radio B")

    # IF range around the RF centre that the generator chooses (radio_0 and
    # radio_1 get the same centre; all IF chains are on radio_0).
    center = compute_center_hz(channels, code, options.get("rf_center_hz"),
                               int(options.get("lo_min_distance_hz", LO_MIN_DISTANCE_HZ)))
    for ch in channels:
        if ch.rx_path in (RX_PATH_MULTISF, RX_PATH_LORA_STD) and ch.params.bandwidth in LORA_STD_BANDWIDTHS_HZ:
            if not _if_in_range(ch.params.frequency, ch.params.bandwidth, center):
                problems.append(
                    f"channel '{ch.id}': {ch.params.frequency} Hz is {abs(ch.params.frequency - center)} Hz from the "
                    f"RF centre {center} Hz of RF0/RF1; at {ch.params.bandwidth} Hz the limit is "
                    f"{max_if_offset_hz(ch.params.bandwidth)} Hz"
                )

    # The RF centre (the oscillators of the SX1250's in the I/Q mode) never within LO_MIN_DISTANCE_HZ of
    # channel E or G: there it makes the side radio deaf. compute_center_hz moves it away when it can;
    # a plan that leaves no such centre, or a manual centre that close, is refused.
    lo_min = int(options.get("lo_min_distance_hz", LO_MIN_DISTANCE_HZ))
    if lo_min > 0:
        for ch in channels:
            if ch.rx_path not in (RX_PATH_SX1261, RX_PATH_RADIO_B):
                continue
            distance = abs(int(ch.params.frequency) - int(center))
            if distance < lo_min:
                problems.append(
                    f"channel '{ch.id}': the RF centre of the SX1302 ({center / 1e6:g} MHz) would be "
                    f"{distance / 1000:g} kHz from it; it must stay at least {lo_min / 1000:g} kHz from channel E and G, "
                    "or the side radio goes deaf. Move the SX1302 channels (A-D, F) or this channel, or change the "
                    "manual RF centre"
                )

    # The RF front end of the board (filters) only works in its frequency range.
    board_range = board.get("frequency_range_hz")
    if isinstance(board_range, (list, tuple)) and len(board_range) == 2:
        lo_b, hi_b = int(board_range[0]), int(board_range[1])
        for ch in channels:
            lo = ch.params.frequency - ch.params.bandwidth // 2
            hi = ch.params.frequency + ch.params.bandwidth // 2
            if lo < lo_b or hi > hi_b:
                problems.append(
                    f"channel '{ch.id}': {ch.params.frequency / 1e6:g} MHz with {ch.params.bandwidth / 1000:g} kHz "
                    f"({lo / 1e6:g}-{hi / 1e6:g} MHz) is outside the frequency range of "
                    f"{board.get('name', 'the board')} ({lo_b / 1e6:g}-{hi_b / 1e6:g} MHz)"
                )

    # TX: everything goes through RF0, within the region and the TX gain table.
    if regions.is_known_region(code):
        tx_min, tx_max = regions.get_tx_bounds(
            code,
            custom_min=options.get("region_tx_freq_min"),
            custom_max=options.get("region_tx_freq_max"),
            fallback_channels=_center_inputs(channels),
        )
        lut_powers = sorted({e["rf_power"] for e in board_tx_gain_lut(board)})
        for ch in channels:
            if not ch.tx_enabled:
                continue
            f = ch.params.frequency
            if not tx_min <= f <= tx_max:
                problems.append(f"channel '{ch.id}': TX at {f} Hz is outside {tx_min}-{tx_max} Hz of region {code}")
            if ch.params.tx_power not in lut_powers:
                lower = [p for p in lut_powers if p <= ch.params.tx_power]
                used = lower[-1] if lower else (lut_powers[0] if lut_powers else None)
                problems.append(
                    f"channel '{ch.id}': TX power {ch.params.tx_power} dBm is not in the TX gain table "
                    f"({lut_powers[0] if lut_powers else '?'}-{lut_powers[-1] if lut_powers else '?'} dBm); "
                    f"the HAL would use {used} dBm"
                )

    # Energy threshold, built on HAL LBT: with a threshold on any channel,
    # every TX goes through lgw_lbt_start().
    if any(ch.energy_threshold_dbm is not None for ch in channels):
        for ch in channels:
            if ch.tx_enabled and ch.params.bandwidth not in LBT_BANDWIDTHS_HZ:
                problems.append(
                    f"channel '{ch.id}': with an energy threshold on any channel every TX goes through the HAL's LBT, which does not support "
                    f"{ch.params.bandwidth} Hz (62.5, 125 or 250 kHz only)"
                )
        longest = max((hal_time_on_air_ms(ch.params, MAX_PAYLOAD) for ch in channels if ch.tx_enabled), default=0)
        if longest + LBT_TOA_GUARD_MS >= LBT_TRANSMIT_TIME_MAX_MS:
            problems.append(f"a 255-byte packet takes {longest} ms; with an energy threshold the HAL allows at most {LBT_TRANSMIT_TIME_MAX_MS} ms")

    # Board: the side radio is needed for channel E and for CAD.
    sx1261_board = _section(board, "sx1261")
    if sx1261_board.get("present") is False:
        if counts[RX_PATH_SX1261]:
            problems.append("the board profile has no SX1261, so an sx1261 channel is not possible")
        if any(ch.cad_enabled or ch.energy_threshold_dbm is not None for ch in channels if ch.tx_enabled):
            problems.append("the board profile has no SX1261, which CAD and LBT need")
    return problems
