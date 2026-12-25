# swarmboard v7 — design

## Hierarchy

```
Ideas (seed pool: scope=project for new/existing projects; scope=task for a task inside a project)
  ├── promote project idea ──► Project + default board + plan card (kind=plan)
  └── promote task idea    ──► linked task card (promoted_from edge)

Project (repo, base branch, setup/test/lint, protected paths, merge target, default model/tools)
  └── Board (flat; columns + WIP limits; one or more per project)
        └── Card (kind: task | bug | epic | plan)
              ├── epic (container, non-claimable) ──► leaf tasks/bugs (claimable)
              ├── plan (claimable only by planner agents; planning work card)
              └── edges to other cards/comments/attempts/artifacts/verifications/actors
```

- **No nested boards.** Projects hold flat boards; cards have at most 2 levels (epic → leaf). Deeper breakdown = split into sibling leaves or add an explicit integration leaf.
- Parent epics derive status from children (`Needs Improvement`/`Blocked` propagate; any `In Progress`; any `Pending Review`; all Done/Cancelled/Promoted → `Done`) and expose progress `done/total`. WIP limits count non-epic cards.
- **Ideas are seeds, not cards** (`ideas` table): `scope='project'` with `project_id NULL` = seed for a new project ("let's build a tetris game"); `scope='project'` with `project_id` = project-level idea; `scope='task'` with `project_id` (+ optional board/epic) = task seed ("add red squares to tetris"). Anyone (agents/humans) can capture/comment/dismiss; threaded `idea_comments`; graph edges (`authored_by`, `about`, `promoted_from`/`promoted_to`). **Promotion** (humans or planner agents): project idea → new project + default board + plan card (`request_plan`, default true) linked via `promoted_from`; task idea → new linked Pending task card (acceptance criteria + verification instructions required). Idea marked `Promoted` with `promoted_type`/`promoted_id`; history/comments stay.
- **Planning a project** (`kind=plan` cards): `POST /api/projects/{id}/plan` (human/planner, or UI "Plan project") ensures a board and creates a Pending `plan` card with plan acceptance criteria/verification instructions (idempotent while an active plan card exists). Only planner agents (actor `role='planner'`, worker `role: planner`) can claim plan cards. The planner inspects project description/repo workspace/existing cards and uses planner tools (`board_create_epic`, `board_create_task`, `board_link_cards`, `finish_task`) to create optional epics + leaf tasks with acceptance criteria, verification instructions, priorities and dependencies; tasks are created `Pending` (planner may also approve Backlog→Pending). Planner work is a normal attempt with canonical transcript/artifacts; success → `Pending Review`; a **fresh reviewer** verifies the plan (tasks exist, actionable, criteria/verification present, matches description, no code/protected-path changes) → `Done` or `Needs Improvement` (planner resumes). Builders then claim the planned tasks.
- Projects are admin/operator-managed (human actors only); agents read project info via card detail (`GET /api/cards/{id}` includes `project`).

## Interaction graph

Edges (`src_type:src_id -> dst_type:dst_id`, kind): `contains`, `parent_of`, `child_of`, `needs`, `blocked_by`, `blocks`, `related`, `duplicate_of`, `supersedes`, `derived_from`, `promoted_from`, `promoted_to`, `authored_by`, `about`, `discusses`, `replies_to`, `attempt_of`, `produces`, `verification_of`, `verified_by`, `worked_by`, `reviewed_by`, `built_by`, `needs_improvement_from`, `resumed_from`, `compacted_from`, `references`, `mentions`.

Discussion is threaded comments on cards (`reply_to`), plus edges to the card and author. Graph neighborhood API (`GET /api/graph/neighborhood`) and UI explorer cover lineage, dependencies, attempts, artifacts, verifications.

## Enforced lifecycle (server state machine)

Statuses: `Backlog`, `Pending`, `In Progress`, `Pending Review`, `Needs Improvement`, `Done`, `Blocked`, `Cancelled`, `Promoted`.

| From | Action (who) | To | Rules |
|---|---|---|---|
| — | create (human) | Backlog/Pending | Pending requires acceptance_criteria + verification_instructions; epics/ideas/questions never Pending |
| — | create (agent/runner) | Backlog | proposals only (idea/question/task/bug) |
| Backlog | approve (human) | Pending | task/bug only; criteria+verification required; dependencies Done; WIP check |
| Pending | claim (fresh builder) | In Progress | fresh = not creator, no prior attempts/reviews on card; work attempt started; lease + claim token |
| In Progress | finish succeeded (owner) | Pending Review | attempt succeeded logged; transcript/artifacts/diff uploaded by worker |
| In Progress | finish failed/cancelled/preempted (owner) | Pending | attempt logged with summary/error; retry; next claim must be fresh |
| In Progress | block (owner/human) | Blocked | reason; human unblock → Pending (or Backlog if criteria missing) |
| Pending Review | claim-review (fresh reviewer) | Pending Review | not creator/builder/any attempt author; no prior review by same actor; review lease + review attempt; UI shows in-review badge |
| Pending Review | review verified (review claim holder) | Done | evidence required; append-only verification record; terminal |
| Pending Review | review needs_improvement (review claim holder) | Needs Improvement | evidence/findings required; verification record appended; builder assigned |
| Needs Improvement | claim-improvement (original builder only) | In Progress | improvement attempt linked (`resumed_from` prior work attempt), same session/workspace/checkpoint |
| Needs Improvement | builder unavailable | Needs Improvement/Blocked | operator/maintainer-approved reassignment (audited) via human override/actor changes |
| Done/Cancelled/Promoted | — | — | terminal; non-human edits rejected; human override requires reason and is audited |
| any | cancel (owner/human) | Cancelled | reason logged |
| any | override (human) | any | reason required; audited event |

Agents cannot PATCH `status`, `acceptance_criteria`, `verification_instructions`, or `parent_card_id`; they may only edit cards they actively hold `In Progress` (title/description/result_summary/priority/labels).

## Autonomy policy & provenance

- **Project policy** (human-managed via `PATCH /api/projects/{id}` or Admin → Edit policy; audited as `project_policy_updated`): `autonomy` ∈ `supervised | semi_auto | auto` (default `semi_auto`), `plan_requires_approval`, `merge_requires_approval`, `max_work_attempts` (quarantine threshold, default 5), `token_budget` (0 = unlimited; claims fail `budget_exhausted` and attention shows `project_budget_exhausted`), `notify` (`none|ntfy`). `supervised` = plan tasks created Backlog for human approval + merges need approval; `semi_auto` = planner tasks Pending directly, merges need approval; `auto` = planner tasks Pending, merges may auto-integrate under policy (integration pipeline is the next slice). `plan_requires_approval` forces planner-created tasks to Backlog via the planner tools.
- **Integration/merge pipeline** (`integrations` table, `service.integrate_card`/`reject_integration`): on review `verified` → Done, an integration record is created from the latest succeeded builder attempt's `workspace-files.tar.gz` snapshot. The agent records the workspace base commit (`workspace_base` event); integration diffs the snapshot against that base to isolate builder changes, detects conflicts when target files changed since the base (`conflict` + attention, nothing overwritten), handles deletions (empty snapshots uploaded), serializes git operations per repo with a lock, and runs on git blobs (not working-tree bytes) for cross-platform line-ending safety. In `auto` policy (`merge_requires_approval=false`) it immediately: checks changed files against protected paths (violations → `protected_path_violation`, no commit), applies the snapshot in the project repo (`repo_path`, must be a clean git repo), commits on branch `swarm/card-<id>-attempt-<attempt>` with the actor as author, and merges `--no-ff` into `merge_target` (conflicts → `conflict` + attention, never forced); records commit sha/branch/files/diff hash and `integrated_as` edge + `integration_completed` event. With `merge_requires_approval=true` (supervised/semi_auto) the branch/commit waits as `pending` in the attention inbox / card drawer "Integrate"/"Reject integration" actions; humans/planners call `POST /api/cards/{id}/integrate` or `POST /api/cards/{id}/reject-integration`. Nothing is pushed to remotes.
- **Provenance chain**: idea → (`promoted_from`) project/task; plan card → (`planned_by`) every epic/task it created; attempts (`resumed_from` parent, workspace artifacts/diff, transcripts, tokens/cost/model/session); fresh review → append-only verification (trusted test/lint output injected); overrides audited with reason (`verification_result='override'` when Done); integration records (`integrated_as`) when the merge pipeline lands. Project/card detail expose `origin_idea`, `planned_by`, attempts/cost, workspace diff artifacts, verification; UI Overview has a Provenance section.
- Proxy usage rows attribute actor id/handle + class/model/tokens/cost (metadata only).

## Controls, failure handling, observability

- Projects can be paused/resumed by humans/planners (`paused` flag); workers skip paused projects and claims return `project_paused`. Card cancellation/override makes in-flight agent loops stop at the next step (ownership check before each model call) and mark the attempt cancelled.
- Lease expiry: `service.reap_expired_claims` runs periodically (dispatcher reaper thread) and on claim; expired In Progress work leases release the card to Pending and mark running attempts `lease_expired`; expired review leases clear review ownership. Agents run a background heartbeat thread per attempt.
- Repeated work failures quarantine the card to `Blocked` (`quarantined` event) at the project's `max_work_attempts` threshold (default 5); `GET /api/attention` lists blocked/quarantined cards, Needs Improvement, stalled Pending Review, pending plan requests, paused projects.
- **Retry backoff**: between failures, non-plan work/improvement attempts return to `Pending` with `cards.next_attempt_at = now + min(retry_backoff_max_seconds, retry_backoff_seconds * 2^(failed_attempts-1))` (project policy `retry_backoff_seconds` default 30, `retry_backoff_max_seconds` default 600; set both to 0 to disable). While in backoff the card is not claimable (`is_claimable=false`, `retry_pending=true`, `retry_after_seconds`), is excluded from the ready queue, and explicit claims return `429 retry_backoff` with `next_attempt_at`/`retry_after_seconds`; a `retry_scheduled` event records each delay. Success, human override, unblock, approve and release clear `next_attempt_at`; quarantine takes precedence over backoff (no backoff on the final quarantined failure). Plan cards stay immediately retryable by planner identity.
- Reviewers get project `test_command`/`lint_command` run automatically in their materialized workspace (trusted checks injected into the prompt); builder workspace files are captured as `workspace-files.tar.gz` and `workspace.diff` artifacts and materialized into reviewer/improvement workspaces.
- Proxy requests persist metadata/usage only to `proxy_usage` (no content); `/api/proxy/usage` + `/api/stats` + UI show totals. Workers register status (`/api/workers`) and are supervised (errors are caught, backoff, thread restart inside loop).

## Notifications & attention acknowledgements (`notify.py`)

- **Config** (`notifications` section; defaults safe/off): `enabled` (default `false`), `ntfy_url` (e.g. `https://ntfy.tenshipp.dev` or LAN `http://10.43.0.121:8080`), `topic` (default `ai_agent`), `min_interval_seconds` (default 300), `max_per_hour` (default 10), `interval_seconds` (dispatcher loop, default 60), optional `timeout_seconds`/`host`. When `enabled=false` or `ntfy_url` is empty nothing is sent or recorded.
- **Eligibility** (`notify.compute_attention_digest(conn)`): only high-severity attention items (`blocked_card` including quarantined/blocked, `project_budget_exhausted`, `integration_problem` for conflict/protected_path_violation/failed) in projects with `notify='ntfy'`, excluding acknowledged items. Medium/low items (Needs Improvement, stalled review, pending plan, paused project, integration pending) never notify.
- **Delivery** (`notify.send_pending_notifications(conn, cfg)`): HTTP POST via urllib to `<ntfy_url>/<topic>` with `X-Title: "<host>: <short>"`, `Priority: high`, `Tags: warning`. Title/body contain only attention metadata (kind, card/project title, detail) scrubbed/truncated - never secrets/tokens/prompts/transcripts. Table `notifications` (`id, key UNIQUE, project_id, card_id, kind, title, body, sent_at, status, error, created_at`) dedupes per attention key (sent rows are never re-sent) and rate-limits globally (minimum interval between attempts, max sent per rolling hour). Delivery failures are recorded (`status='failed'`, error) and never raise; retries happen after the min interval.
- **Surfaces**: dispatcher notification loop thread (every `interval_seconds`, enabled+configured only); CLI `python -m swarmboard notify [--dry-run]` (direct DB); `GET /api/notifications` (list rows); `POST /api/notifications/test` (human-only test message using configured ntfy URL/topic).
- **Attention acks**: every attention item carries a stable `key` (`<type>:card:<id>`, `<type>:project:<id>`, `<type>:integration:<id>[:<status>]`), `acked` bool and `ack` metadata when acknowledged. `service.ack_attention(conn, actor, key, note)` (human/planner only, audited `attention_acked`) upserts `attention_acks(key, acked_by, acked_at, note)`. `GET /api/attention` includes acked items flagged `acked` (plus `unacked_count`); `include_acked=0` hides them; acknowledged items are excluded from notification digests. `POST /api/attention/ack {key, note}` is the API. UI attention panel shows an Acknowledge button (human/planner) and dims acknowledged items.

## Attempts, verifications, artifacts

- `attempts`: `kind` ∈ `work`, `improvement`, `review`; status `running` → `succeeded|failed|cancelled|preempted` (work/improvement) or `verified|needs_improvement` (review); actor, session_id, parent_attempt_id (resume), model, runner, tokens, cost, steps, summary, error, transcript artifact ref, workspace ref.
- `verifications`: append-only (card, reviewer, review_attempt, result, evidence, timestamp).
- `artifacts`: files under storage (`artifacts/<card>/<sha16>_<name>`), kinds include `file`, `log`, `transcript`, `screenshot`, `diff`; download via `/api/artifacts/{id}/download`.
- `events`: audit trail for every state change, claim, heartbeat, release, attempt finish, artifact, transcript, comment, link, override.

## Compaction (`compaction.py`)

- `CompactionConfig` + `should_compact`: compares estimated context tokens against model `context_length` minus `max_output_tokens`/tool reserves; default threshold ratio 0.5 (config `agents.compaction.threshold_ratio`), `keep_recent_turns` 4. The agent loop also subtracts the live tool-schema token estimate from the context budget and, when `agents.compaction.summarize_with_model` is true, uses a proxy model summary call (counted in proxy usage) with deterministic fallback on failure.
- `compact_entries`: preserves system prompt, task brief/first user message, acceptance/verification/security instructions, review findings, and recent turns; summarizes older turns (model summary call through proxy, counted; deterministic fallback); truncates huge tool outputs with artifact refs; never orphans `tool_call`/`tool_result` pairs; emits a `compaction` entry with tokens before/after, model, fallback flag.
- Raw full transcript stays immutable; the compacted state/checkpoint is saved per (card, builder identity) for `Needs Improvement` resume. `context_messages` rebuilds the next request from compacted state.
- Optional explicit `/compact` tool in the agent loop.

## Workspaces, sandbox, protected paths

- Each attempt runs in a fresh workspace under `storage.workspace_root` (for project repo: worktree/branch per attempt).
- `sandbox.py`: bubblewrap strong isolation when available (ro-bind `/`, rw workspace, unshare net unless allowlisted, cap-drop ALL, env allowlist, rlimits); otherwise explicit unprivileged-workspace fallback (`mode="unprivileged"`, `strong_isolation=false`, `network_isolated=false`, notes FALLBACK) surfaced in tool status.
- Protected paths: base defaults (`.github/workflows/`, `.forgejo/workflows/`) + project `protected_paths` (trusted acceptance/verification tests, auth/security, budgets/guardrails, migrations — configured per project by humans). Enforced in `ToolRegistry`: `write_file`/`edit_file` to protected paths are rejected (`protected_path`); `run_shell` snapshots protected files before the command and reverts any create/modify/delete after (`protected_path_violation`). Protected-path changes go through the human/maintainer merge gate.
- Browser tool egress allowlist includes the local UI URL; external hosts must be allowlisted.

## Self-hosting loop (capability, not seed data)

The base ships empty (or `--demo-data` labelled samples). Users create projects, boards and tasks; agents claim Pending tasks, build in workspaces, upload transcripts/artifacts, and fresh reviewers independently verify (trusted tests from base/main in a fresh worktree + diff/transcript inspection) before `Done`. Merging is a human/maintainer gate; no auto-merge/push/deploy.

## Planner intake, idea splitting and guardrails (Slice A completion)

- **Idea splitting**: `service.split_idea` / `POST /api/ideas/{id}/split` / client `split_idea` / planner tool `board_split_idea` turn one Open project-scoped idea into N leaf tasks in a single validated operation. Every task requires a title, `acceptance_criteria` and `verification_instructions`; all specs are validated before any card is created. Existing same-title tasks on the board are reused (dedupe) instead of duplicated. The idea becomes `Promoted` with `promoted_type='tasks'` and `promoted_id` = first task; each task gets `promoted_from` (task -> idea) and the idea gets `promoted_to` (idea -> task); tasks created under a plan card also get `planned_by` (task -> plan card). `idea_split` / `idea_promoted` events record the rationale, task ids and created/reused counts. Under supervised policy (`plan_requires_approval=true`) planner-created split tasks are created `Backlog` for human approval. `GET /api/ideas/{id}` exposes `promoted_tasks` (all derived non-plan cards) and `plan_cards` (plans derived from the idea).
- **Idea planning cards**: `service.create_idea_plan_request` / `POST /api/ideas/{id}/plan` creates a `kind=plan` card on the idea's project board titled "Plan idea: <title>" linked `derived_from` the idea and `plan_for` the project (idempotent while an active plan card for the idea exists; rejected for paused projects). The plan card goes through the normal planner claim -> transcript -> fresh review lifecycle.
- **Planner autonomous intake** (`agents.planner_auto_intake`, default true): when a planner worker has no plan card to claim, `AgentRuntime._triage_ideas` scans the Ideas inbox: the oldest/priority Open new-project idea (`scope=project`, `project_id NULL`) is promoted via `promote_idea(target='project', request_plan=True)` (creating project + default board + plan card under planner guardrails), or an Open project-scoped idea with no active/existing plan card gets an idea plan card. The planner then immediately claims that plan card and plans it with the normal tool loop. Paused projects and projects over `token_budget` are skipped; ideas already attached to a plan card are not re-triaged (no loop).
- **Planner tools**: `board_list_ideas`, `board_get_idea`, `board_comment_idea`, `board_promote_idea` (idea -> project/board/plan card or idea -> linked task), `board_split_idea` (idea -> multiple linked tasks), `board_create_project` (project + board + optional plan card), plus the existing `board_create_epic` / `board_create_task` / `board_link_cards` / `board_comment` / read tools. Planners are now offered `finish_task` in the tool schema (their summary is the plan rationale, stored as the plan card `result_summary`). Planner prompts include the source idea (for idea plan cards) and the project's Open ideas.
- **Guardrails for planner-created projects** (`create_project` for non-human actors): autonomy must be `semi_auto` (no escalation to `auto`/`supervised`), `merge_requires_approval` cannot be false, `token_budget` must be 0, `max_work_attempts` must be 5, `repo_url` must be empty, `repo_path` must be inside `agents.safe_repo_roots` (+ the storage workspace root) - otherwise `forbidden_policy` / `forbidden_repo_url` / `unsafe_repo_path`; `protected_paths` are additive; `project_created` event records actor + `by_planner`. Humans keep full control via `PATCH /api/projects/{id}` (policy edits remain human-only).
- **Plan size limit**: `agents.max_plan_size` (default 50) caps how many distinct cards one plan card may create (`planned_by` edges) and the maximum tasks per split; further creates fail with `plan_limit_exceeded` (duplicates still return the existing card without consuming a slot). Tool errors surface the API error code to the model.
- **Provenance UI**: idea modal shows derived tasks and plan cards; ideas view offers "Split into tasks" and "Plan with planner" actions for humans/planners. Card detail `edges` expose `derived_from`/`promoted_from`/`planned_by` (card drawer provenance timeline / integration UI is owned by the UI slice).
- **Config**: `agents.max_plan_size`, `agents.safe_repo_roots`, `agents.planner_auto_intake`; the HTTP server receives `agents_cfg` + `workspace_root` so API-created projects/ideas/splits enforce the same guardrails as worker tools. Migration: `ideas.promoted_type` CHECK now allows `'tasks'` (in-place table rebuild preserving rows).
