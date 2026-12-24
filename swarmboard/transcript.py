"""Production transcript adapter.

The single canonical validator/parser lives in ``swarmboard.transcripts``. This module keeps the
service/API-facing helpers (``validate_transcript`` with artifact filename checks, ``summarize_transcript``,
redaction helpers, and the ``TranscriptError`` alias) so there is exactly one validation implementation.
"""

from __future__ import annotations

from typing import Any

from . import transcripts as _t

SCHEMA_VERSION = _t.SCHEMA_VERSION
MAX_BYTES = _t.DEFAULT_MAX_BYTES
MAX_LINES = _t.DEFAULT_MAX_LINES
MAX_INLINE_OUTPUT = _t.INLINE_TOOL_OUTPUT_LIMIT
ROLES = _t.MESSAGE_ROLES
ENTRY_TYPES = ("meta", "message", "tool_call", "tool_result", "result", "error", "event", "compaction")
TranscriptError = _t.TranscriptValidationError


def validate_transcript(
    data: bytes | str | list[dict[str, Any]],
    *,
    card_id: int | None = None,
    attempt_id: int | None = None,
    artifact_filenames: set[str] | None = None,
    max_bytes: int = MAX_BYTES,
    max_lines: int = MAX_LINES,
    max_inline_output: int | None = None,
) -> dict[str, Any]:
    """Validate canonical JSONL via the single validator and return full entries (meta first)."""
    info = _t.validate_transcript(
        data,
        attempt_id=attempt_id,
        card_id=card_id,
        artifact_names=artifact_filenames,
        max_bytes=max_bytes,
        max_lines=max_lines,
    )
    full_entries = [info["meta"]] + list(info.get("entries") or [])
    return {
        "schema_version": info["schema_version"],
        "meta": info["meta"],
        "entries": full_entries,
        "summary": info["summary"],
        "line_count": len(full_entries),
        "counts": info.get("counts") or {},
        "result": info.get("result"),
        "size_bytes": info.get("size_bytes"),
        "sha256": info.get("sha256"),
    }


def summarize_entries(entries: list[dict[str, Any]]) -> str:
    return _t.summarize_validated(entries)


def summarize_transcript(data: bytes | str) -> str:
    try:
        info = _t.validate_transcript(data)
        return str(info.get("summary") or "")
    except Exception:
        try:
            text = data.decode("utf-8", errors="replace") if isinstance(data, (bytes, bytearray)) else str(data)
            entries = _t.parse_jsonl(text)
            return _t.summarize_validated(entries)
        except Exception:
            return "invalid transcript"


def redact_text(text: str | None, secrets: list[str]) -> str:
    return _t.redact_text("" if text is None else str(text), secrets)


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
