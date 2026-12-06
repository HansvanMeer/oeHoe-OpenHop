#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Build lora_pkt_fwd for the oeHoe sx1302 backend.
#
# Takes Hans' fork of the Semtech SX1302 HAL at a pinned commit (fetched
# anonymously, or an existing checkout given with --source), copies
# hal/overlay over a fresh copy of it, builds libtools, libloragw and
# packet_forwarder, and installs lora_pkt_fwd into the output directory.
#
# Usage:
#   hal/build.sh --build-dir DIR --out DIR [--source DIR] [--jobs N]
#                [--allow-other-commit]
#
#   --build-dir DIR        work directory for the build (created; its
#                          sx1302_hal/ and fetch/ subdirectories are replaced)
#   --out DIR              directory that receives lora_pkt_fwd
#   --source DIR           use this sx1302_hal checkout instead of fetching it;
#                          it is copied, never modified
#   --jobs N               parallel make jobs (default: number of CPUs)
#   --allow-other-commit   accept a --source checkout that is not at the pinned
#                          commit or has local changes
#
# Environment: CROSS_COMPILE and ARCH are passed on to make, as in the HAL.
# Works on Raspberry Pi OS (aarch64, armhf) and on x86 (for tests).
set -euo pipefail

HAL_REPO_URL="https://github.com/HansvanMeer/sx1302_hal.git"
HAL_COMMIT="4b42025d1751e04632c0b04160e0d29dbbb222a5"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OVERLAY_DIR="${SCRIPT_DIR}/overlay"

BUILD_DIR=""
OUT_DIR=""
SOURCE_DIR=""
JOBS=""
ALLOW_OTHER_COMMIT=0

log() { printf '[hal-build] %s\n' "$*"; }
die() { printf '[hal-build] ERROR: %s\n' "$*" >&2; exit 1; }

usage() {
    awk 'NR > 3 { if (!/^#/) exit; sub(/^# ?/, ""); print }' "${BASH_SOURCE[0]}"
}

while [ $# -gt 0 ]; do
    case "$1" in
        --build-dir) [ $# -ge 2 ] || die "--build-dir needs a value"; BUILD_DIR="$2"; shift 2 ;;
        --out) [ $# -ge 2 ] || die "--out needs a value"; OUT_DIR="$2"; shift 2 ;;
        --source) [ $# -ge 2 ] || die "--source needs a value"; SOURCE_DIR="$2"; shift 2 ;;
        --jobs) [ $# -ge 2 ] || die "--jobs needs a value"; JOBS="$2"; shift 2 ;;
        --allow-other-commit) ALLOW_OTHER_COMMIT=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) die "unknown argument: $1 (see --help)" ;;
    esac
done

[ -n "${BUILD_DIR}" ] || die "--build-dir is required"
[ -n "${OUT_DIR}" ] || die "--out is required"
[ -d "${OVERLAY_DIR}" ] || die "overlay not found: ${OVERLAY_DIR}"
if [ -z "${JOBS}" ]; then
    JOBS="$(getconf _NPROCESSORS_ONLN 2>/dev/null || echo 1)"
fi
case "${JOBS}" in
    ''|*[!0-9]*) die "--jobs must be a positive number" ;;
esac

for tool in make tar; do
    command -v "${tool}" >/dev/null 2>&1 || die "required tool not found: ${tool}"
done
CC_BIN="${CROSS_COMPILE:-}gcc"
command -v "${CC_BIN}" >/dev/null 2>&1 || die "C compiler not found: ${CC_BIN}"

mkdir -p "${BUILD_DIR}" "${OUT_DIR}"
BUILD_DIR="$(cd "${BUILD_DIR}" && pwd)"
OUT_DIR="$(cd "${OUT_DIR}" && pwd)"

log "host: $(uname -m), compiler: $(${CC_BIN} -dumpmachine 2>/dev/null || echo unknown)"

# --- 1. Source -------------------------------------------------------------
if [ -n "${SOURCE_DIR}" ]; then
    [ -d "${SOURCE_DIR}" ] || die "source directory not found: ${SOURCE_DIR}"
    SOURCE_DIR="$(cd "${SOURCE_DIR}" && pwd)"
    if command -v git >/dev/null 2>&1 && git -C "${SOURCE_DIR}" rev-parse --git-dir >/dev/null 2>&1; then
        src_commit="$(git -C "${SOURCE_DIR}" rev-parse HEAD)"
        src_dirty="$(git -C "${SOURCE_DIR}" status --porcelain --untracked-files=no)"
        if [ "${src_commit}" != "${HAL_COMMIT}" ]; then
            [ "${ALLOW_OTHER_COMMIT}" -eq 1 ] || die "source is at ${src_commit}, expected ${HAL_COMMIT} (use --allow-other-commit to override)"
            log "WARNING: source is at ${src_commit}, not at the pinned ${HAL_COMMIT}"
        fi
        if [ -n "${src_dirty}" ]; then
            [ "${ALLOW_OTHER_COMMIT}" -eq 1 ] || die "source has local changes (use --allow-other-commit to override)"
            log "WARNING: source has local changes"
        fi
        log "source: ${SOURCE_DIR} (commit ${src_commit})"
    else
        log "WARNING: ${SOURCE_DIR} is not a git checkout; the commit cannot be checked"
    fi
else
    command -v git >/dev/null 2>&1 || die "git is required to fetch the HAL (or use --source)"
    FETCH_DIR="${BUILD_DIR}/fetch/sx1302_hal"
    rm -rf "${BUILD_DIR}/fetch"
    mkdir -p "${FETCH_DIR}"
    # Anonymous fetch: no terminal prompt, no askpass program, no credential helpers.
    export GIT_TERMINAL_PROMPT=0
    unset GIT_ASKPASS SSH_ASKPASS
    git_anon() { git -c credential.helper= -c core.askPass= "$@"; }
    log "fetching ${HAL_REPO_URL} at ${HAL_COMMIT}"
    git_anon -C "${FETCH_DIR}" init -q
    git_anon -C "${FETCH_DIR}" remote add origin "${HAL_REPO_URL}"
    if ! git_anon -C "${FETCH_DIR}" fetch -q --depth 1 origin "${HAL_COMMIT}"; then
        log "shallow fetch of the commit failed, fetching the full history"
        git_anon -C "${FETCH_DIR}" fetch -q origin
    fi
    git_anon -C "${FETCH_DIR}" -c advice.detachedHead=false checkout -q "${HAL_COMMIT}"
    got="$(git -C "${FETCH_DIR}" rev-parse HEAD)"
    [ "${got}" = "${HAL_COMMIT}" ] || die "fetched commit ${got} is not ${HAL_COMMIT}"
    SOURCE_DIR="${FETCH_DIR}"
    log "source: fetched, commit ${got}"
fi

for sub in libtools libloragw packet_forwarder; do
    [ -d "${SOURCE_DIR}/${sub}" ] || die "${SOURCE_DIR} does not look like sx1302_hal (no ${sub}/)"
done

# --- 2. Fresh copy plus overlay ----------------------------------------------
TREE="${BUILD_DIR}/sx1302_hal"
rm -rf "${TREE}"
mkdir -p "${TREE}"
tar -C "${SOURCE_DIR}" --exclude=.git -cf - . | tar -C "${TREE}" -xf -
log "applying overlay ${OVERLAY_DIR}"
tar -C "${OVERLAY_DIR}" -cf - . | tar -C "${TREE}" -xf -
# Check that every overlay file landed unchanged.
( cd "${OVERLAY_DIR}" && find . -type f -print ) | while IFS= read -r f; do
    cmp -s "${OVERLAY_DIR}/${f}" "${TREE}/${f}" || die "overlay file not applied: ${f}"
done
log "overlay applied: $(cd "${OVERLAY_DIR}" && find . -type f | wc -l | tr -d ' ') files"
# The id of the overlay goes into lora_pkt_fwd (printed at start); the plugin build checks it.
OVERLAY_ID="$(sh "${SCRIPT_DIR}/overlay_id.sh")"
printf '/* Generated by hal/build.sh: the id of the HAL overlay (hal/overlay_id.sh). */\n#define OEHOE_OVERLAY_ID "oehoe-overlay-%s"\n' \
    "${OVERLAY_ID}" > "${TREE}/packet_forwarder/inc/oehoe_overlay_id.h"
log "overlay id: ${OVERLAY_ID}"

# --- 3. Build ------------------------------------------------------------------
for sub in libtools libloragw packet_forwarder; do
    log "make -C ${sub} -j${JOBS}"
    make -C "${TREE}/${sub}" -j"${JOBS}" || die "build of ${sub} failed"
done

BIN="${TREE}/packet_forwarder/lora_pkt_fwd"
[ -x "${BIN}" ] || die "lora_pkt_fwd was not built"

# --- 4. Install ------------------------------------------------------------------
cp "${BIN}" "${OUT_DIR}/lora_pkt_fwd.new"
chmod 0755 "${OUT_DIR}/lora_pkt_fwd.new"
mv -f "${OUT_DIR}/lora_pkt_fwd.new" "${OUT_DIR}/lora_pkt_fwd"
log "installed ${OUT_DIR}/lora_pkt_fwd (HAL ${HAL_COMMIT}, overlay ${OVERLAY_ID})"
