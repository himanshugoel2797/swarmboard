# Permissions, auth, threat model, protected paths

## Actors and auth

- Every actor is a row in `actors`: `kind` ∈ `human`, `agent`, `runner`; unique `handle`; bearer token stored as `sha256` hash (`token_hash`), token returned once at creation/rotation.
- `auth_mode: token` (default): every `/api/*` call requires `Authorization: Bearer <token>`. `/healthz`, `/api/meta`, and static UI are public.
- `auth_mode: none`: local-only attribution via `X-Swarmboard-Actor` header or `default_actor` (`operator`); server refuses to bind non-loopback with `none` (CLI guard + install script guard).
- Proxy classification uses the same actor tokens via `token_classifier` (DB lookup): `human` → human preemption; `agent`/`runner` → swarm. Bare priority headers are not trusted (`allow_priority_header=false`).
- Humans: create projects/boards, edit project config, create epics, create/approve/promote cards, override status with reason, manage actors/tokens, reindex, load demo data. Agents/runner cannot create projects/boards/epics/actors, cannot create non-Backlog cards, cannot approve/promote, cannot override, cannot PATCH status, cannot verify their own work.
- Token rotation invalidates the old token immediately; disabling keeps the actor row for audit.

## Enforced ownership rules

- Claim tokens are random per claim, stored hashed, returned once; active lease + owner check gates finish/release/heartbeat/artifact/transcript/event writes. Lease expiry frees the card for the next eligible claimer; the previous actor can no longer write to the attempt (`claim_lost`/`forbidden`).
- Fresh builder: not creator, no prior attempts/reviews on card. Fresh reviewer: not creator, not builder, no prior attempt on card, no prior verification on card. Needs Improvement: only `builder_actor_id` can claim improvement.
- Only the review claim holder (holding a review attempt) can finish review with `verified` or `needs_improvement`; evidence is required and stored in append-only `verifications`.
- Terminal cards (`Done`, `Cancelled`, `Promoted`) are immutable to non-humans; humans can override only with an audited reason.
- Acceptance criteria / verification instructions / parent are human-maintainer-only fields.

## Protected paths

Project `protected_paths` plus base defaults: acceptance/verification tests, auth/security code, budgets/guardrails, CI/config, schema migrations. The tool layer refuses writes/edits/patches touching protected paths (git apply/diff checked; shell commands checked) and the reviewer verifies protected paths were not modified without maintainer approval.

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

`sandbox.sandbox_info()` reports the active mode: `bubblewrap` (`strong_isolation=true`, `network_isolated=true` unless `network=host`) vs `fallback` (`strong_isolation=false`, `network_isolated=false`). The fallback is an unprivileged workspace + env scrub + rlimits, not a security boundary; deployments needing strong isolation should install bubblewrap/rootless container support. No host-level pip/apt installs by agents (workspace-local only).

## Human proxy logging

Human harness requests through the proxy record metadata/usage only (counts, tokens, cost, TTFT, status); prompt/response content is not logged by default (`human_requests_log_content=false`). Internal swarm attempts record full canonical transcripts in the board ledger (redacted).
