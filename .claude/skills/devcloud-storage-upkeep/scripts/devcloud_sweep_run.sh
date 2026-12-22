#!/bin/bash
# Start devcloud_sweep.py as a systemd unit (BB script runs are limited to 120 s).
# Usage: devcloud_sweep_run.sh [--execute]. One unit at a time; a running sweep is not doubled.
set -euo pipefail
if [[ $# -gt 1 || ( $# -eq 1 && "$1" != --execute ) ]]; then
    echo 'Usage: devcloud_sweep_run.sh [--execute]' >&2
    exit 2
fi
sweep_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
sweep_unit=devcloud-sweep.service
if systemctl is-active --quiet "$sweep_unit"; then
    echo 'devcloud sweep already running; skipped.'
    exit 0
fi
# BB is only one source of evidence: without it the sweep runs on files and processes alone.
bb_env=()
if BB_CLI="$(/usr/bin/python3 -I "$sweep_dir/git_tree_sweep_bb_cli.py" 2>/dev/null)" && [[ -n "$BB_CLI" ]]; then
    bb_env=(--setenv="BB_CLI=${BB_CLI}")
fi
# HOME: gh and Git's credentials live there, and systemd does not set it for a system unit.
# MemoryMax: a runaway child is killed alone (its tree stays), before the host runs out of memory.
systemd-run --unit="$sweep_unit" --collect --service-type=exec \
    --property=WorkingDirectory=/ --property=RuntimeMaxSec=10800 \
    --property=MemoryMax=16G --property=OOMPolicy=continue \
    --setenv="HOME=${HOME:-/root}" --setenv="PATH=${PATH}" ${bb_env[@]+"${bb_env[@]}"} \
    /usr/bin/python3 -I "$sweep_dir/devcloud_sweep.py" "$@"
echo "devcloud sweep launched; report: /root/.local/state/devcloud-storage-upkeep/devcloud-sweep-*.json"
