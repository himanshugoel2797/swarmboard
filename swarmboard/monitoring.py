"""Derived monitoring metrics, alert rules and Prometheus exposition for swarmboard.

Everything here is derived from the durable ledger (cards, claims/leases, attempts,
events, artifacts) and is rebuildable/stateless. No external metrics stack is
required; the optional Prometheus endpoint is plain text, and alerts can be
pushed to an optional webhook by `swarmboard monitor` with per-alert cooldown.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any, Callable

from . import db

DEFAULT_MAX_SLOTS = 16
DEFAULT_HUMAN_RESERVE = 2
DEFAULT_THRESHOLDS: dict[str, Any] = {
    "stuck_card_minutes": 60.0,
    "lease_expiring_seconds": 300.0,
    "over_budget_grace_seconds": 0.0,
    "card_cost_usd": 5.0,
    "card_max_attempts": 5,
    "repeated_failure_threshold": 3,
    "runaway_minutes": 180.0,
    "runaway_model_calls": 100,
    "runaway_tool_calls": 500,
}
RETRYABLE_STATUSES = ("failed", "preempted")
FINISHED_STATUSES = ("succeeded", "failed", "cancelled", "preempted")
SEVERITY_ORDER = {"critical": 0, "warning": 1, "info": 2}


def _merge_thresholds(overrides: dict[str, Any] | None) -> dict[str, Any]:
    out = dict(DEFAULT_THRESHOLDS)
    if overrides:
        for k, v in overrides.items():
            if k in out and v is not None:
                out[k] = v
    return out


def _card_role(labels_raw: Any) -> str:
    labels = db.json_load(labels_raw, []) if not isinstance(labels_raw, list) else labels_raw
    for label in labels or []:
        if isinstance(label, str) and label.startswith("role:"):
            role = label.split(":", 1)[1].strip()
            if role:
                return role
    return "general"


def _bucket_label(ts: float, kind: str) -> tuple[float, str]:
    dt = datetime.fromtimestamp(float(ts), tz=timezone.utc)
    if kind == "hour":
        start = dt.replace(minute=0, second=0, microsecond=0)
        return start.timestamp(), start.strftime("%Y-%m-%dT%H:00Z")
    start = dt.replace(hour=0, minute=0, second=0, microsecond=0)
    return start.timestamp(), start.strftime("%Y-%m-%d")


def _duration_stats(durations: list[float]) -> dict[str, Any]:
    if not durations:
        return {"count": 0, "total": 0.0, "avg": None, "max": None}
    ordered = sorted(durations)
    return {
        "count": len(ordered),
        "total": sum(ordered),
        "avg": sum(ordered) / len(ordered),
        "max": ordered[-1],
        "p50": ordered[len(ordered) // 2],
        "p95": ordered[min(len(ordered) - 1, int(len(ordered) * 0.95))],
    }


def _ready_queue_count(conn: sqlite3.Connection, now: float) -> int:
    row = conn.execute(
        """SELECT COUNT(*) AS n FROM cards c
           WHERE c.status IN ('Ready','In Progress')
             AND (c.owner_id IS NULL OR c.lease_expires_at IS NULL OR c.lease_expires_at <= ?)
             AND NOT EXISTS (SELECT 1 FROM card_links l JOIN cards b ON b.id=l.to_card_id
                             WHERE l.from_card_id=c.id AND l.kind IN ('needs','blocked_by') AND b.status != 'Done')
             AND NOT EXISTS (SELECT 1 FROM card_links l JOIN cards b ON b.id=l.from_card_id
                             WHERE l.to_card_id=c.id AND l.kind='blocks' AND b.status != 'Done')""",
        (now,),
    ).fetchone()
    return int(row["n"])


def _event_counts_by_attempt(conn: sqlite3.Connection) -> dict[int, dict[str, int]]:
    counts: dict[int, dict[str, int]] = {}
    rows = conn.execute(
        "SELECT attempt_id, type, COUNT(*) AS n FROM events WHERE attempt_id IS NOT NULL GROUP BY attempt_id, type"
    ).fetchall()
    for r in rows:
        counts.setdefault(int(r["attempt_id"]), {})[str(r["type"])] = int(r["n"])
    return counts


def _empty_bucket(label: str, start: float) -> dict[str, Any]:
    return {
        "bucket": label,
        "bucket_start": start,
        "attempts": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "cost_usd": 0.0,
    }


def dashboard_metrics(
    conn: sqlite3.Connection,
    *,
    now: float | None = None,
    max_slots: int = DEFAULT_MAX_SLOTS,
    human_reserve: int = DEFAULT_HUMAN_RESERVE,
    thresholds: dict[str, Any] | None = None,
    include_alerts: bool = True,
) -> dict[str, Any]:
    """Compute the full monitoring dashboard payload from the ledger."""
    now = float(now if now is not None else db.now())
    th = _merge_thresholds(thresholds)
    max_slots = max(1, int(max_slots))
    human_reserve = max(0, int(human_reserve))
    swarm_budget = max(0, max_slots - human_reserve)

    # --- cards / boards / WIP
    boards = conn.execute("SELECT id, name, slug FROM boards ORDER BY id").fetchall()
    cards = conn.execute(
        """SELECT c.*, b.name AS board_name FROM cards c JOIN boards b ON b.id=c.board_id ORDER BY c.id"""
    ).fetchall()
    cards_by_status: dict[str, int] = {}
    by_board: list[dict[str, Any]] = []
    board_map: dict[int, dict[str, Any]] = {}
    for b in boards:
        entry = {
            "board_id": int(b["id"]),
            "name": b["name"],
            "slug": b["slug"],
            "total": 0,
            "wip": 0,
            "in_review": 0,
            "by_status": {},
        }
        by_board.append(entry)
        board_map[int(b["id"])] = entry
    wip_cards: list[dict[str, Any]] = []
    for c in cards:
        status = str(c["status"])
        cards_by_status[status] = cards_by_status.get(status, 0) + 1
        entry = board_map.get(int(c["board_id"]))
        if entry is not None:
            entry["total"] += 1
            entry["by_status"][status] = entry["by_status"].get(status, 0) + 1
            if status == "In Progress":
                entry["wip"] += 1
            if status == "Review":
                entry["in_review"] += 1
        if status == "In Progress":
            wip_cards.append(
                {
                    "card_id": int(c["id"]),
                    "title": c["title"],
                    "board_id": int(c["board_id"]),
                    "owner_id": c["owner_id"],
                    "lease_expires_at": c["lease_expires_at"],
                    "updated_at": c["updated_at"],
                }
            )

    # --- claims / leases
    active_leases: list[dict[str, Any]] = []
    expired_claims = 0
    expiring_soon = 0
    lease_window = float(th["lease_expiring_seconds"])
    for c in cards:
        if c["owner_id"] is None or c["lease_expires_at"] is None:
            continue
        expires = float(c["lease_expires_at"])
        if expires > now:
            remaining = expires - now
            owner = conn.execute("SELECT handle, display_name FROM actors WHERE id=?", (int(c["owner_id"]),)).fetchone()
            entry = {
                "card_id": int(c["id"]),
                "title": c["title"],
                "board_id": int(c["board_id"]),
                "status": c["status"],
                "owner_id": int(c["owner_id"]),
                "owner": owner["handle"] if owner else None,
                "lease_expires_at": expires,
                "seconds_remaining": remaining,
                "expiring_soon": remaining <= lease_window,
            }
            active_leases.append(entry)
            if remaining <= lease_window:
                expiring_soon += 1
        else:
            expired_claims += 1
    active_leases.sort(key=lambda x: x["lease_expires_at"])

    # --- attempts
    attempts = conn.execute(
        """SELECT a.*, c.title AS card_title, c.board_id AS board_id, c.labels AS card_labels, c.status AS card_status,
                  ac.handle AS actor_handle
           FROM attempts a JOIN cards c ON c.id=a.card_id LEFT JOIN actors ac ON ac.id=a.actor_id
           ORDER BY a.id"""
    ).fetchall()
    event_counts = _event_counts_by_attempt(conn)
    attempts_by_status: dict[str, int] = {}
    running_attempts: list[dict[str, Any]] = []
    durations: list[float] = []
    prompt_total = completion_total = 0
    cost_total = 0.0
    by_runner: dict[str, dict[str, Any]] = {}
    by_model: dict[str, dict[str, Any]] = {}
    by_role: dict[str, dict[str, Any]] = {}
    attempt_count_by_card: dict[int, int] = {}
    retryable_by_card: dict[int, list[sqlite3.Row]] = {}
    card_cost: dict[int, float] = {}
    card_titles: dict[int, str] = {}

    hour_now = int(now // 3600) * 3600
    day_now = int(now // 86400) * 86400
    hourly = []
    for i in range(23, -1, -1):
        start = hour_now - i * 3600
        hourly.append(_empty_bucket(datetime.fromtimestamp(start, tz=timezone.utc).strftime("%Y-%m-%dT%H:00Z"), start))
    hourly_index = {int(b["bucket_start"]): b for b in hourly}
    daily = []
    for i in range(6, -1, -1):
        start = day_now - i * 86400
        daily.append(_empty_bucket(datetime.fromtimestamp(start, tz=timezone.utc).strftime("%Y-%m-%d"), start))
    daily_index = {int(b["bucket_start"]): b for b in daily}

    def _agg_bucket(table: dict[str, dict[str, Any]], key: str) -> dict[str, Any]:
        if key not in table:
            table[key] = {
                "attempts": 0,
                "succeeded": 0,
                "failed": 0,
                "preempted": 0,
                "by_status": {},
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "cost_usd": 0.0,
            }
        return table[key]

    for a in attempts:
        aid = int(a["id"])
        cid = int(a["card_id"])
        status = str(a["status"] or "unknown")
        attempts_by_status[status] = attempts_by_status.get(status, 0) + 1
        pt = int(a["prompt_tokens"] or 0)
        ct = int(a["completion_tokens"] or 0)
        cost = float(a["cost_usd"] or 0.0)
        prompt_total += pt
        completion_total += ct
        cost_total += cost
        attempt_count_by_card[cid] = attempt_count_by_card.get(cid, 0) + 1
        card_cost[cid] = card_cost.get(cid, 0.0) + cost
        card_titles[cid] = a["card_title"]
        role = _card_role(a["card_labels"])
        for table, key in (
            (by_runner, str(a["runner"]) if a["runner"] else "(unset)"),
            (by_model, str(a["model"]) if a["model"] else "(unset)"),
            (by_role, role),
        ):
            b = _agg_bucket(table, key)
            b["attempts"] += 1
            b["by_status"][status] = b["by_status"].get(status, 0) + 1
            b["prompt_tokens"] += pt
            b["completion_tokens"] += ct
            b["cost_usd"] += cost
            if status == "succeeded":
                b["succeeded"] += 1
            elif status == "failed":
                b["failed"] += 1
            elif status == "preempted":
                b["preempted"] += 1

        # throughput buckets (by attempt start time)
        start_ts = float(a["started_at"])
        for index, span in ((hourly_index, 3600), (daily_index, 86400)):
            key_ts = int(start_ts // span) * span
            if key_ts in index:
                b = index[key_ts]
                b["attempts"] += 1
                b["prompt_tokens"] += pt
                b["completion_tokens"] += ct
                b["cost_usd"] += cost

        ev = event_counts.get(aid, {})
        if status == "running":
            started = float(a["started_at"])
            elapsed = max(0.0, now - started)
            budget = a["budget_seconds"]
            max_steps = a["max_steps"]
            running_attempts.append(
                {
                    "attempt_id": aid,
                    "card_id": cid,
                    "card_title": a["card_title"],
                    "board_id": a["board_id"],
                    "runner": a["runner"],
                    "model": a["model"],
                    "actor": a["actor_handle"],
                    "session_id": a["session_id"],
                    "started_at": started,
                    "elapsed_seconds": elapsed,
                    "budget_seconds": budget,
                    "budget_remaining_seconds": (float(budget) - elapsed) if budget is not None else None,
                    "max_steps": max_steps,
                    "steps": a["steps"],
                    "prompt_tokens": pt,
                    "completion_tokens": ct,
                    "cost_usd": cost,
                    "model_calls": ev.get("model_call", 0),
                    "tool_calls": ev.get("tool_call", 0),
                    "event_count": sum(ev.values()),
                }
            )
        else:
            if a["ended_at"] is not None:
                d = float(a["ended_at"]) - float(a["started_at"])
                if d >= 0:
                    durations.append(d)
            if status in RETRYABLE_STATUSES:
                retryable_by_card.setdefault(cid, []).append(a)

    # --- failures / retries / preemption
    finished_count = sum(1 for a in attempts if a["status"] in FINISHED_STATUSES)
    failed_count = sum(1 for a in attempts if a["status"] == "failed")
    preempted_count = sum(1 for a in attempts if a["status"] == "preempted")
    cancelled_count = sum(1 for a in attempts if a["status"] == "cancelled")
    retryable_count = failed_count + preempted_count
    retry_attempts = sum(max(0, len(v) - 1) for v in retryable_by_card.values())
    retried_cards = sum(1 for v in retryable_by_card.values() if len(v) > 1)
    recent_failures: list[dict[str, Any]] = []
    for a in sorted(attempts, key=lambda r: float(r["ended_at"] or r["started_at"]), reverse=True):
        if a["status"] not in ("failed", "preempted", "cancelled"):
            continue
        cid = int(a["card_id"])
        recent_failures.append(
            {
                "attempt_id": int(a["id"]),
                "card_id": cid,
                "card_title": a["card_title"],
                "status": a["status"],
                "runner": a["runner"],
                "model": a["model"],
                "summary": a["summary"],
                "started_at": a["started_at"],
                "ended_at": a["ended_at"],
                "retryable_attempts_on_card": len(retryable_by_card.get(cid, [])),
            }
        )
        if len(recent_failures) >= 20:
            break
    # human preemptions: attempt_finished events with status=preempted by a human actor
    # plus any explicit preemption events; attempts ended preempted by a human are counted once.
    preempt_events = conn.execute(
        """SELECT e.id, e.card_id, e.attempt_id, e.type, e.payload, e.created_at, a.kind AS actor_kind, a.handle AS actor_handle
           FROM events e LEFT JOIN actors a ON a.id=e.actor_id
           WHERE lower(e.type) LIKE '%preempt%'
              OR (e.type='attempt_finished' AND e.payload LIKE '%"status": "preempted"%')
              OR (e.type='attempt_finished' AND e.payload LIKE '%"status":"preempted"%')
           ORDER BY e.id DESC LIMIT 100"""
    ).fetchall()
    human_preemptions = 0
    preemption_events: list[dict[str, Any]] = []
    for ev in preempt_events:
        try:
            payload = json.loads(ev["payload"] or "{}")
        except ValueError:
            payload = {}
        is_human = ev["actor_kind"] == "human" or str(payload.get("source") or "") == "human"
        if ev["type"] == "attempt_finished" and payload.get("status") != "preempted":
            continue
        if is_human:
            human_preemptions += 1
        preemption_events.append(
            {
                "event_id": int(ev["id"]),
                "type": ev["type"],
                "card_id": ev["card_id"],
                "attempt_id": ev["attempt_id"],
                "actor": ev["actor_handle"],
                "human": is_human,
                "created_at": ev["created_at"],
            }
        )
    if human_preemptions == 0:
        # fall back to attempts preempted by a human actor (e.g. preemption recorded only on the attempt)
        human_preemptions = int(
            conn.execute(
                """SELECT COUNT(DISTINCT a.id) AS n FROM attempts a JOIN actors ac ON ac.id=a.actor_id
                   WHERE a.status='preempted' AND ac.kind='human'"""
            ).fetchone()["n"]
        )

    # --- verification
    verified = int(conn.execute("SELECT COUNT(*) AS n FROM cards WHERE verification_result='verified'").fetchone()["n"])
    disputed = int(conn.execute("SELECT COUNT(*) AS n FROM cards WHERE verification_result='disputed'").fetchone()["n"])
    in_review = int(cards_by_status.get("Review", 0))
    review_ages = [
        max(0.0, now - float(r["review_entered_at"]))
        for r in conn.execute(
            "SELECT review_entered_at FROM cards WHERE status='Review' AND review_entered_at IS NOT NULL"
        ).fetchall()
    ]
    verification_total = verified + disputed

    # --- slots
    active_claims = len(active_leases)
    running_count = len(running_attempts)
    active_slots = max(active_claims, running_count)
    free_slots = max(0, swarm_budget - active_slots)
    utilization = (active_slots / swarm_budget) if swarm_budget > 0 else None

    dashboard: dict[str, Any] = {
        "generated_at": now,
        "cards": {
            "total": len(cards),
            "wip": cards_by_status.get("In Progress", 0),
            "in_review": in_review,
            "by_status": cards_by_status,
            "by_board": by_board,
            "wip_cards": wip_cards,
        },
        "queue": {
            "ready": _ready_queue_count(conn, now),
            "review": in_review,
            "backlog": cards_by_status.get("Backlog", 0),
        },
        "claims": {
            "active": active_claims,
            "expiring_soon": expiring_soon,
            "expired": expired_claims,
            "active_leases": active_leases,
        },
        "attempts": {
            "total": len(attempts),
            "running": running_count,
            "by_status": attempts_by_status,
            "running_attempts": sorted(running_attempts, key=lambda x: x["started_at"]),
            "duration_seconds": _duration_stats(durations),
        },
        "slots": {
            "max_slots": max_slots,
            "human_reserve": human_reserve,
            "swarm_budget": swarm_budget,
            "active_slots": active_slots,
            "free_slots": free_slots,
            "utilization": utilization,
        },
        "tokens": {
            "prompt": prompt_total,
            "completion": completion_total,
            "total": prompt_total + completion_total,
            "cost_usd": cost_total,
        },
        "throughput": {
            "hourly": hourly,
            "daily": daily,
        },
        "by_runner": by_runner,
        "by_model": by_model,
        "by_role": by_role,
        "failures": {
            "finished_attempts": finished_count,
            "failed": failed_count,
            "preempted": preempted_count,
            "cancelled": cancelled_count,
            "failure_rate": (retryable_count / finished_count) if finished_count else None,
            "retry_attempts": retry_attempts,
            "retried_cards": retried_cards,
            "retry_rate": (retried_cards / len(attempt_count_by_card)) if attempt_count_by_card else None,
            "repeated_failure_cards": [
                {"card_id": cid, "title": card_titles.get(cid), "attempts": len(v)}
                for cid, v in sorted(retryable_by_card.items())
                if len(v) >= int(th["repeated_failure_threshold"])
            ],
            "recent": recent_failures,
        },
        "preemption": {
            "preempted_attempts": preempted_count,
            "human_preemption_events": human_preemptions,
            "events": preemption_events[:20],
        },
        "verification": {
            "verified": verified,
            "disputed": disputed,
            "total": verification_total,
            "pass_rate": (verified / verification_total) if verification_total else None,
            "dispute_rate": (disputed / verification_total) if verification_total else None,
            "in_review": in_review,
            "avg_time_in_review_seconds": (sum(review_ages) / len(review_ages)) if review_ages else None,
        },
    }
    if include_alerts:
        alerts = evaluate_alerts(conn, thresholds=th, now=now, dashboard=dashboard)
        dashboard["alerts"] = alerts
        dashboard["alert_counts"] = _alert_counts(alerts)
    return dashboard


# ---------------------------------------------------------------------------
# alert rules


def _alert(
    rule: str,
    severity: str,
    message: str,
    *,
    card_id: int | None = None,
    attempt_id: int | None = None,
    title: str | None = None,
    value: Any = None,
    threshold: Any = None,
    detected_at: float,
) -> dict[str, Any]:
    key = f"{rule}:card={card_id if card_id is not None else '-'}:attempt={attempt_id if attempt_id is not None else '-'}"
    return {
        "rule": rule,
        "severity": severity,
        "key": key,
        "card_id": card_id,
        "attempt_id": attempt_id,
        "title": title,
        "message": message,
        "value": value,
        "threshold": threshold,
        "detected_at": detected_at,
    }


def evaluate_alerts(
    conn: sqlite3.Connection,
    *,
    thresholds: dict[str, Any] | None = None,
    now: float | None = None,
    dashboard: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Evaluate documented alert rules; returns alerts sorted by severity."""
    now = float(now if now is not None else db.now())
    th = _merge_thresholds(thresholds)
    alerts: list[dict[str, Any]] = []

    # 1) stuck_card: In Progress card with expired lease or no update for stuck_card_minutes
    stuck_seconds = float(th["stuck_card_minutes"]) * 60.0
    for row in conn.execute(
        """SELECT c.*, b.name AS board_name FROM cards c JOIN boards b ON b.id=c.board_id
           WHERE c.status='In Progress' ORDER BY c.id"""
    ).fetchall():
        cid = int(row["id"])
        lease = row["lease_expires_at"]
        idle = max(0.0, now - float(row["updated_at"]))
        if lease is not None and float(lease) < now:
            alerts.append(
                _alert(
                    "stuck_card",
                    "critical",
                    f"card #{cid} '{row['title']}' is In Progress with an expired lease (expired {int((now - float(lease)) // 60)}m ago)",
                    card_id=cid,
                    title=row["title"],
                    value=round(now - float(lease), 1),
                    threshold=0,
                    detected_at=now,
                )
            )
        elif idle > stuck_seconds:
            alerts.append(
                _alert(
                    "stuck_card",
                    "warning",
                    f"card #{cid} '{row['title']}' is In Progress with no update for {int(idle // 60)}m (threshold {th['stuck_card_minutes']}m)",
                    card_id=cid,
                    title=row["title"],
                    value=round(idle, 1),
                    threshold=stuck_seconds,
                    detected_at=now,
                )
            )

    # 2) lease_expiring: active claim lease expires within lease_expiring_seconds
    lease_window = float(th["lease_expiring_seconds"])
    for row in conn.execute(
        "SELECT id, title, lease_expires_at FROM cards WHERE owner_id IS NOT NULL AND lease_expires_at IS NOT NULL AND lease_expires_at > ?",
        (now,),
    ).fetchall():
        remaining = float(row["lease_expires_at"]) - now
        if remaining <= lease_window:
            alerts.append(
                _alert(
                    "lease_expiring",
                    "warning",
                    f"card #{row['id']} '{row['title']}' lease expires in {int(remaining)}s (threshold {int(lease_window)}s)",
                    card_id=int(row["id"]),
                    title=row["title"],
                    value=round(remaining, 1),
                    threshold=lease_window,
                    detected_at=now,
                )
            )

    # 3) over_budget_attempt: running attempt past budget_seconds or max_steps
    grace = float(th["over_budget_grace_seconds"])
    for row in conn.execute(
        """SELECT a.*, c.title AS card_title FROM attempts a JOIN cards c ON c.id=a.card_id
           WHERE a.status='running' ORDER BY a.id"""
    ).fetchall():
        aid = int(row["id"])
        cid = int(row["card_id"])
        elapsed = max(0.0, now - float(row["started_at"]))
        reasons = []
        if row["budget_seconds"] is not None and elapsed > float(row["budget_seconds"]) + grace:
            reasons.append(f"elapsed {int(elapsed)}s > budget {int(float(row['budget_seconds']))}s")
        if row["max_steps"] is not None and row["steps"] is not None and int(row["steps"]) > int(row["max_steps"]):
            reasons.append(f"steps {int(row['steps'])} > max_steps {int(row['max_steps'])}")
        if reasons:
            alerts.append(
                _alert(
                    "over_budget_attempt",
                    "critical",
                    f"attempt #{aid} on card #{cid} '{row['card_title']}' over budget: " + "; ".join(reasons),
                    card_id=cid,
                    attempt_id=aid,
                    title=row["card_title"],
                    value=round(elapsed, 1),
                    threshold=row["budget_seconds"],
                    detected_at=now,
                )
            )

    # 4) over_budget_card: total cost or attempt count exceeds card budget
    card_cost_usd = float(th["card_cost_usd"])
    card_max_attempts = int(th["card_max_attempts"])
    for row in conn.execute(
        """SELECT c.id, c.title, COUNT(a.id) AS attempts, COALESCE(SUM(a.cost_usd),0) AS cost
           FROM cards c LEFT JOIN attempts a ON a.card_id=c.id GROUP BY c.id ORDER BY c.id"""
    ).fetchall():
        cid = int(row["id"])
        cost = float(row["cost"] or 0.0)
        n = int(row["attempts"] or 0)
        reasons = []
        if cost > card_cost_usd:
            reasons.append(f"cost ${cost:.4f} > ${card_cost_usd:.4f}")
        if n > card_max_attempts:
            reasons.append(f"attempts {n} > {card_max_attempts}")
        if reasons:
            alerts.append(
                _alert(
                    "over_budget_card",
                    "warning",
                    f"card #{cid} '{row['title']}' over budget: " + "; ".join(reasons),
                    card_id=cid,
                    title=row["title"],
                    value=round(cost, 6),
                    threshold=card_cost_usd,
                    detected_at=now,
                )
            )

    # 5) repeated_failures: card has >= threshold failed/preempted attempts
    fail_threshold = int(th["repeated_failure_threshold"])
    for row in conn.execute(
        """SELECT c.id, c.title, COUNT(a.id) AS fails FROM cards c
           JOIN attempts a ON a.card_id=c.id AND a.status IN ('failed','preempted')
           GROUP BY c.id HAVING COUNT(a.id) >= ? ORDER BY c.id""",
        (fail_threshold,),
    ).fetchall():
        cid = int(row["id"])
        fails = int(row["fails"])
        alerts.append(
            _alert(
                "repeated_failures",
                "critical" if fails >= fail_threshold * 2 else "warning",
                f"card #{cid} '{row['title']}' has {fails} failed/preempted attempts (threshold {fail_threshold})",
                card_id=cid,
                title=row["title"],
                value=fails,
                threshold=fail_threshold,
                detected_at=now,
            )
        )

    # 6) runaway_loop: running attempt too long or excessive model/tool calls
    runaway_seconds = float(th["runaway_minutes"]) * 60.0
    max_model_calls = int(th["runaway_model_calls"])
    max_tool_calls = int(th["runaway_tool_calls"])
    for row in conn.execute(
        """SELECT a.*, c.title AS card_title FROM attempts a JOIN cards c ON c.id=a.card_id
           WHERE a.status='running' ORDER BY a.id"""
    ).fetchall():
        aid = int(row["id"])
        cid = int(row["card_id"])
        elapsed = max(0.0, now - float(row["started_at"]))
        model_calls = int(
            conn.execute(
                "SELECT COUNT(*) AS n FROM events WHERE attempt_id=? AND type='model_call'", (aid,)
            ).fetchone()["n"]
        )
        tool_calls = int(
            conn.execute(
                "SELECT COUNT(*) AS n FROM events WHERE attempt_id=? AND type='tool_call'", (aid,)
            ).fetchone()["n"]
        )
        reasons = []
        if elapsed > runaway_seconds:
            reasons.append(f"running {int(elapsed // 60)}m > {th['runaway_minutes']}m")
        if model_calls > max_model_calls:
            reasons.append(f"model_calls {model_calls} > {max_model_calls}")
        if tool_calls > max_tool_calls:
            reasons.append(f"tool_calls {tool_calls} > {max_tool_calls}")
        if reasons:
            alerts.append(
                _alert(
                    "runaway_loop",
                    "critical",
                    f"attempt #{aid} on card #{cid} '{row['card_title']}' looks runaway: " + "; ".join(reasons),
                    card_id=cid,
                    attempt_id=aid,
                    title=row["card_title"],
                    value=max(elapsed, float(model_calls), float(tool_calls)),
                    threshold=runaway_seconds,
                    detected_at=now,
                )
            )

    alerts.sort(key=lambda a: (SEVERITY_ORDER.get(a["severity"], 9), a["rule"], a["card_id"] or 0, a["attempt_id"] or 0))
    return alerts


def _alert_counts(alerts: list[dict[str, Any]]) -> dict[str, Any]:
    by_rule: dict[str, int] = {}
    by_severity: dict[str, int] = {}
    for a in alerts:
        by_rule[a["rule"]] = by_rule.get(a["rule"], 0) + 1
        by_severity[a["severity"]] = by_severity.get(a["severity"], 0) + 1
    return {"total": len(alerts), "by_rule": by_rule, "by_severity": by_severity}


# ---------------------------------------------------------------------------
# alert webhook hook with cooldown/dedupe


def _post_json(url: str, payload: dict[str, Any], timeout: float = 5.0) -> None:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        resp.read()


def notify_alerts(
    alerts: list[dict[str, Any]],
    webhook_url: str,
    *,
    state_path: str | None = None,
    cooldown_seconds: float = 300.0,
    now: float | None = None,
    poster: Callable[[str, dict[str, Any]], Any] | None = None,
) -> dict[str, Any]:
    """POST new alerts to a webhook, suppressing repeats within cooldown_seconds.

    State is a small JSON file mapping alert key -> last sent timestamp (optional;
    without state_path every alert is sent every call). Failed sends are not
    recorded so they retry on the next tick.
    """
    now = float(now if now is not None else time.time())
    state: dict[str, float] = {}
    if state_path:
        try:
            with open(state_path, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
                if isinstance(loaded, dict):
                    state = {str(k): float(v) for k, v in loaded.items()}
        except (OSError, ValueError):
            state = {}
    sent: list[str] = []
    suppressed: list[str] = []
    to_send: list[dict[str, Any]] = []
    for a in alerts:
        key = str(a.get("key") or f"{a.get('rule')}:{a.get('card_id')}:{a.get('attempt_id')}")
        last = state.get(key)
        if last is not None and (now - last) < float(cooldown_seconds):
            suppressed.append(key)
            continue
        to_send.append(a)
    errors: list[str] = []
    if to_send:
        payload = {"service": "swarmboard", "kind": "alerts", "generated_at": now, "alerts": to_send}
        try:
            if poster is not None:
                poster(webhook_url, payload)
            else:
                _post_json(webhook_url, payload)
            for a in to_send:
                key = str(a.get("key") or f"{a.get('rule')}:{a.get('card_id')}:{a.get('attempt_id')}")
                sent.append(key)
                state[key] = now
        except (urllib.error.URLError, OSError, ValueError) as exc:
            errors.append(str(exc))
    if state_path:
        try:
            parent = os.path.dirname(os.path.abspath(state_path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            tmp = state_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(state, fh, indent=2, sort_keys=True)
            os.replace(tmp, state_path)
        except OSError as exc:
            errors.append(f"state save failed: {exc}")
    return {"sent": sent, "suppressed": suppressed, "errors": errors, "alerts_total": len(alerts)}


# ---------------------------------------------------------------------------
# Prometheus exposition


def _prom_label(value: Any) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _prom_line(name: str, value: Any, labels: dict[str, Any] | None = None) -> str:
    if labels:
        inner = ",".join(f'{k}="{_prom_label(v)}"' for k, v in labels.items())
        return f"{name}{{{inner}}} {value}"
    return f"{name} {value}"


def prometheus_metrics(conn: sqlite3.Connection, dashboard: dict[str, Any] | None = None, **kwargs: Any) -> str:
    """Render key dashboard metrics in Prometheus text exposition format (0.0.4)."""
    d = dashboard or dashboard_metrics(conn, **kwargs)
    lines: list[str] = []

    def add(name: str, help_text: str, mtype: str, samples: list[str]) -> None:
        lines.append(f"# HELP {name} {help_text}")
        lines.append(f"# TYPE {name} {mtype}")
        lines.extend(samples)

    add(
        "swarmboard_cards",
        "Cards by status",
        "gauge",
        [_prom_line("swarmboard_cards", n, {"status": s}) for s, n in sorted(d["cards"]["by_status"].items())]
        + [_prom_line("swarmboard_cards_total", d["cards"]["total"])],
    )
    add(
        "swarmboard_wip",
        "Work-in-progress cards (In Progress)",
        "gauge",
        [_prom_line("swarmboard_wip", d["cards"]["wip"]), _prom_line("swarmboard_in_review", d["cards"]["in_review"])],
    )
    add(
        "swarmboard_queue",
        "Queue depths",
        "gauge",
        [
            _prom_line("swarmboard_ready_queue", d["queue"]["ready"]),
            _prom_line("swarmboard_review_queue", d["queue"]["review"]),
            _prom_line("swarmboard_backlog", d["queue"]["backlog"]),
        ],
    )
    add(
        "swarmboard_claims",
        "Active/expiring/expired card claims",
        "gauge",
        [
            _prom_line("swarmboard_active_claims", d["claims"]["active"]),
            _prom_line("swarmboard_claims_expiring_soon", d["claims"]["expiring_soon"]),
            _prom_line("swarmboard_claims_expired", d["claims"]["expired"]),
        ],
    )
    add(
        "swarmboard_attempts",
        "Attempts by status",
        "gauge",
        [_prom_line("swarmboard_attempts", n, {"status": s}) for s, n in sorted(d["attempts"]["by_status"].items())]
        + [
            _prom_line("swarmboard_attempts_total", d["attempts"]["total"]),
            _prom_line("swarmboard_running_attempts", d["attempts"]["running"]),
        ],
    )
    add(
        "swarmboard_slots",
        "Slot budget/utilization",
        "gauge",
        [
            _prom_line("swarmboard_slots_max", d["slots"]["max_slots"]),
            _prom_line("swarmboard_slots_budget", d["slots"]["swarm_budget"]),
            _prom_line("swarmboard_slots_active", d["slots"]["active_slots"]),
            _prom_line("swarmboard_slots_free", d["slots"]["free_slots"]),
            _prom_line("swarmboard_slots_utilization", d["slots"]["utilization"] if d["slots"]["utilization"] is not None else 0),
        ],
    )
    add(
        "swarmboard_tokens",
        "Attempt tokens",
        "counter",
        [
            _prom_line("swarmboard_tokens_total", d["tokens"]["prompt"], {"kind": "prompt"}),
            _prom_line("swarmboard_tokens_total", d["tokens"]["completion"], {"kind": "completion"}),
        ],
    )
    add("swarmboard_cost_usd", "Attempt cost in USD", "counter", [_prom_line("swarmboard_cost_usd_total", d["tokens"]["cost_usd"])])
    by_runner = []
    for name, b in sorted(d["by_runner"].items()):
        by_runner.append(_prom_line("swarmboard_runner_attempts", b["attempts"], {"runner": name}))
        by_runner.append(_prom_line("swarmboard_runner_cost_usd", b["cost_usd"], {"runner": name}))
        by_runner.append(_prom_line("swarmboard_runner_tokens", b["prompt_tokens"] + b["completion_tokens"], {"runner": name}))
    add("swarmboard_runner_attempts", "Attempts/tokens/cost by runner", "gauge", by_runner)
    add(
        "swarmboard_failures",
        "Failures, preemptions and retries",
        "gauge",
        [
            _prom_line("swarmboard_failed_attempts", d["failures"]["failed"]),
            _prom_line("swarmboard_preempted_attempts", d["failures"]["preempted"]),
            _prom_line("swarmboard_retry_attempts", d["failures"]["retry_attempts"]),
            _prom_line("swarmboard_failure_rate", d["failures"]["failure_rate"] if d["failures"]["failure_rate"] is not None else 0),
            _prom_line("swarmboard_human_preemptions", d["preemption"]["human_preemption_events"]),
        ],
    )
    add(
        "swarmboard_verification",
        "Verification outcomes",
        "gauge",
        [
            _prom_line("swarmboard_verification_total", d["verification"]["verified"], {"result": "verified"}),
            _prom_line("swarmboard_verification_total", d["verification"]["disputed"], {"result": "disputed"}),
            _prom_line("swarmboard_verification_pass_rate", d["verification"]["pass_rate"] if d["verification"]["pass_rate"] is not None else 0),
        ],
    )
    alerts = d.get("alerts") or []
    alert_samples = []
    seen: dict[tuple[str, str], int] = {}
    for a in alerts:
        pair = (a["rule"], a["severity"])
        seen[pair] = seen.get(pair, 0) + 1
    for (rule, sev), n in sorted(seen.items()):
        alert_samples.append(_prom_line("swarmboard_alerts", n, {"rule": rule, "severity": sev}))
    alert_samples.append(_prom_line("swarmboard_alerts_total", len(alerts)))
    add("swarmboard_alerts", "Active alerts by rule/severity", "gauge", alert_samples)
    return "\n".join(lines) + "\n"
