#!/bin/bash
# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# SPI bus tuning for the concentrator. Runs as root at every start of oehoe-radio
# (ExecStartPre=+...), because these settings do not survive a reboot:
#   1. CPU governor set to performance (all cores);
#   2. SPI polling_limit_us back to the default of the kernel (30) where it is still the 250 that oeHoe
#      set up to 0.17.5. With 250, a Pi 4 with more than 1 GB of memory gives the bytes of an earlier read
#      back for reads of 96 to 109 bytes at 4 MHz (and for longer ones at a higher speed), on every SPI
#      device;
#   3. real-time priority (SCHED_FIFO 91) for the spi0 kernel thread.
# core_freq_min=500 lives in the boot configuration (spidev.bufsiz is no longer needed: every SPI message of the HAL fits 4096 bytes).
LOG_TAG="oehoe-tune"
log_info() { echo "[${LOG_TAG}] $1"; logger -t "${LOG_TAG}" "$1" 2>/dev/null || true; }
log_warn() { echo "[${LOG_TAG}] WARNING: $1" >&2; logger -t "${LOG_TAG}" -p user.warning "$1" 2>/dev/null || true; }

set_cpu_governor() {
    local target="performance" changed=0 total=0 gov_file current
    for gov_file in /sys/devices/system/cpu/cpu*/cpufreq/scaling_governor; do
        [ -f "$gov_file" ] || continue
        total=$((total + 1))
        current=$(cat "$gov_file" 2>/dev/null)
        if [ "$current" != "$target" ]; then
            echo "$target" > "$gov_file" 2>/dev/null && changed=$((changed + 1))
        fi
    done
    if [ $total -eq 0 ]; then
        log_warn "no CPU governor found"
    else
        log_info "CPU governor: ${target} on ${total} cores (${changed} changed)"
    fi
}

undo_spi_polling_limit() {
    local ours=250 default=30 current param_file="/sys/module/spi_bcm2835/parameters/polling_limit_us"
    [ -f "$param_file" ] || return 0  # another SPI driver, as on a Pi 5
    current=$(cat "$param_file" 2>/dev/null)
    [ "$current" = "$ours" ] || return 0
    if echo "$default" > "$param_file" 2>/dev/null; then
        log_info "SPI polling_limit_us: ${current} -> ${default}, the default of the kernel"
    else
        log_warn "SPI polling_limit_us could not be set back from ${current} to ${default}"
    fi
}

set_spi_rt_priority() {
    local num_cores spi_pid current_policy
    num_cores=$(nproc 2>/dev/null || echo 1)
    if [ "$num_cores" -lt 2 ]; then
        log_info "real-time priority for spi0 skipped (single core)"
        return
    fi
    spi_pid=$(pgrep -x spi0 2>/dev/null | head -1)
    if [ -z "$spi_pid" ]; then
        log_warn "spi0 kernel thread not found"
        return
    fi
    current_policy=$(chrt -p "$spi_pid" 2>/dev/null | grep -o 'SCHED_[A-Z]*' | head -1)
    if [ "$current_policy" = "SCHED_FIFO" ]; then
        log_info "spi0 (PID ${spi_pid}) already has SCHED_FIFO"
    elif chrt -f -p 91 "$spi_pid" 2>/dev/null; then
        log_info "spi0 (PID ${spi_pid}) set to SCHED_FIFO 91"
    else
        log_warn "setting SCHED_FIFO on spi0 (PID ${spi_pid}) failed"
    fi
}

set_cpu_governor
undo_spi_polling_limit
set_spi_rt_priority
exit 0
