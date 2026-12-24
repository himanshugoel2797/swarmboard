from __future__ import annotations

import contextlib
import io
import os
import sys
import tempfile
import threading
import unittest

from swarmboard import backup as backup_mod, cli, db, server, service, worker as worker_mod
from swarmboard.client import SwarmboardClient


class WorkerAndBackupTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "test.db")
        self.storage = os.path.join(self.tmp.name, "storage")
        self.claims = os.path.join(self.tmp.name, "claims.json")
        db.init_db(self.db_path)
        self.conn = db.connect(self.db_path)
        self.admin = service.create_actor(self.conn, "operator", "human", "Operator")
        self.worker = service.create_actor(self.conn, "worker-1", "agent", "Worker 1")
        self.reviewer = service.create_actor(self.conn, "worker-2", "agent", "Worker 2")
        self.srv = server.create_server("127.0.0.1", 0, self.db_path, self.storage, quiet=True, auth_mode="none", default_actor="operator")
        self.port = self.srv.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.conn.close()
        self.tmp.cleanup()

    def test_worker_mock_and_verify(self):
        admin = SwarmboardClient(url=self.url, actor="operator", claims_file=self.claims)
        board = admin.request("POST", "/api/boards", json_body={"name": "Worker Board"})
        card = admin.create_card(board["id"], "Mock task", status="Ready")
        worker = SwarmboardClient(url=self.url, actor="worker-1", claims_file=self.claims)
        result = worker_mod.run_worker_once(
            worker, exec_cmd="mock", workspace_root=os.path.join(self.tmp.name, "workspaces"), timeout=60
        )
        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result["card"]["status"], "Review")
        self.assertEqual(result["attempt"]["status"], "succeeded")
        self.assertIsNotNone(result["attempt"]["session_id"])
        self.assertEqual(len(result["artifacts"]), 2)  # demo.txt + result.json
        detail = worker.card(card["id"])
        self.assertEqual(len(detail["attempts"]), 1)
        self.assertEqual(len(detail["artifacts"]), 3)  # + transcript
        reviewer = SwarmboardClient(url=self.url, actor="worker-2", claims_file=self.claims)
        verified = reviewer.verify(card["id"], "verified", "checked mock artifacts")
        self.assertEqual(verified["status"], "Done")

    def test_worker_failed_command_returns_to_ready(self):
        admin = SwarmboardClient(url=self.url, actor="operator", claims_file=self.claims)
        board = admin.request("POST", "/api/boards", json_body={"name": "Worker Board"})
        card = admin.create_card(board["id"], "Failing task", status="Ready")
        worker = SwarmboardClient(url=self.url, actor="worker-1", claims_file=self.claims)
        result = worker_mod.run_worker_once(
            worker,
            exec_cmd="python3 -c \"import sys; print('boom'); sys.exit(3)\"",
            workspace_root=os.path.join(self.tmp.name, "workspaces"),
            timeout=30,
        )
        assert result is not None
        self.assertEqual(result["card"]["status"], "Ready")
        self.assertEqual(result["attempt"]["status"], "failed")

    def test_worker_heartbeats_during_long_adapter(self):
        admin = SwarmboardClient(url=self.url, actor="operator", claims_file=self.claims)
        board = admin.request("POST", "/api/boards", json_body={"name": "HB Board"})
        card = admin.create_card(board["id"], "Slow task", status="Ready")
        worker = SwarmboardClient(url=self.url, actor="worker-1", claims_file=self.claims)
        cmd = f'"{sys.executable}" -c "import time; time.sleep(4)"'
        result = worker_mod.run_worker_once(
            worker,
            exec_cmd=cmd,
            workspace_root=os.path.join(self.tmp.name, "workspaces"),
            timeout=30,
            lease_seconds=10,
        )
        assert result is not None
        self.assertEqual(result["card"]["status"], "Review")
        detail = worker.card(card["id"])
        heartbeats = [e for e in detail["events"] if e["type"] == "heartbeat"]
        self.assertGreaterEqual(len(heartbeats), 1)

    def test_serve_refuses_none_auth_on_non_loopback(self):
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            rc = cli.main(["serve", "--db", self.db_path, "--host", "0.0.0.0", "--auth", "none"])
        self.assertEqual(rc, 2)
        self.assertIn("refusing --auth none", buf.getvalue())

    def test_cli_demo(self):
        demo_dir = os.path.join(self.tmp.name, "demo")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["demo", "--dir", demo_dir, "--exec", "mock"])
        self.assertEqual(rc, 0, buf.getvalue())
        out = buf.getvalue()
        self.assertIn("swarmboard demo complete", out)
        self.assertIn("status Review", out)
        self.assertIn("status Done", out)
        self.assertTrue(os.path.isfile(os.path.join(demo_dir, "swarmboard.db")))

    def test_backup_restore_including_artifacts(self):
        board = service.create_board(self.conn, self.conn.execute("SELECT * FROM actors WHERE handle='operator'").fetchone(), "Backup Board")
        admin_row = self.conn.execute("SELECT * FROM actors WHERE handle='operator'").fetchone()
        card = service.create_card(self.conn, admin_row, board["id"], "Persist me", status="Ready")
        service.claim_card(self.conn, self.worker, card["id"])
        attempt = service.start_attempt(self.conn, self.worker, card["id"], runner="test")
        art = service.upload_artifact(self.conn, self.worker, attempt["id"], "data.txt", "text/plain", b"payload-123\n", self.storage)
        backup_dir = os.path.join(self.tmp.name, "backups")
        result = backup_mod.backup(self.db_path, self.storage, backup_dir, keep=2)
        self.assertTrue(os.path.isdir(result["backup"]))
        self.assertTrue(result["manifest"]["storage"]["included"])
        # make another backup and prune to 2
        result2 = backup_mod.backup(self.db_path, self.storage, backup_dir, keep=2)
        self.assertTrue(os.path.isdir(result2["backup"]))
        # restore into fresh paths
        new_db = os.path.join(self.tmp.name, "restored", "swarmboard.db")
        new_storage = os.path.join(self.tmp.name, "restored-storage")
        restored = backup_mod.restore(result["backup"], new_db, new_storage, force=False)
        self.assertEqual(restored["integrity_check"], "ok")
        rconn = db.connect(new_db)
        try:
            row = rconn.execute("SELECT title, status FROM cards WHERE id=?", (card["id"],)).fetchone()
            self.assertEqual(row["title"], "Persist me")
            art_row = rconn.execute("SELECT storage_path, sha256 FROM artifacts WHERE id=?", (art["id"],)).fetchone()
            self.assertEqual(art_row["sha256"], art["sha256"])
            with open(os.path.join(new_storage, art_row["storage_path"]), "rb") as fh:
                self.assertEqual(fh.read(), b"payload-123\n")
        finally:
            rconn.close()
        # restore refuses to overwrite without force
        with self.assertRaises(FileExistsError):
            backup_mod.restore(result["backup"], new_db, new_storage, force=False)


if __name__ == "__main__":
    unittest.main()
