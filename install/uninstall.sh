#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Removes the oeHoe addon and gives OpenHop its own radio settings back.
#
# Usage:
#   sudo ./install/uninstall.sh [--purge] [--revert-system] [--keep-openhop-config]
#
# Options:
#   --keep-openhop-config   leave radios, fabric and oeHoe's sensors in OpenHop's config.yaml as they are
#   --purge                 also remove /etc/oehoe and /var/lib/oehoe (backups in /var/backups/oehoe stay)
#   --revert-system         also remove the system drop-ins (modprobe, modules-load, watchdog, journald)
#                           and the tuning at boot of "oehoe-plugin setup" (not with the plugin on this Pi)
#   --help                  this text
#
# Boot settings in config.txt and cmdline.txt (SPI, I2C, core_freq_min,
# gpu_mem, spidev.bufsiz, the UART for a GPS) are left in place; the originals
# are in /var/backups/oehoe/*.before-oehoe (up to 0.17.2: *.voor-oehoe), or next
# to these files when "oehoe-plugin setup" was the first to change them.
set -euo pipefail

PREFIX=/opt/oehoe
ETC=/etc/oehoe
STATE=/var/lib/oehoe
BACKUPS=/var/backups/oehoe
UNIT=/etc/systemd/system/oehoe-radio.service
OPENHOP_CONFIG=/etc/openhop_repeater/config.yaml

PURGE=0
REVERT_SYSTEM=0
RESTORE_OPENHOP=1

while [[ $# -gt 0 ]]; do
    case "$1" in
        --purge) PURGE=1; shift ;;
        --revert-system) REVERT_SYSTEM=1; shift ;;
        --keep-openhop-config) RESTORE_OPENHOP=0; shift ;;
        --help|-h) awk 'NR > 3 { if (!/^#/) exit; sub(/^# ?/, ""); print }' "$0"; exit 0 ;;
        *) echo "Unknown option: $1 (see --help)" >&2; exit 2 ;;
    esac
done

info() { echo "==> $*"; }
warn() { echo "WARNING: $*" >&2; }

if [[ $EUID -ne 0 ]]; then
    echo "ERROR: run this script with sudo" >&2
    exit 1
fi

info "Stopping oehoe-radio"
systemctl disable --now oehoe-radio.service 2>/dev/null || true

if [[ $RESTORE_OPENHOP -eq 1 && -f "$OPENHOP_CONFIG" ]]; then
    if [[ -x "$PREFIX/venv/bin/oehoe-radio" ]]; then
        info "Restoring OpenHop's radio settings (radios, fabric) and removing oeHoe's sensors"
        # Also when you stop this script halfway: OpenHop runs again when it ends.
        trap 'systemctl start openhop-repeater.service 2>/dev/null || true' EXIT
        systemctl stop openhop-repeater.service 2>/dev/null || true
        if ! "$PREFIX/venv/bin/oehoe-radio" restore-openhop-config --openhop-config "$OPENHOP_CONFIG" --backup-dir "$BACKUPS"; then
            warn "restoring failed; OpenHop's config.yaml was not changed. Backups: $BACKUPS"
            warn "if OpenHop still has the radios of oeHoe, choose its own radio in OpenHop (Configuration, Radio Hardware)"
        fi
        systemctl start openhop-repeater.service 2>/dev/null || true  # also after a failure: never left stopped
    else
        warn "oehoe-radio not found; OpenHop's config.yaml was not changed. Backups: $BACKUPS"
    fi
fi

info "Removing the service and $PREFIX"
rm -f "$UNIT"
systemctl daemon-reload
rm -rf "$PREFIX"

if [[ $REVERT_SYSTEM -eq 1 ]]; then
    info "Removing the system drop-ins"
    rm -f /etc/modprobe.d/oehoe-spidev.conf /etc/modprobe.d/oehoe-spi-bcm2835.conf \
          /etc/modules-load.d/oehoe.conf /etc/systemd/system.conf.d/oehoe-watchdog.conf \
          /etc/systemd/journald.conf.d/zz-oehoe.conf
    systemctl daemon-reexec || true
    systemctl restart systemd-journald || true
    # The tuning at every boot that "oehoe-plugin setup" installs (a board with a GPS needed that step up to 0.17.5).
    # With the plugin on this Pi it is the plugin's, and it stays.
    if [[ -f /etc/systemd/system/oehoe-tune.service && ! -d /var/lib/openhop_repeater/plugins/oehoe ]]; then
        systemctl disable --now oehoe-tune.service 2>/dev/null || true
        rm -f /etc/systemd/system/oehoe-tune.service /usr/local/sbin/oehoe-tune
        systemctl daemon-reload
    fi
fi

if [[ $PURGE -eq 1 ]]; then
    info "Removing $ETC and $STATE"
    rm -rf "$ETC" "$STATE"
    if id oehoe >/dev/null 2>&1; then
        userdel oehoe || true
    fi
fi

info "Done. Backups of OpenHop's configuration and the boot files are kept in $BACKUPS."
