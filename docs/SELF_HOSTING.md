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
- `sandbox`: mode (`auto`|`bwrap`|`fallback`), allowed_env, command_timeout_seconds, max_output_bytes, browser_egress_allowlist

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
