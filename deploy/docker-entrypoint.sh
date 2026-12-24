#!/bin/sh
# Container entrypoint: initialize DB if missing, then serve (API/UI + proxy + agents).
set -e

CONFIG="${SWARMBOARD_CONFIG:-/data/config.json}"
DB="${SWARMBOARD_DB:-/data/swarmboard.db}"
STORAGE="${SWARMBOARD_STORAGE:-/data/storage}"
WORKSPACES="${SWARMBOARD_WORKSPACES:-/data/workspaces}"

mkdir -p "$(dirname "$DB")" "$STORAGE" "$WORKSPACES"

if [ ! -f "$CONFIG" ]; then
  cat > "$CONFIG" <<EOF
{
  "server": {"host": "0.0.0.0", "port": 8765, "auth_mode": "${SWARMBOARD_AUTH:-token}", "default_actor": "operator"},
  "storage": {"db_path": "$DB", "storage_dir": "$STORAGE", "workspace_root": "$WORKSPACES"},
  "proxy": {
    "enabled": true,
    "upstream_base_url": "${SWARMBOARD_UPSTREAM:-http://llm.internal/v1}",
    "upstream_api_key": "${SWARMBOARD_UPSTREAM_API_KEY:-EMPTY}",
    "total_concurrency": 16,
    "swarm_concurrency": 14,
    "human_idle_seconds": 60
  },
  "agents": {"enabled": ${SWARMBOARD_AGENTS:-false}, "workers": []}
}
EOF
fi

if [ ! -f "$DB" ]; then
  python3 -m swarmboard init --config "$CONFIG" --operator-token-file /data/operator.token ${SWARMBOARD_DEMO_DATA:+--demo-data}
fi

exec python3 -m swarmboard serve --config "$CONFIG"
