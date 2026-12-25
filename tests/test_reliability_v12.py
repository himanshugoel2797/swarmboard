"""Tests for reliability hardening v12: Idempotency-Key replay/conflict, agent duplicate
protection (ideas + child cards), and storage/workspace retention cleanup."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

from swarmboard import db, server as server_mod, service, tools


class ApiReliabilityBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "t.db")
        self.storage = os.path.join(self.tmp.name, "storage")
        self.ws_root = os.path.join(self.tmp.name, "workspaces")
        os.makedirs(self.ws_root)
        db.init_db(self.db_path)
        conn = db.connect(self.db_path)
        self.op = service.create_actor(conn, "operator", "human", "Operator")
        self.b1 = service.create_actor(conn, "builder-1", "agent")
        self.b2 = service.create_actor(conn, "builder-2", "agent")
        conn.close()
        self.srv = server_mod.create_server(
            "127.0.0.1", 0, self.db_path, self.storage, quiet=True, auth_mode="token",
            workspace_root=self.ws_root,
        )
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()

    def call(self, method, path, body=None, token=None, headers=None):
        h = dict(headers or {})
        if token:
            h["Authorization"] = "Bearer " + token
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(req) as resp:
                raw = resp.read()
                ct = resp.headers.get("Content-Type", "")
                payload = json.loads(raw) if "json" in ct else raw
                return resp.status, payload, dict(resp.headers)
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                return e.code, json.loads(raw), dict(e.headers)
            except ValueError:
                return e.code, raw, dict(e.headers)


class IdempotencyTest(ApiReliabilityBase):
    def test_post_replay_returns_same_resource_and_header(self):
        body = {"title": "Build tetris", "description": "seed", "scope": "project"}
        st1, idea1, _ = self.call("POST", "/api/ideas", body, token=self.b1["token"], headers={"Idempotency-Key": "idea-key-1"})
        self.assertEqual(st1, 201)
        st2, idea2, h2 = self.call("POST", "/api/ideas", body, token=self.b1["token"], headers={"Idempotency-Key": "idea-key-1"})
        self.assertEqual(st2, 201)
        self.assertEqual(idea1["id"], idea2["id"])
        self.assertEqual(h2.get("Idempotent-Replayed"), "true")
        conn = db.connect(self.db_path)
        try:
            n = conn.execute("SELECT COUNT(*) FROM ideas").fetchone()[0]
            self.assertEqual(n, 1)
            events = conn.execute("SELECT COUNT(*) FROM events WHERE type='idea_created'").fetchone()[0]
            self.assertEqual(events, 1)
        finally:
            conn.close()

    def test_key_conflict_on_different_body_or_actor(self):
        body = {"title": "Card A", "status": "Pending", "acceptance_criteria": "ac", "verification_instructions": "vi"}
        st, proj, _ = self.call("POST", "/api/projects", {"name": "P", "repo_path": ""}, token=self.op["token"])
        self.assertEqual(st, 201)
        st, board, _ = self.call("POST", f"/api/projects/{proj['id']}/boards", {"name": "Main"}, token=self.op["token"])
        self.assertEqual(st, 201)
        st, c1, _ = self.call("POST", f"/api/boards/{board['id']}/cards", body, token=self.op["token"], headers={"Idempotency-Key": "card-key-1"})
        self.assertEqual(st, 201)
        # same key, different body -> 409 conflict, no second card
        st, err, _ = self.call("POST", f"/api/boards/{board['id']}/cards", {**body, "title": "Card B"}, token=self.op["token"], headers={"Idempotency-Key": "card-key-1"})
        self.assertEqual((st, err["error"]["code"]), (409, "idempotency_conflict"))
        # same key, same body, different actor -> 409 conflict
        st, err, _ = self.call("POST", f"/api/boards/{board['id']}/cards", body, token=self.b1["token"], headers={"Idempotency-Key": "card-key-1"})
        self.assertEqual((st, err["error"]["code"]), (409, "idempotency_conflict"))
        conn = db.connect(self.db_path)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM cards").fetchone()[0], 1)
        finally:
            conn.close()

    def test_invalid_key_and_4xx_replay(self):
        st, err, _ = self.call("POST", "/api/ideas", {"title": "x", "scope": "project"}, token=self.b1["token"], headers={"Idempotency-Key": "bad key!"})
        self.assertEqual((st, err["error"]["code"]), (400, "invalid_idempotency_key"))
        st, err1, _ = self.call("POST", "/api/ideas", {"title": "", "scope": "project"}, token=self.b1["token"], headers={"Idempotency-Key": "bad-idea-1"})
        self.assertEqual(st, 400)
        st, err2, h2 = self.call("POST", "/api/ideas", {"title": "", "scope": "project"}, token=self.b1["token"], headers={"Idempotency-Key": "bad-idea-1"})
        self.assertEqual(st, 400)
        self.assertEqual(err1["error"]["code"], err2["error"]["code"])
        self.assertEqual(h2.get("Idempotent-Replayed"), "true")

    def test_human_without_key_can_create_same_title_twice(self):
        st, proj, _ = self.call("POST", "/api/projects", {"name": "P", "repo_path": ""}, token=self.op["token"])
        st, board, _ = self.call("POST", f"/api/projects/{proj['id']}/boards", {"name": "Main"}, token=self.op["token"])
        body = {"title": "Same", "acceptance_criteria": "ac", "verification_instructions": "vi", "status": "Pending"}
        st1, a, _ = self.call("POST", f"/api/boards/{board['id']}/cards", body, token=self.op["token"])
        st2, b, _ = self.call("POST", f"/api/boards/{board['id']}/cards", body, token=self.op["token"])
        self.assertEqual((st1, st2), (201, 201))
        self.assertNotEqual(a["id"], b["id"])


class DuplicateProtectionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "t.db")
        db.init_db(self.db_path)
        self.conn = db.connect(self.db_path)
        self.op = service._get_actor_row(self.conn, service.create_actor(self.conn, "operator", "human")["id"])
        self.b1 = service._get_actor_row(self.conn, service.create_actor(self.conn, "builder-1", "agent")["id"])
        self.b2 = service._get_actor_row(self.conn, service.create_actor(self.conn, "builder-2", "agent")["id"])
        self.project = service.create_project(self.conn, self.op, "P", repo_path="")
        self.board = service.create_board(self.conn, self.op, self.project["id"], "Main")

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_agent_idea_duplicate_returns_existing(self):
        i1 = service.create_idea(self.conn, self.b1, "Build a tetris game", scope="project")
        i2 = service.create_idea(self.conn, self.b1, "  build   a TETRIS game ", scope="project")
        self.assertEqual(i1["id"], i2["id"])
        self.assertTrue(i2.get("deduplicated"))
        # another actor can still capture their own idea
        i3 = service.create_idea(self.conn, self.b2, "Build a tetris game", scope="project")
        self.assertNotEqual(i1["id"], i3["id"])
        # human is not blocked by the agent dedupe
        h1 = service.create_idea(self.conn, self.op, "Build a tetris game", scope="project")
        h2 = service.create_idea(self.conn, self.op, "Build a tetris game", scope="project")
        self.assertNotEqual(h1["id"], h2["id"])
        # once dismissed, agent can capture it again
        service.dismiss_idea(self.conn, self.op, i1["id"], "no")
        i4 = service.create_idea(self.conn, self.b1, "Build a tetris game", scope="project")
        self.assertNotEqual(i1["id"], i4["id"])
        n = self.conn.execute("SELECT COUNT(*) FROM ideas WHERE created_by=? AND title LIKE 'Build%'", (self.b1["id"],)).fetchone()[0]
        self.assertEqual(n, 2)

    def test_agent_child_card_duplicate_returns_existing(self):
        epic = service.create_card(self.conn, self.op, self.board["id"], "Epic", kind="epic")
        reg = tools.ToolRegistry(self.conn, self.b1, self.tmp.name, role="builder")
        c1 = reg.board.create_child_card(epic["id"], "Add tests")
        c2 = reg.board.create_child_card(epic["id"], "  add   TESTS ")
        self.assertEqual(c1["id"], c2["id"])
        self.assertTrue(c2.get("existing"))
        n = self.conn.execute("SELECT COUNT(*) FROM cards WHERE parent_card_id=?", (epic["id"],)).fetchone()[0]
        self.assertEqual(n, 1)


class RetentionCleanupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "t.db")
        self.storage = os.path.join(self.tmp.name, "storage")
        self.ws_root = os.path.join(self.tmp.name, "workspaces")
        os.makedirs(self.storage)
        os.makedirs(self.ws_root)
        db.init_db(self.db_path)
        self.conn = db.connect(self.db_path)
        op = service.create_actor(self.conn, "operator", "human")
        self.op = service._get_actor_row(self.conn, op["id"])
        self.op_token = op["token"]
        b1 = service.create_actor(self.conn, "builder-1", "agent")
        self.b1 = service._get_actor_row(self.conn, b1["id"])
        self.b1_token = b1["token"]
        rev = service.create_actor(self.conn, "reviewer-1", "agent")
        self.rev = service._get_actor_row(self.conn, rev["id"])
        self.project = service.create_project(self.conn, self.op, "P", repo_path="")
        self.board = service.create_board(self.conn, self.op, self.project["id"], "Main")

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _task(self, title):
        return service.create_card(self.conn, self.op, self.board["id"], title, acceptance_criteria="ac", verification_instructions="vi", status="Pending")

    def _mk_ws(self, name, age_seconds):
        path = os.path.join(self.ws_root, "builder-1", name)
        os.makedirs(path, exist_ok=True)
        with open(os.path.join(path, "file.txt"), "w", encoding="utf-8") as fh:
            fh.write("data" * 100)
        old = time.time() - age_seconds
        os.utime(path, (old, old))
        os.utime(os.path.join(path, "file.txt"), (old, old))
        return path

    def test_workspace_and_orphan_artifact_cleanup(self):
        # active In Progress card workspace must be kept even if old
        t_active = self._task("Active")
        c = service.claim_card(self.conn, self.b1, t_active["id"])
        ws_active = self._mk_ws(f"card-{t_active['id']}-attempt-{c['attempt']['id']}", 30 * 86400)
        self.conn.execute("UPDATE attempts SET workspace_ref=? WHERE id=?", (ws_active, c["attempt"]["id"]))
        self.conn.commit()
        # Needs Improvement card workspace must be kept
        t_ni = self._task("NeedsImp")
        cni = service.claim_card(self.conn, self.b1, t_ni["id"])
        service.finish_attempt(self.conn, self.b1, cni["attempt"]["id"], "succeeded", summary="ok")
        rv = service.claim_review(self.conn, self.rev, t_ni["id"])
        service.finish_attempt(self.conn, self.rev, rv["attempt"]["id"], "needs_improvement", evidence="fix", summary="fix")
        ws_ni = self._mk_ws(f"card-{t_ni['id']}-attempt-{cni['attempt']['id']}", 30 * 86400)
        self.conn.execute("UPDATE attempts SET workspace_ref=? WHERE id=?", (ws_ni, cni["attempt"]["id"]))
        self.conn.commit()
        # terminal Done card workspace old -> deleted; fresh -> kept
        t_done_old = self._task("DoneOld")
        cd = service.claim_card(self.conn, self.b1, t_done_old["id"])
        service.finish_attempt(self.conn, self.b1, cd["attempt"]["id"], "succeeded", summary="ok")
        ws_done_old = self._mk_ws(f"card-{t_done_old['id']}-attempt-{cd['attempt']['id']}", 30 * 86400)
        self.conn.execute("UPDATE attempts SET workspace_ref=? WHERE id=?", (ws_done_old, cd["attempt"]["id"]))
        service.override_status(self.conn, self.op, t_done_old["id"], "Done", "manual")
        t_done_fresh = self._task("DoneFresh")
        cf = service.claim_card(self.conn, self.b1, t_done_fresh["id"])
        service.finish_attempt(self.conn, self.b1, cf["attempt"]["id"], "succeeded", summary="ok")
        ws_done_fresh = self._mk_ws(f"card-{t_done_fresh['id']}-attempt-{cf['attempt']['id']}", 60)
        self.conn.execute("UPDATE attempts SET workspace_ref=? WHERE id=?", (ws_done_fresh, cf["attempt"]["id"]))
        service.override_status(self.conn, self.op, t_done_fresh["id"], "Done", "manual")
        # orphan workspace old -> deleted, fresh -> kept
        ws_orphan_old = self._mk_ws("card-999-attempt-1", 30 * 86400)
        ws_orphan_fresh = self._mk_ws("card-998-attempt-1", 60)

        # artifact known file old -> kept; orphan file old -> deleted; orphan fresh -> kept
        known_rel = "artifacts/1/known_transcript.jsonl"
        known_full = os.path.join(self.storage, known_rel)
        os.makedirs(os.path.dirname(known_full), exist_ok=True)
        with open(known_full, "wb") as fh:
            fh.write(b"known")
        old = time.time() - 30 * 86400
        os.utime(known_full, (old, old))
        self.conn.execute(
            "INSERT INTO artifacts (card_id, attempt_id, kind, filename, content_type, size_bytes, sha256, storage_path, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (t_active["id"], c["attempt"]["id"], "transcript", "known_transcript.jsonl", "text/plain", 5, "0" * 64, known_rel, db.now()),
        )
        self.conn.commit()
        orphan_old = os.path.join(self.storage, "artifacts", "1", "orphan_old.bin")
        with open(orphan_old, "wb") as fh:
            fh.write(b"x" * 50)
        os.utime(orphan_old, (old, old))
        orphan_fresh = os.path.join(self.storage, "artifacts", "1", "orphan_fresh.bin")
        with open(orphan_fresh, "wb") as fh:
            fh.write(b"y" * 10)
        os.utime(orphan_fresh, (time.time(), time.time()))

        # dry run first: nothing removed
        dry = service.cleanup_storage(self.conn, self.storage, self.ws_root, workspace_keep_days=7, orphan_grace_seconds=3600, dry_run=True)
        self.assertTrue(dry["dry_run"])
        self.assertTrue(os.path.isdir(ws_done_old))
        self.assertTrue(os.path.isfile(orphan_old))

        res = service.cleanup_storage(self.conn, self.storage, self.ws_root, workspace_keep_days=7, orphan_grace_seconds=3600)
        self.assertTrue(os.path.isdir(ws_active))
        self.assertTrue(os.path.isdir(ws_ni))
        self.assertFalse(os.path.exists(ws_done_old))
        self.assertTrue(os.path.isdir(ws_done_fresh))
        self.assertFalse(os.path.exists(ws_orphan_old))
        self.assertTrue(os.path.isdir(ws_orphan_fresh))
        self.assertTrue(os.path.isfile(known_full))
        self.assertFalse(os.path.exists(orphan_old))
        self.assertTrue(os.path.isfile(orphan_fresh))
        self.assertGreater(res["bytes_freed"], 0)
        self.assertIn(f"builder-1/card-{t_done_old['id']}-attempt-{cd['attempt']['id']}", res["removed_workspaces"])
        events = self.conn.execute("SELECT * FROM events WHERE type='storage_cleanup'").fetchall()
        self.assertEqual(len(events), 1)

    def test_maintenance_cleanup_api_requires_human(self):
        tmp_srv = server_mod.create_server("127.0.0.1", 0, self.db_path, self.storage, quiet=True, auth_mode="token", workspace_root=self.ws_root)
        port = tmp_srv.server_address[1]
        th = threading.Thread(target=tmp_srv.serve_forever, daemon=True)
        th.start()
        try:
            def call(method, path, body, token):
                req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=json.dumps(body).encode() if body is not None else None, method=method, headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
                try:
                    with urllib.request.urlopen(req) as r:
                        return r.status, json.loads(r.read())
                except urllib.error.HTTPError as e:
                    return e.code, json.loads(e.read())
            st, err = call("POST", "/api/maintenance/cleanup", {"dry_run": True}, self.b1_token)
            self.assertEqual((st, err["error"]["code"]), (403, "forbidden"))
            st, res = call("POST", "/api/maintenance/cleanup", {"dry_run": True}, self.op_token)
            self.assertEqual(st, 200)
            self.assertTrue(res["dry_run"])
        finally:
            tmp_srv.shutdown()
            tmp_srv.server_close()


if __name__ == "__main__":
    unittest.main()
