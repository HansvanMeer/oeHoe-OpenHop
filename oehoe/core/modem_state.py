# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""What OpenHop chose per modem, kept across restarts of oeHoe.

OpenHop sends the air settings of each radio with ``SET_CONFIG`` and the RX boost
with ``SET_RX_BOOST``. oeHoe applies them and keeps them in a small JSON file
(default ``/var/lib/oehoe/state.json``), so that after a restart the hardware
starts with the same channel before OpenHop has connected again. The values in
``/etc/oehoe/config.yaml`` are only start values for a modem without state.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any

from ..backends.base import ChannelSpec

log = logging.getLogger("oehoe.state")

PARAM_FIELDS = ("frequency", "bandwidth", "spreading_factor", "coding_rate", "preamble_length", "sync_word", "tx_power")


class ModemState:
    """The saved settings per modem id; ``path`` "" keeps nothing (tests)."""

    def __init__(self, path: str = "") -> None:
        self.path = Path(path) if path else None
        self.modems: dict[str, dict[str, Any]] = {}

    def load(self) -> None:
        if self.path is None or not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log.warning("state file %s cannot be read (%s); starting from the configuration", self.path, exc)
            return
        modems = data.get("modems") if isinstance(data, dict) else None
        if isinstance(modems, dict):
            self.modems = {str(k): dict(v) for k, v in modems.items() if isinstance(v, dict)}

    def apply_to(self, channel: ChannelSpec) -> ChannelSpec:
        """The channel with the saved settings of its modem, when there are any."""
        saved = self.modems.get(channel.id)
        if not saved:
            return channel
        values = {f: saved[f] for f in PARAM_FIELDS if isinstance(saved.get(f), int) and not isinstance(saved.get(f), bool)}
        params = dataclasses.replace(channel.params, **values)
        rx_boost = saved.get("rx_boost")
        return dataclasses.replace(
            channel,
            params=params,
            rx_boost=bool(rx_boost) if isinstance(rx_boost, bool) else channel.rx_boost,
        )

    def remember(self, channel: ChannelSpec) -> None:
        entry: dict[str, Any] = {f: int(getattr(channel.params, f)) for f in PARAM_FIELDS}
        if channel.rx_boost is not None:
            entry["rx_boost"] = bool(channel.rx_boost)
        self.modems[channel.id] = entry

    def save(self) -> None:
        if self.path is None:
            return
        text = json.dumps({"modems": self.modems}, indent=1, sort_keys=True) + "\n"
        tmp = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".state-", dir=str(self.path.parent))
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
            os.chmod(tmp, 0o644)
            os.replace(tmp, self.path)
        except OSError as exc:
            if tmp is not None:  # a failed save leaves no temporary file behind
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
            log.warning("state file %s cannot be written: %s", self.path, exc)
