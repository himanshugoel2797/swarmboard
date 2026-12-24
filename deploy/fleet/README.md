# Fleet instance (home-nuc LXC 119)

Fleet-specific values/notes; generic install/monitor/backup docs are in `../README.md`.

| item | value |
|---|---|
| CT | `119` (`swarmboard`) on `home-nuc`, Debian 12, 2 cores / 1024 MiB / 8 GiB, unprivileged, `onboot: 1` |
| IP / DNS | `10.43.0.119`; AdGuard rewrite `swarmboard.internal -> 10.43.0.119` (LXC 124) |
| URL | http://swarmboard.internal (port 80 inside CT) |
| auth | `--auth token` (LAN deployment; bearer tokens; use TLS/reverse proxy for untrusted networks) |
| code | `/opt/swarmboard` (read-only GitHub deploy key `swarmboard-lxc`; repo is public now) |
| database / storage | `/var/lib/swarmboard/swarmboard.db`, `/var/lib/swarmboard/storage/` |
| actor token files | `/var/lib/swarmboard/tokens/<handle>.token` (0600, owned by `swarmboard`) |
| admin token | `/etc/swarmboard/admin.token` (0600, root-only) |
| monitor | `swarmboard-monitor.timer` 60s; status `/var/lib/swarmboard/monitor/status.json`; alerts via drop-in `SWARMBOARD_NTFY_URLS=http://10.43.0.121:8080/ai_agent,https://ntfy.tenshipp.dev/ai_agent` |
| backups | `swarmboard-backup.timer` daily 03:15 UTC (+<=10m) -> `/var/backups/swarmboard/` (DB + storage, keep 14) |

## Install / upgrade command used on CT 119

```sh
# inside CT 119, from /opt/swarmboard checkout:
./deploy/install.sh --host 0.0.0.0 --port 80 --auth token --seed seeds/seed_tasks.json \
  --ntfy-urls http://10.43.0.121:8080/ai_agent,https://ntfy.tenshipp.dev/ai_agent
```

(Existing DB is preserved on re-run; `--seed` only applies to a fresh DB.)

## DNS rewrite

AdGuard Home (LXC 124) `/opt/AdGuardHome/AdGuardHome.yaml` under `rewrites:`:

```yaml
    - domain: swarmboard.internal
      answer: 10.43.0.119
      enabled: true
```

Back up the yaml first, restart `adguardhome`, verify `nslookup swarmboard.internal` -> `10.43.0.119`.

## Tokens on CT 119

Tokens are root-readable via `pct exec 119 -- cat ...` (or as `swarmboard` via
`/var/lib/swarmboard/tokens/`). Create/rotate as user `swarmboard`:

```sh
runuser -u swarmboard -- sh -c 'cd /opt/swarmboard && python3 -m swarmboard actor create \
  --db /var/lib/swarmboard/swarmboard.db --handle <handle> --kind agent \
  --token-file /var/lib/swarmboard/tokens/<handle>.token'
```

## Monitoring alert drop-in

The installer's `--ntfy-urls` writes
`/etc/systemd/system/swarmboard-monitor.service.d/notify.conf` with the fleet ntfy endpoints
(LAN primary, external fallback). Alerts fire only on health transitions and recovery.

## LXC creation (already done for CT 119)

```sh
pct create 119 local:vztmpl/debian-12-standard_12.12-1_amd64.tar.zst \
  --hostname swarmboard --cores 2 --memory 1024 --swap 512 --rootfs local:8 \
  --net0 name=eth0,bridge=vmbr0,gw=10.43.0.1,ip=10.43.0.119/24 \
  --unprivileged 1 --features nesting=1 --onboot 1 --ostype debian \
  --timezone America/New_York
pct start 119
# inside CT: clone repo, run deploy/install.sh with the fleet flags above
```
