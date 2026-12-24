from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest

from swarmboard import db, dispatcher as dispatcher_mod, server, service
from swarmboard.client import ClientError, SwarmboardClient


class DispatcherTest(unittest.TestCase):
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
        self.worker3 = service.create_actor(self.conn, "worker-3", "agent", "Worker 3")
        self.srv = server.create_server("127.0.0.1", 0, self.db_path, self.storage, quiet=True, auth_mode="token")
        self.port = self.srv.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()
        self.admin_c = SwarmboardClient(url=self.url, token=self.admin["token"], claims_file=self.claims)
        self.clients = {
            "worker-1": SwarmboardClient(url=self.url, token=self.worker1["token"], claims_file=self.claims),
            "worker-2": SwarmboardClient(url=self.url, token=self.worker2["token"], claims_file=self.claims),
            "worker-3": SwarmboardClient(url=self.url, token=self.worker3["token"], claims_file=self.claims),
        }
        self.board = self.admin_c.request("POST", "/api/boards", json_body={"name": "Dispatch Board"})

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.conn.close()
        self.tmp.cleanup()

    def make_card(self, title, labels=None, status="Ready"):
        body = {"title": title, "status": status}
        if labels:
            body["labels"] = labels
        return self.admin_c.request("POST", f"/api/boards/{self.board['id']}/cards", json_body=body)

    def workers(self, **overrides):
        base = [
            {"handle": "worker-1", "token": self.worker1["token"], "max_slots": 1},
            {"handle": "worker-2", "token": self.worker2["token"], "max_slots": 1},
            {"handle": "worker-3", "token": self.worker3["token"], "max_slots": 1},
        ]
        for w in base:
            w.update(overrides.get(w["handle"], {}))
        return base

    def make_launcher(self, active, conflicts=None, fail_ids=None, worker_labels=None):
        fail_ids = set(fail_ids or [])

        def launcher(card, worker):
            if card["id"] in fail_ids:
                raise ClientError(409, "card_claimed", "already claimed")
            wc = self.clients[worker["handle"]]
            try:
                wc.claim(card["id"])
            except ClientError as exc:
                if conflicts is not None:
                    conflicts.append((card["id"], exc.code))
                raise
            att = wc.start_attempt(card["id"], runner="fake", model="fake")
            active.append({"card_id": card["id"], "worker": worker["handle"], "attempt_id": att["id"]})
            return att

        return launcher

    def finish_active(self, active, idx, status="succeeded"):
        entry = active.pop(idx)
        self.clients[entry["worker"]].finish_attempt(entry["attempt_id"], status, summary="done")

    # -- tests ------------------------------------------------------------
    def test_fills_slots_respects_budget_and_no_double_claims(self):
        cards = [self.make_card(f"Card {i}") for i in range(5)]
        active = []
        conflicts = []
        disp = dispatcher_mod.Dispatcher(
            self.admin_c,
            self.workers(),
            max_slots=3,
            human_reserve=1,  # swarm budget = 2
            planner_threshold=0,
            launcher=self.make_launcher(active, conflicts),
            backoff_seconds=0,
        )
        s1 = disp.tick()
        self.assertEqual(len(s1["launched"]), 2)
        self.assertEqual(len(active), 2)
        self.assertEqual(len({x["card_id"] for x in active}), 2)
        self.assertEqual(len({x["worker"] for x in active}), 2)
        # full budget: no new launches
        s2 = disp.tick()
        self.assertEqual(s2["active_slots"], 2)
        self.assertEqual(s2["free_slots"], 0)
        self.assertEqual(s2["launched"], [])
        self.assertEqual(len(active), 2)
        # finish one -> slot frees, third distinct card launches
        self.finish_active(active, 0)
        s3 = disp.tick()
        self.assertEqual(len(s3["launched"]), 1)
        self.assertEqual(len(active), 2)
        launched_ids = [x["card_id"] for x in active] + []
        self.assertEqual(len(set(launched_ids)), 2)
        all_ids = {c["id"] for c in cards}
        self.assertTrue(set(launched_ids).issubset(all_ids))
        # never more than 2 active in the test's launcher
        self.assertLessEqual(len(active), 2)
        self.assertEqual(conflicts, [])
        self.assertEqual(disp.metrics()["launches"], 3)
        # every launched card is actively claimed; ready queue excludes them
        ready_ids = {c["id"] for c in self.admin_c.cards(ready=True)}
        self.assertTrue(set(launched_ids).isdisjoint(ready_ids))

    def test_conflict_handling_and_preclaimed_not_selected(self):
        c1 = self.make_card("Conflict card")
        c2 = self.make_card("Good card")
        # pre-claim another card; it must not be selected
        c3 = self.make_card("Preclaimed card")
        self.clients["worker-3"].claim(c3["id"])
        active = []
        conflicts = []
        disp = dispatcher_mod.Dispatcher(
            self.admin_c,
            self.workers(),
            max_slots=2,
            human_reserve=0,
            planner_threshold=0,
            launcher=self.make_launcher(active, conflicts, fail_ids=[c1["id"]]),
        )
        s = disp.tick()
        self.assertEqual(disp.metrics()["conflicts"], 1)
        self.assertEqual(len(s["launched"]), 1)
        self.assertEqual(s["launched"][0]["card_id"], c2["id"])
        self.assertIn({"card_id": c1["id"], "reason": "conflict"}, s["skipped"])
        self.assertNotIn(c3["id"], [x["card_id"] for x in active])

    def test_retry_policy_backoff_and_max_attempts(self):
        c_backoff = self.make_card("Backoff card")
        # one failed attempt on c_backoff
        wc = self.clients["worker-1"]
        wc.claim(c_backoff["id"])
        a = wc.start_attempt(c_backoff["id"], runner="fake")
        wc.finish_attempt(a["id"], "failed", summary="fail once")
        c_max = self.make_card("Max attempts card")
        wc2 = self.clients["worker-2"]
        for _ in range(2):
            wc2.claim(c_max["id"])
            a2 = wc2.start_attempt(c_max["id"], runner="fake")
            wc2.finish_attempt(a2["id"], "failed", summary="fail")
        active = []
        disp = dispatcher_mod.Dispatcher(
            self.admin_c,
            self.workers(),
            max_slots=3,
            human_reserve=0,
            max_attempts=2,
            backoff_seconds=3600,
            planner_threshold=0,
            launcher=self.make_launcher(active),
        )
        s = disp.tick()
        self.assertEqual(s["launched"], [])
        self.assertEqual(disp.metrics()["backoff_skipped"], 1)
        self.assertEqual(disp.metrics()["max_attempts_skipped"], 1)
        self.assertIn({"card_id": c_backoff["id"], "reason": "backoff"}, s["skipped"])
        self.assertIn({"card_id": c_max["id"], "reason": "max_attempts"}, s["skipped"])
        # no backoff: c_backoff launches, c_max stays skipped
        disp.backoff_seconds = 0
        s2 = disp.tick()
        self.assertEqual([x["card_id"] for x in s2["launched"]], [c_backoff["id"]])
        self.assertEqual(disp.metrics()["max_attempts_skipped"], 2)

    def test_planner_trigger_threshold_cooldown_and_pause(self):
        cards = [self.make_card("P1"), self.make_card("P2")]
        triggers = []
        launches = []
        pause_file = os.path.join(self.tmp.name, "pause.flag")

        def launcher(card, worker):
            launches.append(card["id"])

        disp = dispatcher_mod.Dispatcher(
            self.admin_c,
            self.workers(),
            max_slots=2,
            human_reserve=0,
            planner_threshold=3,
            planner_cooldown_seconds=3600,
            planner_hook=triggers.append,
            pause_file=pause_file,
            launcher=launcher,
        )
        # below threshold -> planner triggers once
        s1 = disp.tick()
        self.assertTrue(s1["planner_triggered"])
        self.assertEqual(len(triggers), 1)
        self.assertEqual(triggers[0]["ready_count"], 2)
        self.assertEqual(len(launches), 2)  # launcher is a no-op so cards stay ready
        # cooldown suppresses repeat
        s2 = disp.tick()
        self.assertFalse(s2["planner_triggered"])
        self.assertEqual(len(triggers), 1)
        # cooldown elapsed -> triggers again
        disp.planner_cooldown_seconds = 0
        s3 = disp.tick()
        self.assertTrue(s3["planner_triggered"])
        self.assertEqual(len(triggers), 2)
        # pause file stops new admissions and planner triggers
        with open(pause_file, "w") as fh:
            fh.write("pause")
        launches_before = len(launches)
        s4 = disp.tick()
        self.assertTrue(s4["paused"])
        self.assertEqual(s4["launched"], [])
        self.assertFalse(s4["planner_triggered"])
        self.assertEqual(len(launches), launches_before)
        self.assertGreaterEqual(disp.metrics()["pause_ticks"], 1)
        # remove pause file -> admissions resume
        os.unlink(pause_file)
        s5 = disp.tick()
        self.assertFalse(s5["paused"])
        self.assertEqual(len(s5["launched"]), 2)
        self.assertGreater(len(launches), launches_before)
        # above threshold -> no planner trigger
        more = [self.make_card(f"Extra {i}") for i in range(4)]
        triggers.clear()
        disp.planner_cooldown_seconds = 0
        disp.launcher = lambda card, worker: None
        s6 = disp.tick()
        self.assertGreaterEqual(s6["ready_count"], 3)
        self.assertFalse(s6["planner_triggered"])
        self.assertEqual(len(triggers), 0)

    def test_stale_lease_detection_and_label_worker_matching(self):
        stale = self.make_card("Stale card", labels=["backend"])
        self.clients["worker-1"].claim(stale["id"], lease_seconds=10)
        self.conn.execute("UPDATE cards SET lease_expires_at=? WHERE id=?", (db.now() - 100, stale["id"]))
        self.conn.commit()
        fresh = self.make_card("Fresh card", labels=["frontend"])
        active = []
        workers = [
            {"handle": "worker-1", "token": self.worker1["token"], "labels": ["backend"], "max_slots": 1},
            {"handle": "worker-2", "token": self.worker2["token"], "labels": ["frontend"], "max_slots": 1},
        ]
        disp = dispatcher_mod.Dispatcher(
            self.admin_c,
            workers,
            max_slots=3,
            human_reserve=0,
            planner_threshold=0,
            backoff_seconds=0,
            launcher=self.make_launcher(active),
        )
        s = disp.tick()
        self.assertGreaterEqual(s["stale_leases"], 1)
        self.assertGreaterEqual(disp.metrics()["stale_leases_seen"], 1)
        launched = {x["card_id"]: x["worker"] for x in s["launched"]}
        self.assertEqual(launched.get(stale["id"]), "worker-1")
        self.assertEqual(launched.get(fresh["id"]), "worker-2")
        # second tick: stale card is now actively claimed; no duplicate launch
        s2 = disp.tick()
        self.assertEqual(s2["stale_leases"], 0)
        self.assertEqual(s2["launched"], [])

    def test_default_launcher_passes_credentials_via_env_not_argv(self):
        from unittest import mock

        captured = []

        class FakeProc:
            pid = 4242

            def poll(self):
                return None

        def fake_popen(cmd, **kwargs):
            captured.append({"cmd": list(cmd), "kwargs": kwargs})
            return FakeProc()

        disp = dispatcher_mod.Dispatcher(
            self.admin_c,
            [{"handle": "worker-1", "token": self.worker1["token"], "max_slots": 1}],
            max_slots=2,
            human_reserve=0,
            planner_threshold=0,
            launcher=None,
        )
        with mock.patch.object(dispatcher_mod.subprocess, "Popen", side_effect=fake_popen):
            disp._default_launch({"id": 5}, {"handle": "worker-1", "token": "super-secret-token", "exec": "mock"})
            disp._default_launch({"id": 6}, {"handle": "worker-2", "token_file": "/tmp/worker2.token", "exec": "mock"})
            disp._default_launch({"id": 7}, {"handle": "worker-3", "actor": "worker-3", "exec": "mock"})
            disp._default_launch({"id": 8}, {"handle": "worker-4", "exec": "mock"})
        self.assertEqual(len(captured), 4)
        # 1) worker token -> env SWARMBOARD_TOKEN, never argv
        cmd1, env1 = captured[0]["cmd"], captured[0]["kwargs"]["env"]
        self.assertNotIn("--token", cmd1)
        self.assertNotIn("super-secret-token", " ".join(cmd1))
        self.assertEqual(env1["SWARMBOARD_TOKEN"], "super-secret-token")
        # 2) worker token_file -> env SWARMBOARD_TOKEN_FILE, not argv
        cmd2, env2 = captured[1]["cmd"], captured[1]["kwargs"]["env"]
        self.assertNotIn("--token-file", cmd2)
        self.assertNotIn("/tmp/worker2.token", " ".join(cmd2))
        self.assertEqual(env2["SWARMBOARD_TOKEN_FILE"], "/tmp/worker2.token")
        # 3) worker actor -> env SWARMBOARD_ACTOR, not argv
        cmd3, env3 = captured[2]["cmd"], captured[2]["kwargs"]["env"]
        self.assertNotIn("--actor", cmd3)
        self.assertEqual(env3["SWARMBOARD_ACTOR"], "worker-3")
        # 4) fallback to dispatcher client credentials via env (no token/token-file/actor in argv)
        cmd4, env4 = captured[3]["cmd"], captured[3]["kwargs"]["env"]
        self.assertNotIn("--token", cmd4)
        self.assertNotIn("--token-file", cmd4)
        self.assertNotIn("--actor", cmd4)
        self.assertEqual(env4.get("SWARMBOARD_TOKEN"), self.admin["token"])
        # worker handle env + card flag present
        self.assertEqual(env1["SWARMBOARD_WORKER_HANDLE"], "worker-1")
        self.assertIn("--card", cmd1)
        self.assertEqual(cmd1[cmd1.index("--card") + 1], "5")


if __name__ == "__main__":
    unittest.main()
