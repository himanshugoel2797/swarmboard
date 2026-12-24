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
python -m swarmboard demo                                  # mock worker -> Review -> independent verify -> Done
python -m swarmboard init --db data/swarmboard.db --demo   # fresh local DB (demo card)
python -m swarmboard serve --db data/swarmboard.db --auth none --port 8765
python -m swarmboard bootstrap --db data/swarmboard.db --seed seeds/seed_tasks.json  # optional self-build queue
```

Worker flow (see `docs/AGENT_PROTOCOL.md`): in the default `--auth none` mode configure
`SWARMBOARD_URL` and `SWARMBOARD_ACTOR`; in `--auth token` mode configure `SWARMBOARD_TOKEN` or
`SWARMBOARD_TOKEN_FILE`. Use the reference worker or client CLI:

```sh
python -m swarmboard worker --exec mock      # or --exec "<harness command>"
python -m swarmboard client claim-next       # claims a ready card + prints the task brief/protocol
python -m swarmboard client attempt finish <attempt> --status succeeded --summary "..."
python -m swarmboard client verify <card> --result verified --evidence "..."   # different actor; Done requires this
```

Fresh install/upgrade: `sudo ./deploy/install.sh` (safe local default: 127.0.0.1:8765, auth none,
demo card; LAN/fleet flags in `deploy/fleet/README.md`). Docker: `docker compose up --build`.
Backup/restore: `python -m swarmboard backup|restore` (DB + artifact storage).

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
