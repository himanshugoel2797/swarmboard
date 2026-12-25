"""Slice B tests: trusted project commands + evidence, diff/manifest capture and patch fallback,
persistent checkpoint/resume for Needs Improvement, and project default_model/default_tools wiring."""

from __future__ import annotations

import json
import os
import subprocess
import sys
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


def _chat(model_msg, n):
    return {
        "id": f"chatcmpl-{n}",
        "object": "chat.completion",
        "model": "default",
        "choices": [{"index": 0, "message": model_msg, "finish_reason": "tool_calls"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    }


_TC_SEQ = __import__("itertools").count(1)


def _tool_call(name, args):
    return {"role": "assistant", "content": "", "tool_calls": [{"id": f"c_{name}_{next(_TC_SEQ)}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}


class SliceBTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "sb.db")
        self.storage = os.path.join(self.tmp.name, "storage")
        self.ws = os.path.join(self.tmp.name, "ws")
        os.makedirs(self.storage)
        os.makedirs(self.ws)
        db.init_db(self.db_path)
        self.conn = db.connect(self.db_path)
        self.op = service._get_actor_row(self.conn, service.create_actor(self.conn, "operator", "human")["id"])
        self.b1 = service._get_actor_row(self.conn, service.create_actor(self.conn, "builder-1", "agent")["id"])
        self.r1 = service._get_actor_row(self.conn, service.create_actor(self.conn, "reviewer-1", "agent")["id"])
        self.r2 = service._get_actor_row(self.conn, service.create_actor(self.conn, "reviewer-2", "agent")["id"])

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _cfg(self, role):
        return agent.AgentConfig(
            proxy_url="http://127.0.0.1:1/v1",
            model="default",
            token="unused",
            actor_handle=role,
            role=role,
            workspace_root=self.ws,
            lease_seconds=60,
            heartbeat_seconds=5,
            max_steps=10,
            max_attempt_seconds=60,
            sandbox=sandbox.SandboxConfig(mode="unprivileged"),
        )

    def _project(self, name, **kwargs):
        repo = os.path.join(self.tmp.name, f"repo-{name}")
        _make_repo(repo)
        proj = service.create_project(self.conn, self.op, name, repo_path=repo, **kwargs)
        board = service.create_board(self.conn, self.op, proj["id"], "Main")
        return proj, board, repo

    def _task(self, board, title="Do work"):
        return service.create_card(
            self.conn, self.op, board["id"], title, description="write src/app.py", acceptance_criteria="src/app.py exists", verification_instructions="read src/app.py and run tests", status="Pending"
        )

    def _builder_model(self, files, payloads=None, extra_calls=None):
        state = {"n": 0}
        items = list(files.items())

        def call(payload):
            state["n"] += 1
            n = state["n"]
            if payloads is not None:
                payloads.append(payload)
            if extra_calls and n <= len(extra_calls):
                return _chat(extra_calls[n - 1], n)
            if n <= len(items):
                path, content = items[n - 1]
                return _chat(_tool_call("write_file", {"path": path, "content": content}), n)
            return _chat(_tool_call("finish_task", {"summary": "implemented"}), n)

        return call

    def _reviewer_model(self, decisions, payloads=None):
        """decisions: list of (decision, evidence) tried in order; falls back to needs_improvement."""
        state = {"n": 0}
        seq = list(decisions)

        def call(payload):
            state["n"] += 1
            n = state["n"]
            if payloads is not None:
                payloads.append(payload)
            if n <= len(seq):
                decision, evidence = seq[n - 1]
            else:
                decision, evidence = "needs_improvement", "review could not verify"
            return _chat(_tool_call("submit_review", {"decision": decision, "evidence": evidence, "summary": decision}), n)

        return call

    # -- 1) trusted setup/test/lint execution + verification gate -------------
    def test_trusted_checks_run_setup_before_tests_and_failed_lint_blocks_verified(self):
        py = sys.executable
        setup_cmd = f'"{py}" -c "open(\'.setup-marker\',\'w\').write(\'ok\')"'
        test_cmd = f'"{py}" -c "import os,sys; print(\'TEST_SAW_SETUP\', os.path.exists(\'.setup-marker\')); sys.exit(0 if os.path.exists(\'.setup-marker\') else 3)"'
        lint_cmd = f'"{py}" -c "import sys; print(\'LINT_FAIL\'); sys.exit(2)"'
        proj, board, _repo = self._project("Trusted", setup_command=setup_cmd, test_command=test_cmd, lint_command=lint_cmd)
        task = self._task(board)

        b = agent.AgentRuntime(self.conn, self.b1, self.storage, self._cfg("builder"), proxy_call=self._builder_model({"src/app.py": "print('hi')\n"}))
        self.assertIsNotNone(b.run_once())
        d = service.get_card_detail(self.conn, task["id"])
        self.assertEqual(d["status"], "Pending Review")
        work = [a for a in d["attempts"] if a["kind"] == "work"][0]
        self.assertTrue(any(a["filename"] == "trusted-setup_command.log" for a in d["artifacts"]), [(a["kind"], a["filename"]) for a in d["artifacts"]])

        payloads = []
        r = agent.AgentRuntime(self.conn, self.r1, self.storage, self._cfg("reviewer"), proxy_call=self._reviewer_model([("verified", "trusted tests and diff inspected")], payloads))
        self.assertIsNotNone(r.run_once())
        d = service.get_card_detail(self.conn, task["id"])
        self.assertEqual(d["status"], "Needs Improvement", [(a["kind"], a["status"], a.get("error")) for a in d["attempts"]])
        rev = [a for a in d["attempts"] if a["kind"] == "review"][0]
        self.assertEqual(rev["status"], "needs_improvement")
        # reviewer prompt contained setup + passing test + failing lint output
        first_prompt = "\n".join(str(m.get("content") or "") for m in payloads[0]["messages"])
        self.assertIn("Trusted test/lint command results", first_prompt)
        self.assertIn("TEST_SAW_SETUP True", first_prompt)
        self.assertIn("LINT_FAIL", first_prompt)
        # trusted check artifacts persisted + event recorded
        names = {a["filename"] for a in d["artifacts"]}
        self.assertIn("trusted-test_command.log", names)
        self.assertIn("trusted-lint_command.log", names)
        self.assertTrue(any(e["type"] == "trusted_checks" for e in d["events"]), [e["type"] for e in d["events"]])
        # evidence records the harness result
        self.assertIn("[harness trusted checks]", d["verifications"][-1]["evidence"])
        self.assertIn("lint_command=FAIL", d["verifications"][-1]["evidence"])
        self.assertIn("test_command=PASS", d["verifications"][-1]["evidence"])

    def test_passing_trusted_checks_allow_verified_with_evidence(self):
        py = sys.executable
        proj, board, _repo = self._project("TrustedPass", test_command=f'"{py}" -c "print(\'ALL_GOOD\')"')
        task = self._task(board, "Pass checks")
        agent.AgentRuntime(self.conn, self.b1, self.storage, self._cfg("builder"), proxy_call=self._builder_model({"src/app.py": "print('ok')\n"})).run_once()
        agent.AgentRuntime(self.conn, self.r1, self.storage, self._cfg("reviewer"), proxy_call=self._reviewer_model([("verified", "diff and tests inspected")])).run_once()
        d = service.get_card_detail(self.conn, task["id"])
        self.assertEqual(d["status"], "Done", [(a["kind"], a["status"], a.get("error")) for a in d["attempts"]])
        ev = d["verifications"][-1]["evidence"]
        self.assertIn("diff and tests inspected", ev)
        self.assertIn("test_command=PASS", ev)

    # -- 2) manifest + patch fallback materialization -------------------------
    def test_changed_files_manifest_and_reviewer_patch_fallback(self):
        proj, board, _repo = self._project("PatchFallback")
        task = self._task(board, "Patch fallback")
        b = agent.AgentRuntime(self.conn, self.b1, self.storage, self._cfg("builder"), proxy_call=self._builder_model({"src/app.py": "print('from-patch')\n", "README.md": "# Demo\nupdated\n"}))
        self.assertIsNotNone(b.run_once())
        d = service.get_card_detail(self.conn, task["id"])
        self.assertEqual(d["status"], "Pending Review", [(a["kind"], a["status"], a.get("error"), a.get("summary")) for a in d["attempts"]])
        by_name = {a["filename"]: a for a in d["artifacts"]}
        self.assertIn("workspace.diff", by_name)
        self.assertIn("changed-files.json", by_name)
        self.assertIn("workspace-files.tar.gz", by_name)
        _meta, manifest_path = service.artifact_file(self.conn, int(by_name["changed-files.json"]["id"]), self.storage)
        manifest = json.loads(open(manifest_path, encoding="utf-8").read())
        paths = {f["path"]: f for f in manifest["files"]}
        self.assertIn("src/app.py", paths)
        self.assertIn("README.md", paths)
        self.assertEqual(paths["src/app.py"]["status"], "A")
        self.assertEqual(paths["README.md"]["status"], "M")
        self.assertGreaterEqual(manifest["count"], 2)
        self.assertTrue(manifest.get("base_commit"))

        # simulate an oversized/missing tar snapshot: remove it, leaving only workspace.diff
        tar = by_name["workspace-files.tar.gz"]
        _m, tar_path = service.artifact_file(self.conn, int(tar["id"]), self.storage)
        self.conn.execute("DELETE FROM artifacts WHERE id=?", (int(tar["id"]),))
        self.conn.commit()
        try:
            os.remove(tar_path)
        except OSError:
            pass

        payloads = []
        r = agent.AgentRuntime(self.conn, self.r1, self.storage, self._cfg("reviewer"), proxy_call=self._reviewer_model([("verified", "applied diff and inspected src/app.py")], payloads))
        self.assertIsNotNone(r.run_once())
        d = service.get_card_detail(self.conn, task["id"])
        self.assertEqual(d["status"], "Done", [(a["kind"], a["status"], a.get("error")) for a in d["attempts"]])
        rev = [a for a in d["attempts"] if a["kind"] == "review"][0]
        rev_ws = os.path.join(self.ws, f"card-{task['id']}-attempt-{rev['id']}")
        self.assertIn("from-patch", open(os.path.join(rev_ws, "src", "app.py"), encoding="utf-8").read())
        self.assertIn("updated", open(os.path.join(rev_ws, "README.md"), encoding="utf-8").read())

    # -- 3) persistent checkpoint / resume ------------------------------------
    def test_checkpoint_saved_and_loaded_on_improvement(self):
        proj, board, _repo = self._project("Resume")
        task = self._task(board, "Resume me")
        agent.AgentRuntime(self.conn, self.b1, self.storage, self._cfg("builder"), proxy_call=self._builder_model({"src/app.py": "print('v1')\n"})).run_once()
        ckpt = service.get_context_checkpoint(self.conn, task["id"], int(self.b1["id"]))
        self.assertIsNotNone(ckpt)
        self.assertIn("implemented", ckpt["summary"])
        self.assertIsNotNone(ckpt.get("transcript_artifact_id"))

        # add a distinctive checkpoint summary/entries as if prior compaction happened
        service.save_context_checkpoint(
            self.conn,
            self.b1,
            task["id"],
            summary="DISTINCT_CKPT_SUMMARY: wrote src/app.py v1; reviewer asked for v2",
            entries=[
                {"type": "message", "role": "user", "content": "prior user prompt"},
                {"type": "message", "role": "assistant", "content": "PRIOR_ASSISTANT_NOTE v1"},
            ],
            session_id="sess-prior-123",
        )
        agent.AgentRuntime(self.conn, self.r1, self.storage, self._cfg("reviewer"), proxy_call=self._reviewer_model([("needs_improvement", "change v1 to v2")])).run_once()
        d = service.get_card_detail(self.conn, task["id"])
        self.assertEqual(d["status"], "Needs Improvement")

        payloads = []
        imp_model = self._builder_model({"src/app.py": "print('v2')\n"}, payloads=payloads)
        res = agent.AgentRuntime(self.conn, self.b1, self.storage, self._cfg("builder"), proxy_call=imp_model).run_once()
        self.assertIsNotNone(res)
        d = service.get_card_detail(self.conn, task["id"])
        self.assertEqual(d["status"], "Pending Review", [(a["kind"], a["status"], a.get("error")) for a in d["attempts"]])
        imp = [a for a in d["attempts"] if a["kind"] == "improvement"][0]
        self.assertTrue(any(e["type"] == "checkpoint_loaded" for e in d["events"]), [e["type"] for e in d["events"]])
        self.assertTrue(payloads)
        joined = "\n".join(str(m.get("content") or "") for m in payloads[0]["messages"])
        self.assertIn("DISTINCT_CKPT_SUMMARY", joined)
        self.assertIn("PRIOR_ASSISTANT_NOTE", joined)
        # improvement's own summary overwrote checkpoint (with last result) and carries transcript artifact
        ckpt2 = service.get_context_checkpoint(self.conn, task["id"], int(self.b1["id"]))
        self.assertIn("implemented", ckpt2["summary"])
        self.assertIsNotNone(ckpt2.get("transcript_artifact_id"))

    # -- 4) project default_model / default_tools ------------------------------
    def test_project_default_model_and_tool_allowlist_wired(self):
        proj, board, _repo = self._project("Defaults", default_model="project-model-x", default_tools=["read_file", "write_file"])
        task = self._task(board, "Defaults")
        payloads = []
        b = agent.AgentRuntime(self.conn, self.b1, self.storage, self._cfg("builder"), proxy_call=self._builder_model({"src/app.py": "print('defaults')\n"}, payloads=payloads))
        self.assertIsNotNone(b.run_once())
        self.assertTrue(payloads)
        self.assertEqual(payloads[0]["model"], "project-model-x")
        tool_names = {t["function"]["name"] for t in payloads[0]["tools"]}
        self.assertEqual(tool_names, {"read_file", "write_file", "finish_task"})
        d = service.get_card_detail(self.conn, task["id"])
        self.assertEqual(d["status"], "Pending Review")

        # reviewer inherits the allowlist but always keeps submit_review/finish_task
        rp = []
        r = agent.AgentRuntime(self.conn, self.r1, self.storage, self._cfg("reviewer"), proxy_call=self._reviewer_model([("verified", "checked file")], rp))
        self.assertIsNotNone(r.run_once())
        self.assertEqual(rp[0]["model"], "project-model-x")
        r_tools = {t["function"]["name"] for t in rp[0]["tools"]}
        self.assertEqual(r_tools, {"read_file", "write_file", "finish_task", "submit_review"})
        d = service.get_card_detail(self.conn, task["id"])
        self.assertEqual(d["status"], "Done")

    def test_plan_card_trusted_check_regression_failing_test_command_does_not_block_plan_verification(self):
        """Regression: plan cards review planning output (no code), so a failing project test_command
        must still be recorded as trusted-check evidence but must NOT block submit_review(verified)."""
        py = sys.executable
        proj, board, _repo = self._project("PlanTrusted", test_command=f'"{py}" -c "import sys; print(\'PLAN_TEST_FAIL\'); sys.exit(2)"')
        planner = service._get_actor_row(self.conn, service.create_actor(self.conn, "planner-1", "agent", "Planner 1", role="planner")["id"])
        plan = service.create_plan_request(self.conn, self.op, proj["id"])
        plan_card_id = int(plan["plan_card"]["id"])
        pcfg = agent.AgentConfig(
            proxy_url="http://127.0.0.1:1/v1", model="default", token="unused", actor_handle="planner-1", role="planner",
            workspace_root=self.ws, lease_seconds=60, heartbeat_seconds=5, max_steps=6, max_attempt_seconds=60,
            sandbox=sandbox.SandboxConfig(mode="unprivileged"),
        )
        # planner finishes the plan (no tasks needed for this trusted-check regression)
        res = agent.AgentRuntime(self.conn, planner, self.storage, pcfg, proxy_call=self._builder_model({})).run_once()
        self.assertIsNotNone(res)
        d = service.get_card_detail(self.conn, plan_card_id)
        self.assertEqual(d["status"], "Pending Review", [(a["kind"], a["status"], a.get("error")) for a in d["attempts"]])

        payloads = []
        res2 = agent.AgentRuntime(self.conn, self.r1, self.storage, self._cfg("reviewer"), proxy_call=self._reviewer_model([("verified", "plan structure inspected; planning card needs no code tests")], payloads)).run_once()
        self.assertIsNotNone(res2)
        d = service.get_card_detail(self.conn, plan_card_id)
        self.assertEqual(d["status"], "Done", [(a["kind"], a["status"], a.get("error")) for a in d["attempts"]])
        rev = [a for a in d["attempts"] if a["kind"] == "review"][0]
        self.assertEqual(rev["status"], "verified")
        # trusted check still ran and was recorded, including the failure in evidence
        names = {a["filename"] for a in d["artifacts"]}
        self.assertIn("trusted-test_command.log", names)
        self.assertTrue(any(e["type"] == "trusted_checks" for e in d["events"]), [e["type"] for e in d["events"]])
        ev = d["verifications"][-1]["evidence"]
        self.assertIn("plan structure inspected", ev)
        self.assertIn("[harness trusted checks]", ev)
        self.assertIn("test_command=FAIL", ev)
        # reviewer prompt contained the trusted failure output
        first_prompt = "\n".join(str(m.get("content") or "") for m in payloads[0]["messages"])
        self.assertIn("PLAN_TEST_FAIL", first_prompt)

    def test_disallowed_tool_rejected_by_registry(self):
        from swarmboard import tools as tools_mod

        ws = os.path.join(self.tmp.name, "ws-tools")
        os.makedirs(ws)
        reg = tools_mod.ToolRegistry(self.conn, self.b1, ws, role="builder", allowed_tools=["read_file"])
        names = {t["function"]["name"] for t in reg.schemas()}
        self.assertEqual(names, {"read_file", "finish_task"})
        ok, out = reg.execute("run_shell", {"command": "echo hi"})
        self.assertFalse(ok)
        self.assertIn("tool_not_enabled", out)


if __name__ == "__main__":
    unittest.main()
