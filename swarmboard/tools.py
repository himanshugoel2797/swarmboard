"""Built-in agent tools: board/graph, workspace filesystem, sandboxed shell, optional browser.

Tools are exposed as OpenAI function-calling schemas and dispatched in-process for the built-in
agent loop. Board mutations are limited to comments/ideas/Backlog child cards/links (lifecycle
claim/finish and verification are controlled by the runtime; agents can never verify/admin).
"""

from __future__ import annotations

import json
import os
import sqlite3
from typing import Any

from . import sandbox, service


class ToolError(Exception):
    def __init__(self, message: str, code: str = "tool_error"):
        super().__init__(message)
        self.code = code
        self.message = message


def _schema(name: str, description: str, properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required or []},
        },
    }


class BoardTools:
    def __init__(self, conn: sqlite3.Connection, actor: sqlite3.Row, source_card_id: int | None = None):
        self.conn = conn
        self.actor = actor
        self.source_card_id = int(source_card_id) if source_card_id is not None else None

    def _link_planned_by(self, card_id: int) -> None:
        if self.source_card_id is not None:
            try:
                service._edge_add(self.conn, "card", int(card_id), "card", int(self.source_card_id), "planned_by", self.actor["id"])
            except Exception:
                pass

    def list_projects(self) -> list[dict[str, Any]]:
        return service.list_projects(self.conn)

    def list_boards(self, project_id: int | None = None) -> list[dict[str, Any]]:
        return service.list_boards(self.conn, project_id=project_id)

    def list_cards(self, *, board_id: int | None = None, status: str | None = None, ready_only: bool = False, limit: int = 100) -> list[dict[str, Any]]:
        return service.list_cards(self.conn, board_id=board_id, status=status, ready_only=ready_only, limit=min(500, max(1, int(limit or 100))))

    def get_card(self, card_id: int) -> dict[str, Any]:
        return service.get_card_detail(self.conn, int(card_id))

    def comment(self, card_id: int, body: str) -> dict[str, Any]:
        return service.add_comment(self.conn, self.actor, int(card_id), body)

    def link_cards(self, card_id: int, to_card_id: int, kind: str) -> dict[str, Any]:
        return service.add_link(self.conn, self.actor, int(card_id), int(to_card_id), kind)

    def create_idea(self, title: str, description: str = "", *, scope: str = "task", project_id: int | None = None, board_id: int | None = None, parent_card_id: int | None = None, labels: list[str] | None = None, priority: int = 0) -> dict[str, Any]:
        return service.create_idea(self.conn, self.actor, title, description, scope=scope, project_id=project_id, board_id=board_id, parent_card_id=parent_card_id, labels=labels, priority=priority)

    def _resolve_board(self, board_id: int | None = None, project_id: int | None = None) -> int:
        if board_id is not None:
            service._get_board_row(self.conn, int(board_id))
            return int(board_id)
        if project_id is not None:
            boards = service.list_boards(self.conn, int(project_id))
            if not boards:
                raise service.ApiError(409, "no_board", "project has no board")
            return int(boards[0]["id"])
        raise service.ApiError(400, "missing_board", "board_id or project_id is required")

    def _find_duplicate(self, board_id: int, kind: str, title: str) -> dict[str, Any] | None:
        board = service._get_board_row(self.conn, int(board_id))
        norm = " ".join((title or "").strip().lower().split())
        if not norm:
            return None
        rows = self.conn.execute(
            """SELECT c.id FROM cards c JOIN boards b ON b.id=c.board_id
               WHERE b.project_id=? AND c.kind=? AND c.status NOT IN ('Cancelled') ORDER BY c.id""",
            (int(board["project_id"]), kind),
        ).fetchall()
        for r in rows:
            row = service._get_card_row(self.conn, int(r["id"]))
            if " ".join((row["title"] or "").strip().lower().split()) == norm:
                out = service._card_public(self.conn, row)
                out["existing"] = True
                out["note"] = f"existing {kind} with the same title returned instead of creating a duplicate"
                return out
        return None

    def create_epic(self, title: str, description: str = "", *, board_id: int | None = None, project_id: int | None = None, priority: int = 0, labels: list[str] | None = None) -> dict[str, Any]:
        bid = self._resolve_board(board_id, project_id)
        dup = self._find_duplicate(bid, "epic", title)
        if dup is not None:
            return dup
        card = service.create_card(self.conn, self.actor, bid, title, kind="epic", description=description, priority=priority, labels=labels, status="Backlog")
        self._link_planned_by(int(card["id"]))
        return card

    def create_task(
        self,
        title: str,
        description: str = "",
        *,
        board_id: int | None = None,
        project_id: int | None = None,
        acceptance_criteria: str = "",
        verification_instructions: str = "",
        parent_card_id: int | None = None,
        status: str = "Pending",
        priority: int = 0,
        labels: list[str] | None = None,
        depends_on: list[int] | None = None,
    ) -> dict[str, Any]:
        bid = self._resolve_board(board_id, project_id)
        dup = self._find_duplicate(bid, "task", title)
        if dup is not None:
            return dup
        if status == "Pending":
            try:
                board_row = service._get_board_row(self.conn, bid)
                project_row = service._get_project_row(self.conn, int(board_row["project_id"]))
                if bool(project_row["plan_requires_approval"]):
                    status = "Backlog"  # supervised policy: planner proposes Backlog tasks for human approval
            except Exception:
                pass
        card = service.create_card(
            self.conn,
            self.actor,
            bid,
            title,
            kind="task",
            parent_card_id=parent_card_id,
            description=description,
            acceptance_criteria=acceptance_criteria,
            verification_instructions=verification_instructions,
            status=status,
            priority=priority,
            labels=labels,
        )
        for dep in depends_on or []:
            service.add_link(self.conn, self.actor, int(card["id"]), int(dep), "needs")
        self._link_planned_by(int(card["id"]))
        return card

    def create_child_card(
        self,
        parent_card_id: int,
        title: str,
        description: str = "",
        acceptance_criteria: str = "",
        verification_instructions: str = "",
        priority: int = 0,
    ) -> dict[str, Any]:
        parent = service.get_card_detail(self.conn, int(parent_card_id))
        board_id = int(parent["board_id"])
        return service.create_card(
            self.conn,
            self.actor,
            board_id,
            title,
            kind="task",
            description=description,
            acceptance_criteria=acceptance_criteria,
            verification_instructions=verification_instructions,
            status="Backlog",
            priority=int(priority or 0),
            parent_card_id=int(parent_card_id),
        )

    def search(self, query: str, kind: str | None = None, limit: int = 20) -> dict[str, Any]:
        return service.search_query(self.conn, query, kind=kind, limit=min(100, max(1, int(limit or 20))))

    def graph_neighborhood(self, card_id: int, depth: int = 2, limit: int = 100) -> dict[str, Any]:
        return service.graph_neighborhood(self.conn, "card", int(card_id), depth=min(3, max(0, int(depth))), limit=min(500, max(1, int(limit))))



DEFAULT_PROTECTED_PATHS = (".github/workflows/", ".forgejo/workflows/")


def normalize_protected_paths(paths: Any) -> list[str]:
    out: list[str] = []
    for raw in paths or []:
        p = str(raw or "").strip().replace("\\", "/")
        while p.startswith("./"):
            p = p[2:]
        p = p.lstrip("/")
        if not p or p in (".", ".."):
            continue
        if p.endswith("/"):
            out.append(p)
        else:
            out.append(p)
    # de-dupe preserving order
    seen: set[str] = set()
    uniq: list[str] = []
    for p in out:
        if p not in seen:
            seen.add(p)
            uniq.append(p)
    return uniq


def is_protected(rel_path: str, patterns: list[str]) -> bool:
    rel = str(rel_path or "").replace("\\", "/").lstrip("/")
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


def _rel_in_workspace(workspace: str, path: str) -> str:
    ws = os.path.realpath(workspace)
    full = os.path.realpath(os.path.join(ws, path)) if not os.path.isabs(path) else os.path.realpath(path)
    if os.path.commonpath([ws, full]) != ws:
        raise ToolError("path escapes workspace", "invalid_path")
    return os.path.relpath(full, ws).replace(os.sep, "/")


def _protected_snapshot(workspace: str, patterns: list[str]) -> dict[str, tuple[bytes, int]]:
    snap: dict[str, tuple[bytes, int]] = {}
    if not patterns:
        return snap
    ws = os.path.realpath(workspace)
    for root, dirs, files in os.walk(ws):
        dirs[:] = [d for d in dirs if d != ".git"]
        for name in files:
            full = os.path.join(root, name)
            rel = os.path.relpath(full, ws).replace(os.sep, "/")
            if is_protected(rel, patterns):
                try:
                    with open(full, "rb") as fh:
                        data = fh.read()
                    snap[rel] = (data, os.stat(full).st_mode & 0o777)
                except OSError:
                    pass
    return snap


def _restore_protected(workspace: str, before: dict[str, tuple[bytes, int]], after: dict[str, tuple[bytes, int]]) -> list[str]:
    ws = os.path.realpath(workspace)
    touched: list[str] = []
    for rel in sorted(set(after) - set(before)):
        try:
            os.remove(os.path.join(ws, rel))
            touched.append(rel)
        except OSError:
            pass
    for rel in sorted(set(before) - set(after)):
        data, mode = before[rel]
        full = os.path.join(ws, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as fh:
            fh.write(data)
        try:
            os.chmod(full, mode)
        except OSError:
            pass
        touched.append(rel)
    for rel in sorted(set(before) & set(after)):
        if before[rel][0] != after[rel][0] or before[rel][1] != after[rel][1]:
            data, mode = before[rel]
            full = os.path.join(ws, rel)
            if before[rel][0] != after[rel][0]:
                with open(full, "wb") as fh:
                    fh.write(data)
            try:
                os.chmod(full, mode)
            except OSError:
                pass
            touched.append(rel)
    return touched


class ToolRegistry:
    """Per-attempt tool registry with OpenAI tool schemas and safe dispatch."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        actor: sqlite3.Row,
        workspace: str,
        *,
        role: str = "builder",
        sandbox_config: sandbox.SandboxConfig | None = None,
        browser_allowlist: list[str] | None = None,
        protected_paths: list[str] | None = None,
        source_card_id: int | None = None,
        allowed_tools: list[str] | None = None,
        max_output_chars: int = 64 * 1024,
    ):
        self.conn = conn
        self.actor = actor
        self.role = role
        self.workspace = os.path.realpath(workspace)
        self.sb_cfg = sandbox_config or sandbox.SandboxConfig()
        self.board = BoardTools(conn, actor, source_card_id=source_card_id)
        self.fs = sandbox.WorkspaceTools(self.workspace, max_file_bytes=self.sb_cfg.max_file_bytes)
        self.browser_allowlist = [str(x).rstrip("/") for x in (browser_allowlist or []) if str(x).strip()]
        self.max_output_chars = max(1024, int(max_output_chars))
        self.protected_paths = normalize_protected_paths(list(DEFAULT_PROTECTED_PATHS) + list(protected_paths or []))
        # Optional project-level tool allowlist (project.default_tools). Empty = all role tools.
        # Submission tools required to finish the attempt are always preserved so a narrow
        # allowlist can never wedge a worker.
        self.allowed_tools = sorted({str(x).strip() for x in (allowed_tools or []) if str(x).strip()})
        self.calls: list[dict[str, Any]] = []

    def _required_tool_names(self) -> set[str]:
        required: set[str] = set()
        if self.role in ("builder", "reviewer", "both"):
            required.add("finish_task")
        if self.role in ("reviewer", "both"):
            required.add("submit_review")
        return required

    def _tool_enabled(self, name: str) -> bool:
        if not self.allowed_tools:
            return True
        return name in self.allowed_tools or name in self._required_tool_names()

    def schemas(self) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = [
            _schema("board_get_card", "Get a card/task with comments, links, children, attempts, artifacts, verification.", {"card_id": {"type": "integer"}}, ["card_id"]),
            _schema("board_list_cards", "List cards on the board (optional status/ready filter).", {"board_id": {"type": "integer"}, "status": {"type": "string"}, "ready_only": {"type": "boolean"}, "limit": {"type": "integer"}}),
            _schema("board_comment", "Add a comment to a card (for discussion/notes).", {"card_id": {"type": "integer"}, "body": {"type": "string"}}, ["card_id", "body"]),
            _schema("board_link_cards", "Add a link edge between cards (needs/blocks/related/derived_from).", {"card_id": {"type": "integer"}, "to_card_id": {"type": "integer"}, "kind": {"type": "string"}}, ["card_id", "to_card_id", "kind"]),
            _schema("board_create_idea", "Capture an idea seed (scope='project' for a new/existing project idea, or scope='task' for a task idea in a project; optional board_id/parent_card_id). Ideas feed project/task promotion.", {"title": {"type": "string"}, "description": {"type": "string"}, "scope": {"type": "string", "enum": ["project", "task"]}, "project_id": {"type": "integer"}, "board_id": {"type": "integer"}, "parent_card_id": {"type": "integer"}, "priority": {"type": "integer"}}, ["title"]),
            _schema("board_create_child_card", "Create a Backlog child task under a parent card (requires acceptance criteria/verification for future Ready promotion).", {"parent_card_id": {"type": "integer"}, "title": {"type": "string"}, "description": {"type": "string"}, "acceptance_criteria": {"type": "string"}, "verification_instructions": {"type": "string"}, "priority": {"type": "integer"}}, ["parent_card_id", "title"]),
            _schema("board_search", "Search the board (cards/comments/attempts/artifacts).", {"query": {"type": "string"}, "kind": {"type": "string"}, "limit": {"type": "integer"}}, ["query"]),
            _schema("board_graph_neighborhood", "Read the interaction graph neighborhood around a card.", {"card_id": {"type": "integer"}, "depth": {"type": "integer"}, "limit": {"type": "integer"}}, ["card_id"]),
            _schema("list_files", "List files in the attempt workspace (relative path).", {"path": {"type": "string"}}),
            _schema("read_file", "Read a UTF-8 file from the attempt workspace.", {"path": {"type": "string"}}, ["path"]),
            _schema("write_file", "Write/create a UTF-8 file in the attempt workspace.", {"path": {"type": "string"}, "content": {"type": "string"}}, ["path", "content"]),
            _schema("edit_file", "Replace old string with new string in a workspace file.", {"path": {"type": "string"}, "old": {"type": "string"}, "new": {"type": "string"}, "count": {"type": "integer"}}, ["path", "old", "new"]),
            _schema("search_files", "Regex search files in the attempt workspace.", {"pattern": {"type": "string"}, "path": {"type": "string"}, "max_results": {"type": "integer"}}, ["pattern"]),
            _schema("run_shell", "Run a shell command in the sandboxed attempt workspace (tests/lint/git/build).", {"command": {"type": "string"}, "timeout": {"type": "number"}}, ["command"]),
        ]
        is_planner = self.role == "planner" or (self.actor is not None and "role" in self.actor.keys() and self.actor["role"] == "planner")
        if is_planner:
            tools.append(_schema("board_list_projects", "List projects (id, name, description, repo, test command, protected paths, plan status).", {}))
            tools.append(_schema("board_list_boards", "List boards for a project.", {"project_id": {"type": "integer"}}, ["project_id"]))
            tools.append(_schema("board_create_epic", "Create an epic container (non-claimable, rolls up children) on the project board for planning.", {"project_id": {"type": "integer"}, "board_id": {"type": "integer"}, "title": {"type": "string"}, "description": {"type": "string"}, "priority": {"type": "integer"}, "labels": {"type": "array", "items": {"type": "string"}}}, ["title"]))
            tools.append(_schema("board_create_task", "Create a planned leaf task (Pending by default, or Backlog) with required acceptance criteria and verification instructions; optional epic parent and dependencies.", {"project_id": {"type": "integer"}, "board_id": {"type": "integer"}, "title": {"type": "string"}, "description": {"type": "string"}, "acceptance_criteria": {"type": "string"}, "verification_instructions": {"type": "string"}, "parent_card_id": {"type": "integer"}, "status": {"type": "string", "enum": ["Pending", "Backlog"]}, "priority": {"type": "integer"}, "labels": {"type": "array", "items": {"type": "string"}}, "depends_on": {"type": "array", "items": {"type": "integer"}}}, ["title", "acceptance_criteria", "verification_instructions"]))
        if self.browser_allowlist:
            from . import browser as browser_mod
            tools.append(browser_mod.tool_schema())
            tools.append(_schema("browser_open", "Open a URL in headless browser, capture DOM/title/console errors and a screenshot artifact.", {"url": {"type": "string"}, "width": {"type": "integer"}, "height": {"type": "integer"}}, ["url"]))
        if self.role in ("builder", "reviewer", "both"):
            tools.append(_schema("finish_task", "Finish the current work attempt with a concise summary of what changed and tests run.", {"summary": {"type": "string"}}, ["summary"]))
        if self.role in ("reviewer", "both"):
            tools.append(
                _schema(
                    "submit_review",
                    "Submit the independent review decision with concrete evidence (tests run, artifacts/diff inspected).",
                    {"decision": {"type": "string", "enum": ["verified", "needs_improvement"]}, "evidence": {"type": "string"}, "summary": {"type": "string"}},
                    ["decision", "evidence"],
                )
            )
        if self.allowed_tools:
            tools = [t for t in tools if self._tool_enabled(str((t.get("function") or {}).get("name") or ""))]
        return tools

    def _clip(self, text: str) -> str:
        if len(text) <= self.max_output_chars:
            return text
        return text[: self.max_output_chars - 3] + "..."

    def execute(self, name: str, arguments: dict[str, Any]) -> tuple[bool, str]:
        arguments = arguments if isinstance(arguments, dict) else {}
        try:
            if not self._tool_enabled(str(name)):
                raise ToolError("tool_not_enabled", f"tool '{name}' is not enabled for this project (allowed: {', '.join(self.allowed_tools)})")
            handler = getattr(self, f"_tool_{name}", None)
            if handler is None:
                return False, f"unknown tool '{name}'"
            result = handler(arguments)
            if isinstance(result, str):
                out = result
            else:
                out = json.dumps(result, ensure_ascii=False, default=str)
            out = self._clip(out)
            self.calls.append({"tool": name, "arguments": arguments, "ok": True})
            return True, out
        except Exception as exc:  # noqa: BLE001 - tool errors go back to the model
            if isinstance(exc, ToolError):
                msg = f"{exc.code}: {exc.message}"
            else:
                msg = f"{type(exc).__name__}: {exc}"
            self.calls.append({"tool": name, "arguments": arguments, "ok": False, "error": msg})
            return False, self._clip(msg)

    # -- tool implementations --------------------------------------------
    def _tool_board_get_card(self, a: dict[str, Any]) -> Any:
        return self.board.get_card(int(a["card_id"]))

    def _tool_board_list_cards(self, a: dict[str, Any]) -> Any:
        return self.board.list_cards(
            board_id=a.get("board_id"), status=a.get("status"), ready_only=bool(a.get("ready_only", False)), limit=int(a.get("limit", 100) or 100)
        )

    def _tool_board_comment(self, a: dict[str, Any]) -> Any:
        return self.board.comment(int(a["card_id"]), str(a["body"]))

    def _tool_board_link_cards(self, a: dict[str, Any]) -> Any:
        return self.board.link_cards(int(a["card_id"]), int(a["to_card_id"]), str(a["kind"]))

    def _tool_board_create_idea(self, a: dict[str, Any]) -> Any:
        return self.board.create_idea(
            str(a["title"]),
            str(a.get("description") or ""),
            scope=str(a.get("scope") or ("project" if a.get("project_id") is None and a.get("board_id") is None else "task")),
            project_id=a.get("project_id"),
            board_id=a.get("board_id"),
            parent_card_id=a.get("parent_card_id"),
            labels=a.get("labels"),
            priority=int(a.get("priority") or 0),
        )

    def _tool_board_propose_idea(self, a: dict[str, Any]) -> Any:
        board = service._get_board_row(self.conn, int(a["board_id"]))
        return self.board.create_idea(str(a["title"]), str(a.get("description") or ""), scope="task", project_id=int(board["project_id"]), board_id=int(a["board_id"]), parent_card_id=a.get("parent_card_id"))

    def _tool_board_list_projects(self, a: dict[str, Any]) -> Any:
        return self.board.list_projects()

    def _tool_board_list_boards(self, a: dict[str, Any]) -> Any:
        return self.board.list_boards(project_id=int(a["project_id"]))

    def _tool_board_create_epic(self, a: dict[str, Any]) -> Any:
        return self.board.create_epic(str(a["title"]), str(a.get("description") or ""), board_id=a.get("board_id"), project_id=a.get("project_id"), priority=int(a.get("priority") or 0), labels=a.get("labels"))

    def _tool_board_create_task(self, a: dict[str, Any]) -> Any:
        return self.board.create_task(
            str(a["title"]),
            str(a.get("description") or ""),
            board_id=a.get("board_id"),
            project_id=a.get("project_id"),
            acceptance_criteria=str(a.get("acceptance_criteria") or ""),
            verification_instructions=str(a.get("verification_instructions") or ""),
            parent_card_id=a.get("parent_card_id"),
            status=str(a.get("status") or "Pending"),
            priority=int(a.get("priority") or 0),
            labels=a.get("labels"),
            depends_on=a.get("depends_on"),
        )

    def _tool_board_create_child_card(self, a: dict[str, Any]) -> Any:
        return self.board.create_child_card(
            int(a["parent_card_id"]),
            str(a["title"]),
            str(a.get("description") or ""),
            str(a.get("acceptance_criteria") or ""),
            str(a.get("verification_instructions") or ""),
            int(a.get("priority", 0) or 0),
        )

    def _tool_board_search(self, a: dict[str, Any]) -> Any:
        return self.board.search(str(a["query"]), kind=a.get("kind"), limit=int(a.get("limit", 20) or 20))

    def _tool_board_graph_neighborhood(self, a: dict[str, Any]) -> Any:
        return self.board.graph_neighborhood(int(a["card_id"]), depth=int(a.get("depth", 2) or 2), limit=int(a.get("limit", 100) or 100))

    def _tool_list_files(self, a: dict[str, Any]) -> Any:
        return self.fs.list_files(str(a.get("path") or "."))

    def _tool_read_file(self, a: dict[str, Any]) -> str:
        return self.fs.read_file(str(a["path"]))

    def _check_protected_write(self, path: str) -> None:
        rel = _rel_in_workspace(self.workspace, path)
        if is_protected(rel, self.protected_paths):
            raise ToolError(f"path is protected (maintainer/human approval required): {rel}", "protected_path")

    def _tool_write_file(self, a: dict[str, Any]) -> Any:
        self._check_protected_write(str(a["path"]))
        return self.fs.write_file(str(a["path"]), str(a["content"]))

    def _tool_edit_file(self, a: dict[str, Any]) -> Any:
        self._check_protected_write(str(a["path"]))
        return self.fs.edit_file(str(a["path"]), str(a["old"]), str(a["new"]), count=int(a.get("count", 1) if a.get("count") is not None else 1))

    def _tool_search_files(self, a: dict[str, Any]) -> Any:
        return self.fs.search_files(str(a["pattern"]), str(a.get("path") or "."), max_results=a.get("max_results"))

    def _tool_run_shell(self, a: dict[str, Any]) -> Any:
        timeout = a.get("timeout")
        before = _protected_snapshot(self.workspace, self.protected_paths) if self.protected_paths else {}
        result = sandbox.run_shell(str(a["command"]), self.workspace, timeout=float(timeout) if timeout is not None else None, config=self.sb_cfg)
        if self.protected_paths:
            after = _protected_snapshot(self.workspace, self.protected_paths)
            if set(after) != set(before) or any(after[k][0] != before[k][0] or after[k][1] != before[k][1] for k in set(before) & set(after)):
                restored = _restore_protected(self.workspace, before, after)
                raise ToolError(f"shell command modified protected paths (reverted): {', '.join(restored[:10])}", "protected_path_violation")
        return result

    def _browser_session(self) -> Any:
        from . import browser as browser_mod
        sess = getattr(self, "_browser_sess", None)
        if sess is None:
            sess = browser_mod.BrowserSession(self.workspace, self.browser_allowlist)
            self._browser_sess = sess
        return sess

    def _tool_browser(self, a: dict[str, Any]) -> Any:
        action = str(a.get("action") or "")
        args = {k: v for k, v in a.items() if k != "action"}
        if action in ("open", "click", "fill", "press", "select", "wait_for"):
            # enforce allowlist on any navigation-producing action too
            if action == "open":
                from . import browser as browser_mod
                browser_mod.check_egress(str(args.get("url") or ""), self.browser_allowlist)
        return self._browser_session().run(action, args)

    def _tool_browser_open(self, a: dict[str, Any]) -> Any:
        url = str(a.get("url") or "").strip()
        if not url:
            raise ToolError("url is required", "invalid_url")
        if not any(url == prefix or url.startswith(prefix + "/") for prefix in self.browser_allowlist):
            raise ToolError(f"url not in browser egress allowlist: {url}", "egress_blocked")
        try:
            from playwright.sync_api import sync_playwright  # type: ignore
        except Exception as exc:  # noqa: BLE001
            raise ToolError(f"browser tool unavailable (Playwright not installed): {exc}", "browser_unavailable")
        width = int(a.get("width") or 1280)
        height = int(a.get("height") or 800)
        artifacts_dir = os.path.join(self.workspace, "artifacts")
        os.makedirs(artifacts_dir, exist_ok=True)
        shot = os.path.join(artifacts_dir, "browser-screenshot.png")
        console_errors: list[str] = []
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": width, "height": height})
                page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
                page.goto(url, wait_until="networkidle", timeout=30000)
                title = page.title()
                text = page.inner_text("body")[:4000]
                page.screenshot(path=shot, full_page=True)
            finally:
                browser.close()
        return {"url": url, "title": title, "text": text, "console_errors": console_errors, "screenshot": "artifacts/browser-screenshot.png"}
