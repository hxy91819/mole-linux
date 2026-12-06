#!/bin/bash
set -euo pipefail
/usr/bin/python3 -I /data/tools/devcloud-storage-upkeep/releases/dc36d0326f745157/opencraft_local_runtime.py --apply
exec /usr/bin/timeout 45 /root/.nvm/versions/node/v26.7.0/bin/node /data/tools/devcloud-storage-upkeep/releases/dc36d0326f745157/opencraft_workspace_trim.mjs --apply
