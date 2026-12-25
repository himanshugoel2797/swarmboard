"""Configuration loader for swarmboard v7.

Config is a JSON file (path from --config or SWARMBOARD_CONFIG env). Everything has
safe defaults so a zero-config local install works; the fleet deployment config sets
the LLM proxy upstream to http://llm.internal/v1.
"""

from __future__ import annotations

import copy
import json
import os
from typing import Any

DEFAULTS: dict[str, Any] = {
    "server": {
        "host": "127.0.0.1",
        "port": 8765,
        "auth_mode": "token",
        "default_actor": "operator",
        "cors_origin": "",
    },
    "storage": {
        "db_path": "data/swarmboard.db",
        "storage_dir": "data/storage",
        "workspace_root": "data/workspaces",
        "retention": {
            "enabled": True,
            "workspace_keep_days": 7,
            "orphan_grace_seconds": 3600,
            "cleanup_interval_seconds": 3600,
        },
    },
    "proxy": {
        "enabled": True,
        "upstream_base_url": "http://llm.internal/v1",
        "upstream_api_key": "EMPTY",
        "upstream_api_key_env": "",
        "discovery": {"format": "openrouter", "path": "/models", "refresh_seconds": 300},
        "total_concurrency": 16,
        "swarm_concurrency": 14,
        "human_idle_seconds": 60,
        "human_requests_log_content": False,
        "request_timeout_seconds": 600,
        "upstream_max_retries": 2,
        "upstream_retry_backoff_seconds": 0.5,
        "upstream_retry_max_delay_seconds": 5.0,
        "models": {},
    },
    "agents": {
        "enabled": True,
        "poll_seconds": 2.0,
        "max_completion_tokens": 500000,
        "reasoning_effort": {
            "planner": "high",
            "builder": "high",
            "reviewer": "medium",
            "compaction": "low",
        },
        "exploration": {
            "enabled": False,
            "interval_seconds": 60,
            "idle_only": True,
            "cooldown_seconds": 600,
            "max_cycles_per_hour": 2,
            "max_projects_per_cycle": 1,
            "max_proposals": 6,
            "project_ids": [],
        },
        "max_steps": 120,
        "parallel_tools": True,
        "lease_seconds": 1800,
        "heartbeat_seconds": 30,
        "max_attempt_seconds": 3600,
        "max_plan_size": 50,
        "safe_repo_roots": [],
        "planner_auto_intake": True,
        "compaction": {
            "enabled": True,
            "threshold_ratio": 0.5,
            "threshold_tokens": 0,
            "reserve_tokens": 4096,
            "keep_recent_turns": 4,
            "summarize_with_model": True,
            "max_tool_output_inline": 65536,
        },
        "workers": [],
    },
    "notifications": {
        "enabled": False,
        "ntfy_url": "",
        "topic": "ai_agent",
        "min_interval_seconds": 300,
        "max_per_hour": 10,
        "interval_seconds": 60,
        "timeout_seconds": 5,
    },
    "sandbox": {
        "mode": "auto",
        "allow_weak_fallback": False,
        "allowed_env": ["PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "SWARMBOARD_TOKEN_FILE"],
        "command_timeout_seconds": 600,
        "max_output_bytes": 65536,
        "browser_egress_allowlist": [],
    },
}


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def load_config(path: str | None = None) -> dict[str, Any]:
    cfg_path = path or os.environ.get("SWARMBOARD_CONFIG")
    data: dict[str, Any] = {}
    if cfg_path:
        with open(cfg_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    elif os.path.isfile("swarmboard.json"):
        with open("swarmboard.json", "r", encoding="utf-8") as fh:
            data = json.load(fh)
    return _deep_merge(DEFAULTS, data if isinstance(data, dict) else {})


def upstream_api_key(proxy_cfg: dict[str, Any]) -> str:
    env_name = proxy_cfg.get("upstream_api_key_env")
    if env_name and os.environ.get(env_name):
        return os.environ[env_name]
    return str(proxy_cfg.get("upstream_api_key") or "EMPTY")


def resolve_paths(cfg: dict[str, Any], base_dir: str | None = None) -> dict[str, Any]:
    base = base_dir or os.getcwd()
    storage = cfg["storage"]
    out = {}
    for key in ("db_path", "storage_dir", "workspace_root"):
        val = storage.get(key) or DEFAULTS["storage"][key]
        out[key] = val if os.path.isabs(val) else os.path.join(base, val)
    return out
