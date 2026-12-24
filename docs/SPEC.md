# Minimal kanban substrate — concrete spec

Status: seed kit implemented (task 1 of the seed queue). Scope: kanban + discussion + comments + nested
boards/tasks + attempts/logs attached to tasks. Agent loop/harness and scheduler are separate clients
of this API. RAG is a derived index on top (not source of truth).

## Implementation status (v0.2 redesign)

Implemented in the base seed kit (`swarmboard/`):
- Schema for all objects below plus verification fields on cards and `session_id` on attempts.
- REST API: boards/cards, atomic claims/leases, comments/links, dependency readiness + auto-ready,
  attempts/events/artifacts/transcript, FTS search, stats.
- **Verification gate**: canonical statuses, finish(succeeded) -> Review only, `POST /api/cards/{id}/verify`
  by a different actor (not creator/attempt author) -> Done/Ready with recorded evidence; human override
  logged; permissions/transition enforcement; no verification-child cards.
- **Auth modes**: default local `--auth none` bound to 127.0.0.1 with `X-Swarmboard-Actor`; opt-in
  `--auth token` with hashed tokens, rotation/disable, token files; no wildcard CORS; monitor uses
  read-only DB stats (no admin token).
- Minimal UI (kanban, card detail with verification actions, search, ready queue, stats).
- Reference worker adapter (`worker --exec mock|CMD`) + `demo`; stdlib client + CLI (`client ...`);
  backup/restore including artifacts; `deploy/install.sh` (safe local default demo card, LAN flags),
  Dockerfile/compose, CI workflow, generic opt-in monitor; fleet specifics under `deploy/fleet/`.
- Seed importer + `seeds/seed_tasks.json`: 14 tasks (seed kit card Review; v1 runtime/observability
  Ready; deferred v2 Backlog), no duplicated verification children.

Built by the seed queue: production runner/harness integration, verification UX, attempts/logs UX,
client hardening, FTS hardening, dispatcher/scheduler, monitoring dashboard, human-priority gateway,
and deferred v2 items (RAG, discussion board, nested kanban, planner, self-hosting test). The seed
cards in the board are the source of truth for task acceptance criteria.

## 1. Core tables (SQLite; JSON REST API)

```sql
PRAGMA journal_mode=WAL;

CREATE TABLE actors (
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL CHECK (kind IN ('human','agent','runner')),
  handle TEXT NOT NULL UNIQUE,
  display_name TEXT,
  token_hash TEXT,              -- bearer token hash; token shown once
  created_at REAL NOT NULL
);

CREATE TABLE boards (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  slug TEXT NOT NULL UNIQUE,
  description TEXT DEFAULT '',
  parent_board_id INTEGER REFERENCES boards(id),   -- nested board
  parent_card_id INTEGER REFERENCES cards(id),     -- board owned by a card (sub-project)
  columns TEXT NOT NULL DEFAULT '["Backlog","Ready","In Progress","Review","Blocked","Done"]',
  created_by INTEGER REFERENCES actors(id),
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);

CREATE TABLE cards (
  id INTEGER PRIMARY KEY,
  board_id INTEGER NOT NULL REFERENCES boards(id),
  parent_card_id INTEGER REFERENCES cards(id),      -- nested task / epic
  title TEXT NOT NULL,
  description TEXT DEFAULT '',
  status TEXT NOT NULL DEFAULT 'Backlog',           -- column name
  priority INTEGER DEFAULT 0,
  sort_key REAL DEFAULT 0,
  labels TEXT DEFAULT '[]',
  created_by INTEGER REFERENCES actors(id),
  owner_id INTEGER REFERENCES actors(id),           -- current lease holder (nullable)
  lease_expires_at REAL,
  claim_token_hash TEXT,
  claim_version INTEGER DEFAULT 0,
  outcome TEXT,                                      -- null|done|blocked|cancelled
  result_summary TEXT,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);

CREATE TABLE card_links (
  id INTEGER PRIMARY KEY,
  from_card_id INTEGER NOT NULL REFERENCES cards(id),
  to_card_id INTEGER NOT NULL REFERENCES cards(id),
  kind TEXT NOT NULL CHECK (kind IN ('blocks','blocked_by','related','duplicate_of','review_of','parent_of')),
  created_at REAL NOT NULL,
  UNIQUE(from_card_id, to_card_id, kind)
);

CREATE TABLE comments (
  id INTEGER PRIMARY KEY,
  card_id INTEGER NOT NULL REFERENCES cards(id),
  author_id INTEGER REFERENCES actors(id),
  reply_to INTEGER REFERENCES comments(id),
  body TEXT NOT NULL,
  created_at REAL NOT NULL
);

CREATE TABLE channels (            -- discussion board
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  description TEXT DEFAULT '',
  created_at REAL NOT NULL
);

CREATE TABLE messages (
  id INTEGER PRIMARY KEY,
  channel_id INTEGER NOT NULL REFERENCES channels(id),
  reply_to INTEGER REFERENCES messages(id),
  author_id INTEGER REFERENCES actors(id),
  body TEXT NOT NULL,
  card_id INTEGER REFERENCES cards(id),              -- linked/promoted card
  created_at REAL NOT NULL
);

CREATE TABLE attempts (            -- one agent/runner execution of a card
  id INTEGER PRIMARY KEY,
  card_id INTEGER NOT NULL REFERENCES cards(id),
  actor_id INTEGER REFERENCES actors(id),
  runner TEXT,                    -- e.g. opencode-chat, dsfront-runner:v1
  model TEXT,
  status TEXT NOT NULL DEFAULT 'running', -- running|succeeded|failed|cancelled|preempted
  started_at REAL NOT NULL,
  ended_at REAL,
  prompt_tokens INTEGER DEFAULT 0,
  completion_tokens INTEGER DEFAULT 0,
  cost_usd REAL DEFAULT 0,
  transcript_path TEXT,           -- storage ref to JSONL transcript/events
  transcript_sha256 TEXT,
  summary TEXT,
  outcome_note TEXT
);

CREATE TABLE events (             -- append-only structured log
  id INTEGER PRIMARY KEY,
  card_id INTEGER REFERENCES cards(id),
  attempt_id INTEGER REFERENCES attempts(id),
  actor_id INTEGER REFERENCES actors(id),
  type TEXT NOT NULL,             -- state_change|model_call|tool_call|comment|artifact|error|preempt|verify|...
  payload TEXT NOT NULL DEFAULT '{}',
  created_at REAL NOT NULL
);

CREATE TABLE artifacts (
  id INTEGER PRIMARY KEY,
  card_id INTEGER REFERENCES cards(id),
  attempt_id INTEGER REFERENCES attempts(id),
  filename TEXT NOT NULL,
  content_type TEXT,
  size_bytes INTEGER,
  sha256 TEXT,
  storage_path TEXT NOT NULL,
  created_at REAL NOT NULL
);

CREATE VIRTUAL TABLE fts USING fts5(
  kind UNINDEXED, ref_id UNINDEXED, body,
  tokenize='unicode61'
);
```

Triggers/app code keep `fts` updated for cards (title+description+result_summary), comments,
messages, attempt summaries/transcript excerpts, artifact metadata.

## 2. REST API (JSON; bearer token per actor)

- `POST /api/boards` `{name, parent_board_id?, parent_card_id?, columns?}` -> board
- `GET /api/boards` / `GET /api/boards/{id}` (includes nested boards, columns, card counts)
- `POST /api/boards/{id}/cards` `{title, description?, status?, priority?, parent_card_id?, labels?}` -> card
- `GET /api/boards/{id}/cards?status=&parent=&label=&limit=&offset=` (kanban view; includes nested tree flag)
- `GET /api/cards/{id}` -> card + children + links + comments + attempts + artifacts + recent events
- `PATCH /api/cards/{id}` `{title?, description?, status?, priority?, sort_key?, labels?}`
- `POST /api/cards/{id}/claim` `{lease_seconds?}` -> `{claim_token, lease_expires_at, version}` (atomic;
  409 with current owner/lease if held)
- `POST /api/cards/{id}/heartbeat` `{claim_token, lease_seconds?}`
- `POST /api/cards/{id}/release` `{claim_token}`
- `POST /api/cards/{id}/comment` `{body, reply_to?}` -> comment
- `POST /api/cards/{id}/link` `{to_card_id, kind}`
- `POST /api/cards/{id}/attempts` `{runner, model}` -> attempt (opens run; card must be claimed by caller)
- `POST /api/attempts/{id}/events` `{type, payload}` (append event; also `POST /api/attempts/{id}/transcript`
  or upload transcript JSONL as artifact at finish)
- `POST /api/attempts/{id}/artifact` multipart -> artifact (sha256 computed server-side)
- `POST /api/attempts/{id}/finish` `{status, summary?, result_message?, outcome?}` -> updates card
  (`outcome`, `result_summary`, status -> Review or Done depending on board policy)
- `GET /api/review?board=&label=&limit=&offset=` -> review queue: Review cards oldest-first with
  creator, attempt authors, artifacts/transcripts, assigned reviewer, eligible reviewers, time in review
- `GET /api/search?q=&kind=&board=&limit=` -> FTS hits with snippets + links
- Discussion: `POST /api/channels`, `POST /api/channels/{id}/messages` `{body, reply_to?, card_id?}`,
  `GET /api/channels/{id}/messages?thread=`
- Convenience: `POST /api/messages/{id}/promote` -> creates a card in a target board and links it.

## 3. Minimal UI views
- **Board view:** columns, cards (title, labels, assignee, lease badge, child count), drag between columns,
  "New card", filter; nested board breadcrumb / tree sidebar.
- **Card view:** description, status/priority/labels, owner/lease, parent/children tree, deps links,
  comments thread, attempts list (status, model, tokens, cost, duration, summary, transcript link),
  artifacts list (download), activity/event timeline; buttons to claim/release/comment.
- **Discussion view:** channels, threads, new message; linked card chip.
- **Search view:** FTS across cards/comments/messages/attempt summaries with snippets and links.
- **Monitoring panel (later):** WIP per column, active attempts/leases, tokens/hour, failures, human preemptions.

## 4. Agent loop contract (separate runtime)
A runner/agent needs only:
1. `GET /api/boards/{id}/cards?status=Ready` (or `GET /api/cards?ready=1`)
2. `POST /api/cards/{id}/claim` -> token/lease
3. `POST /api/cards/{id}/attempts` -> attempt id
4. loop: `POST /api/attempts/{id}/events` for model_call/tool_call; `POST /api/cards/{id}/comment` for
   human-visible updates; `POST /api/attempts/{id}/artifact` for files/logs
5. `POST /api/attempts/{id}/finish` with status/summary; card moves to Review (verification child task
   auto-created by hook or planner) or Done; lease released.
6. `GET /api/search` / `GET /api/cards/{id}` for context retrieval.
Runtime owns: prompts, model calls (dsfront), tool execution, budgets, retries, checkpointing.
Scheduler owns: watching Ready cards, launching runners up to concurrency budget, lease expiry/retry,
human-priority throttling.

## 5. Where RAG fits
- Derived, rebuildable index on top of the substrate:
  - Phase 1 (seed): FTS5 (or Meilisearch) over cards/comments/messages/attempt summaries; `GET /api/search`
    (implemented in card #6: phrases, AND->OR fallback, filters, pagination, reindex).
  - Phase 2 (v2, implemented in card #10): derived chunk index (`retrieval_chunks`/`retrieval_fts`/
    `retrieval_vectors`/`retrieval_meta`) over card text, comments, attempt/transcript summaries and
    artifact metadata; local hashed-embedding vectors behind a `VectorStore` interface (externals such as
    sqlite-vec/Qdrant/Meilisearch only behind `SWARMBOARD_ENABLE_EXTERNAL_VECTOR=1`); hybrid FTS+vector
    retrieval with RRF; `GET /api/cards/{id}/context?budget_tokens=&q=` returns a budgeted, cited bundle
    (card core + retrieved chunks + comments/attempts/artifacts/linked cards) with snippets/citations;
    rebuild via `swarmboard retrieval rebuild` / `POST /api/retrieval/rebuild`; evaluation via
    `swarmboard retrieval eval`.
- Raw transcripts stay immutable in storage (checksums); index can be rebuilt on embedding-model change.
- RAG is never the system of record; kanban/cards/comments/attempts/events are. Dropping the derived
  retrieval tables loses nothing; raw artifact contents are never read into chunks (metadata only).

## 6. Preloaded seed task queue (import as cards on the minimal kanban)
Each task: title, description, acceptance criteria, verification child task. Dependencies via `blocks`.

1. **Stand up minimal kanban + API + seed import** — implement §1–2 core (boards/cards/comments/attempts/
   artifacts/events), token auth, seed importer; load this task list; smoke test API + UI.
2. **Discussion board + card links** — channels/threads/messages, card↔thread links, promote message to card.
3. **Nested kanban** — child cards, sub-boards owned by cards, dependency links, rollup status, WIP limits.
4. **Comments & activity timeline** — threaded comments on cards, event timeline view, @mentions/notifications.
5. **Attempts/log attachment** — attempt start/finish, event stream, transcript JSONL upload, artifact
   manifest with sha256, card log viewer, token/cost metrics.
6. **FTS search** — FTS5/Meilisearch index over cards/comments/messages/attempt summaries; search API + UI.
7. **RAG index + context packs** — embedding index (derived), context-pack endpoint with citations,
   rebuild tool; measure retrieval quality on seeded tasks.
8. **Agent API client + CLI** — client lib for runners/agents (claim/heartbeat/comment/artifact/event/
   finish/search), token storage per actor, fallback-friendly.
9. **Minimal runner loop** — claim → context pack → dsfront call → typed tools → events → artifacts →
   finish; budget/step limits; retry; test with fake model.
10. **Dispatcher/scheduler** — ready queue, concurrency budget (≤16, human reserve), lease expiry/retry,
    backlog threshold → wake planner; no model calls.
11. **Verification workflow** — auto-create review child card depending on implementation card; reviewer
    posts VERIFIED/DISPUTED + evidence; rollup to Done; no self-verification.
12. **Monitoring dashboard** — WIP, active attempts/leases, slot utilization, tokens/hour, failures,
    human preemption events; per-card timeline already in 4.
13. **Human-priority gateway** — classify human vs swarm requests to dsfront, reserve 2 slots, throttle/
    cancel swarm on human activity, resume after idle; measure human TTFT.
14. **Capability map + planner** — living board/doc of components/gaps/metrics; planner task turns gaps/
    open questions into cards when Ready queue < threshold; record successors on every done card.
15. **Self-hosting test** — runner completes a fresh small card end-to-end (claim→build→verify→done) with
    no human input; record tokens/time/slot utilization; then migrate remaining work onto runtime.

## 7. Bootstrap runbook (minimal)
1. Implement tasks 1 (minimal kanban + seed queue); use current chat agents to do it if runner not ready.
2. Import tasks 2–15 as cards in Backlog/Ready with deps.
3. Agents claim Ready cards via API; each attempt attaches transcript/artifacts; review child verifies.
4. When tasks 8–10 exist, switch execution from chat agents to the runner/dispatcher.
5. Planner starts replenishing after task 14; operator only sets priorities, approves guardrail changes,
   and handles blocked/escalated cards.
