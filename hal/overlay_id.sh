#!/bin/sh
# SPDX-FileCopyrightText: 2026 Hans van Meer
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Prints the id of the HAL overlay: 12 hex digits of a SHA-256 over the pinned HAL commit
# (HAL_COMMIT in build.sh) and the path and contents of every file in overlay/.
#
# hal/build.sh builds it into lora_pkt_fwd (the text "oehoe-overlay-<id>", printed at start), and
# the plugin build only puts a lora_pkt_fwd in the wheel that has the id of this checkout:
# an old build, for example one without channel G, would otherwise go along unnoticed.
#
# Usage: hal/overlay_id.sh
set -eu
dir="$(cd "$(dirname "$0")" && pwd)"
commit="$(sed -n 's/^HAL_COMMIT="\(.*\)"$/\1/p' "${dir}/build.sh")"
[ -n "${commit}" ] || { echo "overlay_id.sh: no HAL_COMMIT in ${dir}/build.sh" >&2; exit 1; }
{
    printf '%s\n' "${commit}"
    cd "${dir}/overlay"
    find . -type f | LC_ALL=C sort | while IFS= read -r f; do
        printf '%s\n' "${f}"
        cat "${f}"
    done
} | sha256sum | cut -c1-12
