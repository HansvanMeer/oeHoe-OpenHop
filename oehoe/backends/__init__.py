# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""The radio backends.

``sim`` and ``sx1302`` are built in. Any other backend is a package ``oehoe.backends.<name>`` with
a function ``create_backend(board, region, options)``; it may also offer
``preflight_problems(board)`` (what the Pi still lacks, as (problem, fix) pairs),
``receiver_capabilities(board)`` (bandwidths and spreading factors per receiver, for the plugin
page) and ``tx_powers_dbm(board)`` (the TX powers the hardware can set).
"""

from __future__ import annotations

import importlib
import re
from types import ModuleType
from typing import Optional

_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
BUILT_IN = ("sim", "sx1302")


def backend_module(name: str) -> Optional[ModuleType]:
    """The package of a backend that is not built in, or None when this release does not have it."""
    if not _NAME_RE.match(name or "") or name in BUILT_IN:
        return None
    full = f"{__name__}.{name}"
    try:
        module = importlib.import_module(full)
    except ModuleNotFoundError as exc:
        if exc.name in (full, __name__):
            return None
        raise
    return module if callable(getattr(module, "create_backend", None)) else None
