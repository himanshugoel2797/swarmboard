from __future__ import annotations

import contextlib
import io
import os
import tempfile
import threading
import unittest

from swarmboard import cli, client as client_mod, db, server, service
from swarmboard.client import ClientError, SwarmboardClient


class SwarmboardClientTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "test.db")
        self.storage = os.path.join(self.tmp.name, "storage")
        self.claims_file = os.path.join(self.tmp.name, "claims.json")
        db.init_db(self.db_path)
        self.conn = db.connect(self.db_path)
        self.admin = service.create_actor(self.conn, "operator", "human", "Operator")
        self.worker = service.create_actor(self.conn, "worker-1", "agent", "Worker 1")
        self.srv = server.create_server("127.0.0.1", 0, self.db_path, self.storage, quiet=True)
        self.port = self.srv.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.conn.close()
        self.tmp.cleanup()

    def _admin_client(self) -> SwarmboardClient:
        return SwarmboardClient(url=self.url, token=self.admin["token"], claims_file=self.claims_file)

    def _worker_client(self) -> SwarmboardClient:
        return SwarmboardClient(url=self.url, token=self.worker["token"], claims_file=self.claims_file)

    def test_client_end_to_end(self):
        admin = self._admin_client()
        worker = self._worker_client()
        self.assertEqual(worker.me()["handle"], "worker-1")
        board = admin.request("POST", "/api/boards", json_body={"name": "Client Board"})
        card = admin.create_card(board["id"], "Client task", description="do the thing", status="Ready")
        ready = worker.cards(ready=True)
        self.assertEqual([c["id"] for c in ready], [card["id"]])
        claimed = worker.claim_next()
        self.assertIsNotNone(claimed)
        assert claimed is not None
        self.assertEqual(claimed["card"]["id"], card["id"])
        stored = worker.get_claim(card["id"])
        self.assertIsNotNone(stored)
        assert stored is not None
        self.assertEqual(stored["claim_token"], claimed["claim"]["claim_token"])
        hb = worker.heartbeat(card["id"], lease_seconds=3600)
        self.assertGreater(hb["lease_expires_at"], claimed["claim"]["lease_expires_at"])
        worker.comment(card["id"], "starting work")
        attempt = worker.start_attempt(card["id"], runner="client-test", model="fake")
        worker.attempt_event(attempt["id"], "model_call", {"prompt_tokens": 50, "completion_tokens": 10, "cost_usd": 0.001})
        art = worker.upload_artifact(attempt["id"], "notes.txt", b"hello\n", content_type="text/plain")
        self.assertEqual(art["filename"], "notes.txt")
        tr = worker.upload_transcript(attempt["id"], b'{"step":1}\n')
        self.assertEqual(tr["kind"], "transcript")
        finished = worker.finish_attempt(attempt["id"], "succeeded", summary="all done", outcome="done")
        self.assertEqual(finished["card"]["status"], "Done")
        self.assertEqual(finished["card"]["outcome"], "done")
        self.assertIsNone(worker.get_claim(card["id"]))
        detail = worker.card(card["id"])
        self.assertEqual(detail["attempts"][0]["prompt_tokens"], 50)
        self.assertEqual(len(detail["artifacts"]), 2)
        hits = worker.search("done")
        self.assertTrue(any(h["card_id"] == card["id"] for h in hits))
        stats = worker.stats()
        self.assertEqual(stats["cards_total"], 1)

    def test_claim_next_empty(self):
        worker = self._worker_client()
        self.assertIsNone(worker.claim_next())

    def test_token_rotation_and_token_file_cli(self):
        token_path = os.path.join(self.tmp.name, "new.token")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["actor", "create", "--db", self.db_path, "--handle", "rot-worker", "--kind", "agent", "--token-file", token_path])
        self.assertEqual(rc, 0)
        self.assertTrue(os.path.isfile(token_path))
        with open(token_path, encoding="utf-8") as fh:
            old_token = fh.read().strip()
        c = SwarmboardClient(url=self.url, token=old_token, claims_file=self.claims_file)
        self.assertEqual(c.me()["handle"], "rot-worker")
        # rotate via CLI writing to same file
        with contextlib.redirect_stdout(io.StringIO()):
            rc = cli.main(["actor", "rotate", "--db", self.db_path, "--handle", "rot-worker", "--token-file", token_path])
        self.assertEqual(rc, 0)
        with open(token_path, encoding="utf-8") as fh:
            new_token = fh.read().strip()
        self.assertNotEqual(old_token, new_token)
        with self.assertRaises(ClientError) as ctx:
            SwarmboardClient(url=self.url, token=old_token, claims_file=self.claims_file).me()
        self.assertEqual(ctx.exception.status, 401)
        self.assertEqual(SwarmboardClient(url=self.url, token=new_token, claims_file=self.claims_file).me()["handle"], "rot-worker")

    def test_cli_client_commands(self):
        admin = self._admin_client()
        board = admin.request("POST", "/api/boards", json_body={"name": "CLI Board"})
        card = admin.create_card(board["id"], "CLI task", status="Ready")
        token_path = os.path.join(self.tmp.name, "worker.token")
        with open(token_path, "w", encoding="utf-8") as fh:
            fh.write(self.worker["token"] + "\n")
        claims_path = os.path.join(self.tmp.name, "cli-claims.json")
        old_env = {k: os.environ.get(k) for k in ("SWARMBOARD_URL", "SWARMBOARD_TOKEN_FILE", "SWARMBOARD_CLAIMS_FILE")}
        try:
            os.environ["SWARMBOARD_URL"] = self.url
            os.environ["SWARMBOARD_TOKEN_FILE"] = token_path
            os.environ["SWARMBOARD_CLAIMS_FILE"] = claims_path
            # Note: --url/--token-file/--json options go after the leaf subcommand; env vars also work.
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli.main(["client", "claim-next", "--url", self.url, "--token-file", token_path])
            self.assertEqual(rc, 0)
            self.assertIn("Claimed card #", buf.getvalue())
            self.assertIn("Worker protocol", buf.getvalue())
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli.main(["client", "brief", str(card["id"]), "--json"])
            self.assertEqual(rc, 0)
            import json

            data = json.loads(buf.getvalue())
            self.assertEqual(data["id"], card["id"])
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli.main(["client", "whoami"])
            self.assertEqual(rc, 0)
            self.assertIn("worker-1", buf.getvalue())
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


if __name__ == "__main__":
    unittest.main()
