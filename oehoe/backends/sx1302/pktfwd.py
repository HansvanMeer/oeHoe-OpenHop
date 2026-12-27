# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Process management of lora_pkt_fwd for the sx1302 backend.

Starts, watches and restarts lora_pkt_fwd, and generates the GPIO scripts
(``reset_lgw.sh``, ``power_cycle_lgw.sh``) from the board profile:

- no ``sudo`` and no ``killall``: lora_pkt_fwd runs as the same user (in the
  groups spi, gpio and i2c); a stray process from an earlier run is found
  through the PID file in the work directory and stopped only if its command
  line matches;
- the GPIO scripts have an explicit polarity per line;
- a restart first stops the process and then power-cycles;
- at most 30 automatic restarts per hour;
- the process is watched with asyncio; an exit is noticed at once (the
  stdout reader wakes the watchdog).
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import json
import logging
import math
import os
import re
import signal
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable, Optional, Sequence

from ...core.waiting import wait_for
from ..base import ChannelSpec, HealthEvent
from . import hal_config

log = logging.getLogger(__name__)

# Lines of lora_pkt_fwd about the side radio that the backend uses itself: a sweep of the spectrum, what came after it let
# go of a packet as a mirror, and its state with its counters about every 10 s.
SPECTRUM_LINE = "SX1261-SPECTRUM:"
FOLLOW_LINE = "SX1261-FOLLOW:"
SIDE_DIAG_LINE = "SX1261-DIAG:"
SIDE_RADIO_LINES = (SPECTRUM_LINE, FOLLOW_LINE, SIDE_DIAG_LINE)

CONF_NAME = "bridge_conf.json"
GLOBAL_CONF_NAME = "global_conf.json"
RESET_SCRIPT_NAME = "reset_lgw.sh"
POWER_CYCLE_SCRIPT_NAME = "power_cycle_lgw.sh"
PID_FILE_NAME = "lora_pkt_fwd.pid"
READER_END_S = 3.0  # after lora_pkt_fwd has stopped: how long its last lines may take

# Defaults.
DEFAULTS: dict[str, Any] = {
    "gpio_reset": True,  # run the GPIO scripts from Python (lora_pkt_fwd runs reset_lgw.sh itself too)
    "gpio_sleep_scale": 1.0,  # tests only: scales every sleep in the generated scripts
    "ready_timeout_s": 10.0,  # the C side alone needs ~3 s for its reset
    "stop_timeout_s": 5.0,
    "kill_timeout_s": 3.0,
    "watchdog_interval_s": 5.0,
    # Channel G: radio B writes a RADIOB-DIAG line about every 10 s (the first one about 10 s after its
    # start; a long transmission can delay one by about 10 s). Longer without one: a warning, because
    # then channel G receives nothing (an old lora_pkt_fwd without channel G, or the HAL switched it off).
    "radio_b_diag_timeout_s": 40.0,
    "restart_limit_per_hour": 30,
    "restart_cooldown_s": 60.0,
    "escalation_threshold": 2,  # consecutive restarts (or crashes) without valid RX -> deep_reset
    "ack_timeout_restart_threshold": 3,
    # lora_pkt_fwd sends a PULL_DATA every keepalive_interval_s (10 s); a transmission delays one by its own length
    # at most. This long without one, or without a first one after its start: it hangs, and it is restarted. 0 = off.
    "keepalive_timeout_s": 90.0,
    # This long without a single frame, not even a broken one: a deaf concentrator, or just a quiet channel. So one
    # plain restart as a precaution (about 15 s without reception), never a deep reset and never an alarm. 0 = off.
    "rx_timeout_s": 10800.0,
    "zero_rx_stat_windows": 999,  # effectively off
    "reset_timeout_s": 15.0,
    "power_cycle_timeout_s": 30.0,
    "deep_reset_timeout_s": 60.0,
}

# Board defaults for the reset timing (board profile section "reset").
RESET_DEFAULTS: dict[str, float] = {
    "tcxo_warmup_s": 0.5,
    "power_cycle_drain_s": 3,  # install.sh/upgrade.sh generate 3 s (config/power_cycle_lgw.sh says 10 s)
    "deep_reset_drain_s": 15,  # drain asked for by the watchdog escalation
    "deep_reset_default_drain_s": 60,  # reset_lgw.sh deep_reset without an argument
}

# The watchdog looks every watchdog_interval_s. A round that comes this much later than that (on top of twice the
# interval) means that this program itself stood still, on a disk that hangs or as a stopped process. The keep-alives
# and the lines of lora_pkt_fwd of that time are then still unread, so that round does not judge them.
STALL_SLACK_S = 5.0

# Why lora_pkt_fwd is restarted, in words for the page and the log.
RESTART_REASONS = {
    "process_exit": "lora_pkt_fwd had stopped",
    "no_keepalive": "lora_pkt_fwd no longer answered",
    "ack_timeout": "lora_pkt_fwd no longer confirmed what it transmitted",
    "stat_monitor": "lora_pkt_fwd transmitted but received nothing",
    "rx_timeout": "nothing was received for a long time",
}


def restart_reason_text(reason: Optional[str]) -> Optional[str]:
    """A restart reason of the watchdog in words; None without a reason."""
    if not reason:
        return None
    return RESTART_REASONS.get(reason, "lora_pkt_fwd needed a restart")


def _wait_words(seconds: float) -> str:
    """A wait for the page: tenths of a second below ten seconds, whole seconds from there."""
    return f"{seconds:.1f} s" if seconds < 10.0 else f"{seconds:.0f} s"

EventSink = Callable[[HealthEvent], None]
ResetRunner = Callable[..., Awaitable[int]]


def _reset_settings(board: dict) -> dict[str, float]:
    out = dict(RESET_DEFAULTS)
    raw = (board or {}).get("reset") or {}
    if isinstance(raw, dict):
        out.update({k: v for k, v in raw.items() if k in RESET_DEFAULTS})
    return out


# ---------------------------------------------------------------------------
# GPIO scripts
# ---------------------------------------------------------------------------


class _Line:
    def __init__(self, board: dict, name: str) -> None:
        gpio = hal_config.board_gpio(board)
        spec = gpio[name]
        self.name = name
        self.bcm = int(spec["bcm"])
        self.number = hal_config.gpio_sysfs_number(board, name)
        self.active_low = bool(spec.get("active_low", False))

    @property
    def on(self) -> str:
        """Level that asserts the line (reset held, or power on)."""
        return "0" if self.active_low else "1"

    @property
    def off(self) -> str:
        return "1" if self.active_low else "0"

    def describe(self) -> str:
        return f"BCM{self.bcm}, active {'low' if self.active_low else 'high'}"


def _optional_line(board: dict, name: str) -> Optional[_Line]:
    """A line of the board, or None when the profile says the board does not have it (``null``)."""
    return _Line(board, name) if hal_config.has_gpio_line(board, name) else None


def _secs(value: float, scale: float) -> str:
    out = f"{float(value) * float(scale):.3f}".rstrip("0").rstrip(".")
    return out or "0"


class _Pins:
    """The GPIO lines of a board for the scripts, in the order the scripts use them."""

    def __init__(self, board: dict) -> None:
        self.rst = _Line(board, "sx1302_reset")
        self.pwr = _optional_line(board, "power_enable")
        self.sx61 = _optional_line(board, "sx1261_reset")
        self.dac = _optional_line(board, "ad5338r_reset")
        # An input of the Pi that the profile names so it is never driven: the BUSY
        # output of the side radio on the WM1302 Pi Hat (where the wiki of the
        # vendor wrongly drives it as "power enable").
        self.busy = _optional_line(board, "sx1261_busy")

    def variables(self) -> str:
        lines = [f"SX1302_RESET_PIN={self.rst.number}     # {self.rst.describe()}"]
        if self.pwr:
            lines.append(f"SX1302_POWER_EN_PIN={self.pwr.number}  # {self.pwr.describe()}")
        if self.sx61:
            lines.append(f"SX1261_RESET_PIN={self.sx61.number}     # {self.sx61.describe()}")
        if self.dac:
            lines.append(f"AD5338R_RESET_PIN={self.dac.number}    # {self.dac.describe()}")
        if self.busy:
            lines.append(f"SX1261_BUSY_PIN={self.busy.number}     # BCM{self.busy.bcm}, input: BUSY of the side radio, never driven")
        if not self.pwr:
            lines.append("# This board has no power switch for the concentrator: a power cycle holds the resets instead.")
        return "\n".join(lines)

    def outputs(self) -> str:
        """The output pins for the export and unexport loops."""
        names = ["${SX1302_RESET_PIN}"]
        if self.sx61:
            names.append("${SX1261_RESET_PIN}")
        if self.pwr:
            names.append("${SX1302_POWER_EN_PIN}")
        if self.dac:
            names.append("${AD5338R_RESET_PIN}")
        return " ".join(names)


def _render_gpio_failed(pins: _Pins) -> str:
    """The shell function of both scripts for a write to a GPIO line that failed.

    It names the line once, with why and what to do: ERROR, which becomes an event (ScriptResetRunner), or WARNING for
    a line that the radio does not need. The script goes on after it.
    """
    cases = [f'        "${{SX1302_RESET_PIN}}") line="GPIO{pins.rst.bcm}, the reset of the LoRa module," ;;']
    if pins.sx61:
        cases.append(f'        "${{SX1261_RESET_PIN}}") line="GPIO{pins.sx61.bcm}, the reset of the side radio," ;;')
    if pins.pwr:
        cases.append(f'        "${{SX1302_POWER_EN_PIN}}") line="GPIO{pins.pwr.bcm}, the power switch of the LoRa module," ;;')
    if pins.dac:
        cases.append(f'        "${{AD5338R_RESET_PIN}}") echo "WARNING: GPIO{pins.dac.bcm} could not be switched. '
                     'The radio only needs it in full duplex."; return ;;')
    if pins.busy:
        cases.append(f'        "${{SX1261_BUSY_PIN}}") echo "WARNING: GPIO{pins.busy.bcm} could not be set as an input. '
                     'The radio works without it."; return ;;')
    return f"""# Names a line that could not be switched, once, with why and what to do. The script goes on and still ends with 0:
# lora_pkt_fwd stops when it does not, and a module can start without one of its lines.
NAMED=" "
gpio_failed() {{
    case "${{NAMED}}" in *" $1 "*) return ;; esac
    NAMED="${{NAMED}}$1 "
    case "$1" in
{chr(10).join(cases)}
    esac
    if [ -w "${{GPIO_ROOT}}/export" ] && [ ! -d "${{GPIO_ROOT}}/gpio$1" ]; then
        why="probably another program or a dtoverlay line in config.txt uses this pin. \
Stop that program or remove that line, then reboot the Pi."
    else
        why="oeHoe has no access to it. \
If this message keeps coming back, run the one-time setup of oeHoe again and reboot the Pi."
    fi
    echo "ERROR: ${{line}} could not be switched: ${{why}}"
}}
"""


def render_reset_script(board: dict, *, sleep_scale: float = 1.0) -> str:
    """``reset_lgw.sh`` (start, stop, deep_reset) for this board.

    The levels follow the polarity in the board profile. A line the board does
    not have (``null`` in the profile) is left out.
    """
    gpio = hal_config.board_gpio(board)
    root = str(gpio.get("sysfs_root", "/sys/class/gpio")).rstrip("/")
    pins = _Pins(board)
    rst, pwr, sx61, dac, busy = pins.rst, pins.pwr, pins.sx61, pins.dac, pins.busy
    settings = _reset_settings(board)
    w = _secs(0.1, sleep_scale)
    s05 = _secs(0.5, sleep_scale)
    s1 = _secs(1, sleep_scale)
    s10 = _secs(10, sleep_scale)
    board_id = str((board or {}).get("id", "board"))

    init_busy = ""
    if busy:
        init_busy = (
            '    echo "${SX1261_BUSY_PIN}" > "${GPIO_ROOT}/export" 2>/dev/null || true; WAIT_GPIO\n'
            '    echo "in" > "${GPIO_ROOT}/gpio${SX1261_BUSY_PIN}/direction" || gpio_failed "${SX1261_BUSY_PIN}"; WAIT_GPIO\n'
        )
    down = []
    if pwr:
        down += ['    echo "CoreCell power off through GPIO${SX1302_POWER_EN_PIN}"',
                 f"    set_pin ${{SX1302_POWER_EN_PIN}} {pwr.off}"]
    else:
        down += ['    echo "No power switch on this board: holding the resets"']
    down += ['    echo "SX1302 reset asserted through GPIO${SX1302_RESET_PIN}"',
             f"    set_pin ${{SX1302_RESET_PIN}} {rst.on}"]
    if sx61:
        down += ['    echo "SX1261 reset asserted through GPIO${SX1261_RESET_PIN}"',
                 f"    set_pin ${{SX1261_RESET_PIN}} {sx61.on}"]
    if dac:
        down += ['    echo "AD5338R reset asserted through GPIO${AD5338R_RESET_PIN}"',
                 f"    set_pin ${{AD5338R_RESET_PIN}} {dac.on}"]
    release = [f"    set_pin ${{SX1302_RESET_PIN}} {rst.off}"]
    if sx61:
        release.append(f"    set_pin ${{SX1261_RESET_PIN}} {sx61.off}")
    if dac:
        release.append(f"    set_pin ${{AD5338R_RESET_PIN}} {dac.off}")
    up = ['    echo "Releasing resets"', *release, f"    sleep {s05}", ""]
    if pwr:
        up += ['    echo "CoreCell power on through GPIO${SX1302_POWER_EN_PIN}"',
               f"    set_pin ${{SX1302_POWER_EN_PIN}} {pwr.on}", f"    sleep {s05}", ""]
    up.append("    pulse_resets")
    pulses = ['    echo "CoreCell reset through GPIO${SX1302_RESET_PIN}"',
              f"    set_pin ${{SX1302_RESET_PIN}} {rst.on}", f"    set_pin ${{SX1302_RESET_PIN}} {rst.off}"]
    if sx61:
        pulses += ["", '    echo "SX1261 reset through GPIO${SX1261_RESET_PIN}"',
                   f"    set_pin ${{SX1261_RESET_PIN}} {sx61.on}", f"    set_pin ${{SX1261_RESET_PIN}} {sx61.off}"]
    if dac:
        pulses += ["", '    echo "AD5338R reset through GPIO${AD5338R_RESET_PIN}"',
                   f"    set_pin ${{AD5338R_RESET_PIN}} {dac.on}", f"    set_pin ${{AD5338R_RESET_PIN}} {dac.off}"]
    reset = []
    if pwr:
        reset += ['    echo "CoreCell power on through GPIO${SX1302_POWER_EN_PIN}"',
                  f"    set_pin ${{SX1302_POWER_EN_PIN}} {pwr.on}"]
    reset.append("    pulse_resets")
    term_pins = pins.outputs() + (" ${SX1261_BUSY_PIN}" if busy else "")

    return f"""#!/bin/sh
# GPIO reset script for the SX1302 concentrator, generated by oeHoe from the
# board profile '{board_id}'. Do not edit: it is rewritten at every start.
# The levels follow the polarity in the board profile.
#
# Usage:
#   reset_lgw.sh start                - quick reset and power on (also run by lora_pkt_fwd)
#   reset_lgw.sh stop                 - power down and hold the resets (run by lora_pkt_fwd at exit)
#   reset_lgw.sh deep_reset [seconds] - extended power-off drain (default {int(settings["deep_reset_default_drain_s"])} s)

GPIO_ROOT="{root}"
{pins.variables()}

DRAIN_TIME=${{2:-{int(settings["deep_reset_default_drain_s"])}}}

WAIT_GPIO() {{
    sleep {w}
}}

{_render_gpio_failed(pins)}
set_pin() {{
    echo "$2" > "${{GPIO_ROOT}}/gpio$1/value" || gpio_failed "$1"; WAIT_GPIO
}}

init() {{
    for pin in {pins.outputs()}; do
        echo "${{pin}}" > "${{GPIO_ROOT}}/export" 2>/dev/null || true; WAIT_GPIO
        echo "out" > "${{GPIO_ROOT}}/gpio${{pin}}/direction" || gpio_failed "${{pin}}"; WAIT_GPIO
    done
{init_busy}}}

power_down() {{
{chr(10).join(down)}
}}

power_up() {{
{chr(10).join(up)}
}}

pulse_resets() {{
{chr(10).join(pulses)}
}}

reset() {{
{chr(10).join(reset)}
}}

term() {{
    for pin in {term_pins}; do
        if [ -d "${{GPIO_ROOT}}/gpio${{pin}}" ]; then
            echo "${{pin}}" > "${{GPIO_ROOT}}/unexport" 2>/dev/null || true; WAIT_GPIO
        fi
    done
}}

case "$1" in
    start)
        term
        init
        reset
        sleep {s1}
        ;;
    stop)
        init
        power_down
        ;;
    deep_reset)
        echo "=== Extended hardware drain reset ==="
        init
        power_down
        echo "Holding all resets for ${{DRAIN_TIME}} seconds"
        ELAPSED=0
        while [ $ELAPSED -lt $DRAIN_TIME ]; do
            sleep {s10}
            ELAPSED=$((ELAPSED + 10))
        done
        echo "Drain complete (${{ELAPSED}} seconds)"
        power_up
        sleep {s1}
        echo "=== Hardware drain reset complete ==="
        ;;
    *)
        echo "Usage: $0 {{start|stop|deep_reset}} [drain_seconds]"
        exit 1
        ;;
esac
exit 0
"""


def render_power_cycle_script(board: dict, *, sleep_scale: float = 1.0) -> str:
    """``power_cycle_lgw.sh`` (normal watchdog restart).

    On a board without a power switch the resets are held for the drain time instead.
    """
    gpio = hal_config.board_gpio(board)
    root = str(gpio.get("sysfs_root", "/sys/class/gpio")).rstrip("/")
    pins = _Pins(board)
    rst, pwr, sx61, dac, busy = pins.rst, pins.pwr, pins.sx61, pins.dac, pins.busy
    settings = _reset_settings(board)
    w = _secs(0.1, sleep_scale)
    drain = _secs(settings["power_cycle_drain_s"], sleep_scale)
    board_id = str((board or {}).get("id", "board"))

    def switch(pin: str, level: str) -> str:
        return f'echo "{level}" > "${{GPIO_ROOT}}/gpio${{{pin}}}/value" || gpio_failed "${{{pin}}}"'

    busy_in = ""
    if busy:
        busy_in = (
            'echo "${SX1261_BUSY_PIN}" > "${GPIO_ROOT}/export" 2>/dev/null || true\n'
            f"sleep {w}\n"
            'echo "in" > "${GPIO_ROOT}/gpio${SX1261_BUSY_PIN}/direction" || gpio_failed "${SX1261_BUSY_PIN}"\n'
            f"sleep {w}\n"
        )
    if pwr:
        off_on = (
            'echo "Power off CoreCell"\n'
            f"{switch('SX1302_POWER_EN_PIN', pwr.off)}\n"
            f"sleep {drain}\n"
            "\n"
            'echo "Power on CoreCell"\n'
            f"{switch('SX1302_POWER_EN_PIN', pwr.on)}\n"
            f"sleep {_secs(0.5, sleep_scale)}\n"
        )
    else:
        hold = [switch("SX1302_RESET_PIN", rst.on)]
        if sx61:
            hold.append(switch("SX1261_RESET_PIN", sx61.on))
        off_on = (
            'echo "No power switch on this board: holding the resets"\n'
            + "\n".join(hold) + "\n"
            + f"sleep {drain}\n"
        )
    pulses = (
        'echo "CoreCell reset"\n'
        f"{switch('SX1302_RESET_PIN', rst.on)}; sleep {w}\n"
        f"{switch('SX1302_RESET_PIN', rst.off)}; sleep {w}\n"
    )
    if sx61:
        pulses += (
            "\n"
            'echo "SX1261 reset"\n'
            f"{switch('SX1261_RESET_PIN', sx61.on)}; sleep {w}\n"
            f"{switch('SX1261_RESET_PIN', sx61.off)}; sleep {w}\n"
        )
    if dac:
        pulses += (
            "\n"
            'echo "AD5338R reset"\n'
            f"{switch('AD5338R_RESET_PIN', dac.on)}; sleep {w}\n"
            f"{switch('AD5338R_RESET_PIN', dac.off)}; sleep {w}\n"
        )
    return f"""#!/bin/sh
# Full power cycle of the SX1302 concentrator, generated by oeHoe from the
# board profile '{board_id}'. Do not edit: it is rewritten at every start.
# The levels follow the polarity in the board profile.

GPIO_ROOT="{root}"
{pins.variables()}

{_render_gpio_failed(pins)}
for pin in {pins.outputs()}; do
    echo "${{pin}}" > "${{GPIO_ROOT}}/export" 2>/dev/null || true
    sleep {w}
    echo "out" > "${{GPIO_ROOT}}/gpio${{pin}}/direction" || gpio_failed "${{pin}}"
    sleep {w}
done
{busy_in}
{off_on}
{pulses}
sleep {_secs(1, sleep_scale)}
echo "Power cycle complete"
"""


def _write_atomic(path: Path, text: str, mode: int = 0o644) -> None:
    _write_together([(path, text, mode)])


def _write_together(files: Sequence[tuple[Path, str, int]]) -> None:
    """Replace a set of files together: each is written next to its target first, and only when all of them are there
    are they moved over their targets. A card that is full or read-only fails in the first step, with every file still
    as it was: the radio that runs then keeps a set of files that belong together."""
    written: list[Path] = []
    try:
        for path, text, mode in files:
            tmp = path.with_name(path.name + ".tmp")
            written.append(tmp)
            tmp.write_text(text, encoding="utf-8")
            os.chmod(tmp, mode)
    except BaseException:
        for tmp in written:
            with contextlib.suppress(OSError):
                tmp.unlink()
        raise
    for (path, _text, _mode), tmp in zip(files, written):
        os.replace(tmp, path)


def write_runtime_files(workdir: Path, hal_conf: dict, board: dict, channels: Sequence[ChannelSpec],
                        *, sleep_scale: float = 1.0, cad_config_path: str = hal_config.CAD_CONFIG_PATH) -> Path:
    """Write the files lora_pkt_fwd needs in its work directory, all of them or none; return the config path."""
    workdir.mkdir(parents=True, exist_ok=True)
    text = json.dumps(hal_conf, indent=2) + "\n"
    conf_path = workdir / CONF_NAME
    files = [
        (conf_path, text, 0o644),
        (workdir / GLOBAL_CONF_NAME, text, 0o644),  # copy, read when lora_pkt_fwd starts without -c
        (workdir / RESET_SCRIPT_NAME, render_reset_script(board, sleep_scale=sleep_scale), 0o755),
        (workdir / POWER_CYCLE_SCRIPT_NAME, render_power_cycle_script(board, sleep_scale=sleep_scale), 0o755),
    ]
    if hal_config.spectral_scan_enabled(hal_conf):
        # Only the spectral scan thread reads this fixed path.
        files.append((Path(cad_config_path), json.dumps(hal_config.build_cad_config(channels)) + "\n", 0o644))
    _write_together(files)
    return conf_path


# ---------------------------------------------------------------------------
# stdout of lora_pkt_fwd -> HealthEvent
# ---------------------------------------------------------------------------

_RE_CAD_TIMEOUT = re.compile(r"CAD timeout after\s+(?P<dur>\d+)\s*ms.*?freq=(?P<freq>\d+).*?SF(?P<sf>\d+)", re.I)
_RE_CAD_FORCE = re.compile(r"CAD still active after\s+(?P<retries>\d+)\s+retries.*?FORCING\s+TX", re.I)
_RE_LBT_BUSY = re.compile(
    r"LBT RSSI[^A-Za-z]*BUSY.*?freq=(?P<freq>\d+)[^0-9-]*.*?RSSI=(?P<rssi>-?\d+).*?"
    r"(?:thr(?:eshold)?(?:_dbm)?\s*[:=]\s*)(?P<thr>-?\d+)",
    re.I,
)
_RE_LBT_BUSY_ALT = re.compile(
    r"Custom LBT RSSI check BUSY.*?freq=(?P<freq>\d+).*?RSSI=(?P<rssi>-?\d+).*?threshold=(?P<thr>-?\d+)", re.I
)

# "*** oeHoe HAL overlay: oehoe-overlay-<id> ***" at the start of lora_pkt_fwd (older builds: "oehoe").
_RE_OVERLAY_ID = re.compile(r"oehoe HAL overlay:\s*([\w-]+)", re.I)

_PREFILTER = (
    "spectral scan", "sx1261 recovery", "cad timeout", "cad still active", "lbt rssi",
    "cannot start lbt", "tx_done polling timed out", "tx not free", "stale-ack",
    "gpio reset failed", "cannot open", "not writable", "failed to start the concentrator",
    "no temperature sensor found.", "post-reset", "failed to configure", "lora rx had stopped",
    "lora rx (channel g) had stopped", "lost all of its settings", "lost the setting of its gain control",
)


_DIAG_FIELD_RE = re.compile(r"\b([a-z_][a-z0-9_]*)=(0x[0-9A-Fa-f]+|-?[0-9]+(?:\.[0-9]+)?)")


def parse_diag(line: Optional[str]) -> Optional[dict[str, Any]]:
    """The fields of a diagnosis line of lora_pkt_fwd (RADIOB-DIAG, SX1261-DIAG, SX1261-FOLLOW) as a dict: numbers
    as int or float, register values (0x..) as text. None without a line."""
    if not line:
        return None
    out: dict[str, Any] = {}
    for key, value in _DIAG_FIELD_RE.findall(line):
        if value.lower().startswith("0x"):
            out[key] = value
        else:
            out[key] = float(value) if "." in value else int(value)
    return out or None


# Between what an event means, in words, and the line of lora_pkt_fwd it was made from. The page shows the words and
# keeps what follows this for a click.
WROTE = "; lora_pkt_fwd wrote: "
_RE_TX_DONE_TIMEOUT = re.compile(r"timed out after\s+(?P<wait>\d+)\s*ms.*?estimate was\s+(?P<airtime>\d+)", re.I)
_RE_TX_NOT_FREE = re.compile(r"TX not free after\s+(?P<wait>\d+)\s*ms", re.I)
_RE_ACK_AGED = re.compile(r"aged\s+(?P<age>[0-9.]+)\s*s", re.I)


def _said(words: str, line: str) -> str:
    """What happened in words, followed by the line of lora_pkt_fwd."""
    return f"{words}{WROTE}{line}"


def parse_health_line(line: str) -> Optional[HealthEvent]:
    """Turn one stdout line of lora_pkt_fwd into a HealthEvent, or None.

    Kinds: the classic health lines of lora_pkt_fwd, plus those of the
    oeHoe overlay (such as a LoRa RX of the SX1261 that had stopped). The lines that a node shows in practice start with
    what happened, in words (``_said``); the others stay as lora_pkt_fwd wrote them.
    """
    text = line.strip()
    low = text.lower()
    if not any(key in low for key in _PREFILTER):
        return None
    detail = text[:500]
    if "timeout on spectral scan" in low:
        return HealthEvent("spectral_scan_timeout", "warning", detail)
    if "spectral scan status unexpected" in low:
        return HealthEvent("spectral_scan_status_unexpected", "warning", detail)
    if "sx1261 lora rx had stopped" in low:
        # The overlay found the SX1261 out of RX outside a TX or CAD, and restarted it.
        words = ("the side radio had stopped receiving and starting it again failed; lora_pkt_fwd tries again"
                 if "restart failed" in low else "the side radio had stopped receiving and was started again")
        return HealthEvent("sx1261_rx_restarted", "warning", _said(words, detail))
    if "radio b lora rx (channel g) had stopped" in low:
        # The same for radio B: first only the RX again, and the whole setup when that did not help.
        words = ("the receiver of channel G had stopped and was set up again" if "set up again" in low
                 else "the receiver of channel G had stopped and was put back into receive")
        return HealthEvent("radio_b_rx_restarted", "warning", _said(words, detail))
    if "radio b lora rx (channel g) lost all of its settings" in low:
        # lora_pkt_fwd writes the first ten times and then every hundredth time.
        return HealthEvent("radio_b_reset", "warning", _said(
            "the receiver of channel G had lost all of its settings, as after a reset of its own, and was set up again", detail))
    if "radio b lora rx (channel g) lost the setting of its gain control" in low:
        # written the first time and then every hundredth time
        return HealthEvent("radio_b_gain_lost", "warning", _said(
            "the receiver of channel G had lost the setting of its gain control, and it was written again", detail))
    if "performing full sx1261 recovery" in low or "performing sx1261 recovery" in low:
        return HealthEvent("sx1261_recovery", "warning", ("full: " if "full" in low else "partial: ") + detail)
    m = _RE_CAD_TIMEOUT.search(text)
    if m:
        return HealthEvent(
            "cad_timeout", "warning",
            _said(f"the check for a free channel (CAD) on {int(m.group('freq')) / 1e6:.3f} MHz, SF{m.group('sf')}, got no "
                  f"answer from the side radio within {m.group('dur')} ms", detail),
        )
    m = _RE_CAD_FORCE.search(text)
    if m:
        return HealthEvent("cad_force_tx", "warning", f"retries={m.group('retries')}: {detail}")
    if "lbt rssi" in low and "busy" in low:
        m = _RE_LBT_BUSY.search(text) or _RE_LBT_BUSY_ALT.search(text)
        if m:
            return HealthEvent(
                "lbt_rssi_busy", "info",
                f"freq={m.group('freq')} rssi={m.group('rssi')} threshold={m.group('thr')}: {detail}",
            )
        return HealthEvent("lbt_rssi_busy", "info", detail)
    # oeHoe additions
    if "cannot start lbt - wrong channel" in low:
        return HealthEvent("lbt_wrong_channel", "error", detail)
    if "cannot start lbt - packet time on air exceeds" in low:
        return HealthEvent("lbt_toa_exceeded", "error", detail)
    if "tx_done polling timed out" in low:
        m = _RE_TX_DONE_TIMEOUT.search(text)
        words = (f"a transmission of about {m.group('airtime')} ms did not report its end within {m.group('wait')} ms"
                 if m else "a transmission did not report its end in time")
        return HealthEvent("tx_done_timeout", "warning", _said(words, detail))
    if "tx not free" in low:
        m = _RE_TX_NOT_FREE.search(text)
        after = f" after {m.group('wait')} ms" if m else ""
        return HealthEvent("tx_not_free", "warning",
                           _said(f"a packet was not transmitted: the transmitter was still busy{after}", detail))
    if "stale-ack" in low:
        m = _RE_ACK_AGED.search(text)
        within = f"within {m.group('age')} s" if m else "in time"
        return HealthEvent("tx_ack_stale", "warning",
                           _said(f"a transmission was not confirmed {within} and is reported as too late", detail))
    if "[cad]" in low and ("gpio reset failed" in low or "cannot open" in low):
        return HealthEvent("sx1261_gpio_reset_failed", "error", detail)
    if "reset gpio" in low and "not writable" in low:
        return HealthEvent("sx1261_gpio_not_writable", "error", detail)
    if "[cad] post-reset" in low and "failed" in low:
        return HealthEvent("sx1261_reinit_failed", "warning", detail)
    if "failed to start the concentrator" in low:
        return HealthEvent("concentrator_start_failed", "error", detail)
    if "error: no temperature sensor found." in low:
        return HealthEvent("temperature_sensor_missing", "error",
                           _said("the temperature sensor of the board does not answer", detail))
    if "failed to configure" in low and "error" in low:
        return HealthEvent("pktfwd_config_error", "error", detail)
    return None


_RE_CHIP_VERSION = re.compile(r"chip version is 0x([0-9A-F]{2})", re.I)
_RE_SIDE_RADIO_FAILED = re.compile(r"ERROR: failed to (?:connect to the|patch|calibrate|setup) sx1261 radio")


def explain_start_failure(lines: Iterable[str], code: Optional[int]) -> str:
    """Why lora_pkt_fwd stopped right after its start and what to do about it, from the lines it wrote.

    For almost every cause its last line is "failed to start the concentrator"; the lines before that tell them apart.
    """
    lines = list(lines)
    text = "\n".join(lines)
    low = text.lower()
    gpio = " ".join(dict.fromkeys(line[len("ERROR: "):] for line in lines if line.startswith("ERROR: GPIO")))
    setup = "Run the one-time setup of oeHoe again, then reboot the Pi."
    check = "Check on the Settings tab that the right board is chosen"
    if "failed to start the concentrator" in low:
        version = _RE_CHIP_VERSION.search(text)  # what the HAL reads first over the SPI bus
        silent = version is not None and version.group(1).upper() in ("00", "FF")  # nothing drives that bus
        if not silent and "error: no temperature sensor found." in low:
            return ("The temperature sensor of the board does not answer, and the LoRa module does not start without it. "
                    f"{check} and that the module is firmly in its slot; then switch the Pi off and on.")
        if not silent and "error: failed to open i2c" in low:
            return f"oeHoe cannot use the I2C bus (/dev/i2c-1), where the temperature sensor of the board is. {setup}"
        if gpio:
            return f"The LoRa module did not start. {gpio}"
        if silent:
            return (f"The LoRa module does not answer. {check}, that the module is firmly in its slot, and that no other "
                    "LoRa software runs; then switch the Pi off and on.")
        if _RE_SIDE_RADIO_FAILED.search(text):
            return ("The side radio of the LoRa module (an SX1261 or SX1262) does not answer. "
                    f"{check} and that the module is firmly in its slot; then switch the Pi off and on. "
                    "A module without a side radio does not work with oeHoe.")
        if version is None:
            return f"oeHoe cannot use the SPI bus of the LoRa module. {setup}"
        return ("The LoRa module answers, but it did not start. Switch the Pi off and on. If this goes on, check the power "
                "supply of the Pi, and that no other LoRa software runs.")
    if gpio:
        return f"The LoRa module did not start. {gpio}"
    if "sx1261 reset gpio" in low and "is not writable" in low:
        return f"oeHoe cannot switch the reset of the side radio. {setup}"
    if "error: failed to reset sx1302" in low:
        return "The script that resets the LoRa module (reset_lgw.sh) could not run. The log shows why."
    if any(sign in low for sign in ("error: failed to configure", "error: invalid configuration", "is not a valid json")):
        return ("lora_pkt_fwd refused the configuration that oeHoe wrote for it. That is a fault in oeHoe: please report it, "
                "with the log.")
    return f"lora_pkt_fwd stopped right after its start (exit code {code}). The log shows its last lines."


# ---------------------------------------------------------------------------
# Process manager
# ---------------------------------------------------------------------------


class PktFwdError(RuntimeError):
    """lora_pkt_fwd could not be started. Its text is a sentence for the user: the page shows it as it is."""

    for_user = True


class ScriptResetRunner:
    """Runs the generated GPIO scripts (without sudo)."""

    def __init__(self, workdir: Path, options: dict) -> None:
        self.workdir = workdir
        self.options = options
        self.problems: list[str] = []  # what went wrong in the last script, in words

    async def __call__(self, action: str, *args: Any) -> int:
        self.problems = []
        if action in ("start", "stop"):
            argv = ["sh", str(self.workdir / RESET_SCRIPT_NAME), action]
            timeout = float(self.options["reset_timeout_s"])
        elif action == "deep_reset":
            drain = int(args[0]) if args else int(RESET_DEFAULTS["deep_reset_drain_s"])
            argv = ["sh", str(self.workdir / RESET_SCRIPT_NAME), "deep_reset", str(drain)]
            timeout = float(self.options["deep_reset_timeout_s"]) + max(0, drain - 15)
        elif action == "power_cycle":
            argv = ["sh", str(self.workdir / POWER_CYCLE_SCRIPT_NAME)]
            timeout = float(self.options["power_cycle_timeout_s"])
        else:
            raise ValueError(f"unknown reset action '{action}'")
        proc = await asyncio.create_subprocess_exec(
            *argv, cwd=str(self.workdir), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
        try:
            out, _ = await wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
            log.error("%s timed out after %.0f s", " ".join(argv[1:]), timeout)
            self.problems.append(f"The script that resets the LoRa module did not finish within {timeout:g} s. If this "
                                 "message keeps coming back, switch the Pi off and on.")
            return -1
        except asyncio.CancelledError:
            # oeHoe stops: a script that goes on (a deep reset takes 15 s) would switch the resets under the next start,
            # which sets every pin anew
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            raise
        text = out.decode("utf-8", "replace").strip()
        if text:
            log.log(logging.WARNING if proc.returncode else logging.DEBUG, "%s: %s", " ".join(argv[1:]),
                    text.replace("\n", " | "))
        for line in text.splitlines():  # what gpio_failed() in the scripts says
            if line.startswith("ERROR: "):
                self.problems.append(line[len("ERROR: "):])
            elif line.startswith("WARNING: "):
                log.info("%s: %s", " ".join(argv[1:]), line)
        if proc.returncode != 0:
            log.warning("%s returned %s", " ".join(argv[1:]), proc.returncode)
            self.problems.append(f"The script that resets the LoRa module ended with code {proc.returncode}. The log says more.")
        return int(proc.returncode or 0)


async def _no_reset(action: str, *args: Any) -> int:
    log.debug("GPIO reset '%s' skipped (gpio_reset is off)", action)
    return 0


class PktFwdManager:
    """Starts, stops and watches lora_pkt_fwd.

    The backend owns the UDP socket. It tells the manager about the link
    through ``ready`` (set on every PULL_DATA) and the ``note_*`` methods
    (``note_pull`` for every PULL_DATA: without them the process hangs); the
    manager reports through ``on_event`` and ``on_stopped`` (called when the
    process is gone, so the backend can drop the PULL address and fail
    pending transmissions).
    """

    def __init__(
        self,
        *,
        command: Sequence[str],
        workdir: Path,
        board: dict,
        options: Optional[dict] = None,
        on_event: Optional[EventSink] = None,
        on_stopped: Optional[Callable[[], None]] = None,
        on_side_radio: Optional[Callable[[str], None]] = None,
        ready: Optional[asyncio.Event] = None,
    ) -> None:
        self.command = [str(c) for c in command]
        self.workdir = Path(workdir)
        self.board = board
        self.options = dict(DEFAULTS)
        self.options.update({k: v for k, v in (options or {}).items() if k in DEFAULTS})
        self.reset_settings = _reset_settings(board)
        self.on_event = on_event or (lambda ev: None)
        self._has_sink = on_event is not None  # then whoever takes the events writes them to the log
        self.on_stopped = on_stopped or (lambda: None)
        self.on_side_radio = on_side_radio or (lambda line: None)  # each line of SIDE_RADIO_LINES
        self.ready = ready or asyncio.Event()
        self.reset_runner: ResetRunner = (
            ScriptResetRunner(self.workdir, self.options) if self.options["gpio_reset"] else _no_reset
        )
        self.conf_path = self.workdir / CONF_NAME
        self.proc: Optional[asyncio.subprocess.Process] = None
        self.output_tail: collections.deque[str] = collections.deque(maxlen=200)
        self.last_sx1261_diag: Optional[str] = None
        self.last_radio_b_diag: Optional[str] = None
        self.last_radio_b_diag_at: Optional[float] = None
        self.radio_b_expected = False  # channel G is in the HAL configuration (radio_b_lora.enable)
        self._radio_b_warned = False
        self.overlay_id: Optional[str] = None  # what lora_pkt_fwd printed at start (hal/overlay_id.sh)
        self.started_at: Optional[float] = None
        self.last_pull_at: Optional[float] = None  # the last PULL_DATA of this process
        self.restart_times: collections.deque[float] = collections.deque()  # of the last hour, for the limit
        self._precautions: collections.deque[float] = collections.deque()  # those of them without a fault
        self.restart_total = 0
        self.last_restart_reason: Optional[str] = None
        self.last_fault_reason: Optional[str] = None  # of the last restart that was not a precaution
        self.last_exit_code: Optional[int] = None
        self.consecutive_crash_count = 0
        self.consecutive_watchdog_restarts = 0
        self.consecutive_ack_timeouts = 0
        self.zero_rx_stat_count = 0
        self.last_rx_at = time.monotonic()
        self._reader: Optional[asyncio.Task] = None
        self._watchdog: Optional[asyncio.Task] = None
        self._wake = asyncio.Event()
        self._lock = asyncio.Lock()
        self._limit_until = 0.0
        self._limit_reported = False
        self._round_end: Optional[float] = None
        self._closing = False
        self._handled_exit: Optional[asyncio.subprocess.Process] = None

    # -- files --------------------------------------------------------------

    def write_files(self, hal_conf: dict, channels: Sequence[ChannelSpec]) -> Path:
        """The files for the next start of lora_pkt_fwd, all of them or none (then this raises, and nothing changed)."""
        self.conf_path = write_runtime_files(
            self.workdir, hal_conf, self.board, channels, sleep_scale=float(self.options["gpio_sleep_scale"])
        )
        radio_b = ((hal_conf or {}).get("SX130x_conf") or {}).get("radio_b_lora") or {}
        self.radio_b_expected = bool(radio_b.get("enable"))
        return self.conf_path

    # -- state --------------------------------------------------------------

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    @property
    def pid(self) -> Optional[int]:
        return self.proc.pid if self.proc is not None else None

    def radio_b_silent_for(self, now: Optional[float] = None) -> Optional[float]:
        """Seconds without a RADIOB-DIAG line while channel G should run, once that is longer than
        ``radio_b_diag_timeout_s``; otherwise None."""
        if not (self.radio_b_expected and self.running and self.started_at is not None):
            return None
        now = time.monotonic() if now is None else now
        silent = now - (self.last_radio_b_diag_at or self.started_at)
        return silent if silent > float(self.options["radio_b_diag_timeout_s"]) else None

    def restarts_last_hour(self) -> int:
        """The restarts of the last hour that had a fault as their reason (so without those as a precaution)."""
        self._prune_restarts(time.monotonic())
        return len(self.restart_times) - len(self._precautions)

    def restart_wait_s(self, now: Optional[float] = None) -> Optional[float]:
        """Seconds until the hourly limit allows a restart again, while a restart waits for that; otherwise None."""
        if not self._limit_reported:
            return None
        now = time.monotonic() if now is None else now
        self._prune_restarts(now)
        if not self.restart_times:
            return None  # restarting is switched off
        if len(self.restart_times) < int(self.options["restart_limit_per_hour"]):
            return 0.0
        return max(0.0, 3600.0 - (now - self.restart_times[0]))

    def status(self) -> dict[str, Any]:
        silent = self.radio_b_silent_for()
        wait = self.restart_wait_s()
        return {
            "running": self.running,
            "pid": self.pid if self.running else None,
            "command": self.command,
            "uptime_s": round(time.monotonic() - self.started_at, 1) if self.running and self.started_at else None,
            "restarts_last_hour": self.restarts_last_hour(),
            "restart_total": self.restart_total,
            "restart_limit_per_hour": int(self.options["restart_limit_per_hour"]),
            # A restart is due, but the limit of an hour is reached: it comes in this many seconds.
            "restart_wait_s": round(wait) if wait is not None else None,
            "last_restart_reason": self.last_restart_reason,
            "last_restart_why": restart_reason_text(self.last_restart_reason),
            # the reason that belongs to restarts_last_hour, which leaves a restart as a precaution out
            "last_fault_why": restart_reason_text(self.last_fault_reason),
            "last_exit_code": self.last_exit_code,
            "consecutive_crashes": self.consecutive_crash_count,
            "consecutive_restarts": self.consecutive_watchdog_restarts,
            "consecutive_ack_timeouts": self.consecutive_ack_timeouts,
            # Error flags, RSSI of the moment and RX gain of the SX1261, about every 10 s.
            "sx1261_diag": self.last_sx1261_diag,
            # Channel G: mode, error flags, RSSI of the moment and counters of radio B, about every 10 s.
            "radio_b_diag": self.last_radio_b_diag,
            # Channel G should run, but radio B has given no RADIOB-DIAG line for this many seconds.
            "radio_b_silent_s": round(silent) if silent is not None else None,
            "overlay_id": self.overlay_id,
        }

    def _emit(self, kind: str, severity: str, detail: str) -> None:
        try:
            self.on_event(HealthEvent(kind, severity, detail))
        except Exception:  # pragma: no cover - a broken callback must not stop the manager
            log.exception("health event callback failed")

    # -- notifications from the backend ----------------------------------------

    def note_pull(self) -> None:
        """A PULL_DATA came in: lora_pkt_fwd sends one every keepalive_interval_s for as long as it works."""
        self.last_pull_at = time.monotonic()

    def note_rx(self, valid: bool) -> None:
        """A LoRa frame was received; ``valid`` means CRC ok."""
        self.last_rx_at = time.monotonic()
        self.zero_rx_stat_count = 0
        if valid:
            # A valid RX ends the escalation chain.
            self.consecutive_crash_count = 0
            self.consecutive_watchdog_restarts = 0

    def note_stat(self, rxnb: int, txnb: int, tx_recent: bool) -> None:
        if rxnb == 0 and (txnb > 0 or tx_recent):
            self.zero_rx_stat_count += 1
        elif rxnb > 0:
            self.zero_rx_stat_count = 0

    def note_ack_timeout(self) -> None:
        self.consecutive_ack_timeouts += 1
        self._wake.set()

    def note_ack_ok(self) -> None:
        self.consecutive_ack_timeouts = 0

    # -- start and stop -----------------------------------------------------------

    async def start(self) -> None:
        async with self._lock:
            await self._start_locked()

    async def stop(self) -> None:
        self._closing = True
        await self.stop_watchdog()
        async with self._lock:
            await self._stop_locked()

    async def _run_reset(self, action: str, *args: Any) -> None:
        """Run a GPIO script and report what went wrong in it. Not fatal: a module can start without one of its lines."""
        rc = await self.reset_runner(action, *args)
        problems = list(getattr(self.reset_runner, "problems", ()))
        if rc != 0 and not problems:
            problems.append(f"The reset of the LoRa module ({action}) returned {rc}.")
        for problem in problems:
            self._emit("gpio_reset_failed", "warning", problem)

    async def _start_locked(self) -> None:
        self._closing = False
        await self._kill_stray()
        await self._run_reset("start")
        await asyncio.sleep(float(self.reset_settings["tcxo_warmup_s"]))  # TCXO warm-up
        argv = self.command + ["-c", str(self.conf_path)]
        self.ready.clear()
        self.output_tail.clear()
        log.info("starting lora_pkt_fwd: %s", " ".join(argv))
        try:
            self.proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=str(self.workdir),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                limit=1 << 20,
            )
        except OSError as exc:
            self._emit("pktfwd_start_failed", "error", f"cannot run {argv[0]}: {exc}")
            raise PktFwdError(f"cannot run {argv[0]}: {exc}") from exc
        self.started_at = time.monotonic()
        self.last_pull_at = None
        self._limit_reported = False  # it runs again: a restart that waited for the limit is not due any more
        self.last_exit_code = None
        self.last_radio_b_diag_at = None
        self._radio_b_warned = False
        self.overlay_id = None
        self._write_pid_file(argv)
        self._reader = asyncio.create_task(self._read_stdout(self.proc), name="pktfwd-stdout")
        t0 = time.monotonic()
        ready_task = asyncio.create_task(self.ready.wait())
        exit_task = asyncio.create_task(self.proc.wait())
        try:
            done, _pending = await asyncio.wait(
                {ready_task, exit_task}, timeout=float(self.options["ready_timeout_s"]),
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            ready_task.cancel()
            exit_task.cancel()
        if self.proc.returncode is not None:
            await asyncio.wait({self._reader}, timeout=1.0)  # the last lines: they tell why
            self.last_exit_code = self.proc.returncode
            self._log_last_lines(self.proc.returncode)
            why = explain_start_failure(self.output_tail, self.proc.returncode)
            self._emit("pktfwd_start_failed", "error", why)
            self._remove_pid_file()
            raise PktFwdError(why)
        waited_ms = (time.monotonic() - t0) * 1000.0
        if self.ready.is_set():
            log.info("lora_pkt_fwd ready (PULL_DATA) after %.0f ms, pid %d", waited_ms, self.proc.pid)
            self._emit("pktfwd_started", "info", f"and was ready after {_wait_words(waited_ms / 1000.0)} (pid {self.proc.pid})")
        else:
            log.warning("lora_pkt_fwd sent no PULL_DATA within %.1f s (pid %d)", waited_ms / 1000.0, self.proc.pid)
            self._emit("pktfwd_ready_timeout", "warning",
                       f"lora_pkt_fwd runs (pid {self.proc.pid}) but gave no sign of life within "
                       f"{_wait_words(waited_ms / 1000.0)}; transmitting waits for it")
        self.last_rx_at = time.monotonic()
        self.zero_rx_stat_count = 0
        self.consecutive_ack_timeouts = 0

    def _log_last_lines(self, code: int) -> None:
        """What lora_pkt_fwd wrote last, as it is: for the log, not for the page."""
        log.warning("lora_pkt_fwd exited with code %s; its last lines: %s", code, " | ".join(list(self.output_tail)[-8:]))

    async def _stop_locked(self) -> None:
        proc = self.proc
        if proc is not None and proc.returncode is None:
            log.info("stopping lora_pkt_fwd (pid %d)", proc.pid)
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
            how = "by oeHoe itself"
            try:
                await wait_for(proc.wait(), float(self.options["stop_timeout_s"]))
            except asyncio.TimeoutError:
                log.warning("lora_pkt_fwd did not stop within %.0f s, killing it", float(self.options["stop_timeout_s"]))
                how = f"by force: it did not stop within {_wait_words(float(self.options['stop_timeout_s']))}"
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                with contextlib.suppress(asyncio.TimeoutError):
                    await wait_for(proc.wait(), float(self.options["kill_timeout_s"]))
            self.last_exit_code = code = proc.returncode
            log.info("lora_pkt_fwd stopped (pid %d, exit code %s)", proc.pid, code)
            # The page gets the exit code only when it says something: 0 and the signals of oeHoe itself are the normal end.
            usual = code in (None, 0, -signal.SIGTERM, -signal.SIGKILL)
            self._emit("pktfwd_stopped", "info", f"{how} (pid {proc.pid}{'' if usual else f', exit code {code}'})")
        if self._reader is not None:
            # asyncio.wait: when stop() cancels a restart of the watchdog that waits here, the cancellation must end that
            # restart (it was dropped here: the watchdog then went on and stop() waited for it forever), not the reader.
            _, pending = await asyncio.wait({self._reader}, timeout=READER_END_S)
            for reader in pending:
                reader.cancel()
            self._reader = None
        self._remove_pid_file()
        self.ready.clear()
        self._notify_stopped()

    def _notify_stopped(self) -> None:
        try:
            self.on_stopped()
        except Exception:  # pragma: no cover
            log.exception("on_stopped callback failed")

    async def _read_stdout(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdout is not None
        while True:
            try:
                raw = await proc.stdout.readline()
            except (ValueError, asyncio.LimitOverrunError):
                raw = await proc.stdout.read(65536)
            if not raw:
                break
            line = raw.decode("utf-8", "replace").rstrip()
            if not line:
                continue
            if line.startswith(SIDE_RADIO_LINES):
                try:
                    self.on_side_radio(line)
                except Exception:  # what the page shows may never stop the reader
                    log.exception("a line of the side radio could not be used")
                if line.startswith(SPECTRUM_LINE):
                    continue  # a sweep every few seconds, with all its levels: nothing for the log
            self.output_tail.append(line)
            if line.startswith(SIDE_DIAG_LINE):
                self.last_sx1261_diag = line
            elif line.startswith("RADIOB-DIAG:"):
                self.last_radio_b_diag = line
                self.last_radio_b_diag_at = time.monotonic()
            elif (m := _RE_OVERLAY_ID.search(line)) is not None:
                self.overlay_id = m.group(1)
            event = parse_health_line(line)
            if event is not None:
                self._emit(event.kind, event.severity, event.detail)
            if event is not None and self._has_sink:
                log.debug("pkt_fwd: %s", line)  # in the log as that event already
            elif "ERROR" in line:
                log.warning("pkt_fwd: %s", line)
            elif "WARNING" in line:
                log.info("pkt_fwd: %s", line)
            else:
                log.debug("pkt_fwd: %s", line)
        with contextlib.suppress(Exception):
            await proc.wait()
        if not self._closing:
            self._wake.set()

    # -- PID file -------------------------------------------------------------------

    @property
    def pid_file(self) -> Path:
        return self.workdir / PID_FILE_NAME

    def _write_pid_file(self, argv: Sequence[str]) -> None:
        # The argv we started with: /proc/<pid>/cmdline can still be empty
        # right after the spawn, and is exactly this argv after the exec.
        if self.proc is None:
            return
        with contextlib.suppress(OSError):
            _write_atomic(self.pid_file, json.dumps({"pid": self.proc.pid, "cmdline": list(argv)}) + "\n")

    def _remove_pid_file(self) -> None:
        with contextlib.suppress(OSError):
            self.pid_file.unlink()

    async def _kill_stray(self) -> None:
        """Stop a lora_pkt_fwd left behind by an earlier run of this backend."""
        try:
            info = json.loads(self.pid_file.read_text(encoding="utf-8"))
            pid = int(info["pid"])
            recorded = list(info.get("cmdline") or [])
        except (OSError, ValueError, KeyError, TypeError):
            return
        if self.proc is not None and self.proc.pid == pid and self.proc.returncode is None:
            return
        current = _proc_cmdline(pid)
        if not current or current != recorded:
            self._remove_pid_file()
            return
        log.warning("stopping stray lora_pkt_fwd from an earlier run (pid %d)", pid)
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGTERM)
        for _ in range(50):
            if _proc_cmdline(pid) != recorded:
                break
            await asyncio.sleep(0.1)
        else:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGKILL)
        self._remove_pid_file()

    # -- restart and watchdog ---------------------------------------------------------

    def _prune_restarts(self, now: float) -> None:
        for times in (self.restart_times, self._precautions):
            while times and now - times[0] >= 3600.0:
                times.popleft()

    async def restart(self, reason: str, escalate: bool = False, precaution: bool = False) -> bool:
        """Restart lora_pkt_fwd, with a power cycle or (escalated) a deep reset.

        ``precaution``: nothing is known to be wrong (a long silence on the air). Such a restart is information and
        not a warning, never grows into a deep reset, and is left out of ``restarts_last_hour``.

        Returns False if the hourly limit stopped the restart.
        """
        async with self._lock:
            return await self._restart_locked(reason, escalate, precaution)

    async def _restart_locked(self, reason: str, escalate: bool, precaution: bool = False) -> bool:
        now = time.monotonic()
        self._prune_restarts(now)
        limit = int(self.options["restart_limit_per_hour"])
        if len(self.restart_times) >= limit:
            if not self._limit_reported:
                # Once for as long as the limit holds: the watchdog asks again after every restart_cooldown_s.
                self._limit_reported = True
                why = restart_reason_text(reason)
                if self.restart_times:
                    minutes = max(1, math.ceil((3600.0 - (now - self.restart_times[0])) / 60.0))
                    detail = (f"{why}, but lora_pkt_fwd was restarted {len(self.restart_times)} times in the last hour "
                              f"already, as often as oeHoe does that by itself. oeHoe tries again in about {minutes} min. "
                              "If this goes on, check the LoRa module and its power supply")
                else:
                    detail = f"{why}, and restarting it is switched off (restart_limit_per_hour is {limit})"
                log.info("restart of lora_pkt_fwd held back: reason=%s restarts_last_hour=%d limit=%d",
                         reason, len(self.restart_times), limit)
                self._emit("pktfwd_restart_limit", "error", detail)
            self._limit_until = now + float(self.options["restart_cooldown_s"])
            return False
        self._limit_reported = False
        quiet_s = now - self.last_rx_at
        self.restart_times.append(now)
        self.restart_total += 1
        self.last_restart_reason = reason
        if precaution:
            self._precautions.append(now)
            escalate = False
            quiet = f"{quiet_s / 3600.0:.1f} h" if quiet_s >= 3600.0 else f"{quiet_s:.0f} s"
            self._emit(
                "pktfwd_restart", "info",
                f"nothing was received for {quiet}, which can also be a quiet channel: restarting lora_pkt_fwd as a "
                f"precaution (restarts: {self.restart_total} since oeHoe started)",
            )
        else:
            self.last_fault_reason = reason
            self.consecutive_watchdog_restarts += 1
            if not escalate and self.consecutive_watchdog_restarts >= int(self.options["escalation_threshold"]):
                escalate = True  # back-to-back restarts without valid RX
        # The deep reset in words: what happens to the module, and nothing when oeHoe does not reset it at all here.
        drain = int(self.reset_settings["deep_reset_drain_s"])
        held = None
        if escalate and self.reset_runner is not _no_reset:
            switch = hal_config.has_gpio_line(self.board, "power_enable")  # else the script holds the resets
            held = f"{'switched off' if switch else 'in reset'} for {drain} s"
        # The names of the code stay in the log, for a search; the page gets the same in words.
        log.info("restart of lora_pkt_fwd: reason=%s escalate=%s precaution=%s restarts_last_hour=%d total=%d consecutive=%d",
                 reason, escalate, precaution, self.restarts_last_hour(), self.restart_total,
                 self.consecutive_watchdog_restarts)
        if not precaution:
            how = f" after keeping the LoRa module {held}, as the restart before did not help" if held else ""
            self._emit(
                "pktfwd_restart", "warning",
                f"{restart_reason_text(reason)}: restarting it{how} (restarts: {self.restarts_last_hour()} in the last "
                f"hour, {self.restart_total} since oeHoe started)",
            )
        await self._stop_locked()
        if escalate:
            if held:
                self._emit("sx1261_deep_reset", "warning", f"the LoRa module is kept {held} before lora_pkt_fwd starts again")
            await self._run_reset("deep_reset", drain)
        else:
            await self._run_reset("power_cycle")
        try:
            await self._start_locked()
        except PktFwdError as exc:
            log.error("restart of lora_pkt_fwd failed: %s", exc)
            self._wake.set()  # the watchdog sees the dead process at its next round
            return True
        self.last_rx_at = time.monotonic()
        self.zero_rx_stat_count = 0
        return True

    def start_watchdog(self) -> None:
        if self._watchdog is None or self._watchdog.done():
            self._round_end = None
            self._watchdog = asyncio.create_task(self._watchdog_loop(), name="pktfwd-watchdog")

    async def stop_watchdog(self) -> None:
        task, self._watchdog = self._watchdog, None
        if task is not None:
            task.cancel()
            # asyncio.wait, not "await task": a cancellation of the caller must end the caller. It was dropped here together
            # with that of the watchdog: a change of the channels that was stopped then went on and started lora_pkt_fwd.
            await asyncio.wait({task})

    async def _watchdog_loop(self) -> None:
        interval = float(self.options["watchdog_interval_s"])
        while True:
            try:
                await wait_for(self._wake.wait(), interval)
            except asyncio.TimeoutError:
                pass
            self._wake.clear()
            if self._closing:
                continue
            try:
                await self._watchdog_round()
            except asyncio.CancelledError:
                raise
            except Exception:  # pragma: no cover - keep watching whatever happens
                log.exception("watchdog round failed")

    async def _watchdog_round(self) -> None:
        now = time.monotonic()
        late = now - self._round_end if self._round_end is not None else 0.0
        try:
            await self._watchdog_checks(now, late)
        finally:
            self._round_end = time.monotonic()

    async def _watchdog_checks(self, now: float, late: float) -> None:
        if now < self._limit_until:
            return
        proc = self.proc
        if proc is None:
            return
        if proc.returncode is not None:
            # The process has exited. Report each
            # exit once, also when the hourly limit postpones the restart.
            if self._handled_exit is not proc:
                self._handled_exit = proc
                code = proc.returncode
                self.last_exit_code = code
                self._log_last_lines(code)
                self._emit("pktfwd_exit", "error",
                           f"lora_pkt_fwd stopped by itself (exit code {code}). The log shows its last lines.")
                self._notify_stopped()
                self.consecutive_crash_count += 1
            escalate = self.consecutive_crash_count >= int(self.options["escalation_threshold"])
            await self.restart("process_exit", escalate=escalate)
            return
        if late > 2.0 * float(self.options["watchdog_interval_s"]) + STALL_SLACK_S:
            # This program itself stood still. What lora_pkt_fwd sent and wrote in that time is still unread, so this
            # round judges nothing that goes by the clock.
            log.info("the watchdog came %.0f s late: it judges lora_pkt_fwd at its next round",
                     late - float(self.options["watchdog_interval_s"]))  # late: since the round before, wait included
            return
        limit = float(self.options["keepalive_timeout_s"])
        since = self.last_pull_at if self.last_pull_at is not None else self.started_at
        if limit > 0 and since is not None and now - since > limit:
            # The process lives but no longer talks. On a node that only receives, nothing else shows that.
            log.info("no keep-alive (PULL_DATA) from lora_pkt_fwd for %.0f s%s", now - since,
                     "" if self.last_pull_at is not None else " since its start")
            await self.restart("no_keepalive")
            return
        silent = self.radio_b_silent_for(now)
        if silent is None:
            self._radio_b_warned = False
        elif not self._radio_b_warned:
            # Channel G receives nothing; a restart would not help (an old lora_pkt_fwd, or radio B not free).
            self._radio_b_warned = True
            self._emit(
                "radio_b_silent", "warning",
                f"channel G (radio B): no RADIOB-DIAG line from lora_pkt_fwd for {silent:.0f} s, so channel G "
                f"receives nothing: an old lora_pkt_fwd without channel G ({self.overlay_id or 'no overlay id'}), "
                "or the HAL switched channel G off (an ERROR line of channel G gives the reason)",
            )
        if self.consecutive_ack_timeouts >= int(self.options["ack_timeout_restart_threshold"]):
            # Detection 5: post-TX ACKs stopped coming.
            count = self.consecutive_ack_timeouts
            self.consecutive_ack_timeouts = 0
            log.warning("%d post-TX ACK time-outs in a row, restarting lora_pkt_fwd", count)
            await self.restart("ack_timeout")
            return
        if self.zero_rx_stat_count >= int(self.options["zero_rx_stat_windows"]):
            # Detection 1: stat windows with rxnb=0 while transmitting.
            await self.restart("stat_monitor")
            return
        rx_limit = float(self.options["rx_timeout_s"])
        if rx_limit > 0 and now - self.last_rx_at > rx_limit:
            # Detection 3: no RX at all, for hours. A quiet channel looks the same, so this one is gentle.
            await self.restart("rx_timeout", precaution=True)
            return


def _proc_cmdline(pid: int) -> list[str]:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return []
    return [part.decode("utf-8", "replace") for part in raw.split(b"\x00") if part]
