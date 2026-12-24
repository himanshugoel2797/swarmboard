"""Agent workspace capture/resume tests: builder workspace artifacts uploaded, reviewer workspace materialized,
Needs Improvement resumes the same builder workspace, fresh reviewer sees updated files."""

from __future__ import annotations

import json
import os
import tempfile
import unittest

from swarmboard import agent, db, service


class AgentWorkspaceTest(unittest.TestCase):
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
        rev1 = service.create_actor(self.conn, "reviewer-1", "agent", "Reviewer 1")
        rev2 = service.create_actor(self.conn, "reviewer-2", "agent", "Reviewer 2")
        self.human_row = self.conn.execute("SELECT * FROM actors WHERE id=?", (human["id"],)).fetchone()
        self.builder_row = self.conn.execute("SELECT * FROM actors WHERE id=?", (builder["id"],)).fetchone()
        self.rev1_row = self.conn.execute("SELECT * FROM actors WHERE id=?", (rev1["id"],)).fetchone()
        self.rev2_row = self.conn.execute("SELECT * FROM actors WHERE id=?", (rev2["id"],)).fetchone()
        project = service.create_project(self.conn, self.human_row, "WS Project", slug="ws-project")
        board = service.create_board(self.conn, self.human_row, project["id"], "Main", slug="main")
        self.card = service.create_card(self.conn, self.human_row, board["id"], "Write app", description="write src/app.py", acceptance_criteria="src/app.py exists with v2 after improvement", verification_instructions="read src/app.py in workspace", status="Pending")

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _cfg(self, role):
        return agent.AgentConfig(proxy_url="http://127.0.0.1:1/v1", model="default", token="unused", actor_handle=role, role=role, workspace_root=self.ws, lease_seconds=60, heartbeat_seconds=5, max_steps=8, max_attempt_seconds=60)

    def _builder_model(self, version, observed):
        state = {"n": 0}
        def call(payload):
            state["n"] += 1
            n = state["n"]
            if n == 1 and version == "v2":
                msg = {"role": "assistant", "content": "read", "tool_calls": [{"id": "c_read", "type": "function", "function": {"name": "read_file", "arguments": json.dumps({"path": "src/app.py"})}}]}
            elif n == 1:
                msg = {"role": "assistant", "content": "write", "tool_calls": [{"id": "c_write", "type": "function", "function": {"name": "write_file", "arguments": json.dumps({"path": "src/app.py", "content": f"print('{version}')\n"})}}]}
            elif n == 2 and version == "v2":
                msg = {"role": "assistant", "content": "edit", "tool_calls": [{"id": "c_edit", "type": "function", "function": {"name": "edit_file", "arguments": json.dumps({"path": "src/app.py", "old": "v1", "new": "v2"})}}]}
            else:
                msg = {"role": "assistant", "content": "", "tool_calls": [{"id": "c_finish", "type": "function", "function": {"name": "finish_task", "arguments": json.dumps({"summary": f"wrote {version}"})}}]}
            return {"id": f"chatcmpl-b-{n}", "object": "chat.completion", "model": "default", "choices": [{"index": 0, "message": msg, "finish_reason": "tool_calls"}], "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}
        return call

    def _reviewer_model(self, decision, evidence, observed):
        state = {"n": 0}
        def call(payload):
            state["n"] += 1
            n = state["n"]
            if n == 1:
                msg = {"role": "assistant", "content": "inspect", "tool_calls": [{"id": "c_read", "type": "function", "function": {"name": "read_file", "arguments": json.dumps({"path": "src/app.py"})}}]}
            else:
                msg = {"role": "assistant", "content": "", "tool_calls": [{"id": "c_review", "type": "function", "function": {"name": "submit_review", "arguments": json.dumps({"decision": decision, "evidence": evidence, "summary": decision})}}]}
            return {"id": f"chatcmpl-r-{n}", "object": "chat.completion", "model": "default", "choices": [{"index": 0, "message": msg, "finish_reason": "tool_calls"}], "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}
        return call

    def _tool_outputs(self, payload):
        return [m.get("content") for m in payload.get("messages", []) if isinstance(m, dict) and m.get("role") == "tool"]

    def test_workspace_artifacts_materialization_and_improvement_resume(self):
        # 1) builder writes src/app.py in its workspace
        b1 = agent.AgentRuntime(self.conn, self.builder_row, self.storage, self._cfg("builder"), proxy_call=self._builder_model("v1", {}))
        b1.run_once()
        d = service.get_card_detail(self.conn, self.card["id"])
        self.assertEqual(d["status"], "Pending Review")
        work = [a for a in d["attempts"] if a["kind"] == "work"][0]
        self.assertTrue(work.get("workspace_ref"))
        self.assertTrue(any(a["kind"] == "workspace" and a["filename"] == "workspace-files.tar.gz" for a in d["artifacts"]), [(a["kind"], a["filename"]) for a in d["artifacts"]])

        # 2) reviewer workspace gets builder files materialized; requests improvement
        seen = {}
        r1 = agent.AgentRuntime(self.conn, self.rev1_row, self.storage, self._cfg("reviewer"), proxy_call=self._reviewer_model("needs_improvement", "please change v1 to v2", seen))
        r1.run_once()
        d = service.get_card_detail(self.conn, self.card["id"])
        self.assertEqual(d["status"], "Needs Improvement")
        # reviewer read v1 from its workspace
        rev_ws = os.path.join(self.ws, "card-%d-attempt-%d" % (self.card["id"], [a for a in d["attempts"] if a["kind"] == "review"][0]["id"]))
        self.assertTrue(os.path.isfile(os.path.join(rev_ws, "src", "app.py")))
        self.assertIn("v1", open(os.path.join(rev_ws, "src", "app.py"), encoding="utf-8").read())

        # 3) improvement resumes original builder workspace (same ref, file v1 present) and edits to v2
        b2 = agent.AgentRuntime(self.conn, self.builder_row, self.storage, self._cfg("builder"), proxy_call=self._builder_model("v2", {}))
        b2.run_once()
        d = service.get_card_detail(self.conn, self.card["id"])
        self.assertEqual(d["status"], "Pending Review", [(a["kind"], a["status"], a.get("error")) for a in d["attempts"]])
        imp = [a for a in d["attempts"] if a["kind"] == "improvement"][0]
        self.assertEqual(imp["workspace_ref"], work["workspace_ref"])
        self.assertEqual(imp["parent_attempt_id"], work["id"])
        self.assertIn("v2", open(os.path.join(imp["workspace_ref"], "src", "app.py"), encoding="utf-8").read())

        # 4) fresh reviewer materializes updated v2 workspace and verifies
        r2 = agent.AgentRuntime(self.conn, self.rev2_row, self.storage, self._cfg("reviewer"), proxy_call=self._reviewer_model("verified", "read src/app.py v2 in materialized workspace", {}))
        r2.run_once()
        d = service.get_card_detail(self.conn, self.card["id"])
        self.assertEqual(d["status"], "Done")
        rev2 = [a for a in d["attempts"] if a["kind"] == "review"][1]
        rev2_ws = os.path.join(self.ws, "card-%d-attempt-%d" % (self.card["id"], rev2["id"]))
        self.assertIn("v2", open(os.path.join(rev2_ws, "src", "app.py"), encoding="utf-8").read())


if __name__ == "__main__":
    unittest.main()
