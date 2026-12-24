# Runner / adapter contract (card #2 `runner-loop`)

Status: implemented in the base runner (`swarmboard/worker.py`, `swarmboard runner` / `swarmboard worker`).
This document records the integration choice, the adapter contract, and the boundary between what the
runner enforces vs what the substrate/server enforces.

## Integration choice + rationale

**Chosen: thin harness-adapter runner.** The production runner is `swarmboard runner` (alias of
`swarmboard worker --loop`), a stdlib-only loop that claims Ready cards and executes a configured
adapter command (`--exec "<command>"`, `--exec mock` for tests/demo). Existing harnesses
(OpenCode, DeepSeek Harness `dsh`, custom scripts) plug in as adapters; an example
OpenAI-compatible single-shot adapter is in `examples/openai_chat_adapter.py`.

Why not a bespoke model loop in the substrate:
- Harnesses already own the model loop, tool execution, streaming, compaction, session logs and
  transcript export (e.g. DeepSeek Harness session/turn/step logs, OpenCode sessions). Duplicating
  that in swarmboard would fork the execution format and lose harness features.
- The substrate should stay stdlib-only and small: task ledger, claims/leases, verification gate,
  review workflow, record keeping. Execution is a separate client of the same API.
- A direct dsfront/OpenAI-compatible runner remains possible as an adapter (example included) and
  is the right place for precise 16-slot/human-priority control later (`human-priority-gateway`
  seed task); the runner contract below is what it would implement.

## What the runner passes to the adapter

For each claimed card the runner creates a per-attempt workspace
`<workspace-root>/card-<card_id>-attempt-<attempt_id>/` (mode 0700 where supported; path-checked to
stay inside the workspace root; isolation is a per-attempt directory, not a sandbox — run
untrusted adapters in a container/VM) containing:

- `brief.md` — agent-ready card brief (`fmt_card_brief`).
- `context.json` — `{card, attempt, workspace, resume_session_id, budget_seconds, max_steps,
  max_tokens, previous_attempts: [{id, status, session_id, summary}]}`.
- `artifacts/` — adapter writes deliverables here; uploaded recursively after the run.

Environment variables: `SWARMBOARD_URL`, `SWARMBOARD_ACTOR` or `SWARMBOARD_TOKEN`/`SWARMBOARD_TOKEN_FILE`,
`SWARMBOARD_CARD_ID`, `SWARMBOARD_ATTEMPT_ID`, `SWARMBOARD_WORKSPACE`, `SWARMBOARD_BRIEF`,
`SWARMBOARD_CONTEXT`, `SWARMBOARD_TIMEOUT`, plus optional `SWARMBOARD_BUDGET_SECONDS`,
`SWARMBOARD_MAX_STEPS`, `SWARMBOARD_MAX_TOKENS`, `SWARMBOARD_RESUME_SESSION_ID`.

## What the adapter returns

- Exit status: `0` for success, non-zero for failure.
- Optional `result.json` in the workspace root:
  ```json
  {"summary": "...", "session_id": "harness-session-id", "prompt_tokens": 0,
   "completion_tokens": 0, "cost_usd": 0.0, "steps": 0,
   "status": "succeeded|failed|cancelled|preempted"}
  ```
  `summary`/`status` fall back to stdout/stderr/exit status if omitted. `session_id` is stored on the
  attempt (and falls back to `resume_session_id` if the adapter resumed a session without echoing it).
  Token metrics become a `model_call` event; `steps` is stored on the attempt.
- Optional `artifacts/` files (uploaded as artifacts; sha256 computed server-side).
- The runner records a JSONL transcript artifact (`attempt-<id>-transcript.jsonl`) containing
  attempt_started/stdout/stderr/exit/result/budget entries.

## Enforcement boundaries (server vs runner)

**Runner enforces** (stdlib, no model loop):
- Wall-clock budget: `--budget-seconds` (defaults to `--timeout`); adapter process group is killed
  on expiry; reason `budget_exceeded`/`timeout`; attempt `failed`, card returns to `Ready`.
- Step budget: `--max-steps` passed to the adapter and enforced on `result.json.steps`; exceeding it
  records `budget_exceeded` and fails the attempt.
- Token budget: `--max-tokens` enforced on `prompt_tokens + completion_tokens` reported by the adapter.
- Lease heartbeat (background thread every `min(60, max(1, lease/3))` seconds); if the lease is lost
  or `cancel_event` is set, the adapter is terminated and the attempt is finished as `preempted`.
- Secret redaction: the actor token (and `SWARMBOARD_TOKEN`/token-file value) is replaced with
  `[REDACTED]` in stdout/stderr/transcript/summary and in uploaded artifact bytes.
- Resume: the previous attempt's `session_id` is passed as `resume_session_id` (disable with
  `--no-resume`).
- Workspace root containment + per-attempt directory; workspaces retained for audit (clean per
  retention policy).

**Server/substrate enforces:**
- Atomic claims/leases, fencing on attempt writes/finish (`409 claim_lost` if lease lost), status
  machine (finish succeeded → Review only; Done only via independent verify), verification gate,
  review queue/reviewer assignment, artifact/transcript storage with sha256, audit events.
- The server records attempt `budget_seconds`, `max_steps`, `steps`, `session_id`; it does **not**
  enforce runtime budgets (a misbehaving adapter could exceed them — the runner kills it; the
  ledger records what happened via the `budget`/`budget_exceeded` events).
- No secrets are returned by card/attempt/artifact APIs; the runner redacts known credentials as
  defence-in-depth. Adapters must not write secrets into artifacts/transcripts.

## Attempt fields / transcript refs

- `attempts.runner`, `model`, `session_id` (external harness session id), `budget_seconds`,
  `max_steps`, `steps`, token/cost totals, `summary`, `outcome_note`.
- Card detail attaches `artifacts` and `transcript_artifacts` to each attempt (kind `transcript`).
- Card brief/CLI show attempt status, session id, token metrics; review queue shows artifact and
  transcript links.

## Retry / resume / preemption

- `failed` / `preempted` attempts return the card to `Ready`; the next claim starts a new attempt
  and receives `resume_session_id` from the last attempt that had a `session_id`.
- Cancellation/preemption: pass a `cancel_event` (runner API), send SIGINT/SIGTERM (worker loop
  exits between cards; the adapter process group is killed and the attempt finished as `preempted`),
  or lose the lease (heartbeat failure → adapter terminated → `preempted`; finish is fenced if the
  lease was already taken over).
