# Deployment

## Installer (Debian/Ubuntu host or LXC, systemd)

```bash
sudo ./deploy/install.sh --host 0.0.0.0 --port 8765 --auth token \
  --upstream http://llm.internal/v1 \
  --workers 4 --reviewers 2 [--demo-data] [--config ./config.json]
```

Creates:
- `/opt/swarmboard` (code), `/var/lib/swarmboard/{swarmboard.db,storage,workspaces,tokens}`, `/var/backups/swarmboard`
- `/etc/swarmboard/config.json` (600 root:root), `/etc/swarmboard/operator.token` (600 root:root)
- systemd `swarmboard.service` (API/UI + proxy + agents) and `swarmboard-backup.timer` (daily backup, keep 14)

Worker identities: `builder-*.token` / `reviewer-*.token` in `/var/lib/swarmboard/tokens/`, registered in config `agents.workers`.

The generated `/etc/swarmboard/config.json` includes a disabled `notifications` section (`enabled: false`, `ntfy_url: "http://10.43.0.121:8080"`, `topic: "ai_agent"`, `min_interval_seconds: 300`, `max_per_hour: 10`, `interval_seconds: 60`, `timeout_seconds: 5`). To enable high-severity ntfy alerts: set `notifications.enabled=true` (and LAN/external `ntfy_url`), set the project's `notify` policy to `ntfy` (Admin -> Edit policy or `PATCH /api/projects/{id}`), preview with `python3 -m swarmboard notify --dry-run --config /etc/swarmboard/config.json`, then test with `POST /api/notifications/test` (human token). See `docs/SELF_HOSTING.md` "Optional: ntfy notifications".

## Docker

```bash
docker compose up -d --build
# UI/API + proxy http://127.0.0.1:8765 (OpenAI-compatible proxy at /v1)
# operator token: ./data/operator.token
```

## systemd units

- `swarmboard.service`: `python3 -m swarmboard serve --config /etc/swarmboard/config.json`
- `swarmboard-backup.service`/`.timer`: daily `python3 -m swarmboard backup --config /etc/swarmboard/config.json --backup-dir /var/backups/swarmboard --keep 14`

## Health

`curl http://127.0.0.1:8765/healthz` → `{"ok":true,"schema_version":7,...}`.
