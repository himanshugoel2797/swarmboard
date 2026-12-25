"""Agent model-call transient error retry tests."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest import mock

from swarmboard import agent, db, sandbox, service


class AgentRetryTest(unittest.TestCase):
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
        project = service.create_project(self.conn, self.human_row, "Retry", slug="retry")
        board = service.create_board(self.conn, self.human_row, project["id"], "Main", slug="main")
        self.card = service.create_card(self.conn, self.human_row, board["id"], "Retry task", acceptance_criteria="a", verification_instructions="v", status="Pending")

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_transient_5xx_retried_then_succeeds(self):
        calls = {"n": 0}

        def fake_proxy(payload):
            calls["n"] += 1
            msg = {"role": "assistant", "content": "", "tool_calls": [{"id": "fin", "type": "function", "function": {"name": "finish_task", "arguments": json.dumps({"summary": "done after retry"})}}]}
            return {"id": "chatcmpl-r", "object": "chat.completion", "model": "default", "choices": [{"index": 0, "message": msg, "finish_reason": "tool_calls"}], "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}}

        cfg = agent.AgentConfig(proxy_url="http://127.0.0.1:1/v1", model="default", token="unused", actor_handle="builder-1", role="builder", workspace_root=self.ws, lease_seconds=60, heartbeat_seconds=5, max_steps=6, max_attempt_seconds=60, sandbox=sandbox.SandboxConfig(mode="unprivileged"))
        rt = agent.AgentRuntime(self.conn, self.builder_row, self.storage, cfg, proxy_call=fake_proxy)
        orig_post = rt._post_model
        state = {"calls": 0}

        def flaky_post(payload):
            state["calls"] += 1
            if state["calls"] <= 2:
                return 503, {"error": {"code": "upstream_error", "message": "temporary"}}, {}, None
            return orig_post(payload)

        rt._post_model = flaky_post  # type: ignore[method-assign]
        with mock.patch("swarmboard.agent.time.sleep", lambda *_: None):
            res = rt.run_once()
        self.assertIsNotNone(res)
        d = service.get_card_detail(self.conn, self.card["id"])
        self.assertEqual(d["status"], "Pending Review", [(a["kind"], a["status"], a.get("error")) for a in d["attempts"]])
        self.assertGreaterEqual(state["calls"], 3)
        self.assertEqual(calls["n"], 1)
        events = [e["type"] for e in d["events"]]
        self.assertGreaterEqual(events.count("model_retry"), 2)

    def test_permanent_5xx_fails_attempt_after_bounded_retries(self):
        cfg = agent.AgentConfig(proxy_url="http://127.0.0.1:1/v1", model="default", token="unused", actor_handle="builder-1", role="builder", workspace_root=self.ws, lease_seconds=60, heartbeat_seconds=5, max_steps=6, max_attempt_seconds=60, sandbox=sandbox.SandboxConfig(mode="unprivileged"))
        rt = agent.AgentRuntime(self.conn, self.builder_row, self.storage, cfg, proxy_call=lambda p: {})
        state = {"calls": 0}

        def always_500(payload):
            state["calls"] += 1
            return 500, {"error": {"code": "upstream_error", "message": "down"}}, {}, None

        rt._post_model = always_500  # type: ignore[method-assign]
        with mock.patch("swarmboard.agent.time.sleep", lambda *_: None):
            res = rt.run_once()
        self.assertEqual(res["status"], "failed")
        self.assertEqual(state["calls"], 6)  # initial + 5 retries
        d = service.get_card_detail(self.conn, self.card["id"])
        self.assertEqual(d["status"], "Pending")
        self.assertIn("model call failed", d["attempts"][-1]["error"])


if __name__ == "__main__":
    unittest.main()
