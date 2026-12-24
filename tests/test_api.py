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
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "test.db")
        self.storage = os.path.join(self.tmp.name, "storage")
        db.init_db(self.db_path)
        self.conn = db.connect(self.db_path)
        self.admin = service.create_actor(self.conn, "operator", "human", "Operator")
        self.worker1 = service.create_actor(self.conn, "worker-1", "agent", "Worker 1")
        self.worker2 = service.create_actor(self.conn, "worker-2", "agent", "Worker 2")
        self.srv = server.create_server("127.0.0.1", 0, self.db_path, self.storage, quiet=True)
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
        self.assertIn(b"function", body)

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
        self.assertIn("events", detail)
        self.assertNotIn("claim_token_hash", detail)
        # invalid link kind / self link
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
        # other worker cannot claim
        status, err = self.req("POST", f"/api/cards/{cid}/claim", self.worker2["token"], {})
        self.assertEqual(status, 409)
        self.assertEqual(err["error"]["code"], "card_claimed")
        # wrong token rejected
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
        # expired lease can be taken over by another worker
        status, claim2 = self.req("POST", f"/api/cards/{cid}/claim", self.worker1["token"], {"lease_seconds": 600})
        self.assertEqual(status, 200)
        self.conn.execute("UPDATE cards SET lease_expires_at=? WHERE id=?", (db.now() - 10, cid))
        status, claim3 = self.req("POST", f"/api/cards/{cid}/claim", self.worker2["token"], {"lease_seconds": 600})
        self.assertEqual(status, 200, claim3)
        self.assertEqual(claim3["card"]["owner"]["handle"], "worker-2")
        # old worker heartbeat after takeover fails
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
        # cycle rejected
        status, err = self.req("POST", f"/api/cards/{a['id']}/link", self.admin["token"], {"to_card_id": c["id"], "kind": "needs"})
        self.assertEqual(status, 400)
        self.assertEqual(err["error"]["code"], "dependency_cycle")
        status, ready = self.req("GET", "/api/cards?ready=1", self.worker1["token"])
        self.assertEqual(status, 200)
        self.assertEqual([x["id"] for x in ready["cards"]], [a["id"]])
        # claim A -> not in ready queue
        status, _ = self.req("POST", f"/api/cards/{a['id']}/claim", self.worker1["token"], {})
        self.assertEqual(status, 200)
        status, ready = self.req("GET", "/api/cards?ready=1", self.worker1["token"])
        self.assertEqual(ready["cards"], [])
        # complete A -> B auto-promoted to Ready
        status, _ = self.req("PATCH", f"/api/cards/{a['id']}", self.admin["token"], {"status": "Done"})
        self.assertEqual(status, 200)
        status, detail_b = self.req("GET", f"/api/cards/{b['id']}", self.admin["token"])
        self.assertEqual(detail_b["status"], "Ready")
        status, ready = self.req("GET", "/api/cards?ready=1", self.worker1["token"])
        self.assertEqual([x["id"] for x in ready["cards"]], [b["id"]])
        status, detail_c = self.req("GET", f"/api/cards/{c['id']}", self.admin["token"])
        self.assertEqual(detail_c["status"], "Backlog")

    def test_attempt_lifecycle_artifacts_transcript_and_search(self):
        board = self.make_board()
        card = self.make_card(board["id"], "Implement flux capacitor", description="needs 1.21 gigawatts", status="Ready")
        cid = card["id"]
        # cannot start attempt before claim
        status, err = self.req("POST", f"/api/cards/{cid}/attempts", self.worker1["token"], {"runner": "test", "model": "fake"})
        self.assertEqual(status, 409)
        self.assertEqual(err["error"]["code"], "not_claimed")
        status, claim = self.req("POST", f"/api/cards/{cid}/claim", self.worker1["token"], {})
        self.assertEqual(status, 200)
        status, attempt = self.req("POST", f"/api/cards/{cid}/attempts", self.worker1["token"], {"runner": "test-runner", "model": "fake-model"})
        self.assertEqual(status, 201)
        aid = attempt["id"]
        # events + token aggregation
        status, ev = self.req("POST", f"/api/attempts/{aid}/events", self.worker1["token"], {"type": "model_call", "payload": {"prompt_tokens": 100, "completion_tokens": 25, "cost_usd": 0.01}})
        self.assertEqual(status, 201)
        status, ev = self.req("POST", f"/api/attempts/{aid}/events", self.worker1["token"], {"type": "tool_call", "payload": {"tool": "shell", "cmd": "echo hi"}})
        self.assertEqual(status, 201)
        # artifact raw upload
        data = b"hello artifact\n"
        status, artifact = self.req(
            "POST",
            f"/api/attempts/{aid}/artifacts?filename=notes.txt",
            self.worker1["token"],
            data=data,
            headers={"Content-Type": "text/plain"},
        )
        self.assertEqual(status, 201, artifact)
        self.assertEqual(artifact["sha256"], hashlib.sha256(data).hexdigest())
        self.assertEqual(artifact["size_bytes"], len(data))
        # transcript upload
        transcript = b'{"type":"model_call"}\n{"type":"tool_call"}\n'
        status, tr = self.req("POST", f"/api/attempts/{aid}/transcript", self.worker1["token"], data=transcript)
        self.assertEqual(status, 201, tr)
        self.assertEqual(tr["kind"], "transcript")
        # download requires auth, returns bytes
        status, raw = self.req("GET", f"/api/artifacts/{artifact['id']}/download")
        self.assertEqual(status, 401)
        status, raw = self.req("GET", f"/api/artifacts/{artifact['id']}/download", self.worker2["token"])
        self.assertEqual(status, 200)
        self.assertEqual(raw, data)
        # search before finish finds card/artifact/comment
        status, res = self.req("GET", "/api/search?q=gigawatts", self.worker1["token"])
        self.assertEqual(status, 200)
        self.assertTrue(any(h["kind"] == "card" and h["card_id"] == cid for h in res["hits"]))
        status, res = self.req("GET", "/api/search?q=notes.txt", self.worker1["token"])
        self.assertTrue(any(h["kind"] == "artifact" for h in res["hits"]))
        # finish -> Review, summary searchable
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
        self.assertEqual(finished["card"]["outcome"], None)
        status, res = self.req("GET", "/api/search?q=gigawatts", self.worker1["token"])
        self.assertTrue(any(h["kind"] == "attempt" for h in res["hits"]))
        # second finish rejected
        status, err = self.req("POST", f"/api/attempts/{aid}/finish", self.worker1["token"], {"status": "succeeded"})
        self.assertEqual(status, 409)
        # card detail includes attempts/artifacts/events
        status, detail = self.req("GET", f"/api/cards/{cid}", self.admin["token"])
        self.assertEqual(len(detail["attempts"]), 1)
        self.assertEqual(len(detail["artifacts"]), 2)
        self.assertTrue(any(e["type"] == "attempt_finished" for e in detail["events"]))
        self.assertIsNone(detail["owner"])
        # stats
        status, stats = self.req("GET", "/api/stats", self.admin["token"])
        self.assertEqual(status, 200)
        self.assertEqual(stats["tokens"]["prompt"], 100)
        self.assertEqual(stats["artifacts"], 2)

    def test_finish_done_promotes_dependents(self):
        board = self.make_board()
        a = self.make_card(board["id"], "Blocker", status="Ready")
        b = self.make_card(board["id"], "Dependent", status="Backlog")
        self.req("POST", f"/api/cards/{b['id']}/link", self.admin["token"], {"to_card_id": a["id"], "kind": "needs"})
        status, _ = self.req("POST", f"/api/cards/{a['id']}/claim", self.worker1["token"], {})
        status, attempt = self.req("POST", f"/api/cards/{a['id']}/attempts", self.worker1["token"], {})
        status, finished = self.req("POST", f"/api/attempts/{attempt['id']}/finish", self.worker1["token"], {"status": "succeeded", "outcome": "done", "summary": "done"})
        self.assertEqual(status, 200)
        self.assertEqual(finished["card"]["status"], "Done")
        self.assertEqual(finished["card"]["outcome"], "done")
        status, detail_b = self.req("GET", f"/api/cards/{b['id']}", self.admin["token"])
        self.assertEqual(detail_b["status"], "Ready")

    def test_seed_import(self):
        seed = seed_mod.load_seed(SEED_PATH)
        admin_row = service._get_actor_by_handle(self.conn, "operator")
        summary = seed_mod.import_seed(self.conn, admin_row, seed)
        self.assertEqual(summary["tasks"], 15)
        self.assertEqual(summary["created_main"], 15)
        self.assertEqual(summary["created_verify"], 15)
        board_id = summary["board_id"]
        status, board = self.req("GET", f"/api/boards/{board_id}", self.admin["token"])
        self.assertEqual(board["total_cards"], 30)
        # task 1 done, its verification child ready
        status, cards = self.req("GET", f"/api/boards/{board_id}/cards?limit=1000", self.admin["token"])
        by_label = {}
        for c in cards["cards"]:
            for label in c["labels"]:
                if label.startswith("seed:"):
                    by_label[label] = c
        core = by_label["seed:kanban-core"]
        self.assertEqual(core["status"], "Done")
        self.assertEqual(core["outcome"], "done")
        core_verify = by_label["seed:kanban-core:verify"]
        self.assertEqual(core_verify["status"], "Ready")
        self.assertEqual(core_verify["parent_card_id"], core["id"])
        # discussion-board is ready (depends on done kanban-core); rag-context-packs is Backlog (needs blocked deps)
        self.assertEqual(by_label["seed:discussion-board"]["status"], "Ready")
        self.assertEqual(by_label["seed:rag-context-packs"]["status"], "Backlog")
        # verification children exist for every main card and are linked needs + review_of
        for task in seed["tasks"]:
            main = by_label[f"seed:{task['key']}"]
            verify = by_label[f"seed:{task['key']}:verify"]
            self.assertEqual(verify["parent_card_id"], main["id"])
            status, detail = self.req("GET", f"/api/cards/{verify['id']}", self.admin["token"])
            kinds = {(l["kind"], l["card_id"]) for l in detail["links"]["outgoing"]}
            self.assertIn(("needs", main["id"]), kinds)
            self.assertIn(("review_of", main["id"]), kinds)
        # ready queue includes verification of task 1 and unblocked tasks, excludes blocked ones
        status, ready = self.req("GET", "/api/cards?ready=1&limit=1000", self.worker1["token"])
        ready_ids = {c["id"] for c in ready["cards"]}
        self.assertIn(core_verify["id"], ready_ids)
        self.assertIn(by_label["seed:discussion-board"]["id"], ready_ids)
        self.assertIn(by_label["seed:agent-client-cli"]["id"], ready_ids)
        self.assertNotIn(by_label["seed:rag-context-packs"]["id"], ready_ids)
        # idempotent re-import creates nothing new
        summary2 = seed_mod.import_seed(self.conn, admin_row, seed)
        self.assertEqual(summary2["created_main"], 0)
        self.assertEqual(summary2["created_verify"], 0)
        self.assertEqual(summary2["skipped_main"], 15)
        self.assertEqual(summary2["skipped_verify"], 15)


if __name__ == "__main__":
    unittest.main()
