"""Swarm concurrency verification: two builders genuinely work in parallel on disjoint files,
reviewers verify in parallel, and integrations merge cleanly under the per-project repo lock.
Also covers same-file parallel edits -> conflict detected/handled + force-resolve, repo consistency,
and concurrent claim race safety."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import time
import unittest

from swarmboard import agent, db, service


def _git(repo: str, *args: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.update({
        "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.com",
        "GIT_TERMINAL_PROMPT": "0",
    })
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, env=env)


def _init_repo(repo: str) -> None:
    os.makedirs(repo, exist_ok=True)
    r = _git(repo, "init")
    if r.returncode != 0:
        raise RuntimeError(r.stderr)
    _git(repo, "symbolic-ref", "HEAD", "refs/heads/main")
    _git(repo, "config", "core.autocrlf", "false")
    with open(os.path.join(repo, "README.md"), "wb") as fh:
        fh.write(b"# parallel demo\n")
    _git(repo, "add", "-A")
    r = _git(repo, "commit", "-m", "initial commit")
    if r.returncode != 0:
        raise RuntimeError(r.stderr)


def _completion(msg: dict, call_id: str) -> dict:
    return {
        "id": call_id,
        "object": "chat.completion",
        "model": "default",
        "choices": [{"index": 0, "message": msg, "finish_reason": "tool_calls"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    }


class SwarmParallelBase(unittest.TestCase):
    def setUp(self):
        # Ensure git clones/checkouts in agent workspaces keep LF (no CRLF drift vs git blobs on Windows)
        self._git_env_keys = ("GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0")
        self._old_git_env = {k: os.environ.get(k) for k in self._git_env_keys}
        os.environ["GIT_CONFIG_COUNT"] = "1"
        os.environ["GIT_CONFIG_KEY_0"] = "core.autocrlf"
        os.environ["GIT_CONFIG_VALUE_0"] = "false"
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "sb.db")
        self.storage = os.path.join(self.tmp.name, "storage")
        self.ws = os.path.join(self.tmp.name, "ws")
        self.repo = os.path.join(self.tmp.name, "repo")
        os.makedirs(self.storage)
        os.makedirs(self.ws)
        _init_repo(self.repo)
        db.init_db(self.db_path)
        conn = db.connect(self.db_path)
        try:
            op = service.create_actor(conn, "operator", "human", "Operator")
            b1 = service.create_actor(conn, "builder-1", "agent", "Builder 1")
            b2 = service.create_actor(conn, "builder-2", "agent", "Builder 2")
            r1 = service.create_actor(conn, "reviewer-1", "agent", "Reviewer 1")
            r2 = service.create_actor(conn, "reviewer-2", "agent", "Reviewer 2")
            self.op = service._get_actor_row(conn, op["id"])
            self.b1 = service._get_actor_row(conn, b1["id"])
            self.b2 = service._get_actor_row(conn, b2["id"])
            self.r1 = service._get_actor_row(conn, r1["id"])
            self.r2 = service._get_actor_row(conn, r2["id"])
            self.project = service.create_project(
                conn, self.op, "Parallel Project", repo_path=self.repo,
                test_command="echo ok", autonomy="auto", merge_requires_approval=False,
            )
            self.board = service.create_board(conn, self.op, self.project["id"], "Main")
        finally:
            conn.close()

    def tearDown(self):
        for k, v in self._old_git_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def _task(self, title: str, description: str) -> dict:
        conn = db.connect(self.db_path)
        try:
            return service.create_card(
                conn, self.op, self.board["id"], title, description=description,
                acceptance_criteria="file exists with expected content", verification_instructions="inspect materialized workspace and run tests",
                status="Pending",
            )
        finally:
            conn.close()

    def _agent_cfg(self, handle: str, role: str) -> agent.AgentConfig:
        return agent.AgentConfig(
            proxy_url="http://127.0.0.1:1/v1", model="default", token="unused", actor_handle=handle,
            role=role, workspace_root=os.path.join(self.ws, handle), lease_seconds=60, heartbeat_seconds=5,
            max_steps=10, max_attempt_seconds=60,
            sandbox=agent.sandbox.SandboxConfig(mode="unprivileged", allow_weak_fallback=True),
        )

    def _payload_text(self, payload: dict) -> str:
        out = []
        for m in payload.get("messages") or []:
            if isinstance(m, dict):
                c = m.get("content")
                if isinstance(c, str):
                    out.append(c)
                elif isinstance(c, list):
                    out.append(" ".join(str(x.get("text") or "") for x in c if isinstance(x, dict)))
        return "\n".join(out)

    def _builder_model(self, resolver, barrier: threading.Barrier, observed: dict, key: str):
        state = {"n": 0, "path": None}

        def call(payload):
            state["n"] += 1
            n = state["n"]
            if n == 1:
                # Decide what to write from the card in the prompt (any builder may claim either card).
                path, content = resolver(self._payload_text(payload))
                state["path"] = path
                # Both builders are inside their attempts right now; prove overlap with a barrier.
                conn = db.connect(self.db_path)
                try:
                    rows = {r["id"]: dict(r) for r in conn.execute("SELECT id, status, owner_id FROM cards WHERE id IN (?,?)", tuple(observed["card_ids"])).fetchall()}
                finally:
                    conn.close()
                observed["at_barrier"][key] = {"t": time.monotonic(), "cards": rows}
                barrier.wait(timeout=20)
                msg = {"role": "assistant", "content": f"writing {path}", "tool_calls": [
                    {"id": f"c_write_{key}", "type": "function", "function": {"name": "write_file", "arguments": json.dumps({"path": path, "content": content})}}
                ]}
            else:
                msg = {"role": "assistant", "content": "", "tool_calls": [
                    {"id": f"c_finish_{key}", "type": "function", "function": {"name": "finish_task", "arguments": json.dumps({"summary": f"wrote {state['path']}"})}}
                ]}
            return _completion(msg, f"chatcmpl-{key}-{n}")
        return call

    def _run_two_builders(self, tasks: list[dict], resolver):
        barrier = threading.Barrier(2)
        observed = {"card_ids": [t["id"] for t in tasks], "at_barrier": {}, "runs": {}}
        results: dict[str, dict] = {}
        errors: dict[str, BaseException] = {}
        threads: list[threading.Thread] = []

        def run(key: str, actor_row, task):
            conn = db.connect(self.db_path)
            try:
                rt = agent.AgentRuntime(conn, actor_row, self.storage, self._agent_cfg(actor_row["handle"], "builder"), proxy_call=self._builder_model(resolver, barrier, observed, key))
                start = time.monotonic()
                try:
                    results[key] = rt.run_once()
                except BaseException as exc:  # noqa: BLE001
                    errors[key] = exc
                observed["runs"][key] = {"start": start, "end": time.monotonic(), "card_id": (results.get(key) or {}).get("card_id")}
            finally:
                conn.close()

        for i, task in enumerate(tasks):
            key = "A" if i == 0 else "B"
            actor_row = self.b1 if i == 0 else self.b2
            t = threading.Thread(target=run, args=(key, actor_row, task), daemon=True)
            threads.append(t)
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=45)
        self.assertFalse(any(t.is_alive() for t in threads), "builder threads did not finish in time")
        self.assertEqual(errors, {}, f"builder errors: {errors}")
        return observed, results

    def _status(self, card_id: int) -> str:
        conn = db.connect(self.db_path)
        try:
            return service._get_card_row(conn, card_id)["status"]
        finally:
            conn.close()

    def _reviewer_model(self, barrier: threading.Barrier | None, observed: dict, key: str):
        state = {"n": 0}

        def call(payload):
            state["n"] += 1
            if barrier is not None:
                observed.setdefault("review_barrier", {})[key] = time.monotonic()
                barrier.wait(timeout=20)
            msg = {"role": "assistant", "content": "", "tool_calls": [
                {"id": f"c_review_{key}", "type": "function", "function": {"name": "submit_review", "arguments": json.dumps({"decision": "verified", "evidence": "inspected workspace files and trusted test_command passed", "summary": "verified"})}}
            ]}
            return _completion(msg, f"chatcmpl-r-{key}-{state['n']}")
        return call

    def _run_two_reviewers(self, cards: list[dict]):
        barrier = threading.Barrier(2)
        observed = {"review_barrier": {}, "runs": {}}
        results: dict[str, dict] = {}
        errors: dict[str, BaseException] = {}
        threads: list[threading.Thread] = []

        def run(key: str, actor_row, card):
            conn = db.connect(self.db_path)
            try:
                rt = agent.AgentRuntime(conn, actor_row, self.storage, self._agent_cfg(actor_row["handle"], "reviewer"), proxy_call=self._reviewer_model(barrier, observed, key))
                start = time.monotonic()
                try:
                    results[key] = rt.run_once()
                except BaseException as exc:  # noqa: BLE001
                    errors[key] = exc
                observed["runs"][key] = {"start": start, "end": time.monotonic(), "card_id": card["id"]}
            finally:
                conn.close()

        for i, card in enumerate(cards):
            key = "A" if i == 0 else "B"
            actor_row = self.r1 if i == 0 else self.r2
            t = threading.Thread(target=run, args=(key, actor_row, card), daemon=True)
            threads.append(t)
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=45)
        self.assertFalse(any(t.is_alive() for t in threads), "reviewer threads did not finish in time")
        self.assertEqual(errors, {}, f"reviewer errors: {errors}")
        return observed, results


class SwarmParallelTest(SwarmParallelBase):
    def test_two_builders_work_in_parallel_and_both_integrations_merge(self):
        ta = self._task("Task A writes src/a.js", "Create src/a.js with A content")
        tb = self._task("Task B writes src/b.js", "Create src/b.js with B content")

        def resolver(text):
            if "src/a.js" in text:
                return "src/a.js", "export const a = 'alpha';\n"
            return "src/b.js", "export const b = 'beta';\n"

        observed, results = self._run_two_builders([ta, tb], resolver)
        self.assertEqual(len(results), 2)
        self.assertEqual({r["status"] for r in results.values()}, {"succeeded"})
        self.assertEqual((self._status(ta["id"]), self._status(tb["id"])), ("Pending Review", "Pending Review"))
        # Timing proof 1: both attempts were In Progress at the barrier (same wall-clock moment)
        at = observed["at_barrier"]
        self.assertEqual(set(at.keys()), {"A", "B"})
        for key in ("A", "B"):
            for card in at[key]["cards"].values():
                self.assertEqual(card["status"], "In Progress")
        self.assertLess(abs(at["A"]["t"] - at["B"]["t"]), 20.0)
        # Timing proof 2: builder attempt wall-clock windows overlap
        runs = list(observed["runs"].values())
        self.assertEqual(len(runs), 2)
        self.assertTrue(all(r["card_id"] in (ta["id"], tb["id"]) for r in runs))
        self.assertEqual({r["card_id"] for r in runs}, {ta["id"], tb["id"]})
        self.assertLess(max(r["start"] for r in runs), min(r["end"] for r in runs), "builder runs did not overlap")
        # Both attempts recorded in DB with overlapping windows
        conn = db.connect(self.db_path)
        try:
            attempts = {r["card_id"]: dict(r) for r in conn.execute("SELECT * FROM attempts WHERE kind='work'").fetchall()}
            a_att, b_att = attempts[ta["id"]], attempts[tb["id"]]
            self.assertLess(a_att["started_at"], b_att["ended_at"])
            self.assertLess(b_att["started_at"], a_att["ended_at"])
        finally:
            conn.close()

        # Reviewers verify in parallel (barrier) -> auto policy integrates both under repo lock
        rev_obs, rev_results = self._run_two_reviewers([ta, tb])
        self.assertEqual(set(rev_obs["review_barrier"].keys()), {"A", "B"})
        self.assertEqual({r["status"] for r in rev_results.values()}, {"succeeded"})
        self.assertEqual((self._status(ta["id"]), self._status(tb["id"])), ("Done", "Done"))
        conn = db.connect(self.db_path)
        try:
            integs = service.list_integrations(conn, project_id=self.project["id"])
            self.assertEqual(len(integs), 2, integs)
            self.assertEqual({ig["status"] for ig in integs}, {"integrated"}, integs)
            by_card = {ig["card_id"]: ig for ig in integs}
            self.assertEqual(by_card[ta["id"]]["files_changed"], ["src/a.js"])
            self.assertEqual(by_card[tb["id"]]["files_changed"], ["src/b.js"])
            for ig in integs:
                self.assertTrue(ig["commit_sha"])
                self.assertTrue(ig["branch"])
        finally:
            conn.close()
        # Repo consistency: main has both files, clean tree, valid git objects, no conflict markers
        self.assertEqual(_git(self.repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(), "main")
        self.assertEqual(_git(self.repo, "status", "--porcelain").stdout.strip(), "")
        self.assertEqual(_git(self.repo, "fsck", "--no-progress").returncode, 0)
        with open(os.path.join(self.repo, "src", "a.js"), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "export const a = 'alpha';\n")
        with open(os.path.join(self.repo, "src", "b.js"), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "export const b = 'beta';\n")
        log = _git(self.repo, "log", "--oneline").stdout
        self.assertIn("card #%d" % ta["id"], log)
        self.assertIn("card #%d" % tb["id"], log)
        # both cards Done and verification records exist
        conn = db.connect(self.db_path)
        try:
            for t in (ta, tb):
                d = service.get_card_detail(conn, t["id"])
                self.assertEqual(d["status"], "Done")
                self.assertTrue(any(v["result"] == "verified" for v in d["verifications"]))
        finally:
            conn.close()

    def test_same_file_parallel_edits_conflict_detected_repo_consistent_then_force_resolve(self):
        ta = self._task("Task A edits src/shared.js", "Write A version of src/shared.js")
        tb = self._task("Task B edits src/shared.js", "Write B version of src/shared.js")
        content_a = "export const version = 'A';\n"
        content_b = "export const version = 'B';\n"

        def resolver(text):
            if "Task A edits" in text:
                return "src/shared.js", content_a
            return "src/shared.js", content_b

        def expected(card_id):
            return content_b if card_id == tb["id"] else content_a

        observed, results = self._run_two_builders([ta, tb], resolver)
        self.assertEqual({r["status"] for r in results.values()}, {"succeeded"})
        self.assertEqual((self._status(ta["id"]), self._status(tb["id"])), ("Pending Review", "Pending Review"))
        self.assertTrue(observed["at_barrier"])
        _, rev_results = self._run_two_reviewers([ta, tb])
        self.assertEqual({r["status"] for r in rev_results.values()}, {"succeeded"})
        self.assertEqual((self._status(ta["id"]), self._status(tb["id"])), ("Done", "Done"))
        conn = db.connect(self.db_path)
        try:
            integs = service.list_integrations(conn, project_id=self.project["id"])
            self.assertEqual(len(integs), 2, integs)
            by_card = {ig["card_id"]: ig for ig in integs}
            statuses = sorted(ig["status"] for ig in integs)
            self.assertEqual(statuses, ["conflict", "integrated"], integs)
            conflicted_card = [cid for cid, ig in by_card.items() if ig["status"] == "conflict"][0]
            integrated_card = [cid for cid, ig in by_card.items() if ig["status"] == "integrated"][0]
            self.assertIn("conflict", (by_card[conflicted_card]["error"] or "").lower())
            self.assertIn("src/shared.js", (by_card[conflicted_card]["error"] or ""))
            # attention inbox surfaces the integration problem
            att = service.get_attention(conn)
            self.assertTrue(any(it.get("type") == "integration_problem" and it.get("card_id") == conflicted_card for it in att["items"]), att["items"])
        finally:
            conn.close()
        # Repo consistent: main has exactly the winning version, clean tree, no partial/conflict markers
        self.assertEqual(_git(self.repo, "status", "--porcelain").stdout.strip(), "")
        self.assertEqual(_git(self.repo, "fsck", "--no-progress").returncode, 0)
        content = open(os.path.join(self.repo, "src", "shared.js"), encoding="utf-8").read()
        self.assertEqual(content, expected(integrated_card))
        self.assertNotIn("<<<<<<<", content)
        self.assertEqual(_git(self.repo, "diff", "--check").returncode, 0)
        # Force-resolve the conflicted card as human -> accepted snapshot, audited, repo consistent
        conn = db.connect(self.db_path)
        try:
            res = service.integrate_card(conn, self.op, conflicted_card, self.storage, force=True)
            self.assertEqual(res["integration"]["status"], "integrated", res)
            forced_content = open(os.path.join(self.repo, "src", "shared.js"), encoding="utf-8").read()
            self.assertEqual(forced_content, expected(conflicted_card))
            events = conn.execute("SELECT type FROM events WHERE type='integration_force_resolved'").fetchall()
            self.assertGreaterEqual(len(events), 1)
            integs = service.list_integrations(conn, project_id=self.project["id"])
            self.assertTrue(all(ig["status"] == "integrated" for ig in integs), integs)
        finally:
            conn.close()
        self.assertEqual(_git(self.repo, "status", "--porcelain").stdout.strip(), "")
        self.assertEqual(_git(self.repo, "fsck", "--no-progress").returncode, 0)

    def test_concurrent_claim_same_card_only_one_wins(self):
        t = self._task("Claim race task", "race to claim")
        barrier = threading.Barrier(2)
        results: dict[str, object] = {}
        conn = db.connect(self.db_path)
        try:
            # ensure clean state; claims run on separate connections like separate workers
            pass
        finally:
            conn.close()

        def claim(key, actor_row):
            c = db.connect(self.db_path)
            try:
                barrier.wait(timeout=10)
                try:
                    results[key] = ("ok", service.claim_card(c, actor_row, t["id"]))
                except service.ApiError as exc:
                    results[key] = ("err", exc.code, exc.status)
            finally:
                c.close()

        th = [threading.Thread(target=claim, args=("b1", self.b1)), threading.Thread(target=claim, args=("b2", self.b2))]
        for x in th:
            x.start()
        for x in th:
            x.join(timeout=15)
        oks = [v for v in results.values() if v[0] == "ok"]
        errs = [v for v in results.values() if v[0] == "err"]
        self.assertEqual(len(oks), 1, results)
        self.assertEqual(len(errs), 1, results)
        self.assertIn(errs[0][1], ("card_claimed", "invalid_transition"))
        conn = db.connect(self.db_path)
        try:
            row = service._get_card_row(conn, t["id"])
            self.assertEqual(row["status"], "In Progress")
            running = conn.execute("SELECT COUNT(*) FROM attempts WHERE card_id=? AND status='running'", (t["id"],)).fetchone()[0]
            self.assertEqual(running, 1)
        finally:
            conn.close()

    def test_disjoint_builders_via_dispatcher_workers_run_concurrently(self):
        """Same proof through dispatcher.start_agents (two worker threads, fake upstream proxy)."""
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from swarmboard import dispatcher, proxy as proxy_mod, server as server_mod

        ta = self._task("Dispatcher task A", "Create src/da.js")
        tb = self._task("Dispatcher task B", "Create src/db.js")
        # Build token map
        conn = db.connect(self.db_path)
        try:
            tokens = {r["handle"]: None for r in conn.execute("SELECT handle FROM actors WHERE kind='agent'").fetchall()}
        finally:
            conn.close()
        # rotate tokens to known values
        conn = db.connect(self.db_path)
        try:
            for h in ("builder-1", "builder-2", "reviewer-1", "reviewer-2"):
                tokens[h] = service.rotate_actor_token(conn, h)["token"]
        finally:
            conn.close()

        barrier = threading.Barrier(2, timeout=20)
        seen_writes = []

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                return

            def _json(self, status, obj):
                data = json.dumps(obj).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.path.endswith("/models"):
                    self._json(200, {"data": [{"id": "default", "context_length": 100000, "max_output_tokens": 4096, "architecture": {"input_modalities": ["text"]}, "supported_parameters": ["tools"]}]})
                    return
                self._json(404, {"error": {"message": "not found"}})

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n).decode()) if n else {}
                msgs = body.get("messages") or []
                tools = [t.get("function", {}).get("name") for t in (body.get("tools") or []) if isinstance(t, dict)]
                tool_msgs = [m for m in msgs if isinstance(m, dict) and m.get("role") == "tool"]
                text = "\n".join(str(m.get("content") or "") for m in msgs if isinstance(m, dict))
                is_reviewer = "submit_review" in tools
                if is_reviewer:
                    tc = {"id": "call_review", "type": "function", "function": {"name": "submit_review", "arguments": json.dumps({"decision": "verified", "evidence": "dispatcher parallel verify", "summary": "verified"})}}
                    content = "Verifying."
                elif len(tool_msgs) == 0:
                    path = "src/da.js" if "Dispatcher task A" in text else "src/db.js"
                    # barrier inside first model call: both dispatcher workers are executing attempts at once
                    try:
                        barrier.wait()
                    except threading.BrokenBarrierError:
                        pass
                    seen_writes.append(path)
                    tc = {"id": "call_write", "type": "function", "function": {"name": "write_file", "arguments": json.dumps({"path": path, "content": f"// {path}\n"})}}
                    content = "Writing."
                elif len(tool_msgs) == 1:
                    tc = {"id": "call_finish", "type": "function", "function": {"name": "finish_task", "arguments": json.dumps({"summary": "wrote file"})}}
                    content = ""
                else:
                    tc = None
                    content = "done"
                msg = {"role": "assistant", "content": content}
                if tc:
                    msg["tool_calls"] = [tc]
                self._json(200, {"id": "chatcmpl-par", "object": "chat.completion", "model": "default", "choices": [{"index": 0, "message": msg, "finish_reason": "tool_calls" if tc else "stop"}], "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30}})

        class Quiet(ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, request, client_address):
                return

        upstream = Quiet(("127.0.0.1", 0), Handler)
        threading.Thread(target=upstream.serve_forever, daemon=True).start()
        up_port = upstream.server_address[1]
        import socket
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        cfg = {
            "server": {"host": "127.0.0.1", "port": port, "auth_mode": "token"},
            "storage": {"db_path": self.db_path, "storage_dir": self.storage, "workspace_root": self.ws},
            "proxy": {"enabled": True, "upstream_base_url": f"http://127.0.0.1:{up_port}/v1", "upstream_api_key": "EMPTY", "total_concurrency": 16, "swarm_concurrency": 14, "human_idle_seconds": 0.0, "discovery": {"refresh_seconds": 300}},
            "agents": {"enabled": True, "poll_seconds": 0.05, "lease_seconds": 60, "heartbeat_seconds": 5, "max_attempt_seconds": 60, "max_steps": 10, "parallel_tools": False, "workers": [
                {"handle": "builder-1", "role": "builder", "model": "default", "token": tokens["builder-1"], "poll_seconds": 0.05, "max_steps": 10},
                {"handle": "builder-2", "role": "builder", "model": "default", "token": tokens["builder-2"], "poll_seconds": 0.05, "max_steps": 10},
                {"handle": "reviewer-1", "role": "reviewer", "model": "default", "token": tokens["reviewer-1"], "poll_seconds": 0.05, "max_steps": 10},
                {"handle": "reviewer-2", "role": "reviewer", "model": "default", "token": tokens["reviewer-2"], "poll_seconds": 0.05, "max_steps": 10},
            ]},
            "sandbox": {"mode": "unprivileged", "allow_weak_fallback": True},
        }
        paths = {"db_path": self.db_path, "storage_dir": self.storage, "workspace_root": self.ws}

        def auth(tok):
            c = db.connect(self.db_path)
            try:
                try:
                    return service.authenticate(c, tok)
                except service.ApiError:
                    return None
            finally:
                c.close()

        proxy = proxy_mod.build_proxy(cfg, auth, auth_mode="token")
        srv = server_mod.create_server("127.0.0.1", port, self.db_path, self.storage, quiet=True, auth_mode="token", proxy=proxy, agents_enabled=True)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        handle = dispatcher.start_agents(cfg, paths, proxy=proxy)
        try:
            deadline = time.time() + 45
            done = False
            while time.time() < deadline:
                c = db.connect(self.db_path)
                try:
                    rows = [service._get_card_row(c, ta["id"]), service._get_card_row(c, tb["id"])]
                    if all(r["status"] == "Done" for r in rows):
                        done = True
                        break
                    # if both failed/blocked, break early to report
                    if any(r["status"] == "Blocked" for r in rows):
                        break
                finally:
                    c.close()
                time.sleep(0.2)
            self.assertTrue(done, "dispatcher parallel run did not complete both cards")
            self.assertEqual(set(seen_writes), {"src/da.js", "src/db.js"})
            self.assertEqual(_git(self.repo, "status", "--porcelain").stdout.strip(), "")
            for path in ("src/da.js", "src/db.js"):
                self.assertTrue(os.path.isfile(os.path.join(self.repo, path)), path)
            c = db.connect(self.db_path)
            try:
                integs = service.list_integrations(c, project_id=self.project["id"])
                self.assertEqual(len(integs), 2, integs)
                self.assertEqual({ig["status"] for ig in integs}, {"integrated"})
            finally:
                c.close()
        finally:
            if handle is not None:
                handle.stop()
            try:
                proxy.close()
            except Exception:
                pass
            srv.shutdown()
            srv.server_close()
            upstream.shutdown()
            upstream.server_close()


if __name__ == "__main__":
    unittest.main()
