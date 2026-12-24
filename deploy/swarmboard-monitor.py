#!/usr/bin/env python3
"""Lightweight health monitor for swarmboard (systemd timer friendly, stdlib only).

Checks the HTTP health endpoint, systemd service state, disk usage, and reads a stats
snapshot from the local SQLite DB (read-only, no admin token needed). Writes status.json
and sends an alert only on healthy <-> unhealthy transitions (plus recovery) if an ntfy
URL or generic webhook URL is configured (alerts are opt-in; no fleet defaults baked in).
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

HEALTH_URL = os.environ.get("SWARMBOARD_HEALTH_URL", "http://127.0.0.1:8765/api/health")
DB_PATH = os.environ.get("SWARMBOARD_DB", "/var/lib/swarmboard/swarmboard.db")
STATE_DIR = os.environ.get("SWARMBOARD_STATE_DIR", "/var/lib/swarmboard/monitor")
NTFY_URLS = [u.strip() for u in os.environ.get("SWARMBOARD_NTFY_URLS", "").split(",") if u.strip()]
WEBHOOK_URL = os.environ.get("SWARMBOARD_WEBHOOK_URL", "").strip()
DISK_PATHS = [p.strip() for p in os.environ.get("SWARMBOARD_DISK_PATHS", "/var/lib/swarmboard,/").split(",") if p.strip()]
DISK_WARN_PCT = float(os.environ.get("SWARMBOARD_DISK_WARN_PCT", "85"))
SERVICE = os.environ.get("SWARMBOARD_SERVICE", "swarmboard.service")
HOSTNAME = os.uname().nodename if hasattr(os, "uname") else "swarmboard"


def _get_json(url: str, timeout: float = 5.0) -> tuple[int, dict | None, float]:
    req = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")
    start = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            latency_ms = (time.monotonic() - start) * 1000.0
            try:
                data = json.loads(raw.decode("utf-8"))
            except ValueError:
                data = None
            return resp.status, data, latency_ms
    except urllib.error.HTTPError as exc:
        latency_ms = (time.monotonic() - start) * 1000.0
        try:
            data = json.loads(exc.read().decode("utf-8"))
        except Exception:
            data = None
        return exc.code, data, latency_ms


def _service_state() -> str:
    try:
        out = subprocess.run(["systemctl", "is-active", SERVICE], capture_output=True, text=True, timeout=5)
        return out.stdout.strip() or out.stderr.strip() or "unknown"
    except Exception as exc:  # pragma: no cover
        return f"error: {exc}"


def _disk_checks() -> list[dict]:
    checks = []
    for path in DISK_PATHS:
        try:
            usage = shutil.disk_usage(path)
            pct = round(usage.used / usage.total * 100.0, 1) if usage.total else 0.0
            checks.append({"path": path, "used_pct": pct, "free_bytes": usage.free, "total_bytes": usage.total, "ok": pct < DISK_WARN_PCT})
        except OSError as exc:
            checks.append({"path": path, "ok": False, "error": str(exc)})
    return checks


def _db_stats() -> tuple[dict | None, str | None]:
    if not os.path.isfile(DB_PATH):
        return None, f"database not found: {DB_PATH}"
    try:
        conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=5)
        try:
            now = time.time()
            cards_total = conn.execute("SELECT COUNT(*) FROM cards").fetchone()[0]
            by_status = {r[0]: r[1] for r in conn.execute("SELECT status, COUNT(*) FROM cards GROUP BY status").fetchall()}
            ready = conn.execute(
                """SELECT COUNT(*) FROM cards c
                   WHERE c.status IN ('Ready','In Progress')
                     AND (c.owner_id IS NULL OR c.lease_expires_at IS NULL OR c.lease_expires_at <= ?)
                     AND NOT EXISTS (SELECT 1 FROM card_links l JOIN cards b ON b.id=l.to_card_id
                                     WHERE l.from_card_id=c.id AND l.kind IN ('needs','blocked_by') AND b.status != 'Done')
                     AND NOT EXISTS (SELECT 1 FROM card_links l JOIN cards b ON b.id=l.from_card_id
                                     WHERE l.to_card_id=c.id AND l.kind='blocks' AND b.status != 'Done')""",
                (now,),
            ).fetchone()[0]
            active_claims = conn.execute(
                "SELECT COUNT(*) FROM cards WHERE owner_id IS NOT NULL AND lease_expires_at IS NOT NULL AND lease_expires_at > ?", (now,)
            ).fetchone()[0]
            active_attempts = conn.execute("SELECT COUNT(*) FROM attempts WHERE status='running'").fetchone()[0]
            attempts_total = conn.execute("SELECT COUNT(*) FROM attempts").fetchone()[0]
            tokens = conn.execute(
                "SELECT COALESCE(SUM(prompt_tokens),0), COALESCE(SUM(completion_tokens),0), COALESCE(SUM(cost_usd),0) FROM attempts"
            ).fetchone()
            artifacts = conn.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0]
            return {
                "cards_total": cards_total,
                "cards_by_status": by_status,
                "ready_queue": ready,
                "active_claims": active_claims,
                "active_attempts": active_attempts,
                "attempts_total": attempts_total,
                "tokens": {"prompt": tokens[0], "completion": tokens[1], "cost_usd": tokens[2]},
                "artifacts": artifacts,
            }, None
        finally:
            conn.close()
    except Exception as exc:
        return None, str(exc)


def _send_alert(title: str, message: str, priority: str = "default", tags: str | None = None) -> bool:
    sent = False
    body_text = message
    for url in NTFY_URLS:
        try:
            headers = {"X-Title": title, "Priority": priority}
            if tags:
                headers["Tags"] = tags
            req = urllib.request.Request(url, data=body_text.encode("utf-8"), headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=8) as resp:
                if 200 <= resp.status < 300:
                    sent = True
                    break
        except Exception:
            continue
    if WEBHOOK_URL:
        try:
            payload = json.dumps({"title": title, "message": message, "priority": priority, "tags": tags, "host": HOSTNAME}).encode("utf-8")
            req = urllib.request.Request(WEBHOOK_URL, data=payload, headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=8) as resp:
                if 200 <= resp.status < 300:
                    sent = True
        except Exception:
            pass
    return sent


def main() -> int:
    os.makedirs(STATE_DIR, exist_ok=True)
    now = time.time()
    checks: dict = {}

    health_ok = False
    health_info: dict | None = None
    health_error: str | None = None
    for attempt in range(3):
        try:
            status, data, latency_ms = _get_json(HEALTH_URL)
            health_ok = status == 200 and isinstance(data, dict) and data.get("status") == "ok"
            health_info = {"http_status": status, "latency_ms": round(latency_ms, 1), "body": data}
            if not health_ok:
                health_error = f"health returned HTTP {status}"
        except Exception as exc:
            health_error = str(exc)
        if health_ok:
            break
        if attempt < 2:
            time.sleep(1.0)
    checks["health"] = {"ok": health_ok, "info": health_info, "error": health_error}

    svc = _service_state()
    checks["service"] = {"name": SERVICE, "state": svc, "ok": svc == "active"}

    disk = _disk_checks()
    checks["disk"] = {"ok": all(d.get("ok") for d in disk), "mounts": disk}

    stats_summary, stats_error = _db_stats()
    checks["database"] = {"ok": stats_error is None, "path": DB_PATH, "error": stats_error}

    ok = health_ok and checks["service"]["ok"] and checks["disk"]["ok"] and checks["database"]["ok"]
    record = {
        "timestamp": now,
        "time": datetime.fromtimestamp(now, timezone.utc).isoformat(),
        "host": HOSTNAME,
        "ok": ok,
        "checks": checks,
        "stats": stats_summary,
    }
    status_path = os.path.join(STATE_DIR, "status.json")
    tmp_path = status_path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(record, fh, indent=2, sort_keys=True)
        fh.write("\n")
    os.replace(tmp_path, status_path)

    state_path = os.path.join(STATE_DIR, "state.json")
    previous_ok = None
    try:
        with open(state_path, "r", encoding="utf-8") as fh:
            previous_ok = json.load(fh).get("ok")
    except Exception:
        previous_ok = None

    if ok != previous_ok and (NTFY_URLS or WEBHOOK_URL):
        if not ok:
            reasons = []
            if not health_ok:
                reasons.append(f"health: {health_error}")
            if not checks["service"]["ok"]:
                reasons.append(f"service: {svc}")
            if not checks["disk"]["ok"]:
                bad = [f"{d['path']}={d.get('used_pct', '?')}%" for d in disk if not d.get("ok")]
                reasons.append("disk: " + ", ".join(bad))
            if not checks["database"]["ok"]:
                reasons.append(f"database: {stats_error}")
            _send_alert(f"{HOSTNAME}: swarmboard health check FAILED", "swarmboard monitor detected a problem: " + "; ".join(reasons), priority="high", tags="warning")
        elif previous_ok is False:
            _send_alert(f"{HOSTNAME}: swarmboard recovered", "swarmboard health check is passing again.", priority="default", tags="white_check_mark")
    if ok != previous_ok:
        with open(state_path, "w", encoding="utf-8") as fh:
            json.dump({"ok": ok, "time": now}, fh)
            fh.write("\n")

    summary = {
        "ok": ok,
        "health": health_ok,
        "service": svc,
        "database": checks["database"]["ok"],
        "disk": {d["path"]: d.get("used_pct") for d in disk},
        "stats": stats_summary,
    }
    print(json.dumps(summary, sort_keys=True))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
