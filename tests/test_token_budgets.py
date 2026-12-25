"""Separate billed-token vs generated (completion) token budgets + accounting clarity."""

from __future__ import annotations

import json
import os
import tempfile
import unittest

from swarmboard import agent, config, db, sandbox, service


class TokenBudgetTest(unittest.TestCase):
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
        self.project = service.create_project(self.conn, self.human_row, "Tok", slug="tok", retry_backoff_seconds=0, retry_backoff_max_seconds=0)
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
    def _resp(calls, prompt_tokens=10, completion_tokens=5):
        return {"id": "chatcmpl-tok", "object": "chat.completion", "model": "default", "choices": [{"index": 0, "message": {"role": "assistant", "content": "", "tool_calls": calls}, "finish_reason": "tool_calls"}], "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens, "total_tokens": prompt_tokens + completion_tokens}}

    def _call(self, cid, name, args):
        return {"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}

    def test_billed_budget_counts_prompt_plus_completion_summed_over_steps(self):
        task = self._task("Billed cap")
        n = {"n": 0}

        def fake(payload):
            n["n"] += 1
            return self._resp([self._call(f"w{n['n']}", "write_file", {"path": f"f{n['n']}.txt", "content": "x"})], prompt_tokens=60, completion_tokens=10)

        # max_tokens=100 is billed (prompt+completion): step1=70 ok, step2=140 > 100 -> fail
        rt = agent.AgentRuntime(self.conn, self.builder_row, self.storage, self._cfg(max_steps=6, max_tokens=100, max_completion_tokens=0), proxy_call=fake)
        res = rt.run_once()
        self.assertEqual(res["status"], "failed")
        self.assertIn("attempt billed token budget exceeded", res["error"])
        self.assertIn("prompt 120", res["error"])
        self.assertIn("completion 20", res["error"])
        self.assertEqual(n["n"], 2)

    def test_completion_budget_only_counts_generated_tokens_not_prompt(self):
        task = self._task("Completion cap")
        n = {"n": 0}

        def fake(payload):
            n["n"] += 1
            if n["n"] >= 3:
                return self._resp([self._call("f1", "finish_task", {"summary": "done"})], prompt_tokens=1000, completion_tokens=1)
            return self._resp([self._call(f"w{n['n']}", "write_file", {"path": f"f{n['n']}.txt", "content": "x"})], prompt_tokens=1000, completion_tokens=10)

        # completion cap 15: step1=10 ok, step2=20 > 15 -> fail, despite 2000 prompt tokens (< max_tokens)
        rt = agent.AgentRuntime(self.conn, self.builder_row, self.storage, self._cfg(max_steps=6, max_tokens=1_000_000, max_completion_tokens=15), proxy_call=fake)
        res = rt.run_once()
        self.assertEqual(res["status"], "failed")
        self.assertIn("attempt completion token budget exceeded", res["error"])
        self.assertIn("20 > 15", res["error"])
        self.assertIn("prompt/prefill tokens are not counted", res["error"])
        self.assertEqual(n["n"], 2)

    def test_prompt_heavy_attempt_succeeds_under_completion_budget(self):
        task = self._task("Prompt heavy")
        n = {"n": 0}

        def fake(payload):
            n["n"] += 1
            if n["n"] == 1:
                return self._resp([self._call("w1", "write_file", {"path": "a.txt", "content": "A\n"})], prompt_tokens=50_000, completion_tokens=5)
            return self._resp([self._call("f1", "finish_task", {"summary": "done"})], prompt_tokens=60_000, completion_tokens=5)

        rt = agent.AgentRuntime(self.conn, self.builder_row, self.storage, self._cfg(max_steps=6, max_tokens=8_000_000, max_completion_tokens=100), proxy_call=fake)
        res = rt.run_once()
        self.assertEqual(res["status"], "succeeded")
        self.assertEqual(res["tokens"]["completion"], 10)
        self.assertEqual(res["tokens"]["prompt"], 110_000)

    def test_default_config_includes_separate_completion_budget(self):
        agents_cfg = config.DEFAULTS["agents"]
        self.assertEqual(agents_cfg["max_tokens"], 8_000_000)
        self.assertEqual(agents_cfg["max_completion_tokens"], 500_000)
        self.assertEqual(agent.AgentConfig().max_completion_tokens, 500_000)


if __name__ == "__main__":
    unittest.main()
