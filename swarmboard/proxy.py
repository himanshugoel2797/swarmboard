"""Built-in OpenAI-compatible LLM proxy for the self-building swarmboard base.

Features (stdlib-only Python 3.10+):
- Serves POST /v1/chat/completions (streaming SSE + non-streaming, tool calls/usage pass-through)
  and GET /v1/models (+ /v1/models/{id}) in front of an OpenAI-compatible upstream such as
  http://llm.internal/v1 or OpenRouter.
- Auto-discovers ALL upstream models from {upstream}/models (OpenRouter/llm.internal metadata:
  context_length/max_output_tokens, architecture.input_modalities, supported_parameters, pricing)
  with periodic refresh, static fallback and config overrides/aliases. Every discovered model is
  proxied, even ones this tool itself does not use.
- Per-model capability/context validation (tools, vision/image, audio, video, max_tokens, approximate
  context length) with clear OpenAI-shaped errors; unknown models pass through.
- Concurrency pools: total_concurrency (default 16), swarm_concurrency/non-reserve (default 14),
  human_reserve = total - swarm. Human requests get reserve + unused swarm slots immediately; swarm
  requests are capped at swarm_concurrency.
- Human preemption: human requests mark human-active for human_idle_seconds (default 60s) on request
  receipt; in-flight swarm streams finish the current turn untouched ("pause after turn"), new swarm
  admissions are rejected with 429 + code ``swarm_paused`` + Retry-After so the worker loop pauses
  and checkpoints before its next model call; admissions resume after the idle window.
- Classification: client API key/token via ``Authorization: Bearer`` or ``x-api-key`` matched against
  configured human/swarm keys or an optional token_classifier callable (e.g. board actor-token lookup
  by actor kind). Bare priority headers are ignored unless allow_priority_header=True (dev only).
- Status/metrics at GET /api/proxy/status (and /proxy/status): active human/swarm, waiting, human-active/
  paused state, admissions/rejections/throttle counts, human/swarm TTFT/duration, per-model tokens/cost,
  discovery state. No prompts/keys are logged or returned; upstream API key is never exposed.

Integration:
    cfg = ProxyConfig(upstream_base_url="http://llm.internal/v1", upstream_api_key="EMPTY")
    srv = create_proxy_server("127.0.0.1", 8088, cfg)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    # srv.policy.status(), srv.refresh_models(), srv.server_address, srv.server_close()
"""

from __future__ import annotations

import dataclasses
import http.client
import json
import math
import os
import socket
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

PROXY_VERSION = "0.1"
DEFAULT_UPSTREAM = "http://llm.internal/v1"
DEFAULT_MAX_BODY_BYTES = 25 * 1024 * 1024
MAX_ERROR_BODY_BYTES = 1024 * 1024
_HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}


_UPSTREAM_RETRYABLE_STATUSES = (429, 500, 502, 503, 504)


def _upstream_retry_delay(attempt: int, base: float, max_delay: float, retry_after: str | None = None) -> float:
    """Exponential backoff for upstream retries; honors numeric Retry-After (capped)."""
    if retry_after:
        try:
            val = float(str(retry_after).strip())
            if val >= 0:
                return min(max_delay, val)
        except ValueError:
            pass
    return min(max_delay, max(0.0, base) * (2 ** attempt))


def _openai_error(message: str, *, code: str, type_: str = "invalid_request_error", param: str | None = None) -> dict[str, Any]:
    return {"error": {"message": message, "type": type_, "param": param, "code": code}}


def _as_int(value: Any) -> int | None:
    try:
        if value is None or isinstance(value, bool):
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_float(value: Any) -> float | None:
    try:
        if value is None or isinstance(value, bool):
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


@dataclass
class ModelInfo:
    id: str
    upstream_id: str | None = None
    context_length: int | None = None
    max_output_tokens: int | None = None
    input_modalities: list[str] | None = None
    supported_parameters: list[str] | None = None
    pricing: dict[str, Any] = field(default_factory=dict)
    owned_by: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    def supports_tools(self) -> bool | None:
        if self.supported_parameters is None:
            return None
        params = {str(x).lower() for x in self.supported_parameters}
        return bool({"tools", "tool_choice", "function_call", "functions"} & params)

    def modalities(self) -> set[str] | None:
        if self.input_modalities is None:
            return None
        return {str(x).lower() for x in self.input_modalities}

    def public(self) -> dict[str, Any]:
        mods = self.modalities()
        tools = self.supports_tools()
        caps = {
            "text": True,
            "image": (("image" in mods) if mods is not None else None),
            "audio": (("audio" in mods) if mods is not None else None),
            "video": (("video" in mods) if mods is not None else None),
            "tools": tools,
            "streaming": True,
            "reasoning": bool(self.supported_parameters and "reasoning" in {str(x).lower() for x in self.supported_parameters}),
        }
        out: dict[str, Any] = {
            "id": self.id,
            "object": "model",
            "created": 0,
            "owned_by": self.owned_by or "upstream",
            "context_length": self.context_length,
            "max_output_tokens": self.max_output_tokens,
            "architecture": {"input_modalities": list(self.input_modalities) if self.input_modalities is not None else None, "output_modalities": ["text"]},
            "supported_parameters": list(self.supported_parameters) if self.supported_parameters is not None else None,
            "pricing": self.pricing or {},
            "capabilities": caps,
        }
        if self.upstream_id and self.upstream_id != self.id:
            out["upstream_id"] = self.upstream_id
        return out


@dataclass
class ProxyConfig:
    upstream_base_url: str = DEFAULT_UPSTREAM
    upstream_api_key: str = "EMPTY"
    upstream_headers: dict[str, str] = field(default_factory=dict)
    total_concurrency: int = 16
    swarm_concurrency: int = 14
    human_idle_seconds: float = 60.0
    admission_timeout_seconds: float = 10.0
    request_timeout_seconds: float = 300.0
    upstream_max_retries: int = 2
    upstream_retry_backoff_seconds: float = 0.5
    upstream_retry_max_delay_seconds: float = 5.0
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES
    discovery_enabled: bool = True
    discovery_interval_seconds: float = 60.0
    model_overrides: dict[str, dict[str, Any]] = field(default_factory=dict)
    model_aliases: dict[str, str] = field(default_factory=dict)
    static_models: list[dict[str, Any]] = field(default_factory=list)
    require_auth: bool = False
    default_class: str = "human"
    human_keys: set[str] = field(default_factory=set)
    swarm_keys: set[str] = field(default_factory=set)
    token_classifier: Callable[[str], str | None] | None = None
    allow_priority_header: bool = False
    validate_capabilities: bool = True
    validate_context: bool = True
    validate_max_tokens: bool = True
    usage_hook: Callable[[dict[str, Any]], Any] | None = None
    verbose: bool = False
    server_name: str = "swarmboard-proxy"

    def __post_init__(self) -> None:
        self.total_concurrency = max(1, int(self.total_concurrency))
        self.swarm_concurrency = max(0, min(int(self.swarm_concurrency), self.total_concurrency))
        self.human_idle_seconds = max(0.0, float(self.human_idle_seconds))
        self.admission_timeout_seconds = max(0.0, float(self.admission_timeout_seconds))
        self.request_timeout_seconds = max(0.1, float(self.request_timeout_seconds))
        self.upstream_max_retries = max(0, min(5, int(self.upstream_max_retries)))
        self.upstream_retry_backoff_seconds = max(0.0, float(self.upstream_retry_backoff_seconds))
        self.upstream_retry_max_delay_seconds = max(0.0, float(self.upstream_retry_max_delay_seconds))
        self.max_body_bytes = max(1024, int(self.max_body_bytes))
        self.discovery_interval_seconds = max(0.0, float(self.discovery_interval_seconds))
        if self.default_class not in ("human", "swarm"):
            self.default_class = "human"
        self.human_keys = {str(k) for k in (self.human_keys or set()) if k}
        self.swarm_keys = {str(k) for k in (self.swarm_keys or set()) if k}
        self.model_aliases = {str(k): str(v) for k, v in (self.model_aliases or {}).items()}
        self.model_overrides = {str(k): dict(v) for k, v in (self.model_overrides or {}).items()}
        self.upstream_base_url = str(self.upstream_base_url or DEFAULT_UPSTREAM).rstrip("/")

    @property
    def human_reserve(self) -> int:
        return max(0, self.total_concurrency - self.swarm_concurrency)


# ---------------------------------------------------------------------------
# model discovery / registry


def _model_from_raw(raw: dict[str, Any]) -> ModelInfo:
    mid = str(raw.get("id") or raw.get("name") or "").strip()
    arch = raw.get("architecture") if isinstance(raw.get("architecture"), dict) else {}
    mods = arch.get("input_modalities") if isinstance(arch, dict) else None
    if mods is None:
        mods = raw.get("input_modalities")
    if isinstance(mods, str):
        mods = [mods]
    params = raw.get("supported_parameters")
    if isinstance(params, str):
        params = [params]
    ctx = _as_int(raw.get("context_length")) or _as_int(raw.get("max_model_len")) or _as_int(raw.get("context_window"))
    max_out = _as_int(raw.get("max_output_tokens"))
    if max_out is None:
        top = raw.get("top_provider") if isinstance(raw.get("top_provider"), dict) else {}
        max_out = _as_int(top.get("max_completion_tokens"))
    if max_out is None:
        max_out = _as_int(raw.get("max_completion_tokens"))
    pricing = raw.get("pricing") if isinstance(raw.get("pricing"), dict) else {}
    return ModelInfo(
        id=mid,
        upstream_id=str(raw.get("upstream_id") or mid),
        context_length=ctx,
        max_output_tokens=max_out,
        input_modalities=[str(x).lower() for x in mods] if isinstance(mods, list) else None,
        supported_parameters=[str(x) for x in params] if isinstance(params, list) else None,
        pricing=dict(pricing),
        owned_by=str(raw.get("owned_by") or raw.get("root") or "") or None,
        raw=dict(raw),
    )


def _apply_override(info: ModelInfo, override: dict[str, Any]) -> ModelInfo:
    data = dataclasses.asdict(info)
    for key in ("upstream_id", "owned_by"):
        if key in override and override[key] is not None:
            data[key] = str(override[key])
    if "context_length" in override:
        data["context_length"] = _as_int(override["context_length"])
    if "max_output_tokens" in override:
        data["max_output_tokens"] = _as_int(override["max_output_tokens"])
    if "input_modalities" in override and override["input_modalities"] is not None:
        data["input_modalities"] = [str(x).lower() for x in override["input_modalities"]]
    if "supported_parameters" in override and override["supported_parameters"] is not None:
        data["supported_parameters"] = [str(x) for x in override["supported_parameters"]]
    if "pricing" in override and isinstance(override["pricing"], dict):
        data["pricing"] = dict(override["pricing"])
    return ModelInfo(**data)


class ModelRegistry:
    """Discovers models from upstream /models and merges static config/overrides/aliases."""

    def __init__(self, config: ProxyConfig):
        self.config = config
        self._lock = threading.Lock()
        self._models: dict[str, ModelInfo] = {}
        self.discovered_at: float | None = None
        self.last_attempt_at: float | None = None
        self.last_error: str | None = None
        self._apply_local_only()
        if config.discovery_enabled:
            self.refresh()

    def _auth_headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if self.config.upstream_api_key:
            headers["Authorization"] = "Bearer " + str(self.config.upstream_api_key)
        headers.update(self.config.upstream_headers or {})
        return headers

    def _apply_aliases(self, models: dict[str, ModelInfo]) -> dict[str, ModelInfo]:
        for alias, target in self.config.model_aliases.items():
            if alias in models:
                continue
            src = models.get(target)
            if src is not None:
                data = dataclasses.asdict(src)
                data["id"] = alias
                data["upstream_id"] = target
                models[alias] = ModelInfo(**data)
        return models

    def _apply_local_only(self) -> None:
        # static models + overrides/aliases; used before discovery or when discovery disabled/fails
        models: dict[str, ModelInfo] = {}
        for raw in self.config.static_models or []:
            if not isinstance(raw, dict):
                continue
            info = _model_from_raw(raw)
            if not info.id:
                continue
            models[info.id] = _apply_override(info, self.config.model_overrides.get(info.id, {}))
        for mid, override in self.config.model_overrides.items():
            if mid in models:
                continue
            if isinstance(override, dict):
                info = _model_from_raw({"id": mid, **override})
                models[mid] = _apply_override(info, override)
        models = self._apply_aliases(models)
        with self._lock:
            # keep previously discovered models if any, replacing/adding local entries
            merged = dict(self._models)
            merged.update(models)
            self._models = self._apply_aliases(merged)

    def refresh(self) -> dict[str, Any]:
        """Fetch upstream /models and rebuild registry; never raises."""
        now = time.time()
        self.last_attempt_at = now
        if not self.config.discovery_enabled:
            return self.status()
        base = urllib.parse.urlsplit(self.config.upstream_base_url)
        if base.scheme not in ("http", "https") or not base.hostname:
            self.last_error = f"invalid upstream_base_url: {self.config.upstream_base_url}"
            return self.status()
        port = base.port or (443 if base.scheme == "https" else 80)
        path = (base.path.rstrip("/") or "") + "/models"
        conn_cls = http.client.HTTPSConnection if base.scheme == "https" else http.client.HTTPConnection
        conn = None
        try:
            conn = conn_cls(base.hostname, port, timeout=min(15.0, self.config.request_timeout_seconds))
            conn.request("GET", path, headers=self._auth_headers())
            resp = conn.getresponse()
            raw = resp.read(5 * 1024 * 1024)
            if resp.status >= 400:
                raise RuntimeError(f"upstream /models returned HTTP {resp.status}")
            data = json.loads(raw.decode("utf-8", errors="replace"))
            entries = data.get("data") if isinstance(data, dict) else None
            if not isinstance(entries, list):
                raise RuntimeError("upstream /models response missing data list")
            discovered: dict[str, ModelInfo] = {}
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                info = _model_from_raw(entry)
                if not info.id:
                    continue
                discovered[info.id] = _apply_override(info, self.config.model_overrides.get(info.id, {}))
            # static models/overrides fill gaps or add models not returned upstream
            for raw_model in self.config.static_models or []:
                if not isinstance(raw_model, dict):
                    continue
                info = _model_from_raw(raw_model)
                if info.id and info.id not in discovered:
                    discovered[info.id] = _apply_override(info, self.config.model_overrides.get(info.id, {}))
            for mid, override in self.config.model_overrides.items():
                if mid not in discovered and isinstance(override, dict):
                    discovered[mid] = _apply_override(_model_from_raw({"id": mid, **override}), override)
            discovered = self._apply_aliases(discovered)
            with self._lock:
                self._models = discovered
                self.discovered_at = time.time()
                self.last_error = None
        except Exception as exc:  # noqa: BLE001 - discovery failure must not crash proxy
            self.last_error = f"{type(exc).__name__}: {exc}"
            self._apply_local_only()
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        return self.status()

    def resolve(self, model_id: str) -> tuple[str, ModelInfo | None]:
        target = self.config.model_aliases.get(model_id, model_id)
        with self._lock:
            info = self._models.get(target)
        return target, info

    def get(self, model_id: str) -> ModelInfo | None:
        target = self.config.model_aliases.get(model_id, model_id)
        with self._lock:
            info = self._models.get(target)
        return info

    def list_models(self) -> list[ModelInfo]:
        with self._lock:
            return [self._models[k] for k in sorted(self._models)]

    def status(self) -> dict[str, Any]:
        with self._lock:
            ids = sorted(self._models)
            count = len(ids)
        return {
            "discovery_enabled": self.config.discovery_enabled,
            "upstream_base_url": self.config.upstream_base_url,
            "count": count,
            "ids": ids,
            "discovered_at": self.discovered_at,
            "last_attempt_at": self.last_attempt_at,
            "last_error": self.last_error,
            "overrides": sorted(self.config.model_overrides),
            "aliases": dict(self.config.model_aliases),
            "static_models": sorted(str(m.get("id")) for m in (self.config.static_models or []) if isinstance(m, dict) and m.get("id")),
        }


# ---------------------------------------------------------------------------
# concurrency / human preemption policy


@dataclass
class Lease:
    cls: str
    acquired_at: float = field(default_factory=time.time)


class ConcurrencyPolicy:
    """Slot budget + human-active preemption state machine (thread-safe)."""

    def __init__(self, config: ProxyConfig):
        self.config = config
        self._cond = threading.Condition()
        self.active_human = 0
        self.active_swarm = 0
        self.waiting_human = 0
        self.waiting_swarm = 0
        self.last_human_activity: float | None = None
        self._counters: dict[str, int] = {
            "admitted_human": 0,
            "admitted_swarm": 0,
            "rejected_human": 0,
            "rejected_swarm": 0,
            "throttled_swarm": 0,
            "completed_human": 0,
            "completed_swarm": 0,
            "errors_human": 0,
            "errors_swarm": 0,
            "human_active_events": 0,
        }
        self._series: dict[str, list[float]] = {
            "human_ttft_ms": [],
            "swarm_ttft_ms": [],
            "human_duration_ms": [],
            "swarm_duration_ms": [],
        }
        self._by_model: dict[str, dict[str, Any]] = {}
        self.last_request: dict[str, Any] | None = None

    # -- state helpers ----------------------------------------------------
    def _human_active_locked(self, now: float) -> bool:
        if self.active_human > 0:
            return True
        if self.last_human_activity is None:
            return False
        return (now - self.last_human_activity) < self.config.human_idle_seconds

    def human_active(self) -> bool:
        with self._cond:
            return self._human_active_locked(time.time())

    def _retry_after_paused_locked(self, now: float) -> int:
        if self.last_human_activity is None:
            return max(1, int(math.ceil(self.config.human_idle_seconds or 1.0)))
        remaining = (self.last_human_activity + self.config.human_idle_seconds) - now
        return max(1, int(math.ceil(remaining)))

    def note_human_request(self, now: float | None = None) -> None:
        now = time.time() if now is None else float(now)
        with self._cond:
            was = self._human_active_locked(now)
            self.last_human_activity = now
            if not was:
                self._counters["human_active_events"] += 1
            self._cond.notify_all()

    def acquire(self, cls: str, timeout: float | None = None) -> tuple[Lease | None, str | None, int]:
        """Acquire a slot. Returns (lease, None, 0) or (None, error_code, retry_after_seconds)."""
        if cls not in ("human", "swarm"):
            return None, "invalid_class", 1
        wait = self.config.admission_timeout_seconds if timeout is None else max(0.0, float(timeout))
        deadline = time.monotonic() + wait
        with self._cond:
            now = time.time()
            if cls == "human":
                was = self._human_active_locked(now)
                self.last_human_activity = now
                if not was:
                    self._counters["human_active_events"] += 1
            while True:
                now = time.time()
                total_active = self.active_human + self.active_swarm
                if cls == "human":
                    if total_active < self.config.total_concurrency:
                        self.active_human += 1
                        self.last_human_activity = now
                        self._counters["admitted_human"] += 1
                        self._cond.notify_all()
                        return Lease("human"), None, 0
                    reason = "human_busy"
                else:
                    if self._human_active_locked(now):
                        self._counters["rejected_swarm"] += 1
                        self._counters["throttled_swarm"] += 1
                        return None, "swarm_paused", self._retry_after_paused_locked(now)
                    if self.active_swarm < self.config.swarm_concurrency and total_active < self.config.total_concurrency:
                        self.active_swarm += 1
                        self._counters["admitted_swarm"] += 1
                        self._cond.notify_all()
                        return Lease("swarm"), None, 0
                    reason = "swarm_busy"
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if cls == "human":
                        self._counters["rejected_human"] += 1
                    else:
                        self._counters["rejected_swarm"] += 1
                    return None, reason, 1
                if cls == "human":
                    self.waiting_human += 1
                else:
                    self.waiting_swarm += 1
                try:
                    self._cond.wait(timeout=min(remaining, 0.1))
                finally:
                    if cls == "human":
                        self.waiting_human = max(0, self.waiting_human - 1)
                    else:
                        self.waiting_swarm = max(0, self.waiting_swarm - 1)

    def release(self, lease: Lease | None) -> None:
        if lease is None:
            return
        now = time.time()
        with self._cond:
            if lease.cls == "human":
                self.active_human = max(0, self.active_human - 1)
                self.last_human_activity = now
            else:
                self.active_swarm = max(0, self.active_swarm - 1)
            self._cond.notify_all()

    # -- metrics ----------------------------------------------------------
    def record_request(
        self,
        cls: str,
        *,
        model: str | None,
        status: int,
        ttft_ms: float | None,
        duration_ms: float,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        cost_usd: float | None = None,
        error: str | None = None,
        streamed: bool = False,
    ) -> None:
        now = time.time()
        with self._cond:
            if cls == "human":
                if ttft_ms is not None:
                    self._series["human_ttft_ms"].append(round(ttft_ms, 3))
                self._series["human_duration_ms"].append(round(duration_ms, 3))
                if error:
                    self._counters["errors_human"] += 1
                elif 200 <= status < 400:
                    self._counters["completed_human"] += 1
            else:
                if ttft_ms is not None:
                    self._series["swarm_ttft_ms"].append(round(ttft_ms, 3))
                self._series["swarm_duration_ms"].append(round(duration_ms, 3))
                if error:
                    self._counters["errors_swarm"] += 1
                elif 200 <= status < 400:
                    self._counters["completed_swarm"] += 1
            for key in list(self._series):
                if len(self._series[key]) > 2000:
                    self._series[key] = self._series[key][-2000:]
            mid = model or "(unknown)"
            bucket = self._by_model.setdefault(
                mid,
                {"requests": 0, "errors": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "cost_usd": 0.0, "streamed": 0},
            )
            bucket["requests"] += 1
            if error or status >= 400:
                bucket["errors"] += 1
            if streamed:
                bucket["streamed"] += 1
            bucket["prompt_tokens"] += int(prompt_tokens or 0)
            bucket["completion_tokens"] += int(completion_tokens or 0)
            bucket["total_tokens"] += int(prompt_tokens or 0) + int(completion_tokens or 0)
            if cost_usd is not None:
                bucket["cost_usd"] += float(cost_usd)
            self.last_request = {
                "ts": now,
                "class": cls,
                "model": mid,
                "status": status,
                "stream": bool(streamed),
                "ttft_ms": round(ttft_ms, 3) if ttft_ms is not None else None,
                "duration_ms": round(duration_ms, 3),
                "prompt_tokens": int(prompt_tokens or 0),
                "completion_tokens": int(completion_tokens or 0),
                "cost_usd": cost_usd,
                "error": error,
            }

    @staticmethod
    def _series_stats(values: list[float]) -> dict[str, Any]:
        if not values:
            return {"count": 0, "avg": None, "max": None}
        return {"count": len(values), "avg": sum(values) / len(values), "max": max(values)}

    def status(self) -> dict[str, Any]:
        now = time.time()
        with self._cond:
            active = self._human_active_locked(now)
            return {
                "total_concurrency": self.config.total_concurrency,
                "swarm_concurrency": self.config.swarm_concurrency,
                "non_reserve_concurrency": self.config.swarm_concurrency,
                "human_reserve": self.config.human_reserve,
                "human_idle_seconds": self.config.human_idle_seconds,
                "active_human": self.active_human,
                "active_swarm": self.active_swarm,
                "active_total": self.active_human + self.active_swarm,
                "waiting_human": self.waiting_human,
                "waiting_swarm": self.waiting_swarm,
                "human_active": active,
                "paused": active,
                "last_human_activity": self.last_human_activity,
                "human_active_events": self._counters["human_active_events"],
                "metrics": {
                    **self._counters,
                    "human_ttft_ms": self._series_stats(self._series["human_ttft_ms"]),
                    "swarm_ttft_ms": self._series_stats(self._series["swarm_ttft_ms"]),
                    "human_duration_ms": self._series_stats(self._series["human_duration_ms"]),
                    "swarm_duration_ms": self._series_stats(self._series["swarm_duration_ms"]),
                    "by_model": {k: dict(v) for k, v in sorted(self._by_model.items())},
                    "last_request": dict(self.last_request) if self.last_request else None,
                },
            }


# ---------------------------------------------------------------------------
# request validation


def _extract_content_modalities(messages: Any) -> set[str]:
    needed: set[str] = set()
    if not isinstance(messages, list):
        return needed
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                ptype = str(part.get("type") or "").lower()
                if "image" in ptype:
                    needed.add("image")
                elif "video" in ptype:
                    needed.add("video")
                elif "audio" in ptype:
                    needed.add("audio")
    return needed


def estimate_prompt_tokens(payload: dict[str, Any]) -> int:
    """Cheap deterministic token estimate (~4 chars/token) for context validation."""
    try:
        text = json.dumps(payload.get("messages") or [], ensure_ascii=False)
        if payload.get("tools"):
            text += json.dumps(payload.get("tools"), ensure_ascii=False)
        if payload.get("functions"):
            text += json.dumps(payload.get("functions"), ensure_ascii=False)
        return max(1, (len(text) + 3) // 4 + 16)
    except (TypeError, ValueError):
        return 1


def validate_chat_request(config: ProxyConfig, model_id: str, info: ModelInfo | None, payload: dict[str, Any]) -> dict[str, Any] | None:
    """Return OpenAI-shaped error dict or None if valid. Unknown metadata skips checks."""
    requested_max = payload.get("max_completion_tokens", payload.get("max_tokens"))
    requested_max_int = _as_int(requested_max) if requested_max is not None else None
    if config.validate_max_tokens and info is not None and info.max_output_tokens is not None and requested_max is not None:
        if requested_max_int is None:
            return _openai_error("max_tokens must be an integer", code="invalid_request", param="max_tokens")
        if requested_max_int > info.max_output_tokens:
            return _openai_error(
                f"max_tokens {requested_max_int} exceeds model {model_id} max_output_tokens {info.max_output_tokens}",
                code="max_tokens_too_large",
                param="max_tokens",
            )
    if config.validate_capabilities and info is not None:
        mods = info.modalities()
        if mods is not None:
            needed = _extract_content_modalities(payload.get("messages"))
            missing = sorted(m for m in needed if m not in mods)
            if missing:
                return _openai_error(
                    f"model {model_id} does not support input modality: {', '.join(missing)} (supported: {', '.join(sorted(mods))})",
                    code="unsupported_capability",
                )
        has_tools = bool(payload.get("tools") or payload.get("functions")) or payload.get("tool_choice") is not None
        if has_tools and info.supports_tools() is False:
            return _openai_error(f"model {model_id} does not support tools/function calling", code="unsupported_capability", param="tools")
    if config.validate_context and info is not None and info.context_length is not None:
        est = estimate_prompt_tokens(payload)
        reserve = requested_max_int if requested_max_int is not None and requested_max_int > 0 else 0
        if est + reserve > info.context_length:
            return _openai_error(
                f"estimated prompt tokens {est} + max_tokens {reserve} exceed model {model_id} context_length {info.context_length} (approximate estimate)",
                code="context_too_long",
            )
    return None


# ---------------------------------------------------------------------------
# HTTP server


class ProxyServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        addr: tuple[str, int],
        config: ProxyConfig | None = None,
        *,
        registry: ModelRegistry | None = None,
        policy: ConcurrencyPolicy | None = None,
    ):
        self.config = config or ProxyConfig()
        self.registry = registry or ModelRegistry(self.config)
        self.policy = policy or ConcurrencyPolicy(self.config)
        self._stop_discovery = threading.Event()
        self._discovery_thread: threading.Thread | None = None
        super().__init__(addr, ProxyHandler)
        if self.config.discovery_enabled and self.config.discovery_interval_seconds > 0:
            self._discovery_thread = threading.Thread(target=self._discovery_loop, name="swarmboard-proxy-discovery", daemon=True)
            self._discovery_thread.start()

    def _discovery_loop(self) -> None:
        while not self._stop_discovery.wait(self.config.discovery_interval_seconds):
            try:
                self.registry.refresh()
            except Exception:
                pass

    def refresh_models(self) -> dict[str, Any]:
        return self.registry.refresh()

    def status(self) -> dict[str, Any]:
        st = self.policy.status()
        return {
            "service": self.config.server_name,
            "version": PROXY_VERSION,
            "upstream_base_url": self.config.upstream_base_url,
            "models": self.registry.status(),
            **st,
        }

    def server_close(self) -> None:
        self._stop_discovery.set()
        if self._discovery_thread is not None:
            self._discovery_thread.join(timeout=1.0)
        super().server_close()


class ProxyHandler(BaseHTTPRequestHandler):
    server_version = "swarmboard-proxy/" + PROXY_VERSION
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        if not getattr(self.server, "config", None) or not self.server.config.verbose:
            return
        # Never log headers/keys/bodies; only method/path/status-style line.
        super().log_message(fmt, *args)

    # -- helpers ----------------------------------------------------------
    @property
    def cfg(self) -> ProxyConfig:
        return self.server.config  # type: ignore[attr-defined]

    @property
    def registry(self) -> ModelRegistry:
        return self.server.registry  # type: ignore[attr-defined]

    @property
    def policy(self) -> ConcurrencyPolicy:
        return self.server.policy  # type: ignore[attr-defined]

    def _send_json(self, status: int, obj: Any, extra_headers: dict[str, str] | None = None) -> None:
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(data)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def _send_error_json(self, status: int, message: str, *, code: str, type_: str = "invalid_request_error", param: str | None = None, extra_headers: dict[str, str] | None = None) -> None:
        self._send_json(status, _openai_error(message, code=code, type_=type_, param=param), extra_headers=extra_headers)

    def _extract_key(self) -> str | None:
        auth = self.headers.get("Authorization") or ""
        if auth.lower().startswith("bearer "):
            token = auth[7:].strip()
            if token:
                return token
        key = self.headers.get("x-api-key")
        if key and key.strip():
            return key.strip()
        return None

    def _classify(self) -> tuple[str | None, str | None]:
        """Return (class, key). class may be None if auth required and unknown."""
        key = self._extract_key()
        if key:
            if self.cfg.token_classifier is not None:
                try:
                    res = self.cfg.token_classifier(key)
                except Exception:
                    res = None
                if res in ("human", "swarm"):
                    return res, key
            if key in self.cfg.swarm_keys:
                return "swarm", key
            if key in self.cfg.human_keys:
                return "human", key
        if self.cfg.allow_priority_header:
            val = (self.headers.get("X-Swarmboard-Priority") or self.headers.get("X-Swarmboard-Class") or "").strip().lower()
            if val in ("human", "swarm"):
                return val, key
        if self.cfg.require_auth:
            return None, key
        return self.cfg.default_class, key

    def _read_body(self) -> tuple[bytes | None, dict[str, Any] | None]:
        length = self.headers.get("Content-Length")
        if length is None:
            return None, _openai_error("Content-Length required", code="invalid_request")
        try:
            n = int(length)
        except ValueError:
            return None, _openai_error("invalid Content-Length", code="invalid_request")
        if n < 0 or n > self.cfg.max_body_bytes:
            return None, _openai_error(f"request body too large (max {self.cfg.max_body_bytes} bytes)", code="request_too_large")
        try:
            data = self.rfile.read(n)
        except OSError:
            return None, _openai_error("failed to read request body", code="invalid_request")
        return data, None

    # -- HTTP methods -----------------------------------------------------
    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.send_header("Allow", "GET, POST, OPTIONS")
        self.end_headers()

    def do_HEAD(self) -> None:  # noqa: N802
        self._handle_get(head=True)

    def do_GET(self) -> None:  # noqa: N802
        self._handle_get(head=False)

    def _handle_get(self, *, head: bool) -> None:
        path = urllib.parse.urlsplit(self.path).path.rstrip("/") or "/"
        if path in ("/health", "/healthz", "/proxy/health", "/api/proxy/health"):
            if head:
                data = json.dumps({"status": "ok", "service": self.cfg.server_name, "version": PROXY_VERSION}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                return
            self._send_json(200, {"status": "ok", "service": self.cfg.server_name, "version": PROXY_VERSION})
            return
        if path in ("/api/proxy/status", "/proxy/status"):
            self._send_json(200, self.server.status())  # type: ignore[attr-defined]
            return
        if path == "/v1/models" or path == "/models":
            cls, _ = self._classify()
            if self.cfg.require_auth and cls is None:
                self._send_error_json(401, "invalid or missing API key", code="unauthorized", type_="authentication_error")
                return
            models = [m.public() for m in self.registry.list_models()]
            self._send_json(200, {"object": "list", "data": models, "has_more": False})
            return
        if path.startswith("/v1/models/"):
            cls, _ = self._classify()
            if self.cfg.require_auth and cls is None:
                self._send_error_json(401, "invalid or missing API key", code="unauthorized", type_="authentication_error")
                return
            mid = urllib.parse.unquote(path[len("/v1/models/") :])
            info = self.registry.get(mid)
            if info is None:
                self._send_error_json(404, f"model '{mid}' not found", code="model_not_found")
                return
            self._send_json(200, info.public())
            return
        self._send_error_json(404, f"no route for GET {path}", code="not_found")

    def do_POST(self) -> None:  # noqa: N802
        path = urllib.parse.urlsplit(self.path).path.rstrip("/") or "/"
        if path not in ("/v1/chat/completions", "/chat/completions"):
            self._send_error_json(404, f"no route for POST {path}", code="not_found")
            return
        arrival = time.monotonic()
        self._stream_recorded = False
        self._current_cls = "swarm"
        self._current_model = None
        self._current_arrival = arrival
        cls, _key = self._classify()
        if self.cfg.require_auth and cls is None:
            self._send_error_json(401, "invalid or missing API key", code="unauthorized", type_="authentication_error")
            return
        cls = cls or self.cfg.default_class
        if cls == "human":
            self.policy.note_human_request()
        raw, err = self._read_body()
        if err is not None:
            code = err["error"]["code"]
            status = 413 if code == "request_too_large" else 400
            self._send_json(status, err)
            return
        try:
            payload = json.loads((raw or b"").decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._send_error_json(400, "request body must be valid JSON", code="invalid_json")
            return
        if not isinstance(payload, dict):
            self._send_error_json(400, "request body must be a JSON object", code="invalid_json")
            return
        requested_model = payload.get("model")
        if not isinstance(requested_model, str) or not requested_model.strip():
            self._send_error_json(400, "model is required", code="invalid_request", param="model")
            return
        upstream_model, info = self.registry.resolve(requested_model)
        verr = validate_chat_request(self.cfg, upstream_model, info, payload)
        if verr is not None:
            self._send_json(400, verr)
            return
        if upstream_model != requested_model:
            payload = dict(payload)
            payload["model"] = upstream_model
        self._current_cls = cls
        self._current_model = upstream_model
        self._current_arrival = arrival
        lease, reason, retry_after = self.policy.acquire(cls)
        if lease is None:
            headers = {"Retry-After": str(max(1, int(retry_after or 1)))}
            messages = {
                "swarm_paused": "swarm admissions paused while human activity is active; resume after the turn",
                "swarm_busy": "swarm concurrency budget is full; retry later",
                "human_busy": "human concurrency slots are full; retry later",
            }
            self._send_error_json(
                429,
                messages.get(reason or "", "proxy admission throttled"),
                code=reason or "busy",
                type_="rate_limit_error",
                extra_headers=headers,
            )
            return
        started = time.monotonic()
        ttft_ms: float | None = None
        status = 502
        error: str | None = None
        prompt_tokens = completion_tokens = 0
        cost_usd: float | None = None
        streamed = bool(payload.get("stream"))
        usage_payload: dict[str, Any] | None = None
        upstream_conn: http.client.HTTPConnection | None = None
        try:
            target_path = self._upstream_path("/chat/completions")
            headers = self._upstream_headers(stream=streamed)
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            max_retries = int(getattr(self.cfg, "upstream_max_retries", 2) or 0)
            retry_base = float(getattr(self.cfg, "upstream_retry_backoff_seconds", 0.5) or 0.0)
            retry_cap = float(getattr(self.cfg, "upstream_retry_max_delay_seconds", 5.0) or 0.0)
            retry_attempt = 0
            while True:
                upstream_conn = self._open_upstream()
                try:
                    upstream_conn.request("POST", target_path, body=body, headers=headers)
                    resp = upstream_conn.getresponse()
                except (OSError, http.client.HTTPException, socket.timeout):
                    try:
                        upstream_conn.close()
                    except Exception:
                        pass
                    upstream_conn = None
                    if retry_attempt < max_retries:
                        time.sleep(_upstream_retry_delay(retry_attempt, retry_base, retry_cap))
                        retry_attempt += 1
                        continue
                    raise
                resp_status = int(resp.status)
                if resp_status in _UPSTREAM_RETRYABLE_STATUSES and retry_attempt < max_retries:
                    retry_after = resp.getheader("Retry-After")
                    try:
                        resp.read(MAX_ERROR_BODY_BYTES)
                    except Exception:
                        pass
                    try:
                        upstream_conn.close()
                    except Exception:
                        pass
                    upstream_conn = None
                    time.sleep(_upstream_retry_delay(retry_attempt, retry_base, retry_cap, retry_after))
                    retry_attempt += 1
                    continue
                break
            ctype = resp.getheader("Content-Type") or "application/json"
            status = resp_status
            if resp_status >= 400:
                err_body = resp.read(MAX_ERROR_BODY_BYTES)
                mapped_status, mapped_body, mapped_ctype, mapped_error = self._map_upstream_error(resp_status, err_body, ctype)
                error = mapped_error
                self._relay_error(mapped_status, mapped_body, mapped_ctype)
                status = mapped_status
                return
            if streamed or "text/event-stream" in ctype.lower():
                streamed = True
                self._relay_stream(resp, resp_status, ctype, started, lambda v: None)
                # _relay_stream writes response; capture metrics from parse
                # Re-read captured values via closure below (we inline instead for clarity)
            else:
                data = resp.read()
                if data:
                    ttft_ms = (time.monotonic() - arrival) * 1000.0
                usage_payload = self._extract_usage_from_bytes(data, ctype)
                if usage_payload:
                    prompt_tokens = int(usage_payload.get("prompt_tokens") or 0)
                    completion_tokens = int(usage_payload.get("completion_tokens") or 0)
                    cost_usd = self._compute_cost(info, prompt_tokens, completion_tokens, usage_payload)
                self.send_response(resp_status)
                self._copy_response_headers(resp, ctype, len(data))
                self.end_headers()
                try:
                    self.wfile.write(data)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    error = "client_disconnected"
        except (BrokenPipeError, ConnectionResetError):
            error = "client_disconnected"
            status = 499
        except (OSError, http.client.HTTPException, socket.timeout) as exc:
            error = type(exc).__name__
            status = 502
            try:
                self._send_error_json(502, "upstream request failed", code="upstream_unavailable", type_="upstream_error")
            except Exception:
                pass
        finally:
            if upstream_conn is not None:
                try:
                    upstream_conn.close()
                except Exception:
                    pass
            duration_ms = (time.monotonic() - started) * 1000.0
            # For streaming path metrics are recorded inside _relay_stream_v2 if used; fallback record here for non-stream.
            if not getattr(self, "_stream_recorded", False):
                self.policy.record_request(
                    cls,
                    model=upstream_model,
                    status=status,
                    ttft_ms=ttft_ms if ttft_ms is not None else ((time.monotonic() - arrival) * 1000.0 if status < 400 and error is None else None),
                    duration_ms=(time.monotonic() - arrival) * 1000.0,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    cost_usd=cost_usd,
                    error=error,
                    streamed=streamed,
                )
                self._emit_usage(
                    cls=cls,
                    model=upstream_model,
                    status=status,
                    ttft_ms=ttft_ms,
                    duration_ms=(time.monotonic() - arrival) * 1000.0,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    cost_usd=cost_usd,
                    error=error,
                    streamed=streamed,
                )
            self.policy.release(lease)

    # -- streaming relay --------------------------------------------------
    def _relay_stream(self, resp: http.client.HTTPResponse, resp_status: int, ctype: str, started: float, _unused: Any) -> None:
        """Relay upstream SSE response; capture usage/model/id; record metrics in finally."""
        cls = getattr(self, "_current_cls", "swarm")
        upstream_model = getattr(self, "_current_model", None)
        arrival = getattr(self, "_current_arrival", started)
        first_byte_time: float | None = None
        usage: dict[str, Any] | None = None
        response_id: str | None = None
        error: str | None = None
        prompt_tokens = completion_tokens = 0
        cost_usd: float | None = None
        status = resp_status
        try:
            self.send_response(resp_status)
            self._copy_response_headers(resp, ctype, None)
            self.send_header("Connection", "close")
            self.close_connection = True
            self.end_headers()
            reader = getattr(resp, "read1", resp.read)
            buf = b""
            while True:
                try:
                    chunk = reader(4096)
                except (OSError, http.client.HTTPException):
                    error = "upstream_stream_error"
                    break
                if not chunk:
                    break
                if first_byte_time is None:
                    first_byte_time = time.monotonic()
                try:
                    self.wfile.write(chunk)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    error = "client_disconnected"
                    status = 499
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    text = line.strip()
                    if not text.startswith(b"data:"):
                        continue
                    data_part = text[5:].strip()
                    if not data_part or data_part == b"[DONE]":
                        continue
                    try:
                        obj = json.loads(data_part.decode("utf-8", errors="replace"))
                    except ValueError:
                        continue
                    if isinstance(obj, dict):
                        if obj.get("id") and response_id is None:
                            response_id = str(obj.get("id"))
                        if isinstance(obj.get("usage"), dict):
                            usage = obj["usage"]
                        if isinstance(obj.get("error"), dict) and error is None:
                            error = str(obj["error"].get("code") or obj["error"].get("message") or "upstream_error")
        except (BrokenPipeError, ConnectionResetError):
            error = "client_disconnected"
            status = 499
        finally:
            if usage:
                prompt_tokens = int(usage.get("prompt_tokens") or 0)
                completion_tokens = int(usage.get("completion_tokens") or 0)
                info = self.registry.get(upstream_model or "") if upstream_model else None
                cost_usd = self._compute_cost(info, prompt_tokens, completion_tokens, usage)
            ttft_ms = ((first_byte_time - arrival) * 1000.0) if first_byte_time is not None else None
            duration_ms = (time.monotonic() - arrival) * 1000.0
            self._stream_recorded = True
            self.policy.record_request(
                cls,
                model=upstream_model,
                status=status,
                ttft_ms=ttft_ms,
                duration_ms=duration_ms,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                cost_usd=cost_usd,
                error=error,
                streamed=True,
            )
            self._emit_usage(
                cls=cls,
                model=upstream_model,
                status=status,
                ttft_ms=ttft_ms,
                duration_ms=duration_ms,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                cost_usd=cost_usd,
                error=error,
                streamed=True,
                response_id=response_id,
            )

    # -- upstream helpers -------------------------------------------------
    def _open_upstream(self) -> http.client.HTTPConnection:
        parsed = urllib.parse.urlsplit(self.cfg.upstream_base_url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise OSError("invalid upstream base url")
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        conn_cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
        return conn_cls(parsed.hostname, port, timeout=self.cfg.request_timeout_seconds)

    def _upstream_path(self, suffix: str) -> str:
        parsed = urllib.parse.urlsplit(self.cfg.upstream_base_url)
        base_path = parsed.path.rstrip("/")
        return (base_path or "") + suffix

    def _upstream_headers(self, *, stream: bool) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream" if stream else "application/json",
        }
        if self.cfg.upstream_api_key:
            headers["Authorization"] = "Bearer " + str(self.cfg.upstream_api_key)
        for k, v in (self.cfg.upstream_headers or {}).items():
            headers[str(k)] = str(v)
        return headers

    def _copy_response_headers(self, resp: http.client.HTTPResponse, ctype: str, content_length: int | None) -> None:
        if ctype:
            self.send_header("Content-Type", ctype)
        if content_length is not None:
            self.send_header("Content-Length", str(content_length))
        self.send_header("Cache-Control", "no-store")
        for k, v in resp.getheaders():
            lk = k.lower()
            if lk in _HOP_BY_HOP or lk in ("content-type", "content-length", "cache-control"):
                continue
            self.send_header(k, v)

    def _relay_error(self, status: int, body: bytes, ctype: str) -> None:
        self.send_response(status)
        if ctype:
            self.send_header("Content-Type", ctype)
        else:
            self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def _map_upstream_error(self, status: int, body: bytes, ctype: str) -> tuple[int, bytes, str, str]:
        text = body.decode("utf-8", errors="replace") if body else ""
        lower = text.lower()
        if status in (400, 413, 422) and any(s in lower for s in ("context length", "context_length", "maximum context", "too many tokens", "context window", "exceeds context")):
            obj = _openai_error("upstream rejected request: context too long", code="context_too_long")
            return 400, json.dumps(obj).encode("utf-8"), "application/json; charset=utf-8", "upstream_context_too_long"
        return status, body, ctype or "application/json; charset=utf-8", f"upstream_http_{status}"

    def _extract_usage_from_bytes(self, data: bytes, ctype: str) -> dict[str, Any] | None:
        if not data:
            return None
        try:
            obj = json.loads(data.decode("utf-8", errors="replace"))
        except ValueError:
            return None
        if isinstance(obj, dict) and isinstance(obj.get("usage"), dict):
            return obj["usage"]
        return None

    def _compute_cost(self, info: ModelInfo | None, prompt_tokens: int, completion_tokens: int, usage: dict[str, Any]) -> float | None:
        # OpenRouter-style usage may include cost; else pricing table per token.
        for key in ("cost", "total_cost"):
            val = _as_float(usage.get(key))
            if val is not None:
                return val
        if info and info.pricing:
            pp = _as_float(info.pricing.get("prompt") or info.pricing.get("input"))
            cp = _as_float(info.pricing.get("completion") or info.pricing.get("output"))
            if pp is not None or cp is not None:
                return (prompt_tokens * (pp or 0.0)) + (completion_tokens * (cp or 0.0))
        return None

    def _emit_usage(self, **record: Any) -> None:
        hook = self.cfg.usage_hook
        if hook is None:
            return
        if "cls" in record:
            record["class"] = record.pop("cls")
        try:
            hook(record)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# factory helpers


def create_proxy_server(
    host: str,
    port: int,
    config: ProxyConfig | None = None,
    *,
    registry: ModelRegistry | None = None,
    policy: ConcurrencyPolicy | None = None,
) -> ProxyServer:
    return ProxyServer((host, int(port)), config or ProxyConfig(), registry=registry, policy=policy)


def run_proxy(
    host: str,
    port: int,
    config: ProxyConfig | None = None,
    *,
    quiet: bool = True,
) -> None:
    cfg = config or ProxyConfig()
    if quiet:
        cfg.verbose = False
    srv = create_proxy_server(host, port, cfg)
    print(
        f"swarmboard proxy listening on http://{host}:{srv.server_address[1]} -> {cfg.upstream_base_url} "
        f"(total={cfg.total_concurrency}, swarm={cfg.swarm_concurrency}, human_reserve={cfg.human_reserve}, "
        f"human_idle={cfg.human_idle_seconds}s, models={srv.registry.status()['count']})",
        flush=True,
    )
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()

# ---------------------------------------------------------------------------
# Embedded integration for the swarmboard v7 HTTP server (ProxyApp)


def config_from_dict(cfg: dict[str, Any] | None = None, **overrides: Any) -> ProxyConfig:
    """Build ProxyConfig from swarmboard v7 config dict (``proxy`` section or flat)."""
    data = dict(cfg or {})
    if isinstance(data.get("proxy"), dict):
        p = data["proxy"]
    else:
        p = data
    disc = p.get("discovery") if isinstance(p.get("discovery"), dict) else {}
    kwargs: dict[str, Any] = {
        "upstream_base_url": p.get("upstream_base_url", DEFAULT_UPSTREAM),
        "upstream_api_key": p.get("upstream_api_key", "EMPTY"),
        "total_concurrency": p.get("total_concurrency", 16),
        "swarm_concurrency": p.get("swarm_concurrency", 14),
        "human_idle_seconds": p.get("human_idle_seconds", 60.0),
        "request_timeout_seconds": p.get("request_timeout_seconds", 300.0),
        "upstream_max_retries": p.get("upstream_max_retries", 2),
        "upstream_retry_backoff_seconds": p.get("upstream_retry_backoff_seconds", 0.5),
        "upstream_retry_max_delay_seconds": p.get("upstream_retry_max_delay_seconds", 5.0),
        "discovery_enabled": bool(p.get("enabled", True)) and bool(disc.get("enabled", True)),
        "discovery_interval_seconds": disc.get("refresh_seconds", p.get("discovery_interval_seconds", 60.0)),
    }
    if isinstance(p.get("models"), dict):
        kwargs["model_overrides"] = p["models"]
    if isinstance(p.get("model_aliases"), dict):
        kwargs["model_aliases"] = p["model_aliases"]
    if isinstance(p.get("static_models"), list):
        kwargs["static_models"] = p["static_models"]
    if p.get("upstream_api_key_env") and os.environ.get(str(p["upstream_api_key_env"])):
        kwargs["upstream_api_key"] = os.environ[str(p["upstream_api_key_env"])]
    if "admission_timeout_seconds" in p:
        kwargs["admission_timeout_seconds"] = p["admission_timeout_seconds"]
    kwargs.update(overrides)
    return ProxyConfig(**kwargs)


class ProxyApp:
    """Proxy mounted inside the swarmboard v7 HTTP server (``server.proxy``).

    API:
        app = build_proxy(config_dict, authenticate, auth_mode="token")
        app.handle_request(handler, method, path, q) -> bool
    ``authenticate(token) -> actor row`` maps board actor tokens to actors; human kind => human
    preemption, agent/runner kind => swarm. In ``--auth none`` mode requests default to human unless
    a token/actor lookup resolves an agent/runner actor.
    """

    def __init__(
        self,
        config: ProxyConfig,
        authenticate: Callable[[str | None], Any] | None = None,
        *,
        auth_mode: str = "token",
        actor_lookup: Callable[[str], Any] | None = None,
        default_class: str | None = None,
    ):
        if default_class:
            config.default_class = default_class
        self.config = config
        self.authenticate = authenticate
        self.actor_lookup = actor_lookup
        self.auth_mode = auth_mode
        self.registry = ModelRegistry(config)
        self.policy = ConcurrencyPolicy(config)
        self._stop_discovery = threading.Event()
        self._discovery_thread: threading.Thread | None = None
        if config.discovery_enabled and config.discovery_interval_seconds > 0:
            self._discovery_thread = threading.Thread(target=self._discovery_loop, name="swarmboard-proxy-discovery", daemon=True)
            self._discovery_thread.start()

    def _discovery_loop(self) -> None:
        while not self._stop_discovery.wait(self.config.discovery_interval_seconds):
            try:
                self.registry.refresh()
            except Exception:
                pass

    def close(self) -> None:
        self._stop_discovery.set()
        if self._discovery_thread is not None:
            self._discovery_thread.join(timeout=1.0)
            self._discovery_thread = None

    def refresh_models(self) -> dict[str, Any]:
        return self.registry.refresh()

    def status(self) -> dict[str, Any]:
        return {
            "service": self.config.server_name,
            "version": PROXY_VERSION,
            "upstream_base_url": self.config.upstream_base_url,
            "models": self.registry.status(),
            **self.policy.status(),
        }

    # -- classification / helpers ----------------------------------------
    def _token_from_headers(self, headers: Any) -> str | None:
        auth = headers.get("Authorization") or ""
        if auth.lower().startswith("bearer "):
            tok = auth[7:].strip()
            if tok:
                return tok
        key = headers.get("x-api-key")
        if key and key.strip():
            return key.strip()
        return None

    def _classify(self, handler: Any) -> tuple[str | None, Any]:
        token = self._token_from_headers(handler.headers)
        actor = None
        if token and self.authenticate is not None:
            try:
                actor = self.authenticate(token)
            except Exception:
                actor = None
        if actor is not None:
            kind = actor["kind"] if hasattr(actor, "keys") else getattr(actor, "kind", None)
            if kind == "human":
                return "human", actor
            if kind in ("agent", "runner"):
                return "swarm", actor
        if self.auth_mode == "none":
            handle = handler.headers.get("X-Swarmboard-Actor")
            if handle and self.actor_lookup is not None:
                try:
                    row = self.actor_lookup(str(handle))
                except Exception:
                    row = None
                if row is not None:
                    kind = row["kind"] if hasattr(row, "keys") else getattr(row, "kind", None)
                    if kind == "human":
                        return "human", row
                    if kind in ("agent", "runner"):
                        return "swarm", row
            return self.config.default_class, None
        return None, None

    def _open_upstream(self) -> http.client.HTTPConnection:
        parsed = urllib.parse.urlsplit(self.config.upstream_base_url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise OSError("invalid upstream base url")
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        conn_cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
        return conn_cls(parsed.hostname, port, timeout=self.config.request_timeout_seconds)

    def _upstream_path(self, suffix: str) -> str:
        parsed = urllib.parse.urlsplit(self.config.upstream_base_url)
        return (parsed.path.rstrip("/") or "") + suffix

    def _upstream_headers(self, *, stream: bool) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "Accept": "text/event-stream" if stream else "application/json"}
        if self.config.upstream_api_key:
            headers["Authorization"] = "Bearer " + str(self.config.upstream_api_key)
        for k, v in (self.config.upstream_headers or {}).items():
            headers[str(k)] = str(v)
        return headers

    def _compute_cost(self, info: ModelInfo | None, prompt_tokens: int, completion_tokens: int, usage: dict[str, Any]) -> float | None:
        for key in ("cost", "total_cost"):
            val = _as_float(usage.get(key))
            if val is not None:
                return val
        if info and info.pricing:
            pp = _as_float(info.pricing.get("prompt") or info.pricing.get("input"))
            cp = _as_float(info.pricing.get("completion") or info.pricing.get("output"))
            if pp is not None or cp is not None:
                return (prompt_tokens * (pp or 0.0)) + (completion_tokens * (cp or 0.0))
        return None

    def _emit_usage(self, **record: Any) -> None:
        hook = self.config.usage_hook
        if hook is None:
            return
        if "cls" in record:
            record["class"] = record.pop("cls")
        try:
            hook(record)
        except Exception:
            pass

    def _error(self, handler: Any, status: int, message: str, *, code: str, type_: str = "invalid_request_error", param: str | None = None, extra_headers: dict[str, str] | None = None) -> None:
        handler._send_json(status, _openai_error(message, code=code, type_=type_, param=param), extra=extra_headers)

    # -- request handler --------------------------------------------------
    def handle_request(self, handler: Any, method: str, path: str, q: dict[str, list[str]] | None = None) -> bool:
        path = path.rstrip("/") or "/"
        if path in ("/api/proxy/status", "/proxy/status") and method == "GET":
            handler._send_json(200, self.status())
            return True
        if path in ("/api/proxy/health", "/v1/health") and method == "GET":
            handler._send_json(200, {"status": "ok", "service": self.config.server_name, "version": PROXY_VERSION})
            return True
        if method == "GET" and path in ("/v1/models", "/models"):
            cls, _actor = self._classify(handler)
            if self.auth_mode == "token" and cls is None:
                self._error(handler, 401, "invalid or missing API key", code="unauthorized", type_="authentication_error")
                return True
            models = [m.public() for m in self.registry.list_models()]
            handler._send_json(200, {"object": "list", "data": models, "has_more": False})
            return True
        if method == "GET" and path.startswith("/v1/models/"):
            cls, _actor = self._classify(handler)
            if self.auth_mode == "token" and cls is None:
                self._error(handler, 401, "invalid or missing API key", code="unauthorized", type_="authentication_error")
                return True
            mid = urllib.parse.unquote(path[len("/v1/models/") :])
            info = self.registry.get(mid)
            if info is None:
                self._error(handler, 404, f"model '{mid}' not found", code="model_not_found")
                return True
            handler._send_json(200, info.public())
            return True
        if method == "POST" and path in ("/v1/chat/completions", "/chat/completions"):
            self._handle_chat(handler)
            return True
        if path.startswith("/v1/") or path.startswith("/api/proxy/"):
            self._error(handler, 404, f"no proxy route for {method} {path}", code="not_found")
            return True
        return False

    def _handle_chat(self, handler: Any) -> None:
        arrival = time.monotonic()
        cls, actor = self._classify(handler)
        if self.auth_mode == "token" and cls is None:
            self._error(handler, 401, "invalid or missing API key", code="unauthorized", type_="authentication_error")
            return
        cls = cls or self.config.default_class
        if cls == "human":
            self.policy.note_human_request()
        try:
            raw = handler._read_body()
        except Exception as exc:
            status = int(getattr(exc, "status", 400) or 400)
            code = str(getattr(exc, "code", "invalid_request") or "invalid_request")
            message = str(getattr(exc, "message", str(exc)) or "invalid request body")
            self._error(handler, status, message, code=code)
            return
        if len(raw or b"") > self.config.max_body_bytes:
            self._error(handler, 413, f"request body too large (max {self.config.max_body_bytes} bytes)", code="request_too_large")
            return
        try:
            payload = json.loads((raw or b"").decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._error(handler, 400, "request body must be valid JSON", code="invalid_json")
            return
        if not isinstance(payload, dict):
            self._error(handler, 400, "request body must be a JSON object", code="invalid_json")
            return
        requested_model = payload.get("model")
        if not isinstance(requested_model, str) or not requested_model.strip():
            self._error(handler, 400, "model is required", code="invalid_request", param="model")
            return
        upstream_model, info = self.registry.resolve(requested_model)
        verr = validate_chat_request(self.config, upstream_model, info, payload)
        if verr is not None:
            handler._send_json(400, verr)
            return
        if upstream_model != requested_model:
            payload = dict(payload)
            payload["model"] = upstream_model
        lease, reason, retry_after = self.policy.acquire(cls)
        if lease is None:
            messages = {
                "swarm_paused": "swarm admissions paused while human activity is active; resume after the turn",
                "swarm_busy": "swarm concurrency budget is full; retry later",
                "human_busy": "human concurrency slots are full; retry later",
            }
            self._error(
                handler,
                429,
                messages.get(reason or "", "proxy admission throttled"),
                code=reason or "busy",
                type_="rate_limit_error",
                extra_headers={"Retry-After": str(max(1, int(retry_after or 1)))},
            )
            return
        streamed = bool(payload.get("stream"))
        ttft_ms: float | None = None
        status = 502
        error: str | None = None
        prompt_tokens = completion_tokens = 0
        cost_usd: float | None = None
        upstream_conn: http.client.HTTPConnection | None = None
        try:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            max_retries = int(getattr(self.config, "upstream_max_retries", 2) or 0)
            retry_base = float(getattr(self.config, "upstream_retry_backoff_seconds", 0.5) or 0.0)
            retry_cap = float(getattr(self.config, "upstream_retry_max_delay_seconds", 5.0) or 0.0)
            retry_attempt = 0
            while True:
                upstream_conn = self._open_upstream()
                try:
                    upstream_conn.request("POST", self._upstream_path("/chat/completions"), body=body, headers=self._upstream_headers(stream=streamed))
                    resp = upstream_conn.getresponse()
                except (OSError, http.client.HTTPException, socket.timeout):
                    try:
                        upstream_conn.close()
                    except Exception:
                        pass
                    upstream_conn = None
                    if retry_attempt < max_retries:
                        time.sleep(_upstream_retry_delay(retry_attempt, retry_base, retry_cap))
                        retry_attempt += 1
                        continue
                    raise
                resp_status = int(resp.status)
                if resp_status in _UPSTREAM_RETRYABLE_STATUSES and retry_attempt < max_retries:
                    retry_after = resp.getheader("Retry-After")
                    try:
                        resp.read(MAX_ERROR_BODY_BYTES)
                    except Exception:
                        pass
                    try:
                        upstream_conn.close()
                    except Exception:
                        pass
                    upstream_conn = None
                    time.sleep(_upstream_retry_delay(retry_attempt, retry_base, retry_cap, retry_after))
                    retry_attempt += 1
                    continue
                break
            ctype = resp.getheader("Content-Type") or "application/json"
            status = resp_status
            if resp_status >= 400:
                err_body = resp.read(MAX_ERROR_BODY_BYTES)
                text = err_body.decode("utf-8", errors="replace") if err_body else ""
                lower = text.lower()
                if resp_status in (400, 413, 422) and any(s in lower for s in ("context length", "context_length", "maximum context", "too many tokens", "context window", "exceeds context")):
                    status = 400
                    body_out = json.dumps(_openai_error("upstream rejected request: context too long", code="context_too_long")).encode("utf-8")
                    ctype_out = "application/json; charset=utf-8"
                    error = "upstream_context_too_long"
                else:
                    body_out = err_body
                    ctype_out = ctype or "application/json; charset=utf-8"
                    error = f"upstream_http_{resp_status}"
                handler._send_bytes(status, body_out, ctype_out)
                return
            if streamed or "text/event-stream" in ctype.lower():
                streamed = True
                # stream relay with local metrics
                first_byte_time: float | None = None
                usage: dict[str, Any] | None = None
                buf = b""
                stream_status = resp_status
                stream_error: str | None = None
                try:
                    handler.send_response(resp_status)
                    handler.send_header("Content-Type", ctype)
                    handler.send_header("Cache-Control", "no-store")
                    for k, v in resp.getheaders():
                        lk = k.lower()
                        if lk in _HOP_BY_HOP or lk in ("content-type", "content-length", "cache-control"):
                            continue
                        handler.send_header(k, v)
                    handler.send_header("Connection", "close")
                    handler.close_connection = True
                    handler.end_headers()
                    reader = getattr(resp, "read1", resp.read)
                    while True:
                        try:
                            chunk = reader(4096)
                        except (OSError, http.client.HTTPException):
                            stream_error = "upstream_stream_error"
                            break
                        if not chunk:
                            break
                        if first_byte_time is None:
                            first_byte_time = time.monotonic()
                        try:
                            handler.wfile.write(chunk)
                            handler.wfile.flush()
                        except (BrokenPipeError, ConnectionResetError):
                            stream_error = "client_disconnected"
                            stream_status = 499
                            break
                        buf += chunk
                        while b"\n" in buf:
                            line, buf = buf.split(b"\n", 1)
                            text = line.strip()
                            if not text.startswith(b"data:"):
                                continue
                            data_part = text[5:].strip()
                            if not data_part or data_part == b"[DONE]":
                                continue
                            try:
                                obj = json.loads(data_part.decode("utf-8", errors="replace"))
                            except ValueError:
                                continue
                            if isinstance(obj, dict) and isinstance(obj.get("usage"), dict):
                                usage = obj["usage"]
                except (BrokenPipeError, ConnectionResetError):
                    stream_error = "client_disconnected"
                    stream_status = 499
                finally:
                    if usage:
                        prompt_tokens = int(usage.get("prompt_tokens") or 0)
                        completion_tokens = int(usage.get("completion_tokens") or 0)
                        cost_usd = self._compute_cost(info, prompt_tokens, completion_tokens, usage)
                    ttft_ms = ((first_byte_time - arrival) * 1000.0) if first_byte_time is not None else None
                    status = stream_status
                    error = stream_error
                return
            data = resp.read()
            if data:
                ttft_ms = (time.monotonic() - arrival) * 1000.0
            usage_payload = None
            try:
                obj = json.loads(data.decode("utf-8", errors="replace"))
                if isinstance(obj, dict) and isinstance(obj.get("usage"), dict):
                    usage_payload = obj["usage"]
            except ValueError:
                pass
            if usage_payload:
                prompt_tokens = int(usage_payload.get("prompt_tokens") or 0)
                completion_tokens = int(usage_payload.get("completion_tokens") or 0)
                cost_usd = self._compute_cost(info, prompt_tokens, completion_tokens, usage_payload)
            handler._send_bytes(resp_status, data, ctype)
        except (BrokenPipeError, ConnectionResetError):
            error = "client_disconnected"
            status = 499
        except (OSError, http.client.HTTPException, socket.timeout) as exc:
            error = type(exc).__name__
            status = 502
            try:
                self._error(handler, 502, "upstream request failed", code="upstream_unavailable", type_="upstream_error")
            except Exception:
                pass
        finally:
            if upstream_conn is not None:
                try:
                    upstream_conn.close()
                except Exception:
                    pass
            # Always record metrics and release the concurrency lease exactly once,
            # for streaming, non-streaming, upstream-error and connection-error paths.
            duration_ms = (time.monotonic() - arrival) * 1000.0
            if ttft_ms is None and status < 400 and error is None:
                ttft_ms = duration_ms
            try:
                self.policy.record_request(
                    cls,
                    model=upstream_model,
                    status=status,
                    ttft_ms=ttft_ms,
                    duration_ms=duration_ms,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    cost_usd=cost_usd,
                    error=error,
                    streamed=streamed,
                )
                _actor_info: dict[str, Any] = {}
                try:
                    if actor is not None:
                        _ad = actor if isinstance(actor, dict) else dict(actor)
                        _actor_info = {"actor_id": _ad.get("id"), "actor_handle": _ad.get("handle")}
                except Exception:
                    _actor_info = {}
                self._emit_usage(
                    cls=cls,
                    model=upstream_model,
                    status=status,
                    ttft_ms=ttft_ms,
                    duration_ms=duration_ms,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    cost_usd=cost_usd,
                    error=error,
                    streamed=streamed,
                    **_actor_info,
                )
            finally:
                self.policy.release(lease)


def build_proxy(
    config: dict[str, Any] | ProxyConfig | None = None,
    authenticate: Callable[[str | None], Any] | None = None,
    *,
    auth_mode: str = "token",
    actor_lookup: Callable[[str], Any] | None = None,
    usage_hook: Callable[[dict[str, Any]], Any] | None = None,
    default_class: str | None = None,
    **overrides: Any,
) -> ProxyApp:
    """Factory for server integration: ``server.proxy = build_proxy(cfg, authenticate, auth_mode=...)``."""
    cfg = config if isinstance(config, ProxyConfig) else config_from_dict(config, **overrides)
    if usage_hook is not None:
        cfg.usage_hook = usage_hook
    return ProxyApp(cfg, authenticate, auth_mode=auth_mode, actor_lookup=actor_lookup, default_class=default_class)
