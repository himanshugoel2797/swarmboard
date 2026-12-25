"""Agent-loop context compaction helpers (stdlib-only).

Compaction preserves: system messages, the first user message (task brief/acceptance/verification
instructions), recent turns, and never orphans tool_call/tool_result pairs. Older entries are
summarized (model summary call through the proxy, or deterministic fallback) and recorded as a
``compaction`` transcript event/entry; the raw full transcript is never modified or deleted.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable

DEFAULT_THRESHOLD_RATIO = 0.75
DEFAULT_KEEP_RECENT_TURNS = 6
DEFAULT_MAX_OUTPUT_RESERVE = 4096
DEFAULT_TOOL_SCHEMA_RESERVE = 1024
DEFAULT_INLINE_OUTPUT_CAP = 64 * 1024
DEFAULT_THRESHOLD_TOKENS = 0


def estimate_tokens(value: Any) -> int:
    """Cheap deterministic token estimate (~4 chars/token)."""
    try:
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        text = str(value)
    return max(0, (len(text) + 3) // 4)


@dataclass
class CompactionConfig:
    threshold_ratio: float = DEFAULT_THRESHOLD_RATIO
    keep_recent_turns: int = DEFAULT_KEEP_RECENT_TURNS
    max_output_reserve_tokens: int = DEFAULT_MAX_OUTPUT_RESERVE
    tool_schema_reserve_tokens: int = DEFAULT_TOOL_SCHEMA_RESERVE
    inline_output_cap: int = DEFAULT_INLINE_OUTPUT_CAP
    # Optional absolute context threshold (tokens); 0 (default) = disabled, so compaction is driven
    # by threshold_ratio of the model's actual context window (i.e. only when the live context is
    # genuinely nearing the limit, not because cumulative billed prompt tokens grew over many calls).
    threshold_tokens: int = DEFAULT_THRESHOLD_TOKENS
    preserve_first_user: bool = True
    summarize_with_model: bool = False

    def __post_init__(self) -> None:
        self.threshold_ratio = min(0.95, max(0.1, float(self.threshold_ratio)))
        self.keep_recent_turns = max(1, int(self.keep_recent_turns))
        self.max_output_reserve_tokens = max(0, int(self.max_output_reserve_tokens))
        self.tool_schema_reserve_tokens = max(0, int(self.tool_schema_reserve_tokens))
        self.inline_output_cap = max(1024, int(self.inline_output_cap))
        self.threshold_tokens = max(0, int(self.threshold_tokens))


def available_context_tokens(
    context_length: int,
    max_output_tokens: int | None = None,
    *,
    config: CompactionConfig | None = None,
) -> int:
    cfg = config or CompactionConfig()
    reserve_out = min(cfg.max_output_reserve_tokens, max(0, int(max_output_tokens or 0))) if max_output_tokens else cfg.max_output_reserve_tokens
    return max(0, int(context_length) - reserve_out - cfg.tool_schema_reserve_tokens)


def should_compact(
    entries_or_tokens: list[dict[str, Any]] | int,
    context_length: int,
    max_output_tokens: int | None = None,
    *,
    config: CompactionConfig | None = None,
) -> bool:
    cfg = config or CompactionConfig()
    avail = available_context_tokens(context_length, max_output_tokens, config=cfg)
    if avail <= 0:
        return True
    used = entries_or_tokens if isinstance(entries_or_tokens, int) else estimate_tokens(entries_or_tokens)
    threshold = cfg.threshold_ratio * avail
    if cfg.threshold_tokens and cfg.threshold_tokens > 0:
        threshold = min(threshold, float(cfg.threshold_tokens))
    return used >= threshold


def _entry_tokens(entries: list[dict[str, Any]]) -> int:
    return sum(estimate_tokens(e) for e in entries) + 16


def _is_system(e: dict[str, Any]) -> bool:
    return e.get("type") == "message" and e.get("role") == "system"


def _is_user(e: dict[str, Any]) -> bool:
    return e.get("type") == "message" and e.get("role") == "user"


def _is_assistant(e: dict[str, Any]) -> bool:
    return e.get("type") == "message" and e.get("role") == "assistant"


def _split_turns(entries: list[dict[str, Any]]) -> tuple[list[int], list[list[int]]]:
    """Return (prefix_indices, turns) where each turn starts at an assistant message.

    Entries before the first assistant message (system/user) are prefix; trailing tool/result
    entries after an assistant message stay in that assistant's turn.
    """
    first_assistant = next((i for i, e in enumerate(entries) if _is_assistant(e)), None)
    if first_assistant is None:
        return list(range(len(entries))), []
    prefix = list(range(first_assistant))
    turns: list[list[int]] = []
    current: list[int] = []
    for i in range(first_assistant, len(entries)):
        e = entries[i]
        if _is_assistant(e):
            if current:
                turns.append(current)
            current = [i]
        else:
            current.append(i)
    if current:
        turns.append(current)
    return prefix, turns


def _truncate_text(text: str, cap: int) -> str:
    if len(text) <= cap:
        return text
    return text[: cap - 3].rstrip() + "..."


def deterministic_summary(entries: list[dict[str, Any]], *, max_chars: int = 4000) -> str:
    """Deterministic fallback summary of dropped entries (no model call)."""
    counts: dict[str, int] = {}
    tool_names: list[str] = []
    last_assistant = ""
    last_user = ""
    for e in entries:
        t = str(e.get("type") or "unknown")
        counts[t] = counts.get(t, 0) + 1
        if t == "message":
            role = e.get("role")
            if role == "assistant" and isinstance(e.get("content"), str) and e["content"].strip():
                last_assistant = e["content"].strip()
            elif role == "user" and isinstance(e.get("content"), str) and e["content"].strip():
                last_user = e["content"].strip()
        elif t == "tool_call" and isinstance(e.get("name"), str):
            tool_names.append(e["name"])
        elif t == "error" and isinstance(e.get("message"), str):
            last_user = last_user or e["message"]
    parts = ["Compacted older transcript entries: " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))]
    if tool_names:
        parts.append("Tools used: " + ", ".join(sorted(set(tool_names))[:20]))
    if last_assistant:
        parts.append("Last assistant note: " + _truncate_text(last_assistant.replace("\n", " "), 600))
    elif last_user:
        parts.append("Last user/task note: " + _truncate_text(last_user.replace("\n", " "), 600))
    return _truncate_text(" | ".join(parts), max_chars)


def _prune_large_outputs(entries: list[dict[str, Any]], cap: int) -> list[dict[str, Any]]:
    """Return copies with huge inline tool_result outputs clipped (artifact ref preserved)."""
    out: list[dict[str, Any]] = []
    for e in entries:
        if e.get("type") == "tool_result" and isinstance(e.get("output"), str) and len(e["output"]) > cap:
            copy = dict(e)
            copy["output"] = _truncate_text(e["output"], cap)
            copy["truncated"] = True
            out.append(copy)
        else:
            out.append(e)
    return out


def compact_entries(
    entries: list[dict[str, Any]],
    *,
    context_length: int | None = None,
    max_output_tokens: int | None = None,
    summary_fn: Callable[[list[dict[str, Any]]], str] | None = None,
    summary_text: str | None = None,
    config: CompactionConfig | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """Compact canonical transcript entries (without meta) when needed.

    Returns {compacted, entries (preserved), dropped, summary, event, tokens_before, tokens_after}.
    The input list is never mutated; raw full transcript remains the source of truth. ``event`` is
    a canonical ``{"type":"compaction",...}`` entry to append/record (never replaces raw transcript).
    """
    cfg = config or CompactionConfig()
    original = [dict(e) for e in entries]
    tokens_before = _entry_tokens(original)
    if context_length is not None and not should_compact(tokens_before, context_length, max_output_tokens, config=cfg):
        return {
            "compacted": False,
            "entries": original,
            "dropped": [],
            "summary": None,
            "event": None,
            "tokens_before": tokens_before,
            "tokens_after": tokens_before,
        }

    prefix, turns = _split_turns(original)
    keep_indices: set[int] = set()
    # always preserve system messages and (optionally) first user message
    first_user_kept = False
    for i, e in enumerate(original):
        if _is_system(e):
            keep_indices.add(i)
        elif cfg.preserve_first_user and _is_user(e) and not first_user_kept:
            keep_indices.add(i)
            first_user_kept = True
    # preserve last N assistant-started turns (plus prefix if no turns)
    if turns:
        for turn in turns[-cfg.keep_recent_turns :]:
            keep_indices.update(turn)
    else:
        # no assistant turns: keep recent messages/entries (at least last 2) plus preserved prefix
        for i in range(max(0, len(original) - max(2, cfg.keep_recent_turns)), len(original)):
            keep_indices.add(i)
    # never orphan tool_result: if a kept tool_result references a dropped tool_call, pull the call in
    calls_by_id: dict[str, int] = {}
    for i, e in enumerate(original):
        if e.get("type") == "tool_call" and isinstance(e.get("id"), str):
            calls_by_id[e["id"]] = i
    for i in sorted(keep_indices):
        e = original[i]
        if e.get("type") == "tool_result":
            cid = e.get("tool_call_id")
            if cid in calls_by_id and calls_by_id[cid] not in keep_indices:
                keep_indices.add(calls_by_id[cid])
    # If we keep a tool_call whose result is dropped, that's acceptable (pending call) but if the
    # result is in a kept turn we already kept the call; preserve original order.
    kept_entries = [original[i] for i in sorted(keep_indices)]
    dropped_entries = [original[i] for i in range(len(original)) if i not in keep_indices]
    if not dropped_entries:
        # nothing older to compact: optionally prune huge inline outputs
        pruned = _prune_large_outputs(original, cfg.inline_output_cap)
        changed = pruned != original
        if not changed:
            return {
                "compacted": False,
                "entries": original,
                "dropped": [],
                "summary": None,
                "event": None,
                "tokens_before": tokens_before,
                "tokens_after": tokens_before,
            }
        tokens_after = _entry_tokens(pruned)
        summary = deterministic_summary([], max_chars=1000)
        event = {
            "type": "compaction",
            "summary": summary,
            "tokens_before": tokens_before,
            "tokens_after": tokens_after,
            "preserved_recent_turns": cfg.keep_recent_turns,
            "model": None,
            "fallback": True,
            "outputs_pruned": True,
        }
        return {
            "compacted": True,
            "entries": pruned,
            "dropped": [],
            "summary": summary,
            "event": event,
            "tokens_before": tokens_before,
            "tokens_after": tokens_after,
        }

    fallback = False
    summary: str | None = None
    if summary_text and summary_text.strip():
        summary = summary_text.strip()
    elif summary_fn is not None:
        try:
            candidate = summary_fn(dropped_entries)
            if isinstance(candidate, str) and candidate.strip():
                summary = candidate.strip()
        except Exception:
            summary = None
    if not summary:
        summary = deterministic_summary(dropped_entries)
        fallback = True
    kept_entries = _prune_large_outputs(kept_entries, cfg.inline_output_cap)
    tokens_after = _entry_tokens(kept_entries) + estimate_tokens(summary)
    event = {
        "type": "compaction",
        "summary": summary,
        "tokens_before": tokens_before,
        "tokens_after": tokens_after,
        "preserved_recent_turns": cfg.keep_recent_turns,
        "dropped_entries": len(dropped_entries),
        "model": model if not fallback else None,
        "fallback": fallback,
    }
    return {
        "compacted": True,
        "entries": kept_entries,
        "dropped": dropped_entries,
        "summary": summary,
        "event": event,
        "tokens_before": tokens_before,
        "tokens_after": tokens_after,
    }


def context_messages(compacted: dict[str, Any], *, summary_role: str = "system") -> list[dict[str, Any]]:
    """Build OpenAI-style context messages from canonical entries + optional compaction summary.

    Converts canonical message/tool_call/tool_result entries into a compact role/content list for
    loop context assembly. Summary is prepended as a system/user message when present.
    """
    messages: list[dict[str, Any]] = []
    if compacted.get("summary"):
        messages.append({"role": summary_role, "content": "[Compacted context summary]\n" + str(compacted["summary"])})
    for e in compacted.get("entries") or []:
        t = e.get("type")
        if t == "message":
            messages.append({"role": e.get("role"), "content": e.get("content")})
        elif t == "tool_call":
            messages.append({"role": "assistant", "content": "", "tool_calls": [{"id": e.get("id"), "type": "function", "function": {"name": e.get("name"), "arguments": json.dumps(e.get("arguments") or {})}}]})
        elif t == "tool_result":
            content = e.get("output") if e.get("ok") else (e.get("error") or e.get("output") or "")
            messages.append({"role": "tool", "tool_call_id": e.get("tool_call_id"), "name": e.get("name"), "content": str(content)})
    return messages
