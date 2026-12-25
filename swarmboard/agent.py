"""Built-in tool-using agent loop/runtime for swarmboard v7 (stdlib-only).

Claims Pending work (fresh builder), Needs Improvement (original builder resume), or Pending Review
(fresh reviewer), runs an OpenAI-compatible tool-calling loop through the built-in LLM proxy, records
canonical transcripts/tool calls/results, compacts context (preserving raw transcript), uploads
workspace artifacts, heartbeats the lease, handles human preemption pause (429 swarm_paused), and
finishes the attempt (work -> Pending Review/Pending; review -> Done/Needs Improvement).
"""

from __future__ import annotations

import io
import json
import mimetypes
import os
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable

from . import compaction, sandbox, service, tools, transcript as transcript_mod


@dataclass
class AgentConfig:
    proxy_url: str = "http://127.0.0.1:8765/v1"
    model: str = "default"
    token: str | None = None
    actor_handle: str | None = None
    role: str = "builder"  # builder | reviewer | both
    workspace_root: str | None = None
    lease_seconds: float = 1800.0
    heartbeat_seconds: float = 30.0
    max_steps: int = 120
    # Generated (completion) tokens only, summed over all model calls; 0 = unlimited.
    # (No billed/prompt-token budget: cumulative prompt tokens are dominated by context re-sends and
    # are not a meaningful work limit; max_steps / max_attempt_seconds guard attempt length instead.)
    max_completion_tokens: int = 500_000
    # Provider reasoning effort for this worker's work/review/plan calls and for compaction summaries.
    # Values: low | medium | high | xhigh | max | default (omit the parameter). Configured per stage
    # in agents.reasoning_effort {planner,builder,reviewer,compaction} and overridable per worker.
    reasoning_effort: str | None = None
    compaction_reasoning_effort: str | None = None
    max_attempt_seconds: float = 3600.0
    context_length: int = 100_000
    max_output_tokens: int = 4096
    compaction: compaction.CompactionConfig = field(default_factory=compaction.CompactionConfig)
    sandbox: sandbox.SandboxConfig = field(default_factory=sandbox.SandboxConfig)
    browser_allowlist: list[str] = field(default_factory=list)
    runner_name: str = "builtin-agent"
    pause_sleep_seconds: float = 0.25
    parallel_tools: bool = True
    parallel_tool_workers: int = 8
    max_plan_size: int = 50
    safe_repo_roots: list[str] = field(default_factory=list)
    planner_auto_intake: bool = True


class AgentError(Exception):
    pass


class AgentRuntime:
    def __init__(
        self,
        conn: sqlite3.Connection,
        actor: sqlite3.Row,
        storage_dir: str,
        config: AgentConfig | None = None,
        *,
        proxy_call: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ):
        self.conn = conn
        self.actor = actor
        self.storage_dir = storage_dir
        self.cfg = config or AgentConfig()
        self.proxy_call = proxy_call

    # -- claims -----------------------------------------------------------
    def _triage_ideas(self) -> dict[str, Any] | None:
        """Planner intake from the Ideas inbox: promote the oldest Open global project idea into a project +
        board + plan card, or create a plan card for an Open project-scoped idea that has no active plan yet.
        Returns a claimed plan-card attempt (so the planner immediately plans it) or None."""
        try:
            ideas = service.list_ideas(self.conn, status="Open", limit=200)
        except Exception:
            return None
        global_ideas = [i for i in ideas if i.get("scope") == "project" and i.get("project_id") is None]
        global_ideas.sort(key=lambda i: (-int(i.get("priority") or 0), int(i["id"])))
        for idea in global_ideas:
            try:
                res = service.promote_idea(
                    self.conn,
                    self.actor,
                    int(idea["id"]),
                    target="project",
                    request_plan=True,
                    rationale="planner intake: promote new-project idea",
                    safe_repo_roots=self.cfg.safe_repo_roots,
                )
            except Exception:
                continue
            plan_card = res.get("plan_card")
            if not plan_card:
                continue
            try:
                claimed = service.claim_card(self.conn, self.actor, int(plan_card["id"]), self.cfg.lease_seconds, runner=self.cfg.runner_name, model=self.cfg.model)
                return {"mode": "work", **claimed}
            except Exception:
                return None
        project_ideas = [i for i in ideas if i.get("project_id") is not None]
        project_ideas.sort(key=lambda i: (-int(i.get("priority") or 0), int(i["id"])))
        for idea in project_ideas:
            iid = int(idea["id"])
            pid = int(idea["project_id"])
            try:
                project = service._get_project_row(self.conn, pid)
            except Exception:
                continue
            if int(project["paused"] or 0) == 1:
                continue
            budget = int(project["token_budget"] or 0)
            if budget > 0:
                spent = int(self.conn.execute(
                    "SELECT COALESCE(SUM(a.prompt_tokens + a.completion_tokens),0) FROM attempts a JOIN cards c ON c.id=a.card_id JOIN boards b ON b.id=c.board_id WHERE b.project_id=?",
                    (pid,),
                ).fetchone()[0])
                if spent >= budget:
                    continue
            # skip ideas already attached to a plan card (active one will be claimed; finished one means handled)
            linked = self.conn.execute(
                "SELECT COUNT(*) FROM edges e JOIN cards c ON c.id=e.src_id WHERE e.src_type='card' AND e.dst_type='idea' AND e.dst_id=? AND e.kind='derived_from' AND c.kind='plan'",
                (iid,),
            ).fetchone()[0]
            if int(linked) > 0:
                continue
            # if the project already has an active plan card, it will pick up open ideas from its prompt
            active_proj_plan = self.conn.execute(
                "SELECT c.id FROM cards c JOIN boards b ON b.id=c.board_id WHERE b.project_id=? AND c.kind='plan' AND c.status NOT IN ('Done','Cancelled') LIMIT 1",
                (pid,),
            ).fetchone()
            if active_proj_plan is not None:
                continue
            try:
                res = service.create_idea_plan_request(self.conn, self.actor, iid)
            except Exception:
                continue
            plan_card = res.get("plan_card")
            if not plan_card:
                continue
            try:
                claimed = service.claim_card(self.conn, self.actor, int(plan_card["id"]), self.cfg.lease_seconds, runner=self.cfg.runner_name, model=self.cfg.model)
                return {"mode": "work", **claimed}
            except Exception:
                return None
        return None

    def _claim(self) -> dict[str, Any] | None:
        role = self.cfg.role
        if role == "planner":
            # planners only claim plan cards (Needs Improvement resume first, then fresh Pending plan cards)
            try:
                for c in service.list_cards(self.conn, status="Needs Improvement", kind="plan", limit=100):
                    if c.get("builder_actor_id") not in (None, self.actor["id"]):
                        continue
                    try:
                        return {"mode": "improvement", **service.claim_improvement(self.conn, self.actor, int(c["id"]), self.cfg.lease_seconds, runner=self.cfg.runner_name, model=self.cfg.model)}
                    except Exception:
                        continue
            except Exception:
                pass
            try:
                for c in service.list_cards(self.conn, status="Pending", kind="plan", limit=100):
                    try:
                        return {"mode": "work", **service.claim_card(self.conn, self.actor, int(c["id"]), self.cfg.lease_seconds, runner=self.cfg.runner_name, model=self.cfg.model)}
                    except Exception:
                        continue
            except Exception:
                pass
            # No plan card pending: triage Open ideas from the Ideas inbox (autonomous intake).
            if self.cfg.planner_auto_intake:
                try:
                    triaged = self._triage_ideas()
                    if triaged is not None:
                        return triaged
                except Exception:
                    pass
            return None
        # Needs Improvement resumes the original builder identity first
        if role in ("builder", "both"):
            try:
                for c in service.list_cards(self.conn, status="Needs Improvement", limit=100):
                    if c.get("kind") == "plan":
                        continue
                    if c.get("builder_actor_id") not in (None, self.actor["id"]):
                        continue
                    try:
                        return {"mode": "improvement", **service.claim_improvement(self.conn, self.actor, int(c["id"]), self.cfg.lease_seconds, runner=self.cfg.runner_name, model=self.cfg.model)}
                    except Exception:
                        continue
            except Exception:
                pass
            try:
                for c in service.list_cards(self.conn, status="Pending", ready_only=True, limit=100):
                    try:
                        return {"mode": "work", **service.claim_card(self.conn, self.actor, int(c["id"]), self.cfg.lease_seconds, runner=self.cfg.runner_name, model=self.cfg.model)}
                    except Exception:
                        continue
            except Exception:
                pass
        if role in ("reviewer", "both"):
            try:
                for c in service.list_cards(self.conn, status="Pending Review", limit=100):
                    try:
                        return {"mode": "review", **service.claim_review(self.conn, self.actor, int(c["id"]), self.cfg.lease_seconds, runner=self.cfg.runner_name, model=self.cfg.model)}
                    except Exception:
                        continue
            except Exception:
                pass
        return None

    # -- workspace / prompt ----------------------------------------------
    def _make_workspace(self, card_detail: dict[str, Any], attempt_id: int) -> str:
        root = self.cfg.workspace_root or os.path.join(os.path.dirname(os.path.abspath(self.storage_dir)), "workspaces")
        os.makedirs(root, exist_ok=True)
        ws = os.path.join(root, f"card-{card_detail['id']}-attempt-{attempt_id}")
        if os.path.exists(ws):
            shutil.rmtree(ws, ignore_errors=True)
        project = card_detail.get("project") or {}
        repo_path = project.get("repo_path")
        created = False
        if repo_path and os.path.isdir(str(repo_path)):
            try:
                if os.path.isdir(os.path.join(str(repo_path), ".git")):
                    subprocess.run(["git", "clone", "--quiet", "--no-hardlinks", str(repo_path), ws], check=True, timeout=60, capture_output=True)
                    created = os.path.isdir(ws)
                else:
                    shutil.copytree(str(repo_path), ws, dirs_exist_ok=True)
                    created = True
            except Exception:
                created = False
        if not created and project.get("repo_url"):
            try:
                cmd = ["git", "clone", "--quiet", "--depth", "1"]
                base_branch = str(project.get("base_branch") or "main")
                if base_branch:
                    cmd += ["--branch", base_branch]
                cmd += [str(project["repo_url"]), ws]
                subprocess.run(cmd, check=True, timeout=120, capture_output=True)
                created = os.path.isdir(ws)
            except Exception:
                created = False
        if not created:
            os.makedirs(ws, exist_ok=True)
        os.makedirs(os.path.join(ws, "artifacts"), exist_ok=True)
        return ws

    def _materialize_artifacts(self, card_detail: dict[str, Any], workspace: str) -> None:
        for art in card_detail.get("artifacts") or []:
            if not isinstance(art, dict) or art.get("id") is None:
                continue
            try:
                meta, full = service.artifact_file(self.conn, int(art["id"]), self.storage_dir)
                rel = str(meta.get("filename") or f"artifact-{meta.get('id')}")
                safe = rel.replace("\\", "/").lstrip("/")
                if ".." in safe.split("/"):
                    continue
                dest = os.path.join(workspace, "artifacts", safe)
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                shutil.copyfile(full, dest)
            except Exception:
                continue

    def _upload_workspace_artifacts(self, workspace: str, attempt_id: int) -> list[dict[str, Any]]:
        uploaded: list[dict[str, Any]] = []
        art_root = os.path.join(workspace, "artifacts")
        if not os.path.isdir(art_root):
            return uploaded
        for root, dirs, files in os.walk(art_root):
            dirs[:] = [d for d in dirs if d not in (".git", "__pycache__")]
            for name in sorted(files):
                full = os.path.join(root, name)
                rel = os.path.relpath(full, art_root).replace(os.sep, "/")
                try:
                    if os.path.getsize(full) > 20 * 1024 * 1024:
                        continue
                    with open(full, "rb") as fh:
                        data = fh.read()
                    ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
                    art = service.upload_artifact(self.conn, self.actor, attempt_id, rel, ctype, data, self.storage_dir, kind="file")
                    uploaded.append(art)
                except Exception:
                    continue
        return uploaded

    # -- trusted project commands / diff manifest / checkpoints ------------
    def _run_project_command(self, label: str, cmd: str, workspace: str) -> dict[str, Any]:
        timeout = min(float(self.cfg.sandbox.default_timeout_seconds or 300), 300.0)
        try:
            r = sandbox.run_shell(cmd, workspace, timeout=timeout, config=self.cfg.sandbox)
            out_txt = (r.get("stdout") or "") + ("\n" + r.get("stderr") if r.get("stderr") else "")
            return {
                "label": label,
                "command": cmd,
                "ran": True,
                "ok": bool(r.get("ok")),
                "exit_code": r.get("exit_code"),
                "timed_out": bool(r.get("timed_out")),
                "output": out_txt[:8000],
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "label": label,
                "command": cmd,
                "ran": True,
                "ok": False,
                "exit_code": None,
                "timed_out": False,
                "output": f"failed to run: {type(exc).__name__}: {str(exc)[:300]}",
            }

    def _run_trusted_checks(self, project_info: dict[str, Any], workspace: str, *, include_tests: bool) -> list[dict[str, Any]]:
        """Run trusted project commands (setup always; test/lint for reviewers) in the workspace."""
        labels = [("setup_command", "setup_command")]
        if include_tests:
            labels += [("test_command", "test_command"), ("lint_command", "lint_command")]
        results: list[dict[str, Any]] = []
        for label, key in labels:
            cmd = str(project_info.get(key) or "").strip()
            if not cmd:
                continue
            results.append(self._run_project_command(label, cmd, workspace))
        return results

    @staticmethod
    def _format_trusted_checks(results: list[dict[str, Any]]) -> str:
        parts: list[str] = []
        for r in results:
            parts.append(
                f"[{r['label']}: {r['command']}] exit_code={r.get('exit_code')} ok={r.get('ok')} timed_out={r.get('timed_out')}\n{str(r.get('output') or '')[:4000]}"
            )
        return "\n\n".join(parts)

    def _persist_trusted_checks(self, results: list[dict[str, Any]], attempt_id: int, secrets: list[str]) -> None:
        for r in results:
            try:
                text = transcript_mod.redact_text(
                    f"[{r['label']}: {r['command']}] exit_code={r.get('exit_code')} ok={r.get('ok')} timed_out={r.get('timed_out')}\n{str(r.get('output') or '')}",
                    secrets,
                )
                service.upload_artifact(
                    self.conn, self.actor, attempt_id, f"trusted-{r['label']}.log", "text/plain", text.encode("utf-8"), self.storage_dir, kind="log"
                )
            except Exception:
                pass
        try:
            service.append_attempt_event(
                self.conn,
                self.actor,
                attempt_id,
                "trusted_checks",
                {"checks": [{"label": r["label"], "command": r["command"], "ok": bool(r.get("ok")), "exit_code": r.get("exit_code"), "timed_out": bool(r.get("timed_out"))} for r in results]},
            )
        except Exception:
            pass

    def _checkpoint_messages(self, checkpoint: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
        summary = str(checkpoint.get("summary") or "").strip()
        entries = [e for e in (checkpoint.get("entries") or []) if isinstance(e, dict) and not (e.get("type") == "message" and e.get("role") == "system")]
        msgs: list[dict[str, Any]] = []
        if summary:
            msgs.append({"role": "system", "content": "[Previous attempt context checkpoint]\n" + summary})
        if entries:
            try:
                msgs.extend(compaction.context_messages({"entries": entries}))
            except Exception:
                pass
        return msgs, summary

    def _save_checkpoint(
        self,
        card_id: int,
        attempt_id: int,
        *,
        summary: str,
        context_entries: list[dict[str, Any]],
        compacted_entries: list[dict[str, Any]] | None,
        compaction_summary: str,
        session_id: str | None,
        transcript_artifact_id: int | None,
    ) -> None:
        try:
            parts: list[str] = []
            if compaction_summary.strip():
                parts.append("Earlier context summary: " + compaction_summary.strip()[:2500])
            try:
                parts.append("Prior transcript digest: " + compaction.deterministic_summary(context_entries, max_chars=2500))
            except Exception:
                pass
            if summary.strip():
                parts.append("Last attempt result: " + summary.strip()[:1000])
            ck_summary = "\n".join(p for p in parts if p)[:6000]
            # Only store explicit post-compaction entries (bounded, valid tool-call pairs); otherwise rely on summary.
            entries = list(compacted_entries or [])
            service.save_context_checkpoint(
                self.conn,
                self.actor,
                int(card_id),
                summary=ck_summary,
                entries=entries,
                session_id=session_id,
                transcript_artifact_id=transcript_artifact_id,
            )
        except Exception:
            pass

    def _changed_files_manifest(self, ws: str) -> dict[str, Any] | None:
        try:
            base = subprocess.run(["git", "-C", ws, "rev-parse", "HEAD"], capture_output=True, text=True, timeout=30)
            base_commit = base.stdout.strip() if base.returncode == 0 else ""
            ns = subprocess.run(["git", "-C", ws, "diff", "--cached", "--name-status", "-z"], capture_output=True, timeout=30)
            if ns.returncode != 0:
                return None
            stats: dict[str, dict[str, Any]] = {}
            num = subprocess.run(["git", "-C", ws, "diff", "--cached", "--numstat", "-z"], capture_output=True, timeout=30)
            if num.returncode == 0 and num.stdout:
                tokens = num.stdout.split(b"\0")
                i = 0
                while i < len(tokens):
                    tok = tokens[i]
                    if not tok:
                        i += 1
                        continue
                    parts = tok.split(b"\t", 2)
                    if len(parts) < 3:
                        i += 1
                        continue
                    a, d, path = parts
                    if path == b"" and i + 2 < len(tokens):
                        p = tokens[i + 2].decode("utf-8", errors="replace")
                        i += 3
                    else:
                        p = path.decode("utf-8", errors="replace")
                        i += 1
                    binary = a == b"-" or d == b"-"
                    stats[p] = {
                        "additions": None if binary else int(a or 0),
                        "deletions": None if binary else int(d or 0),
                        "binary": binary,
                    }
            files: list[dict[str, Any]] = []
            toks = ns.stdout.split(b"\0")
            i = 0
            while i < len(toks):
                st = toks[i].decode("utf-8", errors="replace")
                i += 1
                if not st:
                    continue
                entry: dict[str, Any] = {"status": st[0], "status_code": st}
                if st[0] in ("R", "C") and i + 1 < len(toks):
                    old = toks[i].decode("utf-8", errors="replace")
                    new = toks[i + 1].decode("utf-8", errors="replace")
                    i += 2
                    entry["path"] = new
                    entry["old_path"] = old
                    key = new
                else:
                    if i >= len(toks):
                        break
                    key = toks[i].decode("utf-8", errors="replace")
                    i += 1
                    entry["path"] = key
                st_info = stats.get(key, {})
                entry.update(st_info)
                files.append(entry)
            if not files:
                return None
            return {"base_commit": base_commit, "count": len(files), "files": files}
        except Exception:
            return None

    def _apply_patch_artifact(self, artifact_id: int, workspace: str) -> bool:
        if not os.path.isdir(os.path.join(workspace, ".git")):
            return False
        tmp = None
        try:
            _meta, full = service.artifact_file(self.conn, int(artifact_id), self.storage_dir)
            with tempfile.NamedTemporaryFile(delete=False, suffix=".diff") as fh:
                tmp = fh.name
                with open(full, "rb") as src:
                    shutil.copyfileobj(src, fh)
            for extra in ([], ["--3way"]):
                r = subprocess.run(["git", "-C", workspace, "apply", "--binary", "--whitespace=nowarn", *extra, tmp], capture_output=True, text=True, timeout=60)
                if r.returncode == 0:
                    return True
            return False
        except Exception:
            return False
        finally:
            if tmp:
                try:
                    os.remove(tmp)
                except OSError:
                    pass

    def _system_prompt(self, mode: str, card_kind: str | None = None) -> str:
        if mode != "review" and (card_kind == "plan" or self.cfg.role == "planner"):
            planner = (
                "You are a planner agent. Your job is to turn the project description, repository/workspace and existing cards into a concrete, "
                "actionable plan of work. Inspect the project/repo with read-only tools (board_list_projects, board_list_boards, board_list_cards, "
                "board_get_card, list_files, read_file, search_files) and then create optional epics (board_create_epic) and leaf tasks "
                "(board_create_task) with clear titles, descriptions, concrete acceptance_criteria and verification_instructions, priorities, "
                "labels and dependencies (depends_on / board_link_cards). "
                "Parallelism (default): design plans so multiple builder identities can work concurrently — the swarm runs independent tasks in parallel, and a linear chain leaves extra builders idle. "
                "Create multiple independent leaf tasks at the same priority that can be claimed and worked at the same time by different builders. "
                "Partition work by disjoint files/modules/directories and state each task's file ownership explicitly in its description and/or acceptance criteria (e.g. 'Owns: src/input.js, src/touch.js — do not edit other modules'). "
                "Add depends_on/needs edges ONLY when a task genuinely consumes another task's output (a real sequential prerequisite, e.g. a shared interface or file that must exist first); never add a chain just to avoid conflicts or for ordering convenience. "
                "Avoid unnecessary chains/serialization; typical plans should have parallel waves of 2-4 independent leaf tasks where possible (use multiple waves only where a real prerequisite requires them), with independent tasks in a wave at the same priority. "
                "Rules: max 2 task levels (epic container -> leaf tasks); do not modify "
                "existing tasks or write code; avoid duplicates (existing tasks with the same title are returned instead of recreated); every leaf task that belongs to an epic must be created with "
                "parent_card_id=<epic id> in board_create_task (board_link_cards only supports needs/blocks/related/duplicate_of/derived_from — never use it for parent links); "
                "never leave an epic empty; keep tasks small enough for one agent attempt; typical plans are 4-12 leaf tasks; create tasks Pending (the harness turns them into Backlog automatically when the project policy plan_requires_approval is true); be efficient (inspect existing cards once, avoid re-reading long transcripts), and as soon as the plan is complete call finish_task "
                "with a concise summary of what you created (ids/titles) and the rationale for the plan - do not keep polishing indefinitely. "
                "Ideas: when the card is linked to a source idea or the project has Open ideas (board_list_ideas / board_get_idea), turn actionable ideas into tasks with board_split_idea (one idea -> multiple leaf tasks, preferred) or board_promote_idea (idea -> one task), which record provenance edges back to the idea; add board_comment_idea with your rationale when useful. "
                "If a new project is needed you may use board_create_project (safe defaults: semi_auto policy, merge approval required, no external repo_url, repo_path only under allowed roots) or board_promote_idea(target='project') for a new-project idea. "
                "Never try to change project policy/budgets/protected paths, weaken verification, verify your own plan, or exceed the plan size limit (the harness rejects extra cards with plan_limit_exceeded); work within it."
            )
            if mode == "improvement":
                planner += " This is a resumed Needs Improvement attempt: read the reviewer feedback/comments and improve the plan accordingly."
            return planner
        base = (
            "You are a swarmboard agent working on a task card. Your workspace is isolated: other workspaces and attempts are not accessible — build from the project repository files present in your workspace and the task description; do not try to read sibling workspaces or other agents' files. Use the provided tools to inspect the workspace/card, "
            "make concrete changes, and run tests/checks. Work only inside the workspace; never attempt to verify your own work, "
            "access admin endpoints, or leak secrets. Keep the final summary concise and factual. "
            "For code changes, prefer editing files and running tests with run_shell (use the project's setup_command/test_command/lint_command from the project JSON when present). Files in the workspace (outside artifacts/) are captured as workspace artifacts/diff for review automatically. Be efficient: implement the task with focused edits, run the relevant tests/checks once or twice, and call finish_task promptly once the acceptance criteria are met — do not over-engineer or polish indefinitely."
        )
        if mode == "review":
            base_review = (
                "You are an independent reviewer agent. You did not build this task. The builder's workspace files are materialized in your workspace (and its diff is in artifacts/workspace.diff when applicable). Inspect the card, artifacts, workspace files, "
                "and run the acceptance tests/checks using the tools. Verify the acceptance criteria and verification instructions "
                "honestly. Do not rubber-stamp. When done, call submit_review with decision 'verified' or 'needs_improvement' and "
                "concrete evidence (commands/tests/artifacts inspected). Never mark done without evidence. Be efficient: spot-check "
                "instead of reading every card/transcript in full; do not re-read long outputs unnecessarily."
            )
            if card_kind == "plan":
                base_review += (
                    " This is a PLAN card: check that the project board has an actionable plan consistent with the project description: "
                    "tasks exist with acceptance criteria and verification instructions, epics (if any) have children (no empty containers, no orphan "
                    "tasks at a third level), no duplicates, and the planner did not modify code/protected paths. Use board_list_cards for an overview "
                    "and board_get_card on at most 3-4 cards. Parallel-planning check: verify the plan is not needlessly serialized — flag unnecessary "
                    "needs/depends_on edges (a dependency is justified only when a task genuinely consumes another task's output) and overlapping "
                    "file/module ownership between tasks that could run independently; independent tasks must have disjoint ownership stated in their "
                    "descriptions/acceptance criteria, and plans should use parallel waves of 2-4 independent tasks where possible rather than a linear chain. "
                    "Verified if the plan is usable (minor wording nits are not blockers); needs_improvement for a needlessly linear chain or overlapping "
                    "ownership with concrete findings naming the tasks/files and how to split ownership or remove the unnecessary edge, or for other "
                    "concrete structural/content gaps with specific findings."
                )
            return base_review
        if mode == "improvement":
            return (
                base
                + " This is a resumed Needs Improvement attempt: read the review feedback/comments and fix the issues, then call finish_task."
            )
        return base

    def _secrets(self) -> list[str]:
        vals: set[str] = set()
        if self.cfg.token and len(self.cfg.token) >= 6:
            vals.add(self.cfg.token)
        for k, v in os.environ.items():
            ku = k.upper()
            if any(tok in ku for tok in ("TOKEN", "SECRET", "PASSWORD", "API_KEY", "APIKEY")) and isinstance(v, str) and len(v) >= 8:
                vals.add(v)
        return sorted(vals, key=len, reverse=True)

    def _user_prompt(self, card_detail: dict[str, Any], mode: str, workspace: str, trusted_checks: str = "") -> str:
        card = {
            "id": card_detail.get("id"),
            "title": card_detail.get("title"),
            "kind": card_detail.get("kind"),
            "description": card_detail.get("description"),
            "acceptance_criteria": card_detail.get("acceptance_criteria"),
            "verification_instructions": card_detail.get("verification_instructions"),
            "status": card_detail.get("status"),
            "priority": card_detail.get("priority"),
            "labels": card_detail.get("labels"),
            "result_summary": card_detail.get("result_summary"),
            "comments": card_detail.get("comments"),
            "artifacts": card_detail.get("artifacts"),
            "children": card_detail.get("children"),
            "parent_card": card_detail.get("parent_card"),
        }
        extra = ""
        if mode == "improvement":
            extra = "\nReview feedback / previous result:\n" + json.dumps(
                {"result_summary": card_detail.get("result_summary"), "verification_note": card_detail.get("verification_note"), "comments": card_detail.get("comments")},
                ensure_ascii=False,
            )
        if card_detail.get("kind") == "plan" or self.cfg.role == "planner":
            project = card_detail.get("project") or {}
            try:
                boards = service.list_boards(self.conn, int(project.get("id"))) if project.get("id") else []
                existing = service.list_cards(self.conn, project_id=int(project.get("id")), limit=200) if project.get("id") else []
            except Exception:
                boards, existing = [], []
            extra += "\nProject JSON:\n" + json.dumps(project, ensure_ascii=False, default=str)
            extra += "\nBoards:\n" + json.dumps([{"id": b.get("id"), "name": b.get("name"), "project_id": b.get("project_id")} for b in boards], ensure_ascii=False)
            extra += "\nExisting cards (avoid duplicates; plan around them):\n" + json.dumps(
                [{"id": c.get("id"), "title": c.get("title"), "kind": c.get("kind"), "status": c.get("status"), "parent_card_id": c.get("parent_card_id")} for c in existing],
                ensure_ascii=False,
            )
            source_idea = None
            for e in ((card_detail.get("edges") or {}).get("outgoing") or []):
                node = e.get("node") or {}
                if e.get("kind") == "derived_from" and node.get("type") == "idea":
                    try:
                        source_idea = service.get_idea_detail(self.conn, int(node["id"]))
                    except Exception:
                        source_idea = None
                    break
            if source_idea is not None:
                extra += "\nSource idea for this plan card (turn it into linked tasks with board_split_idea / board_promote_idea):\n" + json.dumps(
                    {k: source_idea.get(k) for k in ("id", "title", "description", "scope", "priority", "labels", "status", "comments")},
                    ensure_ascii=False,
                )
            open_ideas: list[dict[str, Any]] = []
            if project.get("id"):
                try:
                    open_ideas = service.list_ideas(self.conn, project_id=int(project["id"]), status="Open", limit=100)
                except Exception:
                    open_ideas = []
            if open_ideas:
                extra += "\nOpen ideas for this project (promote/split actionable ones with provenance; leave or comment on the rest):\n" + json.dumps(
                    [{"id": i.get("id"), "title": i.get("title"), "description": i.get("description"), "scope": i.get("scope"), "priority": i.get("priority"), "labels": i.get("labels")} for i in open_ideas],
                    ensure_ascii=False,
                )
        if trusted_checks:
            extra += "\n\nTrusted test/lint command results (run automatically by the harness in your materialized workspace):\n" + trusted_checks
        text = (
            f"Mode: {mode}\nWorkspace: {workspace}\n"
            "Complete the task below. Tools available include board/card inspection, workspace files, sandboxed shell, and final submission.\n\n"
            "Card JSON:\n" + json.dumps(card, ensure_ascii=False, default=str) + extra
        )
        return text

    # -- model call -------------------------------------------------------
    def _post_model(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any] | None, dict[str, str], str | None]:
        if self.proxy_call is not None:
            try:
                return 200, self.proxy_call(payload), {}, None
            except urllib.error.HTTPError as exc:
                raw = exc.read()
                try:
                    data = json.loads(raw.decode("utf-8"))
                except ValueError:
                    data = {"error": {"message": raw.decode("utf-8", errors="replace")}}
                return int(exc.code), data, {k.lower(): v for k, v in exc.headers.items()}, None
            except Exception as exc:  # noqa: BLE001
                return 502, None, {}, str(exc)
        base = self.cfg.proxy_url.rstrip("/")
        url = base + "/chat/completions" if base.endswith("/v1") else base + "/v1/chat/completions"
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.cfg.token:
            headers["Authorization"] = "Bearer " + self.cfg.token
        if self.cfg.actor_handle:
            headers["X-Swarmboard-Actor"] = self.cfg.actor_handle
        req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=600) as resp:
                return int(resp.status), json.loads(resp.read().decode("utf-8")), {k.lower(): v for k, v in resp.headers.items()}, None
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                data = json.loads(raw.decode("utf-8"))
            except ValueError:
                data = {"error": {"message": raw.decode("utf-8", errors="replace")}}
            return int(exc.code), data, {k.lower(): v for k, v in exc.headers.items()}, None
        except Exception as exc:  # noqa: BLE001
            return 502, None, {}, str(exc)

    def _call_model(self, messages: list[dict[str, Any]], tool_schemas: list[dict[str, Any]], ctx: dict[str, Any]) -> dict[str, Any]:
        """Call proxy with human-preemption pause handling; returns response dict."""
        payload: dict[str, Any] = {"model": str(ctx.get("model") or self.cfg.model), "messages": messages, "tools": tool_schemas, "tool_choice": "auto"}
        effort = ctx.get("reasoning_effort") or self.cfg.reasoning_effort
        if effort and str(effort).strip().lower() not in ("", "default", "none", "off"):
            payload["reasoning_effort"] = str(effort).strip().lower()
        attempts = 0
        while True:
            attempts += 1
            elapsed = time.monotonic() - ctx["start"] - ctx["pause_seconds"]
            if elapsed > self.cfg.max_attempt_seconds:
                raise AgentError("attempt time budget exceeded")
            status, data, headers, net_err = self._post_model(payload)
            if status == 200 and isinstance(data, dict):
                return data
            err = (data or {}).get("error") if isinstance(data, dict) else None
            code = str((err or {}).get("code") or "proxy_error")
            if status == 429 and code in ("swarm_paused", "swarm_busy", "human_busy"):
                retry_after = 1.0
                try:
                    retry_after = max(0.05, float(headers.get("retry-after", "1")))
                except Exception:
                    pass
                if code == "swarm_paused":
                    try:
                        service.append_attempt_event(self.conn, self.actor, ctx["attempt_id"], "attempt_paused", {"reason": code, "retry_after": retry_after})
                    except Exception:
                        pass
                pause_start = time.monotonic()
                time.sleep(min(retry_after, 2.0) if self.cfg.pause_sleep_seconds <= 0 else min(retry_after, max(self.cfg.pause_sleep_seconds, 0.05)))
                ctx["pause_seconds"] += time.monotonic() - pause_start
                if code == "swarm_paused":
                    try:
                        service.append_attempt_event(self.conn, self.actor, ctx["attempt_id"], "attempt_resumed", {"reason": code})
                    except Exception:
                        pass
                if attempts > 500:
                    raise AgentError(f"proxy repeatedly unavailable: {code}")
                continue
            msg = str((err or {}).get("message") or net_err or f"proxy HTTP {status}")
            # transient upstream/network errors: bounded retry with backoff (429/5xx/connection errors)
            if status in (429, 500, 502, 503, 504) and net_err is not None or (status in (429, 500, 502, 503, 504) and code not in ("swarm_paused", "swarm_busy", "human_busy", "context_too_long")):
                if attempts <= 5:
                    delay = min(20.0, float(2 ** min(attempts, 4)))
                    try:
                        if headers.get("retry-after"):
                            delay = min(30.0, max(0.2, float(headers.get("retry-after"))))
                    except Exception:
                        pass
                    try:
                        service.append_attempt_event(self.conn, self.actor, ctx["attempt_id"], "model_retry", {"status": status, "code": code, "attempt": attempts, "delay": delay})
                    except Exception:
                        pass
                    time.sleep(delay)
                    continue
            raise AgentError(f"model call failed ({status}/{code}): {msg}")

    def _summarize_dropped(self, dropped: list[dict[str, Any]]) -> str | None:
        """Model-based compaction summary via the proxy (counted by the proxy usage ledger); None => deterministic fallback."""
        try:
            text_parts: list[str] = []
            for e in dropped[:200]:
                t = e.get("type")
                if t == "message":
                    text_parts.append(f"{e.get('role')}: {str(e.get('content') or '')[:1500]}")
                elif t == "tool_call":
                    text_parts.append(f"tool_call {e.get('name')}: {json.dumps(e.get('arguments') or {})[:600]}")
                elif t == "tool_result":
                    text_parts.append(f"tool_result {e.get('name') or ''} ok={e.get('ok')}: {str(e.get('output') or e.get('error') or '')[:1000]}")
                elif t == "compaction":
                    text_parts.append(f"previous_summary: {str(e.get('summary') or '')[:1000]}")
            excerpt = "\n".join(text_parts)[:24000]
            if not excerpt.strip():
                return None
            payload = {
                "model": self.cfg.model,
                "messages": [
                    {"role": "system", "content": "Summarize the following agent conversation excerpt concisely for context compaction. Preserve task facts, decisions, files changed, commands/tests and results, errors, open questions and review findings. Output plain text only."},
                    {"role": "user", "content": excerpt},
                ],
                "max_tokens": 600,
            }
            comp_effort = self.cfg.compaction_reasoning_effort if self.cfg.compaction_reasoning_effort is not None else self.cfg.reasoning_effort
            if comp_effort and str(comp_effort).strip().lower() not in ("", "default", "none", "off"):
                payload["reasoning_effort"] = str(comp_effort).strip().lower()
            status, data, _headers, _err = self._post_model(payload)
            if status == 200 and isinstance(data, dict):
                choices = data.get("choices") or []
                msg = (choices[0].get("message") if choices and isinstance(choices[0], dict) else None) or {}
                content = msg.get("content")
                if isinstance(content, str) and content.strip():
                    return content.strip()
        except Exception:
            pass
        return None

    def _workspace_artifacts(self, workspace: str) -> list[dict[str, Any]]:
        """Capture workspace state as artifacts for reviewers/improvements: tar.gz of files (excluding .git/artifacts)
        and, for git repos, a binary diff of all changes."""
        out: list[dict[str, Any]] = []
        ws = os.path.realpath(workspace)
        buf = io.BytesIO()
        file_count = 0
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for root, dirs, files in os.walk(ws):
                dirs[:] = [d for d in dirs if d not in (".git", "artifacts", "__pycache__", "node_modules", ".npm", "npm", ".cache", ".home", ".pytest_cache", ".venv")]
                for name in files:
                    full = os.path.join(root, name)
                    rel = os.path.relpath(full, ws).replace(os.sep, "/")
                    try:
                        if os.path.getsize(full) > 5 * 1024 * 1024:
                            continue
                        tar.add(full, arcname=rel)
                        file_count += 1
                    except OSError:
                        continue
        if buf.tell() <= 20 * 1024 * 1024:
            # upload even an empty snapshot (file_count == 0): deletions are meaningful changes
            out.append({"filename": "workspace-files.tar.gz", "data": buf.getvalue(), "content_type": "application/gzip", "kind": "workspace"})
        if os.path.isdir(os.path.join(ws, ".git")):
            try:
                subprocess.run(["git", "-C", ws, "add", "-A", "--", ".", ":(exclude)artifacts"], capture_output=True, timeout=30)
                diff = subprocess.run(["git", "-C", ws, "diff", "--cached", "--binary", "--", ".", ":(exclude)artifacts"], capture_output=True, timeout=30)
                if diff.returncode == 0 and diff.stdout:
                    out.append({"filename": "workspace.diff", "data": diff.stdout, "content_type": "text/x-diff", "kind": "diff"})
                    manifest = self._changed_files_manifest(ws)
                    if manifest is not None:
                        out.append(
                            {
                                "filename": "changed-files.json",
                                "data": json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8"),
                                "content_type": "application/json",
                                "kind": "manifest",
                            }
                        )
            except Exception:
                pass
        return out

    def _materialize_prior_workspace(self, detail: dict[str, Any], workspace: str) -> None:
        """Materialize the latest builder/improvement workspace into the given workspace.

        Preferred path for git workspaces: apply the captured `workspace.diff` patch to the fresh
        base clone (works even when the tar snapshot was too large or skipped big files). Falls back
        to extracting the `workspace-files.tar.gz` snapshot for non-git/large-patch cases.
        """
        prior_ids = [int(a["id"]) for a in detail.get("attempts") or [] if a.get("kind") in ("work", "improvement")]
        if not prior_ids:
            return
        placeholders = ",".join("?" for _ in prior_ids)
        try:
            diff_row = self.conn.execute(
                f"""SELECT id FROM artifacts WHERE kind='diff' AND filename='workspace.diff' AND attempt_id IN ({placeholders})
                    ORDER BY id DESC LIMIT 1""",
                prior_ids,
            ).fetchone()
        except Exception:
            diff_row = None
        if diff_row is not None and self._apply_patch_artifact(int(diff_row["id"]), workspace):
            return
        try:
            row = self.conn.execute(
                f"""SELECT id FROM artifacts WHERE kind='workspace' AND filename='workspace-files.tar.gz' AND attempt_id IN ({placeholders})
                    ORDER BY id DESC LIMIT 1""",
                prior_ids,
            ).fetchone()
        except Exception:
            return
        if row is None:
            return
        try:
            meta, full = service.artifact_file(self.conn, int(row["id"]), self.storage_dir)
            ws = os.path.realpath(workspace)
            names: set[str] = set()
            with tarfile.open(full, "r:gz") as tar:
                for member in tar.getmembers():
                    if not member.isfile():
                        continue
                    rel = member.name.replace("\\", "/")
                    if rel.startswith("artifacts/") or rel.startswith(".git/") or ".." in rel.split("/"):
                        continue
                    target = os.path.realpath(os.path.join(ws, rel))
                    if os.path.commonpath([ws, target]) != ws:
                        continue
                    names.add(rel)
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    src = tar.extractfile(member)
                    if src is not None:
                        with open(target, "wb") as fh:
                            fh.write(src.read())
            # exact snapshot: remove files that existed in the base repo but not in the builder workspace
            for root, dirs, files in os.walk(ws):
                dirs[:] = [d for d in dirs if d not in (".git", "artifacts")]
                for name in files:
                    full_path = os.path.join(root, name)
                    rel = os.path.relpath(full_path, ws).replace(os.sep, "/")
                    if rel not in names:
                        try:
                            os.remove(full_path)
                        except OSError:
                            pass
        except Exception:
            pass

    def _prior_workspace_info(self, card_id: int) -> tuple[str | None, int | None, str | None]:
        """(workspace_ref, actor_id, base_sha) of the latest attempt on this card that has a workspace/checkpoint."""
        ws_ref: str | None = None
        actor_id: int | None = None
        try:
            row = self.conn.execute(
                "SELECT workspace_ref, actor_id FROM attempts WHERE card_id=? AND kind IN ('work','improvement') AND workspace_ref IS NOT NULL ORDER BY id DESC LIMIT 1",
                (card_id,),
            ).fetchone()
            if row is not None:
                ws_ref = str(row["workspace_ref"]) if row["workspace_ref"] else None
                actor_id = int(row["actor_id"]) if row["actor_id"] is not None else None
        except Exception:
            pass
        base_sha: str | None = None
        try:
            ev = self.conn.execute(
                """SELECT e.payload FROM events e JOIN attempts a ON a.id=e.attempt_id
                   WHERE a.card_id=? AND a.kind IN ('work','improvement') AND e.type='workspace_base' ORDER BY e.id DESC LIMIT 1""",
                (card_id,),
            ).fetchone()
            if ev is not None:
                payload = json.loads(ev["payload"]) if isinstance(ev["payload"], str) else (ev["payload"] or {})
                base_sha = payload.get("base_sha")
        except Exception:
            pass
        return ws_ref, actor_id, base_sha

    def _previous_workspace(self, card_id: int) -> str | None:
        try:
            row = self.conn.execute(
                "SELECT workspace_ref FROM attempts WHERE card_id=? AND kind IN ('work','improvement') AND workspace_ref IS NOT NULL ORDER BY id DESC LIMIT 1",
                (card_id,),
            ).fetchone()
            if row is not None and row["workspace_ref"] and os.path.isdir(str(row["workspace_ref"])):
                return str(row["workspace_ref"])
        except Exception:
            pass
        return None

    def _record_workspace_ref(self, attempt_id: int, workspace: str) -> None:
        try:
            self.conn.execute("UPDATE attempts SET workspace_ref=? WHERE id=?", (workspace, attempt_id))
        except Exception:
            pass

    # -- attempt execution ------------------------------------------------
    def _maybe_heartbeat(self, claim_token: str, card_id: int, ctx: dict[str, Any]) -> None:
        now = time.monotonic()
        if now - ctx["last_heartbeat"] >= self.cfg.heartbeat_seconds:
            try:
                service.heartbeat(self.conn, self.actor, card_id, claim_token, self.cfg.lease_seconds)
                ctx["last_heartbeat"] = now
            except Exception:
                pass

    def _run_claimed(self, claimed: dict[str, Any]) -> dict[str, Any]:
        mode = claimed["mode"]
        card_id = int(claimed["card_id"])
        claim_token = str(claimed["claim_token"])
        attempt_id = int(claimed["attempt"]["id"])
        detail = service.get_card_detail(self.conn, card_id)
        workspace = None
        prior_ws, prior_actor, prior_base = self._prior_workspace_info(card_id)
        prior_exists = bool(prior_ws and os.path.isdir(prior_ws))
        # Continuation: Needs Improvement resumes the original builder workspace; failed work retries also continue
        # from the task's prior workspace (same identity reuses the dir; another builder gets the snapshot).
        if mode == "improvement" and prior_exists:
            workspace = prior_ws
        elif mode == "work" and prior_exists and prior_actor == self.actor["id"]:
            workspace = prior_ws
        if workspace is None:
            workspace = self._make_workspace(detail, attempt_id)
            if mode in ("improvement", "work"):
                self._materialize_prior_workspace(detail, workspace)
        if mode == "review":
            self._materialize_prior_workspace(detail, workspace)
        self._record_workspace_ref(attempt_id, workspace)
        if mode != "review":
            base_sha_to_record: str | None = None
            if mode in ("improvement", "work") and (prior_ws or prior_base):
                base_sha_to_record = prior_base
            if not base_sha_to_record:
                try:
                    base = subprocess.run(["git", "-C", workspace, "rev-parse", "HEAD"], capture_output=True, text=True, timeout=15)
                    if base.returncode == 0 and base.stdout.strip():
                        base_sha_to_record = base.stdout.strip()
                except Exception:
                    pass
            if base_sha_to_record:
                try:
                    service.append_attempt_event(self.conn, self.actor, attempt_id, "workspace_base", {"base_sha": base_sha_to_record})
                except Exception:
                    pass
        if mode == "review":
            role_for_tools = "reviewer"
        elif detail.get("kind") == "plan" or self.cfg.role == "planner":
            role_for_tools = "planner"
        else:
            role_for_tools = "builder"
        project_info = detail.get("project") or {}
        effective_model = str(project_info.get("default_model") or "").strip() or self.cfg.model
        registry = tools.ToolRegistry(
            self.conn,
            self.actor,
            workspace,
            role=role_for_tools,
            sandbox_config=self.cfg.sandbox,
            browser_allowlist=self.cfg.browser_allowlist,
            protected_paths=list(project_info.get("protected_paths") or []),
            source_card_id=card_id if detail.get("kind") == "plan" else None,
            max_plan_size=self.cfg.max_plan_size,
            safe_repo_roots=list(self.cfg.safe_repo_roots),
            allowed_tools=list(project_info.get("default_tools") or []) or None,
        )
        if mode == "review":
            self._materialize_artifacts(detail, workspace)
        secrets = self._secrets()
        trusted_results: list[dict[str, Any]] = []
        if mode == "review":
            trusted_results = self._run_trusted_checks(project_info, workspace, include_tests=True)
        else:
            trusted_results = self._run_trusted_checks(project_info, workspace, include_tests=False)
        trusted_checks = self._format_trusted_checks(trusted_results)
        if trusted_results:
            self._persist_trusted_checks(trusted_results, attempt_id, secrets)
        trusted_failed = [r for r in trusted_results if not r.get("ok")]
        ctx: dict[str, Any] = {
            "start": time.monotonic(),
            "pause_seconds": 0.0,
            "last_heartbeat": time.monotonic(),
            "attempt_id": attempt_id,
            "model": effective_model,
        }
        started_at = time.time()
        raw_entries: list[dict[str, Any]] = []
        context_entries: list[dict[str, Any]] = []
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": self._system_prompt(mode, detail.get("kind"))},
            {"role": "user", "content": self._user_prompt(detail, mode, workspace, trusted_checks)},
        ]
        # canonical transcript context entries include the initial messages
        for m in messages:
            e = {"type": "message", "role": m["role"], "content": m["content"]}
            raw_entries.append(e)
            context_entries.append(dict(e))
        checkpoint = None
        if mode == "improvement":
            try:
                checkpoint = service.get_context_checkpoint(self.conn, card_id, int(self.actor["id"]))
            except Exception:
                checkpoint = None
            if checkpoint:
                ck_msgs, ck_summary = self._checkpoint_messages(checkpoint)
                if ck_msgs:
                    messages = [messages[0]] + ck_msgs + [messages[1]]
                if ck_summary:
                    ck_entry = {"type": "message", "role": "system", "content": "[Previous attempt context checkpoint]\n" + ck_summary}
                    raw_entries.insert(1, ck_entry)
                    context_entries.insert(1, dict(ck_entry))
                try:
                    service.append_attempt_event(
                        self.conn,
                        self.actor,
                        attempt_id,
                        "checkpoint_loaded",
                        {"entries": len(checkpoint.get("entries") or []), "summary_chars": len(ck_summary), "session_id": checkpoint.get("session_id")},
                    )
                except Exception:
                    pass
        meta = {
            "type": "meta",
            "schema_version": 1,
            "producer": "swarmboard-agent-loop",
            "harness": "builtin",
            "model": effective_model,
            "session_id": None,
            "created_at": started_at,
            "redacted": False,
            "attempt_id": attempt_id,
            "card_id": card_id,
        }
        prompt_tokens = completion_tokens = 0
        cost_usd = 0.0
        steps = 0
        session_id: str | None = None
        if mode == "improvement":
            session_id = str((claimed.get("attempt") or {}).get("session_id") or "") or None
            if session_id is None and checkpoint:
                session_id = checkpoint.get("session_id")
        last_compaction_summary = ""
        compacted_entries: list[dict[str, Any]] | None = None
        summary = ""
        error: str | None = None
        review_decision: str | None = None
        review_evidence: str | None = None
        final_result: dict[str, Any] = {}
        hb_stop = threading.Event()

        def _hb_loop() -> None:
            try:
                db_file = self.conn.execute("PRAGMA database_list").fetchone()[2]
            except Exception:
                return
            hb_conn = None
            try:
                while not hb_stop.wait(max(1.0, float(self.cfg.heartbeat_seconds))):
                    try:
                        if hb_conn is None:
                            import sqlite3 as _sqlite3
                            hb_conn = _sqlite3.connect(db_file, timeout=30, isolation_level=None)
                            hb_conn.row_factory = _sqlite3.Row
                        service.heartbeat(hb_conn, dict(self.actor), card_id, claim_token, self.cfg.lease_seconds)
                    except Exception:
                        pass
            finally:
                if hb_conn is not None:
                    try:
                        hb_conn.close()
                    except Exception:
                        pass

        hb_thread = threading.Thread(target=_hb_loop, name=f"swarmboard-hb-{attempt_id}", daemon=True)
        hb_thread.start()
        try:
            while steps < self.cfg.max_steps:
                self._maybe_heartbeat(claim_token, card_id, ctx)
                # stop promptly if the card was cancelled/overridden/reassigned by a human
                try:
                    current = service._get_card_row(self.conn, card_id)
                    if mode == "review":
                        if current["status"] != "Pending Review" or current["review_owner_id"] != self.actor["id"]:
                            raise AgentError("card ownership lost (review cancelled/reassigned)")
                    else:
                        if current["status"] != "In Progress" or current["owner_id"] != self.actor["id"]:
                            raise AgentError("card ownership lost (cancelled/overridden/reassigned)")
                except AgentError:
                    raise
                except Exception:
                    pass
                # compaction check on context entries/messages (reserve tool-schema tokens from the context budget)
                try:
                    tools_tokens = compaction.estimate_tokens(registry.schemas())
                except Exception:
                    tools_tokens = 0
                effective_context = max(1024, int(self.cfg.context_length) - int(tools_tokens))
                if compaction.should_compact(compaction.estimate_tokens(messages), effective_context, self.cfg.max_output_tokens, config=self.cfg.compaction):
                    def _summary_fn(dropped: list[dict[str, Any]]) -> str | None:
                        if not getattr(self.cfg.compaction, "summarize_with_model", False):
                            return None
                        return self._summarize_dropped(dropped)

                    comp = compaction.compact_entries(
                        context_entries,
                        context_length=effective_context,
                        max_output_tokens=self.cfg.max_output_tokens,
                        summary_fn=_summary_fn,
                        config=self.cfg.compaction,
                        model=effective_model,
                    )
                    if comp["compacted"]:
                        ev = dict(comp["event"] or {})
                        ev_entry = {"type": "compaction", **{k: v for k, v in ev.items() if k != "type"}}
                        if not ev_entry.get("summary"):
                            ev_entry["summary"] = str(comp.get("summary") or "compacted context")
                        ev_entry["tokens_before"] = int(ev_entry.get("tokens_before", comp.get("tokens_before", 0)) or 0)
                        ev_entry["tokens_after"] = int(ev_entry.get("tokens_after", comp.get("tokens_after", 0)) or 0)
                        raw_entries.append(ev_entry)
                        context_entries = comp["entries"]
                        compacted_entries = list(comp["entries"])
                        last_compaction_summary = str(comp.get("summary") or ev_entry.get("summary") or "")
                        messages = compaction.context_messages(comp)
                data = self._call_model(messages, registry.schemas(), ctx)
                steps += 1
                if data.get("id"):
                    session_id = str(data.get("id"))
                usage = data.get("usage") or {}
                prompt_tokens += int(usage.get("prompt_tokens") or 0)
                completion_tokens += int(usage.get("completion_tokens") or 0)
                try:
                    cost_usd += float(usage.get("cost") or usage.get("total_cost") or 0.0)
                except (TypeError, ValueError):
                    pass
                if self.cfg.max_completion_tokens and completion_tokens > self.cfg.max_completion_tokens:
                    raise AgentError(
                        f"attempt completion token budget exceeded ({completion_tokens} > {self.cfg.max_completion_tokens} "
                        f"generated tokens over {steps} model calls; prompt/prefill tokens are not counted)"
                    )
                choices = data.get("choices") or []
                msg = (choices[0].get("message") if choices and isinstance(choices[0], dict) else None) or {}
                content = msg.get("content")
                if content is None:
                    content = ""
                if not isinstance(content, str):
                    content = json.dumps(content, ensure_ascii=False)
                # Capture provider thinking/reasoning traces (OpenAI-compatible reasoning_content or reasoning).
                reasoning_text = msg.get("reasoning_content")
                if not isinstance(reasoning_text, str) or not reasoning_text.strip():
                    reasoning_text = msg.get("reasoning")
                    if isinstance(reasoning_text, dict):
                        reasoning_text = reasoning_text.get("content") or reasoning_text.get("text") or reasoning_text.get("summary")
                    if reasoning_text is not None and not isinstance(reasoning_text, str):
                        reasoning_text = json.dumps(reasoning_text, ensure_ascii=False)
                if isinstance(reasoning_text, str) and reasoning_text.strip():
                    r_entry = {"type": "reasoning", "content": reasoning_text}
                    raw_entries.append(r_entry)
                    # Reasoning traces are audit/transcript only — never re-sent in the model context.
                tool_calls = msg.get("tool_calls") or []
                if content.strip():
                    entry = {"type": "message", "role": "assistant", "content": content}
                    raw_entries.append(entry)
                    context_entries.append(dict(entry))
                if not tool_calls:
                    summary = content.strip() or summary
                    if mode == "review":
                        raise AgentError("reviewer did not call submit_review")
                    break
                # append OpenAI assistant message for next turn
                assistant_msg: dict[str, Any] = {"role": "assistant", "content": content}
                if tool_calls:
                    assistant_msg["tool_calls"] = tool_calls
                messages.append(assistant_msg)
                finish_requested = False
                parsed_calls: list[dict[str, Any]] = []
                for tc in tool_calls:
                    if not isinstance(tc, dict):
                        continue
                    tc_id = str(tc.get("id") or f"call_{steps}_{len(raw_entries)}")
                    fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                    name = str(fn.get("name") or tc.get("name") or "")
                    raw_args = fn.get("arguments") if "arguments" in fn else tc.get("arguments", {})
                    if isinstance(raw_args, str):
                        try:
                            args = json.loads(raw_args) if raw_args.strip() else {}
                        except ValueError:
                            args = {}
                    elif isinstance(raw_args, dict):
                        args = raw_args
                    else:
                        args = {}
                    if not isinstance(args, dict):
                        args = {}
                    tc_entry = {"type": "tool_call", "id": tc_id, "name": name, "arguments": args}
                    raw_entries.append(tc_entry)
                    context_entries.append(dict(tc_entry))
                    parsed_calls.append({"tc_id": tc_id, "name": name, "args": args})

                special_names = {"finish_task", "submit_review"}
                executable = [(i, item) for i, item in enumerate(parsed_calls) if item["name"] not in special_names]
                results: dict[int, tuple[bool, str]] = {}
                if executable:
                    if self.cfg.parallel_tools and len(executable) > 1:
                        workers = max(1, min(int(self.cfg.parallel_tool_workers or 8), len(executable)))
                        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="swarmboard-tool") as pool:
                            futs = {pool.submit(registry.execute, item["name"], item["args"]): idx for idx, item in executable}
                            for fut in as_completed(futs):
                                idx = futs[fut]
                                try:
                                    results[idx] = fut.result()
                                except Exception as exc:  # noqa: BLE001
                                    results[idx] = (False, f"{type(exc).__name__}: {exc}")
                    else:
                        for idx, item in executable:
                            results[idx] = registry.execute(item["name"], item["args"])

                for idx, item in enumerate(parsed_calls):
                    tc_id = item["tc_id"]
                    name = item["name"]
                    args = item["args"]
                    if name == "finish_task" and mode != "review":
                        summary = str(args.get("summary") or content or summary or "completed")
                        ok, out = True, "finish acknowledged"
                        finish_requested = True
                    elif name == "submit_review" and mode == "review":
                        review_decision = str(args.get("decision") or "")
                        review_evidence = str(args.get("evidence") or "")
                        if review_decision not in ("verified", "needs_improvement"):
                            ok, out = False, "decision must be 'verified' or 'needs_improvement'"
                            review_decision = None
                        elif not review_evidence.strip():
                            ok, out = False, "evidence is required for review decision"
                            review_decision = None
                        elif review_decision == "verified" and detail.get("kind") != "plan" and trusted_failed:
                            failed_txt = ", ".join(f"{r['label']} exit_code={r.get('exit_code')} ok={r.get('ok')}" for r in trusted_failed)
                            ok, out = False, f"verified decision rejected: trusted project checks failed ({failed_txt}); submit needs_improvement with these findings or investigate further"
                            review_decision = None
                        else:
                            summary = str(args.get("summary") or review_evidence[:300])
                            ok, out = True, "review recorded"
                            finish_requested = True
                    elif name in special_names:
                        ok, out = False, f"tool '{name}' is not valid in mode '{mode}'"
                    else:
                        ok, out = results.get(idx, (False, "tool did not execute"))
                    tr_entry: dict[str, Any] = {"type": "tool_result", "tool_call_id": tc_id, "name": name, "ok": bool(ok)}
                    out_bytes = out.encode("utf-8", errors="replace")
                    inline_cap = max(4096, min(60 * 1024, int(getattr(self.cfg.compaction, "inline_output_cap", 64 * 1024) or 64 * 1024)))
                    if len(out_bytes) > inline_cap:
                        try:
                            art = service.upload_artifact(self.conn, self.actor, attempt_id, f"tool-output-{tc_id}.txt", "text/plain", transcript_mod.redact_bytes(out_bytes, self._secrets()), self.storage_dir, kind="tool_output")
                            clipped = out_bytes[: max(1024, inline_cap - 1000)].decode("utf-8", errors="ignore")
                            tr_entry["truncated"] = True
                            tr_entry["output_artifact"] = art["filename"]
                            out = clipped
                        except Exception:
                            out = out_bytes[: max(1024, inline_cap - 1000)].decode("utf-8", errors="ignore")
                    if ok:
                        tr_entry["output"] = out
                    else:
                        tr_entry["error"] = out
                        tr_entry["output"] = out
                    raw_entries.append(tr_entry)
                    context_entries.append(dict(tr_entry))
                    messages.append({"role": "tool", "tool_call_id": tc_id, "name": name, "content": out})
                if finish_requested:
                    break
            else:
                raise AgentError(f"max_steps ({self.cfg.max_steps}) exceeded")
            if mode == "review" and review_decision is None:
                raise AgentError("reviewer did not submit a valid review decision")
            if not summary:
                summary = "completed" if mode != "review" else (review_evidence or "reviewed")[:300]
            final_result = {
                "summary": summary,
                "session_id": session_id,
                "model": effective_model,
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "cost_usd": cost_usd,
                "steps": steps,
            }
            if mode == "review":
                final_result["decision"] = review_decision
                final_result["evidence"] = review_evidence
            if trusted_results:
                final_result["trusted_checks"] = [
                    {"label": r["label"], "command": r["command"], "ok": bool(r.get("ok")), "exit_code": r.get("exit_code"), "timed_out": bool(r.get("timed_out"))} for r in trusted_results
                ]
            # upload workspace state (tar.gz/diff) + workspace artifacts before transcript (artifact refs resolve)
            secrets = self._secrets()
            if mode != "review":
                for ws_art in self._workspace_artifacts(workspace):
                    try:
                        data = ws_art["data"]
                        if ws_art["kind"] in ("diff", "manifest"):
                            data = transcript_mod.redact_bytes(data, secrets)
                        service.upload_artifact(self.conn, self.actor, attempt_id, ws_art["filename"], ws_art["content_type"], data, self.storage_dir, kind=ws_art["kind"])
                    except Exception:
                        pass
            uploaded = self._upload_workspace_artifacts(workspace, attempt_id)
            entries_out = [dict(meta, session_id=session_id, redacted=bool(secrets))] + raw_entries + [{"type": "result", "result": final_result}]
            entries_out = transcript_mod.redact_obj(entries_out, secrets)
            transcript_data = ("\n".join(json.dumps(e, ensure_ascii=False, sort_keys=True) for e in entries_out) + "\n").encode("utf-8")
            transcript_artifact_id: int | None = None
            try:
                tr_art = service.upload_transcript(self.conn, self.actor, attempt_id, transcript_data, self.storage_dir)
                if isinstance(tr_art, dict) and tr_art.get("id") is not None:
                    transcript_artifact_id = int(tr_art["id"])
            except Exception as exc:  # noqa: BLE001
                error = f"transcript upload failed: {exc}"
            if mode != "review":
                self._save_checkpoint(
                    card_id,
                    attempt_id,
                    summary=summary,
                    context_entries=context_entries,
                    compacted_entries=compacted_entries,
                    compaction_summary=last_compaction_summary,
                    session_id=session_id,
                    transcript_artifact_id=transcript_artifact_id,
                )
            if mode == "review":
                evidence_out = review_evidence or ""
                if trusted_results:
                    evidence_out = (evidence_out.rstrip() + "\n\n[harness trusted checks] " + "; ".join(
                        f"{r['label']}={'PASS' if r.get('ok') else 'FAIL'}(exit={r.get('exit_code')})" for r in trusted_results
                    )).strip()
                res = service.finish_attempt(
                    self.conn,
                    self.actor,
                    attempt_id,
                    review_decision,
                    summary=transcript_mod.redact_text(summary, secrets),
                    evidence=transcript_mod.redact_text(evidence_out, secrets),
                    session_id=session_id,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    cost_usd=cost_usd,
                    steps=steps,
                    storage_dir=self.storage_dir,
                )
            else:
                res = service.finish_attempt(
                    self.conn,
                    self.actor,
                    attempt_id,
                    "succeeded" if error is None else "failed",
                    summary=transcript_mod.redact_text(summary, secrets),
                    error=transcript_mod.redact_text(error, secrets) if error else error,
                    session_id=session_id,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    cost_usd=cost_usd,
                    steps=steps,
                    storage_dir=self.storage_dir,
                )
            return {
                "mode": mode,
                "card_id": card_id,
                "attempt_id": attempt_id,
                "status": "succeeded" if error is None else "failed",
                "result": res,
                "workspace": workspace,
                "uploaded_artifacts": len(uploaded),
                "steps": steps,
                "tokens": {"prompt": prompt_tokens, "completion": completion_tokens},
                "summary": summary,
            }
        except Exception as exc:  # noqa: BLE001
            error = str(exc)
            secrets = self._secrets()
            ownership_lost = "card ownership lost" in error
            # try to upload an error transcript and finish/release cleanly
            try:
                entries_out = [dict(meta, session_id=session_id, redacted=True)] + raw_entries + [
                    {"type": "error", "message": error[:1000]},
                    {"type": "result", "result": {"summary": summary or error[:300], "session_id": session_id, "prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens, "cost_usd": cost_usd, "steps": steps}},
                ]
                entries_out = transcript_mod.redact_obj(entries_out, secrets)
                transcript_data = ("\n".join(json.dumps(e, ensure_ascii=False, sort_keys=True) for e in entries_out) + "\n").encode("utf-8")
                service.upload_transcript(self.conn, self.actor, attempt_id, transcript_data, self.storage_dir)
            except Exception:
                pass
            try:
                if ownership_lost:
                    self.conn.execute("UPDATE attempts SET status='cancelled', ended_at=?, error=?, summary=COALESCE(summary,'cancelled/reassigned') WHERE id=?", (time.time(), "cancelled_or_reassigned", attempt_id))
                elif mode == "review":
                    service.release(self.conn, self.actor, card_id, claim_token)
                else:
                    service.finish_attempt(
                        self.conn,
                        self.actor,
                        attempt_id,
                        "failed",
                        summary=transcript_mod.redact_text(summary or "attempt failed", secrets),
                        error=transcript_mod.redact_text(error[:1000], secrets),
                        session_id=session_id,
                        prompt_tokens=prompt_tokens,
                        completion_tokens=completion_tokens,
                        cost_usd=cost_usd,
                        steps=steps,
                    )
            except Exception:
                pass
            return {
                "mode": mode,
                "card_id": card_id,
                "attempt_id": attempt_id,
                "status": "failed",
                "error": error,
                "workspace": workspace,
                "steps": steps,
                "tokens": {"prompt": prompt_tokens, "completion": completion_tokens},
            }
        finally:
            hb_stop.set()

    # -- public API -------------------------------------------------------
    def run_once(self) -> dict[str, Any] | None:
        claimed = self._claim()
        if claimed is None:
            return None
        return self._run_claimed(claimed)

    def run_loop(self, *, max_iterations: int | None = None, poll_seconds: float = 2.0, stop_event: Any = None) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        iterations = 0
        while True:
            if stop_event is not None and stop_event.is_set():
                break
            res = self.run_once()
            if res is not None:
                results.append(res)
            iterations += 1
            if max_iterations is not None and iterations >= max_iterations:
                break
            if res is None:
                if poll_seconds > 0:
                    time.sleep(poll_seconds)
                elif max_iterations is None:
                    break
        return results
