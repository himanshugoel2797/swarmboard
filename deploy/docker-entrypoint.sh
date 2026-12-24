#!/bin/sh
# Container entrypoint: initialize DB if missing (demo card by default, optional seed queue), then serve.
set -e

DB="${SWARMBOARD_DB:-/data/swarmboard.db}"
STORAGE="${SWARMBOARD_STORAGE:-/data/storage}"
AUTH="${SWARMBOARD_AUTH:-none}"
HOST="${SWARMBOARD_HOST:-0.0.0.0}"
PORT="${SWARMBOARD_PORT:-8765}"
ADMIN_HANDLE="${SWARMBOARD_ADMIN_HANDLE:-operator}"
ADMIN_NAME="${SWARMBOARD_ADMIN_NAME:-Operator}"

mkdir -p "$(dirname "$DB")" "$STORAGE"

if [ ! -f "$DB" ]; then
  if [ -n "${SWARMBOARD_SEED:-}" ]; then
    python3 -m swarmboard bootstrap --db "$DB" --seed "$SWARMBOARD_SEED" --admin-handle "$ADMIN_HANDLE" --admin-name "$ADMIN_NAME"
  else
    python3 -m swarmboard init --db "$DB" --admin-handle "$ADMIN_HANDLE" --admin-name "$ADMIN_NAME" --demo
  fi
fi

exec python3 -m swarmboard serve --db "$DB" --storage "$STORAGE" --host "$HOST" --port "$PORT" --auth "$AUTH"
