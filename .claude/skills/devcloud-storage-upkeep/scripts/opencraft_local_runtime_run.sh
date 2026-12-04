#!/bin/bash
set -euo pipefail
/usr/bin/python3 -I /data/tools/devcloud-storage-upkeep/releases/b1f5fa7cb9a9a4bf/opencraft_local_runtime.py --apply
exec /usr/bin/timeout 45 /root/.nvm/versions/node/v26.7.0/bin/node /data/tools/devcloud-storage-upkeep/releases/b1f5fa7cb9a9a4bf/opencraft_workspace_trim.mjs --apply
