"""Parallel tool-call execution + failed-work workspace continuation + unblock quarantine reset tests."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest

from swarmboard import agent, db, sandbox, service


class ParallelAndResumeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "t.db")
        self.storage = os.path.join(self.tmp.name, "storage")
        self.ws = os.path.join(self.tmp.name, "ws")
        os.makedirs(self.storage); os.makedirs(self.ws)
        db.init_db(self.db_path)
        self.conn = db.connect(self.db_path)
        human = service.create_actor(self.conn, "operator", "human")
        builder = service.create_actor(self.conn, "builder-1", "agent")
        self.human_row = service._get_actor_row(self.conn, human["id"])
        self.builder_row = service._get_actor_row(self.conn, builder["id"])
        self.project = service.create_project(self.conn, self.human_row, "Par", slug="par", retry_backoff_seconds=0, retry_backoff_max_seconds=0)
        self.board = service.create_board(self.conn, self.human_row, self.project["id"], "Main", slug="main")

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _task(self, title="T"):
        return service.create_card(self.conn, self.human_row, self.board["id"], title, acceptance_criteria="a", verification_instructions="v", status="Pending")

    def _cfg(self, **kw):
        base = dict(proxy_url="http://127.0.0.1:1/v1", model="default", token="unused", actor_handle="builder-1", role="builder", workspace_root=self.ws, lease_seconds=60, heartbeat_seconds=5, max_steps=8, max_attempt_seconds=60, sandbox=sandbox.SandboxConfig(mode="unprivileged"))
        base.update(kw)
        return agent.AgentConfig(**base)

    @staticmethod
    def _resp(calls):
        return {"id": "chatcmpl-p", "object": "chat.completion", "model": "default", "choices": [{"index": 0, "message": {"role": "assistant", "content": "", "tool_calls": calls}, "finish_reason": "tool_calls"}], "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}}

    def _call(self, cid, name, args):
        return {"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}

    def test_multiple_tool_calls_in_one_turn_execute_in_parallel_and_keep_order(self):
        task = self._task("Parallel writes")
        state = {"n": 0}

        def fake(payload):
            state["n"] += 1
            if state["n"] == 1:
                # two independent shell commands (sleep) + two file writes in one assistant turn
                exe = sys.executable.replace("\\", "/")
                sleep_cmd = f'"{exe}" -c "import time; time.sleep(0.6)"'
                return self._resp([
                    self._call("c1", "write_file", {"path": "a.txt", "content": "A\n"}),
                    self._call("c2", "write_file", {"path": "b.txt", "content": "B\n"}),
                    self._call("c3", "run_shell", {"command": sleep_cmd}),
                    self._call("c4", "run_shell", {"command": sleep_cmd}),
                ])
            return self._resp([self._call("c5", "finish_task", {"summary": "parallel done"})])

        rt = agent.AgentRuntime(self.conn, self.builder_row, self.storage, self._cfg(parallel_tools=True), proxy_call=fake)
        t0 = time.monotonic()
        res = rt.run_once()
        elapsed = time.monotonic() - t0
        self.assertIsNotNone(res)
        d = service.get_card_detail(self.conn, task["id"])
        self.assertEqual(d["status"], "Pending Review", [(a["kind"], a["status"], a.get("error")) for a in d["attempts"]])
        work = [a for a in d["attempts"] if a["kind"] == "work"][0]
        ws = work["workspace_ref"]
        self.assertEqual(open(os.path.join(ws, "a.txt"), encoding="utf-8").read(), "A\n")
        self.assertEqual(open(os.path.join(ws, "b.txt"), encoding="utf-8").read(), "B\n")
        # both sleeps ran concurrently: two 0.6s sleeps in ~0.6-0.9s, not 1.2s+
        self.assertLess(elapsed, 1.15, f"tool calls appear sequential ({elapsed:.2f}s)")
        tr = service.get_attempt_transcript(self.conn, work["id"], self.storage)
        calls = [e["id"] for e in tr["entries"] if e["type"] == "tool_call"]
        results = [e["tool_call_id"] for e in tr["entries"] if e["type"] == "tool_result"]
        self.assertEqual(calls, ["c1", "c2", "c3", "c4", "c5"])
        self.assertEqual(results, ["c1", "c2", "c3", "c4", "c5"])
        self.assertTrue(all(e["ok"] for e in tr["entries"] if e["type"] == "tool_result"))

    def test_failed_work_retry_continues_from_prior_workspace(self):
        task = self._task("Resume after failure")
        # attempt 1: write file then hit max_steps (1 step) -> failed
        state1 = {"n": 0}

        def fake1(payload):
            state1["n"] += 1
            return self._resp([self._call("w1", "write_file", {"path": "progress.txt", "content": "partial\n"})])

        rt1 = agent.AgentRuntime(self.conn, self.builder_row, self.storage, self._cfg(max_steps=1), proxy_call=fake1)
        res1 = rt1.run_once()
        self.assertEqual(res1["status"], "failed")
        d1 = service.get_card_detail(self.conn, task["id"])
        self.assertEqual(d1["status"], "Pending")
        a1 = d1["attempts"][-1]
        self.assertTrue(a1["workspace_ref"])
        self.assertTrue(os.path.isfile(os.path.join(a1["workspace_ref"], "progress.txt")))

        # attempt 2 (same builder identity): workspace is reused with prior file visible
        observed = {}

        def fake2(payload):
            msgs = payload.get("messages") or []
            tool_msgs = [m for m in msgs if isinstance(m, dict) and m.get("role") == "tool"]
            if not tool_msgs:
                return self._resp([self._call("r1", "read_file", {"path": "progress.txt"})])
            observed["read"] = tool_msgs[-1].get("content")
            return self._resp([self._call("f1", "finish_task", {"summary": "continued from prior workspace"})])

        rt2 = agent.AgentRuntime(self.conn, self.builder_row, self.storage, self._cfg(max_steps=6), proxy_call=fake2)
        res2 = rt2.run_once()
        self.assertIsNotNone(res2)
        d2 = service.get_card_detail(self.conn, task["id"])
        self.assertEqual(d2["status"], "Pending Review", [(a["kind"], a["status"], a.get("error")) for a in d2["attempts"]])
        a2 = [a for a in d2["attempts"] if a["status"] == "succeeded"][-1]
        self.assertEqual(a2["workspace_ref"], a1["workspace_ref"])
        self.assertIn("partial", observed.get("read", ""))

    def test_board_tool_works_inside_parallel_tool_execution(self):
        # Regression: board_* tools run in ThreadPoolExecutor threads under a lock; the shared SQLite
        # connection must allow cross-thread use (previously raised ProgrammingError and broke planner tools).
        task = self._task("Parallel board tool")
        state = {"n": 0}

        def fake(payload):
            state["n"] += 1
            if state["n"] == 1:
                return self._resp([
                    self._call("b1", "board_list_cards", {"board_id": self.board["id"]}),
                    self._call("w1", "write_file", {"path": "x.txt", "content": "X\n"}),
                    self._call("b2", "board_get_card", {"card_id": task["id"]}),
                ])
            return self._resp([self._call("f1", "finish_task", {"summary": "board tools ok"})])

        rt = agent.AgentRuntime(self.conn, self.builder_row, self.storage, self._cfg(parallel_tools=True, max_steps=6), proxy_call=fake)
        res = rt.run_once()
        self.assertEqual(res["status"], "succeeded", res.get("error"))
        d = service.get_card_detail(self.conn, task["id"])
        self.assertEqual(d["status"], "Pending Review")
        work = [a for a in d["attempts"] if a["kind"] == "work"][0]
        tr = service.get_attempt_transcript(self.conn, work["id"], self.storage)
        results = {e["tool_call_id"]: e for e in tr["entries"] if e["type"] == "tool_result"}
        self.assertTrue(results["b1"]["ok"], results["b1"].get("error"))
        self.assertTrue(results["b2"]["ok"], results["b2"].get("error"))
        self.assertIn("Parallel board tool", results["b1"].get("output", ""))
        self.assertTrue(results["w1"]["ok"])

    def test_unblock_resets_quarantine_failure_counter(self):
        service.update_project(self.conn, self.human_row, self.project["id"], {"max_work_attempts": 2})
        t = self._task("Quarantine reset")
        for _ in range(2):
            c = service.claim_card(self.conn, self.builder_row, t["id"])
            service.finish_attempt(self.conn, self.builder_row, c["attempt"]["id"], "failed", summary="f", error="boom")
        self.assertEqual(service._get_card_row(self.conn, t["id"])["status"], "Blocked")
        # human unblock -> Pending, counter reset
        service.unblock_card(self.conn, self.human_row, t["id"], "retry after fix")
        c = service.claim_card(self.conn, self.builder_row, t["id"])
        service.finish_attempt(self.conn, self.builder_row, c["attempt"]["id"], "failed", summary="f", error="boom")
        self.assertEqual(service._get_card_row(self.conn, t["id"])["status"], "Pending")
        # second failure since unblock -> quarantined again
        c = service.claim_card(self.conn, self.builder_row, t["id"])
        service.finish_attempt(self.conn, self.builder_row, c["attempt"]["id"], "failed", summary="f", error="boom")
        self.assertEqual(service._get_card_row(self.conn, t["id"])["status"], "Blocked")


if __name__ == "__main__":
    unittest.main()
