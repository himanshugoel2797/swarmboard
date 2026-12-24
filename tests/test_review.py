from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from swarmboard import db, server, service


class _WebhookCapture(BaseHTTPRequestHandler):
    received: list[dict] = []

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(length)
        try:
            type(self).received.append(json.loads(raw.decode("utf-8")))
        except ValueError:
            pass
        self.send_response(204)
        self.end_headers()

    def log_message(self, *args):  # silence
        return


class ReviewWorkflowTest(unittest.TestCase):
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
        self.worker3 = service.create_actor(self.conn, "worker-3", "agent", "Worker 3")
        _WebhookCapture.received = []
        self.webhook_srv = ThreadingHTTPServer(("127.0.0.1", 0), _WebhookCapture)
        self.webhook_port = self.webhook_srv.server_address[1]
        self.webhook_thread = threading.Thread(target=self.webhook_srv.serve_forever, daemon=True)
        self.webhook_thread.start()
        self.srv = server.create_server(
            "127.0.0.1",
            0,
            self.db_path,
            self.storage,
            quiet=True,
            auth_mode=self.auth_mode,
            notify_webhook=f"http://127.0.0.1:{self.webhook_port}/hook",
        )
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.webhook_srv.shutdown()
        self.webhook_srv.server_close()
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

    def make_board(self, name="Test Board"):
        status, board = self.req("POST", "/api/boards", self.admin["token"], {"name": name})
        self.assertEqual(status, 201, board)
        return board

    def make_card(self, board_id, title, token=None, **fields):
        payload = {"title": title, "status": "Ready"}
        payload.update(fields)
        status, card = self.req("POST", f"/api/boards/{board_id}/cards", token or self.admin["token"], payload)
        self.assertEqual(status, 201, card)
        return card

    def claim_and_finish(self, card_id: int, token: str, summary: str = "done", artifact: bytes | None = None):
        status, claim = self.req("POST", f"/api/cards/{card_id}/claim", token, {})
        self.assertEqual(status, 200, claim)
        status, attempt = self.req("POST", f"/api/cards/{card_id}/attempts", token, {"runner": "test", "model": "fake"})
        self.assertEqual(status, 201, attempt)
        if artifact is not None:
            status, art = self.req(
                "POST",
                f"/api/attempts/{attempt['id']}/artifacts?filename=notes.txt&kind=file",
                token,
                data=artifact,
                headers={"Content-Type": "text/plain"},
            )
            self.assertEqual(status, 201, art)
            status, tr = self.req(
                "POST",
                f"/api/attempts/{attempt['id']}/transcript?filename=attempt.jsonl",
                token,
                data=b'{"type":"stdout","line":"ok"}\n',
                headers={"Content-Type": "application/x-ndjson"},
            )
            self.assertEqual(status, 201, tr)
        status, finished = self.req("POST", f"/api/attempts/{attempt['id']}/finish", token, {"status": "succeeded", "summary": summary})
        self.assertEqual(status, 200, finished)
        return attempt, finished

    # -- tests ------------------------------------------------------------
    def test_review_queue_context_and_filters(self):
        board = self.make_board()
        board2 = self.make_board("Other Board")
        c1 = self.make_card(board["id"], "First review card", labels=["backend"])
        c2 = self.make_card(board["id"], "Second review card", labels=["frontend"])
        self.claim_and_finish(c1["id"], self.worker1["token"], summary="implemented feature", artifact=b"artifact bytes")
        self.claim_and_finish(c2["id"], self.worker2["token"], summary="frontend done")

        status, res = self.req("GET", "/api/review", self.admin["token"])
        self.assertEqual(status, 200, res)
        self.assertEqual(res["count"], 2)
        first, second = res["cards"]
        self.assertEqual(first["id"], c1["id"])
        self.assertEqual(second["id"], c2["id"])
        self.assertEqual(first["creator"]["handle"], "operator")
        self.assertEqual([a["handle"] for a in first["attempt_authors"]], ["worker-1"])
        eligible = {a["handle"] for a in first["eligible_reviewers"]}
        self.assertIn("worker-2", eligible)
        self.assertIn("worker-3", eligible)
        self.assertNotIn("worker-1", eligible)
        self.assertNotIn("operator", eligible)
        self.assertIsNone(first["assigned_reviewer"])
        self.assertGreaterEqual(first["time_in_review_seconds"], 0.0)
        self.assertEqual(len(first["artifacts"]), 2)
        self.assertEqual(len(first["transcripts"]), 1)
        self.assertEqual(first["transcripts"][0]["kind"], "transcript")
        self.assertTrue(first["transcripts"][0]["download_url"].endswith("/download"))

        status, filtered = self.req("GET", f"/api/review?board={board2['id']}", self.admin["token"])
        self.assertEqual(status, 200)
        self.assertEqual(filtered["count"], 0)
        status, filtered = self.req("GET", "/api/review?label=backend", self.admin["token"])
        self.assertEqual(status, 200)
        self.assertEqual([c["id"] for c in filtered["cards"]], [c1["id"]])

    def test_reviewer_assignment_notification_and_eligibility(self):
        board = self.make_board()
        card = self.make_card(board["id"], "Assigned review card", labels=["reviewer:worker-2"])
        _attempt, finished = self.claim_and_finish(card["id"], self.worker1["token"])
        self.assertEqual(finished["card"]["status"], "Review")
        req_info = finished.get("review_requested") or {}
        self.assertEqual(req_info.get("assigned_reviewer"), "worker-2")
        self.assertIn("worker-3", req_info.get("eligible_reviewers", []))
        self.assertNotIn("worker-1", req_info.get("eligible_reviewers", []))
        # webhook delivered best-effort
        self.assertEqual(len(_WebhookCapture.received), 1)
        hook = _WebhookCapture.received[0]
        self.assertEqual(hook.get("event"), "review_requested")
        self.assertEqual(hook.get("card_id"), card["id"])
        self.assertEqual(hook.get("assigned_reviewer"), "worker-2")

        status, review = self.req("GET", "/api/review", self.admin["token"])
        self.assertEqual(status, 200)
        self.assertEqual(review["cards"][0]["assigned_reviewer"]["handle"], "worker-2")
        self.assertEqual(review["cards"][0]["id"], card["id"])

        # Non-assigned actor is rejected; assigned actor can verify.
        status, body = self.req("POST", f"/api/cards/{card['id']}/verify", self.worker3["token"], {"result": "verified", "evidence": "looks good"})
        self.assertEqual(status, 403, body)
        self.assertEqual(body["error"]["code"], "not_assigned_reviewer")
        status, body = self.req("POST", f"/api/cards/{card['id']}/verify", self.worker2["token"], {"result": "verified", "evidence": "looks good"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["status"], "Done")

        # A reviewer label naming the creator/attempt author is ignored (fallback to unassigned eligible pool).
        card2 = self.make_card(board["id"], "Self-labelled review card", token=self.worker1["token"], labels=["reviewer:worker-1"])
        _a2, finished2 = self.claim_and_finish(card2["id"], self.worker1["token"])
        req2 = finished2.get("review_requested") or {}
        self.assertIsNone(req2.get("assigned_reviewer"))
        self.assertNotIn("worker-1", req2.get("eligible_reviewers", []))
        status, body = self.req("POST", f"/api/cards/{card2['id']}/verify", self.worker3["token"], {"result": "verified", "evidence": "independent check"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["status"], "Done")

    def test_disputed_flow_rework_note_and_stats(self):
        board = self.make_board()
        c1 = self.make_card(board["id"], "Disputed card")
        self.claim_and_finish(c1["id"], self.worker1["token"])
        # self-verification still rejected
        status, body = self.req("POST", f"/api/cards/{c1['id']}/verify", self.worker1["token"], {"result": "verified", "evidence": "trust me"})
        self.assertEqual(status, 403, body)
        self.assertEqual(body["error"]["code"], "self_verification")
        status, body = self.req("POST", f"/api/cards/{c1['id']}/verify", self.worker2["token"], {"result": "disputed", "evidence": "missing tests for edge case"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["status"], "Ready")
        self.assertEqual(body["verification"]["result"], "disputed")
        self.assertIsNone(body["assigned_reviewer"])

        status, detail = self.req("GET", f"/api/cards/{c1['id']}", self.admin["token"])
        self.assertEqual(status, 200)
        dispute_comments = [cm for cm in detail["comments"] if cm["body"].startswith("DISPUTED:")]
        self.assertEqual(len(dispute_comments), 1)
        self.assertIn("missing tests for edge case", dispute_comments[0]["body"])
        self.assertEqual(dispute_comments[0]["author"]["handle"], "worker-2")
        event_types = [ev["type"] for ev in detail["events"]]
        self.assertIn("disputed", event_types)

        # Disputed card is back in the Ready queue, not the review queue.
        status, review = self.req("GET", "/api/review", self.admin["token"])
        self.assertEqual(status, 200)
        self.assertEqual([c["id"] for c in review["cards"]], [])

        # Verified card increments verified stats.
        c2 = self.make_card(board["id"], "Verified card")
        self.claim_and_finish(c2["id"], self.worker1["token"])
        status, body = self.req("POST", f"/api/cards/{c2['id']}/verify", self.worker2["token"], {"result": "verified", "evidence": "all checks pass"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["status"], "Done")
        status, stats = self.req("GET", "/api/stats", self.admin["token"])
        self.assertEqual(status, 200)
        ver = stats["verification"]
        self.assertEqual(ver["verified"], 1)
        self.assertEqual(ver["disputed"], 1)
        self.assertEqual(ver["total"], 2)
        self.assertEqual(ver["in_review"], 0)
        self.assertAlmostEqual(ver["pass_rate"], 0.5)
        self.assertAlmostEqual(ver["dispute_rate"], 0.5)

        # A card left in Review shows up in in_review + avg_time_in_review_seconds.
        c3 = self.make_card(board["id"], "Pending review card")
        self.claim_and_finish(c3["id"], self.worker1["token"])
        status, stats = self.req("GET", "/api/stats", self.admin["token"])
        self.assertEqual(status, 200)
        self.assertEqual(stats["verification"]["in_review"], 1)
        self.assertIsNotNone(stats["verification"]["avg_time_in_review_seconds"])

    def test_client_review_helper(self):
        from swarmboard.client import SwarmboardClient

        board = self.make_board()
        card = self.make_card(board["id"], "Client review card")
        self.claim_and_finish(card["id"], self.worker1["token"])
        client = SwarmboardClient(url=f"http://127.0.0.1:{self.port}", token=self.admin["token"])
        items = client.review()
        self.assertEqual([c["id"] for c in items], [card["id"]])
        self.assertEqual(items[0]["creator"]["handle"], "operator")
        self.assertEqual([a["handle"] for a in items[0]["attempt_authors"]], ["worker-1"])
        self.assertIsNone(items[0]["assigned_reviewer"])

    def test_human_override_clears_review_state(self):
        board = self.make_board()
        card = self.make_card(board["id"], "Override card", labels=["reviewer:worker-2"])
        self.claim_and_finish(card["id"], self.worker1["token"])
        status, body = self.req("PATCH", f"/api/cards/{card['id']}", self.admin["token"], {"status": "Done"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["status"], "Done")
        self.assertIsNone(body["assigned_reviewer"])
        self.assertIsNone(body["review_entered_at"])
        status, review = self.req("GET", "/api/review", self.admin["token"])
        self.assertEqual(status, 200)
        self.assertEqual(review["count"], 0)


if __name__ == "__main__":
    unittest.main()
