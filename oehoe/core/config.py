# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Addon configuration (default ``/etc/oehoe/config.yaml``).

The file lists ``modems``: one virtual openHop Modem per
receiver that is switched on, each with its own TCP port. The air settings in
the file are start values: OpenHop chooses frequency, bandwidth, SF, CR,
power and preamble per radio (``SET_CONFIG``), oeHoe checks them against the
hardware and keeps the last ones in the state file. From this file the addon
builds:

- the channel plan for the backend (which channel on which receiver);
- the virtual modems (one TCP port per OpenHop radio, one channel each; channel
  groups are gone);
- the ``radios:`` block for the OpenHop configuration, plus one OpenHop sensor
  for oeHoe itself and one per sensor of the board.

The older form with ``channels`` and ``radios`` still works, with one channel
per radio. Example: ``install/config.example.yaml``.
"""

from __future__ import annotations

import contextvars
import dataclasses
import json
import logging
import math
import re
from importlib import resources
from pathlib import Path
from typing import Any, Optional

import yaml

from ..backends.base import ChannelSpec, LoRaParams
from . import regions
from ..sensors.drivers import SensorSpec, parse_sensor_specs

log = logging.getLogger("oehoe.config")

DEFAULT_CONFIG_PATH = Path("/etc/oehoe/config.yaml")
DEFAULT_STATE_PATH = "/var/lib/oehoe/state.json"
DEFAULT_FRAME_LOG_PATH = "/var/lib/oehoe/frames.csv"
RECEIVERS = ("sx1261", "multisf", "lora_std", "radio_b")

# The channel letters of the receivers, as in the previous version and on
# the plugin page: A-D the multi-SF chains, E the SX1261, F the LoRa standard chain,
# G radio B (the second SX1250) as a separate LoRa receiver (experimental).
RECEIVER_CHANNELS = {"multisf": ("A", "B", "C", "D"), "sx1261": ("E",), "lora_std": ("F",), "radio_b": ("G",)}


def yaml_error_line(exc: yaml.YAMLError) -> str:
    """Where a YAML syntax error is, as `` (line N)``, or "" without a position.

    Never the text of PyYAML's message: that quotes the line, and a configuration
    holds passwords and tokens.
    """
    mark = getattr(exc, "problem_mark", None)
    return f" (line {mark.line + 1})" if mark is not None else ""


def not_a_mapping(data: Any) -> str:
    """What a YAML root that should have been a mapping is instead: "empty" or "a list, not a YAML mapping"."""
    if data is None:
        return "empty"
    name = type(data).__name__
    return f"{'an' if name[0] in 'aeiou' else 'a'} {name}, not a YAML mapping"


_RECEIVER_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")


def own_receivers(board: dict[str, Any]) -> Optional[list[dict[str, str]]]:
    """The receivers a board profile names itself, or None for a board with an SX1302.

    A board without an SX1302 lists its receivers under ``receivers:``, each with an ``id`` (the
    receiver of a modem), its channel letter (``channel``) and a ``label`` for the plugin page;
    the backend may read more keys of each entry (its pins, for example).
    """
    raw = board.get("receivers")
    if raw is None:
        return None
    if not isinstance(raw, list) or not raw:
        raise ConfigError("receivers in the board profile must be a list with at least one receiver")
    out: list[dict[str, str]] = []
    for i, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise ConfigError(f"receivers[{i}] in the board profile must be a mapping")
        rid = str(entry.get("id") or "")
        letter = str(entry.get("channel") or "").strip().upper()
        if not _RECEIVER_ID_RE.match(rid) or rid in RECEIVERS:
            raise ConfigError(f"receivers[{i}] in the board profile: id must be 1 to 32 characters a-z, 0-9 or '_', "
                              f"and not one of {', '.join(RECEIVERS)}")
        if not re.fullmatch(r"[A-Z]", letter):
            raise ConfigError(f"receiver '{rid}' in the board profile: channel must be one letter")
        if any(o["id"] == rid for o in out) or any(o["channel"] == letter for o in out):
            raise ConfigError(f"receiver '{rid}' in the board profile: its id or channel {letter} is used twice")
        out.append({"id": rid, "channel": letter, "label": str(entry.get("label") or "")})
    return out


def receiver_channels(board: dict[str, Any]) -> dict[str, tuple[str, ...]]:
    """The receivers of a board with their channel letters: the board's own (``receivers:``), or the
    receivers of an SX1302 board."""
    own = own_receivers(board)
    if own is not None:
        return {r["id"]: (r["channel"],) for r in own}
    return dict(RECEIVER_CHANNELS)


def board_receivers(board: dict[str, Any]) -> list[str]:
    """The receivers a board has. A board can name its own (``receivers:``); on an SX1302 board the
    SX1261 only when the profile does not say it is absent, radio B only when the profile says it can
    (``radio_b_lora.present: true``)."""
    own = own_receivers(board)
    if own is not None:
        return [r["id"] for r in own]
    side = board.get("sx1261") if isinstance(board.get("sx1261"), dict) else {}
    radio_b = board.get("radio_b_lora") if isinstance(board.get("radio_b_lora"), dict) else {}
    receivers = ["multisf", "lora_std"]
    if side.get("present", True):
        receivers.insert(0, "sx1261")
    if radio_b.get("present") is True:
        receivers.append("radio_b")
    return receivers


def first_receiver(board: dict[str, Any]) -> Optional[str]:
    """The receiver a board with receivers of its own puts first (``first_receiver``), or None.

    The plugin page lists its channel at the top, so that a radio switched on there becomes the first
    modem: OpenHop's default radio. A board that transmits through one radio, which also does the
    CAD/LBT before every transmission, can put its other radio first: that one keeps receiving meanwhile.
    The first receiver is also used first: another receiver gets a channel only as the second one.
    """
    raw = board.get("first_receiver")
    if raw is None or raw == "":
        return None
    own = own_receivers(board)
    rid = str(raw)
    if own is None or rid not in [r["id"] for r in own]:
        raise ConfigError(f"first_receiver in the board profile must be one of the board's own receivers, not {rid!r}")
    return rid


def board_slots(board: dict[str, Any]) -> list[dict[str, str]]:
    """Every channel of the board, in letter order, the channels of ``first_receiver`` first: what the
    plugin page lists (with the label of a receiver the board names itself)."""
    channels = receiver_channels(board)
    labels = {r["id"]: r["label"] for r in own_receivers(board) or [] if r["label"]}
    slots = [dict({"channel": letter, "receiver": receiver}, **({"label": labels[receiver]} if receiver in labels else {}))
             for receiver in board_receivers(board) for letter in channels[receiver]]
    first = first_receiver(board)
    return sorted(slots, key=lambda s: (s["receiver"] != first, s["channel"]))

# At most this many modems switched on at the same time. OpenHop repeats
# between at most two radios: its fan-out (fabric tx_mode bridge,
# repeat_on_ingress, origin_tx all) is defined only for exactly two
# (openhop_repeater, repeater/config.py, _validate_fabric_fanout). A board can
# have more receivers (the SenseCAP M1 six: four multi-SF channels, the SX1261
# and the LoRa standard chain); the other modems can stay configured, switched
# off. When OpenHop supports more radios, raise this value; the plugin page
# takes it over from runtime.json.
MAX_ACTIVE_MODEMS = 2
_MISSING = object()
# What the reading of the settings has to say while it goes on (parse_config): see _note.
_NOTES: contextvars.ContextVar[Optional[list[str]]] = contextvars.ContextVar("oehoe_settings_notes", default=None)

# What each number in the settings may be: the lowest, the highest (None: no highest), and whether it is a whole
# number. One table for the check here and for the plugin page, which gets it in runtime.json (setting_limits) and
# checks the same before it saves. A limit refuses what cannot work, not what is unusual: oeHoe must go on with the
# settings it works with today after an update. So only the page refuses a number outside these limits. At a start
# oeHoe refuses what the radio itself cannot do (a port, a frequency); of the rest it takes the nearest value that
# works, or what it always made of it, and says so (AddonConfig.notes): version 0.17.5 took such values without a word.
SETTING_LIMITS: dict[str, tuple[float, Optional[float], bool]] = {
    "tx.queue_size": (1, None, True),
    "tx.ttl_s": (1, None, False),  # shorter: a packet is too old before its turn comes
    "tx.max_retries": (0, None, True),
    "tx.deadline_s": (1, 10, False),  # OpenHop waits 10 s for the answer to a packet
    "sensors.poll_interval_s": (1, None, False),
    "api.port": (1, 65535, True),
    "modems.port": (1, 65535, True),
    "modems.energy_threshold": (-120, 0, True),  # dBm; lower lies in the noise: the channel would always be busy
    "modems.rssi_offset_db": (-100, 100, False),
    "dedup_window_s": (0, None, False),
    "rx_silence_warn_s": (0, None, False),
    "frame_log.max_mb": (1, None, True),
    "backend.options.rf_center_hz": (100_000_000, 1_000_000_000, True),  # in Hz: a value in MHz is refused
    "backend.options.region_tx_freq_min": (100_000_000, 1_000_000_000, True),
    "backend.options.region_tx_freq_max": (100_000_000, 1_000_000_000, True),
}
# The lowest energy threshold that oeHoe took up to 0.17.5 (what the HAL can do): still taken at a start, with a note.
ENERGY_THRESHOLD_TAKEN_FROM = -127


class ConfigError(ValueError):
    """Error in the configuration; the message says what is wrong."""

    read_another_way: tuple[str, ...] = ()  # the notes of parse_config up to the error (see there)


@dataclasses.dataclass(frozen=True)
class RadioSpec:
    """One virtual modem: what OpenHop sees as one radio."""

    id: str
    port: int
    channels: tuple[str, ...]  # the first channel is the primary channel
    token: str = ""
    label: str = ""  # channel letter on the board (A-D multi-SF, E SX1261, F LoRa standard)

    @property
    def primary_channel(self) -> str:
        return self.channels[0]


@dataclasses.dataclass(frozen=True)
class TxSettings:
    queue_size: int = 15  # slots per channel
    ttl_s: float = 60.0
    max_retries: int = 2  # retries after "dropped"
    deadline_s: float = 9.0  # within the 10 s OpenHop waits for TX_DONE
    # A CAD request that cannot start within this time is answered "busy":
    # our own transmitter was busy that long. OpenHop waits at most 1 s for CAD_RESP.
    cad_deadline_s: float = 0.8
    # After a clear CAD the channel is held this long for the packet that follows
    # (it comes within a few ms), so other jobs cannot get in between.
    cad_hold_s: float = 0.15


@dataclasses.dataclass(frozen=True)
class FrameLogSettings:
    """One CSV line per received frame, for comparing with another node (off by default)."""

    enabled: bool = False
    path: str = DEFAULT_FRAME_LOG_PATH
    max_mb: int = 500
    payload: bool = False  # also the bytes of each frame, in hex (for finding out where CRC errors come from)


@dataclasses.dataclass(frozen=True)
class SensorSettings:
    """The sensors of the board (``sensors:`` in the board profile)."""

    enabled: bool = True
    poll_interval_s: float = 30.0


@dataclasses.dataclass(frozen=True)
class ApiSettings:
    enabled: bool = True
    listen: str = "127.0.0.1"
    port: int = 5065
    username: str = ""
    password: str = ""


@dataclasses.dataclass(frozen=True)
class AddonConfig:
    board_id: str
    board: dict[str, Any]
    region: str
    backend_type: str
    backend_options: dict[str, Any]
    channels: tuple[ChannelSpec, ...]
    radios: tuple[RadioSpec, ...]
    listen: str = "127.0.0.1"
    tx: TxSettings = TxSettings()
    api: ApiSettings = ApiSettings()
    dedup_window_s: float = 0.5  # the same frame, byte for byte, read out by two demodulators
    # Warn when no packet arrived for this long, and for each receiver that got no frame at all
    # for this long while another receiver did (0 = off).
    rx_silence_warn_s: float = 1800.0
    # A receiver that can stop on its own (the SX1261) and got no good packet for this long
    # (nothing at all, or only CRC errors) is set up again with a CAD (0 = off). A transmission or
    # a CAD on any channel counts as set up again too. If no good packet comes after that, the wait
    # doubles after each attempt, up to an hour; a good packet brings it back to this.
    rx_watchdog_s: float = 300.0
    openhop: dict[str, Any] = dataclasses.field(default_factory=dict)
    # Where the settings from OpenHop are kept; "" = not kept (tests).
    state_file: str = DEFAULT_STATE_PATH
    sensors: SensorSettings = SensorSettings()
    board_sensors: tuple[SensorSpec, ...] = ()
    # Modems that are switched off (enabled: false): kept in the settings, not run,
    # and their radio is taken out of OpenHop's configuration.
    disabled_modems: tuple[tuple[str, int], ...] = ()
    # Receive only: no channel may transmit; every TX_REQUEST from OpenHop is refused and logged.
    receive_only: bool = False
    frame_log: FrameLogSettings = FrameLogSettings()
    # The GPS of the board (board profile "gps") as OpenHop's GPS source: OpenHop reads it
    # for the location and the clock. Only does something on a board with a GPS.
    gps: bool = True
    # What oeHoe read in another way than the settings say, in words for the log and the page (see _note).
    notes: tuple[str, ...] = ()

    def channel(self, channel_id: str) -> ChannelSpec:
        for ch in self.channels:
            if ch.id == channel_id:
                return ch
        raise KeyError(channel_id)

    def radio_for_channel(self, channel_id: str) -> Optional[RadioSpec]:
        for radio in self.radios:
            if channel_id in radio.channels:
                return radio
        return None


def load_board(board: str) -> dict[str, Any]:
    """Load a board profile: a name from ``oehoe/boards`` or a path to a YAML file."""
    path = Path(board)
    if path.suffix in (".yaml", ".yml") and path.exists():
        text = path.read_text(encoding="utf-8")
    else:
        try:
            text = resources.files("oehoe.boards").joinpath(f"{board}.yaml").read_text(encoding="utf-8")
        except (OSError, ValueError) as exc:  # not there, or a name that cannot be the name of a file
            raise ConfigError(f"board profile '{board[:60]}' does not exist") from exc
    data = yaml.safe_load(text) or {}
    if not isinstance(data, dict):
        raise ConfigError(f"board profile '{board}' is not a mapping")
    return data


def _shown(value: Any) -> str:
    """A wrong value as the user wrote it (null, "abc", 5), for the message. Of a list or a mapping only what it is: it
    can hold a token or a password."""
    if isinstance(value, dict):
        return "a group of settings"
    if isinstance(value, (list, tuple)):
        return "a list"
    text = json.dumps(value, default=str, ensure_ascii=False)
    return text if len(text) <= 40 else text[:39] + "…"


def _note(text: str) -> None:
    """A value that oeHoe read in another way than it says, so that a slip of the pen, or a value that an older version
    took, does not cost OpenHop its radio. It goes to the log and to the page (``AddonConfig.notes``)."""
    notes = _NOTES.get()
    if notes is not None and text not in notes:
        notes.append(text)


def _int(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise ConfigError(f"{name} must be a number, not {_shown(value)}")
    try:
        number = int(value, 0) if isinstance(value, str) else int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ConfigError(f"{name} must be a number, not {_shown(value)}") from exc
    if isinstance(value, float) and number != value:
        _note(f"{name} is {_shown(value)}, not a whole number: oeHoe uses {number}")  # the fraction goes, as it always did
    return number


def _float(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise ConfigError(f"{name} must be a number, not {_shown(value)}")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ConfigError(f"{name} must be a number, not {_shown(value)}") from exc
    if not math.isfinite(number):
        raise ConfigError(f"{name} must be a number, not {_shown(value)}")
    return number


def _soft(value: Any, key: str, default: Any, name: str = "") -> Any:
    """A number of the settings that is not about the radio itself (the queue, the sensors, the frame log), within its
    limits (``SETTING_LIMITS``). One that cannot be used does not stop oeHoe: it takes the nearest one that works, or the
    default when it is no number at all, and says so. ``name``: how the note calls it."""
    low, high, whole = SETTING_LIMITS[key]
    name = name or key
    try:
        number = _float(value, name)
    except ConfigError:
        _note(f"{name} is {_shown(value)}, not a number: oeHoe uses {default:g}")
        return default
    if number < low:
        _note(f"{name} is {_shown(value)}: oeHoe uses {low:g}, the lowest it can be")
        return low
    if high is not None and number > high:
        _note(f"{name} is {_shown(value)}: oeHoe uses {high:g}, the highest it can be")
        return high
    return _int(number if isinstance(value, str) else value, name) if whole else number


def _clamped(value: Any, key: str, name: str) -> float:
    """A number of a channel that only shifts what is shown (the RSSI correction): outside its limits the nearest one."""
    low, high, _whole = SETTING_LIMITS[key]
    number = _float(value, name)
    if not low <= number <= high:
        nearest = low if number < low else high
        _note(f"{name} is {_shown(value)}: oeHoe uses {nearest:g}, the {'lowest' if number < low else 'highest'} it can be")
        return float(nearest)
    return number


def _energy_threshold(value: Any, name: str) -> int:
    """The energy threshold of a channel in dBm. Below the limit of the page, down to what the HAL takes, it stays as it
    is: version 0.17.5 took it, and such a channel must go on receiving after an update."""
    low, high, _whole = SETTING_LIMITS["modems.energy_threshold"]
    number = _int(value, name)
    if ENERGY_THRESHOLD_TAKEN_FROM <= number < low:
        _note(f"{name} is {number} dBm: below {low} dBm lies in the noise, so the channel will look busy all the time")
        return number
    if not low <= number <= high:
        raise ConfigError(f"{name} must be from {low} to {high}, not {_shown(value)}")
    return number


def _port(value: Any, where: str) -> int:
    """The TCP port of a modem."""
    port = _int(value, f"{where}: port")
    low, high, _whole = SETTING_LIMITS["modems.port"]
    if not low <= port <= high:
        raise ConfigError(f"{where}: port {port} is invalid; it must be from {low} to {high}")
    return port


# A text that plainly says no, whatever its capitals and the spaces around it (also one of spaces only).
SAYS_NO = frozenset({"false", "no", "off", "0", "n", "none", "null", "disabled", ""})


def _switch(value: Any, name: str, *, no_in_text: str = "") -> bool:
    """A switch. Up to 0.17.5 oeHoe read one that is not true or false with Python's own rule: empty, 0 and null are off
    and anything else is on, also the text "false". It still reads it so, so that an update changes nothing that works,
    and says what it made of it: the page shows the switch as oeHoe took it.

    ``no_in_text``: for the one switch where on is the side that can do harm (``tx`` of a channel: it transmitted where
    the settings said "false"), a text that plainly says no is off; the words say what that means for the user."""
    if isinstance(value, bool):
        return value
    if no_in_text and isinstance(value, str) and value and value.strip().lower() in SAYS_NO:
        _note(f"{name} is {_shown(value)}, a text: oeHoe takes it as false, so {no_in_text} (up to 0.17.5 it counted as "
              "true). Write true or false without quotes")
        return False
    read = bool(value)
    quotes = ""
    if isinstance(value, str) and value:
        quotes = (" (write true or false without quotes)" if no_in_text
                  else " (text always counts as true: write true or false without quotes)")
    _note(f"{name} is {_shown(value)}, not true or false: oeHoe takes it as {'true' if read else 'false'}, as before{quotes}")
    return read


def _modem_on(value: Any, name: str) -> bool:
    """Whether a modem is switched on. Up to 0.17.5 only false itself switched one off; that stays so."""
    if isinstance(value, bool):
        return value
    _note(f"{name} is {_shown(value)}, not true or false: oeHoe takes it as true, as before (only false, without quotes, "
          "switches a modem off)")
    return True


def _off_unless_true(value: Any, name: str, then: str) -> bool:
    """A switch of something that is off by default (the frame log): anything but true or false leaves it off."""
    if isinstance(value, bool):
        return value
    _note(f"{name} is {_shown(value)}, not true or false: {then}")
    return False


def _section(raw: Any, name: str, holds: str, strict: bool = False) -> dict[str, Any]:
    """A setting that holds settings of its own (``holds``: which); empty when it is not there. Something else in its
    place is not used and the defaults count, with a note; ``strict``: refused, for the settings of the radio itself."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        if strict:
            raise ConfigError(f"{name} must be a group of settings ({holds}), not {_shown(raw)}")
        off = f". To switch it off, set {name}.enabled to false" if raw is False and "enabled" in holds else ""
        _note(f"{name} is {_shown(raw)}, not a group of settings ({holds}): oeHoe uses the defaults{off}")
        return {}
    return raw


def _address(value: Any, name: str) -> str:
    if not isinstance(value, str):
        raise ConfigError(f"{name} must be an address such as \"127.0.0.1\", not {_shown(value)}")
    return value


def _api_port(value: Any, default: int = 5065) -> int:
    """The HTTP port. One that is no port does not stop the radio: the default counts, with a note."""
    try:
        port = _int(value, "api.port")
    except ConfigError:
        _note(f"api.port is {_shown(value)}, not a number: oeHoe uses {default}")
        return default
    low, high, _whole = SETTING_LIMITS["api.port"]
    if not low <= port <= high:
        _note(f"api.port is {_shown(value)}, not a port from {low} to {high}: oeHoe uses {default}")
        return default
    return port


def _check_frequency(value: Any, key: str) -> None:
    """A frequency among the options of the backend: in Hz (not in MHz), or nothing (null or 0)."""
    hz = 0 if value is None else _int(value, key)
    low, high, _whole = SETTING_LIMITS[key]
    if hz and not low <= hz <= high:
        raise ConfigError(f"{key} must be a frequency in Hz, such as 869525000, not {_shown(value)}")


def setting_limits() -> dict[str, dict[str, Any]]:
    """``SETTING_LIMITS`` for the plugin page (``setting_limits`` in runtime.json)."""
    return {key: {"min": low, "max": high, "whole": whole} for key, (low, high, whole) in SETTING_LIMITS.items()}


def _parse_channel(raw: Any, index: int, board: Optional[dict[str, Any]] = None) -> ChannelSpec:
    if not isinstance(raw, dict):
        raise ConfigError(f"channels[{index}] must be a mapping")
    cid = str(raw.get("id") or "").strip()
    if not cid:
        raise ConfigError(f"channels[{index}] has no id")
    where = f"channel '{cid}'"
    # Energy threshold: a level in dBm, or absent/null for off. The older
    # keys lbt / lbt_threshold still work.
    energy = raw.get("energy_threshold", _MISSING)
    if energy is not _MISSING:
        energy_threshold = None if energy is None or energy is False else _energy_threshold(
            energy, f"{where}: energy_threshold")
    else:
        lbt = raw.get("lbt", False)
        if isinstance(lbt, dict):
            enabled = _switch(lbt.get("enabled", False), f"{where}: lbt.enabled")
            threshold = _energy_threshold(lbt.get("threshold", -80), f"{where}: lbt.threshold")
        else:
            enabled = lbt is not None and _switch(lbt, f"{where}: lbt")
            threshold = _energy_threshold(raw.get("lbt_threshold", -80), f"{where}: lbt_threshold")
        energy_threshold = threshold if enabled else None
    params = LoRaParams(
        frequency=_int(raw.get("frequency"), f"{where}: frequency"),
        bandwidth=_int(raw.get("bandwidth"), f"{where}: bandwidth"),
        spreading_factor=_int(raw.get("spreading_factor"), f"{where}: spreading_factor"),
        coding_rate=_int(raw.get("coding_rate", 5), f"{where}: coding_rate"),
        preamble_length=_int(raw.get("preamble_length", 16), f"{where}: preamble_length"),
        sync_word=_int(raw.get("sync_word", 0x12), f"{where}: sync_word"),
        tx_power=_int(raw.get("tx_power", 14), f"{where}: tx_power"),
    )
    problems = params.problems()
    if problems:
        raise ConfigError(f"{where}: " + "; ".join(problems))
    rx_path = str(raw.get("rx_path") or "").strip()
    if not rx_path:
        raise ConfigError(f"{where}: rx_path is missing")
    # RSSI correction: per channel, otherwise the board default for this receiver.
    board_offsets = (board or {}).get("rssi_offsets_db") or {}
    rssi_offset = _float(board_offsets.get(rx_path, 0.0), f"board rssi_offsets_db.{rx_path}")
    if raw.get("rssi_offset_db") is not None:
        try:
            rssi_offset = _clamped(raw.get("rssi_offset_db"), "modems.rssi_offset_db", f"{where}: rssi_offset_db")
        except ConfigError:  # it only shifts the RSSI that is shown: no reason to leave OpenHop without a radio
            _note(f"{where}: rssi_offset_db is {_shown(raw.get('rssi_offset_db'))}, not a number: oeHoe uses the value of "
                  f"the board ({rssi_offset:g} dB)")
    rx_boost = raw.get("rx_boost")
    return ChannelSpec(
        id=cid,
        params=params,
        rx_path=rx_path,
        cad_enabled=_switch(raw.get("cad", True), f"{where}: cad"),
        energy_threshold_dbm=energy_threshold,
        tx_enabled=_switch(raw.get("tx", True), f"{where}: tx", no_in_text="this channel does not transmit"),
        rx_boost=None if rx_boost is None else _switch(rx_boost, f"{where}: rx_boost"),
        rssi_offset_db=rssi_offset,
    )


def parse_config(data: dict[str, Any], *, board_loader=load_board) -> AddonConfig:
    """Turn a parsed YAML mapping into a validated AddonConfig. What it read in another way than the settings say is in
    ``notes`` of the result and in the log."""
    notes: list[str] = []
    token = _NOTES.set(notes)
    try:
        cfg = _parse_config(data, board_loader)
    except ConfigError as exc:
        # What oeHoe read in another way before the error can be the reason for it: the text "false" at a third modem
        # counts as true, and then there is one modem too many. It goes with the error, to the log and to the page.
        exc.read_another_way = tuple(notes)
        raise
    finally:
        _NOTES.reset(token)
        for note in notes:
            log.warning("Settings: %s", note)
    return dataclasses.replace(cfg, notes=tuple(notes)) if notes else cfg


def _parse_config(data: dict[str, Any], board_loader) -> AddonConfig:
    if not isinstance(data, dict):
        raise ConfigError("the configuration must be a mapping")

    board_id = str(data.get("board") or "").strip()
    if not board_id:
        raise ConfigError("board is missing (for example 'sensecap_m1')")
    board = board_loader(board_id)

    backend_raw = data.get("backend") or {}
    if not isinstance(backend_raw, dict):
        raise ConfigError("backend must be a mapping")
    backend_type = str(backend_raw.get("type") or board.get("backend") or "").strip()
    if not backend_type:
        raise ConfigError("backend.type is missing")
    board_backend = str(board.get("backend") or "").strip()
    if board_backend and backend_type not in (board_backend, "sim"):
        raise ConfigError(f"board profile '{board_id}' needs backend {board_backend}, not {backend_type} "
                          f"(choose the board again on the plugin page and save)")
    backend_options = dict(_section(backend_raw.get("options"), "backend.options", "of the backend", strict=True))
    for key in ("rf_center_hz", "region_tx_freq_min", "region_tx_freq_max"):
        _check_frequency(backend_options.get(key), f"backend.options.{key}")

    if data.get("modems") is not None:
        if data.get("channels") or data.get("radios"):
            raise ConfigError("use either modems, or channels and radios (the older form), not both")
        channels, radios_parsed, used_ports, disabled = _parse_modems(data.get("modems"), board)
        return _finish_config(data, board_id, board, backend_type, backend_options, channels, radios_parsed, used_ports,
                              disabled=disabled)

    channels_raw = data.get("channels") or []
    if not isinstance(channels_raw, list) or not channels_raw:
        raise ConfigError("modems is missing (or, in the older form, channels)")
    channels = tuple(_parse_channel(raw, i, board) for i, raw in enumerate(channels_raw))
    ids = [ch.id for ch in channels]
    duplicates = sorted({cid for cid in ids if ids.count(cid) > 1})
    if duplicates:
        raise ConfigError("duplicate channel ids: " + ", ".join(duplicates))

    radios_raw = data.get("radios") or []
    if not isinstance(radios_raw, list) or not radios_raw:
        raise ConfigError("radios is missing or empty")
    radios: list[RadioSpec] = []
    used_channels: dict[str, str] = {}
    used_ports: dict[int, str] = {}
    for i, raw in enumerate(radios_raw):
        if not isinstance(raw, dict):
            raise ConfigError(f"radios[{i}] must be a mapping")
        rid = str(raw.get("id") or "").strip()
        if not rid:
            raise ConfigError(f"radios[{i}] has no id")
        port = _port(raw.get("port"), f"radio '{rid}'")
        if port in used_ports:
            raise ConfigError(f"radio '{rid}': port {port} is already used by '{used_ports[port]}'")
        used_ports[port] = rid
        chans = raw.get("channels")
        if isinstance(chans, str):
            chans = [chans]
        if not isinstance(chans, list) or not chans:
            raise ConfigError(f"radio '{rid}': channels is missing")
        chans = [str(c) for c in chans]
        if len(chans) > 1:
            raise ConfigError(
                f"radio '{rid}': channel groups are no longer supported; give every channel its own "
                "modem, and let OpenHop repeat between them"
            )
        for cid in chans:
            if cid not in ids:
                raise ConfigError(f"radio '{rid}': channel '{cid}' does not exist")
            if cid in used_channels:
                raise ConfigError(f"channel '{cid}' already belongs to radio '{used_channels[cid]}'")
            used_channels[cid] = rid
        radios.append(RadioSpec(id=rid, port=port, channels=tuple(chans), token=str(raw.get("token") or "")))
    if len({r.id for r in radios}) != len(radios):
        raise ConfigError("duplicate radio ids")
    _check_active_modems(len(radios))
    return _finish_config(data, board_id, board, backend_type, backend_options, channels, tuple(radios), used_ports)


def _check_active_modems(count: int) -> None:
    """No more modems switched on than OpenHop can repeat between."""
    if count > MAX_ACTIVE_MODEMS:
        raise ConfigError(
            f"{count} modems are switched on; OpenHop repeats between at most {MAX_ACTIVE_MODEMS} radios, so at most "
            f"{MAX_ACTIVE_MODEMS} modems can be on at the same time; switch the others off (enabled: false)"
        )


def _channel_labels(modems_raw: Any, board: Optional[dict[str, Any]] = None) -> list[str]:
    """The channel letter of each modem: its own ``channel``, else the first free one of its receiver."""
    if not isinstance(modems_raw, list):
        return []
    letters = receiver_channels(board or {})
    labels = [""] * len(modems_raw)
    taken: set[str] = set()
    for i, raw in enumerate(modems_raw):
        if not isinstance(raw, dict) or raw.get("channel") in (None, ""):
            continue
        letter = str(raw.get("channel")).strip().upper()
        receiver = str(raw.get("receiver") or "").strip()
        allowed = letters.get(receiver, ())
        where = f"modem '{raw.get('id') or i}'"
        if letter not in allowed:
            raise ConfigError(f"{where}: channel {letter} is not a channel of receiver {receiver or '?'} "
                              f"({', '.join(allowed) or 'none'})")
        if letter in taken:
            raise ConfigError(f"{where}: channel {letter} is used twice")
        taken.add(letter)
        labels[i] = letter
    for i, raw in enumerate(modems_raw):
        if labels[i] or not isinstance(raw, dict):
            continue
        free = [c for c in letters.get(str(raw.get("receiver") or "").strip(), ()) if c not in taken]
        if free:
            labels[i] = free[0]
            taken.add(free[0])
    return labels


def _parse_modems(modems_raw: Any, board: dict[str, Any]):
    """The ``modems`` list: one virtual modem per receiver, one channel each."""
    if not isinstance(modems_raw, list) or not modems_raw:
        raise ConfigError("modems is missing or empty")
    channels: list[ChannelSpec] = []
    radios: list[RadioSpec] = []
    used_ports: dict[int, str] = {}
    seen_ids: set[str] = set()
    disabled: list[tuple[str, int]] = []
    labels = _channel_labels(modems_raw, board)
    own = own_receivers(board)
    allowed = [r["id"] for r in own] if own is not None else list(RECEIVERS)
    for i, raw in enumerate(modems_raw):
        if not isinstance(raw, dict):
            raise ConfigError(f"modems[{i}] must be a mapping")
        mid = str(raw.get("id") or "").strip()
        if not mid:
            raise ConfigError(f"modems[{i}] has no id")
        if mid in seen_ids:
            raise ConfigError(f"duplicate modem id '{mid}'")
        seen_ids.add(mid)
        port = _port(raw.get("port"), f"modem '{mid}'")
        if port in used_ports:
            raise ConfigError(f"modem '{mid}': port {port} is already used by '{used_ports[port]}'")
        used_ports[port] = mid
        receiver = str(raw.get("receiver") or "").strip()
        if receiver not in allowed:
            raise ConfigError(f"modem '{mid}': receiver must be one of {', '.join(allowed)}, not {receiver!r}")
        if not _modem_on(raw.get("enabled", True), f"modem '{mid}': enabled"):
            disabled.append((mid, port))  # switched off: kept, not run
            continue
        channel_raw = dict(raw)
        channel_raw["id"] = mid
        channel_raw["rx_path"] = receiver
        channels.append(_parse_channel(channel_raw, i, board))
        radios.append(RadioSpec(id=mid, port=port, channels=(mid,), token=str(raw.get("token") or ""), label=labels[i]))
    if not channels:
        raise ConfigError("all modems are switched off; switch at least one on")
    first = first_receiver(board)
    if first is not None and not any(ch.rx_path == first for ch in channels):
        # the other receivers are for a second channel: the first one keeps receiving while the other one
        # checks the channel and transmits
        raise ConfigError(f"modem '{channels[0].id}': {channels[0].rx_path} is for a second channel; switch on "
                          f"the channel of {first} first")
    _check_active_modems(len(radios))
    return tuple(channels), tuple(radios), used_ports, tuple(disabled)


def _own_regions(board: dict[str, Any]) -> Optional[list[str]]:
    """The regions a board profile names itself (``regions``), CUSTOM included when named; None when it names none."""
    own = board.get("regions")
    if not isinstance(own, (list, tuple)) or not own:
        return None
    return [regions.normalize_region(c) for c in own if regions.is_known_region(c)]


def board_regions(board: dict[str, Any]) -> list[str]:
    """The regions a board can serve: those it names itself (``regions``), else those within its frequency range;
    all without a range. CUSTOM is left out: see ``board_allows_custom``."""
    own = _own_regions(board)
    if own is not None:
        return [c for c in own if c != "CUSTOM"]
    rng = board.get("frequency_range_hz")
    if isinstance(rng, (list, tuple)) and len(rng) == 2:
        return regions.regions_for_range(int(rng[0]), int(rng[1]))
    return [c for c in regions.list_region_codes() if c != "CUSTOM"]


def board_allows_custom(board: dict[str, Any]) -> bool:
    """CUSTOM (own TX frequency limits) is allowed, unless the board names its regions without it."""
    own = _own_regions(board)
    return own is None or "CUSTOM" in own


def _region(data: dict[str, Any], board_id: str, board: dict[str, Any]) -> str:
    """The region; it must lie within the frequency range of the board, or be one the board names itself. CUSTOM is
    allowed, unless the board names its regions without it."""
    allowed = board_regions(board)
    default = board.get("default_region") or board.get("region") or (allowed[0] if allowed else regions.DEFAULT_REGION)
    raw = data.get("region") or default
    region = regions.normalize_region(raw)
    if not regions.is_known_region(region):
        raise ConfigError(f"unknown region '{raw}' (known: {', '.join(regions.list_region_codes())})")
    if _own_regions(board) is not None and region not in allowed and not (region == "CUSTOM" and board_allows_custom(board)):
        raise ConfigError(
            f"region {region} is not a region of board profile '{board_id}' ({board.get('name', board_id)}: "
            f"{', '.join(allowed)}); it needs other hardware (another board profile)"
        )
    if region != "CUSTOM" and region not in allowed:
        rng = board.get("frequency_range_hz") or [0, 0]
        raise ConfigError(
            f"region {region} is outside the frequency range of board profile '{board_id}' "
            f"({board.get('name', board_id)}, {int(rng[0]) / 1e6:g}-{int(rng[1]) / 1e6:g} MHz); "
            f"it needs other hardware (another board profile)"
        )
    return region


def _rx_watchdog_s(value: Any, default: float = 300.0) -> float:
    """0 (off) or at least 30 seconds. Another value does not stop oeHoe: the nearest one counts, with a note."""
    try:
        seconds = _float(value, "rx_watchdog_s")
    except ConfigError:
        _note(f"rx_watchdog_s is {_shown(value)}, not a number: oeHoe uses {default:g}")
        return default
    if seconds < 0:
        _note(f"rx_watchdog_s is {_shown(value)}: oeHoe uses 0 (off)")
        return 0.0
    if 0 < seconds < 30:
        _note(f"rx_watchdog_s is {_shown(value)}: oeHoe uses 30, the lowest it can be apart from 0 (off)")
        return 30.0
    return seconds


def _finish_config(data, board_id, board, backend_type, backend_options, channels, radios, used_ports,
                   disabled: tuple[tuple[str, int], ...] = ()) -> AddonConfig:
    receive_only = data.get("receive_only", False)
    if not isinstance(receive_only, bool):
        raise ConfigError(f"receive_only must be true or false, not {receive_only!r}")
    gps = data.get("gps", True)
    if not isinstance(gps, bool):
        raise ConfigError(f"gps must be true or false, not {gps!r}")
    if receive_only:
        channels = tuple(dataclasses.replace(ch, tx_enabled=False) for ch in channels)
    tx_raw = _section(data.get("tx"), "tx", "queue_size, ttl_s, max_retries, deadline_s")
    tx = TxSettings(
        queue_size=_soft(tx_raw.get("queue_size", 15), "tx.queue_size", 15),
        ttl_s=_soft(tx_raw.get("ttl_s", 60.0), "tx.ttl_s", 60.0),
        max_retries=_soft(tx_raw.get("max_retries", 2), "tx.max_retries", 2),
        deadline_s=_soft(tx_raw.get("deadline_s", 9.0), "tx.deadline_s", 9.0),
    )
    region = _region(data, board_id, board)
    if data.get("duty_cycle") is not None:
        # OpenHop keeps the duty cycle (Configuration, Duty Cycle), so it is not set in two places; an older key is ignored.
        log.warning("duty_cycle in the oeHoe configuration is no longer used: set the duty cycle in OpenHop "
                    "(Configuration, Duty Cycle)")
    api_raw = _section(data.get("api"), "api", "enabled, listen, port")
    api_listen = api_raw.get("listen", "127.0.0.1")
    if not isinstance(api_listen, str):
        _note(f"api.listen is {_shown(api_listen)}, not an address: oeHoe uses 127.0.0.1")
        api_listen = "127.0.0.1"
    api = ApiSettings(
        enabled=_switch(api_raw.get("enabled", True), "api.enabled"),
        listen=api_listen,
        port=_api_port(api_raw.get("port", 5065)),
        username=str(api_raw.get("username") or ""),
        password=str(api_raw.get("password") or ""),
    )
    if api.enabled and api.port in used_ports:
        raise ConfigError(f"api.port {api.port} is already used by radio '{used_ports[api.port]}'")
    openhop_raw = data.get("openhop") or {}
    if not isinstance(openhop_raw, dict):
        raise ConfigError("openhop must be a mapping")
    if openhop_raw.get("fabric") is not None and not isinstance(openhop_raw["fabric"], dict):
        openhop_raw = dict(openhop_raw, fabric=_section(openhop_raw["fabric"], "openhop.fabric", "such as tx_mode"))
    # The frame log is an extra: nothing in its settings may cost OpenHop its radio.
    frame_log_raw = _section(data.get("frame_log") or None, "frame_log", "enabled, path, max_mb")
    frame_log = FrameLogSettings(
        enabled=_off_unless_true(frame_log_raw.get("enabled", False), "frame_log.enabled", "the frame log stays off"),
        path=str(frame_log_raw.get("path") or DEFAULT_FRAME_LOG_PATH),
        max_mb=_soft(frame_log_raw.get("max_mb", 500), "frame_log.max_mb", 500),
        payload=_off_unless_true(frame_log_raw.get("payload", False), "frame_log.payload",
                                 "the bytes of the frames are not written"),
    )
    sensors_raw = _section(data.get("sensors"), "sensors", "enabled, poll_interval_s")
    sensors = SensorSettings(
        enabled=_switch(sensors_raw.get("enabled", True), "sensors.enabled"),
        poll_interval_s=_soft(sensors_raw.get("poll_interval_s", 30.0), "sensors.poll_interval_s", 30.0),
    )
    try:
        board_sensors = parse_sensor_specs(board.get("sensors"), f"board profile '{board_id}'")
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc
    if "delays" in openhop_raw:
        raise ConfigError(
            "openhop.delays is no longer used: the random delay before a repeat is "
            "OpenHop's own setting; remove openhop.delays and set it in OpenHop's web UI"
        )

    return AddonConfig(
        board_id=board_id,
        board=board,
        region=region,
        backend_type=backend_type,
        backend_options=backend_options,
        channels=channels,
        radios=tuple(radios),
        listen=_address(data.get("listen", "127.0.0.1"), "listen"),
        tx=tx,
        api=api,
        dedup_window_s=_soft(data.get("dedup_window_s", 0.5), "dedup_window_s", 0.5),
        rx_silence_warn_s=_soft(data.get("rx_silence_warn_s", 1800.0), "rx_silence_warn_s", 1800.0),
        rx_watchdog_s=_rx_watchdog_s(data.get("rx_watchdog_s", 300.0)),
        openhop=dict(openhop_raw),
        state_file=str(data.get("state_file", DEFAULT_STATE_PATH) or ""),
        sensors=sensors,
        board_sensors=board_sensors,
        disabled_modems=disabled,
        receive_only=receive_only,
        frame_log=frame_log,
        gps=gps,
    )


def load_config(path: Path | str = DEFAULT_CONFIG_PATH) -> AddonConfig:
    path = Path(path)
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"configuration {path} does not exist") from exc
    except yaml.YAMLError as exc:
        # Only the line, not the text, and no chained error: the file holds api.password and tokens.
        raise ConfigError(f"configuration {path} is not valid YAML{yaml_error_line(exc)}") from None
    if not isinstance(data, dict):  # also an empty file, [], false or 0: said as such, not as "board is missing"
        raise ConfigError(f"configuration {path} is {not_a_mapping(data)}")
    return parse_config(data)


def _air(radio: dict[str, Any]) -> tuple:
    """What makes two radios hear the same packets: frequency, bandwidth and spreading factor."""
    return radio["frequency"], radio["bandwidth"], radio["spreading_factor"]


def openhop_radios_block(cfg: AddonConfig, channels: Optional[list[ChannelSpec]] = None) -> dict[str, Any]:
    """The block for ``/etc/openhop_repeater/config.yaml``.

    One ``modem_tcp`` radio per virtual modem. OpenHop's LBT follows the CAD
    switch of the modem: before every packet OpenHop asks for a
    CAD (``CAD_REQUEST``), which the addon runs on the hardware, and OpenHop
    waits and asks again when the channel is busy. OpenHop owns the air settings: the ``radio``
    part here only fills a radio that OpenHop does not have yet
    (``openhop_config.merge_block``). ``channels`` gives the current settings
    (for example from the state file); default: the configuration.
    """
    by_id = {ch.id: ch for ch in (channels if channels is not None else cfg.channels)}
    host = cfg.listen if cfg.listen not in ("0.0.0.0", "") else "127.0.0.1"
    radios = []
    for radio in cfg.radios:
        channel = by_id[radio.primary_channel]
        params = channel.params
        # OpenHop shows no LBT switch for a modem_tcp radio, so the CAD switch of oeHoe sets it.
        modem_tcp: dict[str, Any] = {"host": host, "port": radio.port, "lbt_enabled": bool(channel.cad_enabled)}
        if radio.token:
            modem_tcp["token"] = radio.token
        radios.append(
            {
                "id": radio.id,
                "radio_type": "modem_tcp",
                "modem_tcp": modem_tcp,
                "radio": {
                    "frequency": params.frequency,
                    "bandwidth": params.bandwidth,
                    "spreading_factor": params.spreading_factor,
                    "coding_rate": params.coding_rate,
                    "tx_power": params.tx_power,
                    "preamble_length": params.preamble_length,
                    "sync_word": params.sync_word,
                },
            }
        )
    block: dict[str, Any] = {"radios": radios}

    # fabric: only fills what OpenHop does not have yet; fabric in the oeHoe
    # configuration (openhop.fabric) sets a value explicitly.
    openhop = cfg.openhop or {}
    fabric: dict[str, Any] = {}
    one_channel = len(radios) == 2 and len({_air(r["radio"]) for r in radios}) == 1
    if len(radios) == 2:
        # Two channels: OpenHop repeats from one radio to the other (bridge). Two receivers of one board on
        # the same channel: every packet goes out once, through the default radio; bridge would send a repeat
        # on both radios, so twice on the same channel. Here by the start values; for radios OpenHop already
        # has, openhop_config.merge_block decides it by their settings there.
        fabric["tx_mode"] = "default" if one_channel else "bridge"
    if radios:
        fabric["default_radio"] = radios[0]["id"]
    block["fabric"] = fabric
    block["fabric_overrides"] = dict(openhop.get("fabric") or {})
    # Modems that are switched off: their radio goes out of OpenHop.
    block["remove_radios"] = [{"id": mid, "modem_tcp": {"host": host, "port": port}} for mid, port in cfg.disabled_modems]
    # The random delay before a repeat (delays) is OpenHop's own: oeHoe
    # does not write it.
    block["sensors"] = openhop_sensor_definitions(cfg)
    block["sensor_former_names"] = openhop_sensor_former_names(cfg)
    # Where oeHoe's API is, also with the API off: only sensors there count as oeHoe's.
    block["sensor_endpoint"] = openhop_sensor_endpoint(cfg)
    # The GPS of the board as OpenHop's GPS source. OpenHop keeps its own choices for
    # the location (advertise, persist) and the clock (time sync).
    gps = board_gps_source(cfg.board)
    if gps is not None:
        if cfg.gps:
            block["gps"] = gps
        else:
            # Switched off: OpenHop stops using the GPS of the board, but a GPS the
            # user set up in OpenHop himself (another device) stays as it is.
            block["gps_release"] = gps["device"]
    return block


def board_gps_source(board: dict[str, Any]) -> Optional[dict[str, Any]]:
    """OpenHop's GPS source settings for the GPS of the board, or None when the board has none."""
    gps = board.get("gps") if isinstance(board.get("gps"), dict) else None
    if not gps or not gps.get("device"):
        return None
    return {"enabled": True, "source": "serial", "device": str(gps["device"]),
            "baud_rate": int(gps.get("baud_rate", 9600))}


def openhop_sensor_former_names(cfg: AddonConfig) -> dict[str, list[str]]:
    """Endpoint -> the names a sensor of the board had in OpenHop before its label changed (``former_labels``)."""
    if not cfg.api.enabled or not cfg.sensors.enabled:
        return {}
    return {f"/api/sensors/{spec.id}": [f"oeHoe {old}" for old in spec.former_labels]
            for spec in cfg.board_sensors if spec.former_labels}


SENSOR_POLL_INTERVAL_S = 60.0  # OpenHop's own default for an openhop_modem sensor


def openhop_sensor_endpoint(cfg: AddonConfig) -> dict[str, Any]:
    """Host and port at which OpenHop reaches oeHoe's API (127.0.0.1 when it listens on all addresses)."""
    host = cfg.api.listen if cfg.api.listen not in ("0.0.0.0", "", "::") else "127.0.0.1"
    return {"host": host, "port": cfg.api.port}


def openhop_sensor_definitions(cfg: AddonConfig) -> list[dict[str, Any]]:
    """OpenHop sensors of type ``openhop_modem`` for oeHoe.

    One for the status of oeHoe (``/api/stats``) and one per sensor of the
    board (``/api/sensors/<id>``). OpenHop shows each on its sensor page and
    puts voltage, current, power and temperature into MeshCore telemetry. None
    when the API is off.
    """
    if not cfg.api.enabled:
        return []
    api = openhop_sensor_endpoint(cfg)

    def definition(name: str, endpoint: str) -> dict[str, Any]:
        settings: dict[str, Any] = {
            "host": api["host"],
            "port": api["port"],
            "endpoint": endpoint,
            "poll_interval_seconds": SENSOR_POLL_INTERVAL_S,
            "timeout_seconds": 2.0,
        }
        if cfg.api.username or cfg.api.password:
            settings["username"] = cfg.api.username or "admin"
            settings["password"] = cfg.api.password
        return {"type": "openhop_modem", "name": name, "enabled": True, "settings": settings}

    out = [definition("oeHoe", "/api/stats")]
    if cfg.sensors.enabled:
        out += [definition(f"oeHoe {spec.label}", f"/api/sensors/{spec.id}") for spec in cfg.board_sensors]
    return out
