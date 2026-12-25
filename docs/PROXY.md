# Built-in LLM proxy (`swarmboard/proxy.py`)

Stdlib-only OpenAI-compatible proxy that fronts an upstream such as `http://llm.internal/v1`
(OpenAI-compatible, OpenRouter-style discovery) or OpenRouter/OpenAI. Designed for the
self-building swarmboard base; the board server/UI/agent loop integrate it via `ProxyConfig` /
`create_proxy_server` (see "Integration" below).

## Endpoints

| Method | Path | Purpose |
|---|---|---|
| POST | `/v1/chat/completions` (also `/chat/completions`) | Streaming SSE + non-streaming chat completions; tool calls/usage pass-through; capability/context validation; concurrency + human preemption |
| GET | `/v1/models` (also `/models`) | All discovered upstream models (+ static/overrides/aliases) with context lengths, max output, input modalities, supported parameters, pricing, capability summary |
| GET | `/v1/models/{id}` | One model's metadata |
| GET | `/health` (`/healthz`, `/proxy/health`, `/api/proxy/health`) | Liveness |
| GET | `/api/proxy/status` (also `/proxy/status`) | Concurrency/human-active/paused state, metrics (admissions/rejections/throttle, human/swarm TTFT+duration, per-model tokens/cost), model discovery state (never includes upstream key) |
| OPTIONS | any | 204 with `Allow: GET, POST, OPTIONS` |

Errors are OpenAI-shaped: `{"error":{"message":...,"type":...,"param":...,"code":...}}`.
Codes include `unauthorized`, `invalid_json`, `invalid_request`, `request_too_large`,
`unsupported_capability`, `max_tokens_too_large`, `context_too_long`, `swarm_paused`, `swarm_busy`,
`human_busy`, `upstream_unavailable`, `model_not_found`, `not_found`.

## Configuration (`ProxyConfig`)

- `upstream_base_url` (default `http://llm.internal/v1`), `upstream_api_key` (default `EMPTY`,
  env/file supplied by caller; never returned/logged), optional `upstream_headers`.
- `total_concurrency` (default 16), `swarm_concurrency` / non-reserve (default 14),
  `human_reserve = total - swarm` (default 2). `human_idle_seconds` (default 60),
  `admission_timeout_seconds` (default 10), `request_timeout_seconds` (default 300),
  `max_body_bytes` (default 25 MiB).
- Upstream resilience: `upstream_max_retries` (default 2, 0-5), `upstream_retry_backoff_seconds`
  (default 0.5, exponential), `upstream_retry_max_delay_seconds` (default 5.0). Retries are attempted
  only before any response bytes are sent to the client (safe for streaming too) for upstream
  429/500/502/503/504 and connection errors; numeric `Retry-After` is honored (capped), and 4xx
  validation/context errors are never retried.
- `discovery_enabled` (default true), `discovery_interval_seconds` (default 60), `static_models`
  (fallback list), `model_overrides` (per-model field overrides), `model_aliases` (alias -> model).
- Auth/classification: `human_keys`, `swarm_keys`, optional `token_classifier(token) -> "human"|"swarm"|None`
  (e.g. board actor-token lookup by actor kind), `require_auth` (default false for localhost/tailnet),
  `default_class` (default `human`), `allow_priority_header` (default false; dev only — bare
  `X-Swarmboard-Priority` headers are not trusted on exposed endpoints).
- Validation: `validate_capabilities`, `validate_context`, `validate_max_tokens` (default true).
- Hooks: `usage_hook(record)` called after each proxied request (class, model, status, tokens, cost,
  ttft_ms, duration_ms, streamed, error, ts) so the board can record model_call events/metrics;
  `verbose` logs only method/path/status (never headers/keys/bodies).

## Auto-discovery (all models, not just tool models)

`ModelRegistry.refresh()` GETs `{upstream_base_url}/models` with the upstream bearer key and reads
OpenRouter/llm.internal metadata: `id`, `context_length`/`max_model_len`, `max_output_tokens`/
`top_provider.max_completion_tokens`, `architecture.input_modalities`, `supported_parameters`,
`pricing`. It merges `static_models`, `model_overrides` and `model_aliases`, refreshes periodically,
and keeps the last known/static models if discovery fails (`models.last_error` in status). Every
discovered model is proxied even if swarmboard itself does not use it; unknown model ids pass
through without validation (upstream decides). For `llm.internal` currently discovered:
`default`/`default-unfiltered` (1,048,576 ctx, 262,144 out, text+image, tools/reasoning),
`qwen3.5-4b`/`qwen3.5-4b-lora` (16,384 ctx, text+image+video, no tools),
`hence-mini-4b` (8,192 ctx, text, no tools).

Validation (when metadata is known): non-text content parts require matching input modality
(`unsupported_capability`); `tools`/`functions`/`tool_choice` require tool support
(`unsupported_capability`); `max_tokens`/`max_completion_tokens` > `max_output_tokens` ->
`max_tokens_too_large`; approximate prompt tokens (~4 chars/token + tool schemas) + requested
max_tokens > `context_length` -> `context_too_long` (documented approximation). Upstream context
errors are mapped to `context_too_long`.

## Human preemption semantics

- Human request receipt (any classified human POST, before admission/validation) marks human-active
  for `human_idle_seconds` (also extended on human completion). Status shows `human_active`/`paused`.
- Swarm requests are admitted only while no human is active and `active_swarm < swarm_concurrency`
  (and total < total_concurrency). While human-active, new swarm requests are rejected immediately
  with HTTP 429, `code: swarm_paused`, `Retry-After: <seconds until idle expiry>`; the worker loop
  treats that as a pause signal, checkpoints after its current turn, and retries after idle.
- Humans are admitted up to `total_concurrency` (reserved slots + unused swarm slots) and never
  wait behind a swarm queue (they may wait for an in-flight swarm stream to finish if total slots
  are momentarily full; timeout -> 429 `human_busy`). Swarm slots full -> waits up to
  `admission_timeout_seconds` then 429 `swarm_busy` (or `swarm_paused` if human activity starts).
- In-flight swarm streams are **never cut mid-response**: they finish the current turn untouched
  ("pause after turn"); the worker pauses before its next model call. No mid-stream preemption.
- State is thread-safe in-process; counters/metrics persist in memory and are exposed via status;
  a restart resets active counters (human-active window resets; clients retry).

## Integration

```python
from swarmboard import proxy

cfg = proxy.ProxyConfig(
    upstream_base_url="http://llm.internal/v1",
    upstream_api_key=os.environ.get("SWARMBOARD_UPSTREAM_KEY", "EMPTY"),
    total_concurrency=16,
    swarm_concurrency=14,
    human_idle_seconds=60,
    token_classifier=lambda token: board_actor_kind_for_token(token),  # "human"/"swarm"/None
    require_auth=True,
    usage_hook=record_model_usage_on_board,
)
srv = proxy.create_proxy_server("127.0.0.1", 8088, cfg)
threading.Thread(target=srv.serve_forever, daemon=True).start()
# srv.policy.status(), srv.registry.list_models(), srv.refresh_models(), srv.status(), srv.server_close()
```

CLI helper `proxy.run_proxy(host, port, config)` prints the listen line and serves until Ctrl+C.
The board server can route `/v1/*`, `/api/proxy/status` and `/health` to this handler or run it as
a separate service; the built-in agent loop calls `http://<proxy>/v1/chat/completions` with a
swarm token, while user harnesses connect to the same endpoint with a human token.

## Tests

`tests/test_proxy.py` (stdlib unittest + fake upstream) covers discovery/all-model proxying,
aliases/overrides, auth/classification/token_classifier, capability/context/max_tokens validation,
upstream error mapping, streaming SSE relay + usage/cost metrics, concurrency/reserve/human
preemption pause-after-turn/resume, human waiting/timeout, status/health/404/OPTIONS, discovery
failure + static fallback.
