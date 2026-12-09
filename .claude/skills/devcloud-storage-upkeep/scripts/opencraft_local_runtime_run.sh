#!/bin/bash
set -euo pipefail
/usr/bin/python3 -I /data/tools/devcloud-storage-upkeep/releases/b2bba1416f821f70/opencraft_local_runtime.py --apply
printf 'owner_prune_elapsed_seconds=%s\n' "$SECONDS"
if /usr/bin/timeout --kill-after=5s 180 /root/.nvm/versions/node/v26.7.0/bin/node /data/tools/devcloud-storage-upkeep/releases/b2bba1416f821f70/opencraft_workspace_trim.mjs --apply; then
    exit 0
else
    status=$?
    if [[ $status == 124 || $status == 137 ]]; then
        echo 'OpenCraft workspace trim exceeded 180 seconds or was killed; scan may be incomplete' >&2
    fi
    exit "$status"
fi
