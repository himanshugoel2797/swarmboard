#!/usr/bin/env python3
"""Lightweight health monitor for swarmboard (runs on the LXC via systemd timer).

Checks the HTTP health endpoint, systemd service state, disk usage, and (if a
token is available) snapshots /api/stats. Writes status.json and sends an ntfy
alert only on healthy <-> unhealthy transitions (plus recovery).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

HEALTH_URL = os.environ.get("SWARMBOARD_HEALTH_URL", "http://127.0.0.1/api/health")
STATS_URL = os.environ.get("SWARMBOARD_STATS_URL", "http://127.0.0.1/api/stats")
TOKEN_FILE = os.environ.get("SWARMBOARD_TOKEN_FILE", "/etc/swarmboard/monitor.token")
STATE_DIR = os.environ.get("SWARMBOARD_STATE_DIR", "/var/lib/swarmboard/monitor")
NTFY_URLS = [
    u.strip()
    for u in os.environ.get(
        "SWARMBOARD_NTFY_URLS", "http://10.43.0.121:8080/ai_agent,https://ntfy.tenshipp.dev/ai_agent"
    ).split(",")
    if u.strip()
]
DISK_PATHS = [p.strip() for p in os.environ.get("SWARMBOARD_DISK_PATHS", "/var/lib/swarmboard,/").split(",") if p.strip()]
DISK_WARN_PCT = float(os.environ.get("SWARMBOARD_DISK_WARN_PCT", "85"))
SERVICE = os.environ.get("SWARMBOARD_SERVICE", "swarmboard.service")
HOSTNAME = os.uname().nodename if hasattr(os, "uname") else "swarmboard"


def _read_token() -> str | None:
    try:
        with open(TOKEN_FILE, "r", encoding="utf-8") as fh:
            token = fh.read().strip()
            return token or None
    except OSError:
        return None


def _get_json(url: str, token: str | None = None, timeout: float = 5.0) -> tuple[int, dict | None, float]:
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(url, headers=headers, method="GET")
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
            checks.append(
                {
                    "path": path,
                    "used_pct": pct,
                    "free_bytes": usage.free,
                    "total_bytes": usage.total,
                    "ok": pct < DISK_WARN_PCT,
                }
            )
        except OSError as exc:
            checks.append({"path": path, "ok": False, "error": str(exc)})
    return checks


def _ntfy(title: str, message: str, priority: str = "default", tags: str | None = None) -> bool:
    body = message.encode("utf-8")
    for url in NTFY_URLS:
        try:
            headers = {"X-Title": title, "Priority": priority}
            if tags:
                headers["Tags"] = tags
            req = urllib.request.Request(url, data=body, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=8) as resp:
                if 200 <= resp.status < 300:
                    return True
        except Exception:
            continue
    return False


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

    stats_summary = None
    token = _read_token()
    if health_ok and token:
        try:
            status, data, _ = _get_json(STATS_URL, token=token)
            if status == 200 and isinstance(data, dict):
                stats_summary = {
                    "cards_total": data.get("cards_total"),
                    "ready_queue": data.get("ready_queue"),
                    "active_claims": data.get("active_claims"),
                    "active_attempts": data.get("active_attempts"),
                    "attempts_total": data.get("attempts_total"),
                    "tokens": data.get("tokens"),
                    "artifacts": data.get("artifacts"),
                }
        except Exception:
            stats_summary = None

    ok = health_ok and checks["service"]["ok"] and checks["disk"]["ok"]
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

    # Track transitions for alerting.
    state_path = os.path.join(STATE_DIR, "state.json")
    previous_ok = None
    try:
        with open(state_path, "r", encoding="utf-8") as fh:
            previous_ok = json.load(fh).get("ok")
    except Exception:
        previous_ok = None

    if ok != previous_ok:
        if not ok:
            reasons = []
            if not health_ok:
                reasons.append(f"health: {health_error}")
            if not checks["service"]["ok"]:
                reasons.append(f"service: {svc}")
            if not checks["disk"]["ok"]:
                bad = [f"{d['path']}={d.get('used_pct', '?')}%" for d in disk if not d.get("ok")]
                reasons.append("disk: " + ", ".join(bad))
            _ntfy(
                f"{HOSTNAME}: swarmboard health check FAILED",
                "swarmboard monitor detected a problem: " + "; ".join(reasons),
                priority="high",
                tags="warning",
            )
        elif previous_ok is False:
            _ntfy(
                f"{HOSTNAME}: swarmboard recovered",
                "swarmboard health check is passing again.",
                priority="default",
                tags="white_check_mark",
            )
        with open(state_path, "w", encoding="utf-8") as fh:
            json.dump({"ok": ok, "time": now}, fh)
            fh.write("\n")

    summary = {
        "ok": ok,
        "health": health_ok,
        "service": svc,
        "disk": {d["path"]: d.get("used_pct") for d in disk},
        "stats": stats_summary,
    }
    print(json.dumps(summary, sort_keys=True))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
