# Agent protocol

How a worker (external agent harness, reference worker adapter, or later the swarm runner)
executes and verifies cards on swarmboard. The card ledger is the system of record; a worker
session is disposable.

## 1. Credentials & configuration

- **Local/no-auth mode (`--auth none`, default bound to 127.0.0.1):** no token needed; set
  `SWARMBOARD_ACTOR=<handle>` (or pass `--actor`). The default actor is `operator`.
- **Token mode (`--auth token`, for LAN/multi-machine):** set `SWARMBOARD_TOKEN` or
  `SWARMBOARD_TOKEN_FILE` (default `~/.config/swarmboard/token`). Each actor has its own token;
  never share tokens between agents. Rotate/disable via `actor rotate`/`actor disable` or the
  human-only API endpoints.
- Set `SWARMBOARD_URL` (default `http://127.0.0.1:8765`). Claim tokens are stored by the client in
  `~/.config/swarmboard/claims.json` (mode 0600), separate from actor tokens.
- Never put tokens/secrets into cards, comments, events, artifacts, or transcripts.

## 2. Claiming work

```sh
python -m swarmboard client ready                 # inspect ready queue
python -m swarmboard client claim-next            # atomically claim top ready card + print brief
# or: python -m swarmboard client claim <card_id>
```

`claim-next` only selects `Ready` cards (or expired `In Progress` leases) whose `needs`/`blocked_by`
dependencies are all `Done`. `claim` itself enforces this: unmet deps → `409 not_ready`, Review cards
→ `409 not_claimable`, non-human Backlog claims → `409 not_ready` (humans may override).
Claims are leases (default 1800s); extend with `client heartbeat`, `client keepalive` (foreground),
or the library `SwarmboardClient.heartbeat_loop(card_id, lease_seconds=...)` context manager in
long-running scripts. A lease that expires and is taken over fences the old worker: its attempt
events/artifacts/finish return `409 claim_lost` and cannot clear the new owner's claim. Do not work
on a card you do not hold; if you get `claim_lost`, stop and re-claim if appropriate.
Artifact downloads verify sha256 (`client download <artifact> [-o FILE]`); GET requests retry
transient errors with backoff while POST/PATCH are never auto-retried.

## 3. Executing a card

**Option A — reference worker adapter (recommended for scripts/harnesses):**

```sh
python -m swarmboard worker --exec mock          # built-in demo adapter
python -m swarmboard worker --exec "my-agent-cmd" --workspace ./work --lease 1800
```

The worker claims a ready card, starts an attempt, creates a workspace with `brief.md` and
`context.json`, runs the adapter command there with environment variables:
`SWARMBOARD_URL`, `SWARMBOARD_ACTOR` / `SWARMBOARD_TOKEN(_FILE)`, `SWARMBOARD_CARD_ID`,
`SWARMBOARD_ATTEMPT_ID`, `SWARMBOARD_WORKSPACE`, `SWARMBOARD_BRIEF`, `SWARMBOARD_CONTEXT`,
`SWARMBOARD_TIMEOUT`, plus optional `SWARMBOARD_BUDGET_SECONDS`, `SWARMBOARD_MAX_STEPS`,
`SWARMBOARD_MAX_TOKENS`, `SWARMBOARD_RESUME_SESSION_ID`. `context.json` carries the card, attempt,
workspace, `resume_session_id` (previous attempt's `session_id`), budget/steps/tokens limits, and
`previous_attempts`. A background heartbeat renews the claim lease while the adapter runs; the
runner enforces the wall-clock budget (`--budget-seconds`, default `--timeout`) and adapter-reported
`--max-steps` / `--max-tokens`, kills the adapter process group on budget expiry or
cancellation/preemption (attempt finished as `failed` with `budget_exceeded`/`steps_exceeded`/
`token_budget_exceeded` or `preempted`), redacts the actor token from transcripts/artifacts, and
records `budget`/`budget_exceeded` events. `--exec` is trusted/operator-configured and
shell-evaluated; adapters inherit the worker environment (including the actor token in token
mode) - only run trusted adapters. Workspaces are per-attempt directories under `--workspace`
(mode 0700 where supported, path-checked) kept for debugging/audit; clean them up per your
retention policy. Full contract: [ADAPTER_CONTRACT.md](ADAPTER_CONTRACT.md).

The adapter should:
- do the work in the workspace; write deliverables under `artifacts/` (uploaded recursively);
- optionally write `result.json`: `{"summary": "...", "session_id": "...", "prompt_tokens": N,
  "completion_tokens": N, "cost_usd": X, "steps": N, "status": "succeeded|failed|cancelled|preempted"}`
  (harness session id is stored on the attempt as `session_id` and passed to the next attempt as
  `resume_session_id`; token metrics become a `model_call` event; `steps` is stored on the attempt);
- exit 0 for success, non-zero for failure. Explicit `result.json` status wins when it is
  `failed`/`cancelled`/`preempted`; non-zero exit records `cancelled`/`preempted` if requested,
  otherwise `failed` (worker records stdout/stderr as JSONL transcript and finishes accordingly).

**Option B — manual client flow:**

1. `client brief <card_id>` — read description, acceptance criteria, links, comments, prior attempts/artifacts.
2. `client attempt start <card_id> --runner <name> --model <model> [--session-id <harness-session>]`
3. Record progress: `client comment ...`, `client attempt event <id> model_call --payload '{...}'`
   (prompt/completion tokens, cost), `tool_call` events, `client attempt artifact <id> <file>`,
   `client attempt transcript <id> transcript.jsonl`.
4. Finish: `client attempt finish <attempt_id> --status succeeded --summary "..."`.
   `succeeded` → **Review** only. `failed`/`preempted` → **Ready** for retry; `cancelled` → **Cancelled**.

## 4. Verification (enforced server-side)

Every card in `Review` needs an independent verification action before it can become `Done`:

```sh
python -m swarmboard client review                    # list the review queue with context
python -m swarmboard client verify <card_id> --result verified --evidence "ran tests X; checked artifact sha256 ..."
# or --result disputed --evidence "missing tests ..."  -> card returns to Ready for rework
```

**Review queue & reviewer assignment**
- `client review [--board ID] [--label L] [--json]` / `GET /api/review` lists Review cards oldest
  first with creator, attempt authors, result summary, artifacts/transcripts, time in review,
  assigned reviewer and eligible reviewers. The UI has a Review queue view with verify/dispute on
  the card.
- Add label `reviewer:<handle>` to assign a reviewer. On entering Review, the first valid
  `reviewer:<handle>` that exists and is not the creator or an attempt author becomes
  `assigned_reviewer`; invalid/self labels are ignored (card stays unassigned). If a reviewer is
  assigned, a non-human verifier must be that reviewer (`403 not_assigned_reviewer`); humans may
  still verify/override. Unassigned cards may be verified by any eligible actor.
- Entering Review logs a `review_requested` event (creator, attempt authors, assigned reviewer,
  eligible reviewers). With `--notify-webhook URL` / `SWARMBOARD_NOTIFY_WEBHOOK` the same payload is
  POSTed best-effort to a webhook.
- A `disputed` verification returns the card to `Ready`, records the evidence, and posts a
  `DISPUTED: <evidence>` comment on the card as the rework note.

- The verifier must be a **different actor** from the card creator and from every actor who ran an
  attempt on the card; the API rejects self-verification (`403 self_verification`).
- Only cards in `Review` can be verified (`409 not_in_review` otherwise).
- `verified` → `Done`, stores verifier/time/evidence, auto-promotes dependent `Backlog` cards to
  `Ready`. `disputed` → `Ready` with the evidence recorded for rework.
- Humans can override status directly (e.g. force Done); this is recorded in the event log with
  `override: true`. Agents cannot PATCH a card to Done, cannot edit cards in Review, and cannot edit
  terminal cards (`Done`/`Cancelled`); metadata edits by anyone are logged as `card_edited` events
  with old/new values (description hashed) for audit.
- Reviewer assignment/notification is implemented in the base (see above); `verification-ux`
  hardens the review queue UI/stats/assignment workflow. The threat model remains a trusted swarm:
  any eligible non-author actor may verify an unassigned Review card; assigned cards require the
  assigned reviewer (or a human override).
- There are no separate verification-child cards: review the card itself, inspect the repo/artifacts
  and run the checks yourself; do not trust the summary.

## 5. Invocation models

- **Seed phase (now):** run `swarmboard worker --exec <harness command>` or an external harness with
  the `swarmboard client` CLI. A good charter prompt: *"You are a swarmboard worker. Read
  `brief.md`/`context.json` (or run `client claim-next`), follow this protocol, record attempts/
  events/artifacts/transcript, finish; do not verify your own work."*
- **Self-hosting phase (seed tasks):** `runner-loop` owns the production harness-integration
  decision (thin adapter around DeepSeek Harness `dsh`/OpenCode vs direct dsfront runner with
  explicit justification) and stores harness session ids/transcript refs on attempts;
  `dispatcher-scheduler` launches attempts under the concurrency budget; `human-priority-gateway`
  protects human requests. All use the same API/client/claim protocol.

## 5b. Search

`client search <query>` supports quoted phrases and multi-term queries (AND first, OR fallback),
filters (`--kind/--board/--status/--label/--card`), and pagination (`--limit/--offset`). The FTS index
is derived and rebuildable: `swarmboard reindex --db ...` (admin on host) or `POST /api/reindex`
(human actor).

## 6. Guardrails

- Do not weaken budgets, verification, logging, security, or retention rules without explicit
  human sign-off recorded on the card.
- Leave runnable code/docs + verification evidence + a short "next gaps/successors" comment so the
  planner can replenish the queue.
- Keep secrets out of cards, comments, events, artifacts, transcripts, and logs.
