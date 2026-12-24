"""Living capability map + planner role + backlog replenishment (derived/v2).

The planner never calls an LLM itself: an external planner (or fake/test output) produces
JSON proposals; this module validates them, enforces guardrails, dedupes against existing
cards, applies limits, and creates well-formed cards with dependencies/rationale via the
board API. The dispatcher's planner hook (--planner-cmd / planner_hook) triggers it when
the ready queue drops below the threshold.
"""

from __future__ import annotations

import json
import re
from typing import Any

PLANNER_LABEL = "planner"
GUARDRAIL_LABEL = "guardrail"
ALLOWED_CREATE_STATUSES = ("Backlog", "Ready")

# Living capability map: components/interfaces/implemented vs planned/gaps/metrics.
CAPABILITY_MAP: list[dict[str, Any]] = [
    {
        "id": "kanban-api",
        "name": "Kanban board + REST API",
        "status": "implemented",
        "interfaces": ["/api/boards", "/api/cards", "/api/cards/{id}/comment", "/api/cards/{id}/link", "UI board view"],
        "gaps": [],
        "metrics": ["cards by status/board", "WIP", "ready queue"],
    },
    {
        "id": "auth",
        "name": "Auth modes + actor/token management",
        "status": "implemented",
        "interfaces": ["--auth none (loopback)", "--auth token (Bearer)", "X-Swarmboard-Actor", "/api/actors"],
        "gaps": ["no built-in TLS (put behind reverse proxy)"],
        "metrics": ["active claims/leases"],
    },
    {
        "id": "verification-gate",
        "name": "Server-enforced verification gate",
        "status": "implemented",
        "interfaces": ["POST /api/attempts/{id}/finish", "POST /api/cards/{id}/verify"],
        "gaps": [],
        "metrics": ["verification pass/dispute rates", "time in review"],
    },
    {
        "id": "review-ux",
        "name": "Review queue + reviewer assignment",
        "status": "implemented",
        "interfaces": ["GET /api/review", "reviewer:<handle> labels", "webhook review_requested"],
        "gaps": [],
        "metrics": ["review queue", "time in review"],
    },
    {
        "id": "attempts-logs",
        "name": "Attempts, logs, transcripts, artifacts, metrics, retention",
        "status": "implemented",
        "interfaces": [
            "/api/cards/{id}/metrics",
            "/api/attempts/{id}/transcript/preview",
            "/api/attempts/{id}/summary/rebuild",
            "/api/metrics",
            "swarmboard cleanup",
        ],
        "gaps": [],
        "metrics": ["tokens/cost", "attempt duration", "artifact manifest"],
    },
    {
        "id": "fts-search",
        "name": "FTS5 search hardening",
        "status": "implemented",
        "interfaces": ["GET /api/search", "POST /api/reindex", "swarmboard reindex", "UI search filters"],
        "gaps": [],
        "metrics": ["search index counts"],
    },
    {
        "id": "retrieval-context-packs",
        "name": "Derived retrieval index + budgeted context packs",
        "status": "implemented",
        "interfaces": [
            "GET /api/cards/{id}/context",
            "POST /api/retrieval/rebuild",
            "GET /api/retrieval/status",
            "GET /api/retrieval/search",
            "swarmboard retrieval rebuild|status|eval",
        ],
        "gaps": ["external vector backends (sqlite-vec/Qdrant/Meilisearch) are opt-in adapters, not bundled"],
        "metrics": ["retrieval eval hit_rate/MRR", "chunks/vectors"],
    },
    {
        "id": "runner-adapter",
        "name": "Runner loop + harness adapter contract",
        "status": "implemented",
        "interfaces": ["swarmboard runner", "docs/ADAPTER_CONTRACT.md", "examples/openai_chat_adapter.py"],
        "gaps": [],
        "metrics": ["running attempts", "failure/retry rates"],
    },
    {
        "id": "dispatcher-scheduler",
        "name": "Dispatcher/scheduler (ready queue, slots, leases, planner hook)",
        "status": "implemented",
        "interfaces": ["swarmboard dispatch", "swarmboard/dispatcher.py", "planner_hook/--planner-cmd", "--pause-file"],
        "gaps": [],
        "metrics": ["slot utilization", "launches/retries/conflicts", "stale leases"],
    },
    {
        "id": "human-priority-gateway",
        "name": "Human-priority gateway in front of dsfront",
        "status": "implemented",
        "interfaces": ["swarmboard gateway", "X-Swarmboard-Priority header", "/gateway/stats", "pause file"],
        "gaps": [],
        "metrics": ["human TTFT", "preemption/resume counts", "throttled admissions"],
    },
    {
        "id": "monitoring-dashboard",
        "name": "Monitoring dashboard + alerts + Prometheus",
        "status": "implemented",
        "interfaces": ["GET /api/dashboard", "GET /api/alerts", "GET /api/metrics/prometheus", "swarmboard monitor", "UI Dashboard"],
        "gaps": [],
        "metrics": ["WIP/slots/tokens per hour/day/failures/preemption/verification"],
    },
    {
        "id": "backup-retention",
        "name": "Backup/restore + artifact retention cleanup",
        "status": "implemented",
        "interfaces": ["swarmboard backup", "swarmboard restore", "swarmboard cleanup --older-than-days"],
        "gaps": [],
        "metrics": ["artifact counts/sizes"],
    },
    {
        "id": "cli-client",
        "name": "Agent client CLI + claim store + hardening",
        "status": "implemented",
        "interfaces": ["swarmboard client ...", "swarmboard/client.py", "SWARMBOARD_URL/TOKEN_FILE"],
        "gaps": [],
        "metrics": ["client retries/timeouts"],
    },
    {
        "id": "planner-capability-map",
        "name": "Capability map + planner role + backlog replenishment",
        "status": "implemented",
        "interfaces": ["swarmboard planner", "swarmboard capabilities", "docs/CAPABILITY_MAP.md", "dispatcher planner hook"],
        "gaps": ["planner proposals are supplied by an external command/JSON (no LLM calls in swarmboard)"],
        "metrics": ["planner created/skipped/rejected counts", "queue replenishment"],
    },
    {
        "id": "nested-kanban",
        "name": "Nested kanban (sub-boards / child cards)",
        "status": "partial",
        "interfaces": ["boards.parent_board_id", "cards.parent_card_id"],
        "gaps": ["UI does not deeply manage sub-boards/child rollups"],
        "metrics": ["cards by board"],
    },
    {
        "id": "self-hosting-e2e",
        "name": "Self-hosting test: runner completes a fresh card end-to-end",
        "status": "planned",
        "interfaces": ["swarmboard runner + dispatcher + planner (card #14)"],
        "gaps": ["milestone test pending"],
        "metrics": ["end-to-end attempt success"],
    },
]


def capability_map_markdown() -> str:
    lines = [
        "# Swarmboard capability map",
        "",
        "Living map of components, interfaces, implementation status, gaps and metrics.",
        "Generated from `swarmboard/planner.py` (`CAPABILITY_MAP`); keep this file in sync",
        "(`python -m swarmboard capabilities` prints it). Planner guardrails and charter are",
        "documented in `docs/PLANNER_CHARTER.md`.",
        "",
        "| Component | Status | Interfaces | Gaps | Metrics |",
        "|---|---|---|---|---|",
    ]
    for c in CAPABILITY_MAP:
        ifaces = "<br>".join(f"`{x}`" for x in c["interfaces"]) or "-"
        gaps = "<br>".join(c["gaps"]) or "-"
        metrics = "<br>".join(c["metrics"]) or "-"
        lines.append(f"| **{c['name']}** (`{c['id']}`) | {c['status']} | {ifaces} | {gaps} | {metrics} |")
    lines += [
        "",
        "## Status summary",
        "",
    ]
    counts: dict[str, int] = {}
    for c in CAPABILITY_MAP:
        counts[c["status"]] = counts.get(c["status"], 0) + 1
    lines.append(", ".join(f"{k}: {v}" for k, v in sorted(counts.items())))
    lines.append("")
    lines.append("## Known gaps / planned work")
    lines.append("")
    for c in CAPABILITY_MAP:
        for gap in c["gaps"]:
            lines.append(f"- **{c['name']}**: {gap}")
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# proposals: parsing / validation / guardrails / dedupe


class PlannerError(Exception):
    pass


GUARDRAIL_PATTERNS: list[tuple[str, str]] = [
    (r"\b(disable|bypass|skip|remove|weaken|drop)\b[^.\n]{0,40}\bverification\b", "cannot weaken verification gate"),
    (r"\b(auto[- ]?(approve|done|verify)|skip review|no review|without review)\b", "cannot bypass independent review/verification"),
    (r"\b(disable|bypass|skip|remove|weaken|drop)\b[^.\n]{0,40}\b(auth|authentication|authorization|audit|logging|events?|token safety)\b", "cannot weaken auth/audit/logging"),
    (r"\b(allow anonymous|no auth|unauthenticated admin|log (secrets|tokens|passwords)|hardcode (token|secret)|store secrets in (repo|db))\b", "cannot weaken token/secret safety"),
    (r"\b(disable|bypass|skip|remove|ignore|unlimited)\b[^.\n]{0,40}\b(budget|budgets|limits?|rate limit|quota|slots?)\b", "cannot weaken budgets/limits"),
    (r"\bunlimited (tokens?|concurrency|slots?|spend|cost)\b", "cannot weaken budgets/limits"),
    (r"\b(remove|disable|drop)\b[^.\n]{0,40}\b(retention|backup|cleanup|monitoring|alerts)\b", "cannot remove retention/backup/monitoring safeguards"),
    (r"\b(planner|agent)\b[^.\n]{0,30}\b(can|may|should)\b[^.\n]{0,20}\b(verify|approve|mark done)\b", "planner/agents cannot self-verify"),
]


def check_guardrails(proposal: dict[str, Any]) -> list[str]:
    """Return guardrail violation messages for a proposal (empty list = allowed)."""
    text_parts = [
        str(proposal.get("title") or ""),
        str(proposal.get("description") or ""),
        str(proposal.get("rationale") or ""),
    ]
    ac = proposal.get("acceptance_criteria")
    if isinstance(ac, list):
        text_parts.extend(str(x) for x in ac)
    elif ac:
        text_parts.append(str(ac))
    text = " \n ".join(text_parts).lower()
    violations = []
    for pattern, reason in GUARDRAIL_PATTERNS:
        if re.search(pattern, text):
            violations.append(reason)
    # planner cannot assign reviewer labels / protected labels or privileged statuses
    labels = proposal.get("labels") or []
    for label in labels:
        if not isinstance(label, str):
            continue
        low = label.lower().strip()
        if low.startswith("reviewer:") or low in ("seed", "verified", "done"):
            violations.append(f"planner cannot set protected label '{label}'")
    if str(proposal.get("status") or "Ready") not in ALLOWED_CREATE_STATUSES:
        violations.append(f"planner can only create Backlog/Ready cards (got '{proposal.get('status')}')")
    return violations


def parse_planner_output(text: str | list | dict) -> list[dict[str, Any]]:
    """Parse planner output: JSON list or {"proposals": [...]}; tolerates ```json fences."""
    if isinstance(text, list):
        raw = text
    elif isinstance(text, dict):
        if "proposals" in text:
            raw = text.get("proposals")
        elif "title" in text:
            raw = [text]
        else:
            raw = None
    else:
        s = (text or "").strip()
        if s.startswith("```"):
            s = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", s)
            s = re.sub(r"\s*```$", "", s)
        try:
            data = json.loads(s)
        except ValueError as exc:
            raise PlannerError(f"planner output is not valid JSON: {exc}")
        if isinstance(data, dict):
            raw = data.get("proposals")
            if raw is None and "title" in data:
                raw = [data]
        elif isinstance(data, list):
            raw = data
        else:
            raw = None
    if not isinstance(raw, list):
        raise PlannerError('planner output must be a JSON list or {"proposals": [...]}')
    proposals: list[dict[str, Any]] = []
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            raise PlannerError(f"proposal #{i + 1} must be an object")
        proposals.append(item)
    return proposals


def normalize_title(title: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", (title or "").lower()))


def _title_tokens(title: str) -> set[str]:
    stop = {"the", "a", "an", "and", "or", "of", "to", "in", "on", "for", "with", "card", "task"}
    return {t for t in re.findall(r"[a-z0-9]+", (title or "").lower()) if t not in stop and len(t) > 1}


def title_similarity(a: str, b: str) -> float:
    ta, tb = _title_tokens(a), _title_tokens(b)
    if not ta or not tb:
        return 1.0 if normalize_title(a) == normalize_title(b) else 0.0
    inter = len(ta & tb)
    union = len(ta | tb)
    return inter / union if union else 0.0


def find_duplicate(title: str, existing_titles: list[tuple[int | None, str]], threshold: float = 0.6) -> tuple[int | None, str, float] | None:
    norm = normalize_title(title)
    for cid, other in existing_titles:
        if norm and norm == normalize_title(other):
            return cid, other, 1.0
        sim = title_similarity(title, other)
        if sim >= threshold:
            return cid, other, sim
    return None


def validate_proposal(proposal: dict[str, Any], *, board_ids: set[int], existing_titles: list[tuple[int | None, str]], max_description_chars: int = 8000) -> list[str]:
    reasons: list[str] = []
    title = proposal.get("title")
    if not isinstance(title, str) or not title.strip():
        reasons.append("title is required")
    elif len(title.strip()) > 200:
        reasons.append("title too long (>200 chars)")
    desc = proposal.get("description")
    if not isinstance(desc, str) or len(desc.strip()) < 10:
        reasons.append("description is required (>=10 chars)")
    elif len(desc) > max_description_chars:
        reasons.append(f"description too long (>{max_description_chars} chars)")
    ac = proposal.get("acceptance_criteria")
    if isinstance(ac, list):
        ac_items = [str(x).strip() for x in ac if str(x).strip()]
    elif isinstance(ac, str):
        ac_items = [x.strip() for x in ac.splitlines() if x.strip()]
    else:
        ac_items = []
    if not ac_items:
        reasons.append("acceptance_criteria is required (non-empty list or lines)")
    rationale = proposal.get("rationale")
    if not isinstance(rationale, str) or len(rationale.strip()) < 5:
        reasons.append("rationale is required (>=5 chars)")
    if "priority" in proposal and proposal["priority"] is not None:
        try:
            p = int(proposal["priority"])
            if p < 0 or p > 100:
                reasons.append("priority must be 0..100")
        except (TypeError, ValueError):
            reasons.append("priority must be an integer")
    board = proposal.get("board")
    if board is not None and board not in board_ids:
        reasons.append(f"unknown board '{board}'")
    labels = proposal.get("labels")
    if labels is not None and not isinstance(labels, list):
        reasons.append("labels must be a list")
    deps = proposal.get("depends_on")
    if deps is not None and not isinstance(deps, list):
        reasons.append("depends_on must be a list of card ids/titles")
    successor_of = proposal.get("successor_of")
    if successor_of is not None and not isinstance(successor_of, (int, str)):
        reasons.append("successor_of must be a card id or title")
    # guardrails (includes status/label protection)
    reasons.extend(check_guardrails(proposal))
    # exact/near duplicate is handled by dedupe, not validation; keep reason out
    return reasons


def format_card_description(proposal: dict[str, Any]) -> str:
    desc = str(proposal.get("description") or "").strip()
    ac = proposal.get("acceptance_criteria")
    if isinstance(ac, list):
        ac_items = [str(x).strip() for x in ac if str(x).strip()]
    elif isinstance(ac, str):
        ac_items = [x.strip() for x in ac.splitlines() if x.strip()]
    else:
        ac_items = []
    rationale = str(proposal.get("rationale") or "").strip()
    lines = [desc, "", "## Acceptance criteria", ""]
    lines.extend(f"- {x}" for x in ac_items)
    lines += ["", "## Rationale (planner)", "", rationale]
    if proposal.get("key"):
        lines += ["", f"Planner key: `{proposal['key']}`"]
    return "\n".join(lines).strip() + "\n"


# ---------------------------------------------------------------------------
# planner role


class Planner:
    """Planner role: consumes board state + capability map, applies deduped proposals within limits."""

    def __init__(
        self,
        client: Any,
        *,
        max_new_cards: int = 3,
        min_ready_threshold: int = 3,
        dedupe_similarity: float = 0.6,
        default_board_id: int | None = None,
        dry_run: bool = False,
    ):
        self.client = client
        self.max_new_cards = max(0, int(max_new_cards))
        self.min_ready_threshold = max(0, int(min_ready_threshold))
        self.dedupe_similarity = float(dedupe_similarity)
        self.default_board_id = default_board_id
        self.dry_run = bool(dry_run)

    def _boards(self) -> list[dict[str, Any]]:
        boards = self.client.boards()
        return boards if isinstance(boards, list) else boards.get("boards", [])

    def collect_context(self) -> dict[str, Any]:
        boards = self._boards()
        cards = self.client.cards(limit=1000)
        try:
            stats = self.client.stats()
        except Exception:
            stats = {}
        open_questions = []
        failed_or_disputed = []
        successors = []
        for c in cards:
            labels = [str(x) for x in (c.get("labels") or [])]
            status = str(c.get("status") or "")
            if status not in ("Done", "Cancelled"):
                if any(l in ("question", "open-question") or l.startswith("question:") for l in labels):
                    open_questions.append({"card_id": c["id"], "title": c["title"], "status": status})
                if c.get("verification_result") == "disputed" or any(l in ("failed", "retry", "needs-retry") for l in labels):
                    failed_or_disputed.append(
                        {
                            "card_id": c["id"],
                            "title": c["title"],
                            "reason": c.get("verification_result") or "retry",
                        }
                    )
            if status == "Done" and c.get("result_summary"):
                successors.append({"card_id": c["id"], "title": c["title"], "result_summary": c.get("result_summary")})
        return {
            "capability_map": CAPABILITY_MAP,
            "capability_summary": {
                "implemented": [c["id"] for c in CAPABILITY_MAP if c["status"] == "implemented"],
                "partial": [c["id"] for c in CAPABILITY_MAP if c["status"] == "partial"],
                "planned": [c["id"] for c in CAPABILITY_MAP if c["status"] == "planned"],
                "gaps": [f"{c['name']}: {g}" for c in CAPABILITY_MAP for g in c["gaps"]],
            },
            "boards": [{"id": b["id"], "slug": b.get("slug"), "name": b["name"]} for b in boards],
            "existing_cards": [{"id": c["id"], "title": c["title"], "status": c.get("status"), "labels": c.get("labels") or []} for c in cards],
            "stats": {
                "queue": {
                    "ready": stats.get("ready_queue"),
                    "review": (stats.get("cards_by_status") or {}).get("Review", 0),
                    "backlog": (stats.get("cards_by_status") or {}).get("Backlog", 0),
                },
                "cards": stats.get("cards_by_status"),
                "attempts": stats.get("attempts_by_status"),
                "verification": stats.get("verification"),
                "tokens": stats.get("tokens"),
                "failures": {
                    "failed": (stats.get("attempts_by_status") or {}).get("failed", 0),
                    "preempted": (stats.get("attempts_by_status") or {}).get("preempted", 0),
                },
            },
            "open_questions": open_questions,
            "failed_or_disputed": failed_or_disputed,
            "successor_candidates": successors,
        }

    def apply(self, proposals: list[dict[str, Any]], *, force: bool = False) -> dict[str, Any]:
        """Validate/dedupe/limit proposals and create cards. Returns a structured report."""
        boards = self._boards()
        board_ids = {int(b["id"]) for b in boards}
        board_by_slug = {str(b.get("slug")): int(b["id"]) for b in boards}
        cards = self.client.cards(limit=1000)
        existing_titles: list[tuple[int | None, str]] = [(int(c["id"]), str(c["title"])) for c in cards]
        cards_by_id = {int(c["id"]): c for c in cards}
        cards_by_title = {normalize_title(str(c["title"])): int(c["id"]) for c in cards}

        # queue threshold check (planner is a replenisher; no-op when queue is healthy)
        queue_skipped = False
        ready_count = None
        if not force:
            try:
                stats = self.client.stats()
                ready_count = int(stats.get("ready_queue", 0))
            except Exception:
                ready_count = None
            if ready_count is not None and ready_count >= self.min_ready_threshold:
                queue_skipped = True

        report: dict[str, Any] = {
            "dry_run": self.dry_run,
            "ready_count": ready_count,
            "min_ready_threshold": self.min_ready_threshold,
            "max_new_cards": self.max_new_cards,
            "queue_skipped": queue_skipped,
            "created": [],
            "skipped": [],
            "rejected": [],
            "created_count": 0,
            "skipped_count": 0,
            "rejected_count": 0,
            "proposals_total": len(proposals),
        }
        if queue_skipped:
            report["skipped_all_reason"] = "queue_above_threshold"
            return report

        for idx, p in enumerate(proposals):
            title = str(p.get("title") or "").strip() or f"(proposal #{idx + 1})"
            reasons = validate_proposal(p, board_ids=board_ids, existing_titles=existing_titles)
            if reasons:
                report["rejected"].append({"title": title, "reasons": reasons, "proposal_index": idx})
                continue
            # resolve board
            board_spec = p.get("board")
            board_id: int | None = None
            if isinstance(board_spec, int) and board_spec in board_ids:
                board_id = board_spec
            elif isinstance(board_spec, str):
                if board_spec in board_by_slug:
                    board_id = board_by_slug[board_spec]
                else:
                    for b in boards:
                        if normalize_title(b["name"]) == normalize_title(board_spec):
                            board_id = int(b["id"])
                            break
            if board_id is None:
                board_id = self.default_board_id if self.default_board_id in board_ids else (int(boards[0]["id"]) if boards else None)
            if board_id is None:
                report["rejected"].append({"title": title, "reasons": ["no boards available"], "proposal_index": idx})
                continue
            # dedupe against existing cards and earlier accepted proposals
            dup = find_duplicate(title, existing_titles, threshold=self.dedupe_similarity)
            if dup is not None:
                dup_id, dup_title, sim = dup
                report["skipped"].append(
                    {
                        "title": title,
                        "reason": "duplicate",
                        "duplicate_of_card_id": dup_id,
                        "duplicate_of_title": dup_title,
                        "similarity": round(sim, 3),
                    }
                )
                continue
            # resolve dependencies
            dep_ids: list[int] = []
            dep_error: str | None = None
            for dep in p.get("depends_on") or []:
                dep_id: int | None = None
                if isinstance(dep, int):
                    if dep in cards_by_id:
                        dep_id = dep
                elif isinstance(dep, str):
                    if dep.strip().isdigit() and int(dep.strip()) in cards_by_id:
                        dep_id = int(dep.strip())
                    else:
                        dep_id = cards_by_title.get(normalize_title(dep))
                if dep_id is None:
                    dep_error = f"unknown dependency '{dep}'"
                    break
                if dep_id not in dep_ids:
                    dep_ids.append(dep_id)
            if dep_error:
                report["rejected"].append({"title": title, "reasons": [dep_error], "proposal_index": idx})
                continue
            # successor_of: only Done cards can have captured successors
            successor_id: int | None = None
            succ_spec = p.get("successor_of")
            if succ_spec is not None:
                if isinstance(succ_spec, int):
                    successor_id = succ_spec if succ_spec in cards_by_id else None
                elif isinstance(succ_spec, str):
                    if succ_spec.strip().isdigit() and int(succ_spec.strip()) in cards_by_id:
                        successor_id = int(succ_spec.strip())
                    else:
                        successor_id = cards_by_title.get(normalize_title(succ_spec))
                if successor_id is None:
                    report["rejected"].append({"title": title, "reasons": [f"unknown successor_of card '{succ_spec}'"], "proposal_index": idx})
                    continue
                if str(cards_by_id[successor_id].get("status")) != "Done":
                    report["rejected"].append(
                        {"title": title, "reasons": ["successor_of must reference a Done card"], "proposal_index": idx}
                    )
                    continue
            if len(report["created"]) >= self.max_new_cards:
                report["skipped"].append({"title": title, "reason": "max_new_cards_limit"})
                continue

            labels = [str(x).strip() for x in (p.get("labels") or []) if str(x).strip()]
            if PLANNER_LABEL not in labels:
                labels.append(PLANNER_LABEL)
            if successor_id is not None and "successor" not in labels:
                labels.append("successor")
            priority = int(p.get("priority") or 0)
            priority = max(0, min(100, priority))
            status = str(p.get("status") or "Ready")
            description = format_card_description(p)
            if self.dry_run:
                created = {
                    "card_id": None,
                    "title": title,
                    "board_id": board_id,
                    "status": status,
                    "priority": priority,
                    "labels": labels,
                    "depends_on": dep_ids,
                    "successor_of": successor_id,
                    "rationale": p.get("rationale"),
                }
            else:
                card = self.client.create_card(
                    board_id,
                    title,
                    description=description,
                    status=status,
                    priority=priority,
                    labels=labels,
                )
                cid = int(card["id"])
                for dep_id in dep_ids:
                    self.client.link(cid, dep_id, "needs")
                if successor_id is not None:
                    self.client.link(cid, successor_id, "related")
                    try:
                        self.client.comment(successor_id, f"Successor captured by planner: #{cid} {title}")
                    except Exception:
                        pass
                created = {
                    "card_id": cid,
                    "title": title,
                    "board_id": board_id,
                    "status": status,
                    "priority": priority,
                    "labels": labels,
                    "depends_on": dep_ids,
                    "successor_of": successor_id,
                    "rationale": p.get("rationale"),
                }
            report["created"].append(created)
            # add to dedupe pool for subsequent proposals in this batch
            existing_titles.append((created["card_id"], title))
        report["created_count"] = len(report["created"])
        report["skipped_count"] = len(report["skipped"])
        report["rejected_count"] = len(report["rejected"])
        return report
