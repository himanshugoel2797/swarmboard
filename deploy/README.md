# Deployment

## Installer (Debian/Ubuntu host or LXC, systemd)

```bash
sudo ./deploy/install.sh --host 0.0.0.0 --port 8765 --auth token \
  --upstream http://llm.internal/v1 \
  --workers 4 --reviewers 2 [--demo-data] [--config ./config.json]
```

Creates:
- `/opt/swarmboard` (code), `/var/lib/swarmboard/{swarmboard.db,storage,workspaces,tokens}`, `/var/backups/swarmboard`
- `/etc/swarmboard/config.json` (640 root:swarmboard), `/etc/swarmboard/operator.token` (640 root:swarmboard)
- systemd `swarmboard.service` (API/UI + proxy + agents) and `swarmboard-backup.timer` (daily backup, keep 14)

Worker identities: `builder-*.token` / `reviewer-*.token` in `/var/lib/swarmboard/tokens/`, registered in config `agents.workers`.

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
