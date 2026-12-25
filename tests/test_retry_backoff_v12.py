"""Tests for work-attempt retry backoff: failed attempts schedule exponential next_attempt_at
(capped per project policy), claims return 429 retry_backoff, ready queue skips cards in
backoff, success/override/unblock/approve clear it, and quarantine still wins at max attempts."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from swarmboard import db, server as server_mod, service


class RetryBackoffBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "t.db")
        self.storage = os.path.join(self.tmp.name, "storage")
        os.makedirs(self.storage)
        db.init_db(self.db_path)
        self.conn = db.connect(self.db_path)
        op = service.create_actor(self.conn, "operator", "human")
        self.op = service._get_actor_row(self.conn, op["id"])
        self.op_token = op["token"]
        b1 = service.create_actor(self.conn, "builder-1", "agent")
        self.b1 = service._get_actor_row(self.conn, b1["id"])
        self.b1_token = b1["token"]
        b2 = service.create_actor(self.conn, "builder-2", "agent")
        self.b2 = service._get_actor_row(self.conn, b2["id"])
        self.b2_token = b2["token"]
        rev = service.create_actor(self.conn, "reviewer-1", "agent")
        self.rev = service._get_actor_row(self.conn, rev["id"])
        self.project = service.create_project(
            self.conn, self.op, "P", repo_path="",
            retry_backoff_seconds=10, retry_backoff_max_seconds=25, max_work_attempts=5,
        )
        self.board = service.create_board(self.conn, self.op, self.project["id"], "Main")

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _task(self, title="Task"):
        return service.create_card(self.conn, self.op, self.board["id"], title, acceptance_criteria="ac", verification_instructions="vi", status="Pending")

    def _fail_once(self, task, actor=None):
        actor = actor or self.b1
        c = service.claim_card(self.conn, actor, task["id"])
        return service.finish_attempt(self.conn, actor, c["attempt"]["id"], "failed", summary="boom", error="boom")

    def _clear_backoff(self, task):
        self.conn.execute("UPDATE cards SET next_attempt_at=? WHERE id=?", (db.now() - 1, task["id"]))
        self.conn.commit()


class RetryBackoffTest(RetryBackoffBase):
    def test_exponential_backoff_cap_and_claim_rejection(self):
        t = self._task()
        before = db.now()
        r1 = self._fail_once(t)
        card = r1["card"]
        self.assertEqual(card["status"], "Pending")
        self.assertTrue(card["retry_pending"])
        self.assertFalse(card["is_claimable"])
        self.assertGreaterEqual(card["next_attempt_at"], before + 9)
        self.assertLessEqual(card["next_attempt_at"], db.now() + 10.5)
        self.assertGreaterEqual(card["retry_after_seconds"], 8)
        events = [e for e in service.list_events(self.conn, t["id"]) if e["type"] == "retry_scheduled"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["payload"]["delay_seconds"], 10.0)
        self.assertEqual(events[0]["payload"]["failed_attempts"], 1)
        # ready queue excludes the card while in backoff
        self.assertEqual(service.list_cards(self.conn, status="Pending", ready_only=True), [])
        # explicit claim is rejected with 429 retry_backoff + details
        with self.assertRaises(service.ApiError) as ctx:
            service.claim_card(self.conn, self.b2, t["id"])
        self.assertEqual((ctx.exception.status, ctx.exception.code), (429, "retry_backoff"))
        self.assertGreaterEqual(ctx.exception.extra["retry_after_seconds"], 8)
        self.assertIn("next_attempt_at", ctx.exception.extra)
        # after backoff elapses, claim succeeds; second failure doubles delay; third is capped at 25
        self._clear_backoff(t)
        self.assertEqual(len(service.list_cards(self.conn, status="Pending", ready_only=True)), 1)
        self._fail_once(t)
        card2 = service._get_card_row(self.conn, t["id"])
        self.assertAlmostEqual(card2["next_attempt_at"] - db.now(), 20, delta=1.5)
        self._clear_backoff(t)
        self._fail_once(t)
        card3 = service._get_card_row(self.conn, t["id"])
        self.assertAlmostEqual(card3["next_attempt_at"] - db.now(), 25, delta=1.5)
        self._clear_backoff(t)
        self._fail_once(t)
        card4 = service._get_card_row(self.conn, t["id"])
        self.assertAlmostEqual(card4["next_attempt_at"] - db.now(), 25, delta=1.5)
        self.assertEqual(card4["status"], "Pending")
        delays = [e["payload"]["delay_seconds"] for e in service.list_events(self.conn, t["id"]) if e["type"] == "retry_scheduled"]
        self.assertEqual(delays, [10.0, 20.0, 25.0, 25.0])

    def test_quarantine_wins_over_backoff_and_unblock_clears(self):
        service.update_project(self.conn, self.op, self.project["id"], {"max_work_attempts": 2})
        t = self._task()
        self._fail_once(t)
        self._clear_backoff(t)
        r2 = self._fail_once(t)
        card = r2["card"]
        self.assertEqual(card["status"], "Blocked")
        self.assertIsNone(card["next_attempt_at"])
        self.assertFalse(card["retry_pending"])
        events = service.list_events(self.conn, t["id"])
        self.assertEqual(len([e for e in events if e["type"] == "retry_scheduled"]), 1)
        self.assertEqual(len([e for e in events if e["type"] == "quarantined"]), 1)
        un = service.unblock_card(self.conn, self.op, t["id"], "retry after human review")
        self.assertEqual(un["status"], "Pending")
        self.assertIsNone(un["next_attempt_at"])
        self.assertTrue(un["is_claimable"])

    def test_zero_backoff_disables_delay(self):
        p2 = service.create_project(self.conn, self.op, "P2", repo_path="", retry_backoff_seconds=0, retry_backoff_max_seconds=0)
        b2 = service.create_board(self.conn, self.op, p2["id"], "Main")
        t = service.create_card(self.conn, self.op, b2["id"], "Fast", acceptance_criteria="ac", verification_instructions="vi", status="Pending")
        self._fail_once(t)
        card = service._get_card_row(self.conn, t["id"])
        self.assertIsNone(card["next_attempt_at"])
        self.assertEqual([e for e in service.list_events(self.conn, t["id"]) if e["type"] == "retry_scheduled"], [])
        c = service.claim_card(self.conn, self.b2, t["id"])
        self.assertEqual(c["card"]["status"], "In Progress")

    def test_success_and_override_clear_backoff(self):
        t = self._task()
        self._fail_once(t)
        self._clear_backoff(t)
        c = service.claim_card(self.conn, self.b1, t["id"])
        fin = service.finish_attempt(self.conn, self.b1, c["attempt"]["id"], "succeeded", summary="done")
        self.assertEqual(fin["card"]["status"], "Pending Review")
        self.assertIsNone(fin["card"]["next_attempt_at"])
        rv = service.claim_review(self.conn, self.rev, t["id"])
        service.finish_attempt(self.conn, self.rev, rv["attempt"]["id"], "verified", evidence="ok", summary="ok")
        # separate card: override clears pending backoff
        t2 = self._task("Override me")
        self._fail_once(t2)
        self.assertTrue(service._get_card_row(self.conn, t2["id"])["next_attempt_at"] > db.now())
        ov = service.override_status(self.conn, self.op, t2["id"], "Pending", "human reset")
        self.assertIsNone(ov["next_attempt_at"])
        self.assertTrue(ov["is_claimable"])

    def test_policy_validation_and_exposure(self):
        p = service.get_project(self.conn, self.project["id"])
        self.assertEqual((p["retry_backoff_seconds"], p["retry_backoff_max_seconds"]), (10.0, 25.0))
        with self.assertRaises(service.ApiError) as ctx:
            service.update_project(self.conn, self.op, self.project["id"], {"retry_backoff_seconds": -1})
        self.assertEqual((ctx.exception.status, ctx.exception.code), (400, "invalid_policy"))
        with self.assertRaises(service.ApiError) as ctx:
            service.update_project(self.conn, self.op, self.project["id"], {"retry_backoff_seconds": 50, "retry_backoff_max_seconds": 10})
        self.assertEqual((ctx.exception.status, ctx.exception.code), (400, "invalid_policy"))
        upd = service.update_project(self.conn, self.op, self.project["id"], {"retry_backoff_seconds": 5, "retry_backoff_max_seconds": 30})
        self.assertEqual((upd["retry_backoff_seconds"], upd["retry_backoff_max_seconds"]), (5.0, 30.0))

    def test_api_claim_returns_429_retry_backoff(self):
        t = self._task()
        self._fail_once(t)
        srv = server_mod.create_server("127.0.0.1", 0, self.db_path, self.storage, quiet=True, auth_mode="token")
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/cards/{t['id']}/claim",
                data=b"{}", method="POST",
                headers={"Authorization": "Bearer " + self.b2_token, "Content-Type": "application/json"},
            )
            try:
                urllib.request.urlopen(req)
                self.fail("expected 429")
            except urllib.error.HTTPError as e:
                body = json.loads(e.read())
                self.assertEqual(e.code, 429)
                self.assertEqual(body["error"]["code"], "retry_backoff")
                self.assertGreaterEqual(body["error"]["retry_after_seconds"], 8)
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
