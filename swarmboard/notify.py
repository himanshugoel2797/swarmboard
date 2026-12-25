"""High-severity attention notifications via ntfy (opt-in per project with notify='ntfy').

Digest rules:
- only high-severity, notifiable attention kinds (blocked/quarantined card, budget exhausted,
  integration problem: conflict/protected_path_violation/failed)
- only projects with notify='ntfy'
- acknowledged items are not notified
- dedupe per attention item key (notifications.key UNIQUE); sent rows are never re-sent
- global rate limits: min_interval_seconds between attempts and max_per_hour sent per hour

Never includes secrets/tokens/prompts: title/body are built only from attention metadata
(kind, card/project title, detail) and scrubbed/truncated. Title format follows AGENTS.md:
"<host>: <short summary>". HTTP POST via urllib to <ntfy_url>/<topic>.
"""

from __future__ import annotations

import re
import socket
import sqlite3
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from . import config as config_mod, db, service

NOTIFIABLE_KINDS = ("blocked_card", "project_budget_exhausted", "integration_problem")
_SECRET_RE = re.compile(
    r"(?i)\b[\w-]*(?:token|secret|password|passwd|api[_-]?key|authorization|bearer)[\w-]*\s*[:=]\s*\S+"
)


def _safe_text(value: Any, limit: int = 500) -> str:
    text = " ".join(str(value or "").split())
    text = _SECRET_RE.sub("[REDACTED]", text)
    return text[:limit]


def _notifications_cfg(cfg: dict[str, Any] | None) -> dict[str, Any]:
    merged = dict(config_mod.DEFAULTS.get("notifications") or {})
    merged.update(((cfg or {}).get("notifications") or {}))
    return merged


def _host(ncfg: dict[str, Any]) -> str:
    return _safe_text(ncfg.get("host") or socket.gethostname() or "swarmboard", 60) or "swarmboard"


def _post_ntfy(ntfy_url: str, topic: str, title: str, body: str, *, timeout: float = 10.0) -> int:
    url = ntfy_url.rstrip("/") + "/" + urllib.parse.quote(str(topic or "ai_agent").strip("/"), safe="")
    headers = {
        "X-Title": _safe_text(title, 200),
        "Priority": "high",
        "Tags": "warning",
        "Content-Type": "text/plain; charset=utf-8",
    }
    req = urllib.request.Request(url, data=str(body or "").encode("utf-8"), headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=max(0.5, float(timeout))) as resp:  # noqa: S310 - configured ntfy URL
        status = int(getattr(resp, "status", 200) or 200)
        resp.read(256)
    if status >= 400:
        raise RuntimeError(f"ntfy returned HTTP {status}")
    return status


def compute_attention_digest(conn: sqlite3.Connection) -> dict[str, Any]:
    """Eligible high-severity attention items in notify='ntfy' projects (excludes acknowledged/deduped? no, dedupe is send-time)."""
    att = service.get_attention(conn)
    projects = {int(r["id"]): dict(r) for r in conn.execute("SELECT * FROM projects").fetchall()}
    items: list[dict[str, Any]] = []
    for it in att.get("items") or []:
        if it.get("acked"):
            continue
        if str(it.get("severity") or "") != "high":
            continue
        kind = str(it.get("type") or "")
        if kind not in NOTIFIABLE_KINDS:
            continue
        pid = it.get("project_id")
        if pid is None:
            continue
        proj = projects.get(int(pid))
        if not proj or str(proj.get("notify") or "none") != "ntfy":
            continue
        key = str(it.get("key") or service.attention_key(it))
        proj_name = _safe_text(proj.get("name") or f"project {pid}", 80)
        short = _safe_text(f"{kind.replace('_', ' ')}: {it.get('title') or ''}".strip(), 120)
        detail = _safe_text(it.get("detail") or "", 300)
        body = _safe_text(f"{it.get('title') or ''}\n{detail}\n(project: {proj_name}; item: {key})", 600)
        items.append(
            {
                "key": key,
                "project_id": int(pid),
                "card_id": int(it["card_id"]) if it.get("card_id") is not None else None,
                "kind": kind,
                "title": short,
                "body": body,
                "project_name": proj_name,
                "detail": detail,
                "severity": "high",
            }
        )
    return {"generated_at": db.now(), "count": len(items), "items": items}


def _upsert_pending(conn: sqlite3.Connection, item: dict[str, Any], title: str, body: str, now: float) -> None:
    with db.transaction(conn):
        conn.execute(
            """INSERT INTO notifications (key, project_id, card_id, kind, title, body, sent_at, status, error, created_at)
               VALUES (?,?,?,?,?,?,NULL,'pending',NULL,?)
               ON CONFLICT(key) DO UPDATE SET
                 project_id=excluded.project_id, card_id=excluded.card_id, kind=excluded.kind,
                 title=excluded.title, body=excluded.body, status='pending', error=NULL""",
            (item["key"], item.get("project_id"), item.get("card_id"), item["kind"], title, body, now),
        )


def _mark_sent(conn: sqlite3.Connection, key: str, now: float) -> None:
    with db.transaction(conn):
        conn.execute("UPDATE notifications SET status='sent', sent_at=?, error=NULL WHERE key=?", (now, key))


def _mark_failed(conn: sqlite3.Connection, key: str, now: float, error: str) -> None:
    with db.transaction(conn):
        conn.execute("UPDATE notifications SET status='failed', sent_at=?, error=? WHERE key=?", (now, error[:300], key))


def send_pending_notifications(
    conn: sqlite3.Connection,
    cfg: dict[str, Any] | None,
    *,
    dry_run: bool = False,
    now: float | None = None,
) -> dict[str, Any]:
    """Send eligible attention notifications to ntfy with dedupe + rate limiting. Never raises on delivery failure."""
    ncfg = _notifications_cfg(cfg)
    enabled = bool(ncfg.get("enabled", False))
    ntfy_url = str(ncfg.get("ntfy_url") or "").strip().rstrip("/")
    topic = str(ncfg.get("topic") or "ai_agent").strip().strip("/") or "ai_agent"
    min_interval = max(0.0, float(ncfg.get("min_interval_seconds", 300) or 0))
    try:
        max_per_hour = max(0, int(ncfg.get("max_per_hour", 10)))
    except (TypeError, ValueError):
        max_per_hour = 10
    timeout = float(ncfg.get("timeout_seconds", 10) or 10)
    host = _host(ncfg)
    ts = db.now() if now is None else float(now)
    digest = compute_attention_digest(conn)
    out: dict[str, Any] = {
        "enabled": enabled,
        "configured": bool(ntfy_url),
        "dry_run": bool(dry_run),
        "eligible": len(digest["items"]),
        "sent": 0,
        "deduped": 0,
        "rate_limited": 0,
        "failed": 0,
        "skipped": 0,
        "items": [],
    }
    if not enabled or not ntfy_url:
        out["skipped"] = len(digest["items"])
        out["reason"] = "notifications disabled" if not enabled else "notifications.ntfy_url is not configured"
        return out

    last_row = conn.execute("SELECT MAX(sent_at) AS m FROM notifications WHERE sent_at IS NOT NULL").fetchone()
    last_attempt = float(last_row["m"]) if last_row is not None and last_row["m"] is not None else None
    sent_hour_row = conn.execute(
        "SELECT COUNT(*) AS n FROM notifications WHERE status='sent' AND sent_at IS NOT NULL AND sent_at >= ?", (ts - 3600.0,)
    ).fetchone()
    sent_hour = int(sent_hour_row["n"]) if sent_hour_row is not None else 0
    remaining = max(0, max_per_hour - sent_hour)

    for item in digest["items"]:
        existing = conn.execute("SELECT status FROM notifications WHERE key=?", (item["key"],)).fetchone()
        if existing is not None and str(existing["status"]) == "sent":
            out["deduped"] += 1
            continue
        if remaining <= 0:
            out["rate_limited"] += 1
            continue
        if last_attempt is not None and min_interval > 0 and (ts - last_attempt) < min_interval:
            out["rate_limited"] += 1
            continue
        title = _safe_text(f"{host}: {item['title']}", 200)
        body = _safe_text(item["body"], 800)
        if dry_run:
            out["items"].append({"key": item["key"], "kind": item["kind"], "title": title, "status": "would_send"})
            out["sent"] += 1
            remaining -= 1
            last_attempt = ts
            continue
        _upsert_pending(conn, item, title, body, ts)
        try:
            _post_ntfy(ntfy_url, topic, title, body, timeout=timeout)
            _mark_sent(conn, item["key"], ts)
            out["sent"] += 1
            out["items"].append({"key": item["key"], "kind": item["kind"], "title": title, "status": "sent"})
        except Exception as exc:  # noqa: BLE001 - delivery failure must not break dispatcher/CLI
            _mark_failed(conn, item["key"], ts, f"{type(exc).__name__}: {exc}")
            out["failed"] += 1
            out["items"].append({"key": item["key"], "kind": item["kind"], "title": title, "status": "failed", "error": f"{type(exc).__name__}: {str(exc)[:200]}"})
        remaining -= 1
        last_attempt = ts
    out["remaining_hourly"] = remaining
    return out


def send_test_notification(conn: sqlite3.Connection, cfg: dict[str, Any] | None, *, actor_handle: str | None = None) -> dict[str, Any]:
    """Send a human-triggered test notification (no DB row, no secrets)."""
    ncfg = _notifications_cfg(cfg)
    ntfy_url = str(ncfg.get("ntfy_url") or "").strip().rstrip("/")
    if not ntfy_url:
        raise service.ApiError(400, "notifications_not_configured", "notifications.ntfy_url is not configured")
    topic = str(ncfg.get("topic") or "ai_agent").strip().strip("/") or "ai_agent"
    title = _safe_text(f"{_host(ncfg)}: swarmboard test notification", 200)
    body = "Test notification from swarmboard" + (f" (requested by {_safe_text(actor_handle, 60)})" if actor_handle else "")
    try:
        status = _post_ntfy(ntfy_url, topic, title, body, timeout=float(ncfg.get("timeout_seconds", 10) or 10))
    except Exception as exc:  # noqa: BLE001
        raise service.ApiError(502, "notification_failed", f"ntfy POST failed: {type(exc).__name__}: {str(exc)[:200]}")
    return {"sent": True, "status": status, "topic": topic, "title": title}
