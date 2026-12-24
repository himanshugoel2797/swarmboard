# AGENTS.md — swarmboard

This repo is the substrate for a self-building agent swarm. Work is driven by the seeded task
queue on the board (`seeds/seed_tasks.json`), not by ad-hoc chat requests.

## Ground rules

- Read `README.md` and `docs/SPEC.md` before changing anything.
- The task ledger (SQLite + REST API) is the system of record. Chat/session memory is not.
- Keep the substrate stdlib-only Python 3.10+ (no pip dependencies) unless a task explicitly
  adds an optional adapter behind a flag.
- Never commit tokens, secrets, database files (`data/`), or artifact storage.
- Do not weaken guardrails (budgets, verification, logging, security, retention) without
  explicit human sign-off in the task record.
- Every implementation card needs independent verification by a different actor/attempt
  (VERIFIED/DISPUTED with evidence); authors must not verify their own work.
- When you finish a card, leave: runnable code + docs, verification result, and a short
  "next gaps/successors" comment for the planner.

## Local workflow

```sh
python -m unittest discover -s tests -v
python -m swarmboard bootstrap --db data/swarmboard.db --seed seeds/seed_tasks.json
python -m swarmboard serve --db data/swarmboard.db --port 8765
```

Worker flow (see `docs/AGENT_PROTOCOL.md`): configure `SWARMBOARD_URL` and
`SWARMBOARD_TOKEN_FILE` (or `SWARMBOARD_TOKEN`), then use the client CLI:

```sh
python -m swarmboard client ready
python -m swarmboard client claim-next      # claims a ready card + prints the task brief/protocol
python -m swarmboard client brief <card>
python -m swarmboard client attempt start <card> --runner <name> --model <model>
python -m swarmboard client attempt finish <attempt> --status succeeded --summary "..."
```

Fresh install/upgrade on a Debian/Ubuntu host or LXC: `sudo ./deploy/install.sh` (service +
monitor + backup + seed + admin token file).

Use a temporary `--db` path for experiments. `data/` is gitignored.

## Code conventions

- `swarmboard/service.py` holds domain logic and raises `ApiError(status, code, message, extra)`.
- `swarmboard/api.py` is a thin routing/auth/serialization layer over `service`.
- `swarmboard/db.py` owns the schema and connection/transaction helpers (`db.transaction` for
  `BEGIN IMMEDIATE` critical sections like claims).
- Tests use `unittest` + a real server on port 0 with a temp DB/storage (`tests/test_api.py`).
- Keep API responses JSON-serializable, structured errors (`{"error": {"code", "message"}}`),
  and never expose token hashes.
- UI is vanilla HTML/CSS/JS in `swarmboard/static/` (no build step).

## Git

- Identity is configured via the repo's remote (`github.com` remotes → Himanshu Goel
  <himanshu@hgoel.dev>).
- Commit in small, coherent steps with clear messages. Do not force-push `main`.
