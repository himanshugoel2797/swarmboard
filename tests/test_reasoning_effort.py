"""Configurable per-stage reasoning effort (planner/builder/reviewer/compaction)."""

from __future__ import annotations

import json
import os
import tempfile
import unittest

from swarmboard import agent, config, db, dispatcher, sandbox, service


class ReasoningEffortResolutionTest(unittest.TestCase):
    def test_defaults_per_stage(self):
        defaults = config.DEFAULTS["agents"]
        self.assertEqual(defaults["reasoning_effort"], {"planner": "high", "builder": "high", "reviewer": "medium", "compaction": "low"})
        self.assertEqual(dispatcher.resolve_reasoning_efforts("planner", {}, defaults), ("high", "low"))
        self.assertEqual(dispatcher.resolve_reasoning_efforts("builder", {}, defaults), ("high", "low"))
        self.assertEqual(dispatcher.resolve_reasoning_efforts("reviewer", {}, defaults), ("medium", "low"))

    def test_agents_dict_override_and_string_override(self):
        cfg = {"reasoning_effort": {"planner": "xhigh", "builder": "medium", "reviewer": "high", "compaction": "medium"}}
        self.assertEqual(dispatcher.resolve_reasoning_efforts("planner", {}, cfg), ("xhigh", "medium"))
        self.assertEqual(dispatcher.resolve_reasoning_efforts("builder", {}, cfg), ("medium", "medium"))
        self.assertEqual(dispatcher.resolve_reasoning_efforts("reviewer", {}, cfg), ("high", "medium"))
        # single string applies to all stages including compaction
        self.assertEqual(dispatcher.resolve_reasoning_efforts("builder", {}, {"reasoning_effort": "low"}), ("low", "low"))

    def test_worker_overrides(self):
        cfg = {"reasoning_effort": {"planner": "high", "builder": "high", "reviewer": "medium", "compaction": "low"}}
        self.assertEqual(dispatcher.resolve_reasoning_efforts("builder", {"handle": "b1", "reasoning_effort": "max"}, cfg), ("max", "low"))
        self.assertEqual(
            dispatcher.resolve_reasoning_efforts("builder", {"handle": "b1", "reasoning_effort": "low", "compaction_reasoning_effort": "medium"}, cfg),
            ("low", "medium"),
        )
        self.assertEqual(
            dispatcher.resolve_reasoning_efforts("reviewer", {"handle": "r1", "reasoning_effort": {"reviewer": "xhigh", "compaction": "high"}}, cfg),
            ("xhigh", "high"),
        )
        # 'default' means omit the parameter (provider default)
        self.assertEqual(dispatcher.resolve_reasoning_efforts("builder", {"handle": "b1", "reasoning_effort": "default"}, cfg), ("default", "low"))

    def test_invalid_effort_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            dispatcher.resolve_reasoning_efforts("builder", {"handle": "b1", "reasoning_effort": "ultra"}, {})
        self.assertIn("invalid reasoning_effort", str(ctx.exception))
        self.assertIn("low, medium, high, xhigh, max", str(ctx.exception))


class AgentPayloadEffortTest(unittest.TestCase):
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
        self.project = service.create_project(self.conn, self.human_row, "Eff", slug="eff", retry_backoff_seconds=0, retry_backoff_max_seconds=0)
        self.board = service.create_board(self.conn, self.human_row, self.project["id"], "Main", slug="main")

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _cfg(self, **kw):
        base = dict(proxy_url="http://127.0.0.1:1/v1", model="default", token="unused", actor_handle="builder-1", role="builder", workspace_root=self.ws, lease_seconds=60, heartbeat_seconds=5, max_steps=6, max_attempt_seconds=60, sandbox=sandbox.SandboxConfig(mode="unprivileged"))
        base.update(kw)
        return agent.AgentConfig(**base)

    @staticmethod
    def _resp(calls):
        return {"id": "chatcmpl-e", "object": "chat.completion", "model": "default", "choices": [{"index": 0, "message": {"role": "assistant", "content": "", "tool_calls": calls}, "finish_reason": "tool_calls"}], "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}

    @staticmethod
    def _call(cid, name, args):
        return {"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}

    def test_agent_model_payload_carries_configured_reasoning_effort(self):
        task = service.create_card(self.conn, self.human_row, self.board["id"], "T", acceptance_criteria="a", verification_instructions="v", status="Pending")
        payloads = []
        n = {"n": 0}

        def fake(payload):
            payloads.append(json.loads(json.dumps(payload)))
            n["n"] += 1
            if n["n"] == 1:
                return self._resp([self._call("w1", "write_file", {"path": "a.txt", "content": "A\n"})])
            return self._resp([self._call("f1", "finish_task", {"summary": "done"})])

        rt = agent.AgentRuntime(self.conn, self.builder_row, self.storage, self._cfg(reasoning_effort="high", compaction_reasoning_effort="low"), proxy_call=fake)
        res = rt.run_once()
        self.assertEqual(res["status"], "succeeded", res.get("error"))
        self.assertEqual(len(payloads), 2)
        self.assertTrue(all(p.get("reasoning_effort") == "high" for p in payloads), payloads)

    def test_default_effort_omits_parameter(self):
        task = service.create_card(self.conn, self.human_row, self.board["id"], "T2", acceptance_criteria="a", verification_instructions="v", status="Pending")
        payloads = []
        n = {"n": 0}

        def fake(payload):
            payloads.append(json.loads(json.dumps(payload)))
            n["n"] += 1
            if n["n"] == 1:
                return self._resp([self._call("f1", "finish_task", {"summary": "done"})])
            return self._resp([self._call("f2", "finish_task", {"summary": "done"})])

        rt = agent.AgentRuntime(self.conn, self.builder_row, self.storage, self._cfg(reasoning_effort="default", compaction_reasoning_effort="default"), proxy_call=fake)
        res = rt.run_once()
        self.assertEqual(res["status"], "succeeded", res.get("error"))
        self.assertTrue(payloads)
        self.assertNotIn("reasoning_effort", payloads[0])

    def test_compaction_summary_uses_compaction_effort(self):
        obj = object.__new__(agent.AgentRuntime)
        obj.cfg = agent.AgentConfig(model="default", reasoning_effort="high", compaction_reasoning_effort="low")
        captured = {}

        def fake_post(payload):
            captured["payload"] = payload
            return 200, {"choices": [{"message": {"content": "concise summary"}}]}, {}, None

        obj._post_model = fake_post
        out = obj._summarize_dropped([{"type": "message", "role": "user", "content": "hello"}])
        self.assertEqual(out, "concise summary")
        self.assertEqual(captured["payload"].get("reasoning_effort"), "low")
        self.assertEqual(captured["payload"].get("max_tokens"), 600)


if __name__ == "__main__":
    unittest.main()
