#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Installs the oeHoe addon next to an official OpenHop, on Raspberry Pi OS.
#
# Install OpenHop itself first, the OpenHop way
# (github.com/openhop-dev/openhop_repeater, "sudo bash manage.sh install").
# This script does not touch any OpenHop file. It only writes the radios
# block in /etc/openhop_repeater/config.yaml, after making a backup.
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
    if [[ "$(readlink "/proc/$pid/exe" 2>/dev/null)" != "$PREFIX/bin/lora_pkt_fwd" ]]; then
        fail "another lora_pkt_fwd is running on this Pi (pid $pid). Use a clean Raspberry Pi OS installation with the official OpenHop; oeHoe drives the concentrator itself."
    fi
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
    warn "edit the channel plan in $ETC/config.yaml before starting the service, then run 'oehoe-radio check'"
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

# Put "key=value" in config.txt, before the first [section], so it applies to every model.
boot_set() {
    local key="$1" value="$2" comment="$3"
    if grep -q "^${key}=${value}\$" "$BOOT_CONFIG"; then
        return 0
    fi
    if [[ $DRY_RUN -eq 1 ]]; then
        echo "+ $BOOT_CONFIG: ${key}=${value}"
        REBOOT_REQUIRED=1
        return 0
    fi
    if grep -q "^${key}=" "$BOOT_CONFIG"; then
        sed -i "s|^${key}=.*|${key}=${value}|" "$BOOT_CONFIG"
    elif grep -q '^\[' "$BOOT_CONFIG"; then
        sed -i "0,/^\[/{s|^\[|# ${comment}\n${key}=${value}\n\n[|}" "$BOOT_CONFIG"
    else
        printf '\n# %s\n%s=%s\n' "$comment" "$key" "$value" >> "$BOOT_CONFIG"
    fi
    REBOOT_REQUIRED=1
}

# Settings for one family of models only, such as core_freq_min=500 for a Pi 4: in a
# [section] at the end of config.txt. The same code as the plugin's setup
# (MODEL_BOOT_SETTINGS in oehoe/plugin/setup.py); an older line of oeHoe for every
# model moves into that section.
boot_set_for_models() {
    local rc=0
    python3 -I - "$SRC" "$BOOT_CONFIG" "$DRY_RUN" <<'PY' || rc=$?
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from oehoe.plugin.setup import MODEL_BOOT_SETTINGS, boot_set_for_model, replace_file, set_in_section
config, dry_run = Path(sys.argv[2]), sys.argv[3] == "1"
text = config.read_text(encoding="utf-8")
changed_any = False
for section, key, value, comment in MODEL_BOOT_SETTINGS:
    already = set_in_section(text, section, key, value)
    text, changed = boot_set_for_model(text, section, key, value, comment)
    if changed:
        changed_any = True
        if already:
            print(f"- {config}: oeHoe's old {key}={value} for every model (under [{section}] it was already set)")
        else:
            print(f"+ {config}: {key}={value} under [{section}] (only for those models)")
if changed_any and not dry_run:
    replace_file(config, text)  # next to the file, then renamed over it: a full disk leaves it whole
sys.exit(10 if changed_any else 0)
PY
    case $rc in
        0) ;;
        10) REBOOT_REQUIRED=1 ;;
        *) warn "could not put the settings for one family of models in $BOOT_CONFIG" ;;
    esac
}

if [[ $TUNE_SYSTEM -eq 1 ]]; then
    info "System settings for SPI, I2C, watchdog and journald"
    if [[ -f "$BOOT_CONFIG" ]]; then
        # One copy of config.txt as it was before oeHoe; up to 0.17.2 it was named .voor-oehoe.
        if [[ $DRY_RUN -eq 0 && ! -f "$BACKUPS/config.txt.before-oehoe" && ! -f "$BACKUPS/config.txt.voor-oehoe" ]]; then
            cp "$BOOT_CONFIG" "$BACKUPS/config.txt.before-oehoe"
        fi
        boot_set dtparam=spi on "oehoe: SPI for the concentrator"
        boot_set dtparam=i2c_arm on "oehoe: I2C for the concentrator temperature sensor"
        boot_set gpu_mem 16 "oehoe: minimal GPU memory, the Pi runs headless"
        boot_set_for_models
    else
        warn "no config.txt found; enable SPI and I2C yourself"
    fi
    # spidev.bufsiz is no longer needed: every SPI message of the HAL fits the
    # default buffer of 4096 bytes.
    if [[ $DRY_RUN -eq 1 ]]; then
        echo "+ /etc/modprobe.d/oehoe-spi-bcm2835.conf"
        echo "+ /etc/modules-load.d/oehoe.conf (i2c-dev, bcm2835_wdt)"
        echo "+ /etc/systemd/system.conf.d/oehoe-watchdog.conf, /etc/systemd/journald.conf.d/zz-oehoe.conf"
    else
        echo "options spi_bcm2835 polling_limit_us=250" > /etc/modprobe.d/oehoe-spi-bcm2835.conf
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

CONFIG_OK=1
if [[ $DRY_RUN -eq 0 ]]; then
    if ! "$PREFIX/venv/bin/oehoe-radio" check --config "$ETC/config.yaml"; then
        CONFIG_OK=0
        warn "the channel plan in $ETC/config.yaml is not valid yet; the service only starts once it is"
    fi
fi

if [[ $APPLY_OPENHOP -eq 1 && $CONFIG_OK -eq 1 ]]; then
    info "Writing the radio settings into the OpenHop configuration (with a backup, only when something changes)"
    run systemctl stop openhop-repeater.service
    run "$PREFIX/venv/bin/oehoe-radio" apply-openhop-config --config "$ETC/config.yaml" \
        --openhop-config "$OPENHOP_CONFIG" --backup-dir "$BACKUPS"
fi

if [[ $REBOOT_REQUIRED -eq 1 ]]; then
    info "Done. Reboot the Pi (sudo reboot): the boot settings for SPI and I2C have changed."
    info "After the reboot oehoe-radio and OpenHop start by themselves."
elif [[ $CONFIG_OK -eq 1 ]]; then
    run systemctl restart oehoe-radio.service
    run systemctl start openhop-repeater.service
    info "Done. State: oehoe-radio status, and: journalctl -u oehoe-radio -f"
else
    info "Done, but the service was not started. Edit $ETC/config.yaml and run:"
    info "  sudo $PREFIX/venv/bin/oehoe-radio check && sudo $PREFIX/venv/bin/oehoe-radio apply-openhop-config"
    info "  sudo systemctl restart oehoe-radio openhop-repeater"
fi
