# Swarmboard operating runbook

Operational procedures for the swarmboard deployment on LXC 119 (`http://swarmboard.internal`) and
the runtime pieces around it (dispatcher, runner/adapter, gateway, planner, monitoring, backups).

## Deployment layout

| Piece | Where / how |
|---|---|
| swarmboard server | LXC 119, `systemd` unit `swarmboard.service` (`User=swarmboard`, `/opt/swarmboard`) |
| DB | `/var/lib/swarmboard/swarmboard.db` (SQLite WAL) |
| Artifact storage | `/var/lib/swarmboard/storage` |
| Actor tokens | `/var/lib/swarmboard/tokens/<handle>.token` (0600, `swarmboard` user) |
| Operator/admin token | `/etc/swarmboard/admin.token` (root, 0600; actor `operator`, human) |
| Backups | `/var/backups/swarmboard/` on the home-nuc host |
| dsfront (model endpoint) | `http://home-spark0:18893/v1` (LAN `http://10.43.0.63:18893/v1`), `/health`, `/v1/models` |
| Workspaces | per-attempt `<workspace-root>/card-<card>-attempt-<attempt>/`; retention policy applies |

Never commit tokens/secrets to a repo, never pass tokens on command lines (argv is visible in process
listings), never log headers/keys. Prefer `SWARMBOARD_TOKEN_FILE` / `SWARMBOARD_TOKEN` env or the
`--token-file` flag; agent tokens live in the 0600 token directory.

## Server health / deploy / restart

```sh
# health (no auth)
curl -s http://swarmboard.internal/api/health

# inspect service / logs (from a fleet machine)
ssh home-nuc "pct exec 119 -- systemctl status swarmboard.service --no-pager"
ssh home-nuc "pct exec 119 -- journalctl -u swarmboard.service -n 100 --no-pager"

# deploy latest main
ssh home-nuc "pct exec 119 -- runuser -u swarmboard -- git -C /opt/swarmboard pull --ff-only"
ssh home-nuc "pct exec 119 -- systemctl restart swarmboard.service"
curl -s http://swarmboard.internal/api/health

# restart only
ssh home-nuc "pct exec 119 -- systemctl restart swarmboard.service"
```

Run the test suite on a checkout before merging/deploying:
`python -m unittest discover -s tests -v` (Windows: set `PYTHONIOENCODING=utf-8`).

## Tokens: create / rotate / disable

```sh
# create an actor token (admin CLI on the server host; writes 0600 token file)
python -m swarmboard actor create --db /var/lib/swarmboard/swarmboard.db \
  --handle worker-1 --kind agent --token-file /var/lib/swarmboard/tokens/worker-1.token

# rotate (invalidates old token immediately)
python -m swarmboard actor rotate --db /var/lib/swarmboard/swarmboard.db \
  --handle worker-1 --token-file /var/lib/swarmboard/tokens/worker-1.token

# disable an actor
python -m swarmboard actor disable --db /var/lib/swarmboard/swarmboard.db --handle worker-1
```

API equivalent (human/admin actor only): `POST /api/actors/{id}/rotate` and
`POST /api/actors/{id}/disable` with `Authorization: Bearer <human token>`. After rotating, update
any token files/services that use the old token; delete temporary token copies when done.

## Dispatcher (scheduler)

Dispatcher keeps worker slots busy, enforces slot budget/retry/backoff/lease hygiene and triggers
the planner hook when the ready queue is low. Claims are the lock, so it is restart-safe.

```sh
# workers.json (keep tokens in files/env, never in argv)
# [{"handle":"dsfront-runner-1","token_file":"/run/swarmboard/worker-1.token",
#   "max_slots":1,"exec":"python /opt/swarmboard/examples/openai_chat_adapter.py",
#   "model":"default","workspace":"/var/lib/swarmboard/workspaces","labels":["content"]}]

python -m swarmboard dispatch \
  --url http://swarmboard.internal --token-file /run/swarmboard/dispatcher.token \
  --workers-file /etc/swarmboard/workers.json \
  --max-slots 16 --human-reserve 2 \
  --max-attempts 3 --backoff-seconds 30 \
  --planner-threshold 3 --planner-cooldown 300 \
  --planner-cmd "/usr/local/bin/swarmboard-planner-hook" \
  --pause-file /run/swarmboard/pause \
  --log-file /var/log/swarmboard/dispatch.jsonl
```

- One-shot tick (debug/evidence): add `--once --json` (launches workers and exits; children continue).
- `--json` prints metrics (ticks, launches, worker exits/failures, conflicts, retry skips, stale
  leases, planner triggers, pause ticks, last tick); `--log-file` appends JSONL dispatch events.
- Slot budget: `swarm_budget = max_slots - human_reserve` (default 14 of 16). `active_slots =
  max(active claims, running children)`; **any** active claim (including an interactive agent
  holding a card) consumes a slot, so leave headroom or release idle claims.
- Start/stop/restart via systemd (example unit):

```ini
[Unit]
Description=swarmboard dispatcher
After=network-online.target swarmboard.service
[Service]
User=swarmboard
EnvironmentFile=/etc/swarmboard/dispatcher.env
ExecStart=/usr/bin/python3 -m swarmboard dispatch --workers-file /etc/swarmboard/workers.json \
  --url http://swarmboard.internal --token-file /run/swarmboard/dispatcher.token \
  --max-slots 16 --human-reserve 2 --planner-threshold 3 \
  --planner-cmd /usr/local/bin/swarmboard-planner-hook --pause-file /run/swarmboard/pause
Restart=always
RestartSec=5
[Install]
WantedBy=multi-user.target
```

```sh
systemctl start|stop|restart|status swarmboard-dispatcher.service
```

## Pause / resume

- **Dispatcher pause:** create the pause file (`--pause-file`, e.g. `/run/swarmboard/pause`):
  `install -d /run/swarmboard && touch /run/swarmboard/pause`. While present, dispatcher admits no
  new cards and fires no planner triggers; running workers continue. Resume: `rm
  /run/swarmboard/pause`. The gateway creates/removes this same file automatically while a human
  is active.
- **Gateway human-active throttle:** automatic for `--human-active-window` seconds after human
  activity; new swarm requests get `429 swarm_throttled` + `Retry-After` and excess in-flight
  swarm streams are preempted to `--swarm-throttle-target` at chunk boundaries.
- **Manual worker preemption:** `swarmboard client release <card>` (or let the lease expire);
  runner heartbeats detect lost leases and finish attempts as `preempted` (card returns to Ready).
- Check state: `GET /api/dashboard`, `swarmboard client dashboard`, dispatcher `--log-file`.

## Runner / adapter (dsfront example)

```sh
export SWARMBOARD_LLM_URL=http://home-spark0:18893/v1
export SWARMBOARD_LLM_MODEL=default
export SWARMBOARD_LLM_API_KEY=EMPTY   # dsfront currently serves without auth (DSGB10_KEY_FILE=none)

python -m swarmboard runner \
  --url http://swarmboard.internal --token-file /run/swarmboard/worker-1.token \
  --exec "python /opt/swarmboard/examples/openai_chat_adapter.py" \
  --model default --workspace /var/lib/swarmboard/workspaces \
  --lease 1800 --timeout 600 --budget-seconds 600 --max-steps 5 --max-tokens 20000
```

- `--card <id>` runs a specific card (dispatcher-directed mode); without it the runner claims the
  next Ready card; `--loop` keeps polling.
- The adapter receives `brief.md`, `context.json`, env `SWARMBOARD_*`, writes `result.json` and
  `artifacts/`; the runner uploads artifacts/transcript, records `model_call` metrics, enforces
  timeout/budget/steps/tokens, heartbeats the lease and redacts tokens. See
  `docs/ADAPTER_CONTRACT.md`.
- For tool-using/code tasks point `--exec` at a harness adapter (OpenCode/DeepSeek Harness) instead
  of the single-shot `openai_chat_adapter.py`.
- dsfront check: `curl -s http://home-spark0:18893/health` → `ok`; `/v1/models` lists `default` and
  `default-unfiltered`.

## Human-priority gateway

> Status note (2026-12-24): card #9 (`card-9-human-priority-gateway` @ `a197171`) is verified Done
> but was not merged into main `613fbec` / deployed on LXC 119 at milestone time; see follow-up
> card #19 (merge+deploy) and #18 (production deployment in front of dsfront). The commands below
> apply once #19 is merged/deployed.

```sh
export SWARMBOARD_GATEWAY_HUMAN_KEYS="<human-key>"   # comma-separated; prefer env/secret store over argv
export SWARMBOARD_GATEWAY_SWARM_KEYS="<swarm-key>"

python -m swarmboard gateway \
  --listen-host 127.0.0.1 --listen-port 8088 \
  --upstream http://home-spark0:18893 \
  --total-slots 16 --human-reserve 2 --swarm-throttle-target 2 \
  --human-active-window 30 --admission-timeout 10 \
  --pause-file /run/swarmboard/pause
```

- Clients send `X-Swarmboard-Priority: human|swarm` (or use configured API keys); humans can use
  the reserved slots, swarm is capped at `total_slots - human_reserve`.
- `GET /gateway/stats` shows active/admitted/throttled/preempted counts, human/swarm TTFT and
  durations, pause-file state. `GET /gateway/health` for liveness.
- Bind localhost/tailnet only; put TLS/reverse-proxy auth in front for untrusted networks. Logs
  never include headers/keys. Stop/start via systemd; ensure the dispatcher uses the same
  `--pause-file`.

## Planner

```sh
# 1) external planner/agent reads context (capability map + stats + open questions + failures + successors)
python -m swarmboard planner --context --url http://swarmboard.internal --token-file /run/swarmboard/planner.token > context.json
# 2) external planner produces proposals JSON, then apply (validate/dedupe/guardrails/limits)
python -m swarmboard planner --proposals proposals.json --dry-run --json \
  --url http://swarmboard.internal --token-file /run/swarmboard/planner.token
python -m swarmboard planner --proposals proposals.json \
  --url http://swarmboard.internal --token-file /run/swarmboard/planner.token
```

- Dispatcher triggers `--planner-cmd` when ready queue < `--planner-threshold` (cooldown 300s,
  skipped while paused), passing `SWARMBOARD_PLANNER_READY_COUNT/THRESHOLD/ACTIVE_SLOTS/BUDGET`.
- Defaults: max 3 new cards/run, dedupe Jaccard 0.6, ready threshold 3, `--dry-run`/`--force`;
  guardrails in `docs/PLANNER_CHARTER.md` (planner cannot weaken verification, auth/audit/logging,
  budgets, retention/backup/monitoring; only Backlog/Ready cards; no protected labels).
- `python -m swarmboard capabilities [--json]` prints the living capability map
  (`docs/CAPABILITY_MAP.md`).

## Monitoring / alerts

```sh
# one-shot summary / JSON / Prometheus
python -m swarmboard monitor --db /var/lib/swarmboard/swarmboard.db --once
python -m swarmboard monitor --db /var/lib/swarmboard/swarmboard.db --once --json
python -m swarmboard monitor --db /var/lib/swarmboard/swarmboard.db --once --prometheus

# continuous loop with webhook alerts (cooldown/dedupe state file)
python -m swarmboard monitor --db /var/lib/swarmboard/swarmboard.db --interval 60 \
  --alert-webhook https://hooks.example/swarmboard --alert-cooldown 300 \
  --alert-state /var/lib/swarmboard/alert_state.json
```

- API: `GET /api/dashboard`, `GET /api/alerts` (threshold overrides as query params),
  `GET /api/metrics/prometheus` (Bearer auth). UI: sidebar **Dashboard** (15s auto-refresh).
- Alert rules/thresholds are documented in README (`stuck_card`, `lease_expiring`,
  `over_budget_attempt`, `over_budget_card`, `repeated_failures`, `runaway_loop`).
- Quick checks: `curl -H "Authorization: Bearer $TOKEN" http://swarmboard.internal/api/alerts`.

## Backup / restore

```sh
# backup DB + artifact storage (sha256 manifest) and prune old backups
python -m swarmboard backup --db /var/lib/swarmboard/swarmboard.db \
  --storage /var/lib/swarmboard/storage --backup-dir /var/backups/swarmboard --keep 14

# restore (stop the service first; --force overwrites)
ssh home-nuc "pct exec 119 -- systemctl stop swarmboard.service"
python -m swarmboard restore --backup /var/backups/swarmboard/swarmboard-YYYYmmdd-HHMMSS \
  --db /var/lib/swarmboard/swarmboard.db --storage /var/lib/swarmboard/storage --force
ssh home-nuc "pct exec 119 -- systemctl start swarmboard.service"
curl -s http://swarmboard.internal/api/health
```

Backups on home-nuc host: `/var/backups/forgejo/` is unrelated; swarmboard backups live in
`/var/backups/swarmboard/`. Artifact retention cleanup (old files/rows, keeps summaries/events):
`python -m swarmboard cleanup --db ... --storage ... --older-than-days N [--dry-run] [--json]`.
FTS/retrieval indexes are derived and rebuildable: `python -m swarmboard reindex --db ...`,
`python -m swarmboard retrieval rebuild --db ...`.

## Recovery playbook

1. **Service unhealthy:** `systemctl restart swarmboard.service`; check health and
   `journalctl -u swarmboard.service -n 200`; verify disk space (`df -h /var/lib/swarmboard`).
2. **DB/storage corruption or bad deploy:** stop service, restore latest backup with `--force`,
   start service, verify `/api/health` + `/api/stats`; rebuild derived indexes (`reindex`,
   `retrieval rebuild`) if needed.
3. **Stuck card / stale claim:** inspect `/api/cards/{id}` and `/api/alerts`; wait for lease expiry
   or `swarmboard client release <card>`; retry via dispatcher (backoff/max-attempts) or move to
   Blocked with a comment. Never mark Done manually — verification gate requires a different actor.
4. **Runaway/failed worker:** stop dispatcher or touch pause file; inspect attempt transcript and
   alerts (`runaway_loop`, `over_budget_attempt`, `repeated_failures`); kill orphan worker process
   if needed; card returns to Ready on failed/preempted attempts.
5. **Lost/compromised token:** rotate actor (`actor rotate` / API rotate), update token files and
   restart dependent services; delete temp copies; check `events`/audit trail.
6. **dsfront down:** `/health` fails → workers' adapter calls fail with exit non-zero → attempts
   fail and cards return to Ready; dispatcher retries with backoff up to `--max-attempts`; pause
   dispatcher (`touch pause`) until dsfront is healthy, then resume (`rm pause`).
7. **Emergency stop:** `systemctl stop swarmboard-dispatcher.service`; optionally
   `systemctl stop swarmboard.service`; in-flight attempts finish as preempted on lease loss.
