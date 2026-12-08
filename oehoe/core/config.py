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

import dataclasses
import logging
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


def board_receivers(board: dict[str, Any]) -> list[str]:
    """The receivers a board has: the SX1261 only when the profile does not say it is absent,
    radio B only when the profile says it can (``radio_b_lora.present: true``)."""
    side = board.get("sx1261") if isinstance(board.get("sx1261"), dict) else {}
    radio_b = board.get("radio_b_lora") if isinstance(board.get("radio_b_lora"), dict) else {}
    receivers = ["multisf", "lora_std"]
    if side.get("present", True):
        receivers.insert(0, "sx1261")
    if radio_b.get("present") is True:
        receivers.append("radio_b")
    return receivers


def board_slots(board: dict[str, Any]) -> list[dict[str, str]]:
    """Every channel of the board, in letter order: what the plugin page lists."""
    receivers = board_receivers(board)
    slots = [{"channel": letter, "receiver": receiver}
             for receiver in receivers for letter in RECEIVER_CHANNELS[receiver]]
    return sorted(slots, key=lambda s: s["channel"])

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


class ConfigError(ValueError):
    """Error in the configuration; the message says what is wrong."""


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
    # A receiver that can stop on its own (the SX1261) and got no frame at all for this long, not
    # even with a CRC error, is set up again with a CAD (0 = off). A transmission or a CAD on any
    # channel counts as set up again too. If it then stays silent, the wait doubles after each
    # attempt, up to an hour; a frame brings it back to this.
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
        except FileNotFoundError as exc:
            raise ConfigError(f"board profile '{board}' does not exist") from exc
    data = yaml.safe_load(text) or {}
    if not isinstance(data, dict):
        raise ConfigError(f"board profile '{board}' is not a mapping")
    return data


def _int(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise ConfigError(f"{name} must be a number")
    try:
        return int(value, 0) if isinstance(value, str) else int(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{name} must be a number, not {value!r}") from exc


def _float(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise ConfigError(f"{name} must be a number")
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{name} must be a number, not {value!r}") from exc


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
        energy_threshold = None if energy is None or energy is False else _int(energy, f"{where}: energy_threshold")
    else:
        lbt = raw.get("lbt", False)
        if isinstance(lbt, dict):
            enabled = bool(lbt.get("enabled", False))
            threshold = _int(lbt.get("threshold", -80), f"{where}: lbt.threshold")
        else:
            enabled = bool(lbt)
            threshold = _int(raw.get("lbt_threshold", -80), f"{where}: lbt_threshold")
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
    if raw.get("rssi_offset_db") is not None:
        rssi_offset = _float(raw.get("rssi_offset_db"), f"{where}: rssi_offset_db")
    else:
        rssi_offset = _float(board_offsets.get(rx_path, 0.0), f"board rssi_offsets_db.{rx_path}")
    rx_boost = raw.get("rx_boost")
    return ChannelSpec(
        id=cid,
        params=params,
        rx_path=rx_path,
        cad_enabled=bool(raw.get("cad", True)),
        energy_threshold_dbm=energy_threshold,
        tx_enabled=bool(raw.get("tx", True)),
        rx_boost=None if rx_boost is None else bool(rx_boost),
        rssi_offset_db=rssi_offset,
    )


def parse_config(data: dict[str, Any], *, board_loader=load_board) -> AddonConfig:
    """Turn a parsed YAML mapping into a validated AddonConfig."""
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
    backend_options = dict(backend_raw.get("options") or {})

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
        port = _int(raw.get("port"), f"radio '{rid}': port")
        if not 1 <= port <= 65535:
            raise ConfigError(f"radio '{rid}': port {port} is invalid")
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


def _channel_labels(modems_raw: Any) -> list[str]:
    """The channel letter of each modem: its own ``channel``, else the first free one of its receiver."""
    if not isinstance(modems_raw, list):
        return []
    labels = [""] * len(modems_raw)
    taken: set[str] = set()
    for i, raw in enumerate(modems_raw):
        if not isinstance(raw, dict) or raw.get("channel") in (None, ""):
            continue
        letter = str(raw.get("channel")).strip().upper()
        receiver = str(raw.get("receiver") or "").strip()
        allowed = RECEIVER_CHANNELS.get(receiver, ())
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
        free = [c for c in RECEIVER_CHANNELS.get(str(raw.get("receiver") or "").strip(), ()) if c not in taken]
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
    labels = _channel_labels(modems_raw)
    for i, raw in enumerate(modems_raw):
        if not isinstance(raw, dict):
            raise ConfigError(f"modems[{i}] must be a mapping")
        mid = str(raw.get("id") or "").strip()
        if not mid:
            raise ConfigError(f"modems[{i}] has no id")
        if mid in seen_ids:
            raise ConfigError(f"duplicate modem id '{mid}'")
        seen_ids.add(mid)
        port = _int(raw.get("port"), f"modem '{mid}': port")
        if not 1 <= port <= 65535:
            raise ConfigError(f"modem '{mid}': port {port} is invalid")
        if port in used_ports:
            raise ConfigError(f"modem '{mid}': port {port} is already used by '{used_ports[port]}'")
        used_ports[port] = mid
        receiver = str(raw.get("receiver") or "").strip()
        if receiver not in RECEIVERS:
            raise ConfigError(f"modem '{mid}': receiver must be one of {', '.join(RECEIVERS)}, not {receiver!r}")
        if raw.get("enabled", True) is False:
            disabled.append((mid, port))  # switched off: kept, not run
            continue
        channel_raw = dict(raw)
        channel_raw["id"] = mid
        channel_raw["rx_path"] = receiver
        channels.append(_parse_channel(channel_raw, i, board))
        radios.append(RadioSpec(id=mid, port=port, channels=(mid,), token=str(raw.get("token") or ""), label=labels[i]))
    if not channels:
        raise ConfigError("all modems are switched off; switch at least one on")
    _check_active_modems(len(radios))
    return tuple(channels), tuple(radios), used_ports, tuple(disabled)


def board_regions(board: dict[str, Any]) -> list[str]:
    """The regions a board can serve: those within its frequency range; all without a range."""
    rng = board.get("frequency_range_hz")
    if isinstance(rng, (list, tuple)) and len(rng) == 2:
        return regions.regions_for_range(int(rng[0]), int(rng[1]))
    return [c for c in regions.list_region_codes() if c != "CUSTOM"]


def _region(data: dict[str, Any], board_id: str, board: dict[str, Any]) -> str:
    """The region; it must lie within the frequency range of the board. CUSTOM is always allowed."""
    allowed = board_regions(board)
    default = board.get("default_region") or board.get("region") or (allowed[0] if allowed else regions.DEFAULT_REGION)
    raw = data.get("region") or default
    region = regions.normalize_region(raw)
    if not regions.is_known_region(region):
        raise ConfigError(f"unknown region '{raw}' (known: {', '.join(regions.list_region_codes())})")
    if region != "CUSTOM" and region not in allowed:
        rng = board.get("frequency_range_hz") or [0, 0]
        raise ConfigError(
            f"region {region} is outside the frequency range of board profile '{board_id}' "
            f"({board.get('name', board_id)}, {int(rng[0]) / 1e6:g}-{int(rng[1]) / 1e6:g} MHz); "
            f"it needs other hardware (another board profile)"
        )
    return region


def _rx_watchdog_s(value: Any) -> float:
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        raise ConfigError(f"rx_watchdog_s must be a number of seconds, not {value!r}") from None
    if seconds != 0 and seconds < 30:
        raise ConfigError("rx_watchdog_s must be 0 (off) or at least 30 seconds")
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
    tx_raw = data.get("tx") or {}
    tx = TxSettings(
        queue_size=_int(tx_raw.get("queue_size", 15), "tx.queue_size"),
        ttl_s=float(tx_raw.get("ttl_s", 60.0)),
        max_retries=_int(tx_raw.get("max_retries", 2), "tx.max_retries"),
        deadline_s=float(tx_raw.get("deadline_s", 9.0)),
    )
    if tx.queue_size < 1:
        raise ConfigError(f"tx.queue_size must be at least 1, not {tx.queue_size}")
    region = _region(data, board_id, board)
    if data.get("duty_cycle") is not None:
        # OpenHop keeps the duty cycle (Configuration, Duty Cycle), so it is not set in two places; an older key is ignored.
        log.warning("duty_cycle in the oeHoe configuration is no longer used: set the duty cycle in OpenHop "
                    "(Configuration, Duty Cycle)")
    api_raw = data.get("api") or {}
    api = ApiSettings(
        enabled=bool(api_raw.get("enabled", True)),
        listen=str(api_raw.get("listen", "127.0.0.1")),
        port=_int(api_raw.get("port", 5065), "api.port"),
        username=str(api_raw.get("username") or ""),
        password=str(api_raw.get("password") or ""),
    )
    if api.enabled and api.port in used_ports:
        raise ConfigError(f"api.port {api.port} is already used by radio '{used_ports[api.port]}'")
    openhop_raw = data.get("openhop") or {}
    if not isinstance(openhop_raw, dict):
        raise ConfigError("openhop must be a mapping")
    frame_log_raw = data.get("frame_log") or {}
    if not isinstance(frame_log_raw, dict):
        raise ConfigError("frame_log must be a mapping with enabled, path and max_mb")
    if not isinstance(frame_log_raw.get("enabled", False), bool):
        raise ConfigError("frame_log.enabled must be true or false")
    frame_log = FrameLogSettings(
        enabled=frame_log_raw.get("enabled", False),
        path=str(frame_log_raw.get("path") or DEFAULT_FRAME_LOG_PATH),
        max_mb=_int(frame_log_raw.get("max_mb", 500), "frame_log.max_mb"),
    )
    if frame_log.max_mb < 1:
        raise ConfigError("frame_log.max_mb must be at least 1")
    sensors_raw = data.get("sensors") or {}
    if not isinstance(sensors_raw, dict):
        raise ConfigError("sensors must be a mapping (enabled, poll_interval_s)")
    sensors = SensorSettings(
        enabled=bool(sensors_raw.get("enabled", True)),
        poll_interval_s=_float(sensors_raw.get("poll_interval_s", 30.0), "sensors.poll_interval_s"),
    )
    if sensors.poll_interval_s < 1.0:
        raise ConfigError("sensors.poll_interval_s must be at least 1 s")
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
        listen=str(data.get("listen", "127.0.0.1")),
        tx=tx,
        api=api,
        dedup_window_s=float(data.get("dedup_window_s", 0.5)),
        rx_silence_warn_s=float(data.get("rx_silence_warn_s", 1800.0)),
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
    if len(radios) == 2:
        fabric["tx_mode"] = "bridge"
    if radios:
        fabric["default_radio"] = radios[0]["id"]
    block["fabric"] = fabric
    block["fabric_overrides"] = dict(openhop.get("fabric") or {})
    # Modems that are switched off: their radio goes out of OpenHop.
    block["remove_radios"] = [{"id": mid, "modem_tcp": {"host": host, "port": port}} for mid, port in cfg.disabled_modems]
    # The random delay before a repeat (delays) is OpenHop's own: oeHoe
    # does not write it.
    block["sensors"] = openhop_sensor_definitions(cfg)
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
