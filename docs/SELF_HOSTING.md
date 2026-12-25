# Self-hosting, operations, backup/restore

## Local

```bash
python -m swarmboard init --db data/swarmboard.db --storage data/storage \
  --operator-token-file ~/.config/swarmboard/operator.token --demo-data \
  --create-workers 2 --create-reviewers 2
python -m swarmboard serve --db data/swarmboard.db --storage data/storage
```

Worker tokens are written next to the operator token (`builder-N.token`, `reviewer-N.token`); register them in config `agents.workers` with `role: builder|reviewer|both` and a `model`.

## Fleet/LXC install

`deploy/install.sh` (as root) installs code to `/opt/swarmboard`, user `swarmboard`, data `/var/lib/swarmboard` (DB, storage, workspaces, tokens), config `/etc/swarmboard/config.json`, operator token `/etc/swarmboard/operator.token` (600 root:root), systemd `swarmboard.service` (API/UI + proxy + agents), and `swarmboard-backup.timer` (daily 03:15, keeps 14). Example:

```bash
sudo ./deploy/install.sh --host 0.0.0.0 --port 8765 --auth token \
  --upstream http://llm.internal/v1 \
  --workers 4 --reviewers 2 --planners 1
```

`--planners N` (default 1) creates `planner-N` identities with `role='planner'` and registers them as planner workers; existing installs can add one with `python -m swarmboard actor create planner-1 --kind agent --role planner --token-file /var/lib/swarmboard/tokens/planner-1.token` (as the service user) and adding `{"handle": "planner-1", "role": "planner", "token_file": "..."}` to `agents.workers`.

Defaults for the local deployment: proxy mounted at `/v1` on the main port, upstream `http://llm.internal/v1`, proxy auto-discovers all models, `total_concurrency 16`, `swarm_concurrency 14`, `human_idle_seconds 60`.

## Optional: browser tool (Playwright)

The built-in browser tool needs Playwright importable by the service Python. On Debian/Ubuntu LXC/host:

```bash
apt-get install -y python3-venv libatomic1
python3 -m venv /opt/swarmboard-venv
/opt/swarmboard-venv/bin/pip install playwright
/opt/swarmboard-venv/bin/playwright install-deps chromium
runuser -u swarmboard -- /opt/swarmboard-venv/bin/playwright install chromium
# run the service with the venv python:
mkdir -p /etc/systemd/system/swarmboard.service.d
printf '[Service]\nExecStart=\nExecStart=/opt/swarmboard-venv/bin/python -m swarmboard serve --config /etc/swarmboard/config.json\n' > /etc/systemd/system/swarmboard.service.d/playwright.conf
systemctl daemon-reload && systemctl restart swarmboard
```

Without Playwright the browser tool returns a clear `browser_unavailable` tool error (agents fall back to HTTP/shell checks). Browser egress is restricted to `sandbox.browser_egress_allowlist` plus the local board URL.

## Config

See `docs/config.example.json`. Keys:
- `server`: host, port, auth_mode (`token`|`none`), default_actor, cors_origin
- `storage`: db_path, storage_dir, workspace_root
- `proxy`: enabled, upstream_base_url, upstream_api_key(_env), discovery.refresh_seconds, total_concurrency, swarm_concurrency, human_idle_seconds, request_timeout_seconds, models (per-model overrides), require_auth, default_class
- `agents`: enabled, poll_seconds, lease_seconds, heartbeat_seconds, max_attempt_seconds, compaction.{enabled,threshold_ratio,reserve_tokens,keep_recent_turns,summarize_with_model,max_tool_output_inline}, workers[{handle,token_file,role,model,max_concurrency}]
- `notifications`: enabled (default false), ntfy_url (LAN `http://10.43.0.121:8080` or `https://ntfy.tenshipp.dev`), topic (default `ai_agent`), min_interval_seconds (default 300), max_per_hour (default 10), interval_seconds (dispatcher loop, default 60), timeout_seconds (default 5)
- `sandbox`: mode (`auto`|`bwrap`|`fallback`), allowed_env, command_timeout_seconds, max_output_bytes, browser_egress_allowlist

## Optional: ntfy notifications (high-severity attention)

Notifications are **off by default** and are opt-in per project as well: only high-severity attention items (blocked/quarantined card, project budget exhausted, integration conflict/protected-path violation/failed) in projects with `notify='ntfy'` are sent. Medium/low items (Needs Improvement, stalled review, pending plan, paused project, pending integration) never notify. Payloads contain only attention metadata (`<host>: <short>` title, card/project title, detail) with secret-like patterns scrubbed - never tokens, prompts, transcripts, or proxy content.

Example config section (see `docs/config.example.json`):

```json
"notifications": {
  "enabled": true,
  "ntfy_url": "http://10.43.0.121:8080",
  "topic": "ai_agent",
  "min_interval_seconds": 300,
  "max_per_hour": 10,
  "interval_seconds": 60,
  "timeout_seconds": 5
}
```

Enable it for a project (human/planner, Admin -> Edit policy or API):

```bash
curl -s -X PATCH http://127.0.0.1:8765/api/projects/1 \
  -H "Authorization: Bearer $OPERATOR_TOKEN" -H 'Content-Type: application/json' \
  -d '{"notify":"ntfy"}'
```

Verify safely without spamming a real topic:

```bash
# preview eligible items + rate/dedupe state; sends nothing
python -m swarmboard notify --dry-run --config /etc/swarmboard/config.json
# human-triggered single test message through configured ntfy_url/topic
curl -s -X POST http://127.0.0.1:8765/api/notifications/test \
  -H "Authorization: Bearer $OPERATOR_TOKEN" -d '{}'
# inspect delivery rows (dedupe/rate-limit state, status/error)
curl -s http://127.0.0.1:8765/api/notifications -H "Authorization: Bearer $OPERATOR_TOKEN"
```

For a local fake endpoint test, point `notifications.ntfy_url` at a throwaway local HTTP server (the test suite's `tests/test_notify_attention.py` does exactly this with a fake ntfy server on `127.0.0.1`), run `swarmboard notify --dry-run` first, then `swarmboard notify`; the dispatcher loop picks up the same config every `interval_seconds` when enabled. Delivery failures are recorded (`status='failed'`) and retried after `min_interval_seconds`; `notifications.key` dedupes sent items and attention acks exclude acknowledged items from future digests.

## Backup & restore

```bash
python -m swarmboard backup --config /etc/swarmboard/config.json --backup-dir /var/backups/swarmboard --keep 14
python -m swarmboard restore <backup_dir> --config /etc/swarmboard/config.json --force
```

Backup copies SQLite consistently (integrity check), tars storage, writes `manifest.json` (sha256s, sizes, integrity). Restore verifies hashes/integrity.

## Tokens

- Operator token at `/etc/swarmboard/operator.token`; worker tokens in `/var/lib/swarmboard/tokens/` (0600 service user).
- Rotate: `python -m swarmboard actor rotate <handle> --config ... --token-file ...` (or Admin UI / `POST /api/actors/{id}/rotate-token`). Old token stops working immediately. Deliver operator tokens privately.

## Archive/reset of a previous deployment

Archive first: git branch/tag/bundle + DB/storage/config/tokens tar with SHA256SUMS; verify tar listing and DB integrity; keep the archive outside the live data dir. Then reset: fresh DB + rotated tokens + reinstall via `deploy/install.sh`. Never delete the only archive of old data.

## Protected paths and merge gate

No auto-merge, auto-push, or auto-deploy. Agents submit patches/branches/artifacts/transcripts; independent reviewers run trusted acceptance tests from base/main in a fresh worktree; maintainer/operator merges.
