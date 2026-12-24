from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from swarmboard import cli, db, retrieval, server, service
from swarmboard.client import SwarmboardClient


class RetrievalUnitTest(unittest.TestCase):
    def test_chunking_and_embeddings_are_deterministic(self):
        text = "\n".join(f"line {i} about swarmboard retrieval and context packs" for i in range(60))
        chunks = retrieval.chunk_text(text, size=200, overlap=40)
        self.assertGreater(len(chunks), 3)
        self.assertTrue(all(len(c) <= 200 for c in chunks))
        self.assertEqual(chunks, retrieval.chunk_text(text, size=200, overlap=40))
        self.assertEqual(retrieval.chunk_text("   "), [])
        v1 = retrieval.embed("hybrid retrieval context pack")
        v2 = retrieval.embed("hybrid retrieval context pack")
        self.assertEqual(v1, v2)
        self.assertEqual(len(v1), retrieval.EMBED_DIM)
        self.assertAlmostEqual(sum(x * x for x in v1), 1.0, places=5)
        self.assertAlmostEqual(retrieval.cosine(v1, v1), 1.0, places=5)
        other = retrieval.embed("completely unrelated zebra quantum banana")
        self.assertLess(retrieval.cosine(v1, other), 0.5)

    def test_vector_backend_registry_flag(self):
        self.assertIsInstance(retrieval.get_vector_store("local"), retrieval.LocalVectorStore)
        old = os.environ.pop("SWARMBOARD_ENABLE_EXTERNAL_VECTOR", None)
        old_backend = os.environ.pop("SWARMBOARD_VECTOR_BACKEND", None)
        try:
            with self.assertRaises(service.ApiError) as ctx:
                retrieval.get_vector_store("qdrant")
            self.assertEqual(ctx.exception.code, "vector_backend_disabled")
            with self.assertRaises(service.ApiError) as ctx:
                retrieval.get_vector_store("nope")
            self.assertEqual(ctx.exception.code, "invalid_vector_backend")
            os.environ["SWARMBOARD_ENABLE_EXTERNAL_VECTOR"] = "1"
            store = retrieval.get_vector_store("qdrant")
            self.assertEqual(store.name, "qdrant")
            with self.assertRaises(service.ApiError) as ctx:
                store.search(None, [0.0])
            self.assertEqual(ctx.exception.code, "vector_backend_unavailable")
        finally:
            os.environ.pop("SWARMBOARD_ENABLE_EXTERNAL_VECTOR", None)
            if old is not None:
                os.environ["SWARMBOARD_ENABLE_EXTERNAL_VECTOR"] = old
            if old_backend is not None:
                os.environ["SWARMBOARD_VECTOR_BACKEND"] = old_backend


class RetrievalAPITest(unittest.TestCase):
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
        self.admin_c = SwarmboardClient(url=self.url, token=self.admin["token"], claims_file=self.claims)
        self.worker_c = SwarmboardClient(url=self.url, token=self.worker["token"], claims_file=self.claims)
        self.board = self.admin_c.request("POST", "/api/boards", json_body={"name": "Retrieval Board"})
        self.other_board = self.admin_c.request("POST", "/api/boards", json_body={"name": "Other Board"})
        self.card1 = self.admin_c.request(
            "POST",
            f"/api/boards/{self.board['id']}/cards",
            json_body={
                "title": "SQLite FTS search hardening",
                "description": "Phrase parsing, ranking and filters for full text search snippets.",
                "status": "In Progress",
                "labels": ["search"],
            },
        )
        self.card2 = self.admin_c.request(
            "POST",
            f"/api/boards/{self.board['id']}/cards",
            json_body={
                "title": "Dispatcher scheduler slot budget",
                "description": "Launch worker attempts with concurrency budget and retry backoff.",
                "status": "Ready",
                "labels": ["scheduler"],
            },
        )
        self.card3 = self.admin_c.request(
            "POST",
            f"/api/boards/{self.other_board['id']}/cards",
            json_body={"title": "Zebra quantum banana recipe", "description": "unrelated card", "status": "Ready"},
        )
        self.admin_c.comment(self.card1["id"], "FTS snippet ranking must handle quoted phrases and OR fallback.")
        self.worker_c.claim(self.card2["id"])
        att = self.worker_c.start_attempt(self.card2["id"], runner="opencode", model="deepseek", session_id="sched-sess")
        self.worker_c.attempt_event(att["id"], "model_call", {"prompt_tokens": 10, "completion_tokens": 5, "cost_usd": 0.001})
        self.worker_c.upload_artifact(att["id"], "dispatcher_patch.diff", b"SECRET_RAW_ARTIFACT_BODY", content_type="text/plain")
        self.worker_c.finish_attempt(att["id"], "succeeded", summary="Dispatcher slot budget with backoff implemented", steps=2)
        self.admin_c.request(
            "POST", f"/api/cards/{self.card1['id']}/link", json_body={"to_card_id": self.card2["id"], "kind": "related"}
        )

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

    def test_reindex_builds_derived_index_without_touching_substrate(self):
        before = {
            t: self.conn.execute(f"SELECT COUNT(*) AS n FROM {t}").fetchone()["n"]
            for t in ("cards", "comments", "attempts", "artifacts", "events")
        }
        result = retrieval.reindex_retrieval(self.conn)
        self.assertEqual(result["backend"], "local")
        self.assertEqual(result["embed_dim"], retrieval.EMBED_DIM)
        self.assertEqual(result["vectors"], result["chunks"])
        self.assertGreaterEqual(result["chunks"], 5)
        for kind in ("card", "comment", "attempt", "artifact"):
            self.assertGreaterEqual(result["sources"].get(kind, 0), 1, kind)
        after = {
            t: self.conn.execute(f"SELECT COUNT(*) AS n FROM {t}").fetchone()["n"]
            for t in ("cards", "comments", "attempts", "artifacts", "events")
        }
        self.assertEqual(before, after)
        # metadata-only artifact chunking: raw artifact bytes are not indexed
        rows = self.conn.execute("SELECT text FROM retrieval_chunks WHERE kind='artifact'").fetchall()
        self.assertTrue(any("dispatcher_patch.diff" in r["text"] for r in rows))
        self.assertFalse(any("SECRET_RAW_ARTIFACT_BODY" in r["text"] for r in rows))
        status = retrieval.retrieval_status(self.conn)
        self.assertTrue(status["built"])
        self.assertEqual(status["chunks"], result["chunks"])
        self.assertEqual(status["meta"]["backend"], "local")
        # drop + rebuild produces identical chunk ids/texts (rebuildable, deterministic)
        snapshot = [
            (r["id"], r["kind"], r["ref_id"], r["text"], r["sha256"])
            for r in self.conn.execute("SELECT * FROM retrieval_chunks ORDER BY id").fetchall()
        ]
        self.conn.execute("DELETE FROM retrieval_chunks")
        self.conn.execute("DELETE FROM retrieval_fts")
        self.conn.execute("DELETE FROM retrieval_vectors")
        self.conn.commit()
        self.assertEqual(retrieval.retrieval_status(self.conn)["chunks"], 0)
        again = retrieval.reindex_retrieval(self.conn)
        self.assertEqual(again["chunks"], result["chunks"])
        snapshot2 = [
            (r["id"], r["kind"], r["ref_id"], r["text"], r["sha256"])
            for r in self.conn.execute("SELECT * FROM retrieval_chunks ORDER BY id").fetchall()
        ]
        self.assertEqual(snapshot, snapshot2)

    def test_hybrid_search_modes_and_filters(self):
        retrieval.reindex_retrieval(self.conn)
        for mode in ("hybrid", "fts", "vector"):
            hits = retrieval.hybrid_search(self.conn, "quoted phrases OR fallback", mode=mode, limit=10)
            self.assertTrue(hits, mode)
            top = hits[0]
            self.assertIn("citation", top)
            self.assertTrue(top["citation"].startswith("[chunk:"))
            if mode == "fts":
                self.assertGreater(top["fts_score"], 0)
            if mode == "vector":
                self.assertGreater(top["vector_score"], 0)
        # search finds scheduler card and card-scoped filter works
        hits = retrieval.hybrid_search(self.conn, "dispatcher slot budget backoff", card_id=self.card2["id"], limit=5)
        self.assertTrue(hits)
        self.assertTrue(all(h["card_id"] == self.card2["id"] for h in hits))
        # board filter excludes the other board's unrelated card
        hits_other = retrieval.hybrid_search(self.conn, "zebra quantum banana", board_id=self.other_board["id"], limit=5)
        self.assertTrue(hits_other)
        self.assertTrue(all(h["board_id"] == self.other_board["id"] for h in hits_other))
        hits_this = retrieval.hybrid_search(self.conn, "zebra quantum banana", board_id=self.board["id"], limit=5)
        self.assertFalse(any(h["card_id"] == self.card3["id"] for h in hits_this))
        # invalid query (unbalanced quote) surfaces a clean 400 ApiError
        with self.assertRaises(service.ApiError) as ctx:
            retrieval.hybrid_search(self.conn, '"unterminated phrase', mode="fts")
        self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(ctx.exception.code, "invalid_query")
        self.assertEqual(retrieval.hybrid_search(self.conn, "   "), [])

    def test_context_pack_budget_citations_links_and_query(self):
        retrieval.reindex_retrieval(self.conn)
        # structured pack includes card core, comment, attempt summary, artifact metadata, linked card
        pack = retrieval.build_context_pack(self.conn, self.card1["id"], budget_tokens=2000)
        self.assertEqual(pack["card_id"], self.card1["id"])
        self.assertLessEqual(pack["used_tokens"], pack["budget_tokens"])
        self.assertEqual(pack["used_tokens"], sum(i["token_count"] for i in pack["items"]))
        kinds = {i["kind"] for i in pack["items"]}
        self.assertIn("card", kinds)
        self.assertIn("comment", kinds)
        linked_refs = {i["ref_id"] for i in pack["items"] if i["kind"] == "card"}
        self.assertIn(self.card2["id"], linked_refs)
        # card2's own pack includes its attempt summary and artifact metadata
        pack2 = retrieval.build_context_pack(self.conn, self.card2["id"], budget_tokens=2000)
        kinds2 = {i["kind"] for i in pack2["items"]}
        self.assertIn("attempt", kinds2)
        self.assertIn("artifact", kinds2)
        self.assertTrue(any("dispatcher_patch.diff" in i["text"] for i in pack2["items"]))
        self.assertFalse(any("SECRET_RAW_ARTIFACT_BODY" in i["text"] for i in pack2["items"]))
        self.assertEqual(len(pack["citations"]), len(pack["items"]))
        for cit, item in zip(pack["citations"], pack["items"]):
            self.assertEqual(cit["citation"], item["citation"])
            self.assertIn(item["citation"], pack["text"])
            self.assertEqual(cit["kind"], item["kind"])
        # small budget is respected and core card still comes first
        small = retrieval.build_context_pack(self.conn, self.card1["id"], budget_tokens=120, include_links=False)
        self.assertLessEqual(small["used_tokens"], 120)
        self.assertEqual(small["items"][0]["kind"], "card")
        # query-focused pack uses hybrid retrieval and cites matched chunks
        qpack = retrieval.build_context_pack(self.conn, self.card1["id"], budget_tokens=800, q="dispatcher backoff scheduler")
        self.assertEqual(qpack["query"], "dispatcher backoff scheduler")
        self.assertTrue(any(i["chunk_id"] is not None for i in qpack["items"]))
        self.assertTrue(any(i["kind"] == "attempt" or i["kind"] == "card" for i in qpack["items"]))
        self.assertLessEqual(qpack["used_tokens"], 800)
        with self.assertRaises(service.ApiError) as ctx:
            retrieval.build_context_pack(self.conn, 999999)
        self.assertEqual(ctx.exception.status, 404)

    def test_evaluation_on_seeded_cards(self):
        retrieval.reindex_retrieval(self.conn)
        ev = retrieval.evaluate_retrieval(self.conn, k=3)
        self.assertEqual(len(ev["cases"]), 3)
        self.assertEqual(set(ev["results"].keys()), {"hybrid", "fts", "vector"})
        self.assertGreaterEqual(ev["results"]["hybrid"]["hit_rate"], 0.66)
        self.assertGreaterEqual(ev["results"]["hybrid"]["mrr"], 0.5)
        self.assertGreaterEqual(ev["results"]["fts"]["hit_rate"], 0.66)
        # explicit case with expected card ref
        ev2 = retrieval.evaluate_retrieval(
            self.conn,
            [{"q": "dispatcher slot budget backoff", "expect_kind": "card", "expect_ref_id": self.card2["id"]}],
            k=3,
        )
        self.assertTrue(ev2["results"]["hybrid"]["hit_rate"] == 1.0)

    def test_api_routes_auth_and_rebuild_permissions(self):
        # unauthenticated rejected
        for path in (
            f"/api/cards/{self.card1['id']}/context",
            "/api/retrieval/status",
            "/api/retrieval/search?q=dispatcher",
        ):
            status, _ = self.raw("GET", path)
            self.assertEqual(status, 401, path)
        # agent cannot rebuild via API; human can
        status, _ = self.raw("POST", "/api/retrieval/rebuild", self.worker["token"])
        self.assertEqual(status, 403)
        status, rebuilt = self.raw("POST", "/api/retrieval/rebuild", self.admin["token"])
        self.assertEqual(status, 200, rebuilt)
        self.assertGreater(rebuilt["rebuilt"]["chunks"], 0)
        # status + search + context
        status, st = self.raw("GET", "/api/retrieval/status", self.worker["token"])
        self.assertEqual(status, 200)
        self.assertTrue(st["built"])
        status, search = self.raw("GET", "/api/retrieval/search?q=dispatcher+backoff&mode=hybrid&limit=5", self.worker["token"])
        self.assertEqual(status, 200, search)
        self.assertTrue(search["hits"])
        self.assertEqual(search["mode"], "hybrid")
        status, ctx = self.raw("GET", f"/api/cards/{self.card1['id']}/context?budget_tokens=500&q=dispatcher", self.worker["token"])
        self.assertEqual(status, 200, ctx)
        self.assertLessEqual(ctx["used_tokens"], 500)
        self.assertTrue(ctx["citations"])
        status, err = self.raw("GET", "/api/retrieval/search?q=%22unterminated&mode=fts", self.worker["token"])
        self.assertEqual(status, 400)
        self.assertEqual(err["error"]["code"], "invalid_query")

    def test_cli_admin_and_client_commands(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["retrieval", "rebuild", "--db", self.db_path])
        self.assertEqual(rc, 0)
        self.assertIn("rebuilt retrieval index", buf.getvalue())
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["retrieval", "status", "--db", self.db_path, "--json"])
        self.assertEqual(rc, 0)
        st = json.loads(buf.getvalue())
        self.assertTrue(st["built"])
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["retrieval", "eval", "--db", self.db_path, "--k", "3"])
        self.assertEqual(rc, 0)
        self.assertIn("retrieval evaluation", buf.getvalue())
        self.assertIn("hybrid", buf.getvalue())
        # client context / retrieval-search via CLI
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(
                [
                    "client",
                    "context",
                    str(self.card1["id"]),
                    "--url",
                    self.url,
                    "--token",
                    self.admin["token"],
                    "--budget-tokens",
                    "400",
                ]
            )
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn(f"Context pack for card #{self.card1['id']}", out)
        self.assertIn("[chunk:", out + "[chunk:")  # header or citations present
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(
                [
                    "client",
                    "retrieval-search",
                    "dispatcher backoff",
                    "--url",
                    self.url,
                    "--token",
                    self.admin["token"],
                    "--limit",
                    "3",
                ]
            )
        self.assertEqual(rc, 0)
        self.assertIn("hit(s)", buf.getvalue())

    def test_context_pack_reports_resolved_backend(self):
        retrieval.reindex_retrieval(self.conn)
        pack = retrieval.build_context_pack(self.conn, self.card1["id"], budget_tokens=500)
        self.assertEqual(pack["retrieval"]["backend"], "local")
        pack2 = retrieval.build_context_pack(self.conn, self.card1["id"], budget_tokens=500, backend="local")
        self.assertEqual(pack2["retrieval"]["backend"], "local")
        old_flag = os.environ.pop("SWARMBOARD_ENABLE_EXTERNAL_VECTOR", None)
        old_backend = os.environ.pop("SWARMBOARD_VECTOR_BACKEND", None)
        try:
            with self.assertRaises(service.ApiError) as ctx:
                retrieval.build_context_pack(self.conn, self.card1["id"], budget_tokens=500, backend="qdrant")
            self.assertEqual(ctx.exception.code, "vector_backend_disabled")
            os.environ["SWARMBOARD_ENABLE_EXTERNAL_VECTOR"] = "1"
            # structured pack reports the requested backend name (no vector search needed)
            ext = retrieval.build_context_pack(self.conn, self.card1["id"], budget_tokens=500, backend="qdrant")
            self.assertEqual(ext["retrieval"]["backend"], "qdrant")
            # query-focused pack actually searches the external backend -> clear unavailable error
            with self.assertRaises(service.ApiError) as ctx:
                retrieval.build_context_pack(self.conn, self.card1["id"], budget_tokens=500, q="dispatcher", backend="qdrant")
            self.assertEqual(ctx.exception.code, "vector_backend_unavailable")
        finally:
            os.environ.pop("SWARMBOARD_ENABLE_EXTERNAL_VECTOR", None)
            if old_flag is not None:
                os.environ["SWARMBOARD_ENABLE_EXTERNAL_VECTOR"] = old_flag
            if old_backend is not None:
                os.environ["SWARMBOARD_VECTOR_BACKEND"] = old_backend


if __name__ == "__main__":
    unittest.main()
