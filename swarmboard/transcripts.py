"""Canonical real-transcript schema v1: parser, strict validator, summary.

Canonical JSONL (line order is canonical):
1. First line ``meta``:
   {"type":"meta","schema_version":1,"producer":"...","harness":"...","model":"...",
    "session_id":"...","created_at":<unix ts>,"redacted":true|false,"redaction":?...,
    "attempt_id"?:int,"card_id"?:int}
2. Entries:
   - {"type":"message","role":"system|user|assistant","content":"...", optional "seq","ts"}
     (assistant messages must NOT embed tool_calls in canonical form; use tool_call entries)
   - {"type":"tool_call","id":"call_1","name":"shell","arguments":{...}}
   - {"type":"tool_result","tool_call_id":"call_1","name":"shell","ok":true,
      "output":"..." | "error":"...", optional "truncated":true, "output_artifact":"logs/x.txt"}
   - {"type":"result","result":{"summary":"...","session_id":"...","prompt_tokens":N,
      "completion_tokens":N,"cost_usd":X,"steps":N}}
   - {"type":"error","message":"..."}
   - {"type":"reasoning","content":"..."} (model thinking/reasoning trace, recorded for audit; not re-fed to the model)
- {"type":"compaction","summary":"...","tokens_before":N,"tokens_after":N,...}
   - {"type":"event", ...} (optional extra structured metadata)

stdout/stderr are never a transcript; they belong in a separate logs artifact.
Invalid transcripts are rejected with ``TranscriptValidationError`` (clear code + message);
the server maps that to HTTP 400/413. Raw full transcripts stay immutable; compaction entries
record derived summaries without deleting the full transcript.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

SCHEMA_VERSION = 1
DEFAULT_MAX_BYTES = 25 * 1024 * 1024
DEFAULT_MAX_LINES = 100_000
INLINE_TOOL_OUTPUT_LIMIT = 64 * 1024
MESSAGE_ROLES = ("system", "user", "assistant")


class TranscriptValidationError(ValueError):
    def __init__(self, message: str, *, code: str = "invalid_transcript", line: int | None = None):
        super().__init__(message)
        self.code = code
        self.line = line
        self.message = message


def _err(message: str, *, code: str = "invalid_transcript", line: int | None = None) -> TranscriptValidationError:
    loc = f"line {line}: " if line is not None else ""
    return TranscriptValidationError(loc + message, code=code, line=line)


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _safe_artifact_path(path: str) -> bool:
    if not path or path.startswith("/") or "\\" in path:
        return False
    parts = [p for p in path.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        return False
    return bool(parts)


def _check_artifact_ref(path: Any, artifact_names: set[str] | None, line: int) -> str:
    if not isinstance(path, str) or not path.strip():
        raise _err("output_artifact must be a non-empty string", code="invalid_artifact_ref", line=line)
    p = path.strip()
    if not _safe_artifact_path(p):
        raise _err(f"unsafe output_artifact path '{p}' (must be workspace-relative under artifacts/)", code="invalid_artifact_ref", line=line)
    if artifact_names is not None:
        # accept exact workspace-relative path (logs/x.txt) or artifacts/-prefixed form (artifacts/logs/x.txt)
        candidates = {p, "artifacts/" + p}
        if not (candidates & artifact_names):
            raise _err(f"output_artifact '{p}' does not match any uploaded artifact", code="unresolved_artifact_ref", line=line)
    return p


def parse_jsonl(data: bytes | str, *, max_bytes: int = DEFAULT_MAX_BYTES, max_lines: int = DEFAULT_MAX_LINES) -> list[dict[str, Any]]:
    if isinstance(data, str):
        raw_bytes = data.encode("utf-8")
        text = data
    else:
        raw_bytes = bytes(data)
        text = raw_bytes.decode("utf-8", errors="replace")
    if len(raw_bytes) > max_bytes:
        raise _err(f"transcript too large ({len(raw_bytes)} bytes > {max_bytes})", code="transcript_too_large")
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if len(lines) > max_lines:
        raise _err(f"transcript has too many lines ({len(lines)} > {max_lines})", code="transcript_too_many_lines")
    entries: list[dict[str, Any]] = []
    for i, raw in enumerate(lines, start=1):
        try:
            obj = json.loads(raw)
        except ValueError as exc:
            raise _err(f"invalid JSONL: {exc}", code="invalid_jsonl", line=i)
        if not isinstance(obj, dict):
            raise _err("each transcript line must be a JSON object", code="invalid_jsonl", line=i)
        entries.append(obj)
    return entries


def validate_transcript(
    data: bytes | str | list[dict[str, Any]],
    *,
    attempt_id: int | None = None,
    card_id: int | None = None,
    artifact_names: set[str] | None = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
    max_lines: int = DEFAULT_MAX_LINES,
) -> dict[str, Any]:
    """Validate canonical transcript; return normalized info/summary or raise TranscriptValidationError."""
    if isinstance(data, list):
        entries = [dict(e) for e in data]
        raw_bytes = json.dumps(entries).encode("utf-8")
    else:
        entries = parse_jsonl(data, max_bytes=max_bytes, max_lines=max_lines)
        raw_bytes = data.encode("utf-8") if isinstance(data, str) else bytes(data)
    if not entries:
        raise _err("transcript is empty", code="empty_transcript")
    meta = entries[0]
    if meta.get("type") != "meta":
        raise _err("first line must be a meta entry", code="missing_meta", line=1)
    if meta.get("schema_version") != SCHEMA_VERSION:
        raise _err(f"unsupported schema_version {meta.get('schema_version')!r} (expected {SCHEMA_VERSION})", code="unsupported_schema_version", line=1)
    if not isinstance(meta.get("producer"), str) or not meta.get("producer").strip():
        raise _err("meta.producer is required", code="invalid_meta", line=1)
    if "redacted" in meta and not isinstance(meta["redacted"], bool):
        raise _err("meta.redacted must be boolean", code="invalid_meta", line=1)
    if attempt_id is not None and meta.get("attempt_id") is not None and int(meta["attempt_id"]) != int(attempt_id):
        raise _err(f"meta.attempt_id {meta['attempt_id']} does not match upload target {attempt_id}", code="meta_mismatch", line=1)
    if card_id is not None and meta.get("card_id") is not None and int(meta["card_id"]) != int(card_id):
        raise _err(f"meta.card_id {meta['card_id']} does not match upload target {card_id}", code="meta_mismatch", line=1)

    tool_calls: dict[str, dict[str, Any]] = {}
    tool_results: set[str] = set()
    counts = {
        "lines": len(entries),
        "messages": 0,
        "tool_calls": 0,
        "tool_results": 0,
        "errors": 0,
        "reasoning": 0,
        "compactions": 0,
        "events": 0,
    }
    result_payload: dict[str, Any] | None = None
    for idx, e in enumerate(entries[1:], start=2):
        t = e.get("type")
        if not isinstance(t, str) or not t:
            raise _err("entry missing type", line=idx)
        if t == "meta":
            raise _err("only one meta entry is allowed (must be first)", code="duplicate_meta", line=idx)
        if t == "message":
            role = e.get("role")
            if role not in MESSAGE_ROLES:
                raise _err(f"message.role must be one of {MESSAGE_ROLES} (got {role!r})", code="invalid_message", line=idx)
            if not isinstance(e.get("content"), str):
                raise _err("message.content must be a string", code="invalid_message", line=idx)
            if "tool_calls" in e and e.get("tool_calls") is not None:
                raise _err("canonical messages must not embed tool_calls; use separate tool_call entries", code="embedded_tool_calls", line=idx)
            counts["messages"] += 1
        elif t == "tool_call":
            cid = e.get("id")
            name = e.get("name")
            args = e.get("arguments")
            if not isinstance(cid, str) or not cid.strip():
                raise _err("tool_call.id must be a non-empty string", code="invalid_tool_call", line=idx)
            if cid in tool_calls:
                raise _err(f"duplicate tool_call.id '{cid}'", code="duplicate_tool_call", line=idx)
            if not isinstance(name, str) or not name.strip():
                raise _err("tool_call.name must be a non-empty string", code="invalid_tool_call", line=idx)
            if not isinstance(args, dict):
                raise _err("tool_call.arguments must be an object", code="invalid_tool_call", line=idx)
            tool_calls[cid] = {"name": name}
            counts["tool_calls"] += 1
        elif t == "tool_result":
            cid = e.get("tool_call_id")
            if not isinstance(cid, str) or cid not in tool_calls:
                raise _err(f"tool_result references unknown/prior tool_call_id {cid!r}", code="orphan_tool_result", line=idx)
            if cid in tool_results:
                raise _err(f"duplicate tool_result for tool_call_id '{cid}'", code="duplicate_tool_result", line=idx)
            if not isinstance(e.get("ok"), bool):
                raise _err("tool_result.ok must be boolean", code="invalid_tool_result", line=idx)
            if "name" in e and e["name"] is not None and e["name"] != tool_calls[cid]["name"]:
                raise _err(f"tool_result.name {e.get('name')!r} does not match tool_call.name {tool_calls[cid]['name']!r}", code="invalid_tool_result", line=idx)
            output = e.get("output")
            err = e.get("error")
            if output is not None and not isinstance(output, str):
                raise _err("tool_result.output must be a string", code="invalid_tool_result", line=idx)
            if isinstance(output, str) and len(output.encode("utf-8")) > INLINE_TOOL_OUTPUT_LIMIT:
                raise _err(
                    f"inline tool_result.output exceeds {INLINE_TOOL_OUTPUT_LIMIT} bytes; upload it as an artifact and set output_artifact",
                    code="inline_output_too_large",
                    line=idx,
                )
            if err is not None and not isinstance(err, str):
                raise _err("tool_result.error must be a string", code="invalid_tool_result", line=idx)
            if not e["ok"] and not (err or output):
                raise _err("failed tool_result needs error or output", code="invalid_tool_result", line=idx)
            truncated = e.get("truncated", False)
            if not isinstance(truncated, bool):
                raise _err("tool_result.truncated must be boolean", code="invalid_tool_result", line=idx)
            if "output_artifact" in e and e["output_artifact"] is not None:
                _check_artifact_ref(e["output_artifact"], artifact_names, idx)
            if truncated and not e.get("output_artifact"):
                raise _err("truncated tool_result requires output_artifact", code="invalid_tool_result", line=idx)
            tool_results.add(cid)
            counts["tool_results"] += 1
        elif t == "result":
            res = e.get("result")
            if not isinstance(res, dict):
                raise _err("result.result must be an object", code="invalid_result", line=idx)
            if result_payload is not None:
                raise _err("only one result entry is allowed", code="invalid_result", line=idx)
            for k in ("prompt_tokens", "completion_tokens", "steps"):
                if k in res and res[k] is not None and not _is_int(res[k]):
                    raise _err(f"result.{k} must be an integer", code="invalid_result", line=idx)
            if "cost_usd" in res and res["cost_usd"] is not None and not isinstance(res["cost_usd"], (int, float)):
                raise _err("result.cost_usd must be a number", code="invalid_result", line=idx)
            if "summary" in res and res["summary"] is not None and not isinstance(res["summary"], str):
                raise _err("result.summary must be a string", code="invalid_result", line=idx)
            result_payload = dict(res)
        elif t == "error":
            if not isinstance(e.get("message"), str) or not e.get("message").strip():
                raise _err("error.message must be a non-empty string", code="invalid_error", line=idx)
            counts["errors"] += 1
        elif t == "reasoning":
            if not isinstance(e.get("content"), str) or not e.get("content").strip():
                raise _err("reasoning.content must be a non-empty string", code="invalid_reasoning", line=idx)
            counts["reasoning"] += 1
        elif t == "compaction":
            if not isinstance(e.get("summary"), str) or not e.get("summary").strip():
                raise _err("compaction.summary must be a non-empty string", code="invalid_compaction", line=idx)
            for k in ("tokens_before", "tokens_after"):
                if k in e and e[k] is not None and not _is_int(e[k]):
                    raise _err(f"compaction.{k} must be an integer", code="invalid_compaction", line=idx)
            counts["compactions"] += 1
        elif t == "event":
            counts["events"] += 1
        else:
            raise _err(f"unknown entry type {t!r}", code="unknown_entry_type", line=idx)

    summary = summarize_validated(entries, meta=meta, counts=counts, result_payload=result_payload)
    return {
        "schema_version": SCHEMA_VERSION,
        "meta": meta,
        "entries": entries[1:],
        "counts": counts,
        "result": result_payload,
        "summary": summary,
        "size_bytes": len(raw_bytes),
        "sha256": hashlib.sha256(raw_bytes).hexdigest(),
    }


def summarize_validated(
    entries: list[dict[str, Any]] | None = None,
    *,
    meta: dict[str, Any] | None = None,
    counts: dict[str, int] | None = None,
    result_payload: dict[str, Any] | None = None,
) -> str:
    if entries is not None and counts is None:
        counts = {
            "lines": len(entries),
            "messages": sum(1 for e in entries[1:] if e.get("type") == "message"),
            "tool_calls": sum(1 for e in entries[1:] if e.get("type") == "tool_call"),
            "tool_results": sum(1 for e in entries[1:] if e.get("type") == "tool_result"),
            "errors": sum(1 for e in entries[1:] if e.get("type") == "error"),
            "reasoning": sum(1 for e in entries[1:] if e.get("type") == "reasoning"),
            "compactions": sum(1 for e in entries[1:] if e.get("type") == "compaction"),
            "events": sum(1 for e in entries[1:] if e.get("type") == "event"),
        }
        meta = meta or (entries[0] if entries else {})
        result_payload = result_payload or next((e.get("result") for e in entries[1:] if e.get("type") == "result" and isinstance(e.get("result"), dict)), None)
    counts = counts or {}
    meta = meta or {}
    parts = [
        f"{counts.get('lines', 0)} lines",
        f"messages={counts.get('messages', 0)}",
        f"tool_calls={counts.get('tool_calls', 0)}",
        f"tool_results={counts.get('tool_results', 0)}",
        f"errors={counts.get('errors', 0)}",
    ]
    if meta.get("model"):
        parts.append(f"model={meta['model']}")
    if meta.get("session_id"):
        parts.append(f"session={meta['session_id']}")
    if result_payload:
        if result_payload.get("status"):
            parts.append(f"status={result_payload['status']}")
        if result_payload.get("steps") is not None:
            parts.append(f"steps={result_payload['steps']}")
        pt = int(result_payload.get("prompt_tokens") or 0)
        ct = int(result_payload.get("completion_tokens") or 0)
        if pt or ct:
            parts.append(f"tokens={pt}+{ct}")
        if result_payload.get("summary"):
            parts.append("result: " + str(result_payload["summary"])[:160].replace("\n", " "))
    return "; ".join(parts)[:1000]


def summarize_transcript(data: bytes | str | list[dict[str, Any]], **kwargs: Any) -> str:
    return validate_transcript(data, **kwargs)["summary"]


def redact_text(text: str, secrets: list[str] | tuple[str, ...] | set[str], replacement: str = "[REDACTED]") -> str:
    """Best-effort replacement of known secrets in text (adapters must redact too)."""
    out = text
    for s in sorted({str(x) for x in secrets if x}, key=len, reverse=True):
        if s and s in out:
            out = out.replace(s, replacement)
    return out


def transcript_bytes(entries: list[dict[str, Any]]) -> bytes:
    return ("\n".join(json.dumps(e, ensure_ascii=False, separators=(",", ":"), sort_keys=True) for e in entries) + "\n").encode("utf-8")
