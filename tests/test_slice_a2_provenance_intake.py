"""Slice A2 tests: idea split/derived-task provenance fields (card detail + integrations)
and a live-like dispatcher e2e flow for planner autonomous idea intake."""

from __future__ import annotations

import json
import os
import socket
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from swarmboard import db, dispatcher, proxy as proxy_mod, sandbox, server as server_mod, service, tools


class ProvenanceFieldsTest(unittest.TestCase):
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
        self.planner = service._get_actor_row(self.conn, service.create_actor(self.conn, "planner-1", "agent", role="planner")["id"])
        self.b1 = service._get_actor_row(self.conn, service.create_actor(self.conn, "builder-1", "agent")["id"])
        self.r1 = service._get_actor_row(self.conn, service.create_actor(self.conn, "reviewer-1", "agent")["id"])

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_card_detail_source_idea_siblings_and_idea_lineage_from_plan(self):
        # project promoted from a new-project idea -> plan card derived_from idea; planner tasks inherit idea lineage
        idea = service.create_idea(self.conn, self.op, "Tetris game", "browser tetris", scope="project")
        promoted = service.promote_idea(self.conn, self.op, idea["id"], target="project", project_fields={"name": "Tetris"}, request_plan=True)
        proj, board, plan_card = promoted["project"], promoted["board"], promoted["plan_card"]
        reg = tools.ToolRegistry(self.conn, self.planner, self.ws, role="planner", sandbox_config=sandbox.SandboxConfig(mode="unprivileged"), source_card_id=plan_card["id"])
        ok, out = reg.execute("board_create_task", {"project_id": proj["id"], "title": "Game loop", "acceptance_criteria": "loop runs", "verification_instructions": "run tests"})
        self.assertTrue(ok, out)
        task = json.loads(out)
        td = service.get_card_detail(self.conn, task["id"])
        self.assertEqual(td["source_idea"]["id"], idea["id"])
        self.assertEqual(td["source_idea"]["title"], "Tetris game")
        self.assertTrue(td["idea_split"])
        self.assertIn(plan_card["id"], {s["id"] for s in td["idea_siblings"]})
        # lineage summary field (idea, siblings, plan_cards, split)
        self.assertEqual(td["lineage"]["idea"]["id"], idea["id"])
        self.assertEqual({s["id"] for s in td["lineage"]["siblings"]}, {plan_card["id"]})
        self.assertEqual([p["id"] for p in td["lineage"]["plan_cards"]], [plan_card["id"]])
        self.assertTrue(td["lineage"]["split"])
        self.assertIn(("derived_from", "idea", idea["id"]), {(e["kind"], e["node"]["type"], e["node"]["id"]) for e in td["edges"]["outgoing"] if e.get("node")})
        pd = service.get_card_detail(self.conn, plan_card["id"])
        self.assertEqual(pd["source_idea"]["id"], idea["id"])
        # idea detail lists the derived task as well
        idd = service.get_idea_detail(self.conn, idea["id"])
        self.assertEqual({t["id"] for t in idd["promoted_tasks"]}, {task["id"]})
        # project-scoped idea split -> each split task sees the source idea and its sibling tasks
        idea2 = service.create_idea(self.conn, self.op, "add red squares", scope="task", project_id=proj["id"], board_id=board["id"])
        res = service.split_idea(self.conn, self.planner, idea2["id"], [
            {"title": "Render red", "acceptance_criteria": "visible", "verification_instructions": "ui test"},
            {"title": "Score red", "acceptance_criteria": "bonus", "verification_instructions": "unit test"},
        ], rationale="two parts")
        t1, t2 = res["tasks"]
        d1 = service.get_card_detail(self.conn, t1["id"])
        d2 = service.get_card_detail(self.conn, t2["id"])
        self.assertEqual(d1["source_idea"]["id"], idea2["id"])
        self.assertEqual(d1["source_idea"]["promoted_type"], "tasks")
        self.assertTrue(d1["idea_split"])
        self.assertEqual({s["id"] for s in d1["idea_siblings"]}, {t2["id"]})
        self.assertEqual({s["id"] for s in d2["idea_siblings"]}, {t1["id"]})
        self.assertEqual([s["title"] for s in d1["idea_siblings"]], ["Score red"])
        self.assertEqual(d1["lineage"]["idea"]["id"], idea2["id"])
        self.assertEqual({s["id"] for s in d1["lineage"]["siblings"]}, {t2["id"]})
        self.assertEqual(d1["lineage"]["plan_cards"], [])
        self.assertTrue(d1["lineage"]["split"])
        # an ordinary card created manually has no source idea / siblings
        manual = service.create_card(self.conn, self.op, board["id"], "Manual task", acceptance_criteria="a", verification_instructions="v", status="Pending")
        md = service.get_card_detail(self.conn, manual["id"])
        self.assertIsNone(md["source_idea"])
        self.assertEqual(md["idea_siblings"], [])
        self.assertFalse(md["idea_split"])
        self.assertEqual(md["lineage"], {"idea": None, "siblings": [], "plan_cards": [], "split": False})

    def test_integration_listing_carries_source_or_origin_idea_and_title(self):
        idea = service.create_idea(self.conn, self.op, "Origin idea", scope="project")
        promoted = service.promote_idea(self.conn, self.op, idea["id"], target="project", project_fields={"name": "ProvProj"}, request_plan=True)
        proj, board, plan_card = promoted["project"], promoted["board"], promoted["plan_card"]
        # task derived from an idea split
        idea2 = service.create_idea(self.conn, self.op, "split idea", scope="task", project_id=proj["id"], board_id=board["id"])
        split = service.split_idea(self.conn, self.op, idea2["id"], [
            {"title": "Derived task", "acceptance_criteria": "a", "verification_instructions": "v"},
        ], source_card_id=plan_card["id"])
        derived = split["tasks"][0]
        manual = service.create_card(self.conn, self.op, board["id"], "Manual task", acceptance_criteria="a", verification_instructions="v", status="Pending")

        def verify(card_id: int) -> None:
            cl = service.claim_card(self.conn, self.b1, card_id, session_id="b-sess")
            service.finish_attempt(self.conn, self.b1, cl["attempt"]["id"], "succeeded", summary="built")
            rv = service.claim_review(self.conn, self.r1, card_id, session_id="r-sess")
            service.finish_attempt(self.conn, self.r1, rv["attempt"]["id"], "verified", evidence="tests pass", summary="verified")

        verify(derived["id"])
        verify(manual["id"])
        integs = service.list_integrations(self.conn, project_id=proj["id"], limit=50)
        self.assertEqual(len(integs), 2)
        by_card = {ig["card_id"]: ig for ig in integs}
        ig_derived = by_card[derived["id"]]
        self.assertEqual(ig_derived["card_title"], "Derived task")
        self.assertEqual(ig_derived["source_idea"]["id"], idea2["id"])
        self.assertIsNone(ig_derived["origin_idea"])
        ig_manual = by_card[manual["id"]]
        self.assertEqual(ig_manual["card_title"], "Manual task")
        self.assertIsNone(ig_manual["source_idea"])
        self.assertEqual(ig_manual["origin_idea"]["id"], idea["id"])
        # single-integration endpoint carries the same provenance context
        got = service.get_integration(self.conn, ig_derived["id"])
        self.assertEqual(got["source_idea"]["id"], idea2["id"])
        self.assertEqual(got["card_title"], "Derived task")


class FakePlannerIntakeUpstream(BaseHTTPRequestHandler):
    """Fake OpenAI-compatible upstream scripting planner (task + finish), builder (artifact + finish) and reviewer (verified)."""
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        return

    def _json(self, status, obj):
        data = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path.endswith("/models"):
            self._json(200, {"data": [{"id": "default", "context_length": 100000, "max_output_tokens": 4096, "architecture": {"input_modalities": ["text"]}, "supported_parameters": ["tools"]}]})
            return
        self._json(404, {"error": {"message": "not found"}})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n).decode()) if n else {}
        msgs = body.get("messages") or []
        tools = [t.get("function", {}).get("name") for t in (body.get("tools") or []) if isinstance(t, dict)]
        tool_msgs = [m for m in msgs if isinstance(m, dict) and m.get("role") == "tool"]

        def tool_call(name, args, idx):
            return {"role": "assistant", "content": "", "tool_calls": [{"id": f"call_{name}_{idx}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}

        if "submit_review" in tools:
            msg = tool_call("submit_review", {"decision": "verified", "evidence": "plan/task verified against criteria; tests inspected", "summary": "verified by fake reviewer"}, len(tool_msgs))
        elif "board_create_task" in tools:
            text = "\n".join(str(m.get("content") or "") for m in msgs if isinstance(m, dict))
            pid = None
            marker = "Project JSON:"
            if marker in text:
                sub = text[text.find(marker) + len(marker):].lstrip()
                try:
                    obj, _ = json.JSONDecoder().raw_decode(sub)
                    pid = obj.get("id")
                except Exception:
                    pid = None
            if not tool_msgs:
                msg = tool_call("board_create_task", {"project_id": pid, "title": "Implement game loop", "description": "render and update the loop", "acceptance_criteria": "loop runs and tests pass", "verification_instructions": "run tests and inspect output"}, 0)
            else:
                msg = tool_call("finish_task", {"summary": "Planned Tetris with 1 task (Implement game loop); rationale: minimal playable slice first"}, len(tool_msgs))
        else:
            if not tool_msgs:
                msg = tool_call("write_file", {"path": "artifacts/response.md", "content": "hello from auto-intake builder\n"}, 0)
            elif len(tool_msgs) == 1:
                msg = tool_call("finish_task", {"summary": "wrote response.md and finished"}, 1)
            else:
                msg = {"role": "assistant", "content": "done"}
        self._json(200, {
            "id": "chatcmpl-a2-intake",
            "object": "chat.completion",
            "model": "default",
            "choices": [{"index": 0, "message": msg, "finish_reason": "tool_calls" if msg.get("tool_calls") else "stop"}],
            "usage": {"prompt_tokens": 25, "completion_tokens": 12, "total_tokens": 37},
        })


class QuietServer(ThreadingHTTPServer):
    def log_message(self, *args):
        return


class PlannerIntakeDispatcherE2ETest(unittest.TestCase):
    """Live-like flow: Open idea in the global inbox -> planner worker auto-promotes it to project+board+plan card
    -> planner plans -> fresh reviewer verifies plan -> builder builds -> fresh reviewer verifies task
    -> pending integration, with idea provenance carried end to end."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "sb.db")
        self.storage = os.path.join(self.tmp.name, "storage")
        self.ws = os.path.join(self.tmp.name, "ws")
        os.makedirs(self.storage)
        os.makedirs(self.ws)
        db.init_db(self.db_path)
        conn = db.connect(self.db_path)
        try:
            op = service.create_actor(conn, "operator", "human", "Operator")
            planner = service.create_actor(conn, "planner-1", "agent", "Planner 1", role="planner")
            rev = service.create_actor(conn, "reviewer-1", "agent", "Reviewer 1")
            bld = service.create_actor(conn, "builder-1", "agent", "Builder 1")
            opr = service._get_actor_row(conn, op["id"])
            self.idea = service.create_idea(conn, opr, "Tetris game", "browser tetris with tests", scope="project")
            self.tokens = {"planner-1": planner["token"], "reviewer-1": rev["token"], "builder-1": bld["token"]}
        finally:
            conn.close()
        self.upstream = QuietServer(("127.0.0.1", 0), FakePlannerIntakeUpstream)
        threading.Thread(target=self.upstream.serve_forever, daemon=True).start()
        up_port = self.upstream.server_address[1]
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        s.close()
        self.cfg = {
            "server": {"host": "127.0.0.1", "port": self.port, "auth_mode": "token"},
            "storage": {"db_path": self.db_path, "storage_dir": self.storage, "workspace_root": self.ws},
            "proxy": {"enabled": True, "upstream_base_url": f"http://127.0.0.1:{up_port}/v1", "upstream_api_key": "upstream-secret", "total_concurrency": 16, "swarm_concurrency": 14, "human_idle_seconds": 0.0, "discovery": {"refresh_seconds": 300}},
            "agents": {"enabled": True, "poll_seconds": 0.1, "lease_seconds": 60, "heartbeat_seconds": 5, "max_attempt_seconds": 60, "max_plan_size": 10, "planner_auto_intake": True, "workers": [
                {"handle": "planner-1", "role": "planner", "model": "default", "token": self.tokens["planner-1"], "poll_seconds": 0.1},
                {"handle": "reviewer-1", "role": "reviewer", "model": "default", "token": self.tokens["reviewer-1"], "poll_seconds": 0.1},
                {"handle": "builder-1", "role": "builder", "model": "default", "token": self.tokens["builder-1"], "poll_seconds": 0.1},
            ]},
            "sandbox": {"mode": "unprivileged", "allow_weak_fallback": True},
        }
        self.paths = {"db_path": self.db_path, "storage_dir": self.storage, "workspace_root": self.ws}

        def auth(token):
            c = db.connect(self.db_path)
            try:
                try:
                    return service.authenticate(c, token)
                except service.ApiError:
                    return None
            finally:
                c.close()

        self.proxy = proxy_mod.build_proxy(self.cfg, auth, auth_mode="token")
        self.srv = server_mod.create_server("127.0.0.1", self.port, self.db_path, self.storage, quiet=True, auth_mode="token", proxy=self.proxy, agents_enabled=True, agents_cfg=self.cfg["agents"], workspace_root=self.ws)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.agents = dispatcher.start_agents(self.cfg, self.paths, proxy=self.proxy)

    def tearDown(self):
        if self.agents is not None:
            self.agents.stop()
        try:
            self.proxy.close()
        except Exception:
            pass
        self.srv.shutdown()
        self.srv.server_close()
        self.upstream.shutdown()
        self.upstream.server_close()
        self.tmp.cleanup()

    def test_open_idea_auto_promoted_planned_built_verified_with_provenance(self):
        self.assertIsNotNone(self.agents)
        conn = db.connect(self.db_path)
        try:
            deadline = time.time() + 40
            idea_detail = None
            task = None
            plan_card = None
            integrations: list[dict] = []
            while time.time() < deadline:
                idea_detail = service.get_idea_detail(conn, self.idea["id"])
                if idea_detail["status"] == "Promoted" and idea_detail.get("promoted_type") == "project":
                    pid = idea_detail["promoted_id"]
                    proj = service.get_project(conn, pid)
                    if proj["plan_cards"]:
                        plan_card = service.get_card_detail(conn, proj["plan_cards"][0]["id"])
                        boards = service.list_boards(conn, pid)
                        if boards:
                            tasks = service.list_cards(conn, board_id=boards[0]["id"], kind="task", limit=50)
                            if tasks:
                                task = service.get_card_detail(conn, tasks[0]["id"])
                    integrations = service.list_integrations(conn, limit=50)
                if plan_card and plan_card["status"] == "Done" and task and task["status"] == "Done" and integrations:
                    break
                time.sleep(0.2)
            self.assertIsNotNone(idea_detail)
            self.assertEqual((idea_detail["status"], idea_detail["promoted_type"]), ("Promoted", "project"))
            pid = idea_detail["promoted_id"]
            proj = service.get_project(conn, pid)
            self.assertEqual(proj["name"], "Tetris game")
            self.assertEqual((proj["autonomy"], proj["plan_requires_approval"], proj["merge_requires_approval"]), ("semi_auto", False, True))
            self.assertEqual((proj["origin_idea"]["type"], proj["origin_idea"]["id"]), ("idea", self.idea["id"]))
            self.assertIsNotNone(plan_card, "plan card was not created/verified")
            self.assertEqual(plan_card["status"], "Done", f"plan attempts={[(a['kind'], a['status'], a.get('error')) for a in plan_card['attempts']]}")
            self.assertEqual([a["kind"] for a in plan_card["attempts"]], ["work", "review"])
            self.assertEqual(plan_card["source_idea"]["id"], self.idea["id"])
            self.assertEqual(plan_card["verifications"][0]["result"], "verified")
            self.assertIsNotNone(task, "planned task was not built/verified")
            self.assertEqual(task["status"], "Done", f"task attempts={[(a['kind'], a['status'], a.get('error')) for a in task['attempts']]}")
            self.assertEqual(task["title"], "Implement game loop")
            self.assertEqual(task["source_idea"]["id"], self.idea["id"])
            self.assertTrue(task["idea_split"])
            out_edges = {(e["kind"], e["node"]["type"], e["node"]["id"]) for e in task["edges"]["outgoing"] if e.get("node")}
            self.assertIn(("planned_by", "card", plan_card["id"]), out_edges)
            self.assertIn(("derived_from", "idea", self.idea["id"]), out_edges)
            # idea detail shows the derived task
            idea_detail = service.get_idea_detail(conn, self.idea["id"])
            self.assertIn(task["id"], {t["id"] for t in idea_detail["promoted_tasks"]})
            # verified task produced a pending integration (semi_auto: human approval required) with idea provenance
            integrations = service.list_integrations(conn, project_id=pid, limit=50)
            task_integs = [ig for ig in integrations if ig["card_id"] == task["id"]]
            self.assertEqual(len(task_integs), 1, integrations)
            ig = task_integs[0]
            self.assertEqual((ig["card_id"], ig["status"], ig["policy"]), (task["id"], "pending", "human_approval"))
            self.assertEqual(ig["card_title"], "Implement game loop")
            self.assertEqual(ig["source_idea"]["id"], self.idea["id"])
            self.assertIsNone(ig["origin_idea"])
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
