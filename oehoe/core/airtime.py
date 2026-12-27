# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Airtime of a LoRa packet (Semtech formula), and the weakest SNR it can have."""

from __future__ import annotations

import math


def symbol_time_ms(spreading_factor: int, bandwidth_hz: int) -> float:
    return (2**spreading_factor) / (bandwidth_hz / 1000.0)


def snr_limit_db(spreading_factor: int) -> float:
    """The lowest SNR a LoRa receiver decodes: SF7 -7.5 dB, and 2.5 dB lower per SF (data sheets of the SX126x and SX1302)."""
    return -2.5 * (spreading_factor - 4)


def low_data_rate_optimize(spreading_factor: int, bandwidth_hz: int) -> bool:
    """LDRO is on when a symbol lasts longer than 16 ms (as in the SX126x and the HAL)."""
    return symbol_time_ms(spreading_factor, bandwidth_hz) > 16.0


def airtime_ms(
    payload_len: int,
    spreading_factor: int,
    bandwidth_hz: int,
    coding_rate: int,
    preamble_length: int = 16,
    explicit_header: bool = True,
    crc_on: bool = True,
) -> float:
    """Airtime in ms. ``coding_rate`` is 5 to 8 (4/5 to 4/8)."""
    t_sym = symbol_time_ms(spreading_factor, bandwidth_hz)
    de = 1 if low_data_rate_optimize(spreading_factor, bandwidth_hz) else 0
    ih = 0 if explicit_header else 1
    crc = 1 if crc_on else 0
    sf = spreading_factor
    if sf >= 7:
        t_preamble = (preamble_length + 4.25) * t_sym
        numerator = 8 * payload_len - 4 * sf + 28 + 16 * crc - 20 * ih
        n_payload = 8 + max(0, math.ceil(numerator / (4 * (sf - 2 * de)))) * coding_rate
    else:
        # SF5 and SF6 (data sheet of the SX126x, 6.1.4): a longer preamble, and the 8 extra bits fall away; the 20 bits
        # of an explicit header stay.
        t_preamble = (preamble_length + 6.25) * t_sym
        numerator = 8 * payload_len - 4 * sf + 20 + 16 * crc - 20 * ih
        n_payload = 8 + max(0, math.ceil(numerator / (4 * sf))) * coding_rate
    return t_preamble + n_payload * t_sym
