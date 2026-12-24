#!/usr/bin/env bash
# Fresh install / idempotent upgrade for swarmboard on a Debian/Ubuntu host or LXC.
#
# Installs: system user, code, systemd service, health monitor + timer, daily SQLite backup + timer,
# initializes + seeds the database, and writes the admin token to a root-only file.
#
# Usage: sudo ./deploy/install.sh [--port 80] [--host 0.0.0.0] [--admin-handle operator]
#                                 [--admin-name Operator] [--repo-url URL]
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
PORT="${SWARMBOARD_PORT:-80}"
HOST="${SWARMBOARD_HOST:-0.0.0.0}"
ADMIN_HANDLE="${SWARMBOARD_ADMIN_HANDLE:-operator}"
ADMIN_NAME="${SWARMBOARD_ADMIN_NAME:-Operator}"
SERVICE_USER="${SWARMBOARD_USER:-swarmboard}"

usage() {
  sed -n '2,14p' "$0" | sed 's/^# \{0,1\}//'
  exit 0
}

while [ $# -gt 0 ]; do
  case "$1" in
    --port) PORT="$2"; shift 2 ;;
    --host) HOST="$2"; shift 2 ;;
    --admin-handle) ADMIN_HANDLE="$2"; shift 2 ;;
    --admin-name) ADMIN_NAME="$2"; shift 2 ;;
    --repo-url) REPO_URL="$2"; shift 2 ;;
    -h|--help) usage ;;
    *) echo "error: unknown argument: $1" >&2; usage ;;
  esac
done

if [ "$(id -u)" -ne 0 ]; then
  echo "error: run as root (e.g. sudo $0)" >&2
  exit 1
fi
if ! command -v systemctl >/dev/null 2>&1; then
  echo "error: systemd is required (this installer targets Debian/Ubuntu hosts and LXC containers)" >&2
  exit 1
fi

echo "==> installing prerequisites (if missing)"
missing=()
for cmd in python3 git curl; do
  command -v "$cmd" >/dev/null 2>&1 || missing+=("$cmd")
done
[ -f /etc/ssl/certs/ca-certificates.crt ] || missing+=(ca-certificates)
if [ "${#missing[@]}" -gt 0 ]; then
  if ! command -v apt-get >/dev/null 2>&1; then
    echo "error: missing packages (${missing[*]}) and apt-get not available" >&2
    exit 1
  fi
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -qq
  apt-get install -y -qq --no-install-recommends "${missing[@]}"
fi
python3 - <<'PY'
import sqlite3
c = sqlite3.connect(":memory:")
c.execute("CREATE VIRTUAL TABLE t USING fts5(x)")
PY

echo "==> creating system user and directories"
if ! id "$SERVICE_USER" >/dev/null 2>&1; then
  useradd --system --create-home --home-dir "$DATA_DIR" --shell /usr/sbin/nologin "$SERVICE_USER"
fi
install -d -o "$SERVICE_USER" -g "$SERVICE_USER" -m 755 "$DATA_DIR" "$DATA_DIR/storage"
install -d -o "$SERVICE_USER" -g "$SERVICE_USER" -m 700 "$DATA_DIR/tokens"
install -d -o root -g root -m 700 "$ETC_DIR" "$DATA_DIR/monitor" "$BACKUP_DIR"

echo "==> syncing code into $INSTALL_DIR"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
if [ -d "$INSTALL_DIR/.git" ]; then
  runuser -u "$SERVICE_USER" -- git -C "$INSTALL_DIR" pull --ff-only
elif [ -f "$SRC_DIR/swarmboard/cli.py" ] && [ "$SRC_DIR" != "$INSTALL_DIR" ]; then
  install -d -o "$SERVICE_USER" -g "$SERVICE_USER" -m 755 "$INSTALL_DIR"
  cp -a "$SRC_DIR/." "$INSTALL_DIR/"
  chown -R "$SERVICE_USER:$SERVICE_USER" "$INSTALL_DIR"
else
  install -d -o "$SERVICE_USER" -g "$SERVICE_USER" -m 755 "$INSTALL_DIR"
  runuser -u "$SERVICE_USER" -- git clone "$REPO_URL" "$INSTALL_DIR"
fi
chown -R "$SERVICE_USER:$SERVICE_USER" "$INSTALL_DIR"

echo "==> initializing database and seed queue"
DB_PATH="$DATA_DIR/swarmboard.db"
if [ ! -f "$DB_PATH" ]; then
  out_file="$(mktemp)"
  chmod 600 "$out_file"
  if runuser -u "$SERVICE_USER" -- sh -c "cd '$INSTALL_DIR' && python3 -m swarmboard bootstrap --db '$DB_PATH' --seed '$INSTALL_DIR/seeds/seed_tasks.json' --admin-handle '$ADMIN_HANDLE' --admin-name '$ADMIN_NAME'" >"$out_file"; then
    grep -E '^(initialized|seed imported|created actor)' "$out_file" || true
    token="$(tail -n1 "$out_file")"
    printf '%s\n' "$token" > "$ETC_DIR/admin.token"
    printf '%s\n' "$token" > "$ETC_DIR/monitor.token"
    chmod 600 "$ETC_DIR/admin.token" "$ETC_DIR/monitor.token"
  else
    cat "$out_file" >&2
    rm -f "$out_file"
    exit 1
  fi
  rm -f "$out_file"
else
  echo "    existing database preserved: $DB_PATH"
  if [ ! -f "$ETC_DIR/monitor.token" ] && [ -f "$ETC_DIR/admin.token" ]; then
    cp "$ETC_DIR/admin.token" "$ETC_DIR/monitor.token"
    chmod 600 "$ETC_DIR/monitor.token"
  fi
  if [ ! -f "$ETC_DIR/admin.token" ]; then
    echo "    warning: $ETC_DIR/admin.token is missing; rotate/create an admin token with 'actor rotate' or 'actor create'"
  fi
fi

echo "==> installing systemd units (port $PORT, host $HOST)"
render_unit() {
  local src="$1"
  local dest="/etc/systemd/system/$(basename "$src")"
  sed \
    -e "s|/opt/swarmboard|$INSTALL_DIR|g" \
    -e "s|/var/lib/swarmboard|$DATA_DIR|g" \
    -e "s|/etc/swarmboard|$ETC_DIR|g" \
    -e "s|/var/backups/swarmboard|$BACKUP_DIR|g" \
    -e "s|127.0.0.1:80|127.0.0.1:$PORT|g" \
    -e "s|--port 80|--port $PORT|g" \
    -e "s|--host 0.0.0.0|--host $HOST|g" \
    "$src" > "$dest"
  chmod 644 "$dest"
}
for unit in "$INSTALL_DIR"/deploy/systemd/*.service "$INSTALL_DIR"/deploy/systemd/*.timer; do
  render_unit "$unit"
done
systemctl daemon-reload
systemctl enable swarmboard.service swarmboard-monitor.timer swarmboard-backup.timer >/dev/null
systemctl restart swarmboard.service
systemctl restart swarmboard-monitor.timer swarmboard-backup.timer

echo "==> waiting for health endpoint"
healthy=0
for _ in $(seq 1 40); do
  if curl -fsS "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1; then
    healthy=1
    break
  fi
  sleep 0.5
done
if [ "$healthy" -ne 1 ]; then
  echo "error: swarmboard did not become healthy on port $PORT" >&2
  systemctl status swarmboard.service --no-pager -l || true
  journalctl -u swarmboard.service -n 30 --no-pager || true
  exit 1
fi
systemctl start swarmboard-monitor.service >/dev/null 2>&1 || true

IP_ADDR="$(hostname -I 2>/dev/null | awk '{print $1}')"
URL_HOST="http://${IP_ADDR:-127.0.0.1}"
[ "$PORT" = "80" ] || URL_HOST="$URL_HOST:$PORT"

cat <<EOF

swarmboard is installed and healthy.
  URL:              $URL_HOST  (add a DNS record/rewrite for a friendly name if desired)
  Database:         $DB_PATH
  Admin token file: $ETC_DIR/admin.token (mode 0600)
  Service:          systemctl status swarmboard.service
  Monitor:          systemctl list-timers | grep swarmboard
                    cat $DATA_DIR/monitor/status.json
  Backups:          ls $BACKUP_DIR

Create an agent actor and token file (run on this host):
  runuser -u $SERVICE_USER -- sh -c "cd $INSTALL_DIR && python3 -m swarmboard actor create \\
    --db $DB_PATH --handle worker-1 --kind agent --token-file $DATA_DIR/tokens/worker-1.token"

Run an agent worker (on any machine that can reach the URL):
  export SWARMBOARD_URL=$URL_HOST
  export SWARMBOARD_TOKEN_FILE=/path/to/worker-1.token
  python -m swarmboard client ready
  python -m swarmboard client claim-next
  python -m swarmboard client brief <card_id>
EOF
