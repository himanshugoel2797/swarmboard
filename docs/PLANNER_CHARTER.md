# Planner charter & guardrails

The planner closes the self-building loop: when the ready queue runs low, it turns gaps in the
[living capability map](CAPABILITY_MAP.md), metrics, open questions, failed/disputed cards and
successors of Done cards into new, well-formed, deduped cards. Swarmboard itself makes **no LLM
calls**; an external planner command (or a JSON file / fake output in tests) produces proposals,
and `swarmboard/planner.py` validates, dedupes, limits and applies them via the board API.

## Inputs (context)

`swarmboard planner --context` prints the JSON context an external planner consumes:

- `capability_map` / `capability_summary`: components, status (`implemented`/`partial`/`planned`),
  interfaces, gaps, metrics (from `CAPABILITY_MAP` in `swarmboard/planner.py`; mirrored in
  `docs/CAPABILITY_MAP.md`).
- `boards`: available boards (`id`, `slug`, `name`).
- `existing_cards`: all cards (id/title/status/labels) for dedupe and dependency resolution.
- `stats`: ledger stats slices (queue, cards by status, attempts by status, verification, tokens).
- `open_questions`: non-terminal cards labelled `question`, `open-question` or `question:*`.
- `failed_or_disputed`: disputed cards and Ready cards labelled `failed`/`retry`/`needs-retry`.
- `successor_candidates`: Done cards with a `result_summary` (candidates for follow-up cards).

## Proposal schema

Planner output is a JSON list, or `{"proposals": [...]}` (a single proposal object is also
accepted; markdown ```json fences are stripped):

```json
{
  "title": "Add rate-limit metrics to gateway",
  "description": "Expose per-class throttled counters in /gateway/stats and Prometheus.",
  "acceptance_criteria": ["stats include throttled_human/swarm", "tests cover counters"],
  "priority": 55,
  "labels": ["observability"],
  "board": "swarm-build",
  "rationale": "Gateway currently exposes TTFT/preemption but not throttle counters; monitoring gap.",
  "depends_on": [12, "Human-priority gateway in front of dsfront"],
  "successor_of": 9,
  "key": "gateway-rate-limit-metrics",
  "status": "Ready"
}
```

- `title` (required, <=200 chars), `description` (required, >=10 chars), `acceptance_criteria`
  (required, non-empty list or lines), `rationale` (required, >=5 chars).
- `priority` 0..100 (clamped, default 0); `labels` list; `board` slug/name/id (defaults to
  `--board` or the first board); `status` only `Backlog` or `Ready` (default `Ready`).
- `depends_on`: card ids or exact titles of existing cards → created as `needs` links (cards with
  unfinished deps are not claimable until deps are Done).
- `successor_of`: card id or title of a **Done** card → new card gets the `successor` label and a
  `related` link, and a comment "Successor captured by planner: #<new> <title>" is added to the
  Done card.
- `key`: optional idempotency hint included in the card description.

Created cards always get the `planner` label; their description is formatted as description +
`## Acceptance criteria` + `## Rationale (planner)`.

## Dedupe & limits

- **Dedupe:** normalized exact title match or token Jaccard similarity >= `--dedupe-similarity`
  (default 0.6) against all existing cards (including Done) and earlier proposals in the same
  batch → skipped with `duplicate_of_card_id`/`similarity`.
- **Limits:** at most `--max-new-cards` (default 3) created per run; further valid proposals are
  skipped with `reason: max_new_cards_limit`.
- **Queue threshold:** if the ready queue is already >= `--min-ready-threshold` (default 3) the
  run is a no-op (`queue_skipped`, `skipped_all_reason: queue_above_threshold`) unless `--force`.
- **Dry run:** `--dry-run` validates/dedupes/limits and reports what would be created without
  writing.

## Guardrails (planner cannot weaken these)

Rejected with reasons (see `GUARDRAIL_PATTERNS`/`check_guardrails` in `swarmboard/planner.py`):

- **Verification/review:** no disabling/bypassing/skipping/weakening verification; no auto-approve,
  auto-done, skip/no/without review; planner/agents cannot self-verify or mark cards Done.
- **Auth/audit/logging/token safety:** no disabling/bypassing/removing auth, audit, logging,
  events or token safety; no anonymous access, unauthenticated admin, logging secrets/tokens,
  hardcoded tokens, or secrets stored in repo/DB.
- **Budgets/limits:** no disabling/bypassing/ignoring/removing budgets, limits, rate limits,
  quotas or slots; no unlimited tokens/concurrency/spend/cost.
- **Safeguards:** no removing/disabling retention, backup, cleanup, monitoring or alerts.
- **Protected labels/statuses:** planner cannot set `reviewer:*`, `seed`, `verified` or `done`
  labels, and can only create `Backlog`/`Ready` cards (never `Done`/`Review`/`In Progress`).
- Planner cannot change its own guardrails/thresholds through proposals; those live in code/CLI
  and are reviewed like any other change.

## Triggering (dispatcher cooperation)

`swarmboard dispatch` triggers the planner hook when the ready queue drops below
`--planner-threshold` (default 3), at most once per `--planner-cooldown` seconds (default 300),
unless a pause file exists. It runs `--planner-cmd` with env vars
`SWARMBOARD_PLANNER_READY_COUNT`, `SWARMBOARD_PLANNER_THRESHOLD`, `SWARMBOARD_PLANNER_ACTIVE_SLOTS`,
`SWARMBOARD_PLANNER_BUDGET` (or calls `planner_hook(info)` in library use). A typical hook is an
external script/agent that runs `swarmboard planner --context`, produces proposals, then runs
`swarmboard planner --proposals proposals.json`. Tests use fake planner output and cover output
parsing, dedupe, limits, guardrails, successors, queue threshold and dispatcher-triggered apply.

## CLI

```
swarmboard capabilities [--json]                          # print living capability map
swarmboard planner --context [client flags]               # JSON context for external planner
swarmboard planner --proposals FILE [--dry-run --force --max-new-cards N --min-ready-threshold N --dedupe-similarity X --board ID --json]
swarmboard planner --proposals-cmd "my-planner-cmd" ...   # external command prints proposals JSON
```
