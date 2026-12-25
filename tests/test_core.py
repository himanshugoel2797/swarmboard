"""Core v7 domain tests: projects/boards/2-level tasks, lifecycle, fresh/resume rules, transcripts, artifacts, graph, search."""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest

from swarmboard import db, service, transcript


def _tr(card_id, attempt_id, **extra):
    entries = [
        {"type": "meta", "schema_version": 1, "producer": "test", "harness": "builtin", "model": "default", "session_id": "s1", "card_id": card_id, "attempt_id": attempt_id},
        {"type": "message", "role": "user", "content": "do the task"},
        {"type": "tool_call", "id": "c1", "name": "shell", "arguments": {"cmd": "pytest"}},
        {"type": "tool_result", "tool_call_id": "c1", "ok": True, "output": "1 passed"},
        {"type": "message", "role": "assistant", "content": "done"},
        {"type": "result", "result": {"summary": "completed", "prompt_tokens": 10, "completion_tokens": 5}},
    ]
    return ("\n".join(json.dumps(e) for e in entries) + "\n").encode("utf-8")


class CoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "t.db")
        self.storage = os.path.join(self.tmp.name, "storage")
        os.makedirs(self.storage)
        db.init_db(self.db_path)
        self.conn = db.connect(self.db_path)
        self.op = service._get_actor_row(self.conn, service.create_actor(self.conn, "operator", "human")["id"])
        self.b1 = service._get_actor_row(self.conn, service.create_actor(self.conn, "builder-1", "agent")["id"])
        self.b2 = service._get_actor_row(self.conn, service.create_actor(self.conn, "builder-2", "agent")["id"])
        self.r1 = service._get_actor_row(self.conn, service.create_actor(self.conn, "reviewer-1", "agent")["id"])
        self.r2 = service._get_actor_row(self.conn, service.create_actor(self.conn, "reviewer-2", "agent")["id"])
        self.project = service.create_project(self.conn, self.op, "Demo", repo_path="/tmp/demo", test_command="pytest", protected_paths=["tests/"])
        self.board = service.create_board(self.conn, self.op, self.project["id"], "Main")

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _pending_task(self, title="Task", **kw):
        return service.create_card(self.conn, self.op, self.board["id"], title, acceptance_criteria="does the thing", verification_instructions="run tests", status="Pending", **kw)

    def test_project_board_crud_and_permissions(self):
        self.assertEqual(self.project["protected_paths"], ["tests/"])
        with self.assertRaises(service.ApiError) as ctx:
            service.create_project(self.conn, self.b1, "Nope")
        self.assertEqual(ctx.exception.status, 403)
        updated = service.update_project(self.conn, self.op, self.project["id"], {"test_command": "pytest -q"})
        self.assertEqual(updated["test_command"], "pytest -q")
        with self.assertRaises(service.ApiError):
            service.update_board(self.conn, self.b1, self.board["id"], {"name": "hack"})

    def test_two_level_hierarchy_and_rollup(self):
        epic = service.create_card(self.conn, self.op, self.board["id"], "Epic", kind="epic")
        child = self._pending_task("Child", parent_card_id=epic["id"])
        self.assertEqual(child["status"], "Pending")
        self.assertEqual(service._get_card_row(self.conn, epic["id"])["status"], "Pending")
        # epics are not claimable
        with self.assertRaises(service.ApiError) as ctx:
            service.claim_card(self.conn, self.b1, epic["id"])
        self.assertEqual(ctx.exception.status, 409)
        self.assertIn(ctx.exception.code, ("invalid_transition", "not_claimable"))
        # third level rejected
        with self.assertRaises(service.ApiError) as ctx:
            service.create_card(self.conn, self.op, self.board["id"], "Grandchild", parent_card_id=child["id"], status="Backlog")
        self.assertEqual(ctx.exception.code, "parent_must_be_epic")
        with self.assertRaises(service.ApiError):
            service.create_card(self.conn, self.b1, self.board["id"], "Agent epic", kind="epic")
        # non-epic parent rejected
        with self.assertRaises(service.ApiError) as ctx:
            service.create_card(self.conn, self.op, self.board["id"], "Orphan", parent_card_id=child["id"])
        self.assertEqual(ctx.exception.code, "parent_must_be_epic")
        # complete child -> epic Done
        cl = service.claim_card(self.conn, self.b1, child["id"])
        service.finish_attempt(self.conn, self.b1, cl["attempt"]["id"], "succeeded", summary="ok")
        rv = service.claim_review(self.conn, self.r1, child["id"])
        service.finish_attempt(self.conn, self.r1, rv["attempt"]["id"], "verified", evidence="tests pass", summary="ok")
        self.assertEqual(service._get_card_row(self.conn, epic["id"])["status"], "Done")

    def test_ideas_as_seeds_for_projects_and_tasks(self):
        # agents can capture ideas (seeds) but cannot promote them
        idea = service.create_idea(self.conn, self.b1, "Let's build a tetris game", "vague thought", scope="project")
        self.assertEqual((idea["scope"], idea["status"], idea["project_id"]), ("project", "Open", None))
        with self.assertRaises(service.ApiError) as ctx:
            service.promote_idea(self.conn, self.b1, idea["id"], project_fields={"name": "Tetris"})
        self.assertEqual(ctx.exception.status, 403)
        # planner can promote a project idea -> creates project + default board + plan card (Pending)
        planner = service._get_actor_row(self.conn, service.create_actor(self.conn, "planner-1", "agent", "Planner 1", role="planner")["id"])
        self.assertEqual(dict(planner)["role"], "planner")
        promoted = service.promote_idea(self.conn, planner, idea["id"], target="project", project_fields={"name": "Tetris", "description": "a browser tetris game", "test_command": "pytest"}, request_plan=True)
        self.assertEqual(promoted["idea"]["status"], "Promoted")
        self.assertEqual(promoted["idea"]["promoted_type"], "project")
        self.assertEqual(promoted["project"]["name"], "Tetris")
        self.assertEqual(len(promoted["board"]["name"]), len("Main"))
        plan_card = promoted["plan_card"]
        self.assertIsNotNone(plan_card)
        self.assertEqual((plan_card["kind"], plan_card["status"]), ("plan", "Pending"))
        self.assertTrue(plan_card["acceptance_criteria"].strip())
        self.assertTrue(plan_card["verification_instructions"].strip())
        # plan card is only claimable by planner agents, not builders
        with self.assertRaises(service.ApiError) as ctx:
            service.claim_card(self.conn, self.b1, plan_card["id"])
        self.assertEqual(ctx.exception.code, "not_claimable")
        # duplicate plan request returns the existing active plan card
        again = service.create_plan_request(self.conn, self.op, promoted["project"]["id"])
        self.assertFalse(again["created"])
        self.assertEqual(again["plan_card"]["id"], plan_card["id"])
        # planner can create epics + Pending tasks with criteria; builders cannot create Pending
        epic = service.create_card(self.conn, planner, promoted["board"]["id"], "Core gameplay", kind="epic")
        task = service.create_card(self.conn, planner, promoted["board"]["id"], "Render board", parent_card_id=epic["id"], acceptance_criteria="board renders", verification_instructions="run tests", status="Pending")
        self.assertEqual(task["status"], "Pending")
        with self.assertRaises(service.ApiError) as ctx:
            service.create_card(self.conn, self.b1, promoted["board"]["id"], "Sneaky pending", acceptance_criteria="a", verification_instructions="v", status="Pending")
        self.assertEqual(ctx.exception.code, "forbidden_status")
        # task idea within existing project -> promotes to a linked Pending task
        tidea = service.create_idea(self.conn, self.b1, "Add red squares to tetris", "red squares", scope="task", project_id=promoted["project"]["id"], board_id=promoted["board"]["id"])
        self.assertEqual(tidea["status"], "Open")
        prom_task = service.promote_idea(self.conn, planner, tidea["id"], acceptance_criteria="red squares appear", verification_instructions="visual + test check")
        self.assertEqual(prom_task["idea"]["status"], "Promoted")
        self.assertEqual(prom_task["task"]["status"], "Pending")
        self.assertEqual(prom_task["task"]["title"], "Add red squares to tetris")
        detail = service.get_card_detail(self.conn, prom_task["task"]["id"])
        self.assertIn(("promoted_from", tidea["id"]), [(e["kind"], e["dst_id"]) for e in detail["edges"]["outgoing"]])
        # promote without criteria fails; already promoted fails
        tidea2 = service.create_idea(self.conn, self.b1, "Another idea", scope="task", project_id=promoted["project"]["id"])
        with self.assertRaises(service.ApiError) as ctx:
            service.promote_idea(self.conn, self.op, tidea2["id"], acceptance_criteria="", verification_instructions="v")
        self.assertEqual(ctx.exception.code, "missing_acceptance_criteria")
        with self.assertRaises(service.ApiError) as ctx:
            service.promote_idea(self.conn, self.op, tidea["id"], acceptance_criteria="a", verification_instructions="v")
        self.assertEqual(ctx.exception.code, "invalid_state")
        # idea comments (threaded), update, dismiss, filters, search
        c1 = service.add_idea_comment(self.conn, self.b1, tidea2["id"], "first thought about it")
        c2 = service.add_idea_comment(self.conn, self.op, tidea2["id"], "reply thought", reply_to=c1["id"])
        self.assertEqual(c2["reply_to"], c1["id"])
        upd = service.update_idea(self.conn, self.op, tidea2["id"], {"description": "refined description", "priority": 3})
        self.assertEqual(upd["priority"], 3)
        dis = service.dismiss_idea(self.conn, self.op, tidea2["id"], "not now")
        self.assertEqual(dis["status"], "Dismissed")
        open_ideas = service.list_ideas(self.conn, project_id=promoted["project"]["id"], status="Open")
        self.assertNotIn(tidea2["id"], [x["id"] for x in open_ideas])
        new_proj_ideas = service.list_ideas(self.conn, project_id=promoted["project"]["id"], include_new_projects=True)
        self.assertIn(idea["id"], [x["id"] for x in new_proj_ideas])
        res = service.search_query(self.conn, "red squares")
        self.assertTrue(any(h.get("kind") == "idea" and h.get("idea_id") == tidea["id"] for h in res["hits"]))
        # graph neighborhood for idea includes project/task edges
        g = service.graph_neighborhood(self.conn, "idea", tidea["id"], depth=1)
        self.assertGreaterEqual(g["count"], 2)
        # planner can retry a failed plan attempt (plan cards are retryable by planner identity, each attempt logged)
        claim1 = service.claim_card(self.conn, planner, plan_card["id"], session_id="plan-1")
        service.finish_attempt(self.conn, planner, claim1["attempt"]["id"], "failed", summary="budget", error="attempt token budget exceeded")
        self.assertEqual(service._get_card_row(self.conn, plan_card["id"])["status"], "Pending")
        claim2 = service.claim_card(self.conn, planner, plan_card["id"], session_id="plan-2")
        self.assertEqual(claim2["card"]["status"], "In Progress")
        self.assertNotEqual(claim1["attempt"]["id"], claim2["attempt"]["id"])
        service.finish_attempt(self.conn, planner, claim2["attempt"]["id"], "succeeded", summary="planned")
        self.assertEqual(service._get_card_row(self.conn, plan_card["id"])["status"], "Pending Review")
        # planner tool duplicate guard: same title returns existing card instead of duplicate
        from swarmboard import tools as tools_mod
        reg = tools_mod.ToolRegistry(self.conn, planner, self.tmp.name if hasattr(self, "tmp") else ".", role="planner", protected_paths=[])
        ok1, out1 = reg.execute("board_create_task", {"project_id": promoted["project"]["id"], "title": "Unique planned task", "description": "d", "acceptance_criteria": "a", "verification_instructions": "v"})
        ok2, out2 = reg.execute("board_create_task", {"project_id": promoted["project"]["id"], "title": "unique  planned task", "description": "d2", "acceptance_criteria": "a", "verification_instructions": "v"})
        self.assertTrue(ok1 and ok2, (out1, out2))
        self.assertIn("existing", out2)
        same_titles = [c for c in service.list_cards(self.conn, project_id=promoted["project"]["id"], kind="task", limit=200) if c["title"].lower() == "unique planned task"]
        self.assertEqual(len(same_titles), 1)
        ok3, out3 = reg.execute("board_create_epic", {"project_id": promoted["project"]["id"], "title": "Unique epic"})
        ok4, out4 = reg.execute("board_create_epic", {"project_id": promoted["project"]["id"], "title": "unique epic"})
        self.assertTrue(ok3 and ok4, (out3, out4))
        self.assertIn("existing", out4)
        # project detail exposes plan status
        pd = service.get_project(self.conn, promoted["project"]["id"])
        self.assertEqual(pd["plan_status"], "in_review")
        self.assertEqual(pd["plan_cards"][0]["id"], plan_card["id"])
        self.assertGreaterEqual(pd["open_ideas"], 0)

    def test_approve_requires_acceptance_and_deps(self):
        backlog = service.create_card(self.conn, self.b1, self.board["id"], "Proposal")
        with self.assertRaises(service.ApiError) as ctx:
            service.approve_card(self.conn, self.op, backlog["id"])
        self.assertEqual(ctx.exception.code, "missing_acceptance_criteria")
        service.update_card(self.conn, self.op, backlog["id"], {"acceptance_criteria": "ac", "verification_instructions": "vi"})
        dep = self._pending_task("Dep")
        service.add_link(self.conn, self.op, backlog["id"], dep["id"], "needs")
        with self.assertRaises(service.ApiError) as ctx:
            service.approve_card(self.conn, self.op, backlog["id"])
        self.assertEqual(ctx.exception.code, "deps_not_done")
        self.assertFalse(service.get_card_detail(self.conn, backlog["id"])["is_claimable"])

    def test_claim_fresh_builder_and_creator_restriction(self):
        task = self._pending_task()
        # creator is operator (human); human can claim (audit/override path) but agents must be fresh
        t2 = service.create_card(self.conn, self.b1, self.board["id"], "Agent task", acceptance_criteria="a", verification_instructions="v")
        service.approve_card(self.conn, self.op, t2["id"])
        with self.assertRaises(service.ApiError) as ctx:
            service.claim_card(self.conn, self.b1, t2["id"])
        self.assertEqual(ctx.exception.code, "not_fresh_builder")
        cl = service.claim_card(self.conn, self.b2, t2["id"], session_id="sess-1")
        self.assertEqual(cl["card"]["status"], "In Progress")
        self.assertEqual(cl["attempt"]["kind"], "work")
        self.assertNotIn("claim_token_hash", cl["card"])
        # second claim while active fails
        with self.assertRaises(service.ApiError) as ctx:
            service.claim_card(self.conn, self.b1, t2["id"])
        self.assertEqual(ctx.exception.status, 409)
        # another actor cannot finish someone else's attempt
        with self.assertRaises(service.ApiError) as ctx:
            service.finish_attempt(self.conn, self.r1, cl["attempt"]["id"], "succeeded", summary="x")
        self.assertEqual(ctx.exception.status, 403)
        # failed attempt -> Pending + logged; creator still blocked; a builder with only failed attempts may retry
        service.finish_attempt(self.conn, self.b2, cl["attempt"]["id"], "failed", summary="broke", error="boom")
        self.assertEqual(service._get_card_row(self.conn, t2["id"])["status"], "Pending")
        with self.assertRaises(service.ApiError) as ctx:
            service.claim_card(self.conn, self.b1, t2["id"])
        self.assertEqual(ctx.exception.code, "not_fresh_builder")
        # failed attempt schedules retry backoff; simulate it elapsing before retry
        self.conn.execute("UPDATE cards SET next_attempt_at=? WHERE id=?", (db.now() - 1, t2["id"]))
        self.conn.commit()
        retry = service.claim_card(self.conn, self.b2, t2["id"])
        self.assertEqual(retry["card"]["status"], "In Progress")
        self.assertNotEqual(retry["attempt"]["id"], cl["attempt"]["id"])
        # a fresh builder can also take it after release
        service.release(self.conn, self.b2, t2["id"], retry["claim_token"])
        b3 = service._get_actor_row(self.conn, service.create_actor(self.conn, "builder-3", "agent")["id"])
        cl3 = service.claim_card(self.conn, b3, t2["id"])
        self.assertEqual(cl3["card"]["status"], "In Progress")

    def test_review_flow_needs_improvement_resume_and_rereview(self):
        task = self._pending_task()
        cl = service.claim_card(self.conn, self.b1, task["id"], session_id="sess-b1")
        att = cl["attempt"]["id"]
        art = service.upload_transcript(self.conn, self.b1, att, _tr(task["id"], att), self.storage)
        self.assertEqual(art["line_count"], 6)
        fin = service.finish_attempt(self.conn, self.b1, att, "succeeded", summary="implemented")
        self.assertEqual(fin["card"]["status"], "Pending Review")
        # builder cannot review
        with self.assertRaises(service.ApiError) as ctx:
            service.claim_review(self.conn, self.b1, task["id"])
        self.assertEqual(ctx.exception.code, "not_fresh_reviewer")
        # review claim + evidence required
        rv = service.claim_review(self.conn, self.r1, task["id"], session_id="sess-r1")
        self.assertEqual(rv["attempt"]["kind"], "review")
        self.assertTrue(rv["card"]["review_lease_active"])
        with self.assertRaises(service.ApiError) as ctx:
            service.finish_attempt(self.conn, self.r1, rv["attempt"]["id"], "verified", evidence="")
        self.assertEqual(ctx.exception.code, "missing_evidence")
        ni = service.finish_attempt(self.conn, self.r1, rv["attempt"]["id"], "needs_improvement", evidence="edge case fails: test_x", summary="fix test_x")
        self.assertEqual(ni["card"]["status"], "Needs Improvement")
        self.assertEqual(ni["verification"]["result"], "needs_improvement")
        # non-builder cannot claim improvement
        with self.assertRaises(service.ApiError) as ctx:
            service.claim_improvement(self.conn, self.b2, task["id"])
        self.assertEqual(ctx.exception.code, "not_builder")
        imp = service.claim_improvement(self.conn, self.b1, task["id"], session_id="sess-b1")
        self.assertEqual(imp["attempt"]["kind"], "improvement")
        self.assertEqual(imp["attempt"]["parent_attempt_id"], att)
        self.assertEqual(imp["attempt"]["session_id"], "sess-b1")
        service.finish_attempt(self.conn, self.b1, imp["attempt"]["id"], "succeeded", summary="fixed test_x")
        # same reviewer cannot re-review (freshness)
        with self.assertRaises(service.ApiError) as ctx:
            service.claim_review(self.conn, self.r1, task["id"])
        self.assertEqual(ctx.exception.code, "not_fresh_reviewer")
        rv2 = service.claim_review(self.conn, self.r2, task["id"])
        done = service.finish_attempt(self.conn, self.r2, rv2["attempt"]["id"], "verified", evidence="pytest passes; transcript shows test_x fix", summary="verified")
        self.assertEqual(done["card"]["status"], "Done")
        self.assertEqual(done["verification"]["result"], "verified")
        # bounded reviewer pool: when every reviewer has a prior outcome, a prior reviewer (not builder/creator) may re-review
        t_pool = self._pending_task("Pooled review")
        cp = service.claim_card(self.conn, self.b1, t_pool["id"])
        service.finish_attempt(self.conn, self.b1, cp["attempt"]["id"], "succeeded", summary="ok")
        rv_a = service.claim_review(self.conn, self.r1, t_pool["id"])
        service.finish_attempt(self.conn, self.r1, rv_a["attempt"]["id"], "needs_improvement", evidence="fix a", summary="fix a")
        ci = service.claim_improvement(self.conn, self.b1, t_pool["id"])
        service.finish_attempt(self.conn, self.b1, ci["attempt"]["id"], "succeeded", summary="fixed a")
        rv_b = service.claim_review(self.conn, self.r2, t_pool["id"])
        service.finish_attempt(self.conn, self.r2, rv_b["attempt"]["id"], "needs_improvement", evidence="fix b", summary="fix b")
        ci2 = service.claim_improvement(self.conn, self.b1, t_pool["id"])
        service.finish_attempt(self.conn, self.b1, ci2["attempt"]["id"], "succeeded", summary="fixed b")
        # both r1 and r2 already gave outcomes -> no other eligible identity -> a prior reviewer may re-review
        rv_c = service.claim_review(self.conn, self.r1, t_pool["id"])
        self.assertEqual(rv_c["attempt"]["actor_id"], self.r1["id"])
        done_c = service.finish_attempt(self.conn, self.r1, rv_c["attempt"]["id"], "verified", evidence="checked after both rounds", summary="ok")
        self.assertEqual(done_c["card"]["status"], "Done")
        # terminal immutability for agents
        with self.assertRaises(service.ApiError):
            service.update_card(self.conn, self.b1, task["id"], {"title": "changed"})
        # human override audited with reason
        with self.assertRaises(service.ApiError) as ctx:
            service.override_status(self.conn, self.op, task["id"], "Pending", "")
        self.assertEqual(ctx.exception.code, "missing_reason")
        ov = service.override_status(self.conn, self.op, task["id"], "Pending", "reopen for follow-up")
        self.assertEqual(ov["status"], "Pending")
        events = service.list_events(self.conn, task["id"])
        self.assertTrue(any(e["type"] == "state_change" and e["payload"].get("override") for e in events))
        # detail shows separate attempts + verification history
        detail = service.get_card_detail(self.conn, task["id"])
        self.assertEqual([a["kind"] for a in detail["attempts"]], ["work", "review", "improvement", "review"])
        self.assertEqual([v["result"] for v in detail["verifications"]], ["needs_improvement", "verified"])

    def test_review_release_and_lease_expiry(self):
        task = self._pending_task()
        cl = service.claim_card(self.conn, self.b1, task["id"])
        service.finish_attempt(self.conn, self.b1, cl["attempt"]["id"], "succeeded", summary="ok")
        rv = service.claim_review(self.conn, self.r1, task["id"], lease_seconds=10)
        # heartbeat keeps lease alive
        hb = service.heartbeat(self.conn, self.r1, task["id"], rv["claim_token"], lease_seconds=10)
        self.assertEqual(hb["kind"], "review")
        rel = service.release(self.conn, self.r1, task["id"], rv["claim_token"])
        self.assertFalse(rel["review_lease_active"])
        self.assertEqual(rel["status"], "Pending Review")
        # lease expiry + reclaim marks the stale running attempt as failed (lease_expired)
        rv_stale = service.claim_review(self.conn, self.r1, task["id"], lease_seconds=10)
        self.conn.execute("UPDATE cards SET review_lease_expires_at=? WHERE id=?", (db.now() - 5, task["id"]))
        rv_after = service.claim_review(self.conn, self.r2, task["id"], lease_seconds=10)
        stale_row = self.conn.execute("SELECT * FROM attempts WHERE id=?", (rv_stale["attempt"]["id"],)).fetchone()
        self.assertEqual(stale_row["status"], "failed")
        self.assertEqual(stale_row["error"], "lease_expired")
        service.release(self.conn, self.r2, task["id"], rv_after["claim_token"])
        # reviewer whose review attempt was released/failed (no outcome) may retry
        rv_retry = service.claim_review(self.conn, self.r1, task["id"], lease_seconds=10)
        self.assertEqual(rv_retry["attempt"]["actor_id"], self.r1["id"])
        service.release(self.conn, self.r1, task["id"], rv_retry["claim_token"])
        # expired review lease can be claimed by another fresh reviewer
        rv2 = service.claim_review(self.conn, self.r2, task["id"], lease_seconds=10)
        self.conn.execute("UPDATE cards SET review_lease_expires_at=? WHERE id=?", (db.now() - 5, task["id"]))
        r3 = service._get_actor_row(self.conn, service.create_actor(self.conn, "reviewer-3", "agent")["id"])
        rv3 = service.claim_review(self.conn, r3, task["id"], lease_seconds=10)
        self.assertEqual(rv3["attempt"]["actor_id"], r3["id"])
        self.assertNotEqual(rv2["attempt"]["id"], rv3["attempt"]["id"])

    def test_block_unblock_cancel_wip_and_override(self):
        service.update_board(self.conn, self.op, self.board["id"], {"wip_limits": {"In Progress": 1}})
        t1 = self._pending_task("T1")
        t2 = self._pending_task("T2")
        cl = service.claim_card(self.conn, self.b1, t1["id"])
        with self.assertRaises(service.ApiError) as ctx:
            service.claim_card(self.conn, self.b2, t2["id"])
        self.assertEqual(ctx.exception.code, "wip_limit")
        # owner blocks -> Blocked; human unblocks -> Pending
        service.block_card(self.conn, self.b1, t1["id"], "need answer")
        self.assertEqual(service._get_card_row(self.conn, t1["id"])["status"], "Blocked")
        with self.assertRaises(service.ApiError):
            service.unblock_card(self.conn, self.b1, t1["id"])
        un = service.unblock_card(self.conn, self.op, t1["id"], "answered")
        self.assertEqual(un["status"], "Pending")
        service.cancel_card(self.conn, self.op, t2["id"], "not needed")
        self.assertEqual(service._get_card_row(self.conn, t2["id"])["status"], "Cancelled")
        # human override to Done records an audited override verification entry (never silent)
        ov_done = service.override_status(self.conn, self.op, t2["id"], "Done", "manually verified out of band")
        self.assertEqual(ov_done["status"], "Done")
        self.assertEqual(ov_done["verification_result"], "override")
        d2 = service.get_card_detail(self.conn, t2["id"])
        self.assertEqual(d2["verifications"][-1]["result"], "override")
        self.assertIn("manually verified out of band", d2["verifications"][-1]["evidence"])
        self.assertEqual(d2["verification"]["result"], "override")

    def test_transcript_validation_and_artifact_upload(self):
        task = self._pending_task()
        cl = service.claim_card(self.conn, self.b1, task["id"])
        att = cl["attempt"]["id"]
        # invalid transcript (no meta) rejected
        with self.assertRaises(service.ApiError) as ctx:
            service.upload_transcript(self.conn, self.b1, att, b'{"type":"message","role":"user","content":"hi"}\n', self.storage)
        self.assertEqual(ctx.exception.code, "missing_meta")
        # artifact then transcript with output_artifact ref
        art = service.upload_artifact(self.conn, self.b1, att, "big.log", "text/plain", b"x" * 1000, self.storage, kind="log")
        self.assertTrue(art["download_url"].endswith("/download"))
        data = _tr(task["id"], att)
        entries = [json.loads(l) for l in data.decode().splitlines()]
        entries[3]["output_artifact"] = art["filename"]
        data2 = ("\n".join(json.dumps(e) for e in entries) + "\n").encode()
        tr = service.upload_transcript(self.conn, self.b1, att, data2, self.storage)
        self.assertEqual(tr["line_count"], 6)
        got = service.get_attempt_transcript(self.conn, att, self.storage)
        self.assertEqual(got["summary"].count("tool_calls=1"), 1)
        # unresolved artifact ref rejected
        entries[3]["output_artifact"] = "missing.log"
        with self.assertRaises(service.ApiError) as ctx:
            service.upload_transcript(self.conn, self.b1, att, ("\n".join(json.dumps(e) for e in entries) + "\n").encode(), self.storage)
        self.assertEqual(ctx.exception.code, "unresolved_artifact_ref")

    def test_comments_threads_links_graph_search_stats(self):
        t1 = self._pending_task("Alpha task")
        t2 = self._pending_task("Beta task")
        c1 = service.add_comment(self.conn, self.op, t1["id"], "first comment about widgets")
        c2 = service.add_comment(self.conn, self.b1, t1["id"], "reply about widgets", reply_to=c1["id"])
        self.assertEqual(c2["reply_to"], c1["id"])
        with self.assertRaises(service.ApiError):
            service.add_link(self.conn, self.op, t1["id"], t1["id"], "related")
        # valid dependency, then reverse creates a cycle
        service.add_link(self.conn, self.op, t1["id"], t2["id"], "needs")
        with self.assertRaises(service.ApiError) as ctx:
            service.add_link(self.conn, self.op, t2["id"], t1["id"], "needs")
        self.assertEqual(ctx.exception.code, "dependency_cycle")
        g = service.graph_neighborhood(self.conn, "card", t1["id"], depth=1)
        self.assertGreaterEqual(g["count"], 2)
        self.assertTrue(any(e["kind"] == "needs" for e in g["edges"]))
        res = service.search_query(self.conn, "widgets")
        self.assertGreaterEqual(res["total"], 1)
        res2 = service.search_query(self.conn, "Alpha")
        self.assertEqual(res2["hits"][0]["card_id"], t1["id"])
        stats = service.get_stats(self.conn)
        self.assertEqual(stats["projects"], 1)
        self.assertEqual(stats["cards_total"], 2)
        re = service.reindex_fts(self.conn)
        self.assertGreaterEqual(re["card"], 2)

    def test_demo_data_labelled(self):
        out = service.create_demo_data(self.conn, self.op)
        self.assertTrue(out["created"])
        self.assertIn("[SAMPLE]", out["task"]["title"])
        self.assertEqual(out["idea"]["scope"], "task")
        self.assertEqual(out["idea"]["status"], "Open")
        self.assertFalse(service.create_demo_data(self.conn, self.op)["created"])
        # no fake attempts/transcripts created
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM attempts").fetchone()[0], 0)


class TranscriptValidatorTest(unittest.TestCase):
    def _valid(self):
        return _tr(1, 2)

    def test_valid_and_summary(self):
        parsed = transcript.validate_transcript(self._valid(), card_id=1, attempt_id=2)
        self.assertEqual(parsed["schema_version"], 1)
        self.assertEqual(parsed["line_count"], 6)
        self.assertIn("tool_calls=1", parsed["summary"])

    def test_rejections(self):
        M = b'{"type":"meta","schema_version":1,"producer":"test"}'
        cases = {
            "missing_meta": b'{"type":"message","role":"user","content":"hi"}\n',
            "duplicate_meta": M + b'\n' + M + b'\n',
            "unsupported_schema_version": b'{"type":"meta","schema_version":2,"producer":"test"}\n',
            "invalid_message": M + b'\n{"type":"message","role":"tool","content":"x"}\n',
            "embedded_tool_calls": M + b'\n{"type":"message","role":"assistant","content":"x","tool_calls":[]}\n',
            "orphan_tool_result": M + b'\n{"type":"tool_result","tool_call_id":"nope","ok":true}\n',
            "duplicate_tool_call": M + b'\n{"type":"tool_call","id":"a","name":"x","arguments":{}}\n{"type":"tool_call","id":"a","name":"y","arguments":{}}\n',
            "unknown_entry_type": M + b'\n{"type":"bogus"}\n',
            "invalid_compaction": M + b'\n{"type":"compaction"}\n',
            "meta_mismatch": b'{"type":"meta","schema_version":1,"producer":"test","attempt_id":99}\n',
        }
        for code, data in cases.items():
            with self.subTest(code=code):
                with self.assertRaises(transcript.TranscriptError) as ctx:
                    transcript.validate_transcript(data, card_id=1, attempt_id=2)
                self.assertEqual(ctx.exception.code, code)

    def test_inline_output_limit_and_artifact_ref(self):
        big = "y" * (transcript.MAX_INLINE_OUTPUT + 10)
        data = (
            '{"type":"meta","schema_version":1,"producer":"test"}\n'
            '{"type":"tool_call","id":"c","name":"shell","arguments":{}}\n'
            + json.dumps({"type": "tool_result", "tool_call_id": "c", "ok": True, "output": big})
            + "\n"
        ).encode()
        with self.assertRaises(transcript.TranscriptError) as ctx:
            transcript.validate_transcript(data)
        self.assertEqual(ctx.exception.code, "inline_output_too_large")
        data2 = (
            '{"type":"meta","schema_version":1,"producer":"test"}\n'
            '{"type":"tool_call","id":"c","name":"shell","arguments":{}}\n'
            '{"type":"tool_result","tool_call_id":"c","ok":true,"output":"truncated","truncated":true,"output_artifact":"../escape"}\n'
        ).encode()
        with self.assertRaises(transcript.TranscriptError) as ctx:
            transcript.validate_transcript(data2, artifact_filenames={"ok.log"})
        self.assertEqual(ctx.exception.code, "invalid_artifact_ref")
        data3 = (
            '{"type":"meta","schema_version":1,"producer":"test"}\n'
            '{"type":"tool_call","id":"c","name":"shell","arguments":{}}\n'
            '{"type":"tool_result","tool_call_id":"c","ok":true,"output":"truncated","truncated":true,"output_artifact":"out.log"}\n'
        ).encode()
        self.assertEqual(transcript.validate_transcript(data3, artifact_filenames={"out.log"})["line_count"], 3)

    def test_redaction(self):
        self.assertEqual(transcript.redact_text("token sb_secret123 here", ["sb_secret123"]), "token [REDACTED] here")


if __name__ == "__main__":
    unittest.main()
