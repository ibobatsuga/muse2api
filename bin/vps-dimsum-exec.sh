#!/usr/bin/env bash
set -euo pipefail
export PATH="/usr/local/bin:/usr/bin:/bin:/home/orchestrator/.local/bin:${PATH:-}"
set -a
source /home/orchestrator/.config/instabox/vps-dimsum.env
set +a
exec instabox exec "$INSTABOX_MACHINE_ID" -- "$@"
