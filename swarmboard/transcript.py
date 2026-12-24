"""Canonical transcript schema v1: validation, redaction and summarization.

A transcript is JSONL whose first line is a `meta` entry (schema_version=1) followed by
conversation/tool entries in line order:
  message     {type, role: system|user|assistant, content: str, ts?, seq?}
  tool_call   {type, id, name, arguments: object, ts?}
  tool_result {type, tool_call_id, name?, ok: bool, output?: str, error?: str,
               truncated?: bool, output_artifact?: str (path under artifacts/)}
  result      {type, result: object}       (informational metrics; attempt fields are authoritative)
  error       {type, message: str}
  event       {type, name: str, ...}
stdout/stderr logs are separate artifacts, never transcripts.
"""

from __future__ import annotations

import json
import re
from typing import Any

SCHEMA_VERSION = 1
MAX_BYTES = 25 * 1024 * 1024
MAX_LINES = 100_000
MAX_INLINE_OUTPUT = 64 * 1024
ROLES = ("system", "user", "assistant")
ENTRY_TYPES = ("meta", "message", "tool_call", "tool_result", "result", "error", "event", "compaction")
_SAFE_ARTIFACT_RE = re.compile(r"^[A-Za-z0-9._/-]+$")


class TranscriptError(Exception):
    def __init__(self, code: str, message: str, line: int | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.line = line


def _fail(code: str, message: str, line: int | None = None) -> None:
    raise TranscriptError(code, message, line)


def redact_text(text: str | None, secrets: list[str]) -> str:
    out = "" if text is None else str(text)
    for secret in sorted({s for s in secrets if s}, key=len, reverse=True):
        out = out.replace(secret, "[REDACTED]")
    return out


def redact_obj(obj: Any, secrets: list[str]) -> Any:
    if isinstance(obj, str):
        return redact_text(obj, secrets)
    if isinstance(obj, dict):
        return {k: redact_obj(v, secrets) for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact_obj(v, secrets) for v in obj]
    return obj


def redact_bytes(data: bytes, secrets: list[str]) -> bytes:
    out = data
    for secret in sorted({s for s in secrets if s}, key=len, reverse=True):
        out = out.replace(secret.encode("utf-8"), b"[REDACTED]")
    return out


def _check_artifact_ref(ref: Any, line: int, artifact_filenames: set[str] | None) -> None:
    if not isinstance(ref, str) or not ref.strip():
        _fail("invalid_output_artifact", "output_artifact must be a non-empty string", line)
    norm = ref.strip().replace("\\", "/")
    if norm.startswith("./"):
        norm = norm[2:]
    if norm.startswith("artifacts/"):
        norm = norm[len("artifacts/"):]
    if norm.startswith("/") or ".." in norm.split("/") or not _SAFE_ARTIFACT_RE.match(norm) or not norm:
        _fail("invalid_output_artifact", "output_artifact must be a relative path under artifacts/", line)
    if artifact_filenames is not None and norm not in artifact_filenames:
        _fail("unresolved_artifact_ref", f"output_artifact '{ref}' is not among uploaded artifacts", line)


def validate_transcript(
    data: bytes,
    *,
    card_id: int | None = None,
    attempt_id: int | None = None,
    artifact_filenames: set[str] | None = None,
    max_bytes: int = MAX_BYTES,
    max_lines: int = MAX_LINES,
    max_inline_output: int = MAX_INLINE_OUTPUT,
) -> dict[str, Any]:
    """Validate canonical transcript JSONL and return parsed metadata/entries/summary."""
    if not isinstance(data, (bytes, bytearray)):
        _fail("invalid_transcript", "transcript must be bytes")
    data = bytes(data)
    if len(data) > max_bytes:
        _fail("transcript_too_large", f"transcript exceeds {max_bytes} bytes")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        _fail("invalid_transcript", f"transcript is not valid UTF-8: {exc}")
    raw_lines = text.splitlines()
    if len(raw_lines) > max_lines:
        _fail("transcript_too_large", f"transcript exceeds {max_lines} lines")
    entries: list[dict[str, Any]] = []
    meta: dict[str, Any] | None = None
    tool_calls: set[str] = set()
    for lineno, raw in enumerate(raw_lines, start=1):
        line = raw.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError as exc:
            _fail("invalid_transcript", f"line {lineno} is not valid JSON: {exc}", lineno)
        if not isinstance(obj, dict):
            _fail("invalid_transcript", f"line {lineno} must be a JSON object", lineno)
        t = obj.get("type")
        if t not in ENTRY_TYPES:
            _fail("invalid_entry_type", f"line {lineno} has invalid type {t!r}", lineno)
        if not entries and t != "meta":
            _fail("missing_meta", "first transcript entry must be meta", lineno)
        if t == "meta":
            if meta is not None:
                _fail("duplicate_meta", "only one meta entry is allowed", lineno)
            if obj.get("schema_version") != SCHEMA_VERSION:
                _fail("unsupported_schema_version", f"schema_version must be {SCHEMA_VERSION}", lineno)
            for key in ("producer", "harness", "model", "session_id"):
                if key in obj and obj[key] is not None and not isinstance(obj[key], str):
                    _fail("invalid_meta", f"meta.{key} must be a string", lineno)
            if "redacted" in obj and not isinstance(obj["redacted"], bool):
                _fail("invalid_meta", "meta.redacted must be boolean", lineno)
            if "created_at" in obj and not isinstance(obj["created_at"], (int, float)):
                _fail("invalid_meta", "meta.created_at must be numeric", lineno)
            if obj.get("attempt_id") is not None and attempt_id is not None and int(obj["attempt_id"]) != int(attempt_id):
                _fail("meta_mismatch", "meta.attempt_id does not match upload target", lineno)
            if obj.get("card_id") is not None and card_id is not None and int(obj["card_id"]) != int(card_id):
                _fail("meta_mismatch", "meta.card_id does not match upload target", lineno)
            meta = obj
            entries.append(obj)
            continue
        if t == "message":
            if obj.get("role") not in ROLES:
                _fail("invalid_message", f"line {lineno} role must be one of {ROLES}", lineno)
            if not isinstance(obj.get("content"), str):
                _fail("invalid_message", f"line {lineno} message content must be a string", lineno)
            if "tool_calls" in obj and obj["tool_calls"] is not None:
                _fail("embedded_tool_calls", f"line {lineno} embeds tool_calls; use separate tool_call entries", lineno)
            entries.append(obj)
        elif t == "tool_call":
            call_id = obj.get("id")
            if not isinstance(call_id, str) or not call_id.strip():
                _fail("invalid_tool_call", f"line {lineno} tool_call.id must be a non-empty string", lineno)
            if call_id in tool_calls:
                _fail("duplicate_tool_call_id", f"line {lineno} duplicate tool_call id {call_id!r}", lineno)
            if not isinstance(obj.get("name"), str) or not obj["name"].strip():
                _fail("invalid_tool_call", f"line {lineno} tool_call.name must be a non-empty string", lineno)
            if not isinstance(obj.get("arguments", {}), dict):
                _fail("invalid_tool_call", f"line {lineno} tool_call.arguments must be an object", lineno)
            tool_calls.add(call_id)
            entries.append(obj)
        elif t == "tool_result":
            cid = obj.get("tool_call_id")
            if not isinstance(cid, str) or cid not in tool_calls:
                _fail("orphan_tool_result", f"line {lineno} tool_result must reference a prior tool_call", lineno)
            if "ok" in obj and not isinstance(obj["ok"], bool):
                _fail("invalid_tool_result", f"line {lineno} tool_result.ok must be boolean", lineno)
            output = obj.get("output")
            if output is not None and not isinstance(output, str):
                _fail("invalid_tool_result", f"line {lineno} tool_result.output must be a string", lineno)
            if isinstance(output, str) and len(output.encode("utf-8")) > max_inline_output:
                _fail(
                    "inline_output_too_large",
                    f"line {lineno} inline output exceeds {max_inline_output} bytes; truncate and set output_artifact",
                    lineno,
                )
            if "output_artifact" in obj and obj["output_artifact"] is not None:
                _check_artifact_ref(obj["output_artifact"], lineno, artifact_filenames)
            entries.append(obj)
        elif t == "result":
            if not isinstance(obj.get("result"), dict):
                _fail("invalid_result", f"line {lineno} result.result must be an object", lineno)
            entries.append(obj)
        elif t == "error":
            if not isinstance(obj.get("message"), str):
                _fail("invalid_error", f"line {lineno} error.message must be a string", lineno)
            entries.append(obj)
        elif t == "event":
            if not isinstance(obj.get("name"), str) or not obj["name"].strip():
                _fail("invalid_event", f"line {lineno} event.name must be a non-empty string", lineno)
            entries.append(obj)
        elif t == "compaction":
            if not isinstance(obj.get("summary"), str) or not obj["summary"].strip():
                _fail("invalid_compaction", f"line {lineno} compaction.summary must be a non-empty string", lineno)
            for k in ("tokens_before", "tokens_after"):
                if k in obj and not isinstance(obj[k], int):
                    _fail("invalid_compaction", f"line {lineno} compaction.{k} must be an integer", lineno)
            entries.append(obj)
    if meta is None:
        _fail("missing_meta", "transcript must start with a meta entry")
    summary = summarize_entries(entries)
    return {
        "schema_version": SCHEMA_VERSION,
        "meta": meta,
        "entries": entries,
        "summary": summary,
        "line_count": len(entries),
    }


def summarize_entries(entries: list[dict[str, Any]]) -> str:
    messages = tool_calls = tool_results = errors = events = compactions = 0
    result: dict[str, Any] = {}
    for e in entries:
        t = e.get("type")
        if t == "message":
            messages += 1
        elif t == "tool_call":
            tool_calls += 1
        elif t == "tool_result":
            tool_results += 1
        elif t == "error":
            errors += 1
        elif t == "event":
            events += 1
        elif t == "compaction":
            compactions += 1
        elif t == "result" and isinstance(e.get("result"), dict):
            result = e["result"]
    parts = [f"{len(entries)} entries", f"messages={messages}", f"tool_calls={tool_calls}", f"tool_results={tool_results}"]
    if errors:
        parts.append(f"errors={errors}")
    if events:
        parts.append(f"events={events}")
    if compactions:
        parts.append(f"compactions={compactions}")
    if result.get("summary"):
        parts.append("result: " + str(result["summary"])[:200].replace("\n", " "))
    if result.get("session_id"):
        parts.append(f"session={result['session_id']}")
    try:
        pt = int(result.get("prompt_tokens") or 0)
        ct = int(result.get("completion_tokens") or 0)
        if pt or ct:
            parts.append(f"tokens={pt}+{ct}")
    except (TypeError, ValueError):
        pass
    return "; ".join(parts)[:1000]


def summarize_transcript(data: bytes) -> str:
    try:
        text = data.decode("utf-8", errors="replace")
    except Exception:
        return "invalid transcript"
    entries: list[dict[str, Any]] = []
    for raw in text.splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                entries.append(obj)
        except ValueError:
            entries.append({"type": "event", "name": "raw_line"})
    return summarize_entries(entries)
