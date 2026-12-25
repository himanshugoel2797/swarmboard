#!/usr/bin/env bash
# Fresh install / idempotent upgrade for swarmboard v7 on Debian/Ubuntu hosts or LXC.
#
# Installs: system user, code, config (/etc/swarmboard/config.json), systemd service
# (API/UI + built-in LLM proxy + built-in agent runtime), daily backup timer, and initializes
# the database + operator token + optional worker identities.
#
# Usage: sudo ./deploy/install.sh [options]
#   --host HOST              API/UI bind host (default 127.0.0.1; use 0.0.0.0 for LAN)
#   --port PORT              API/UI port (default 8765)
#   --auth token|none        auth mode (default token; none only allowed on loopback)
#   --upstream URL           OpenAI-compatible upstream (default http://llm.internal/v1)
#   --workers N              create builder-1..N agent identities (default 0)
#   --reviewers N            create reviewer-1..N agent identities (default 0)
#   --planners N             create planner-1..N planner identities (default 1)
#   --config FILE            install this config JSON instead of generating one
#   --demo-data              load labelled sample project/board/cards
#   --repo-url URL           git repo for fresh clones
#
# Environment overrides: SWARMBOARD_INSTALL_DIR (/opt/swarmboard), SWARMBOARD_DATA_DIR
#   (/var/lib/swarmboard), SWARMBOARD_ETC_DIR (/etc/swarmboard), SWARMBOARD_BACKUP_DIR
#   (/var/backups/swarmboard), SWARMBOARD_USER (swarmboard).

set -euo pipefail

REPO_URL="${SWARMBOARD_REPO_URL:-https://github.com/himanshugoel2797/swarmboard.git}"
INSTALL_DIR="${SWARMBOARD_INSTALL_DIR:-/opt/swarmboard}"
DATA_DIR="${SWARMBOARD_DATA_DIR:-/var/lib/swarmboard}"
ETC_DIR="${SWARMBOARD_ETC_DIR:-/etc/swarmboard}"
BACKUP_DIR="${SWARMBOARD_BACKUP_DIR:-/var/backups/swarmboard}"
SERVICE_USER="${SWARMBOARD_USER:-swarmboard}"
HOST="${SWARMBOARD_HOST:-127.0.0.1}"
PORT="${SWARMBOARD_PORT:-8765}"
AUTH="${SWARMBOARD_AUTH:-token}"
UPSTREAM="${SWARMBOARD_UPSTREAM:-http://llm.internal/v1}"
WORKERS=0
REVIEWERS=0
PLANNERS=1
CONFIG_SRC=""
DEMO_DATA=0

usage() { sed -n '2,22p' "$0" | sed 's/^# \{0,1\}//'; exit 0; }

while [ $# -gt 0 ]; do
  case "$1" in
    --host) HOST="$2"; shift 2 ;;
    --port) PORT="$2"; shift 2 ;;
    --auth) AUTH="$2"; shift 2 ;;
    --upstream) UPSTREAM="$2"; shift 2 ;;
    --workers) WORKERS="$2"; shift 2 ;;
    --reviewers) REVIEWERS="$2"; shift 2 ;;
    --planners) PLANNERS="$2"; shift 2 ;;
    --config) CONFIG_SRC="$2"; shift 2 ;;
    --demo-data) DEMO_DATA=1; shift ;;
    --repo-url) REPO_URL="$2"; shift 2 ;;
    -h|--help) usage ;;
    *) echo "error: unknown argument: $1" >&2; exit 2 ;;
  esac
done

case "$AUTH" in token|none) ;; *) echo "error: --auth must be token or none" >&2; exit 2 ;; esac
case "$HOST" in 127.0.0.1|localhost|::1) LOOPBACK=1 ;; *) LOOPBACK=0 ;; esac
if [ "$AUTH" = "none" ] && [ "$LOOPBACK" = "0" ]; then
  echo "error: refusing --auth none on non-loopback host $HOST; use --auth token" >&2
  exit 2
fi

if [ "$(id -u)" -ne 0 ]; then echo "error: run as root (sudo $0)" >&2; exit 1; fi
if ! command -v systemctl >/dev/null 2>&1; then echo "error: systemd is required" >&2; exit 1; fi

echo "==> installing prerequisites (if missing)"
missing=()
for cmd in python3 git curl; do command -v "$cmd" >/dev/null 2>&1 || missing+=("$cmd"); done
if [ "${#missing[@]}" -gt 0 ]; then
  if ! command -v apt-get >/dev/null 2>&1; then echo "error: missing packages (${missing[*]}) and no apt-get" >&2; exit 1; fi
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -qq && apt-get install -y -qq --no-install-recommends "${missing[@]}"
fi
python3 - <<'PY'
import sqlite3, sys
assert sys.version_info >= (3, 10), "python >= 3.10 required"
c = sqlite3.connect(":memory:")
c.execute("CREATE VIRTUAL TABLE t USING fts5(x)")
PY

echo "==> creating system user and directories"
if ! id "$SERVICE_USER" >/dev/null 2>&1; then
  useradd --system --create-home --home-dir "$DATA_DIR" --shell /usr/sbin/nologin "$SERVICE_USER"
fi
install -d -o "$SERVICE_USER" -g "$SERVICE_USER" -m 755 "$DATA_DIR" "$DATA_DIR/storage" "$DATA_DIR/workspaces"
install -d -o "$SERVICE_USER" -g "$SERVICE_USER" -m 700 "$DATA_DIR/tokens"
install -d -o root -g root -m 755 "$ETC_DIR"
install -d -o "$SERVICE_USER" -g "$SERVICE_USER" -m 700 "$BACKUP_DIR"

echo "==> syncing code into $INSTALL_DIR"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
if [ -f "$SRC_DIR/swarmboard/cli.py" ] && [ "$SRC_DIR" != "$INSTALL_DIR" ]; then
  install -d -o "$SERVICE_USER" -g "$SERVICE_USER" -m 755 "$INSTALL_DIR"
  cp -a "$SRC_DIR/." "$INSTALL_DIR/"
elif [ -d "$INSTALL_DIR/.git" ]; then
  runuser -u "$SERVICE_USER" -- git -C "$INSTALL_DIR" pull --ff-only
else
  install -d -o "$SERVICE_USER" -g "$SERVICE_USER" -m 755 "$INSTALL_DIR"
  runuser -u "$SERVICE_USER" -- git clone "$REPO_URL" "$INSTALL_DIR"
fi
chown -R "$SERVICE_USER:$SERVICE_USER" "$INSTALL_DIR"

echo "==> writing config ($ETC_DIR/config.json)"
CONFIG="$ETC_DIR/config.json"
if [ -n "$CONFIG_SRC" ]; then
  install -m 600 -o root -g "$SERVICE_USER" "$CONFIG_SRC" "$CONFIG"
elif [ ! -f "$CONFIG" ]; then
  cat > "$CONFIG" <<EOF
{
  "server": {"host": "$HOST", "port": $PORT, "auth_mode": "$AUTH", "default_actor": "operator"},
  "storage": {
    "db_path": "$DATA_DIR/swarmboard.db",
    "storage_dir": "$DATA_DIR/storage",
    "workspace_root": "$DATA_DIR/workspaces"
  },
  "proxy": {
    "enabled": true,
    "upstream_base_url": "$UPSTREAM",
    "upstream_api_key": "EMPTY",
    "total_concurrency": 16,
    "swarm_concurrency": 14,
    "human_idle_seconds": 60
  },
  "notifications": {
    "enabled": false,
    "ntfy_url": "http://10.43.0.121:8080",
    "topic": "ai_agent",
    "min_interval_seconds": 300,
    "max_per_hour": 10,
    "interval_seconds": 60,
    "timeout_seconds": 5
  },
  "agents": {"enabled": true, "workers": []}
}
EOF
  chmod 640 "$CONFIG"; chown root:"$SERVICE_USER" "$CONFIG"
fi

echo "==> initializing database + tokens"
DB_PATH="$DATA_DIR/swarmboard.db"
OP_TOKEN="$ETC_DIR/operator.token"
OP_TOKEN_TMP="$DATA_DIR/tokens/operator.token"
INIT_ARGS=(init --config "$CONFIG" --operator-token-file "$OP_TOKEN_TMP" --create-workers "$WORKERS" --create-reviewers "$REVIEWERS" --create-planners "$PLANNERS")
[ "$DEMO_DATA" = "1" ] && INIT_ARGS+=(--demo-data)
runuser -u "$SERVICE_USER" -- sh -c "cd '$INSTALL_DIR' && python3 -m swarmboard ${INIT_ARGS[*]}" >/dev/null
if [ -f "$OP_TOKEN_TMP" ]; then
  install -o root -g root -m 600 "$OP_TOKEN_TMP" "$OP_TOKEN"
  rm -f "$OP_TOKEN_TMP"
fi
if [ -f "$OP_TOKEN" ]; then chown root:root "$OP_TOKEN"; chmod 600 "$OP_TOKEN"; fi
# move worker/reviewer token files into $DATA_DIR/tokens
if [ -d "$ETC_DIR" ]; then
  for f in "$ETC_DIR"/builder-*.token "$ETC_DIR"/reviewer-*.token "$ETC_DIR"/planner-*.token; do
    [ -e "$f" ] || continue
    mv "$f" "$DATA_DIR/tokens/$(basename "$f")"
    chown "$SERVICE_USER:$SERVICE_USER" "$DATA_DIR/tokens/$(basename "$f")"
    chmod 600 "$DATA_DIR/tokens/$(basename "$f")"
  done
fi
# register worker identities in config (idempotent) for any token files present
python3 - "$CONFIG" "$DATA_DIR/tokens" <<'PY'
import json, os, sys
cfg_path, tokdir = sys.argv[1], sys.argv[2]
cfg = json.load(open(cfg_path, encoding="utf-8"))
workers = []
if os.path.isdir(tokdir):
    for name in sorted(os.listdir(tokdir)):
        if not name.endswith(".token"):
            continue
        handle = name[:-6]
        if handle.startswith("builder-"):
            workers.append({"handle": handle, "token_file": os.path.join(tokdir, name), "role": "builder"})
        elif handle.startswith("reviewer-"):
            workers.append({"handle": handle, "token_file": os.path.join(tokdir, name), "role": "reviewer"})
        elif handle.startswith("planner-"):
            workers.append({"handle": handle, "token_file": os.path.join(tokdir, name), "role": "planner"})
cfg.setdefault("agents", {})["workers"] = workers
json.dump(cfg, open(cfg_path, "w", encoding="utf-8"), indent=2, sort_keys=True)
PY
chown root:"$SERVICE_USER" "$CONFIG"; chmod 640 "$CONFIG"

if [ "$PORT" -lt 1024 ]; then
  echo "==> allowing unprivileged bind on port $PORT (net.ipv4.ip_unprivileged_port_start=$PORT)"
  sysctl -w "net.ipv4.ip_unprivileged_port_start=$PORT" >/dev/null 2>&1 || true
  mkdir -p /etc/sysctl.d
  printf 'net.ipv4.ip_unprivileged_port_start=%s\n' "$PORT" > /etc/sysctl.d/99-swarmboard-lowport.conf
fi

echo "==> installing systemd units"
render_unit() {
  local src="$1" dest="/etc/systemd/system/$(basename "$1")"
  sed \
    -e "s|/opt/swarmboard|$INSTALL_DIR|g" \
    -e "s|/var/lib/swarmboard|$DATA_DIR|g" \
    -e "s|/etc/swarmboard|$ETC_DIR|g" \
    -e "s|/var/backups/swarmboard|$BACKUP_DIR|g" \
    "$src" > "$dest"
  chmod 644 "$dest"
}
for unit in "$INSTALL_DIR"/deploy/systemd/*.service "$INSTALL_DIR"/deploy/systemd/*.timer; do render_unit "$unit"; done
systemctl daemon-reload
systemctl enable swarmboard.service swarmboard-backup.timer >/dev/null
systemctl restart swarmboard.service
systemctl restart swarmboard-backup.timer

echo "==> waiting for health endpoint"
healthy=0
for _ in $(seq 1 60); do
  if curl -fsS "http://127.0.0.1:$PORT/healthz" >/dev/null 2>&1; then healthy=1; break; fi
  sleep 0.5
done
if [ "$healthy" -ne 1 ]; then
  echo "error: swarmboard did not become healthy on port $PORT" >&2
  systemctl status swarmboard.service --no-pager -l || true
  journalctl -u swarmboard.service -n 40 --no-pager || true
  exit 1
fi

if [ "$HOST" = "127.0.0.1" ] || [ "$HOST" = "localhost" ]; then URL_HOST="http://127.0.0.1:$PORT"; else
  IP_ADDR="$(hostname -I 2>/dev/null | awk '{print $1}')"; URL_HOST="http://${IP_ADDR:-$HOST}"; [ "$PORT" = "80" ] || URL_HOST="$URL_HOST:$PORT"
fi

cat <<EOF

swarmboard v7 is installed and healthy.
  URL:            $URL_HOST
  Auth mode:      $AUTH
  Config:         $CONFIG
  Database:       $DB_PATH
  Proxy:          $URL_HOST/v1 -> $UPSTREAM
  Operator token: $OP_TOKEN (mode 600 root:root — deliver privately, then consider rotating)
  Worker tokens:  $DATA_DIR/tokens/ (builder-*.token, reviewer-*.token, planner-*.token)
  Service:        systemctl status swarmboard.service
  Backups:        systemctl list-timers | grep swarmboard ; ls $BACKUP_DIR
EOF
