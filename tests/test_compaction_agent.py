"""Agent-loop compaction test: canonical compaction entry emitted, raw transcript stays valid/immutable,
compacted summary is fed back into subsequent model context."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

from swarmboard import agent, compaction, db, sandbox, service, transcripts


class AgentLoopCompactionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "sb.db")
        self.storage = os.path.join(self.tmp.name, "storage")
        self.ws = os.path.join(self.tmp.name, "ws")
        os.makedirs(self.storage)
        os.makedirs(self.ws)
        db.init_db(self.db_path)
        self.conn = db.connect(self.db_path)
        human = service.create_actor(self.conn, "operator", "human", "Operator")
        builder = service.create_actor(self.conn, "builder-1", "agent", "Builder 1")
        self.human_row = self.conn.execute("SELECT * FROM actors WHERE id=?", (human["id"],)).fetchone()
        self.builder_row = self.conn.execute("SELECT * FROM actors WHERE id=?", (builder["id"],)).fetchone()
        project = service.create_project(self.conn, self.human_row, "Compact Demo", slug="compact-demo")
        board = service.create_board(self.conn, self.human_row, project["id"], "Main", slug="main")
        self.card = service.create_card(
            self.conn,
            self.human_row,
            board["id"],
            "Write artifact with compaction",
            description="Create artifacts/out.txt containing hello and finish. " + ("Detailed context sentence. " * 40),
            acceptance_criteria="artifacts/out.txt exists with hello; compaction recorded in transcript",
            verification_instructions="Check artifact and transcript compaction entry",
            status="Pending",
        )
        self.payloads: list[dict] = []

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _fake_model(self, payload):
        self.payloads.append(payload)
        n = len(self.payloads)
        if n == 1:
            msg = {"role": "assistant", "content": "Writing artifact.", "tool_calls": [{"id": "call_write", "type": "function", "function": {"name": "write_file", "arguments": json.dumps({"path": "artifacts/out.txt", "content": "hello\n"})}}]}
        elif n in (2, 3, 4):
            msg = {"role": "assistant", "content": f"Reading back artifact (turn {n}).", "tool_calls": [{"id": f"call_read_{n}", "type": "function", "function": {"name": "read_file", "arguments": json.dumps({"path": "artifacts/out.txt"})}}]}
        else:
            msg = {"role": "assistant", "content": "", "tool_calls": [{"id": "call_finish", "type": "function", "function": {"name": "finish_task", "arguments": json.dumps({"summary": "wrote artifacts/out.txt and finished with compaction"})}}]}
        return {"id": f"chatcmpl-compact-{n}", "object": "chat.completion", "model": "default", "choices": [{"index": 0, "message": msg, "finish_reason": "tool_calls"}], "usage": {"prompt_tokens": 50, "completion_tokens": 10, "total_tokens": 60}}

    def test_compaction_uses_model_summary_when_enabled(self):
        calls = {"n": 0}
        summary_requests = {"n": 0}

        def fake(payload):
            if not payload.get("tools"):
                summary_requests["n"] += 1
                return {"id": "chatcmpl-sum", "object": "chat.completion", "model": "default", "choices": [{"index": 0, "message": {"role": "assistant", "content": "MODEL SUMMARY: earlier turns condensed by model"}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 20, "completion_tokens": 8, "total_tokens": 28}}
            calls["n"] += 1
            n = calls["n"]
            if n == 1:
                msg = {"role": "assistant", "content": "Writing artifact.", "tool_calls": [{"id": "call_write", "type": "function", "function": {"name": "write_file", "arguments": json.dumps({"path": "artifacts/out.txt", "content": "hello\n"})}}]}
            elif n in (2, 3, 4):
                msg = {"role": "assistant", "content": f"Reading back artifact (turn {n}).", "tool_calls": [{"id": f"call_read_{n}", "type": "function", "function": {"name": "read_file", "arguments": json.dumps({"path": "artifacts/out.txt"})}}]}
            else:
                msg = {"role": "assistant", "content": "", "tool_calls": [{"id": "call_finish", "type": "function", "function": {"name": "finish_task", "arguments": json.dumps({"summary": "wrote artifact with model compaction"})}}]}
            return {"id": f"chatcmpl-m-{n}", "object": "chat.completion", "model": "default", "choices": [{"index": 0, "message": msg, "finish_reason": "tool_calls"}], "usage": {"prompt_tokens": 50, "completion_tokens": 10, "total_tokens": 60}}

        cfg = agent.AgentConfig(
            proxy_url="http://127.0.0.1:1/v1", model="default", token="unused", actor_handle="builder-1", role="builder", workspace_root=self.ws,
            lease_seconds=60, heartbeat_seconds=5, max_steps=10, max_attempt_seconds=60, context_length=2000, max_output_tokens=100,
            compaction=compaction.CompactionConfig(threshold_ratio=0.05, keep_recent_turns=1, summarize_with_model=True),
        )
        runtime = agent.AgentRuntime(self.conn, self.builder_row, self.storage, cfg, proxy_call=fake)
        self.assertIsNotNone(runtime.run_once())
        detail = service.get_card_detail(self.conn, self.card["id"])
        self.assertEqual(detail["status"], "Pending Review", [(a["kind"], a["status"], a.get("error")) for a in detail["attempts"]])
        work = [a for a in detail["attempts"] if a["kind"] == "work"][0]
        tr = service.get_attempt_transcript(self.conn, work["id"], self.storage)
        comp_entries = [e for e in tr["entries"] if e.get("type") == "compaction"]
        self.assertGreaterEqual(len(comp_entries), 1)
        self.assertTrue(any("MODEL SUMMARY" in (e.get("summary") or "") for e in comp_entries), [e.get("summary") for e in comp_entries])
        self.assertGreaterEqual(summary_requests["n"], 1)
        self.assertTrue(any(e.get("fallback") is False for e in comp_entries), comp_entries)

    def test_agent_loop_emits_canonical_compaction_entry_and_context_summary(self):
        cfg = agent.AgentConfig(
            proxy_url="http://127.0.0.1:1/v1",
            model="default",
            token="unused",
            actor_handle="builder-1",
            role="builder",
            workspace_root=self.ws,
            lease_seconds=60,
            heartbeat_seconds=5,
            max_steps=10,
            max_attempt_seconds=60,
            context_length=2000,
            max_output_tokens=100,
            compaction=compaction.CompactionConfig(threshold_ratio=0.05, keep_recent_turns=1),
        )
        runtime = agent.AgentRuntime(self.conn, self.builder_row, self.storage, cfg, proxy_call=self._fake_model)
        res = runtime.run_once()
        self.assertIsNotNone(res)
        detail = service.get_card_detail(self.conn, self.card["id"])
        self.assertEqual(detail["status"], "Pending Review")
        work = [a for a in detail["attempts"] if a["kind"] == "work"][0]
        self.assertIsNotNone(work["transcript_artifact_id"])
        # read raw transcript artifact file from storage
        art = self.conn.execute("SELECT * FROM artifacts WHERE id=?", (work["transcript_artifact_id"],)).fetchone()
        full = os.path.join(self.storage, art["storage_path"])
        raw = open(full, "rb").read()
        # canonical compaction entry present in raw transcript
        entries = [json.loads(l) for l in raw.decode("utf-8").splitlines() if l.strip()]
        comp_entries = [e for e in entries if e.get("type") == "compaction"]
        self.assertGreaterEqual(len(comp_entries), 1, [e.get("type") for e in entries])
        c0 = comp_entries[0]
        self.assertTrue(isinstance(c0.get("summary"), str) and c0["summary"].strip())
        self.assertIsInstance(c0.get("tokens_before"), int)
        self.assertIsInstance(c0.get("tokens_after"), int)
        self.assertFalse(any(e.get("type") == "event" and e.get("name") == "compaction" for e in entries), "compaction must not be recorded as generic event")
        # single production validator accepts the raw transcript
        info = transcripts.validate_transcript(raw, card_id=self.card["id"], attempt_id=work["id"])
        self.assertGreaterEqual(info["counts"]["compactions"], 1)
        # viewer API returns compaction entry and full transcript remains valid
        got = service.get_attempt_transcript(self.conn, work["id"], self.storage)
        self.assertTrue(any(e.get("type") == "compaction" for e in got["entries"]))
        self.assertEqual(open(full, "rb").read(), raw, "raw transcript must stay immutable")
        # subsequent model calls received the compacted context summary
        later = self.payloads[-1]
        joined = "\n".join(str(m.get("content") or "") for m in later.get("messages", []))
        self.assertIn("[Compacted context summary]", joined)
        # artifact from tool written and uploaded
        self.assertIn("out.txt", [a["filename"] for a in detail["artifacts"]])


class AgentLargeToolOutputTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "sb.db")
        self.storage = os.path.join(self.tmp.name, "storage")
        self.ws = os.path.join(self.tmp.name, "ws")
        os.makedirs(self.storage); os.makedirs(self.ws)
        db.init_db(self.db_path)
        self.conn = db.connect(self.db_path)
        human = service.create_actor(self.conn, "operator", "human", "Operator")
        builder = service.create_actor(self.conn, "builder-1", "agent", "Builder 1")
        self.human_row = self.conn.execute("SELECT * FROM actors WHERE id=?", (human["id"],)).fetchone()
        self.builder_row = self.conn.execute("SELECT * FROM actors WHERE id=?", (builder["id"],)).fetchone()
        project = service.create_project(self.conn, self.human_row, "Big Output", slug="big-output")
        board = service.create_board(self.conn, self.human_row, project["id"], "Main", slug="main")
        self.card = service.create_card(self.conn, self.human_row, board["id"], "Read big file", description="read big.txt then finish", acceptance_criteria="transcript valid", verification_instructions="check transcript", status="Pending")
        self.calls = 0

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _fake_model(self, payload):
        self.calls += 1
        n = self.calls
        if n == 1:
            exe = sys.executable.replace("\\", "/")
            cmd = f'"{exe}" -c "open(\'big.txt\',\'w\').write(\'x\'*90000)"'
            msg = {"role": "assistant", "content": "create big file", "tool_calls": [{"id": "call_shell", "type": "function", "function": {"name": "run_shell", "arguments": json.dumps({"command": cmd})}}]}
        elif n == 2:
            msg = {"role": "assistant", "content": "read big file", "tool_calls": [{"id": "call_read", "type": "function", "function": {"name": "read_file", "arguments": json.dumps({"path": "big.txt"})}}]}
        else:
            msg = {"role": "assistant", "content": "", "tool_calls": [{"id": "call_finish", "type": "function", "function": {"name": "finish_task", "arguments": json.dumps({"summary": "read big file and finished"})}}]}
        return {"id": f"chatcmpl-big-{n}", "object": "chat.completion", "model": "default", "choices": [{"index": 0, "message": msg, "finish_reason": "tool_calls"}], "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}

    def test_large_tool_output_truncated_and_uploaded_as_artifact(self):
        cfg = agent.AgentConfig(proxy_url="http://127.0.0.1:1/v1", model="default", token="unused", actor_handle="builder-1", role="builder", workspace_root=self.ws, lease_seconds=60, heartbeat_seconds=5, max_steps=8, max_attempt_seconds=60, sandbox=sandbox.SandboxConfig(mode="unprivileged"))
        runtime = agent.AgentRuntime(self.conn, self.builder_row, self.storage, cfg, proxy_call=self._fake_model)
        res = runtime.run_once()
        self.assertIsNotNone(res)
        detail = service.get_card_detail(self.conn, self.card["id"])
        self.assertEqual(detail["status"], "Pending Review", [(a["kind"], a["status"], a.get("error")) for a in detail["attempts"]])
        work = [a for a in detail["attempts"] if a["kind"] == "work"][0]
        self.assertEqual(work["status"], "succeeded")
        self.assertIsNotNone(work["transcript_artifact_id"])
        # transcript artifact exists and validates with the production validator
        tr = service.get_attempt_transcript(self.conn, work["id"], self.storage)
        big_results = [e for e in tr["entries"] if e.get("type") == "tool_result" and e.get("truncated")]
        self.assertGreaterEqual(len(big_results), 1, [e.get("type") for e in tr["entries"]])
        br = big_results[0]
        self.assertTrue(br.get("output_artifact"), br.keys())
        self.assertLessEqual(len((br.get("output") or "").encode()), 65536)
        arts = [a for a in detail["artifacts"]]
        self.assertTrue(any(a["kind"] == "tool_output" and a["filename"] == br["output_artifact"] for a in arts), [(a["kind"], a["filename"]) for a in arts])


if __name__ == "__main__":
    unittest.main()
