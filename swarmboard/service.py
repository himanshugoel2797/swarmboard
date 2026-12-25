"""Core domain logic for swarmboard v7.

Projects -> flat boards -> tasks (max 2 levels: epic/container + leaf tasks); ideas/questions;
interaction graph edges; enforced lifecycle with fresh builders/reviewers and builder resume;
append-only verifications; attempts (work/improvement/review), artifacts and canonical transcripts.
"""

from __future__ import annotations

import hashlib
import hmac
import io
import math
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import tarfile
import threading
from typing import Any

from . import db, transcript as transcript_mod

ACTOR_KINDS = ("human", "agent", "runner")
HANDLE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,63}$")
EDGE_KINDS = (
    "contains",
    "parent_of",
    "child_of",
    "needs",
    "blocked_by",
    "blocks",
    "related",
    "duplicate_of",
    "supersedes",
    "derived_from",
    "promoted_from",
    "promoted_to",
    "authored_by",
    "about",
    "discusses",
    "replies_to",
    "attempt_of",
    "produces",
    "verification_of",
    "verified_by",
    "worked_by",
    "reviewed_by",
    "built_by",
    "needs_improvement_from",
    "resumed_from",
    "compacted_from",
    "references",
    "mentions",
    "plan_for",
    "planned_by",
    "integrated_as",
)
LINK_CARD_KINDS = ("needs", "blocks", "related", "duplicate_of", "derived_from")
NODE_TYPES = ("project", "board", "card", "comment", "idea", "idea_comment", "attempt", "artifact", "verification", "actor")
ATTEMPT_STATUSES = ("running", "succeeded", "failed", "cancelled", "preempted", "verified", "needs_improvement")
FINAL_ATTEMPT_STATUSES = ("succeeded", "failed", "cancelled", "preempted", "verified", "needs_improvement")
IDEA_STATUSES = ("Open", "Promoted", "Dismissed")
PLAN_ACCEPTANCE = "Project plan contains concrete, actionable tasks (max 2 levels: optional epics + leaf tasks), each with acceptance criteria and verification instructions, priorities/dependencies where relevant, and matches the project description."
PLAN_VERIFICATION = "Fresh reviewer checks that the plan tasks exist on the project board, are actionable and consistent with the project description, have acceptance criteria and verification instructions, and that no protected paths/code were modified by planning."
MAX_PLAN_SIZE_DEFAULT = 50
PLANNER_PROJECT_AUTONOMY = "semi_auto"


def _path_within_roots(path: str, roots: list[str] | None) -> bool:
    """True when path (after realpath/normcase) is inside one of the configured roots."""
    if not str(path or "").strip():
        return True
    try:
        p = os.path.normcase(os.path.realpath(os.path.expanduser(str(path))))
    except Exception:
        return False
    for root in roots or []:
        if not str(root or "").strip():
            continue
        try:
            r = os.path.normcase(os.path.realpath(os.path.expanduser(str(root))))
            if os.path.commonpath([r, p]) == r:
                return True
        except Exception:
            continue
    return False


def _validate_planner_project_policy(autonomy: str, plan_requires_approval: bool | None, merge_requires_approval: bool | None, max_work_attempts: int, token_budget: int) -> None:
    """Planner-created projects use safe defaults: no autonomy escalation, no budget changes, merges need approval."""
    if str(autonomy or PLANNER_PROJECT_AUTONOMY) != PLANNER_PROJECT_AUTONOMY:
        raise ApiError(403, "forbidden_policy", f"planner-created projects must use autonomy '{PLANNER_PROJECT_AUTONOMY}' (a human can change policy later)")
    if merge_requires_approval is False:
        raise ApiError(403, "forbidden_policy", "planner-created projects cannot disable merge approval")
    if int(token_budget or 0) != 0:
        raise ApiError(403, "forbidden_policy", "planner-created projects cannot set a token budget")
    if int(max_work_attempts or 5) != 5:
        raise ApiError(403, "forbidden_policy", "planner-created projects must use the default max_work_attempts (5)")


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
    slug = re.sub(r"[^a-z0-9]+", "-", (value or "").lower()).strip("-")
    return slug or "item"


def _actor_public(row: sqlite3.Row | dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    d = dict(row)
    return {
        "id": d["id"],
        "kind": d["kind"],
        "role": d.get("role"),
        "handle": d["handle"],
        "display_name": d.get("display_name"),
        "created_at": d.get("created_at"),
    }


def _is_planner(actor: sqlite3.Row | dict[str, Any] | None) -> bool:
    if actor is None:
        return False
    d = dict(actor)
    return d.get("kind") == "agent" and d.get("role") == "planner"


def _require_human_or_planner(actor: sqlite3.Row) -> None:
    if actor["kind"] != "human" and not _is_planner(actor):
        raise ApiError(403, "forbidden", "only human/maintainer or planner actors can perform this action")


AUTONOMY_LEVELS = ("supervised", "semi_auto", "auto")


def _project_public(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["protected_paths"] = db.json_load(d.get("protected_paths"), [])
    d["default_tools"] = db.json_load(d.get("default_tools"), [])
    d["autonomy"] = str(d.get("autonomy") or "semi_auto")
    d["plan_requires_approval"] = bool(d.get("plan_requires_approval"))
    d["merge_requires_approval"] = bool(d.get("merge_requires_approval"))
    d["max_work_attempts"] = int(d.get("max_work_attempts") or 5)
    d["token_budget"] = int(d.get("token_budget") or 0)
    d["notify"] = str(d.get("notify") or "none")
    d["retry_backoff_seconds"] = float(d.get("retry_backoff_seconds") if d.get("retry_backoff_seconds") is not None else 30.0)
    d["retry_backoff_max_seconds"] = float(d.get("retry_backoff_max_seconds") if d.get("retry_backoff_max_seconds") is not None else 600.0)
    d["paused"] = int(d.get("paused") or 0)
    repo_path = str(d.get("repo_path") or "")
    preview_available = bool(repo_path and os.path.isdir(repo_path) and os.path.isfile(os.path.join(repo_path, "index.html")))
    d["preview_available"] = preview_available
    d["preview_url"] = f"/preview/{int(d.get('id') or 0)}/" if preview_available else ""
    return d


def _autonomy_defaults(autonomy: str) -> tuple[int, int]:
    if autonomy == "supervised":
        return 1, 1
    if autonomy == "auto":
        return 0, 0
    return 0, 1


def _validate_policy_fields(fields: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if "autonomy" in fields:
        val = str(fields["autonomy"] or "")
        if val not in AUTONOMY_LEVELS:
            raise ApiError(400, "invalid_autonomy", f"autonomy must be one of {AUTONOMY_LEVELS}")
        out["autonomy"] = val
    for key in ("plan_requires_approval", "merge_requires_approval"):
        if key in fields:
            out[key] = 1 if bool(fields[key]) else 0
    if "max_work_attempts" in fields:
        try:
            n = int(fields["max_work_attempts"])
        except (TypeError, ValueError):
            raise ApiError(400, "invalid_policy", "max_work_attempts must be an integer")
        if n < 1 or n > 50:
            raise ApiError(400, "invalid_policy", "max_work_attempts must be between 1 and 50")
        out["max_work_attempts"] = n
    if "token_budget" in fields:
        try:
            n = int(fields["token_budget"])
        except (TypeError, ValueError):
            raise ApiError(400, "invalid_policy", "token_budget must be an integer (0 = unlimited)")
        if n < 0:
            raise ApiError(400, "invalid_policy", "token_budget must be >= 0")
        out["token_budget"] = n
    if "notify" in fields:
        val = str(fields["notify"] or "none")
        if val not in ("none", "ntfy"):
            raise ApiError(400, "invalid_policy", "notify must be 'none' or 'ntfy'")
        out["notify"] = val
    for key in ("retry_backoff_seconds", "retry_backoff_max_seconds"):
        if key in fields:
            try:
                val = float(fields[key])
            except (TypeError, ValueError):
                raise ApiError(400, "invalid_policy", f"{key} must be a number")
            if val < 0 or val > 86400:
                raise ApiError(400, "invalid_policy", f"{key} must be between 0 and 86400")
            out[key] = val
    if "retry_backoff_seconds" in out and "retry_backoff_max_seconds" in out and out["retry_backoff_max_seconds"] < out["retry_backoff_seconds"]:
        raise ApiError(400, "invalid_policy", "retry_backoff_max_seconds must be >= retry_backoff_seconds")
    return out


def _board_public(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["columns"] = db.json_load(d.get("columns"), db.DEFAULT_COLUMNS)
    d["wip_limits"] = db.json_load(d.get("wip_limits"), {})
    return d


def _attempt_public(row: sqlite3.Row) -> dict[str, Any]:
    return dict(row)


def _artifact_public(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["download_url"] = f"/api/artifacts/{d['id']}/download"
    return d


def _comment_public(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["author"] = {"id": row["author_id"], "handle": row["author_handle"], "display_name": row["author_display_name"]} if row["author_id"] is not None else None
    return d


def _event_public(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["payload"] = db.json_load(d.get("payload"), {})
    return d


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


def _card_fts_body(row: sqlite3.Row) -> str:
    return "\n".join(
        p
        for p in (
            row["title"],
            row["description"] or "",
            row["acceptance_criteria"] or "",
            row["verification_instructions"] or "",
            row["result_summary"] or "",
        )
        if p
    )


def _refresh_card_fts(conn: sqlite3.Connection, row: sqlite3.Row) -> None:
    _fts_set(conn, "card", int(row["id"]), _card_fts_body(row))


def _edge_add(
    conn: sqlite3.Connection,
    src_type: str,
    src_id: int,
    dst_type: str,
    dst_id: int,
    kind: str,
    actor_id: int | None = None,
    metadata: dict[str, Any] | None = None,
) -> sqlite3.Row:
    existing = conn.execute(
        "SELECT * FROM edges WHERE src_type=? AND src_id=? AND dst_type=? AND dst_id=? AND kind=?",
        (src_type, int(src_id), dst_type, int(dst_id), kind),
    ).fetchone()
    if existing is not None:
        return existing
    cur = conn.execute(
        "INSERT INTO edges (src_type, src_id, dst_type, dst_id, kind, created_by, created_at, metadata) VALUES (?,?,?,?,?,?,?,?)",
        (src_type, int(src_id), dst_type, int(dst_id), kind, actor_id, db.now(), db.json_dump(metadata or {})),
    )
    return conn.execute("SELECT * FROM edges WHERE id=?", (int(cur.lastrowid),)).fetchone()


def _get_actor_row(conn: sqlite3.Connection, actor_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM actors WHERE id=?", (actor_id,)).fetchone()


def _get_actor_by_handle(conn: sqlite3.Connection, handle: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM actors WHERE handle=?", (handle,)).fetchone()


def _get_project_row(conn: sqlite3.Connection, project_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
    if row is None:
        raise ApiError(404, "project_not_found", f"project {project_id} not found")
    return row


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


def _get_attempt_row(conn: sqlite3.Connection, attempt_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM attempts WHERE id=?", (attempt_id,)).fetchone()
    if row is None:
        raise ApiError(404, "attempt_not_found", f"attempt {attempt_id} not found")
    return row


def _require_human(actor: sqlite3.Row) -> None:
    if actor["kind"] != "human":
        raise ApiError(403, "forbidden", "only human/maintainer actors can perform this action")


# ---------------------------------------------------------------------------
# actors & auth


def create_actor(conn: sqlite3.Connection, handle: str, kind: str, display_name: str | None = None, role: str | None = None) -> dict[str, Any]:
    handle = (handle or "").strip().lower()
    if kind not in ACTOR_KINDS:
        raise ApiError(400, "invalid_actor_kind", f"kind must be one of {ACTOR_KINDS}")
    if role in ("", None):
        role = None
    if role not in (None, "planner"):
        raise ApiError(400, "invalid_role", "role must be null or 'planner'")
    if role == "planner" and kind != "agent":
        raise ApiError(400, "invalid_role", "planner role is only valid for agent actors")
    if not HANDLE_RE.match(handle):
        raise ApiError(400, "invalid_handle", "handle must match ^[a-z0-9][a-z0-9._-]{1,63}$")
    if _get_actor_by_handle(conn, handle) is not None:
        raise ApiError(409, "actor_exists", f"actor '{handle}' already exists")
    token = _new_token("sb_")
    cur = conn.execute(
        "INSERT INTO actors (kind, role, handle, display_name, token_hash, created_at) VALUES (?,?,?,?,?,?)",
        (kind, role, handle, display_name or handle, _hash_token(token), db.now()),
    )
    row = _get_actor_row(conn, int(cur.lastrowid))
    assert row is not None
    out = _actor_public(row)
    assert out is not None
    out["token"] = token
    return out


def create_actor_from_api(conn: sqlite3.Connection, actor: sqlite3.Row, payload: dict[str, Any]) -> dict[str, Any]:
    _require_human(actor)
    return create_actor(conn, payload.get("handle", ""), payload.get("kind", "agent"), payload.get("display_name"), role=payload.get("role"))


def authenticate(conn: sqlite3.Connection, token: str | None) -> sqlite3.Row:
    if not token:
        raise ApiError(401, "unauthorized", "missing bearer token")
    digest = _hash_token(token)
    row = conn.execute("SELECT * FROM actors WHERE token_hash IS NOT NULL").fetchall()
    for candidate in row:
        if candidate["token_hash"] and hmac.compare_digest(candidate["token_hash"], digest):
            return candidate
    raise ApiError(401, "unauthorized", "invalid bearer token")


def list_actors(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [_actor_public(r) for r in conn.execute("SELECT * FROM actors ORDER BY id").fetchall()]  # type: ignore[misc]


def get_actor(conn: sqlite3.Connection, actor_id: int) -> dict[str, Any]:
    row = _get_actor_row(conn, actor_id)
    if row is None:
        raise ApiError(404, "actor_not_found", f"actor {actor_id} not found")
    return _actor_public(row)  # type: ignore[return-value]


def rotate_actor_token(conn: sqlite3.Connection, handle: str) -> dict[str, Any]:
    row = _get_actor_by_handle(conn, (handle or "").strip().lower())
    if row is None:
        raise ApiError(404, "actor_not_found", f"actor '{handle}' not found")
    token = _new_token("sb_")
    conn.execute("UPDATE actors SET token_hash=?, token_hash_version='sha256-v1' WHERE id=?", (_hash_token(token), row["id"]))
    result = _actor_public(row)
    assert result is not None
    result["token"] = token
    return result


def rotate_actor_token_api(conn: sqlite3.Connection, actor: sqlite3.Row, actor_id: int) -> dict[str, Any]:
    _require_human(actor)
    row = _get_actor_row(conn, int(actor_id))
    if row is None:
        raise ApiError(404, "actor_not_found", f"actor {actor_id} not found")
    return rotate_actor_token(conn, row["handle"])


def disable_actor_token(conn: sqlite3.Connection, handle: str) -> dict[str, Any]:
    row = _get_actor_by_handle(conn, (handle or "").strip().lower())
    if row is None:
        raise ApiError(404, "actor_not_found", f"actor '{handle}' not found")
    conn.execute("UPDATE actors SET token_hash=NULL WHERE id=?", (row["id"],))
    return _actor_public(row)  # type: ignore[return-value]


def disable_actor_api(conn: sqlite3.Connection, actor: sqlite3.Row, actor_id: int) -> dict[str, Any]:
    _require_human(actor)
    row = _get_actor_row(conn, int(actor_id))
    if row is None:
        raise ApiError(404, "actor_not_found", f"actor {actor_id} not found")
    if row["id"] == actor["id"]:
        raise ApiError(400, "invalid_actor", "cannot disable your own actor")
    return disable_actor_token(conn, row["handle"])


# ---------------------------------------------------------------------------
# projects & boards


def create_project(
    conn: sqlite3.Connection,
    actor: sqlite3.Row,
    name: str,
    *,
    slug: str | None = None,
    description: str = "",
    repo_path: str = "",
    repo_url: str = "",
    base_branch: str = "main",
    setup_command: str = "",
    test_command: str = "",
    lint_command: str = "",
    protected_paths: list[str] | None = None,
    merge_target: str = "main",
    default_model: str = "",
    default_tools: list[str] | None = None,
    autonomy: str = "semi_auto",
    plan_requires_approval: bool | None = None,
    merge_requires_approval: bool | None = None,
    max_work_attempts: int = 5,
    token_budget: int = 0,
    notify: str = "none",
    safe_repo_roots: list[str] | None = None,
    retry_backoff_seconds: float = 30.0,
    retry_backoff_max_seconds: float = 600.0,
) -> dict[str, Any]:
    _require_human_or_planner(actor)
    name = (name or "").strip()
    if not name:
        raise ApiError(400, "invalid_name", "project name is required")
    if actor["kind"] != "human":
        # Planner-created projects: safe policy defaults, no external repo URL, repo_path only under safe roots.
        _validate_planner_project_policy(autonomy, plan_requires_approval, merge_requires_approval, max_work_attempts, token_budget)
        if str(repo_url or "").strip():
            raise ApiError(403, "forbidden_repo_url", "planner-created projects cannot set repo_url (a human must configure external repositories)")
        if str(repo_path or "").strip() and not _path_within_roots(repo_path, safe_repo_roots):
            raise ApiError(403, "unsafe_repo_path", "planner-created project repo_path must be inside an allowed repository root")
        if protected_paths is not None and (not isinstance(protected_paths, list) or not all(isinstance(x, str) for x in protected_paths)):
            raise ApiError(400, "invalid_fields", "protected_paths must be a list of strings")
    base = _slugify(slug or name)
    candidate = base
    suffix = 2
    while conn.execute("SELECT 1 FROM projects WHERE slug=?", (candidate,)).fetchone() is not None:
        candidate = f"{base}-{suffix}"
        suffix += 1
    ts = db.now()
    pol = _validate_policy_fields({
        "autonomy": autonomy,
        "max_work_attempts": max_work_attempts,
        "token_budget": token_budget,
        "notify": notify,
        "retry_backoff_seconds": retry_backoff_seconds,
        "retry_backoff_max_seconds": retry_backoff_max_seconds,
    })
    default_plan, default_merge = _autonomy_defaults(pol["autonomy"])
    if plan_requires_approval is not None:
        pol["plan_requires_approval"] = 1 if plan_requires_approval else 0
    else:
        pol["plan_requires_approval"] = default_plan
    if merge_requires_approval is not None:
        pol["merge_requires_approval"] = 1 if merge_requires_approval else 0
    else:
        pol["merge_requires_approval"] = default_merge
    cur = conn.execute(
        """INSERT INTO projects (name, slug, description, repo_path, repo_url, base_branch, setup_command, test_command, lint_command,
                                 protected_paths, merge_target, default_model, default_tools, autonomy, plan_requires_approval,
                                 merge_requires_approval, max_work_attempts, token_budget, notify, retry_backoff_seconds,
                                 retry_backoff_max_seconds, created_by, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            name,
            candidate,
            description or "",
            repo_path or "",
            repo_url or "",
            base_branch or "main",
            setup_command or "",
            test_command or "",
            lint_command or "",
            db.json_dump(protected_paths or []),
            merge_target or "main",
            default_model or "",
            db.json_dump(default_tools or []),
            pol["autonomy"],
            pol["plan_requires_approval"],
            pol["merge_requires_approval"],
            pol["max_work_attempts"],
            pol["token_budget"],
            pol["notify"],
            pol["retry_backoff_seconds"],
            pol["retry_backoff_max_seconds"],
            actor["id"],
            ts,
            ts,
        ),
    )
    project_id = int(cur.lastrowid)
    _log_event(
        conn,
        actor_id=actor["id"],
        type_="project_created",
        payload={"project_id": project_id, "name": name, "slug": candidate, "autonomy": pol["autonomy"], "by_planner": actor["kind"] != "human"},
    )
    return _project_public(_get_project_row(conn, project_id))


def update_project(conn: sqlite3.Connection, actor: sqlite3.Row, project_id: int, fields: dict[str, Any]) -> dict[str, Any]:
    _require_human(actor)
    _get_project_row(conn, project_id)
    allowed = {
        "name", "description", "repo_path", "repo_url", "base_branch", "setup_command", "test_command",
        "lint_command", "protected_paths", "merge_target", "default_model", "default_tools",
        "autonomy", "plan_requires_approval", "merge_requires_approval", "max_work_attempts", "token_budget", "notify",
        "retry_backoff_seconds", "retry_backoff_max_seconds",
    }
    unknown = set(fields) - allowed
    if unknown:
        raise ApiError(400, "invalid_fields", f"unsupported fields: {sorted(unknown)}")
    updates: dict[str, Any] = {}
    policy_fields = {k: fields[k] for k in ("autonomy", "plan_requires_approval", "merge_requires_approval", "max_work_attempts", "token_budget", "notify", "retry_backoff_seconds", "retry_backoff_max_seconds") if k in fields}
    if policy_fields:
        pol = _validate_policy_fields(policy_fields)
        if "autonomy" in pol and "plan_requires_approval" not in pol and "merge_requires_approval" not in pol:
            dp, dm = _autonomy_defaults(pol["autonomy"])
            pol["plan_requires_approval"] = dp
            pol["merge_requires_approval"] = dm
        updates.update(pol)
    for key, value in fields.items():
        if key in policy_fields:
            continue
        if key in ("protected_paths", "default_tools"):
            if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
                raise ApiError(400, "invalid_fields", f"{key} must be a list of strings")
            updates[key] = db.json_dump(value)
        else:
            updates[key] = str(value or "")
    if not updates:
        return _project_public(_get_project_row(conn, project_id))
    updates["updated_at"] = db.now()
    sets = ", ".join(f"{k}=?" for k in updates)
    conn.execute(f"UPDATE projects SET {sets} WHERE id=?", list(updates.values()) + [project_id])
    if policy_fields:
        _log_event(conn, actor_id=actor["id"], type_="project_policy_updated", payload={"project_id": int(project_id), "policy": {k: v for k, v in updates.items() if k != "updated_at"}})
    return _project_public(_get_project_row(conn, project_id))


def list_projects(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT p.*, (SELECT COUNT(*) FROM boards b WHERE b.project_id=p.id) AS board_count,
                  (SELECT COUNT(*) FROM cards c JOIN boards b ON b.id=c.board_id WHERE b.project_id=p.id) AS card_count
           FROM projects p ORDER BY p.id"""
    ).fetchall()
    out = []
    mapping = {"Pending": "requested", "In Progress": "planning", "Pending Review": "in_review", "Needs Improvement": "needs_improvement", "Done": "planned", "Cancelled": "cancelled", "Blocked": "blocked", "Backlog": "requested"}
    for r in rows:
        d = _project_public(r)
        d["board_count"] = int(r["board_count"])
        d["card_count"] = int(r["card_count"])
        plan = conn.execute(
            """SELECT c.status FROM cards c JOIN boards b ON b.id=c.board_id WHERE b.project_id=? AND c.kind='plan' ORDER BY c.id DESC LIMIT 1""",
            (int(r["id"]),),
        ).fetchone()
        d["plan_status"] = mapping.get(plan["status"], "requested") if plan is not None else "unplanned"
        d["open_ideas"] = int(conn.execute("SELECT COUNT(*) FROM ideas WHERE project_id=? AND status='Open'", (int(r["id"]),)).fetchone()[0])
        out.append(d)
    return out


def get_project(conn: sqlite3.Connection, project_id: int) -> dict[str, Any]:
    row = _get_project_row(conn, project_id)
    d = _project_public(row)
    boards = conn.execute("SELECT * FROM boards WHERE project_id=? ORDER BY id", (project_id,)).fetchall()
    d["boards"] = [_board_public(b) for b in boards]
    plan_rows = conn.execute(
        """SELECT c.* FROM cards c JOIN boards b ON b.id=c.board_id
           WHERE b.project_id=? AND c.kind='plan' ORDER BY c.id DESC LIMIT 20""",
        (int(project_id),),
    ).fetchall()
    plan_cards = []
    for r in plan_rows:
        plan_cards.append({"id": r["id"], "title": r["title"], "status": r["status"], "board_id": r["board_id"], "created_at": r["created_at"], "updated_at": r["updated_at"], "result_summary": r["result_summary"]})
    d["plan_cards"] = plan_cards
    latest = plan_cards[0] if plan_cards else None
    mapping = {"Pending": "requested", "In Progress": "planning", "Pending Review": "in_review", "Needs Improvement": "needs_improvement", "Done": "planned", "Cancelled": "cancelled", "Blocked": "blocked", "Backlog": "requested"}
    d["plan_status"] = mapping.get(latest["status"], "requested") if latest else "unplanned"
    d["latest_plan_card"] = latest
    d["open_ideas"] = int(conn.execute("SELECT COUNT(*) FROM ideas WHERE project_id=? AND status='Open'", (int(project_id),)).fetchone()[0])
    origin = conn.execute("SELECT dst_id FROM edges WHERE src_type='project' AND src_id=? AND dst_type='idea' AND kind='promoted_from' ORDER BY id LIMIT 1", (int(project_id),)).fetchone()
    d["origin_idea"] = _node_label(conn, "idea", int(origin["dst_id"])) if origin is not None else None
    return d


def create_board(
    conn: sqlite3.Connection,
    actor: sqlite3.Row,
    project_id: int,
    name: str,
    *,
    slug: str | None = None,
    description: str = "",
    columns: list[str] | None = None,
    wip_limits: dict[str, int] | None = None,
) -> dict[str, Any]:
    _require_human_or_planner(actor)
    _get_project_row(conn, project_id)
    name = (name or "").strip()
    if not name:
        raise ApiError(400, "invalid_name", "board name is required")
    cols = columns if columns is not None else list(db.DEFAULT_COLUMNS)
    if not isinstance(cols, list) or not cols or any(c not in db.STATUSES for c in cols) or len(set(cols)) != len(cols):
        raise ApiError(400, "invalid_columns", f"columns must be unique values from {db.STATUSES}")
    limits = wip_limits or {}
    if not isinstance(limits, dict) or any((k not in db.STATUSES or not isinstance(v, int) or v < 1) for k, v in limits.items()):
        raise ApiError(400, "invalid_wip_limits", "wip_limits must map status -> positive integer")
    base = _slugify(slug or name)
    candidate = base
    suffix = 2
    while conn.execute("SELECT 1 FROM boards WHERE project_id=? AND slug=?", (project_id, candidate)).fetchone() is not None:
        candidate = f"{base}-{suffix}"
        suffix += 1
    ts = db.now()
    cur = conn.execute(
        """INSERT INTO boards (project_id, name, slug, description, columns, wip_limits, created_by, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (project_id, name, candidate, description or "", db.json_dump(cols), db.json_dump(limits), actor["id"], ts, ts),
    )
    return _board_public(_get_board_row(conn, int(cur.lastrowid)))


def update_board(conn: sqlite3.Connection, actor: sqlite3.Row, board_id: int, fields: dict[str, Any]) -> dict[str, Any]:
    _require_human(actor)
    row = _get_board_row(conn, board_id)
    updates: dict[str, Any] = {}
    if "name" in fields:
        name = str(fields["name"] or "").strip()
        if not name:
            raise ApiError(400, "invalid_name", "board name cannot be empty")
        updates["name"] = name
    if "description" in fields:
        updates["description"] = str(fields["description"] or "")
    if "columns" in fields:
        cols = fields["columns"]
        if not isinstance(cols, list) or not cols or any(c not in db.STATUSES for c in cols) or len(set(cols)) != len(cols):
            raise ApiError(400, "invalid_columns", f"columns must be unique values from {db.STATUSES}")
        updates["columns"] = db.json_dump(cols)
    if "wip_limits" in fields:
        limits = fields["wip_limits"]
        if not isinstance(limits, dict) or any((k not in db.STATUSES or not isinstance(v, int) or v < 1) for k, v in limits.items()):
            raise ApiError(400, "invalid_wip_limits", "wip_limits must map status -> positive integer")
        updates["wip_limits"] = db.json_dump(limits)
    if not updates:
        return _board_public(row)
    updates["updated_at"] = db.now()
    sets = ", ".join(f"{k}=?" for k in updates)
    conn.execute(f"UPDATE boards SET {sets} WHERE id=?", list(updates.values()) + [board_id])
    return _board_public(_get_board_row(conn, board_id))


def list_boards(conn: sqlite3.Connection, project_id: int | None = None) -> list[dict[str, Any]]:
    if project_id is not None:
        rows = conn.execute("SELECT * FROM boards WHERE project_id=? ORDER BY id", (project_id,)).fetchall()
    else:
        rows = conn.execute("SELECT * FROM boards ORDER BY project_id, id").fetchall()
    return [_board_public(r) for r in rows]


def get_board(conn: sqlite3.Connection, board_id: int) -> dict[str, Any]:
    row = _get_board_row(conn, board_id)
    d = _board_public(row)
    counts = conn.execute(
        "SELECT status, COUNT(*) AS n FROM cards WHERE board_id=? AND kind != 'epic' GROUP BY status", (board_id,)
    ).fetchall()
    d["card_counts"] = {r["status"]: int(r["n"]) for r in counts}
    d["total_cards"] = int(conn.execute("SELECT COUNT(*) FROM cards WHERE board_id=?", (board_id,)).fetchone()[0])
    project = _get_project_row(conn, row["project_id"])
    d["project"] = {"id": project["id"], "name": project["name"], "slug": project["slug"]}
    return d


# ---------------------------------------------------------------------------
# graph / edges / blockers


def _edge_public(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["metadata"] = db.json_load(d.get("metadata"), {})
    return d


def _node_label(conn: sqlite3.Connection, node_type: str, node_id: int) -> dict[str, Any]:
    if node_type == "card":
        row = conn.execute("SELECT id, title, status, kind, board_id FROM cards WHERE id=?", (node_id,)).fetchone()
        if row:
            return {"type": "card", "id": node_id, "title": row["title"], "status": row["status"], "kind": row["kind"], "board_id": row["board_id"]}
    elif node_type == "board":
        row = conn.execute("SELECT id, name, project_id FROM boards WHERE id=?", (node_id,)).fetchone()
        if row:
            return {"type": "board", "id": node_id, "title": row["name"], "project_id": row["project_id"]}
    elif node_type == "project":
        row = conn.execute("SELECT id, name FROM projects WHERE id=?", (node_id,)).fetchone()
        if row:
            return {"type": "project", "id": node_id, "title": row["name"]}
    elif node_type == "attempt":
        row = conn.execute("SELECT id, card_id, kind, status FROM attempts WHERE id=?", (node_id,)).fetchone()
        if row:
            return {"type": "attempt", "id": node_id, "title": f"Attempt #{node_id} ({row['kind']})", "status": row["status"], "card_id": row["card_id"]}
    elif node_type == "artifact":
        row = conn.execute("SELECT id, card_id, filename, kind FROM artifacts WHERE id=?", (node_id,)).fetchone()
        if row:
            return {"type": "artifact", "id": node_id, "title": row["filename"], "kind": row["kind"], "card_id": row["card_id"]}
    elif node_type == "actor":
        row = _get_actor_row(conn, node_id)
        if row:
            return {"type": "actor", "id": node_id, "title": row["handle"], "kind": row["kind"]}
    elif node_type == "comment":
        row = conn.execute("SELECT id, card_id, body FROM comments WHERE id=?", (node_id,)).fetchone()
        if row:
            return {"type": "comment", "id": node_id, "title": (row["body"] or "")[:80], "card_id": row["card_id"]}
    elif node_type == "verification":
        row = conn.execute("SELECT id, card_id, result FROM verifications WHERE id=?", (node_id,)).fetchone()
        if row:
            return {"type": "verification", "id": node_id, "title": f"Verification {row['result']}", "result": row["result"], "card_id": row["card_id"]}
    elif node_type == "idea":
        row = conn.execute("SELECT id, title, status, scope FROM ideas WHERE id=?", (node_id,)).fetchone()
        if row:
            return {"type": "idea", "id": node_id, "title": row["title"], "status": row["status"], "scope": row["scope"]}
    elif node_type == "idea_comment":
        row = conn.execute("SELECT id, idea_id, body FROM idea_comments WHERE id=?", (node_id,)).fetchone()
        if row:
            return {"type": "idea_comment", "id": node_id, "title": (row["body"] or "")[:80], "idea_id": row["idea_id"]}
    return {"type": node_type, "id": node_id, "title": f"{node_type} #{node_id}"}


def _card_derived_idea_ids(conn: sqlite3.Connection, card_id: int) -> list[int]:
    """Idea ids this card was derived from / promoted out of (idea -> task/plan/project provenance)."""
    rows = conn.execute(
        "SELECT dst_id FROM edges WHERE src_type='card' AND src_id=? AND dst_type='idea' AND kind IN ('promoted_from','derived_from') ORDER BY id",
        (int(card_id),),
    ).fetchall()
    out: list[int] = []
    for r in rows:
        iid = int(r["dst_id"])
        if iid not in out:
            out.append(iid)
    return out


def _card_source_idea(conn: sqlite3.Connection, card_id: int) -> dict[str, Any] | None:
    ids = _card_derived_idea_ids(conn, card_id)
    if not ids:
        return None
    try:
        row = _get_idea_row(conn, ids[0])
    except ApiError:
        return None
    return {"id": int(row["id"]), "title": row["title"], "status": row["status"], "scope": row["scope"], "promoted_type": row["promoted_type"]}


def _card_idea_siblings(conn: sqlite3.Connection, card_id: int, idea_id: int) -> list[dict[str, Any]]:
    """Other cards derived from the same idea (e.g. all tasks produced by an idea split)."""
    rows = conn.execute(
        """SELECT DISTINCT c.* FROM cards c JOIN edges e ON e.src_type='card' AND e.src_id=c.id
           WHERE e.dst_type='idea' AND e.dst_id=? AND e.kind IN ('promoted_from','derived_from') AND c.id != ? ORDER BY c.id""",
        (int(idea_id), int(card_id)),
    ).fetchall()
    return [{"id": int(r["id"]), "title": r["title"], "status": r["status"], "kind": r["kind"]} for r in rows]


def _project_origin_idea_label(conn: sqlite3.Connection, project_id: int) -> dict[str, Any] | None:
    origin = conn.execute(
        "SELECT dst_id FROM edges WHERE src_type='project' AND src_id=? AND dst_type='idea' AND kind='promoted_from' ORDER BY id LIMIT 1",
        (int(project_id),),
    ).fetchone()
    return _node_label(conn, "idea", int(origin["dst_id"])) if origin is not None else None


def _blockers(conn: sqlite3.Connection, card_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT * FROM (
             SELECT c.id AS id, c.title AS title, c.status AS status, e.kind AS kind, 'needs' AS direction
             FROM edges e JOIN cards c ON c.id=e.dst_id AND e.dst_type='card'
             WHERE e.src_type='card' AND e.src_id=? AND e.kind IN ('needs','blocked_by')
             UNION ALL
             SELECT c.id AS id, c.title AS title, c.status AS status, e.kind AS kind, 'blocks' AS direction
             FROM edges e JOIN cards c ON c.id=e.src_id AND e.src_type='card'
             WHERE e.dst_type='card' AND e.dst_id=? AND e.kind='blocks'
           ) ORDER BY id, kind""",
        (card_id, card_id),
    ).fetchall()
    out = []
    seen: set[tuple[int, str]] = set()
    for r in rows:
        key = (int(r["id"]), r["kind"])
        if key in seen:
            continue
        seen.add(key)
        out.append({"id": int(r["id"]), "title": r["title"], "status": r["status"], "kind": r["kind"], "done": r["status"] == "Done"})
    return out


def _deps_done(conn: sqlite3.Connection, card_id: int) -> bool:
    return all(b["done"] for b in _blockers(conn, card_id))


def _is_claimable_kind(kind: str) -> bool:
    return kind in ("task", "bug")


def _rollup_epic(conn: sqlite3.Connection, epic_id: int | None, actor_id: int | None = None) -> None:
    if epic_id is None:
        return
    epic = conn.execute("SELECT * FROM cards WHERE id=?", (epic_id,)).fetchone()
    if epic is None or epic["kind"] != "epic":
        return
    children = conn.execute("SELECT status FROM cards WHERE parent_card_id=? ORDER BY id", (epic_id,)).fetchall()
    statuses = [c["status"] for c in children]
    if not statuses:
        new_status = "Backlog"
    elif all(s in ("Done", "Cancelled", "Promoted") for s in statuses):
        new_status = "Done"
    elif any(s == "Needs Improvement" for s in statuses):
        new_status = "Needs Improvement"
    elif any(s == "Blocked" for s in statuses):
        new_status = "Blocked"
    elif any(s == "In Progress" for s in statuses):
        new_status = "In Progress"
    elif any(s == "Pending Review" for s in statuses):
        new_status = "Pending Review"
    elif any(s == "Pending" for s in statuses):
        new_status = "Pending"
    else:
        new_status = "Backlog"
    if new_status != epic["status"]:
        conn.execute("UPDATE cards SET status=?, updated_at=?, version=version+1 WHERE id=?", (new_status, db.now(), epic_id))
        _log_event(conn, card_id=epic_id, actor_id=actor_id, type_="state_change", payload={"from": epic["status"], "to": new_status, "source": "rollup"})


def _card_public(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d.pop("claim_token_hash", None)
    d.pop("review_claim_token_hash", None)
    d["labels"] = db.json_load(d.get("labels"), [])
    now = db.now()
    owner = _actor_public(_get_actor_row(conn, d["owner_id"])) if d.get("owner_id") is not None else None
    review_owner = _actor_public(_get_actor_row(conn, d["review_owner_id"])) if d.get("review_owner_id") is not None else None
    builder = _actor_public(_get_actor_row(conn, d["builder_actor_id"])) if d.get("builder_actor_id") is not None else None
    d["owner"] = owner
    d["review_owner"] = review_owner
    d["builder"] = builder
    d["lease_active"] = bool(d.get("owner_id") is not None and d.get("lease_expires_at") and d["lease_expires_at"] > now)
    d["review_lease_active"] = bool(d.get("review_owner_id") is not None and d.get("review_lease_expires_at") and d["review_lease_expires_at"] > now)
    d["blockers"] = _blockers(conn, int(d["id"]))
    d["is_blocked"] = any(not b["done"] for b in d["blockers"])
    children = conn.execute("SELECT id, status FROM cards WHERE parent_card_id=? ORDER BY id", (d["id"],)).fetchall()
    d["child_count"] = len(children)
    d["children_done"] = sum(1 for c in children if c["status"] in ("Done", "Cancelled"))
    d["progress"] = (d["children_done"] / len(children)) if children else None
    d["is_leaf"] = d["child_count"] == 0 and d["kind"] != "epic"
    next_at = d.get("next_attempt_at")
    d["retry_pending"] = bool(next_at is not None and float(next_at) > now)
    d["retry_after_seconds"] = max(0, int(math.ceil(float(next_at) - now))) if d["retry_pending"] else 0
    d["is_claimable"] = bool(
        d["kind"] in ("task", "bug")
        and d["status"] == "Pending"
        and d["is_leaf"]
        and not d["is_blocked"]
        and not d["lease_active"]
        and not d["retry_pending"]
        and bool((d.get("acceptance_criteria") or "").strip())
        and bool((d.get("verification_instructions") or "").strip())
    )
    d["verification"] = {
        "result": d.get("verification_result"),
        "by": _actor_public(_get_actor_row(conn, d["verified_by"])) if d.get("verified_by") is not None else None,
        "at": d.get("verified_at"),
        "note": d.get("verification_note"),
    }
    return d


def _check_wip(conn: sqlite3.Connection, board: sqlite3.Row, target_status: str, exclude_card_id: int | None = None) -> None:
    limits = db.json_load(board["wip_limits"], {})
    limit = limits.get(target_status)
    if not limit:
        return
    if exclude_card_id is not None:
        count = conn.execute(
            "SELECT COUNT(*) FROM cards WHERE board_id=? AND status=? AND kind != 'epic' AND id != ?",
            (board["id"], target_status, exclude_card_id),
        ).fetchone()[0]
    else:
        count = conn.execute(
            "SELECT COUNT(*) FROM cards WHERE board_id=? AND status=? AND kind != 'epic'", (board["id"], target_status)
        ).fetchone()[0]
    if int(count) >= int(limit):
        raise ApiError(409, "wip_limit", f"WIP limit reached for column '{target_status}' ({limit})", {"status": target_status, "limit": limit})


# ---------------------------------------------------------------------------
# cards: CRUD, ideas, approval, overrides


def create_card(
    conn: sqlite3.Connection,
    actor: sqlite3.Row,
    board_id: int,
    title: str,
    *,
    kind: str = "task",
    parent_card_id: int | None = None,
    description: str = "",
    acceptance_criteria: str = "",
    verification_instructions: str = "",
    status: str | None = None,
    priority: int = 0,
    sort_key: float | None = None,
    labels: list[str] | None = None,
) -> dict[str, Any]:
    board = _get_board_row(conn, board_id)
    title = (title or "").strip()
    if not title:
        raise ApiError(400, "invalid_title", "card title is required")
    if kind not in db.CARD_KINDS:
        raise ApiError(400, "invalid_kind", f"kind must be one of {db.CARD_KINDS}")
    privileged = actor["kind"] == "human" or _is_planner(actor)
    if kind == "epic" and not privileged:
        raise ApiError(403, "forbidden", "only human/maintainer or planner actors can create epics")
    if kind == "plan" and not privileged:
        raise ApiError(403, "forbidden", "only human/maintainer or planner actors can create plan cards")
    parent_row = None
    if parent_card_id is not None:
        parent_row = _get_card_row(conn, int(parent_card_id))
        if parent_row["board_id"] != board_id:
            raise ApiError(400, "invalid_parent", "parent card must be on the same board")
        if parent_row["kind"] != "epic":
            raise ApiError(400, "parent_must_be_epic", "only epic cards can be parents (max 2 task levels)")
        if parent_row["parent_card_id"] is not None:
            raise ApiError(400, "invalid_parent", "max 2 task levels: epic -> leaf task")
        if kind in ("epic", "plan"):
            raise ApiError(400, "invalid_parent", f"{kind} cards cannot be children")
    if kind in ("epic", "plan") and parent_card_id is not None:
        raise ApiError(400, "invalid_parent", f"{kind} cards cannot have a parent")
    if labels is None:
        labels = []
    if not isinstance(labels, list) or not all(isinstance(x, str) and x.strip() for x in labels):
        raise ApiError(400, "invalid_labels", "labels must be a list of non-empty strings")
    if kind == "plan":
        requested_status = status or "Pending"
        if requested_status != "Pending":
            raise ApiError(400, "invalid_status", "plan cards must be created Pending")
    else:
        requested_status = status or "Backlog"
    if requested_status not in db.STATUSES:
        raise ApiError(400, "invalid_status", f"status must be one of {db.STATUSES}")
    if not privileged:
        if requested_status != "Backlog":
            raise ApiError(403, "forbidden_status", "agents may only create Backlog proposals (promote Backlog via planner/human)")
    if requested_status == "Pending":
        if not acceptance_criteria.strip():
            raise ApiError(400, "missing_acceptance_criteria", "Pending tasks require acceptance_criteria")
        if not verification_instructions.strip():
            raise ApiError(400, "missing_verification_instructions", "Pending tasks require verification_instructions")
        _check_wip(conn, board, "Pending")
    if kind == "epic" and requested_status == "Pending":
        raise ApiError(400, "invalid_status", "epic cards are containers (rollup status derived from children)")
    if sort_key is None:
        row = conn.execute("SELECT COALESCE(MAX(sort_key), 0) AS m FROM cards WHERE board_id=?", (board_id,)).fetchone()
        sort_key = float(row["m"]) + 1.0
    ts = db.now()
    cur = conn.execute(
        """INSERT INTO cards (board_id, parent_card_id, kind, title, description, acceptance_criteria, verification_instructions,
                              status, priority, sort_key, labels, created_by, version, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            board_id,
            parent_card_id,
            kind,
            title,
            description or "",
            acceptance_criteria or "",
            verification_instructions or "",
            requested_status,
            int(priority or 0),
            float(sort_key),
            db.json_dump(labels),
            actor["id"],
            1,
            ts,
            ts,
        ),
    )
    card_id = int(cur.lastrowid)
    row = _get_card_row(conn, card_id)
    _edge_add(conn, "board", board_id, "card", card_id, "contains", actor["id"])
    _edge_add(conn, "actor", actor["id"], "card", card_id, "authored_by", actor["id"])
    if parent_card_id is not None:
        _edge_add(conn, "card", int(parent_card_id), "card", card_id, "parent_of", actor["id"])
    _log_event(conn, card_id=card_id, actor_id=actor["id"], type_="card_created", payload={"title": title, "status": requested_status, "kind": kind, "board_id": board_id})
    _refresh_card_fts(conn, row)
    if parent_card_id is not None:
        _rollup_epic(conn, int(parent_card_id), actor["id"])
    return _card_public(conn, row)


def update_card(conn: sqlite3.Connection, actor: sqlite3.Row, card_id: int, fields: dict[str, Any], *, override_reason: str | None = None) -> dict[str, Any]:
    row = _get_card_row(conn, card_id)
    allowed = {"title", "description", "acceptance_criteria", "verification_instructions", "priority", "sort_key", "labels", "parent_card_id", "result_summary"}
    unknown = set(fields) - allowed
    if unknown:
        raise ApiError(400, "invalid_fields", f"unsupported fields: {sorted(unknown)}")
    if actor["kind"] != "human":
        if row["status"] != "In Progress" or row["owner_id"] != actor["id"] or not row["lease_expires_at"] or row["lease_expires_at"] <= db.now():
            raise ApiError(403, "forbidden", "agents may only edit cards they actively hold In Progress")
        if any(k in fields for k in ("acceptance_criteria", "verification_instructions", "parent_card_id")):
            raise ApiError(403, "forbidden", "acceptance/verification instructions and parent are human-maintainer only")
    updates: dict[str, Any] = {}
    if "title" in fields:
        title = str(fields["title"] or "").strip()
        if not title:
            raise ApiError(400, "invalid_title", "card title cannot be empty")
        updates["title"] = title
    for key in ("description", "acceptance_criteria", "verification_instructions", "result_summary"):
        if key in fields:
            updates[key] = str(fields[key] or "")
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
            prow = _get_card_row(conn, parent)
            if prow["kind"] != "epic" or prow["board_id"] != row["board_id"] or prow["parent_card_id"] is not None or parent == card_id:
                raise ApiError(400, "invalid_parent", "parent must be an epic on the same board (max 2 levels)")
        updates["parent_card_id"] = parent
    if row["status"] in ("Done", "Cancelled", "Promoted") and actor["kind"] != "human":
        raise ApiError(403, "card_terminal", "terminal cards are immutable for non-human actors")
    if not updates:
        return _card_public(conn, row)
    changes: dict[str, Any] = {}
    for key, value in updates.items():
        if value == row[key]:
            continue
        if key in ("description", "acceptance_criteria", "verification_instructions", "result_summary"):
            old = row[key] or ""
            new = str(value or "")
            changes[key] = {
                "from_sha256": hashlib.sha256(old.encode()).hexdigest(),
                "to_sha256": hashlib.sha256(new.encode()).hexdigest(),
                "from_len": len(old),
                "to_len": len(new),
            }
        elif key == "labels":
            changes[key] = {"from": db.json_load(row[key], []), "to": db.json_load(value, [])}
        else:
            changes[key] = {"from": row[key], "to": value}
    updates["updated_at"] = db.now()
    updates["version"] = int(row["version"]) + 1
    sets = ", ".join(f"{k}=?" for k in updates)
    conn.execute(f"UPDATE cards SET {sets} WHERE id=?", list(updates.values()) + [card_id])
    updated = _get_card_row(conn, card_id)
    if any(k in updates for k in ("title", "description", "acceptance_criteria", "verification_instructions", "result_summary")):
        _refresh_card_fts(conn, updated)
    if changes:
        _log_event(
            conn,
            card_id=card_id,
            actor_id=actor["id"],
            type_="card_edited",
            payload={"changes": changes, **({"override": True, "reason": override_reason} if actor["kind"] == "human" and override_reason else {})},
        )
    if "parent_card_id" in updates and row["parent_card_id"] != updated["parent_card_id"]:
        _rollup_epic(conn, row["parent_card_id"], actor["id"])
        _rollup_epic(conn, updated["parent_card_id"], actor["id"])
    return _card_public(conn, updated)


def approve_card(conn: sqlite3.Connection, actor: sqlite3.Row, card_id: int) -> dict[str, Any]:
    _require_human_or_planner(actor)
    row = _get_card_row(conn, card_id)
    if row["status"] != "Backlog":
        raise ApiError(409, "invalid_transition", f"only Backlog cards can be approved (currently {row['status']})")
    if not _is_claimable_kind(row["kind"]):
        raise ApiError(400, "invalid_kind", "only task/bug cards can be approved into Pending")
    if row["parent_card_id"] is not None:
        parent = _get_card_row(conn, int(row["parent_card_id"]))
        if parent["kind"] != "epic":
            raise ApiError(400, "invalid_parent", "invalid parent")
    if not (row["acceptance_criteria"] or "").strip():
        raise ApiError(400, "missing_acceptance_criteria", "acceptance_criteria is required before Pending")
    if not (row["verification_instructions"] or "").strip():
        raise ApiError(400, "missing_verification_instructions", "verification_instructions is required before Pending")
    if not _deps_done(conn, card_id):
        raise ApiError(409, "deps_not_done", "dependencies must be Done before approval")
    board = _get_board_row(conn, row["board_id"])
    _check_wip(conn, board, "Pending", exclude_card_id=card_id)
    conn.execute("UPDATE cards SET status='Pending', next_attempt_at=NULL, updated_at=?, version=version+1 WHERE id=?", (db.now(), card_id))
    _log_event(conn, card_id=card_id, actor_id=actor["id"], type_="state_change", payload={"from": "Backlog", "to": "Pending", "source": "approve"})
    _rollup_epic(conn, row["parent_card_id"], actor["id"])
    return _card_public(conn, _get_card_row(conn, card_id))


# ---------------------------------------------------------------------------
# ideas (seeds for projects and tasks) + project planning


def _get_idea_row(conn: sqlite3.Connection, idea_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM ideas WHERE id=?", (int(idea_id),)).fetchone()
    if row is None:
        raise ApiError(404, "idea_not_found", f"idea {idea_id} not found")
    return row


def _idea_public(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["labels"] = db.json_load(d.get("labels"), [])
    d["author"] = _actor_public(_get_actor_row(conn, d["created_by"])) if d.get("created_by") is not None else None
    return d


def create_idea(
    conn: sqlite3.Connection,
    actor: sqlite3.Row,
    title: str,
    description: str = "",
    *,
    scope: str = "task",
    project_id: int | None = None,
    board_id: int | None = None,
    parent_card_id: int | None = None,
    labels: list[str] | None = None,
    priority: int = 0,
) -> dict[str, Any]:
    """Capture an idea/seed. scope='project' (project_id None => seed for a new project; or an existing project)
    or scope='task' (seed for a task inside project_id, optional board/epic). Any actor may capture ideas."""
    title = (title or "").strip()
    if not title:
        raise ApiError(400, "invalid_title", "idea title is required")
    if scope not in ("project", "task"):
        raise ApiError(400, "invalid_scope", "scope must be 'project' or 'task'")
    if board_id is not None:
        board = _get_board_row(conn, int(board_id))
        if project_id is None:
            project_id = int(board["project_id"])
        elif int(board["project_id"]) != int(project_id):
            raise ApiError(400, "invalid_board", "board does not belong to project")
    if project_id is not None:
        _get_project_row(conn, int(project_id))
    if scope == "task" and project_id is None:
        raise ApiError(400, "missing_project", "task-scoped ideas require project_id (or board_id)")
    if parent_card_id is not None:
        parent = _get_card_row(conn, int(parent_card_id))
        if parent["kind"] != "epic":
            raise ApiError(400, "parent_must_be_epic", "idea parent must be an epic card")
        if project_id is not None:
            pboard = _get_board_row(conn, int(parent["board_id"]))
            if int(pboard["project_id"]) != int(project_id):
                raise ApiError(400, "invalid_parent", "parent epic is not in the same project")
        elif scope == "task":
            raise ApiError(400, "missing_project", "parent epic requires project context")
        if board_id is None:
            board_id = int(parent["board_id"])
    if labels is None:
        labels = []
    if not isinstance(labels, list) or not all(isinstance(x, str) and x.strip() for x in labels):
        raise ApiError(400, "invalid_labels", "labels must be a list of non-empty strings")
    # Duplicate protection for agent-captured ideas: retries/loops must not flood the inbox
    # with the same open idea from the same actor/scope/project/parent.
    if actor["kind"] != "human":
        norm = " ".join(title.casefold().split())
        existing = conn.execute(
            """SELECT * FROM ideas WHERE created_by=? AND status='Open' AND scope=?
               AND COALESCE(project_id,-1)=? AND COALESCE(parent_card_id,-1)=?
               ORDER BY id DESC LIMIT 50""",
            (actor["id"], scope, int(project_id) if project_id is not None else -1, int(parent_card_id) if parent_card_id is not None else -1),
        ).fetchall()
        for r in existing:
            if " ".join((r["title"] or "").casefold().split()) == norm:
                out = _idea_public(conn, r)
                out["deduplicated"] = True
                out["note"] = "existing open idea with the same title returned instead of creating a duplicate"
                return out
    ts = db.now()
    cur = conn.execute(
        """INSERT INTO ideas (scope, project_id, board_id, parent_card_id, title, description, labels, priority, status, created_by, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (scope, int(project_id) if project_id is not None else None, int(board_id) if board_id is not None else None,
         int(parent_card_id) if parent_card_id is not None else None, title, description or "", db.json_dump(labels), int(priority or 0), "Open", actor["id"], ts, ts),
    )
    idea_id = int(cur.lastrowid)
    _edge_add(conn, "actor", actor["id"], "idea", idea_id, "authored_by", actor["id"])
    if project_id is not None:
        _edge_add(conn, "idea", idea_id, "project", int(project_id), "about", actor["id"])
    if board_id is not None:
        _edge_add(conn, "idea", idea_id, "board", int(board_id), "about", actor["id"])
    if parent_card_id is not None:
        _edge_add(conn, "idea", idea_id, "card", int(parent_card_id), "about", actor["id"])
    _fts_set(conn, "idea", idea_id, f"{title}\n{description or ''}")
    _log_event(conn, actor_id=actor["id"], type_="idea_created", payload={"idea_id": idea_id, "title": title, "scope": scope, "project_id": project_id})
    return _idea_public(conn, _get_idea_row(conn, idea_id))


def list_ideas(
    conn: sqlite3.Connection,
    *,
    project_id: int | None = None,
    scope: str | None = None,
    status: str | None = None,
    include_new_projects: bool = False,
    limit: int = 200,
) -> list[dict[str, Any]]:
    where: list[str] = []
    params: list[Any] = []
    if scope is not None:
        if scope not in ("project", "task"):
            raise ApiError(400, "invalid_scope", "scope must be 'project' or 'task'")
        where.append("scope=?")
        params.append(scope)
    if status is not None:
        if status not in IDEA_STATUSES:
            raise ApiError(400, "invalid_status", f"status must be one of {IDEA_STATUSES}")
        where.append("status=?")
        params.append(status)
    if project_id is not None:
        if include_new_projects:
            where.append("(project_id=? OR (scope='project' AND project_id IS NULL))")
            params.append(int(project_id))
        else:
            where.append("project_id=?")
            params.append(int(project_id))
    elif include_new_projects:
        where.append("(scope='project' AND project_id IS NULL)")
    sql = "SELECT * FROM ideas"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY priority DESC, updated_at DESC, id DESC LIMIT ?"
    params.append(max(1, min(int(limit), 1000)))
    return [_idea_public(conn, r) for r in conn.execute(sql, params).fetchall()]


def _idea_comments(conn: sqlite3.Connection, idea_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT cm.*, a.handle AS author_handle, a.display_name AS author_display_name
           FROM idea_comments cm LEFT JOIN actors a ON a.id=cm.author_id WHERE cm.idea_id=? ORDER BY cm.id""",
        (idea_id,),
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["author"] = {"id": r["author_id"], "handle": r["author_handle"], "display_name": r["author_display_name"]} if r["author_id"] is not None else None
        out.append(d)
    return out


def get_idea_detail(conn: sqlite3.Connection, idea_id: int) -> dict[str, Any]:
    row = _get_idea_row(conn, idea_id)
    idea = _idea_public(conn, row)
    if idea.get("project_id") is not None:
        try:
            p = _get_project_row(conn, int(idea["project_id"]))
            idea["project"] = {"id": p["id"], "name": p["name"], "slug": p["slug"]}
        except ApiError:
            idea["project"] = None
    else:
        idea["project"] = None
    if idea.get("promoted_type") and idea.get("promoted_id"):
        idea["promoted"] = _node_label(conn, "project" if idea["promoted_type"] == "project" else "card", int(idea["promoted_id"]))
    else:
        idea["promoted"] = None
    # Provenance: every card derived from / promoted out of this idea (supports idea -> many tasks).
    card_ids: list[int] = []
    for r in conn.execute("SELECT src_id FROM edges WHERE src_type='card' AND dst_type='idea' AND dst_id=? AND kind IN ('promoted_from','derived_from') ORDER BY id", (idea_id,)).fetchall():
        cid = int(r["src_id"])
        if cid not in card_ids:
            card_ids.append(cid)
    for r in conn.execute("SELECT dst_id FROM edges WHERE src_type='idea' AND src_id=? AND dst_type='card' AND kind IN ('promoted_to','derived_from') ORDER BY id", (idea_id,)).fetchall():
        cid = int(r["dst_id"])
        if cid not in card_ids:
            card_ids.append(cid)
    linked_cards = []
    for cid in card_ids:
        try:
            row_c = _get_card_row(conn, cid)
        except ApiError:
            continue
        linked_cards.append(_card_public(conn, row_c))
    idea["promoted_tasks"] = [c for c in linked_cards if c.get("kind") != "plan"]
    idea["plan_cards"] = [c for c in linked_cards if c.get("kind") == "plan"]
    edges_out = conn.execute("SELECT * FROM edges WHERE src_type='idea' AND src_id=? ORDER BY id", (idea_id,)).fetchall()
    edges_in = conn.execute("SELECT * FROM edges WHERE dst_type='idea' AND dst_id=? ORDER BY id", (idea_id,)).fetchall()
    idea["edges"] = {
        "outgoing": [dict(_edge_public(conn, e), node=_node_label(conn, e["dst_type"], int(e["dst_id"]))) for e in edges_out],
        "incoming": [dict(_edge_public(conn, e), node=_node_label(conn, e["src_type"], int(e["src_id"]))) for e in edges_in],
    }
    idea["comments"] = _idea_comments(conn, idea_id)
    return idea


def update_idea(conn: sqlite3.Connection, actor: sqlite3.Row, idea_id: int, fields: dict[str, Any]) -> dict[str, Any]:
    row = _get_idea_row(conn, idea_id)
    if actor["kind"] != "human" and not _is_planner(actor) and row["created_by"] != actor["id"]:
        raise ApiError(403, "forbidden", "only the idea author, a planner, or a human can edit an idea")
    if row["status"] != "Open":
        raise ApiError(409, "invalid_state", f"idea is {row['status']} and cannot be edited")
    allowed = {"title", "description", "labels", "priority"}
    unknown = set(fields) - allowed
    if unknown:
        raise ApiError(400, "invalid_fields", f"unsupported fields: {sorted(unknown)}")
    updates: dict[str, Any] = {}
    if "title" in fields:
        title = str(fields["title"] or "").strip()
        if not title:
            raise ApiError(400, "invalid_title", "idea title cannot be empty")
        updates["title"] = title
    if "description" in fields:
        updates["description"] = str(fields["description"] or "")
    if "labels" in fields:
        labels = fields["labels"]
        if not isinstance(labels, list) or not all(isinstance(x, str) and x.strip() for x in labels):
            raise ApiError(400, "invalid_labels", "labels must be a list of non-empty strings")
        updates["labels"] = db.json_dump(labels)
    if "priority" in fields:
        updates["priority"] = int(fields["priority"] or 0)
    if not updates:
        return _idea_public(conn, row)
    updates["updated_at"] = db.now()
    sets = ", ".join(f"{k}=?" for k in updates)
    conn.execute(f"UPDATE ideas SET {sets} WHERE id=?", list(updates.values()) + [idea_id])
    updated = _get_idea_row(conn, idea_id)
    _fts_set(conn, "idea", idea_id, f"{updated['title']}\n{updated['description'] or ''}")
    return _idea_public(conn, updated)


def add_idea_comment(conn: sqlite3.Connection, actor: sqlite3.Row, idea_id: int, body: str, reply_to: int | None = None) -> dict[str, Any]:
    _get_idea_row(conn, idea_id)
    body = (body or "").strip()
    if not body:
        raise ApiError(400, "invalid_body", "comment body is required")
    if reply_to is not None:
        parent = conn.execute("SELECT id, idea_id FROM idea_comments WHERE id=?", (int(reply_to),)).fetchone()
        if parent is None or int(parent["idea_id"]) != int(idea_id):
            raise ApiError(400, "invalid_reply_to", "reply_to must reference a comment on the same idea")
    cur = conn.execute("INSERT INTO idea_comments (idea_id, author_id, reply_to, body, created_at) VALUES (?,?,?,?,?)", (idea_id, actor["id"], reply_to, body, db.now()))
    comment_id = int(cur.lastrowid)
    _edge_add(conn, "idea_comment", comment_id, "idea", idea_id, "discusses", actor["id"])
    _edge_add(conn, "actor", actor["id"], "idea_comment", comment_id, "authored_by", actor["id"])
    if reply_to is not None:
        _edge_add(conn, "idea_comment", comment_id, "idea_comment", int(reply_to), "replies_to", actor["id"])
    _fts_set(conn, "idea_comment", comment_id, body)
    row = conn.execute(
        "SELECT cm.*, a.handle AS author_handle, a.display_name AS author_display_name FROM idea_comments cm LEFT JOIN actors a ON a.id=cm.author_id WHERE cm.id=?",
        (comment_id,),
    ).fetchone()
    d = dict(row)
    d["author"] = {"id": row["author_id"], "handle": row["author_handle"], "display_name": row["author_display_name"]}
    return d


def dismiss_idea(conn: sqlite3.Connection, actor: sqlite3.Row, idea_id: int, reason: str = "") -> dict[str, Any]:
    row = _get_idea_row(conn, idea_id)
    if actor["kind"] != "human" and not _is_planner(actor) and row["created_by"] != actor["id"]:
        raise ApiError(403, "forbidden", "only the idea author, a planner, or a human can dismiss an idea")
    if row["status"] != "Open":
        raise ApiError(409, "invalid_state", f"idea is already {row['status']}")
    conn.execute("UPDATE ideas SET status='Dismissed', updated_at=? WHERE id=?", (db.now(), idea_id))
    _log_event(conn, actor_id=actor["id"], type_="idea_dismissed", payload={"idea_id": idea_id, "reason": reason})
    return _idea_public(conn, _get_idea_row(conn, idea_id))


def create_plan_request(conn: sqlite3.Connection, actor: sqlite3.Row, project_id: int, *, title: str | None = None, description: str | None = None) -> dict[str, Any]:
    """Request planning for a project: ensures a board and creates a kind='plan' card (Pending) on it."""
    _require_human_or_planner(actor)
    project = _get_project_row(conn, int(project_id))
    boards = list_boards(conn, int(project_id))
    if not boards:
        board = create_board(conn, actor, int(project_id), "Main", description="Default project board")
        boards = [board]
    board_id = int(boards[0]["id"])
    # reuse an existing active plan card if present
    active = conn.execute(
        """SELECT c.* FROM cards c JOIN boards b ON b.id=c.board_id
           WHERE b.project_id=? AND c.kind='plan' AND c.status NOT IN ('Done','Cancelled') ORDER BY c.id DESC LIMIT 1""",
        (int(project_id),),
    ).fetchone()
    if active is not None:
        return {"plan_card": _card_public(conn, active), "created": False, "board_id": int(active["board_id"]), "project_id": int(project_id)}
    desc = description or (
        f"Create an actionable project plan for '{project['name']}'.\n\nProject description:\n{project['description'] or '(none)'}\n\n"
        f"Repository: {project['repo_path'] or project['repo_url'] or '(none)'} (base branch {project['base_branch']})\n"
        f"Test command: {project['test_command'] or '(none)'}\nProtected paths: {', '.join(db.json_load(project['protected_paths'], [])) or '(none)'}\n\n"
        "Inspect the repository/workspace and existing cards, then create optional epics and leaf tasks with concrete acceptance criteria and verification instructions, priorities and dependencies. Do not write code."
    )
    card = create_card(
        conn,
        actor,
        board_id,
        title or f"Plan project: {project['name']}",
        kind="plan",
        description=desc,
        acceptance_criteria=PLAN_ACCEPTANCE,
        verification_instructions=PLAN_VERIFICATION,
        status="Pending",
        priority=10,
        labels=["planning"],
    )
    _edge_add(conn, "card", int(card["id"]), "project", int(project_id), "plan_for", actor["id"])
    _log_event(conn, card_id=int(card["id"]), actor_id=actor["id"], type_="plan_requested", payload={"project_id": int(project_id), "autonomy": str(project["autonomy"]), "plan_requires_approval": bool(project["plan_requires_approval"])})
    return {"plan_card": card, "created": True, "board_id": board_id, "project_id": int(project_id)}


def create_idea_plan_request(conn: sqlite3.Connection, actor: sqlite3.Row, idea_id: int, *, title: str | None = None, description: str | None = None) -> dict[str, Any]:
    """Ask a planner to turn an Open project-scoped idea into tasks: creates a kind='plan' card on the
    idea's project board linked to the idea (derived_from). Idempotent while an active plan card for the
    idea exists. A human or planner can request it; the planner loop also calls this for unplanned ideas."""
    _require_human_or_planner(actor)
    idea = _get_idea_row(conn, idea_id)
    if idea["status"] != "Open":
        raise ApiError(409, "invalid_state", f"idea is {idea['status']} and cannot be planned")
    project_id = idea["project_id"]
    if project_id is None:
        raise ApiError(400, "missing_project", "idea planning requires an idea scoped to an existing project (promote new-project ideas to a project instead)")
    project = _get_project_row(conn, int(project_id))
    if int(project["paused"] or 0) == 1:
        raise ApiError(409, "project_paused", f"project '{project['name']}' is paused; resume it before planning")
    active = conn.execute(
        """SELECT c.* FROM cards c JOIN edges e ON e.src_type='card' AND e.src_id=c.id AND e.dst_type='idea' AND e.dst_id=? AND e.kind='derived_from'
           WHERE c.kind='plan' AND c.status NOT IN ('Done','Cancelled') ORDER BY c.id DESC LIMIT 1""",
        (int(idea_id),),
    ).fetchone()
    if active is not None:
        return {"plan_card": _card_public(conn, active), "created": False, "board_id": int(active["board_id"]), "project_id": int(project_id), "idea_id": int(idea_id)}
    boards = list_boards(conn, int(project_id))
    if not boards:
        board = create_board(conn, actor, int(project_id), "Main", description="Default project board")
        boards = [board]
    board_id = int(boards[0]["id"])
    idea_comments = _idea_comments(conn, int(idea_id))
    comment_text = "\n".join(f"- {c.get('author', {}).get('handle', '?')}: {c.get('body', '')}" for c in idea_comments[-10:])
    desc = description or (
        f"Plan the idea '{idea['title']}' into concrete tasks for project '{project['name']}'.\n\n"
        f"Idea description:\n{idea['description'] or '(none)'}\n\n"
        + (f"Idea discussion:\n{comment_text}\n\n" if comment_text else "")
        + f"Project description:\n{project['description'] or '(none)'}\n\n"
        "Use board_split_idea (preferred for multiple tasks) or board_promote_idea to turn this idea into one or more leaf tasks with "
        "acceptance_criteria and verification_instructions, linked to the idea with provenance edges; add any other follow-up tasks needed. "
        "Do not write code."
    )
    card = create_card(
        conn,
        actor,
        board_id,
        title or f"Plan idea: {idea['title']}",
        kind="plan",
        description=desc,
        acceptance_criteria=PLAN_ACCEPTANCE,
        verification_instructions=PLAN_VERIFICATION,
        status="Pending",
        priority=max(10, int(idea["priority"] or 0)),
        labels=["planning", "idea"],
    )
    _edge_add(conn, "card", int(card["id"]), "project", int(project_id), "plan_for", actor["id"])
    _edge_add(conn, "card", int(card["id"]), "idea", int(idea_id), "derived_from", actor["id"])
    _log_event(conn, card_id=int(card["id"]), actor_id=actor["id"], type_="idea_plan_requested", payload={"idea_id": int(idea_id), "project_id": int(project_id), "board_id": board_id})
    return {"plan_card": card, "created": True, "board_id": board_id, "project_id": int(project_id), "idea_id": int(idea_id)}


def promote_idea(
    conn: sqlite3.Connection,
    actor: sqlite3.Row,
    idea_id: int,
    *,
    target: str | None = None,
    title: str | None = None,
    description: str | None = None,
    acceptance_criteria: str = "",
    verification_instructions: str = "",
    priority: int = 0,
    labels: list[str] | None = None,
    board_id: int | None = None,
    parent_card_id: int | None = None,
    project_fields: dict[str, Any] | None = None,
    request_plan: bool = True,
    rationale: str = "",
    source_card_id: int | None = None,
    safe_repo_roots: list[str] | None = None,
) -> dict[str, Any]:
    """Promote an idea seed: target='task' creates a linked Pending task; target='project' creates a linked
    project (+ default board + plan card when request_plan). Allowed for humans and planner actors."""
    _require_human_or_planner(actor)
    idea = _get_idea_row(conn, idea_id)
    if idea["status"] != "Open":
        raise ApiError(409, "invalid_state", f"idea is {idea['status']} and cannot be promoted")
    if target is None:
        target = "project" if (idea["scope"] == "project" and idea["project_id"] is None) else "task"
    if target not in ("project", "task"):
        raise ApiError(400, "invalid_target", "target must be 'project' or 'task'")
    ts = db.now()
    if target == "project":
        fields = dict(project_fields or {})
        name = str(fields.get("name") or title or idea["title"]).strip()
        if not name:
            raise ApiError(400, "invalid_name", "project name is required")
        project = create_project(
            conn,
            actor,
            name,
            slug=fields.get("slug"),
            description=str(fields.get("description") or description or idea["description"] or ""),
            repo_path=str(fields.get("repo_path") or ""),
            repo_url=str(fields.get("repo_url") or ""),
            base_branch=str(fields.get("base_branch") or "main"),
            setup_command=str(fields.get("setup_command") or ""),
            test_command=str(fields.get("test_command") or ""),
            lint_command=str(fields.get("lint_command") or ""),
            protected_paths=fields.get("protected_paths"),
            merge_target=str(fields.get("merge_target") or "main"),
            default_model=str(fields.get("default_model") or ""),
            default_tools=fields.get("default_tools"),
            safe_repo_roots=safe_repo_roots,
        )
        board = create_board(conn, actor, int(project["id"]), str(fields.get("board_name") or "Main"), description="Default project board")
        _edge_add(conn, "project", int(project["id"]), "idea", idea_id, "promoted_from", actor["id"])
        _edge_add(conn, "idea", idea_id, "project", int(project["id"]), "promoted_to", actor["id"])
        conn.execute(
            "UPDATE ideas SET status='Promoted', promoted_type='project', promoted_id=?, updated_at=? WHERE id=?",
            (int(project["id"]), ts, idea_id),
        )
        _log_event(conn, actor_id=actor["id"], type_="idea_promoted", payload={"idea_id": idea_id, "target": "project", "project_id": int(project["id"]), "rationale": rationale or ""})
        out: dict[str, Any] = {"idea": _idea_public(conn, _get_idea_row(conn, idea_id)), "project": project, "board": board, "plan_card": None}
        if request_plan:
            plan = create_plan_request(conn, actor, int(project["id"]))
            out["plan_card"] = plan["plan_card"]
            _edge_add(conn, "card", int(plan["plan_card"]["id"]), "idea", idea_id, "derived_from", actor["id"])
        return out
    # target == task
    project_id = idea["project_id"]
    if project_id is None:
        raise ApiError(400, "missing_project", "task promotion requires an idea scoped to an existing project")
    if not acceptance_criteria.strip():
        raise ApiError(400, "missing_acceptance_criteria", "promotion requires acceptance_criteria")
    if not verification_instructions.strip():
        raise ApiError(400, "missing_verification_instructions", "promotion requires verification_instructions")
    project_row = _get_project_row(conn, int(project_id))
    if board_id is None and idea["board_id"] is not None:
        board_id = int(idea["board_id"])
    if board_id is None:
        boards = list_boards(conn, int(project_id))
        if not boards:
            raise ApiError(409, "no_board", "project has no board; create one first")
        board_id = int(boards[0]["id"])
    status = "Pending"
    if actor["kind"] != "human" and bool(project_row["plan_requires_approval"]):
        status = "Backlog"  # supervised policy: planner proposes Backlog tasks for human approval
    task = create_card(
        conn,
        actor,
        int(board_id),
        (title or idea["title"]).strip(),
        kind="task",
        parent_card_id=parent_card_id if parent_card_id is not None else idea["parent_card_id"],
        description=description if description is not None else (idea["description"] or ""),
        acceptance_criteria=acceptance_criteria,
        verification_instructions=verification_instructions,
        status=status,
        priority=priority if priority else int(idea["priority"] or 0),
        labels=labels if labels is not None else db.json_load(idea["labels"], []),
    )
    _edge_add(conn, "card", int(task["id"]), "idea", idea_id, "promoted_from", actor["id"])
    _edge_add(conn, "idea", idea_id, "card", int(task["id"]), "promoted_to", actor["id"])
    if source_card_id is not None:
        _edge_add(conn, "card", int(task["id"]), "card", int(source_card_id), "planned_by", actor["id"])
    conn.execute("UPDATE ideas SET status='Promoted', promoted_type='task', promoted_id=?, updated_at=? WHERE id=?", (int(task["id"]), ts, idea_id))
    _log_event(conn, card_id=int(task["id"]), actor_id=actor["id"], type_="promoted_from", payload={"idea_id": idea_id, "rationale": rationale or ""})
    _log_event(conn, actor_id=actor["id"], type_="idea_promoted", payload={"idea_id": idea_id, "target": "task", "task_id": int(task["id"]), "rationale": rationale or ""})
    return {"idea": _idea_public(conn, _get_idea_row(conn, idea_id)), "task": task}


def split_idea(
    conn: sqlite3.Connection,
    actor: sqlite3.Row,
    idea_id: int,
    tasks: list[dict[str, Any]],
    *,
    board_id: int | None = None,
    parent_card_id: int | None = None,
    rationale: str = "",
    source_card_id: int | None = None,
    max_tasks: int = MAX_PLAN_SIZE_DEFAULT,
    safe_repo_roots: list[str] | None = None,
) -> dict[str, Any]:
    """Split one Open idea into multiple linked task cards (idea -> tasks provenance).
    Each task requires title + acceptance_criteria + verification_instructions. Honors the project
    supervised policy (planner-created tasks go Backlog when plan_requires_approval is true), reuses
    existing same-title cards (dedupe) and enforces a maximum number of tasks per split."""
    _require_human_or_planner(actor)
    idea = _get_idea_row(conn, idea_id)
    if idea["status"] != "Open":
        raise ApiError(409, "invalid_state", f"idea is {idea['status']} and cannot be split")
    if not isinstance(tasks, list) or not tasks:
        raise ApiError(400, "invalid_tasks", "tasks must be a non-empty list")
    limit = max(1, int(max_tasks or MAX_PLAN_SIZE_DEFAULT))
    if len(tasks) > limit:
        raise ApiError(400, "too_many_tasks", f"split supports at most {limit} tasks (got {len(tasks)})")
    project_id = idea["project_id"]
    if project_id is None:
        raise ApiError(400, "missing_project", "splitting an idea requires an idea scoped to an existing project")
    project = _get_project_row(conn, int(project_id))
    if board_id is None and idea["board_id"] is not None:
        board_id = int(idea["board_id"])
    if board_id is None:
        boards = list_boards(conn, int(project_id))
        if not boards:
            raise ApiError(409, "no_board", "project has no board; create one first")
        board_id = int(boards[0]["id"])
    board = _get_board_row(conn, int(board_id))
    if int(board["project_id"]) != int(project_id):
        raise ApiError(400, "invalid_board", "board does not belong to the idea's project")
    default_parent = parent_card_id if parent_card_id is not None else idea["parent_card_id"]
    # Validate all specs before creating anything (atomic split).
    cleaned: list[dict[str, Any]] = []
    for idx, spec in enumerate(tasks):
        if not isinstance(spec, dict):
            raise ApiError(400, "invalid_tasks", f"task #{idx + 1} must be an object")
        t = str(spec.get("title") or "").strip()
        if not t:
            raise ApiError(400, "invalid_title", f"task #{idx + 1} requires a title")
        ac = str(spec.get("acceptance_criteria") or "").strip()
        vi = str(spec.get("verification_instructions") or "").strip()
        if not ac:
            raise ApiError(400, "missing_acceptance_criteria", f"task '{t}' requires acceptance_criteria")
        if not vi:
            raise ApiError(400, "missing_verification_instructions", f"task '{t}' requires verification_instructions")
        p = spec.get("parent_card_id", default_parent)
        if p is not None:
            p = int(p)
            prow = _get_card_row(conn, p)
            if prow["kind"] != "epic" or int(prow["board_id"]) != int(board_id):
                raise ApiError(400, "invalid_parent", f"task '{t}' parent must be an epic on the same board")
        labels = spec.get("labels")
        if labels is not None and (not isinstance(labels, list) or not all(isinstance(x, str) and x.strip() for x in labels)):
            raise ApiError(400, "invalid_labels", f"task '{t}' labels must be a list of non-empty strings")
        cleaned.append({
            "title": t,
            "description": str(spec.get("description") or ""),
            "acceptance_criteria": ac,
            "verification_instructions": vi,
            "parent_card_id": p,
            "priority": int(spec.get("priority") or 0),
            "labels": labels,
            "status": str(spec.get("status") or "Pending"),
        })
    force_backlog = actor["kind"] != "human" and bool(project["plan_requires_approval"])
    ts = db.now()
    created: list[dict[str, Any]] = []
    reused: list[dict[str, Any]] = []
    for spec in cleaned:
        status = spec["status"]
        if status not in ("Pending", "Backlog"):
            raise ApiError(400, "invalid_status", "split tasks must be Pending or Backlog")
        if force_backlog:
            status = "Backlog"
        # dedupe: reuse an existing same-title non-cancelled task/bug on this board
        norm = " ".join(spec["title"].lower().split())
        existing = None
        for r in conn.execute("SELECT * FROM cards WHERE board_id=? AND kind IN ('task','bug') AND status != 'Cancelled' ORDER BY id", (int(board_id),)).fetchall():
            if " ".join((r["title"] or "").strip().lower().split()) == norm:
                existing = r
                break
        is_new = existing is None
        if existing is not None:
            card = _card_public(conn, existing)
            reused.append(card)
        else:
            card = create_card(
                conn,
                actor,
                int(board_id),
                spec["title"],
                kind="task",
                parent_card_id=spec["parent_card_id"],
                description=spec["description"],
                acceptance_criteria=spec["acceptance_criteria"],
                verification_instructions=spec["verification_instructions"],
                status=status,
                priority=spec["priority"] or int(idea["priority"] or 0),
                labels=spec["labels"] if spec["labels"] is not None else db.json_load(idea["labels"], []),
            )
            created.append(card)
        cid = int(card["id"])
        _edge_add(conn, "card", cid, "idea", idea_id, "promoted_from", actor["id"])
        _edge_add(conn, "idea", idea_id, "card", cid, "promoted_to", actor["id"])
        if source_card_id is not None and is_new:
            _edge_add(conn, "card", cid, "card", int(source_card_id), "planned_by", actor["id"])
        _log_event(conn, card_id=cid, actor_id=actor["id"], type_="promoted_from", payload={"idea_id": idea_id, "split": True, "rationale": rationale or ""})
    task_ids = [int(c["id"]) for c in (created + reused)]
    conn.execute(
        "UPDATE ideas SET status='Promoted', promoted_type='tasks', promoted_id=?, updated_at=? WHERE id=?",
        (task_ids[0], ts, idea_id),
    )
    _log_event(conn, actor_id=actor["id"], type_="idea_split", payload={"idea_id": idea_id, "task_ids": task_ids, "created": len(created), "reused": len(reused), "rationale": rationale or ""})
    _log_event(conn, actor_id=actor["id"], type_="idea_promoted", payload={"idea_id": idea_id, "target": "tasks", "task_ids": task_ids, "rationale": rationale or ""})
    detail = get_idea_detail(conn, idea_id)
    return {"idea": detail, "tasks": created + reused, "created": created, "reused": reused}


def block_card(conn: sqlite3.Connection, actor: sqlite3.Row, card_id: int, reason: str = "") -> dict[str, Any]:
    row = _get_card_row(conn, card_id)
    if actor["kind"] != "human":
        active_work = row["owner_id"] == actor["id"] and row["lease_expires_at"] and row["lease_expires_at"] > db.now()
        if not active_work:
            raise ApiError(403, "forbidden", "only the active owner or a human can block a card")
    if row["status"] in ("Done", "Cancelled", "Promoted"):
        raise ApiError(409, "invalid_transition", "terminal cards cannot be blocked")
    now = db.now()
    conn.execute(
        "UPDATE cards SET status='Blocked', owner_id=NULL, lease_expires_at=NULL, claim_token_hash=NULL, review_owner_id=NULL, review_lease_expires_at=NULL, review_claim_token_hash=NULL, updated_at=?, version=version+1 WHERE id=?",
        (now, card_id),
    )
    _log_event(conn, card_id=card_id, actor_id=actor["id"], type_="blocked", payload={"from": row["status"], "reason": reason})
    _log_event(conn, card_id=card_id, actor_id=actor["id"], type_="state_change", payload={"from": row["status"], "to": "Blocked", "source": "block"})
    _rollup_epic(conn, row["parent_card_id"], actor["id"])
    return _card_public(conn, _get_card_row(conn, card_id))


def unblock_card(conn: sqlite3.Connection, actor: sqlite3.Row, card_id: int, reason: str = "") -> dict[str, Any]:
    _require_human(actor)
    row = _get_card_row(conn, card_id)
    if row["status"] != "Blocked":
        raise ApiError(409, "invalid_transition", f"card is not Blocked (currently {row['status']})")
    target = "Pending" if (row["acceptance_criteria"] or "").strip() and (row["verification_instructions"] or "").strip() else "Backlog"
    conn.execute("UPDATE cards SET status=?, next_attempt_at=NULL, updated_at=?, version=version+1 WHERE id=?", (target, db.now(), card_id))
    _log_event(conn, card_id=card_id, actor_id=actor["id"], type_="state_change", payload={"from": "Blocked", "to": target, "source": "unblock", "reason": reason})
    _rollup_epic(conn, row["parent_card_id"], actor["id"])
    return _card_public(conn, _get_card_row(conn, card_id))


def cancel_card(conn: sqlite3.Connection, actor: sqlite3.Row, card_id: int, reason: str = "") -> dict[str, Any]:
    row = _get_card_row(conn, card_id)
    if actor["kind"] != "human":
        active = (row["owner_id"] == actor["id"] and row["lease_expires_at"] and row["lease_expires_at"] > db.now())
        if not active:
            raise ApiError(403, "forbidden", "only the active owner or a human can cancel a card")
    if row["status"] in ("Done", "Cancelled"):
        raise ApiError(409, "invalid_transition", f"card is already {row['status']}")
    now = db.now()
    conn.execute(
        "UPDATE cards SET status='Cancelled', owner_id=NULL, lease_expires_at=NULL, claim_token_hash=NULL, review_owner_id=NULL, review_lease_expires_at=NULL, review_claim_token_hash=NULL, updated_at=?, version=version+1 WHERE id=?",
        (now, card_id),
    )
    _log_event(conn, card_id=card_id, actor_id=actor["id"], type_="state_change", payload={"from": row["status"], "to": "Cancelled", "source": "cancel", "reason": reason})
    _rollup_epic(conn, row["parent_card_id"], actor["id"])
    return _card_public(conn, _get_card_row(conn, card_id))


def override_status(conn: sqlite3.Connection, actor: sqlite3.Row, card_id: int, status: str, reason: str) -> dict[str, Any]:
    _require_human(actor)
    if not (reason or "").strip():
        raise ApiError(400, "missing_reason", "human override requires a reason")
    if status not in db.STATUSES:
        raise ApiError(400, "invalid_status", f"status must be one of {db.STATUSES}")
    row = _get_card_row(conn, card_id)
    now = db.now()
    verification_id = None
    if status == "Done":
        cur = conn.execute(
            "INSERT INTO verifications (card_id, reviewer_actor_id, review_attempt_id, result, evidence, created_at) VALUES (?,?,?,?,?,?)",
            (card_id, actor["id"], None, "override", f"Human override by {actor['handle']}: {reason}", now),
        )
        verification_id = int(cur.lastrowid)
        _edge_add(conn, "verification", verification_id, "card", card_id, "verification_of", actor["id"])
        _edge_add(conn, "actor", actor["id"], "verification", verification_id, "verified_by", actor["id"])
        conn.execute(
            "UPDATE cards SET status=?, verified_by=?, verified_at=?, verification_result='override', verification_note=?, owner_id=NULL, lease_expires_at=NULL, claim_token_hash=NULL, review_owner_id=NULL, review_lease_expires_at=NULL, review_claim_token_hash=NULL, next_attempt_at=NULL, updated_at=?, version=version+1 WHERE id=?",
            (status, actor["id"], now, f"override: {reason}", now, card_id),
        )
    else:
        conn.execute(
            "UPDATE cards SET status=?, verified_by=NULL, verified_at=NULL, verification_result=NULL, verification_note=NULL, owner_id=NULL, lease_expires_at=NULL, claim_token_hash=NULL, review_owner_id=NULL, review_lease_expires_at=NULL, review_claim_token_hash=NULL, next_attempt_at=NULL, updated_at=?, version=version+1 WHERE id=?",
            (status, now, card_id),
        )
    payload = {"from": row["status"], "to": status, "override": True, "reason": reason}
    if verification_id:
        payload["verification_id"] = verification_id
    _log_event(conn, card_id=card_id, actor_id=actor["id"], type_="state_change", payload=payload)
    _rollup_epic(conn, row["parent_card_id"], actor["id"])
    return _card_public(conn, _get_card_row(conn, card_id))


# ---------------------------------------------------------------------------
# claims: work / review / improvement


def _validate_lease(lease_seconds: float) -> float:
    try:
        lease = float(lease_seconds)
    except (TypeError, ValueError):
        raise ApiError(400, "invalid_lease", "lease_seconds must be a number")
    if lease < 10 or lease > 604800:
        raise ApiError(400, "invalid_lease", "lease_seconds must be between 10 and 604800")
    return lease



def _expire_running_attempts(conn: sqlite3.Connection, card_id: int, kinds: tuple[str, ...], now: float) -> None:
    placeholders = ",".join("?" for _ in kinds)
    conn.execute(
        f"UPDATE attempts SET status='failed', ended_at=?, summary=COALESCE(summary,'lease expired'), error='lease_expired' WHERE card_id=? AND status='running' AND kind IN ({placeholders})",
        (now, card_id, *kinds),
    )


MAX_WORK_ATTEMPTS = 5


def _reap_card_expired_work_lease(conn: sqlite3.Connection, row: sqlite3.Row, now: float) -> bool:
    """If a card is In Progress with an expired owner lease, release it back to Pending and fail the stale attempt."""
    if row["status"] != "In Progress" or row["owner_id"] is None:
        return False
    lease = row["lease_expires_at"]
    if lease is not None and lease > now:
        return False
    _expire_running_attempts(conn, int(row["id"]), ("work", "improvement"), now)
    conn.execute(
        "UPDATE cards SET status='Pending', owner_id=NULL, lease_expires_at=NULL, claim_token_hash=NULL, updated_at=?, version=version+1 WHERE id=?",
        (now, int(row["id"])),
    )
    _log_event(conn, card_id=int(row["id"]), actor_id=row["owner_id"], type_="lease_expired", payload={"previous_status": "In Progress", "to": "Pending"})
    _log_event(conn, card_id=int(row["id"]), actor_id=row["owner_id"], type_="state_change", payload={"from": "In Progress", "to": "Pending", "source": "lease_expired"})
    _rollup_epic(conn, row["parent_card_id"], row["owner_id"])
    return True


def reap_expired_claims(conn: sqlite3.Connection) -> dict[str, int]:
    """Release cards whose work/review leases expired (dead workers / crashed attempts). Safe to call periodically."""
    now = db.now()
    released_work = 0
    released_review = 0
    with db.transaction(conn):
        rows = conn.execute("SELECT * FROM cards WHERE status='In Progress' AND owner_id IS NOT NULL").fetchall()
        for row in rows:
            if _reap_card_expired_work_lease(conn, row, now):
                released_work += 1
        review_rows = conn.execute("SELECT * FROM cards WHERE status='Pending Review' AND review_owner_id IS NOT NULL").fetchall()
        for row in review_rows:
            lease = row["review_lease_expires_at"]
            if lease is not None and lease > now:
                continue
            _expire_running_attempts(conn, int(row["id"]), ("review",), now)
            conn.execute(
                "UPDATE cards SET review_owner_id=NULL, review_lease_expires_at=NULL, review_claim_token_hash=NULL, updated_at=?, version=version+1 WHERE id=?",
                (now, int(row["id"])),
            )
            _log_event(conn, card_id=int(row["id"]), actor_id=row["review_owner_id"], type_="review_release", payload={"source": "lease_expired"})
            released_review += 1
    return {"released_work": released_work, "released_review": released_review}


def claim_card(
    conn: sqlite3.Connection,
    actor: sqlite3.Row,
    card_id: int,
    lease_seconds: float = 1800,
    *,
    session_id: str | None = None,
    runner: str | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    lease = _validate_lease(lease_seconds)
    with db.transaction(conn):
        row = _get_card_row(conn, card_id)
        if row["status"] == "In Progress" and row["owner_id"] is not None:
            # expired work lease: reap and allow the claim to proceed
            if _reap_card_expired_work_lease(conn, row, db.now()):
                row = _get_card_row(conn, card_id)
        if row["status"] != "Pending":
            raise ApiError(409, "invalid_transition", f"only Pending tasks can be claimed (currently {row['status']})")
        if row["kind"] == "plan":
            if not _is_planner(actor):
                raise ApiError(409, "not_claimable", "plan cards can only be claimed by planner agents")
        elif not _is_claimable_kind(row["kind"]):
            raise ApiError(409, "not_claimable", f"{row['kind']} cards are not claimable")
        if row["parent_card_id"] is not None:
            parent = _get_card_row(conn, int(row["parent_card_id"]))
            if parent["kind"] != "epic":
                raise ApiError(400, "invalid_parent", "invalid parent")
        if not _deps_done(conn, card_id):
            raise ApiError(409, "not_ready", "dependencies are not Done", {"blockers": [b for b in _blockers(conn, card_id) if not b["done"]]})
        if not (row["acceptance_criteria"] or "").strip() or not (row["verification_instructions"] or "").strip():
            raise ApiError(409, "not_ready", "task requires acceptance_criteria and verification_instructions")
        now = db.now()
        if row["owner_id"] is not None and row["lease_expires_at"] and row["lease_expires_at"] > now:
            raise ApiError(409, "card_claimed", "card is actively claimed", {"owner_id": row["owner_id"], "lease_expires_at": row["lease_expires_at"]})
        if actor["kind"] != "human":
            if row["kind"] != "plan":
                if actor["id"] == row["created_by"]:
                    raise ApiError(403, "not_fresh_builder", "builder must be a fresh agent (not the creator)")
                # A card in Pending only has failed/released prior attempts. Fresh builders are preferred,
                # but a builder with only failed attempts may retry (prevents deadlock with a bounded pool).
                prior_succeeded = conn.execute(
                    "SELECT COUNT(*) FROM attempts WHERE card_id=? AND actor_id=? AND kind IN ('work','improvement') AND status='succeeded'", (card_id, actor["id"])
                ).fetchone()[0]
                if int(prior_succeeded) > 0:
                    raise ApiError(403, "not_fresh_builder", "builder already completed a work attempt on this card")
        if row["next_attempt_at"] is not None and float(row["next_attempt_at"]) > now:
            remaining = max(1, int(math.ceil(float(row["next_attempt_at"]) - now)))
            raise ApiError(429, "retry_backoff", f"card is in retry backoff after a failed attempt; retry in {remaining}s", {"next_attempt_at": float(row["next_attempt_at"]), "retry_after_seconds": remaining})
        board = _get_board_row(conn, row["board_id"])
        project = _get_project_row(conn, int(board["project_id"]))
        if int(project["paused"] or 0) == 1:
            raise ApiError(409, "project_paused", f"project '{project['name']}' is paused; resume it before claiming work")
        budget = int(project["token_budget"] or 0)
        if budget > 0:
            spent = int(conn.execute(
                """SELECT COALESCE(SUM(a.prompt_tokens + a.completion_tokens),0) FROM attempts a JOIN cards c ON c.id=a.card_id JOIN boards b ON b.id=c.board_id WHERE b.project_id=?""",
                (int(project["id"]),),
            ).fetchone()[0])
            if spent >= budget:
                raise ApiError(409, "budget_exhausted", f"project '{project['name']}' token budget exhausted ({spent}/{budget}); raise token_budget to continue")
        _check_wip(conn, board, "In Progress", exclude_card_id=card_id)
        _expire_running_attempts(conn, card_id, ("work",), now)
        token = _new_token("sbclaim_")
        expires = now + lease
        version = int(row["claim_version"]) + 1
        cur = conn.execute(
            """INSERT INTO attempts (card_id, actor_id, kind, status, runner, model, session_id, started_at, created_at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (card_id, actor["id"], "work", "running", runner, model, session_id, now, now),
        )
        attempt_id = int(cur.lastrowid)
        conn.execute(
            """UPDATE cards SET status='In Progress', owner_id=?, lease_expires_at=?, claim_token_hash=?, claim_version=?,
                                builder_actor_id=?, builder_session_id=?, review_owner_id=NULL, review_lease_expires_at=NULL,
                                review_claim_token_hash=NULL, next_attempt_at=NULL, updated_at=?, version=version+1 WHERE id=?""",
            (actor["id"], expires, _hash_token(token), version, actor["id"], session_id, now, card_id),
        )
        _edge_add(conn, "attempt", attempt_id, "card", card_id, "attempt_of", actor["id"])
        _edge_add(conn, "actor", actor["id"], "card", card_id, "worked_by", actor["id"])
        _log_event(conn, card_id=card_id, attempt_id=attempt_id, actor_id=actor["id"], type_="claim", payload={"attempt_id": attempt_id, "kind": "work", "lease_expires_at": expires, "version": version})
        _log_event(conn, card_id=card_id, attempt_id=attempt_id, actor_id=actor["id"], type_="state_change", payload={"from": "Pending", "to": "In Progress", "source": "claim"})
        _rollup_epic(conn, row["parent_card_id"], actor["id"])
        updated = _get_card_row(conn, card_id)
        attempt = _get_attempt_row(conn, attempt_id)
        return {
            "card_id": card_id,
            "claim_token": token,
            "lease_expires_at": expires,
            "version": version,
            "attempt": _attempt_public(attempt),
            "card": _card_public(conn, updated),
        }


def claim_review(
    conn: sqlite3.Connection,
    actor: sqlite3.Row,
    card_id: int,
    lease_seconds: float = 1800,
    *,
    session_id: str | None = None,
    runner: str | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    lease = _validate_lease(lease_seconds)
    with db.transaction(conn):
        row = _get_card_row(conn, card_id)
        if row["status"] != "Pending Review":
            raise ApiError(409, "invalid_transition", f"only Pending Review cards can be claimed for review (currently {row['status']})")
        now = db.now()
        if row["review_owner_id"] is not None and row["review_lease_expires_at"] and row["review_lease_expires_at"] > now:
            raise ApiError(409, "review_claimed", "card already has an active review claim", {"review_owner_id": row["review_owner_id"], "lease_expires_at": row["review_lease_expires_at"]})
        if actor["kind"] != "human":
            if actor["id"] == row["created_by"]:
                raise ApiError(403, "not_fresh_reviewer", "reviewer must be fresh (not the creator)")
            if row["builder_actor_id"] == actor["id"]:
                raise ApiError(403, "not_fresh_reviewer", "builder cannot review their own task")
            prior_work = conn.execute(
                "SELECT COUNT(*) FROM attempts WHERE card_id=? AND actor_id=? AND kind IN ('work','improvement')", (card_id, actor["id"])
            ).fetchone()[0]
            if int(prior_work) > 0:
                raise ApiError(403, "not_fresh_reviewer", "reviewer must be fresh for this task (no prior work attempts)")
            # failed/released review attempts (no outcome recorded) may be retried. A completed review outcome normally
            # blocks re-review so a different reviewer checks the new work; if no other eligible agent identity exists
            # (bounded reviewer pool exhausted), the prior reviewer may re-review (never the builder/creator).
            prior_outcome = conn.execute(
                "SELECT COUNT(*) FROM attempts WHERE card_id=? AND actor_id=? AND kind='review' AND status IN ('verified','needs_improvement')", (card_id, actor["id"])
            ).fetchone()[0]
            prior_verify = conn.execute("SELECT COUNT(*) FROM verifications WHERE card_id=? AND reviewer_actor_id=?", (card_id, actor["id"])).fetchone()[0]
            if int(prior_outcome) > 0 or int(prior_verify) > 0:
                candidates = conn.execute(
                    """SELECT a.id FROM actors a WHERE a.kind='agent' AND a.id != ? AND COALESCE(a.role,'') != 'planner'
                       AND (LOWER(a.handle) LIKE '%review%' OR EXISTS (SELECT 1 FROM attempts x WHERE x.actor_id=a.id AND x.kind='review'))""",
                    (actor["id"],),
                ).fetchall()
                other_eligible = False
                for cand in candidates:
                    cid = int(cand["id"])
                    if cid == row["created_by"] or cid == row["builder_actor_id"]:
                        continue
                    if int(conn.execute("SELECT COUNT(*) FROM attempts WHERE card_id=? AND actor_id=? AND kind IN ('work','improvement')", (card_id, cid)).fetchone()[0]) > 0:
                        continue
                    if int(conn.execute("SELECT COUNT(*) FROM verifications WHERE card_id=? AND reviewer_actor_id=?", (card_id, cid)).fetchone()[0]) > 0:
                        continue
                    if int(conn.execute("SELECT COUNT(*) FROM attempts WHERE card_id=? AND actor_id=? AND kind='review' AND status IN ('verified','needs_improvement')", (card_id, cid)).fetchone()[0]) > 0:
                        continue
                    other_eligible = True
                    break
                if other_eligible:
                    raise ApiError(403, "not_fresh_reviewer", "reviewer must be fresh for this review (another eligible reviewer is available)")
        _expire_running_attempts(conn, card_id, ("review",), now)
        token = _new_token("sbreview_")
        expires = now + lease
        version = int(row["review_claim_version"]) + 1
        cur = conn.execute(
            """INSERT INTO attempts (card_id, actor_id, kind, status, runner, model, session_id, started_at, created_at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (card_id, actor["id"], "review", "running", runner, model, session_id, now, now),
        )
        attempt_id = int(cur.lastrowid)
        conn.execute(
            """UPDATE cards SET review_owner_id=?, review_lease_expires_at=?, review_claim_token_hash=?, review_claim_version=?,
                                review_entered_at=COALESCE(review_entered_at, ?), updated_at=?, version=version+1 WHERE id=?""",
            (actor["id"], expires, _hash_token(token), version, now, now, card_id),
        )
        _edge_add(conn, "attempt", attempt_id, "card", card_id, "attempt_of", actor["id"])
        _edge_add(conn, "actor", actor["id"], "card", card_id, "reviewed_by", actor["id"])
        _log_event(conn, card_id=card_id, attempt_id=attempt_id, actor_id=actor["id"], type_="review_claim", payload={"attempt_id": attempt_id, "lease_expires_at": expires, "version": version})
        updated = _get_card_row(conn, card_id)
        return {
            "card_id": card_id,
            "claim_token": token,
            "lease_expires_at": expires,
            "version": version,
            "attempt": _attempt_public(_get_attempt_row(conn, attempt_id)),
            "card": _card_public(conn, updated),
        }


def claim_improvement(
    conn: sqlite3.Connection,
    actor: sqlite3.Row,
    card_id: int,
    lease_seconds: float = 1800,
    *,
    session_id: str | None = None,
    runner: str | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    lease = _validate_lease(lease_seconds)
    with db.transaction(conn):
        row = _get_card_row(conn, card_id)
        if row["status"] != "Needs Improvement":
            raise ApiError(409, "invalid_transition", f"only Needs Improvement cards can be resumed (currently {row['status']})")
        if row["builder_actor_id"] is None or actor["id"] != row["builder_actor_id"]:
            raise ApiError(403, "not_builder", "only the original builder identity can resume Needs Improvement tasks")
        now = db.now()
        if row["owner_id"] is not None and row["lease_expires_at"] and row["lease_expires_at"] > now:
            raise ApiError(409, "card_claimed", "card is actively claimed")
        board = _get_board_row(conn, row["board_id"])
        _check_wip(conn, board, "In Progress", exclude_card_id=card_id)
        _expire_running_attempts(conn, card_id, ("work", "improvement"), now)
        token = _new_token("sbclaim_")
        expires = now + lease
        version = int(row["claim_version"]) + 1
        prev = conn.execute(
            "SELECT id FROM attempts WHERE card_id=? AND kind IN ('work','improvement') ORDER BY id DESC LIMIT 1", (card_id,)
        ).fetchone()
        parent_attempt_id = int(prev["id"]) if prev is not None else None
        resume_session = session_id or row["builder_session_id"]
        cur = conn.execute(
            """INSERT INTO attempts (card_id, actor_id, kind, status, runner, model, session_id, parent_attempt_id, started_at, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (card_id, actor["id"], "improvement", "running", runner, model, resume_session, parent_attempt_id, now, now),
        )
        attempt_id = int(cur.lastrowid)
        conn.execute(
            """UPDATE cards SET status='In Progress', owner_id=?, lease_expires_at=?, claim_token_hash=?, claim_version=?,
                                builder_actor_id=?, builder_session_id=?, review_owner_id=NULL, review_lease_expires_at=NULL,
                                review_claim_token_hash=NULL, review_entered_at=NULL, updated_at=?, version=version+1 WHERE id=?""",
            (actor["id"], expires, _hash_token(token), version, actor["id"], resume_session, now, card_id),
        )
        _edge_add(conn, "attempt", attempt_id, "card", card_id, "attempt_of", actor["id"])
        if parent_attempt_id is not None:
            _edge_add(conn, "attempt", attempt_id, "attempt", parent_attempt_id, "resumed_from", actor["id"])
        _log_event(conn, card_id=card_id, attempt_id=attempt_id, actor_id=actor["id"], type_="claim", payload={"attempt_id": attempt_id, "kind": "improvement", "lease_expires_at": expires, "version": version, "parent_attempt_id": parent_attempt_id})
        _log_event(conn, card_id=card_id, attempt_id=attempt_id, actor_id=actor["id"], type_="state_change", payload={"from": "Needs Improvement", "to": "In Progress", "source": "claim_improvement"})
        _rollup_epic(conn, row["parent_card_id"], actor["id"])
        return {
            "card_id": card_id,
            "claim_token": token,
            "lease_expires_at": expires,
            "version": version,
            "attempt": _attempt_public(_get_attempt_row(conn, attempt_id)),
            "card": _card_public(conn, _get_card_row(conn, card_id)),
        }


def _verify_claim(row: sqlite3.Row, actor: sqlite3.Row, token: str | None, field_owner: str, field_hash: str) -> None:
    stored = row[field_hash]
    if not token or not stored or not hmac.compare_digest(_hash_token(str(token)), stored):
        raise ApiError(409, "invalid_claim_token", "claim_token does not match the active claim")
    if row[field_owner] != actor["id"]:
        raise ApiError(403, "forbidden", "claim belongs to another actor")


def heartbeat(conn: sqlite3.Connection, actor: sqlite3.Row, card_id: int, claim_token: str, lease_seconds: float = 1800) -> dict[str, Any]:
    lease = _validate_lease(lease_seconds)
    with db.transaction(conn):
        row = _get_card_row(conn, card_id)
        now = db.now()
        if row["review_claim_token_hash"] and row["review_claim_token_hash"] == _hash_token(str(claim_token)):
            _verify_claim(row, actor, claim_token, "review_owner_id", "review_claim_token_hash")
            if not row["review_lease_expires_at"] or row["review_lease_expires_at"] <= now:
                raise ApiError(409, "lease_expired", "review lease expired")
            expires = now + lease
            conn.execute("UPDATE cards SET review_lease_expires_at=?, updated_at=? WHERE id=?", (expires, now, card_id))
            _log_event(conn, card_id=card_id, actor_id=actor["id"], type_="review_heartbeat", payload={"lease_expires_at": expires})
            return {"card_id": card_id, "kind": "review", "lease_expires_at": expires, "version": int(row["review_claim_version"])}
        _verify_claim(row, actor, claim_token, "owner_id", "claim_token_hash")
        if not row["lease_expires_at"] or row["lease_expires_at"] <= now:
            raise ApiError(409, "lease_expired", "work lease expired")
        expires = now + lease
        conn.execute("UPDATE cards SET lease_expires_at=?, updated_at=? WHERE id=?", (expires, now, card_id))
        _log_event(conn, card_id=card_id, actor_id=actor["id"], type_="heartbeat", payload={"lease_expires_at": expires})
        return {"card_id": card_id, "kind": "work", "lease_expires_at": expires, "version": int(row["claim_version"])}


def release(conn: sqlite3.Connection, actor: sqlite3.Row, card_id: int, claim_token: str) -> dict[str, Any]:
    with db.transaction(conn):
        row = _get_card_row(conn, card_id)
        now = db.now()
        if row["review_claim_token_hash"] and row["review_claim_token_hash"] == _hash_token(str(claim_token)):
            _verify_claim(row, actor, claim_token, "review_owner_id", "review_claim_token_hash")
            conn.execute(
                "UPDATE attempts SET status='failed', ended_at=?, summary=COALESCE(summary,'review released'), error='review_released' WHERE card_id=? AND actor_id=? AND kind='review' AND status='running'",
                (now, card_id, actor["id"]),
            )
            conn.execute("UPDATE cards SET review_owner_id=NULL, review_lease_expires_at=NULL, review_claim_token_hash=NULL, updated_at=?, version=version+1 WHERE id=?", (now, card_id))
            _log_event(conn, card_id=card_id, actor_id=actor["id"], type_="review_release", payload={})
            return _card_public(conn, _get_card_row(conn, card_id))
        _verify_claim(row, actor, claim_token, "owner_id", "claim_token_hash")
        conn.execute(
            "UPDATE attempts SET status='failed', ended_at=?, summary=COALESCE(summary,'released'), error='released' WHERE card_id=? AND actor_id=? AND kind IN ('work','improvement') AND status='running'",
            (now, card_id, actor["id"]),
        )
        new_status = "Pending" if row["status"] == "In Progress" else row["status"]
        conn.execute(
            "UPDATE cards SET status=?, owner_id=NULL, lease_expires_at=NULL, claim_token_hash=NULL, next_attempt_at=NULL, updated_at=?, version=version+1 WHERE id=?",
            (new_status, now, card_id),
        )
        _log_event(conn, card_id=card_id, actor_id=actor["id"], type_="release", payload={"previous_status": row["status"], "status": new_status})
        if new_status != row["status"]:
            _log_event(conn, card_id=card_id, actor_id=actor["id"], type_="state_change", payload={"from": row["status"], "to": new_status, "source": "release"})
        _rollup_epic(conn, row["parent_card_id"], actor["id"])
        return _card_public(conn, _get_card_row(conn, card_id))


# ---------------------------------------------------------------------------
# comments, links, detail, listing


def add_comment(conn: sqlite3.Connection, actor: sqlite3.Row, card_id: int, body: str, reply_to: int | None = None) -> dict[str, Any]:
    _get_card_row(conn, card_id)
    body = (body or "").strip()
    if not body:
        raise ApiError(400, "invalid_body", "comment body is required")
    if reply_to is not None:
        parent = conn.execute("SELECT id, card_id FROM comments WHERE id=?", (int(reply_to),)).fetchone()
        if parent is None or parent["card_id"] != card_id:
            raise ApiError(400, "invalid_reply_to", "reply_to must reference a comment on the same card")
    cur = conn.execute("INSERT INTO comments (card_id, author_id, reply_to, body, created_at) VALUES (?,?,?,?,?)", (card_id, actor["id"], reply_to, body, db.now()))
    comment_id = int(cur.lastrowid)
    _edge_add(conn, "comment", comment_id, "card", card_id, "discusses", actor["id"])
    _edge_add(conn, "actor", actor["id"], "comment", comment_id, "authored_by", actor["id"])
    if reply_to is not None:
        _edge_add(conn, "comment", comment_id, "comment", int(reply_to), "replies_to", actor["id"])
    _fts_set(conn, "comment", comment_id, body)
    _log_event(conn, card_id=card_id, actor_id=actor["id"], type_="comment", payload={"comment_id": comment_id, "reply_to": reply_to})
    row = conn.execute(
        "SELECT cm.*, a.handle AS author_handle, a.display_name AS author_display_name FROM comments cm LEFT JOIN actors a ON a.id=cm.author_id WHERE cm.id=?",
        (comment_id,),
    ).fetchone()
    return _comment_public(row)


def add_link(conn: sqlite3.Connection, actor: sqlite3.Row, card_id: int, to_card_id: int, kind: str) -> dict[str, Any]:
    if kind not in LINK_CARD_KINDS:
        raise ApiError(400, "invalid_link_kind", f"kind must be one of {LINK_CARD_KINDS}")
    src = _get_card_row(conn, card_id)
    dst = _get_card_row(conn, int(to_card_id))
    if card_id == int(to_card_id):
        raise ApiError(400, "invalid_link", "a card cannot link to itself")
    if kind in ("needs", "blocks"):
        # cycle check over needs/blocks
        stack = [int(to_card_id) if kind == "needs" else card_id]
        target = card_id if kind == "needs" else int(to_card_id)
        seen: set[int] = set()
        while stack:
            cur = stack.pop()
            if cur == target:
                raise ApiError(400, "dependency_cycle", "this link would create a dependency cycle")
            if cur in seen:
                continue
            seen.add(cur)
            rows = conn.execute(
                """SELECT dst_id AS other FROM edges WHERE src_type='card' AND src_id=? AND dst_type='card' AND kind='needs'
                   UNION SELECT src_id AS other FROM edges WHERE dst_type='card' AND dst_id=? AND src_type='card' AND kind='blocks'""",
                (cur, cur),
            ).fetchall()
            stack.extend(int(r["other"]) for r in rows)
    edge = _edge_add(conn, "card", card_id, "card", int(to_card_id), kind, actor["id"])
    _log_event(conn, card_id=card_id, actor_id=actor["id"], type_="link", payload={"edge_id": int(edge["id"]), "to_card_id": int(to_card_id), "to_title": dst["title"], "kind": kind})
    out = _edge_public(conn, edge)
    out["from_title"] = src["title"]
    out["to_title"] = dst["title"]
    return out


def remove_link(conn: sqlite3.Connection, actor: sqlite3.Row, card_id: int, edge_id: int) -> dict[str, Any]:
    edge = conn.execute("SELECT * FROM edges WHERE id=? AND src_type='card' AND src_id=? AND dst_type='card'", (edge_id, card_id)).fetchone()
    if edge is None:
        raise ApiError(404, "edge_not_found", f"link {edge_id} not found on card {card_id}")
    row = _get_card_row(conn, card_id)
    if actor["kind"] != "human" and not (row["owner_id"] == actor["id"] and row["lease_expires_at"] and row["lease_expires_at"] > db.now()):
        raise ApiError(403, "forbidden", "only the active owner or a human can remove links")
    conn.execute("DELETE FROM edges WHERE id=?", (edge_id,))
    _log_event(conn, card_id=card_id, actor_id=actor["id"], type_="unlink", payload={"edge_id": edge_id, "kind": edge["kind"]})
    return {"deleted": edge_id}


def _comments_for_card(conn: sqlite3.Connection, card_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT cm.*, a.handle AS author_handle, a.display_name AS author_display_name
           FROM comments cm LEFT JOIN actors a ON a.id=cm.author_id WHERE cm.card_id=? ORDER BY cm.id""",
        (card_id,),
    ).fetchall()
    return [_comment_public(r) for r in rows]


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


def get_card_detail(conn: sqlite3.Connection, card_id: int, event_limit: int = 200) -> dict[str, Any]:
    row = _get_card_row(conn, card_id)
    card = _card_public(conn, row)
    board = _get_board_row(conn, row["board_id"])
    project = _get_project_row(conn, board["project_id"])
    card["board"] = {"id": board["id"], "name": board["name"], "slug": board["slug"], "columns": db.json_load(board["columns"], db.DEFAULT_COLUMNS), "project_id": board["project_id"]}
    card["project"] = {
        "id": project["id"],
        "name": project["name"],
        "slug": project["slug"],
        "description": project["description"],
        "repo_path": project["repo_path"],
        "repo_url": project["repo_url"],
        "base_branch": project["base_branch"],
        "setup_command": project["setup_command"],
        "test_command": project["test_command"],
        "lint_command": project["lint_command"],
        "protected_paths": db.json_load(project["protected_paths"], []),
        "merge_target": project["merge_target"],
        "default_model": project["default_model"],
        "default_tools": db.json_load(project["default_tools"], []),
    }
    parent = None
    if row["parent_card_id"] is not None:
        prow = conn.execute("SELECT id, title, status, kind, board_id FROM cards WHERE id=?", (row["parent_card_id"],)).fetchone()
        if prow is not None:
            parent = dict(prow)
    card["parent_card"] = parent
    creator = _get_actor_row(conn, int(row["created_by"])) if row["created_by"] is not None else None
    card["created_by_handle"] = creator["handle"] if creator is not None else None
    origin = conn.execute("SELECT dst_id FROM edges WHERE src_type='project' AND src_id=? AND dst_type='idea' AND kind='promoted_from' ORDER BY id LIMIT 1", (int(project["id"]),)).fetchone()
    card["project"]["origin_idea"] = _node_label(conn, "idea", int(origin["dst_id"])) if origin is not None else None
    # Direct idea lineage (idea split / idea plan card / planner task under an idea plan card)
    source_idea = _card_source_idea(conn, card_id)
    card["source_idea"] = source_idea
    card["idea_siblings"] = _card_idea_siblings(conn, card_id, int(source_idea["id"])) if source_idea is not None else []
    card["idea_split"] = bool(source_idea is not None and (source_idea.get("promoted_type") == "tasks" or card["idea_siblings"]))
    card["lineage"] = {
        "idea": source_idea,
        "siblings": card["idea_siblings"],
        "plan_cards": [s for s in card["idea_siblings"] if s.get("kind") == "plan"],
        "split": card["idea_split"],
    }
    children = conn.execute("SELECT * FROM cards WHERE parent_card_id=? ORDER BY sort_key, id", (card_id,)).fetchall()
    card["children"] = [_card_public(conn, c) for c in children]
    edges_out = conn.execute("SELECT * FROM edges WHERE src_type='card' AND src_id=? ORDER BY id", (card_id,)).fetchall()
    edges_in = conn.execute("SELECT * FROM edges WHERE dst_type='card' AND dst_id=? ORDER BY id", (card_id,)).fetchall()
    card["edges"] = {
        "outgoing": [dict(_edge_public(conn, e), node=_node_label(conn, e["dst_type"], int(e["dst_id"]))) for e in edges_out],
        "incoming": [dict(_edge_public(conn, e), node=_node_label(conn, e["src_type"], int(e["src_id"]))) for e in edges_in],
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
        a["actor"] = _actor_public(_get_actor_row(conn, r["actor_id"])) if r["actor_id"] is not None else None
        card["attempts"].append(a)
    card["artifacts"] = artifact_rows
    card["verifications"] = [
        dict(r, reviewer=_actor_public(_get_actor_row(conn, r["reviewer_actor_id"])) if r["reviewer_actor_id"] is not None else None)
        for r in conn.execute("SELECT * FROM verifications WHERE card_id=? ORDER BY id", (card_id,)).fetchall()
    ]
    integ = conn.execute("SELECT * FROM integrations WHERE card_id=? ORDER BY id DESC LIMIT 1", (card_id,)).fetchone()
    card["integration"] = _integration_public(integ) if integ is not None else None
    card["integrations"] = [_integration_public(r) for r in conn.execute("SELECT * FROM integrations WHERE card_id=? ORDER BY id DESC", (card_id,)).fetchall()]
    card["events"] = list_events(conn, card_id, limit=event_limit)
    return card


def list_cards(
    conn: sqlite3.Connection,
    *,
    board_id: int | None = None,
    project_id: int | None = None,
    status: str | None = None,
    kind: str | None = None,
    parent_card_id: int | None = None,
    label: str | None = None,
    ready_only: bool = False,
    limit: int = 200,
    offset: int = 0,
) -> list[dict[str, Any]]:
    limit = max(1, min(int(limit), 1000))
    offset = max(0, int(offset))
    where = []
    params: list[Any] = []
    if board_id is not None:
        where.append("c.board_id=?")
        params.append(int(board_id))
    if project_id is not None:
        where.append("b.project_id=?")
        params.append(int(project_id))
    if status is not None:
        where.append("c.status=?")
        params.append(status)
    if kind is not None:
        where.append("c.kind=?")
        params.append(kind)
    if parent_card_id is not None:
        where.append("c.parent_card_id=?")
        params.append(int(parent_card_id))
    if ready_only:
        where.append("c.status='Pending' AND c.kind IN ('task','bug') AND c.parent_card_id IS NOT NULL OR c.status='Pending' AND c.kind IN ('task','bug')")
    sql = "SELECT c.* FROM cards c JOIN boards b ON b.id=c.board_id JOIN projects p ON p.id=b.project_id"
    if ready_only:
        where.append("COALESCE(p.paused,0)=0")
        where.append("(c.next_attempt_at IS NULL OR c.next_attempt_at <= ?)")
        params.append(db.now())
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY c.priority DESC, c.sort_key ASC, c.id ASC"
    rows = conn.execute(sql, params).fetchall()
    cards = [_card_public(conn, r) for r in rows]
    if label:
        cards = [c for c in cards if label in c["labels"]]
    if ready_only:
        cards = [c for c in cards if c["is_claimable"]]
    return cards[offset : offset + limit]


# ---------------------------------------------------------------------------
# attempts, artifacts, transcripts, finish


def _require_attempt_access(conn: sqlite3.Connection, actor: sqlite3.Row, attempt: sqlite3.Row) -> sqlite3.Row:
    card = _get_card_row(conn, int(attempt["card_id"]))
    if actor["kind"] == "human":
        return card
    now = db.now()
    if attempt["kind"] == "review":
        active = card["review_owner_id"] == actor["id"] and card["review_lease_expires_at"] and card["review_lease_expires_at"] > now
    else:
        active = card["owner_id"] == actor["id"] and card["lease_expires_at"] and card["lease_expires_at"] > now
    if actor["id"] != attempt["actor_id"]:
        raise ApiError(403, "forbidden", "only the attempt actor or a human can modify this attempt")
    if not active:
        raise ApiError(409, "claim_lost", "attempt actor no longer holds the active lease")
    return card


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
            conn.execute(
                "UPDATE attempts SET prompt_tokens=prompt_tokens+?, completion_tokens=completion_tokens+?, cost_usd=cost_usd+? WHERE id=?",
                (int(_num("prompt_tokens")), int(_num("completion_tokens")), _num("cost_usd"), attempt_id),
            )
        return _event_public(conn.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone())


def _safe_artifact_filename(filename: str | None) -> str:
    raw = str(filename or "artifact.bin").replace("\\", "/").strip().lstrip("/")
    if raw.startswith("artifacts/"):
        raw = raw[len("artifacts/"):]
    parts = []
    for part in raw.split("/"):
        part = re.sub(r"[\x00-\x1f\x7f]", "", part).strip()
        if part in ("", ".", ".."):
            continue
        parts.append(part[:120])
    if not parts:
        parts = ["artifact.bin"]
    return "/".join(parts)[:300]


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
        if attempt["status"] != "running":
            raise ApiError(409, "attempt_finished", "cannot upload artifacts to a finished attempt")
        safe = _safe_artifact_filename(filename)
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
        _edge_add(conn, "attempt", attempt_id, "artifact", artifact_id, "produces", actor["id"])
        _log_event(conn, card_id=card["id"], attempt_id=attempt_id, actor_id=actor["id"], type_="artifact", payload={"artifact_id": artifact_id, "filename": safe, "kind": kind, "sha256": sha, "size_bytes": len(data)})
        return _artifact_public(conn.execute("SELECT * FROM artifacts WHERE id=?", (artifact_id,)).fetchone())


def upload_transcript(
    conn: sqlite3.Connection,
    actor: sqlite3.Row,
    attempt_id: int,
    data: bytes,
    storage_dir: str,
    filename: str | None = None,
) -> dict[str, Any]:
    with db.transaction(conn):
        attempt = _get_attempt_row(conn, attempt_id)
        card = _require_attempt_access(conn, actor, attempt)
        if attempt["status"] != "running":
            raise ApiError(409, "attempt_finished", "cannot upload transcript to a finished attempt")
        artifact_names = {
            r["filename"]
            for r in conn.execute("SELECT filename FROM artifacts WHERE attempt_id=? AND kind != 'transcript'", (attempt_id,)).fetchall()
        }
        try:
            parsed = transcript_mod.validate_transcript(
                data,
                card_id=int(card["id"]),
                attempt_id=int(attempt_id),
                artifact_filenames=artifact_names,
            )
        except transcript_mod.TranscriptError as exc:
            raise ApiError(400, exc.code, exc.message, {"line": exc.line} if exc.line else None)
        safe = _safe_artifact_filename(filename or f"attempt-{attempt_id}-transcript.jsonl")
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
            (card["id"], attempt_id, "transcript", safe, "application/x-ndjson", len(data), sha, rel, db.now()),
        )
        artifact_id = int(cur.lastrowid)
        conn.execute(
            "UPDATE attempts SET transcript_artifact_id=?, transcript_sha256=?, transcript_schema_version=? WHERE id=?",
            (artifact_id, sha, parsed["schema_version"], attempt_id),
        )
        _edge_add(conn, "attempt", attempt_id, "artifact", artifact_id, "produces", actor["id"])
        _fts_set(conn, "attempt", attempt_id, f"{attempt['summary'] or ''} {parsed['summary']}".strip())
        _log_event(conn, card_id=card["id"], attempt_id=attempt_id, actor_id=actor["id"], type_="transcript", payload={"artifact_id": artifact_id, "filename": safe, "sha256": sha, "schema_version": parsed["schema_version"], "summary": parsed["summary"]})
        art = _artifact_public(conn.execute("SELECT * FROM artifacts WHERE id=?", (artifact_id,)).fetchone())
        art["transcript_summary"] = parsed["summary"]
        art["line_count"] = parsed["line_count"]
        return art


def get_attempt_transcript(conn: sqlite3.Connection, attempt_id: int, storage_dir: str) -> dict[str, Any]:
    attempt = _get_attempt_row(conn, attempt_id)
    artifact_id = attempt["transcript_artifact_id"]
    if artifact_id is None:
        row = conn.execute("SELECT id FROM artifacts WHERE attempt_id=? AND kind='transcript' ORDER BY id DESC LIMIT 1", (attempt_id,)).fetchone()
        if row is None:
            raise ApiError(404, "no_transcript", f"attempt {attempt_id} has no transcript")
        artifact_id = int(row["id"])
    art = conn.execute("SELECT * FROM artifacts WHERE id=?", (int(artifact_id),)).fetchone()
    if art is None:
        raise ApiError(404, "no_transcript", f"attempt {attempt_id} transcript artifact is missing")
    full = os.path.realpath(os.path.join(storage_dir, art["storage_path"]))
    base = os.path.realpath(storage_dir)
    if os.path.commonpath([base, full]) != base or not os.path.isfile(full):
        raise ApiError(404, "transcript_missing", "transcript file is missing from storage")
    with open(full, "rb") as fh:
        data = fh.read()
    try:
        parsed = transcript_mod.validate_transcript(data, card_id=int(attempt["card_id"]), attempt_id=int(attempt_id))
    except transcript_mod.TranscriptError as exc:
        raise ApiError(400, exc.code, exc.message)
    return {
        "attempt_id": int(attempt_id),
        "card_id": int(attempt["card_id"]),
        "artifact_id": int(art["id"]),
        "filename": art["filename"],
        "sha256": art["sha256"],
        "schema_version": parsed["schema_version"],
        "meta": parsed["meta"],
        "entries": parsed["entries"],
        "summary": parsed["summary"],
        "line_count": parsed["line_count"],
    }


def save_context_checkpoint(
    conn: sqlite3.Connection,
    actor: sqlite3.Row,
    card_id: int,
    *,
    summary: str,
    entries: list[dict[str, Any]] | None = None,
    session_id: str | None = None,
    transcript_artifact_id: int | None = None,
) -> dict[str, Any]:
    """Persist the compacted context checkpoint for (card, builder actor) so Needs Improvement resumes with context."""
    with db.transaction(conn):
        _get_card_row(conn, int(card_id))
        conn.execute(
            """INSERT INTO context_checkpoints (card_id, actor_id, session_id, summary, entries, transcript_artifact_id, updated_at)
               VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(card_id, actor_id) DO UPDATE SET
                 session_id=excluded.session_id, summary=excluded.summary, entries=excluded.entries,
                 transcript_artifact_id=excluded.transcript_artifact_id, updated_at=excluded.updated_at""",
            (int(card_id), int(actor["id"]), session_id, str(summary or ""), db.json_dump(list(entries or [])), transcript_artifact_id, db.now()),
        )
        _log_event(
            conn,
            card_id=int(card_id),
            actor_id=actor["id"],
            type_="checkpoint_saved",
            payload={"entries": len(entries or []), "summary_chars": len(str(summary or "")), "session_id": session_id, "transcript_artifact_id": transcript_artifact_id},
        )
    return get_context_checkpoint(conn, card_id, int(actor["id"])) or {}


def get_context_checkpoint(conn: sqlite3.Connection, card_id: int, actor_id: int) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM context_checkpoints WHERE card_id=? AND actor_id=?", (int(card_id), int(actor_id))).fetchone()
    if row is None:
        return None
    return {
        "card_id": int(row["card_id"]),
        "actor_id": int(row["actor_id"]),
        "session_id": row["session_id"],
        "summary": row["summary"] or "",
        "entries": db.json_load(row["entries"], []),
        "transcript_artifact_id": row["transcript_artifact_id"],
        "updated_at": row["updated_at"],
    }


def finish_attempt(
    conn: sqlite3.Connection,
    actor: sqlite3.Row,
    attempt_id: int,
    status: str,
    *,
    summary: str | None = None,
    error: str | None = None,
    evidence: str | None = None,
    session_id: str | None = None,
    prompt_tokens: int | None = None,
    completion_tokens: int | None = None,
    cost_usd: float | None = None,
    steps: int | None = None,
    storage_dir: str | None = None,
) -> dict[str, Any]:
    if status not in FINAL_ATTEMPT_STATUSES:
        raise ApiError(400, "invalid_attempt_status", f"status must be one of {FINAL_ATTEMPT_STATUSES}")
    with db.transaction(conn):
        attempt = _get_attempt_row(conn, attempt_id)
        if attempt["status"] != "running":
            raise ApiError(409, "attempt_finished", "attempt is already finished")
        card = _require_attempt_access(conn, actor, attempt)
        now = db.now()
        kind = attempt["kind"]
        if kind in ("work", "improvement"):
            if status not in ("succeeded", "failed", "cancelled", "preempted"):
                raise ApiError(400, "invalid_attempt_status", "work/improvement attempts must finish succeeded/failed/cancelled/preempted")
            if card["status"] != "In Progress":
                raise ApiError(409, "invalid_transition", f"card is not In Progress (currently {card['status']})")
            new_status = "Pending Review" if status == "succeeded" else "Pending"
            quarantined = False
            failed_count = 0
            max_attempts = MAX_WORK_ATTEMPTS
            retry_at: float | None = None
            retry_delay = 0.0
            if status != "succeeded":
                last_unblock = conn.execute(
                    "SELECT COALESCE(MAX(created_at),0) FROM events WHERE card_id=? AND type='state_change' AND payload LIKE '%\"source\":\"unblock\"%'",
                    (card["id"],),
                ).fetchone()[0]
                last_unblock_event_id = conn.execute(
                    "SELECT COALESCE(MAX(id),0) FROM events WHERE card_id=? AND type='state_change' AND payload LIKE '%\"source\":\"unblock\"%'",
                    (card["id"],),
                ).fetchone()[0]
                # Count failures since the latest unblock by event order (not timestamps: wall-clock resolution can
                # tie on Windows, which previously miscounted the first failure after an unblock).
                failed_count = int(conn.execute(
                    """SELECT COUNT(*) FROM attempts a
                       WHERE a.card_id=? AND a.kind IN ('work','improvement') AND a.status IN ('failed','cancelled','preempted')
                         AND (
                           EXISTS (SELECT 1 FROM events e WHERE e.card_id=a.card_id AND e.type='attempt_finished'
                                   AND CAST(json_extract(e.payload,'$.attempt_id') AS INTEGER)=a.id AND e.id > ?)
                           OR (NOT EXISTS (SELECT 1 FROM events e2 WHERE e2.card_id=a.card_id AND e2.type='attempt_finished'
                                   AND CAST(json_extract(e2.payload,'$.attempt_id') AS INTEGER)=a.id)
                               AND COALESCE(a.ended_at,0) > ?)
                         )""",
                    (card["id"], int(last_unblock_event_id or 0), float(last_unblock or 0)),
                ).fetchone()[0]) + 1  # include the current failure (attempt row not yet updated)
                base_backoff = 30.0
                max_backoff = 600.0
                try:
                    board_row = _get_board_row(conn, int(card["board_id"]))
                    project_row = _get_project_row(conn, int(board_row["project_id"]))
                    max_attempts = max(1, int(project_row["max_work_attempts"] or MAX_WORK_ATTEMPTS))
                    base_backoff = max(0.0, float(project_row["retry_backoff_seconds"] if project_row["retry_backoff_seconds"] is not None else 30.0))
                    max_backoff = max(0.0, float(project_row["retry_backoff_max_seconds"] if project_row["retry_backoff_max_seconds"] is not None else 600.0))
                except Exception:
                    pass
                if failed_count >= max_attempts:
                    new_status = "Blocked"
                    quarantined = True
                elif card["kind"] != "plan" and base_backoff > 0 and max_backoff > 0:
                    # exponential retry backoff: base * 2^(n-1), capped at retry_backoff_max_seconds
                    # (plan cards stay immediately retryable by planner identity)
                    retry_delay = min(max_backoff, base_backoff * (2 ** max(0, failed_count - 1)))
                    retry_at = now + retry_delay
            new_verification = None
            conn.execute(
                """UPDATE attempts SET status=?, ended_at=?, summary=COALESCE(?, summary), error=?, session_id=COALESCE(?, session_id),
                                      prompt_tokens=COALESCE(?, prompt_tokens), completion_tokens=COALESCE(?, completion_tokens),
                                      cost_usd=COALESCE(?, cost_usd), steps=COALESCE(?, steps) WHERE id=?""",
                (status, now, summary, error, session_id, prompt_tokens, completion_tokens, cost_usd, steps, attempt_id),
            )
            conn.execute(
                """UPDATE cards SET status=?, result_summary=COALESCE(?, result_summary), owner_id=NULL, lease_expires_at=NULL, claim_token_hash=NULL,
                                    builder_actor_id=?, builder_session_id=COALESCE(?, builder_session_id),
                                    review_entered_at=CASE WHEN ?='Pending Review' THEN ? ELSE review_entered_at END,
                                    next_attempt_at=?,
                                    updated_at=?, version=version+1 WHERE id=?""",
                (new_status, summary, actor["id"], session_id or attempt["session_id"], new_status, now, retry_at, now, card["id"]),
            )
            _log_event(conn, card_id=card["id"], attempt_id=attempt_id, actor_id=actor["id"], type_="attempt_finished", payload={"attempt_id": attempt_id, "kind": kind, "status": status, "card_status": new_status, "summary": summary, "error": error})
            if quarantined:
                _log_event(conn, card_id=card["id"], attempt_id=attempt_id, actor_id=actor["id"], type_="quarantined", payload={"failed_attempts": int(failed_count), "max_attempts": int(max_attempts), "reason": "repeated failures - needs human attention", "policy": "quarantine"})
            if retry_at is not None:
                _log_event(conn, card_id=card["id"], attempt_id=attempt_id, actor_id=actor["id"], type_="retry_scheduled", payload={"failed_attempts": int(failed_count), "max_attempts": int(max_attempts), "delay_seconds": retry_delay, "next_attempt_at": retry_at, "policy": "retry_backoff"})
            if new_status != card["status"]:
                _log_event(conn, card_id=card["id"], attempt_id=attempt_id, actor_id=actor["id"], type_="state_change", payload={"from": card["status"], "to": new_status, "source": "attempt_finished"})
            if summary:
                _fts_set(conn, "attempt", attempt_id, f"{summary} {transcript_mod.summarize_transcript(b'') if False else ''}".strip())
            _rollup_epic(conn, card["parent_card_id"], actor["id"])
            updated_card = _get_card_row(conn, card["id"])
            return {"attempt": _attempt_public(_get_attempt_row(conn, attempt_id)), "card": _card_public(conn, updated_card), "verification": new_verification}
        # review attempt
        if status not in ("verified", "needs_improvement"):
            raise ApiError(400, "invalid_attempt_status", "review attempts must finish verified or needs_improvement")
        if card["status"] != "Pending Review":
            raise ApiError(409, "invalid_transition", f"card is not Pending Review (currently {card['status']})")
        evidence_text = (evidence or "").strip()
        if not evidence_text:
            raise ApiError(400, "missing_evidence", "review outcome requires evidence")
        result = "verified" if status == "verified" else "needs_improvement"
        new_status = "Done" if result == "verified" else "Needs Improvement"
        conn.execute(
            """UPDATE attempts SET status=?, ended_at=?, summary=COALESCE(?, summary), error=?, session_id=COALESCE(?, session_id),
                                  prompt_tokens=COALESCE(?, prompt_tokens), completion_tokens=COALESCE(?, completion_tokens),
                                  cost_usd=COALESCE(?, cost_usd), steps=COALESCE(?, steps) WHERE id=?""",
            (result, now, summary, error, session_id, prompt_tokens, completion_tokens, cost_usd, steps, attempt_id),
        )
        conn.execute(
            """UPDATE cards SET status=?, verified_by=?, verified_at=?, verification_result=?, verification_note=?,
                                review_owner_id=NULL, review_lease_expires_at=NULL, review_claim_token_hash=NULL,
                                review_entered_at=NULL, result_summary=COALESCE(?, result_summary), updated_at=?, version=version+1 WHERE id=?""",
            (new_status, actor["id"], now, result, evidence_text, summary, now, card["id"]),
        )
        cur = conn.execute(
            "INSERT INTO verifications (card_id, reviewer_actor_id, review_attempt_id, result, evidence, created_at) VALUES (?,?,?,?,?,?)",
            (card["id"], actor["id"], attempt_id, result, evidence_text, now),
        )
        verification_id = int(cur.lastrowid)
        _edge_add(conn, "verification", verification_id, "card", card["id"], "verification_of", actor["id"])
        _edge_add(conn, "actor", actor["id"], "verification", verification_id, "verified_by", actor["id"])
        _log_event(conn, card_id=card["id"], attempt_id=attempt_id, actor_id=actor["id"], type_=result, payload={"result": result, "evidence": evidence_text, "verification_id": verification_id, "from": "Pending Review", "to": new_status})
        _log_event(conn, card_id=card["id"], attempt_id=attempt_id, actor_id=actor["id"], type_="state_change", payload={"from": "Pending Review", "to": new_status, "source": "review"})
        if summary:
            _fts_set(conn, "attempt", attempt_id, summary)
        _rollup_epic(conn, card["parent_card_id"], actor["id"])
        updated_card = _get_card_row(conn, card["id"])
        verification_row = conn.execute("SELECT * FROM verifications WHERE id=?", (verification_id,)).fetchone()
        integration_row = None
        if result == "verified":
            try:
                integration_row = _create_integration_for_verified(conn, updated_card, actor["id"], storage_dir)
            except Exception as exc:  # integration failure must not lose the verification
                _log_event(conn, card_id=int(card["id"]), attempt_id=attempt_id, actor_id=actor["id"], type_="integration_error", payload={"error": str(exc)[:300]})
        out = {
            "attempt": _attempt_public(_get_attempt_row(conn, attempt_id)),
            "card": _card_public(conn, updated_card),
            "verification": dict(verification_row),
        }
        if integration_row is not None:
            out["integration"] = _integration_public(integration_row)
        return out


# ---------------------------------------------------------------------------
# graph queries, artifacts, search, stats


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


def graph_neighborhood(
    conn: sqlite3.Connection,
    root_type: str,
    root_id: int,
    *,
    depth: int = 2,
    limit: int = 200,
    project_id: int | None = None,
    node_type: str | None = None,
    actor_id: int | None = None,
) -> dict[str, Any]:
    if root_type not in NODE_TYPES:
        raise ApiError(400, "invalid_node_type", f"root_type must be one of {NODE_TYPES}")
    depth = max(0, min(int(depth), 3))
    limit = max(1, min(int(limit), 500))
    start = (root_type, int(root_id))
    visited: dict[tuple[str, int], dict[str, Any]] = {start: {**_node_label(conn, root_type, int(root_id)), "depth": 0}}
    frontier = [start]
    edges_seen: dict[int, dict[str, Any]] = {}
    for d in range(depth):
        next_frontier: list[tuple[str, int]] = []
        for ntype, nid in frontier:
            rows = conn.execute(
                "SELECT * FROM edges WHERE (src_type=? AND src_id=?) OR (dst_type=? AND dst_id=?) ORDER BY id LIMIT ?",
                (ntype, nid, ntype, nid, limit),
            ).fetchall()
            for e in rows:
                if e["id"] not in edges_seen:
                    edges_seen[int(e["id"])] = _edge_public(conn, e)
                for other_type, other_id in ((e["src_type"], int(e["src_id"])), (e["dst_type"], int(e["dst_id"]))):
                    key = (other_type, other_id)
                    if key not in visited and len(visited) < limit:
                        visited[key] = {**_node_label(conn, other_type, other_id), "depth": d + 1}
                        next_frontier.append(key)
        frontier = next_frontier
        if not frontier or len(visited) >= limit:
            break
    # optional filters
    if node_type:
        visited = {k: v for k, v in visited.items() if k[0] == node_type}
    if actor_id is not None:
        visited = {k: v for k, v in visited.items() if k[0] == "actor" and k[1] == int(actor_id)}
    nodes = list(visited.values())
    edges = [e for e in edges_seen.values() if (e["src_type"], int(e["src_id"])) in visited and (e["dst_type"], int(e["dst_id"])) in visited]
    return {"root": {"type": root_type, "id": int(root_id)}, "depth": depth, "nodes": nodes, "edges": edges, "count": len(nodes)}


def graph_project(conn: sqlite3.Connection, project_id: int, *, limit: int = 400) -> dict[str, Any]:
    """Whole-project card interaction graph: all cards in the project plus card-to-card edges.

    Designed for the Graph view: nodes carry status/kind/priority so the UI can lay out a readable
    dependency DAG (columns by needs-depth, edges colored by kind) instead of a radial neighborhood.
    """
    limit = max(1, min(int(limit or 400), 1000))
    rows = conn.execute(
        """SELECT c.id, c.title, c.kind, c.status, c.priority, c.parent_card_id, c.board_id, c.result_summary
           FROM cards c JOIN boards b ON b.id=c.board_id
           WHERE b.project_id=? AND c.kind NOT IN ('idea','question')
           ORDER BY c.priority DESC, c.id ASC LIMIT ?""",
        (int(project_id), limit),
    ).fetchall()
    ids = [int(r["id"]) for r in rows]
    idset = set(ids)
    nodes = [
        {
            "type": "card",
            "id": int(r["id"]),
            "title": r["title"],
            "kind": r["kind"],
            "status": r["status"],
            "priority": int(r["priority"] or 0),
            "parent_card_id": int(r["parent_card_id"]) if r["parent_card_id"] is not None else None,
            "board_id": int(r["board_id"]),
        }
        for r in rows
    ]
    edges: list[dict[str, Any]] = []
    seen_pairs: set[tuple[int, int, str]] = set()
    if ids:
        placeholders = ",".join("?" for _ in ids)
        erows = conn.execute(
            f"""SELECT * FROM edges WHERE src_type='card' AND dst_type='card'
                AND src_id IN ({placeholders}) AND dst_id IN ({placeholders})
                ORDER BY id""",
            (*ids, *ids),
        ).fetchall()
        for e in erows:
            key = (int(e["src_id"]), int(e["dst_id"]), str(e["kind"]))
            if key in seen_pairs:
                continue
            seen_pairs.add(key)
            edges.append({
                "id": int(e["id"]),
                "src_type": "card", "src_id": int(e["src_id"]),
                "dst_type": "card", "dst_id": int(e["dst_id"]),
                "kind": str(e["kind"]),
            })
    # parent/child containment edges (if not already present as an edge)
    for r in rows:
        pid = r["parent_card_id"]
        if pid is not None and int(pid) in idset:
            key = (int(r["id"]), int(pid), "parent")
            if key not in seen_pairs:
                seen_pairs.add(key)
                edges.append({"id": 0, "src_type": "card", "src_id": int(r["id"]), "dst_type": "card", "dst_id": int(pid), "kind": "parent"})
    return {"project_id": int(project_id), "nodes": nodes, "edges": edges, "count": len(nodes)}


def search_query(conn: sqlite3.Connection, q: str, *, kind: str | None = None, board_id: int | None = None, limit: int = 50, offset: int = 0) -> dict[str, Any]:
    q = (q or "").strip()
    if not q:
        return {"query": q, "mode": None, "hits": [], "count": 0, "total": 0, "limit": 0, "offset": 0}
    terms = [t for t in q.split() if t]
    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))

    def run(mode: str) -> list[dict[str, Any]]:
        op = " OR " if mode == "or" else " AND "
        match = op.join('"' + t.replace('"', '""') + '"' for t in terms)
        sql = "SELECT kind, ref_id, snippet(fts, 2, '[', ']', '…', 16) AS snippet, rank FROM fts WHERE fts MATCH ?"
        params: list[Any] = [match]
        if kind:
            sql += " AND kind=?"
            params.append(kind)
        sql += " ORDER BY rank, kind, ref_id"
        try:
            rows = conn.execute(sql, params).fetchall()
        except sqlite3.OperationalError as exc:
            raise ApiError(400, "invalid_query", f"invalid search query: {exc}")
        out = []
        for r in rows:
            hit = _enrich_hit(conn, r)
            if hit is None:
                continue
            if board_id is not None and hit.get("board_id") != int(board_id):
                continue
            out.append(hit)
        return out

    mode = "and"
    hits = run("and")
    if not hits and len(terms) > 1:
        mode = "or"
        hits = run("or")
    total = len(hits)
    return {"query": q, "mode": mode, "hits": hits[offset : offset + limit], "count": len(hits[offset : offset + limit]), "total": total, "limit": limit, "offset": offset}


def _enrich_hit(conn: sqlite3.Connection, r: sqlite3.Row) -> dict[str, Any] | None:
    kind = r["kind"]
    ref_id = int(r["ref_id"])
    base = {"kind": kind, "ref_id": ref_id, "snippet": r["snippet"], "rank": r["rank"]}
    if kind == "card":
        row = conn.execute(
            "SELECT c.id, c.title, c.status, c.kind, c.board_id, b.project_id FROM cards c JOIN boards b ON b.id=c.board_id WHERE c.id=?", (ref_id,)
        ).fetchone()
        if row is None:
            return None
        base.update({"title": row["title"], "card_id": row["id"], "board_id": row["board_id"], "project_id": row["project_id"], "status": row["status"], "card_kind": row["kind"]})
        return base
    if kind == "comment":
        row = conn.execute(
            "SELECT cm.id, cm.card_id, c.title, c.board_id, b.project_id FROM comments cm JOIN cards c ON c.id=cm.card_id JOIN boards b ON b.id=c.board_id WHERE cm.id=?",
            (ref_id,),
        ).fetchone()
        if row is None:
            return None
        base.update({"title": f"Comment on: {row['title']}", "card_id": row["card_id"], "board_id": row["board_id"], "project_id": row["project_id"], "comment_id": row["id"]})
        return base
    if kind == "attempt":
        row = conn.execute(
            "SELECT a.id, a.card_id, c.title, c.board_id, b.project_id FROM attempts a JOIN cards c ON c.id=a.card_id JOIN boards b ON b.id=c.board_id WHERE a.id=?",
            (ref_id,),
        ).fetchone()
        if row is None:
            return None
        base.update({"title": f"Attempt #{row['id']} on: {row['title']}", "card_id": row["card_id"], "board_id": row["board_id"], "project_id": row["project_id"], "attempt_id": row["id"]})
        return base
    if kind == "artifact":
        row = conn.execute(
            "SELECT ar.id, ar.card_id, ar.filename, c.title, c.board_id, b.project_id FROM artifacts ar JOIN cards c ON c.id=ar.card_id JOIN boards b ON b.id=c.board_id WHERE ar.id=?",
            (ref_id,),
        ).fetchone()
        if row is None:
            return None
        base.update({"title": f"Artifact: {row['filename']}", "card_id": row["card_id"], "board_id": row["board_id"], "project_id": row["project_id"], "artifact_id": row["id"], "download_url": f"/api/artifacts/{row['id']}/download"})
        return base
    if kind == "idea":
        row = conn.execute("SELECT id, title, status, scope, project_id FROM ideas WHERE id=?", (ref_id,)).fetchone()
        if row is None:
            return None
        base.update({"title": row["title"], "idea_id": row["id"], "idea_scope": row["scope"], "status": row["status"], "project_id": row["project_id"]})
        return base
    if kind == "idea_comment":
        row = conn.execute("SELECT cm.id, cm.idea_id, i.title, i.project_id FROM idea_comments cm JOIN ideas i ON i.id=cm.idea_id WHERE cm.id=?", (ref_id,)).fetchone()
        if row is None:
            return None
        base.update({"title": f"Comment on idea: {row['title']}", "idea_id": row["idea_id"], "project_id": row["project_id"]})
        return base
    return None


def reindex_fts(conn: sqlite3.Connection) -> dict[str, int]:
    counts = {"card": 0, "comment": 0, "attempt": 0, "artifact": 0, "idea": 0, "idea_comment": 0}
    with db.transaction(conn):
        conn.execute("DELETE FROM fts")
        for row in conn.execute("SELECT * FROM cards ORDER BY id").fetchall():
            body = _card_fts_body(row)
            if body.strip():
                conn.execute("INSERT INTO fts (kind, ref_id, body) VALUES ('card',?,?)", (row["id"], body))
                counts["card"] += 1
        for row in conn.execute("SELECT id, body FROM comments ORDER BY id").fetchall():
            if (row["body"] or "").strip():
                conn.execute("INSERT INTO fts (kind, ref_id, body) VALUES ('comment',?,?)", (row["id"], row["body"]))
                counts["comment"] += 1
        for row in conn.execute("SELECT id, summary FROM attempts ORDER BY id").fetchall():
            if (row["summary"] or "").strip():
                conn.execute("INSERT INTO fts (kind, ref_id, body) VALUES ('attempt',?,?)", (row["id"], row["summary"]))
                counts["attempt"] += 1
        for row in conn.execute("SELECT id, filename, kind FROM artifacts ORDER BY id").fetchall():
            body = f"{row['filename']} {row['kind']}".strip()
            if body:
                conn.execute("INSERT INTO fts (kind, ref_id, body) VALUES ('artifact',?,?)", (row["id"], body))
                counts["artifact"] += 1
        for row in conn.execute("SELECT id, title, description FROM ideas ORDER BY id").fetchall():
            body = f"{row['title']}\n{row['description'] or ''}".strip()
            if body:
                conn.execute("INSERT INTO fts (kind, ref_id, body) VALUES ('idea',?,?)", (row["id"], body))
                counts["idea"] += 1
        for row in conn.execute("SELECT id, body FROM idea_comments ORDER BY id").fetchall():
            if (row["body"] or "").strip():
                conn.execute("INSERT INTO fts (kind, ref_id, body) VALUES ('idea_comment',?,?)", (row["id"], row["body"]))
                counts["idea_comment"] += 1
    return counts


def get_stats(conn: sqlite3.Connection) -> dict[str, Any]:
    now = db.now()
    status_rows = conn.execute("SELECT status, COUNT(*) AS n FROM cards GROUP BY status").fetchall()
    kind_rows = conn.execute("SELECT kind, COUNT(*) AS n FROM cards GROUP BY kind").fetchall()
    attempts_rows = conn.execute("SELECT status, COUNT(*) AS n FROM attempts GROUP BY status").fetchall()
    tok = conn.execute("SELECT COALESCE(SUM(prompt_tokens),0) AS p, COALESCE(SUM(completion_tokens),0) AS c, COALESCE(SUM(cost_usd),0) AS cost FROM attempts").fetchone()
    pending_ready = 0
    for row in conn.execute("SELECT id FROM cards WHERE status='Pending' AND kind IN ('task','bug')").fetchall():
        c = _card_public(conn, _get_card_row(conn, int(row["id"])))
        if c["is_claimable"]:
            pending_ready += 1
    ver = conn.execute("SELECT COALESCE(SUM(CASE WHEN result='verified' THEN 1 ELSE 0 END),0) AS v, COALESCE(SUM(CASE WHEN result='needs_improvement' THEN 1 ELSE 0 END),0) AS n FROM verifications").fetchone()
    return {
        "projects": int(conn.execute("SELECT COUNT(*) FROM projects").fetchone()[0]),
        "boards": int(conn.execute("SELECT COUNT(*) FROM boards").fetchone()[0]),
        "cards_total": sum(int(r["n"]) for r in status_rows),
        "cards_by_status": {r["status"]: int(r["n"]) for r in status_rows},
        "cards_by_kind": {r["kind"]: int(r["n"]) for r in kind_rows},
        "ready_queue": pending_ready,
        "active_claims": int(conn.execute("SELECT COUNT(*) FROM cards WHERE owner_id IS NOT NULL AND lease_expires_at > ?", (now,)).fetchone()[0]),
        "active_review_claims": int(conn.execute("SELECT COUNT(*) FROM cards WHERE review_owner_id IS NOT NULL AND review_lease_expires_at > ?", (now,)).fetchone()[0]),
        "attempts_total": sum(int(r["n"]) for r in attempts_rows),
        "attempts_by_status": {r["status"]: int(r["n"]) for r in attempts_rows},
        "tokens": {"prompt": int(tok["p"]), "completion": int(tok["c"]), "cost_usd": float(tok["cost"])},
        "verifications": {"verified": int(ver["v"]), "needs_improvement": int(ver["n"])},
        "comments": int(conn.execute("SELECT COUNT(*) FROM comments").fetchone()[0]),
        "events": int(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]),
        "artifacts": int(conn.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0]),
        "edges": int(conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0]),
        "ideas": {
            "open": int(conn.execute("SELECT COUNT(*) FROM ideas WHERE status='Open'").fetchone()[0]),
            "promoted": int(conn.execute("SELECT COUNT(*) FROM ideas WHERE status='Promoted'").fetchone()[0]),
            "dismissed": int(conn.execute("SELECT COUNT(*) FROM ideas WHERE status='Dismissed'").fetchone()[0]),
        },
        "plan_cards": int(conn.execute("SELECT COUNT(*) FROM cards WHERE kind='plan'").fetchone()[0]),
        "proxy_usage": {
            "requests": int(conn.execute("SELECT COUNT(*) FROM proxy_usage").fetchone()[0]),
            "prompt_tokens": int(conn.execute("SELECT COALESCE(SUM(prompt_tokens),0) FROM proxy_usage").fetchone()[0]),
            "completion_tokens": int(conn.execute("SELECT COALESCE(SUM(completion_tokens),0) FROM proxy_usage").fetchone()[0]),
            "cost_usd": float(conn.execute("SELECT COALESCE(SUM(cost_usd),0) FROM proxy_usage").fetchone()[0]),
        },
    }


# ---------------------------------------------------------------------------
# demo data (explicitly labelled sample content; never creates fake attempts)


def create_demo_data(conn: sqlite3.Connection, actor: sqlite3.Row) -> dict[str, Any]:
    """Create a small sample project/board/cards for demos (idempotent by slug)."""
    existing = conn.execute("SELECT id FROM projects WHERE slug='sample-project'").fetchone()
    if existing is not None:
        project = _project_public(_get_project_row(conn, int(existing["id"])))
        boards = list_boards(conn, int(existing["id"]))
        return {"project": project, "boards": boards, "created": False}
    project = create_project(
        conn,
        actor,
        "Sample Project",
        slug="sample-project",
        description="Sample project created by --demo-data; replace with your real project.",
        base_branch="main",
        test_command="echo sample",
    )
    board = create_board(conn, actor, int(project["id"]), "Sample Board", slug="sample-board", description="Sample board")
    epic = create_card(
        conn,
        actor,
        int(board["id"]),
        "[SAMPLE] Sample epic",
        kind="epic",
        description="Sample epic container; children roll up into its status.",
        status="Backlog",
    )
    idea = create_idea(
        conn,
        actor,
        "[SAMPLE] Idea: add a health check endpoint",
        "Sample idea seed; promote it to create a linked task.",
        scope="task",
        project_id=int(project["id"]),
        board_id=int(board["id"]),
    )
    task = create_card(
        conn,
        actor,
        int(board["id"]),
        "[SAMPLE] Sample task",
        kind="task",
        parent_card_id=int(epic["id"]),
        description="Sample task ready to claim; replace acceptance criteria with real ones.",
        acceptance_criteria="Sample acceptance criterion.",
        verification_instructions="Sample verification instruction.",
        status="Pending",
    )
    return {"project": project, "boards": [board], "epic": epic, "idea": idea, "task": task, "created": True}

# ---------------------------------------------------------------------------
# human controls, attention, proxy usage


def set_project_paused(conn: sqlite3.Connection, actor: sqlite3.Row, project_id: int, paused: bool) -> dict[str, Any]:
    _require_human_or_planner(actor)
    row = _get_project_row(conn, int(project_id))
    conn.execute("UPDATE projects SET paused=?, updated_at=? WHERE id=?", (1 if paused else 0, db.now(), int(project_id)))
    _log_event(conn, actor_id=actor["id"], type_="project_paused" if paused else "project_resumed", payload={"project_id": int(project_id)})
    return _project_public(_get_project_row(conn, int(project_id)))


def attention_key(item: dict[str, Any]) -> str:
    """Stable key for an attention item (used for acks and notification dedupe)."""
    t = str(item.get("type") or "item")
    if item.get("integration_id") is not None:
        key = f"{t}:integration:{int(item['integration_id'])}"
        if t == "integration_problem":
            parts = str(item.get("detail") or "").split()
            if len(parts) >= 2:
                key += ":" + parts[1]
        return key
    if item.get("card_id") is not None:
        return f"{t}:card:{int(item['card_id'])}"
    if item.get("project_id") is not None:
        return f"{t}:project:{int(item['project_id'])}"
    return f"{t}:{item.get('title') or 'unknown'}"


def ack_attention(conn: sqlite3.Connection, actor: sqlite3.Row, key: str, note: str = "") -> dict[str, Any]:
    """Acknowledge an attention item (human/planner); acknowledged items are dimmed/hidden and not notified."""
    _require_human_or_planner(actor)
    key_s = str(key or "").strip()
    if not key_s:
        raise ApiError(400, "invalid_key", "attention key is required")
    note_s = str(note or "")[:500]
    with db.transaction(conn):
        now = db.now()
        conn.execute(
            """INSERT INTO attention_acks (key, acked_by, acked_at, note) VALUES (?,?,?,?)
               ON CONFLICT(key) DO UPDATE SET acked_by=excluded.acked_by, acked_at=excluded.acked_at, note=excluded.note""",
            (key_s, actor["id"], now, note_s),
        )
        _log_event(conn, actor_id=actor["id"], type_="attention_acked", payload={"key": key_s, "note": note_s})
    row = conn.execute("SELECT * FROM attention_acks WHERE key=?", (key_s,)).fetchone()
    return {"key": row["key"], "acked_by": row["acked_by"], "acked_at": row["acked_at"], "note": row["note"]}


def get_attention(conn: sqlite3.Connection, *, include_acked: bool = True) -> dict[str, Any]:
    """Human attention inbox: blocked/quarantined cards, needs-improvement cards, stalled reviews, paused projects, pending plans."""
    now = db.now()
    items: list[dict[str, Any]] = []
    rows = conn.execute(
        """SELECT c.*, b.name AS board_name, b.project_id AS project_id, p.name AS project_name FROM cards c
           JOIN boards b ON b.id=c.board_id JOIN projects p ON p.id=b.project_id
           WHERE c.status='Blocked' ORDER BY c.updated_at DESC LIMIT 100"""
    ).fetchall()
    for r in rows:
        q = conn.execute("SELECT payload FROM events WHERE card_id=? AND type='quarantined' ORDER BY id DESC LIMIT 1", (int(r["id"]),)).fetchone()
        detail = "blocked"
        if q is not None:
            try:
                payload = db.json_load(q["payload"], {})
                detail = f"quarantined after {payload.get('failed_attempts')} failed attempts"
            except Exception:
                pass
        items.append({"type": "blocked_card", "severity": "high", "card_id": int(r["id"]), "project_id": int(r["project_id"]), "title": r["title"], "detail": detail, "updated_at": r["updated_at"]})
    rows = conn.execute(
        """SELECT c.*, b.name AS board_name, b.project_id AS project_id, p.name AS project_name FROM cards c
           JOIN boards b ON b.id=c.board_id JOIN projects p ON p.id=b.project_id
           WHERE c.status='Needs Improvement' ORDER BY c.updated_at DESC LIMIT 100"""
    ).fetchall()
    for r in rows:
        items.append({"type": "needs_improvement", "severity": "medium", "card_id": int(r["id"]), "project_id": int(r["project_id"]), "title": r["title"], "detail": "reviewer requested improvements; builder resume pending", "updated_at": r["updated_at"]})
    rows = conn.execute(
        """SELECT c.*, b.name AS board_name, b.project_id AS project_id, p.name AS project_name FROM cards c
           JOIN boards b ON b.id=c.board_id JOIN projects p ON p.id=b.project_id
           WHERE c.status='Pending Review' AND c.review_owner_id IS NULL AND COALESCE(c.review_entered_at, c.updated_at) < ? ORDER BY c.updated_at DESC LIMIT 100""",
        (now - 300,),
    ).fetchall()
    for r in rows:
        items.append({"type": "review_waiting", "severity": "medium", "card_id": int(r["id"]), "project_id": int(r["project_id"]), "title": r["title"], "detail": "Pending Review with no reviewer for >5 minutes", "updated_at": r["updated_at"]})
    rows = conn.execute(
        """SELECT c.*, b.name AS board_name, b.project_id AS project_id, p.name AS project_name FROM cards c
           JOIN boards b ON b.id=c.board_id JOIN projects p ON p.id=b.project_id
           WHERE c.kind='plan' AND c.status='Pending' ORDER BY c.updated_at DESC LIMIT 50"""
    ).fetchall()
    for r in rows:
        items.append({"type": "plan_requested", "severity": "low", "card_id": int(r["id"]), "project_id": int(r["project_id"]), "title": r["title"], "detail": "plan requested; waiting for a planner agent", "updated_at": r["updated_at"]})
    integ_rows = conn.execute(
        """SELECT i.*, c.title AS card_title FROM integrations i JOIN cards c ON c.id=i.card_id
           WHERE i.status IN ('pending','conflict','protected_path_violation','failed') ORDER BY i.id DESC LIMIT 100"""
    ).fetchall()
    for r in integ_rows:
        sev = "medium" if r["status"] == "pending" else "high"
        detail = f"integration {r['status']}" + (f" — {r['error']}" if r["error"] else "") + (f" (branch {r['branch']})" if r["branch"] else "")
        items.append({"type": "integration_pending" if r["status"] == "pending" else "integration_problem", "severity": sev, "card_id": int(r["card_id"]), "project_id": int(r["project_id"]), "title": r["card_title"], "detail": detail, "integration_id": int(r["id"]), "updated_at": r["created_at"]})
    rows = conn.execute("SELECT * FROM projects WHERE COALESCE(paused,0)=1 ORDER BY updated_at DESC").fetchall()
    for r in rows:
        items.append({"type": "project_paused", "severity": "low", "project_id": int(r["id"]), "title": r["name"], "detail": "project paused by human", "updated_at": r["updated_at"]})
    for r in conn.execute("SELECT * FROM projects WHERE COALESCE(token_budget,0) > 0").fetchall():
        spent = int(conn.execute(
            "SELECT COALESCE(SUM(a.prompt_tokens + a.completion_tokens),0) FROM attempts a JOIN cards c ON c.id=a.card_id JOIN boards b ON b.id=c.board_id WHERE b.project_id=?",
            (int(r["id"]),),
        ).fetchone()[0])
        if spent >= int(r["token_budget"]):
            items.append({"type": "project_budget_exhausted", "severity": "high", "project_id": int(r["id"]), "title": r["name"], "detail": f"token budget exhausted ({spent}/{int(r['token_budget'])})", "updated_at": r["updated_at"]})
    acks: dict[str, sqlite3.Row] = {}
    try:
        for a in conn.execute("SELECT aa.*, ac.handle AS acked_by_handle FROM attention_acks aa LEFT JOIN actors ac ON ac.id=aa.acked_by").fetchall():
            acks[str(a["key"])] = a
    except Exception:
        acks = {}
    for it in items:
        key = attention_key(it)
        it["key"] = key
        a = acks.get(key)
        it["acked"] = a is not None
        if a is not None:
            it["ack"] = {"acked_by": a["acked_by"], "acked_by_handle": a["acked_by_handle"], "acked_at": a["acked_at"], "note": a["note"]}
    unacked = sum(1 for it in items if not it.get("acked"))
    if not include_acked:
        items = [it for it in items if not it.get("acked")]
    return {"count": len(items), "unacked_count": unacked, "items": items, "generated_at": now}


def list_notifications(conn: sqlite3.Connection, limit: int = 100) -> dict[str, Any]:
    limit = max(1, min(int(limit), 500))
    rows = conn.execute("SELECT * FROM notifications ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return {"notifications": [dict(r) for r in rows]}


def record_proxy_usage(conn: sqlite3.Connection, record: dict[str, Any]) -> int:
    """Persist proxy request metadata/usage only (never prompt/response content)."""
    cur = conn.execute(
        """INSERT INTO proxy_usage (ts, actor_id, actor_handle, class, model, status, prompt_tokens, completion_tokens, cost_usd, ttft_ms, duration_ms, streamed, error)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            db.now(),
            record.get("actor_id"),
            record.get("actor_handle"),
            str(record.get("class") or record.get("cls") or ""),
            str(record.get("model") or ""),
            int(record.get("status") or 0),
            int(record.get("prompt_tokens") or 0),
            int(record.get("completion_tokens") or 0),
            float(record.get("cost_usd") or 0.0),
            record.get("ttft_ms"),
            record.get("duration_ms"),
            1 if record.get("streamed") else 0,
            record.get("error"),
        ),
    )
    return int(cur.lastrowid)


def list_proxy_usage(conn: sqlite3.Connection, limit: int = 100) -> dict[str, Any]:
    limit = max(1, min(int(limit), 1000))
    rows = conn.execute("SELECT * FROM proxy_usage ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    agg = conn.execute(
        "SELECT COUNT(*) AS n, COALESCE(SUM(prompt_tokens),0) AS p, COALESCE(SUM(completion_tokens),0) AS c, COALESCE(SUM(cost_usd),0) AS cost FROM proxy_usage"
    ).fetchone()
    by_class = conn.execute("SELECT COALESCE(class,'') AS class, COUNT(*) AS n, COALESCE(SUM(prompt_tokens),0) AS p, COALESCE(SUM(completion_tokens),0) AS c FROM proxy_usage GROUP BY class").fetchall()
    return {
        "totals": {"requests": int(agg["n"]), "prompt_tokens": int(agg["p"]), "completion_tokens": int(agg["c"]), "cost_usd": float(agg["cost"])},
        "by_class": {r["class"] or "unknown": {"requests": int(r["n"]), "prompt_tokens": int(r["p"]), "completion_tokens": int(r["c"])} for r in by_class},
        "items": [dict(r) for r in rows],
    }


# ---------------------------------------------------------------------------
# integration / merge pipeline (patch/commit/branch from verified workspace)


def _is_protected_path(rel: str, patterns: list[str]) -> bool:
    rel = str(rel or "").replace("\\", "/").lstrip("/")
    while rel.startswith("./"):
        rel = rel[2:]
    for pat in patterns:
        if pat.endswith("/"):
            base = pat.rstrip("/")
            if rel == base or rel.startswith(base + "/"):
                return True
        else:
            if rel == pat or rel.startswith(pat + "/"):
                return True
    return False


def _git_run(repo: str, args: list[str], *, env: dict[str, str] | None = None, timeout: int = 120) -> subprocess.CompletedProcess:
    e = dict(os.environ)
    e.setdefault("GIT_TERMINAL_PROMPT", "0")
    if env:
        e.update(env)
    return subprocess.run(["git", "-C", repo] + args, capture_output=True, text=True, timeout=timeout, env=e)


def _integration_public(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    d = dict(row)
    d["files_changed"] = db.json_load(d.get("files_changed"), [])
    return d


def _enrich_integration(conn: sqlite3.Connection, d: dict[str, Any]) -> dict[str, Any]:
    """Add read-only provenance context for the Integrate queue UI: card title + source/origin idea."""
    card_id = d.get("card_id")
    if card_id is not None:
        card_row = conn.execute("SELECT id, title FROM cards WHERE id=?", (int(card_id),)).fetchone()
        if card_row is not None:
            d["card_title"] = card_row["title"]
        src = _card_source_idea(conn, int(card_id))
        d["source_idea"] = src
        if src is None and d.get("project_id") is not None:
            d["origin_idea"] = _project_origin_idea_label(conn, int(d["project_id"]))
        else:
            d["origin_idea"] = None
    return d


def get_integration(conn: sqlite3.Connection, integration_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM integrations WHERE id=?", (int(integration_id),)).fetchone()
    if row is None:
        raise ApiError(404, "integration_not_found", f"integration {integration_id} not found")
    return _enrich_integration(conn, _integration_public(row))


def list_integrations(conn: sqlite3.Connection, *, status: str | None = None, project_id: int | None = None, card_id: int | None = None, limit: int = 200) -> list[dict[str, Any]]:
    where: list[str] = []
    params: list[Any] = []
    if status:
        where.append("status=?")
        params.append(status)
    if project_id is not None:
        where.append("project_id=?")
        params.append(int(project_id))
    if card_id is not None:
        where.append("card_id=?")
        params.append(int(card_id))
    sql = "SELECT * FROM integrations"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(max(1, min(int(limit), 1000)))
    return [_enrich_integration(conn, _integration_public(r)) for r in conn.execute(sql, params).fetchall()]


def _latest_builder_attempt(conn: sqlite3.Connection, card_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM attempts WHERE card_id=? AND kind IN ('work','improvement') AND status='succeeded' ORDER BY id DESC LIMIT 1",
        (int(card_id),),
    ).fetchone()


def _workspace_tar_artifact(conn: sqlite3.Connection, attempt_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM artifacts WHERE attempt_id=? AND kind='workspace' AND filename='workspace-files.tar.gz' ORDER BY id DESC LIMIT 1",
        (int(attempt_id),),
    ).fetchone()


def _read_workspace_tar(full_path: str) -> dict[str, tuple[bytes, int]]:
    files: dict[str, tuple[bytes, int]] = {}
    with tarfile.open(full_path, "r:gz") as tar:
        for m in tar.getmembers():
            if not m.isfile():
                continue
            name = m.name.replace("\\", "/").lstrip("./")
            junk_prefixes = ("artifacts/", ".git/", "node_modules/", ".npm/", "npm/", "__pycache__/", ".cache/", ".home/", ".pytest_cache/", ".venv/")
            if not name or name.startswith(junk_prefixes) or ".." in name.split("/"):
                continue
            fh = tar.extractfile(m)
            if fh is None:
                continue
            files[name] = (fh.read(), int(m.mode or 0o644) & 0o777)
    return files


def _repo_files(repo_path: str) -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    for root, dirs, files in os.walk(repo_path):
        dirs[:] = [d for d in dirs if d not in (".git", "artifacts")]
        for name in files:
            full = os.path.join(root, name)
            rel = os.path.relpath(full, repo_path).replace(os.sep, "/")
            try:
                with open(full, "rb") as fh:
                    out[rel] = fh.read()
            except OSError:
                pass
    return out


def _workspace_changes(conn: sqlite3.Connection, project: sqlite3.Row, attempt_id: int, storage_dir: str) -> tuple[dict[str, tuple[bytes, int]], dict[str, bytes], list[str], list[str]]:
    art = _workspace_tar_artifact(conn, attempt_id)
    if art is None:
        raise ApiError(409, "no_workspace_artifact", f"attempt {attempt_id} has no workspace-files.tar.gz artifact")
    meta, full = artifact_file(conn, int(art["id"]), storage_dir)
    tar_files = _read_workspace_tar(full)
    repo_path = str(project["repo_path"] or "")
    repo_files = _repo_files(repo_path) if os.path.isdir(repo_path) else {}
    changed: list[str] = []
    for name, (data, _mode) in tar_files.items():
        if name not in repo_files or repo_files[name] != data:
            changed.append(name)
    for name in repo_files:
        if name not in tar_files:
            changed.append(name)
    changed = sorted(set(changed))
    patterns = [".github/workflows/", ".forgejo/workflows/"] + [str(x) for x in db.json_load(project["protected_paths"], [])]
    violations = [c for c in changed if _is_protected_path(c, patterns)]
    return tar_files, repo_files, changed, violations


def _record_integration_event(conn: sqlite3.Connection, integ: sqlite3.Row, actor_id: int | None, event_type: str, extra: dict[str, Any] | None = None) -> None:
    payload = {"integration_id": int(integ["id"]), "card_id": int(integ["card_id"]), "status": integ["status"], "branch": integ["branch"], "commit_sha": integ["commit_sha"], "policy": integ["policy"]}
    if extra:
        payload.update(extra)
    _log_event(conn, card_id=int(integ["card_id"]), actor_id=actor_id, type_=event_type, payload=payload)


def _update_integration(conn: sqlite3.Connection, integration_id: int, **fields: Any) -> sqlite3.Row:
    sets = ", ".join(f"{k}=?" for k in fields)
    conn.execute(f"UPDATE integrations SET {sets} WHERE id=?", list(fields.values()) + [integration_id])
    return conn.execute("SELECT * FROM integrations WHERE id=?", (integration_id,)).fetchone()


_REPO_LOCKS: dict[str, threading.Lock] = {}
_REPO_LOCKS_GUARD = threading.Lock()


def _repo_lock(repo_path: str) -> threading.Lock:
    key = os.path.realpath(repo_path or ".")
    with _REPO_LOCKS_GUARD:
        lock = _REPO_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _REPO_LOCKS[key] = lock
        return lock


def _git_bytes(repo: str, args: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
    e = dict(os.environ)
    e.setdefault("GIT_TERMINAL_PROMPT", "0")
    return subprocess.run(["git", "-C", repo] + args, capture_output=True, timeout=timeout, env=e)


def _base_tree_files(repo_path: str, base_sha: str) -> dict[str, bytes]:
    """Read all files of a git commit into {path: bytes} (used to distinguish builder changes from later repo changes)."""
    out: dict[str, bytes] = {}
    r = _git_bytes(repo_path, ["ls-tree", "-r", "-z", "--full-tree", base_sha])
    if r.returncode != 0:
        return out
    for entry in r.stdout.split(b"\x00"):
        if not entry:
            continue
        try:
            meta, name = entry.split(b"\t", 1)
            _mode, typ, sha = meta.split()
            if typ != b"blob":
                continue
            rel = name.decode("utf-8", errors="replace")
            blob = _git_bytes(repo_path, ["cat-file", "blob", sha.decode()])
            if blob.returncode == 0:
                out[rel] = blob.stdout
        except Exception:
            continue
    return out


def _workspace_base_sha(conn: sqlite3.Connection, card_id: int, attempt_id: int | None = None) -> str | None:
    """Base commit of the workspace used by the given builder attempt (latest workspace_base event at/before it)."""
    if attempt_id is not None:
        row = conn.execute(
            """SELECT e.payload FROM events e JOIN attempts a ON a.id=e.attempt_id
               WHERE a.card_id=? AND a.kind IN ('work','improvement') AND e.type='workspace_base' AND e.attempt_id <= ?
               ORDER BY e.id DESC LIMIT 1""",
            (int(card_id), int(attempt_id)),
        ).fetchone()
    else:
        row = conn.execute(
            """SELECT e.payload FROM events e JOIN attempts a ON a.id=e.attempt_id
               WHERE a.card_id=? AND a.kind IN ('work','improvement') AND e.type='workspace_base' ORDER BY e.id DESC LIMIT 1""",
            (int(card_id),),
        ).fetchone()
    if row is None:
        return None
    try:
        payload = db.json_load(row["payload"], {})
        sha = payload.get("base_sha")
        return str(sha) if sha else None
    except Exception:
        return None


def _merge_integration_branch_locked(conn: sqlite3.Connection, integ: sqlite3.Row, actor_id: int | None) -> sqlite3.Row:
    project = _get_project_row(conn, int(integ["project_id"]))
    repo_path = str(project["repo_path"] or "")
    target = str(integ["target_branch"] or project["merge_target"] or "main")
    branch = str(integ["branch"] or "")
    if not branch:
        return _update_integration(conn, int(integ["id"]), status="failed", error="missing_branch", actor_id=actor_id)
    r = _git_run(repo_path, ["checkout", target])
    if r.returncode != 0:
        return _update_integration(conn, int(integ["id"]), status="failed", error=f"checkout_failed: {(r.stderr or r.stdout).strip()[:300]}", actor_id=actor_id)
    env = {"GIT_AUTHOR_NAME": "swarmboard", "GIT_AUTHOR_EMAIL": "swarmboard@local", "GIT_COMMITTER_NAME": "swarmboard", "GIT_COMMITTER_EMAIL": "swarmboard@local"}
    m = _git_run(repo_path, ["merge", "--no-ff", branch, "-m", f"swarmboard: integrate card #{int(integ['card_id'])} ({branch})"], env=env)
    if m.returncode != 0:
        _git_run(repo_path, ["merge", "--abort"])
        row = _update_integration(conn, int(integ["id"]), status="conflict", error=f"merge_conflict: {(m.stderr or m.stdout).strip()[:300]}", actor_id=actor_id)
        _record_integration_event(conn, row, actor_id, "integration_conflict", {"error": row["error"]})
        return row
    sha = _git_run(repo_path, ["rev-parse", "HEAD"]).stdout.strip()
    row = _update_integration(conn, int(integ["id"]), status="integrated", integrated_at=db.now(), actor_id=actor_id, error=None, commit_sha=sha or integ["commit_sha"])
    _edge_add(conn, "card", int(integ["card_id"]), "project", int(integ["project_id"]), "integrated_as", actor_id, metadata={"integration_id": int(integ["id"]), "branch": branch, "commit_sha": sha or integ["commit_sha"], "target_branch": target})
    _record_integration_event(conn, row, actor_id, "integration_completed", {"target_branch": target, "merge_commit": sha})
    return row


def _merge_integration_branch(conn: sqlite3.Connection, integ: sqlite3.Row, actor_id: int | None) -> sqlite3.Row:
    project = _get_project_row(conn, int(integ["project_id"]))
    with _repo_lock(str(project["repo_path"] or "")):
        return _merge_integration_branch_locked(conn, integ, actor_id)


def _do_integrate_locked(conn: sqlite3.Connection, integ: sqlite3.Row, actor_id: int | None, storage_dir: str, *, merge_now: bool, force: bool = False) -> sqlite3.Row:
    """Create branch/commit from the verified workspace snapshot (conflict-aware vs builder base commit); optionally merge."""
    project = _get_project_row(conn, int(integ["project_id"]))
    repo_path = str(project["repo_path"] or "")
    if not repo_path or not os.path.isdir(os.path.join(repo_path, ".git")):
        row = _update_integration(conn, int(integ["id"]), status="failed", error="repo_not_git: project repo_path is missing or not a git repository", actor_id=actor_id)
        _record_integration_event(conn, row, actor_id, "integration_failed", {"error": row["error"]})
        return row
    if integ["status"] == "pending" and integ["commit_sha"] and integ["branch"] and merge_now:
        return _merge_integration_branch_locked(conn, integ, actor_id)
    attempt_id = int(integ["attempt_id"])
    try:
        tar_files, repo_files, _raw_changed, _raw_violations = _workspace_changes(conn, project, attempt_id, storage_dir)
    except ApiError as exc:
        row = _update_integration(conn, int(integ["id"]), status="failed", error=f"{exc.code}: {exc.message}", actor_id=actor_id)
        _record_integration_event(conn, row, actor_id, "integration_failed", {"error": row["error"]})
        return row
    target = str(project["merge_target"] or project["base_branch"] or "main")
    if _git_run(repo_path, ["rev-parse", "--verify", target]).returncode != 0:
        target = str(project["base_branch"] or "main")
        if _git_run(repo_path, ["rev-parse", "--verify", target]).returncode != 0:
            row = _update_integration(conn, int(integ["id"]), status="failed", error=f"target_branch_missing: {target}", actor_id=actor_id)
            _record_integration_event(conn, row, actor_id, "integration_failed", {"error": row["error"]})
            return row
    # Builder changes are computed against the commit the builder workspace was cloned from (when recorded),
    # so files changed by other integrations after the builder started are not silently overwritten.
    base_sha = _workspace_base_sha(conn, int(integ["card_id"]), attempt_id)
    base_files: dict[str, bytes] | None = None
    if base_sha and _git_run(repo_path, ["cat-file", "-e", base_sha + "^{commit}"]).returncode == 0:
        base_files = _base_tree_files(repo_path, base_sha)
    if base_files is not None:
        builder_changed: list[str] = []
        for name, (data, _mode) in tar_files.items():
            if base_files.get(name) != data:
                builder_changed.append(name)
        for name in base_files:
            if name not in tar_files:
                builder_changed.append(name)
        builder_changed = sorted(set(builder_changed))
        patterns = [".github/workflows/", ".forgejo/workflows/"] + [str(x) for x in db.json_load(project["protected_paths"], [])]
        violations = [c for c in builder_changed if _is_protected_path(c, patterns)]
    else:
        builder_changed = _raw_changed
        patterns = [".github/workflows/", ".forgejo/workflows/"] + [str(x) for x in db.json_load(project["protected_paths"], [])]
        violations = _raw_violations
    if violations:
        row = _update_integration(conn, int(integ["id"]), status="protected_path_violation", error="protected paths modified: " + ", ".join(violations[:10]), files_changed=db.json_dump(builder_changed), actor_id=actor_id)
        _record_integration_event(conn, row, actor_id, "integration_blocked", {"reason": "protected_path_violation", "files": violations[:20]})
        return row
    if not builder_changed:
        row = _update_integration(conn, int(integ["id"]), status="failed", error="no_changes: workspace matches repository", files_changed="[]", actor_id=actor_id)
        _record_integration_event(conn, row, actor_id, "integration_failed", {"error": row["error"]})
        return row
    status_porcelain = _git_run(repo_path, ["status", "--porcelain"]).stdout.strip()
    if status_porcelain:
        row = _update_integration(conn, int(integ["id"]), status="failed", error="repo_dirty: project repository working tree has uncommitted changes", actor_id=actor_id)
        _record_integration_event(conn, row, actor_id, "integration_failed", {"error": row["error"]})
        return row
    # checkout target and detect conflicts against current target state
    r = _git_run(repo_path, ["checkout", target])
    if r.returncode != 0:
        row = _update_integration(conn, int(integ["id"]), status="failed", error=f"checkout_failed: {(r.stderr or r.stdout).strip()[:300]}", actor_id=actor_id)
        _record_integration_event(conn, row, actor_id, "integration_failed", {"error": row["error"]})
        return row
    target_sha = _git_run(repo_path, ["rev-parse", "HEAD"]).stdout.strip()
    current_files = _base_tree_files(repo_path, target_sha)  # git blobs (normalized), not working-tree bytes
    conflicts: list[str] = []
    if base_files is not None:
        for rel in builder_changed:
            base_c = base_files.get(rel)
            cur_c = current_files.get(rel)
            tar_c = tar_files[rel][0] if rel in tar_files else None
            if cur_c != base_c and cur_c != tar_c:
                conflicts.append(rel)
    if conflicts and not force:
        _git_run(repo_path, ["checkout", "--", "."])
        row = _update_integration(conn, int(integ["id"]), status="conflict", error="conflict: files changed since builder base: " + ", ".join(conflicts[:10]), files_changed=db.json_dump(builder_changed), actor_id=actor_id)
        _record_integration_event(conn, row, actor_id, "integration_conflict", {"files": conflicts[:20]})
        return row
    if conflicts and force:
        _log_event(conn, card_id=int(integ["card_id"]), actor_id=actor_id, type_="integration_force_resolved", payload={"files": conflicts[:50], "integration_id": int(integ["id"])})
    branch = f"swarm/card-{int(integ['card_id'])}-attempt-{attempt_id}"
    r = _git_run(repo_path, ["checkout", "-B", branch, target])
    if r.returncode != 0:
        row = _update_integration(conn, int(integ["id"]), status="failed", error=f"branch_failed: {(r.stderr or r.stdout).strip()[:300]}", actor_id=actor_id)
        _record_integration_event(conn, row, actor_id, "integration_failed", {"error": row["error"]})
        return row
    try:
        for rel in builder_changed:
            full = os.path.join(repo_path, rel)
            if rel in tar_files:
                data, mode = tar_files[rel]
                os.makedirs(os.path.dirname(full), exist_ok=True)
                with open(full, "wb") as fh:
                    fh.write(data)
                try:
                    os.chmod(full, mode)
                except OSError:
                    pass
            else:
                try:
                    os.remove(full)
                except OSError:
                    pass
    except OSError as exc:
        _git_run(repo_path, ["checkout", "--", "."])
        _git_run(repo_path, ["checkout", target])
        row = _update_integration(conn, int(integ["id"]), status="failed", error=f"apply_failed: {exc}", actor_id=actor_id)
        _record_integration_event(conn, row, actor_id, "integration_failed", {"error": row["error"]})
        return row
    actor_row = _get_actor_row(conn, actor_id) if actor_id is not None else None
    handle = actor_row["handle"] if actor_row is not None else "swarmboard"
    env = {"GIT_AUTHOR_NAME": handle, "GIT_AUTHOR_EMAIL": f"{handle}@swarmboard.local", "GIT_COMMITTER_NAME": handle, "GIT_COMMITTER_EMAIL": f"{handle}@swarmboard.local"}
    _git_run(repo_path, ["add", "-A"])
    card_row = _get_card_row(conn, int(integ["card_id"]))
    c = _git_run(repo_path, ["commit", "-m", f"swarmboard: card #{int(integ['card_id'])} {card_row['title']} (attempt #{attempt_id})"], env=env)
    if c.returncode != 0:
        _git_run(repo_path, ["checkout", target])
        row = _update_integration(conn, int(integ["id"]), status="failed", error=f"commit_failed: {(c.stderr or c.stdout).strip()[:300]}", files_changed=db.json_dump(builder_changed), actor_id=actor_id)
        _record_integration_event(conn, row, actor_id, "integration_failed", {"error": row["error"]})
        return row
    commit_sha = _git_run(repo_path, ["rev-parse", "HEAD"]).stdout.strip()
    row = _update_integration(conn, int(integ["id"]), branch=branch, commit_sha=commit_sha, target_branch=target, files_changed=db.json_dump(builder_changed), diff_sha256=hashlib.sha256(db.json_dump(builder_changed).encode()).hexdigest(), error=None, actor_id=actor_id)
    _record_integration_event(conn, row, actor_id, "integration_branch_created", {"files": builder_changed[:50], "target_branch": target, "base_sha": base_sha})
    if merge_now:
        return _merge_integration_branch_locked(conn, row, actor_id)
    _git_run(repo_path, ["checkout", target])
    return conn.execute("SELECT * FROM integrations WHERE id=?", (int(integ["id"]),)).fetchone()


def _do_integrate(conn: sqlite3.Connection, integ: sqlite3.Row, actor_id: int | None, storage_dir: str, *, merge_now: bool, force: bool = False) -> sqlite3.Row:
    project = _get_project_row(conn, int(integ["project_id"]))
    with _repo_lock(str(project["repo_path"] or "")):
        return _do_integrate_locked(conn, integ, actor_id, storage_dir, merge_now=merge_now, force=force)


def _create_integration_for_verified(conn: sqlite3.Connection, card_row: sqlite3.Row, actor_id: int | None, storage_dir: str | None) -> sqlite3.Row | None:
    if card_row["kind"] not in ("task", "bug"):
        return None  # planning cards/containers are not code changes
    builder = _latest_builder_attempt(conn, int(card_row["id"]))
    if builder is None:
        return None
    board = _get_board_row(conn, int(card_row["board_id"]))
    project = _get_project_row(conn, int(board["project_id"]))
    policy = "auto" if not bool(project["merge_requires_approval"]) else "human_approval"
    existing = conn.execute("SELECT * FROM integrations WHERE card_id=? AND attempt_id=?", (int(card_row["id"]), int(builder["id"]))).fetchone()
    if existing is not None:
        return existing
    cur = conn.execute(
        "INSERT INTO integrations (card_id, attempt_id, project_id, target_branch, status, policy, created_at) VALUES (?,?,?,?,?,?,?)",
        (int(card_row["id"]), int(builder["id"]), int(project["id"]), str(project["merge_target"] or project["base_branch"] or "main"), "pending", policy, db.now()),
    )
    integ = conn.execute("SELECT * FROM integrations WHERE id=?", (int(cur.lastrowid),)).fetchone()
    _record_integration_event(conn, integ, actor_id, "integration_requested", {"policy": policy})
    if policy == "auto" and storage_dir:
        return _do_integrate(conn, integ, actor_id, storage_dir, merge_now=True)
    return integ


def integrate_card(conn: sqlite3.Connection, actor: sqlite3.Row, card_id: int, storage_dir: str, *, force: bool = False) -> dict[str, Any]:
    """Human/planner integrates a verified card's workspace snapshot into the project repository/branch.
    force=True resolves content conflicts by accepting the builder snapshot over changed target files (audited)."""
    _require_human_or_planner(actor)
    card = _get_card_row(conn, int(card_id))
    if card["status"] != "Done":
        raise ApiError(409, "not_done", f"only Done cards can be integrated (currently {card['status']})")
    integ = conn.execute("SELECT * FROM integrations WHERE card_id=? ORDER BY id DESC LIMIT 1", (int(card_id),)).fetchone()
    if integ is None or integ["status"] in ("rejected", "failed", "conflict", "protected_path_violation"):
        builder = _latest_builder_attempt(conn, int(card_id))
        if builder is None:
            raise ApiError(409, "no_builder_attempt", "card has no succeeded builder attempt to integrate")
        board = _get_board_row(conn, int(card["board_id"]))
        project = _get_project_row(conn, int(board["project_id"]))
        # retry: reuse an existing integration row for the same builder attempt (UNIQUE(card_id, attempt_id))
        same = conn.execute("SELECT * FROM integrations WHERE card_id=? AND attempt_id=?", (int(card_id), int(builder["id"]))).fetchone()
        if same is not None:
            integ = _update_integration(conn, int(same["id"]), status="pending", policy="human_approval", error=None, branch=None, commit_sha=None, files_changed="[]", diff_sha256=None, actor_id=None, integrated_at=None)
            _record_integration_event(conn, integ, actor["id"], "integration_retry_requested", {"policy": "human_approval"})
        else:
            cur = conn.execute(
                "INSERT INTO integrations (card_id, attempt_id, project_id, target_branch, status, policy, created_at) VALUES (?,?,?,?,?,?,?)",
                (int(card_id), int(builder["id"]), int(project["id"]), str(project["merge_target"] or project["base_branch"] or "main"), "pending", "human_approval", db.now()),
            )
            integ = conn.execute("SELECT * FROM integrations WHERE id=?", (int(cur.lastrowid),)).fetchone()
    if integ["status"] == "integrated":
        return {"integration": _integration_public(integ), "card": _card_public(conn, card)}
    if integ["status"] == "pending" and integ["commit_sha"] and integ["branch"]:
        row = _merge_integration_branch(conn, integ, actor["id"])
    else:
        row = _do_integrate(conn, integ, actor["id"], storage_dir, merge_now=True, force=force)
    return {"integration": _integration_public(row), "card": _card_public(conn, _get_card_row(conn, int(card_id)))}


def reject_integration(conn: sqlite3.Connection, actor: sqlite3.Row, card_id: int, reason: str = "") -> dict[str, Any]:
    _require_human_or_planner(actor)
    integ = conn.execute("SELECT * FROM integrations WHERE card_id=? ORDER BY id DESC LIMIT 1", (int(card_id),)).fetchone()
    if integ is None:
        raise ApiError(404, "no_integration", f"card {card_id} has no integration record")
    if integ["status"] not in ("pending",):
        raise ApiError(409, "invalid_integration_state", f"integration is {integ['status']}")
    row = _update_integration(conn, int(integ["id"]), status="rejected", error=(reason or "rejected by human")[:500], actor_id=actor["id"])
    _record_integration_event(conn, row, actor["id"], "integration_rejected", {"reason": reason})
    return _integration_public(row)



# ---------------------------------------------------------------------------
# storage / workspace retention cleanup


def _path_size(path: str) -> int:
    total = 0
    if os.path.isfile(path):
        try:
            return os.path.getsize(path)
        except OSError:
            return 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    return total


def cleanup_storage(
    conn: sqlite3.Connection,
    storage_dir: str,
    workspace_root: str | None = None,
    *,
    workspace_keep_days: float = 7.0,
    orphan_grace_seconds: float = 3600.0,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Retention cleanup for workspaces and unreferenced artifact files.

    Safety rules:
    - Workspaces referenced by running attempts or by any non-terminal card
      (Pending/In Progress/Pending Review/Needs Improvement/Blocked/Backlog)
      are never deleted, regardless of age (Needs Improvement resume needs them).
    - Workspaces of terminal cards (Done/Cancelled/Promoted) are deleted only
      after ``workspace_keep_days``.
    - Directories under workspace_root that are not referenced by any attempt
      are deleted only after ``orphan_grace_seconds`` (guards freshly created dirs).
    - Files under storage_dir/artifacts that have no artifacts DB row are
      deleted after ``orphan_grace_seconds``; DB rows/evidence are preserved.
    """
    now = db.now()
    keep_days = max(0.0, float(workspace_keep_days))
    cutoff = now - keep_days * 86400.0
    grace = max(0.0, float(orphan_grace_seconds))
    grace_cutoff = now - grace

    removed_workspaces: list[str] = []
    removed_files: list[str] = []
    bytes_freed = 0

    active_refs: set[str] = set()
    all_refs: set[str] = set()
    for r in conn.execute(
        """SELECT DISTINCT a.workspace_ref, a.status AS attempt_status, c.status AS card_status
           FROM attempts a JOIN cards c ON c.id=a.card_id WHERE a.workspace_ref IS NOT NULL"""
    ).fetchall():
        ref = os.path.realpath(str(r["workspace_ref"]))
        all_refs.add(ref)
        if r["attempt_status"] == "running" or r["card_status"] not in ("Done", "Cancelled", "Promoted"):
            active_refs.add(ref)

    if workspace_root and os.path.isdir(workspace_root):
        base = os.path.realpath(workspace_root)
        # collect leaf workspace directories (card-*-attempt-*), deepest first
        candidates: list[str] = []
        for root, dirs, _files in os.walk(base):
            # never descend into a workspace once identified
            keep_dirs: list[str] = []
            for d in dirs:
                full = os.path.realpath(os.path.join(root, d))
                if os.path.commonpath([base, full]) != base:
                    continue
                if d.startswith("card-") and "-attempt-" in d:
                    candidates.append(full)
                else:
                    keep_dirs.append(d)
            dirs[:] = keep_dirs
        for full in sorted(candidates, key=lambda p: p.count(os.sep), reverse=True):
            if full in active_refs:
                continue
            try:
                mtime = os.path.getmtime(full)
            except OSError:
                continue
            is_orphan = full not in all_refs
            if is_orphan:
                if mtime >= grace_cutoff:
                    continue
            elif mtime >= cutoff:
                continue
            size = _path_size(full)
            if not dry_run:
                shutil.rmtree(full, ignore_errors=True)
            removed_workspaces.append(os.path.relpath(full, base).replace(os.sep, "/"))
            bytes_freed += size
        # prune now-empty worker dirs under workspace_root
        if not dry_run and os.path.isdir(base):
            for root, dirs, files in os.walk(base, topdown=False):
                if os.path.realpath(root) == base:
                    continue
                try:
                    if not os.listdir(root):
                        os.rmdir(root)
                except OSError:
                    pass

    artifacts_dir = os.path.join(storage_dir, "artifacts")
    if os.path.isdir(artifacts_dir):
        base_storage = os.path.realpath(storage_dir)
        known = {
            str(r["storage_path"]).replace("\\", "/")
            for r in conn.execute("SELECT storage_path FROM artifacts").fetchall()
        }
        for root, dirs, files in os.walk(artifacts_dir):
            for name in files:
                full = os.path.realpath(os.path.join(root, name))
                if os.path.commonpath([base_storage, full]) != base_storage:
                    continue
                rel = os.path.relpath(full, base_storage).replace(os.sep, "/")
                if rel in known:
                    continue
                try:
                    st = os.stat(full)
                except OSError:
                    continue
                if st.st_mtime >= grace_cutoff:
                    continue
                if not dry_run:
                    try:
                        os.remove(full)
                    except OSError:
                        continue
                removed_files.append(rel)
                bytes_freed += int(st.st_size)
        if not dry_run:
            for root, dirs, files in os.walk(artifacts_dir, topdown=False):
                if os.path.realpath(root) == os.path.realpath(artifacts_dir):
                    continue
                try:
                    if not os.listdir(root):
                        os.rmdir(root)
                except OSError:
                    pass

    result = {
        "dry_run": bool(dry_run),
        "removed_workspaces": removed_workspaces,
        "removed_orphan_files": removed_files,
        "bytes_freed": int(bytes_freed),
        "active_workspaces_kept": len(active_refs),
        "workspace_keep_days": keep_days,
        "orphan_grace_seconds": grace,
        "generated_at": now,
    }
    if not dry_run and (removed_workspaces or removed_files):
        _log_event(
            conn,
            actor_id=None,
            type_="storage_cleanup",
            payload={
                "removed_workspaces": len(removed_workspaces),
                "removed_orphan_files": len(removed_files),
                "bytes_freed": int(bytes_freed),
            },
        )
    return result
