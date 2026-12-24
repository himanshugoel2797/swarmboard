# swarmboard

Minimal kanban + record-keeping substrate for a self-building agent swarm.

The task ledger is the system of record. Agent sessions are disposable executions whose
attempts, events, transcripts, artifacts, token/cost metrics, and verification are attached
to cards. Discussion, nested kanbans, search, RAG, the runner loop, and the scheduler are
built out from the preloaded seed task queue — by agents working the queue.

**Current status:** the minimal seed kit (seed task 1) is implemented: SQLite schema, JSON
REST API, tiny vanilla-JS UI, admin CLI, seed importer, and tests. The board is seeded with
15 tasks + 15 nested verification children. Tasks 2–15 build the rest of the system.

See [docs/SPEC.md](docs/SPEC.md) for the full substrate/API contract and [AGENTS.md](AGENTS.md)
for conventions for agents working in this repo.

## Quickstart

Requires Python 3.10+ (standard library only; no pip install needed).

```sh
# 1. Initialize the database, create the admin actor, and import the seed queue.
#    The admin token is printed ONCE — store it securely.
python -m swarmboard bootstrap --db data/swarmboard.db --seed seeds/seed_tasks.json

# 2. Create an actor token for each worker/agent (printed once).
python -m swarmboard actor create --db data/swarmboard.db --handle worker-1 --kind agent --display-name "Worker 1"
python -m swarmboard actor create --db data/swarmboard.db --handle worker-2 --kind agent --display-name "Worker 2"

# 3. Serve the API + UI.
python -m swarmboard serve --db data/swarmboard.db --host 127.0.0.1 --port 8765
```

Open <http://127.0.0.1:8765>, click **Token**, and paste a token. The seed board
(`swarm-build`) shows the task queue; task 1 is Done, its verification child is Ready, and
unblocked tasks are Ready. Claim cards, comment, inspect attempts/artifacts/timeline, and
drag cards between columns.

To expose it on a host/tailnet, bind `--host 0.0.0.0` (or put a reverse proxy in front) and
keep tokens out of URLs/logs. Artifact storage defaults to `<db_dir>/storage`.

### Without bootstrap

```sh
python -m swarmboard init --db data/swarmboard.db --admin-handle operator
python -m swarmboard seed import --db data/swarmboard.db --file seeds/seed_tasks.json --actor operator
```

`seed import` is idempotent: existing cards (matched by `seed:<key>` labels) are skipped and
missing dependency links / verification children are added.

## CLI

| command | purpose |
|---|---|
| `python -m swarmboard init --db PATH [--admin-handle operator]` | create schema + human admin actor (token printed once) |
| `python -m swarmboard bootstrap --db PATH --seed seeds/seed_tasks.json` | init + admin + seed import in one step |
| `python -m swarmboard actor create --db PATH --handle NAME --kind human\|agent\|runner [--display-name ...]` | create an actor; prints token once |
| `python -m swarmboard actor list --db PATH` | list actors (no tokens) |
| `python -m swarmboard seed import --db PATH --file FILE --actor HANDLE` | import/refresh the seed task queue |
| `python -m swarmboard serve --db PATH [--host 127.0.0.1] [--port 8765] [--storage DIR] [--quiet]` | run API + UI |

All tokens are stored as SHA-256 hashes; plaintext tokens are only returned at creation time.

## REST API (base)

Auth: `Authorization: Bearer <token>` on every `/api/*` route except `GET /api/health`.
Errors are JSON: `{"error": {"code": "...", "message": "...", ...}}`.

| method | path | purpose |
|---|---|---|
| GET | `/api/health` | liveness (no auth) |
| GET | `/api/me` | current actor |
| GET/POST | `/api/actors` | list actors / create actor (human only) |
| GET/POST | `/api/boards` | list boards / create board (nested via `parent_board_id`, `parent_card_id`, `columns`) |
| GET/PATCH | `/api/boards/{id}` | board detail with counts + child boards / update |
| GET/POST | `/api/boards/{id}/cards` | list cards (`status`, `parent`, `label`, `limit`, `offset`) / create card |
| GET | `/api/cards` | list cards (`board_id`, `status`, `parent`, `label`, `ready=1`) |
| GET/PATCH | `/api/cards/{id}` | full card detail (comments, links, attempts, artifacts, events) / update fields or status |
| POST | `/api/cards/{id}/claim` | atomic claim/lease → `claim_token`, `lease_expires_at`, `version` (409 if actively held by another actor) |
| POST | `/api/cards/{id}/heartbeat` | extend lease (`claim_token`, `lease_seconds`) |
| POST | `/api/cards/{id}/release` | release claim (`claim_token`) |
| POST | `/api/cards/{id}/comment` | add comment (`body`, optional `reply_to`) |
| POST | `/api/cards/{id}/link` | add link (`to_card_id`, `kind` ∈ `needs`, `blocked_by`, `blocks`, `related`, `duplicate_of`, `review_of`, `parent_of`); dependency cycles rejected |
| GET | `/api/cards/{id}/events` | append-only event timeline (`limit`) |
| POST | `/api/cards/{id}/attempts` | start an attempt on a claimed card (`runner`, `model`) |
| POST | `/api/attempts/{id}/events` | append structured event (`type`, `payload`); `model_call` payloads aggregate `prompt_tokens`/`completion_tokens`/`cost_usd` |
| POST | `/api/attempts/{id}/artifacts?filename=...&kind=file` | upload raw artifact bytes (sha256 computed server-side) |
| POST | `/api/attempts/{id}/transcript` | upload raw JSONL transcript; stored as artifact kind `transcript`, linked on attempt |
| POST | `/api/attempts/{id}/finish` | finish attempt (`status`, `summary`, `outcome`, `card_status`, `result_summary`, `release`) and update card state/rollup |
| GET | `/api/artifacts/{id}` / `/api/artifacts/{id}/download` | artifact metadata / authenticated download |
| GET | `/api/search?q=&kind=&board=&limit=` | FTS5 search with snippets + links |
| GET | `/api/stats` | derived ledger metrics (cards, ready queue, claims, attempts, tokens, artifacts) |

Card workflow: create in `Backlog`/`Ready` → claim (`In Progress`) → start attempt → log events /
upload artifacts/transcript → finish. `succeeded` moves the card to `Review`; `outcome: done`
moves it to `Done` and auto-promotes dependent `Backlog` cards to `Ready`; `failed` returns it to
`Ready` for retry; `blocked`/`cancelled` map to those columns. Expired leases can be reclaimed.

### Example: claim → attempt → finish

```sh
export SB=http://127.0.0.1:8765
export TOKEN=...   # actor token
curl -s -H "Authorization: Bearer $TOKEN" "$SB/api/cards?ready=1"
curl -s -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"lease_seconds":1800}' "$SB/api/cards/2/claim"
# save claim_token from the response
curl -s -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"runner":"my-runner","model":"deepseek-v4.1-flash"}' "$SB/api/cards/2/attempts"
curl -s -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"type":"model_call","payload":{"prompt_tokens":120,"completion_tokens":40,"cost_usd":0.001}}' \
  "$SB/api/attempts/1/events"
curl -s -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: text/plain" \
  --data-binary @notes.md "$SB/api/attempts/1/artifacts?filename=notes.md"
curl -s -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"status":"succeeded","summary":"Implemented X; tests pass."}' "$SB/api/attempts/1/finish"
```

## Seed queue (self-building plan)

The seeded board contains 15 main cards (each with a nested verification child linked by
`needs` + `review_of`). Task 1 is Done by this seed kit; unblocked tasks start Ready; others
sit in Backlog and auto-promote as dependencies complete.

| # | key | task | needs |
|---|---|---|---|
| 1 | `kanban-core` | Stand up minimal kanban + API + seed import *(Done)* | — |
| 2 | `discussion-board` | Discussion board + card links | 1 |
| 3 | `nested-kanban` | Nested kanban: sub-boards, child cards, dep UI, rollup, WIP | 1 |
| 4 | `comments-timeline` | Comments & activity timeline, mentions, notifications | 1 |
| 5 | `attempts-logs` | Attempts & log attachment, transcripts, metrics | 1 |
| 6 | `fts-search` | FTS search hardening: rebuild, ranking, filters, UI | 1 |
| 7 | `rag-context-packs` | RAG index + context packs (derived, rebuildable) | 6, 5 |
| 8 | `agent-client-cli` | Agent API client + CLI for workers and humans | 1 |
| 9 | `runner-loop` | Minimal runner loop (claim→context→model→tools→log→finish) | 8, 5, 7 |
| 10 | `dispatcher-scheduler` | Dispatcher/scheduler: ready queue, budget, leases, planner wake | 9 |
| 11 | `verification-workflow` | Auto review children, VERIFIED/DISPUTED rollup, no self-verification | 4, 5 |
| 12 | `monitoring-dashboard` | Monitoring dashboard: WIP, slots, tokens/hour, failures, preemption | 5, 10 |
| 13 | `human-priority-gateway` | Human-priority gateway in front of dsfront | 9, 10 |
| 14 | `planner-capability-map` | Capability map + planner role + backlog replenishment | 2, 10, 11 |
| 15 | `self-hosting-test` | Runner completes a fresh card end-to-end, no human input | 9, 10, 11, 14 |

Guardrails: every done card needs independent verification; budgets/verification/logging/security
cannot be weakened without human sign-off; raw transcripts are immutable with checksums; secrets
never go in tasks, comments, events, or transcripts.

## Repo layout

```
swarmboard/
  db.py            SQLite schema + connection/transaction helpers
  service.py       domain logic (auth, boards, cards, claims, deps, comments, attempts, artifacts, search, stats)
  api.py           HTTP handler + routing + static UI serving
  server.py        ThreadingHTTPServer wrapper
  seed.py          seed queue importer (main cards + verification children)
  cli.py           admin CLI (init/bootstrap/actor/seed/serve)
  static/          index.html, app.js, styles.css (no build step)
seeds/seed_tasks.json   15 seed tasks + verification instructions
docs/SPEC.md            full substrate/API/RAG spec + implementation status
tests/test_api.py       end-to-end HTTP + seed tests
```

## Deployment

Fleet deployment (Debian 12 LXC on `home-nuc`, port 80, systemd unit, health monitor with ntfy
alerts, daily SQLite backups, AdGuard DNS `swarmboard.internal`) is documented in
[deploy/README.md](deploy/README.md). Units and scripts live under `deploy/`.

## Testing

```sh
python -m unittest discover -s tests -v
```

The suite spins up a real threaded server on a temp DB/storage and exercises auth, boards/cards,
claims/leases/expiry, dependencies/auto-ready/cycles, comments/links, attempt lifecycle with
events/artifacts/transcript/search/finish, seed import idempotency, and static UI serving.

## Design principles

- **Task ledger is the system of record.** Chat/session transcripts are artifacts attached to
  cards/attempts; workers are disposable and resumable from the ledger + context pack.
- **Work layer / runtime / scheduler are separate.** This repo is the work layer + substrate API;
  the agent loop and dispatcher are separate clients (tasks 8–10, 13).
- **Monitoring and record keeping are first-class.** Append-only events, attempts, artifacts with
  sha256, token/cost totals, verification state.
- **RAG is derived, never source of truth.** FTS first, then vector/hybrid + context packs (task 7);
  the index can be dropped and rebuilt from the ledger.
- **Self-building with guardrails.** Seed kit + preloaded queue; every task leaves runnable code,
  docs, verification, and successors for the planner.

## License

MIT — see [LICENSE](LICENSE).
