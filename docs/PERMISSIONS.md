# Permissions, auth, threat model, protected paths

## Actors and auth

- Every actor is a row in `actors`: `kind` ∈ `human`, `agent`, `runner`; unique `handle`; bearer token stored as `sha256` hash (`token_hash`), token returned once at creation/rotation.
- `auth_mode: token` (default): every `/api/*` call requires `Authorization: Bearer <token>`. `/healthz`, `/api/meta`, and static UI are public.
- `auth_mode: none`: local-only attribution via `X-Swarmboard-Actor` header or `default_actor` (`operator`); server refuses to bind non-loopback with `none` (CLI guard + install script guard).
- Proxy classification uses the same actor tokens via `token_classifier` (DB lookup): `human` → human preemption; `agent`/`runner` → swarm. Bare priority headers are not trusted (`allow_priority_header=false`).
- Humans: create projects/boards, edit project config, create epics, create/approve/promote cards, override status with reason, manage actors/tokens, reindex, load demo data. Agents/runner cannot create projects/boards/epics/actors, cannot create non-Backlog cards, cannot approve/promote, cannot override, cannot PATCH status, cannot verify their own work.
- **Planner role** (`actors.role='planner'`, agent actors only; worker config `role: planner`): may create projects/boards/epics/plan cards, create tasks directly `Pending` (requires acceptance criteria + verification instructions), approve Backlog→Pending, and promote ideas (task idea → linked task; project idea → project + board + plan card). Planner workers claim only `kind=plan` cards (fresh, or Needs Improvement resume of their own plan); they never claim normal tasks/reviews, cannot edit project config, cannot override, and cannot verify their own plan (fresh reviewer rule applies). Plan cards cannot be claimed by builders/reviewers. Everything planner does is attributed to its actor and audited.
- **Ideas**: any actor (human/agent/runner) may create/comment on ideas; editing/dismissing allowed for author, planner, or human; promotion allowed for human or planner only.
- Token rotation invalidates the old token immediately; disabling keeps the actor row for audit.

## Enforced ownership rules

- Claim tokens are random per claim, stored hashed, returned once; active lease + owner check gates finish/release/heartbeat/artifact/transcript/event writes. Lease expiry frees the card for the next eligible claimer; the previous actor can no longer write to the attempt (`claim_lost`/`forbidden`).
- Fresh builder: not creator; a card in Pending only carries failed/released attempts — fresh builders are preferred, but a builder whose prior attempts on the card all failed/released may retry (prevents deadlock with a bounded worker pool; every attempt logged). A builder with a succeeded work attempt cannot re-claim while the card is Pending. Plan cards are retryable by the planner identity after failed attempts. Fresh reviewer: not creator, not builder, no prior work/improvement attempt on card; a completed review outcome (`verified`/`needs_improvement`) or verification normally blocks re-review so a different reviewer checks the new work, and a reviewer whose review attempt failed/released without an outcome may retry. If no other eligible reviewer identity exists (bounded reviewer pool exhausted), a prior reviewer who is not the creator/builder may re-review. Needs Improvement: only `builder_actor_id` can claim improvement.
- Only the review claim holder (holding a review attempt) can finish review with `verified` or `needs_improvement`; evidence is required and stored in append-only `verifications`.
- Terminal cards (`Done`, `Cancelled`, `Promoted`) are immutable to non-humans; humans can override only with an audited reason.
- Acceptance criteria / verification instructions / parent are human-maintainer-only fields.

## Protected paths (enforced in the tool layer)

Effective protected paths = base defaults (only `.github/workflows/` and `.forgejo/workflows/`) + project `protected_paths` (set by humans when creating/updating a project). Projects should list their trusted acceptance/verification tests, auth/security code, budgets/guardrails, schema migrations, etc. in `protected_paths` — those categories are not hard-coded defaults. Enforcement in `ToolRegistry`:
- `write_file` / `edit_file` to a protected path (exact file or directory prefix) is rejected with tool error `protected_path` before any write.
- `run_shell` snapshots all protected-path files (content + permissions) before the command and compares afterwards; if the command creates/modifies/deletes anything under protected paths or changes their permissions (including via `git apply`, redirects, sed, mv, rm, chmod), the snapshot is restored and the tool returns `protected_path_violation`.
- Read-only access and `search_files` remain allowed. Maintainers/humans change protected files directly (merge gate / project config), not through agent tools.
- Reviewers are expected to check the diff does not touch protected paths; trusted acceptance tests from base/main are run in a fresh worktree.

## Threat model (summary)

| Threat | Mitigation |
|---|---|
| Agent self-verifies or marks own card Done | Server state machine: only fresh reviewer review claim holder can finish review; builder cannot claim review; verifications append-only |
| Agent edits acceptance criteria/tests to pass | Those fields + protected paths are human-maintainer-only; verifier runs trusted acceptance tests from base/main in a fresh worktree |
| Stolen/replayed claim token after lease transfer | Token hash + owner + active lease checked on every write; lease expiry/re-claim fences old actor |
| Token leakage via logs/transcripts | Tokens never logged by proxy (metadata/usage only for human requests; no headers/bodies); transcript redaction helper; tokens stored hashed |
| Prompt/tool abuse (rm, network exfil, huge output) | Sandbox: bubblewrap strong isolation when available, else unprivileged workspace fallback explicitly labelled weaker (`strong_isolation=false`, `network_isolated=false`); env allowlist; rlimits/timeouts/process-tree kill; output caps + artifact refs; browser egress allowlist |
| Human preemption abused by agents | Classification by actor token only; swarm cap `swarm_concurrency`; 429 `swarm_paused` for new swarm calls while human active |
| Accidental secret commit/push | No auto-push/auto-merge/deploy in base; maintainer merge gate; protected paths; optional secret redaction in transcripts |
| Unauthorized admin actions | Human-only routes; `auth_mode=none` refused off-loopback; token rotation/disable |
| Audit tampering | Append-only `events` and `verifications`; card `version` increments; attempt records immutable after finish |

## Sandbox honesty

`sandbox.sandbox_info()` probes bubblewrap for real: `mode="bubblewrap"` (`strong_isolation=true`, `network_isolated=true` unless `network=host`; masks the whole data dir — DB/artifact storage/tokens/sibling workspaces — and `/etc/swarmboard` with tmpfs) vs `mode="unprivileged"` (`strong_isolation=false`, `network_isolated=false`, notes `FALLBACK weaker isolation: ...` plus probe error if any). **In `auto` mode, if bubblewrap is unavailable, `run_shell` refuses to execute** (`sandbox_unavailable`, exit 126) instead of silently running with the same-user fallback; an operator can explicitly accept the weaker fallback with `sandbox.mode="unprivileged"` or `sandbox.allow_weak_fallback=true`. No host-level pip/apt installs by agents (workspace-local only).

## Human proxy logging

Human harness requests through the proxy record metadata/usage only (counts, tokens, cost, TTFT, status); prompt/response content is not logged by default (`human_requests_log_content=false`). Internal swarm attempts record full canonical transcripts in the board ledger (redacted).


## Human controls, failure handling, secrets

- **Pause/resume**: humans/planners can pause a project (`POST /api/projects/{id}/pause|resume`, UI button); paused projects are skipped by workers and claims fail with `project_paused`. In-flight attempts are not killed mid-step, but the agent loop checks card ownership before every model call and aborts/cancels its attempt if the card was cancelled/overridden/reassigned.
- **Lease expiry**: a background reaper (and claim-time check) releases In Progress cards with expired work leases back to Pending, marks the stale running attempt failed (`lease_expired`), and clears expired review leases; workers also heartbeat from a background thread during long calls.
- **Quarantine & attention**: after `MAX_WORK_ATTEMPTS` (5) failed work/improvement attempts a card moves to `Blocked` with a `quarantined` event; `GET /api/attention` and the UI Status view list blocked/quarantined cards, Needs Improvement cards, stalled reviews, pending plan requests, and paused projects.
- **Attention acks & notifications**: acknowledging an attention item (`POST /api/attention/ack`, `service.ack_attention`) is restricted to human/maintainer or planner actors and audited (`attention_acked`); agents receive 403. `GET /api/attention?include_acked=0` hides acknowledged items; the default includes them with `acked=true`. ntfy notifications are opt-in (`notifications.enabled=true` plus project `notify='ntfy'`), only for high-severity items, deduped/rate-limited, and contain only attention metadata (never secrets, tokens, prompts, transcripts, or proxy content). `POST /api/notifications/test` is human-only; `GET /api/notifications` lists delivery rows to any authenticated actor; the dispatcher loop and CLI `swarmboard notify` use the same safe payload builder. Notification HTTP failures never raise into request/worker paths.
- **Secret redaction**: the built-in agent redacts its own token and environment secret values (names containing TOKEN/SECRET/PASSWORD/API_KEY) from canonical transcripts, tool-output artifacts, and workspace diffs before upload (`meta.redacted=true`); `transcript.redact_*` helpers implement it.
- **Trusted checks**: in review mode the runtime runs the project `test_command` and `lint_command` in the reviewer's materialized workspace and injects the results into the reviewer prompt; project `repo_url` is used as a clone fallback when `repo_path` is absent.
- **Proxy usage ledger**: every proxy request writes metadata/usage only (class, model, status, tokens, cost, TTFT, duration, streamed, error — never prompt/response content) to `proxy_usage`; `GET /api/proxy/usage` and stats/UI expose totals per class.


## Autonomy policy and budgets

- Humans (and planners) can update project policy (`autonomy`, `plan_requires_approval`, `merge_requires_approval`, `max_work_attempts`, `token_budget`, `notify`) via `PATCH /api/projects/{id}`; every change emits `project_policy_updated`. Policy is read-only to builders/reviewers.
- `supervised` forces planner-created tasks to Backlog (human `approve` required); `semi_auto` lets planner tasks go Pending directly; `auto` additionally allows merge auto-integration under policy (integration pipeline pending).
- `token_budget` (0 = unlimited) counts work/review attempt tokens per project; claims are refused with `budget_exhausted` once spent >= budget and the attention inbox lists `project_budget_exhausted`. `max_work_attempts` sets the per-project quarantine threshold.

## Planner ideas/projects guardrails (Slice A completion)

- **Idea splitting**: humans and planner actors may split an Open project-scoped idea into multiple linked tasks (`POST /api/ideas/{id}/split`, `board_split_idea`); builders/reviewers cannot. Each task needs title + acceptance criteria + verification instructions; supervised projects force planner-created split tasks to Backlog; splits honor dedupe, the plan size limit and are validated before creating anything.
- **Idea planning**: humans/planners may request a plan card for an Open project-scoped idea (`POST /api/ideas/{id}/plan`); the planner worker autonomously triages Open ideas (global new-project ideas -> project + board + plan card; project ideas -> idea plan card) when `agents.planner_auto_intake` is enabled, skipping paused/over-budget projects and already-planned ideas.
- **Planner-created projects** (`POST /api/projects`, `board_create_project`, `promote_idea(target='project')` by a planner): only `semi_auto` autonomy, merge approval forced on, no token budget, default `max_work_attempts=5`, no `repo_url`, `repo_path` only under `agents.safe_repo_roots` (+ storage workspace root), protected paths additive only; every create is audited (`project_created` with `by_planner`). Changing policy afterwards remains human-only.
- **Plan size limit**: `agents.max_plan_size` (default 50) caps cards created per plan card (`planned_by`) and tasks per split; exceeding it returns `plan_limit_exceeded` / `too_many_tasks`. Planner cannot self-verify (fresh reviewer rule unchanged), cannot edit project config/budgets/protected paths, and cannot approve its own plan.
