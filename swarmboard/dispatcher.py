"""Worker dispatcher: starts one built-in agent runtime loop per configured worker identity.

Integration hook called by `swarmboard serve`:
    handle = start_agents(cfg, paths, proxy=proxy_app)
    handle.stop()
"""

from __future__ import annotations

import os
import threading
from typing import Any

from . import agent as agent_mod, compaction as compaction_mod, db, sandbox as sandbox_mod, service


class AgentsHandle:
    def __init__(self, stop_event: threading.Event, threads: list[threading.Thread]):
        self.stop_event = stop_event
        self.threads = threads

    def stop(self, timeout: float = 5.0) -> None:
        self.stop_event.set()
        for t in self.threads:
            t.join(timeout=timeout)


def _read_token(worker: dict[str, Any]) -> str | None:
    if worker.get("token"):
        return str(worker["token"])
    env_name = worker.get("token_env")
    if env_name and os.environ.get(env_name):
        return os.environ[env_name]
    tf = worker.get("token_file")
    if tf:
        tf = os.path.expanduser(str(tf))
        if os.path.isfile(tf):
            with open(tf, "r", encoding="utf-8") as fh:
                return fh.read().strip()
    return None


def _local_proxy_url(cfg: dict[str, Any]) -> str:
    srv = cfg.get("server", {})
    host = str(srv.get("host") or "127.0.0.1")
    if host in ("0.0.0.0", "::", ""):
        host = "127.0.0.1"
    port = int(srv.get("port") or 8765)
    return f"http://{host}:{port}/v1"


def start_agents(cfg: dict[str, Any], paths: dict[str, str], proxy: Any = None) -> AgentsHandle | None:
    if proxy is None:
        return None
    agents_cfg = cfg.get("agents", {})
    workers = agents_cfg.get("workers") or []
    if not workers:
        return None
    stop_event = threading.Event()
    threads: list[threading.Thread] = []
    proxy_url = _local_proxy_url(cfg)
    comp_cfg = agents_cfg.get("compaction") or {}
    sb_cfg_dict = cfg.get("sandbox") or {}

    for worker in workers:
        if not isinstance(worker, dict) or not worker.get("handle"):
            continue
        handle = str(worker["handle"]).strip().lower()
        role = str(worker.get("role") or "both")
        token = _read_token(worker)
        if not token:
            continue

        def run(worker=worker, handle=handle, role=role, token=token) -> None:
            conn = db.connect(paths["db_path"])
            try:
                try:
                    actor = service.authenticate(conn, token)
                except service.ApiError:
                    return
                if actor["kind"] == "human":
                    return
                if role == "planner" and (dict(actor).get("role") != "planner"):
                    return
                model = str(worker.get("model") or (cfg.get("proxy", {}).get("default_model") or "default"))
                context_length = int(worker.get("context_length") or 100_000)
                max_output = int(worker.get("max_output_tokens") or 4096)
                try:
                    reg = getattr(proxy, "registry", None)
                    info = reg.get(model) if reg is not None else None
                    if info is not None:
                        if getattr(info, "context_length", None):
                            context_length = int(info.context_length)
                        if getattr(info, "max_output_tokens", None):
                            max_output = min(max_output, int(info.max_output_tokens))
                except Exception:
                    pass
                compaction_cfg = compaction_mod.CompactionConfig(
                    threshold_ratio=float(comp_cfg.get("threshold_ratio", 0.75)),
                    keep_recent_turns=int(comp_cfg.get("keep_recent_turns", 6)),
                    max_output_reserve_tokens=int(comp_cfg.get("reserve_tokens", 4096)),
                    inline_output_cap=int(comp_cfg.get("max_tool_output_inline", 65536)),
                )
                sb_kwargs: dict[str, Any] = {}
                mode = str(sb_cfg_dict.get("mode") or "auto")
                if mode == "fallback":
                    mode = "unprivileged"
                if mode in ("auto", "bubblewrap", "unprivileged"):
                    sb_kwargs["mode"] = mode
                if sb_cfg_dict.get("command_timeout_seconds") is not None:
                    sb_kwargs["default_timeout_seconds"] = float(sb_cfg_dict["command_timeout_seconds"])
                if sb_cfg_dict.get("max_output_bytes") is not None:
                    sb_kwargs["max_output_bytes"] = int(sb_cfg_dict["max_output_bytes"])
                sb_kwargs["workspace_root"] = paths.get("workspace_root") or ""
                try:
                    sb_cfg = sandbox_mod.SandboxConfig(**sb_kwargs)
                except Exception:
                    sb_cfg = sandbox_mod.SandboxConfig()
                a_cfg = agent_mod.AgentConfig(
                    proxy_url=proxy_url,
                    model=model,
                    token=token,
                    actor_handle=actor["handle"],
                    role=role if role in ("builder", "reviewer", "both", "planner") else "both",
                    workspace_root=os.path.join(paths["workspace_root"], handle),
                    lease_seconds=float(worker.get("lease_seconds") or agents_cfg.get("lease_seconds", 1800)),
                    heartbeat_seconds=float(worker.get("heartbeat_seconds") or agents_cfg.get("heartbeat_seconds", 30)),
                    max_steps=int(worker.get("max_steps") or (30 if role == "planner" else agents_cfg.get("max_steps", 60))),
                    max_tokens=int(worker.get("max_tokens") or (8_000_000 if role == "planner" else (4_000_000 if role == "reviewer" else agents_cfg.get("max_tokens", 4_000_000)))),
                    max_attempt_seconds=float(worker.get("max_attempt_seconds") or agents_cfg.get("max_attempt_seconds", 3600)),
                    context_length=context_length,
                    max_output_tokens=max_output,
                    compaction=compaction_cfg,
                    sandbox=sb_cfg,
                    browser_allowlist=list(worker.get("browser_allowlist") or sb_cfg_dict.get("browser_egress_allowlist") or []) + [f"http://127.0.0.1:{int(cfg.get('server', {}).get('port', 8765))}"],
                    runner_name=f"builtin-agent:{handle}",
                )
                runtime = agent_mod.AgentRuntime(conn, actor, paths["storage_dir"], a_cfg)
                runtime.run_loop(poll_seconds=float(worker.get("poll_seconds") or agents_cfg.get("poll_seconds", 2.0)), stop_event=stop_event)
            finally:
                try:
                    conn.close()
                except Exception:
                    pass

        t = threading.Thread(target=run, name=f"swarmboard-agent-{handle}", daemon=True)
        t.start()
        threads.append(t)
    if not threads:
        return None
    return AgentsHandle(stop_event, threads)
