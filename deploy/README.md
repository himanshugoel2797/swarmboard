# Deployment (fleet LXC + fresh install)

Everything for a fresh install lives in this directory and is wired into
[`install.sh`](install.sh):

```sh
git clone https://github.com/himanshugoel2797/swarmboard.git
cd swarmboard
sudo ./deploy/install.sh
```

`install.sh` is idempotent (safe to re-run for upgrades) and does the whole install on a
Debian/Ubuntu host, VM, or LXC:

1. installs missing prerequisites (`python3`, `git`, `curl`, CA certs) and verifies SQLite FTS5
2. creates system user `swarmboard` and directories (`/var/lib/swarmboard`, `.../storage`,
   `.../tokens`, `/etc/swarmboard`, `/var/backups/swarmboard`)
3. clones the repo into `/opt/swarmboard` (or copies the current checkout / pulls on upgrade)
4. initializes `/var/lib/swarmboard/swarmboard.db` and imports `seeds/seed_tasks.json`
   (board `swarm-build`: 15 main cards + 15 nested verification children)
5. writes the admin token to `/etc/swarmboard/admin.token` (0600) and a monitor copy
6. installs and starts `swarmboard.service`, `swarmboard-monitor.timer`, `swarmboard-backup.timer`
7. waits for `/api/health` and prints the URL, token path, and next steps

Options: `--port 80 --host 0.0.0.0 --admin-handle operator --admin-name Operator --repo-url URL`.
Environment overrides for paths: `SWARMBOARD_INSTALL_DIR`, `SWARMBOARD_DATA_DIR`,
`SWARMBOARD_ETC_DIR`, `SWARMBOARD_BACKUP_DIR`, `SWARMBOARD_USER`.

## Fleet instance

| item | value |
|---|---|
| CT | `119` (`swarmboard`) on `home-nuc`, Debian 12, 2 cores / 1024 MiB / 8 GiB, unprivileged, `onboot: 1` |
| IP / DNS | `10.43.0.119`; AdGuard rewrite `swarmboard.internal -> 10.43.0.119` (LXC 124) |
| URL | http://swarmboard.internal (port 80 inside the CT) |
| code | `/opt/swarmboard` (read-only GitHub deploy key `swarmboard-lxc`; public repo now) |
| database | `/var/lib/swarmboard/swarmboard.db` |
| artifacts | `/var/lib/swarmboard/storage/` |
| actor token files | `/var/lib/swarmboard/tokens/<handle>.token` (0600, owned by `swarmboard`) |
| admin token | `/etc/swarmboard/admin.token` (0600, root-only) |
| monitor | `swarmboard-monitor.timer` every 60s; status at `/var/lib/swarmboard/monitor/status.json` |
| backups | `swarmboard-backup.timer` daily 03:15 UTC (+ up to 10m delay) -> `/var/backups/swarmboard/` (keep 14) |

### LXC creation (already done for CT 119)

```sh
pct create 119 local:vztmpl/debian-12-standard_12.12-1_amd64.tar.zst \
  --hostname swarmboard --cores 2 --memory 1024 --swap 512 --rootfs local:8 \
  --net0 name=eth0,bridge=vmbr0,gw=10.43.0.1,ip=10.43.0.119/24 \
  --unprivileged 1 --features nesting=1 --onboot 1 --ostype debian \
  --timezone America/New_York
pct start 119
# inside the CT (or via pct exec):
#   git clone https://github.com/himanshugoel2797/swarmboard.git /tmp/swarmboard-src
#   /tmp/swarmboard-src/deploy/install.sh
```

The existing CT 119 was set up with a read-only deploy key so `/opt/swarmboard` can pull.
DNS rewrite in AdGuard (LXC 124, `/opt/AdGuardHome/AdGuardHome.yaml` under `rewrites:`):

```yaml
    - domain: swarmboard.internal
      answer: 10.43.0.119
      enabled: true
```

Back up the yaml, restart `adguardhome`, verify `nslookup swarmboard.internal` returns
`10.43.0.119`. Any machine with LAN/DNS access can also use `http://10.43.0.119` directly.

## Tokens (why + how)

Per-actor bearer tokens are the auth model (see README "Authentication model"): remote workers on
different machines need auth, and claims/attempts/verification/audit need durable per-actor identity.
Tokens are stored hashed on the server and written to 0600 files on creation/rotation.

On the LXC, create an actor token file (run as the `swarmboard` user so DB/WAL ownership stays right):

```sh
runuser -u swarmboard -- sh -c 'cd /opt/swarmboard && python3 -m swarmboard actor create \
  --db /var/lib/swarmboard/swarmboard.db --handle worker-1 --kind agent \
  --token-file /var/lib/swarmboard/tokens/worker-1.token'
```

Rotate a token (old one immediately invalid):

```sh
runuser -u swarmboard -- sh -c 'cd /opt/swarmboard && python3 -m swarmboard actor rotate \
  --db /var/lib/swarmboard/swarmboard.db --handle worker-1 \
  --token-file /var/lib/swarmboard/tokens/worker-1.token'
```

Read the admin token on the host: `ssh home-nuc 'pct exec 119 -- cat /etc/swarmboard/admin.token'`.

## Monitoring

`deploy/swarmboard-monitor.py` runs from `swarmboard-monitor.timer` every 60s (after 60s boot
delay, with 3 health retries to avoid startup races) and checks:

- `GET http://127.0.0.1:<port>/api/health` (HTTP status, payload, latency)
- `systemctl is-active swarmboard.service`
- disk usage on the data dir and `/` (warn at 85%)
- optional `/api/stats` snapshot using `/etc/swarmboard/monitor.token`
  (cards total, ready queue, active claims/attempts, tokens, artifacts)

It writes `/var/lib/swarmboard/monitor/status.json` and sends an ntfy message to `ai_agent`
(LAN `10.43.0.121:8080` with `https://ntfy.tenshipp.dev` fallback) only when health transitions
healthy <-> unhealthy, plus a recovery notice.

Inspect with `journalctl -u swarmboard-monitor.service -n 20 --no-pager` or
`cat /var/lib/swarmboard/monitor/status.json`.

## Backups

`deploy/swarmboard-backup.py` uses SQLite's online backup API (WAL-safe) to write
`/var/backups/swarmboard/swarmboard-YYYYmmdd-HHMMSS.db` (0600) and keeps the last 14. Artifact
storage under `/var/lib/swarmboard/storage/` is not included in the daily DB backup; back it up
separately if it grows large.

## Updating the deployment

```sh
runuser -u swarmboard -- git -C /opt/swarmboard pull --ff-only
systemctl restart swarmboard.service
curl -fsS http://127.0.0.1/api/health
```

or re-run `deploy/install.sh` (it pulls, re-renders units, restarts, and health-checks).
