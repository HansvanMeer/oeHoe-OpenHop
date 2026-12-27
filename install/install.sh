#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Installs the oeHoe addon next to an official OpenHop, on Raspberry Pi OS.
#
# Install OpenHop itself first, the OpenHop way
# (github.com/openhop-dev/openhop_repeater, "sudo bash manage.sh install").
# This script does not touch any OpenHop file but /etc/openhop_repeater/config.yaml.
# There it writes, after making a backup, only the radio part, oeHoe's own sensors
# and, on a board with a GPS, the GPS source.
#
# Usage (from an unpacked copy of this repository on the Pi):
#   sudo ./install/install.sh [--board sensecap_m1] [options]
#
# Options:
#   --board NAME            board profile (default sensecap_m1)
#   --no-openhop-config     do not write OpenHop's radios block
#   --no-system-tuning      do not touch boot and system settings
#   --skip-hal              do not (re)build lora_pkt_fwd
#   --dry-run               only show what would happen
#   --help                  this text
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PREFIX=/opt/oehoe
ETC=/etc/oehoe
STATE=/var/lib/oehoe
BACKUPS=/var/backups/oehoe
SVC_USER=oehoe
UNIT=/etc/systemd/system/oehoe-radio.service
OPENHOP_DIR=/opt/openhop_repeater
OPENHOP_CONFIG=/etc/openhop_repeater/config.yaml
REBOOT_STAMP=/run/oehoe-reboot  # there from a change that needs a reboot until that reboot (oehoe/plugin/setup.py)

BOARD=sensecap_m1
APPLY_OPENHOP=1
TUNE_SYSTEM=1
BUILD_HAL=1
DRY_RUN=0
REBOOT_REQUIRED=0

while [[ $# -gt 0 ]]; do
    case "$1" in
        --board) BOARD="$2"; shift 2 ;;
        --no-openhop-config) APPLY_OPENHOP=0; shift ;;
        --no-system-tuning) TUNE_SYSTEM=0; shift ;;
        --skip-hal) BUILD_HAL=0; shift ;;
        --dry-run) DRY_RUN=1; shift ;;
        --help|-h) awk 'NR > 3 { if (!/^#/) exit; sub(/^# ?/, ""); print }' "$0"; exit 0 ;;
        *) echo "Unknown option: $1 (see --help)" >&2; exit 2 ;;
    esac
done

info() { echo "==> $*"; }
warn() { echo "WARNING: $*" >&2; }
fail() { echo "ERROR: $*" >&2; exit 1; }
run() {
    if [[ $DRY_RUN -eq 1 ]]; then
        echo "+ $*"
    else
        "$@"
    fi
}

# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------
if [[ $DRY_RUN -eq 0 && $EUID -ne 0 ]]; then
    fail "run this script with sudo"
fi
if [[ ! -f "$SRC/oehoe/boards/$BOARD.yaml" ]]; then
    fail "board profile '$BOARD' does not exist (see $SRC/oehoe/boards/)"
fi
if [[ -f /etc/os-release ]]; then
    # shellcheck disable=SC1091
    . /etc/os-release
    info "System: ${PRETTY_NAME:-unknown} ($(uname -m))"
fi
# Another program must not drive the concentrator: no lora_pkt_fwd other than oeHoe's own.
for pid in $(pgrep -x lora_pkt_fwd 2>/dev/null); do
    exe="$(readlink "/proc/$pid/exe" 2>/dev/null)" || continue  # it has stopped meanwhile
    exe="${exe% (deleted)}"  # still running from before an update that replaced the file
    case "$exe" in
        "$PREFIX/bin/lora_pkt_fwd") ;;
        */plugins/oehoe/*)
            fail "oeHoe already runs on this Pi as a plugin of OpenHop, and the plugin and the service cannot run together. In OpenHop, open Plugins and choose Disable at oeHoe. Then run this script again." ;;
        *)
            fail "another lora_pkt_fwd is running on this Pi (pid $pid, $exe). Use a clean Raspberry Pi OS installation with the official OpenHop; oeHoe drives the concentrator itself." ;;
    esac
done
if [[ ! -d "$OPENHOP_DIR" ]] || ! systemctl cat openhop-repeater.service >/dev/null 2>&1; then
    fail "the official OpenHop was not found. Install it first:
    git clone https://github.com/openhop-dev/openhop_repeater.git
    cd openhop_repeater && sudo bash manage.sh install
and then run this script again."
fi
info "OpenHop found in $OPENHOP_DIR"

# ---------------------------------------------------------------------------
# Packages, user and files
# ---------------------------------------------------------------------------
info "Installing required packages"
run apt-get update -qq
run apt-get install -y -qq build-essential git rsync python3-venv python3-dev i2c-tools

info "Service user $SVC_USER"
if ! id "$SVC_USER" >/dev/null 2>&1; then
    run useradd --system --home-dir "$STATE" --shell /usr/sbin/nologin "$SVC_USER"
fi
for grp in spi gpio i2c dialout; do
    if getent group "$grp" >/dev/null; then
        run usermod -a -G "$grp" "$SVC_USER"
    fi
done

info "Files to $PREFIX"
run install -d -m 0755 "$PREFIX" "$PREFIX/bin" "$PREFIX/hal" "$PREFIX/src"
run rsync -a --delete --delete-excluded --exclude .git --exclude bronnen --exclude build --exclude '__pycache__' --exclude '*.egg-info' "$SRC/" "$PREFIX/src/"
run install -m 0755 "$SRC/oehoe/plugin/oehoe-tune.sh" "$PREFIX/bin/oehoe-tune.sh"

info "Python environment in $PREFIX/venv"
if [[ ! -x "$PREFIX/venv/bin/python" ]]; then
    run python3 -m venv "$PREFIX/venv"
fi
run env PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 "$PREFIX/venv/bin/pip" install -q --no-cache-dir --upgrade pip
run env PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 "$PREFIX/venv/bin/pip" install -q --no-cache-dir "$PREFIX/src"

if [[ $BUILD_HAL -eq 1 ]]; then
    info "Building the SX1302 HAL and lora_pkt_fwd (with the oeHoe overlay)"
    run "$PREFIX/src/hal/build.sh" --build-dir "$PREFIX/hal/build" --out "$PREFIX/bin"
fi

info "Configuration in $ETC"
run install -d -m 0755 "$ETC"
if [[ ! -f "$ETC/config.yaml" ]]; then
    if [[ $DRY_RUN -eq 1 ]]; then
        echo "+ create $ETC/config.yaml from install/config.example.yaml (board: $BOARD)"
    else
        sed "s/^board: .*/board: $BOARD/" "$SRC/install/config.example.yaml" > "$ETC/config.yaml"
        chown root:"$SVC_USER" "$ETC/config.yaml"
        chmod 0640 "$ETC/config.yaml"
    fi
    warn "edit the channel plan in $ETC/config.yaml before starting the service, then run: sudo $PREFIX/venv/bin/oehoe-radio check"
else
    info "$ETC/config.yaml already exists; not overwritten"
fi
run install -d -m 0750 -o "$SVC_USER" -g "$SVC_USER" "$STATE"
run install -d -m 0750 "$BACKUPS"

# ---------------------------------------------------------------------------
# System settings for the SenseCAP M1
# ---------------------------------------------------------------------------
BOOT_CONFIG=/boot/firmware/config.txt
[[ -f "$BOOT_CONFIG" ]] || BOOT_CONFIG=/boot/config.txt
CMDLINE=/boot/firmware/cmdline.txt
[[ -f "$CMDLINE" ]] || CMDLINE=/boot/cmdline.txt

# What the board needs in config.txt and cmdline.txt, with the code of the plugin's setup (oehoe/plugin/setup.py):
# SPI and I2C, a fixed core clock on a Pi 4 (in a [section], as a Pi 3 keeps its own) and, on a board with a GPS, the
# UART without a serial console on it. That code keeps one copy of each file as it was before oeHoe in $BACKUPS, and
# puts a new file on the card before it takes the place of the old one: a power cut or a full card leaves a whole file.
boot_files() {
    local rc=0 python="$PREFIX/venv/bin/python"
    [[ -x "$python" ]] || python=python3  # a dry run on a Pi without oeHoe
    "$python" -I - "$SRC" "$ETC/config.yaml" "$BOARD" "$BOOT_CONFIG" "$CMDLINE" "$BACKUPS" \
        "$REBOOT_STAMP" "$DRY_RUN" <<'PY' || rc=$?
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
try:
    import yaml
except ImportError:  # only in a dry run: the environment of oeHoe has it
    sys.exit("The Python of this Pi lacks PyYAML (sudo apt install python3-yaml).")
from oehoe.plugin.setup import service_boot_files
settings, board, config, cmdline, backups, stamp, dry_run = sys.argv[2:]
sys.exit(service_boot_files(Path(settings), board, Path(config), Path(cmdline), Path(backups), Path(stamp),
                            dry_run=dry_run == "1"))
PY
    case $rc in
        0) ;;
        10) REBOOT_REQUIRED=1 ;;
        *) if [[ $DRY_RUN -eq 1 ]]; then
               warn "this dry run cannot say what would change in $BOOT_CONFIG (see above)"
           else
               fail "the boot settings are not complete (see above). OpenHop was not touched and runs as before. Solve it and run this script again."
           fi ;;
    esac
}

if [[ $TUNE_SYSTEM -eq 1 ]]; then
    info "System settings for SPI, I2C, watchdog and journald"
    if [[ -f "$BOOT_CONFIG" ]]; then
        boot_files
    else
        warn "no config.txt found; enable SPI and I2C yourself"
    fi
    # spidev.bufsiz is no longer needed: every SPI message of the HAL fits the
    # default buffer of 4096 bytes.
    # polling_limit_us of spi_bcm2835 stays at the default of the kernel: with the 250 that oeHoe set up to
    # 0.17.5, reads of 96 bytes and more could come back with the bytes of an earlier read (see oehoe-tune.sh).
    if [[ -f /etc/modprobe.d/oehoe-spi-bcm2835.conf ]]; then
        run rm -f /etc/modprobe.d/oehoe-spi-bcm2835.conf
    fi
    if [[ $DRY_RUN -eq 1 ]]; then
        echo "+ /etc/modules-load.d/oehoe.conf (i2c-dev, bcm2835_wdt)"
        echo "+ /etc/systemd/system.conf.d/oehoe-watchdog.conf, /etc/systemd/journald.conf.d/zz-oehoe.conf"
    else
        printf 'i2c-dev\nbcm2835_wdt\n' > /etc/modules-load.d/oehoe.conf
        install -d /etc/systemd/system.conf.d /etc/systemd/journald.conf.d
        install -m 0644 "$SRC/install/system/oehoe-watchdog.conf" /etc/systemd/system.conf.d/oehoe-watchdog.conf
        install -m 0644 "$SRC/install/system/zz-oehoe.conf" /etc/systemd/journald.conf.d/zz-oehoe.conf
        systemctl restart systemd-journald || true
        systemctl daemon-reexec || true
    fi
fi

# ---------------------------------------------------------------------------
# Service and OpenHop
# ---------------------------------------------------------------------------
info "Service oehoe-radio"
run install -m 0644 "$SRC/install/oehoe-radio.service" "$UNIT"
run systemctl daemon-reload
run systemctl enable oehoe-radio.service

# Set by an earlier run of this script, or by the plugin, and the Pi was not rebooted since.
if [[ -e "$REBOOT_STAMP" ]]; then
    REBOOT_REQUIRED=1
fi

CONFIG_OK=1
if [[ $DRY_RUN -eq 0 ]]; then
    if ! "$PREFIX/venv/bin/oehoe-radio" check --config "$ETC/config.yaml"; then
        CONFIG_OK=0
        warn "the channel plan in $ETC/config.yaml is not valid yet; the service only starts once it is"
    fi
fi

if [[ $APPLY_OPENHOP -eq 1 && $CONFIG_OK -eq 1 ]]; then
    info "Writing the radio settings into the OpenHop configuration (with a backup, only when something changes)"
    if [[ $DRY_RUN -eq 0 ]]; then
        # Whatever happens from here on, also when you stop this script: OpenHop runs again when it ends.
        trap 'systemctl start openhop-repeater.service || true' EXIT
    fi
    run systemctl stop openhop-repeater.service
    if ! run "$PREFIX/venv/bin/oehoe-radio" apply-openhop-config --config "$ETC/config.yaml" \
            --openhop-config "$OPENHOP_CONFIG" --backup-dir "$BACKUPS"; then
        # Nothing was written: OpenHop goes on as it was, and is not left stopped.
        systemctl start openhop-repeater.service || true
        fail "the radio settings could not be written into $OPENHOP_CONFIG (see above); it is as it was, and OpenHop runs again. oehoe-radio is installed but not started. Solve it and run this script again."
    fi
fi

if [[ $CONFIG_OK -eq 0 ]]; then
    info "Installed, but oehoe-radio was not (re)started: the channel plan is not valid yet (see above)."
    info "Edit $ETC/config.yaml and run:"
    info "  sudo $PREFIX/venv/bin/oehoe-radio check && sudo $PREFIX/venv/bin/oehoe-radio apply-openhop-config"
    if [[ $REBOOT_REQUIRED -eq 1 ]]; then
        info "  sudo reboot  (the boot settings for SPI and I2C have changed too)"
    else
        info "  sudo systemctl restart oehoe-radio openhop-repeater"
    fi
elif [[ $REBOOT_REQUIRED -eq 1 ]]; then
    run systemctl start openhop-repeater.service || true  # its web page need not wait for the reboot
    info "Done. Reboot the Pi (sudo reboot): the boot settings for SPI and I2C have changed."
    info "After the reboot oehoe-radio and OpenHop start by themselves."
else
    RADIO_OK=1
    run systemctl restart oehoe-radio.service || RADIO_OK=0
    run systemctl start openhop-repeater.service
    if [[ $RADIO_OK -eq 0 ]]; then
        fail "oehoe-radio is installed but does not start. OpenHop runs, without a radio until it does. The reason is at the end of its log: sudo journalctl -u oehoe-radio -n 30 --no-pager. Once that is solved: sudo systemctl restart oehoe-radio"
    fi
    info "Done. State: sudo $PREFIX/venv/bin/oehoe-radio status, and the log: sudo journalctl -u oehoe-radio -f"
fi
