# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Write and restore the ``radios:`` block in the OpenHop configuration.

The addon does not touch any OpenHop code. It only writes the radio part of
``/etc/openhop_repeater/config.yaml`` (``MANAGED_KEYS``) and its own sensor
definitions under ``sensors``, after making a backup. The random delay
before a repeat (``delays``) is OpenHop's own. OpenHop writes that file with ``yaml.safe_dump`` too
(``repeater/config.py``, ``save_config``); the addon does the same. On an
update OpenHop keeps the user's settings.
"""

from __future__ import annotations

import copy
import datetime as _dt
import json
import logging
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any, Optional

import yaml

from .config import not_a_mapping, yaml_error_line

log = logging.getLogger(__name__)

DEFAULT_OPENHOP_CONFIG = Path("/etc/openhop_repeater/config.yaml")
DEFAULT_BACKUP_DIR = Path("/var/backups/oehoe")
# Per TCP port the name oeHoe last gave its radio in OpenHop (in the backup directory): tells a new
# name in oeHoe (the radio in OpenHop is renamed) from a new name given in OpenHop (that one stays).
RADIO_NAMES_FILE = "radio_names.json"
# Where oeHoe's sensors in OpenHop point (host and port of oeHoe's API), as oeHoe last wrote
# them (in the backup directory): so a sensor that still points at an older port or address
# of oeHoe is found again, and sensors of others never count as oeHoe's.
SENSOR_ENDPOINTS_FILE = "sensor_endpoints.json"
# Per TCP port the OpenHop radio of a modem that is switched off in oeHoe (in the backup directory): the entry as
# OpenHop had it (air settings, name; without the token), its place among the radios and the name oeHoe last gave
# it. Switched on again, the modem gets that radio back in OpenHop instead of a new one with the start values.
SWITCHED_OFF_FILE = "switched_off_radios.json"
# Why OpenHop's way of sending with two radios (``fabric.tx_mode``) is what it is (in the backup directory):
# whether oeHoe chose ``default`` there because both radios were on one channel. Only then does the mode
# become ``bridge`` when the channels part; a mode the user chose stays.
FABRIC_FILE = "fabric.json"
# The backup that holds OpenHop's configuration from before oeHoe (in the backup directory): the one made when
# oeHoe wrote into a configuration without a radio of its own. Without this record: the oldest backup.
ORIGINAL_FILE = "original.json"
# oeHoe's own API port when nothing else is known (restoring without a record).
DEFAULT_API_ENDPOINT = ("127.0.0.1", 5065)

# radio_type and modem_tcp at the top level point the legacy single-radio paths
# of OpenHop at the first virtual modem as well, so nothing tries to open an
# SX1262 on the SPI bus that the concentrator uses.
# The top-level radio block holds the air settings of OpenHop's default radio
# (_follow_default_radio): OpenHop sends that whole block to its default radio at
# every change of that radio, and 1.1.4 counts airtime with it.
MANAGED_KEYS = ("radios", "fabric", "radio_type", "modem_tcp", "radio")
# The air settings of a radio in OpenHop.
AIR_KEYS = ("frequency", "bandwidth", "spreading_factor", "coding_rate", "tx_power", "preamble_length", "sync_word")
# Of OpenHop's gps section the addon only sets the source; the rest (location, clock)
# stays the user's choice, also when the radio settings are restored.
GPS_KEYS = ("enabled", "source", "device", "baud_rate")


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _local_host(host: Any) -> bool:
    return str(host or "") in ("127.0.0.1", "localhost", "::1", "")


def _find_radio(entries: list[Any], want: dict[str, Any]) -> Optional[int]:
    """The OpenHop radio for this modem: the same id, else the same port on this machine."""
    for i, entry in enumerate(entries):
        if isinstance(entry, dict) and str(entry.get("id")) == str(want["id"]):
            return i
    port = want["modem_tcp"]["port"]
    host = want["modem_tcp"]["host"]
    for i, entry in enumerate(entries):
        if not isinstance(entry, dict) or entry.get("radio_type") != "modem_tcp":
            continue
        mt = entry.get("modem_tcp") if isinstance(entry.get("modem_tcp"), dict) else {}
        same_host = str(mt.get("host")) == str(host) or (_local_host(mt.get("host")) and _local_host(host))
        if mt.get("port") == port and same_host:
            return i
    return None


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def air_text(radio: dict[str, Any]) -> str:
    """The air settings of a radio in a line for the log: "869.618 MHz, 62.5 kHz, SF8, CR 4/8, 14 dBm"."""
    parts = []
    if _number(radio.get("frequency")):
        parts.append(f"{radio['frequency'] / 1e6:.3f} MHz")
    if _number(radio.get("bandwidth")):
        parts.append(f"{radio['bandwidth'] / 1e3:g} kHz")
    if _number(radio.get("spreading_factor")):
        parts.append(f"SF{radio['spreading_factor']:g}")
    if _number(radio.get("coding_rate")):
        parts.append(f"CR 4/{radio['coding_rate']:g}")
    if _number(radio.get("tx_power")):
        parts.append(f"{radio['tx_power']:g} dBm")
    return ", ".join(parts)


def _heir(openhop: dict[str, Any], block: dict[str, Any]) -> Optional[str]:
    """The modem that starts with the air settings OpenHop had for its one radio, when OpenHop has no list of
    radios yet: the modem at the port of OpenHop's own TCP modem (the choice in its setup wizard), else the first.

    The user chose those settings in OpenHop (a radio preset is mandatory in its wizard), and OpenHop owns the air
    settings: with oeHoe's start values instead, the node would be on another channel than its network, without a
    word. None with a list of radios (the top-level block is then that of OpenHop's default radio), or when the
    block there holds no air setting.
    """
    if isinstance(openhop.get("radios"), list) and openhop["radios"]:
        return None
    radios = block.get("radios") or []
    if not radios or not any(_number(_mapping(openhop.get("radio")).get(k)) for k in AIR_KEYS):
        return None
    if openhop.get("radio_type") == "modem_tcp":
        port = _mapping(openhop.get("modem_tcp")).get("port")
        for want in radios:
            if want["modem_tcp"]["port"] == port:
                return str(want["id"])
    return str(radios[0]["id"])


def _both_ours(entries: list[Any], ours: set[str]) -> bool:
    return len(entries) == 2 and all(isinstance(e, dict) and str(e.get("id")) in ours for e in entries)


def _same_channel(entries: list[Any], ours: set[str], top: dict[str, Any]) -> bool:
    """Whether OpenHop has exactly two radios, both oeHoe's, that hear the same packets: the same frequency,
    bandwidth and spreading factor. A radio counts with the values it has in OpenHop, also those it takes from
    the top-level block (``top``); the start values in oeHoe's own configuration say nothing about that."""
    if not _both_ours(entries, ours):
        return False
    found = []
    for entry in entries:
        radio = {**top, **_mapping(entry.get("radio"))}
        try:
            found.append(tuple(float(radio[k]) for k in ("frequency", "bandwidth", "spreading_factor")))
        except (KeyError, TypeError, ValueError):
            return False
    return found[0] == found[1]


def points_at_oehoe(config: dict[str, Any], block: dict[str, Any]) -> bool:
    """Whether a configuration of OpenHop (the backup from before oeHoe) has one of oeHoe's own TCP modems as a
    radio: what the setup wizard leaves with the openHop TCP modem at this machine. Put back, OpenHop waits for a
    modem that is gone once oeHoe is removed."""
    modems = [r["modem_tcp"] for r in list(block.get("radios") or []) + list(block.get("remove_radios") or [])]

    def ours(radio_type: Any, modem_tcp: Any) -> bool:
        mt = _mapping(modem_tcp)
        return radio_type == "modem_tcp" and any(
            mt.get("port") == m["port"] and (str(mt.get("host")) == str(m["host"])
                                             or (_local_host(mt.get("host")) and _local_host(m["host"])))
            for m in modems)

    radios = config.get("radios")
    if isinstance(radios, list) and radios:
        return any(isinstance(e, dict) and ours(e.get("radio_type", config.get("radio_type")),
                                                e.get("modem_tcp", config.get("modem_tcp"))) for e in radios)
    return ours(config.get("radio_type"), config.get("modem_tcp"))


def backup_points_at_oehoe(backup_file: Path, block: dict[str, Any]) -> bool:
    """``points_at_oehoe`` for a backup file; False for one that cannot be read (the restore itself says why)."""
    try:
        return points_at_oehoe(_load_mapping(backup_file, "the backup"), block)
    except (OSError, ValueError):
        return False


def _switched_off_entry(switched_off: Optional[dict[str, Any]], want: dict[str, Any],
                        entries: list[Any]) -> Optional[tuple[dict[str, Any], int, Optional[str], Optional[str]]]:
    """The radio this modem had in OpenHop before it was switched off, its place, the name oeHoe gave it then
    and the radio that became the default in its place (None if it was not the default).

    Only for the same modem at the same port, and only with its air settings. Its OpenHop name goes back too,
    unless another radio has that name now.
    """
    record = (switched_off or {}).get(str(want["modem_tcp"]["port"]))
    if not isinstance(record, dict) or str(record.get("modem")) != str(want["id"]):
        return None
    entry = record.get("entry")
    if not isinstance(entry, dict) or not isinstance(entry.get("radio"), dict) or not entry["radio"]:
        return None
    entry = copy.deepcopy(entry)
    if any(isinstance(e, dict) and str(e.get("id")) == str(entry.get("id")) for e in entries):
        entry["id"] = want["id"]
    place, name, default = record.get("place"), record.get("written"), record.get("default")
    return (entry, place if isinstance(place, int) and place >= 0 else len(entries),
            None if name is None else str(name), None if default is None else str(default))


def switched_off_radios(current: dict[str, Any], merged: dict[str, Any], block: dict[str, Any],
                        before: Optional[dict[str, Any]] = None,
                        written: Optional[dict[str, str]] = None) -> dict[str, Any]:
    """The record of the switched-off modems once ``block`` turned ``current`` into ``merged`` (``SWITCHED_OFF_FILE``).

    Per port of each modem in ``remove_radios``: its radio from ``current`` while it is still there (and, if it
    was the default radio, the one that took over in ``merged``), else what ``before`` (the record so far) holds
    for that modem. A modem that is switched on again or taken out of oeHoe drops out. ``written`` is the name
    oeHoe last gave each port (``read_radio_names``).
    """
    entries = list(current.get("radios")) if isinstance(current.get("radios"), list) else []
    fabric_now = current.get("fabric") if isinstance(current.get("fabric"), dict) else {}
    fabric_after = merged.get("fabric") if isinstance(merged.get("fabric"), dict) else {}
    record: dict[str, Any] = {}
    for gone in block.get("remove_radios") or []:
        port = str(gone["modem_tcp"]["port"])
        idx = _find_radio(entries, gone)
        if idx is not None and isinstance(entries[idx], dict):
            entry = copy.deepcopy(entries[idx])
            if isinstance(entry.get("modem_tcp"), dict):
                entry["modem_tcp"] = {k: v for k, v in entry["modem_tcp"].items() if k != "token"}
            if _mapping(entry.get("radio")):
                # Also what it took from the top level (OpenHop's editor leaves out the sync word): that follows
                # another radio from now on.
                top = _mapping(current.get("radio"))
                entry["radio"] = {**{k: top[k] for k in AIR_KEYS if k in top}, **entry["radio"]}
            item = {"modem": str(gone["id"]), "place": idx, "written": (written or {}).get(port), "entry": entry}
            successor = fabric_after.get("default_radio")
            if str(fabric_now.get("default_radio")) == str(entry.get("id")) and successor is not None \
                    and str(successor) != str(entry.get("id")):
                item["default"] = str(successor)
            record[port] = item
        elif isinstance((before or {}).get(port), dict) and str(before[port].get("modem")) == str(gone["id"]):
            record[port] = before[port]
    return record


def _default_radio(fabric: Any, entries: Any) -> Optional[str]:
    """The radio OpenHop takes as its default: the one ``fabric`` names, else the first of the list."""
    named = (fabric.get("default_radio") or fabric.get("default_radio_id")) if isinstance(fabric, dict) else None
    if not named and isinstance(entries, list) and entries and isinstance(entries[0], dict):
        named = entries[0].get("id") or entries[0].get("radio_id")
    return str(named) if named else None


def _follow_default_radio(merged: dict[str, Any], entries: list[Any], default_id: Optional[str]) -> None:
    """Give the top-level ``radio`` block the air settings of OpenHop's default radio.

    OpenHop keeps the two in step when a setting of its default radio is changed on its web page, and then sends the
    whole block to that radio. So with the values of another radio in it (the default radio was switched off, or a new
    one came first), a new TX power would also move the default radio to the frequency and spreading factor of the
    other one.
    """
    for entry in entries:
        if isinstance(entry, dict) and str(entry.get("id") or entry.get("radio_id")) == default_id:
            if isinstance(entry.get("radio"), dict) and entry["radio"]:  # else it takes the block as it is
                merged["radio"] = {**_mapping(merged.get("radio")), **copy.deepcopy(entry["radio"])}
            return


def _keep_inherited(openhop: dict[str, Any], merged: dict[str, Any], entries: list[Any], ours: set[str]) -> None:
    """Let every radio work with the values it had, also those it takes from the top level.

    OpenHop fills what a radio lacks from the same section at the top level (1.1.5 and newer key by key, 1.1.4 only a
    section that is missing altogether), and oeHoe changes those sections. A radio that would get another value that
    way (someone else's, or one of oeHoe's that OpenHop's editor saved without a key) gets the value it had as its own.
    """
    # OpenHop's configuration has all air settings except the sync word: without one OpenHop takes MeshCore's.
    air, new_air = {"sync_word": 0x12, **_mapping(openhop.get("radio"))}, _mapping(merged.get("radio"))
    tcp, new_tcp = _mapping(openhop.get("modem_tcp")), _mapping(merged.get("modem_tcp"))
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if openhop.get("radio_type") and openhop["radio_type"] != merged.get("radio_type"):
            entry.setdefault("radio_type", openhop["radio_type"])
        own = entry.get("radio", {})
        if isinstance(own, dict) and any(new_air.get(k, v) != v for k, v in air.items() if k not in own):
            entry["radio"] = {**copy.deepcopy(air), **own}
        own = entry.get("modem_tcp", {})
        if entry.get("radio_type", merged.get("radio_type")) != "modem_tcp" or not isinstance(own, dict):
            continue
        # Without a value anywhere OpenHop sends no token and has LBT on. A radio of oeHoe without the LBT key always
        # has it on, whatever the top level said until now; and without a token of its own oeHoe accepts any.
        had = {"lbt_enabled": True} if str(entry.get("id")) in ours else {"token": "", "lbt_enabled": True, **tcp}
        lost = {k: had[k] for k, v in new_tcp.items() if k in had and k not in own and had[k] != v}
        if lost:
            entry["modem_tcp"] = {**own, **lost}


FAN_OUT_KEYS = ("repeat_on_ingress", "origin_tx", "local_tx_mode")

# Sensors of oeHoe in OpenHop: type openhop_modem, reading oeHoe's /api/stats or
# /api/sensors/<id> at the host and port of oeHoe's API (now or as oeHoe last wrote
# them). Other sensors, also an openhop_modem sensor of another service on this
# machine, are left alone.
_LOOPBACK = ("127.0.0.1", "localhost", "::1")

Endpoint = tuple[str, int]


def _sensor_endpoint(definition: dict[str, Any]) -> str:
    settings = definition.get("settings") if isinstance(definition.get("settings"), dict) else {}
    return str(settings.get("endpoint") or "/api/stats")


def endpoint_key(host: Any, port: Any) -> Optional[Endpoint]:
    """Host and port in one form (the loopback names as 127.0.0.1); None without a valid port."""
    try:
        number = int(port)
    except (TypeError, ValueError):
        return None
    if isinstance(port, bool) or not 0 < number < 65536:
        return None
    name = str(host or "").strip().lower()
    return ("127.0.0.1" if name in _LOOPBACK else name), number


def is_oehoe_sensor(definition: Any, endpoints: set[Endpoint]) -> bool:
    """Whether a sensor definition is oeHoe's: ``endpoints`` are the hosts and ports of oeHoe's API."""
    if not isinstance(definition, dict) or str(definition.get("type", "")).strip().lower() != "openhop_modem":
        return False
    settings = definition.get("settings") if isinstance(definition.get("settings"), dict) else {}
    if endpoint_key(settings.get("host"), settings.get("port")) not in endpoints:
        return False
    endpoint = _sensor_endpoint(definition)
    return endpoint == "/api/stats" or endpoint.startswith("/api/sensors/")


def block_sensor_endpoints(block: dict[str, Any]) -> set[Endpoint]:
    """The host and port of oeHoe's API in a block: ``sensor_endpoint`` and the wanted sensors."""
    found = []
    if isinstance(block.get("sensor_endpoint"), dict):
        found.append(endpoint_key(block["sensor_endpoint"].get("host"), block["sensor_endpoint"].get("port")))
    for want in block.get("sensors") or []:
        settings = want.get("settings") if isinstance(want, dict) and isinstance(want.get("settings"), dict) else {}
        found.append(endpoint_key(settings.get("host"), settings.get("port")))
    return {e for e in found if e is not None}


def _merge_sensors(merged: dict[str, Any], wanted: list[dict[str, Any]], endpoints: set[Endpoint],
                   former: Optional[dict[str, list[str]]] = None) -> None:
    """Put oeHoe's sensor definitions into OpenHop's ``sensors`` section.

    A definition of oeHoe is found again by its endpoint, among the sensors
    that point at oeHoe's API (``endpoints``: its host and port now and as
    oeHoe last wrote them). How to reach oeHoe (host, port, endpoint, login)
    comes from oeHoe; the name, on/off and poll interval chosen in OpenHop stay
    (a name that is still the default follows it). Definitions of oeHoe that
    are no longer wanted go, and so does a second one for the same endpoint;
    other sensors stay. Without a ``sensors`` section one is made and switched
    on; a section that is switched off stays off.
    """
    section = merged.get("sensors")
    if not isinstance(section, dict):
        if not wanted:
            return
        section = {"enabled": True, "definitions": []}
    else:
        section = dict(section)
    current = section.get("definitions")
    definitions = list(current) if isinstance(current, list) else []
    wanted_endpoints = {_sensor_endpoint(w) for w in wanted}
    kept: list[Any] = []
    seen: set[str] = set()
    for d in definitions:
        if is_oehoe_sensor(d, endpoints):
            endpoint = _sensor_endpoint(d)
            if endpoint not in wanted_endpoints or endpoint in seen:
                continue  # no longer wanted, or a second one for the same endpoint
            seen.add(endpoint)
        kept.append(d)
    definitions = kept
    for want in wanted:
        endpoint = _sensor_endpoint(want)
        idx = next((i for i, d in enumerate(definitions)
                    if is_oehoe_sensor(d, endpoints) and _sensor_endpoint(d) == endpoint), None)
        if idx is None:
            definitions.append(copy.deepcopy(want))
            continue
        entry = dict(definitions[idx])
        settings = dict(entry.get("settings") or {})
        for key in ("host", "port", "endpoint"):
            settings[key] = want["settings"][key]
        for key in ("username", "password"):
            if key in want["settings"]:
                settings[key] = want["settings"][key]
            else:
                settings.pop(key, None)
        for key, value in want["settings"].items():
            settings.setdefault(key, value)
        entry["type"] = "openhop_modem"
        entry["settings"] = settings
        defaults = ("", str(want["name"]).replace("oeHoe", "oehoe", 1), *(former or {}).get(endpoint, ()))
        if entry.get("name") is None or entry.get("name") in defaults:
            # the default name, also an earlier one: from before the spelling oeHoe, or an earlier label of the
            # board profile (former_labels). A name given in OpenHop stays.
            entry["name"] = want["name"]
        entry.setdefault("enabled", True)
        definitions[idx] = entry
    section["definitions"] = definitions
    merged["sensors"] = section


def remove_oehoe_sensors(config: dict[str, Any], endpoints: set[Endpoint]) -> None:
    """Take oeHoe's sensor definitions (those at ``endpoints``) out of an OpenHop configuration."""
    section = config.get("sensors")
    if isinstance(section, dict) and isinstance(section.get("definitions"), list):
        section["definitions"] = [d for d in section["definitions"] if not is_oehoe_sensor(d, endpoints)]


def _fan_out(fabric: dict[str, Any], radio_count: int, overrides: dict[str, Any], one_channel: bool = False) -> None:
    """Fan-out of OpenHop (1.1.5 and newer): send a repeat on both radios.

    OpenHop defines it only for exactly two radios with ``tx_mode: bridge``
    (``repeat_on_ingress``: also on the radio it came in on; ``origin_tx: all``:
    own packets on both radios) and refuses to start with these keys in any
    other layout. So oeHoe fills them in for two radios in bridge mode, and
    takes them out again when the number of radios is not two. OpenHop 1.1.4
    ignores the keys: there bridge only sends on the other radio.

    With both radios on one channel a fan-out sends the same packet twice on that channel, so the keys
    go out (unless the oeHoe configuration sets them); OpenHop refuses ``repeat_on_ingress`` without
    bridge anyway.
    """
    if one_channel:
        for key in FAN_OUT_KEYS:
            value = fabric.get(key)
            if key in overrides:
                continue
            if (key == "repeat_on_ingress" and value) or (key != "repeat_on_ingress" and str(value).lower() == "all"):
                fabric.pop(key)
        return
    if radio_count == 2 and str(fabric.get("tx_mode", "")).strip().lower() == "bridge":
        fabric.setdefault("repeat_on_ingress", True)
        if "local_tx_mode" not in fabric:
            fabric.setdefault("origin_tx", "all")
    elif radio_count != 2:
        for key in FAN_OUT_KEYS:
            value = fabric.get(key)
            if key in overrides:
                continue
            if (key == "repeat_on_ingress" and value) or (key != "repeat_on_ingress" and str(value).lower() == "all"):
                fabric.pop(key)


def merge_block(openhop: dict[str, Any], block: dict[str, Any],
                written: Optional[dict[str, str]] = None,
                sensor_endpoints: Optional[set[Endpoint]] = None,
                switched_off: Optional[dict[str, Any]] = None,
                default_by_oehoe: bool = False,
                info: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """Return a new OpenHop configuration with the addon's block merged in.

    OpenHop owns the air settings of each radio: for a radio that
    OpenHop already has, the addon only sets how to reach the modem
    (``radio_type``, ``modem_tcp``: host, port, token, LBT on) and keeps the
    ``radio`` part. A new modem gets a radio with the start values; in a
    configuration without a list of radios, one of them starts with what
    OpenHop had for its one radio instead (``_heir``). Radios
    of others stay as they are. ``fabric`` only gets what is missing, plus
    what the oeHoe configuration sets explicitly. The top-level ``radio``
    block follows OpenHop's default radio when that is one of oeHoe's, or
    when the default changes here (``_follow_default_radio``).

    Two radios of oeHoe on one channel (``_same_channel``) send once, through the default radio: a ``bridge``
    becomes ``default`` and the fan-out goes. ``default_by_oehoe`` says that oeHoe chose that mode so before;
    only then does it become ``bridge`` again when the channels part. Another mode, or ``default`` chosen by
    the user for two channels, stays.

    ``info``, when given, gets ``notes`` (lines for the log: what a new radio started with) and ``fabric``
    (``tx_mode``, ``one_channel``, ``by_oehoe`` for the next call's ``default_by_oehoe``, and ``fixed`` when the
    block's ``fabric_overrides`` chose the mode).

    The name: a radio found by its port under another name gets the modem's name from oeHoe (the
    page of oeHoe sets the name in OpenHop), unless only OpenHop renamed it: ``written`` (port ->
    name oeHoe last wrote) still holds the modem's name then. ``fabric.default_radio`` follows.

    A modem that is switched off loses its radio in OpenHop (``remove_radios``). Switched on again, it gets
    back the radio it had there, from ``switched_off`` (``switched_off_radios``): air settings, name and
    place, as if it had stayed.

    The sensors: only those at oeHoe's API count as oeHoe's, at the host and port in the
    block and at ``sensor_endpoints`` (where oeHoe last pointed them). A name given in OpenHop
    stays; a default name follows the label, also an earlier one (``sensor_former_names``).
    """
    merged = copy.deepcopy(openhop)
    renamed: dict[str, str] = {}
    notes: list[str] = []
    heir = _heir(openhop, block)
    entries = list(merged.get("radios")) if isinstance(merged.get("radios"), list) else []
    for gone in block.get("remove_radios") or []:  # modems that are switched off
        idx = _find_radio(entries, gone)
        if idx is not None:
            entries.pop(idx)
    first: Optional[dict[str, Any]] = None
    ours: set[str] = set()  # the radios of oeHoe, as OpenHop names them
    defaults_back: dict[str, str] = {}  # the default radio that took over -> the radio switched on again
    for want in block["radios"]:
        idx = _find_radio(entries, want)
        name_then: Optional[str] = None
        default_then: Optional[str] = None
        if idx is None:
            back = _switched_off_entry(switched_off, want, entries)
            if back is not None:  # switched on again: its radio of before, where it stood
                entry, place, name_then, default_then = back
                idx = min(place, len(entries))
                entries.insert(idx, entry)
        if idx is None:
            entry = copy.deepcopy(want)
            if str(want["id"]) == heir:
                had = {k: v for k, v in _mapping(openhop.get("radio")).items() if k in AIR_KEYS and _number(v)}
                entry["radio"] = {**entry["radio"], **copy.deepcopy(had)}
                notes.append(f"radio '{want['id']}' is new in OpenHop and starts with the radio settings OpenHop had: "
                             f"{air_text(entry['radio'])}")
            else:
                notes.append(f"radio '{want['id']}' is new in OpenHop and starts with oeHoe's start values: "
                             f"{air_text(entry['radio'])}; set its frequency and the rest in OpenHop")
            entries.append(entry)
        else:
            entry = dict(entries[idx])
            old_id = str(entry.get("id"))
            if old_id != str(want["id"]):
                last = (written or {}).get(str(want["modem_tcp"]["port"]), name_then)
                if last is None or str(last) != str(want["id"]):  # renamed in oeHoe (or no record yet)
                    entry["id"] = want["id"]
                    renamed[old_id] = str(want["id"])
            entry["radio_type"] = "modem_tcp"
            modem_tcp = dict(entry.get("modem_tcp")) if isinstance(entry.get("modem_tcp"), dict) else {}
            modem_tcp.update({k: v for k, v in want["modem_tcp"].items() if k != "lbt_enabled"})
            # LBT follows the CAD switch of oeHoe. On is OpenHop's default, and OpenHop's own
            # radio editor drops the key when it saves; so only 'off' is written, and an 'off'
            # that no longer applies is taken out. A missing key is not a change (no restart).
            if want["modem_tcp"].get("lbt_enabled", True):
                if modem_tcp.get("lbt_enabled") is False:
                    modem_tcp.pop("lbt_enabled")
            else:
                modem_tcp["lbt_enabled"] = False
            if "token" not in want["modem_tcp"]:
                modem_tcp.pop("token", None)
            entry["modem_tcp"] = modem_tcp
            if not isinstance(entry.get("radio"), dict) or not entry["radio"]:
                entry["radio"] = copy.deepcopy(want["radio"])
            entries[idx] = entry
        if first is None:
            first = entry
        ours.add(str(entry.get("id")))
        if default_then is not None:
            defaults_back[default_then] = str(entry.get("id"))
    merged["radios"] = entries
    if first is not None:
        # Legacy single-radio paths point at the first modem as well.
        merged["radio_type"] = "modem_tcp"
        legacy = dict(first["modem_tcp"])
        old_legacy = merged.get("modem_tcp") if isinstance(merged.get("modem_tcp"), dict) else {}
        if "lbt_enabled" not in legacy and old_legacy.get("lbt_enabled") is True:
            legacy["lbt_enabled"] = True  # on either way (OpenHop's default): no change, no restart
        merged["modem_tcp"] = legacy
    default_before = _default_radio(openhop.get("fabric"), openhop.get("radios"))
    default_before = renamed.get(str(default_before), default_before)
    fabric = dict(merged["fabric"]) if isinstance(merged.get("fabric"), dict) else {}
    for key in ("default_radio", "default_radio_id"):  # a renamed radio stays the default
        if str(fabric.get(key)) in renamed:
            fabric[key] = renamed[str(fabric[key])]
    # Switched on again: the default radio once more, unless another one was chosen since.
    if str(fabric.get("default_radio")) in defaults_back:
        fabric["default_radio"] = defaults_back[str(fabric["default_radio"])]
    one_channel = _same_channel(entries, ours, _mapping(openhop.get("radio")))
    wanted_fabric = dict(block.get("fabric") or {})
    if "tx_mode" in wanted_fabric and _both_ours(entries, ours):
        # As OpenHop has the two radios now, not as oeHoe's start values have them.
        wanted_fabric["tx_mode"] = "default" if one_channel else "bridge"
    had_mode = "tx_mode" in fabric
    for key, value in wanted_fabric.items():
        fabric.setdefault(key, value)
    overrides = block.get("fabric_overrides") or {}
    by_oehoe = False
    if "tx_mode" not in overrides:
        mode = str(fabric.get("tx_mode", "")).strip().lower()
        if one_channel and mode == "bridge":
            # Both radios on one channel: bridge would send every repeat twice on that channel. Only the oeHoe
            # configuration can still choose it (openhop.fabric).
            fabric["tx_mode"] = "default"
            by_oehoe = True
        elif one_channel and mode == "default":
            by_oehoe = default_by_oehoe or not had_mode
        elif mode == "default" and default_by_oehoe:
            if _both_ours(entries, ours):
                # The channels parted: the default mode was oeHoe's, for one channel. Two channels get a bridge.
                fabric["tx_mode"] = "bridge"
                notes.append("OpenHop's two radios are on different channels now: it repeats between them (bridge) "
                             "instead of sending on one of them only")
            else:
                # OpenHop has no two radios of oeHoe for now (a channel is switched off, or there is a third radio):
                # the mode is still oeHoe's choice, so that two channels get their bridge when they are back.
                by_oehoe = True
    fabric.update(overrides)
    ids = [str(e.get("id")) for e in entries if isinstance(e, dict)]
    if ids and str(fabric.get("default_radio", ids[0])) not in ids:
        fabric["default_radio"] = ids[0]  # its radio was taken out
    _fan_out(fabric, len(entries), overrides, one_channel)
    merged["fabric"] = fabric
    default_now = _default_radio(fabric, entries)
    if default_now in ours or default_now != default_before or not merged.get("radio"):
        _follow_default_radio(merged, entries, default_now)
    _keep_inherited(openhop, merged, entries, ours)
    if "sensors" in block:
        endpoints = block_sensor_endpoints(block) | set(sensor_endpoints or ())
        _merge_sensors(merged, list(block.get("sensors") or []), endpoints, block.get("sensor_former_names"))
    if isinstance(block.get("gps"), dict):
        # Only the source (on, serial, device, speed); the rest of OpenHop's GPS settings stays.
        gps = dict(merged["gps"]) if isinstance(merged.get("gps"), dict) else {}
        gps.update({k: v for k, v in block["gps"].items() if k in GPS_KEYS})
        merged["gps"] = gps
    release = block.get("gps_release")
    current_gps = merged.get("gps") if isinstance(merged.get("gps"), dict) else None
    if release and current_gps and current_gps.get("enabled") and current_gps.get("device") == release:
        merged["gps"] = dict(current_gps, enabled=False)  # the board's GPS, switched off in oeHoe
    if info is not None:
        mode = fabric.get("tx_mode")
        info["notes"] = notes
        info["fabric"] = {"tx_mode": None if mode is None else str(mode), "one_channel": one_channel,
                          "by_oehoe": by_oehoe}
        if "tx_mode" in overrides:
            info["fabric"]["fixed"] = True  # chosen in oeHoe's configuration: it stays, whatever the channels are
    return merged


def _parse_mapping(text: str, path: Path, what: str) -> dict[str, Any]:
    """The YAML text of a file that must hold a mapping (an OpenHop configuration or a backup of one).

    Anything else, also an empty file or a root such as ``[]``, ``false`` or ``0``, is
    refused with a ValueError before anything is changed. The message names only the
    line of a syntax error, never the text: the file holds keys and passwords.
    """
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ValueError(f"{what} ({path}) is not valid YAML{yaml_error_line(exc)}; nothing was changed") from None
    if not isinstance(data, dict):
        raise ValueError(f"{what} ({path}) is {not_a_mapping(data)}; nothing was changed")
    return data


def _load_mapping(path: Path, what: str) -> dict[str, Any]:
    """Read a YAML file that must hold a mapping (``_parse_mapping``)."""
    return _parse_mapping(path.read_text(encoding="utf-8"), path, what)


def _dump(data: dict[str, Any]) -> str:
    return yaml.safe_dump(data, default_flow_style=False, sort_keys=False, allow_unicode=True, width=1000000)


def _atomic_write(path: Path, text: str) -> None:
    """Write through a temporary file; keep mode and owner."""
    st = path.stat() if path.exists() else None
    fd, tmp = tempfile.mkstemp(prefix=".oehoe-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        if st is not None:
            os.chmod(tmp, st.st_mode & 0o7777)
            try:
                os.chown(tmp, st.st_uid, st.st_gid)
            except PermissionError:
                pass
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def backup(path: Path, backup_dir: Path = DEFAULT_BACKUP_DIR) -> Path:
    """Copy OpenHop's configuration file into ``backup_dir``.

    The copy holds the node's private key and the passwords, so only its
    owner (root on the Pi) may read it, whatever the mode of the original.
    """
    backup_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    data = path.read_bytes()
    stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    n = 0
    while True:
        suffix = f"-{n}" if n else ""
        target = backup_dir / f"openhop-config-{stamp}{suffix}.yaml"
        try:
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            n += 1
            continue
        with os.fdopen(fd, "wb") as out:
            out.write(data)
        return target


def apply(
    block: dict[str, Any],
    path: Path = DEFAULT_OPENHOP_CONFIG,
    backup_dir: Path = DEFAULT_BACKUP_DIR,
    *,
    dry_run: bool = False,
    info: Optional[dict[str, Any]] = None,
) -> tuple[str, Path | None]:
    """Write the block into the OpenHop configuration.

    Returns the new text and the path of the backup. The backup is None with
    ``dry_run``, and when the configuration already holds the block: then
    nothing is written and no backup is made, so running the installer again
    does not pile up backups. ``info``, when given, gets what ``merge_block``
    tells (``notes``, ``fabric``).
    """
    if not path.exists():
        raise FileNotFoundError(f"the OpenHop configuration ({path}) does not exist; is OpenHop installed?")
    names = read_radio_names(backup_dir)
    switched_off = read_switched_off(backup_dir)
    by_oehoe = read_default_by_oehoe(backup_dir)
    recorded, put_back = read_original(backup_dir)
    # OpenHop runs while the plugin does this, and it saves its own settings into the same file. A save between the
    # read here and the write below would be undone: the text was made from the older file. So just before the write
    # oeHoe looks whether the file is still the one it read, and starts over when it is not.
    for last in (False, False, True):
        seen = _written(path)
        current = _load_mapping(path, "the OpenHop configuration")
        told: dict[str, Any] = {}
        merged = merge_block(current, block, names, read_sensor_endpoints(backup_dir), switched_off, by_oehoe, told)
        text = _dump(merged)
        if dry_run:
            if info is not None:
                info.update(told)
            return text, None
        if merged == current:
            saved: Path | None = None
            break
        saved = backup(path, backup_dir)
        if _written(path) != seen:
            if not last:
                saved.unlink(missing_ok=True)  # a copy for a write that does not happen
                log.info("OpenHop's configuration (%s) changed while oeHoe read it: oeHoe read it again", path)
                continue
            log.warning("OpenHop's configuration (%s) kept changing while oeHoe read it; written all the same. "
                        "A setting saved in OpenHop in the last second may be gone: look at it there", path)
        _atomic_write(path, text)
        # The record of OpenHop's configuration from before oeHoe is made once: at the first write, and again at the
        # first write after that configuration was put back. Never at another moment: a configuration without
        # radios of oeHoe that comes later (every channel switched off, a modem with a new name and port) is not
        # the one from before oeHoe.
        if (recorded is None or put_back) and not _trace_of_oehoe(current, block, names, switched_off):
            write_original(backup_dir, saved)
        log.info("OpenHop's configuration (%s) written; the one before is %s", path, saved.name)
        for note in told.get("notes") or []:
            log.info("%s", note)
        break
    if info is not None:
        info.update(told)
    write_radio_names(backup_dir, block)
    write_sensor_endpoints(backup_dir, block_sensor_endpoints(block))
    write_switched_off(backup_dir, switched_off_radios(current, merged, block, switched_off, names), switched_off)
    write_default_by_oehoe(backup_dir, bool((told.get("fabric") or {}).get("by_oehoe")), by_oehoe)
    return text, saved


def _written(path: Path) -> tuple[int, int, int]:
    """What differs after someone wrote the file again: its time, its size and, when it was replaced, the file itself."""
    st = path.stat()
    return st.st_mtime_ns, st.st_size, st.st_ino


def read_default_by_oehoe(backup_dir: Path) -> bool:
    """Whether oeHoe chose ``fabric.tx_mode: default`` because both radios were on one channel (``FABRIC_FILE``)."""
    try:
        data = json.loads((backup_dir / FABRIC_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and data.get("default_for_one_channel") is True


def write_default_by_oehoe(backup_dir: Path, value: bool, before: bool) -> None:
    """Keep that record, only when it changed; no file without it. A failure only costs that memory (a warning):
    the default mode then counts as the user's choice and stays when the channels part."""
    if value == before:
        return
    target = backup_dir / FABRIC_FILE
    try:
        if value:
            backup_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            _atomic_write(target, json.dumps({"default_for_one_channel": True}) + "\n")
        else:
            target.unlink(missing_ok=True)
    except OSError as exc:
        log.warning("cannot write %s: %s", target, exc)


def _trace_of_oehoe(config: dict[str, Any], block: dict[str, Any], names: Optional[dict[str, str]],
                    switched_off: dict[str, Any]) -> bool:
    """Whether OpenHop's configuration holds something oeHoe wrote: a radio of one of its modems (on or switched
    off), or a radio or the top-level modem at a port oeHoe used before (``names`` and ``switched_off``: the ports
    of its radios at the last write, and of the modems that are switched off). Before oeHoe's first write there is
    no such port: the modem that OpenHop's setup wizard chose is OpenHop's own choice then."""
    had = list(config.get("radios")) if isinstance(config.get("radios"), list) else []
    modems = list(block.get("radios") or []) + list(block.get("remove_radios") or [])
    if any(_find_radio(had, want) is not None for want in modems):
        return True
    ports = {str(port) for port in (names or {})} | {str(port) for port in switched_off}
    for entry in [*had, config]:
        modem = _mapping(entry.get("modem_tcp")) if isinstance(entry, dict) else {}
        if isinstance(entry, dict) and entry.get("radio_type") == "modem_tcp" and str(modem.get("port")) in ports \
                and _local_host(modem.get("host")):
            return True
    return False


def read_original(backup_dir: Path) -> tuple[Optional[Path], bool]:
    """The recorded backup with OpenHop's configuration from before oeHoe (None without a record of a backup that is
    still there), and whether that configuration was put back since: then the next write starts a new record."""
    try:
        data = json.loads((backup_dir / ORIGINAL_FILE).read_text(encoding="utf-8"))
        name, put_back = data.get("backup"), data.get("restored") is True
    except (OSError, ValueError, AttributeError):
        return None, False
    if isinstance(name, str) and _BACKUP_NAME.fullmatch(name) and (backup_dir / name).is_file():
        return backup_dir / name, put_back
    return None, put_back


def write_original(backup_dir: Path, saved: Path, restored: bool = False) -> None:
    """Remember which backup holds OpenHop's configuration from before oeHoe (``ORIGINAL_FILE``); ``restored``: it
    was put back, so the next write of oeHoe starts a new record. A failure only costs that memory (a warning): the
    oldest backup counts then."""
    record: dict[str, Any] = {"backup": saved.name}
    if restored:
        record["restored"] = True
    try:
        backup_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        _atomic_write(backup_dir / ORIGINAL_FILE, json.dumps(record) + "\n")
    except OSError as exc:
        log.warning("cannot write %s: %s", backup_dir / ORIGINAL_FILE, exc)


def read_radio_names(backup_dir: Path) -> Optional[dict[str, str]]:
    """Port -> the name oeHoe last gave its radio in OpenHop; None before the first write."""
    try:
        data = json.loads((backup_dir / RADIO_NAMES_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else None


def write_radio_names(backup_dir: Path, block: dict[str, Any]) -> None:
    """Remember the names oeHoe gave its radios; a failure only costs that memory (a warning)."""
    names = {str(r["modem_tcp"]["port"]): str(r["id"]) for r in block.get("radios") or []}
    try:
        backup_dir.mkdir(parents=True, exist_ok=True)
        _atomic_write(backup_dir / RADIO_NAMES_FILE, json.dumps(names, indent=1, sort_keys=True) + "\n")
    except OSError as exc:
        log.warning("cannot write %s: %s", backup_dir / RADIO_NAMES_FILE, exc)


def read_switched_off(backup_dir: Path) -> dict[str, Any]:
    """The radios of the switched-off modems, per port (``switched_off_radios``); empty without a record."""
    try:
        data = json.loads((backup_dir / SWITCHED_OFF_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {str(k): v for k, v in data.items() if isinstance(v, dict)} if isinstance(data, dict) else {}


def write_switched_off(backup_dir: Path, record: dict[str, Any], before: dict[str, Any]) -> None:
    """Keep the record of the switched-off modems, only when it changed; no file without one. A failure only
    costs that memory (a warning): a modem switched on again then gets the start values."""
    if record == before:
        return
    target = backup_dir / SWITCHED_OFF_FILE
    try:
        if record:
            backup_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            _atomic_write(target, json.dumps(record, indent=1, sort_keys=True) + "\n")
        else:
            target.unlink(missing_ok=True)
    except (OSError, TypeError, ValueError) as exc:  # TypeError: a value in OpenHop's entry that JSON cannot hold
        log.warning("cannot write %s: %s", target, exc)


def read_sensor_endpoints(backup_dir: Path) -> set[Endpoint]:
    """Where oeHoe last pointed its sensors in OpenHop (host and port); empty before the first write."""
    try:
        data = json.loads((backup_dir / SENSOR_ENDPOINTS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    items = data.get("endpoints") if isinstance(data, dict) else None
    found = (endpoint_key(*item) for item in items or [] if isinstance(item, list) and len(item) == 2)
    return {e for e in found if e is not None}


def write_sensor_endpoints(backup_dir: Path, endpoints: set[Endpoint]) -> None:
    """Remember where oeHoe's sensors point; a failure only costs that memory (a warning)."""
    if not endpoints:
        return
    text = json.dumps({"endpoints": [list(e) for e in sorted(endpoints)]}, indent=1) + "\n"
    try:
        backup_dir.mkdir(parents=True, exist_ok=True)
        _atomic_write(backup_dir / SENSOR_ENDPOINTS_FILE, text)
    except OSError as exc:
        log.warning("cannot write %s: %s", backup_dir / SENSOR_ENDPOINTS_FILE, exc)


def restore(backup_file: Path, path: Path = DEFAULT_OPENHOP_CONFIG) -> None:
    """Restore a backup of the OpenHop configuration completely: the text that was checked."""
    text = backup_file.read_text(encoding="utf-8")
    _parse_mapping(text, backup_file, "the backup")
    _atomic_write(path, text)


def _radio_command() -> str:
    """``oehoe-radio`` as the user has to type it: with sudo and its whole path, because it is not on the PATH. For the
    plugin (``<plugin>/releases/<version>/venv``) through ``current``, which is still right after an update."""
    venv = Path(sys.prefix)
    if venv.parent.parent.name == "releases" and (venv.parents[2] / "current" / "venv").exists():
        venv = venv.parents[2] / "current" / "venv"
    return f"sudo {venv / 'bin' / 'oehoe-radio'}"


def restore_managed_keys(
    backup_file: Path,
    path: Path = DEFAULT_OPENHOP_CONFIG,
    backup_dir: Path = DEFAULT_BACKUP_DIR,
    sensor_endpoints: Optional[set[Endpoint]] = None,
) -> Optional[Path]:
    """Restore only the keys the addon manages (``MANAGED_KEYS``) from a backup.

    Other settings the user changed in OpenHop in the meantime are kept, and of
    the sensors only oeHoe's own definitions go: those at the host and port of
    oeHoe's API, as recorded in ``backup_dir`` and given in ``sensor_endpoints``
    (without either, oeHoe's default port). A backup or configuration that is
    not a YAML mapping is refused before anything changes. For a broken
    configuration the message points to the full restore: only oeHoe's keys
    would leave OpenHop without the rest of its settings. The current state
    is backed up first as well; its path is returned. When the configuration
    already is as the restore would make it, nothing is written and no backup
    is made: then this returns None.
    """
    original = _load_mapping(backup_file, "the backup")
    try:
        current = _load_mapping(path, "the OpenHop configuration")
    except ValueError as exc:
        raise ValueError(f"{exc}. Repair it, or put back the whole backup: "
                         f"{_radio_command()} restore-openhop-config --full --backup {backup_file}") from None
    endpoints = read_sensor_endpoints(backup_dir) | set(sensor_endpoints or ())
    if not endpoints:
        endpoints = {DEFAULT_API_ENDPOINT}
    before = copy.deepcopy(current)
    for key in MANAGED_KEYS:
        if key in original:
            current[key] = original[key]
        else:
            current.pop(key, None)
    # Of the GPS only the source keys the addon sets; the user's other GPS choices stay.
    old_gps = original.get("gps") if isinstance(original.get("gps"), dict) else {}
    if isinstance(current.get("gps"), dict):
        gps = dict(current["gps"])
        for key in GPS_KEYS:
            if key in old_gps:
                gps[key] = old_gps[key]
            else:
                gps.pop(key, None)
        current["gps"] = gps
    remove_oehoe_sensors(current, endpoints)
    if current == before:
        write_original(backup_dir, backup_file, restored=True)  # OpenHop's configuration is the one without oeHoe
        return None
    saved = backup(path, backup_dir)
    _atomic_write(path, _dump(current))
    write_original(backup_dir, backup_file, restored=True)
    log.info("OpenHop's own radio settings put back from %s; the configuration before is %s", backup_file.name, saved.name)
    return saved


_BACKUP_NAME = re.compile(r"openhop-config-(\d{8}-\d{6})(?:-(\d+))?\.yaml")


def first_backup(backup_dir: Path = DEFAULT_BACKUP_DIR) -> Path | None:
    """The backup with OpenHop's configuration from before the addon: the recorded one (``ORIGINAL_FILE``), else
    the oldest by its name (a second one of the same second, with ``-1``, comes after the first)."""
    recorded, _ = read_original(backup_dir)
    if recorded is not None:
        return recorded

    def order(path: Path) -> tuple[str, int, str]:
        m = _BACKUP_NAME.fullmatch(path.name)
        return (m.group(1), int(m.group(2) or 0), path.name) if m else ("~", 0, path.name)

    files = sorted(backup_dir.glob("openhop-config-*.yaml"), key=order)
    return files[0] if files else None
