# Swarmboard capability map

Living map of components, interfaces, implementation status, gaps and metrics.
Generated from `swarmboard/planner.py` (`CAPABILITY_MAP`); keep this file in sync
(`python -m swarmboard capabilities` prints it). Planner guardrails and charter are
documented in `docs/PLANNER_CHARTER.md`.

| Component | Status | Interfaces | Gaps | Metrics |
|---|---|---|---|---|
| **Kanban board + REST API** (`kanban-api`) | implemented | `/api/boards`<br>`/api/cards`<br>`/api/cards/{id}/comment`<br>`/api/cards/{id}/link`<br>`UI board view` | - | cards by status/board<br>WIP<br>ready queue |
| **Auth modes + actor/token management** (`auth`) | implemented | `--auth none (loopback)`<br>`--auth token (Bearer)`<br>`X-Swarmboard-Actor`<br>`/api/actors` | no built-in TLS (put behind reverse proxy) | active claims/leases |
| **Server-enforced verification gate** (`verification-gate`) | implemented | `POST /api/attempts/{id}/finish`<br>`POST /api/cards/{id}/verify` | - | verification pass/dispute rates<br>time in review |
| **Review queue + reviewer assignment** (`review-ux`) | implemented | `GET /api/review`<br>`reviewer:<handle> labels`<br>`webhook review_requested` | - | review queue<br>time in review |
| **Attempts, logs, transcripts, artifacts, metrics, retention** (`attempts-logs`) | implemented | `/api/cards/{id}/metrics`<br>`/api/attempts/{id}/transcript/preview`<br>`/api/attempts/{id}/summary/rebuild`<br>`/api/metrics`<br>`swarmboard cleanup` | - | tokens/cost<br>attempt duration<br>artifact manifest |
| **FTS5 search hardening** (`fts-search`) | implemented | `GET /api/search`<br>`POST /api/reindex`<br>`swarmboard reindex`<br>`UI search filters` | - | search index counts |
| **Derived retrieval index + budgeted context packs** (`retrieval-context-packs`) | implemented | `GET /api/cards/{id}/context`<br>`POST /api/retrieval/rebuild`<br>`GET /api/retrieval/status`<br>`GET /api/retrieval/search`<br>`swarmboard retrieval rebuild|status|eval` | external vector backends (sqlite-vec/Qdrant/Meilisearch) are opt-in adapters, not bundled | retrieval eval hit_rate/MRR<br>chunks/vectors |
| **Runner loop + harness adapter contract** (`runner-adapter`) | implemented | `swarmboard runner`<br>`docs/ADAPTER_CONTRACT.md`<br>`examples/openai_chat_adapter.py` | - | running attempts<br>failure/retry rates |
| **Dispatcher/scheduler (ready queue, slots, leases, planner hook)** (`dispatcher-scheduler`) | implemented | `swarmboard dispatch`<br>`swarmboard/dispatcher.py`<br>`planner_hook/--planner-cmd`<br>`--pause-file` | - | slot utilization<br>launches/retries/conflicts<br>stale leases |
| **Human-priority gateway in front of dsfront** (`human-priority-gateway`) | implemented | `swarmboard gateway`<br>`X-Swarmboard-Priority header`<br>`/gateway/stats`<br>`pause file` | - | human TTFT<br>preemption/resume counts<br>throttled admissions |
| **Monitoring dashboard + alerts + Prometheus** (`monitoring-dashboard`) | implemented | `GET /api/dashboard`<br>`GET /api/alerts`<br>`GET /api/metrics/prometheus`<br>`swarmboard monitor`<br>`UI Dashboard` | - | WIP/slots/tokens per hour/day/failures/preemption/verification |
| **Backup/restore + artifact retention cleanup** (`backup-retention`) | implemented | `swarmboard backup`<br>`swarmboard restore`<br>`swarmboard cleanup --older-than-days` | - | artifact counts/sizes |
| **Agent client CLI + claim store + hardening** (`cli-client`) | implemented | `swarmboard client ...`<br>`swarmboard/client.py`<br>`SWARMBOARD_URL/TOKEN_FILE` | - | client retries/timeouts |
| **Capability map + planner role + backlog replenishment** (`planner-capability-map`) | implemented | `swarmboard planner`<br>`swarmboard capabilities`<br>`docs/CAPABILITY_MAP.md`<br>`dispatcher planner hook` | planner proposals are supplied by an external command/JSON (no LLM calls in swarmboard) | planner created/skipped/rejected counts<br>queue replenishment |
| **Nested kanban (sub-boards / child cards)** (`nested-kanban`) | partial | `boards.parent_board_id`<br>`cards.parent_card_id` | UI does not deeply manage sub-boards/child rollups | cards by board |
| **Self-hosting test: runner completes a fresh card end-to-end** (`self-hosting-e2e`) | planned | `swarmboard runner + dispatcher + planner (card #14)` | milestone test pending | end-to-end attempt success |

## Status summary

implemented: 14, partial: 1, planned: 1

## Known gaps / planned work

- **Auth modes + actor/token management**: no built-in TLS (put behind reverse proxy)
- **Derived retrieval index + budgeted context packs**: external vector backends (sqlite-vec/Qdrant/Meilisearch) are opt-in adapters, not bundled
- **Capability map + planner role + backlog replenishment**: planner proposals are supplied by an external command/JSON (no LLM calls in swarmboard)
- **Nested kanban (sub-boards / child cards)**: UI does not deeply manage sub-boards/child rollups
- **Self-hosting test: runner completes a fresh card end-to-end**: milestone test pending
