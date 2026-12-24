# swarmboard

Minimal kanban + record-keeping substrate for a self-building agent swarm.

The task ledger is the system of record. Agent sessions are disposable executions whose
attempts, events, transcripts, artifacts, token/cost metrics, and verification are attached to
cards. The substrate does not embed a model loop: a reference worker adapter runs any harness
command against a claimed card, and the swarm's runner/dispatcher/gateway are built out from the
preloaded seed task queue.

**Current status (v0.2 redesign):**
- SQLite ledger + JSON REST API + tiny vanilla-JS UI (stdlib-only Python 3.10+).
- **Verification gate enforced server-side**: `succeeded` attempt → `Review`; `Done` only via
  `POST /api/cards/{id}/verify` by a different actor (or a recorded human override).
- **Auth modes**: safe local default (`--auth none`, bound to `127.0.0.1`, actor attribution via
  `X-Swarmboard-Actor`), opt-in bearer-token mode (`--auth token`) for LAN/multi-machine use.
- **Reference worker + demo**: `swarmboard worker --exec mock|"<command>"` and `swarmboard demo`.
- **Fresh-install ops**: `deploy/install.sh` (service + monitor + backup), Dockerfile/compose,
  GitHub Actions CI, `swarmboard backup`/`restore` (DB + artifacts), generic opt-in monitor.
- Seed queue: 14 tasks (seed kit card in Review; v1 runtime/observability tasks Ready; deferred v2
  tasks Backlog). No duplicated verification-child cards.

See [docs/AGENT_PROTOCOL.md](docs/AGENT_PROTOCOL.md) for worker flow, [docs/SPEC.md](docs/SPEC.md)
for the substrate contract, [deploy/README.md](deploy/README.md) for generic deployment, and
[deploy/fleet/README.md](deploy/fleet/README.md) for the fleet LXC instance.

## 60-second demo (no install, no token)

```sh
git clone https://github.com/himanshugoel2797/swarmboard.git
cd swarmboard
python -m swarmboard demo
```

`demo` creates a temp DB + server, runs a mock worker (claim → attempt → transcript/artifacts →
finish → **Review**), then has a separate reviewer actor verify it → **Done**, and prints what
happened. Pass `--keep` or `--dir DIR` to inspect the DB/UI afterwards.

## Local server

```sh
# Fresh DB + demo card (default safe local mode: 127.0.0.1:8765, --auth none)
python -m swarmboard init --db data/swarmboard.db --demo
python -m swarmboard serve --db data/swarmboard.db --auth none --port 8765
# open http://127.0.0.1:8765 (no token needed; actor defaults to operator)

# Work the demo card with the mock worker, then verify as a different actor
SWARMBOARD_URL=http://127.0.0.1:8765 SWARMBOARD_ACTOR=demo-worker \
  python -m swarmboard worker --exec mock
SWARMBOARD_URL=http://127.0.0.1:8765 SWARMBOARD_ACTOR=demo-reviewer \
  python -m swarmboard client verify <card_id> --result verified --evidence "checked artifacts"
```

Optional self-build seed queue:

```sh
python -m swarmboard bootstrap --db data/swarmboard.db --seed seeds/seed_tasks.json
```

### Docker

```sh
docker compose up --build
# http://127.0.0.1:8765 (published to localhost only; data in ./data)
```

Set `SWARMBOARD_AUTH=token` (and put TLS/reverse proxy in front for untrusted networks) or
`SWARMBOARD_SEED=/opt/swarmboard/seeds/seed_tasks.json` in `docker-compose.yml` as needed.

### Systemd / LXC fresh install

```sh
git clone https://github.com/himanshugoel2797/swarmboard.git
cd swarmboard
sudo ./deploy/install.sh        # safe local default: 127.0.0.1:8765, --auth none, demo card
```

`deploy/install.sh` is idempotent and installs the system user, code (`/opt/swarmboard`), DB
(`/var/lib/swarmboard/swarmboard.db`), storage (`/var/lib/swarmboard/storage`), hardened
`swarmboard.service`, `swarmboard-monitor.timer` (60s health/service/disk/read-only DB stats;
alerts opt-in via `--ntfy-urls` or a webhook drop-in), and `swarmboard-backup.timer` (daily DB +
artifact storage backup, keep 14). For a LAN/multi-machine deployment use:

```sh
sudo ./deploy/install.sh --host 0.0.0.0 --port 80 --auth token --seed seeds/seed_tasks.json \
  --ntfy-urls http://10.43.0.121:8080/ai_agent
```

Options: `--port --host --auth --seed --admin-handle --admin-name --repo-url --ntfy-urls`.
Create actor token files (token mode) with `actor create --token-file`; rotate/disable with
`actor rotate`/`actor disable`.

## Authentication model

**Default: local single-trust-domain mode (`--auth none`), bound to `127.0.0.1`.** No tokens are
needed; requests are attributed to an actor via `X-Swarmboard-Actor` (client `--actor`/env
`SWARMBOARD_ACTOR`, default `operator`). This is the right default for a fresh local install:
tokens on localhost protect nothing, and they create secret-distribution chores.

**Opt-in: bearer-token mode (`--auth token`)** for LAN/multi-machine deployments (the 4 Sparks,
NAS, laptop). Per-actor tokens give durable identity for claim/lease ownership, attempt/event
attribution, audit, and no-self-verification; a shared token or unauthenticated `X-Actor` header
would be spoofable. Tokens are hashed at rest, written/printed once at `actor create`/`rotate`
(`--token-file`, mode 0600), and can be rotated/disabled. Use HTTPS/reverse-proxy or a trusted
network in token mode (plain HTTP on a LAN exposes bearer tokens to sniffing).

CORS is disabled by default (same-origin UI works); `--cors-origin URL` enables one origin only —
never `*` with `Authorization`. The health monitor runs on the same host, needs no admin token,
and reads stats from the SQLite DB read-only. `serve`/`install.sh` refuse `--auth none` on a
non-loopback bind unless `--insecure` is passed explicitly (the default actor `operator` is human).

## Verification gate

Canonical lifecycle: `Backlog → Ready → In Progress → Review → Done` (+ `Blocked`, `Cancelled`).
`status` is the single lifecycle field (`outcome` is retired).

- Attempt `succeeded` always moves the card to **Review** — it can never move a card to Done.
  `POST /api/attempts/{id}/finish` rejects `outcome`/`card_status` bypass fields.
- `POST /api/cards/{id}/verify` with `{"result":"verified"|"disputed","evidence":"..."}` is only
  allowed while the card is in Review, and only by an actor who is **not** the card creator and
  **not** any attempt author (`403 self_verification` otherwise).
- `verified` → **Done** (stores verifier/time/evidence, auto-promotes dependent `Backlog` cards);
  `disputed` → **Ready** with evidence recorded for rework.
- Humans can override status directly (e.g. force Done); the event log records `override: true`.
- Non-human agents cannot PATCH a card to Done or make invalid transitions; metadata edits require
  being the creator, the active lease holder, or a human; only the lease holder mutates a claimed card.
  Terminal cards (`Done`/`Cancelled`) and cards in `Review` are immutable to non-humans
  (`card_terminal`/`card_in_review`); metadata edits are audited as `card_edited` events (old/new values,
  description hashed).
- **Lease fencing:** attempt writes/finish require the attempt actor to still hold the active lease;
  a stale worker gets `409 claim_lost` and a conditional update prevents it from clearing a new owner's
  claim. Humans can close orphaned attempts without touching another actor's lease.
- **Claim readiness:** `claim` rejects unmet dependencies (`409 not_ready`), Review cards
  (`409 not_claimable`), and non-human Backlog claims (move to Ready first); humans may override.
- No blanket verification-child cards: verification is a state-machine action on the card.
- **Review workflow:** cards entering Review are tracked with `review_entered_at` and an optional
  `assigned_reviewer_id`; see the Review workflow section below. The base still assumes a trusted
  swarm where any eligible non-author actor may verify an unassigned Review card.

## How agents are invoked

1. **Try it:** `python -m swarmboard demo` (mock worker + independent verification).
2. **Production runner / worker adapter:** `swarmboard runner` (alias `swarmboard worker`)
   `[--loop] [--exec CMD] [--lease 1800] [--budget-seconds N] [--max-steps N] [--max-tokens N]
   [--no-resume]` claims a ready card, starts an attempt (recording `budget_seconds`/`max_steps`),
   writes `brief.md` + `context.json` (card, attempt, workspace, `resume_session_id`,
   budget/steps/tokens, previous attempts) into a per-attempt workspace under the workspace root,
   runs `CMD` (or built-in `mock`) with env `SWARMBOARD_URL`, `SWARMBOARD_ACTOR`/token,
   `SWARMBOARD_CARD_ID`, `SWARMBOARD_ATTEMPT_ID`, `SWARMBOARD_WORKSPACE`, `SWARMBOARD_BRIEF`,
   `SWARMBOARD_CONTEXT`, `SWARMBOARD_TIMEOUT`, optional `SWARMBOARD_BUDGET_SECONDS`,
   `SWARMBOARD_MAX_STEPS`, `SWARMBOARD_MAX_TOKENS`, `SWARMBOARD_RESUME_SESSION_ID`; uploads
   `artifacts/*`, `result.json` (optional: `summary`, `session_id`, token metrics, `steps`,
   `status`), and a JSONL transcript; records metrics/budget events and finishes
   (Review/Ready). Enforces wall-clock budget (`--budget-seconds`, default `--timeout`), step/token
   budgets (adapter-reported), lease heartbeats, cancellation/preemption, and redacts the actor
   token from transcripts/artifacts. `--exec` is trusted/operator-configured and shell-evaluated
   (adapters inherit the env incl. the actor token); workspaces are retained for debugging/audit.
   Integration choice + full contract: [docs/ADAPTER_CONTRACT.md](docs/ADAPTER_CONTRACT.md) and
   [docs/AGENT_PROTOCOL.md](docs/AGENT_PROTOCOL.md); example OpenAI-compatible adapter in
   `examples/openai_chat_adapter.py`.
3. **External harnesses:** point `--exec` at an existing harness command (OpenCode, DeepSeek
   Harness `dsh`, custom script) or use the `swarmboard client` CLI interactively. Seed task
   `runner-loop` owns the production harness-integration decision/contract and stores harness
   session ids on attempts (`session_id` column).
4. **Self-hosting runtime:** seed tasks `runner-loop`, `dispatcher-scheduler`,
   `human-priority-gateway`, etc. build the scheduler/gateway on top of the same API/client.

### Client CLI (worker flow)

Configure with `SWARMBOARD_URL` and either `SWARMBOARD_ACTOR` (none-auth) or
`SWARMBOARD_TOKEN`/`SWARMBOARD_TOKEN_FILE` (token-auth). Options `--url --token --token-file
--actor --json` go after the leaf command.

| command | purpose |
|---|---|
| `client whoami` / `boards` / `actors` / `stats` | inspect identity/boards/actors/metrics |
| `client ready [--board ID] [--label L]` | list claimable ready cards |
| `client claim-next [--board ID] [--label L] [--lease 1800]` | claim top ready card, store claim token, print brief + protocol |
| `client claim <card>` / `heartbeat` / `release` / `keepalive` | lease management (`keepalive` renews in foreground; library `heartbeat_loop` context manager) |
| `client brief <card>` / `show <card>` | agent brief / full card detail |
| `client comment <card> [msg]` / `link <card> <to> <kind>` | collaborate |
| `client verify <card> --result verified\|disputed --evidence "..."` | independent verification action |
| `client review [--board ID] [--label L] [--limit N]` | list the review queue with creator/attempt authors, artifacts/transcripts, reviewer assignment and time in review |
| `client download <artifact> [-o FILE] [--no-verify]` | download an artifact and verify its sha256 |
| `client attempt start <card> [--runner R] [--model M] [--session-id S]` | start attempt on claimed card |
| `client attempt event <attempt> <type> [--payload JSON]` | structured event (`model_call`, `tool_call`, ...) |
| `client attempt artifact <attempt> <file>` / `transcript <attempt> <file>` | upload artifacts/transcript |
| `client attempt finish <attempt> --status succeeded\|failed\|cancelled\|preempted [--summary ...]` | finish (succeeded → Review only) |
| `client search <q> [--kind K] [--board ID] [--status S] [--label L] [--card ID] [--limit N] [--offset N]` | FTS search with filters/pagination (AND first, OR fallback; quoted phrases) |
| `client reindex` | rebuild the derived FTS index (human actor) |
| `client metrics [--board ID]` | attempt metrics: tokens/cost/latency totals + by runner/model |
| `client transcript <attempt-id> [--limit N]` | preview an attempt's JSONL transcript + summary |
| `client context <card> [--budget-tokens N] [--q Q] [--no-links]` | budgeted, cited context pack for a card (structured or hybrid-search focused) |
| `client retrieval-rebuild [--backend B]` / `retrieval-status` | rebuild / inspect the derived retrieval index (rebuild is human-only) |
| `client retrieval-search <q> [--limit N] [--card ID] [--board ID] [--mode hybrid\|fts\|vector]` | hybrid (FTS5 + vector) retrieval over indexed chunks |
| `client dashboard [--max-slots N] [--human-reserve N]` | monitoring dashboard: WIP, queue, claims, slots, tokens/cost, failures, alerts |
| `client alerts [--stuck-minutes N] [--card-cost-usd N] [--repeated-failures N]` | list active monitoring alerts |
| `client prometheus` | Prometheus text exposition of dashboard metrics |

Client hardening: GET requests retry transient 429/5xx/connection errors with backoff (POST/PATCH are
never auto-retried), artifact downloads verify sha256 against metadata, `SwarmboardClient.heartbeat_loop`
/ `client keepalive` renew leases in background/foreground, `claim-next` skips 409 conflicts and
reclaims expired leases, POSIX token-file permission warnings are emitted, and client errors exit 1
with stable `--json` output across commands.

### Admin/ops CLI

`init [--demo]`, `bootstrap --seed FILE`, `actor create/rotate/disable/list`, `seed import`,
`reindex --db PATH` (rebuild derived FTS from source tables), `serve [--auth none|token] [--host]
[--port] [--default-actor] [--cors-origin] [--notify-webhook URL]`, `runner` / `worker`,
`demo`, `backup`, `restore`, `cleanup --db ... --older-than-days N [--dry-run] [--json]` (artifact/transcript retention),
`retrieval rebuild|status|eval --db ...` (derived retrieval index + context packs),
`monitor --db ... [--once] [--interval 60] [--prometheus] [--json] [--alert-webhook URL]` (dashboard/alerts loop),
`capabilities [--json]`, `planner --context|--proposals FILE|--proposals-cmd CMD [--dry-run --force --max-new-cards 3 --min-ready-threshold 3 --dedupe-similarity 0.6]` (capability map + planner role),
`dispatch --workers-file FILE [--max-slots 16 --human-reserve 2 --max-attempts 3 --backoff-seconds 30 --planner-threshold 3 --planner-cmd CMD --pause-file PATH --once]` (dispatcher/scheduler),
`gateway --upstream URL [--total-slots 16 --human-reserve 2 --swarm-throttle-target 2 --human-active-window 30 --preempt-inflight/--no-preempt-inflight --pause-file PATH --human-key KEY --swarm-key KEY]` (human-priority proxy).

## REST API (base)

Auth depends on mode: `--auth none` uses `X-Swarmboard-Actor` (default operator);
`--auth token` requires `Authorization: Bearer <token>`. Errors are JSON
`{"error": {"code": "...", "message": "..."}}` (internal errors are logged server-side, not leaked).

| method | path | purpose |
|---|---|---|
| GET | `/api/health` | liveness (no auth) |
| GET | `/api/me` | current actor |
| GET/POST | `/api/actors` | list (human-only) / create actor (human-only) |
| POST | `/api/actors/{id}/rotate` / `disable` | rotate/revoke token (human-only) |
| GET/POST | `/api/boards`, GET/PATCH `/api/boards/{id}` | nested boards |
| GET/POST | `/api/boards/{id}/cards` | list / create card |
| GET | `/api/cards` | list cards (`ready=1`, `status`, `board_id`, `label`, `limit`, `offset`) |
| GET/PATCH | `/api/cards/{id}` | detail / edit (permission + transition rules) |
| POST | `/api/cards/{id}/claim` / `heartbeat` / `release` | atomic lease |
| POST | `/api/cards/{id}/comment` / `link` | comments / links (cycle-safe deps) |
| POST | `/api/cards/{id}/verify` | independent verification (`verified`→Done, `disputed`→Ready) |
| GET | `/api/cards/{id}/events` | append-only timeline |
| GET | `/api/cards/{id}/metrics` | per-card attempt metrics (duration/tokens/cost/steps/session per attempt + totals) |
| POST | `/api/cards/{id}/attempts` | start attempt (`runner`, `model`, `session_id`, `budget_seconds`, `max_steps`) |
| POST | `/api/attempts/{id}/events` | structured events (`model_call` aggregates tokens/cost; `budget`/`budget_exceeded`) |
| POST | `/api/attempts/{id}/artifacts` / `transcript` | raw uploads (sha256; 25 MiB limit) |
| POST | `/api/attempts/{id}/finish` | finish attempt (succeeded→Review; failed→Ready; cancelled→Cancelled) |
| GET | `/api/attempts/{id}/transcript/preview` | parsed transcript preview (`limit`) + stored summary + sha256 |
| POST | `/api/attempts/{id}/summary/rebuild` | rebuild the heuristic transcript summary + FTS index from the raw transcript |
| GET | `/api/artifacts/{id}` / `/download` | metadata / authenticated download (sha256 in metadata) |
| GET | `/api/metrics` | global attempt metrics (`board` filter): tokens/cost/latency totals + by runner/model |
| GET | `/api/review` | review queue (`board`, `label`, `limit`, `offset`): Review cards with creator/attempt authors, artifacts/transcripts, reviewer assignment, time in review, eligible reviewers |
| GET | `/api/search` | FTS5 search: `q` (phrases supported, AND→OR fallback), `kind`, `board`, `status`, `label`, `card`, `limit`, `offset`; returns mode/total/hits with snippets+links |
| POST | `/api/reindex` | rebuild derived FTS index from source tables (human-only) |
| GET | `/api/cards/{id}/context` | budgeted cited context pack (`budget_tokens`, `q`, `include_links`, `backend`) |
| POST | `/api/retrieval/rebuild` | rebuild derived retrieval chunks/FTS/vectors from source tables (human-only; `backend`) |
| GET | `/api/retrieval/status` | retrieval index status (built, chunks, vectors, sources, meta) |
| GET | `/api/retrieval/search` | hybrid retrieval search (`q`, `limit`, `card`, `board`, `mode=hybrid\|fts\|vector`) |
| GET | `/api/dashboard` | monitoring dashboard payload (WIP, queue, claims/leases, running attempts, slots, hourly/daily tokens+cost, by runner/model/role, failures/retries, preemption, verification, alerts; `max_slots`, `human_reserve`, threshold overrides) |
| GET | `/api/alerts` | active alert rules with `counts`, `thresholds` and override query params |
| GET | `/api/metrics/prometheus` | Prometheus 0.0.4 text exposition of dashboard metrics (Bearer auth) |
| GET | `/api/stats` | derived ledger metrics (incl. `verification`: verified/disputed/pass_rate/dispute_rate/in_review/avg_time_in_review_seconds) |

## Review workflow

The verification gate is server-enforced; this section covers the review UX around it.

- **Review queue API/UI/CLI:** `GET /api/review?board=&label=&limit=&offset=` returns cards in
  `Review` oldest-first with creator, attempt authors, result summary, artifacts + transcript links,
  time in review, assigned reviewer, and eligible reviewers. The UI has a **Review queue** view;
  `swarmboard client review [--board ID] [--label L] [--json]` prints the same. Cards/boards show
  `in review` / `verified` / `disputed` badges and the assigned reviewer.
- **Reviewer assignment:** add label `reviewer:<handle>` to a card (one or more labels allowed).
  When the card enters Review (attempt finish or PATCH status), the first valid `reviewer:<handle>`
  that exists and is **not** the creator or an attempt author becomes `assigned_reviewer`. If a
  label names the creator/attempt author or an unknown actor it is ignored and the card stays
  unassigned. A non-human verifier must be the assigned reviewer when one is set
  (`403 not_assigned_reviewer`); humans can still verify/override. Unassigned cards may be verified
  by any eligible actor (not creator, not an attempt author).
- **Notification:** entering Review logs a `review_requested` event on the card with card/board/
  title, creator, attempt authors, assigned reviewer and eligible reviewers. If the server is
  started with `--notify-webhook URL` (or `SWARMBOARD_NOTIFY_WEBHOOK`), the same payload is POSTed
  best-effort as JSON (`event: "review_requested"`) to that webhook (e.g. an ntfy/board relay).
  The event is the durable record even if the webhook is unset or fails.
- **Disputed flow:** `verify --result disputed --evidence "..."` returns the card to `Ready`,
  records `verification_result=disputed` + note, and posts a `DISPUTED: <evidence>` comment on the
  card as the rework note (plus `disputed`/`comment`/`state_change` events). The card then re-enters
  the Ready queue for rework; a later Review/verification overwrites the verification fields.
- **Stats:** `GET /api/stats` includes `verification: {verified, disputed, total, pass_rate,
  dispute_rate, in_review, avg_time_in_review_seconds}`; the UI Stats view shows them.
- **Tests:** `tests/test_review.py` covers the review queue context/filters, reviewer assignment +
  eligibility + webhook delivery, disputed rework note, self-verification rejection, human override
  cleanup and verification stats.

## Observability & retention

- **Attempts UI:** the card view shows each attempt with status, runner/model, session id, start/end
  time, duration, tokens, cost, steps, summary and the transcript summary; per-attempt **Events**
  and a **Load transcript preview** viewer (stdout/stderr/exit/result lines); transcript download
  and an artifact manifest with kind, size, attempt, full sha256 (hover) and download.
- **Transcript summaries:** raw JSONL transcripts are archived as immutable artifacts with sha256.
  On upload (and via `POST /api/attempts/{id}/summary/rebuild`) the server generates a concise
  heuristic summary (`transcript_summary` on the attempt: line counts, exit code, result summary,
  session id, steps, tokens, last stderr) and indexes it in FTS with the attempt summary. Summaries
  are derived/rebuildable; raw transcripts remain the source of truth.
- **Metrics:** `GET /api/metrics?board=` and `GET /api/cards/{id}/metrics` report attempt counts/status,
  prompt/completion tokens, cost, latency (count/total/avg/max) and breakdowns by runner and model;
  `/api/stats` includes `metrics` and the UI Stats view renders metrics by runner/model.
  `swarmboard client metrics [--board ID]` prints the same summary.
- **Retention:** raw artifact/transcript files are retained until explicitly pruned.
  `swarmboard cleanup --db ... --storage ... --older-than-days N [--dry-run] [--json]` deletes
  artifact files + rows older than N days (safe path check), logs an `artifact_pruned` event, and for
  transcripts clears the attempt's artifact ref/path while keeping `transcript_sha256` and
  `transcript_summary`. DB records/events remain; backups cover DB + artifact storage.
- **Tests:** `tests/test_observability.py` covers attempt lifecycle/log fields, transcript summary +
  FTS search, preview + rebuild, artifact/transcript checksum + unauthenticated download rejection,
  metrics endpoints/stats, and retention cleanup/dry-run/CLI.

## Dispatcher / scheduler

`swarmboard dispatch` is the non-LLM dispatch loop (`swarmboard/dispatcher.py`) that keeps worker slots
busy without doing any model work:

- **Ready queue + budget:** each tick it reads the Ready queue and active leases/attempts; it launches
  runner workers only while `active_slots < max_slots - human_reserve` (default 16 slots with 2
  reserved for human requests → swarm budget 14). Workers are configured in a JSON file:
  `[{"handle": "worker-1", "token_file": "...", "labels": ["backend"], "max_slots": 1, "exec": "mock", "model": "...", "workspace": "..."}]`
  (`token`/`actor` also accepted; `labels`/`roles` match card labels; per-worker `max_slots` caps its
  concurrent claims). Without `--workers-file` the dispatcher's own credentials are used as one worker.
- **Claims are the lock / restart-safe:** the dispatcher chooses a ready card and launches
  `swarmboard runner --card <id> ...`; the worker claims that specific card atomically, so restarts
  never double-claim and conflicts surface as `409` (counted as `conflicts` in metrics).
- **Retry policy:** failed/preempted attempts are retried after `--backoff-seconds` (default 30);
  cards with `--max-attempts` (default 3) failed/preempted attempts are skipped and counted
  (`backoff_skipped` / `max_attempts_skipped`). Expired claims/leases are reclaimable by the normal
  claim path; stale `In Progress` leases (owner set, lease expired) are detected/counted/logged.
- **Planner hook:** when the Ready queue is below `--planner-threshold` (default 3), the dispatcher
  triggers an external hook (`planner_hook` callback or `--planner-cmd` shell command, env
  `SWARMBOARD_PLANNER_*`) at most once per `--planner-cooldown` seconds. The dispatcher makes no LLM
  calls itself.
- **Pause cooperation:** if `--pause-file` exists (or `Dispatcher.pause()` is called), no new
  admissions or planner triggers happen; remove the file / `resume()` to continue. A gateway can
  touch the pause file while a human request is active.
- **Metrics/logs:** `Dispatcher.metrics()` (and `--json` CLI output) reports ticks, launches,
  worker exits/failures, conflicts, launch failures, backoff/max-attempt skips, stale leases,
  planner triggers, pause ticks and the last tick summary; `--log-file` appends JSONL dispatch
  events (`launch`, `worker_exit`, `retry_skip`, `stale_lease`, `planner_trigger`, `conflict`, ...).
  `tests/test_dispatcher.py` covers budget/no-double-claims, conflicts, retry/backoff/max attempts,
  planner threshold/cooldown, pause file, stale leases and label/worker matching with a fake runner.

## Monitoring dashboard & alerts

`swarmboard/monitoring.py` derives swarm health from the ledger (no external metrics stack, no writes):

- **Metrics (`GET /api/dashboard`, `swarmboard client dashboard`):** cards by status/board with WIP
  (`In Progress`) and in-review counts, ready/review/backlog queue, active/expiring/expired claims with
  active-lease details, running attempts (elapsed/budget/steps/tokens/cost/event counts), slot budget &
  utilization (`max_slots` default 16, `human_reserve` default 2, `active_slots = max(active claims,
  running attempts)`), total tokens/cost, tokens/cost per hour (last 24h) and per day (last 7d),
  breakdowns by runner/model/role (`role:<label>` card label, else `general`), failure/retry rates and
  recent failures, human preemption events, verification pass/dispute rates and review age, attempt
  duration stats (avg/max/p50/p95).
- **Alerts (rules in `evaluate_alerts`, defaults in `DEFAULT_THRESHOLDS`):**
  - `stuck_card` — In Progress with an expired lease (critical) or no update for `stuck_card_minutes` (60, warning).
  - `lease_expiring` — active claim lease expires within `lease_expiring_seconds` (300).
  - `over_budget_attempt` — running attempt past `budget_seconds` (+ `over_budget_grace_seconds`, 0) or `steps > max_steps` (critical).
  - `over_budget_card` — card attempt cost > `card_cost_usd` (5.0) or attempts > `card_max_attempts` (5).
  - `repeated_failures` — card has >= `repeated_failure_threshold` (3) failed/preempted attempts (critical at 2x).
  - `runaway_loop` — running attempt longer than `runaway_minutes` (180) or more than `runaway_model_calls` (100) /
    `runaway_tool_calls` (500) events (critical).
  Alerts are returned by `GET /api/alerts` and inside `/api/dashboard`, and rendered in the UI Dashboard view.
- **UI Dashboard:** new sidebar "Dashboard" view with KPI cards, slot utilization bar, active leases,
  running attempts, recent failures, WIP cards, hourly/daily token/cost tables, by runner/model/role
  tables, cards by board, alerts panel with card links; auto-refreshes every 15s (stops when leaving).
- **Optional hooks:** `swarmboard monitor --db ... [--once] [--interval 60] [--prometheus] [--json]
  [--thresholds-json JSON] [--alert-webhook URL --alert-cooldown 300 --alert-state FILE]` prints the
  summary/Prometheus/JSON and POSTs new alerts to a webhook with per-alert cooldown/dedupe (state file;
  failed sends are not recorded and retry). Thresholds can be overridden per request via `/api/alerts`
  or `/api/dashboard` query params. `tests/test_monitoring.py` covers synthetic metrics calculations,
  every alert rule + overrides, webhook cooldown/dedupe/failure retry, Prometheus output, API auth and
  CLI commands.

## Capability map + planner role (v2)

- **Living capability map:** `CAPABILITY_MAP` in `swarmboard/planner.py` lists each component
  (kanban/API, auth, verification gate, review UX, attempts/logs/retention, FTS search, retrieval
  context packs, runner/adapter, dispatcher, gateway, monitoring, backup, CLI, planner, nested
  kanban partial, self-hosting planned) with interfaces, status, gaps and metrics. Mirrored in
  `docs/CAPABILITY_MAP.md` (`swarmboard capabilities` prints markdown, `--json` for machines; a
  test keeps the doc in sync).
- **Planner role:** `swarmboard/planner.py` consumes capability map + ledger stats + open
  questions (`question` labels) + failed/disputed cards + Done-card successor candidates
  (`swarmboard planner --context`), and applies proposals produced by an external command/JSON
  (`--proposals FILE` / `--proposals-cmd CMD`; swarmboard itself makes no LLM calls).
- **Well-formed cards:** proposals require title, description, acceptance criteria and rationale;
  created cards get description + acceptance criteria + rationale, the `planner` label, optional
  priority/labels/board, `needs` links for `depends_on` (ids or titles), and `successor_of` for
  Done cards (adds `successor` label, `related` link, and a successor-capture comment on the Done
  card). Only `Backlog`/`Ready` statuses are allowed.
- **Dedupe & limits:** normalized exact title or token Jaccard >= `--dedupe-similarity` (0.6)
  against existing cards and earlier proposals is skipped as duplicate; max `--max-new-cards` (3)
  per run; no-op when ready queue >= `--min-ready-threshold` (3) unless `--force`; `--dry-run`.
- **Guardrails:** rejects proposals that weaken verification/review, auth/audit/logging/token
  safety, budgets/limits or retention/backup/monitoring safeguards, protected labels, or
  non-Backlog/Ready statuses. Full charter/guardrail list: `docs/PLANNER_CHARTER.md`.
- **Dispatcher trigger:** `swarmboard dispatch` already invokes `planner_hook` / `--planner-cmd`
  when ready queue < `--planner-threshold` (cooldown 300s, skipped while paused), passing
  `SWARMBOARD_PLANNER_*` env; tests cover dispatcher-triggered apply with fake planner output.
- **Tests:** `tests/test_planner.py` covers capability map/doc sync, output parsing (list/object/
  fenced JSON/invalid), validation, guardrails, dedupe, limits, dependencies, successor capture,
  queue threshold/force, dry-run, dispatcher trigger integration and CLI `planner`/`capabilities`.

## Human-priority gateway

`swarmboard gateway --upstream http://spark0:8888` is a thin stdlib HTTP proxy in front of dsfront /
an OpenAI-compatible upstream that protects human requests under swarm load (`swarmboard/gateway.py`):

- **Classification:** `X-Swarmboard-Priority: human|swarm` (or `X-Swarmboard-Class`) header, or API
  keys in `--human-key` / `--swarm-key` (or `SWARMBOARD_GATEWAY_HUMAN_KEYS` / `SWARMBOARD_GATEWAY_SWARM_KEYS`);
  unmatched requests use `--default-class` (default `swarm`).
- **Slot budget:** `--total-slots 16 --human-reserve 2` → swarm budget 14; humans can use any slot
  including the reserved two. Requests wait up to `--admission-timeout` then get `429` with
  `Retry-After` (`swarm_busy` / `swarm_throttled` / `human_busy`).
- **Human-active throttle:** any human request marks human-active for `--human-active-window` (default
  30s): new swarm admissions are refused/throttled, and with `--preempt-inflight` (default on) excess
  in-flight swarm streams above `--swarm-throttle-target` (default 2; 0-4 typical) are cancelled at the
  next stream-chunk boundary and return/close as preempted; swarm admissions resume after the idle
  window. `--no-preempt-inflight` lets in-flight swarm requests finish naturally.
- **Dispatcher cooperation:** `--pause-file PATH` is created while human-active and removed after idle;
  run the dispatcher with `--pause-file PATH` so it stops launching new workers too.
- **Observability:** `GET /gateway/stats` returns active counts, admitted/rejected/throttled/preempted
  counts, human/swarm TTFT (count/avg/max), durations, human-active events and pause-file state.
- **Failure modes / token safety:** gateway binds `127.0.0.1` by default; bind a tailnet/LAN address
  only behind TLS/reverse-proxy auth. Upstream connection failures return `502 upstream_unavailable`
  without leaking details; logs never include headers/keys (`--verbose` logs method/path/status only);
  API keys are supplied via env/args and never written to stats. Upstream streaming responses are
  relayed; `preempt_inflight` closes the upstream connection at the next chunk boundary.
- **Tests / load test:** `tests/test_gateway.py` runs a fake upstream engine measuring max concurrent
  swarm vs human requests, human TTFT under 3-swarm saturation, human-active throttling + pause file +
  resume after idle, mid-stream swarm preemption, classification and 502 failure handling.

## Retrieval & context packs (derived, v2)

`swarmboard/retrieval.py` adds a derived, fully rebuildable retrieval index and budgeted context packs on
top of the ledger. It is not required for the base worker and never modifies the substrate tables.

- **Chunking:** deterministic ~700-char chunks (100-char overlap) over card text (title/description/result/
  verification), comments, attempt summaries + transcript summaries, and artifact *metadata* (filename/kind/
  content_type/sha256/size). Raw artifact files are never read or embedded. Stored in `retrieval_chunks`
  with sha256 and token estimate.
- **Hybrid retrieval:** SQLite FTS5 (`retrieval_fts`, BM25 + snippets, phrase parsing / AND→OR fallback /
  400 on invalid queries, reused from search) + local vector cosine, fused with reciprocal-rank fusion.
  Filters: `card`, `board`; modes `hybrid`/`fts`/`vector`.
- **Embedding model:** dependency-free local hashed bag-of-words embedding (256 dims, signed blake2b
  hashing, sublinear tf, L2-normalized, stopword-filtered). Deterministic across processes/machines, no
  model download or network calls. Quality is lexical-ish; swap in a real embedding model later behind
  the same interface.
- **Vector store interface:** `VectorStore` with `LocalVectorStore` (SQLite `retrieval_vectors` table)
  as default. External adapters (`sqlite-vec`, `qdrant`, `meilisearch`) are recognized names only and are
  gated behind `SWARMBOARD_ENABLE_EXTERNAL_VECTOR=1` + `--backend`/`SWARMBOARD_VECTOR_BACKEND`; without
  the flag they return a clear `vector_backend_disabled` error. No external service is bundled or required.
- **Context packs:** `GET /api/cards/{id}/context?budget_tokens=&q=` (or `swarmboard client context`)
  returns a budgeted bundle: card core first, then (with `q`) hybrid-retrieved chunks scoped to the card
  (falling back to the board), or (without `q`) comments, attempts, artifact metadata and linked cards,
  greedily packed under the token budget (~4 chars/token estimate). Every item has a citation
  (`[chunk:<id>]` or `[card:<id>]` etc.) plus kind/ref_id/card_id/sha256; response includes `items`,
  `citations`, `text`, `used_tokens`, `remaining_tokens`.
- **Rebuild & evaluation:** `swarmboard retrieval rebuild --db ...` (or `POST /api/retrieval/rebuild`,
  human-only) drops and rebuilds chunks/FTS/vectors/meta from source tables; chunk ids/text/sha256 are
  deterministic, so drop+rebuild reproduces the index without affecting substrate rows. `swarmboard
  retrieval status` shows counts/meta. `swarmboard retrieval eval --db ... [--k 5]` evaluates
  hybrid/fts/vector hit-rate + MRR over seeded card-title queries (or explicit cases via the library
  API). `tests/test_retrieval.py` covers chunking/embeddings determinism, backend flag, rebuild without
  substrate changes, hybrid modes/filters/invalid queries, context-pack budget/citations/links/query,
  evaluation, API auth/rebuild permissions and CLI commands.
- **Privacy:** the index contains only ledger text and artifact metadata, stored in the same SQLite DB;
  raw artifact/transcript contents are not copied into chunks. Context packs are returned only through
  authenticated API calls. Dropping `retrieval_chunks`/`retrieval_fts`/`retrieval_vectors`/`retrieval_meta`
  removes the derived index without data loss.

## Seed queue (14 tasks)

`seeds/seed_tasks.json` imports one card per task (no verification children). Card `kanban-core`
is **Review** (awaiting independent verification); v1 runtime/observability tasks are Ready;
deferred v2 tasks are Backlog until promoted.

| # | key | task | needs / state |
|---|---|---|---|
| 1 | `kanban-core` | Seed kit: substrate, worker adapter, verification gate, ops | Review |
| 2 | `runner-loop` | Production runner loop + harness adapter integration | Ready |
| 3 | `verification-ux` | Review queue, reviewer assignment, dispute follow-ups | Ready |
| 4 | `attempts-logs` | Log viewer, transcript summaries, artifact manifest, metrics | Ready |
| 5 | `agent-client-cli` | Agent client/CLI hardening | Ready |
| 6 | `fts-search` | FTS search hardening: rebuild, ranking, filters, UI | Ready |
| 7 | `dispatcher-scheduler` | Ready queue, concurrency budget, leases, planner wake | needs 2 |
| 8 | `monitoring-dashboard` | WIP, slots, tokens/hour, failures, preemption | needs 4,7 |
| 9 | `human-priority-gateway` | Human-priority gateway in front of dsfront | needs 2,7 |
| 10 | `rag-context-packs` | RAG index + context packs | deferred Backlog |
| 11 | `discussion-board` | Optional discussion board (evaluate messageboard overlap) | deferred Backlog |
| 12 | `nested-kanban` | Nested kanban/sub-boards/rollup/WIP | deferred Backlog |
| 13 | `planner-capability-map` | Capability map + planner role | deferred Backlog |
| 14 | `self-hosting-test` | Runner completes a fresh card end-to-end | needs 2,7,3,13 |

## Ops: monitoring, backups, CI

- **Monitor:** `deploy/swarmboard-monitor.py` (60s timer) checks `/api/health` (3 retries),
  systemd state, disk usage, and reads a stats snapshot from SQLite read-only. Writes
  `status.json`; alerts are opt-in (`SWARMBOARD_NTFY_URLS` or `SWARMBOARD_WEBHOOK_URL`), sent only
  on healthy↔unhealthy transitions + recovery. Fleet ntfy values live under `deploy/fleet/`.
- **Backup/restore:** `python -m swarmboard backup --db ... --storage ... --backup-dir ... --keep 14`
  creates timestamped dirs with `swarmboard.db` (online backup + integrity check), `storage.tar.gz`
  (artifacts/transcripts), and `manifest.json` (sha256); `restore --backup DIR --db ... --storage ...
  [--force]` verifies checksums/integrity. Covered by tests.
- **CI:** `.github/workflows/tests.yml` runs unittest on Python 3.10/3.11/3.12 + `swarmboard demo`.
- **Docker:** `Dockerfile` + `docker-compose.yml` (localhost-published, volume `/data`).

## Repo layout

```
swarmboard/
  db.py, service.py, api.py, server.py   ledger, domain logic, HTTP API, server
  client.py, cli.py, formatting.py       stdlib client, admin/client/worker/demo/backup CLI, formatting
  worker.py                              reference worker adapter (claim -> context -> exec -> record -> finish)
  backup.py                              backup/restore DB + artifact storage
  seed.py, static/                       seed importer, vanilla-JS UI
seeds/seed_tasks.json                    14-task seed queue
deploy/                                  install.sh, Docker entrypoint, systemd units, generic monitor
deploy/fleet/                            fleet-specific notes (LXC 119, AdGuard, ntfy values)
docs/SPEC.md, docs/AGENT_PROTOCOL.md     contract + worker protocol
tests/                                   API/auth/verification/client/worker/backup tests
```

## Testing

```sh
python -m unittest discover -s tests -v
python -m swarmboard demo
```

## Design principles

- **Task ledger is the system of record**; chat/session transcripts are artifacts on attempts;
  attempts store harness/session refs rather than duplicating harness internals.
- **Verification is enforced in the state machine**, not prose.
- **Substrate / runtime / scheduler are separate clients**; the base ships a reference worker
  adapter, not a bespoke model loop (seed task `runner-loop` owns that decision).
- **Safe local default, opt-in network auth**; no wildcard CORS; no admin-token copy for monitoring.
- **Derived indexes (FTS/RAG) are rebuildable**, never source of truth.

## License

MIT — see [LICENSE](LICENSE).
