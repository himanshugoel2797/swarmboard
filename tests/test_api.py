from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from swarmboard import db, seed as seed_mod, server, service

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SEED_PATH = os.path.join(REPO_ROOT, "seeds", "seed_tasks.json")


class SwarmboardApiTest(unittest.TestCase):
    auth_mode = "token"

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "test.db")
        self.storage = os.path.join(self.tmp.name, "storage")
        db.init_db(self.db_path)
        self.conn = db.connect(self.db_path)
        self.admin = service.create_actor(self.conn, "operator", "human", "Operator")
        self.worker1 = service.create_actor(self.conn, "worker-1", "agent", "Worker 1")
        self.worker2 = service.create_actor(self.conn, "worker-2", "agent", "Worker 2")
        self.srv = server.create_server(
            "127.0.0.1", 0, self.db_path, self.storage, quiet=True, auth_mode=self.auth_mode
        )
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.conn.close()
        self.tmp.cleanup()

    # -- helpers ----------------------------------------------------------
    def req(self, method: str, path: str, token: str | None = None, json_body=None, data: bytes | None = None, headers=None):
        url = f"http://127.0.0.1:{self.port}{path}"
        hdrs = dict(headers or {})
        if token:
            hdrs["Authorization"] = "Bearer " + token
        body = data
        if json_body is not None:
            body = json.dumps(json_body).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=body, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(request) as resp:
                raw = resp.read()
                ctype = resp.headers.get("Content-Type", "")
                if "application/json" in ctype:
                    return resp.status, json.loads(raw.decode("utf-8"))
                return resp.status, raw
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            ctype = exc.headers.get("Content-Type", "")
            if "application/json" in ctype:
                return exc.code, json.loads(raw.decode("utf-8"))
            return exc.code, raw

    def make_board(self, name="Test Board", token=None):
        status, board = self.req("POST", "/api/boards", token or self.admin["token"], {"name": name, "description": "test"})
        self.assertEqual(status, 201, board)
        return board

    def make_card(self, board_id, title, token=None, **fields):
        payload = {"title": title}
        payload.update(fields)
        status, card = self.req("POST", f"/api/boards/{board_id}/cards", token or self.admin["token"], payload)
        self.assertEqual(status, 201, card)
        return card

    def claim_and_finish(self, card_id: int, token: str, summary: str = "done"):
        status, claim = self.req("POST", f"/api/cards/{card_id}/claim", token, {})
        self.assertEqual(status, 200, claim)
        status, attempt = self.req("POST", f"/api/cards/{card_id}/attempts", token, {"runner": "test", "model": "fake"})
        self.assertEqual(status, 201, attempt)
        status, finished = self.req("POST", f"/api/attempts/{attempt['id']}/finish", token, {"status": "succeeded", "summary": summary})
        self.assertEqual(status, 200, finished)
        return attempt, finished

    # -- tests ------------------------------------------------------------
    def test_health_auth_and_static(self):
        status, body = self.req("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ok")
        status, body = self.req("GET", "/api/boards")
        self.assertEqual(status, 401)
        self.assertEqual(body["error"]["code"], "unauthorized")
        status, body = self.req("GET", "/api/me", self.worker1["token"])
        self.assertEqual(status, 200)
        self.assertEqual(body["handle"], "worker-1")
        self.assertNotIn("token", body)
        status, body = self.req("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"swarmboard", body)
        status, body = self.req("GET", "/app.js")
        self.assertEqual(status, 200)
        # no wildcard CORS header by default
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/api/health") as resp:
            self.assertIsNone(resp.headers.get("Access-Control-Allow-Origin"))

    def test_permissions_and_transitions(self):
        board = self.make_board("Perm")
        card = self.make_card(board["id"], "Owned by admin", status="Ready")
        cid = card["id"]
        # non-creator agent cannot edit unclaimed card
        status, err = self.req("PATCH", f"/api/cards/{cid}", self.worker1["token"], {"description": "hacked"})
        self.assertEqual(status, 403)
        self.assertEqual(err["error"]["code"], "forbidden")
        # agent cannot create Review/Done cards
        status, err = self.req("POST", f"/api/boards/{board['id']}/cards", self.worker1["token"], {"title": "Sneaky", "status": "Review"})
        self.assertEqual(status, 403)
        # worker creates its own card, can edit it, another worker cannot
        own = self.make_card(board["id"], "Worker card", token=self.worker1["token"], status="Ready")
        status, _ = self.req("PATCH", f"/api/cards/{own['id']}", self.worker1["token"], {"description": "mine"})
        self.assertEqual(status, 200)
        status, err = self.req("PATCH", f"/api/cards/{own['id']}", self.worker2["token"], {"description": "not mine"})
        self.assertEqual(status, 403)
        # link permission: other worker cannot link on admin's card; creator/human can
        status, err = self.req("POST", f"/api/cards/{cid}/link", self.worker1["token"], {"to_card_id": own["id"], "kind": "related"})
        self.assertEqual(status, 403)
        status, _ = self.req("POST", f"/api/cards/{cid}/link", self.admin["token"], {"to_card_id": own["id"], "kind": "related"})
        self.assertEqual(status, 201)
        # lease holder can edit; another agent gets 409
        status, _ = self.req("POST", f"/api/cards/{own['id']}/claim", self.worker1["token"], {})
        self.assertEqual(status, 200)
        status, _ = self.req("PATCH", f"/api/cards/{own['id']}", self.worker1["token"], {"description": "updated while claimed"})
        self.assertEqual(status, 200)
        status, err = self.req("PATCH", f"/api/cards/{own['id']}", self.worker2["token"], {"description": "nope"})
        self.assertEqual(status, 409)
        # agent cannot PATCH status Done (verification gate); human override allowed and recorded
        status, err = self.req("PATCH", f"/api/cards/{own['id']}", self.worker1["token"], {"status": "Done"})
        self.assertEqual(status, 403)
        self.assertEqual(err["error"]["code"], "verification_required")
        status, err = self.req("PATCH", f"/api/cards/{own['id']}", self.worker1["token"], {"status": "Backlog"})
        self.assertEqual(status, 409)
        self.assertEqual(err["error"]["code"], "invalid_transition")
        status, updated = self.req("PATCH", f"/api/cards/{own['id']}", self.admin["token"], {"status": "Done"})
        self.assertEqual(status, 200)
        self.assertEqual(updated["status"], "Done")
        status, detail = self.req("GET", f"/api/cards/{own['id']}", self.admin["token"])
        self.assertTrue(any(e["type"] == "state_change" and e["payload"].get("override") for e in detail["events"]))

    def test_boards_cards_comments_and_links(self):
        board = self.make_board("Core")
        self.assertEqual(board["columns"], db.DEFAULT_COLUMNS)
        card = self.make_card(board["id"], "First card", description="hello", labels=["a", "b"], priority=5)
        self.assertEqual(card["status"], "Backlog")
        self.assertEqual(card["labels"], ["a", "b"])
        self.assertEqual(card["priority"], 5)
        status, err = self.req("POST", f"/api/boards/{board['id']}/cards", self.admin["token"], {"title": "Bad", "status": "Nope"})
        self.assertEqual(status, 400)
        self.assertEqual(err["error"]["code"], "invalid_status")
        status, updated = self.req("PATCH", f"/api/cards/{card['id']}", self.admin["token"], {"status": "Ready"})
        self.assertEqual(status, 200)
        self.assertEqual(updated["status"], "Ready")
        status, comment = self.req("POST", f"/api/cards/{card['id']}/comment", self.worker1["token"], {"body": "looks good"})
        self.assertEqual(status, 201)
        self.assertEqual(comment["author"]["handle"], "worker-1")
        other = self.make_card(board["id"], "Second card")
        status, link = self.req("POST", f"/api/cards/{card['id']}/link", self.admin["token"], {"to_card_id": other["id"], "kind": "related"})
        self.assertEqual(status, 201)
        status, detail = self.req("GET", f"/api/cards/{card['id']}", self.admin["token"])
        self.assertEqual(status, 200)
        self.assertEqual(len(detail["comments"]), 1)
        self.assertEqual(len(detail["links"]["outgoing"]), 1)
        self.assertNotIn("outcome", detail)
        self.assertNotIn("claim_token_hash", detail)
        status, err = self.req("POST", f"/api/cards/{card['id']}/link", self.admin["token"], {"to_card_id": card["id"], "kind": "related"})
        self.assertEqual(status, 400)

    def test_claim_heartbeat_release_and_conflict(self):
        board = self.make_board()
        card = self.make_card(board["id"], "Claimable", status="Ready")
        cid = card["id"]
        status, claim = self.req("POST", f"/api/cards/{cid}/claim", self.worker1["token"], {"lease_seconds": 600})
        self.assertEqual(status, 200, claim)
        token = claim["claim_token"]
        self.assertEqual(claim["status"], "In Progress")
        status, err = self.req("POST", f"/api/cards/{cid}/claim", self.worker2["token"], {})
        self.assertEqual(status, 409)
        self.assertEqual(err["error"]["code"], "card_claimed")
        status, err = self.req("POST", f"/api/cards/{cid}/heartbeat", self.worker2["token"], {"claim_token": token})
        self.assertEqual(status, 403)
        status, err = self.req("POST", f"/api/cards/{cid}/heartbeat", self.worker1["token"], {"claim_token": "bogus"})
        self.assertEqual(status, 409)
        status, hb = self.req("POST", f"/api/cards/{cid}/heartbeat", self.worker1["token"], {"claim_token": token, "lease_seconds": 900})
        self.assertEqual(status, 200)
        self.assertGreater(hb["lease_expires_at"], claim["lease_expires_at"])
        status, released = self.req("POST", f"/api/cards/{cid}/release", self.worker1["token"], {"claim_token": token})
        self.assertEqual(status, 200)
        self.assertEqual(released["status"], "Ready")
        self.assertIsNone(released["owner"])
        status, claim2 = self.req("POST", f"/api/cards/{cid}/claim", self.worker1["token"], {"lease_seconds": 600})
        self.assertEqual(status, 200)
        self.conn.execute("UPDATE cards SET lease_expires_at=? WHERE id=?", (db.now() - 10, cid))
        status, claim3 = self.req("POST", f"/api/cards/{cid}/claim", self.worker2["token"], {"lease_seconds": 600})
        self.assertEqual(status, 200, claim3)
        self.assertEqual(claim3["card"]["owner"]["handle"], "worker-2")
        status, err = self.req("POST", f"/api/cards/{cid}/heartbeat", self.worker1["token"], {"claim_token": claim2["claim_token"]})
        self.assertEqual(status, 409)

    def test_dependencies_and_auto_ready(self):
        board = self.make_board()
        a = self.make_card(board["id"], "A", status="Ready")
        b = self.make_card(board["id"], "B", status="Backlog")
        c = self.make_card(board["id"], "C", status="Backlog")
        status, _ = self.req("POST", f"/api/cards/{b['id']}/link", self.admin["token"], {"to_card_id": a["id"], "kind": "needs"})
        self.assertEqual(status, 201)
        status, _ = self.req("POST", f"/api/cards/{c['id']}/link", self.admin["token"], {"to_card_id": b["id"], "kind": "needs"})
        self.assertEqual(status, 201)
        status, err = self.req("POST", f"/api/cards/{a['id']}/link", self.admin["token"], {"to_card_id": c["id"], "kind": "needs"})
        self.assertEqual(status, 400)
        self.assertEqual(err["error"]["code"], "dependency_cycle")
        status, ready = self.req("GET", "/api/cards?ready=1", self.worker1["token"])
        self.assertEqual([x["id"] for x in ready["cards"]], [a["id"]])
        # Complete A via Review + independent verify -> Done; B auto-promotes
        status, _ = self.req("POST", f"/api/cards/{a['id']}/claim", self.worker1["token"], {})
        self.assertEqual(status, 200)
        status, attempt = self.req("POST", f"/api/cards/{a['id']}/attempts", self.worker1["token"], {})
        status, finished = self.req("POST", f"/api/attempts/{attempt['id']}/finish", self.worker1["token"], {"status": "succeeded", "summary": "done"})
        self.assertEqual(status, 200)
        self.assertEqual(finished["card"]["status"], "Review")
        # B still blocked while A is only Review
        status, detail_b = self.req("GET", f"/api/cards/{b['id']}", self.admin["token"])
        self.assertEqual(detail_b["status"], "Backlog")
        status, verified = self.req("POST", f"/api/cards/{a['id']}/verify", self.worker2["token"], {"result": "verified", "evidence": "checked artifacts"})
        self.assertEqual(status, 200, verified)
        self.assertEqual(verified["status"], "Done")
        status, detail_b = self.req("GET", f"/api/cards/{b['id']}", self.admin["token"])
        self.assertEqual(detail_b["status"], "Ready")
        status, ready = self.req("GET", "/api/cards?ready=1", self.worker1["token"])
        self.assertEqual([x["id"] for x in ready["cards"]], [b["id"]])
        status, detail_c = self.req("GET", f"/api/cards/{c['id']}", self.admin["token"])
        self.assertEqual(detail_c["status"], "Backlog")

    def test_attempt_lifecycle_artifacts_and_verification_gate(self):
        board = self.make_board()
        card = self.make_card(board["id"], "Implement flux capacitor", description="needs 1.21 gigawatts", status="Ready")
        cid = card["id"]
        status, err = self.req("POST", f"/api/cards/{cid}/attempts", self.worker1["token"], {"runner": "test", "model": "fake"})
        self.assertEqual(status, 409)
        status, claim = self.req("POST", f"/api/cards/{cid}/claim", self.worker1["token"], {})
        self.assertEqual(status, 200)
        status, attempt = self.req("POST", f"/api/cards/{cid}/attempts", self.worker1["token"], {"runner": "test-runner", "model": "fake-model", "session_id": "sess-123"})
        self.assertEqual(status, 201)
        aid = attempt["id"]
        self.assertEqual(attempt["session_id"], "sess-123")
        status, _ = self.req("POST", f"/api/attempts/{aid}/events", self.worker1["token"], {"type": "model_call", "payload": {"prompt_tokens": 100, "completion_tokens": 25, "cost_usd": 0.01}})
        self.assertEqual(status, 201)
        status, _ = self.req("POST", f"/api/attempts/{aid}/events", self.worker1["token"], {"type": "tool_call", "payload": {"tool": "shell", "cmd": "echo hi"}})
        self.assertEqual(status, 201)
        data = b"hello artifact\n"
        status, artifact = self.req("POST", f"/api/attempts/{aid}/artifacts?filename=notes.txt", self.worker1["token"], data=data, headers={"Content-Type": "text/plain"})
        self.assertEqual(status, 201, artifact)
        self.assertEqual(artifact["sha256"], hashlib.sha256(data).hexdigest())
        transcript = b'{"type":"model_call"}\n{"type":"tool_call"}\n'
        status, tr = self.req("POST", f"/api/attempts/{aid}/transcript", self.worker1["token"], data=transcript)
        self.assertEqual(status, 201, tr)
        status, raw = self.req("GET", f"/api/artifacts/{artifact['id']}/download")
        self.assertEqual(status, 401)
        status, raw = self.req("GET", f"/api/artifacts/{artifact['id']}/download", self.worker2["token"])
        self.assertEqual(status, 200)
        self.assertEqual(raw, data)
        status, res = self.req("GET", "/api/search?q=gigawatts", self.worker1["token"])
        self.assertTrue(any(h["kind"] == "card" and h["card_id"] == cid for h in res["hits"]))
        status, res = self.req("GET", "/api/search?q=notes.txt", self.worker1["token"])
        self.assertTrue(any(h["kind"] == "artifact" for h in res["hits"]))
        # finish rejects outcome/card_status bypass fields
        status, err = self.req("POST", f"/api/attempts/{aid}/finish", self.worker1["token"], {"status": "succeeded", "outcome": "done"})
        self.assertEqual(status, 400)
        self.assertEqual(err["error"]["code"], "invalid_fields")
        status, finished = self.req(
            "POST",
            f"/api/attempts/{aid}/finish",
            self.worker1["token"],
            {"status": "succeeded", "summary": "Flux capacitor built and tested with 1.21 gigawatts."},
        )
        self.assertEqual(status, 200, finished)
        self.assertEqual(finished["attempt"]["status"], "succeeded")
        self.assertEqual(finished["attempt"]["prompt_tokens"], 100)
        self.assertEqual(finished["attempt"]["completion_tokens"], 25)
        self.assertAlmostEqual(finished["attempt"]["cost_usd"], 0.01)
        self.assertEqual(finished["card"]["status"], "Review")
        self.assertNotIn("outcome", finished["card"])
        status, res = self.req("GET", "/api/search?q=gigawatts", self.worker1["token"])
        self.assertTrue(any(h["kind"] == "attempt" for h in res["hits"]))
        status, err = self.req("POST", f"/api/attempts/{aid}/finish", self.worker1["token"], {"status": "succeeded"})
        self.assertEqual(status, 409)
        # self-verification rejected: creator/attempt actor cannot verify
        status, err = self.req("POST", f"/api/cards/{cid}/verify", self.worker1["token"], {"result": "verified", "evidence": "trust me"})
        self.assertEqual(status, 403)
        self.assertEqual(err["error"]["code"], "self_verification")
        status, err = self.req("POST", f"/api/cards/{cid}/verify", self.worker2["token"], {"result": "verified", "evidence": ""})
        self.assertEqual(status, 400)
        # independent verifier -> Done
        status, verified = self.req("POST", f"/api/cards/{cid}/verify", self.worker2["token"], {"result": "verified", "evidence": "ran tests; sha256 matches"})
        self.assertEqual(status, 200, verified)
        self.assertEqual(verified["status"], "Done")
        self.assertEqual(verified["verification"]["result"], "verified")
        self.assertEqual(verified["verification"]["by"]["handle"], "worker-2")
        self.assertEqual(verified["verification"]["note"], "ran tests; sha256 matches")
        status, detail = self.req("GET", f"/api/cards/{cid}", self.admin["token"])
        self.assertEqual(len(detail["attempts"]), 1)
        self.assertEqual(len(detail["artifacts"]), 2)
        self.assertTrue(any(e["type"] == "verified" for e in detail["events"]))
        self.assertIsNone(detail["owner"])
        status, stats = self.req("GET", "/api/stats", self.admin["token"])
        self.assertEqual(stats["tokens"]["prompt"], 100)
        self.assertEqual(stats["artifacts"], 2)

    def test_disputed_verification_returns_to_ready(self):
        board = self.make_board()
        card = self.make_card(board["id"], "Needs rework", status="Ready")
        cid = card["id"]
        attempt, finished = self.claim_and_finish(cid, self.worker1["token"], "first pass")
        self.assertEqual(finished["card"]["status"], "Review")
        status, disputed = self.req("POST", f"/api/cards/{cid}/verify", self.worker2["token"], {"result": "disputed", "evidence": "missing tests"})
        self.assertEqual(status, 200, disputed)
        self.assertEqual(disputed["status"], "Ready")
        self.assertEqual(disputed["verification"]["result"], "disputed")
        # rework and re-verify
        attempt2, finished2 = self.claim_and_finish(cid, self.worker1["token"], "added tests")
        self.assertEqual(finished2["card"]["status"], "Review")
        status, verified = self.req("POST", f"/api/cards/{cid}/verify", self.worker2["token"], {"result": "verified", "evidence": "tests present"})
        self.assertEqual(status, 200)
        self.assertEqual(verified["status"], "Done")
        self.assertEqual(verified["verification"]["result"], "verified")

    def test_stale_attempt_fencing(self):
        board = self.make_board()
        card = self.make_card(board["id"], "Fenced", status="Ready")
        cid = card["id"]
        status, claim_a = self.req("POST", f"/api/cards/{cid}/claim", self.worker1["token"], {"lease_seconds": 600})
        self.assertEqual(status, 200)
        status, attempt_a = self.req("POST", f"/api/cards/{cid}/attempts", self.worker1["token"], {"runner": "a"})
        self.assertEqual(status, 201)
        # A's lease expires and B takes over
        self.conn.execute("UPDATE cards SET lease_expires_at=? WHERE id=?", (db.now() - 10, cid))
        status, claim_b = self.req("POST", f"/api/cards/{cid}/claim", self.worker2["token"], {"lease_seconds": 600})
        self.assertEqual(status, 200, claim_b)
        status, attempt_b = self.req("POST", f"/api/cards/{cid}/attempts", self.worker2["token"], {"runner": "b"})
        self.assertEqual(status, 201)
        # stale A can no longer write events, artifacts, or finish
        status, err = self.req("POST", f"/api/attempts/{attempt_a['id']}/events", self.worker1["token"], {"type": "tool_call", "payload": {}})
        self.assertEqual(status, 409)
        self.assertEqual(err["error"]["code"], "claim_lost")
        status, err = self.req("POST", f"/api/attempts/{attempt_a['id']}/artifacts?filename=x.txt", self.worker1["token"], data=b"x")
        self.assertEqual(status, 409)
        self.assertEqual(err["error"]["code"], "claim_lost")
        status, err = self.req("POST", f"/api/attempts/{attempt_a['id']}/finish", self.worker1["token"], {"status": "succeeded", "summary": "stale"})
        self.assertEqual(status, 409)
        self.assertEqual(err["error"]["code"], "claim_lost")
        status, detail = self.req("GET", f"/api/cards/{cid}", self.admin["token"])
        self.assertEqual(detail["owner"]["handle"], "worker-2")
        self.assertEqual(detail["status"], "In Progress")
        # human can close the orphaned stale attempt without touching B's lease
        status, closed = self.req("POST", f"/api/attempts/{attempt_a['id']}/finish", self.admin["token"], {"status": "cancelled", "summary": "orphaned"})
        self.assertEqual(status, 200, closed)
        self.assertEqual(closed["attempt"]["status"], "cancelled")
        self.assertEqual(closed["card"]["owner"]["handle"], "worker-2")
        self.assertEqual(closed["card"]["status"], "In Progress")
        # B can finish normally
        status, done_b = self.req("POST", f"/api/attempts/{attempt_b['id']}/finish", self.worker2["token"], {"status": "succeeded", "summary": "b done"})
        self.assertEqual(status, 200)
        self.assertEqual(done_b["card"]["status"], "Review")

    def test_claim_enforces_readiness(self):
        board = self.make_board()
        blocker = self.make_card(board["id"], "Blocker", status="Ready")
        blocked = self.make_card(board["id"], "Blocked by deps", status="Ready")
        self.req("POST", f"/api/cards/{blocked['id']}/link", self.admin["token"], {"to_card_id": blocker["id"], "kind": "needs"})
        status, err = self.req("POST", f"/api/cards/{blocked['id']}/claim", self.worker1["token"], {})
        self.assertEqual(status, 409)
        self.assertEqual(err["error"]["code"], "not_ready")
        # Backlog with deps done still needs Ready for non-humans; human may claim
        backlog = self.make_card(board["id"], "Backlog card", status="Backlog")
        status, err = self.req("POST", f"/api/cards/{backlog['id']}/claim", self.worker1["token"], {})
        self.assertEqual(status, 409)
        self.assertEqual(err["error"]["code"], "not_ready")
        status, human_claim = self.req("POST", f"/api/cards/{backlog['id']}/claim", self.admin["token"], {})
        self.assertEqual(status, 200)
        # Review cards cannot be claimed (verify action instead)
        review = self.make_card(board["id"], "Review card", status="Review")
        status, err = self.req("POST", f"/api/cards/{review['id']}/claim", self.worker1["token"], {})
        self.assertEqual(status, 409)
        self.assertEqual(err["error"]["code"], "not_claimable")

    def test_terminal_cards_immutable_and_edit_audit(self):
        board = self.make_board()
        card = self.make_card(board["id"], "Audited card", token=self.worker1["token"], description="v1", status="Ready")
        cid = card["id"]
        # metadata edit by creator is audited with old/new values (description hashed)
        status, edited = self.req("PATCH", f"/api/cards/{cid}", self.worker1["token"], {"description": "v2", "priority": 7})
        self.assertEqual(status, 200)
        status, detail = self.req("GET", f"/api/cards/{cid}", self.admin["token"])
        edit_events = [e for e in detail["events"] if e["type"] == "card_edited"]
        self.assertEqual(len(edit_events), 1)
        changes = edit_events[0]["payload"]["changes"]
        self.assertIn("description", changes)
        self.assertEqual(changes["description"]["from_len"], 2)
        self.assertEqual(changes["description"]["to_len"], 2)
        self.assertEqual(changes["priority"], {"from": 0, "to": 7})
        # creator finishes -> Review; non-human edits blocked in Review
        status, _ = self.req("POST", f"/api/cards/{cid}/claim", self.worker1["token"], {})
        status, attempt = self.req("POST", f"/api/cards/{cid}/attempts", self.worker1["token"], {})
        status, finished = self.req("POST", f"/api/attempts/{attempt['id']}/finish", self.worker1["token"], {"status": "succeeded", "summary": "ok"})
        self.assertEqual(finished["card"]["status"], "Review")
        status, err = self.req("PATCH", f"/api/cards/{cid}", self.worker1["token"], {"title": "changed in review"})
        self.assertEqual(status, 403)
        self.assertEqual(err["error"]["code"], "card_in_review")
        # verify -> Done; creator cannot edit terminal card; human edit logged with override
        status, verified = self.req("POST", f"/api/cards/{cid}/verify", self.worker2["token"], {"result": "verified", "evidence": "ok"})
        self.assertEqual(status, 200)
        status, err = self.req("PATCH", f"/api/cards/{cid}", self.worker1["token"], {"title": "REWRITTEN AFTER VERIFY"})
        self.assertEqual(status, 403)
        self.assertEqual(err["error"]["code"], "card_terminal")
        status, human_edit = self.req("PATCH", f"/api/cards/{cid}", self.admin["token"], {"title": "human fix"})
        self.assertEqual(status, 200)
        status, detail = self.req("GET", f"/api/cards/{cid}", self.admin["token"])
        human_edits = [e for e in detail["events"] if e["type"] == "card_edited" and e["payload"].get("override")]
        self.assertEqual(len(human_edits), 1)
        self.assertEqual(human_edits[0]["payload"]["changes"]["title"], {"from": "Audited card", "to": "human fix"})

    def test_finish_does_not_reopen_human_done(self):
        board = self.make_board()
        card = self.make_card(board["id"], "Human override during attempt", status="Ready")
        cid = card["id"]
        status, _ = self.req("POST", f"/api/cards/{cid}/claim", self.worker1["token"], {})
        status, attempt = self.req("POST", f"/api/cards/{cid}/attempts", self.worker1["token"], {})
        status, _ = self.req("PATCH", f"/api/cards/{cid}", self.admin["token"], {"status": "Done"})
        self.assertEqual(status, 200)
        status, finished = self.req("POST", f"/api/attempts/{attempt['id']}/finish", self.worker1["token"], {"status": "succeeded", "summary": "late"})
        self.assertEqual(status, 200, finished)
        self.assertEqual(finished["card"]["status"], "Done")

    def test_actor_rotation_and_disable(self):
        # agent cannot list/rotate actors
        status, _ = self.req("GET", "/api/actors", self.worker1["token"])
        self.assertEqual(status, 403)
        status, _ = self.req("POST", f"/api/actors/{self.worker1['id']}/rotate", self.worker1["token"], {})
        self.assertEqual(status, 403)
        # human rotates worker-1
        status, rotated = self.req("POST", f"/api/actors/{self.worker1['id']}/rotate", self.admin["token"], {})
        self.assertEqual(status, 200, rotated)
        new_token = rotated["token"]
        status, _ = self.req("GET", "/api/me", self.worker1["token"])
        self.assertEqual(status, 401)
        status, me = self.req("GET", "/api/me", new_token)
        self.assertEqual(status, 200)
        self.assertEqual(me["handle"], "worker-1")
        # disable worker-2
        status, _ = self.req("POST", f"/api/actors/{self.worker2['id']}/disable", self.admin["token"], {})
        self.assertEqual(status, 200)
        status, _ = self.req("GET", "/api/me", self.worker2["token"])
        self.assertEqual(status, 401)

    def test_seed_import(self):
        seed = seed_mod.load_seed(SEED_PATH)
        admin_row = service._get_actor_by_handle(self.conn, "operator")
        summary = seed_mod.import_seed(self.conn, admin_row, seed)
        self.assertEqual(summary["tasks"], 14)
        self.assertEqual(summary["created_main"], 14)
        board_id = summary["board_id"]
        status, board = self.req("GET", f"/api/boards/{board_id}", self.admin["token"])
        self.assertEqual(board["total_cards"], 14)
        status, cards = self.req("GET", f"/api/boards/{board_id}/cards?limit=1000", self.admin["token"])
        by_label = {}
        for c in cards["cards"]:
            for label in c["labels"]:
                if label.startswith("seed:"):
                    by_label[label] = c
        self.assertEqual(len(by_label), 14)
        self.assertEqual(by_label["seed:kanban-core"]["status"], "Review")
        self.assertEqual(by_label["seed:runner-loop"]["status"], "Ready")
        self.assertEqual(by_label["seed:verification-ux"]["status"], "Ready")
        self.assertEqual(by_label["seed:dispatcher-scheduler"]["status"], "Backlog")
        self.assertEqual(by_label["seed:discussion-board"]["status"], "Backlog")
        self.assertNotIn("seed:kanban-core:verify", by_label)
        status, ready = self.req("GET", "/api/cards?ready=1&limit=1000", self.worker1["token"])
        ready_labels = {l for c in ready["cards"] for l in c["labels"] if l.startswith("seed:")}
        self.assertIn("seed:runner-loop", ready_labels)
        self.assertIn("seed:verification-ux", ready_labels)
        self.assertNotIn("seed:dispatcher-scheduler", ready_labels)
        self.assertNotIn("seed:discussion-board", ready_labels)
        self.assertNotIn("seed:kanban-core", ready_labels)
        summary2 = seed_mod.import_seed(self.conn, admin_row, seed)
        self.assertEqual(summary2["created_main"], 0)
        self.assertEqual(summary2["skipped_main"], 14)


class NoAuthModeTest(SwarmboardApiTest):
    auth_mode = "none"

    # override token-based tests that assume bearer auth; only run none-mode specific tests
    def test_health_auth_and_static(self):
        pass

    def test_permissions_and_transitions(self):
        pass

    def test_boards_cards_comments_and_links(self):
        pass

    def test_claim_heartbeat_release_and_conflict(self):
        pass

    def test_dependencies_and_auto_ready(self):
        pass

    def test_attempt_lifecycle_artifacts_and_verification_gate(self):
        pass

    def test_disputed_verification_returns_to_ready(self):
        pass

    def test_actor_rotation_and_disable(self):
        pass

    def test_seed_import(self):
        pass

    def test_stale_attempt_fencing(self):
        pass

    def test_claim_enforces_readiness(self):
        pass

    def test_terminal_cards_immutable_and_edit_audit(self):
        pass

    def test_finish_does_not_reopen_human_done(self):
        pass

    def test_none_auth_identity_header(self):
        # no token: defaults to operator (human)
        status, me = self.req("GET", "/api/me")
        self.assertEqual(status, 200)
        self.assertEqual(me["handle"], "operator")
        # actor header switches attribution
        status, me = self.req("GET", "/api/me", headers={"X-Swarmboard-Actor": "worker-1"})
        self.assertEqual(status, 200)
        self.assertEqual(me["handle"], "worker-1")
        # unknown actor rejected
        status, err = self.req("GET", "/api/me", headers={"X-Swarmboard-Actor": "nobody"})
        self.assertEqual(status, 401)
        self.assertEqual(err["error"]["code"], "unknown_actor")
        # agent via header cannot create actors (human-only)
        status, err = self.req("POST", "/api/actors", headers={"X-Swarmboard-Actor": "worker-1"}, json_body={"handle": "x-1", "kind": "agent"})
        self.assertEqual(status, 403)
        # human default actor can create actors
        status, created = self.req("POST", "/api/actors", json_body={"handle": "new-agent", "kind": "agent"})
        self.assertEqual(status, 201)
        self.assertIn("token", created)


if __name__ == "__main__":
    unittest.main()
