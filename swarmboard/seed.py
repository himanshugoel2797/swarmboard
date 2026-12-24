"""Seed task-queue importer.

The seed file is JSON: a board definition + a topologically ordered list of
tasks. Each task becomes a card on the board plus a nested verification child
card (linked with `needs` + `review_of`) so independent review is part of the
queue from day one.
"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

from . import service
from .service import ApiError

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
        seen.add(key)
    return seed


def _task_description(task: dict[str, Any]) -> str:
    desc = (task.get("description") or "").strip()
    criteria = task.get("acceptance_criteria") or []
    if criteria:
        desc += "\n\n## Acceptance criteria\n" + "\n".join(f"- {c}" for c in criteria)
    return desc


def _verification_description(task: dict[str, Any], main_id: int) -> str:
    criteria = task.get("acceptance_criteria") or []
    lines = [
        f"## Verification task for card #{main_id}: {task['title']}",
        "",
        "Independently verify the implementation against its acceptance criteria. Do not trust the",
        "implementation summary; inspect the repository/artifacts and run the checks yourself.",
        "",
        "### Specific checks",
        (task.get("verification") or "Run the relevant tests/commands and inspect the deliverables.").strip(),
        "",
        "### Acceptance criteria to check",
    ]
    if criteria:
        lines.extend(f"- {c}" for c in criteria)
    else:
        lines.append("- Confirm the deliverables and definition of done on the parent card.")
    lines.extend(
        [
            "",
            "### Procedure",
            "1. Claim this card, start an attempt, and do the verification work.",
            "2. Comment on this card with the commands/artifacts checked and concrete evidence.",
            "3. Start your comment with `VERIFIED` or `DISPUTED`, then explain (with evidence) why.",
            "4. Finish the attempt with `outcome: done` for VERIFIED, or `outcome: blocked` for DISPUTED",
            "   (and open/attach follow-up notes for what must be fixed).",
            "5. You must not verify a card you implemented yourself.",
        ]
    )
    return "\n".join(lines)


def _find_card_by_label(conn: sqlite3.Connection, board_id: int, label: str) -> sqlite3.Row | None:
    pattern = f'%"{label}"%'
    return conn.execute(
        "SELECT * FROM cards WHERE board_id=? AND labels LIKE ? ORDER BY id LIMIT 1", (board_id, pattern)
    ).fetchone()


def _find_review_child(conn: sqlite3.Connection, board_id: int, parent_id: int, label: str) -> sqlite3.Row | None:
    found = _find_card_by_label(conn, board_id, label)
    if found is not None:
        return found
    return conn.execute(
        "SELECT * FROM cards WHERE board_id=? AND parent_card_id=? AND title LIKE 'Verify:%' ORDER BY id LIMIT 1",
        (board_id, parent_id),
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
    created_verify = 0
    skipped_verify = 0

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
            if explicit_status:
                status = explicit_status
            else:
                status = "Ready" if deps_done else "Backlog"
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
                outcome=task.get("outcome"),
                result_summary=task.get("result_summary"),
            )
            card_row = conn.execute("SELECT * FROM cards WHERE id=?", (int(card["id"]),)).fetchone()
            created_main += 1
        key_to_card[key] = card_row

        # dependency links
        for dep in task.get("needs") or []:
            dep_row = key_to_card[dep]
            service.add_link(conn, actor, int(card_row["id"]), int(dep_row["id"]), "needs")

        # nested verification child
        verify_label = f"seed:{key}:verify"
        verify_title = f"Verify: {task['title']}"
        verify_existing = _find_review_child(conn, board_id, int(card_row["id"]), verify_label)
        if verify_existing is not None:
            verify_row = verify_existing
            skipped_verify += 1
        else:
            v_labels = ["verification", verify_label]
            v_status = "Ready" if card_row["status"] == "Done" else "Backlog"
            verify_card = service.create_card(
                conn,
                actor,
                board_id,
                title=verify_title,
                description=_verification_description(task, int(card_row["id"])),
                status=v_status,
                priority=int(task.get("priority", 0)),
                labels=v_labels,
                parent_card_id=int(card_row["id"]),
            )
            verify_row = conn.execute("SELECT * FROM cards WHERE id=?", (int(verify_card["id"]),)).fetchone()
            created_verify += 1
        service.add_link(conn, actor, int(verify_row["id"]), int(card_row["id"]), "needs")
        service.add_link(conn, actor, int(verify_row["id"]), int(card_row["id"]), "review_of")

    return {
        "board_id": board_id,
        "board_slug": board_slug,
        "tasks": len(seed["tasks"]),
        "created_main": created_main,
        "skipped_main": skipped_main,
        "created_verify": created_verify,
        "skipped_verify": skipped_verify,
    }
