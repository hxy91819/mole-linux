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
BB_CLI="$(/usr/bin/python3 -I "$sweep_dir/git_tree_sweep_bb_cli.py")"
systemd-run --unit="$sweep_unit" --collect --service-type=exec \
    --property=WorkingDirectory=/ --property=RuntimeMaxSec=10800 \
    --setenv="PATH=${PATH}" --setenv="BB_CLI=${BB_CLI}" \
    /usr/bin/python3 -I "$sweep_dir/devcloud_sweep.py" "$@"
echo "devcloud sweep launched; report: /root/.local/state/devcloud-storage-upkeep/devcloud-sweep-*.json"
