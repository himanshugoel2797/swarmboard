"""Worker dispatcher: starts one built-in agent runtime loop per configured worker identity,
plus a periodic lease reaper and worker supervision/status registry.

Integration hook called by `swarmboard serve`:
    handle = start_agents(cfg, paths, proxy=proxy_app)
    handle.stop()
    get_workers_status() -> list[dict]
"""

from __future__ import annotations

import json
import os
import threading
import time
from typing import Any

from . import agent as agent_mod, compaction as compaction_mod, db, notify as notify_mod, sandbox as sandbox_mod, service

_WORKERS: dict[str, dict[str, Any]] = {}
_WORKERS_LOCK = threading.Lock()



REASONING_EFFORT_VALUES = ("low", "medium", "high", "xhigh", "max")
DEFAULT_REASONING_EFFORTS = {"planner": "high", "builder": "high", "reviewer": "medium", "compaction": "low"}


def _normalize_effort(value: Any, *, where: str) -> str | None:
    """Normalize a reasoning effort setting. None/''/'default' => omit the parameter."""
    if value is None:
        return None
    v = str(value).strip().lower()
    if v in ("", "default", "none", "off"):
        return "default"
    if v not in REASONING_EFFORT_VALUES:
        raise ValueError(f"invalid reasoning_effort {value!r} for {where}; expected one of {', '.join(REASONING_EFFORT_VALUES)} or 'default'")
    return v


def resolve_reasoning_efforts(role: str, worker: dict[str, Any], agents_cfg: dict[str, Any]) -> tuple[str | None, str | None]:
    """Return (primary_stage_effort, compaction_effort) for a worker role.

    Config precedence:
      primary:    worker.reasoning_effort (str or {stage/...}) > agents.reasoning_effort (str or {stage})
                  > DEFAULT_REASONING_EFFORTS[stage] (planner=high, builder=high, reviewer=medium)
      compaction: worker.compaction_reasoning_effort (or worker.reasoning_effort.compaction)
                  > agents.reasoning_effort.compaction (or agents string) > DEFAULT_REASONING_EFFORTS['compaction'] (low)
    """
    stage = "planner" if role == "planner" else ("reviewer" if role == "reviewer" else "builder")
    cfg_eff = agents_cfg.get("reasoning_effort")
    w_eff = worker.get("reasoning_effort")
    handle = worker.get("handle") or role

    primary_raw: Any = None
    comp_raw: Any = None
    if isinstance(w_eff, dict):
        primary_raw = w_eff.get(stage) if w_eff.get(stage) is not None else w_eff.get("default")
        comp_raw = w_eff.get("compaction")
    elif w_eff is not None:
        primary_raw = w_eff
    if primary_raw is None:
        if isinstance(cfg_eff, dict):
            primary_raw = cfg_eff.get(stage)
        elif cfg_eff is not None:
            primary_raw = cfg_eff
    if primary_raw is None:
        primary_raw = DEFAULT_REASONING_EFFORTS.get(stage)

    if comp_raw is None:
        comp_raw = worker.get("compaction_reasoning_effort")
    if comp_raw is None:
        if isinstance(cfg_eff, dict):
            comp_raw = cfg_eff.get("compaction")
        elif cfg_eff is not None:
            comp_raw = cfg_eff
    if comp_raw is None:
        comp_raw = DEFAULT_REASONING_EFFORTS.get("compaction")

    return (
        _normalize_effort(primary_raw, where=f"worker {handle} ({stage})"),
        _normalize_effort(comp_raw, where=f"worker {handle} (compaction)"),
    )

def get_workers_status() -> list[dict[str, Any]]:
    with _WORKERS_LOCK:
        return [dict(v) for v in _WORKERS.values()]


def _set_worker(handle: str, **fields: Any) -> None:
    with _WORKERS_LOCK:
        entry = _WORKERS.setdefault(handle, {"handle": handle})
        entry.update(fields)
        entry["updated_at"] = time.time()


class AgentsHandle:
    def __init__(
        self,
        stop_event: threading.Event,
        threads: list[threading.Thread],
        reaper_thread: threading.Thread | None = None,
        notify_thread: threading.Thread | None = None,
    ):
        self.stop_event = stop_event
        self.threads = threads
        self.reaper_thread = reaper_thread
        self.notify_thread = notify_thread

    def stop(self, timeout: float = 5.0) -> None:
        self.stop_event.set()
        for t in self.threads:
            t.join(timeout=timeout)
        if self.reaper_thread is not None:
            self.reaper_thread.join(timeout=timeout)
        if self.notify_thread is not None:
            self.notify_thread.join(timeout=timeout)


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


def _exploration_description(project: dict[str, Any], max_proposals: int) -> str:
    return (
        f"Autonomous exploration cycle for project '{project.get('name')}' — the human is idle and there is no active or pending work.\n\n"
        f"Project description:\n{project.get('description') or '(none)'}\n\n"
        f"Repository: {project.get('repo_path') or project.get('repo_url') or '(none)'} (base branch {project.get('base_branch')})\n"
        f"Test command: {project.get('test_command') or '(none)'}\n\n"
        "You are the swarm's research and improvement planner. Inspect the repository (read-only), existing cards, ideas, comments, "
        "recent events/attempts/artifacts, and propose the highest-value next work. Do NOT modify code.\n\n"
        "Focus areas:\n"
        "1. Bug/fix review: find real bugs, regressions, missing edge cases, weak tests, security or performance issues in the current repo and recent changes; create concrete fix tasks.\n"
        "2. Research and iterative development: propose promising research directions, hypotheses, experiments, metrics/evaluation tasks and incremental improvements. "
        "Create ideas (board_create_idea, scope='project') for open-ended/longer-horizon directions and concrete tasks for experiments/implementation.\n"
        "3. Idea refinement: review open project ideas; refine/comment and split clear ones into actionable tasks.\n"
        "4. Follow-ups: review recent cards/comments/verification evidence and propose follow-up fixes or next iterations where warranted.\n\n"
        "Rules:\n"
        f"- Create at most {max_proposals} new tasks total; prefer small, concrete, independently verifiable tasks with explicit acceptance_criteria and verification_instructions (tests/checks/metrics to run).\n"
        "- Avoid duplicates of existing cards or ideas (inspect board_list_cards and board_list_ideas first); no empty epics; no code changes.\n"
        "- For research/experiment tasks state the hypothesis/metric/experiment and how to verify it; for bug tasks state the concrete failure and regression test.\n"
        "- Create tasks Pending (the harness converts them to Backlog when plan approval is required); create ideas with board_create_idea.\n"
        "- Call finish_task with a concise summary of proposals (ids/titles and rationale) as soon as the plan is complete."
    )


def run_exploration_cycle(paths: dict[str, str], cfg: dict[str, Any], proxy: Any = None, conn: Any = None) -> list[dict[str, Any]]:
    """One autonomous exploration pass: when enabled, human idle, and a project has no active/pending work,
    create an exploration plan card so the planner reviews the repo/ideas and proposes research directions,
    bug fixes and follow-up tasks. Rate-limited/cooldown per project; safe to call periodically."""
    ecfg = ((cfg or {}).get("agents") or {}).get("exploration") or {}
    if not ecfg.get("enabled", False):
        return []
    if ecfg.get("idle_only", True):
        fn = None
        if proxy is not None:
            if callable(getattr(proxy, "human_active", None)):
                fn = proxy.human_active
            elif callable(getattr(getattr(proxy, "policy", None), "human_active", None)):
                fn = proxy.policy.human_active
        if fn is None:
            return []
        try:
            if fn():
                return []
        except Exception:
            return []
    own_conn = conn is None
    c = conn if conn is not None else db.connect(paths["db_path"])
    try:
        # planner actor (must have role planner); use configured planner worker if present
        planner_row = None
        workers = ((cfg or {}).get("agents") or {}).get("workers") or []
        for w in workers:
            if isinstance(w, dict) and str(w.get("role") or "") == "planner" and w.get("handle"):
                row = service._get_actor_by_handle(c, str(w["handle"]).strip().lower())
                if row is not None and dict(row).get("role") == "planner":
                    planner_row = row
                    break
        if planner_row is None:
            row = c.execute("SELECT * FROM actors WHERE kind='agent' AND role='planner' AND disabled=0 ORDER BY id LIMIT 1").fetchone()
            if row is None:
                return []
            planner_row = row

        now = db.now()
        try:
            max_per_hour = max(0, int(ecfg.get("max_cycles_per_hour", 2) or 0))
        except (TypeError, ValueError):
            max_per_hour = 2
        try:
            cooldown = max(0.0, float(ecfg.get("cooldown_seconds", 600) or 0))
        except (TypeError, ValueError):
            cooldown = 600.0
        try:
            max_projects = max(1, int(ecfg.get("max_projects_per_cycle", 1) or 1))
        except (TypeError, ValueError):
            max_projects = 1
        try:
            max_proposals = max(1, int(ecfg.get("max_proposals", 6) or 6))
        except (TypeError, ValueError):
            max_proposals = 6

        recent_rows = c.execute(
            "SELECT payload, created_at FROM events WHERE type='exploration_requested' AND created_at > ? ORDER BY id DESC",
            (now - 3600.0,),
        ).fetchall()
        recent: list[tuple[int | None, float]] = []
        for r in recent_rows:
            try:
                payload = json.loads(r["payload"]) if isinstance(r["payload"], str) else (r["payload"] or {})
            except Exception:
                payload = {}
            try:
                recent.append((int(payload.get("project_id")) if payload.get("project_id") is not None else None, float(r["created_at"] or 0)))
            except Exception:
                recent.append((None, float(r["created_at"] or 0)))
        if max_per_hour and len(recent) >= max_per_hour:
            return []

        wanted_ids = {int(x) for x in (ecfg.get("project_ids") or []) if str(x).strip().isdigit()}
        created: list[dict[str, Any]] = []
        for proj in service.list_projects(c):
            if len(created) >= max_projects:
                break
            pid = int(proj["id"])
            if wanted_ids and pid not in wanted_ids:
                continue
            if int(proj.get("paused") or 0) == 1:
                continue
            # cooldown per project
            if cooldown and any(rpid == pid and ts > now - cooldown for rpid, ts in recent):
                continue
            # idle check: no active work/review/improvement/pending claimable work, and no pending Backlog proposals
            counts = c.execute(
                """SELECT
                     SUM(CASE WHEN c.status IN ('In Progress','Pending Review','Needs Improvement') THEN 1 ELSE 0 END) AS active,
                     SUM(CASE WHEN c.status = 'Pending' AND c.kind IN ('task','bug','plan') THEN 1 ELSE 0 END) AS pending,
                     SUM(CASE WHEN c.status = 'Backlog' THEN 1 ELSE 0 END) AS backlog
                   FROM cards c JOIN boards b ON b.id=c.board_id
                   WHERE b.project_id=? AND c.kind IN ('task','bug','plan')""",
                (pid,),
            ).fetchone()
            if int(counts["active"] or 0) > 0 or int(counts["pending"] or 0) > 0 or int(counts["backlog"] or 0) > 0:
                continue
            desc = _exploration_description(dict(proj), max_proposals)
            res = service.create_plan_request(
                c, planner_row, pid,
                title=f"Explore: {proj['name']} — research & improvement cycle",
                description=desc,
            )
            if not res.get("created"):
                continue
            plan_card = res["plan_card"]
            try:
                service._log_event(
                    c,
                    card_id=int(plan_card["id"]),
                    actor_id=int(planner_row["id"]),
                    type_="exploration_requested",
                    payload={"project_id": pid, "plan_card_id": int(plan_card["id"]), "trigger": "idle_exploration", "human_idle": True, "max_proposals": max_proposals},
                )
            except Exception:
                pass
            created.append({"project_id": pid, "plan_card_id": int(plan_card["id"])})
        return created
    finally:
        if own_conn:
            try:
                c.close()
            except Exception:
                pass


def _exploration_loop(paths: dict[str, str], stop_event: threading.Event, cfg: dict[str, Any], proxy: Any = None, interval: float | None = None) -> None:
    """Periodically run the autonomous exploration cycle when the human is idle (config: agents.exploration)."""
    ecfg = ((cfg or {}).get("agents") or {}).get("exploration") or {}
    try:
        every = float(interval if interval is not None else ecfg.get("interval_seconds", 60) or 60)
    except (TypeError, ValueError):
        every = 60.0
    every = max(1.0, every)
    conn = db.connect(paths["db_path"])
    try:
        while not stop_event.is_set():
            try:
                if ecfg.get("enabled", False):
                    run_exploration_cycle(paths, cfg, proxy=proxy, conn=conn)
            except Exception:
                pass
            stop_event.wait(every)
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _notify_loop(paths: dict[str, str], stop_event: threading.Event, cfg: dict[str, Any], interval: float | None = None) -> None:
    """Periodically dispatch high-severity attention notifications to ntfy (when enabled)."""
    ncfg = (cfg or {}).get("notifications") or {}
    try:
        every = float(interval if interval is not None else ncfg.get("interval_seconds", 60) or 60)
    except (TypeError, ValueError):
        every = 60.0
    every = max(1.0, every)
    conn = db.connect(paths["db_path"])
    try:
        while not stop_event.is_set():
            try:
                if ncfg.get("enabled", False) and str(ncfg.get("ntfy_url") or "").strip():
                    notify_mod.send_pending_notifications(conn, cfg)
            except Exception:
                pass
            stop_event.wait(every)
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _reaper_loop(paths: dict[str, str], stop_event: threading.Event, interval: float = 15.0, cfg: dict[str, Any] | None = None) -> None:
    conn = db.connect(paths["db_path"])
    ret = (((cfg or {}).get("storage") or {}).get("retention") or {})
    cleanup_every = float(ret.get("cleanup_interval_seconds", 3600) or 3600)
    last_cleanup = 0.0
    try:
        while not stop_event.is_set():
            try:
                service.reap_expired_claims(conn)
            except Exception:
                pass
            if ret.get("enabled", False) and (time.time() - last_cleanup) >= cleanup_every:
                last_cleanup = time.time()
                try:
                    service.cleanup_storage(
                        conn,
                        paths["storage_dir"],
                        paths.get("workspace_root"),
                        workspace_keep_days=float(ret.get("workspace_keep_days", 7)),
                        orphan_grace_seconds=float(ret.get("orphan_grace_seconds", 3600)),
                    )
                except Exception:
                    pass
            stop_event.wait(interval)
    finally:
        try:
            conn.close()
        except Exception:
            pass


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

    # initial cleanup on startup: this process owns the workers, so any attempt still marked running is orphaned
    try:
        c = db.connect(paths["db_path"])
        try:
            now = db.now()
            with db.transaction(c):
                c.execute("UPDATE attempts SET status='failed', ended_at=?, summary=COALESCE(summary,'worker process restarted'), error='process_restart' WHERE status='running'", (now,))
                c.execute("UPDATE cards SET status='Pending', owner_id=NULL, lease_expires_at=NULL, claim_token_hash=NULL, updated_at=? WHERE status='In Progress'", (now,))
                c.execute("UPDATE cards SET review_owner_id=NULL, review_lease_expires_at=NULL, review_claim_token_hash=NULL, updated_at=? WHERE status='Pending Review'", (now,))
            service.reap_expired_claims(c)
        finally:
            c.close()
    except Exception:
        pass
    reaper_thread = threading.Thread(target=_reaper_loop, args=(paths, stop_event, 15.0, cfg), name="swarmboard-lease-reaper", daemon=True)
    reaper_thread.start()
    notify_thread = threading.Thread(target=_notify_loop, args=(paths, stop_event, cfg), name="swarmboard-notifications", daemon=True)
    notify_thread.start()
    if ((agents_cfg.get("exploration") or {}).get("enabled", False)):
        exploration_thread = threading.Thread(target=_exploration_loop, args=(paths, stop_event, cfg, proxy), name="swarmboard-exploration", daemon=True)
        exploration_thread.start()

    for worker in workers:
        if not isinstance(worker, dict) or not worker.get("handle"):
            continue
        handle = str(worker["handle"]).strip().lower()
        role = str(worker.get("role") or "both")
        token = _read_token(worker)
        if not token:
            _set_worker(handle, role=role, status="no_token", error="token missing/unreadable")
            continue

        def run(worker=worker, handle=handle, role=role, token=token) -> None:
            conn = db.connect(paths["db_path"])
            try:
                try:
                    actor = service.authenticate(conn, token)
                except service.ApiError as exc:
                    _set_worker(handle, role=role, status="auth_error", error=str(exc))
                    return
                if actor["kind"] == "human":
                    _set_worker(handle, role=role, status="disabled", error="human actor not used as worker")
                    return
                if role == "planner" and (dict(actor).get("role") != "planner"):
                    _set_worker(handle, role=role, status="disabled", error="planner role required on actor")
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
                    threshold_ratio=float(comp_cfg.get("threshold_ratio", 0.5)),
                    keep_recent_turns=int(comp_cfg.get("keep_recent_turns", 4)),
                    max_output_reserve_tokens=int(comp_cfg.get("reserve_tokens", 4096)),
                    inline_output_cap=int(comp_cfg.get("max_tool_output_inline", 65536)),
                    threshold_tokens=int(comp_cfg.get("threshold_tokens", 0)),
                    summarize_with_model=bool(comp_cfg.get("summarize_with_model", True)),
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
                if sb_cfg_dict.get("allow_weak_fallback") is not None:
                    sb_kwargs["allow_weak_fallback"] = bool(sb_cfg_dict["allow_weak_fallback"])
                sb_kwargs["workspace_root"] = paths.get("workspace_root") or ""
                try:
                    sb_cfg = sandbox_mod.SandboxConfig(**sb_kwargs)
                except Exception:
                    sb_cfg = sandbox_mod.SandboxConfig()
                primary_effort, compaction_effort = resolve_reasoning_efforts(role, worker, agents_cfg)
                a_cfg = agent_mod.AgentConfig(
                    proxy_url=proxy_url,
                    model=model,
                    token=token,
                    actor_handle=actor["handle"],
                    role=role if role in ("builder", "reviewer", "both", "planner") else "both",
                    workspace_root=os.path.join(paths["workspace_root"], handle),
                    lease_seconds=float(worker.get("lease_seconds") or agents_cfg.get("lease_seconds", 1800)),
                    heartbeat_seconds=float(worker.get("heartbeat_seconds") or agents_cfg.get("heartbeat_seconds", 30)),
                    max_steps=int(worker.get("max_steps") or (40 if role == "planner" else agents_cfg.get("max_steps", 120))),
                    parallel_tools=bool(worker.get("parallel_tools", agents_cfg.get("parallel_tools", True))),
                    max_completion_tokens=int(worker["max_completion_tokens"]) if worker.get("max_completion_tokens") is not None else int(agents_cfg.get("max_completion_tokens", 500_000)),
                    max_attempt_seconds=float(worker.get("max_attempt_seconds") or agents_cfg.get("max_attempt_seconds", 3600)),
                    reasoning_effort=primary_effort,
                    compaction_reasoning_effort=compaction_effort,
                    context_length=context_length,
                    max_output_tokens=max_output,
                    compaction=compaction_cfg,
                    sandbox=sb_cfg,
                    browser_allowlist=list(worker.get("browser_allowlist") or sb_cfg_dict.get("browser_egress_allowlist") or []) + [f"http://127.0.0.1:{int(cfg.get('server', {}).get('port', 8765))}"],
                    runner_name=f"builtin-agent:{handle}",
                    max_plan_size=int(agents_cfg.get("max_plan_size") or 50),
                    safe_repo_roots=[str(x) for x in (agents_cfg.get("safe_repo_roots") or []) if str(x).strip()] + ([paths["workspace_root"]] if paths.get("workspace_root") else []),
                    planner_auto_intake=bool(agents_cfg.get("planner_auto_intake", True)),
                )
                runtime = agent_mod.AgentRuntime(conn, actor, paths["storage_dir"], a_cfg)
                poll_seconds = float(worker.get("poll_seconds") or agents_cfg.get("poll_seconds", 2.0))
                _set_worker(handle, role=role, actor_id=actor["id"], model=model, status="running", started_at=time.time(), error=None)
                backoff = poll_seconds
                while not stop_event.is_set():
                    try:
                        res = runtime.run_once()
                        _set_worker(handle, status="running", last_poll=time.time(), last_result=(res or {}).get("card_id") if isinstance(res, dict) else None, error=None)
                        backoff = poll_seconds
                        if res is None:
                            stop_event.wait(poll_seconds)
                    except Exception as exc:  # keep worker alive; back off on repeated errors
                        _set_worker(handle, status="error", error=f"{type(exc).__name__}: {str(exc)[:300]}", last_error_at=time.time())
                        stop_event.wait(min(30.0, max(2.0, backoff)))
                        backoff = min(30.0, backoff * 2)
            finally:
                _set_worker(handle, status="stopped")
                try:
                    conn.close()
                except Exception:
                    pass

        t = threading.Thread(target=run, name=f"swarmboard-agent-{handle}", daemon=True)
        t.start()
        threads.append(t)
    if not threads:
        stop_event.set()
        try:
            notify_thread.join(timeout=2.0)
        except Exception:
            pass
        return None
    return AgentsHandle(stop_event, threads, reaper_thread, notify_thread)
