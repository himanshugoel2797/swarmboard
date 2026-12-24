"""HTTP API v7 tests: auth, full lifecycle over HTTP, transcript viewer, artifacts, graph, search, UI assets, proxy mount."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from swarmboard import db, server as server_mod, service


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "t.db")
        self.storage = os.path.join(self.tmp.name, "storage")
        db.init_db(self.db_path)
        conn = db.connect(self.db_path)
        self.op = service.create_actor(conn, "operator", "human", "Operator")
        self.b1 = service.create_actor(conn, "builder-1", "agent")
        self.b2 = service.create_actor(conn, "builder-2", "agent")
        self.r1 = service.create_actor(conn, "reviewer-1", "agent")
        self.r2 = service.create_actor(conn, "reviewer-2", "agent")
        conn.close()
        self.srv = server_mod.create_server("127.0.0.1", 0, self.db_path, self.storage, quiet=True, auth_mode="token")
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()

    def call(self, method, path, body=None, token=None, raw=None, headers=None):
        h = dict(headers or {})
        if token:
            h["Authorization"] = "Bearer " + token
        data = None
        if raw is not None:
            data = raw
        elif body is not None:
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(req) as resp:
                ct = resp.headers.get("Content-Type", "")
                payload = resp.read()
                return resp.status, (json.loads(payload) if "json" in ct else payload)
        except urllib.error.HTTPError as e:
            raw_body = e.read()
            try:
                return e.code, json.loads(raw_body)
            except ValueError:
                return e.code, raw_body

    def test_public_endpoints_and_auth(self):
        st, health = self.call("GET", "/healthz")
        self.assertEqual(st, 200)
        self.assertEqual(health["schema_version"], 7)
        st, meta = self.call("GET", "/api/meta")
        self.assertEqual(st, 200)
        self.assertIn("Pending Review", meta["statuses"])
        self.assertEqual(self.call("GET", "/api/projects")[0], 401)
        self.assertEqual(self.call("GET", "/api/whoami", token="bad")[0], 401)
        st, who = self.call("GET", "/api/whoami", token=self.op["token"])
        self.assertEqual((st, who["handle"], who["kind"]), (200, "operator", "human"))
        # UI assets served
        for path in ("/", "/static/app.js", "/static/styles.css"):
            st, body = self.call("GET", path)
            self.assertEqual(st, 200, path)
            self.assertGreater(len(body), 100)

    def test_full_lifecycle_over_http(self):
        op, b1, b2, r1, r2 = self.op["token"], self.b1["token"], self.b2["token"], self.r1["token"], self.r2["token"]
        st, proj = self.call("POST", "/api/projects", {"name": "Demo", "repo_path": "/tmp/demo", "test_command": "pytest", "protected_paths": ["tests/"]}, token=op)
        self.assertEqual(st, 201)
        st, board = self.call("POST", f"/api/projects/{proj['id']}/boards", {"name": "Main", "wip_limits": {"In Progress": 2}}, token=op)
        self.assertEqual(st, 201)
        st, epic = self.call("POST", f"/api/boards/{board['id']}/cards", {"title": "Epic", "kind": "epic"}, token=op)
        st, task = self.call("POST", f"/api/boards/{board['id']}/cards", {"title": "Build thing", "parent_card_id": epic["id"], "acceptance_criteria": "works", "verification_instructions": "run tests", "status": "Pending"}, token=op)
        self.assertEqual(st, 201)
        self.assertTrue(task["is_claimable"])
        # agent cannot create Pending or approve
        st, err = self.call("POST", f"/api/boards/{board['id']}/cards", {"title": "x", "status": "Pending"}, token=b1)
        self.assertEqual(st, 403)
        # claim -> upload transcript + artifact -> finish
        st, claim = self.call("POST", f"/api/cards/{task['id']}/claim", {"session_id": "sess-b2"}, token=b2)
        self.assertEqual(st, 200)
        att = claim["attempt"]["id"]
        tr = "\n".join(json.dumps(e) for e in [
            {"type": "meta", "schema_version": 1, "producer": "test", "harness": "builtin", "model": "default", "session_id": "sess-b2", "card_id": task["id"], "attempt_id": att},
            {"type": "message", "role": "user", "content": "Build thing"},
            {"type": "tool_call", "id": "c1", "name": "shell", "arguments": {"cmd": "pytest"}},
            {"type": "tool_result", "tool_call_id": "c1", "ok": True, "output": "1 passed"},
            {"type": "message", "role": "assistant", "content": "done"},
            {"type": "result", "result": {"summary": "built", "prompt_tokens": 100, "completion_tokens": 20}},
        ]) + "\n"
        st, art = self.call("POST", f"/api/attempts/{att}/transcript", raw=tr.encode(), token=b2, headers={"Content-Type": "application/x-ndjson"})
        self.assertEqual(st, 201)
        self.assertEqual(art["line_count"], 6)
        st, ev = self.call("POST", f"/api/attempts/{att}/events", {"type": "model_call", "payload": {"prompt_tokens": 100, "completion_tokens": 20, "cost_usd": 0.01}}, token=b2)
        self.assertEqual(st, 201)
        st, att_info = self.call("GET", f"/api/attempts/{att}", token=b2)
        self.assertEqual(att_info["prompt_tokens"], 100)
        st, fin = self.call("POST", f"/api/attempts/{att}/finish", {"status": "succeeded", "summary": "built it"}, token=b2)
        self.assertEqual((st, fin["card"]["status"]), (200, "Pending Review"))
        # builder cannot claim review
        st, err = self.call("POST", f"/api/cards/{task['id']}/claim-review", {}, token=b2)
        self.assertEqual((st, err["error"]["code"]), (403, "not_fresh_reviewer"))
        # reviewer 1 -> needs improvement
        st, rv = self.call("POST", f"/api/cards/{task['id']}/claim-review", {"session_id": "rev-1"}, token=r1)
        self.assertEqual(st, 200)
        ratt = rv["attempt"]["id"]
        st, err = self.call("POST", f"/api/attempts/{ratt}/finish", {"status": "verified"}, token=r1)
        self.assertEqual((st, err["error"]["code"]), (400, "missing_evidence"))
        st, ni = self.call("POST", f"/api/attempts/{ratt}/finish", {"status": "needs_improvement", "evidence": "edge case test_x fails", "summary": "fix test_x"}, token=r1)
        self.assertEqual((st, ni["card"]["status"]), (200, "Needs Improvement"))
        # builder 1 cannot resume; builder 2 (original) resumes
        st, err = self.call("POST", f"/api/cards/{task['id']}/claim-improvement", {}, token=b1)
        self.assertEqual((st, err["error"]["code"]), (403, "not_builder"))
        st, imp = self.call("POST", f"/api/cards/{task['id']}/claim-improvement", {}, token=b2)
        self.assertEqual(st, 200)
        self.assertEqual(imp["attempt"]["session_id"], "sess-b2")
        self.assertEqual(imp["attempt"]["parent_attempt_id"], att)
        st, _ = self.call("POST", f"/api/attempts/{imp['attempt']['id']}/finish", {"status": "succeeded", "summary": "fixed"}, token=b2)
        self.assertEqual(st, 200)
        # re-review by same reviewer blocked, fresh reviewer 2 verifies
        st, err = self.call("POST", f"/api/cards/{task['id']}/claim-review", {}, token=r1)
        self.assertEqual((st, err["error"]["code"]), (403, "not_fresh_reviewer"))
        st, rv2 = self.call("POST", f"/api/cards/{task['id']}/claim-review", {}, token=r2)
        st, done = self.call("POST", f"/api/attempts/{rv2['attempt']['id']}/finish", {"status": "verified", "evidence": "pytest -q: 1 passed; transcript shows fix", "summary": "verified"}, token=r2)
        self.assertEqual((st, done["card"]["status"], done["verification"]["result"]), (200, "Done", "verified"))
        # transcript viewer
        st, trview = self.call("GET", f"/api/attempts/{att}/transcript", token=op)
        self.assertEqual(st, 200)
        self.assertEqual(trview["line_count"], 6)
        self.assertEqual(trview["entries"][1]["role"], "user")
        # detail + rollup
        st, detail = self.call("GET", f"/api/cards/{task['id']}", token=op)
        self.assertEqual(len(detail["attempts"]), 4)
        self.assertEqual(len(detail["verifications"]), 2)
        self.assertEqual(detail["project"]["name"], "Demo")
        st, epic_detail = self.call("GET", f"/api/cards/{epic['id']}", token=op)
        self.assertEqual(epic_detail["status"], "Done")
        # stats + events + search + graph
        st, stats = self.call("GET", "/api/stats", token=op)
        self.assertEqual(stats["verifications"], {"verified": 1, "needs_improvement": 1})
        self.assertEqual(stats["cards_by_status"]["Done"], 2)
        st, evs = self.call("GET", "/api/events?limit=100", token=op)
        self.assertGreater(len(evs["events"]), 5)
        st, res = self.call("GET", "/api/search?q=Build", token=op)
        self.assertGreaterEqual(res["total"], 1)
        st, g = self.call("GET", f"/api/graph/neighborhood?root_type=card&root_id={task['id']}&depth=1", token=op)
        self.assertGreater(g["count"], 1)

    def test_artifacts_comments_links_and_human_override(self):
        op, b1, b2 = self.op["token"], self.b1["token"], self.b2["token"]
        st, proj = self.call("POST", "/api/projects", {"name": "P"}, token=op)
        st, board = self.call("POST", f"/api/projects/{proj['id']}/boards", {"name": "B"}, token=op)
        st, task = self.call("POST", f"/api/boards/{board['id']}/cards", {"title": "T", "acceptance_criteria": "a", "verification_instructions": "v", "status": "Pending"}, token=op)
        st, claim = self.call("POST", f"/api/cards/{task['id']}/claim", {}, token=b2)
        att = claim["attempt"]["id"]
        st, art = self.call("POST", f"/api/attempts/{att}/artifacts", raw=b"log line\n", token=b2, headers={"X-Filename": "run.log", "X-Content-Type": "text/plain", "X-Artifact-Kind": "log"})
        self.assertEqual(st, 201)
        st, dl = self.call("GET", f"/api/artifacts/{art['id']}/download", token=op)
        self.assertEqual((st, dl), (200, b"log line\n"))
        st, _ = self.call("POST", f"/api/attempts/{att}/finish", {"status": "failed", "summary": "oops", "error": "boom"}, token=b2)
        self.assertEqual(st, 200)
        st, card = self.call("GET", f"/api/cards/{task['id']}", token=op)
        self.assertEqual(card["status"], "Pending")
        # comments + threaded reply
        st, c1 = self.call("POST", f"/api/cards/{task['id']}/comments", {"body": "top comment"}, token=op)
        st, c2 = self.call("POST", f"/api/cards/{task['id']}/comments", {"body": "reply", "reply_to": c1["id"]}, token=b1)
        self.assertEqual(st, 201)
        self.assertEqual(c2["reply_to"], c1["id"])
        # links + delete
        st, task2 = self.call("POST", f"/api/boards/{board['id']}/cards", {"title": "T2", "acceptance_criteria": "a", "verification_instructions": "v", "status": "Pending"}, token=op)
        st, link = self.call("POST", f"/api/cards/{task['id']}/links", {"to_card_id": task2["id"], "kind": "related"}, token=op)
        self.assertEqual(st, 201)
        st, _ = self.call("DELETE", f"/api/cards/{task['id']}/links/{link['id']}", token=op)
        self.assertEqual(st, 200)
        # override requires reason + human
        st, err = self.call("POST", f"/api/cards/{task['id']}/override", {"status": "Cancelled", "reason": ""}, token=op)
        self.assertEqual((st, err["error"]["code"]), (400, "missing_reason"))
        st, err = self.call("POST", f"/api/cards/{task['id']}/override", {"status": "Cancelled", "reason": "x"}, token=b1)
        self.assertEqual(st, 403)
        st, ov = self.call("POST", f"/api/cards/{task['id']}/override", {"status": "Cancelled", "reason": "duplicate"}, token=op)
        self.assertEqual((st, ov["status"]), (200, "Cancelled"))
        # agent cannot rotate tokens / create actors
        st, _ = self.call("POST", "/api/actors", {"handle": "evil"}, token=b1)
        self.assertEqual(st, 403)
        st, created = self.call("POST", "/api/actors", {"handle": "builder-9", "kind": "agent"}, token=op)
        self.assertEqual(st, 201)
        st, rotated = self.call("POST", f"/api/actors/{created['id']}/rotate-token", {}, token=op)
        self.assertEqual(st, 200)
        self.assertNotEqual(rotated["token"], created["token"])
        self.assertEqual(self.call("GET", "/api/whoami", token=created["token"])[0], 401)

    def test_ideas_and_promotion_over_http(self):
        op, b1 = self.op["token"], self.b1["token"]
        # agent captures a new-project idea
        st, idea = self.call("POST", "/api/ideas", {"title": "Let's build a tetris game", "description": "vague", "scope": "project"}, token=b1)
        self.assertEqual((st, idea["scope"], idea["status"]), (201, "project", "Open"))
        # agent cannot promote
        st, err = self.call("POST", f"/api/ideas/{idea['id']}/promote", {"target": "project", "project_fields": {"name": "Tetris"}}, token=b1)
        self.assertEqual(st, 403)
        # human promotes -> project + board + plan card
        st, prom = self.call("POST", f"/api/ideas/{idea['id']}/promote", {"target": "project", "project_fields": {"name": "Tetris", "description": "game", "test_command": "pytest"}, "request_plan": True}, token=op)
        self.assertEqual(st, 201)
        self.assertEqual(prom["idea"]["status"], "Promoted")
        self.assertEqual(prom["project"]["name"], "Tetris")
        self.assertEqual((prom["plan_card"]["kind"], prom["plan_card"]["status"]), ("plan", "Pending"))
        pid, bid = prom["project"]["id"], prom["board"]["id"]
        # project detail shows plan requested
        st, pdetail = self.call("GET", f"/api/projects/{pid}", token=op)
        self.assertEqual((st, pdetail["plan_status"]), (200, "requested"))
        # plan endpoint idempotent while active plan exists
        st, again = self.call("POST", f"/api/projects/{pid}/plan", {}, token=op)
        self.assertEqual((st, again["created"]), (200, False))
        # task idea + comments + promote by planner actor
        st, created_planner = self.call("POST", "/api/actors", {"handle": "planner-9", "kind": "agent", "role": "planner"}, token=op)
        self.assertEqual((st, created_planner["role"]), (201, "planner"))
        ptok = created_planner["token"]
        st, tidea = self.call("POST", "/api/ideas", {"title": "Add red squares", "description": "red squares on tetrominoes", "scope": "task", "project_id": pid}, token=b1)
        self.assertEqual(st, 201)
        st, c1 = self.call("POST", f"/api/ideas/{tidea['id']}/comments", {"body": "good idea"}, token=b1)
        self.assertEqual(st, 201)
        st, c2 = self.call("POST", f"/api/ideas/{tidea['id']}/comments", {"body": "reply", "reply_to": c1["id"]}, token=op)
        self.assertEqual((st, c2["reply_to"]), (201, c1["id"]))
        st, detail = self.call("GET", f"/api/ideas/{tidea['id']}", token=op)
        self.assertEqual((st, len(detail["comments"])), (200, 2))
        st, promt = self.call("POST", f"/api/ideas/{tidea['id']}/promote", {"target": "task", "acceptance_criteria": "red squares visible", "verification_instructions": "check rendering test"}, token=ptok)
        self.assertEqual(st, 201)
        self.assertEqual(promt["task"]["status"], "Pending")
        self.assertEqual(promt["task"]["kind"], "task")
        st, board_cards = self.call("GET", f"/api/boards/{bid}/cards", token=op)
        kinds = [c["kind"] for c in board_cards["cards"]]
        self.assertIn("plan", kinds)
        self.assertIn("task", kinds)
        # planner can create epic + Pending task; builder cannot
        st, epic = self.call("POST", f"/api/boards/{bid}/cards", {"title": "Gameplay epic", "kind": "epic"}, token=ptok)
        self.assertEqual(st, 201)
        st, err = self.call("POST", f"/api/boards/{bid}/cards", {"title": "Nope", "kind": "epic"}, token=b1)
        self.assertEqual(st, 403)
        # list ideas filters + dismiss
        st, ideas = self.call("GET", f"/api/ideas?project_id={pid}&status=Open", token=op)
        self.assertEqual(len(ideas["ideas"]), 0)
        st, newp = self.call("GET", f"/api/ideas?include_new_projects=1&project_id={pid}&scope=project", token=op)
        self.assertEqual(len(newp["ideas"]), 1)
        st, idea2 = self.call("POST", "/api/ideas", {"title": "temp idea", "scope": "task", "project_id": pid}, token=b1)
        st, dis = self.call("POST", f"/api/ideas/{idea2['id']}/dismiss", {"reason": "no"}, token=b1)
        self.assertEqual((st, dis["status"]), (200, "Dismissed"))
        # project plan endpoint requires human/planner
        st, err = self.call("POST", f"/api/projects/{pid}/plan", {}, token=b1)
        self.assertEqual(st, 403)

    def test_demo_data_endpoint_and_invalid_inputs(self):
        st, out = self.call("POST", "/api/demo", {}, token=self.op["token"])
        self.assertEqual(st, 201)
        self.assertTrue(out["created"])
        st, err = self.call("POST", "/api/boards/999/cards", {"title": "x"}, token=self.op["token"])
        self.assertEqual(st, 404)
        st, err = self.call("POST", "/api/projects", {"name": ""}, token=self.op["token"])
        self.assertEqual(st, 400)
        st, err = self.call("PATCH", "/api/cards/1", {"status": "Done"}, token=self.op["token"])
        self.assertEqual(st, 400)
        st, err = self.call("POST", "/api/cards/1/claim", {"lease_seconds": 1}, token=self.b1["token"])
        self.assertEqual(st, 400)

    def test_proxy_facade_status_mount(self):
        class FakeSrv:
            def status(self):
                return {"service": "swarmboard-proxy", "active_human": 1, "active_swarm": 3, "swarm_concurrency": 14, "total_concurrency": 16, "swarm_paused": True}
        class FakeProxy:
            def __init__(self):
                self.srv = FakeSrv()
            def handle_request(self, handler, method, path, query):
                if path == "/api/proxy/status" and method == "GET":
                    handler._send_json(200, self.srv.status())
                    return True
                return False
        self.srv.proxy = FakeProxy()
        st, body = self.call("GET", "/api/proxy/status", token=self.op["token"])
        self.assertEqual(st, 200)
        self.assertEqual(body["active_swarm"], 3)
        self.assertTrue(body["swarm_paused"])
        st, meta = self.call("GET", "/api/meta")
        self.assertTrue(meta["proxy_enabled"])


if __name__ == "__main__":
    unittest.main()
