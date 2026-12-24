from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from swarmboard import cli, db, server, service
from swarmboard.client import ClientError, SwarmboardClient


class FlakyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    requests: list[str] = []
    fail_first_get = True

    def log_message(self, fmt, *args):
        return

    def do_GET(self):  # noqa: N802
        FlakyHandler.requests.append("GET " + self.path)
        if FlakyHandler.fail_first_get:
            FlakyHandler.fail_first_get = False
            self.send_response(503)
            body = b'{"error":{"code":"unavailable","message":"try again"}}'
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        body = b'{"status":"ok"}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        FlakyHandler.requests.append("POST " + self.path)
        body = b'{"error":{"code":"unavailable","message":"try again"}}'
        self.send_response(503)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class ClientHardeningTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "test.db")
        self.storage = os.path.join(self.tmp.name, "storage")
        self.claims = os.path.join(self.tmp.name, "claims.json")
        db.init_db(self.db_path)
        self.conn = db.connect(self.db_path)
        self.admin = service.create_actor(self.conn, "operator", "human", "Operator")
        self.worker1 = service.create_actor(self.conn, "worker-1", "agent", "Worker 1")
        self.worker2 = service.create_actor(self.conn, "worker-2", "agent", "Worker 2")
        self.srv = server.create_server("127.0.0.1", 0, self.db_path, self.storage, quiet=True, auth_mode="token")
        self.port = self.srv.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.conn.close()
        self.tmp.cleanup()

    def _client(self, token: str) -> SwarmboardClient:
        claims = os.path.join(self.tmp.name, f"claims-{abs(hash(token))}.json")
        return SwarmboardClient(url=self.url, token=token, claims_file=claims)

    def _setup_card(self, title: str = "Task") -> int:
        admin = self._client(self.admin["token"])
        board = admin.create_board("Hardening Board")
        card = admin.create_card(board["id"], title, status="Ready")
        return int(card["id"])

    def test_get_retries_on_503_but_post_does_not(self):
        FlakyHandler.requests = []
        FlakyHandler.fail_first_get = True
        flaky = ThreadingHTTPServer(("127.0.0.1", 0), FlakyHandler)
        flaky.daemon_threads = True
        t = threading.Thread(target=flaky.serve_forever, daemon=True)
        t.start()
        try:
            url = f"http://127.0.0.1:{flaky.server_address[1]}"
            c = SwarmboardClient(url=url, token="x", retries=2, backoff=0.01)
            data = c.request("GET", "/api/health")
            self.assertEqual(data, {"status": "ok"})
            self.assertEqual(len([r for r in FlakyHandler.requests if r.startswith("GET")]), 2)
            with self.assertRaises(ClientError) as ctx:
                c.request("POST", "/api/boards", json_body={"name": "x"})
            self.assertEqual(ctx.exception.status, 503)
            self.assertEqual(len([r for r in FlakyHandler.requests if r.startswith("POST")]), 1)
        finally:
            flaky.shutdown()
            flaky.server_close()

    def test_heartbeat_loop_extends_lease(self):
        card_id = self._setup_card("Heartbeat task")
        worker = self._client(self.worker1["token"])
        claim = worker.claim(card_id, lease_seconds=10)
        initial = claim["lease_expires_at"]
        with worker.heartbeat_loop(card_id, lease_seconds=60, interval=0.15) as hb:
            time.sleep(0.55)
        self.assertIsNone(hb.error)
        self.assertGreaterEqual(hb.beats, 1)
        detail = worker.card(card_id)
        self.assertGreater(detail["lease_expires_at"], initial)

    def test_lease_expiry_takeover_and_conflict_via_client(self):
        card_id = self._setup_card("Takeover task")
        w1 = self._client(self.worker1["token"])
        w2 = self._client(self.worker2["token"])
        w1.claim(card_id, lease_seconds=10)
        with self.assertRaises(ClientError) as ctx:
            w2.claim(card_id)
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(ctx.exception.code, "card_claimed")
        self.assertIsNone(w2.claim_next())  # skips the actively claimed card
        # expire w1's lease -> w2 takes over via claim_next
        self.conn.execute("UPDATE cards SET lease_expires_at=? WHERE id=?", (db.now() - 5, card_id))
        taken = w2.claim_next(lease_seconds=60)
        self.assertIsNotNone(taken)
        assert taken is not None
        self.assertEqual(taken["card"]["id"], card_id)
        self.assertEqual(w2.card(card_id)["owner"]["handle"], "worker-2")
        with self.assertRaises(ClientError) as ctx:
            w1.heartbeat(card_id)
        self.assertEqual(ctx.exception.status, 409)

    def test_download_artifact_verifies_checksum_and_cli(self):
        admin = self._client(self.admin["token"])
        worker = self._client(self.worker1["token"])
        card_id = self._setup_card("Artifact task")
        worker.claim(card_id)
        attempt = worker.start_attempt(card_id, runner="test")
        payload = b"artifact bytes\n"
        art = worker.upload_artifact(attempt["id"], "data.txt", payload, content_type="text/plain")
        out = os.path.join(self.tmp.name, "downloaded", "data.txt")
        res = worker.download_artifact(art["id"], out)
        self.assertTrue(res["verified"])
        self.assertEqual(res["sha256"], art["sha256"])
        with open(out, "rb") as fh:
            self.assertEqual(fh.read(), payload)
        # CLI download with --json
        out2 = os.path.join(self.tmp.name, "downloaded2", "data.txt")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["client", "download", str(art["id"]), "-o", out2, "--json", "--url", self.url, "--token", self.worker1["token"]])
        self.assertEqual(rc, 0)
        cli_res = json.loads(buf.getvalue())
        self.assertTrue(cli_res["verified"])
        with open(out2, "rb") as fh:
            self.assertEqual(fh.read(), payload)
        # tamper with stored file -> checksum mismatch
        row = self.conn.execute("SELECT storage_path FROM artifacts WHERE id=?", (art["id"],)).fetchone()
        with open(os.path.join(self.storage, row["storage_path"]), "wb") as fh:
            fh.write(b"tampered")
        with self.assertRaises(ClientError) as ctx:
            worker.download_artifact(art["id"])
        self.assertEqual(ctx.exception.code, "checksum_mismatch")

    def test_client_errors_exit_code_and_full_coverage(self):
        admin = self._client(self.admin["token"])
        board = admin.create_board("Coverage Board", description="x")
        self.assertEqual(admin.board(board["id"])["slug"], "coverage-board")
        updated = admin.update_board(board["id"], description="updated")
        self.assertEqual(updated["description"], "updated")
        actors = admin.actors()
        self.assertEqual(len(actors), 3)
        created = admin.create_actor("temp-agent", "agent", "Temp")
        self.assertEqual(created["handle"], "temp-agent")
        rotated = admin.rotate_actor(created["id"])
        self.assertIn("token", rotated)
        admin.disable_actor(created["id"])
        card = admin.create_card(board["id"], "Events task", status="Ready")
        events = admin.card_events(card["id"])
        self.assertTrue(any(e["type"] == "card_created" for e in events))
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            rc = cli.main(["client", "show", "99999", "--url", self.url, "--token", self.worker1["token"]])
        self.assertEqual(rc, 1)
        self.assertIn("error:", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
