# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Part of the support for the oeHoe stack."""
from __future__ import annotations

import os
from typing import Any

from ..base import BANDWIDTHS_HZ, SF_RANGE


def create_backend(board: dict[str, Any], region: str, options: dict[str, Any]):
    from .backend import Sx126xBackend

    return Sx126xBackend(board, region, options)


def preflight_problems(board: dict[str, Any]) -> list[tuple[str, str]]:
    from .backend import DEFAULT_GPIO_CHIP, radio_entries

    out: list[tuple[str, str]] = []
    try:
        entries = radio_entries(board)
    except ValueError as exc:
        return [(f"the board profile: {exc}", "Correct the board profile.")]
    gpio_chip = str(board.get("gpio_chip") or DEFAULT_GPIO_CHIP)
    for dev in dict.fromkeys([e.spi for e in entries] + [gpio_chip]):
        if not os.path.exists(dev):
            if dev == gpio_chip:
                out.append((f"{dev} does not exist: the GPIO of the board is not there",
                            "Check gpio_chip in the board profile."))
            else:
                out.append((f"{dev} does not exist: SPI is off", "Switch on SPI (dtparam=spi=on in config.txt) and reboot the Pi."))
        elif not os.access(dev, os.R_OK | os.W_OK):
            out.append((f"no access to {dev} for this user", "{setup}"))
    return out


def receiver_capabilities(board: dict[str, Any]) -> dict[str, Any]:
    from .backend import SYNC_WORD_RANGE, radio_entries

    try:
        entries = radio_entries(board)
    except ValueError:
        return {"receivers": {}}
    receive_only = not board.get("transmitter")
    return {"receivers": {e.receiver: {"bandwidths_hz": list(BANDWIDTHS_HZ), "sf": list(SF_RANGE), "rx_boost": True,
                                       "receive_only": receive_only, "sync_word_range": list(SYNC_WORD_RANGE)}
                          for e in entries}}


def tx_powers_dbm(board: dict[str, Any]) -> list[int]:
    from .backend import TX_POWERS_DBM

    return list(TX_POWERS_DBM) if board.get("transmitter") else []
