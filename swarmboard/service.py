"""Core domain logic for swarmboard.

Everything here works on a sqlite3.Connection and raises ApiError for
expected client errors. The HTTP layer in api.py is a thin translation layer.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
from typing import Any

from . import db

ACTOR_KINDS = ("human", "agent", "runner")
LINK_KINDS = ("blocks", "blocked_by", "needs", "related", "duplicate_of", "review_of", "parent_of")
DEP_KINDS = ("needs", "blocked_by", "blocks")
FINAL_ATTEMPT_STATUSES = ("succeeded", "failed", "cancelled", "preempted")
HANDLE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,63}$")
REVIEWER_LABEL_PREFIX = "reviewer:"


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, extra: dict[str, Any] | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.extra = extra or {}

    def to_dict(self) -> dict[str, Any]:
        return {"error": {"code": self.code, "message": self.message, **self.extra}}


# ---------------------------------------------------------------------------
# small helpers


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _new_token(prefix: str = "sb_") -> str:
    return prefix + secrets.token_urlsafe(32)


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug or "board"


def _actor_public(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    d = dict(row)
    return {
        "id": d["id"],
        "kind": d["kind"],
        "handle": d["handle"],
        "display_name": d.get("display_name"),
        "created_at": d["created_at"],
    }


def _board_public(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["columns"] = db.json_load(d.get("columns"), db.DEFAULT_COLUMNS)
    return d


def _get_actor_row(conn: sqlite3.Connection, actor_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM actors WHERE id=?", (actor_id,)).fetchone()


def _get_actor_by_handle(conn: sqlite3.Connection, handle: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM actors WHERE handle=?", (handle,)).fetchone()


def _get_board_row(conn: sqlite3.Connection, board_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM boards WHERE id=?", (board_id,)).fetchone()
    if row is None:
        raise ApiError(404, "board_not_found", f"board {board_id} not found")
    return row


def _get_card_row(conn: sqlite3.Connection, card_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM cards WHERE id=?", (card_id,)).fetchone()
    if row is None:
        raise ApiError(404, "card_not_found", f"card {card_id} not found")
    return row


def _log_event(
    conn: sqlite3.Connection,
    *,
    card_id: int | None = None,
    attempt_id: int | None = None,
    actor_id: int | None = None,
    type_: str,
    payload: dict[str, Any] | None = None,
) -> int:
    cur = conn.execute(
        "INSERT INTO events (card_id, attempt_id, actor_id, type, payload, created_at) VALUES (?,?,?,?,?,?)",
        (card_id, attempt_id, actor_id, type_, db.json_dump(payload or {}), db.now()),
    )
    return int(cur.lastrowid)


def _fts_set(conn: sqlite3.Connection, kind: str, ref_id: int, body: str) -> None:
    conn.execute("DELETE FROM fts WHERE kind=? AND ref_id=?", (kind, ref_id))
    if body and body.strip():
        conn.execute("INSERT INTO fts (kind, ref_id, body) VALUES (?,?,?)", (kind, ref_id, body))


def _card_fts_body(title: str, description: str, result_summary: str | None) -> str:
    return "\n".join(part for part in (title, description or "", result_summary or "") if part)


def _refresh_card_fts(conn: sqlite3.Connection, row: sqlite3.Row) -> None:
    _fts_set(conn, "card", row["id"], _card_fts_body(row["title"], row["description"], row["result_summary"]))


# ---------------------------------------------------------------------------
# actors & auth


def create_actor(conn: sqlite3.Connection, handle: str, kind: str, display_name: str | None = None) -> dict[str, Any]:
    handle = (handle or "").strip().lower()
    if kind not in ACTOR_KINDS:
        raise ApiError(400, "invalid_actor_kind", f"kind must be one of {ACTOR_KINDS}")
    if not HANDLE_RE.match(handle):
        raise ApiError(400, "invalid_handle", "handle must match ^[a-z0-9][a-z0-9._-]{1,63}$")
    if _get_actor_by_handle(conn, handle) is not None:
        raise ApiError(409, "actor_exists", f"actor '{handle}' already exists")
    token = _new_token("sb_")
    cur = conn.execute(
        "INSERT INTO actors (kind, handle, display_name, token_hash, created_at) VALUES (?,?,?,?,?)",
        (kind, handle, display_name or handle, _hash_token(token), db.now()),
    )
    row = _get_actor_row(conn, int(cur.lastrowid))
    assert row is not None
    result = _actor_public(row)
    result["token"] = token
    return result


def create_actor_from_api(conn: sqlite3.Connection, actor: sqlite3.Row, payload: dict[str, Any]) -> dict[str, Any]:
    if actor["kind"] != "human":
        raise ApiError(403, "forbidden", "only human actors can create actors via the API")
    return create_actor(conn, payload.get("handle", ""), payload.get("kind", "agent"), payload.get("display_name"))


def rotate_actor_token(conn: sqlite3.Connection, handle: str) -> dict[str, Any]:
    row = _get_actor_by_handle(conn, (handle or "").strip().lower())
    if row is None:
        raise ApiError(404, "actor_not_found", f"actor '{handle}' not found")
    token = _new_token("sb_")
    conn.execute("UPDATE actors SET token_hash=? WHERE id=?", (_hash_token(token), row["id"]))
    result = _actor_public(row)
    result["token"] = token
    return result


def rotate_actor_token_api(conn: sqlite3.Connection, actor: sqlite3.Row, actor_id: int) -> dict[str, Any]:
    if actor["kind"] != "human":
        raise ApiError(403, "forbidden", "only human actors can rotate tokens via the API")
    row = _get_actor_row(conn, int(actor_id))
    if row is None:
        raise ApiError(404, "actor_not_found", f"actor {actor_id} not found")
    token = _new_token("sb_")
    conn.execute("UPDATE actors SET token_hash=? WHERE id=?", (_hash_token(token), row["id"]))
    result = _actor_public(row)
    result["token"] = token
    return result


def disable_actor_api(conn: sqlite3.Connection, actor: sqlite3.Row, actor_id: int) -> dict[str, Any]:
    if actor["kind"] != "human":
        raise ApiError(403, "forbidden", "only human actors can disable actors via the API")
    row = _get_actor_row(conn, int(actor_id))
    if row is None:
        raise ApiError(404, "actor_not_found", f"actor {actor_id} not found")
    if row["id"] == actor["id"]:
        raise ApiError(400, "invalid_actor", "cannot disable your own actor")
    conn.execute("UPDATE actors SET token_hash=NULL WHERE id=?", (row["id"],))
    return _actor_public(row)


def disable_actor_token(conn: sqlite3.Connection, handle: str) -> dict[str, Any]:
    row = _get_actor_by_handle(conn, (handle or "").strip().lower())
    if row is None:
        raise ApiError(404, "actor_not_found", f"actor '{handle}' not found")
    conn.execute("UPDATE actors SET token_hash=NULL WHERE id=?", (row["id"],))
    return _actor_public(row)


def list_actors(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM actors ORDER BY id").fetchall()
    return [_actor_public(r) for r in rows]


def get_actor(conn: sqlite3.Connection, actor_id: int) -> dict[str, Any]:
    row = _get_actor_row(conn, actor_id)
    if row is None:
        raise ApiError(404, "actor_not_found", f"actor {actor_id} not found")
    return _actor_public(row)


def authenticate(conn: sqlite3.Connection, token: str | None) -> sqlite3.Row:
    if not token:
        raise ApiError(401, "unauthorized", "missing bearer token")
    row = conn.execute("SELECT * FROM actors WHERE token_hash=?", (_hash_token(token),)).fetchone()
    if row is None:
        raise ApiError(401, "unauthorized", "invalid bearer token")
    return row


# ---------------------------------------------------------------------------
# boards


def _validate_columns(columns: Any) -> list[str]:
    if not isinstance(columns, list) or not columns:
        raise ApiError(400, "invalid_columns", "columns must be a non-empty list of statuses")
    out: list[str] = []
    for col in columns:
        if not isinstance(col, str) or col not in db.STATUSES:
            raise ApiError(400, "invalid_columns", f"column must be one of {db.STATUSES}", {"columns": db.STATUSES})
        if col in out:
            raise ApiError(400, "invalid_columns", f"duplicate column '{col}'")
        out.append(col)
    return out


def _validate_status(status: Any, columns: list[str] | None = None) -> str:
    status = str(status)
    if status not in db.STATUSES:
        raise ApiError(400, "invalid_status", f"status must be one of {db.STATUSES}", {"statuses": db.STATUSES})
    return status


def create_board(
    conn: sqlite3.Connection,
    actor: sqlite3.Row,
    name: str,
    slug: str | None = None,
    description: str = "",
    parent_board_id: int | None = None,
    parent_card_id: int | None = None,
    columns: list[str] | None = None,
) -> dict[str, Any]:
    name = (name or "").strip()
    if not name:
        raise ApiError(400, "invalid_name", "board name is required")
    cols = _validate_columns(columns) if columns is not None else list(db.DEFAULT_COLUMNS)
    if parent_board_id is not None:
        _get_board_row(conn, int(parent_board_id))
    if parent_card_id is not None:
        _get_card_row(conn, int(parent_card_id))
    base = _slugify(slug or name)
    candidate = base
    suffix = 2
    while conn.execute("SELECT 1 FROM boards WHERE slug=?", (candidate,)).fetchone() is not None:
        candidate = f"{base}-{suffix}"
        suffix += 1
    ts = db.now()
    cur = conn.execute(
        """INSERT INTO boards (name, slug, description, parent_board_id, parent_card_id, columns, created_by, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (name, candidate, description or "", parent_board_id, parent_card_id, db.json_dump(cols), actor["id"], ts, ts),
    )
    return _board_public(_get_board_row(conn, int(cur.lastrowid)))


def list_boards(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT b.*,
                  (SELECT COUNT(*) FROM cards c WHERE c.board_id=b.id) AS card_count,
                  (SELECT COUNT(*) FROM boards cb WHERE cb.parent_board_id=b.id) AS child_board_count
           FROM boards b
           ORDER BY b.parent_board_id IS NOT NULL, b.id"""
    ).fetchall()
    out = []
    for row in rows:
        d = _board_public(row)
        d["card_count"] = row["card_count"]
        d["child_board_count"] = row["child_board_count"]
        out.append(d)
    return out


def get_board(conn: sqlite3.Connection, board_id: int) -> dict[str, Any]:
    row = _get_board_row(conn, board_id)
    d = _board_public(row)
    children = conn.execute(
        "SELECT * FROM boards WHERE parent_board_id=? ORDER BY id", (board_id,)
    ).fetchall()
    d["child_boards"] = [_board_public(c) for c in children]
    counts = conn.execute(
        "SELECT status, COUNT(*) AS n FROM cards WHERE board_id=? GROUP BY status", (board_id,)
    ).fetchall()
    d["card_counts"] = {r["status"]: r["n"] for r in counts}
    d["total_cards"] = sum(d["card_counts"].values())
    return d


def update_board(conn: sqlite3.Connection, actor: sqlite3.Row, board_id: int, fields: dict[str, Any]) -> dict[str, Any]:
    row = _get_board_row(conn, board_id)
    if actor["kind"] != "human" and row["created_by"] != actor["id"]:
        raise ApiError(403, "forbidden", "only the board creator or a human can update a board")
    sets: list[str] = []
    params: list[Any] = []
    if "name" in fields:
        name = str(fields["name"]).strip()
        if not name:
            raise ApiError(400, "invalid_name", "board name cannot be empty")
        sets.append("name=?")
        params.append(name)
    if "description" in fields:
        sets.append("description=?")
        params.append(str(fields["description"] or ""))
    if "columns" in fields:
        cols = _validate_columns(fields["columns"])
        sets.append("columns=?")
        params.append(db.json_dump(cols))
    if not sets:
        return _board_public(row)
    sets.append("updated_at=?")
    params.append(db.now())
    params.append(board_id)
    conn.execute(f"UPDATE boards SET {', '.join(sets)} WHERE id=?", params)
    return _board_public(_get_board_row(conn, board_id))


# ---------------------------------------------------------------------------
# card helpers


def _blockers(conn: sqlite3.Connection, card_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT * FROM (
             SELECT b.id AS id, b.title AS title, b.status AS status, l.kind AS kind, 'outgoing' AS direction
             FROM card_links l JOIN cards b ON b.id = l.to_card_id
             WHERE l.from_card_id = ? AND l.kind IN ('needs','blocked_by')
             UNION ALL
             SELECT b.id AS id, b.title AS title, b.status AS status, l.kind AS kind, 'incoming' AS direction
             FROM card_links l JOIN cards b ON b.id = l.from_card_id
             WHERE l.to_card_id = ? AND l.kind = 'blocks'
           ) ORDER BY id, kind""",
        (card_id, card_id),
    ).fetchall()
    out = []
    seen: set[tuple[int, str]] = set()
    for r in rows:
        key = (r["id"], r["kind"])
        if key in seen:
            continue
        seen.add(key)
        out.append(
            {
                "id": r["id"],
                "title": r["title"],
                "status": r["status"],
                "kind": r["kind"],
                "direction": r["direction"],
                "done": r["status"] == "Done",
            }
        )
    return out


def _all_deps_done(conn: sqlite3.Connection, card_id: int) -> bool:
    row = conn.execute(
        """SELECT COUNT(*) AS n FROM (
             SELECT to_card_id AS other FROM card_links WHERE from_card_id=? AND kind IN ('needs','blocked_by')
             UNION
             SELECT from_card_id AS other FROM card_links WHERE to_card_id=? AND kind='blocks'
           ) deps JOIN cards c ON c.id = deps.other
           WHERE c.status != 'Done'""",
        (card_id, card_id),
    ).fetchone()
    return int(row["n"]) == 0


def _card_public(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d.pop("claim_token_hash", None)
    # `outcome` is legacy/ignored; status is the single lifecycle field.
    d.pop("outcome", None)
    d["labels"] = db.json_load(d.get("labels"), [])
    owner = None
    if d.get("owner_id") is not None:
        actor = _get_actor_row(conn, d["owner_id"])
        if actor is not None:
            owner = _actor_public(actor)
    d["owner"] = owner
    now = db.now()
    d["lease_active"] = bool(d.get("owner_id") is not None and d.get("lease_expires_at") and d["lease_expires_at"] > now)
    child_count = conn.execute("SELECT COUNT(*) AS n FROM cards WHERE parent_card_id=?", (d["id"],)).fetchone()["n"]
    d["child_count"] = int(child_count)
    blockers = _blockers(conn, d["id"])
    d["blockers"] = blockers
    d["is_blocked"] = any(not b["done"] for b in blockers)
    d["is_ready"] = d["status"] == "Ready" and not d["lease_active"] and not d["is_blocked"]
    verifier = None
    if d.get("verified_by") is not None:
        vrow = _get_actor_row(conn, d["verified_by"])
        if vrow is not None:
            verifier = _actor_public(vrow)
    d["verification"] = {
        "result": d.get("verification_result"),
        "by": verifier,
        "at": d.get("verified_at"),
        "note": d.get("verification_note"),
    }
    assigned = None
    if d.get("assigned_reviewer_id") is not None:
        arow = _get_actor_row(conn, d["assigned_reviewer_id"])
        if arow is not None:
            assigned = _actor_public(arow)
    d["assigned_reviewer"] = assigned
    return d


# ---------------------------------------------------------------------------
# review workflow helpers


def _reviewer_label_handles(labels: list[str] | None) -> list[str]:
    out: list[str] = []
    for label in labels or []:
        if isinstance(label, str) and label.lower().startswith(REVIEWER_LABEL_PREFIX):
            handle = label.split(":", 1)[1].strip().lower()
            if handle and handle not in out:
                out.append(handle)
    return out


def _card_attempt_actor_rows(conn: sqlite3.Connection, card_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT DISTINCT a.* FROM attempts t JOIN actors a ON a.id = t.actor_id
           WHERE t.card_id=? ORDER BY a.handle""",
        (card_id,),
    ).fetchall()


def _card_attempt_actor_ids(conn: sqlite3.Connection, card_id: int) -> set[int]:
    rows = conn.execute(
        "SELECT DISTINCT actor_id FROM attempts WHERE card_id=? AND actor_id IS NOT NULL",
        (card_id,),
    ).fetchall()
    return {int(r["actor_id"]) for r in rows}


def _reviewer_exclusions(conn: sqlite3.Connection, card_row: sqlite3.Row) -> set[int]:
    excluded = _card_attempt_actor_ids(conn, int(card_row["id"]))
    if card_row["created_by"] is not None:
        excluded.add(int(card_row["created_by"]))
    return excluded


def _eligible_reviewer_rows(conn: sqlite3.Connection, card_row: sqlite3.Row) -> list[sqlite3.Row]:
    excluded = _reviewer_exclusions(conn, card_row)
    rows = conn.execute("SELECT * FROM actors WHERE token_hash IS NOT NULL ORDER BY kind, handle").fetchall()
    return [r for r in rows if int(r["id"]) not in excluded]


def _resolve_assigned_reviewer(
    conn: sqlite3.Connection, card_row: sqlite3.Row, eligible_rows: list[sqlite3.Row]
) -> sqlite3.Row | None:
    handles = _reviewer_label_handles(db.json_load(card_row["labels"], []))
    if not handles:
        return None
    by_handle = {r["handle"]: r for r in eligible_rows}
    for handle in handles:
        if handle in by_handle:
            return by_handle[handle]
    return None


def _enter_review(
    conn: sqlite3.Connection, actor_id: int | None, card_row: sqlite3.Row, source: str = "finish"
) -> dict[str, Any]:
    """Record entry into Review: set review_entered_at, assign an eligible reviewer, log + return event payload."""
    now = db.now()
    eligible = _eligible_reviewer_rows(conn, card_row)
    assigned = _resolve_assigned_reviewer(conn, card_row, eligible)
    conn.execute(
        "UPDATE cards SET review_entered_at=?, assigned_reviewer_id=?, updated_at=? WHERE id=?",
        (now, int(assigned["id"]) if assigned is not None else None, now, card_row["id"]),
    )
    creator = _get_actor_row(conn, int(card_row["created_by"])) if card_row["created_by"] is not None else None
    attempt_authors = _card_attempt_actor_rows(conn, int(card_row["id"]))
    payload = {
        "event": "review_requested",
        "card_id": int(card_row["id"]),
        "board_id": int(card_row["board_id"]),
        "title": card_row["title"],
        "source": source,
        "creator": creator["handle"] if creator is not None else None,
        "attempt_authors": [r["handle"] for r in attempt_authors],
        "assigned_reviewer": assigned["handle"] if assigned is not None else None,
        "eligible_reviewers": [r["handle"] for r in eligible],
        "review_entered_at": now,
    }
    _log_event(conn, card_id=int(card_row["id"]), actor_id=actor_id, type_="review_requested", payload=payload)
    return payload


def _review_context(conn: sqlite3.Connection, card_row: sqlite3.Row) -> dict[str, Any]:
    now = db.now()
    creator = _get_actor_row(conn, int(card_row["created_by"])) if card_row["created_by"] is not None else None
    attempt_authors = _card_attempt_actor_rows(conn, int(card_row["id"]))
    eligible = _eligible_reviewer_rows(conn, card_row)
    assigned = None
    if card_row["assigned_reviewer_id"] is not None:
        arow = _get_actor_row(conn, int(card_row["assigned_reviewer_id"]))
        if arow is not None:
            assigned = _actor_public(arow)
    artifacts = conn.execute(
        "SELECT * FROM artifacts WHERE card_id=? ORDER BY id", (int(card_row["id"]),)
    ).fetchall()
    artifact_list = []
    for row in artifacts:
        item = _artifact_public(row)
        item["download_url"] = f"/api/artifacts/{item['id']}/download"
        artifact_list.append(item)
    entered = card_row["review_entered_at"]
    return {
        "creator": _actor_public(creator) if creator is not None else None,
        "attempt_authors": [_actor_public(r) for r in attempt_authors],
        "eligible_reviewers": [_actor_public(r) for r in eligible],
        "assigned_reviewer": assigned,
        "artifacts": artifact_list,
        "transcripts": [a for a in artifact_list if a.get("kind") == "transcript"],
        "time_in_review_seconds": max(0.0, now - float(entered)) if entered is not None else None,
    }


def review_queue(
    conn: sqlite3.Connection,
    *,
    board_id: int | None = None,
    label: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """List cards in Review (oldest first) with author/attempt/artifact/reviewer context."""
    limit = max(1, min(int(limit), 500))
    offset = max(0, int(offset))
    where = ["c.status='Review'"]
    params: list[Any] = []
    if board_id is not None:
        where.append("c.board_id=?")
        params.append(int(board_id))
    if label:
        where.append(
            "EXISTS (SELECT 1 FROM json_each(c.labels) WHERE json_each.value = ?)"
        )
        params.append(label)
    sql = (
        "SELECT c.* FROM cards c WHERE "
        + " AND ".join(where)
        + " ORDER BY COALESCE(c.review_entered_at, c.updated_at) ASC, c.id ASC LIMIT ? OFFSET ?"
    )
    params.extend([limit, offset])
    rows = conn.execute(sql, params).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        card = _card_public(conn, row)
        card.update(_review_context(conn, row))
        out.append(card)
    return out


AGENT_STATUS_TRANSITIONS: dict[str, set[str]] = {
    "Backlog": {"Ready", "Cancelled"},
    "Ready": {"Backlog", "Cancelled"},
    "In Progress": {"Ready", "Review", "Blocked", "Cancelled"},
    "Review": {"Ready", "In Progress", "Cancelled"},
    "Blocked": {"Ready", "Cancelled"},
    "Done": set(),
    "Cancelled": set(),
}


def _has_active_lease(card_row: sqlite3.Row) -> bool:
    return bool(
        card_row["owner_id"] is not None
        and card_row["lease_expires_at"] is not None
        and card_row["lease_expires_at"] > db.now()
    )


def _require_card_access(actor: sqlite3.Row, card_row: sqlite3.Row, action: str = "modify") -> None:
    """Humans can always act; agents/runners need to be the creator or active lease holder.

    Non-humans cannot edit terminal cards (Done/Cancelled) or cards in Review (verification is the
    only way out of Review; rework happens after a dispute returns the card to Ready).
    """
    if actor["kind"] == "human":
        return
    if card_row["status"] in ("Done", "Cancelled"):
        raise ApiError(403, "card_terminal", f"{card_row['status']} cards are immutable for non-human actors")
    if card_row["status"] == "Review":
        raise ApiError(403, "card_in_review", "cards in Review cannot be edited by non-human actors; wait for verification or dispute")
    if _has_active_lease(card_row):
        if card_row["owner_id"] != actor["id"]:
            raise ApiError(
                409,
                "card_claimed",
                "card is actively claimed by another actor",
                {"owner_id": card_row["owner_id"], "lease_expires_at": card_row["lease_expires_at"]},
            )
        return
    if card_row["created_by"] == actor["id"]:
        return
    raise ApiError(403, "forbidden", f"only the card creator, active lease holder, or a human can {action} this card")


def _check_parent_cycle(conn: sqlite3.Connection, card_id: int | None, parent_card_id: int | None) -> None:
    if parent_card_id is None:
        return
    if card_id is not None and parent_card_id == card_id:
        raise ApiError(400, "invalid_parent", "a card cannot be its own parent")
    seen: set[int] = set()
    current: int | None = parent_card_id
    while current is not None:
        if current == card_id:
            raise ApiError(400, "invalid_parent", "parent assignment would create a cycle")
        if current in seen:
            break
        seen.add(current)
        row = conn.execute("SELECT parent_card_id FROM cards WHERE id=?", (current,)).fetchone()
        if row is None:
            raise ApiError(404, "card_not_found", f"parent card {current} not found")
        current = row["parent_card_id"]


# ---------------------------------------------------------------------------
# cards


def create_card(
    conn: sqlite3.Connection,
    actor: sqlite3.Row,
    board_id: int,
    title: str,
    description: str = "",
    status: str | None = None,
    priority: int = 0,
    sort_key: float | None = None,
    labels: list[str] | None = None,
    parent_card_id: int | None = None,
    result_summary: str | None = None,
) -> dict[str, Any]:
    _get_board_row(conn, board_id)
    title = (title or "").strip()
    if not title:
        raise ApiError(400, "invalid_title", "card title is required")
    status = _validate_status(status or "Backlog")
    if actor["kind"] != "human" and status not in ("Backlog", "Ready"):
        raise ApiError(403, "forbidden_status", "agents/runners may only create Backlog or Ready cards")
    if parent_card_id is not None:
        _check_parent_cycle(conn, None, int(parent_card_id))
    if labels is None:
        labels = []
    if not isinstance(labels, list) or not all(isinstance(x, str) and x.strip() for x in labels):
        raise ApiError(400, "invalid_labels", "labels must be a list of non-empty strings")
    if sort_key is None:
        row = conn.execute("SELECT COALESCE(MAX(sort_key), 0) AS m FROM cards WHERE board_id=?", (board_id,)).fetchone()
        sort_key = float(row["m"]) + 1.0
    ts = db.now()
    cur = conn.execute(
        """INSERT INTO cards
           (board_id, parent_card_id, title, description, status, priority, sort_key, labels,
            created_by, result_summary, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            board_id,
            parent_card_id,
            title,
            description or "",
            status,
            int(priority or 0),
            float(sort_key),
            db.json_dump(labels),
            actor["id"],
            result_summary,
            ts,
            ts,
        ),
    )
    card_id = int(cur.lastrowid)
    row = _get_card_row(conn, card_id)
    _log_event(conn, card_id=card_id, actor_id=actor["id"], type_="card_created", payload={"title": title, "status": status, "board_id": board_id})
    _refresh_card_fts(conn, row)
    return _card_public(conn, row)


def update_card(
    conn: sqlite3.Connection,
    actor: sqlite3.Row,
    card_id: int,
    fields: dict[str, Any],
    *,
    notify: Any = None,
) -> dict[str, Any]:
    row = _get_card_row(conn, card_id)
    _require_card_access(actor, row, "edit")
    allowed = {"title", "description", "status", "priority", "sort_key", "labels", "parent_card_id", "result_summary"}
    unknown = set(fields) - allowed
    if unknown:
        raise ApiError(400, "invalid_fields", f"unsupported fields: {sorted(unknown)}")
    updates: dict[str, Any] = {}
    if "title" in fields:
        title = str(fields["title"] or "").strip()
        if not title:
            raise ApiError(400, "invalid_title", "card title cannot be empty")
        updates["title"] = title
    if "description" in fields:
        updates["description"] = str(fields["description"] or "")
    if "status" in fields:
        updates["status"] = _validate_status(fields["status"])
    if "priority" in fields:
        updates["priority"] = int(fields["priority"])
    if "sort_key" in fields:
        updates["sort_key"] = float(fields["sort_key"])
    if "labels" in fields:
        labels = fields["labels"]
        if not isinstance(labels, list) or not all(isinstance(x, str) and x.strip() for x in labels):
            raise ApiError(400, "invalid_labels", "labels must be a list of non-empty strings")
        updates["labels"] = db.json_dump(labels)
    if "parent_card_id" in fields:
        parent = fields["parent_card_id"]
        if parent is not None:
            parent = int(parent)
            _check_parent_cycle(conn, card_id, parent)
        updates["parent_card_id"] = parent
    if "result_summary" in fields:
        updates["result_summary"] = fields["result_summary"]

    status_changed = "status" in updates and updates["status"] != row["status"]
    if status_changed:
        new_status = updates["status"]
        if actor["kind"] != "human":
            if new_status == "Done":
                raise ApiError(403, "verification_required", "Done requires a verify action by a different actor (or a human override)")
            allowed_next = AGENT_STATUS_TRANSITIONS.get(row["status"], set())
            if new_status not in allowed_next:
                raise ApiError(
                    409,
                    "invalid_transition",
                    f"cannot move card from {row['status']} to {new_status}",
                    {"from": row["status"], "to": new_status, "allowed": sorted(allowed_next)},
                )

    # Build an audit trail for metadata changes (before mutating).
    audit_changes: dict[str, Any] = {}
    for field in ("title", "description", "priority", "sort_key", "labels", "parent_card_id", "result_summary"):
        if field not in updates or updates[field] == row[field]:
            continue
        if field == "description":
            old = row[field] or ""
            new = updates[field] or ""
            audit_changes[field] = {
                "from_sha256": hashlib.sha256(old.encode("utf-8")).hexdigest(),
                "to_sha256": hashlib.sha256(new.encode("utf-8")).hexdigest(),
                "from_len": len(old),
                "to_len": len(new),
            }
        elif field == "labels":
            audit_changes[field] = {"from": db.json_load(row[field], []), "to": db.json_load(updates[field], [])}
        else:
            audit_changes[field] = {"from": row[field], "to": updates[field]}

    if not updates:
        return _card_public(conn, row)
    updates["updated_at"] = db.now()
    sets = ", ".join(f"{k}=?" for k in updates)
    params = list(updates.values()) + [card_id]
    conn.execute(f"UPDATE cards SET {sets} WHERE id=?", params)
    updated = _get_card_row(conn, card_id)
    if any(k in updates for k in ("title", "description", "result_summary")):
        _refresh_card_fts(conn, updated)
    override = actor["kind"] == "human" and (
        (status_changed and updated["status"] == "Done") or (bool(audit_changes) and row["status"] in ("Done", "Cancelled", "Review"))
    )
    if audit_changes:
        _log_event(
            conn,
            card_id=card_id,
            actor_id=actor["id"],
            type_="card_edited",
            payload={"changes": audit_changes, **({"override": True} if override else {})},
        )
    if status_changed:
        _log_event(
            conn,
            card_id=card_id,
            actor_id=actor["id"],
            type_="state_change",
            payload={"from": row["status"], "to": updated["status"], **({"override": True} if override else {})},
        )
        if updated["status"] == "Done":
            auto_promote_dependents(conn, actor["id"], card_id)
        if updated["status"] == "Review":
            payload = _enter_review(conn, actor["id"], updated, source="update")
            updated = _get_card_row(conn, card_id)
            if notify is not None:
                notify(payload)
        elif row["status"] == "Review":
            conn.execute(
                "UPDATE cards SET review_entered_at=NULL, assigned_reviewer_id=NULL, updated_at=? WHERE id=?",
                (db.now(), card_id),
            )
            updated = _get_card_row(conn, card_id)
    return _card_public(conn, updated)


def get_card_detail(conn: sqlite3.Connection, card_id: int, event_limit: int = 200) -> dict[str, Any]:
    row = _get_card_row(conn, card_id)
    card = _card_public(conn, row)
    board = _get_board_row(conn, row["board_id"])
    board_public = _board_public(board)
    parent = None
    if row["parent_card_id"] is not None:
        prow = conn.execute("SELECT id, title, status, board_id FROM cards WHERE id=?", (row["parent_card_id"],)).fetchone()
        if prow is not None:
            parent = dict(prow)
    children = conn.execute(
        "SELECT * FROM cards WHERE parent_card_id=? ORDER BY sort_key, id", (card_id,)
    ).fetchall()
    card["board"] = {"id": board_public["id"], "name": board_public["name"], "slug": board_public["slug"], "columns": board_public["columns"]}
    card["parent_card"] = parent
    card["children"] = [_card_public(conn, c) for c in children]

    out_links = conn.execute(
        """SELECT l.id, l.kind, l.to_card_id AS card_id, c.title, c.status, c.board_id, l.created_at
           FROM card_links l JOIN cards c ON c.id=l.to_card_id
           WHERE l.from_card_id=? ORDER BY l.id""",
        (card_id,),
    ).fetchall()
    in_links = conn.execute(
        """SELECT l.id, l.kind, l.from_card_id AS card_id, c.title, c.status, c.board_id, l.created_at
           FROM card_links l JOIN cards c ON c.id=l.from_card_id
           WHERE l.to_card_id=? ORDER BY l.id""",
        (card_id,),
    ).fetchall()
    card["links"] = {
        "outgoing": [dict(r) for r in out_links],
        "incoming": [dict(r) for r in in_links],
    }
    card["comments"] = _comments_for_card(conn, card_id)
    attempts = conn.execute("SELECT * FROM attempts WHERE card_id=? ORDER BY id", (card_id,)).fetchall()
    artifacts = conn.execute("SELECT * FROM artifacts WHERE card_id=? ORDER BY id", (card_id,)).fetchall()
    artifact_rows = [_artifact_public(r) for r in artifacts]
    by_attempt: dict[int, list[dict[str, Any]]] = {}
    for art in artifact_rows:
        if art.get("attempt_id") is not None:
            by_attempt.setdefault(int(art["attempt_id"]), []).append(art)
    card["attempts"] = []
    for r in attempts:
        a = _attempt_public(r)
        attached = by_attempt.get(int(r["id"]), [])
        a["artifacts"] = attached
        a["transcript_artifacts"] = [x for x in attached if x.get("kind") == "transcript"]
        card["attempts"].append(a)
    card["artifacts"] = artifact_rows
    card["events"] = list_events(conn, card_id, limit=event_limit)
    creator = _get_actor_row(conn, int(row["created_by"])) if row["created_by"] is not None else None
    card["creator"] = _actor_public(creator) if creator is not None else None
    card["attempt_authors"] = [_actor_public(r) for r in _card_attempt_actor_rows(conn, card_id)]
    if row["status"] == "Review":
        ctx = _review_context(conn, row)
        card["eligible_reviewers"] = ctx["eligible_reviewers"]
        card["time_in_review_seconds"] = ctx["time_in_review_seconds"]
        card["transcripts"] = ctx["transcripts"]
        card["artifacts"] = ctx["artifacts"]
    return card


def _comments_for_card(conn: sqlite3.Connection, card_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT cm.*, a.handle AS author_handle, a.display_name AS author_display_name
           FROM comments cm LEFT JOIN actors a ON a.id=cm.author_id
           WHERE cm.card_id=? ORDER BY cm.id""",
        (card_id,),
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["author"] = {"id": r["author_id"], "handle": r["author_handle"], "display_name": r["author_display_name"]}
        out.append(d)
    return out


def list_cards(
    conn: sqlite3.Connection,
    *,
    board_id: int | None = None,
    status: str | None = None,
    parent_card_id: int | None = None,
    label: str | None = None,
    limit: int = 200,
    offset: int = 0,
    ready_only: bool = False,
) -> list[dict[str, Any]]:
    limit = max(1, min(int(limit), 1000))
    offset = max(0, int(offset))
    if ready_only:
        now = db.now()
        params: list[Any] = [now]
        where = [
            "c.status IN ('Ready','In Progress')",
            "(c.owner_id IS NULL OR c.lease_expires_at IS NULL OR c.lease_expires_at <= ?)",
            """NOT EXISTS (SELECT 1 FROM card_links l JOIN cards b ON b.id=l.to_card_id
                          WHERE l.from_card_id=c.id AND l.kind IN ('needs','blocked_by') AND b.status != 'Done')""",
            """NOT EXISTS (SELECT 1 FROM card_links l JOIN cards b ON b.id=l.from_card_id
                          WHERE l.to_card_id=c.id AND l.kind='blocks' AND b.status != 'Done')""",
        ]
        if board_id is not None:
            where.append("c.board_id=?")
            params.append(int(board_id))
        if status is not None:
            where.append("c.status=?")
            params.append(status)
        params.extend([limit, offset])
        rows = conn.execute(
            f"SELECT c.* FROM cards c WHERE {' AND '.join(where)} ORDER BY c.priority DESC, c.sort_key ASC, c.id ASC LIMIT ? OFFSET ?",
            params,
        ).fetchall()
        return [_card_public(conn, r) for r in rows]

    where = []
    params = []
    if board_id is not None:
        where.append("board_id=?")
        params.append(int(board_id))
    if status is not None:
        where.append("status=?")
        params.append(status)
    if parent_card_id is not None:
        where.append("parent_card_id=?")
        params.append(int(parent_card_id))
    sql = "SELECT * FROM cards"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY priority DESC, sort_key ASC, id ASC"
    rows = conn.execute(sql, params).fetchall()
    cards = [_card_public(conn, r) for r in rows]
    if label:
        cards = [c for c in cards if label in c["labels"]]
    return cards[offset : offset + limit]


def claim_card(conn: sqlite3.Connection, actor: sqlite3.Row, card_id: int, lease_seconds: float = 1800) -> dict[str, Any]:
    try:
        lease_seconds = float(lease_seconds)
    except (TypeError, ValueError):
        raise ApiError(400, "invalid_lease", "lease_seconds must be a number")
    if lease_seconds < 10 or lease_seconds > 604800:
        raise ApiError(400, "invalid_lease", "lease_seconds must be between 10 and 604800 (7 days)")
    with db.transaction(conn):
        row = _get_card_row(conn, card_id)
        if row["status"] in ("Done", "Cancelled"):
            raise ApiError(409, "card_closed", f"card is {row['status'].lower()} and cannot be claimed")
        if row["status"] == "Review":
            raise ApiError(409, "not_claimable", "cards in Review are verified via the verify endpoint, not claimed")
        if not _all_deps_done(conn, card_id):
            blockers = [b for b in _blockers(conn, card_id) if not b["done"]]
            raise ApiError(409, "not_ready", "card has unmet dependencies", {"blockers": blockers})
        if row["status"] == "Backlog" and actor["kind"] != "human":
            raise ApiError(409, "not_ready", "card is in Backlog; move it to Ready before claiming")
        now = db.now()
        active_other = (
            row["owner_id"] is not None
            and row["owner_id"] != actor["id"]
            and row["lease_expires_at"] is not None
            and row["lease_expires_at"] > now
        )
        if active_other:
            owner = _get_actor_row(conn, row["owner_id"])
            raise ApiError(
                409,
                "card_claimed",
                "card is actively claimed by another actor",
                {
                    "owner": _actor_public(owner) if owner is not None else {"id": row["owner_id"]},
                    "lease_expires_at": row["lease_expires_at"],
                },
            )
        token = _new_token("sbclaim_")
        expires = now + lease_seconds
        version = int(row["claim_version"]) + 1
        new_status = row["status"]
        if new_status in ("Backlog", "Ready", "Blocked"):
            new_status = "In Progress"
        conn.execute(
            """UPDATE cards SET owner_id=?, lease_expires_at=?, claim_token_hash=?, claim_version=?,
                                status=?, updated_at=? WHERE id=?""",
            (actor["id"], expires, _hash_token(token), version, new_status, now, card_id),
        )
        _log_event(
            conn,
            card_id=card_id,
            actor_id=actor["id"],
            type_="claim",
            payload={
                "lease_expires_at": expires,
                "version": version,
                "previous_owner_id": row["owner_id"],
                "previous_status": row["status"],
                "status": new_status,
            },
        )
        updated = _get_card_row(conn, card_id)
        return {
            "card_id": card_id,
            "claim_token": token,
            "lease_expires_at": expires,
            "version": version,
            "status": new_status,
            "card": _card_public(conn, updated),
        }


def _verify_claim_token(row: sqlite3.Row, actor: sqlite3.Row, claim_token: str | None) -> None:
    if not claim_token or row["claim_token_hash"] is None or not secrets.compare_digest(_hash_token(str(claim_token)), row["claim_token_hash"]):
        raise ApiError(409, "invalid_claim_token", "claim_token does not match the active claim")
    if row["owner_id"] != actor["id"]:
        raise ApiError(403, "forbidden", "claim belongs to another actor")


def heartbeat_card(conn: sqlite3.Connection, actor: sqlite3.Row, card_id: int, claim_token: str, lease_seconds: float = 1800) -> dict[str, Any]:
    try:
        lease_seconds = float(lease_seconds)
    except (TypeError, ValueError):
        raise ApiError(400, "invalid_lease", "lease_seconds must be a number")
    if lease_seconds < 10 or lease_seconds > 604800:
        raise ApiError(400, "invalid_lease", "lease_seconds must be between 10 and 604800 (7 days)")
    with db.transaction(conn):
        row = _get_card_row(conn, card_id)
        _verify_claim_token(row, actor, claim_token)
        now = db.now()
        if row["lease_expires_at"] is None or row["lease_expires_at"] <= now:
            raise ApiError(409, "lease_expired", "claim lease has expired; re-claim the card")
        expires = now + lease_seconds
        conn.execute("UPDATE cards SET lease_expires_at=?, updated_at=? WHERE id=?", (expires, now, card_id))
        _log_event(conn, card_id=card_id, actor_id=actor["id"], type_="heartbeat", payload={"lease_expires_at": expires})
        return {"card_id": card_id, "lease_expires_at": expires, "version": int(row["claim_version"])}


def release_card(conn: sqlite3.Connection, actor: sqlite3.Row, card_id: int, claim_token: str) -> dict[str, Any]:
    with db.transaction(conn):
        row = _get_card_row(conn, card_id)
        _verify_claim_token(row, actor, claim_token)
        now = db.now()
        new_status = row["status"]
        if new_status == "In Progress":
            new_status = "Ready"
        conn.execute(
            "UPDATE cards SET owner_id=NULL, lease_expires_at=NULL, claim_token_hash=NULL, status=?, updated_at=? WHERE id=?",
            (new_status, now, card_id),
        )
        _log_event(conn, card_id=card_id, actor_id=actor["id"], type_="release", payload={"previous_status": row["status"], "status": new_status})
        return _card_public(conn, _get_card_row(conn, card_id))


def add_comment(conn: sqlite3.Connection, actor: sqlite3.Row, card_id: int, body: str, reply_to: int | None = None) -> dict[str, Any]:
    _get_card_row(conn, card_id)
    body = (body or "").strip()
    if not body:
        raise ApiError(400, "invalid_body", "comment body is required")
    if reply_to is not None:
        parent = conn.execute("SELECT id, card_id FROM comments WHERE id=?", (int(reply_to),)).fetchone()
        if parent is None or parent["card_id"] != card_id:
            raise ApiError(400, "invalid_reply_to", "reply_to must reference a comment on the same card")
    cur = conn.execute(
        "INSERT INTO comments (card_id, author_id, reply_to, body, created_at) VALUES (?,?,?,?,?)",
        (card_id, actor["id"], reply_to, body, db.now()),
    )
    comment_id = int(cur.lastrowid)
    _fts_set(conn, "comment", comment_id, body)
    _log_event(conn, card_id=card_id, actor_id=actor["id"], type_="comment", payload={"comment_id": comment_id, "reply_to": reply_to})
    comments = _comments_for_card(conn, card_id)
    for c in comments:
        if c["id"] == comment_id:
            return c
    raise ApiError(500, "internal_error", "comment was not persisted")


def _would_cycle(conn: sqlite3.Connection, from_id: int, to_id: int) -> bool:
    """Return True if adding 'from depends on to' creates a cycle."""
    # Walk dependency edges from `to`; if we can reach `from`, adding to->...->from closes a cycle.
    seen: set[int] = set()
    stack = [to_id]
    while stack:
        current = stack.pop()
        if current == from_id:
            return True
        if current in seen:
            continue
        seen.add(current)
        deps = conn.execute(
            """SELECT to_card_id AS other FROM card_links WHERE from_card_id=? AND kind IN ('needs','blocked_by')
               UNION
               SELECT from_card_id AS other FROM card_links WHERE to_card_id=? AND kind='blocks'""",
            (current, current),
        ).fetchall()
        stack.extend(int(r["other"]) for r in deps)
    return False


def add_link(conn: sqlite3.Connection, actor: sqlite3.Row, card_id: int, to_card_id: int, kind: str) -> dict[str, Any]:
    if kind not in LINK_KINDS:
        raise ApiError(400, "invalid_link_kind", f"kind must be one of {LINK_KINDS}")
    from_row = _get_card_row(conn, card_id)
    to_row = _get_card_row(conn, int(to_card_id))
    _require_card_access(actor, from_row, "link")
    if card_id == int(to_card_id):
        raise ApiError(400, "invalid_link", "a card cannot link to itself")
    if kind in DEP_KINDS:
        if kind == "blocks":
            # from blocks to  =>  to depends on from
            if _would_cycle(conn, int(to_card_id), card_id):
                raise ApiError(400, "dependency_cycle", "this link would create a dependency cycle")
        else:
            if _would_cycle(conn, card_id, int(to_card_id)):
                raise ApiError(400, "dependency_cycle", "this link would create a dependency cycle")
    existing = conn.execute(
        "SELECT * FROM card_links WHERE from_card_id=? AND to_card_id=? AND kind=?", (card_id, int(to_card_id), kind)
    ).fetchone()
    if existing is not None:
        return dict(existing)
    cur = conn.execute(
        "INSERT INTO card_links (from_card_id, to_card_id, kind, created_at) VALUES (?,?,?,?)",
        (card_id, int(to_card_id), kind, db.now()),
    )
    _log_event(
        conn,
        card_id=card_id,
        actor_id=actor["id"],
        type_="link",
        payload={"link_id": int(cur.lastrowid), "to_card_id": int(to_card_id), "to_title": to_row["title"], "kind": kind},
    )
    row = conn.execute("SELECT * FROM card_links WHERE id=?", (int(cur.lastrowid),)).fetchone()
    d = dict(row)
    d["from_title"] = from_row["title"]
    d["to_title"] = to_row["title"]
    return d


def auto_promote_dependents(conn: sqlite3.Connection, actor_id: int | None, done_card_id: int) -> list[int]:
    candidates = conn.execute(
        """SELECT DISTINCT c.id FROM cards c
           WHERE c.status='Backlog' AND (
             c.id IN (SELECT from_card_id FROM card_links WHERE to_card_id=? AND kind IN ('needs','blocked_by'))
             OR c.id IN (SELECT to_card_id FROM card_links WHERE from_card_id=? AND kind='blocks')
           )""",
        (done_card_id, done_card_id),
    ).fetchall()
    promoted: list[int] = []
    for r in candidates:
        cid = int(r["id"])
        if _all_deps_done(conn, cid):
            conn.execute("UPDATE cards SET status='Ready', updated_at=? WHERE id=? AND status='Backlog'", (db.now(), cid))
            _log_event(conn, card_id=cid, actor_id=actor_id, type_="auto_ready", payload={"trigger_card_id": done_card_id})
            promoted.append(cid)
    return promoted


# ---------------------------------------------------------------------------
# attempts, events, artifacts


def _attempt_public(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    return dict(row)


def _artifact_public(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    d = dict(row)
    d["download_url"] = f"/api/artifacts/{d['id']}/download"
    return d


def _get_attempt_row(conn: sqlite3.Connection, attempt_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM attempts WHERE id=?", (attempt_id,)).fetchone()
    if row is None:
        raise ApiError(404, "attempt_not_found", f"attempt {attempt_id} not found")
    return row


def _require_attempt_access(conn: sqlite3.Connection, actor: sqlite3.Row, attempt: sqlite3.Row) -> sqlite3.Row:
    """Fence attempt writes on the current lease: a stale worker cannot touch a card now owned by someone else.

    Humans may close/inspect orphaned attempts. Non-humans must be the attempt actor AND currently hold
    the card's active lease; otherwise 409 claim_lost (or 403 if they are not the attempt actor at all).
    """
    card = _get_card_row(conn, attempt["card_id"])
    if actor["kind"] == "human":
        return card
    if actor["id"] != attempt["actor_id"]:
        raise ApiError(403, "forbidden", "only the attempt actor or a human can modify this attempt")
    now = db.now()
    active = (
        card["owner_id"] == actor["id"]
        and card["lease_expires_at"] is not None
        and card["lease_expires_at"] > now
    )
    if not active:
        raise ApiError(
            409,
            "claim_lost",
            "the attempt actor no longer holds the active lease for this card; re-claim the card to continue",
            {"card_id": card["id"], "owner_id": card["owner_id"], "lease_expires_at": card["lease_expires_at"]},
        )
    return card


def start_attempt(
    conn: sqlite3.Connection,
    actor: sqlite3.Row,
    card_id: int,
    runner: str | None = None,
    model: str | None = None,
    session_id: str | None = None,
    budget_seconds: float | None = None,
    max_steps: int | None = None,
) -> dict[str, Any]:
    if budget_seconds is not None:
        try:
            budget_seconds = float(budget_seconds)
        except (TypeError, ValueError):
            raise ApiError(400, "invalid_budget", "budget_seconds must be a number")
        if budget_seconds <= 0:
            raise ApiError(400, "invalid_budget", "budget_seconds must be > 0")
    if max_steps is not None:
        try:
            max_steps = int(max_steps)
        except (TypeError, ValueError):
            raise ApiError(400, "invalid_max_steps", "max_steps must be an integer")
        if max_steps < 1:
            raise ApiError(400, "invalid_max_steps", "max_steps must be >= 1")
    with db.transaction(conn):
        card = _get_card_row(conn, card_id)
        now = db.now()
        if (
            card["owner_id"] != actor["id"]
            or card["claim_token_hash"] is None
            or card["lease_expires_at"] is None
            or card["lease_expires_at"] <= now
        ):
            raise ApiError(409, "not_claimed", "card must be actively claimed by the caller before starting an attempt")
        cur = conn.execute(
            """INSERT INTO attempts (card_id, actor_id, runner, model, session_id, budget_seconds, max_steps, status, started_at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (card_id, actor["id"], runner, model, session_id, budget_seconds, max_steps, "running", now),
        )
        attempt_id = int(cur.lastrowid)
        _log_event(
            conn,
            card_id=card_id,
            attempt_id=attempt_id,
            actor_id=actor["id"],
            type_="attempt_started",
            payload={
                "attempt_id": attempt_id,
                "runner": runner,
                "model": model,
                "session_id": session_id,
                "budget_seconds": budget_seconds,
                "max_steps": max_steps,
            },
        )
        return _attempt_public(_get_attempt_row(conn, attempt_id))


def append_attempt_event(conn: sqlite3.Connection, actor: sqlite3.Row, attempt_id: int, type_: str, payload: Any) -> dict[str, Any]:
    if not isinstance(type_, str) or not type_.strip():
        raise ApiError(400, "invalid_event_type", "event type is required")
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise ApiError(400, "invalid_payload", "payload must be a JSON object")
    with db.transaction(conn):
        attempt = _get_attempt_row(conn, attempt_id)
        card = _require_attempt_access(conn, actor, attempt)
        if attempt["status"] != "running":
            raise ApiError(409, "attempt_finished", "cannot append events to a finished attempt")
        cur = conn.execute(
            "INSERT INTO events (card_id, attempt_id, actor_id, type, payload, created_at) VALUES (?,?,?,?,?,?)",
            (card["id"], attempt_id, actor["id"], type_.strip(), db.json_dump(payload), db.now()),
        )
        event_id = int(cur.lastrowid)
        if type_.strip() == "model_call":
            def _num(key: str) -> float:
                try:
                    return float(payload.get(key, 0) or 0)
                except (TypeError, ValueError):
                    return 0.0

            prompt_tokens = int(_num("prompt_tokens"))
            completion_tokens = int(_num("completion_tokens"))
            cost = _num("cost_usd")
            conn.execute(
                "UPDATE attempts SET prompt_tokens=prompt_tokens+?, completion_tokens=completion_tokens+?, cost_usd=cost_usd+? WHERE id=?",
                (prompt_tokens, completion_tokens, cost, attempt_id),
            )
        row = conn.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
        return _event_public(row)


def _event_public(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["payload"] = db.json_load(d.get("payload"), {})
    return d


def list_events(conn: sqlite3.Connection, card_id: int, limit: int = 200) -> list[dict[str, Any]]:
    _get_card_row(conn, card_id)
    limit = max(1, min(int(limit), 2000))
    rows = conn.execute(
        """SELECT * FROM (
             SELECT e.*, a.handle AS actor_handle FROM events e LEFT JOIN actors a ON a.id=e.actor_id
             WHERE e.card_id=? ORDER BY e.id DESC LIMIT ?
           ) ORDER BY id ASC""",
        (card_id, limit),
    ).fetchall()
    out = []
    for r in rows:
        d = _event_public(r)
        d["actor"] = {"id": r["actor_id"], "handle": r["actor_handle"]} if r["actor_id"] is not None else None
        out.append(d)
    return out


def _safe_filename(filename: str | None) -> str:
    raw = str(filename or "artifact.bin").replace("\\", "/")
    base = os.path.basename(raw).strip()
    base = re.sub(r"[\x00-\x1f\x7f]", "", base)
    base = base.replace("/", "_").replace("\\", "_")
    if base in ("", ".", ".."):
        base = "artifact.bin"
    return base[:200]


def upload_artifact(
    conn: sqlite3.Connection,
    actor: sqlite3.Row,
    attempt_id: int,
    filename: str | None,
    content_type: str | None,
    data: bytes,
    storage_dir: str,
    kind: str = "file",
) -> dict[str, Any]:
    with db.transaction(conn):
        attempt = _get_attempt_row(conn, attempt_id)
        card = _require_attempt_access(conn, actor, attempt)
        safe = _safe_filename(filename)
        sha = hashlib.sha256(data).hexdigest()
        rel = f"artifacts/{card['id']}/{sha[:16]}_{safe}"
        full = os.path.join(storage_dir, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        tmp = full + ".tmp"
        with open(tmp, "wb") as fh:
            fh.write(data)
        os.replace(tmp, full)
        cur = conn.execute(
            """INSERT INTO artifacts (card_id, attempt_id, kind, filename, content_type, size_bytes, sha256, storage_path, created_at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (card["id"], attempt_id, kind, safe, content_type or "application/octet-stream", len(data), sha, rel, db.now()),
        )
        artifact_id = int(cur.lastrowid)
        _fts_set(conn, "artifact", artifact_id, f"{safe} {kind}")
        event_type = "transcript" if kind == "transcript" else "artifact"
        _log_event(
            conn,
            card_id=card["id"],
            attempt_id=attempt_id,
            actor_id=actor["id"],
            type_=event_type,
            payload={"artifact_id": artifact_id, "filename": safe, "sha256": sha, "size_bytes": len(data), "kind": kind},
        )
        if kind == "transcript":
            t_summary = summarize_transcript(data)
            conn.execute(
                "UPDATE attempts SET transcript_path=?, transcript_sha256=?, transcript_artifact_id=?, transcript_summary=? WHERE id=?",
                (rel, sha, artifact_id, t_summary, attempt_id),
            )
            _fts_set(conn, "attempt", attempt_id, f"{attempt['summary'] or ''} {t_summary}".strip())
        row = conn.execute("SELECT * FROM artifacts WHERE id=?", (artifact_id,)).fetchone()
        return _artifact_public(row)


def finish_attempt(
    conn: sqlite3.Connection,
    actor: sqlite3.Row,
    attempt_id: int,
    status: str,
    summary: str | None = None,
    result_summary: str | None = None,
    release: bool = True,
    session_id: str | None = None,
    steps: int | None = None,
    notify: Any = None,
) -> dict[str, Any]:
    """Finish an attempt.

    The attempt status controls the card transition and cannot bypass verification:
    succeeded -> Review; failed/preempted -> Ready; cancelled -> Cancelled.
    Done is only reachable through verify_card() by a different actor (or a recorded human override).
    """
    if status not in FINAL_ATTEMPT_STATUSES:
        raise ApiError(400, "invalid_attempt_status", f"status must be one of {FINAL_ATTEMPT_STATUSES}")
    review_payload = None
    with db.transaction(conn):
        attempt = _get_attempt_row(conn, attempt_id)
        if attempt["status"] != "running":
            raise ApiError(409, "attempt_finished", "attempt is already finished")
        card = _require_attempt_access(conn, actor, attempt)
        now = db.now()

        # Do not clobber another actor's active claim, and never reopen a terminal card.
        owner_is_attempt_actor = card["owner_id"] == attempt["actor_id"]
        if actor["kind"] == "human":
            card_touchable = owner_is_attempt_actor or card["owner_id"] is None
        else:
            card_touchable = owner_is_attempt_actor  # access check already verified active lease

        if card["status"] in ("Done", "Cancelled"):
            new_status = card["status"]
        elif status == "succeeded":
            new_status = "Review"
        elif status == "cancelled":
            new_status = "Cancelled"
        else:
            new_status = "Ready"

        new_result_summary = result_summary if result_summary is not None else (summary if summary is not None else card["result_summary"])

        conn.execute(
            "UPDATE attempts SET status=?, ended_at=?, summary=?, outcome_note=?, session_id=COALESCE(?, session_id), steps=COALESCE(?, steps) WHERE id=?",
            (status, now, summary, status, session_id, steps, attempt_id),
        )
        if summary:
            existing_ts = attempt["transcript_summary"] if "transcript_summary" in attempt.keys() else None
            _fts_set(conn, "attempt", attempt_id, f"{summary} {existing_ts or ''}".strip())

        if card_touchable:
            if release:
                if actor["kind"] == "human":
                    cur = conn.execute(
                        """UPDATE cards SET status=?, result_summary=?, owner_id=NULL, lease_expires_at=NULL,
                                            claim_token_hash=NULL, updated_at=? WHERE id=?""",
                        (new_status, new_result_summary, now, card["id"]),
                    )
                else:
                    cur = conn.execute(
                        """UPDATE cards SET status=?, result_summary=?, owner_id=NULL, lease_expires_at=NULL,
                                            claim_token_hash=NULL, updated_at=? WHERE id=? AND owner_id=?""",
                        (new_status, new_result_summary, now, card["id"], actor["id"]),
                    )
                    if cur.rowcount != 1:
                        raise ApiError(409, "claim_lost", "card lease is no longer held by this actor")
            else:
                if actor["kind"] == "human":
                    cur = conn.execute(
                        "UPDATE cards SET status=?, result_summary=?, updated_at=? WHERE id=?",
                        (new_status, new_result_summary, now, card["id"]),
                    )
                else:
                    cur = conn.execute(
                        "UPDATE cards SET status=?, result_summary=?, updated_at=? WHERE id=? AND owner_id=?",
                        (new_status, new_result_summary, now, card["id"], actor["id"]),
                    )
                    if cur.rowcount != 1:
                        raise ApiError(409, "claim_lost", "card lease is no longer held by this actor")

        _log_event(
            conn,
            card_id=card["id"],
            attempt_id=attempt_id,
            actor_id=actor["id"],
            type_="attempt_finished",
            payload={
                "attempt_id": attempt_id,
                "status": status,
                "card_status": new_status,
                "card_untouched": not card_touchable,
                "summary": summary,
                "session_id": session_id,
                "steps": steps,
            },
        )
        if card_touchable and new_status != card["status"]:
            _log_event(
                conn,
                card_id=card["id"],
                attempt_id=attempt_id,
                actor_id=actor["id"],
                type_="state_change",
                payload={"from": card["status"], "to": new_status, "source": "attempt_finished"},
            )
        if card_touchable and new_status == "Review" and card["status"] != "Review":
            review_payload = _enter_review(conn, actor["id"], _get_card_row(conn, card["id"]), source="attempt_finished")
        updated_card = _get_card_row(conn, card["id"])
        if card_touchable:
            _refresh_card_fts(conn, updated_card)
        updated_attempt = _get_attempt_row(conn, attempt_id)
        result = {
            "attempt": _attempt_public(updated_attempt),
            "card": _card_public(conn, updated_card),
            "review_requested": review_payload,
        }
    if review_payload is not None and notify is not None:
        notify(review_payload)
    return result


def verify_card(conn: sqlite3.Connection, actor: sqlite3.Row, card_id: int, result: str, evidence: str) -> dict[str, Any]:
    """Independent verification action: Review -> Done (verified) or Ready (disputed).

    The verifier must be a different actor from the card creator and from every actor
    who ran an attempt on the card. Humans can override via update_card(status=Done)
    which is recorded as an explicit override.
    """
    if result not in ("verified", "disputed"):
        raise ApiError(400, "invalid_verification_result", "result must be 'verified' or 'disputed'")
    evidence = (evidence or "").strip()
    if not evidence:
        raise ApiError(400, "invalid_evidence", "evidence is required for verification")
    with db.transaction(conn):
        row = _get_card_row(conn, card_id)
        if row["status"] != "Review":
            raise ApiError(409, "not_in_review", f"card must be in Review to verify (currently {row['status']})")
        attempt_actors = {
            int(r["actor_id"])
            for r in conn.execute("SELECT DISTINCT actor_id FROM attempts WHERE card_id=? AND actor_id IS NOT NULL", (card_id,)).fetchall()
        }
        if actor["id"] == row["created_by"] or actor["id"] in attempt_actors:
            raise ApiError(403, "self_verification", "verifier must be a different actor from the creator and attempt authors")
        if row["assigned_reviewer_id"] is not None and actor["kind"] != "human":
            if int(actor["id"]) != int(row["assigned_reviewer_id"]):
                assigned = _get_actor_row(conn, int(row["assigned_reviewer_id"]))
                raise ApiError(
                    403,
                    "not_assigned_reviewer",
                    "card is assigned to reviewer @" + (assigned["handle"] if assigned is not None else str(row["assigned_reviewer_id"])),
                    {"assigned_reviewer": _actor_public(assigned) if assigned is not None else None},
                )
        now = db.now()
        new_status = "Done" if result == "verified" else "Ready"
        conn.execute(
            """UPDATE cards SET status=?, verified_by=?, verified_at=?, verification_result=?, verification_note=?,
                                owner_id=NULL, lease_expires_at=NULL, claim_token_hash=NULL,
                                review_entered_at=NULL, assigned_reviewer_id=NULL, updated_at=? WHERE id=?""",
            (new_status, actor["id"], now, result, evidence, now, card_id),
        )
        comment_id = None
        if result == "disputed":
            body = "DISPUTED: " + evidence
            cur = conn.execute(
                "INSERT INTO comments (card_id, author_id, reply_to, body, created_at) VALUES (?,?,?,?,?)",
                (card_id, actor["id"], None, body, now),
            )
            comment_id = int(cur.lastrowid)
            _fts_set(conn, "comment", comment_id, body)
            _log_event(
                conn,
                card_id=card_id,
                actor_id=actor["id"],
                type_="comment",
                payload={"comment_id": comment_id, "reply_to": None, "source": "disputed_verification"},
            )
        _log_event(
            conn,
            card_id=card_id,
            actor_id=actor["id"],
            type_="verified" if result == "verified" else "disputed",
            payload={
                "result": result,
                "evidence": evidence,
                "from": "Review",
                "to": new_status,
                **({"comment_id": comment_id} if comment_id is not None else {}),
            },
        )
        _log_event(
            conn,
            card_id=card_id,
            actor_id=actor["id"],
            type_="state_change",
            payload={"from": "Review", "to": new_status, "source": "verify", "result": result},
        )
        updated = _get_card_row(conn, card_id)
        if new_status == "Done":
            auto_promote_dependents(conn, actor["id"], card_id)
        return _card_public(conn, updated)


def get_artifact(conn: sqlite3.Connection, artifact_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM artifacts WHERE id=?", (artifact_id,)).fetchone()
    if row is None:
        raise ApiError(404, "artifact_not_found", f"artifact {artifact_id} not found")
    return _artifact_public(row)


def artifact_file(conn: sqlite3.Connection, artifact_id: int, storage_dir: str) -> tuple[dict[str, Any], str]:
    row = conn.execute("SELECT * FROM artifacts WHERE id=?", (artifact_id,)).fetchone()
    if row is None:
        raise ApiError(404, "artifact_not_found", f"artifact {artifact_id} not found")
    base = os.path.realpath(storage_dir)
    full = os.path.realpath(os.path.join(base, row["storage_path"]))
    if os.path.commonpath([base, full]) != base:
        raise ApiError(400, "invalid_path", "artifact path escapes storage directory")
    if not os.path.isfile(full):
        raise ApiError(404, "artifact_file_missing", "artifact file is missing from storage")
    return _artifact_public(row), full


# ---------------------------------------------------------------------------
# transcript summaries, log preview, metrics, retention


def _transcript_entries(data: bytes) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for raw in data.decode("utf-8", errors="replace").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except ValueError:
            obj = {"type": "raw", "line": raw}
        entries.append(obj if isinstance(obj, dict) else {"type": "raw", "value": obj})
    return entries


def summarize_transcript(data: bytes) -> str:
    """Heuristic, rebuildable one-line summary of a JSONL attempt transcript."""
    entries = _transcript_entries(data)
    stdout = stderr = 0
    exit_code: Any = None
    result: dict[str, Any] = {}
    errors: list[str] = []
    for e in entries:
        t = str(e.get("type") or "unknown")
        if t == "stdout":
            stdout += 1
        elif t == "stderr":
            stderr += 1
            line = str(e.get("line") or "").strip()
            if line:
                errors.append(line)
        elif t == "exit":
            exit_code = e.get("code")
        elif t == "result" and isinstance(e.get("result"), dict):
            result = e["result"]
    parts = [f"{len(entries)} lines", f"stdout={stdout}", f"stderr={stderr}"]
    if exit_code is not None:
        parts.append(f"exit={exit_code}")
    if result:
        if result.get("status"):
            parts.append(f"status={result['status']}")
        if result.get("session_id"):
            parts.append(f"session={result['session_id']}")
        if result.get("steps") is not None:
            parts.append(f"steps={result['steps']}")
        try:
            pt = int(result.get("prompt_tokens") or 0)
            ct = int(result.get("completion_tokens") or 0)
        except (TypeError, ValueError):
            pt = ct = 0
        if pt or ct:
            parts.append(f"tokens={pt}+{ct}")
        if result.get("summary"):
            parts.append("result: " + str(result["summary"])[:160].replace("\n", " "))
    if errors:
        parts.append("stderr: " + " | ".join(errors[-2:])[:200])
    return "; ".join(parts)[:1000]


def _transcript_artifact_row(conn: sqlite3.Connection, attempt: sqlite3.Row) -> sqlite3.Row | None:
    aid = attempt["transcript_artifact_id"] if "transcript_artifact_id" in attempt.keys() else None
    if aid is not None:
        row = conn.execute("SELECT * FROM artifacts WHERE id=?", (int(aid),)).fetchone()
        if row is not None:
            return row
    return conn.execute(
        "SELECT * FROM artifacts WHERE attempt_id=? AND kind='transcript' ORDER BY id DESC LIMIT 1",
        (int(attempt["id"]),),
    ).fetchone()


def rebuild_transcript_summary(conn: sqlite3.Connection, attempt_id: int, storage_dir: str) -> dict[str, Any]:
    attempt = _get_attempt_row(conn, attempt_id)
    art = _transcript_artifact_row(conn, attempt)
    if art is None:
        raise ApiError(404, "transcript_not_found", f"attempt {attempt_id} has no transcript artifact")
    with db.transaction(conn):
        _, full = artifact_file(conn, int(art["id"]), storage_dir)
        with open(full, "rb") as fh:
            data = fh.read()
        summary = summarize_transcript(data)
        sha = hashlib.sha256(data).hexdigest()
        conn.execute(
            "UPDATE attempts SET transcript_path=?, transcript_sha256=?, transcript_artifact_id=?, transcript_summary=? WHERE id=?",
            (art["storage_path"], sha, int(art["id"]), summary, attempt_id),
        )
        _fts_set(conn, "attempt", attempt_id, f"{attempt['summary'] or ''} {summary}".strip())
        _log_event(
            conn,
            card_id=int(attempt["card_id"]),
            attempt_id=attempt_id,
            actor_id=None,
            type_="transcript_summary_rebuilt",
            payload={"artifact_id": int(art["id"]), "sha256": sha, "summary": summary},
        )
        return _attempt_public(_get_attempt_row(conn, attempt_id))


def transcript_preview(conn: sqlite3.Connection, attempt_id: int, storage_dir: str, limit: int = 200) -> dict[str, Any]:
    attempt = _get_attempt_row(conn, attempt_id)
    art = _transcript_artifact_row(conn, attempt)
    if art is None:
        raise ApiError(404, "transcript_not_found", f"attempt {attempt_id} has no transcript artifact")
    meta, full = artifact_file(conn, int(art["id"]), storage_dir)
    with open(full, "rb") as fh:
        data = fh.read()
    entries = _transcript_entries(data)
    limit = max(1, min(int(limit), 2000))
    clipped: list[dict[str, Any]] = []
    for e in entries[:limit]:
        item = dict(e)
        if isinstance(item.get("line"), str) and len(item["line"]) > 2000:
            item["line"] = item["line"][:2000] + "..."
        clipped.append(item)
    return {
        "attempt_id": attempt_id,
        "artifact_id": int(art["id"]),
        "filename": art["filename"],
        "sha256": meta.get("sha256"),
        "size_bytes": meta.get("size_bytes"),
        "summary": attempt["transcript_summary"] if "transcript_summary" in attempt.keys() else None,
        "total_lines": len(entries),
        "lines": clipped,
    }


def _attempt_duration(a: sqlite3.Row | dict[str, Any]) -> float | None:
    started = a["started_at"] if not isinstance(a, dict) else a.get("started_at")
    ended = a["ended_at"] if not isinstance(a, dict) else a.get("ended_at")
    if started is None or ended is None:
        return None
    try:
        return max(0.0, float(ended) - float(started))
    except (TypeError, ValueError):
        return None


def _aggregate_metrics(rows: list[sqlite3.Row]) -> dict[str, Any]:
    by_status: dict[str, int] = {}
    tokens_prompt = tokens_completion = 0
    cost = 0.0
    durations: list[float] = []
    by_runner: dict[str, dict[str, Any]] = {}
    by_model: dict[str, dict[str, Any]] = {}

    def _bucket(table: dict[str, dict[str, Any]], key: str) -> dict[str, Any]:
        if key not in table:
            table[key] = {
                "attempts": 0,
                "by_status": {},
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "cost_usd": 0.0,
                "total_seconds": 0.0,
                "duration_count": 0,
                "avg_seconds": None,
            }
        return table[key]

    for r in rows:
        status = str(r["status"] or "unknown")
        by_status[status] = by_status.get(status, 0) + 1
        pt = int(r["prompt_tokens"] or 0)
        ct = int(r["completion_tokens"] or 0)
        c = float(r["cost_usd"] or 0.0)
        tokens_prompt += pt
        tokens_completion += ct
        cost += c
        d = _attempt_duration(r)
        if d is not None:
            durations.append(d)
        for table, raw_key in ((by_runner, r["runner"]), (by_model, r["model"])):
            key = str(raw_key) if raw_key else "(unset)"
            b = _bucket(table, key)
            b["attempts"] += 1
            b["by_status"][status] = b["by_status"].get(status, 0) + 1
            b["prompt_tokens"] += pt
            b["completion_tokens"] += ct
            b["cost_usd"] += c
            if d is not None:
                b["total_seconds"] += d
                b["duration_count"] += 1
    for table in (by_runner, by_model):
        for b in table.values():
            if b["duration_count"]:
                b["avg_seconds"] = b["total_seconds"] / b["duration_count"]
    return {
        "attempts_total": len(rows),
        "attempts_by_status": by_status,
        "running_attempts": by_status.get("running", 0),
        "tokens": {"prompt": tokens_prompt, "completion": tokens_completion, "total": tokens_prompt + tokens_completion},
        "cost_usd": cost,
        "latency_seconds": {
            "count": len(durations),
            "total": sum(durations),
            "avg": (sum(durations) / len(durations)) if durations else None,
            "max": max(durations) if durations else None,
        },
        "by_runner": by_runner,
        "by_model": by_model,
    }


def get_metrics(conn: sqlite3.Connection, board_id: int | None = None) -> dict[str, Any]:
    if board_id is not None:
        _get_board_row(conn, int(board_id))
        rows = conn.execute(
            """SELECT a.* FROM attempts a JOIN cards c ON c.id=a.card_id
               WHERE c.board_id=? ORDER BY a.id""",
            (int(board_id),),
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM attempts ORDER BY id").fetchall()
    out = _aggregate_metrics(rows)
    out["scope"] = {"board_id": int(board_id) if board_id is not None else None}
    return out


def get_card_metrics(conn: sqlite3.Connection, card_id: int) -> dict[str, Any]:
    _get_card_row(conn, card_id)
    rows = conn.execute("SELECT * FROM attempts WHERE card_id=? ORDER BY id", (int(card_id),)).fetchall()
    agg = _aggregate_metrics(rows)
    attempts = []
    for r in rows:
        d = _attempt_duration(r)
        attempts.append(
            {
                "attempt_id": int(r["id"]),
                "status": r["status"],
                "runner": r["runner"],
                "model": r["model"],
                "session_id": r["session_id"],
                "started_at": r["started_at"],
                "ended_at": r["ended_at"],
                "duration_seconds": d,
                "prompt_tokens": int(r["prompt_tokens"] or 0),
                "completion_tokens": int(r["completion_tokens"] or 0),
                "cost_usd": float(r["cost_usd"] or 0.0),
                "steps": r["steps"] if "steps" in r.keys() else None,
                "summary": r["summary"],
                "transcript_summary": r["transcript_summary"] if "transcript_summary" in r.keys() else None,
            }
        )
    out = {"card_id": int(card_id), "attempts": attempts}
    out.update(agg)
    return out


def cleanup_artifacts(
    conn: sqlite3.Connection,
    storage_dir: str,
    older_than_days: float,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Retention cleanup: delete artifact files/rows older than the cutoff (raw transcripts included).

    Attempt summaries/checksums and events are kept; only the artifact file + row are removed.
    Transcript artifact refs on attempts are cleared but transcript_sha256/transcript_summary stay.
    """
    try:
        days = float(older_than_days)
    except (TypeError, ValueError):
        raise ApiError(400, "invalid_retention", "older_than_days must be a number")
    if days <= 0:
        raise ApiError(400, "invalid_retention", "older_than_days must be > 0")
    cutoff = db.now() - days * 86400.0
    rows = conn.execute("SELECT * FROM artifacts WHERE created_at < ? ORDER BY id", (cutoff,)).fetchall()
    base = os.path.realpath(storage_dir)
    removed: list[dict[str, Any]] = []
    total_bytes = 0
    with db.transaction(conn):
        for row in rows:
            full = os.path.realpath(os.path.join(base, row["storage_path"]))
            if os.path.commonpath([base, full]) != base:
                continue
            if not dry_run:
                try:
                    if os.path.isfile(full):
                        os.unlink(full)
                except OSError:
                    pass
                conn.execute("DELETE FROM artifacts WHERE id=?", (int(row["id"]),))
                _fts_set(conn, "artifact", int(row["id"]), "")
                if row["kind"] == "transcript":
                    conn.execute(
                        "UPDATE attempts SET transcript_artifact_id=NULL, transcript_path=NULL WHERE transcript_artifact_id=?",
                        (int(row["id"]),),
                    )
                if row["card_id"] is not None:
                    _log_event(
                        conn,
                        card_id=int(row["card_id"]),
                        attempt_id=row["attempt_id"],
                        actor_id=None,
                        type_="artifact_pruned",
                        payload={
                            "artifact_id": int(row["id"]),
                            "filename": row["filename"],
                            "kind": row["kind"],
                            "sha256": row["sha256"],
                            "size_bytes": row["size_bytes"],
                        },
                    )
            total_bytes += int(row["size_bytes"] or 0)
            removed.append(
                {
                    "id": int(row["id"]),
                    "card_id": row["card_id"],
                    "attempt_id": row["attempt_id"],
                    "filename": row["filename"],
                    "kind": row["kind"],
                    "size_bytes": row["size_bytes"],
                    "sha256": row["sha256"],
                    "created_at": row["created_at"],
                }
            )
    return {
        "older_than_days": days,
        "cutoff": cutoff,
        "dry_run": bool(dry_run),
        "count": len(removed),
        "bytes": total_bytes,
        "artifacts": removed,
    }


# ---------------------------------------------------------------------------
# search & stats


def _parse_search_terms(q: str) -> list[str]:
    """Split a query into terms and quoted phrases; reject unbalanced quotes."""
    q = (q or "").strip()
    if not q:
        return []
    terms: list[str] = []
    i = 0
    while i < len(q):
        if q[i].isspace():
            i += 1
            continue
        if q[i] == '"':
            j = q.find('"', i + 1)
            if j == -1:
                raise ApiError(400, "invalid_query", "unbalanced quote in search query")
            phrase = q[i + 1 : j].strip()
            if phrase:
                terms.append(phrase)
            i = j + 1
        else:
            j = i
            while j < len(q) and not q[j].isspace() and q[j] != '"':
                j += 1
            tok = q[i:j].strip()
            if tok:
                terms.append(tok)
            i = j
    return terms


def _fts_quote(term: str) -> str:
    return '"' + term.replace('"', '""') + '"'


def _fts_match_query(q: str, mode: str = "and") -> str:
    terms = _parse_search_terms(q)
    if not terms:
        return ""
    op = " OR " if mode == "or" else " AND "
    return op.join(_fts_quote(t) for t in terms)


def search_query(
    conn: sqlite3.Connection,
    q: str,
    kind: str | None = None,
    board_id: int | None = None,
    limit: int = 50,
    *,
    status: str | None = None,
    label: str | None = None,
    card_id: int | None = None,
    offset: int = 0,
) -> dict[str, Any]:
    """Search FTS with filters/pagination; AND first, then OR fallback for multi-term queries."""
    terms = _parse_search_terms(q)
    if not terms:
        return {"query": q, "mode": None, "hits": [], "count": 0, "total": 0, "limit": 0, "offset": 0}
    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))

    def run(mode: str) -> list[dict[str, Any]]:
        match = _fts_match_query(q, mode)
        sql = "SELECT kind, ref_id, snippet(fts, 2, '[', ']', '…', 16) AS snippet, rank FROM fts WHERE fts MATCH ?"
        params: list[Any] = [match]
        if kind:
            sql += " AND kind = ?"
            params.append(kind)
        sql += " ORDER BY rank, kind, ref_id"
        try:
            rows = conn.execute(sql, params).fetchall()
        except sqlite3.OperationalError as exc:
            raise ApiError(400, "invalid_query", f"invalid search query: {exc}")
        out: list[dict[str, Any]] = []
        for r in rows:
            hit = _enrich_hit(conn, r)
            if hit is None:
                continue
            if board_id is not None and hit.get("board_id") != int(board_id):
                continue
            if status is not None and hit.get("status") != status:
                continue
            if label is not None and label not in (hit.get("labels") or []):
                continue
            if card_id is not None and hit.get("card_id") != int(card_id):
                continue
            out.append(hit)
        return out

    mode = "and"
    hits = run("and")
    if not hits and len(terms) > 1:
        mode = "or"
        hits = run("or")
    total = len(hits)
    page = hits[offset : offset + limit]
    return {"query": q, "mode": mode, "hits": page, "count": len(page), "total": total, "limit": limit, "offset": offset}


def search(conn: sqlite3.Connection, q: str, kind: str | None = None, board_id: int | None = None, limit: int = 50, **kwargs: Any) -> list[dict[str, Any]]:
    return search_query(conn, q, kind=kind, board_id=board_id, limit=limit, **kwargs)["hits"]


def reindex_fts(conn: sqlite3.Connection) -> dict[str, int]:
    """Rebuild the derived FTS index from the source tables (cards/comments/attempts/artifacts)."""
    counts = {"card": 0, "comment": 0, "attempt": 0, "artifact": 0}
    with db.transaction(conn):
        conn.execute("DELETE FROM fts")
        for row in conn.execute("SELECT id, title, description, result_summary FROM cards ORDER BY id").fetchall():
            body = _card_fts_body(row["title"], row["description"], row["result_summary"])
            if body.strip():
                conn.execute("INSERT INTO fts (kind, ref_id, body) VALUES ('card',?,?)", (row["id"], body))
                counts["card"] += 1
        for row in conn.execute("SELECT id, body FROM comments ORDER BY id").fetchall():
            body = row["body"] or ""
            if body.strip():
                conn.execute("INSERT INTO fts (kind, ref_id, body) VALUES ('comment',?,?)", (row["id"], body))
                counts["comment"] += 1
        for row in conn.execute("SELECT id, summary, transcript_summary FROM attempts ORDER BY id").fetchall():
            body = f"{row['summary'] or ''} {row['transcript_summary'] or ''}".strip()
            if body:
                conn.execute("INSERT INTO fts (kind, ref_id, body) VALUES ('attempt',?,?)", (row["id"], body))
                counts["attempt"] += 1
        for row in conn.execute("SELECT id, filename, kind FROM artifacts ORDER BY id").fetchall():
            body = f"{row['filename']} {row['kind']}".strip()
            if body:
                conn.execute("INSERT INTO fts (kind, ref_id, body) VALUES ('artifact',?,?)", (row["id"], body))
                counts["artifact"] += 1
    return counts


def _enrich_hit(conn: sqlite3.Connection, r: sqlite3.Row) -> dict[str, Any] | None:
    kind = r["kind"]
    ref_id = int(r["ref_id"])
    base = {"kind": kind, "ref_id": ref_id, "snippet": r["snippet"], "rank": r["rank"]}
    if kind == "card":
        card = conn.execute(
            "SELECT c.id, c.title, c.status, c.labels, c.board_id, b.name AS board_name, b.slug AS board_slug FROM cards c JOIN boards b ON b.id=c.board_id WHERE c.id=?",
            (ref_id,),
        ).fetchone()
        if card is None:
            return None
        base.update(
            {
                "title": card["title"],
                "card_id": card["id"],
                "board_id": card["board_id"],
                "board_name": card["board_name"],
                "board_slug": card["board_slug"],
                "status": card["status"],
                "labels": db.json_load(card["labels"], []),
            }
        )
        return base
    if kind == "comment":
        cm = conn.execute(
            """SELECT cm.id, cm.card_id, c.title AS card_title, c.status AS status, c.labels AS labels, c.board_id,
                      b.name AS board_name, b.slug AS board_slug, a.handle AS author
               FROM comments cm JOIN cards c ON c.id=cm.card_id JOIN boards b ON b.id=c.board_id
               LEFT JOIN actors a ON a.id=cm.author_id WHERE cm.id=?""",
            (ref_id,),
        ).fetchone()
        if cm is None:
            return None
        base.update(
            {
                "title": f"Comment on: {cm['card_title']}",
                "card_id": cm["card_id"],
                "board_id": cm["board_id"],
                "board_name": cm["board_name"],
                "board_slug": cm["board_slug"],
                "status": cm["status"],
                "labels": db.json_load(cm["labels"], []),
                "comment_id": cm["id"],
                "author": cm["author"],
            }
        )
        return base
    if kind == "attempt":
        at = conn.execute(
            """SELECT a.id, a.card_id, a.status AS attempt_status, c.title AS card_title, c.status AS status, c.labels AS labels,
                      c.board_id, b.name AS board_name, b.slug AS board_slug
               FROM attempts a JOIN cards c ON c.id=a.card_id JOIN boards b ON b.id=c.board_id WHERE a.id=?""",
            (ref_id,),
        ).fetchone()
        if at is None:
            return None
        base.update(
            {
                "title": f"Attempt #{at['id']} on: {at['card_title']}",
                "card_id": at["card_id"],
                "board_id": at["board_id"],
                "board_name": at["board_name"],
                "board_slug": at["board_slug"],
                "status": at["status"],
                "labels": db.json_load(at["labels"], []),
                "attempt_id": at["id"],
                "attempt_status": at["attempt_status"],
            }
        )
        return base
    if kind == "artifact":
        ar = conn.execute(
            """SELECT ar.id, ar.card_id, ar.filename, c.title AS card_title, c.status AS status, c.labels AS labels,
                      c.board_id, b.name AS board_name, b.slug AS board_slug
               FROM artifacts ar JOIN cards c ON c.id=ar.card_id JOIN boards b ON b.id=c.board_id WHERE ar.id=?""",
            (ref_id,),
        ).fetchone()
        if ar is None:
            return None
        base.update(
            {
                "title": f"Artifact: {ar['filename']}",
                "card_id": ar["card_id"],
                "board_id": ar["board_id"],
                "board_name": ar["board_name"],
                "board_slug": ar["board_slug"],
                "status": ar["status"],
                "labels": db.json_load(ar["labels"], []),
                "artifact_id": ar["id"],
                "download_url": f"/api/artifacts/{ar['id']}/download",
            }
        )
        return base
    return None


def get_stats(conn: sqlite3.Connection) -> dict[str, Any]:
    now = db.now()
    status_rows = conn.execute("SELECT status, COUNT(*) AS n FROM cards GROUP BY status").fetchall()
    cards_by_status = {r["status"]: int(r["n"]) for r in status_rows}
    attempt_rows = conn.execute("SELECT status, COUNT(*) AS n FROM attempts GROUP BY status").fetchall()
    attempts_by_status = {r["status"]: int(r["n"]) for r in attempt_rows}
    tok = conn.execute(
        "SELECT COALESCE(SUM(prompt_tokens),0) AS p, COALESCE(SUM(completion_tokens),0) AS c, COALESCE(SUM(cost_usd),0) AS cost FROM attempts"
    ).fetchone()
    ready = conn.execute(
        """SELECT COUNT(*) AS n FROM cards c
           WHERE c.status IN ('Ready','In Progress')
             AND (c.owner_id IS NULL OR c.lease_expires_at IS NULL OR c.lease_expires_at <= ?)
             AND NOT EXISTS (SELECT 1 FROM card_links l JOIN cards b ON b.id=l.to_card_id
                             WHERE l.from_card_id=c.id AND l.kind IN ('needs','blocked_by') AND b.status != 'Done')
             AND NOT EXISTS (SELECT 1 FROM card_links l JOIN cards b ON b.id=l.from_card_id
                             WHERE l.to_card_id=c.id AND l.kind='blocks' AND b.status != 'Done')""",
        (now,),
    ).fetchone()["n"]
    active_claims = conn.execute(
        "SELECT COUNT(*) AS n FROM cards WHERE owner_id IS NOT NULL AND lease_expires_at IS NOT NULL AND lease_expires_at > ?", (now,)
    ).fetchone()["n"]
    active_attempts = conn.execute("SELECT COUNT(*) AS n FROM attempts WHERE status='running'").fetchone()["n"]
    verified = int(conn.execute("SELECT COUNT(*) AS n FROM cards WHERE verification_result='verified'").fetchone()["n"])
    disputed = int(conn.execute("SELECT COUNT(*) AS n FROM cards WHERE verification_result='disputed'").fetchone()["n"])
    in_review = int(cards_by_status.get("Review", 0))
    review_ages = conn.execute(
        "SELECT review_entered_at FROM cards WHERE status='Review' AND review_entered_at IS NOT NULL"
    ).fetchall()
    avg_review_age = (
        sum(max(0.0, now - float(r["review_entered_at"])) for r in review_ages) / len(review_ages)
        if review_ages
        else None
    )
    verification_total = verified + disputed
    return {
        "boards": int(conn.execute("SELECT COUNT(*) AS n FROM boards").fetchone()["n"]),
        "cards_total": sum(cards_by_status.values()),
        "cards_by_status": cards_by_status,
        "ready_queue": int(ready),
        "active_claims": int(active_claims),
        "active_attempts": int(active_attempts),
        "attempts_total": sum(attempts_by_status.values()),
        "attempts_by_status": attempts_by_status,
        "tokens": {"prompt": int(tok["p"]), "completion": int(tok["c"]), "cost_usd": float(tok["cost"])},
        "comments": int(conn.execute("SELECT COUNT(*) AS n FROM comments").fetchone()["n"]),
        "events": int(conn.execute("SELECT COUNT(*) AS n FROM events").fetchone()["n"]),
        "artifacts": int(conn.execute("SELECT COUNT(*) AS n FROM artifacts").fetchone()["n"]),
        "verification": {
            "verified": verified,
            "disputed": disputed,
            "total": verification_total,
            "pass_rate": (verified / verification_total) if verification_total else None,
            "dispute_rate": (disputed / verification_total) if verification_total else None,
            "in_review": in_review,
            "avg_time_in_review_seconds": avg_review_age,
        },
        "metrics": get_metrics(conn),
    }
