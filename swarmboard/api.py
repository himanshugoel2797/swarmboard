"""HTTP layer for swarmboard: JSON REST API + static UI."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import traceback
from http.server import BaseHTTPRequestHandler
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

from . import __version__, db, monitoring, retrieval, service
from .service import ApiError

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".txt": "text/plain; charset=utf-8",
}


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


def _q_float(q: dict[str, list[str]], key: str, default: float | None = None) -> float | None:
    val = _q_str(q, key)
    if val is None or val == "":
        return default
    try:
        return float(val)
    except ValueError:
        raise ApiError(400, "invalid_query", f"query parameter '{key}' must be a number")


def _threshold_overrides(q: dict[str, list[str]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in ("stuck_card_minutes", "lease_expiring_seconds", "over_budget_grace_seconds", "card_cost_usd", "runaway_minutes"):
        if _q_str(q, key) not in (None, ""):
            out[key] = _q_float(q, key)
    for key in ("card_max_attempts", "repeated_failure_threshold", "runaway_model_calls", "runaway_tool_calls"):
        if _q_str(q, key) not in (None, ""):
            out[key] = _q_int(q, key)
    return {k: v for k, v in out.items() if v is not None}


def _q_bool(q: dict[str, list[str]], key: str, default: bool = False) -> bool:
    val = _q_str(q, key)
    if val is None:
        return default
    return val.lower() in ("1", "true", "yes", "on")


class Handler(BaseHTTPRequestHandler):
    server_version = "swarmboard/" + __version__
    protocol_version = "HTTP/1.1"

    # -- logging ----------------------------------------------------------
    def log_message(self, fmt: str, *args: Any) -> None:
        if getattr(self.server, "quiet", False):
            return
        sys.stderr.write("%s - - [%s] %s\n" % (self.address_string(), self.log_date_time_string(), fmt % args))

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
        if not getattr(self.server, "cors_origin", None):
            self._send_json(405, {"error": {"code": "method_not_allowed", "message": "CORS is not enabled on this server"}})
            return
        self._send_bytes(204, b"", "text/plain", extra={"Access-Control-Allow-Methods": "GET, POST, PATCH, DELETE, OPTIONS"})

    # -- plumbing ---------------------------------------------------------
    def _conn(self) -> sqlite3.Connection:
        if getattr(self, "_db_conn", None) is None:
            self._db_conn = db.connect(self.server.db_path)
        return self._db_conn

    def _auth(self) -> sqlite3.Row:
        mode = getattr(self.server, "auth_mode", "none")
        if mode == "none":
            # Local single-trust-domain mode: identity is attribution via header/default actor.
            handle = (self.headers.get("X-Swarmboard-Actor") or getattr(self.server, "default_actor", "operator") or "operator").strip().lower()
            row = service._get_actor_by_handle(self._conn(), handle)
            if row is None:
                raise ApiError(401, "unknown_actor", f"actor '{handle}' does not exist")
            return row
        header = self.headers.get("Authorization") or ""
        token = None
        if header.lower().startswith("bearer "):
            token = header[7:].strip()
        return service.authenticate(self._conn(), token)

    def _read_body(self) -> bytes:
        length = self.headers.get("Content-Length")
        if not length:
            return b""
        try:
            n = int(length)
        except ValueError:
            raise ApiError(400, "invalid_content_length", "Content-Length must be an integer")
        if n < 0 or n > 25 * 1024 * 1024:
            raise ApiError(413, "payload_too_large", "request body must be <= 25 MiB")
        return self.rfile.read(n)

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
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type, X-Filename, X-Swarmboard-Actor")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PATCH, DELETE, OPTIONS")

    def _send_bytes(self, status: int, data: bytes, content_type: str, extra: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self._cors_headers()
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()
        if data:
            self.wfile.write(data)

    def _send_json(self, status: int, obj: Any) -> None:
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, data, "application/json; charset=utf-8", extra={"Cache-Control": "no-store"})

    def _handle(self, method: str) -> None:
        self._db_conn: sqlite3.Connection | None = None
        try:
            parsed = urlsplit(self.path)
            path = parsed.path
            if path.startswith("/api/") or path == "/api":
                self._handle_api(method, path, parse_qs(parsed.query, keep_blank_values=True))
            else:
                if method != "GET":
                    raise ApiError(405, "method_not_allowed", "static files are read-only")
                self._serve_static(path)
        except ApiError as exc:
            self._send_json(exc.status, exc.to_dict())
        except sqlite3.Error:
            traceback.print_exc()
            self._send_json(500, {"error": {"code": "database_error", "message": "internal database error"}})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:  # pragma: no cover - defensive
            traceback.print_exc()
            self._send_json(500, {"error": {"code": "internal_error", "message": "internal server error"}})
        finally:
            if self._db_conn is not None:
                self._db_conn.close()

    def _serve_static(self, path: str) -> None:
        rel = path.lstrip("/")
        if rel == "":
            rel = "index.html"
        base = os.path.realpath(STATIC_DIR)
        full = os.path.realpath(os.path.join(base, rel))
        if os.path.commonpath([base, full]) != base or not os.path.isfile(full):
            raise ApiError(404, "not_found", f"no such file: {path}")
        ext = os.path.splitext(full)[1].lower()
        with open(full, "rb") as fh:
            data = fh.read()
        self._send_bytes(200, data, CONTENT_TYPES.get(ext, "application/octet-stream"), extra={"Cache-Control": "no-cache"})

    # -- API routing ------------------------------------------------------
    def _handle_api(self, method: str, path: str, q: dict[str, list[str]]) -> None:
        conn = self._conn()

        if path == "/api/health" and method == "GET":
            return self._send_json(200, {"status": "ok", "service": "swarmboard", "version": __version__})

        if path == "/api/me" and method == "GET":
            actor = self._auth()
            return self._send_json(200, service.get_actor(conn, actor["id"]))

        if path == "/api/actors":
            actor = self._auth()
            if method == "GET":
                if actor["kind"] != "human":
                    raise ApiError(403, "forbidden", "only human actors can list actors")
                return self._send_json(200, {"actors": service.list_actors(conn)})
            if method == "POST":
                return self._send_json(201, service.create_actor_from_api(conn, actor, self._json()))

        m = re.match(r"^/api/actors/(\d+)/rotate$", path)
        if m and method == "POST":
            actor = self._auth()
            return self._send_json(200, service.rotate_actor_token_api(conn, actor, int(m.group(1))))

        m = re.match(r"^/api/actors/(\d+)/disable$", path)
        if m and method == "POST":
            actor = self._auth()
            return self._send_json(200, service.disable_actor_api(conn, actor, int(m.group(1))))

        if path == "/api/boards":
            actor = self._auth()
            if method == "GET":
                return self._send_json(200, {"boards": service.list_boards(conn)})
            if method == "POST":
                body = self._json()
                board = service.create_board(
                    conn,
                    actor,
                    name=body.get("name", ""),
                    slug=body.get("slug"),
                    description=body.get("description", ""),
                    parent_board_id=body.get("parent_board_id"),
                    parent_card_id=body.get("parent_card_id"),
                    columns=body.get("columns"),
                )
                return self._send_json(201, board)

        m = re.match(r"^/api/boards/(\d+)$", path)
        if m:
            board_id = int(m.group(1))
            actor = self._auth()
            if method == "GET":
                return self._send_json(200, service.get_board(conn, board_id))
            if method == "PATCH":
                return self._send_json(200, service.update_board(conn, actor, board_id, self._json()))

        m = re.match(r"^/api/boards/(\d+)/cards$", path)
        if m:
            board_id = int(m.group(1))
            actor = self._auth()
            if method == "GET":
                cards = service.list_cards(
                    conn,
                    board_id=board_id,
                    status=_q_str(q, "status"),
                    parent_card_id=_q_int(q, "parent"),
                    label=_q_str(q, "label"),
                    limit=_q_int(q, "limit", 200) or 200,
                    offset=_q_int(q, "offset", 0) or 0,
                )
                return self._send_json(200, {"cards": cards})
            if method == "POST":
                body = self._json()
                card = service.create_card(
                    conn,
                    actor,
                    board_id,
                    title=body.get("title", ""),
                    description=body.get("description", ""),
                    status=body.get("status"),
                    priority=body.get("priority", 0),
                    sort_key=body.get("sort_key"),
                    labels=body.get("labels"),
                    parent_card_id=body.get("parent_card_id"),
                    result_summary=body.get("result_summary"),
                )
                return self._send_json(201, card)

        if path == "/api/cards" and method == "GET":
            self._auth()
            ready_only = _q_bool(q, "ready", False)
            cards = service.list_cards(
                conn,
                board_id=_q_int(q, "board_id"),
                status=_q_str(q, "status"),
                parent_card_id=_q_int(q, "parent"),
                label=_q_str(q, "label"),
                limit=_q_int(q, "limit", 200) or 200,
                offset=_q_int(q, "offset", 0) or 0,
                ready_only=ready_only,
            )
            return self._send_json(200, {"cards": cards})

        if path == "/api/review" and method == "GET":
            self._auth()
            cards = service.review_queue(
                conn,
                board_id=_q_int(q, "board"),
                label=_q_str(q, "label"),
                limit=_q_int(q, "limit", 100) or 100,
                offset=_q_int(q, "offset", 0) or 0,
            )
            return self._send_json(200, {"cards": cards, "count": len(cards)})

        m = re.match(r"^/api/cards/(\d+)$", path)
        if m:
            card_id = int(m.group(1))
            actor = self._auth()
            if method == "GET":
                return self._send_json(200, service.get_card_detail(conn, card_id, event_limit=_q_int(q, "event_limit", 200) or 200))
            if method == "PATCH":
                return self._send_json(
                    200,
                    service.update_card(
                        conn, actor, card_id, self._json(), notify=getattr(self.server, "notify_webhook", None)
                    ),
                )

        m = re.match(r"^/api/cards/(\d+)/claim$", path)
        if m and method == "POST":
            actor = self._auth()
            body = self._json()
            lease = body.get("lease_seconds", 1800)
            return self._send_json(200, service.claim_card(conn, actor, int(m.group(1)), lease_seconds=lease))

        m = re.match(r"^/api/cards/(\d+)/heartbeat$", path)
        if m and method == "POST":
            actor = self._auth()
            body = self._json()
            return self._send_json(
                200,
                service.heartbeat_card(conn, actor, int(m.group(1)), body.get("claim_token", ""), lease_seconds=body.get("lease_seconds", 1800)),
            )

        m = re.match(r"^/api/cards/(\d+)/release$", path)
        if m and method == "POST":
            actor = self._auth()
            body = self._json()
            return self._send_json(200, service.release_card(conn, actor, int(m.group(1)), body.get("claim_token", "")))

        m = re.match(r"^/api/cards/(\d+)/comment$", path)
        if m and method == "POST":
            actor = self._auth()
            body = self._json()
            comment = service.add_comment(conn, actor, int(m.group(1)), body.get("body", ""), reply_to=body.get("reply_to"))
            return self._send_json(201, comment)

        m = re.match(r"^/api/cards/(\d+)/link$", path)
        if m and method == "POST":
            actor = self._auth()
            body = self._json()
            if body.get("to_card_id") is None or not body.get("kind"):
                raise ApiError(400, "invalid_link", "to_card_id and kind are required")
            link = service.add_link(conn, actor, int(m.group(1)), int(body["to_card_id"]), str(body["kind"]))
            return self._send_json(201, link)

        m = re.match(r"^/api/cards/(\d+)/events$", path)
        if m and method == "GET":
            self._auth()
            return self._send_json(200, {"events": service.list_events(conn, int(m.group(1)), limit=_q_int(q, "limit", 200) or 200)})

        m = re.match(r"^/api/cards/(\d+)/metrics$", path)
        if m and method == "GET":
            self._auth()
            return self._send_json(200, service.get_card_metrics(conn, int(m.group(1))))

        m = re.match(r"^/api/cards/(\d+)/context$", path)
        if m and method == "GET":
            self._auth()
            include_links = (_q_str(q, "include_links", "1") or "1").lower() not in ("0", "false", "no")
            return self._send_json(
                200,
                retrieval.build_context_pack(
                    conn,
                    int(m.group(1)),
                    budget_tokens=_q_int(q, "budget_tokens", retrieval.DEFAULT_BUDGET_TOKENS) or retrieval.DEFAULT_BUDGET_TOKENS,
                    q=_q_str(q, "q") or None,
                    include_links=include_links,
                    backend=_q_str(q, "backend"),
                ),
            )

        m = re.match(r"^/api/cards/(\d+)/verify$", path)
        if m and method == "POST":
            actor = self._auth()
            body = self._json()
            card = service.verify_card(conn, actor, int(m.group(1)), body.get("result", ""), body.get("evidence", ""))
            return self._send_json(200, card)

        m = re.match(r"^/api/cards/(\d+)/attempts$", path)
        if m and method == "POST":
            actor = self._auth()
            body = self._json()
            attempt = service.start_attempt(
                conn,
                actor,
                int(m.group(1)),
                runner=body.get("runner"),
                model=body.get("model"),
                session_id=body.get("session_id"),
                budget_seconds=body.get("budget_seconds"),
                max_steps=body.get("max_steps"),
            )
            return self._send_json(201, attempt)

        m = re.match(r"^/api/attempts/(\d+)/events$", path)
        if m and method == "POST":
            actor = self._auth()
            body = self._json()
            event = service.append_attempt_event(conn, actor, int(m.group(1)), body.get("type", ""), body.get("payload", {}))
            return self._send_json(201, event)

        m = re.match(r"^/api/attempts/(\d+)/artifacts$", path)
        if m and method == "POST":
            actor = self._auth()
            attempt_id = int(m.group(1))
            data = self._read_body()
            filename = _q_str(q, "filename") or self.headers.get("X-Filename") or "artifact.bin"
            content_type = self.headers.get("Content-Type") or _q_str(q, "content_type") or "application/octet-stream"
            kind = _q_str(q, "kind") or "file"
            artifact = service.upload_artifact(conn, actor, attempt_id, filename, content_type, data, self.server.storage_dir, kind=kind)
            return self._send_json(201, artifact)

        m = re.match(r"^/api/attempts/(\d+)/transcript$", path)
        if m and method == "POST":
            actor = self._auth()
            attempt_id = int(m.group(1))
            data = self._read_body()
            filename = _q_str(q, "filename") or f"attempt-{attempt_id}-transcript.jsonl"
            artifact = service.upload_artifact(
                conn, actor, attempt_id, filename, "application/x-ndjson", data, self.server.storage_dir, kind="transcript"
            )
            return self._send_json(201, artifact)

        m = re.match(r"^/api/attempts/(\d+)/transcript/preview$", path)
        if m and method == "GET":
            self._auth()
            return self._send_json(
                200,
                service.transcript_preview(
                    conn, int(m.group(1)), self.server.storage_dir, limit=_q_int(q, "limit", 200) or 200
                ),
            )

        m = re.match(r"^/api/attempts/(\d+)/summary/rebuild$", path)
        if m and method == "POST":
            self._auth()
            return self._send_json(200, service.rebuild_transcript_summary(conn, int(m.group(1)), self.server.storage_dir))

        m = re.match(r"^/api/attempts/(\d+)/finish$", path)
        if m and method == "POST":
            actor = self._auth()
            body = self._json()
            if "outcome" in body or "card_status" in body:
                raise ApiError(
                    400,
                    "invalid_fields",
                    "outcome/card_status are not supported; finishing an attempt moves succeeded cards to Review, and Done requires the verify endpoint",
                )
            result = service.finish_attempt(
                conn,
                actor,
                int(m.group(1)),
                status=body.get("status", ""),
                summary=body.get("summary"),
                result_summary=body.get("result_summary"),
                release=bool(body.get("release", True)),
                session_id=body.get("session_id"),
                steps=body.get("steps"),
                notify=getattr(self.server, "notify_webhook", None),
            )
            return self._send_json(200, result)

        m = re.match(r"^/api/artifacts/(\d+)$", path)
        if m and method == "GET":
            self._auth()
            return self._send_json(200, service.get_artifact(conn, int(m.group(1))))

        m = re.match(r"^/api/artifacts/(\d+)/download$", path)
        if m and method == "GET":
            self._auth()
            artifact, full = service.artifact_file(conn, int(m.group(1)), self.server.storage_dir)
            with open(full, "rb") as fh:
                data = fh.read()
            quoted = quote(artifact["filename"])
            disposition = f"attachment; filename=\"{quoted}\"; filename*=UTF-8''{quoted}"
            return self._send_bytes(
                200,
                data,
                artifact.get("content_type") or "application/octet-stream",
                extra={
                    "Content-Disposition": disposition,
                    "X-Content-Type-Options": "nosniff",
                    "X-Artifact-Sha256": artifact.get("sha256") or "",
                },
            )

        if path == "/api/search" and method == "GET":
            self._auth()
            result = service.search_query(
                conn,
                _q_str(q, "q", "") or "",
                kind=_q_str(q, "kind"),
                board_id=_q_int(q, "board"),
                limit=_q_int(q, "limit", 50) or 50,
                status=_q_str(q, "status"),
                label=_q_str(q, "label"),
                card_id=_q_int(q, "card"),
                offset=_q_int(q, "offset", 0) or 0,
            )
            return self._send_json(200, result)

        if path == "/api/reindex" and method == "POST":
            actor = self._auth()
            if actor["kind"] != "human":
                raise ApiError(403, "forbidden", "only human actors can trigger reindex via the API")
            return self._send_json(200, {"reindexed": service.reindex_fts(conn)})

        if path == "/api/retrieval/rebuild" and method == "POST":
            actor = self._auth()
            if actor["kind"] != "human":
                raise ApiError(403, "forbidden", "only human actors can trigger retrieval rebuild via the API")
            return self._send_json(200, {"rebuilt": retrieval.reindex_retrieval(conn, backend=_q_str(q, "backend"))})

        if path == "/api/retrieval/status" and method == "GET":
            self._auth()
            return self._send_json(200, retrieval.retrieval_status(conn))

        if path == "/api/retrieval/search" and method == "GET":
            self._auth()
            return self._send_json(
                200,
                {
                    "query": _q_str(q, "q", "") or "",
                    "mode": _q_str(q, "mode", "hybrid") or "hybrid",
                    "hits": retrieval.hybrid_search(
                        conn,
                        _q_str(q, "q", "") or "",
                        limit=_q_int(q, "limit", 10) or 10,
                        card_id=_q_int(q, "card"),
                        board_id=_q_int(q, "board"),
                        mode=_q_str(q, "mode", "hybrid") or "hybrid",
                        backend=_q_str(q, "backend"),
                    ),
                },
            )

        if path == "/api/stats" and method == "GET":
            self._auth()
            return self._send_json(200, service.get_stats(conn))

        if path == "/api/metrics" and method == "GET":
            self._auth()
            return self._send_json(200, service.get_metrics(conn, board_id=_q_int(q, "board")))

        if path == "/api/dashboard" and method == "GET":
            self._auth()
            include_alerts = (_q_str(q, "include_alerts", "1") or "1").lower() not in ("0", "false", "no")
            return self._send_json(
                200,
                monitoring.dashboard_metrics(
                    conn,
                    max_slots=_q_int(q, "max_slots", monitoring.DEFAULT_MAX_SLOTS) or monitoring.DEFAULT_MAX_SLOTS,
                    human_reserve=_q_int(q, "human_reserve", monitoring.DEFAULT_HUMAN_RESERVE)
                    if _q_int(q, "human_reserve", monitoring.DEFAULT_HUMAN_RESERVE) is not None
                    else monitoring.DEFAULT_HUMAN_RESERVE,
                    thresholds=_threshold_overrides(q),
                    include_alerts=include_alerts,
                ),
            )

        if path == "/api/alerts" and method == "GET":
            self._auth()
            thresholds = _threshold_overrides(q)
            alerts = monitoring.evaluate_alerts(conn, thresholds=thresholds)
            return self._send_json(
                200,
                {
                    "generated_at": db.now(),
                    "alerts": alerts,
                    "counts": monitoring._alert_counts(alerts),
                    "thresholds": {**monitoring.DEFAULT_THRESHOLDS, **thresholds},
                },
            )

        if path == "/api/metrics/prometheus" and method == "GET":
            self._auth()
            text = monitoring.prometheus_metrics(
                conn,
                max_slots=_q_int(q, "max_slots", monitoring.DEFAULT_MAX_SLOTS) or monitoring.DEFAULT_MAX_SLOTS,
                human_reserve=_q_int(q, "human_reserve", monitoring.DEFAULT_HUMAN_RESERVE)
                if _q_int(q, "human_reserve", monitoring.DEFAULT_HUMAN_RESERVE) is not None
                else monitoring.DEFAULT_HUMAN_RESERVE,
                thresholds=_threshold_overrides(q),
            )
            return self._send_bytes(200, text.encode("utf-8"), "text/plain; version=0.0.4; charset=utf-8")

        raise ApiError(404, "not_found", f"no API route for {method} {path}")
