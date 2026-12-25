"""Tests for v9 human controls / failure handling / observability: lease reaper, pause/resume, quarantine,
attention inbox, override state clearing, proxy usage ledger, secret redaction, sandbox auto-refusal, trusted checks."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest import mock

from swarmboard import agent, db, sandbox, service, transcript


class ControlsBase(unittest.TestCase):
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
        self.b2 = service._get_actor_row(self.conn, service.create_actor(self.conn, "builder-2", "agent")["id"])
        self.r1 = service._get_actor_row(self.conn, service.create_actor(self.conn, "reviewer-1", "agent")["id"])
        self.project = service.create_project(self.conn, self.op, "P", repo_path="", test_command="")
        self.board = service.create_board(self.conn, self.op, self.project["id"], "Main")

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _task(self, title="Task"):
        return service.create_card(self.conn, self.op, self.board["id"], title, acceptance_criteria="ac", verification_instructions="vi", status="Pending")


class LeaseAndControlsTest(ControlsBase):
    def test_expired_work_lease_reclaimed_and_reaper(self):
        t = self._task()
        c1 = service.claim_card(self.conn, self.b1, t["id"], lease_seconds=10)
        self.conn.execute("UPDATE cards SET lease_expires_at=? WHERE id=?", (db.now() - 5, t["id"]))
        # another builder can claim the expired In Progress card; old attempt marked failed lease_expired
        c2 = service.claim_card(self.conn, self.b2, t["id"], lease_seconds=10)
        self.assertEqual(c2["card"]["status"], "In Progress")
        old = self.conn.execute("SELECT * FROM attempts WHERE id=?", (c1["attempt"]["id"],)).fetchone()
        self.assertEqual((old["status"], old["error"]), ("failed", "lease_expired"))
        # reaper releases expired work lease and expired review lease
        self.conn.execute("UPDATE cards SET lease_expires_at=? WHERE id=?", (db.now() - 5, t["id"]))
        res = service.reap_expired_claims(self.conn)
        self.assertEqual(res["released_work"], 1)
        self.assertEqual(service._get_card_row(self.conn, t["id"])["status"], "Pending")
        # review lease expiry reaped
        c3 = service.claim_card(self.conn, self.b1, t["id"], lease_seconds=60)
        service.finish_attempt(self.conn, self.b1, c3["attempt"]["id"], "succeeded", summary="ok")
        rv = service.claim_review(self.conn, self.r1, t["id"], lease_seconds=10)
        self.conn.execute("UPDATE cards SET review_lease_expires_at=? WHERE id=?", (db.now() - 5, t["id"]))
        res2 = service.reap_expired_claims(self.conn)
        self.assertEqual(res2["released_review"], 1)
        card = service._get_card_row(self.conn, t["id"])
        self.assertIsNone(card["review_owner_id"])
        self.assertEqual(card["status"], "Pending Review")

    def test_project_pause_resume_blocks_claims_and_ready_list(self):
        t = self._task()
        paused = service.set_project_paused(self.conn, self.op, self.project["id"], True)
        self.assertEqual(paused["paused"], 1)
        with self.assertRaises(service.ApiError) as ctx:
            service.claim_card(self.conn, self.b1, t["id"])
        self.assertEqual(ctx.exception.code, "project_paused")
        self.assertEqual(service.list_cards(self.conn, status="Pending", ready_only=True), [])
        att = service.get_attention(self.conn)
        self.assertTrue(any(i["type"] == "project_paused" for i in att["items"]))
        service.set_project_paused(self.conn, self.op, self.project["id"], False)
        c = service.claim_card(self.conn, self.b1, t["id"])
        self.assertEqual(c["card"]["status"], "In Progress")

    def test_quarantine_after_repeated_failures_and_attention(self):
        t = self._task()
        for i in range(service.MAX_WORK_ATTEMPTS):
            c = service.claim_card(self.conn, self.b1, t["id"])
            service.finish_attempt(self.conn, self.b1, c["attempt"]["id"], "failed", summary=f"fail {i}", error="boom")
            if i < service.MAX_WORK_ATTEMPTS - 1:
                # simulate retry backoff elapsing between attempts
                self.conn.execute("UPDATE cards SET next_attempt_at=? WHERE id=?", (db.now() - 1, t["id"]))
                self.conn.commit()
        row = service._get_card_row(self.conn, t["id"])
        self.assertEqual(row["status"], "Blocked")
        events = service.list_events(self.conn, t["id"])
        self.assertTrue(any(e["type"] == "quarantined" for e in events))
        att = service.get_attention(self.conn)
        blocked = [i for i in att["items"] if i["type"] == "blocked_card" and i.get("card_id") == t["id"]]
        self.assertTrue(blocked)
        self.assertIn("quarantined", blocked[0]["detail"])
        # human unblock -> Pending, can be worked again
        un = service.unblock_card(self.conn, self.op, t["id"], "retry after human review")
        self.assertEqual(un["status"], "Pending")

    def test_override_clears_stale_verification_fields(self):
        t = self._task()
        ov = service.override_status(self.conn, self.op, t["id"], "Done", "manual check")
        self.assertEqual(ov["verification_result"], "override")
        self.assertEqual(len(service.get_card_detail(self.conn, t["id"])["verifications"]), 1)
        back = service.override_status(self.conn, self.op, t["id"], "Pending", "reopen")
        self.assertEqual(back["status"], "Pending")
        self.assertIsNone(back["verification_result"])
        self.assertIsNone(back["verified_by"])
        self.assertIsNone(back["verified_at"])
        self.assertIsNone(back["verification_note"])
        # history preserved in append-only verifications
        self.assertEqual(len(service.get_card_detail(self.conn, t["id"])["verifications"]), 1)

    def test_proxy_usage_ledger_and_stats(self):
        service.record_proxy_usage(self.conn, {"class": "human", "model": "default", "status": 200, "prompt_tokens": 10, "completion_tokens": 5, "cost_usd": 0.001, "ttft_ms": 50, "duration_ms": 100, "streamed": False})
        service.record_proxy_usage(self.conn, {"class": "swarm", "model": "default", "status": 429, "prompt_tokens": 0, "completion_tokens": 0, "error": "swarm_paused"})
        usage = service.list_proxy_usage(self.conn)
        self.assertEqual(usage["totals"]["requests"], 2)
        self.assertEqual(usage["totals"]["prompt_tokens"], 10)
        self.assertEqual(usage["by_class"]["human"]["requests"], 1)
        self.assertEqual(usage["by_class"]["swarm"]["requests"], 1)
        self.assertEqual(usage["items"][0]["class"], "swarm")
        stats = service.get_stats(self.conn)
        self.assertEqual(stats["proxy_usage"]["requests"], 2)
        self.assertEqual(stats["proxy_usage"]["completion_tokens"], 5)

    def test_attention_includes_plan_request_and_needs_improvement(self):
        t = self._task()
        c = service.claim_card(self.conn, self.b1, t["id"])
        service.finish_attempt(self.conn, self.b1, c["attempt"]["id"], "succeeded", summary="ok")
        rv = service.claim_review(self.conn, self.r1, t["id"])
        service.finish_attempt(self.conn, self.r1, rv["attempt"]["id"], "needs_improvement", evidence="fix it", summary="fix it")
        service.create_plan_request(self.conn, self.op, self.project["id"])
        att = service.get_attention(self.conn)
        types = [i["type"] for i in att["items"]]
        self.assertIn("needs_improvement", types)
        self.assertIn("plan_requested", types)


class SandboxRefusalTest(unittest.TestCase):
    def test_auto_mode_refuses_shell_when_bwrap_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("swarmboard.sandbox.detect_mode", return_value=("unprivileged", None)):
                r = sandbox.run_shell("echo hi", tmp, config=sandbox.SandboxConfig(mode="auto"))
                self.assertFalse(r["ok"])
                self.assertEqual(r["mode"], "unavailable")
                self.assertIn("sandbox_unavailable", r["error"])
                # explicit weak fallback allowed when operator opts in
                r2 = sandbox.run_shell("echo hi", tmp, config=sandbox.SandboxConfig(mode="auto", allow_weak_fallback=True))
                self.assertEqual(r2["mode"], "unprivileged")
                self.assertTrue(r2["ok"], r2)
                self.assertIn("hi", r2["stdout"])


class AgentRedactionAndTrustedChecksTest(ControlsBase):
    def test_agent_redacts_secrets_in_transcript_and_tool_output(self):
        secret = "sb_supersecret_token_123456"
        t = self._task("Echo secret")
        state = {"n": 0}

        def fake(payload):
            state["n"] += 1
            n = state["n"]
            if n == 1:
                msg = {"role": "assistant", "content": "echo", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "run_shell", "arguments": json.dumps({"command": "echo " + secret})}}]}
            else:
                msg = {"role": "assistant", "content": "", "tool_calls": [{"id": "c2", "type": "function", "function": {"name": "finish_task", "arguments": json.dumps({"summary": "echoed " + secret})}}]}
            return {"id": f"chatcmpl-{n}", "object": "chat.completion", "model": "default", "choices": [{"index": 0, "message": msg, "finish_reason": "tool_calls"}], "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}}

        cfg = agent.AgentConfig(proxy_url="http://127.0.0.1:1/v1", model="default", token=secret, actor_handle="builder-1", role="builder", workspace_root=self.ws, lease_seconds=60, heartbeat_seconds=5, max_steps=6, max_attempt_seconds=60, sandbox=sandbox.SandboxConfig(mode="unprivileged"))
        rt = agent.AgentRuntime(self.conn, self.b1, self.storage, cfg, proxy_call=fake)
        rt.run_once()
        d = service.get_card_detail(self.conn, t["id"])
        self.assertEqual(d["status"], "Pending Review", [(a["kind"], a["status"], a.get("error")) for a in d["attempts"]])
        work = [a for a in d["attempts"] if a["kind"] == "work"][0]
        tr = service.get_attempt_transcript(self.conn, work["id"], self.storage)
        raw = json.dumps(tr)
        self.assertNotIn(secret, raw)
        self.assertIn("[REDACTED]", raw)
        self.assertTrue(tr["meta"].get("redacted"))
        # summary field also redacted
        self.assertNotIn(secret, work.get("summary") or "")

    def test_reviewer_gets_trusted_test_command_output(self):
        service.update_project(self.conn, self.op, self.project["id"], {"test_command": "echo TRUSTED_OK_123"})
        t = self._task("Review me")
        c = service.claim_card(self.conn, self.b1, t["id"])
        service.finish_attempt(self.conn, self.b1, c["attempt"]["id"], "succeeded", summary="built")
        seen_prompts = []
        state = {"n": 0}

        def fake(payload):
            state["n"] += 1
            if state["n"] == 1:
                seen_prompts.append("\n".join(str(m.get("content") or "") for m in payload.get("messages", [])))
                msg = {"role": "assistant", "content": "", "tool_calls": [{"id": "r1", "type": "function", "function": {"name": "submit_review", "arguments": json.dumps({"decision": "verified", "evidence": "trusted checks ran", "summary": "ok"})}}]}
            else:
                msg = {"role": "assistant", "content": "done"}
            return {"id": f"chatcmpl-r-{state['n']}", "object": "chat.completion", "model": "default", "choices": [{"index": 0, "message": msg, "finish_reason": "tool_calls"}], "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}}

        cfg = agent.AgentConfig(proxy_url="http://127.0.0.1:1/v1", model="default", token="unused", actor_handle="reviewer-1", role="reviewer", workspace_root=self.ws, lease_seconds=60, heartbeat_seconds=5, max_steps=6, max_attempt_seconds=60, sandbox=sandbox.SandboxConfig(mode="unprivileged"))
        rt = agent.AgentRuntime(self.conn, self.r1, self.storage, cfg, proxy_call=fake)
        rt.run_once()
        d = service.get_card_detail(self.conn, t["id"])
        self.assertEqual(d["status"], "Done", [(a["kind"], a["status"], a.get("error")) for a in d["attempts"]])
        self.assertTrue(seen_prompts, "model was not called")
        self.assertIn("Trusted test/lint command results", seen_prompts[0])
        self.assertIn("TRUSTED_OK_123", seen_prompts[0])


if __name__ == "__main__":
    unittest.main()
