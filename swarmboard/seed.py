"""Seed task-queue importer.

The seed file is JSON: a board definition + a topologically ordered list of tasks.
Each task becomes one card on the board; dependencies are `needs` links. Verification is a
state-machine action on the card (Review -> verify by a different actor -> Done), not duplicated
child cards.
"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

from . import db, service

KEY_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,63}$")


def load_seed(path: str) -> dict[str, Any]:
    with open(path, "r", encoding="utf-8") as fh:
        seed = json.load(fh)
    if not isinstance(seed, dict):
        raise ValueError("seed file must contain a JSON object")
    board = seed.get("board")
    if not isinstance(board, dict) or not board.get("name"):
        raise ValueError("seed.board with at least a name is required")
    tasks = seed.get("tasks")
    if not isinstance(tasks, list) or not tasks:
        raise ValueError("seed.tasks must be a non-empty list")
    seen: set[str] = set()
    for i, task in enumerate(tasks):
        if not isinstance(task, dict):
            raise ValueError(f"task #{i} must be an object")
        key = task.get("key")
        if not isinstance(key, str) or not KEY_RE.match(key):
            raise ValueError(f"task #{i} has invalid key: {key!r}")
        if key in seen:
            raise ValueError(f"duplicate task key: {key}")
        if not task.get("title"):
            raise ValueError(f"task {key} is missing a title")
        needs = task.get("needs") or []
        if not isinstance(needs, list):
            raise ValueError(f"task {key}.needs must be a list")
        for dep in needs:
            if dep == key:
                raise ValueError(f"task {key} cannot need itself")
            if dep not in seen:
                raise ValueError(f"task {key} needs '{dep}', which must appear earlier in the seed list")
        if task.get("status") is not None and task["status"] not in db.STATUSES:
            raise ValueError(f"task {key} has invalid status {task['status']!r}; expected one of {db.STATUSES}")
        seen.add(key)
    return seed


def _task_description(task: dict[str, Any]) -> str:
    desc = (task.get("description") or "").strip()
    criteria = task.get("acceptance_criteria") or []
    if criteria:
        desc += "\n\n## Acceptance criteria\n" + "\n".join(f"- {c}" for c in criteria)
    verification = (task.get("verification") or "").strip()
    if verification:
        desc += "\n\n## Verification notes (for the independent reviewer)\n" + verification
    return desc


def _find_card_by_label(conn: sqlite3.Connection, board_id: int, label: str) -> sqlite3.Row | None:
    pattern = f'%"{label}"%'
    return conn.execute(
        "SELECT * FROM cards WHERE board_id=? AND labels LIKE ? ORDER BY id LIMIT 1", (board_id, pattern)
    ).fetchone()


def import_seed(conn: sqlite3.Connection, actor: sqlite3.Row, seed: dict[str, Any]) -> dict[str, Any]:
    board_def = seed["board"]
    board_name = str(board_def["name"]).strip()
    board_slug = str(board_def.get("slug") or service._slugify(board_name))
    board_row = conn.execute("SELECT * FROM boards WHERE slug=?", (board_slug,)).fetchone()
    if board_row is None:
        board = service.create_board(
            conn,
            actor,
            name=board_name,
            slug=board_slug,
            description=board_def.get("description", ""),
            columns=board_def.get("columns"),
        )
        board_id = int(board["id"])
    else:
        board_id = int(board_row["id"])

    key_to_card: dict[str, sqlite3.Row] = {}
    created_main = 0
    skipped_main = 0

    for task in seed["tasks"]:
        key = task["key"]
        main_label = f"seed:{key}"
        existing = _find_card_by_label(conn, board_id, main_label)
        if existing is not None:
            card_row = existing
            skipped_main += 1
        else:
            needs = task.get("needs") or []
            deps_done = all(key_to_card[d]["status"] == "Done" for d in needs)
            explicit_status = task.get("status")
            status = explicit_status if explicit_status else ("Ready" if deps_done else "Backlog")
            labels = list(task.get("labels") or [])
            if main_label not in labels:
                labels.append(main_label)
            card = service.create_card(
                conn,
                actor,
                board_id,
                title=task["title"],
                description=_task_description(task),
                status=status,
                priority=int(task.get("priority", 0)),
                labels=labels,
                result_summary=task.get("result_summary"),
            )
            card_row = conn.execute("SELECT * FROM cards WHERE id=?", (int(card["id"]),)).fetchone()
            created_main += 1
        key_to_card[key] = card_row
        for dep in task.get("needs") or []:
            dep_row = key_to_card[dep]
            service.add_link(conn, actor, int(card_row["id"]), int(dep_row["id"]), "needs")

    return {
        "board_id": board_id,
        "board_slug": board_slug,
        "tasks": len(seed["tasks"]),
        "created_main": created_main,
        "skipped_main": skipped_main,
    }
