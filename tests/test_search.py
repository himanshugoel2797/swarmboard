from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import threading
import unittest

from swarmboard import cli, db, server, service
from swarmboard.client import ClientError, SwarmboardClient


class SearchHardeningTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "test.db")
        self.storage = os.path.join(self.tmp.name, "storage")
        self.claims = os.path.join(self.tmp.name, "claims.json")
        db.init_db(self.db_path)
        self.conn = db.connect(self.db_path)
        self.admin = service.create_actor(self.conn, "operator", "human", "Operator")
        self.worker = service.create_actor(self.conn, "worker-1", "agent", "Worker 1")
        self.srv = server.create_server("127.0.0.1", 0, self.db_path, self.storage, quiet=True, auth_mode="token")
        self.port = self.srv.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()
        self.admin_client = SwarmboardClient(url=self.url, token=self.admin["token"], claims_file=self.claims)
        self.worker_client = SwarmboardClient(url=self.url, token=self.worker["token"], claims_file=self.claims)

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.conn.close()
        self.tmp.cleanup()

    def test_all_kinds_snippets_and_index_updates(self):
        board = self.admin_client.create_board("Search Board")
        card = self.admin_client.create_card(
            board["id"], "Quasar flux capacitor", description="olduniqueword", status="Ready", labels=["physics"]
        )
        cid = card["id"]
        self.worker_client.comment(cid, "quasar comment note")
        self.worker_client.claim(cid)
        attempt = self.worker_client.start_attempt(cid, runner="test")
        self.worker_client.finish_attempt(attempt["id"], "succeeded", summary="quasar attempt summary")
        # artifact upload on a second attempt isn't needed for artifact indexing: use first attempt artifact
        card2 = self.admin_client.create_card(board["id"], "Second card", status="Ready")
        self.worker_client.claim(card2["id"])
        att2 = self.worker_client.start_attempt(card2["id"], runner="test")
        self.worker_client.upload_artifact(att2["id"], "quasar-report.txt", b"data")
        res = self.admin_client.search_full("quasar", limit=100)
        kinds = {h["kind"] for h in res["hits"]}
        self.assertTrue({"card", "comment", "attempt", "artifact"}.issubset(kinds), kinds)
        card_hit = next(h for h in res["hits"] if h["kind"] == "card" and h["card_id"] == cid)
        self.assertEqual(card_hit["status"], "Review")
        self.assertIn("physics", card_hit["labels"])
        self.assertIn("[", card_hit["snippet"])
        self.assertIn("]", card_hit["snippet"])
        art_hit = next(h for h in res["hits"] if h["kind"] == "artifact")
        self.assertIn("download_url", art_hit)
        # updating card description updates FTS
        self.admin_client.update_card(cid, description="nebula unique term")
        self.assertTrue(any(h["card_id"] == cid for h in self.admin_client.search("nebula")))
        self.assertFalse(any(h["kind"] == "card" and h["card_id"] == cid for h in self.admin_client.search("olduniqueword")))

    def test_phrase_and_or_fallback_and_invalid_query(self):
        board = self.admin_client.create_board("Query Board")
        card = self.admin_client.create_card(board["id"], "before SSA horizontal flux", status="Ready")
        hits = self.admin_client.search('"before SSA"')
        self.assertTrue(any(h["card_id"] == card["id"] for h in hits))
        res = self.admin_client.search_full("before SSA nonexistentword")
        self.assertEqual(res["mode"], "or")
        self.assertTrue(any(h["card_id"] == card["id"] for h in res["hits"]))
        with self.assertRaises(ClientError) as ctx:
            self.admin_client.search('"unbalanced')
        self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(ctx.exception.code, "invalid_query")
        self.assertEqual(self.admin_client.search("   "), [])

    def test_filters_and_pagination(self):
        b1 = self.admin_client.create_board("Filter Board 1")
        b2 = self.admin_client.create_board("Filter Board 2")
        c1 = self.admin_client.create_card(b1["id"], "Zephyr alpha", status="Ready", labels=["one"])
        c2 = self.admin_client.create_card(b1["id"], "Zephyr beta", status="Backlog", labels=["two"])
        c3 = self.admin_client.create_card(b2["id"], "Zephyr gamma", status="Ready", labels=["one"])
        all_res = self.admin_client.search_full("zephyr", limit=100)
        self.assertGreaterEqual(all_res["total"], 3)
        # kind filter
        self.assertTrue(all(h["kind"] == "card" for h in self.admin_client.search("zephyr", kind="card")))
        # board filter
        only_b2 = self.admin_client.search("zephyr", board_id=b2["id"])
        self.assertTrue(only_b2)
        self.assertTrue(all(h["board_id"] == b2["id"] for h in only_b2))
        # status filter
        ready = self.admin_client.search("zephyr", status="Ready")
        self.assertTrue(ready)
        self.assertTrue(all(h["status"] == "Ready" for h in ready))
        # label filter
        label_one = self.admin_client.search("zephyr", label="one")
        self.assertEqual({h["card_id"] for h in label_one}, {c1["id"], c3["id"]})
        # card filter
        only_c2 = self.admin_client.search("zephyr", card_id=c2["id"])
        self.assertEqual({h["card_id"] for h in only_c2}, {c2["id"]})
        # pagination + deterministic order
        p1 = self.admin_client.search_full("zephyr", kind="card", limit=1, offset=0)
        p2 = self.admin_client.search_full("zephyr", kind="card", limit=1, offset=1)
        self.assertEqual(p1["count"], 1)
        self.assertEqual(p2["count"], 1)
        self.assertEqual(p1["total"], p2["total"])
        self.assertNotEqual(p1["hits"][0]["ref_id"], p2["hits"][0]["ref_id"])
        again = self.admin_client.search_full("zephyr", kind="card", limit=1, offset=0)
        self.assertEqual(p1["hits"][0]["ref_id"], again["hits"][0]["ref_id"])

    def test_reindex_rebuilds_index_and_cli(self):
        board = self.admin_client.create_board("Reindex Board")
        card = self.admin_client.create_card(board["id"], "Reindexable xylophone", status="Ready")
        self.assertTrue(self.admin_client.search("xylophone"))
        self.conn.execute("DELETE FROM fts")
        self.assertEqual(self.admin_client.search("xylophone"), [])
        with self.assertRaises(ClientError) as ctx:
            self.worker_client.reindex()
        self.assertEqual(ctx.exception.status, 403)
        result = self.admin_client.reindex()
        counts = result["reindexed"]
        self.assertGreaterEqual(counts["card"], 1)
        self.assertTrue(any(h["card_id"] == card["id"] for h in self.admin_client.search("xylophone")))
        # corrupt/empty again then rebuild via CLI direct DB
        self.conn.execute("DELETE FROM fts")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["reindex", "--db", self.db_path])
        self.assertEqual(rc, 0)
        self.assertIn("reindexed FTS:", buf.getvalue())
        self.assertTrue(self.admin_client.search("xylophone"))

    def test_cli_search_filters_json(self):
        board = self.admin_client.create_board("CLI Search Board")
        card = self.admin_client.create_card(board["id"], "Flibbertigibbet task", status="Ready", labels=["cli"])
        old_env = {k: os.environ.get(k) for k in ("SWARMBOARD_URL", "SWARMBOARD_TOKEN", "SWARMBOARD_TOKEN_FILE")}
        try:
            os.environ["SWARMBOARD_URL"] = self.url
            os.environ["SWARMBOARD_TOKEN"] = self.admin["token"]
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli.main(["client", "search", "Flibbertigibbet", "--status", "Ready", "--label", "cli", "--card", str(card["id"]), "--json"])
            self.assertEqual(rc, 0)
            hits = json.loads(buf.getvalue())
            self.assertTrue(any(h["card_id"] == card["id"] for h in hits))
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


if __name__ == "__main__":
    unittest.main()
