# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Optional extension of a board profile: what a board offers besides its radios.

A board profile can name a module of oeHoe that knows the rest of its hardware::

    extension:
      module: oehoe.<package>.<module>
      options: {...}

That module has a function ``create_extension(board, options)`` that returns a
:class:`BoardExtension`. An extension can add:

- sensors: the entries of type ``extension`` under ``sensors:`` in the board profile get their
  reading from :meth:`BoardExtension.sensor_reader`;
- a limit on transmitting (:meth:`BoardExtension.tx_gate`), for example while the board is too
  hot, with the airtime of every transmission that went out (:meth:`BoardExtension.tx_done`);
- a step before that limit (:meth:`BoardExtension.tx_prepare`) that gets the transmitter of the
  board ready for a packet, for example the TX power of its channel, and may wait a moment for it;
- a tab on the plugin page (:meth:`BoardExtension.page`) with its measured values and charts, and
  settings of the board that the user changes there without a restart of oeHoe
  (:meth:`BoardExtension.apply_settings`);
- its measured values with plain keys, for tools (:meth:`BoardExtension.values`, ``board_values`` in
  runtime.json);
- a folder for what must survive a restart of oeHoe (:meth:`BoardExtension.keep_in`).

The page document (``board_page`` in runtime.json) has this shape; every part is optional::

    {"title": "Power",                        # the name of the tab
     "summary": {"text": "normal", "tone": "good", "detail": "..."},
     "health": {"tone": "bad", "text": "Alarm: cooling", "detail": "", "about": "...", "since_utc": "2026-12-25T14:30:05Z",
                "checks": [{"id": "cooling", "label": "Cooling", "tone": "bad", "value": "81.0 °C", "note": "...",
                            "section": "Cooling", "findings": [
                                {"tone": "bad", "text": "The fan has stopped", "todo": "Look at the fan.",
                                 "since_utc": "2026-12-25T14:30:05Z", "times": 1}]}],
                "log": [{"check": "Cooling", "tone": "warn", "text": "The fan is slow", "times": 2,
                         "from_utc": "2026-12-25T09:12:40Z", "to_utc": "2026-12-25T09:20:10Z"}]},
     "notes": ["..."],
     "settings": {"title": "Settings", "note": "...",
                  "status": [{"text": "...", "tone": "good", "at_utc": "2026-12-20T17:21:05Z"}],
                  "groups": [{"id": "fan", "title": "Fan", "available": True, "why": "", "note": "...",
                              "status": [...],
                              "fields": [{"key": "fan_mode", "label": "Mode", "type": "choice", "instant": True,
                                          "options": [{"value": "auto", "label": "Auto"}], "value": "auto",
                                          "note": "..."},
                                         {"key": "fan_min_pct", "label": "Lowest speed", "type": "number",
                                          "min": 0, "max": 100, "step": 1, "unit": "%", "value": 0}],
                              "more_title": "More", "more": [...]}]},
     "overview": [{"id": "input", "label": "Input", "value": 5.0, "unit": "W", "tone": "good", "note": "..."}],
     "figures": {"Power": [{"label": "Input", "value": 5.0, "unit": "W", "tone": "good", "note": "..."}]},
     "groups": [{"id": "temperatures", "section": "Cooling", "title": "Temperatures", "note": "...", "wide": True,
                 "items": [{"label": "Converter", "value": 25.0, "unit": "°C", "tone": "good", "note": "..."}]},
                {"title": "Signals", "chart": "Strong signals", "items": [...]},
                {"title": "The last signals",
                 "items": [{"at_utc": "2026-12-23T12:48:25Z", "value": "−60.1 dBm", "note": "..."}]}],
     "charts": [{"title": "Temperatures", "unit": "°C", "note": "...",
                 "series": [{"key": "converter", "label": "Converter"}]},
                {"title": "Strong signals", "unit": "dBm", "type": "points", "from": -68, "to": -30,
                 "lines": [{"y": -33.0, "label": "overloaded from −33 dBm"}],
                 "series": [{"key": "messages", "label": "Messages", "one": "message"}]}],
     "history": [{"label": "last 2 hours", "step_s": 60, "length": 120, "end": 1766150000,
                  "values": {"u11": "24.5,24.6,,24.8"}}]}

``health`` is the overall state of the board: one verdict, and the ``checks`` that it comes from. The page has it at the
top of the tab, shows an alarm on every other tab too, and lists the findings on the tab Overview. Each check has its value,
a few words about it (``note``, for when all is well), and where that comes from: ``section``, a section of this tab,
or ``tab``, another tab. Its ``findings`` say what is wrong (``text``, without its last full stop), since when, how often it
was there (``times``), and what to do about it (``todo``: sentences, or only a command as ``On the Pi: sudo ...``). The
``log`` has what is over, the last one first; with ``lost`` true nothing measured it any more. A board without
``health`` can give its state in ``summary``.

``tone`` is one of good, warn, bad and muted. Each group and each chart names its ``section``; the tab has one panel per
section, with its ``figures`` on top (the values that matter most) and its groups beside each other below them. A group with
``wide`` true takes the place of two, with its rows in two columns. ``overview`` has the figures for the tab Overview. The
``about`` of a figure is behind an (i). A group
with ``chart``, the title of one of the charts, gets a link to it. An item with ``scale`` gets a line from ``from`` to ``to``
with its value ``at`` a place on it, and a mark at each of the ``limits``. A chart draws lines, or ``type`` bars (counts per
period) or points (one per period, for what is not always there). An item that is about a
moment has ``at_utc`` instead of a label: the page shows it in the time of the browser. The page puts a ``note``
of an item that is longer than one line behind an (i); with ``full`` true it stays under the value, line breaks
included (an advice). An item can also have ``about``, a text that is always behind the (i). Of a board without
``health`` the tab Overview lists each item with the tone bad, and the other items with ``attention`` true.

In ``settings`` each group of fields has its current values; a field of type ``choice`` with ``instant`` true is changed with
one click, the other fields of a group together with its button. The fields under ``more`` are folded. A group that is not
``available`` cannot be changed now, and says ``why``. The page sends a change as ``{"id": ..., "group": ...,
"values": {key: value}}`` in ``board_request`` of config.json, saved without a restart; the plugin
hands it to :meth:`BoardExtension.apply_settings` and reports the outcome in runtime.json
(``board_request``). In ``history`` each series is a text of values separated
by commas (empty: no value in that period; a list of numbers and nulls works too); the last value
belongs to the period that ends at ``end`` (seconds since 1970), the one before it to ``step_s``
earlier. ``length`` is how many periods the whole history has: the page draws its axis over all of them, also while there
are values for the last few only. As text, a long series stays one line in runtime.json. A chart of the type ``points`` draws the values as
loose points, each series with a shape of its own: the highest value of each period, with in ``<key>_n`` how many
there were (``one``: what one of them is called). Its ``lines`` are levels that matter, and ``from`` and ``to`` are
always in view. The series of one chart can go back further than those of another.
"""

from __future__ import annotations

import importlib
import re
from pathlib import Path
from typing import Any, Optional

from ..backends.base import ChannelSpec, RxFrame
from .config import ConfigError

_MODULE_RE = re.compile(r"^oehoe(\.[a-z_][a-z0-9_]*)+$")


class BoardExtension:
    """The base of a board extension: every hook does nothing."""

    def attach(self, backend) -> None:
        """The radio backend of the board (for a page that shows its radios as well)."""

    def watch_nodes(self, nodes) -> None:
        """What the frames say of the nodes that sent them (``oehoe/core/nodes.py``): for a board that shows or uses
        how far its radios are off."""

    def heard(self, frame: RxFrame, channel: ChannelSpec, rssi_dbm: float) -> None:
        """A frame that one receiver of the board reported on a channel of the plan, also one with a CRC or header
        error, with its RSSI at the antenna connector: for a board that puts it next to what it measures itself. Two
        receivers of one channel each give their own copy (``frame.source``)."""

    def keep_in(self, folder: Path) -> None:
        """A folder where the extension may keep what must survive a restart of oeHoe (next to its state file; in the
        plugin its data folder). Called before :meth:`start`, and only when oeHoe keeps a state file."""

    async def start(self) -> None:
        """Start reading (called before the radios start)."""

    async def stop(self) -> None:
        """Stop reading."""

    def sensor_reader(self, spec) -> Optional[Any]:
        """The reader of a sensor of type ``extension`` (an object with ``read()``), or None."""
        return None

    async def tx_prepare(self, channel: ChannelSpec, airtime_ms: float, wait_s: float) -> None:
        """Before :meth:`tx_gate` (and before a CAD, with ``wait_s`` 0): get the transmitter of the board ready for a
        packet on this channel, for example its TX power, waiting at most ``wait_s`` seconds. The gate decides after
        it whether the packet may go out."""

    def tx_gate(self, channel: ChannelSpec, airtime_ms: float) -> Optional[str]:
        """Whether this packet may go out now: None, or why not (the packet is then not transmitted)."""
        return None

    def tx_done(self, channel: ChannelSpec, airtime_ms: float) -> None:
        """A packet went out on this channel, with this airtime."""

    def page(self) -> Optional[dict[str, Any]]:
        """The tab of this board on the plugin page, or None for no tab."""
        return None

    def values(self) -> Optional[dict[str, Any]]:
        """The measured values with plain keys, for tools (``board_values`` in runtime.json), or None."""
        return None

    async def apply_settings(self, group: Any, values: Any) -> dict[str, Any]:
        """A change of the settings on the page (a group of ``settings`` in :meth:`page`, with the keys and values
        of its fields): ``{"state": "done" | "partly" | "failed" | "refused", "lines": [{"text": ..., "tone": ...}]}``.
        """
        return {"state": "refused", "lines": [{"text": "This board has no settings that oeHoe can change.",
                                               "tone": "bad"}]}

    def status(self) -> dict[str, Any]:
        """The state of the extension, for ``/api/status``."""
        return {}


def load_extension(board: dict[str, Any]) -> Optional[BoardExtension]:
    """The extension a board profile names, or None when it names none."""
    raw = board.get("extension")
    if raw is None:
        return None
    if not isinstance(raw, dict) or not raw.get("module"):
        raise ConfigError("extension in the board profile must be a mapping with module (and options)")
    name = str(raw["module"]).strip()
    if not _MODULE_RE.match(name):
        raise ConfigError(f"extension.module must be a module of oeHoe (oehoe....), not {name!r}")
    options = raw.get("options") or {}
    if not isinstance(options, dict):
        raise ConfigError("extension.options must be a mapping")
    try:
        module = importlib.import_module(name)
    except ModuleNotFoundError as exc:
        raise ConfigError(f"the board extension {name} is not in this release of oeHoe") from exc
    create = getattr(module, "create_extension", None)
    if not callable(create):
        raise ConfigError(f"{name} has no create_extension()")
    return create(board, dict(options))
