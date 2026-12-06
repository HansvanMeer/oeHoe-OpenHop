# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""The regions now live in ``oehoe.core.regions``: the core uses them for
the duty cycle and the power limit per sub-band. This module keeps the old
import path for the sx1302 backend."""

from ...core.regions import *  # noqa: F401,F403
from ...core.regions import DEFAULT_CENTER_HZ, DEFAULT_REGION, FALLBACK_CENTER_HZ, REGIONS  # noqa: F401
