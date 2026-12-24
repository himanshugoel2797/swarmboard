"""SQLite schema and connection helpers for swarmboard.

The database is the durable system of record: boards, cards, comments, attempts,
events, artifacts, and an FTS5 index. RAG/vector search is intentionally *not*
part of the schema; it is a derived index built on top (see docs/SPEC.md).
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import contextmanager
from typing import Any, Iterator

# Canonical lifecycle states. Board `columns` only controls display order/visibility;
# card status must be one of these values and transitions are enforced in service.py.
STATUSES = [
    "Backlog",
    "Ready",
    "In Progress",
    "Review",
    "Blocked",
    "Done",
    "Cancelled",
]

DEFAULT_COLUMNS = list(STATUSES)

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
  created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS boards (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  slug TEXT NOT NULL UNIQUE,
  description TEXT NOT NULL DEFAULT '',
  parent_board_id INTEGER REFERENCES boards(id),
  parent_card_id INTEGER,
  columns TEXT NOT NULL DEFAULT '["Backlog","Ready","In Progress","Review","Blocked","Done","Cancelled"]',
  created_by INTEGER REFERENCES actors(id),
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS cards (
  id INTEGER PRIMARY KEY,
  board_id INTEGER NOT NULL REFERENCES boards(id) ON DELETE CASCADE,
  parent_card_id INTEGER REFERENCES cards(id),
  title TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'Backlog',
  priority INTEGER NOT NULL DEFAULT 0,
  sort_key REAL NOT NULL DEFAULT 0,
  labels TEXT NOT NULL DEFAULT '[]',
  created_by INTEGER REFERENCES actors(id),
  owner_id INTEGER REFERENCES actors(id),
  lease_expires_at REAL,
  claim_token_hash TEXT,
  claim_version INTEGER NOT NULL DEFAULT 0,
  outcome TEXT,
  result_summary TEXT,
  verified_by INTEGER REFERENCES actors(id),
  verified_at REAL,
  verification_result TEXT,
  verification_note TEXT,
  review_entered_at REAL,
  assigned_reviewer_id INTEGER REFERENCES actors(id),
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_cards_board_status ON cards(board_id, status);
CREATE INDEX IF NOT EXISTS idx_cards_parent ON cards(parent_card_id);
CREATE INDEX IF NOT EXISTS idx_cards_owner ON cards(owner_id);

CREATE TABLE IF NOT EXISTS card_links (
  id INTEGER PRIMARY KEY,
  from_card_id INTEGER NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
  to_card_id INTEGER NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
  kind TEXT NOT NULL,
  created_at REAL NOT NULL,
  UNIQUE(from_card_id, to_card_id, kind)
);

CREATE TABLE IF NOT EXISTS comments (
  id INTEGER PRIMARY KEY,
  card_id INTEGER NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
  author_id INTEGER REFERENCES actors(id),
  reply_to INTEGER REFERENCES comments(id),
  body TEXT NOT NULL,
  created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_comments_card ON comments(card_id);

CREATE TABLE IF NOT EXISTS channels (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  description TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY,
  channel_id INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
  reply_to INTEGER REFERENCES messages(id),
  author_id INTEGER REFERENCES actors(id),
  body TEXT NOT NULL,
  card_id INTEGER REFERENCES cards(id),
  created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_messages_channel ON messages(channel_id);

CREATE TABLE IF NOT EXISTS attempts (
  id INTEGER PRIMARY KEY,
  card_id INTEGER NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
  actor_id INTEGER REFERENCES actors(id),
  runner TEXT,
  model TEXT,
  status TEXT NOT NULL DEFAULT 'running',
  started_at REAL NOT NULL,
  ended_at REAL,
  prompt_tokens INTEGER NOT NULL DEFAULT 0,
  completion_tokens INTEGER NOT NULL DEFAULT 0,
  cost_usd REAL NOT NULL DEFAULT 0,
  transcript_path TEXT,
  transcript_sha256 TEXT,
  transcript_artifact_id INTEGER,
  transcript_summary TEXT,
  session_id TEXT,
  budget_seconds REAL,
  max_steps INTEGER,
  steps INTEGER,
  summary TEXT,
  outcome_note TEXT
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

CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(
  kind UNINDEXED,
  ref_id UNINDEXED,
  body,
  tokenize='unicode61'
);

-- Derived retrieval / context-pack index (rebuildable; never the source of record).
CREATE TABLE IF NOT EXISTS retrieval_chunks (
  id INTEGER PRIMARY KEY,
  board_id INTEGER,
  card_id INTEGER,
  kind TEXT NOT NULL,
  ref_id INTEGER NOT NULL,
  ordinal INTEGER NOT NULL DEFAULT 0,
  text TEXT NOT NULL,
  sha256 TEXT NOT NULL,
  token_count INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_retrieval_chunks_card ON retrieval_chunks(card_id);
CREATE INDEX IF NOT EXISTS idx_retrieval_chunks_ref ON retrieval_chunks(kind, ref_id);

CREATE VIRTUAL TABLE IF NOT EXISTS retrieval_fts USING fts5(
  chunk_id UNINDEXED,
  body,
  tokenize='unicode61'
);

CREATE TABLE IF NOT EXISTS retrieval_vectors (
  chunk_id INTEGER PRIMARY KEY,
  dim INTEGER NOT NULL,
  vector TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS retrieval_meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
"""

RETRIEVAL_SCHEMA = """
CREATE TABLE IF NOT EXISTS retrieval_chunks (
  id INTEGER PRIMARY KEY,
  board_id INTEGER,
  card_id INTEGER,
  kind TEXT NOT NULL,
  ref_id INTEGER NOT NULL,
  ordinal INTEGER NOT NULL DEFAULT 0,
  text TEXT NOT NULL,
  sha256 TEXT NOT NULL,
  token_count INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_retrieval_chunks_card ON retrieval_chunks(card_id);
CREATE INDEX IF NOT EXISTS idx_retrieval_chunks_ref ON retrieval_chunks(kind, ref_id);
CREATE VIRTUAL TABLE IF NOT EXISTS retrieval_fts USING fts5(
  chunk_id UNINDEXED,
  body,
  tokenize='unicode61'
);
CREATE TABLE IF NOT EXISTS retrieval_vectors (
  chunk_id INTEGER PRIMARY KEY,
  dim INTEGER NOT NULL,
  vector TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS retrieval_meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
"""


def now() -> float:
    return time.time()


def connect(db_path: str) -> sqlite3.Connection:
    """Open a connection configured for the swarmboard schema."""
    conn = sqlite3.connect(db_path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, ddl: str) -> None:
    cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


def migrate(conn: sqlite3.Connection) -> None:
    """Apply additive migrations so older databases keep working."""
    _ensure_column(conn, "cards", "verified_by", "INTEGER REFERENCES actors(id)")
    _ensure_column(conn, "cards", "verified_at", "REAL")
    _ensure_column(conn, "cards", "verification_result", "TEXT")
    _ensure_column(conn, "cards", "verification_note", "TEXT")
    _ensure_column(conn, "cards", "review_entered_at", "REAL")
    _ensure_column(conn, "cards", "assigned_reviewer_id", "INTEGER REFERENCES actors(id)")
    _ensure_column(conn, "attempts", "session_id", "TEXT")
    _ensure_column(conn, "attempts", "transcript_artifact_id", "INTEGER")
    _ensure_column(conn, "attempts", "transcript_summary", "TEXT")
    _ensure_column(conn, "attempts", "budget_seconds", "REAL")
    _ensure_column(conn, "attempts", "max_steps", "INTEGER")
    _ensure_column(conn, "attempts", "steps", "INTEGER")
    # derived retrieval index tables (additive; safe on older DBs)
    conn.executescript(RETRIEVAL_SCHEMA)


def init_db(db_path: str) -> None:
    parent = os.path.dirname(os.path.abspath(db_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA)
        migrate(conn)
    finally:
        conn.close()


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """BEGIN IMMEDIATE transaction; commits on success, rolls back on error."""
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
