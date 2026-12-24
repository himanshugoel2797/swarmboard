"""CLI, client and backup/restore tests for swarmboard v7."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request

from swarmboard import backup as backup_mod, cli, client as client_mod, db, server as server_mod, service


class CliBackupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "swarmboard.db")
        self.storage = os.path.join(self.tmp.name, "storage")
        self.token_file = os.path.join(self.tmp.name, "operator.token")

    def tearDown(self):
        self.tmp.cleanup()

    def test_init_creates_operator_and_demo_data(self):
        rc = cli.main(["init", "--db", self.db_path, "--storage", self.storage, "--operator-token-file", self.token_file, "--demo-data", "--create-workers", "1", "--create-reviewers", "1", "--create-planners", "1"])
        self.assertEqual(rc, 0)
        self.assertTrue(os.path.isfile(self.token_file))
        token = open(self.token_file, encoding="utf-8").read().strip()
        self.assertTrue(token.startswith("sb_"))
        conn = db.connect(self.db_path)
        try:
            op = service.authenticate(conn, token)
            self.assertEqual(op["kind"], "human")
            actors = service.list_actors(conn)
            handles = {a["handle"] for a in actors}
            self.assertTrue({"operator", "builder-1", "reviewer-1", "planner-1"} <= handles)
            planner = [a for a in actors if a["handle"] == "planner-1"][0]
            self.assertEqual((planner["kind"], planner["role"]), ("agent", "planner"))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM projects WHERE slug='sample-project'").fetchone()[0], 1)
            # idempotent re-init does not recreate operator/token
            rc2 = cli.main(["init", "--db", self.db_path, "--storage", self.storage, "--operator-token-file", self.token_file])
            self.assertEqual(rc2, 0)
        finally:
            conn.close()

    def test_actor_rotate_and_disable(self):
        cli.main(["init", "--db", self.db_path, "--storage", self.storage, "--operator-token-file", self.token_file])
        tf = os.path.join(self.tmp.name, "b.token")
        rc = cli.main(["actor", "--db", self.db_path, "create", "builder-x", "--kind", "agent", "--token-file", tf])
        self.assertEqual(rc, 0)
        tok1 = open(tf, encoding="utf-8").read().strip()
        conn = db.connect(self.db_path)
        try:
            self.assertEqual(service.authenticate(conn, tok1)["handle"], "builder-x")
        finally:
            conn.close()
        cli.main(["actor", "--db", self.db_path, "rotate", "builder-x", "--token-file", tf])
        tok2 = open(tf, encoding="utf-8").read().strip()
        self.assertNotEqual(tok1, tok2)
        conn = db.connect(self.db_path)
        try:
            with self.assertRaises(service.ApiError):
                service.authenticate(conn, tok1)
            self.assertEqual(service.authenticate(conn, tok2)["handle"], "builder-x")
        finally:
            conn.close()
        cli.main(["actor", "--db", self.db_path, "disable", "builder-x"])
        conn = db.connect(self.db_path)
        try:
            with self.assertRaises(service.ApiError):
                service.authenticate(conn, tok2)
        finally:
            conn.close()

    def test_backup_restore_roundtrip(self):
        cli.main(["init", "--db", self.db_path, "--storage", self.storage, "--operator-token-file", self.token_file, "--demo-data"])
        # create an artifact file in storage to verify restore
        os.makedirs(os.path.join(self.storage, "artifacts", "1"), exist_ok=True)
        with open(os.path.join(self.storage, "artifacts", "1", "sample.txt"), "w", encoding="utf-8") as fh:
            fh.write("artifact body")
        bdir = os.path.join(self.tmp.name, "backups")
        result = backup_mod.backup(self.db_path, self.storage, bdir, keep=5)
        self.assertTrue(os.path.isdir(result["backup"]))
        self.assertEqual(result["manifest"]["integrity_check"], "ok")
        # wipe and restore
        os.remove(self.db_path)
        new_storage = os.path.join(self.tmp.name, "restored-storage")
        restored = backup_mod.restore(result["backup"], self.db_path, new_storage, force=True)
        self.assertTrue(os.path.isfile(self.db_path))
        self.assertTrue(os.path.isfile(os.path.join(new_storage, "artifacts", "1", "sample.txt")))
        conn = db.connect(self.db_path)
        try:
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM projects").fetchone()[0], 1)
        finally:
            conn.close()
        self.assertEqual(restored["integrity_check"], "ok")
        self.assertEqual(restored["storage"], new_storage)

    def test_client_and_cli_against_live_server(self):
        cli.main(["init", "--db", self.db_path, "--storage", self.storage, "--operator-token-file", self.token_file])
        srv = server_mod.create_server("127.0.0.1", 0, self.db_path, self.storage, quiet=True, auth_mode="token")
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            op_token = open(self.token_file, encoding="utf-8").read().strip()
            conn = db.connect(self.db_path)
            try:
                b1 = service.create_actor(conn, "builder-1", "agent")
                b2 = service.create_actor(conn, "builder-2", "agent")
                r1 = service.create_actor(conn, "reviewer-1", "agent")
            finally:
                conn.close()
            url = f"http://127.0.0.1:{port}"
            op = client_mod.SwarmboardClient(url=url, token=op_token)
            proj = op.create_project("CLI Project", test_command="true")
            board = op.create_board(proj["id"], "Main")
            task = op.create_card(board["id"], "CLI task", acceptance_criteria="works", verification_instructions="run tests", status="Pending")
            claims_file = os.path.join(self.tmp.name, "claims.json")
            b = client_mod.SwarmboardClient(url=url, token=b2["token"], claims_file=claims_file)
            claim = b.claim(task["id"], session_id="cli-sess")
            att = claim["attempt"]["id"]
            tr = (json.dumps({"type": "meta", "schema_version": 1, "producer": "cli", "harness": "test", "model": "default", "session_id": "cli-sess", "card_id": task["id"], "attempt_id": att}) + "\n"
                  + json.dumps({"type": "message", "role": "user", "content": "do it"}) + "\n"
                  + json.dumps({"type": "message", "role": "assistant", "content": "done"}) + "\n").encode()
            art = b.upload_transcript(att, tr)
            self.assertEqual(art["line_count"], 3)
            self.assertEqual(b.heartbeat(task["id"])["kind"], "work")
            fin = b.finish_attempt(att, "succeeded", summary="done via client")
            self.assertEqual(fin["card"]["status"], "Pending Review")
            # reviewer via client
            r = client_mod.SwarmboardClient(url=url, token=r1["token"], claims_file=os.path.join(self.tmp.name, "rclaims.json"))
            rv = r.claim_review(task["id"])
            done = r.finish_attempt(rv["attempt"]["id"], "verified", evidence="client e2e ok", summary="ok")
            self.assertEqual(done["card"]["status"], "Done")
            # CLI `cards`/`stats`/`call` commands via subprocess
            env = dict(os.environ)
            env["PYTHONIOENCODING"] = "utf-8"
            repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            out = subprocess.run([sys.executable, "-m", "swarmboard", "cards", "--url", url, "--token", op_token, "--status", "Done"], cwd=repo_root, env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(out.returncode, 0, out.stderr)
            data = json.loads(out.stdout)
            self.assertEqual(len(data["cards"]), 1)
            out2 = subprocess.run([sys.executable, "-m", "swarmboard", "stats", "--url", url, "--token", op_token], cwd=repo_root, env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(out2.returncode, 0, out2.stderr)
            self.assertEqual(json.loads(out2.stdout)["cards_by_status"]["Done"], 1)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_serve_refuses_none_auth_on_public_bind(self):
        cli.main(["init", "--db", self.db_path, "--storage", self.storage, "--operator-token-file", self.token_file])
        rc = cli.main(["serve", "--db", self.db_path, "--storage", self.storage, "--host", "0.0.0.0", "--auth-mode", "none", "--no-proxy", "--no-agents"])
        self.assertEqual(rc, 2)


if __name__ == "__main__":
    unittest.main()
