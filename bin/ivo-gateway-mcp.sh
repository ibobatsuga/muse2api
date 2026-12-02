#!/usr/bin/env bash
set -euo pipefail
export PATH="/usr/local/bin:/usr/bin:/bin:/home/orchestrator/.local/bin:${PATH:-}"
set -a
source /home/orchestrator/.config/instabox/vps-dimsum.env
set +a
REMOTE_CMD='KEY=$(python3 -c "import json; v=json.load(open(\"/data/ivo-gateway/data/.initial_ivo_keys.json\"))[\"claude-orchestrator\"]; print(v if isinstance(v,str) else v[\"token\"])"); exec env MUSE2API_BASE_URL=http://127.0.0.1:18610 MUSE2API_API_KEY="$KEY" /data/ivo-gateway/venv/bin/python /data/ivo-gateway/app/muse_mcp_server.py'
exec instabox ssh "$INSTABOX_MACHINE_ID" --no-paste -- -T -o LogLevel=ERROR -o ServerAliveInterval=30 "bash -lc '$REMOTE_CMD'" 
