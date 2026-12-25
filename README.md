# swarmboard v7

A minimal, self-contained **agentic tooling base**: projects → flat kanban boards → 2-level tasks, an interaction graph for ideas/discussion, an enforced verification lifecycle (fresh builders, fresh reviewers, builder resume on Needs Improvement), a built-in OpenAI-compatible **LLM proxy** with human preemption, a built-in **agent loop/runtime** with tools, sandboxing, browser verification and compaction, canonical JSONL transcripts, and a responsive web UI.

Stdlib-only Python 3.10+ (Playwright is optional, used only by the browser tool / UI tests).

## Quick start

```bash
python -m swarmboard init --db data/swarmboard.db --storage data/storage \
  --operator-token-file ~/.config/swarmboard/operator.token --demo-data \
  --create-workers 1 --create-reviewers 1
python -m swarmboard serve --db data/swarmboard.db --storage data/storage
# UI/API + proxy: http://127.0.0.1:8765 (OpenAI-compatible proxy at /v1)
```

With a config file (see `docs/config.example.json`):

```bash
python -m swarmboard serve --config swarmboard.json
```

`config.json` defaults: API/UI + proxy on `127.0.0.1:8765` (`auth_mode: token`), OpenAI-compatible proxy at `/v1` forwarding to `http://llm.internal/v1` (OpenRouter-style discovery, all upstream models auto-discovered and proxied), `total_concurrency: 16`, `swarm_concurrency: 14` (2 reserved for humans), `human_idle_seconds: 60`.

## What is in the base

- **Core ledger** (`db.py`, `service.py`): projects (repo path/URL, base branch, setup/test/lint commands, protected paths, merge target, default model/tools), flat boards per project, tasks with **max 2 levels** (epic container non-claimable + leaf tasks; cards are `task|bug|epic|plan`), **ideas as first-class seeds** (project-scope seeds for new/existing projects, task-scope seeds within a project; threaded comments; promotion creates a linked project or task), typed interaction-graph edges, threaded comments, attempts (`work`/`improvement`/`review`), append-only verifications, events, artifacts, FTS search.
- **Planner role & project planning**: `planner` agent role (e.g. `planner-1`); `POST /api/projects/{id}/plan` (or UI "Plan project") creates a `kind=plan` card; planner claims plan cards only, inspects project/repo + existing cards, creates epics + leaf tasks with acceptance criteria, verification instructions, priorities and dependencies (tasks Pending), finishes → `Pending Review`; a fresh reviewer verifies the plan → `Done`; builders then claim the tasks. Promoting a project idea creates the project + board + plan card automatically.
- **Autonomous exploration when idle**: `agents.exploration` background loop creates an exploration plan card when the human is idle and a project has no active/pending work; the planner then proposes research directions, hypotheses/experiments, bug fixes and follow-ups as ideas/tasks, which flow through the normal review/verification/integration pipeline.
- **Configurable reasoning effort per stage**: `agents.reasoning_effort` sets provider `reasoning_effort` (`low|medium|high|xhigh|max|default`) per stage — defaults: planner `high`, builder `high`, reviewer `medium`, compaction `low` — with per-worker overrides (`workers[].reasoning_effort`, `compaction_reasoning_effort`).
- **Parallel planning (swarm concurrency)**: plans are parallel by default — the planner creates multiple independent leaf tasks at the same priority so different builder identities can claim and build them concurrently, partitioning work by disjoint files/modules/directories and stating each task's file ownership in its description/acceptance criteria. `depends_on`/`needs` edges are added only for genuine sequential prerequisites (a task actually consumes another task's output), never just to avoid conflicts or order work; typical plans use parallel waves of 2-4 independent tasks. The plan reviewer checks for needless serialization, unnecessary dependency edges, and overlapping ownership, and requests `needs_improvement` with concrete findings. Multiple builders run concurrently (each worker identity claims ready tasks independently; dependency-waiting cards show `waiting on #N` and unblock automatically when prerequisites are Done).
- **Enforced lifecycle** (server-side state machine; agents cannot PATCH statuses):
  `Backlog → Pending → In Progress → Pending Review → Needs Improvement → Done` plus `Blocked`, `Cancelled`, `Promoted`.
  - Fresh builder: not creator, no prior attempt/review on the card; fresh session/workspace per task.
  - Success → `Pending Review`; failure → `Pending` with the failed attempt logged.
  - Fresh reviewer (not creator/builder/any attempt author) claims review with its own lease/attempt; only the review claim holder can finish with `verified` (→ `Done` + append-only verification) or `needs_improvement` (→ `Needs Improvement` + findings).
  - `Needs Improvement` resumes the **original builder identity** with its session/workspace/checkpoint; success returns to `Pending Review` for a fresh reviewer.
  - Human overrides require a reason and are audited.
- **LLM proxy** (`proxy.py`, `proxy_runtime.py`): OpenAI-compatible `/v1/chat/completions` (streaming SSE, tool calls, usage) and `/v1/models`; auto-discovers and proxies all upstream models with context/capability/pricing metadata; validates model capabilities/context/max_tokens; classifies callers by board actor token (human → human preemption, agent/runner → swarm); human requests pause new swarm admissions after the current turn (`429 swarm_paused` + `Retry-After`), in-flight turns finish; metadata/usage only logged, no prompt/response content.
- **Agent runtime** (`agent.py`/`agent/`): built-in tool-calling loop driving the board over the API, fresh session/workspace per task, heartbeat, preemption pause/resume, compaction (`compaction.py`), checkpoints/resume for Needs Improvement, reviewer loop.
- **Tools & sandbox** (`tools.py`, `sandbox.py`, `browser.py`): board/graph tools, filesystem edit tools, shell/tests/git in workspace, Playwright browser tool (DOM/a11y/console/screenshots, desktop+mobile viewports, egress allowlist); bubblewrap strong isolation when available, honest unprivileged-workspace fallback otherwise.
- **Canonical transcripts** (`transcript.py`, `transcripts.py`): JSONL schema v1 validated on upload (meta first, no orphan tool calls, 64 KiB inline output cap + artifact refs, compaction entries), raw transcript immutable, viewer API + UI.
- **Responsive UI** (`static/`): mobile-first board with snap columns, card drawer (overview/discussion/attempts+transcript viewer/artifacts/graph/timeline), ideas view, graph explorer, search, status/observability dashboard (stats + proxy status), admin (projects/actors/tokens/demo data).
- **Ops**: `deploy/install.sh` (systemd service + backup timer + token/config setup), `backup`/`restore` CLI, Dockerfile/compose, GitHub Actions tests.

## CLI

```bash
python -m swarmboard init|serve|actor|backup|restore|demo-data
python -m swarmboard cards --status Pending --ready
python -m swarmboard card 12
python -m swarmboard claim work 12 --session-id s1
python -m swarmboard finish 12 --status succeeded --summary "implemented"
python -m swarmboard claim review 12
python -m swarmboard finish 12 --status verified --evidence "pytest passes"
python -m swarmboard transcript show <attempt_id>
python -m swarmboard call GET /api/stats
```

Client config via `SWARMBOARD_URL`, `SWARMBOARD_TOKEN` or `SWARMBOARD_TOKEN_FILE`.

## Retry backoff

Failed work/improvement attempts return to `Pending` with an exponential retry delay (`cards.next_attempt_at`): project policy `retry_backoff_seconds` (default 30) × 2^(failures-1), capped by `retry_backoff_max_seconds` (default 600); set both to 0 to disable. Cards in backoff are skipped by the ready queue and claims return `429 retry_backoff` with `retry_after_seconds`; quarantine at `max_work_attempts` still wins, and success/override/unblock/approve/release clear the backoff.

## Proxy upstream retries

The proxy retries upstream 429/5xx/connection failures (`upstream_max_retries` default 2, `upstream_retry_backoff_seconds` default 0.5, `upstream_retry_max_delay_seconds` default 5.0, honoring numeric `Retry-After`) before streaming/responding; 4xx validation/context errors are never retried.

## Reliability: idempotent retries, dedupe, retention

- Send `Idempotency-Key: <key>` on any mutating `/api/*` request to make retries safe: the same key + same actor/method/path/body replays the stored response (`Idempotent-Replayed: true`) for 24h; reusing it for a different request returns `409 idempotency_conflict`.
- Agents retrying idea capture or child-card creation get the existing Open/Backlog item back (`deduplicated: true` / `existing: true`) instead of a duplicate.
- Storage retention is configured under `storage.retention` (`enabled`, `workspace_keep_days`, `orphan_grace_seconds`, `cleanup_interval_seconds`) and can be run on demand by a human via `POST /api/maintenance/cleanup` (`{"dry_run": true}` to preview). Active/non-terminal workspaces are never removed.

## Docs

- `docs/DESIGN.md` — architecture, data model, lifecycle, graph, compaction
- `docs/PROXY.md` — proxy endpoints, discovery, concurrency/preemption, status
- `docs/UI_SPEC.md` — UI views, responsive behaviour, observability
- `docs/PERMISSIONS.md` — auth, roles, protected paths, threat model, sandbox fallback
- `docs/TRANSCRIPTS.md` — canonical transcript schema v1 and validation
- `docs/SELF_HOSTING.md` — deployment, backup/restore, reset, tokens
- `deploy/README.md` — install script and systemd units

## Tests

```bash
python -m unittest discover -s tests -v
```
