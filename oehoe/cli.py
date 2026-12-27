# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Command line ``oehoe-radio``.

- ``run``: run the service (this is how systemd starts it).
- ``check``: validate the configuration, including the hardware limits.
- ``openhop-config``: show the ``radios:`` block for OpenHop.
- ``apply-openhop-config``: write that block into the OpenHop configuration (with backup).
- ``restore-openhop-config``: restore OpenHop's radio settings.
- ``status``: show the state of the running service.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import logging
import sys
import urllib.error
import urllib.request
from pathlib import Path

import yaml

from . import __version__
from .core import openhop_config
from .core.config import DEFAULT_CONFIG_PATH, ConfigError, load_config, openhop_radios_block, openhop_sensor_endpoint


def _setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(levelname)s %(name)s: %(message)s",
    )


def cmd_run(args: argparse.Namespace) -> int:
    from .app import run

    cfg = load_config(args.config)
    asyncio.run(run(cfg))
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    from .app import make_backend

    cfg = load_config(args.config)
    backend = make_backend(cfg)
    problems = backend.validate_channels(list(cfg.channels))
    for radio in cfg.radios:
        print(f"radio {radio.id}: port {radio.port}, channels {', '.join(radio.channels)}")
    for ch in cfg.channels:
        p = ch.params
        print(
            f"channel {ch.id}: {p.frequency / 1e6:.4f} MHz, BW {p.bandwidth / 1000:g} kHz, SF{p.spreading_factor}, "
            f"CR 4/{p.coding_rate}, {p.tx_power} dBm, receiver {ch.rx_path}, "
            f"CAD {'on' if ch.cad_enabled else 'off'}, energy threshold {str(ch.energy_threshold_dbm) + ' dBm' if ch.energy_threshold_dbm is not None else 'off'}"
        )
    print(f"region {cfg.region}; no power limit; the duty cycle is set in OpenHop")
    for spec in cfg.board_sensors:
        where = f", I2C bus {spec.bus} address 0x{spec.address:02x}" if spec.address is not None else ""
        rail = f", channel {spec.channel}, shunt {spec.shunt_ohms:g} ohm" if spec.channel is not None else ""
        state = "" if cfg.sensors.enabled else " (sensors are off)"
        print(f"sensor {spec.id}: {spec.type}{where}{rail}, in OpenHop as 'oeHoe {spec.label}'{state}")
    if problems:
        for problem in problems:
            print(f"ERROR: {problem}", file=sys.stderr)
        return 1
    for note in cfg.notes:  # a value that oeHoe does not use as it is written: it runs, and says what it uses
        print(f"NOTE: {note}")
    if cfg.notes:
        many = len(cfg.notes) != 1
        print(f"The configuration can be used, but {len(cfg.notes)} setting{'s are' if many else ' is'} not used as "
              f"{'they are' if many else 'it is'} written: see NOTE above.")
    else:
        print("The configuration is valid.")
    return 0


def _current_channels(cfg):
    """The channels with the settings OpenHop chose (state file), for a new radio in OpenHop."""
    from .core.modem_state import ModemState

    state = ModemState(cfg.state_file)
    state.load()
    return [state.apply_to(ch) for ch in cfg.channels]


def cmd_openhop_config(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    block = openhop_radios_block(cfg, _current_channels(cfg))
    sys.stdout.write(yaml.safe_dump(block, default_flow_style=False, sort_keys=False))
    return 0


def cmd_apply_openhop_config(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    text, saved = openhop_config.apply(
        openhop_radios_block(cfg, _current_channels(cfg)),
        Path(args.openhop_config),
        Path(args.backup_dir),
        dry_run=args.dry_run,
    )
    if args.dry_run:
        sys.stdout.write(text)
    elif saved is None:
        print(f"OpenHop radio settings in {args.openhop_config} are already up to date; nothing written")
    else:
        print(f"OpenHop radio settings written to {args.openhop_config}; backup: {saved}")
        print("Restart OpenHop to load them: sudo systemctl restart openhop-repeater")
    return 0


def _api_endpoints(config: str) -> set[openhop_config.Endpoint]:
    """Host and port of oeHoe's API from its configuration, to find oeHoe's sensors in OpenHop.

    Empty when there is no usable configuration (as with the plugin): the restore then
    goes by the record in the backup directory, or by oeHoe's default port.
    """
    try:
        api = openhop_sensor_endpoint(load_config(config))
    except (ConfigError, OSError, ValueError) as exc:
        logging.getLogger("oehoe.cli").info("oeHoe's configuration is not used for the sensors: %s", exc)
        return set()
    return {openhop_config.endpoint_key(api["host"], api["port"])} - {None}


def _own_modem(backup: Path, config: str) -> bool:
    """Whether the radio in this backup of OpenHop's configuration is one of oeHoe's own modems. False when oeHoe's
    configuration cannot be read (as with the plugin, which says this on its page)."""
    try:
        block = openhop_radios_block(load_config(config))
    except (ConfigError, OSError, ValueError):
        return False
    return openhop_config.backup_points_at_oehoe(backup, block)


def cmd_restore_openhop_config(args: argparse.Namespace) -> int:
    backup_dir = Path(args.backup_dir)
    source = Path(args.backup) if args.backup else openhop_config.first_backup(backup_dir)
    if source is None:
        print(f"No backup found in {backup_dir}", file=sys.stderr)
        return 1
    if args.full:
        openhop_config.restore(source, Path(args.openhop_config))
        openhop_config.write_original(backup_dir, source, restored=True)
        print(f"OpenHop configuration fully restored from {source}")
    else:
        saved = openhop_config.restore_managed_keys(source, Path(args.openhop_config), backup_dir,
                                                    sensor_endpoints=_api_endpoints(args.config))
        if saved is None:
            print(f"OpenHop's radio settings already are as in {source}; nothing written")
        else:
            print(f"OpenHop radio settings ({', '.join(openhop_config.MANAGED_KEYS)}, and the GPS source) restored from {source}; the previous state is in {saved}")
    if _own_modem(source, args.config):
        print("Note: the radio OpenHop had before oeHoe was the TCP modem of oeHoe itself (the choice in OpenHop's setup "
              "wizard), so OpenHop has no working radio now. Choose another radio in OpenHop (Configuration, Radio Hardware).")
    if args.full or saved is not None:
        print("Restart OpenHop to load them: sudo systemctl restart openhop-repeater")
    return 0


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """The API of oeHoe never sends a request on; a program that does so at its address gets no second request."""

    def redirect_request(self, *args, **kwargs):
        return None


def cmd_status(args: argparse.Namespace) -> int:
    api, login, note = {"host": "127.0.0.1", "port": 5065}, "", ""
    try:
        cfg = load_config(args.config)
    except (ConfigError, OSError, ValueError) as exc:  # the plugin has no such file, and not everyone may read it
        note = f" The configuration was not used: {exc}{'; try it with sudo' if isinstance(exc, PermissionError) else ''}."
    else:
        api = openhop_sensor_endpoint(cfg)
        if cfg.api.username or cfg.api.password:
            login = f"{cfg.api.username}:{cfg.api.password}"
        if not cfg.api.enabled:
            note = f" The API is switched off in {args.config} (api, enabled)."
    host, port = args.host or api["host"], args.port or api["port"]
    url = f"http://{f'[{host}]' if ':' in host else host}:{port}/api/status"
    request = urllib.request.Request(url)
    # The password goes to the API it belongs to and to nothing else: no other address, no proxy, and no address that
    # an answer sends the request on to.
    own = openhop_config.endpoint_key(host, port) == openhop_config.endpoint_key(api["host"], api["port"])
    if login and own:
        request.add_header("Authorization", f"Basic {base64.b64encode(login.encode()).decode()}")
    direct = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        with direct.open(request, timeout=5) as resp:  # nosec B310 - http only
            data = json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:  # something answers, so not "No answer"
        if exc.code != 401:
            said = f"gives an error: {exc.code} {exc.reason}"
        elif login and own:
            said = (f"does not take the user name and password in {args.config} (under api). Did they change? "
                    "Then restart oeHoe first.")
        elif login:
            said = f"asks for a user name and password. Those in {args.config} are only sent to the API of that configuration."
        else:
            said = f"asks for a user name and password (under api in oeHoe's configuration).{note}"
        print(f"The API at {url} {said}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"No answer from {url}: {exc}.{note}", file=sys.stderr)
        return 1
    print(json.dumps(data, indent=2, ensure_ascii=False))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="oehoe-radio", description="Addon for OpenHop: LoRa hardware as a virtual openHop Modem")
    parser.add_argument("--version", action="version", version=f"oeHoe {__version__}")
    parser.add_argument("--log-level", default="info")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_config(p: argparse.ArgumentParser) -> None:
        p.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="addon configuration")

    p = sub.add_parser("run", help="run the service")
    add_config(p)
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("check", help="validate the configuration")
    add_config(p)
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("openhop-config", help="show the radios block for OpenHop")
    add_config(p)
    p.set_defaults(func=cmd_openhop_config)

    p = sub.add_parser("apply-openhop-config", help="write the radios block into the OpenHop configuration")
    add_config(p)
    p.add_argument("--openhop-config", default=str(openhop_config.DEFAULT_OPENHOP_CONFIG))
    p.add_argument("--backup-dir", default=str(openhop_config.DEFAULT_BACKUP_DIR))
    p.add_argument("--dry-run", action="store_true", help="only show, write nothing")
    p.set_defaults(func=cmd_apply_openhop_config)

    p = sub.add_parser("restore-openhop-config", help="restore OpenHop's radio settings")
    add_config(p)
    p.add_argument("--openhop-config", default=str(openhop_config.DEFAULT_OPENHOP_CONFIG))
    p.add_argument("--backup-dir", default=str(openhop_config.DEFAULT_BACKUP_DIR))
    p.add_argument("--backup", help="use this backup (default: the oldest one, from before the addon)")
    p.add_argument("--full", action="store_true", help="restore the whole file, not only the keys the addon manages")
    p.set_defaults(func=cmd_restore_openhop_config)

    p = sub.add_parser("status", help="state of the running service")
    add_config(p)
    p.add_argument("--host", help="host of the API (default: that of the configuration, or 127.0.0.1)")
    p.add_argument("--port", type=int, help="port of the API (default: that of the configuration, or 5065)")
    p.set_defaults(func=cmd_status)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _setup_logging(args.log_level)
    try:
        return args.func(args)
    except (ConfigError, OSError, ValueError) as exc:  # a file that is missing or may not be written, too
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
