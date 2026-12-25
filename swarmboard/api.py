"""HTTP layer for swarmboard v7: JSON REST API, proxy mount, and responsive UI."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import traceback
from http.server import BaseHTTPRequestHandler
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from . import __version__, config as config_mod, db, service
from .service import ApiError

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
IDEMPOTENCY_KEY_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
IDEMPOTENCY_TTL_SECONDS = 24 * 3600

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".map": "application/json; charset=utf-8",
    ".webmanifest": "application/manifest+json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".wasm": "application/wasm",
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
}

# Project preview serves only static web-app assets (no dotfiles, secrets, docs, source-control metadata).
PREVIEW_ALLOWED_EXTENSIONS = {
    ".html", ".htm", ".js", ".mjs", ".css", ".json", ".webmanifest", ".map",
    ".svg", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".wasm",
    ".txt", ".woff", ".woff2", ".ttf", ".mp3", ".wav", ".ogg", ".mp4", ".webm",
}
# Sandbox previews into an opaque origin: agent-generated project JS cannot read the board UI's
# localStorage bearer token or call /api/* as the signed-in user, even though it shares the host.
PREVIEW_CSP = "sandbox allow-scripts allow-forms allow-modals allow-popups allow-downloads"
MAX_BODY = 25 * 1024 * 1024


def _q_str(q: dict[str, list[str]], key: str, default: str | None = None) -> str | None:
    vals = q.get(key)
    if not vals:
        return default
    return vals[0]


def _q_int(q: dict[str, list[str]], key: str, default: int | None = None) -> int | None:
    val = _q_str(q, key)
    if val is None or val == "":
        return default
    try:
        return int(val)
    except ValueError:
        raise ApiError(400, "invalid_query", f"query parameter '{key}' must be an integer")


def _q_bool(q: dict[str, list[str]], key: str, default: bool = False) -> bool:
    val = _q_str(q, key)
    if val is None:
        return default
    return val.lower() in ("1", "true", "yes", "on")


class Handler(BaseHTTPRequestHandler):
    server_version = "swarmboard/" + __version__
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        if getattr(self.server, "quiet", False):
            return
        super().log_message(fmt, *args)

    # -- verbs ------------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        self._handle("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._handle("POST")

    def do_PATCH(self) -> None:  # noqa: N802
        self._handle("PATCH")

    def do_DELETE(self) -> None:  # noqa: N802
        self._handle("DELETE")

    def do_OPTIONS(self) -> None:  # noqa: N802
        origin = getattr(self.server, "cors_origin", None)
        if not origin:
            self._send_json(405, {"error": {"code": "method_not_allowed", "message": "CORS is not enabled"}})
            return
        self._send_bytes(204, b"", "text/plain", extra={"Access-Control-Allow-Methods": "GET, POST, PATCH, DELETE, OPTIONS"})

    # -- plumbing ---------------------------------------------------------
    def _planner_limits(self) -> tuple[int, list[str]]:
        """Planner guardrails from server config: max plan size and allowed repository roots."""
        agents_cfg = getattr(self.server, "agents_cfg", None) or {}
        try:
            max_plan_size = int(agents_cfg.get("max_plan_size") or service.MAX_PLAN_SIZE_DEFAULT)
        except (TypeError, ValueError):
            max_plan_size = service.MAX_PLAN_SIZE_DEFAULT
        roots = [str(x) for x in (agents_cfg.get("safe_repo_roots") or []) if str(x).strip()]
        ws = getattr(self.server, "workspace_root", None)
        if ws:
            roots.append(str(ws))
        return max(1, max_plan_size), roots

    def _conn(self) -> sqlite3.Connection:
        if getattr(self, "_db_conn", None) is None:
            self._db_conn = db.connect(self.server.db_path)
        return self._db_conn

    def _auth(self) -> sqlite3.Row:
        cached = getattr(self, "_actor_cache", None)
        if cached is not None:
            return cached
        mode = getattr(self.server, "auth_mode", "token")
        if mode == "none":
            handle = (self.headers.get("X-Swarmboard-Actor") or getattr(self.server, "default_actor", "operator") or "operator").strip().lower()
            row = service._get_actor_by_handle(self._conn(), handle)
            if row is None:
                raise ApiError(401, "unknown_actor", f"actor '{handle}' does not exist")
            self._actor_cache = row
            return row
        header = self.headers.get("Authorization") or ""
        token = header[7:].strip() if header.lower().startswith("bearer ") else None
        row = service.authenticate(self._conn(), token)
        self._actor_cache = row
        return row

    def _read_body(self) -> bytes:
        if getattr(self, "_body_cached", False):
            return self._raw_body_cache or b""
        length = self.headers.get("Content-Length")
        if not length:
            self._raw_body_cache = b""
            self._body_cached = True
            return b""
        try:
            n = int(length)
        except ValueError:
            raise ApiError(400, "invalid_content_length", "Content-Length must be an integer")
        if n < 0 or n > MAX_BODY:
            raise ApiError(413, "payload_too_large", f"request body must be <= {MAX_BODY} bytes")
        data = self.rfile.read(n)
        self._raw_body_cache = data
        self._body_cached = True
        return data

    def _json(self) -> dict[str, Any]:
        raw = self._read_body()
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ApiError(400, "invalid_json", f"request body must be valid JSON: {exc}")
        if not isinstance(data, dict):
            raise ApiError(400, "invalid_json", "request body must be a JSON object")
        return data

    def _cors_headers(self) -> None:
        origin = getattr(self.server, "cors_origin", None)
        if not origin:
            return
        self.send_header("Access-Control-Allow-Origin", origin)
        self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type, X-Filename, X-Content-Type, X-Artifact-Kind, X-Swarmboard-Actor, Idempotency-Key")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PATCH, DELETE, OPTIONS")

    def _send_bytes(self, status: int, data: bytes, content_type: str, extra: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self._cors_headers()
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _send_json(self, status: int, payload: Any, extra: dict[str, str] | None = None) -> None:
        self._last_response = (int(status), payload)
        data = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        self._send_bytes(status, data, "application/json; charset=utf-8", extra=extra)

    def _send_error(self, status: int, code: str, message: str, extra: dict[str, Any] | None = None, headers: dict[str, str] | None = None) -> None:
        self._send_json(status, {"error": {"code": code, "message": message, **(extra or {})}}, extra=headers)

    # -- dispatch ---------------------------------------------------------
    def _handle(self, method: str) -> None:
        self._raw_body_cache = None
        self._body_cached = False
        self._actor_cache = None
        self._last_response = None
        idem: tuple[str, int, str, str, str] | None = None
        try:
            if method in ("POST", "PATCH", "PUT", "DELETE"):
                parsed_req = urlsplit(self.path)
                key = (self.headers.get("Idempotency-Key") or "").strip()
                if key and not parsed_req.path.startswith("/v1/") and not parsed_req.path.startswith("/api/proxy"):
                    if not IDEMPOTENCY_KEY_RE.match(key):
                        raise ApiError(400, "invalid_idempotency_key", "Idempotency-Key must match ^[A-Za-z0-9_.:-]{1,128}$")
                    raw = self._read_body()
                    actor = self._auth()
                    body_hash = hashlib.sha256(raw).hexdigest()
                    conn = self._conn()
                    row = conn.execute("SELECT * FROM idempotency WHERE key=?", (key,)).fetchone()
                    if row is not None:
                        same = (
                            row["actor_id"] == actor["id"]
                            and row["method"] == method
                            and row["path"] == parsed_req.path
                            and row["body_hash"] == body_hash
                        )
                        if not same:
                            raise ApiError(409, "idempotency_conflict", "Idempotency-Key was already used for a different request")
                        stored_status = int(row["response_status"] or 0)
                        if stored_status and stored_status < 500:
                            try:
                                stored_payload = json.loads(row["response_json"])
                            except Exception:
                                stored_payload = None
                            if stored_payload is not None:
                                self._send_json(stored_status, stored_payload, extra={"Idempotent-Replayed": "true"})
                                return
                        # failed 5xx attempts are retryable: drop the old record
                        conn.execute("DELETE FROM idempotency WHERE key=?", (key,))
                        conn.commit()
                    idem = (key, int(actor["id"]), method, parsed_req.path, body_hash)
            self._dispatch(method)
        except ApiError as exc:
            self._send_json(exc.status, exc.to_dict())
        except Exception:  # pragma: no cover - defensive
            if not getattr(self.server, "quiet", False):
                traceback.print_exc()
            self._send_error(500, "internal_error", "internal server error")
        finally:
            if idem is not None and self._last_response is not None:
                status, payload = self._last_response
                if status < 500:
                    conn = getattr(self, "_db_conn", None)
                    if conn is not None:
                        try:
                            now = db.now()
                            with db.transaction(conn):
                                conn.execute(
                                    "INSERT OR REPLACE INTO idempotency (key, actor_id, method, path, body_hash, response_status, response_json, created_at) VALUES (?,?,?,?,?,?,?,?)",
                                    (*idem, int(status), json.dumps(payload, ensure_ascii=False, sort_keys=True), now),
                                )
                                conn.execute("DELETE FROM idempotency WHERE created_at < ?", (now - IDEMPOTENCY_TTL_SECONDS,))
                        except Exception:
                            pass
            conn = getattr(self, "_db_conn", None)
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
                self._db_conn = None
            self._actor_cache = None
            self._body_cached = False
            self._raw_body_cache = None

    def _dispatch(self, method: str) -> None:
        parsed = urlsplit(self.path)
        path = parsed.path
        q = parse_qs(parsed.query, keep_blank_values=True)

        # Proxy endpoints (mounted if a proxy instance is configured)
        proxy = getattr(self.server, "proxy", None)
        if proxy is not None and (path.startswith("/v1/") or path in ("/api/proxy/status", "/api/proxy/health")):
            handled = proxy.handle_request(self, method, path, q)
            if handled:
                return

        if path == "/healthz" and method == "GET":
            self._send_json(200, {"ok": True, "version": __version__, "schema_version": db.SCHEMA_VERSION})
            return

        if path == "/api/meta" and method == "GET":
            self._send_json(
                200,
                {
                    "version": __version__,
                    "schema_version": db.SCHEMA_VERSION,
                    "auth_mode": getattr(self.server, "auth_mode", "token"),
                    "statuses": db.STATUSES,
                    "card_kinds": list(db.CARD_KINDS),
                    "edge_kinds": list(service.EDGE_KINDS),
                    "link_kinds": list(service.LINK_CARD_KINDS),
                    "proxy_enabled": proxy is not None,
                    "agents_enabled": getattr(self.server, "agents_enabled", False),
                },
            )
            return

        # Static UI
        if method == "GET" and (path == "/" or path == "/index.html" or path.startswith("/static/")):
            self._serve_static(path)
            return

        # Read-only project app preview (serves the project's repo working tree, e.g. static web apps)
        if method == "GET" and path.startswith("/preview/"):
            self._serve_preview(path)
            return

        if not path.startswith("/api/"):
            self._send_error(404, "not_found", "not found")
            return

        # All /api routes require auth
        actor = self._auth()
        conn = self._conn()
        parts = [unquote(p) for p in path.strip("/").split("/")]
        # parts[0] == 'api'
        resource = parts[1] if len(parts) > 1 else ""

        if resource == "whoami" and method == "GET" and len(parts) == 2:
            self._send_json(200, service._actor_public(actor))
            return

        if resource == "actors":
            self._route_actors(method, actor, conn, parts)
            return
        if resource == "projects":
            self._route_projects(method, actor, conn, parts, q)
            return
        if resource == "boards":
            self._route_boards(method, actor, conn, parts, q)
            return
        if resource == "ideas":
            self._route_ideas(method, actor, conn, parts, q)
            return
        if resource == "integrations":
            if len(parts) == 2 and method == "GET":
                items = service.list_integrations(conn, status=_q_str(q, "status"), project_id=_q_int(q, "project_id"), card_id=_q_int(q, "card_id"), limit=_q_int(q, "limit", 200) or 200)
                self._send_json(200, {"integrations": items})
                return
            if len(parts) == 3 and method == "GET":
                self._send_json(200, service.get_integration(conn, int(parts[2])))
                return
            self._send_error(404, "not_found", "integration route not found")
            return
        if resource == "cards":
            self._route_cards(method, actor, conn, parts, q)
            return
        if resource == "attempts":
            self._route_attempts(method, actor, conn, parts, q)
            return
        if resource == "artifacts":
            self._route_artifacts(method, actor, conn, parts, q)
            return
        if resource == "graph":
            self._route_graph(method, actor, conn, parts, q)
            return
        if resource == "search":
            self._route_search(method, actor, conn, parts, q)
            return
        if resource == "stats" and method == "GET":
            self._send_json(200, service.get_stats(conn))
            return
        if resource == "attention" and method == "GET" and len(parts) == 2:
            self._send_json(200, service.get_attention(conn, include_acked=_q_bool(q, "include_acked", True)))
            return
        if resource == "attention" and len(parts) == 3 and parts[2] == "ack" and method == "POST":
            p = self._json()
            self._send_json(200, service.ack_attention(conn, actor, str(p.get("key") or ""), str(p.get("note") or "")))
            return
        if resource == "notifications" and method == "GET" and len(parts) == 2:
            self._send_json(200, service.list_notifications(conn, limit=_q_int(q, "limit", 100) or 100))
            return
        if resource == "notifications" and len(parts) == 3 and parts[2] == "test" and method == "POST":
            service._require_human(actor)
            from . import notify as notify_mod
            cfg = getattr(self.server, "config", None) or config_mod.DEFAULTS
            self._send_json(200, notify_mod.send_test_notification(conn, cfg, actor_handle=actor["handle"]))
            return
        if resource == "maintenance" and len(parts) == 3 and parts[2] == "cleanup" and method == "POST":
            if actor["kind"] != "human":
                raise ApiError(403, "forbidden", "only human actors can run maintenance cleanup")
            p = self._json()
            cfg = getattr(self.server, "config", None) or config_mod.DEFAULTS
            ret = (cfg.get("storage") or {}).get("retention") or {}
            ws_root = getattr(self.server, "workspace_root", None) or os.path.join(os.path.dirname(os.path.abspath(self.server.storage_dir)), "workspaces")
            result = service.cleanup_storage(
                conn,
                self.server.storage_dir,
                ws_root,
                workspace_keep_days=float(p.get("workspace_keep_days", ret.get("workspace_keep_days", 7))),
                orphan_grace_seconds=float(p.get("orphan_grace_seconds", ret.get("orphan_grace_seconds", 3600))),
                dry_run=bool(p.get("dry_run", False)),
            )
            self._send_json(200, result)
            return
        if resource == "proxy" and len(parts) == 3 and parts[2] == "usage" and method == "GET":
            self._send_json(200, service.list_proxy_usage(conn, limit=_q_int(q, "limit", 100) or 100))
            return
        if resource == "workers" and method == "GET" and len(parts) == 2:
            try:
                from . import dispatcher as dispatcher_mod
                workers = dispatcher_mod.get_workers_status()
            except Exception:
                workers = []
            self._send_json(200, {"workers": workers})
            return
        if resource == "events" and method == "GET" and len(parts) == 2:
            limit = _q_int(q, "limit", 100) or 100
            rows = conn.execute(
                "SELECT e.*, a.handle AS actor_handle FROM events e LEFT JOIN actors a ON a.id=e.actor_id ORDER BY e.id DESC LIMIT ?",
                (max(1, min(int(limit), 500)),),
            ).fetchall()
            out = []
            for r in reversed(rows):
                d = service._event_public(r)
                d["actor"] = {"id": r["actor_id"], "handle": r["actor_handle"]} if r["actor_id"] is not None else None
                out.append(d)
            self._send_json(200, {"events": out})
            return
        if resource == "demo" and method == "POST" and len(parts) == 2:
            service._require_human(actor)
            self._send_json(201, service.create_demo_data(conn, actor))
            return

        self._send_error(404, "not_found", f"no route for {method} {path}")

    # -- static -----------------------------------------------------------
    def _serve_static(self, path: str) -> None:
        rel = "index.html" if path in ("/", "/index.html") else path[len("/static/"):]
        if not rel or ".." in rel.split("/") or "\\" in rel:
            self._send_error(400, "invalid_path", "invalid static path")
            return
        full = os.path.realpath(os.path.join(STATIC_DIR, rel))
        base = os.path.realpath(STATIC_DIR)
        if os.path.commonpath([base, full]) != base or not os.path.isfile(full):
            # SPA fallback for non-file paths
            if "." not in rel:
                full = os.path.join(STATIC_DIR, "index.html")
            else:
                self._send_error(404, "not_found", "static file not found")
                return
        with open(full, "rb") as fh:
            data = fh.read()
        ctype = CONTENT_TYPES.get(os.path.splitext(full)[1].lower(), "application/octet-stream")
        self._send_bytes(200, data, ctype)

    def _serve_preview(self, path: str) -> None:
        """Serve a project's repo working tree read-only at /preview/<project_id>/<path>.

        No auth: same visibility as the static UI (read-only project output, LAN/internal deployment).
        Never serves .git or anything outside the project's repo_path.
        """
        rest = path[len("/preview/"):]
        parts = rest.split("/", 1)
        try:
            project_id = int(parts[0])
        except (TypeError, ValueError):
            self._send_error(404, "not_found", "project preview not found")
            return
        if len(parts) == 1:
            # redirect /preview/<id> -> /preview/<id>/ so relative asset URLs resolve correctly
            self._send_bytes(308, b"", "text/plain", extra={"Location": f"/preview/{project_id}/"})
            return
        rel = unquote(parts[1]) if len(parts) > 1 else ""
        if "\\" in rel or "\x00" in rel:
            self._send_error(400, "invalid_path", "invalid preview path")
            return
        row = self._conn().execute("SELECT id, repo_path FROM projects WHERE id=?", (project_id,)).fetchone()
        if row is None or not str(row["repo_path"] or "").strip():
            self._send_error(404, "not_found", "project preview is not available")
            return
        repo = os.path.realpath(str(row["repo_path"]))
        if not os.path.isdir(repo):
            self._send_error(404, "not_found", "project repository not found")
            return
        segments = [seg for seg in rel.lstrip("/").split("/") if seg not in ("", ".")]
        if any(seg == ".." or seg.startswith(".") for seg in segments):
            self._send_error(403, "forbidden", "path is not served in project preview")
            return
        target = os.path.realpath(os.path.join(repo, *segments)) if segments else repo
        try:
            inside = os.path.commonpath([repo, target]) == repo
        except ValueError:
            inside = False
        if not inside:
            self._send_error(403, "forbidden", "path is not served in project preview")
            return
        if os.path.isdir(target):
            target = os.path.join(target, "index.html")
        if not os.path.isfile(target):
            # SPA-style fallback to root index.html for extensionless routes
            root_index = os.path.join(repo, "index.html")
            if segments and "." not in segments[-1] and os.path.isfile(root_index):
                target = root_index
            else:
                self._send_error(404, "not_found", "preview file not found")
                return
        try:
            with open(target, "rb") as fh:
                data = fh.read()
        except OSError:
            self._send_error(404, "not_found", "preview file not found")
            return
        ext = os.path.splitext(target)[1].lower()
        if ext not in PREVIEW_ALLOWED_EXTENSIONS:
            self._send_error(404, "not_found", "file type is not served in project preview")
            return
        ctype = CONTENT_TYPES.get(ext, "application/octet-stream")
        self._send_bytes(200, data, ctype, extra={
            "Content-Security-Policy": PREVIEW_CSP,
            "Referrer-Policy": "no-referrer",
            # sandboxed previews have an opaque origin ("null"); allow ES module/asset fetches from the preview itself
            "Access-Control-Allow-Origin": "*",
        })

    # -- actors -----------------------------------------------------------
    def _route_actors(self, method: str, actor: sqlite3.Row, conn: sqlite3.Connection, parts: list[str]) -> None:
        if len(parts) == 2 and method == "GET":
            self._send_json(200, {"actors": service.list_actors(conn)})
            return
        if len(parts) == 2 and method == "POST":
            payload = self._json()
            created = service.create_actor_from_api(conn, actor, payload)
            self._send_json(201, created)
            return
        if len(parts) == 3 and method == "GET":
            self._send_json(200, service.get_actor(conn, int(parts[2])))
            return
        if len(parts) == 4 and parts[3] == "rotate-token" and method == "POST":
            self._send_json(200, service.rotate_actor_token_api(conn, actor, int(parts[2])))
            return
        if len(parts) == 4 and parts[3] == "disable" and method == "POST":
            self._send_json(200, service.disable_actor_api(conn, actor, int(parts[2])))
            return
        self._send_error(404, "not_found", "actor route not found")

    # -- projects ---------------------------------------------------------
    def _route_projects(self, method: str, actor: sqlite3.Row, conn: sqlite3.Connection, parts: list[str], q: dict[str, list[str]]) -> None:
        if len(parts) == 2 and method == "GET":
            self._send_json(200, {"projects": service.list_projects(conn)})
            return
        if len(parts) == 2 and method == "POST":
            p = self._json()
            _max_plan, safe_roots = self._planner_limits()
            with db.transaction(conn):
                created = service.create_project(
                    conn,
                    actor,
                    p.get("name", ""),
                    safe_repo_roots=safe_roots,
                    slug=p.get("slug"),
                    description=p.get("description", ""),
                    repo_path=p.get("repo_path", ""),
                    repo_url=p.get("repo_url", ""),
                    base_branch=p.get("base_branch", "main"),
                    setup_command=p.get("setup_command", ""),
                    test_command=p.get("test_command", ""),
                    lint_command=p.get("lint_command", ""),
                    protected_paths=p.get("protected_paths"),
                    merge_target=p.get("merge_target", "main"),
                    default_model=p.get("default_model", ""),
                    default_tools=p.get("default_tools"),
                    autonomy=p.get("autonomy", "semi_auto"),
                    plan_requires_approval=p.get("plan_requires_approval"),
                    merge_requires_approval=p.get("merge_requires_approval"),
                    max_work_attempts=p.get("max_work_attempts", 5),
                    token_budget=p.get("token_budget", 0),
                    notify=p.get("notify", "none"),
                )
            self._send_json(201, created)
            return
        if len(parts) == 3 and method == "GET":
            self._send_json(200, service.get_project(conn, int(parts[2])))
            return
        if len(parts) == 3 and method == "PATCH":
            p = self._json()
            with db.transaction(conn):
                updated = service.update_project(conn, actor, int(parts[2]), p)
            self._send_json(200, updated)
            return
        if len(parts) == 4 and parts[3] in ("pause", "resume") and method == "POST":
            with db.transaction(conn):
                updated = service.set_project_paused(conn, actor, int(parts[2]), parts[3] == "pause")
            self._send_json(200, updated)
            return
        if len(parts) == 4 and parts[3] == "plan" and method == "POST":
            p = self._json()
            with db.transaction(conn):
                result = service.create_plan_request(conn, actor, int(parts[2]), title=p.get("title"), description=p.get("description"))
            self._send_json(201 if result.get("created") else 200, result)
            return
        if len(parts) == 4 and parts[3] == "boards" and method == "GET":
            self._send_json(200, {"boards": service.list_boards(conn, int(parts[2]))})
            return
        if len(parts) == 4 and parts[3] == "boards" and method == "POST":
            p = self._json()
            with db.transaction(conn):
                created = service.create_board(
                    conn,
                    actor,
                    int(parts[2]),
                    p.get("name", ""),
                    slug=p.get("slug"),
                    description=p.get("description", ""),
                    columns=p.get("columns"),
                    wip_limits=p.get("wip_limits"),
                )
            self._send_json(201, created)
            return
        self._send_error(404, "not_found", "project route not found")

    # -- boards -----------------------------------------------------------
    def _route_boards(self, method: str, actor: sqlite3.Row, conn: sqlite3.Connection, parts: list[str], q: dict[str, list[str]]) -> None:
        if len(parts) == 2 and method == "GET":
            project_id = _q_int(q, "project_id")
            self._send_json(200, {"boards": service.list_boards(conn, project_id)})
            return
        if len(parts) == 3 and method == "GET":
            board = service.get_board(conn, int(parts[2]))
            if _q_bool(q, "include_cards", False):
                board["cards"] = service.list_cards(conn, board_id=int(parts[2]), limit=1000)
            self._send_json(200, board)
            return
        if len(parts) == 3 and method == "PATCH":
            p = self._json()
            with db.transaction(conn):
                updated = service.update_board(conn, actor, int(parts[2]), p)
            self._send_json(200, updated)
            return
        if len(parts) == 4 and parts[3] == "cards" and method == "GET":
            cards = service.list_cards(
                conn,
                board_id=int(parts[2]),
                status=_q_str(q, "status"),
                kind=_q_str(q, "kind"),
                parent_card_id=_q_int(q, "parent_card_id"),
                label=_q_str(q, "label"),
                ready_only=_q_bool(q, "ready_only"),
                limit=_q_int(q, "limit", 500) or 500,
                offset=_q_int(q, "offset", 0) or 0,
            )
            self._send_json(200, {"cards": cards})
            return
        if len(parts) == 4 and parts[3] == "cards" and method == "POST":
            p = self._json()
            with db.transaction(conn):
                created = service.create_card(
                    conn,
                    actor,
                    int(parts[2]),
                    p.get("title", ""),
                    kind=p.get("kind", "task"),
                    parent_card_id=p.get("parent_card_id"),
                    description=p.get("description", ""),
                    acceptance_criteria=p.get("acceptance_criteria", ""),
                    verification_instructions=p.get("verification_instructions", ""),
                    status=p.get("status"),
                    priority=p.get("priority", 0),
                    sort_key=p.get("sort_key"),
                    labels=p.get("labels"),
                )
            self._send_json(201, created)
            return
        self._send_error(404, "not_found", "board route not found")

    # -- cards ------------------------------------------------------------
    def _route_cards(self, method: str, actor: sqlite3.Row, conn: sqlite3.Connection, parts: list[str], q: dict[str, list[str]]) -> None:
        if len(parts) == 2 and method == "GET":
            cards = service.list_cards(
                conn,
                board_id=_q_int(q, "board_id"),
                project_id=_q_int(q, "project_id"),
                status=_q_str(q, "status"),
                kind=_q_str(q, "kind"),
                parent_card_id=_q_int(q, "parent_card_id"),
                label=_q_str(q, "label"),
                ready_only=_q_bool(q, "ready_only"),
                limit=_q_int(q, "limit", 200) or 200,
                offset=_q_int(q, "offset", 0) or 0,
            )
            self._send_json(200, {"cards": cards})
            return
        if len(parts) < 3:
            self._send_error(404, "not_found", "card route not found")
            return
        try:
            card_id = int(parts[2])
        except ValueError:
            self._send_error(404, "not_found", "invalid card id")
            return
        tail = parts[3] if len(parts) > 3 else None

        if tail is None and method == "GET":
            self._send_json(200, service.get_card_detail(conn, card_id, event_limit=_q_int(q, "event_limit", 200) or 200))
            return
        if tail is None and method == "PATCH":
            p = self._json()
            override_reason = p.pop("override_reason", None)
            with db.transaction(conn):
                updated = service.update_card(conn, actor, card_id, p, override_reason=override_reason)
            self._send_json(200, updated)
            return
        if tail == "approve" and method == "POST" and len(parts) == 4:
            with db.transaction(conn):
                updated = service.approve_card(conn, actor, card_id)
            self._send_json(200, updated)
            return
        if tail == "promote" and method == "POST" and len(parts) == 4:
            p = self._json()
            with db.transaction(conn):
                result = service.promote_idea(
                    conn,
                    actor,
                    card_id,
                    title=p.get("title"),
                    description=p.get("description"),
                    acceptance_criteria=p.get("acceptance_criteria", ""),
                    verification_instructions=p.get("verification_instructions", ""),
                    priority=p.get("priority", 0),
                    labels=p.get("labels"),
                    board_id=p.get("board_id"),
                    parent_card_id=p.get("parent_card_id"),
                )
            self._send_json(201, result)
            return
        if tail == "block" and method == "POST" and len(parts) == 4:
            p = self._json()
            with db.transaction(conn):
                updated = service.block_card(conn, actor, card_id, p.get("reason", ""))
            self._send_json(200, updated)
            return
        if tail == "unblock" and method == "POST" and len(parts) == 4:
            p = self._json()
            with db.transaction(conn):
                updated = service.unblock_card(conn, actor, card_id, p.get("reason", ""))
            self._send_json(200, updated)
            return
        if tail == "cancel" and method == "POST" and len(parts) == 4:
            p = self._json()
            with db.transaction(conn):
                updated = service.cancel_card(conn, actor, card_id, p.get("reason", ""))
            self._send_json(200, updated)
            return
        if tail == "integrate" and method == "POST" and len(parts) == 4:
            p = self._json()
            with db.transaction(conn):
                result = service.integrate_card(conn, actor, card_id, self.server.storage_dir, force=bool(p.get("force", False)))
            self._send_json(200, result)
            return
        if tail == "reject-integration" and method == "POST" and len(parts) == 4:
            p = self._json()
            with db.transaction(conn):
                result = service.reject_integration(conn, actor, card_id, p.get("reason", ""))
            self._send_json(200, result)
            return
        if tail == "override" and method == "POST" and len(parts) == 4:
            p = self._json()
            with db.transaction(conn):
                updated = service.override_status(conn, actor, card_id, p.get("status", ""), p.get("reason", ""))
            self._send_json(200, updated)
            return
        if tail in ("claim", "claim-review", "claim-improvement") and method == "POST" and len(parts) == 4:
            p = self._json()
            lease = p.get("lease_seconds", 1800)
            with db.transaction(conn):
                if tail == "claim":
                    result = service.claim_card(conn, actor, card_id, lease, session_id=p.get("session_id"), runner=p.get("runner"), model=p.get("model"))
                elif tail == "claim-review":
                    result = service.claim_review(conn, actor, card_id, lease, session_id=p.get("session_id"), runner=p.get("runner"), model=p.get("model"))
                else:
                    result = service.claim_improvement(conn, actor, card_id, lease, session_id=p.get("session_id"), runner=p.get("runner"), model=p.get("model"))
            self._send_json(200, result)
            return
        if tail == "heartbeat" and method == "POST" and len(parts) == 4:
            p = self._json()
            with db.transaction(conn):
                result = service.heartbeat(conn, actor, card_id, p.get("claim_token", ""), p.get("lease_seconds", 1800))
            self._send_json(200, result)
            return
        if tail == "release" and method == "POST" and len(parts) == 4:
            p = self._json()
            with db.transaction(conn):
                result = service.release(conn, actor, card_id, p.get("claim_token", ""))
            self._send_json(200, result)
            return
        if tail == "comments" and len(parts) == 4:
            if method == "GET":
                self._send_json(200, {"comments": service._comments_for_card(conn, card_id)})
                return
            if method == "POST":
                p = self._json()
                with db.transaction(conn):
                    created = service.add_comment(conn, actor, card_id, p.get("body", ""), p.get("reply_to"))
                self._send_json(201, created)
                return
        if tail == "links" and len(parts) == 4 and method == "POST":
            p = self._json()
            with db.transaction(conn):
                created = service.add_link(conn, actor, card_id, p.get("to_card_id"), p.get("kind", ""))
            self._send_json(201, created)
            return
        if tail == "links" and len(parts) == 5 and method == "DELETE":
            with db.transaction(conn):
                result = service.remove_link(conn, actor, card_id, int(parts[4]))
            self._send_json(200, result)
            return
        if tail == "events" and method == "GET" and len(parts) == 4:
            self._send_json(200, {"events": service.list_events(conn, card_id, limit=_q_int(q, "limit", 200) or 200)})
            return
        if tail == "graph" and method == "GET" and len(parts) == 4:
            self._send_json(200, service.graph_neighborhood(conn, "card", card_id, depth=_q_int(q, "depth", 2) or 2, limit=_q_int(q, "limit", 200) or 200))
            return
        self._send_error(404, "not_found", "card route not found")


    # -- ideas (seeds for projects and tasks) -----------------------------
    def _route_ideas(self, method: str, actor: sqlite3.Row, conn: sqlite3.Connection, parts: list[str], q: dict[str, list[str]]) -> None:
        if len(parts) == 2 and method == "GET":
            ideas = service.list_ideas(
                conn,
                project_id=_q_int(q, "project_id"),
                scope=_q_str(q, "scope"),
                status=_q_str(q, "status"),
                include_new_projects=_q_bool(q, "include_new_projects"),
                limit=_q_int(q, "limit", 200) or 200,
            )
            self._send_json(200, {"ideas": ideas})
            return
        if len(parts) == 2 and method == "POST":
            p = self._json()
            with db.transaction(conn):
                created = service.create_idea(
                    conn,
                    actor,
                    p.get("title", ""),
                    p.get("description", ""),
                    scope=p.get("scope", "task"),
                    project_id=p.get("project_id"),
                    board_id=p.get("board_id"),
                    parent_card_id=p.get("parent_card_id"),
                    labels=p.get("labels"),
                    priority=p.get("priority", 0),
                )
            self._send_json(201, created)
            return
        if len(parts) < 3:
            self._send_error(404, "not_found", "idea route not found")
            return
        try:
            idea_id = int(parts[2])
        except ValueError:
            self._send_error(404, "not_found", "invalid idea id")
            return
        tail = parts[3] if len(parts) > 3 else None
        if tail is None and method == "GET":
            self._send_json(200, service.get_idea_detail(conn, idea_id))
            return
        if tail is None and method == "PATCH":
            p = self._json()
            with db.transaction(conn):
                updated = service.update_idea(conn, actor, idea_id, p)
            self._send_json(200, updated)
            return
        if tail == "promote" and method == "POST" and len(parts) == 4:
            p = self._json()
            _max_plan, safe_roots = self._planner_limits()
            with db.transaction(conn):
                result = service.promote_idea(
                    conn,
                    actor,
                    idea_id,
                    target=p.get("target"),
                    title=p.get("title"),
                    description=p.get("description"),
                    acceptance_criteria=p.get("acceptance_criteria", ""),
                    verification_instructions=p.get("verification_instructions", ""),
                    priority=p.get("priority", 0),
                    labels=p.get("labels"),
                    board_id=p.get("board_id"),
                    parent_card_id=p.get("parent_card_id"),
                    project_fields=p.get("project_fields"),
                    request_plan=bool(p.get("request_plan", True)),
                    rationale=str(p.get("rationale") or ""),
                    safe_repo_roots=safe_roots,
                )
            self._send_json(201, result)
            return
        if tail == "split" and method == "POST" and len(parts) == 4:
            p = self._json()
            max_plan, safe_roots = self._planner_limits()
            with db.transaction(conn):
                result = service.split_idea(
                    conn,
                    actor,
                    idea_id,
                    p.get("tasks"),
                    board_id=p.get("board_id"),
                    parent_card_id=p.get("parent_card_id"),
                    rationale=str(p.get("rationale") or ""),
                    max_tasks=max_plan,
                    safe_repo_roots=safe_roots,
                )
            self._send_json(201, result)
            return
        if tail == "plan" and method == "POST" and len(parts) == 4:
            p = self._json()
            with db.transaction(conn):
                result = service.create_idea_plan_request(conn, actor, idea_id, title=p.get("title"), description=p.get("description"))
            self._send_json(201 if result.get("created") else 200, result)
            return
        if tail == "dismiss" and method == "POST" and len(parts) == 4:
            p = self._json()
            with db.transaction(conn):
                updated = service.dismiss_idea(conn, actor, idea_id, p.get("reason", ""))
            self._send_json(200, updated)
            return
        if tail == "comments" and len(parts) == 4:
            if method == "GET":
                self._send_json(200, {"comments": service._idea_comments(conn, idea_id)})
                return
            if method == "POST":
                p = self._json()
                with db.transaction(conn):
                    created = service.add_idea_comment(conn, actor, idea_id, p.get("body", ""), p.get("reply_to"))
                self._send_json(201, created)
                return
        if tail == "graph" and method == "GET" and len(parts) == 4:
            self._send_json(200, service.graph_neighborhood(conn, "idea", idea_id, depth=_q_int(q, "depth", 1) or 1, limit=_q_int(q, "limit", 100) or 100))
            return
        self._send_error(404, "not_found", "idea route not found")

    # -- attempts ---------------------------------------------------------
    def _route_attempts(self, method: str, actor: sqlite3.Row, conn: sqlite3.Connection, parts: list[str], q: dict[str, list[str]]) -> None:
        if len(parts) < 3:
            self._send_error(404, "not_found", "attempt route not found")
            return
        try:
            attempt_id = int(parts[2])
        except ValueError:
            self._send_error(404, "not_found", "invalid attempt id")
            return
        tail = parts[3] if len(parts) > 3 else None
        if tail is None and method == "GET":
            attempt = service._get_attempt_row(conn, attempt_id)
            out = service._attempt_public(attempt)
            arts = conn.execute("SELECT * FROM artifacts WHERE attempt_id=? ORDER BY id", (attempt_id,)).fetchall()
            out["artifacts"] = [service._artifact_public(a) for a in arts]
            self._send_json(200, out)
            return
        if tail == "events" and method == "POST" and len(parts) == 4:
            p = self._json()
            with db.transaction(conn):
                ev = service.append_attempt_event(conn, actor, attempt_id, p.get("type", ""), p.get("payload"))
            self._send_json(201, ev)
            return
        if tail == "artifacts" and len(parts) == 4:
            if method == "GET":
                arts = conn.execute("SELECT * FROM artifacts WHERE attempt_id=? ORDER BY id", (attempt_id,)).fetchall()
                self._send_json(200, {"artifacts": [service._artifact_public(a) for a in arts]})
                return
            if method == "POST":
                data = self._read_body()
                filename = self.headers.get("X-Filename") or _q_str(q, "filename") or "artifact.bin"
                ctype = self.headers.get("X-Content-Type") or self.headers.get("Content-Type") or "application/octet-stream"
                kind = self.headers.get("X-Artifact-Kind") or _q_str(q, "kind") or "file"
                with db.transaction(conn):
                    art = service.upload_artifact(conn, actor, attempt_id, filename, ctype, data, self.server.storage_dir, kind=kind)
                self._send_json(201, art)
                return
        if tail == "transcript" and len(parts) == 4:
            if method == "GET":
                self._send_json(200, service.get_attempt_transcript(conn, attempt_id, self.server.storage_dir))
                return
            if method == "POST":
                data = self._read_body()
                filename = self.headers.get("X-Filename") or _q_str(q, "filename")
                with db.transaction(conn):
                    art = service.upload_transcript(conn, actor, attempt_id, data, self.server.storage_dir, filename=filename)
                self._send_json(201, art)
                return
        if tail == "finish" and method == "POST" and len(parts) == 4:
            p = self._json()
            with db.transaction(conn):
                result = service.finish_attempt(
                    conn,
                    actor,
                    attempt_id,
                    p.get("status", ""),
                    summary=p.get("summary"),
                    error=p.get("error"),
                    evidence=p.get("evidence"),
                    session_id=p.get("session_id"),
                    prompt_tokens=p.get("prompt_tokens"),
                    completion_tokens=p.get("completion_tokens"),
                    cost_usd=p.get("cost_usd"),
                    steps=p.get("steps"),
                    storage_dir=self.server.storage_dir,
                )
            self._send_json(200, result)
            return
        self._send_error(404, "not_found", "attempt route not found")

    # -- artifacts --------------------------------------------------------
    def _route_artifacts(self, method: str, actor: sqlite3.Row, conn: sqlite3.Connection, parts: list[str], q: dict[str, list[str]]) -> None:
        if len(parts) < 3:
            self._send_error(404, "not_found", "artifact route not found")
            return
        try:
            artifact_id = int(parts[2])
        except ValueError:
            self._send_error(404, "not_found", "invalid artifact id")
            return
        if len(parts) == 3 and method == "GET":
            self._send_json(200, service.get_artifact(conn, artifact_id))
            return
        if len(parts) == 4 and parts[3] == "download" and method == "GET":
            meta, full = service.artifact_file(conn, artifact_id, self.server.storage_dir)
            with open(full, "rb") as fh:
                data = fh.read()
            ctype = meta.get("content_type") or "application/octet-stream"
            disp = "inline" if ctype.startswith(("image/", "text/", "application/json", "application/x-ndjson")) else "attachment"
            self._send_bytes(200, data, ctype, extra={"Content-Disposition": f'{disp}; filename="{meta["filename"].split("/")[-1]}"'})
            return
        self._send_error(404, "not_found", "artifact route not found")

    # -- graph ------------------------------------------------------------
    def _route_graph(self, method: str, actor: sqlite3.Row, conn: sqlite3.Connection, parts: list[str], q: dict[str, list[str]]) -> None:
        if len(parts) == 2 and parts[1] == "graph" and method == "GET":
            self._send_error(404, "not_found", "use /api/graph/neighborhood")
            return
        if len(parts) == 3 and parts[2] == "project" and method == "GET":
            project_id = _q_int(q, "project_id")
            if project_id is None:
                raise ApiError(400, "invalid_query", "project_id is required")
            self._send_json(200, service.graph_project(conn, int(project_id), limit=_q_int(q, "limit", 400) or 400))
            return
        if len(parts) == 3 and parts[2] == "neighborhood" and method == "GET":
            root_type = _q_str(q, "root_type", "card")
            root_id = _q_int(q, "root_id")
            if root_id is None:
                raise ApiError(400, "invalid_query", "root_id is required")
            self._send_json(
                200,
                service.graph_neighborhood(
                    conn,
                    root_type or "card",
                    root_id,
                    depth=_q_int(q, "depth", 2) or 2,
                    limit=_q_int(q, "limit", 200) or 200,
                    project_id=_q_int(q, "project_id"),
                    node_type=_q_str(q, "node_type"),
                    actor_id=_q_int(q, "actor_id"),
                ),
            )
            return
        self._send_error(404, "not_found", "graph route not found")

    # -- search -----------------------------------------------------------
    def _route_search(self, method: str, actor: sqlite3.Row, conn: sqlite3.Connection, parts: list[str], q: dict[str, list[str]]) -> None:
        if len(parts) == 2 and method == "GET":
            self._send_json(
                200,
                service.search_query(
                    conn,
                    _q_str(q, "q", "") or "",
                    kind=_q_str(q, "kind"),
                    board_id=_q_int(q, "board_id"),
                    limit=_q_int(q, "limit", 50) or 50,
                    offset=_q_int(q, "offset", 0) or 0,
                ),
            )
            return
        if len(parts) == 3 and parts[2] == "reindex" and method == "POST":
            service._require_human(actor)
            self._send_json(200, service.reindex_fts(conn))
            return
        self._send_error(404, "not_found", "search route not found")


def dispatch_to_proxy_error(self: Handler, status: int, code: str, message: str, headers: dict[str, str] | None = None) -> None:
    """Helper used by the proxy module to emit JSON errors."""
    self._send_error(status, code, message, headers=headers)
