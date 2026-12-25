"""Integration pipeline tests: verified workspace -> branch/commit -> human-approved or auto merge into merge_target,
protected-path violations blocked, rejection, provenance events/edges, attention items."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest

from swarmboard import agent, db, sandbox, service


def _git(repo, *args):
    env = dict(os.environ)
    env.update({"GIT_AUTHOR_NAME": "test", "GIT_AUTHOR_EMAIL": "test@local", "GIT_COMMITTER_NAME": "test", "GIT_COMMITTER_EMAIL": "test@local"})
    r = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, env=env, timeout=60)
    if r.returncode != 0:
        raise RuntimeError(f"git {args} failed: {r.stderr or r.stdout}")
    return r.stdout.strip()


def _make_repo(path):
    os.makedirs(path, exist_ok=True)
    _git(path, "init", "-b", "main")
    with open(os.path.join(path, "README.md"), "w", encoding="utf-8") as fh:
        fh.write("# Demo\n")
    _git(path, "add", "-A")
    _git(path, "commit", "-m", "initial")


class IntegrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "t.db")
        self.storage = os.path.join(self.tmp.name, "storage")
        self.ws = os.path.join(self.tmp.name, "ws")
        os.makedirs(self.storage); os.makedirs(self.ws)
        db.init_db(self.db_path)
        self.conn = db.connect(self.db_path)
        self.op = service._get_actor_row(self.conn, service.create_actor(self.conn, "operator", "human")["id"])
        self.b1 = service._get_actor_row(self.conn, service.create_actor(self.conn, "builder-1", "agent")["id"])
        self.r1 = service._get_actor_row(self.conn, service.create_actor(self.conn, "reviewer-1", "agent")["id"])

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _project(self, name, *, autonomy="semi_auto", protected=None, test_command="echo ok"):
        repo = os.path.join(self.tmp.name, f"repo-{name}")
        _make_repo(repo)
        proj = service.create_project(self.conn, self.op, name, repo_path=repo, test_command=test_command, protected_paths=protected or [], autonomy=autonomy)
        board = service.create_board(self.conn, self.op, proj["id"], "Main")
        return proj, board, repo

    def _builder_model(self, files):
        state = {"n": 0}
        items = list(files.items())

        def call(payload):
            state["n"] += 1
            n = state["n"]
            if n <= len(items):
                path, content = items[n - 1]
                msg = {"role": "assistant", "content": "write", "tool_calls": [{"id": f"w{n}", "type": "function", "function": {"name": "write_file", "arguments": json.dumps({"path": path, "content": content})}}]}
            else:
                msg = {"role": "assistant", "content": "", "tool_calls": [{"id": "fin", "type": "function", "function": {"name": "finish_task", "arguments": json.dumps({"summary": "implemented"})}}]}
            return {"id": f"chatcmpl-b-{n}", "object": "chat.completion", "model": "default", "choices": [{"index": 0, "message": msg, "finish_reason": "tool_calls"}], "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}
        return call

    def _reviewer_model(self, decision="verified", evidence="checked workspace diff and tests"):
        state = {"n": 0}

        def call(payload):
            state["n"] += 1
            msg = {"role": "assistant", "content": "", "tool_calls": [{"id": "rev", "type": "function", "function": {"name": "submit_review", "arguments": json.dumps({"decision": decision, "evidence": evidence, "summary": decision})}}]}
            return {"id": f"chatcmpl-r-{state['n']}", "object": "chat.completion", "model": "default", "choices": [{"index": 0, "message": msg, "finish_reason": "tool_calls"}], "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}
        return call

    def _run_work_and_review(self, card_id, files):
        bcfg = agent.AgentConfig(proxy_url="http://127.0.0.1:1/v1", model="default", token="unused", actor_handle="builder-1", role="builder", workspace_root=self.ws, lease_seconds=60, heartbeat_seconds=5, max_steps=10, max_attempt_seconds=60, sandbox=sandbox.SandboxConfig(mode="unprivileged"))
        b = agent.AgentRuntime(self.conn, self.b1, self.storage, bcfg, proxy_call=self._builder_model(files))
        res = b.run_once()
        self.assertIsNotNone(res)
        rcfg = agent.AgentConfig(proxy_url="http://127.0.0.1:1/v1", model="default", token="unused", actor_handle="reviewer-1", role="reviewer", workspace_root=self.ws, lease_seconds=60, heartbeat_seconds=5, max_steps=6, max_attempt_seconds=60, sandbox=sandbox.SandboxConfig(mode="unprivileged"))
        r = agent.AgentRuntime(self.conn, self.r1, self.storage, rcfg, proxy_call=self._reviewer_model())
        res2 = r.run_once()
        self.assertIsNotNone(res2)
        return service.get_card_detail(self.conn, card_id)

    def test_human_approved_integration_creates_branch_commit_and_merges(self):
        proj, board, repo = self._project("Semi", autonomy="semi_auto")
        task = service.create_card(self.conn, self.op, board["id"], "Add hello", acceptance_criteria="hello file exists", verification_instructions="check file", status="Pending")
        detail = self._run_work_and_review(task["id"], {"src/hello.txt": "hello world\n"})
        self.assertEqual(detail["status"], "Done")
        integ = detail["integration"]
        self.assertIsNotNone(integ)
        self.assertEqual((integ["status"], integ["policy"]), ("pending", "human_approval"))
        self.assertFalse(os.path.exists(os.path.join(repo, "src", "hello.txt")))
        # attention shows pending integration
        att = service.get_attention(self.conn)
        self.assertTrue(any(i["type"] == "integration_pending" and i.get("card_id") == task["id"] for i in att["items"]))
        # human integrates -> branch/commit + merge into main
        out = service.integrate_card(self.conn, self.op, task["id"], self.storage)
        self.assertEqual(out["integration"]["status"], "integrated", out["integration"])
        self.assertTrue(out["integration"]["branch"].startswith("swarm/card-"))
        self.assertTrue(os.path.isfile(os.path.join(repo, "src", "hello.txt")))
        self.assertEqual(open(os.path.join(repo, "src", "hello.txt"), encoding="utf-8").read(), "hello world\n")
        self.assertIn("swarmboard: card #", _git(repo, "log", "--oneline", "-3"))
        # provenance edge integrated_as card -> project
        d2 = service.get_card_detail(self.conn, task["id"])
        self.assertTrue(any(e["kind"] == "integrated_as" and e["node"]["type"] == "project" for e in d2["edges"]["outgoing"]))
        self.assertTrue(any(e["type"] == "integration_completed" for e in d2["events"]))

    def test_auto_policy_integrates_on_verification(self):
        proj, board, repo = self._project("Auto", autonomy="auto")
        task = service.create_card(self.conn, self.op, board["id"], "Add feature", acceptance_criteria="file exists", verification_instructions="check file", status="Pending")
        detail = self._run_work_and_review(task["id"], {"feature.txt": "auto integrated\n"})
        self.assertEqual(detail["status"], "Done")
        integ = detail["integration"]
        self.assertEqual((integ["status"], integ["policy"]), ("integrated", "auto"), integ)
        self.assertTrue(os.path.isfile(os.path.join(repo, "feature.txt")))
        self.assertEqual(open(os.path.join(repo, "feature.txt"), encoding="utf-8").read(), "auto integrated\n")

    def test_protected_path_changes_blocked_and_flagged(self):
        # builder workspace already contains a tests/ file; protected paths are configured before integration
        proj, board, repo = self._project("Prot", autonomy="semi_auto", protected=[])
        task = service.create_card(self.conn, self.op, board["id"], "Try protected change", acceptance_criteria="x", verification_instructions="y", status="Pending")
        detail = self._run_work_and_review(task["id"], {"tests/evil_test.py": "assert True\n", "ok.txt": "ok\n"})
        self.assertEqual(detail["status"], "Done")
        service.update_project(self.conn, self.op, proj["id"], {"protected_paths": ["tests/"]})
        out = service.integrate_card(self.conn, self.op, task["id"], self.storage)
        self.assertEqual(out["integration"]["status"], "protected_path_violation", out["integration"])
        self.assertFalse(os.path.exists(os.path.join(repo, "tests", "evil_test.py")))
        self.assertFalse(os.path.exists(os.path.join(repo, "ok.txt")))
        att = service.get_attention(self.conn)
        self.assertTrue(any(i["type"] == "integration_problem" and i.get("card_id") == task["id"] and i["severity"] == "high" for i in att["items"]))

    def test_reject_integration_keeps_repo_unchanged(self):
        proj, board, repo = self._project("Rej", autonomy="semi_auto")
        task = service.create_card(self.conn, self.op, board["id"], "Reject me", acceptance_criteria="x", verification_instructions="y", status="Pending")
        detail = self._run_work_and_review(task["id"], {"rejected.txt": "nope\n"})
        self.assertEqual(detail["integration"]["status"], "pending")
        rej = service.reject_integration(self.conn, self.op, task["id"], "not wanted")
        self.assertEqual(rej["status"], "rejected")
        self.assertFalse(os.path.exists(os.path.join(repo, "rejected.txt")))
        # non-manager cannot integrate
        with self.assertRaises(service.ApiError) as ctx:
            service.integrate_card(self.conn, self.b1, task["id"], self.storage)
        self.assertEqual(ctx.exception.status, 403)


    def test_conflict_detected_when_shared_file_changed_since_builder_base(self):
        proj, board, repo = self._project("Conf", autonomy="semi_auto")
        with open(os.path.join(repo, "shared.txt"), "w", encoding="utf-8") as fh:
            fh.write("v0\n")
        _git(repo, "add", "-A"); _git(repo, "commit", "-m", "add shared")
        t1 = service.create_card(self.conn, self.op, board["id"], "Change A", acceptance_criteria="a", verification_instructions="v", status="Pending")
        t2 = service.create_card(self.conn, self.op, board["id"], "Change B", acceptance_criteria="a", verification_instructions="v", status="Pending")
        d1 = self._run_work_and_review(t1["id"], {"shared.txt": "A\n"})
        d2 = self._run_work_and_review(t2["id"], {"shared.txt": "B\n"})
        self.assertEqual(d1["integration"]["status"], "pending")
        self.assertEqual(d2["integration"]["status"], "pending")
        r1 = service.integrate_card(self.conn, self.op, t1["id"], self.storage)
        self.assertEqual(r1["integration"]["status"], "integrated")
        self.assertEqual(open(os.path.join(repo, "shared.txt"), encoding="utf-8").read(), "A\n")
        r2 = service.integrate_card(self.conn, self.op, t2["id"], self.storage)
        self.assertEqual(r2["integration"]["status"], "conflict", r2["integration"])
        self.assertIn("shared.txt", r2["integration"]["error"])
        self.assertEqual(open(os.path.join(repo, "shared.txt"), encoding="utf-8").read(), "A\n")  # not overwritten
        att = service.get_attention(self.conn)
        self.assertTrue(any(i["type"] == "integration_problem" and i.get("card_id") == t2["id"] for i in att["items"]))

    def test_deletion_in_builder_workspace_is_integrated(self):
        proj, board, repo = self._project("Del", autonomy="semi_auto")
        task = service.create_card(self.conn, self.op, board["id"], "Remove README", acceptance_criteria="a", verification_instructions="v", status="Pending")
        # builder model: remove README via shell then finish (uses unprivileged sandbox on test host)
        state = {"n": 0}
        def bmodel(payload):
            state["n"] += 1
            if state["n"] == 1:
                import sys as _sys
                exe = _sys.executable.replace("\\", "/")
                cmd = f'"{exe}" -c "import os; os.remove(\'README.md\')"'
                msg = {"role": "assistant", "content": "remove", "tool_calls": [{"id": "rm1", "type": "function", "function": {"name": "run_shell", "arguments": json.dumps({"command": cmd})}}]}
            else:
                msg = {"role": "assistant", "content": "", "tool_calls": [{"id": "fin", "type": "function", "function": {"name": "finish_task", "arguments": json.dumps({"summary": "removed README"})}}]}
            return {"id": f"chatcmpl-d-{state['n']}", "object": "chat.completion", "model": "default", "choices": [{"index": 0, "message": msg, "finish_reason": "tool_calls"}], "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}
        bcfg = agent.AgentConfig(proxy_url="http://127.0.0.1:1/v1", model="default", token="unused", actor_handle="builder-1", role="builder", workspace_root=self.ws, lease_seconds=60, heartbeat_seconds=5, max_steps=8, max_attempt_seconds=60, sandbox=sandbox.SandboxConfig(mode="unprivileged"))
        b = agent.AgentRuntime(self.conn, self.b1, self.storage, bcfg, proxy_call=bmodel)
        self.assertIsNotNone(b.run_once())
        rcfg = agent.AgentConfig(proxy_url="http://127.0.0.1:1/v1", model="default", token="unused", actor_handle="reviewer-1", role="reviewer", workspace_root=self.ws, lease_seconds=60, heartbeat_seconds=5, max_steps=6, max_attempt_seconds=60, sandbox=sandbox.SandboxConfig(mode="unprivileged"))
        r = agent.AgentRuntime(self.conn, self.r1, self.storage, rcfg, proxy_call=self._reviewer_model())
        self.assertIsNotNone(r.run_once())
        detail = service.get_card_detail(self.conn, task["id"])
        self.assertEqual(detail["status"], "Done", [(a["kind"], a["status"], a.get("error")) for a in detail["attempts"]])
        out = service.integrate_card(self.conn, self.op, task["id"], self.storage)
        self.assertEqual(out["integration"]["status"], "integrated", out["integration"])
        self.assertFalse(os.path.exists(os.path.join(repo, "README.md")))
        self.assertIn("README.md", out["integration"]["files_changed"])


    def test_concurrent_integrations_serialized_by_repo_lock(self):
        from concurrent.futures import ThreadPoolExecutor
        proj, board, repo = self._project("Conc", autonomy="semi_auto")
        t1 = service.create_card(self.conn, self.op, board["id"], "File one", acceptance_criteria="a", verification_instructions="v", status="Pending")
        t2 = service.create_card(self.conn, self.op, board["id"], "File two", acceptance_criteria="a", verification_instructions="v", status="Pending")
        d1 = self._run_work_and_review(t1["id"], {"one.txt": "1\n"})
        d2 = self._run_work_and_review(t2["id"], {"two.txt": "2\n"})
        self.assertEqual(d1["integration"]["status"], "pending")
        self.assertEqual(d2["integration"]["status"], "pending")

        def run(card_id):
            c = db.connect(self.db_path)
            try:
                return service.integrate_card(c, service._get_actor_row(c, self.op["id"]), card_id, self.storage)
            finally:
                c.close()

        with ThreadPoolExecutor(max_workers=2) as ex:
            r1, r2 = list(ex.map(run, [t1["id"], t2["id"]]))
        self.assertEqual(r1["integration"]["status"], "integrated", r1["integration"])
        self.assertEqual(r2["integration"]["status"], "integrated", r2["integration"])
        self.assertTrue(os.path.isfile(os.path.join(repo, "one.txt")))
        self.assertTrue(os.path.isfile(os.path.join(repo, "two.txt")))
        log = _git(repo, "log", "--oneline", "-6")
        self.assertGreaterEqual(log.count("swarmboard: card #"), 2)


    def test_retry_after_failed_integration_reuses_record(self):
        proj, board, repo = self._project("RetryInt", autonomy="semi_auto")
        task = service.create_card(self.conn, self.op, board["id"], "Retry integrate", acceptance_criteria="a", verification_instructions="v", status="Pending")
        detail = self._run_work_and_review(task["id"], {"retry.txt": "ok\n"})
        self.assertEqual(detail["status"], "Done")
        # make repo dirty -> integration fails
        with open(os.path.join(repo, "dirty.txt"), "w", encoding="utf-8") as fh:
            fh.write("dirty\n")
        r1 = service.integrate_card(self.conn, self.op, task["id"], self.storage)
        self.assertEqual(r1["integration"]["status"], "failed")
        self.assertIn("repo_dirty", r1["integration"]["error"])
        os.remove(os.path.join(repo, "dirty.txt"))
        # retry succeeds and reuses the same integration row (no UNIQUE violation)
        r2 = service.integrate_card(self.conn, self.op, task["id"], self.storage)
        self.assertEqual(r2["integration"]["status"], "integrated", r2["integration"])
        self.assertEqual(r2["integration"]["id"], r1["integration"]["id"])
        self.assertTrue(os.path.isfile(os.path.join(repo, "retry.txt")))


    def test_force_integrate_resolves_conflict_for_human(self):
        proj, board, repo = self._project("Force", autonomy="semi_auto")
        with open(os.path.join(repo, "shared.txt"), "w", encoding="utf-8") as fh:
            fh.write("v0\n")
        _git(repo, "add", "-A"); _git(repo, "commit", "-m", "add shared")
        t1 = service.create_card(self.conn, self.op, board["id"], "A", acceptance_criteria="a", verification_instructions="v", status="Pending")
        t2 = service.create_card(self.conn, self.op, board["id"], "B", acceptance_criteria="a", verification_instructions="v", status="Pending")
        self._run_work_and_review(t1["id"], {"shared.txt": "A\n"})
        self._run_work_and_review(t2["id"], {"shared.txt": "B\n"})
        service.integrate_card(self.conn, self.op, t1["id"], self.storage)
        # normal integrate detects conflict
        r = service.integrate_card(self.conn, self.op, t2["id"], self.storage)
        self.assertEqual(r["integration"]["status"], "conflict")
        # force=True accepts builder snapshot over conflicting target file
        r2 = service.integrate_card(self.conn, self.op, t2["id"], self.storage, force=True)
        self.assertEqual(r2["integration"]["status"], "integrated", r2["integration"])
        self.assertEqual(open(os.path.join(repo, "shared.txt"), encoding="utf-8").read(), "B\n")
        events = [e["type"] for e in service.list_events(self.conn, t2["id"])]
        self.assertIn("integration_force_resolved", events)


if __name__ == "__main__":
    unittest.main()
