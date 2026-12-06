# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Regions of the world: where a region may transmit.

Per region the TX frequency range (``tx_freq_min``/``tx_freq_max``, also given
to the HAL), a name and a short description. The duty cycle is set in OpenHop;
a description names the region's rule as a hint. oeHoe sets no power limit:
the TX power is the user's responsibility.

Sources for the frequency ranges:
- the LoRaWAN Regional Parameters RP002-1.0.4 (EU868, US915, AU915, CN470,
  CN779, EU433, RU864, IN865, KR920, AS923-1 to -4);
- the national bands that Meshtastic keeps with their regulatory references
  (meshtastic/firmware, src/mesh/RadioInterface.cpp, master on 25-11-2026), for
  example NZ865, TW920, TH920, SG923, MY919, PH915, BR902, KZ863, NP865 and UA868.
Where two sources differ, the widest range is used (for example KR920 and
JP920), so that nobody is blocked by mistake; national rules decide. CUSTOM
takes the range from the user.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

_MHZ = 1_000_000


def _r(name: str, lo_mhz: float, hi_mhz: float, description: str) -> Dict[str, Any]:
    return {
        "display_name": name,
        "tx_freq_min": int(round(lo_mhz * _MHZ)),
        "tx_freq_max": int(round(hi_mhz * _MHZ)),
        "description": description,
    }


# Region code -> data. All frequencies in Hz. The order is the order of the list on the page.
REGIONS: Dict[str, Dict[str, Any]] = {
    # 863-870 MHz
    "EU868": _r("EU868 (Europe, 863-870 MHz)", 863, 870,
                "CEPT countries, ERC/REC 70-03 Annex 1: duty cycle per sub-band, 10 % on 869.4-869.65 MHz, "
                "1 % on 865-868.6 and 869.7-870 MHz, 0.1 % elsewhere"),
    "RU864": _r("RU864 (Russia, 864-870 MHz)", 864, 870, "LoRaWAN RU864; Meshtastic uses 868.7-869.2 MHz"),
    "UA868": _r("UA868 (Ukraine, 868-868.6 MHz)", 868, 868.6, "Ukraine 868-868.6 MHz, 1 % duty cycle"),
    "IN865": _r("IN865 (India, 865-867 MHz)", 865, 867, "India 865-867 MHz"),
    "NZ865": _r("NZ865 (New Zealand, 864-868 MHz)", 864, 868, "New Zealand 864-868 MHz"),
    "KZ863": _r("KZ863 (Kazakhstan, 863-868 MHz)", 863, 868, "Kazakhstan 863-868 MHz"),
    "NP865": _r("NP865 (Nepal, 865-868 MHz)", 865, 868, "Nepal 865-868 MHz"),
    "PH868": _r("PH868 (Philippines, 868-869.4 MHz)", 868, 869.4, "Philippines 868-869.4 MHz"),
    # 902-928 MHz
    "US915": _r("US915 (North America, 902-928 MHz)", 902, 928, "United States, Canada, Mexico 902-928 MHz"),
    "AU915": _r("AU915 (Australia, New Zealand, Brazil, 915-928 MHz)", 915, 928,
                "Australia, New Zealand and Brazil 915-928 MHz"),
    "BR902": _r("BR902 (Brazil, 902-907.5 MHz)", 902, 907.5, "Brazil 902-907.5 MHz"),
    "AS923": _r("AS923-1 (Asia, 915-928 MHz)", 915, 928, "AS923-1, for example Japan, Hong Kong, Taiwan, Thailand"),
    "AS923-2": _r("AS923-2 (Asia, 920-923 MHz)", 920, 923, "AS923-2, for example Indonesia and Vietnam"),
    "AS923-3": _r("AS923-3 (Asia, 915-921 MHz)", 915, 921, "AS923-3, for example the Philippines"),
    "AS923-4": _r("AS923-4 (Israel, 917-920 MHz)", 917, 920, "AS923-4, Israel"),
    "JP920": _r("JP920 (Japan, 920-928 MHz)", 920, 928, "Japan, ARIB STD-T108; Meshtastic uses 920.5-923.5 MHz"),
    "KR920": _r("KR920 (South Korea, 920-923.3 MHz)", 920, 923.3, "South Korea"),
    "TW920": _r("TW920 (Taiwan, 920-925 MHz)", 920, 925, "Taiwan 920-925 MHz"),
    "TH920": _r("TH920 (Thailand, 920-925 MHz)", 920, 925, "Thailand 920-925 MHz, 10 % duty cycle"),
    "SG923": _r("SG923 (Singapore, 917-925 MHz)", 917, 925, "Singapore 917-925 MHz"),
    "MY919": _r("MY919 (Malaysia, 919-924 MHz)", 919, 924, "Malaysia 919-924 MHz (923-924 MHz: 1 % or frequency hopping)"),
    "PH915": _r("PH915 (Philippines, 915-918 MHz)", 915, 918, "Philippines 915-918 MHz"),
    # 433 MHz
    "EU433": _r("EU433 (Europe, 433 MHz)", 433.05, 434.79, "ERC/REC 70-03 Annex 1 band g1: 10 % duty cycle"),
    "UA433": _r("UA433 (Ukraine, 433 MHz)", 433, 434.7, "Ukraine 433-434.7 MHz, 10 % duty cycle"),
    "ANZ433": _r("ANZ433 (Australia, New Zealand, 433 MHz)", 433.05, 434.79, "Australia and New Zealand 433 MHz"),
    "MY433": _r("MY433 (Malaysia, 433 MHz)", 433, 435, "Malaysia 433-435 MHz"),
    "PH433": _r("PH433 (Philippines, 433 MHz)", 433, 434.7, "Philippines 433 MHz"),
    "KZ433": _r("KZ433 (Kazakhstan, 433 MHz)", 433.075, 434.775, "Kazakhstan 433 MHz"),
    # China
    "CN470": _r("CN470 (China, 470-510 MHz)", 470, 510, "China 470-510 MHz"),
    "CN779": _r("CN779 (China, 779-787 MHz)", 779, 787, "China 779-787 MHz (LoRaWAN CN779)"),
    "CUSTOM": {
        "display_name": "Custom (your own TX limits)",
        "tx_freq_min": None,  # given by the user
        "tx_freq_max": None,
        "description": "User-defined frequency limits; no rules",
    },
}

DEFAULT_REGION = "EU868"

# RF centre frequency when no channel is active (``_generate_bridge_conf``): the
# earlier values stay; other regions use the middle of their range.
DEFAULT_CENTER_HZ: Dict[str, int] = {
    "EU868": 869_525_000,
    "US915": 915_500_000,
    "AU915": 915_275_000,
    "AS923": 923_200_000,
    "IN865": 866_000_000,
    "JP920": 923_200_000,
    "KR920": 922_100_000,
}
for _code, _data in REGIONS.items():
    if _code not in DEFAULT_CENTER_HZ and _data["tx_freq_min"] is not None:
        DEFAULT_CENTER_HZ[_code] = (_data["tx_freq_min"] + _data["tx_freq_max"]) // 2
FALLBACK_CENTER_HZ = 869_525_000


def normalize_region(code: Optional[str]) -> str:
    """Return the upper-case region code, or the default for an empty value."""
    if not code:
        return DEFAULT_REGION
    return str(code).strip().upper()


def is_known_region(code: Optional[str]) -> bool:
    return normalize_region(code) in REGIONS


def get_region(code: Optional[str]) -> Dict[str, Any]:
    """Return the region data; empty or unknown codes give EU868 (as in the source)."""
    return REGIONS.get(normalize_region(code), REGIONS[DEFAULT_REGION])


def list_region_codes() -> List[str]:
    """All region codes (including CUSTOM) in display order."""
    return list(REGIONS.keys())


def get_tx_bounds(
    region_code: Optional[str],
    custom_min: Optional[int] = None,
    custom_max: Optional[int] = None,
    fallback_channels: Optional[List[int]] = None,
) -> Tuple[int, int]:
    """Resolve the TX frequency bounds in Hz.

    Resolution order (as in the source):
    1. CUSTOM with custom_min and custom_max: those values.
    2. A known region: its fixed bounds.
    3. CUSTOM without bounds but with channel frequencies: lowest - 5 MHz and
       highest + 5 MHz.
    4. EU868.
    """
    code = normalize_region(region_code)
    if code == "CUSTOM":
        if custom_min is not None and custom_max is not None:
            return int(custom_min), int(custom_max)
        if fallback_channels:
            return (
                int(min(fallback_channels)) - 5_000_000,
                int(max(fallback_channels)) + 5_000_000,
            )
        return REGIONS[DEFAULT_REGION]["tx_freq_min"], REGIONS[DEFAULT_REGION]["tx_freq_max"]
    region = REGIONS.get(code, REGIONS[DEFAULT_REGION])
    return int(region["tx_freq_min"]), int(region["tx_freq_max"])


def get_sx1261_calib(region_code: Optional[str], fallback_center_hz: Optional[int] = None) -> Tuple[int, int]:
    """Image calibration bytes (cal_freq_low, cal_freq_high) for the SX1261.

    CUSTOM or unknown regions are derived from the centre frequency
    (Semtech AN1200.48):
        430-440 MHz -> 0x6B, 0x6F
        470-510 MHz -> 0x75, 0x81
        779-787 MHz -> 0xC1, 0xC5
        863-870 MHz -> 0xD7, 0xDB
        902-928 MHz -> 0xE1, 0xE9
    """
    region = REGIONS.get(normalize_region(region_code), REGIONS[DEFAULT_REGION])
    if fallback_center_hz is None and region.get("tx_freq_min") is not None:
        fallback_center_hz = (region["tx_freq_min"] + region["tx_freq_max"]) // 2
    if fallback_center_hz is not None:
        f_mhz = fallback_center_hz / 1_000_000.0
        if 430 <= f_mhz <= 440:
            return 0x6B, 0x6F
        if 470 <= f_mhz <= 510:
            return 0x75, 0x81
        if 779 <= f_mhz <= 787:
            return 0xC1, 0xC5
        if 863 <= f_mhz <= 870:
            return 0xD7, 0xDB
        if 902 <= f_mhz <= 928:
            return 0xE1, 0xE9
    return 0xD7, 0xDB


def get_region_summary(region_code: Optional[str]) -> Dict[str, Any]:
    """Summary of a region for the API."""
    code = normalize_region(region_code)
    if code not in REGIONS:
        code = DEFAULT_REGION
    region = REGIONS[code]
    tx_min = region.get("tx_freq_min")
    tx_max = region.get("tx_freq_max")
    return {
        "code": code,
        "display_name": region["display_name"],
        "tx_freq_min_hz": tx_min,
        "tx_freq_max_hz": tx_max,
        "tx_freq_min_mhz": (tx_min / 1_000_000.0) if tx_min is not None else None,
        "tx_freq_max_mhz": (tx_max / 1_000_000.0) if tx_max is not None else None,
        "description": region["description"],
        "default_center_hz": default_center_hz(code) if tx_min is not None else None,
        "is_custom": code == "CUSTOM",
    }


def list_region_summaries() -> List[Dict[str, Any]]:
    return [get_region_summary(code) for code in REGIONS]


def regions_for_range(lo_hz: int, hi_hz: int) -> List[str]:
    """The regions whose TX range overlaps this frequency range (a board's), CUSTOM left out."""
    return [code for code, data in REGIONS.items()
            if data["tx_freq_min"] is not None and data["tx_freq_min"] < hi_hz and data["tx_freq_max"] > lo_hz]


def default_center_hz(region_code: Optional[str]) -> int:
    """RF centre frequency used when no channel gives one."""
    return DEFAULT_CENTER_HZ.get(normalize_region(region_code), FALLBACK_CENTER_HZ)


# MeshCore network identifiers (often called "sync word"). These are
# 16-bit SX126x register values and only label the MeshCore community; the
# LoRa PHY sync word on the air is always 0x12.
SYNC_WORD_PRIVATE = 0x1424
SYNC_WORD_PUBLIC = 0x3444

SYNC_WORD_LABELS: Dict[int, str] = {
    SYNC_WORD_PRIVATE: "Private (0x1424)",
    SYNC_WORD_PUBLIC: "Public (0x3444)",
}


def get_sync_word_label(sync_word: Any) -> str:
    try:
        sw = int(sync_word)
    except (TypeError, ValueError):
        return "Custom (invalid)"
    if sw in SYNC_WORD_LABELS:
        return SYNC_WORD_LABELS[sw]
    return f"Custom (0x{sw:04X})"
