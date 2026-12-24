from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from swarmboard import cli, db, server, service
from swarmboard.client import SwarmboardClient


class ObservabilityTest(unittest.TestCase):
    auth_mode = "token"

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "test.db")
        self.storage = os.path.join(self.tmp.name, "storage")
        self.claims = os.path.join(self.tmp.name, "claims.json")
        db.init_db(self.db_path)
        self.conn = db.connect(self.db_path)
        self.admin = service.create_actor(self.conn, "operator", "human", "Operator")
        self.worker1 = service.create_actor(self.conn, "worker-1", "agent", "Worker 1")
        self.reviewer = service.create_actor(self.conn, "worker-2", "agent", "Worker 2")
        self.srv = server.create_server("127.0.0.1", 0, self.db_path, self.storage, quiet=True, auth_mode="token")
        self.port = self.srv.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()
        self.admin_c = SwarmboardClient(url=self.url, token=self.admin["token"], claims_file=self.claims)
        self.worker_c = SwarmboardClient(url=self.url, token=self.worker1["token"], claims_file=self.claims)
        self.board = self.admin_c.request("POST", "/api/boards", json_body={"name": "Observability Board"})

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.conn.close()
        self.tmp.cleanup()

    def raw(self, method: str, path: str, token: str | None = None):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", method=method)
        if token:
            req.add_header("Authorization", "Bearer " + token)
        try:
            with urllib.request.urlopen(req) as resp:
                raw = resp.read()
                ctype = resp.headers.get("Content-Type", "")
                return resp.status, (json.loads(raw.decode("utf-8")) if "application/json" in ctype else raw)
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            ctype = exc.headers.get("Content-Type", "")
            return exc.code, (json.loads(raw.decode("utf-8")) if "application/json" in ctype else raw)

    def make_attempt(self, title="Obs task", runner="runner-x", model="model-y"):
        card = self.admin_c.create_card(self.board["id"], title, status="Ready")
        self.worker_c.claim(card["id"])
        attempt = self.worker_c.start_attempt(card["id"], runner=runner, model=model, session_id="sess-obs", budget_seconds=60, max_steps=10)
        aid = attempt["id"]
        self.worker_c.attempt_event(aid, "model_call", {"prompt_tokens": 100, "completion_tokens": 50, "cost_usd": 0.01})
        self.worker_c.attempt_event(aid, "tool_call", {"tool": "bash", "args": {"cmd": "ls"}, "ok": True})
        art = self.worker_c.upload_artifact(aid, "notes.txt", b"hello artifact\n", content_type="text/plain")
        transcript = b"".join(
            (json.dumps(x) + "\n").encode("utf-8")
            for x in (
                {"ts": 1.0, "type": "attempt_started", "card_id": card["id"], "attempt_id": aid},
                {"ts": 2.0, "type": "stdout", "line": "hello stdout"},
                {"ts": 3.0, "type": "stderr", "line": "warn stderr"},
                {"ts": 4.0, "type": "exit", "code": 0},
                {"ts": 5.0, "type": "result", "result": {"summary": "did work", "session_id": "sess-obs", "steps": 3, "prompt_tokens": 100, "completion_tokens": 50}},
            )
        )
        tr = self.worker_c.upload_transcript(aid, transcript, filename="attempt.jsonl")
        finished = self.worker_c.finish_attempt(aid, "succeeded", summary="did work", session_id="sess-obs", steps=3)
        return card, aid, art, tr, transcript, finished

    def test_attempt_logs_summary_preview_search_and_download_auth(self):
        card, aid, art, tr, transcript, finished = self.make_attempt()
        detail = self.worker_c.card(card["id"])
        a = detail["attempts"][0]
        self.assertEqual(a["status"], "succeeded")
        self.assertEqual(a["session_id"], "sess-obs")
        self.assertEqual(a["steps"], 3)
        self.assertIsNotNone(a["started_at"])
        self.assertIsNotNone(a["ended_at"])
        self.assertGreaterEqual(a["ended_at"], a["started_at"])
        self.assertIn("stdout=1", a["transcript_summary"])
        self.assertIn("stderr=1", a["transcript_summary"])
        self.assertIn("exit=0", a["transcript_summary"])
        self.assertIn("result: did work", a["transcript_summary"])
        self.assertEqual(len(a["transcript_artifacts"]), 1)
        self.assertEqual(a["transcript_artifacts"][0]["id"], tr["id"])
        self.assertIn("model_call", [e["type"] for e in detail["events"]])
        # FTS search indexes the transcript summary
        hits = self.worker_c.search("stdout=1")
        self.assertTrue(any(h["kind"] == "attempt" for h in hits))
        # preview endpoint
        status, preview = self.raw("GET", f"/api/attempts/{aid}/transcript/preview?limit=10", self.worker1["token"])
        self.assertEqual(status, 200, preview)
        self.assertEqual(preview["total_lines"], 5)
        self.assertEqual(preview["lines"][0]["type"], "attempt_started")
        self.assertEqual(preview["lines"][1]["line"], "hello stdout")
        self.assertIn("result: did work", preview["summary"])
        self.assertEqual(preview["sha256"], hashlib.sha256(transcript).hexdigest())
        # unauthenticated download rejected; authenticated download matches sha256
        status, _ = self.raw("GET", f"/api/artifacts/{art['id']}/download")
        self.assertEqual(status, 401)
        status, body = self.raw("GET", f"/api/artifacts/{art['id']}/download", self.worker1["token"])
        self.assertEqual(status, 200)
        self.assertEqual(hashlib.sha256(body).hexdigest(), art["sha256"])
        # transcript download too
        status, tbody = self.raw("GET", f"/api/artifacts/{tr['id']}/download", self.admin["token"])
        self.assertEqual(status, 200)
        self.assertEqual(tbody, transcript)
        # rebuild summary
        self.conn.execute("UPDATE attempts SET transcript_summary='stale' WHERE id=?", (aid,))
        self.conn.commit()
        status, rebuilt = self.raw("POST", f"/api/attempts/{aid}/summary/rebuild", self.worker1["token"])
        self.assertEqual(status, 200, rebuilt)
        self.assertIn("exit=0", rebuilt["transcript_summary"])
        self.assertNotEqual(rebuilt["transcript_summary"], "stale")

    def test_metrics_endpoints_and_stats(self):
        card, aid, _art, _tr, _transcript, _finished = self.make_attempt()
        status, metrics = self.raw("GET", "/api/metrics", self.admin["token"])
        self.assertEqual(status, 200, metrics)
        self.assertEqual(metrics["attempts_total"], 1)
        self.assertEqual(metrics["tokens"], {"prompt": 100, "completion": 50, "total": 150})
        self.assertAlmostEqual(metrics["cost_usd"], 0.01)
        self.assertEqual(metrics["latency_seconds"]["count"], 1)
        self.assertIsNotNone(metrics["latency_seconds"]["avg"])
        self.assertEqual(metrics["by_runner"]["runner-x"]["attempts"], 1)
        self.assertEqual(metrics["by_model"]["model-y"]["prompt_tokens"], 100)
        status, cm = self.raw("GET", f"/api/cards/{card['id']}/metrics", self.admin["token"])
        self.assertEqual(status, 200, cm)
        self.assertEqual(cm["card_id"], card["id"])
        self.assertEqual(len(cm["attempts"]), 1)
        self.assertEqual(cm["attempts"][0]["attempt_id"], aid)
        self.assertEqual(cm["attempts"][0]["steps"], 3)
        self.assertEqual(cm["attempts"][0]["session_id"], "sess-obs")
        self.assertIsNotNone(cm["attempts"][0]["duration_seconds"])
        status, board_metrics = self.raw("GET", f"/api/metrics?board={self.board['id']}", self.admin["token"])
        self.assertEqual(status, 200)
        self.assertEqual(board_metrics["attempts_total"], 1)
        other = self.admin_c.request("POST", "/api/boards", json_body={"name": "Other"})
        status, other_metrics = self.raw("GET", f"/api/metrics?board={other['id']}", self.admin["token"])
        self.assertEqual(status, 200)
        self.assertEqual(other_metrics["attempts_total"], 0)
        status, stats = self.raw("GET", "/api/stats", self.admin["token"])
        self.assertEqual(status, 200)
        self.assertIn("metrics", stats)
        self.assertEqual(stats["metrics"]["tokens"]["total"], 150)

    def test_retention_cleanup_and_cli(self):
        card, aid, art, tr, _transcript, _finished = self.make_attempt("Old card")
        # second card with a recent artifact
        card2, aid2, art2, tr2, _t2, _f2 = self.make_attempt("New card")
        old_ts = db.now() - 40 * 86400
        self.conn.execute("UPDATE artifacts SET created_at=? WHERE id IN (?,?)", (old_ts, art["id"], tr["id"]))
        self.conn.commit()
        dry = service.cleanup_artifacts(self.conn, self.storage, 30, dry_run=True)
        self.assertEqual(dry["count"], 2)
        self.assertTrue(dry["dry_run"])
        self.assertEqual(len(self.conn.execute("SELECT * FROM artifacts WHERE id IN (?,?)", (art["id"], tr["id"])).fetchall()), 2)
        res = service.cleanup_artifacts(self.conn, self.storage, 30)
        self.assertEqual(res["count"], 2)
        self.assertFalse(res["dry_run"])
        remaining_ids = {r["id"] for r in self.conn.execute("SELECT id FROM artifacts").fetchall()}
        self.assertNotIn(art["id"], remaining_ids)
        self.assertNotIn(tr["id"], remaining_ids)
        self.assertIn(art2["id"], remaining_ids)
        self.assertIn(tr2["id"], remaining_ids)
        # old files gone, new files present
        old_art_row = self.conn.execute("SELECT * FROM artifacts WHERE id=?", (art["id"],)).fetchone()
        self.assertIsNone(old_art_row)
        # attempt keeps checksum/summary but transcript artifact ref cleared
        attempt = self.conn.execute("SELECT * FROM attempts WHERE id=?", (aid,)).fetchone()
        self.assertIsNone(attempt["transcript_artifact_id"])
        self.assertIsNone(attempt["transcript_path"])
        self.assertIsNotNone(attempt["transcript_sha256"])
        self.assertIn("exit=0", attempt["transcript_summary"])
        # pruning event logged
        ev_types = [e["type"] for e in self.conn.execute("SELECT type FROM events WHERE card_id=?", (card["id"],)).fetchall()]
        self.assertIn("artifact_pruned", ev_types)
        # CLI cleanup dry-run on remaining recent artifacts
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["cleanup", "--db", self.db_path, "--storage", self.storage, "--older-than-days", "30", "--dry-run"])
        self.assertEqual(rc, 0)
        self.assertIn("would delete 0 artifact", buf.getvalue())


    def test_reindex_keeps_transcript_summary_searchable(self):
        card = self.admin_c.create_card(self.board["id"], "Transcript summary card", status="Ready")
        self.worker_c.claim(card["id"])
        attempt = self.worker_c.start_attempt(card["id"], runner="test")
        transcript = b'{"type":"stderr","line":"uniquetranscriptterm"}\n{"type":"exit","code":0}\n'
        self.worker_c.upload_transcript(attempt["id"], transcript)
        self.worker_c.finish_attempt(attempt["id"], "succeeded", summary="plain summary")
        self.assertTrue(any(h["kind"] == "attempt" for h in self.admin_c.search("uniquetranscriptterm")))
        # rebuild from source tables must keep transcript_summary in the attempt FTS body
        counts = service.reindex_fts(self.conn)
        self.assertGreaterEqual(counts["attempt"], 1)
        self.assertTrue(any(h["kind"] == "attempt" for h in self.admin_c.search("uniquetranscriptterm")))


if __name__ == "__main__":
    unittest.main()
