# Canonical transcripts (schema v1)

Transcripts are JSONL files uploaded per attempt (`POST /api/attempts/{id}/transcript`), validated on upload and served parsed (`GET /api/attempts/{id}/transcript`) and rendered in the UI viewer. stdout/stderr logs are separate artifacts, never transcripts. Raw transcripts are immutable.

## Format

First line must be `meta`; subsequent lines in order:

```json
{"type":"meta","schema_version":1,"producer":"swarmboard-agent","harness":"builtin","model":"default","session_id":"sess-...","card_id":12,"attempt_id":34,"created_at":1735000000.0,"redacted":false}
{"type":"message","role":"user","content":"Task brief ..."}
{"type":"message","role":"assistant","content":"I will inspect the repo."}
{"type":"tool_call","id":"call_1","name":"shell","arguments":{"cmd":"pytest -q"}}
{"type":"tool_result","tool_call_id":"call_1","name":"shell","ok":true,"output":"3 passed","truncated":false}
{"type":"tool_result","tool_call_id":"call_2","name":"shell","ok":true,"output":"first 64KiB...","truncated":true,"output_artifact":"artifacts/12/ab12cd34_pytest.log"}
{"type":"compaction","summary":"...","tokens_before":120000,"tokens_after":18000,"model":"default","fallback":false}
{"type":"event","name":"attempt_paused","detail":"swarm_paused Retry-After: 30"}
{"type":"error","message":"tool failed"}
{"type":"result","result":{"summary":"implemented feature","prompt_tokens":1000,"completion_tokens":200}}
```

## Rules (validated server-side; HTTP 400 with error code + line)

- `meta` first, exactly once (`duplicate_meta` otherwise), `schema_version == 1`, non-empty `producer`; optional `attempt_id`/`card_id` must match upload target (`meta_mismatch`). Error codes are emitted by the single validator `swarmboard/transcripts.py` (wrapped by `swarmboard/transcript.py`): `empty_transcript`, `invalid_jsonl`, `missing_meta`, `duplicate_meta`, `unsupported_schema_version`, `invalid_meta`, `meta_mismatch`, `invalid_message`, `embedded_tool_calls`, `invalid_tool_call`, `duplicate_tool_call`, `orphan_tool_result`, `duplicate_tool_result`, `invalid_tool_result`, `invalid_artifact_ref`, `unresolved_artifact_ref`, `inline_output_too_large`, `invalid_compaction`, `invalid_result`, `invalid_error`, `unknown_entry_type`, `transcript_too_large`, `transcript_too_many_lines`.
- `message.role` ∈ `system|user|assistant`; `content` string; no embedded `tool_calls` (use `tool_call` entries).
- `tool_call`: unique non-empty `id`, non-empty `name`, object `arguments`.
- `tool_result`: `tool_call_id` must reference a prior `tool_call` (no orphans, no duplicate results); `ok` boolean (failed results need `error` or `output`); `output` string ≤ 64 KiB inline — larger output must be uploaded as an artifact and referenced via `output_artifact` (relative path under `artifacts/`, no traversal, must match an uploaded artifact filename; `truncated: true` requires `output_artifact`).
- `result`: object (informational; attempt fields remain authoritative).
- `error`: string message. `event`: non-empty name. `compaction`: non-empty summary; integer token counts if present.
- Limits: 25 MiB, 100,000 lines, valid UTF-8.

## Compaction vs raw transcript

The agent loop appends canonical `{"type":"compaction","summary":...,"tokens_before":N,"tokens_after":N,...}` entries (rendered as a dedicated compaction block in the UI viewer) and keeps the full raw transcript as the attempt's immutable transcript artifact; compaction summaries/checkpoints are derived state used to rebuild context and resume `Needs Improvement`. Tool outputs exceeding the inline cap are stored as artifacts and referenced from `tool_result` entries.

## UI viewer

The card drawer → Attempts → **View transcript** renders each entry by type (role-coloured messages, tool call arguments, tool results with ok/error/truncated/artifact links, result metrics, errors, events, compaction), with metadata (model, harness, session, sha256, schema version) and a JSONL download link.
