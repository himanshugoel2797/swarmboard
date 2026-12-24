# Agent protocol

How a worker (human, external agent harness, or later the swarm runner) executes a card on
swarmboard. The card ledger is the system of record; a worker session is disposable.

## 1. Credentials & configuration

Each actor has its own bearer token (created/rotated by an admin; stored hashed on the server).
Workers configure the client via environment variables:

```sh
export SWARMBOARD_URL=http://swarmboard.internal
export SWARMBOARD_TOKEN_FILE=/path/to/worker-1.token   # or SWARMBOARD_TOKEN=...
```

- Never share actor tokens between agents; identity is used for lease ownership, attempt
  attribution, audit, and the no-self-verification rule.
- `swarmboard client` stores claim tokens in `~/.config/swarmboard/claims.json` (mode 0600).
- Do not paste tokens into cards, comments, events, artifacts, or transcripts.

## 2. Claiming work

```sh
python -m swarmboard client ready                 # inspect the ready queue
python -m swarmboard client claim-next            # atomically claim the top ready card + print brief
# or: python -m swarmboard client claim <card_id>
```

`claim-next` only selects cards that are `Ready` (or expired `In Progress` leases) and whose
`needs`/`blocked_by` dependencies are all `Done`. The claim response includes a claim token and
lease expiry; the client stores it locally. If another actor holds an active lease the API
returns 409 — do not work on a card you do not own.

Leases default to 1800s. Long-running work must extend the lease with
`swarmboard client heartbeat <card_id> --lease 1800` (or task 8 auto-heartbeat); expired leases
can be reclaimed by another worker.

## 3. Executing a card

1. Read the brief: `python -m swarmboard client brief <card_id>` (description, acceptance
   criteria, links, comments, prior attempts/artifacts).
2. Start an attempt on the claimed card:
   `python -m swarmboard client attempt start <card_id> --runner <name> --model <model>`
3. Do the work in your own workspace/repo checkout. Record progress on the card:
   - `client comment <card_id> "..."` for human-visible updates/blockers.
   - `client attempt event <attempt_id> model_call --payload '{"prompt_tokens":...,"completion_tokens":...,"cost_usd":...}'`
     and `tool_call` events (`{"tool":...,"args":...,"ok":...}`) so the ledger has structured logs.
   - `client attempt artifact <attempt_id> <file>` for deliverables (sha256 computed server-side).
   - `client attempt transcript <attempt_id> transcript.jsonl` for the full raw transcript.
4. Finish the attempt:
   ```sh
   python -m swarmboard client attempt finish <attempt_id> --status succeeded --summary "..."
   ```
   - `status` is `succeeded|failed|cancelled|preempted`.
   - `succeeded` (default) moves the card to **Review**.
   - Add `--outcome done` only when acceptance criteria are met (moves to **Done** and
     auto-promotes dependent `Backlog` cards to **Ready**).
   - Use `--outcome blocked` (with a comment explaining the blocker) if stuck; `failed` returns
     the card to `Ready` for retry.

## 4. Verification (independent review)

Every implementation card has a nested verification child (`Verify: ...`) linked by
`needs` + `review_of`. When the implementation card is Done, the child auto-promotes to Ready.

- A different actor must claim/execute the verification child. **Never verify your own work.**
- Inspect the artifacts/code/tests yourself; run the relevant commands; do not trust the summary.
- Comment on the verification card starting with `VERIFIED` or `DISPUTED`, including evidence
  (commands + output excerpts, artifact links/checksums).
- Finish with `--outcome done` for VERIFIED or `--outcome blocked` for DISPUTED (plus follow-up
  notes/cards for what must be fixed).

## 5. Invocation models

- **Seed phase (now):** an external harness (OpenCode/Claude Code/Codex/custom script) runs on a
  worker machine with `SWARMBOARD_URL` + token, runs `client claim-next`, and follows this
  protocol. A good charter prompt is: *"You are a swarmboard worker. Run `python -m swarmboard
  client claim-next`, follow the printed brief and worker protocol, log your work on the card, and
  finish the attempt. Do not verify your own work."*
- **Self-hosting phase (seed tasks 9–10, 13):** `swarmboard/runner` calls the dsfront
  OpenAI/Anthropic endpoint directly with a typed tool set (board API, storage, sandbox shell,
  files), logs events/transcript, and finishes the attempt; the dispatcher launches runner
  attempts for Ready cards under the concurrency budget and human-priority policy. Both use the
  same API and protocol described here.

## 6. Guardrails

- Do not weaken budgets, verification, logging, security, or retention rules without explicit
  human sign-off recorded on the card.
- Leave runnable code/docs + verification + a short "next gaps/successors" comment so the
  planner can replenish the queue.
- Keep secrets out of cards, comments, events, artifacts, transcripts, and logs.
