#!/usr/bin/env python3
"""Minimal example adapter: call an OpenAI-compatible chat endpoint (e.g. dsfront) for one card.

Run via the swarmboard runner:

    SWARMBOARD_LLM_URL=http://spark0:8888/v1 SWARMBOARD_LLM_MODEL=deepseek-v4.1-flash-1214 \
      python -m swarmboard runner --exec "python examples/openai_chat_adapter.py" --loop

Reads SWARMBOARD_BRIEF / SWARMBOARD_CONTEXT, calls POST {SWARMBOARD_LLM_URL}/chat/completions,
writes result.json (summary, session_id, token metrics, steps=1) and artifacts/response.md.
No third-party dependencies. This is a single-shot example, not a tool-using agent loop; for
multi-step tool use point --exec at a harness (OpenCode, DeepSeek Harness, etc.).
"""

from __future__ import annotations

import json
import os
import sys
import urllib.request


def main() -> int:
    base = os.environ.get("SWARMBOARD_LLM_URL", "http://127.0.0.1:8888/v1").rstrip("/")
    model = os.environ.get("SWARMBOARD_LLM_MODEL", "default")
    api_key = os.environ.get("SWARMBOARD_LLM_API_KEY", "EMPTY")
    brief_path = os.environ.get("SWARMBOARD_BRIEF", "brief.md")
    context_path = os.environ.get("SWARMBOARD_CONTEXT", "context.json")
    workspace = os.environ.get("SWARMBOARD_WORKSPACE", os.getcwd())
    max_steps = os.environ.get("SWARMBOARD_MAX_STEPS")
    if max_steps is not None and int(max_steps) < 1:
        print("max_steps budget is 0", file=sys.stderr)
        return 2
    with open(brief_path, "r", encoding="utf-8") as fh:
        brief = fh.read()
    context = {}
    try:
        with open(context_path, "r", encoding="utf-8") as fh:
            context = json.load(fh)
    except (OSError, ValueError):
        pass
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": "You are a swarmboard worker. Complete the task brief concisely and report what you did."},
            {"role": "user", "content": brief},
        ],
        "temperature": 0,
    }
    req = urllib.request.Request(
        base + "/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + api_key},
    )
    with urllib.request.urlopen(req, timeout=float(os.environ.get("SWARMBOARD_TIMEOUT", "300"))) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    content = ""
    try:
        content = data["choices"][0]["message"]["content"] or ""
    except (KeyError, IndexError, TypeError):
        content = json.dumps(data)[:2000]
    artifacts_dir = os.path.join(workspace, "artifacts")
    os.makedirs(artifacts_dir, exist_ok=True)
    with open(os.path.join(artifacts_dir, "response.md"), "w", encoding="utf-8") as fh:
        fh.write(content + "\n")
    usage = data.get("usage") or {}
    result = {
        "summary": content.strip().splitlines()[0][:300] if content.strip() else "adapter completed",
        "session_id": data.get("id") or context.get("resume_session_id") or "openai-chat",
        "prompt_tokens": int(usage.get("prompt_tokens", 0) or 0),
        "completion_tokens": int(usage.get("completion_tokens", 0) or 0),
        "cost_usd": 0.0,
        "steps": 1,
    }
    with open(os.path.join(workspace, "result.json"), "w", encoding="utf-8") as fh:
        json.dump(result, fh, indent=2, sort_keys=True)
    print(result["summary"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
