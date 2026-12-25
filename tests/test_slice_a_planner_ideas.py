"""Slice A (planner / ideas / projects / provenance) tests.

Covers the remaining Slice A gaps: idea splitting with provenance + guardrails, planner-created
project guardrails, max plan size, planner idea/project tools + finish_task schema, planner loop
autonomous idea intake (global project idea -> project + plan card; project idea -> idea plan card)
and the HTTP API routes for split/plan.
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from swarmboard import agent, db, sandbox, server as server_mod, service, tools


def _model_reply(n: int, msg: dict) -> dict:
    return {
        "id": f"chatcmpl-slice-a-{n}",
        "object": "chat.completion",
        "model": "default",
        "choices": [{"index": 0, "message": msg, "finish_reason": "tool_calls" if msg.get("tool_calls") else "stop"}],
        "usage": {"prompt_tokens": 30, "completion_tokens": 12, "total_tokens": 42},
    }


def _tool_call(call_id: str, name: str, args: dict) -> dict:
    return {"role": "assistant", "content": "", "tool_calls": [{"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}


def _extract_json_after(text: str, marker: str):
    if marker not in text:
        return None
    sub = text[text.find(marker) + len(marker):].lstrip()
    try:
        obj, _ = json.JSONDecoder().raw_decode(sub)
        return obj
    except Exception:
        return None


class SliceABase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "t.db")
        self.storage = os.path.join(self.tmp.name, "storage")
        self.ws = os.path.join(self.tmp.name, "ws")
        os.makedirs(self.storage)
        os.makedirs(self.ws)
        db.init_db(self.db_path)
        self.conn = db.connect(self.db_path)
        self.op = service._get_actor_row(self.conn, service.create_actor(self.conn, "operator", "human")["id"])
        self.b1 = service._get_actor_row(self.conn, service.create_actor(self.conn, "builder-1", "agent")["id"])
        self.planner = service._get_actor_row(self.conn, service.create_actor(self.conn, "planner-1", "agent", role="planner")["id"])

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _project(self, name="Demo", **kw):
        proj = service.create_project(self.conn, self.op, name, **kw)
        board = service.create_board(self.conn, self.op, proj["id"], "Main")
        return proj, board

    def _plan_card(self, project_id):
        return service.create_plan_request(self.conn, self.op, project_id)["plan_card"]


class IdeaSplitTest(SliceABase):
    def test_split_idea_creates_linked_tasks_with_provenance(self):
        proj, board = self._project("Tetris", autonomy="semi_auto")
        plan = self._plan_card(proj["id"])
        idea = service.create_idea(self.conn, self.op, "add red squares to tetris", "red squares look nice", scope="task", project_id=proj["id"], board_id=board["id"])
        res = service.split_idea(
            self.conn,
            self.planner,
            idea["id"],
            [
                {"title": "Render red squares", "description": "draw red cells", "acceptance_criteria": "red squares visible on the board", "verification_instructions": "browser screenshot + unit test", "priority": 3},
                {"title": "Score red squares", "acceptance_criteria": "clearing a red square awards bonus", "verification_instructions": "unit test for bonus scoring"},
            ],
            rationale="split into rendering + scoring",
            source_card_id=plan["id"],
        )
        self.assertEqual(len(res["created"]), 2)
        self.assertEqual(len(res["reused"]), 0)
        tasks = res["tasks"]
        self.assertEqual([t["title"] for t in tasks], ["Render red squares", "Score red squares"])
        for t in tasks:
            self.assertEqual((t["kind"], t["status"]), ("task", "Pending"))
            self.assertTrue(t["acceptance_criteria"].strip())
            self.assertTrue(t["verification_instructions"].strip())
            detail = service.get_card_detail(self.conn, t["id"])
            out_edges = {(e["kind"], e["node"]["type"], e["node"]["id"]) for e in detail["edges"]["outgoing"] if e.get("node")}
            self.assertIn(("promoted_from", "idea", idea["id"]), out_edges)
            self.assertIn(("planned_by", "card", plan["id"]), out_edges)
        detail = service.get_idea_detail(self.conn, idea["id"])
        self.assertEqual((detail["status"], detail["promoted_type"], detail["promoted_id"]), ("Promoted", "tasks", tasks[0]["id"]))
        self.assertEqual({c["id"] for c in detail["promoted_tasks"]}, {t["id"] for t in tasks})
        in_edges = {(e["kind"], e["node"]["type"], e["node"]["id"]) for e in detail["edges"]["outgoing"] if e.get("node")}
        for t in tasks:
            self.assertIn(("promoted_to", "card", t["id"]), in_edges)
        split_events = self.conn.execute("SELECT * FROM events WHERE type='idea_split'").fetchall()
        self.assertEqual(len(split_events), 1)
        payload = json.loads(split_events[0]["payload"])
        self.assertEqual(payload["idea_id"], idea["id"])
        self.assertEqual(payload["task_ids"], [t["id"] for t in tasks])
        self.assertIn("rendering + scoring", payload["rationale"])
        # builders cannot split/promote
        idea2 = service.create_idea(self.conn, self.op, "another idea", scope="task", project_id=proj["id"], board_id=board["id"])
        with self.assertRaises(service.ApiError) as ctx:
            service.split_idea(self.conn, self.b1, idea2["id"], [{"title": "x", "acceptance_criteria": "a", "verification_instructions": "v"}])
        self.assertEqual(ctx.exception.status, 403)

    def test_split_idea_guardrails(self):
        proj, board = self._project("Guard", autonomy="supervised")
        plan = self._plan_card(proj["id"])
        idea = service.create_idea(self.conn, self.op, "big idea", scope="task", project_id=proj["id"], board_id=board["id"])
        # validation happens before anything is created
        with self.assertRaises(service.ApiError) as ctx:
            service.split_idea(self.conn, self.planner, idea["id"], [{"title": "ok", "acceptance_criteria": "a", "verification_instructions": "v"}, {"title": "bad", "acceptance_criteria": "", "verification_instructions": "v"}])
        self.assertEqual(ctx.exception.code, "missing_acceptance_criteria")
        self.assertEqual(service.list_cards(self.conn, project_id=proj["id"], limit=50), [plan])
        with self.assertRaises(service.ApiError) as ctx:
            service.split_idea(self.conn, self.planner, idea["id"], [])
        self.assertEqual(ctx.exception.code, "invalid_tasks")
        with self.assertRaises(service.ApiError) as ctx:
            service.split_idea(self.conn, self.planner, idea["id"], [{"title": "t1", "acceptance_criteria": "a", "verification_instructions": "v"}, {"title": "t2", "acceptance_criteria": "a", "verification_instructions": "v"}], max_tasks=1)
        self.assertEqual(ctx.exception.code, "too_many_tasks")
        # supervised policy: planner-created split tasks go Backlog for human approval
        res = service.split_idea(
            self.conn,
            self.planner,
            idea["id"],
            [
                {"title": "Task one", "acceptance_criteria": "a", "verification_instructions": "v"},
                {"title": "Task two", "acceptance_criteria": "a", "verification_instructions": "v"},
            ],
            max_tasks=2,
            source_card_id=plan["id"],
        )
        self.assertEqual([t["status"] for t in res["tasks"]], ["Backlog", "Backlog"])
        # idea is Promoted now: cannot be split again
        with self.assertRaises(service.ApiError) as ctx:
            service.split_idea(self.conn, self.planner, idea["id"], [{"title": "again", "acceptance_criteria": "a", "verification_instructions": "v"}])
        self.assertEqual(ctx.exception.code, "invalid_state")
        # dedupe: same-title task on the board is reused, not duplicated
        proj2, board2 = self._project("Dedupe", autonomy="semi_auto")
        existing = service.create_card(self.conn, self.op, board2["id"], "Existing task", acceptance_criteria="a", verification_instructions="v", status="Pending")
        idea2 = service.create_idea(self.conn, self.op, "dup idea", scope="task", project_id=proj2["id"], board_id=board2["id"])
        res2 = service.split_idea(
            self.conn,
            self.planner,
            idea2["id"],
            [
                {"title": "existing task", "acceptance_criteria": "a", "verification_instructions": "v"},
                {"title": "Brand new task", "acceptance_criteria": "a", "verification_instructions": "v"},
            ],
        )
        self.assertEqual(len(res2["reused"]), 1)
        self.assertEqual(res2["reused"][0]["id"], existing["id"])
        self.assertEqual(len(res2["created"]), 1)
        self.assertEqual(len(service.list_cards(self.conn, board_id=board2["id"], limit=50)), 2)
        # a global new-project idea cannot be split into tasks (no project yet)
        global_idea = service.create_idea(self.conn, self.op, "new game", scope="project")
        with self.assertRaises(service.ApiError) as ctx:
            service.split_idea(self.conn, self.planner, global_idea["id"], [{"title": "x", "acceptance_criteria": "a", "verification_instructions": "v"}])
        self.assertEqual(ctx.exception.code, "missing_project")


class PlannerProjectGuardrailsTest(SliceABase):
    def test_planner_created_project_safe_defaults_and_audit(self):
        safe_repo = os.path.join(self.tmp.name, "repos", "demo")
        os.makedirs(safe_repo)
        proj = service.create_project(self.conn, self.planner, "Planned Project", description="from planner", repo_path=safe_repo, protected_paths=["tests/"], safe_repo_roots=[os.path.join(self.tmp.name, "repos")])
        self.assertEqual((proj["autonomy"], proj["plan_requires_approval"], proj["merge_requires_approval"]), ("semi_auto", False, True))
        self.assertEqual(proj["protected_paths"], ["tests/"])
        ev = self.conn.execute("SELECT * FROM events WHERE type='project_created' ORDER BY id DESC LIMIT 1").fetchone()
        payload = json.loads(ev["payload"])
        self.assertEqual((payload["project_id"], payload["by_planner"], payload["autonomy"]), (proj["id"], True, "semi_auto"))
        for kw, code in (
            ({"autonomy": "auto"}, "forbidden_policy"),
            ({"autonomy": "supervised"}, "forbidden_policy"),
            ({"merge_requires_approval": False}, "forbidden_policy"),
            ({"token_budget": 1000}, "forbidden_policy"),
            ({"max_work_attempts": 2}, "forbidden_policy"),
            ({"repo_url": "https://github.com/example/repo.git"}, "forbidden_repo_url"),
            ({"repo_path": os.path.join(self.tmp.name, "outside")}, "unsafe_repo_path"),
        ):
            with self.assertRaises(service.ApiError) as ctx:
                service.create_project(self.conn, self.planner, "Bad", safe_repo_roots=[os.path.join(self.tmp.name, "repos")], **kw)
            self.assertEqual(ctx.exception.code, code, kw)
        # no safe roots configured -> planner may not point at any repo_path
        with self.assertRaises(service.ApiError) as ctx:
            service.create_project(self.conn, self.planner, "NoRoots", repo_path=safe_repo)
        self.assertEqual(ctx.exception.code, "unsafe_repo_path")
        # humans keep full control (auto autonomy, external repo_url, budgets)
        human = service.create_project(self.conn, self.op, "Human Auto", autonomy="auto", repo_url="https://example.com/x.git", token_budget=5000)
        self.assertEqual((human["autonomy"], human["merge_requires_approval"], human["token_budget"]), ("auto", False, 5000))
        # planner promote idea -> project also applies the same guardrails
        idea = service.create_idea(self.conn, self.op, "Idea project", scope="project")
        with self.assertRaises(service.ApiError) as ctx:
            service.promote_idea(self.conn, self.planner, idea["id"], target="project", project_fields={"name": "BadIdea", "repo_path": os.path.join(self.tmp.name, "outside")}, safe_repo_roots=[os.path.join(self.tmp.name, "repos")])
        self.assertEqual(ctx.exception.code, "unsafe_repo_path")
        ok = service.promote_idea(self.conn, self.planner, idea["id"], target="project", project_fields={"name": "GoodIdea", "repo_path": safe_repo}, request_plan=True, safe_repo_roots=[os.path.join(self.tmp.name, "repos")])
        self.assertEqual((ok["project"]["autonomy"], ok["project"]["merge_requires_approval"]), ("semi_auto", True))
        self.assertEqual(ok["plan_card"]["status"], "Pending")
        # plan card is linked directly to the source idea (derived_from) and project (plan_for)
        pd = service.get_card_detail(self.conn, ok["plan_card"]["id"])
        out_edges = {(e["kind"], e["node"]["type"], e["node"]["id"]) for e in pd["edges"]["outgoing"] if e.get("node")}
        self.assertIn(("derived_from", "idea", idea["id"]), out_edges)
        self.assertIn(("plan_for", "project", ok["project"]["id"]), out_edges)
        idea_detail = service.get_idea_detail(self.conn, idea["id"])
        self.assertEqual([c["id"] for c in idea_detail["plan_cards"]], [ok["plan_card"]["id"]])


class PlanSizeAndToolSchemaTest(SliceABase):
    def test_max_plan_size_guardrail_and_dedupe(self):
        proj, board = self._project("Limited", autonomy="semi_auto")
        plan = self._plan_card(proj["id"])
        reg = tools.ToolRegistry(self.conn, self.planner, self.ws, role="planner", sandbox_config=sandbox.SandboxConfig(mode="unprivileged"), source_card_id=plan["id"], max_plan_size=2)
        ok1, out1 = reg.execute("board_create_task", {"project_id": proj["id"], "title": "Task A", "acceptance_criteria": "a", "verification_instructions": "v"})
        ok2, out2 = reg.execute("board_create_task", {"project_id": proj["id"], "title": "Task B", "acceptance_criteria": "a", "verification_instructions": "v"})
        self.assertTrue(ok1 and ok2, (out1, out2))
        # duplicate title returns the existing card and does not consume a slot
        ok_dup, out_dup = reg.execute("board_create_task", {"project_id": proj["id"], "title": "task a", "acceptance_criteria": "a", "verification_instructions": "v"})
        self.assertTrue(ok_dup, out_dup)
        self.assertTrue(json.loads(out_dup).get("existing"))
        # third distinct card exceeds max_plan_size=2
        ok3, out3 = reg.execute("board_create_task", {"project_id": proj["id"], "title": "Task C", "acceptance_criteria": "a", "verification_instructions": "v"})
        self.assertFalse(ok3, out3)
        self.assertIn("plan_limit_exceeded", out3)
        # split consumes remaining slots (0 left -> rejected)
        idea = service.create_idea(self.conn, self.op, "more", scope="task", project_id=proj["id"], board_id=board["id"])
        ok_split, out_split = reg.execute("board_split_idea", {"idea_id": idea["id"], "tasks": [{"title": "Task D", "acceptance_criteria": "a", "verification_instructions": "v"}]})
        self.assertFalse(ok_split, out_split)
        self.assertIn("plan_limit_exceeded", out_split)
        # with 1 slot left, split of 2 tasks is rejected by max_tasks
        proj2, board2 = self._project("Limited2", autonomy="semi_auto")
        plan2 = self._plan_card(proj2["id"])
        reg2 = tools.ToolRegistry(self.conn, self.planner, self.ws, role="planner", sandbox_config=sandbox.SandboxConfig(mode="unprivileged"), source_card_id=plan2["id"], max_plan_size=2)
        reg2.execute("board_create_task", {"project_id": proj2["id"], "title": "One", "acceptance_criteria": "a", "verification_instructions": "v"})
        idea2 = service.create_idea(self.conn, self.op, "split me", scope="task", project_id=proj2["id"], board_id=board2["id"])
        ok_s, out_s = reg2.execute("board_split_idea", {"idea_id": idea2["id"], "tasks": [{"title": "Two", "acceptance_criteria": "a", "verification_instructions": "v"}, {"title": "Three", "acceptance_criteria": "a", "verification_instructions": "v"}]})
        self.assertFalse(ok_s, out_s)
        self.assertIn("too_many_tasks", out_s)
        ok_s2, out_s2 = reg2.execute("board_split_idea", {"idea_id": idea2["id"], "tasks": [{"title": "Two", "acceptance_criteria": "a", "verification_instructions": "v"}]})
        self.assertTrue(ok_s2, out_s2)

    def test_planner_schemas_include_finish_task_and_idea_tools(self):
        reg = tools.ToolRegistry(self.conn, self.planner, self.ws, role="planner")
        names = {s["function"]["name"] for s in reg.schemas()}
        for expected in ("finish_task", "board_list_ideas", "board_get_idea", "board_comment_idea", "board_promote_idea", "board_split_idea", "board_create_project", "board_create_task", "board_create_epic"):
            self.assertIn(expected, names)
        self.assertNotIn("submit_review", names)
        builder_reg = tools.ToolRegistry(self.conn, self.b1, self.ws, role="builder")
        builder_names = {s["function"]["name"] for s in builder_reg.schemas()}
        self.assertIn("finish_task", builder_names)
        self.assertNotIn("board_split_idea", builder_names)
        self.assertNotIn("board_create_project", builder_names)


class PlannerToolWorkflowTest(SliceABase):
    def test_planner_tools_ideas_projects_and_provenance(self):
        reg = tools.ToolRegistry(self.conn, self.planner, self.ws, role="planner", sandbox_config=sandbox.SandboxConfig(mode="unprivileged"), safe_repo_roots=[os.path.join(self.tmp.name, "repos")])
        # idea inbox tools
        g = service.create_idea(self.conn, self.op, "Tetris game", "browser tetris", scope="project")
        ok, out = reg.execute("board_list_ideas", {"include_new_projects": True, "status": "Open"})
        self.assertTrue(ok, out)
        self.assertEqual([i["id"] for i in json.loads(out)], [g["id"]])
        ok, out = reg.execute("board_comment_idea", {"idea_id": g["id"], "body": "planner note: scope as browser game"})
        self.assertTrue(ok, out)
        ok, out = reg.execute("board_get_idea", {"idea_id": g["id"]})
        self.assertTrue(ok, out)
        self.assertEqual(len(json.loads(out)["comments"]), 1)
        # promote new-project idea -> project + board + plan card
        ok, out = reg.execute("board_promote_idea", {"idea_id": g["id"], "target": "project", "project_fields": {"name": "Tetris Game"}, "rationale": "seed is actionable"})
        self.assertTrue(ok, out)
        promoted = json.loads(out)
        pid = promoted["project"]["id"]
        self.assertEqual((promoted["project"]["autonomy"], promoted["plan_card"]["kind"]), ("semi_auto", "plan"))
        pd = service.get_project(self.conn, pid)
        self.assertEqual((pd["origin_idea"]["type"], pd["origin_idea"]["id"]), ("idea", g["id"]))
        # board_create_project guardrails through the tool
        ok, out = reg.execute("board_create_project", {"name": "Bad Path Project", "repo_path": os.path.join(self.tmp.name, "outside")})
        self.assertFalse(ok, out)
        self.assertIn("unsafe_repo_path", out)
        ok, out = reg.execute("board_create_project", {"name": "Direct Project", "description": "created by planner"})
        self.assertTrue(ok, out)
        created = json.loads(out)
        self.assertEqual((created["project"]["autonomy"], created["project"]["merge_requires_approval"]), ("semi_auto", True))
        self.assertEqual(created["plan_card"]["kind"], "plan")
        self.assertEqual(len(service.list_boards(self.conn, created["project"]["id"])), 1)
        # project-scoped idea: split into linked tasks, then promote another idea into one task
        proj, board = self._project("Existing", autonomy="semi_auto")
        idea = service.create_idea(self.conn, self.op, "add red squares", scope="task", project_id=proj["id"], board_id=board["id"])
        ok, out = reg.execute("board_split_idea", {"idea_id": idea["id"], "tasks": [{"title": "Draw red", "acceptance_criteria": "visible", "verification_instructions": "test"}, {"title": "Score red", "acceptance_criteria": "bonus", "verification_instructions": "test"}], "rationale": "two parts"})
        self.assertTrue(ok, out)
        split = json.loads(out)
        self.assertEqual(len(split["tasks"]), 2)
        idea2 = service.create_idea(self.conn, self.op, "sound effects", scope="task", project_id=proj["id"], board_id=board["id"])
        ok, out = reg.execute("board_promote_idea", {"idea_id": idea2["id"], "acceptance_criteria": "beep on line clear", "verification_instructions": "manual + test", "rationale": "one task is enough"})
        self.assertTrue(ok, out)
        self.assertEqual(json.loads(out)["task"]["status"], "Pending")
        self.assertEqual(service.get_idea_detail(self.conn, idea2["id"])["promoted_type"], "task")
        # idea plan request is idempotent while active
        idea3 = service.create_idea(self.conn, self.op, "polish ui", scope="task", project_id=proj["id"], board_id=board["id"])
        p1 = service.create_idea_plan_request(self.conn, self.planner, idea3["id"])
        p2 = service.create_idea_plan_request(self.conn, self.planner, idea3["id"])
        self.assertTrue(p1["created"])
        self.assertFalse(p2["created"])
        self.assertEqual(p1["plan_card"]["id"], p2["plan_card"]["id"])
        with self.assertRaises(service.ApiError) as ctx:
            service.create_idea_plan_request(self.conn, self.b1, idea3["id"])
        self.assertEqual(ctx.exception.status, 403)


class PlannerLoopIntakeTest(SliceABase):
    def _planner_cfg(self):
        return agent.AgentConfig(
            proxy_url="http://127.0.0.1:1/v1",
            model="default",
            token="unused",
            actor_handle="planner-1",
            role="planner",
            workspace_root=self.ws,
            lease_seconds=60,
            heartbeat_seconds=5,
            max_steps=10,
            max_attempt_seconds=60,
            sandbox=sandbox.SandboxConfig(mode="unprivileged"),
            safe_repo_roots=[os.path.join(self.tmp.name, "repos")],
            max_plan_size=5,
        )

    def test_planner_loop_triages_global_idea_promotes_project_and_plans_tasks(self):
        idea = service.create_idea(self.conn, self.op, "Tetris game", "browser tetris with tests", scope="project")
        prompts: list[str] = []
        calls = {"n": 0}

        def fake(payload):
            calls["n"] += 1
            text = "\n".join(str(m.get("content") or "") for m in payload.get("messages", []))
            prompts.append(text)
            tool_names = {t.get("function", {}).get("name") for t in (payload.get("tools") or []) if isinstance(t, dict)}
            self.assertIn("finish_task", tool_names)
            self.assertIn("board_split_idea", tool_names)
            project = _extract_json_after(text, "Project JSON:") or {}
            if calls["n"] == 1:
                msg = _tool_call("c1", "board_create_task", {"project_id": project.get("id"), "title": "Implement game loop", "description": "loop", "acceptance_criteria": "loop runs and tests pass", "verification_instructions": "run tests"})
            else:
                msg = _tool_call("c2", "finish_task", {"summary": "Planned Tetris with 1 task (Implement game loop); rationale: minimal playable slice first"})
            return _model_reply(calls["n"], msg)

        rt = agent.AgentRuntime(self.conn, self.planner, self.storage, self._planner_cfg(), proxy_call=fake)
        res = rt.run_once()
        self.assertIsNotNone(res, "planner did not triage the idea")
        detail = service.get_idea_detail(self.conn, idea["id"])
        self.assertEqual((detail["status"], detail["promoted_type"]), ("Promoted", "project"))
        pid = detail["promoted_id"]
        proj = service.get_project(self.conn, pid)
        self.assertEqual(proj["name"], "Tetris game")
        self.assertEqual((proj["autonomy"], proj["merge_requires_approval"]), ("semi_auto", True))
        self.assertEqual((proj["origin_idea"]["type"], proj["origin_idea"]["id"]), ("idea", idea["id"]))
        boards = service.list_boards(self.conn, pid)
        self.assertEqual(len(boards), 1)
        plan_cards = proj["plan_cards"]
        self.assertEqual(len(plan_cards), 1)
        plan_detail = service.get_card_detail(self.conn, plan_cards[0]["id"])
        self.assertEqual(plan_detail["status"], "Pending Review")
        self.assertEqual([a["kind"] for a in plan_detail["attempts"]], ["work"])
        self.assertEqual(plan_detail["attempts"][0]["actor_id"], self.planner["id"])
        self.assertIsNotNone(plan_detail["attempts"][0]["transcript_artifact_id"])
        self.assertIn("Planned Tetris", plan_detail["attempts"][0]["summary"])
        # transcript records the planner tool calls including finish_task
        tr = service.get_attempt_transcript(self.conn, plan_detail["attempts"][0]["id"], self.storage)
        names = [e.get("name") for e in tr["entries"] if e.get("type") == "tool_call"]
        self.assertIn("board_create_task", names)
        self.assertIn("finish_task", names)
        # created task is linked to the plan card with provenance
        cards = service.list_cards(self.conn, board_id=boards[0]["id"], kind="task", limit=50)
        self.assertEqual([c["title"] for c in cards], ["Implement game loop"])
        td = service.get_card_detail(self.conn, cards[0]["id"])
        out_edges = {(e["kind"], e["node"]["type"], e["node"]["id"]) for e in td["edges"]["outgoing"] if e.get("node")}
        self.assertIn(("planned_by", "card", plan_cards[0]["id"]), out_edges)
        # planner prompt carried project + idea context
        self.assertTrue(any("Tetris game" in p for p in prompts))
        self.assertTrue(any("derived_from" in p or "Source idea" in p for p in prompts))

    def test_planner_loop_triages_project_idea_and_splits_into_tasks(self):
        proj, board = self._project("Tetris", autonomy="semi_auto")
        idea = service.create_idea(self.conn, self.op, "add red squares", "red squares look nice", scope="task", project_id=proj["id"], board_id=board["id"])
        prompts: list[str] = []
        calls = {"n": 0}

        def fake(payload):
            calls["n"] += 1
            text = "\n".join(str(m.get("content") or "") for m in payload.get("messages", []))
            prompts.append(text)
            source = _extract_json_after(text, "Source idea for this plan card (turn it into linked tasks with board_split_idea / board_promote_idea):") or {}
            if calls["n"] == 1:
                msg = _tool_call(
                    "s1",
                    "board_split_idea",
                    {
                        "idea_id": source.get("id"),
                        "rationale": "split into rendering + scoring",
                        "tasks": [
                            {"title": "Render red squares", "acceptance_criteria": "red squares visible", "verification_instructions": "run ui test"},
                            {"title": "Score red squares", "acceptance_criteria": "bonus awarded", "verification_instructions": "run unit test"},
                        ],
                    },
                )
            else:
                msg = _tool_call("s2", "finish_task", {"summary": "Split idea add red squares into 2 tasks (Render red squares, Score red squares)"})
            return _model_reply(calls["n"], msg)

        rt = agent.AgentRuntime(self.conn, self.planner, self.storage, self._planner_cfg(), proxy_call=fake)
        res = rt.run_once()
        self.assertIsNotNone(res, "planner did not triage the project idea")
        idea_detail = service.get_idea_detail(self.conn, idea["id"])
        self.assertEqual((idea_detail["status"], idea_detail["promoted_type"]), ("Promoted", "tasks"))
        self.assertEqual(len(idea_detail["plan_cards"]), 1)
        plan_card = idea_detail["plan_cards"][0]
        self.assertEqual(plan_card["kind"], "plan")
        self.assertEqual(plan_card["status"], "Pending Review")
        self.assertEqual([t["title"] for t in idea_detail["promoted_tasks"]], ["Render red squares", "Score red squares"])
        for t in idea_detail["promoted_tasks"]:
            self.assertEqual(t["status"], "Pending")
            td = service.get_card_detail(self.conn, t["id"])
            out_edges = {(e["kind"], e["node"]["type"], e["node"]["id"]) for e in td["edges"]["outgoing"] if e.get("node")}
            self.assertIn(("promoted_from", "idea", idea["id"]), out_edges)
            self.assertIn(("planned_by", "card", plan_card["id"]), out_edges)
        # prompt included the source idea JSON
        self.assertTrue(any("add red squares" in p for p in prompts))
        self.assertTrue(any("Source idea for this plan card" in p for p in prompts))
        # second run does not loop: the idea is Promoted and its plan card exists
        res2 = rt.run_once()
        self.assertIsNone(res2)

    def test_planner_prompt_lists_open_project_ideas_for_project_plan(self):
        proj, board = self._project("OpenIdeaProj", autonomy="semi_auto")
        plan = self._plan_card(proj["id"])
        idea = service.create_idea(self.conn, self.op, "add red squares", "red squares look nice", scope="task", project_id=proj["id"], board_id=board["id"])
        prompts: list[str] = []
        calls = {"n": 0}

        def fake(payload):
            calls["n"] += 1
            prompts.append("\n".join(str(m.get("content") or "") for m in payload.get("messages", [])))
            if calls["n"] == 1:
                msg = _tool_call("o1", "board_promote_idea", {"idea_id": idea["id"], "acceptance_criteria": "red squares render", "verification_instructions": "run tests", "rationale": "actionable"})
            else:
                msg = _tool_call("o2", "finish_task", {"summary": "promoted open idea add red squares"})
            return _model_reply(calls["n"], msg)

        rt = agent.AgentRuntime(self.conn, self.planner, self.storage, self._planner_cfg(), proxy_call=fake)
        res = rt.run_once()
        self.assertIsNotNone(res)
        self.assertTrue(any("Open ideas for this project" in p and "add red squares" in p for p in prompts), prompts[:1])
        self.assertEqual(service.get_idea_detail(self.conn, idea["id"])["promoted_type"], "task")
        plan_detail = service.get_card_detail(self.conn, plan["id"])
        self.assertEqual(plan_detail["status"], "Pending Review")
        tasks = service.list_cards(self.conn, board_id=board["id"], kind="task", limit=50)
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["status"], "Pending")


class IdeaApiAndMigrationTest(SliceABase):
    def test_http_routes_split_plan_and_project_guardrails(self):
        planner_token = service.rotate_actor_token(self.conn, "planner-1")["token"]
        proj, board = self._project("ApiProj", autonomy="semi_auto")
        idea = service.create_idea(self.conn, self.op, "split via api", scope="task", project_id=proj["id"], board_id=board["id"])
        idea2 = service.create_idea(self.conn, self.op, "plan via api", scope="task", project_id=proj["id"], board_id=board["id"])
        srv = server_mod.create_server("127.0.0.1", 0, self.db_path, self.storage, quiet=True, auth_mode="token", agents_cfg={"max_plan_size": 1, "safe_repo_roots": []}, workspace_root=self.ws)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            def call(method, path, body=None, token=planner_token):
                data = json.dumps(body).encode() if body is not None else None
                req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method, headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
                try:
                    with urllib.request.urlopen(req, timeout=10) as r:
                        return r.status, json.loads(r.read().decode())
                except urllib.error.HTTPError as e:
                    return e.code, json.loads(e.read().decode())

            st, body = call("POST", f"/api/ideas/{idea['id']}/split", {"tasks": [{"title": "Only one", "acceptance_criteria": "a", "verification_instructions": "v"}]})
            self.assertEqual(st, 201, body)
            self.assertEqual(len(body["tasks"]), 1)
            # max_plan_size=1 enforced on split
            idea3 = service.create_idea(self.conn, self.op, "too big", scope="task", project_id=proj["id"], board_id=board["id"])
            st, body = call("POST", f"/api/ideas/{idea3['id']}/split", {"tasks": [{"title": "A", "acceptance_criteria": "a", "verification_instructions": "v"}, {"title": "B", "acceptance_criteria": "a", "verification_instructions": "v"}]})
            self.assertEqual(st, 400, body)
            self.assertEqual(body["error"]["code"], "too_many_tasks")
            st, body = call("POST", f"/api/ideas/{idea2['id']}/plan", {})
            self.assertEqual(st, 201, body)
            self.assertEqual(body["plan_card"]["kind"], "plan")
            st, body = call("POST", f"/api/ideas/{idea2['id']}/plan", {})
            self.assertEqual(st, 200, body)
            self.assertFalse(body["created"])
            # planner-created project guardrails via API
            st, body = call("POST", "/api/projects", {"name": "BadApi", "autonomy": "auto"})
            self.assertEqual(st, 403, body)
            self.assertEqual(body["error"]["code"], "forbidden_policy")
            st, body = call("POST", "/api/projects", {"name": "GoodApi", "description": "ok"})
            self.assertEqual(st, 201, body)
            self.assertEqual(body["autonomy"], "semi_auto")
            # builder cannot split
            btoken = service.rotate_actor_token(self.conn, "builder-1")["token"]
            idea4 = service.create_idea(self.conn, self.op, "builder split", scope="task", project_id=proj["id"], board_id=board["id"])
            st, body = call("POST", f"/api/ideas/{idea4['id']}/split", {"tasks": [{"title": "A", "acceptance_criteria": "a", "verification_instructions": "v"}]}, token=btoken)
            self.assertEqual(st, 403, body)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_ideas_table_migration_allows_tasks_promoted_type(self):
        legacy_path = os.path.join(self.tmp.name, "legacy.db")
        conn = sqlite3.connect(legacy_path)
        conn.executescript(
            """
            CREATE TABLE ideas (
              id INTEGER PRIMARY KEY,
              scope TEXT NOT NULL DEFAULT 'task' CHECK (scope IN ('project','task')),
              project_id INTEGER,
              board_id INTEGER,
              parent_card_id INTEGER,
              title TEXT NOT NULL,
              description TEXT NOT NULL DEFAULT '',
              labels TEXT NOT NULL DEFAULT '[]',
              priority INTEGER NOT NULL DEFAULT 0,
              status TEXT NOT NULL DEFAULT 'Open' CHECK (status IN ('Open','Promoted','Dismissed')),
              promoted_type TEXT CHECK (promoted_type IN ('project','task')),
              promoted_id INTEGER,
              created_by INTEGER,
              created_at REAL NOT NULL,
              updated_at REAL NOT NULL
            );
            INSERT INTO ideas (id, scope, title, description, status, created_at, updated_at) VALUES (1, 'task', 'legacy idea', 'kept', 'Open', 1.0, 1.0);
            """
        )
        conn.commit()
        conn.close()
        db.init_db(legacy_path)
        conn = db.connect(legacy_path)
        try:
            row = conn.execute("SELECT * FROM ideas WHERE id=1").fetchone()
            self.assertEqual((row["title"], row["description"], row["status"]), ("legacy idea", "kept", "Open"))
            conn.execute("UPDATE ideas SET promoted_type='tasks' WHERE id=1")
            conn.commit()
            self.assertEqual(conn.execute("SELECT promoted_type FROM ideas WHERE id=1").fetchone()[0], "tasks")
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
