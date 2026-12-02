#!/usr/bin/env bash
set -euo pipefail
export HOME="/home/orchestrator"
export PATH="/home/orchestrator/.local/bin:/usr/local/bin:/usr/bin:/bin:${PATH:-}"
cd /opt/ivo-orchestrator
exec < <(sleep 2; printf 'y\n'; tail -f /dev/null)
exec /home/orchestrator/.local/bin/claude remote-control \
  --name "Orchestrator (vps-almond)" \
  --permission-mode acceptEdits
