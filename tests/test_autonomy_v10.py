"""Tests for v10 autonomy policy, budgets, provenance edges/origin, and policy audit."""

from __future__ import annotations

import os
import tempfile
import unittest

from swarmboard import db, sandbox, service, tools


class AutonomyPolicyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "t.db")
        self.storage = os.path.join(self.tmp.name, "storage")
        os.makedirs(self.storage)
        db.init_db(self.db_path)
        self.conn = db.connect(self.db_path)
        self.op = service._get_actor_row(self.conn, service.create_actor(self.conn, "operator", "human")["id"])
        self.b1 = service._get_actor_row(self.conn, service.create_actor(self.conn, "builder-1", "agent")["id"])
        self.planner = service._get_actor_row(self.conn, service.create_actor(self.conn, "planner-1", "agent", role="planner")["id"])

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_autonomy_defaults_and_policy_updates_audited(self):
        sup = service.create_project(self.conn, self.op, "Sup", autonomy="supervised")
        self.assertEqual((sup["autonomy"], sup["plan_requires_approval"], sup["merge_requires_approval"]), ("supervised", True, True))
        semi = service.create_project(self.conn, self.op, "Semi", autonomy="semi_auto")
        self.assertEqual((semi["plan_requires_approval"], semi["merge_requires_approval"]), (False, True))
        auto = service.create_project(self.conn, self.op, "Auto", autonomy="auto")
        self.assertEqual((auto["plan_requires_approval"], auto["merge_requires_approval"]), (False, False))
        # changing autonomy updates approval defaults; explicit flags override; audit event recorded
        upd = service.update_project(self.conn, self.op, auto["id"], {"autonomy": "supervised"})
        self.assertEqual((upd["plan_requires_approval"], upd["merge_requires_approval"]), (True, True))
        upd2 = service.update_project(self.conn, self.op, auto["id"], {"merge_requires_approval": False, "max_work_attempts": 2, "token_budget": 5000, "notify": "ntfy"})
        self.assertEqual((upd2["merge_requires_approval"], upd2["max_work_attempts"], upd2["token_budget"], upd2["notify"]), (False, 2, 5000, "ntfy"))
        evs = self.conn.execute("SELECT * FROM events WHERE type='project_policy_updated'").fetchall()
        self.assertGreaterEqual(len(evs), 2)
        with self.assertRaises(service.ApiError):
            service.update_project(self.conn, self.op, auto["id"], {"autonomy": "bogus"})
        with self.assertRaises(service.ApiError):
            service.update_project(self.conn, self.op, auto["id"], {"max_work_attempts": 0})

    def test_supervised_plan_tools_force_backlog_and_planned_by_provenance(self):
        proj = service.create_project(self.conn, self.op, "SupProj", autonomy="supervised")
        board = service.create_board(self.conn, self.op, proj["id"], "Main")
        plan = service.create_plan_request(self.conn, self.op, proj["id"])
        plan_card_id = plan["plan_card"]["id"]
        # planner tool registry scoped to the plan card
        reg = tools.ToolRegistry(self.conn, self.planner, self.tmp.name, role="planner", sandbox_config=sandbox.SandboxConfig(mode="unprivileged"), source_card_id=plan_card_id)
        names = [t["function"]["name"] for t in reg.schemas()]
        self.assertIn("finish_task", names)
        self.assertNotIn("submit_review", names)
        self.assertIn("board_create_task", names)
        ok, out = reg.execute("board_create_task", {"project_id": proj["id"], "title": "Task under supervision", "description": "d", "acceptance_criteria": "a", "verification_instructions": "v"})
        self.assertTrue(ok, out)
        import json as _json
        card = _json.loads(out)
        self.assertEqual(card["status"], "Backlog")  # supervised: planner cannot create Pending directly
        # planned_by edge links task -> plan card
        detail = service.get_card_detail(self.conn, card["id"])
        kinds = [(e["kind"], e["node"]["id"]) for e in detail["edges"]["outgoing"] if e["node"]["type"] == "card"]
        self.assertIn(("planned_by", plan_card_id), kinds)
        # human approves Backlog -> Pending
        approved = service.approve_card(self.conn, self.op, card["id"])
        self.assertEqual(approved["status"], "Pending")
        # semi_auto project allows planner Pending directly
        proj2 = service.create_project(self.conn, self.op, "SemiProj", autonomy="semi_auto")
        board2 = service.create_board(self.conn, self.op, proj2["id"], "Main")
        reg2 = tools.ToolRegistry(self.conn, self.planner, self.tmp.name, role="planner", sandbox_config=sandbox.SandboxConfig(mode="unprivileged"))
        ok2, out2 = reg2.execute("board_create_task", {"project_id": proj2["id"], "title": "Auto pending", "description": "d", "acceptance_criteria": "a", "verification_instructions": "v"})
        self.assertTrue(ok2, out2)
        self.assertEqual(_json.loads(out2)["status"], "Pending")

    def test_project_token_budget_exhausted_blocks_claims_and_surfaces_attention(self):
        proj = service.create_project(self.conn, self.op, "Budget", autonomy="auto", token_budget=100)
        board = service.create_board(self.conn, self.op, proj["id"], "Main")
        t1 = service.create_card(self.conn, self.op, board["id"], "T1", acceptance_criteria="a", verification_instructions="v", status="Pending")
        t2 = service.create_card(self.conn, self.op, board["id"], "T2", acceptance_criteria="a", verification_instructions="v", status="Pending")
        c = service.claim_card(self.conn, self.b1, t1["id"])
        service.finish_attempt(self.conn, self.b1, c["attempt"]["id"], "succeeded", summary="ok", prompt_tokens=80, completion_tokens=30)
        with self.assertRaises(service.ApiError) as ctx:
            service.claim_card(self.conn, self.b1, t2["id"])
        self.assertEqual(ctx.exception.code, "budget_exhausted")
        att = service.get_attention(self.conn)
        self.assertTrue(any(i["type"] == "project_budget_exhausted" and i["project_id"] == proj["id"] for i in att["items"]))
        # raising budget unblocks
        service.update_project(self.conn, self.op, proj["id"], {"token_budget": 1000})
        c2 = service.claim_card(self.conn, self.b1, t2["id"])
        self.assertEqual(c2["card"]["status"], "In Progress")

    def test_project_quarantine_threshold_respected(self):
        proj = service.create_project(self.conn, self.op, "Q", autonomy="auto", max_work_attempts=2)
        board = service.create_board(self.conn, self.op, proj["id"], "Main")
        t = service.create_card(self.conn, self.op, board["id"], "T", acceptance_criteria="a", verification_instructions="v", status="Pending")
        for i in range(2):
            c = service.claim_card(self.conn, self.b1, t["id"])
            service.finish_attempt(self.conn, self.b1, c["attempt"]["id"], "failed", summary=f"f{i}", error="boom")
            if i == 0:
                # simulate retry backoff elapsing between attempts
                self.conn.execute("UPDATE cards SET next_attempt_at=? WHERE id=?", (db.now() - 1, t["id"]))
                self.conn.commit()
        self.assertEqual(service._get_card_row(self.conn, t["id"])["status"], "Blocked")

    def test_project_origin_idea_provenance(self):
        idea = service.create_idea(self.conn, self.b1, "Build something", scope="project")
        prom = service.promote_idea(self.conn, self.op, idea["id"], target="project", project_fields={"name": "OriginProj"}, request_plan=True)
        pid = prom["project"]["id"]
        pd = service.get_project(self.conn, pid)
        self.assertIsNotNone(pd["origin_idea"])
        self.assertEqual((pd["origin_idea"]["type"], pd["origin_idea"]["id"]), ("idea", idea["id"]))
        # card detail project also carries origin idea
        cd = service.get_card_detail(self.conn, prom["plan_card"]["id"])
        self.assertEqual(cd["project"]["origin_idea"]["id"], idea["id"])


if __name__ == "__main__":
    unittest.main()
