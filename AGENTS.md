# AGENTS.md - swarmboard v7

Minimal agentic tooling base: project/board/task ledger with enforced verification lifecycle,
interaction graph, built-in OpenAI-compatible LLM proxy with human preemption, built-in agent
loop/runtime with tools/sandbox/browser/compaction, canonical transcripts, responsive UI.

## Ground rules

- Read `README.md` and `docs/DESIGN.md` before changing anything.
- The task ledger (SQLite + REST API) is the system of record. Chat/session memory is not.
- Keep the runtime stdlib-only Python 3.10+ (no pip dependencies); Playwright is optional
  (browser tool / UI tests) and must degrade cleanly when unavailable.
- Never commit tokens, secrets, database files (`data/`), or artifact storage.
- Do not weaken guardrails (lifecycle/freshness rules, budgets, verification, logging,
  security, protected paths, retention) without explicit human sign-off in the task record.
- Every task needs independent verification by a fresh reviewer (not creator, not builder,
  no prior attempt on the card) with evidence; authors must not verify their own work.
- No auto-merge/auto-push/auto-deploy; maintainer/operator merge gate.

## Local workflow

```sh
python -W ignore -m unittest discover -s tests -v
python -m swarmboard init --db data/swarmboard.db --storage data/storage \
  --operator-token-file ~/.config/swarmboard/operator.token --demo-data \
  --create-workers 1 --create-reviewers 1
python -m swarmboard serve --config swarmboard.json     # or --db/--storage flags
```

Agent/worker flow (see `docs/DESIGN.md`, `docs/TRANSCRIPTS.md`): use the built-in runtime
(`agents.workers` in config, `agent.py`) or drive the API with `swarmboard.client` / CLI:

```sh
python -m swarmboard cards --status Pending --ready
python -m swarmboard claim work <card> --session-id s1
python -m swarmboard finish <card> --status succeeded --summary "..."
python -m swarmboard claim review <card>
python -m swarmboard finish <card> --status verified --evidence "tests pass + transcript checked"
```

## Layout

- `swarmboard/db.py`, `service.py` — schema + enforced domain logic (lifecycle, claims, review, attempts, artifacts, transcripts, graph, search, stats)
- `swarmboard/api.py`, `server.py` — REST API + static UI + proxy mount
- `swarmboard/proxy.py`, `proxy_runtime.py` — built-in LLM proxy (discovery, concurrency, preemption, status)
- `swarmboard/agent.py`, `tools.py`, `browser.py`, `sandbox.py`, `compaction.py`, `dispatcher.py` — built-in agent loop/runtime/tools/sandbox/browser/compaction; planner role plans `kind=plan` cards into epics/tasks; ideas are seeds for projects/tasks (`ideas` table, `/api/ideas`)
- `swarmboard/transcript.py`, `transcripts.py` — canonical JSONL transcript schema v1 validation/view
- `swarmboard/static/` — responsive UI (vanilla JS)
- `deploy/` — installer, systemd units, Docker
- `tests/` — unittest suite (core, API, CLI/backup, proxy, sandbox, compaction, agent loop, UI)
