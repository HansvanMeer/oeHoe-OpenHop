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
# oeHoe's own API port when nothing else is known (restoring without a record).
DEFAULT_API_ENDPOINT = ("127.0.0.1", 5065)

# radio_type and modem_tcp at the top level point the legacy single-radio paths
# of OpenHop at the first virtual modem as well, so nothing tries to open an
# SX1262 on the SPI bus that the concentrator uses.
# The top-level radio block is what OpenHop 1.1.4 uses for its own airtime
# accounting; it gets the air settings of the first virtual modem.
MANAGED_KEYS = ("radios", "fabric", "radio_type", "modem_tcp", "radio")
# Of OpenHop's gps section the addon only sets the source; the rest (location, clock)
# stays the user's choice, also when the radio settings are restored.
GPS_KEYS = ("enabled", "source", "device", "baud_rate")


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


def _merge_sensors(merged: dict[str, Any], wanted: list[dict[str, Any]], endpoints: set[Endpoint]) -> None:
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
        if entry.get("name") in (None, "", str(want["name"]).replace("oeHoe", "oehoe", 1)):
            entry["name"] = want["name"]  # the default name, also the old one from before the spelling oeHoe
        entry.setdefault("enabled", True)
        definitions[idx] = entry
    section["definitions"] = definitions
    merged["sensors"] = section


def remove_oehoe_sensors(config: dict[str, Any], endpoints: set[Endpoint]) -> None:
    """Take oeHoe's sensor definitions (those at ``endpoints``) out of an OpenHop configuration."""
    section = config.get("sensors")
    if isinstance(section, dict) and isinstance(section.get("definitions"), list):
        section["definitions"] = [d for d in section["definitions"] if not is_oehoe_sensor(d, endpoints)]


def _fan_out(fabric: dict[str, Any], radio_count: int, overrides: dict[str, Any]) -> None:
    """Fan-out of OpenHop (1.1.5 and newer): send a repeat on both radios.

    OpenHop defines it only for exactly two radios with ``tx_mode: bridge``
    (``repeat_on_ingress``: also on the radio it came in on; ``origin_tx: all``:
    own packets on both radios) and refuses to start with these keys in any
    other layout. So oeHoe fills them in for two radios in bridge mode, and
    takes them out again when the number of radios is not two. OpenHop 1.1.4
    ignores the keys: there bridge only sends on the other radio.
    """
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
                sensor_endpoints: Optional[set[Endpoint]] = None) -> dict[str, Any]:
    """Return a new OpenHop configuration with the addon's block merged in.

    OpenHop owns the air settings of each radio: for a radio that
    OpenHop already has, the addon only sets how to reach the modem
    (``radio_type``, ``modem_tcp``: host, port, token, LBT on) and keeps the
    ``radio`` part. A new modem gets a radio with the start values. Radios
    of others stay as they are. ``fabric`` only gets what is missing, plus
    what the oeHoe configuration sets explicitly.

    The name: a radio found by its port under another name gets the modem's name from oeHoe (the
    page of oeHoe sets the name in OpenHop), unless only OpenHop renamed it: ``written`` (port ->
    name oeHoe last wrote) still holds the modem's name then. ``fabric.default_radio`` follows.

    The sensors: only those at oeHoe's API count as oeHoe's, at the host and port in the
    block and at ``sensor_endpoints`` (where oeHoe last pointed them).
    """
    merged = copy.deepcopy(openhop)
    renamed: dict[str, str] = {}
    entries = list(merged.get("radios")) if isinstance(merged.get("radios"), list) else []
    for gone in block.get("remove_radios") or []:  # modems that are switched off
        idx = _find_radio(entries, gone)
        if idx is not None:
            entries.pop(idx)
    first: Optional[dict[str, Any]] = None
    first_is_new = False
    for want in block["radios"]:
        idx = _find_radio(entries, want)
        if idx is None:
            entry = copy.deepcopy(want)
            entries.append(entry)
            if first is None:
                first_is_new = True
        else:
            entry = dict(entries[idx])
            old_id = str(entry.get("id"))
            if old_id != str(want["id"]):
                last = (written or {}).get(str(want["modem_tcp"]["port"]))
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
    merged["radios"] = entries
    if first is not None:
        # Legacy single-radio paths point at the first modem as well.
        merged["radio_type"] = "modem_tcp"
        legacy = dict(first["modem_tcp"])
        old_legacy = merged.get("modem_tcp") if isinstance(merged.get("modem_tcp"), dict) else {}
        if "lbt_enabled" not in legacy and old_legacy.get("lbt_enabled") is True:
            legacy["lbt_enabled"] = True  # on either way (OpenHop's default): no change, no restart
        merged["modem_tcp"] = legacy
        # OpenHop 1.1.4 counts airtime with the top-level radio block and keeps it in
        # step with its default radio itself; only a new first radio sets it here.
        top = dict(merged["radio"]) if isinstance(merged.get("radio"), dict) else {}
        if first_is_new or not top:
            top.update(first["radio"])
        merged["radio"] = top
    fabric = dict(merged["fabric"]) if isinstance(merged.get("fabric"), dict) else {}
    for key in ("default_radio", "default_radio_id"):  # a renamed radio stays the default
        if str(fabric.get(key)) in renamed:
            fabric[key] = renamed[str(fabric[key])]
    for key, value in (block.get("fabric") or {}).items():
        fabric.setdefault(key, value)
    fabric.update(block.get("fabric_overrides") or {})
    ids = [str(e.get("id")) for e in entries if isinstance(e, dict)]
    if ids and str(fabric.get("default_radio", ids[0])) not in ids:
        fabric["default_radio"] = ids[0]  # its radio was taken out
    _fan_out(fabric, len(entries), block.get("fabric_overrides") or {})
    merged["fabric"] = fabric
    if "sensors" in block:
        endpoints = block_sensor_endpoints(block) | set(sensor_endpoints or ())
        _merge_sensors(merged, list(block.get("sensors") or []), endpoints)
    if isinstance(block.get("gps"), dict):
        # Only the source (on, serial, device, speed); the rest of OpenHop's GPS settings stays.
        gps = dict(merged["gps"]) if isinstance(merged.get("gps"), dict) else {}
        gps.update({k: v for k, v in block["gps"].items() if k in GPS_KEYS})
        merged["gps"] = gps
    release = block.get("gps_release")
    current_gps = merged.get("gps") if isinstance(merged.get("gps"), dict) else None
    if release and current_gps and current_gps.get("enabled") and current_gps.get("device") == release:
        merged["gps"] = dict(current_gps, enabled=False)  # the board's GPS, switched off in oeHoe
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
) -> tuple[str, Path | None]:
    """Write the block into the OpenHop configuration.

    Returns the new text and the path of the backup. The backup is None with
    ``dry_run``, and when the configuration already holds the block: then
    nothing is written and no backup is made, so running the installer again
    does not pile up backups.
    """
    if not path.exists():
        raise FileNotFoundError(f"the OpenHop configuration ({path}) does not exist; is OpenHop installed?")
    current = _load_mapping(path, "the OpenHop configuration")
    merged = merge_block(current, block, read_radio_names(backup_dir), read_sensor_endpoints(backup_dir))
    text = _dump(merged)
    if dry_run:
        return text, None
    if merged != current:
        saved: Path | None = backup(path, backup_dir)
        _atomic_write(path, text)
    else:
        saved = None
    write_radio_names(backup_dir, block)
    write_sensor_endpoints(backup_dir, block_sensor_endpoints(block))
    return text, saved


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


def restore_managed_keys(
    backup_file: Path,
    path: Path = DEFAULT_OPENHOP_CONFIG,
    backup_dir: Path = DEFAULT_BACKUP_DIR,
    sensor_endpoints: Optional[set[Endpoint]] = None,
) -> Path:
    """Restore only the keys the addon manages (``MANAGED_KEYS``) from a backup.

    Other settings the user changed in OpenHop in the meantime are kept, and of
    the sensors only oeHoe's own definitions go: those at the host and port of
    oeHoe's API, as recorded in ``backup_dir`` and given in ``sensor_endpoints``
    (without either, oeHoe's default port). A backup or configuration that is
    not a YAML mapping is refused before anything changes. For a broken
    configuration the message points to the full restore: only oeHoe's keys
    would leave OpenHop without the rest of its settings. The current state
    is backed up first as well.
    """
    original = _load_mapping(backup_file, "the backup")
    try:
        current = _load_mapping(path, "the OpenHop configuration")
    except ValueError as exc:
        raise ValueError(f"{exc}. Repair it, or put back the whole backup: "
                         f"oehoe-radio restore-openhop-config --full --backup {backup_file}") from None
    endpoints = read_sensor_endpoints(backup_dir) | set(sensor_endpoints or ())
    if not endpoints:
        endpoints = {DEFAULT_API_ENDPOINT}
    saved = backup(path, backup_dir)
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
    _atomic_write(path, _dump(current))
    return saved


def first_backup(backup_dir: Path = DEFAULT_BACKUP_DIR) -> Path | None:
    """The oldest backup: the state from before the addon."""
    files = sorted(backup_dir.glob("openhop-config-*.yaml"))
    return files[0] if files else None
