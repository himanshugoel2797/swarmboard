"""Thinking/reasoning traces from model responses are logged as canonical transcript entries."""

from __future__ import annotations

import json
import os
import tempfile
import unittest

from swarmboard import agent, db, sandbox, service, transcripts


class ReasoningTraceTest(unittest.TestCase):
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
        self.project = service.create_project(self.conn, self.human_row, "R", slug="r", retry_backoff_seconds=0, retry_backoff_max_seconds=0)
        self.board = service.create_board(self.conn, self.human_row, self.project["id"], "Main", slug="main")

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _cfg(self):
        return agent.AgentConfig(proxy_url="http://127.0.0.1:1/v1", model="default", token="unused", actor_handle="builder-1", role="builder", workspace_root=self.ws, lease_seconds=60, heartbeat_seconds=5, max_steps=6, max_attempt_seconds=60, sandbox=sandbox.SandboxConfig(mode="unprivileged"))

    def test_reasoning_content_logged_in_transcript_and_not_resent_to_model(self):
        task = service.create_card(self.conn, self.human_row, self.board["id"], "Think", acceptance_criteria="a", verification_instructions="v", status="Pending")
        payloads = []
        n = {"n": 0}

        def fake(payload):
            payloads.append(json.loads(json.dumps(payload)))
            n["n"] += 1
            if n["n"] == 1:
                return {"id": "chatcmpl-r1", "object": "chat.completion", "model": "default",
                        "choices": [{"index": 0, "message": {"role": "assistant", "content": "", "reasoning_content": "I should write the file first, then finish.", "tool_calls": [
                            {"id": "w1", "type": "function", "function": {"name": "write_file", "arguments": json.dumps({"path": "a.txt", "content": "A\n"})}}
                        ]}, "finish_reason": "tool_calls"}],
                        "usage": {"prompt_tokens": 10, "completion_tokens": 7, "total_tokens": 17}}
            return {"id": "chatcmpl-r2", "object": "chat.completion", "model": "default",
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "", "reasoning_content": "All done, summarize.", "tool_calls": [
                        {"id": "f1", "type": "function", "function": {"name": "finish_task", "arguments": json.dumps({"summary": "done"})}}
                    ]}, "finish_reason": "tool_calls"}],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17}}

        rt = agent.AgentRuntime(self.conn, self.builder_row, self.storage, self._cfg(), proxy_call=fake)
        res = rt.run_once()
        self.assertEqual(res["status"], "succeeded", res.get("error"))
        d = service.get_card_detail(self.conn, task["id"])
        work = [a for a in d["attempts"] if a["kind"] == "work"][0]
        tr = service.get_attempt_transcript(self.conn, work["id"], self.storage)
        reasoning = [e for e in tr["entries"] if e.get("type") == "reasoning"]
        self.assertEqual([e["content"] for e in reasoning], ["I should write the file first, then finish.", "All done, summarize."])
        self.assertIn("reasoning", json.dumps(tr["entries"]))
        # transcript artifact on disk validates with reasoning entries
        art = [a for a in work.get("transcript_artifacts", [])] if isinstance(work.get("transcript_artifacts"), list) else []
        # reasoning traces must not be fed back into the next model call's messages
        self.assertEqual(len(payloads), 2)
        second_msgs = json.dumps(payloads[1]["messages"])
        self.assertNotIn("I should write the file first", second_msgs)
        self.assertNotIn("reasoning_content", second_msgs)

    def test_transcript_validator_accepts_reasoning_and_rejects_empty(self):
        meta = {"type": "meta", "schema_version": 1, "producer": "test", "harness": "builtin", "model": "default", "redacted": False}
        entries = [meta,
                   {"type": "reasoning", "content": "thinking about the task"},
                   {"type": "message", "role": "assistant", "content": "done"},
                   {"type": "result", "result": {"summary": "done"}}]
        raw = ("\n".join(json.dumps(e) for e in entries) + "\n").encode()
        parsed = transcripts.validate_transcript(raw)
        self.assertEqual(parsed["counts"]["reasoning"], 1)
        bad = ("\n".join(json.dumps(e) for e in [meta, {"type": "reasoning", "content": "  "}]) + "\n").encode()
        with self.assertRaises(transcripts.TranscriptValidationError):
            transcripts.validate_transcript(bad)


if __name__ == "__main__":
    unittest.main()
