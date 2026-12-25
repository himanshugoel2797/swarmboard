"""End-to-end wiring test: board server + mounted proxy + dispatcher + built-in agent runtime.

Fake OpenAI-compatible upstream scripts a builder (write_file -> finish_task) and a reviewer
(submit_review verified). Verifies the full loop Pending -> In Progress -> Pending Review -> Done
with canonical transcript uploaded and verification evidence recorded.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from swarmboard import db, dispatcher, proxy as proxy_mod, server as server_mod, service


class FakeUpstream(BaseHTTPRequestHandler):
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
        return self._respond(body)

    def _respond(self, body):
        msgs = body.get("messages") or []
        tools = [t.get("function", {}).get("name") for t in (body.get("tools") or []) if isinstance(t, dict)]
        tool_msgs = [m for m in msgs if isinstance(m, dict) and m.get("role") == "tool"]
        is_reviewer = "submit_review" in tools
        if is_reviewer:
            tc = {"id": "call_review", "type": "function", "function": {"name": "submit_review", "arguments": json.dumps({"decision": "verified", "evidence": "checked workspace artifacts and transcript", "summary": "verified by fake reviewer"})}}
            content = "Verifying."
        elif len(tool_msgs) == 0:
            tc = {"id": "call_write", "type": "function", "function": {"name": "write_file", "arguments": json.dumps({"path": "artifacts/response.md", "content": "hello from e2e agent\n"})}}
            content = "Writing artifact."
        elif len(tool_msgs) == 1:
            tc = {"id": "call_finish", "type": "function", "function": {"name": "finish_task", "arguments": json.dumps({"summary": "wrote response.md and finished"})}}
            content = ""
        else:
            tc = None
            content = "done"
        msg = {"role": "assistant", "content": content}
        if tc:
            msg["tool_calls"] = [tc]
        self._json(200, {
            "id": "chatcmpl-e2e",
            "object": "chat.completion",
            "model": "default",
            "choices": [{"index": 0, "message": msg, "finish_reason": "tool_calls" if tc else "stop"}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
        })


class QuietServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        return


class DispatcherE2ETest(unittest.TestCase):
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
            b = service.create_actor(conn, "builder-1", "agent", "Builder 1")
            r = service.create_actor(conn, "reviewer-1", "agent", "Reviewer 1")
            opr = service._get_actor_row(conn, op["id"])
            proj = service.create_project(conn, opr, "E2E Project", repo_path="", test_command="echo ok")
            board = service.create_board(conn, opr, proj["id"], "Main")
            task = service.create_card(conn, opr, board["id"], "E2E task", description="write artifacts/response.md", acceptance_criteria="response.md exists with hello", verification_instructions="check workspace artifact", status="Pending")
            self.card_id = task["id"]
            self.tokens = {"builder-1": b["token"], "reviewer-1": r["token"]}
        finally:
            conn.close()
        self.upstream = QuietServer(("127.0.0.1", 0), FakeUpstream)
        threading.Thread(target=self.upstream.serve_forever, daemon=True).start()
        up_port = self.upstream.server_address[1]

        # server on ephemeral port; we need to know port before building config for dispatcher
        import socket
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        s.close()
        self.cfg = {
            "server": {"host": "127.0.0.1", "port": self.port, "auth_mode": "token"},
            "storage": {"db_path": self.db_path, "storage_dir": self.storage, "workspace_root": self.ws},
            "proxy": {"enabled": True, "upstream_base_url": f"http://127.0.0.1:{up_port}/v1", "upstream_api_key": "upstream-secret", "total_concurrency": 16, "swarm_concurrency": 14, "human_idle_seconds": 0.0, "discovery": {"refresh_seconds": 300}},
            "agents": {"enabled": True, "poll_seconds": 0.1, "lease_seconds": 60, "heartbeat_seconds": 5, "max_attempt_seconds": 60, "workers": [
                {"handle": "builder-1", "role": "builder", "model": "default", "token": self.tokens["builder-1"], "poll_seconds": 0.1},
                {"handle": "reviewer-1", "role": "reviewer", "model": "default", "token": self.tokens["reviewer-1"], "poll_seconds": 0.1},
            ]},
            "sandbox": {"mode": "auto", "allow_weak_fallback": True},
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
        self.srv = server_mod.create_server("127.0.0.1", self.port, self.db_path, self.storage, quiet=True, auth_mode="token", proxy=self.proxy, agents_enabled=True)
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

    def test_full_loop_through_dispatcher(self):
        self.assertIsNotNone(self.agents)
        conn = db.connect(self.db_path)
        try:
            deadline = time.time() + 25
            status = None
            while time.time() < deadline:
                row = service._get_card_row(conn, self.card_id)
                status = row["status"]
                if status == "Done":
                    break
                time.sleep(0.2)
            detail = service.get_card_detail(conn, self.card_id)
            self.assertEqual(status, "Done", f"card did not reach Done; status={status}; attempts={[(a['id'], a['kind'], a['status']) for a in detail['attempts']]}; events={[e['type'] for e in detail['events']][-8:]}")
            kinds = [a["kind"] for a in detail["attempts"]]
            self.assertEqual(kinds, ["work", "review"])
            self.assertEqual(detail["attempts"][0]["status"], "succeeded")
            self.assertEqual(detail["attempts"][1]["status"], "verified")
            self.assertEqual(detail["verifications"][0]["result"], "verified")
            self.assertIn("checked workspace artifacts", detail["verifications"][0]["evidence"])
            # canonical transcript uploaded for builder attempt and validates
            work_attempt = detail["attempts"][0]
            self.assertIsNotNone(work_attempt["transcript_artifact_id"])
            tr = service.get_attempt_transcript(conn, work_attempt["id"], self.storage)
            self.assertGreaterEqual(tr["line_count"], 5)
            types = [e["type"] for e in tr["entries"]]
            self.assertEqual(types[0], "meta")
            self.assertIn("tool_call", types)
            self.assertIn("tool_result", types)
            # builder artifact uploaded (workspace artifacts/ uploaded)
            names = [a["filename"] for a in detail["artifacts"]]
            self.assertIn("response.md", names)
        finally:
            conn.close()



class FakeUpstreamImprovement(FakeUpstream):
    review_calls = 0

    def _respond(self, body):
        tools = [t.get("function", {}).get("name") for t in (body.get("tools") or []) if isinstance(t, dict)]
        if "submit_review" not in tools:
            return super()._respond(body)
        FakeUpstreamImprovement.review_calls += 1
        if FakeUpstreamImprovement.review_calls == 1:
            args = {"decision": "needs_improvement", "evidence": "artifact missing expected content; please update", "summary": "needs improvement"}
        else:
            args = {"decision": "verified", "evidence": "re-checked after improvement; artifact and transcript good", "summary": "verified"}
        tc = {"id": "call_review", "type": "function", "function": {"name": "submit_review", "arguments": json.dumps(args)}}
        msg = {"role": "assistant", "content": "Reviewing.", "tool_calls": [tc]}
        self._json(200, {
            "id": "chatcmpl-improve",
            "object": "chat.completion",
            "model": "default",
            "choices": [{"index": 0, "message": msg, "finish_reason": "tool_calls"}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
        })


class DispatcherImprovementE2ETest(unittest.TestCase):
    def setUp(self):
        FakeUpstreamImprovement.review_calls = 0
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "sb.db")
        self.storage = os.path.join(self.tmp.name, "storage")
        self.ws = os.path.join(self.tmp.name, "ws")
        os.makedirs(self.storage); os.makedirs(self.ws)
        db.init_db(self.db_path)
        conn = db.connect(self.db_path)
        try:
            op = service.create_actor(conn, "operator", "human", "Operator")
            b = service.create_actor(conn, "builder-1", "agent", "Builder 1")
            r1 = service.create_actor(conn, "reviewer-1", "agent", "Reviewer 1")
            r2 = service.create_actor(conn, "reviewer-2", "agent", "Reviewer 2")
            opr = service._get_actor_row(conn, op["id"])
            proj = service.create_project(conn, opr, "E2E Project 2", repo_path="", test_command="echo ok")
            board = service.create_board(conn, opr, proj["id"], "Main")
            task = service.create_card(conn, opr, board["id"], "E2E improvement task", description="write artifacts/response.md", acceptance_criteria="response.md exists", verification_instructions="check artifact", status="Pending")
            self.card_id = task["id"]
            self.tokens = {"builder-1": b["token"], "reviewer-1": r1["token"], "reviewer-2": r2["token"]}
        finally:
            conn.close()
        self.upstream = QuietServer(("127.0.0.1", 0), FakeUpstreamImprovement)
        threading.Thread(target=self.upstream.serve_forever, daemon=True).start()
        up_port = self.upstream.server_address[1]
        import socket
        s = socket.socket(); s.bind(("127.0.0.1", 0)); self.port = s.getsockname()[1]; s.close()
        self.cfg = {
            "server": {"host": "127.0.0.1", "port": self.port, "auth_mode": "token"},
            "storage": {"db_path": self.db_path, "storage_dir": self.storage, "workspace_root": self.ws},
            "proxy": {"enabled": True, "upstream_base_url": f"http://127.0.0.1:{up_port}/v1", "upstream_api_key": "upstream-secret", "total_concurrency": 16, "swarm_concurrency": 14, "human_idle_seconds": 0.0, "discovery": {"refresh_seconds": 300}},
            "agents": {"enabled": True, "poll_seconds": 0.1, "lease_seconds": 60, "heartbeat_seconds": 5, "max_attempt_seconds": 60, "workers": [
                {"handle": "builder-1", "role": "builder", "model": "default", "token": self.tokens["builder-1"], "poll_seconds": 0.1},
                {"handle": "reviewer-1", "role": "reviewer", "model": "default", "token": self.tokens["reviewer-1"], "poll_seconds": 0.1},
                {"handle": "reviewer-2", "role": "reviewer", "model": "default", "token": self.tokens["reviewer-2"], "poll_seconds": 0.1},
            ]},
            "sandbox": {"mode": "auto", "allow_weak_fallback": True},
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
        self.srv = server_mod.create_server("127.0.0.1", self.port, self.db_path, self.storage, quiet=True, auth_mode="token", proxy=self.proxy, agents_enabled=True)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.agents = dispatcher.start_agents(self.cfg, self.paths, proxy=self.proxy)

    def tearDown(self):
        if self.agents is not None:
            self.agents.stop()
        try:
            self.proxy.close()
        except Exception:
            pass
        self.srv.shutdown(); self.srv.server_close()
        self.upstream.shutdown(); self.upstream.server_close()
        self.tmp.cleanup()

    def test_needs_improvement_resume_and_fresh_rereview(self):
        self.assertIsNotNone(self.agents)
        conn = db.connect(self.db_path)
        try:
            deadline = time.time() + 25
            status = None
            while time.time() < deadline:
                status = service._get_card_row(conn, self.card_id)["status"]
                if status == "Done":
                    break
                time.sleep(0.2)
            detail = service.get_card_detail(conn, self.card_id)
            self.assertEqual(status, "Done", f"status={status}; attempts={[(a['id'], a['kind'], a['status']) for a in detail['attempts']]}")
            kinds = [a["kind"] for a in detail["attempts"]]
            self.assertEqual(kinds, ["work", "review", "improvement", "review"])
            self.assertEqual(detail["attempts"][1]["status"], "needs_improvement")
            self.assertEqual(detail["attempts"][2]["status"], "succeeded")
            self.assertEqual(detail["attempts"][3]["status"], "verified")
            # improvement attempt resumed the original builder identity and linked to prior attempt
            self.assertEqual(detail["attempts"][2]["actor_id"], detail["attempts"][0]["actor_id"])
            self.assertEqual(detail["attempts"][2]["parent_attempt_id"], detail["attempts"][0]["id"])
            # fresh re-review by a different reviewer than the first review
            self.assertNotEqual(detail["attempts"][1]["actor_id"], detail["attempts"][3]["actor_id"])
            self.assertEqual([v["result"] for v in detail["verifications"]], ["needs_improvement", "verified"])
            self.assertEqual(FakeUpstreamImprovement.review_calls, 2)
        finally:
            conn.close()


class FakeUpstreamPlanner(BaseHTTPRequestHandler):
    """Fake OpenAI-compatible upstream scripting a planner (epic + 2 tasks + finish), a builder, and a reviewer."""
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
        import re
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n).decode()) if n else {}
        msgs = body.get("messages") or []
        tools = [t.get("function", {}).get("name") for t in (body.get("tools") or []) if isinstance(t, dict)]
        tool_msgs = [m for m in msgs if isinstance(m, dict) and m.get("role") == "tool"]

        def tool_call(name, args):
            return {"role": "assistant", "content": "", "tool_calls": [{"id": f"call_{name}_{len(tool_msgs)}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}

        if "submit_review" in tools:
            msg = tool_call("submit_review", {"decision": "verified", "evidence": "plan tasks exist with criteria and verification; workspace inspected", "summary": "plan verified"})
        elif "board_create_task" in tools:
            # planner: extract project id from the user prompt's Project JSON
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
                msg = tool_call("board_create_epic", {"project_id": pid, "title": "Core gameplay", "description": "Core game loop and controls"})
            elif len(tool_msgs) == 1:
                try:
                    epic_id = json.loads(tool_msgs[-1].get("content") or "{}").get("id")
                except Exception:
                    epic_id = None
                msg = tool_call("board_create_task", {"project_id": pid, "title": "Implement game loop", "description": "Render and update the game loop", "acceptance_criteria": "Game loop runs and unit tests pass", "verification_instructions": "Run tests and check browser output", "parent_card_id": epic_id, "priority": 2})
            elif len(tool_msgs) == 2:
                msg = tool_call("board_create_task", {"project_id": pid, "title": "Add input controls", "description": "Keyboard/touch controls for the car", "acceptance_criteria": "Arrow/touch input moves the car; tests pass", "verification_instructions": "Run tests and browser check on desktop+mobile", "priority": 1})
            else:
                msg = tool_call("finish_task", {"summary": "Planned epic Core gameplay with 2 leaf tasks (Implement game loop, Add input controls)"})
        else:
            # builder: write artifact then finish
            if not tool_msgs:
                msg = tool_call("write_file", {"path": "artifacts/response.md", "content": "hello from builder\n"})
            elif len(tool_msgs) == 1:
                msg = tool_call("finish_task", {"summary": "wrote response.md and finished"})
            else:
                msg = {"role": "assistant", "content": "done"}
        self._json(200, {
            "id": "chatcmpl-planner-e2e",
            "object": "chat.completion",
            "model": "default",
            "choices": [{"index": 0, "message": msg, "finish_reason": "tool_calls" if msg.get("tool_calls") else "stop"}],
            "usage": {"prompt_tokens": 25, "completion_tokens": 12, "total_tokens": 37},
        })


class DispatcherPlannerE2ETest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "sb.db")
        self.storage = os.path.join(self.tmp.name, "storage")
        self.ws = os.path.join(self.tmp.name, "ws")
        os.makedirs(self.storage); os.makedirs(self.ws)
        db.init_db(self.db_path)
        conn = db.connect(self.db_path)
        try:
            op = service.create_actor(conn, "operator", "human", "Operator")
            planner = service.create_actor(conn, "planner-1", "agent", "Planner 1", role="planner")
            rev = service.create_actor(conn, "reviewer-1", "agent", "Reviewer 1")
            bld = service.create_actor(conn, "builder-1", "agent", "Builder 1")
            opr = service._get_actor_row(conn, op["id"])
            proj = service.create_project(conn, opr, "Driving", description="Simple browser based mobile compatible driving game", repo_path="", test_command="pytest")
            board = service.create_board(conn, opr, proj["id"], "Main")
            plan = service.create_plan_request(conn, opr, proj["id"])
            self.project_id = proj["id"]
            self.board_id = board["id"]
            self.plan_card_id = plan["plan_card"]["id"]
            self.tokens = {"planner-1": planner["token"], "reviewer-1": rev["token"], "builder-1": bld["token"]}
        finally:
            conn.close()
        self.upstream = QuietServer(("127.0.0.1", 0), FakeUpstreamPlanner)
        threading.Thread(target=self.upstream.serve_forever, daemon=True).start()
        up_port = self.upstream.server_address[1]
        import socket
        s = socket.socket(); s.bind(("127.0.0.1", 0)); self.port = s.getsockname()[1]; s.close()
        self.cfg = {
            "server": {"host": "127.0.0.1", "port": self.port, "auth_mode": "token"},
            "storage": {"db_path": self.db_path, "storage_dir": self.storage, "workspace_root": self.ws},
            "proxy": {"enabled": True, "upstream_base_url": f"http://127.0.0.1:{up_port}/v1", "upstream_api_key": "upstream-secret", "total_concurrency": 16, "swarm_concurrency": 14, "human_idle_seconds": 0.0, "discovery": {"refresh_seconds": 300}},
            "agents": {"enabled": True, "poll_seconds": 0.1, "lease_seconds": 60, "heartbeat_seconds": 5, "max_attempt_seconds": 60, "workers": [
                {"handle": "planner-1", "role": "planner", "model": "default", "token": self.tokens["planner-1"], "poll_seconds": 0.1},
                {"handle": "reviewer-1", "role": "reviewer", "model": "default", "token": self.tokens["reviewer-1"], "poll_seconds": 0.1},
                {"handle": "builder-1", "role": "builder", "model": "default", "token": self.tokens["builder-1"], "poll_seconds": 0.1},
            ]},
            "sandbox": {"mode": "auto", "allow_weak_fallback": True},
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
        self.srv = server_mod.create_server("127.0.0.1", self.port, self.db_path, self.storage, quiet=True, auth_mode="token", proxy=self.proxy, agents_enabled=True)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.agents = dispatcher.start_agents(self.cfg, self.paths, proxy=self.proxy)

    def tearDown(self):
        if self.agents is not None:
            self.agents.stop()
        try:
            self.proxy.close()
        except Exception:
            pass
        self.srv.shutdown(); self.srv.server_close()
        self.upstream.shutdown(); self.upstream.server_close()
        self.tmp.cleanup()

    def test_planner_turns_plan_card_into_tasks_and_builders_start(self):
        self.assertIsNotNone(self.agents)
        conn = db.connect(self.db_path)
        try:
            deadline = time.time() + 25
            plan_status = None
            tasks = []
            while time.time() < deadline:
                plan_status = service._get_card_row(conn, self.plan_card_id)["status"]
                cards = service.list_cards(conn, board_id=self.board_id, limit=200)
                tasks = [c for c in cards if c["kind"] == "task"]
                building = [c for c in tasks if c["status"] in ("In Progress", "Pending Review", "Done")]
                if plan_status == "Done" and len(tasks) == 2 and building:
                    break
                time.sleep(0.2)
            detail = service.get_card_detail(conn, self.plan_card_id)
            self.assertEqual(plan_status, "Done", f"plan status={plan_status}; attempts={[(a['id'], a['kind'], a['status']) for a in detail['attempts']]}; events={[e['type'] for e in detail['events']][-8:]}")
            self.assertEqual([a["kind"] for a in detail["attempts"]][:2], ["work", "review"])
            self.assertEqual(detail["attempts"][0]["actor_id"], conn.execute("SELECT id FROM actors WHERE handle='planner-1'").fetchone()[0])
            self.assertEqual(detail["verifications"][0]["result"], "verified")
            # planner transcript uploaded & valid
            work = detail["attempts"][0]
            self.assertIsNotNone(work["transcript_artifact_id"])
            tr = service.get_attempt_transcript(conn, work["id"], self.storage)
            tool_names = [e.get("name") for e in tr["entries"] if e.get("type") == "tool_call"]
            self.assertIn("board_create_epic", tool_names)
            self.assertIn("board_create_task", tool_names)
            self.assertIn("finish_task", tool_names)
            # tasks created with acceptance criteria + verification instructions; one under epic
            self.assertEqual(len(tasks), 2)
            for t in tasks:
                self.assertTrue(t["acceptance_criteria"].strip(), t)
                self.assertTrue(t["verification_instructions"].strip(), t)
                self.assertEqual(t["kind"], "task")
            epics = [c for c in service.list_cards(conn, board_id=self.board_id, kind="epic", limit=50)]
            self.assertEqual(len(epics), 1)
            self.assertTrue(any(t["parent_card_id"] == epics[0]["id"] for t in tasks))
            # builder-1 claimed one planned task and is building it (Pending Review or beyond)
            self.assertTrue(any(t["status"] in ("In Progress", "Pending Review", "Done") for t in tasks), [t["status"] for t in tasks])
            # project plan status reflects planned
            pdetail = service.get_project(conn, self.project_id)
            self.assertEqual(pdetail["plan_status"], "planned")
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
