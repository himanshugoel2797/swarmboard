"""Human/agent-readable formatting helpers shared by CLI and worker."""

from __future__ import annotations

import time
from typing import Any


def fmt_time(ts: Any) -> str:
    if not ts:
        return "—"
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(ts)))
    except (TypeError, ValueError):
        return str(ts)


def fmt_duration(seconds: Any) -> str:
    if seconds is None:
        return "-"
    try:
        s = max(0, int(float(seconds)))
    except (TypeError, ValueError):
        return str(seconds)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    h, m = divmod(s // 60, 60)
    return f"{h}h{m:02d}m" if m else f"{h}h"


def fmt_card_line(c: dict[str, Any]) -> str:
    owner = c.get("owner")
    owner_txt = f" owner={owner['handle']}" if owner else ""
    blocked = " BLOCKED" if c.get("is_blocked") else ""
    labels = ",".join(l for l in (c.get("labels") or []) if not l.startswith("seed:"))
    label_txt = f" labels=[{labels}]" if labels else ""
    return f"#{c['id']} [{c['status']}] P{c.get('priority', 0)}{blocked} {c['title']}{owner_txt}{label_txt}"


def fmt_card_brief(card: dict[str, Any]) -> str:
    blockers_txt = ""
    if card.get("blockers"):
        parts = [f"#{b['id']} {b['status']}" for b in card["blockers"]]
        blockers_txt = " (deps: " + ", ".join(parts) + ")"
    verification = card.get("verification") or {}
    ver_txt = "—"
    if verification.get("result"):
        by = (verification.get("by") or {}).get("handle", "?")
        ver_txt = f"{verification['result']} by {by} at {fmt_time(verification.get('at'))}"
        if verification.get("note"):
            ver_txt += f" — {verification['note']}"
    lines = [
        f"# Card #{card['id']}: {card['title']}",
        "",
        f"- **Board:** {card['board']['name']} (id {card['board']['id']})",
        f"- **Status:** {card['status']}",
        f"- **Priority:** {card.get('priority', 0)}",
        f"- **Labels:** {', '.join(card.get('labels') or []) or '—'}",
        f"- **Owner:** {card['owner']['handle'] if card.get('owner') else '—'}"
        + (f" (lease until {fmt_time(card.get('lease_expires_at'))})" if card.get("lease_expires_at") else ""),
        f"- **Blocked:** {'yes' if card.get('is_blocked') else 'no'}{blockers_txt}",
        f"- **Verification:** {ver_txt}",
    ]
    if card.get("parent_card"):
        p = card["parent_card"]
        lines.append(f"- **Parent:** #{p['id']} {p['title']} [{p['status']}]")
    if card.get("children"):
        lines.append("- **Children:** " + ", ".join(f"#{c['id']} {c['title']} [{c['status']}]" for c in card["children"]))
    links = card.get("links") or {}
    out_links = links.get("outgoing") or []
    in_links = links.get("incoming") or []
    if out_links or in_links:
        lines.append("- **Links:**")
        for l in out_links:
            lines.append(f"  - {l['kind']} -> #{l['card_id']} {l['title']} [{l['status']}]")
        for l in in_links:
            lines.append(f"  - #{l['card_id']} {l['title']} [{l['status']}] {l['kind']} -> this")
    lines.extend(["", "## Description", "", card.get("description") or "(no description)"])
    if card.get("result_summary"):
        lines.extend(["", "## Result summary", "", card["result_summary"]])
    comments = card.get("comments") or []
    lines.extend(["", f"## Comments ({len(comments)})", ""])
    if comments:
        for cm in comments:
            author = (cm.get("author") or {}).get("handle") or "unknown"
            reply = f" (reply to #{cm['reply_to']})" if cm.get("reply_to") else ""
            lines.append(f"- **{author}** {fmt_time(cm.get('created_at'))}{reply}: {cm.get('body', '')}")
    else:
        lines.append("(none)")
    attempts = card.get("attempts") or []
    lines.extend(["", f"## Attempts ({len(attempts)})", ""])
    if attempts:
        for a in attempts:
            dur = f"{int(a['ended_at'] - a['started_at'])}s" if a.get("ended_at") else "running"
            lines.append(
                f"- #{a['id']} [{a['status']}] {a.get('runner') or 'runner'}"
                + (f" / {a['model']}" if a.get("model") else "")
                + (f" · session {a['session_id']}" if a.get("session_id") else "")
                + f" · {dur} · {a.get('prompt_tokens', 0)}+{a.get('completion_tokens', 0)} tok"
                + (f" · ${a['cost_usd']:.4f}" if a.get("cost_usd") else "")
            )
            if a.get("summary"):
                lines.append(f"  - summary: {a['summary']}")
    else:
        lines.append("(none)")
    artifacts = card.get("artifacts") or []
    lines.extend(["", f"## Artifacts ({len(artifacts)})", ""])
    if artifacts:
        for ar in artifacts:
            lines.append(
                f"- #{ar['id']} {ar['filename']} [{ar.get('kind')}] {ar.get('size_bytes')} bytes sha256={ar.get('sha256')} attempt={ar.get('attempt_id')}"
            )
    else:
        lines.append("(none)")
    return "\n".join(lines)


WORKER_PROTOCOL = """
## Worker protocol
1. Claim this card before starting an attempt: `swarmboard client claim {id}` (or use `claim-next`).
2. Start an attempt: `swarmboard client attempt start {id} --runner <name> --model <model>`.
3. Log progress: `comment`, `attempt event` (use type `model_call` with prompt_tokens/completion_tokens/cost_usd,
   and `tool_call` with tool/args), and upload artifacts/transcript with `attempt artifact` / `attempt transcript`.
4. Finish: `swarmboard client attempt finish <attempt_id> --status succeeded --summary "..."`.
   `succeeded` moves the card to Review. It never moves a card to Done: Done requires an independent
   `swarmboard client verify <card_id> --result verified --evidence "..."` by a different actor.
   Use `--status failed` for retryable failure, `--status cancelled` to cancel.
5. Verification: never verify your own work; a different actor inspects artifacts/tests and records
   VERIFIED/DISPUTED with evidence via `verify`.
"""
