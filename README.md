# swarmboard

Minimal kanban + record-keeping substrate for a self-building agent swarm.

The task ledger is the system of record. Agent sessions are disposable executions whose
attempts, events, transcripts, artifacts, token/cost metrics, and verification are attached
to cards. Discussion, nested kanbans, search, RAG, the runner loop, and the scheduler are
built out from the preloaded seed task queue — by agents working the queue.

**Current status:** the minimal seed kit (seed task 1) is implemented: SQLite schema, JSON
REST API, tiny vanilla-JS UI, admin CLI, minimal agent client CLI, seed importer, tests, and
a one-command fresh-install script that includes monitoring and backups. The board is seeded
with 15 tasks + 15 nested verification children. Tasks 2–15 build the rest of the system.

See [docs/SPEC.md](docs/SPEC.md) for the substrate/API contract, [docs/AGENT_PROTOCOL.md](docs/AGENT_PROTOCOL.md)
for how workers execute cards, [deploy/README.md](deploy/README.md) for fleet deployment, and
[AGENTS.md](AGENTS.md) for conventions for agents working in this repo.

## Fresh install (one command)

Requires Python 3.10+ and systemd on Debian/Ubuntu (host, VM, or LXC). Standard library only —
no pip install needed.

```sh
git clone https://github.com/himanshugoel2797/swarmboard.git
cd swarmboard
sudo ./deploy/install.sh                 # defaults: port 80, /opt/swarmboard, /var/lib/swarmboard
```

`deploy/install.sh` is idempotent and sets up the whole fresh install:

- system user `swarmboard` + data dirs (`/var/lib/swarmboard`, `.../storage`, `.../tokens`)
- code in `/opt/swarmboard` (clones GitHub or copies the current checkout; pulls on upgrade)
- initializes SQLite DB and imports the seed queue (board `swarm-build`, 15 main cards + 15 verification children)
- writes the admin token to `/etc/swarmboard/admin.token` (mode 0600, root-only) and a copy for the monitor
- installs and starts `swarmboard.service` (hardened systemd unit, `Restart=always`, port 80 via `CAP_NET_BIND_SERVICE`)
- installs `swarmboard-monitor.timer` (60s health/service/disk/stats check + ntfy alerts on transitions)
- installs `swarmboard-backup.timer` (daily WAL-safe SQLite online backup, keeps 14 in `/var/backups/swarmboard`)
- waits for `/api/health` and prints the URL, token path, and next steps

Then add DNS (e.g. AdGuard rewrite `swarmboard.internal -> <container IP>`) or just use the IP/port.
Options: `--port 80 --host 0.0.0.0 --admin-handle operator --admin-name Operator --repo-url URL`.

Create an agent actor token (on the server host; writes mode-0600 file instead of printing the secret):

```sh
runuser -u swarmboard -- sh -c 'cd /opt/swarmboard && python3 -m swarmboard actor create \
  --db /var/lib/swarmboard/swarmboard.db --handle worker-1 --kind agent \
  --token-file /var/lib/swarmboard/tokens/worker-1.token'
```

Open `http://<host>/`, click **Token**, and paste `/etc/swarmboard/admin.token` (or any actor token)
to use the UI. Rotate a token at any time with `actor rotate --db ... --handle ... --token-file ...`
(the old token becomes invalid immediately).

### Local dev (no systemd)

```sh
python -m swarmboard bootstrap --db data/swarmboard.db --seed seeds/seed_tasks.json
python -m swarmboard actor create --db data/swarmboard.db --handle worker-1 --kind agent --token-file data/worker-1.token
python -m swarmboard serve --db data/swarmboard.db --host 127.0.0.1 --port 8765
```

## Authentication model

swarmboard uses **per-actor bearer tokens** (stored as SHA-256 hashes; plaintext shown/written only
at creation/rotation). This is a deliberate choice, not a copy of another board:

- **Why auth at all:** the API is an HTTP service on the LAN/tailnet; agents, runners, dispatchers,
  and humans call it from different machines/processes (the 4 Sparks, NAS, laptop), not just localhost.
- **Why per-actor tokens:** the ledger needs durable identity for claim/lease ownership, attempt and
  event attribution, audit/monitoring, and the no-self-verification rule (reviewer must be a different
  actor than the implementer). A shared token or unauthenticated `X-Actor` header would make identity
  spoofable and break those guarantees.
- **Why not OAuth/OIDC/mTLS:** overkill for a zero-dependency stdlib seed; tokens are simple to issue,
  hash at rest, rotate, and use from curl/Python/browser. An SSO/reverse-proxy layer can be added in
  front later without changing the actor model.
- **How tokens are handled:** `actor create/rotate --token-file PATH` writes a 0600 file (or prints
  once without `--token-file`). The server stores only hashes. Clients read `SWARMBOARD_TOKEN` or
  `SWARMBOARD_TOKEN_FILE` (default `~/.config/swarmboard/token`). Claim tokens returned by
  `POST /api/cards/{id}/claim` are stored separately in `~/.config/swarmboard/claims.json` (0600)
  by the client; they are not actor tokens. Tokens are never written to card events/transcripts.
- **Roles:** `human` actors can override card ownership, update boards, and create actors via the API;
  `agent`/`runner` actors respect active leases and cannot create actors. Token rotation revokes the
  old token immediately.

## How agents are invoked

The substrate and the agent runtime are intentionally separate clients of the API:

- **Seed phase (available now):** run any agent harness (OpenCode, Claude Code, Codex, a custom
  script, or a human) on a machine that can reach the server with `SWARMBOARD_URL` and
  `SWARMBOARD_TOKEN_FILE` set. The agent runs `python -m swarmboard client claim-next`, which atomically
  claims the highest-priority ready card and prints a full task brief + worker protocol. It then uses
  `client attempt start/event/artifact/transcript/finish` and `client comment` to record work; a
  different actor claims the nested verification child and posts `VERIFIED`/`DISPUTED` with evidence.
  See [docs/AGENT_PROTOCOL.md](docs/AGENT_PROTOCOL.md).
- **Self-hosting phase (seed tasks 9–10, 13):** the runner loop calls the dsfront
  OpenAI/Anthropic-compatible endpoint directly (no chat harness), and the dispatcher launches runner
  attempts for Ready cards under the 16-slot/human-reserve budget. Both are normal clients of the same
  API and claim protocol; the client library in `swarmboard/client.py` is the starting point.

The base ships a minimal client CLI (`swarmboard client ...`) covering claim/lease, briefs, comments,
links, attempts/events/artifacts/transcript/finish, search, and stats. Seed task 8 hardens it into the
full client library/CLI (auto-heartbeat, richer tests/UX) used by the runner.

### Client CLI

Configure once (env vars or flags `--url`, `--token`, `--token-file`, `--json` after the leaf command):

```sh
export SWARMBOARD_URL=http://swarmboard.internal
export SWARMBOARD_TOKEN_FILE=/path/to/worker-1.token
```

| command | purpose |
|---|---|
| `python -m swarmboard client whoami` | show actor for token |
| `python -m swarmboard client boards` | list boards |
| `python -m swarmboard client ready [--board ID] [--label L]` | list ready cards (deps done, unclaimed/expired) |
| `python -m swarmboard client claim-next [--board ID] [--label L] [--lease 1800]` | claim top ready card, store claim token, print task brief + protocol |
| `python -m swarmboard client claim <card> [--lease N]` | claim a specific card |
| `python -m swarmboard client brief <card>` / `show <card>` | print agent-ready brief / card detail |
| `python -m swarmboard client heartbeat <card> [--lease N]` / `release <card>` | extend / release lease |
| `python -m swarmboard client comment <card> [msg]` (or stdin) / `link <card> <to> <kind>` | collaborate on a card |
| `python -m swarmboard client attempt start <card> [--runner R] [--model M]` | start an attempt on a claimed card |
| `python -m swarmboard client attempt event <attempt> <type> [--payload JSON]` | append structured event (`model_call`, `tool_call`, ...) |
| `python -m swarmboard client attempt artifact <attempt> <file> [--kind K]` | upload artifact (sha256 computed server-side) |
| `python -m swarmboard client attempt transcript <attempt> <file>` | upload JSONL transcript |
| `python -m swarmboard client attempt finish <attempt> --status succeeded [--summary ...] [--outcome done\|blocked\|cancelled]` | finish attempt and update card state/rollup |
| `python -m swarmboard client search <q> [--kind K] [--board ID]` / `stats` | search / ledger metrics |

`attempt start` requires an active claim by the caller; `finish` releases the lease by default and
clears the stored claim. Expired leases can be reclaimed.

## Admin CLI

| command | purpose |
|---|---|
| `python -m swarmboard init --db PATH [--admin-handle operator] [--admin-token-file FILE]` | create schema + human admin actor |
| `python -m swarmboard bootstrap --db PATH --seed seeds/seed_tasks.json [--admin-token-file FILE]` | init + admin + seed import |
| `python -m swarmboard actor create --db PATH --handle NAME --kind human\|agent\|runner [--token-file FILE]` | create actor (token written/printed once) |
| `python -m swarmboard actor rotate --db PATH --handle NAME [--token-file FILE]` | rotate token, invalidating old one |
| `python -m swarmboard actor list --db PATH` | list actors (no tokens) |
| `python -m swarmboard seed import --db PATH --file FILE --actor HANDLE` | import/refresh seed queue (idempotent) |
| `python -m swarmboard serve --db PATH [--host 127.0.0.1] [--port 8765] [--storage DIR] [--quiet]` | run API + UI |

`seed import` is idempotent: existing cards (matched by `seed:<key>` labels) are skipped and missing
dependency links / verification children are added.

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
| 8 | `agent-client-cli` | Agent API client + CLI hardening for workers and humans | 1 |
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

## Deployment, monitoring & backups

Everything needed for a fleet install lives in `deploy/` and is wired into `deploy/install.sh`:

- `deploy/systemd/swarmboard.service` — hardened service (port 80 via `CAP_NET_BIND_SERVICE`, `Restart=always`)
- `deploy/systemd/swarmboard-monitor.{service,timer}` + `deploy/swarmboard-monitor.py` — 60s checks
  (health endpoint, systemd state, disk usage, `/api/stats` snapshot) → `/var/lib/swarmboard/monitor/status.json`;
  ntfy (`ai_agent`) alerts only on healthy↔unhealthy transitions + recovery
- `deploy/systemd/swarmboard-backup.{service,timer}` + `deploy/swarmboard-backup.py` — daily WAL-safe
  SQLite online backup to `/var/backups/swarmboard/` (mode 0600, keep 14)
- `deploy/README.md` — fleet-specific notes (LXC 119, DNS rewrite `swarmboard.internal`, tokens, update procedure)

## Repo layout

```
swarmboard/
  db.py            SQLite schema + connection/transaction helpers
  service.py       domain logic (auth, boards, cards, claims, deps, comments, attempts, artifacts, search, stats)
  api.py           HTTP handler + routing + static UI serving
  server.py        ThreadingHTTPServer wrapper
  client.py        stdlib API client library (token/claims files, claim_next, attempts, artifacts)
  seed.py          seed queue importer (main cards + verification children)
  cli.py           admin CLI + minimal client CLI (client claim-next/brief/attempt/...)
  static/          index.html, app.js, styles.css (no build step)
seeds/seed_tasks.json   15 seed tasks + verification instructions
deploy/                 install.sh, systemd units, health monitor, backup script, fleet runbook
docs/SPEC.md            full substrate/API/RAG spec + implementation status
docs/AGENT_PROTOCOL.md  how workers claim, execute, log, and verify cards
tests/                  end-to-end API, client, and CLI tests
```

## Testing

```sh
python -m unittest discover -s tests -v
```

The suite spins up a real threaded server on a temp DB/storage and exercises auth, boards/cards,
claims/leases/expiry, dependencies/auto-ready/cycles, comments/links, attempt lifecycle with
events/artifacts/transcript/search/finish, client library + CLI + token rotation, seed import
idempotency, and static UI serving.

## Design principles

- **Task ledger is the system of record.** Chat/session transcripts are artifacts attached to
  cards/attempts; workers are disposable and resumable from the ledger + context pack.
- **Work layer / runtime / scheduler are separate.** This repo is the work layer + substrate API;
  the agent loop and dispatcher are separate clients (tasks 9–10, 13).
- **Monitoring and record keeping are first-class.** Append-only events, attempts, artifacts with
  sha256, token/cost totals, verification state.
- **RAG is derived, never source of truth.** FTS first, then vector/hybrid + context packs (task 7);
  the index can be dropped and rebuilt from the ledger.
- **Self-building with guardrails.** Seed kit + preloaded queue; every task leaves runnable code,
  docs, verification, and successors for the planner.

## License

MIT — see [LICENSE](LICENSE).
