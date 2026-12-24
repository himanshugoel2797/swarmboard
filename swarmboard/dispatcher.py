"""Non-LLM dispatcher/scheduler for swarmboard.

Keeps worker slots busy without doing any model work itself:
- polls the Ready queue and active leases/attempts from the board API
- launches runner workers up to a concurrency budget (max_slots minus human reserve)
- enforces retry policy (max attempts, backoff) and lease hygiene (expired claims are reclaimable;
  stale leases are observed and counted)
- triggers a planner hook when the Ready queue drops below a threshold (no LLM calls here)
- cooperates with the human-priority gateway via a pause file (or pause()/resume())
- claims are the lock: dispatcher only chooses a card and launches a worker; the worker claims the
  specific card, so restart-safe / no double-claims.

Ephemeral scheduling state only; the kanban + attempts/events are the durable record.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from typing import Any, Callable

from .client import ClientError, SwarmboardClient


class Dispatcher:
    def __init__(
        self,
        client: SwarmboardClient,
        workers: list[dict[str, Any]],
        *,
        exec_cmd: str = "mock",
        max_slots: int = 16,
        human_reserve: int = 2,
        max_attempts: int = 3,
        backoff_seconds: float = 30.0,
        planner_threshold: int = 3,
        planner_cooldown_seconds: float = 300.0,
        planner_hook: Callable[[dict[str, Any]], Any] | None = None,
        planner_cmd: str | None = None,
        pause_file: str | None = None,
        log_file: str | None = None,
        launcher: Callable[[dict[str, Any], dict[str, Any]], Any] | None = None,
        lease_seconds: float = 1800.0,
        workspace_root: str | None = None,
        model: str | None = None,
        poll_seconds: float = 5.0,
    ):
        self.client = client
        self.workers = [dict(w) for w in workers]
        self.exec_cmd = exec_cmd
        self.max_slots = int(max_slots)
        self.human_reserve = int(human_reserve)
        self.max_attempts = max(1, int(max_attempts))
        self.backoff_seconds = max(0.0, float(backoff_seconds))
        self.planner_threshold = max(0, int(planner_threshold))
        self.planner_cooldown_seconds = max(0.0, float(planner_cooldown_seconds))
        self.planner_hook = planner_hook
        self.planner_cmd = planner_cmd
        self.pause_file = pause_file
        self.log_file = log_file
        self.launcher = launcher
        self.lease_seconds = float(lease_seconds)
        self.workspace_root = workspace_root
        self.model = model
        self.poll_seconds = float(poll_seconds)
        self._paused = False
        self._last_planner: float | None = None
        self._children: list[dict[str, Any]] = []
        self._seen_stale: set[int] = set()
        self.events: list[dict[str, Any]] = []
        self._metrics: dict[str, Any] = {
            "ticks": 0,
            "launches": 0,
            "worker_exits": 0,
            "worker_failures": 0,
            "conflicts": 0,
            "launch_failures": 0,
            "backoff_skipped": 0,
            "max_attempts_skipped": 0,
            "stale_leases_seen": 0,
            "planner_triggers": 0,
            "pause_ticks": 0,
            "api_errors": 0,
        }

    # -- pause cooperation -------------------------------------------------
    def pause(self) -> None:
        self._paused = True

    def resume(self) -> None:
        self._paused = False

    def is_paused(self) -> bool:
        if self._paused:
            return True
        return bool(self.pause_file and os.path.exists(self.pause_file))

    # -- logging / metrics -------------------------------------------------
    def _log(self, event: str, **fields: Any) -> None:
        entry = {"ts": time.time(), "event": event, **fields}
        self.events.append(entry)
        if len(self.events) > 500:
            self.events = self.events[-500:]
        if self.log_file:
            try:
                with open(self.log_file, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n")
            except OSError:
                pass

    def metrics(self) -> dict[str, Any]:
        out = dict(self._metrics)
        out["running_children"] = len(self._children)
        out["paused"] = self.is_paused()
        out["events"] = len(self.events)
        return out

    # -- worker selection / launching -------------------------------------
    def _pick_worker(self, card: dict[str, Any], slots: dict[str, int]) -> dict[str, Any] | None:
        card_labels = set(card.get("labels") or [])
        candidates = []
        for idx, worker in enumerate(self.workers):
            handle = str(worker.get("handle") or f"worker-{idx + 1}")
            max_slots = max(1, int(worker.get("max_slots", 1)))
            if slots.get(handle, 0) >= max_slots:
                continue
            wanted = set(worker.get("labels") or worker.get("roles") or [])
            if wanted and not (wanted & card_labels):
                continue
            candidates.append((0 if (wanted & card_labels) else 1, slots.get(handle, 0), idx, worker, handle))
        if not candidates:
            return None
        candidates.sort(key=lambda x: (x[0], x[1], x[2]))
        return candidates[0][3]

    def _default_launch(self, card: dict[str, Any], worker: dict[str, Any]) -> None:
        handle = str(worker.get("handle") or "worker")
        cmd = [
            sys.executable,
            "-m",
            "swarmboard",
            "runner",
            "--card",
            str(card["id"]),
            "--exec",
            str(worker.get("exec") or self.exec_cmd),
            "--url",
            self.client.url,
            "--lease",
            str(self.lease_seconds),
        ]
        model = worker.get("model") or self.model
        if model:
            cmd += ["--model", str(model)]
        workspace = worker.get("workspace") or self.workspace_root
        if workspace:
            cmd += ["--workspace", str(workspace)]
        env = dict(os.environ)
        env["SWARMBOARD_WORKER_HANDLE"] = handle
        # Never put credentials in argv (visible in process listings): pass via the child env.
        if worker.get("token"):
            env["SWARMBOARD_TOKEN"] = str(worker["token"])
        elif worker.get("token_file"):
            env["SWARMBOARD_TOKEN_FILE"] = str(worker["token_file"])
        elif worker.get("actor"):
            env["SWARMBOARD_ACTOR"] = str(worker["actor"])
        elif self.client.token:
            env["SWARMBOARD_TOKEN"] = str(self.client.token)
        elif self.client.token_file:
            env["SWARMBOARD_TOKEN_FILE"] = str(self.client.token_file)
        elif self.client.actor:
            env["SWARMBOARD_ACTOR"] = str(self.client.actor)
        popen_kwargs: dict[str, Any] = {
            "env": env,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            popen_kwargs["start_new_session"] = True
        proc = subprocess.Popen(cmd, **popen_kwargs)
        self._children.append({"proc": proc, "card_id": card["id"], "worker": handle, "started": time.time()})
        self._log("child_started", card_id=card["id"], worker=handle, pid=proc.pid)

    def _launch(self, card: dict[str, Any], worker: dict[str, Any]) -> None:
        if self.launcher is not None:
            self.launcher(card, worker)
        else:
            self._default_launch(card, worker)

    def _reap_children(self) -> None:
        alive = []
        for child in self._children:
            rc = child["proc"].poll()
            if rc is None:
                alive.append(child)
                continue
            self._metrics["worker_exits"] += 1
            if rc != 0:
                self._metrics["worker_failures"] += 1
            self._log("worker_exit", card_id=child["card_id"], worker=child["worker"], returncode=rc)
        self._children = alive

    def _trigger_planner(self, info: dict[str, Any]) -> None:
        self._metrics["planner_triggers"] += 1
        self._log("planner_trigger", **info)
        if self.planner_hook is not None:
            try:
                self.planner_hook(info)
            except Exception as exc:
                self._log("planner_hook_error", error=str(exc))
            return
        if self.planner_cmd:
            env = dict(os.environ)
            for k, v in info.items():
                env[f"SWARMBOARD_PLANNER_{str(k).upper()}"] = str(v)
            try:
                subprocess.run(self.planner_cmd, shell=True, env=env, timeout=60, check=False)
            except Exception as exc:
                self._log("planner_cmd_error", error=str(exc))

    # -- main tick ---------------------------------------------------------
    def tick(self) -> dict[str, Any]:
        now = time.time()
        self._metrics["ticks"] += 1
        self._reap_children()
        paused = self.is_paused()
        if paused:
            self._metrics["pause_ticks"] += 1
        try:
            ready_cards = self.client.cards(ready=True, limit=200)
            all_cards = self.client.cards(limit=1000)
        except ClientError as exc:
            self._metrics["api_errors"] += 1
            self._log("api_error", error=str(exc))
            summary = {"ts": now, "error": str(exc), "paused": paused}
            self._metrics["last_tick"] = summary
            return summary

        active_leases = [c for c in all_cards if c.get("lease_active")]
        stale = [
            c
            for c in all_cards
            if c.get("owner")
            and not c.get("lease_active")
            and c.get("status") in ("In Progress", "Blocked")
        ]
        for c in stale:
            cid = int(c["id"])
            if cid not in self._seen_stale:
                self._seen_stale.add(cid)
                self._metrics["stale_leases_seen"] += 1
                self._log("stale_lease", card_id=cid, owner=(c.get("owner") or {}).get("handle"), status=c.get("status"))

        active_by_worker: dict[str, int] = {}
        for c in active_leases:
            owner = c.get("owner") or {}
            handle = owner.get("handle")
            if handle:
                active_by_worker[handle] = active_by_worker.get(handle, 0) + 1
        running_children = len(self._children)
        active_slots = max(len(active_leases), running_children)
        swarm_budget = max(0, self.max_slots - self.human_reserve)
        free_slots = max(0, swarm_budget - active_slots)
        ready_count = len(ready_cards)

        planner_triggered = False
        if not paused and ready_count < self.planner_threshold:
            if self._last_planner is None or (now - self._last_planner) >= self.planner_cooldown_seconds:
                self._trigger_planner(
                    {
                        "ready_count": ready_count,
                        "threshold": self.planner_threshold,
                        "active_slots": active_slots,
                        "budget": swarm_budget,
                    }
                )
                planner_triggered = True
                self._last_planner = now

        launched: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        if not paused and free_slots > 0:
            slots = dict(active_by_worker)
            used = active_slots
            for card in ready_cards:
                if used >= swarm_budget:
                    break
                cid = int(card["id"])
                try:
                    detail = self.client.card(cid)
                except ClientError as exc:
                    self._metrics["api_errors"] += 1
                    self._log("api_error", card_id=cid, error=str(exc))
                    continue
                attempts = detail.get("attempts") or []
                retryable = [a for a in attempts if a.get("status") in ("failed", "preempted")]
                if len(retryable) >= self.max_attempts:
                    self._metrics["max_attempts_skipped"] += 1
                    self._log("retry_skip", card_id=cid, attempts=len(retryable), reason="max_attempts")
                    skipped.append({"card_id": cid, "reason": "max_attempts"})
                    continue
                last_fail = max((float(a.get("ended_at") or 0.0) for a in retryable), default=0.0)
                if retryable and last_fail and (now - last_fail) < self.backoff_seconds:
                    self._metrics["backoff_skipped"] += 1
                    self._log("retry_skip", card_id=cid, reason="backoff", retry_after=round(self.backoff_seconds - (now - last_fail), 3))
                    skipped.append({"card_id": cid, "reason": "backoff"})
                    continue
                worker = self._pick_worker(card, slots)
                if worker is None:
                    skipped.append({"card_id": cid, "reason": "no_worker"})
                    continue
                handle = str(worker.get("handle") or "worker")
                try:
                    self._launch(card, worker)
                    self._metrics["launches"] += 1
                    slots[handle] = slots.get(handle, 0) + 1
                    used += 1
                    launched.append({"card_id": cid, "worker": handle})
                    self._log("launch", card_id=cid, worker=handle, title=card.get("title"))
                except ClientError as exc:
                    if exc.status == 409:
                        self._metrics["conflicts"] += 1
                        self._log("conflict", card_id=cid, worker=handle, error=str(exc))
                        skipped.append({"card_id": cid, "reason": "conflict"})
                    else:
                        self._metrics["launch_failures"] += 1
                        self._log("launch_failed", card_id=cid, worker=handle, error=str(exc))
                        skipped.append({"card_id": cid, "reason": "launch_failed"})
                except Exception as exc:
                    self._metrics["launch_failures"] += 1
                    self._log("launch_failed", card_id=cid, worker=handle, error=str(exc))
                    skipped.append({"card_id": cid, "reason": "launch_failed"})

        summary = {
            "ts": now,
            "paused": paused,
            "ready_count": ready_count,
            "active_slots": active_slots,
            "swarm_budget": swarm_budget,
            "free_slots": free_slots,
            "launched": launched,
            "skipped": skipped,
            "planner_triggered": planner_triggered,
            "stale_leases": len(stale),
        }
        self._metrics["last_tick"] = summary
        return summary

    def run(
        self,
        *,
        once: bool = False,
        max_ticks: int | None = None,
        poll_seconds: float | None = None,
        sleep_fn: Callable[[float], Any] = time.sleep,
    ) -> dict[str, Any]:
        sleep_for = self.poll_seconds if poll_seconds is None else float(poll_seconds)
        ticks = 0
        try:
            while True:
                self.tick()
                ticks += 1
                if once or (max_ticks is not None and ticks >= max_ticks):
                    break
                if sleep_for > 0:
                    sleep_fn(sleep_for)
        except KeyboardInterrupt:
            pass
        return self.metrics()
