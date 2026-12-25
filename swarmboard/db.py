"""SQLite schema and connection helpers for swarmboard v7.

System of record: projects, flat boards, 2-level tasks/ideas, interaction graph
(edges), comments, attempts (work/improvement/review), append-only verifications,
events, artifacts, canonical transcripts, and derived FTS.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import contextmanager
from typing import Any, Iterator

SCHEMA_VERSION = 7

STATUSES = [
    "Backlog",
    "Pending",
    "In Progress",
    "Pending Review",
    "Needs Improvement",
    "Done",
    "Promoted",
    "Blocked",
    "Cancelled",
]

CARD_KINDS = ("task", "bug", "epic", "plan")

DEFAULT_COLUMNS = list(STATUSES)

CARDS_TABLE_SQL = """CREATE TABLE IF NOT EXISTS cards (
  id INTEGER PRIMARY KEY,
  board_id INTEGER NOT NULL REFERENCES boards(id) ON DELETE CASCADE,
  parent_card_id INTEGER REFERENCES cards(id),
  kind TEXT NOT NULL DEFAULT 'task' CHECK (kind IN ('task','bug','epic','plan')),
  title TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  acceptance_criteria TEXT NOT NULL DEFAULT '',
  verification_instructions TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'Backlog',
  priority INTEGER NOT NULL DEFAULT 0,
  sort_key REAL NOT NULL DEFAULT 0,
  labels TEXT NOT NULL DEFAULT '[]',
  created_by INTEGER REFERENCES actors(id),
  owner_id INTEGER REFERENCES actors(id),
  lease_expires_at REAL,
  claim_token_hash TEXT,
  claim_version INTEGER NOT NULL DEFAULT 0,
  builder_actor_id INTEGER REFERENCES actors(id),
  builder_session_id TEXT,
  review_owner_id INTEGER REFERENCES actors(id),
  review_lease_expires_at REAL,
  review_claim_token_hash TEXT,
  review_claim_version INTEGER NOT NULL DEFAULT 0,
  review_entered_at REAL,
  verified_by INTEGER REFERENCES actors(id),
  verified_at REAL,
  verification_result TEXT,
  verification_note TEXT,
  result_summary TEXT,
  next_attempt_at REAL,
  version INTEGER NOT NULL DEFAULT 1,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);"""

CARDS_INDEXES_SQL = """CREATE INDEX IF NOT EXISTS idx_cards_board_status ON cards(board_id, status);
CREATE INDEX IF NOT EXISTS idx_cards_parent ON cards(parent_card_id);"""

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS actors (
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL CHECK (kind IN ('human','agent','runner')),
  handle TEXT NOT NULL UNIQUE,
  display_name TEXT,
  token_hash TEXT,
  token_hash_version TEXT NOT NULL DEFAULT 'sha256-v1',
  created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS projects (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  slug TEXT NOT NULL UNIQUE,
  description TEXT NOT NULL DEFAULT '',
  repo_path TEXT NOT NULL DEFAULT '',
  repo_url TEXT NOT NULL DEFAULT '',
  base_branch TEXT NOT NULL DEFAULT 'main',
  setup_command TEXT NOT NULL DEFAULT '',
  test_command TEXT NOT NULL DEFAULT '',
  lint_command TEXT NOT NULL DEFAULT '',
  protected_paths TEXT NOT NULL DEFAULT '[]',
  merge_target TEXT NOT NULL DEFAULT 'main',
  default_model TEXT NOT NULL DEFAULT '',
  default_tools TEXT NOT NULL DEFAULT '[]',
  paused INTEGER NOT NULL DEFAULT 0,
  autonomy TEXT NOT NULL DEFAULT 'semi_auto',
  plan_requires_approval INTEGER NOT NULL DEFAULT 0,
  merge_requires_approval INTEGER NOT NULL DEFAULT 1,
  max_work_attempts INTEGER NOT NULL DEFAULT 5,
  token_budget INTEGER NOT NULL DEFAULT 0,
  notify TEXT NOT NULL DEFAULT 'none',
  retry_backoff_seconds REAL NOT NULL DEFAULT 30,
  retry_backoff_max_seconds REAL NOT NULL DEFAULT 600,
  created_by INTEGER REFERENCES actors(id),
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS boards (
  id INTEGER PRIMARY KEY,
  project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  name TEXT NOT NULL,
  slug TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  columns TEXT NOT NULL DEFAULT '["Backlog","Pending","In Progress","Pending Review","Needs Improvement","Done","Promoted","Blocked","Cancelled"]',
  wip_limits TEXT NOT NULL DEFAULT '{}',
  created_by INTEGER REFERENCES actors(id),
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  UNIQUE(project_id, slug)
);

{CARDS_DDL}

CREATE INDEX IF NOT EXISTS idx_cards_owner ON cards(owner_id);

CREATE TABLE IF NOT EXISTS verifications (
  id INTEGER PRIMARY KEY,
  card_id INTEGER NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
  reviewer_actor_id INTEGER REFERENCES actors(id),
  review_attempt_id INTEGER,
  result TEXT NOT NULL CHECK (result IN ('verified','needs_improvement','override')),
  evidence TEXT NOT NULL,
  created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_verifications_card ON verifications(card_id, id);

CREATE TABLE IF NOT EXISTS edges (
  id INTEGER PRIMARY KEY,
  src_type TEXT NOT NULL,
  src_id INTEGER NOT NULL,
  dst_type TEXT NOT NULL,
  dst_id INTEGER NOT NULL,
  kind TEXT NOT NULL,
  created_by INTEGER REFERENCES actors(id),
  created_at REAL NOT NULL,
  metadata TEXT NOT NULL DEFAULT '{}',
  UNIQUE(src_type, src_id, dst_type, dst_id, kind)
);

CREATE INDEX IF NOT EXISTS idx_edges_src ON edges(src_type, src_id);
CREATE INDEX IF NOT EXISTS idx_edges_dst ON edges(dst_type, dst_id);

CREATE TABLE IF NOT EXISTS comments (
  id INTEGER PRIMARY KEY,
  card_id INTEGER NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
  author_id INTEGER REFERENCES actors(id),
  reply_to INTEGER REFERENCES comments(id),
  body TEXT NOT NULL,
  created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_comments_card ON comments(card_id);

CREATE TABLE IF NOT EXISTS attempts (
  id INTEGER PRIMARY KEY,
  card_id INTEGER NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
  actor_id INTEGER REFERENCES actors(id),
  kind TEXT NOT NULL DEFAULT 'work' CHECK (kind IN ('work','improvement','review')),
  status TEXT NOT NULL DEFAULT 'running',
  runner TEXT,
  model TEXT,
  session_id TEXT,
  parent_attempt_id INTEGER REFERENCES attempts(id),
  started_at REAL NOT NULL,
  ended_at REAL,
  prompt_tokens INTEGER NOT NULL DEFAULT 0,
  completion_tokens INTEGER NOT NULL DEFAULT 0,
  cost_usd REAL NOT NULL DEFAULT 0,
  steps INTEGER,
  summary TEXT,
  error TEXT,
  transcript_artifact_id INTEGER,
  transcript_sha256 TEXT,
  transcript_schema_version INTEGER,
  workspace_ref TEXT,
  created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_attempts_card ON attempts(card_id);

CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY,
  card_id INTEGER REFERENCES cards(id) ON DELETE CASCADE,
  attempt_id INTEGER REFERENCES attempts(id) ON DELETE CASCADE,
  actor_id INTEGER REFERENCES actors(id),
  type TEXT NOT NULL,
  payload TEXT NOT NULL DEFAULT '{}',
  created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_card ON events(card_id, id);
CREATE INDEX IF NOT EXISTS idx_events_attempt ON events(attempt_id, id);

CREATE TABLE IF NOT EXISTS artifacts (
  id INTEGER PRIMARY KEY,
  card_id INTEGER REFERENCES cards(id) ON DELETE CASCADE,
  attempt_id INTEGER REFERENCES attempts(id) ON DELETE CASCADE,
  kind TEXT NOT NULL DEFAULT 'file',
  filename TEXT NOT NULL,
  content_type TEXT,
  size_bytes INTEGER NOT NULL DEFAULT 0,
  sha256 TEXT,
  storage_path TEXT NOT NULL,
  created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_artifacts_card ON artifacts(card_id);
CREATE INDEX IF NOT EXISTS idx_artifacts_attempt ON artifacts(attempt_id);

CREATE TABLE IF NOT EXISTS notifications (
  id INTEGER PRIMARY KEY,
  key TEXT NOT NULL UNIQUE,
  project_id INTEGER REFERENCES projects(id) ON DELETE SET NULL,
  card_id INTEGER REFERENCES cards(id) ON DELETE SET NULL,
  kind TEXT NOT NULL,
  title TEXT NOT NULL,
  body TEXT NOT NULL DEFAULT '',
  sent_at REAL,
  status TEXT NOT NULL DEFAULT 'pending',
  error TEXT,
  created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_notifications_sent ON notifications(sent_at);
CREATE INDEX IF NOT EXISTS idx_notifications_status ON notifications(status);

CREATE TABLE IF NOT EXISTS attention_acks (
  key TEXT PRIMARY KEY,
  acked_by INTEGER REFERENCES actors(id),
  acked_at REAL NOT NULL,
  note TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS context_checkpoints (
  card_id INTEGER NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
  actor_id INTEGER NOT NULL REFERENCES actors(id) ON DELETE CASCADE,
  session_id TEXT,
  summary TEXT NOT NULL DEFAULT '',
  entries TEXT NOT NULL DEFAULT '[]',
  transcript_artifact_id INTEGER,
  updated_at REAL NOT NULL,
  PRIMARY KEY (card_id, actor_id)
);

CREATE TABLE IF NOT EXISTS idempotency (
  key TEXT PRIMARY KEY,
  actor_id INTEGER,
  method TEXT,
  path TEXT,
  body_hash TEXT,
  response_status INTEGER,
  response_json TEXT,
  created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS ideas (
  id INTEGER PRIMARY KEY,
  scope TEXT NOT NULL DEFAULT 'task' CHECK (scope IN ('project','task')),
  project_id INTEGER REFERENCES projects(id) ON DELETE CASCADE,
  board_id INTEGER REFERENCES boards(id) ON DELETE SET NULL,
  parent_card_id INTEGER REFERENCES cards(id) ON DELETE SET NULL,
  title TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  labels TEXT NOT NULL DEFAULT '[]',
  priority INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'Open' CHECK (status IN ('Open','Promoted','Dismissed')),
  promoted_type TEXT CHECK (promoted_type IN ('project','task','tasks')),
  promoted_id INTEGER,
  created_by INTEGER REFERENCES actors(id),
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ideas_project ON ideas(project_id);
CREATE INDEX IF NOT EXISTS idx_ideas_status ON ideas(status);

CREATE TABLE IF NOT EXISTS idea_comments (
  id INTEGER PRIMARY KEY,
  idea_id INTEGER NOT NULL REFERENCES ideas(id) ON DELETE CASCADE,
  author_id INTEGER REFERENCES actors(id),
  reply_to INTEGER REFERENCES idea_comments(id),
  body TEXT NOT NULL,
  created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_idea_comments_idea ON idea_comments(idea_id);

CREATE TABLE IF NOT EXISTS integrations (
  id INTEGER PRIMARY KEY,
  card_id INTEGER NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
  attempt_id INTEGER REFERENCES attempts(id),
  project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  branch TEXT,
  commit_sha TEXT,
  target_branch TEXT,
  status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','integrated','rejected','conflict','protected_path_violation','failed')),
  policy TEXT NOT NULL DEFAULT 'human_approval',
  actor_id INTEGER REFERENCES actors(id),
  error TEXT,
  diff_sha256 TEXT,
  files_changed TEXT NOT NULL DEFAULT '[]',
  created_at REAL NOT NULL,
  integrated_at REAL,
  UNIQUE(card_id, attempt_id)
);

CREATE INDEX IF NOT EXISTS idx_integrations_card ON integrations(card_id);
CREATE INDEX IF NOT EXISTS idx_integrations_status ON integrations(status);

CREATE TABLE IF NOT EXISTS proxy_usage (
  id INTEGER PRIMARY KEY,
  ts REAL NOT NULL,
  actor_id INTEGER,
  actor_handle TEXT,
  class TEXT,
  model TEXT,
  status INTEGER,
  prompt_tokens INTEGER NOT NULL DEFAULT 0,
  completion_tokens INTEGER NOT NULL DEFAULT 0,
  cost_usd REAL NOT NULL DEFAULT 0,
  ttft_ms REAL,
  duration_ms REAL,
  streamed INTEGER NOT NULL DEFAULT 0,
  error TEXT
);

CREATE INDEX IF NOT EXISTS idx_proxy_usage_ts ON proxy_usage(ts);

CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(
  kind UNINDEXED,
  ref_id UNINDEXED,
  body,
  tokenize='unicode61'
);
"""


SCHEMA = SCHEMA.replace("{CARDS_DDL}", CARDS_TABLE_SQL + "\n\n" + CARDS_INDEXES_SQL)


def now() -> float:
    return time.time()


def connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=30, isolation_level=None, check_same_thread=False)  # parallel tool calls share the runtime connection under a tool lock
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def init_db(db_path: str) -> None:
    parent = os.path.dirname(os.path.abspath(db_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA)
        migrate(conn)
        conn.execute(
            "INSERT INTO meta (key, value) VALUES ('schema_version', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(SCHEMA_VERSION),),
        )
    finally:
        conn.close()


def migrate(conn: sqlite3.Connection) -> None:
    """Ensure schema exists and migrate older v7 databases in place (additive/idempotent)."""
    conn.executescript(SCHEMA)
    # actors.role (planner capability)
    actor_cols = [r[1] for r in conn.execute("PRAGMA table_info(actors)").fetchall()]
    if "role" not in actor_cols:
        conn.execute("ALTER TABLE actors ADD COLUMN role TEXT")
    # projects.paused (human pause/resume)
    project_cols = [r[1] for r in conn.execute("PRAGMA table_info(projects)").fetchall()]
    if "paused" not in project_cols:
        conn.execute("ALTER TABLE projects ADD COLUMN paused INTEGER NOT NULL DEFAULT 0")
    for col, ddl in (
        ("autonomy", "TEXT NOT NULL DEFAULT 'semi_auto'"),
        ("plan_requires_approval", "INTEGER NOT NULL DEFAULT 0"),
        ("merge_requires_approval", "INTEGER NOT NULL DEFAULT 1"),
        ("max_work_attempts", "INTEGER NOT NULL DEFAULT 5"),
        ("token_budget", "INTEGER NOT NULL DEFAULT 0"),
        ("notify", "TEXT NOT NULL DEFAULT 'none'"),
        ("retry_backoff_seconds", "REAL NOT NULL DEFAULT 30"),
        ("retry_backoff_max_seconds", "REAL NOT NULL DEFAULT 600"),
    ):
        if col not in project_cols:
            conn.execute(f"ALTER TABLE projects ADD COLUMN {col} {ddl}")
    card_cols = [r[1] for r in conn.execute("PRAGMA table_info(cards)").fetchall()]
    if "next_attempt_at" not in card_cols:
        conn.execute("ALTER TABLE cards ADD COLUMN next_attempt_at REAL")
    # cards.kind CHECK may predate kind='plan' on existing DBs: rebuild table preserving rows
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='cards'").fetchone()
    if row is not None and "'plan'" not in (row[0] or ""):
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("PRAGMA legacy_alter_table=ON")
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("ALTER TABLE cards RENAME TO cards_old")
            conn.execute(CARDS_TABLE_SQL)
            old_cols = [r[1] for r in conn.execute("PRAGMA table_info(cards_old)").fetchall()]
            new_cols = [r[1] for r in conn.execute("PRAGMA table_info(cards)").fetchall()]
            common = [c for c in new_cols if c in old_cols]
            cols_sql = ", ".join(common)
            conn.execute(f"INSERT INTO cards ({cols_sql}) SELECT {cols_sql} FROM cards_old")
            conn.execute("DROP TABLE cards_old")
            for stmt in CARDS_INDEXES_SQL.split(";"):
                st = stmt.strip()
                if st:
                    conn.execute(st)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.execute("PRAGMA legacy_alter_table=OFF")
            conn.execute("PRAGMA foreign_keys=ON")
    # repair databases migrated by an earlier build whose FK clauses were rewritten to cards_old
    broken = conn.execute("SELECT name, sql FROM sqlite_master WHERE type='table' AND sql LIKE '%cards_old%'").fetchall()
    if broken:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("PRAGMA legacy_alter_table=ON")
        try:
            conn.execute("BEGIN IMMEDIATE")
            for name, sql in broken:
                fix_name = f"{name}__fix"
                new_sql = sql.replace("cards_old", "cards")
                prefix = f"CREATE TABLE {name}"
                if new_sql.startswith(prefix):
                    new_sql = f"CREATE TABLE {fix_name}" + new_sql[len(prefix):]
                elif new_sql.startswith(f"CREATE TABLE IF NOT EXISTS {name}"):
                    new_sql = f"CREATE TABLE IF NOT EXISTS {fix_name}" + new_sql[len(f"CREATE TABLE IF NOT EXISTS {name}"):]
                else:
                    raise RuntimeError(f"cannot repair table SQL for {name}: {sql[:80]}")
                conn.execute(new_sql)
                old_cols = [r[1] for r in conn.execute(f"PRAGMA table_info({name})").fetchall()]
                new_cols = [r[1] for r in conn.execute(f"PRAGMA table_info({fix_name})").fetchall()]
                common = [c for c in new_cols if c in old_cols]
                cols_sql = ", ".join(common)
                conn.execute(f"INSERT INTO {fix_name} ({cols_sql}) SELECT {cols_sql} FROM {name}")
                conn.execute(f"DROP TABLE {name}")
                conn.execute(f"ALTER TABLE {fix_name} RENAME TO {name}")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.execute("PRAGMA legacy_alter_table=OFF")
            conn.execute("PRAGMA foreign_keys=ON")
        # recreate any indexes dropped with the rebuilt tables
        conn.executescript(SCHEMA)
    # ideas.promoted_type CHECK may predate 'tasks' (split idea -> multiple tasks): rebuild preserving rows
    idea_row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='ideas'").fetchone()
    if idea_row is not None and "'tasks'" not in (idea_row[0] or ""):
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("PRAGMA legacy_alter_table=ON")
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("ALTER TABLE ideas RENAME TO ideas_old")
            conn.execute(
                """CREATE TABLE ideas (
  id INTEGER PRIMARY KEY,
  scope TEXT NOT NULL DEFAULT 'task' CHECK (scope IN ('project','task')),
  project_id INTEGER REFERENCES projects(id) ON DELETE CASCADE,
  board_id INTEGER REFERENCES boards(id) ON DELETE SET NULL,
  parent_card_id INTEGER REFERENCES cards(id) ON DELETE SET NULL,
  title TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  labels TEXT NOT NULL DEFAULT '[]',
  priority INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'Open' CHECK (status IN ('Open','Promoted','Dismissed')),
  promoted_type TEXT CHECK (promoted_type IN ('project','task','tasks')),
  promoted_id INTEGER,
  created_by INTEGER REFERENCES actors(id),
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
)"""
            )
            old_cols = [r[1] for r in conn.execute("PRAGMA table_info(ideas_old)").fetchall()]
            new_cols = [r[1] for r in conn.execute("PRAGMA table_info(ideas)").fetchall()]
            common = [c for c in new_cols if c in old_cols]
            cols_sql = ", ".join(common)
            conn.execute(f"INSERT INTO ideas ({cols_sql}) SELECT {cols_sql} FROM ideas_old")
            conn.execute("DROP TABLE ideas_old")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_ideas_project ON ideas(project_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_ideas_status ON ideas(status)")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.execute("PRAGMA legacy_alter_table=OFF")
            conn.execute("PRAGMA foreign_keys=ON")
    conn.execute(
        "INSERT INTO meta (key, value) VALUES ('schema_version', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (str(SCHEMA_VERSION),),
    )


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Reentrant transaction helper: nested calls join the outer transaction."""
    if conn.in_transaction:
        yield conn
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def json_load(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, (list, dict)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def json_dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {key: row[key] for key in row.keys()}
