# Deployment (fleet LXC)

swarmboard runs as a small Debian 12 LXC on `home-nuc`, listening on port 80
internally and reachable on the LAN via the AdGuard rewrite
`swarmboard.internal -> 10.43.0.119`.

## Layout

| item | path |
|---|---|
| CT | `119` (`swarmboard`), Debian 12, 2 cores / 1024 MiB / 8 GiB, unprivileged |
| code | `/opt/swarmboard` (git clone via read-only GitHub deploy key, owned by `swarmboard`) |
| database | `/var/lib/swarmboard/swarmboard.db` |
| artifacts | `/var/lib/swarmboard/storage/` |
| service user | `swarmboard` (system user, home `/var/lib/swarmboard`) |
| systemd | `swarmboard.service` on port 80 with `CAP_NET_BIND_SERVICE` |
| monitor | `swarmboard-monitor.timer` every 60s -> `status.json` + ntfy alerts on transitions |
| backups | `swarmboard-backup.timer` daily 03:15 UTC -> `/var/backups/swarmboard/` (keep 14) |
| DNS | AdGuard Home rewrite `swarmboard.internal -> 10.43.0.119` (LXC 124) |

## One-time setup (summary)

On `home-nuc`:

```sh
pct create 119 local:vztmpl/debian-12-standard_12.12-1_amd64.tar.zst \
  --hostname swarmboard --cores 2 --memory 1024 --swap 512 --rootfs local:8 \
  --net0 name=eth0,bridge=vmbr0,gw=10.43.0.1,ip=10.43.0.119/24 \
  --unprivileged 1 --features nesting=1 --onboot 1 --ostype debian \
  --timezone America/New_York
pct start 119
pct exec 119 -- env DEBIAN_FRONTEND=noninteractive apt-get update
pct exec 119 -- env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
  python3 git openssh-client ca-certificates curl
```

Inside the CT (`pct enter 119`):

```sh
useradd --system --create-home --home-dir /var/lib/swarmboard --shell /usr/sbin/nologin swarmboard
install -d -o swarmboard -g swarmboard -m 700 /var/lib/swarmboard/.ssh /var/lib/swarmboard/storage
runuser -u swarmboard -- ssh-keygen -t ed25519 -N '' -f /var/lib/swarmboard/.ssh/id_ed25519
# add /var/lib/swarmboard/.ssh/id_ed25519.pub as a read-only deploy key on the GitHub repo
runuser -u swarmboard -- ssh-keyscan github.com >> /var/lib/swarmboard/.ssh/known_hosts
runuser -u swarmboard -- git clone git@github.com:himanshugoel2797/swarmboard.git /opt/swarmboard
```

Bootstrap the database and tokens (as `swarmboard`):

```sh
runuser -u swarmboard -- sh -c 'cd /opt/swarmboard && python3 -m swarmboard bootstrap \
  --db /var/lib/swarmboard/swarmboard.db --seed /opt/swarmboard/seeds/seed_tasks.json \
  --admin-handle operator --admin-name Operator'
```

Store the printed admin token root-only (e.g. `/etc/swarmboard/admin.token`, mode 0600)
and a copy as `/etc/swarmboard/monitor.token` for the monitor's stats snapshot.
Create additional actor tokens with:

```sh
runuser -u swarmboard -- sh -c 'cd /opt/swarmboard && python3 -m swarmboard actor create \
  --db /var/lib/swarmboard/swarmboard.db --handle <handle> --kind agent'
```

Install units and start:

```sh
cp /opt/swarmboard/deploy/systemd/*.service /opt/swarmboard/deploy/systemd/*.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now swarmboard.service swarmboard-monitor.timer swarmboard-backup.timer
systemctl status swarmboard.service --no-pager
```

DNS rewrite on AdGuard (LXC 124): add `swarmboard.internal -> 10.43.0.119` in
`/opt/AdGuardHome/AdGuardHome.yaml` (under `rewrites:`), back up the yaml first,
then `rc-service adguardhome restart` (or reload via AdGuard UI/API) and verify
`nslookup swarmboard.internal` returns `10.43.0.119`.

## Monitoring

`deploy/swarmboard-monitor.py` runs from `swarmboard-monitor.timer` every 60s and checks:

- `GET http://127.0.0.1/api/health` (HTTP status + payload, latency)
- `systemctl is-active swarmboard.service`
- disk usage on `/var/lib/swarmboard` and `/` (warn at 85%)
- optional `/api/stats` snapshot using `/etc/swarmboard/monitor.token`
  (cards total, ready queue, active claims/attempts, tokens, artifacts)

It writes `/var/lib/swarmboard/monitor/status.json` and sends an ntfy message to
`ai_agent` (LAN `10.43.0.121:8080` with `https://ntfy.tenshipp.dev` fallback)
only when health transitions healthy <-> unhealthy, plus a recovery notice.

View recent monitor output with `journalctl -u swarmboard-monitor.service -n 20 --no-pager`
or `cat /var/lib/swarmboard/monitor/status.json`.

## Backups

`swarmboard-backup.py` uses SQLite's online backup API (WAL-safe) to write
`/var/backups/swarmboard/swarmboard-YYYYmmdd-HHMMSS.db` (mode 0600) and keeps the
last 14. Artifact storage under `/var/lib/swarmboard/storage/` is not included in
the daily DB backup; back it up separately if it grows large.

## Updating the deployment

```sh
runuser -u swarmboard -- git -C /opt/swarmboard pull --ff-only
systemctl restart swarmboard.service
curl -fsS http://127.0.0.1/api/health
```
