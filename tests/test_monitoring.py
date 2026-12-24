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

from swarmboard import cli, db, monitoring, server, service
from swarmboard.client import SwarmboardClient


class MonitoringTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "test.db")
        self.storage = os.path.join(self.tmp.name, "storage")
        self.claims = os.path.join(self.tmp.name, "claims.json")
        db.init_db(self.db_path)
        self.conn = db.connect(self.db_path)
        self.admin = service.create_actor(self.conn, "operator", "human", "Operator")
        self.worker = service.create_actor(self.conn, "worker-1", "agent", "Worker 1")
        self.worker2 = service.create_actor(self.conn, "worker-2", "agent", "Worker 2")
        self.srv = server.create_server("127.0.0.1", 0, self.db_path, self.storage, quiet=True, auth_mode="token")
        self.port = self.srv.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()
        self.admin_c = SwarmboardClient(url=self.url, token=self.admin["token"], claims_file=self.claims)
        self.worker_c = SwarmboardClient(url=self.url, token=self.worker["token"], claims_file=self.claims)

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
                return resp.status, ctype, (json.loads(raw.decode("utf-8")) if "application/json" in ctype else raw.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            ctype = exc.headers.get("Content-Type", "")
            return exc.code, ctype, (json.loads(raw.decode("utf-8")) if "application/json" in ctype else raw.decode("utf-8"))

    def mk_board(self, name="Monitor Board"):
        return self.admin_c.request("POST", "/api/boards", json_body={"name": name})

    def mk_card(self, board_id, title, status="Ready", labels=None, priority=0):
        body = {"title": title, "status": status, "priority": priority}
        if labels:
            body["labels"] = labels
        return self.admin_c.request("POST", f"/api/boards/{board_id}/cards", json_body=body)

    def insert_attempt(
        self,
        card_id,
        status,
        started_at,
        ended_at=None,
        *,
        actor_id=None,
        runner="r1",
        model="m1",
        prompt_tokens=0,
        completion_tokens=0,
        cost_usd=0.0,
        budget_seconds=None,
        max_steps=None,
        steps=None,
        summary=None,
        session_id=None,
    ) -> int:
        cur = self.conn.execute(
            """INSERT INTO attempts
               (card_id, actor_id, runner, model, status, started_at, ended_at, prompt_tokens, completion_tokens, cost_usd,
                budget_seconds, max_steps, steps, summary, session_id)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                card_id,
                actor_id if actor_id is not None else self.worker["id"],
                runner,
                model,
                status,
                started_at,
                ended_at,
                prompt_tokens,
                completion_tokens,
                cost_usd,
                budget_seconds,
                max_steps,
                steps,
                summary,
                session_id,
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def insert_event(self, card_id, attempt_id, type_, payload=None, *, actor_id=None, created_at=None):
        cur = self.conn.execute(
            "INSERT INTO events (card_id, attempt_id, actor_id, type, payload, created_at) VALUES (?,?,?,?,?,?)",
            (card_id, attempt_id, actor_id, type_, json.dumps(payload or {}), created_at or db.now()),
        )
        self.conn.commit()
        return int(cur.lastrowid)


class MonitoringMetricsTest(MonitoringTestBase):
    def build_scenario(self):
        """Synthetic ledger with deterministic timestamps relative to a fixed `now`."""
        now = 1_800_001_800.0  # half-past an hour, avoids bucket boundaries
        board = self.mk_board("Monitor Board")
        other = self.mk_board("Other Board")
        c1 = self.mk_card(board["id"], "Active work", status="In Progress", labels=["role:backend"])
        c2 = self.mk_card(board["id"], "Ready card", status="Ready", labels=["role:backend"])
        c3 = self.mk_card(board["id"], "Review card", status="Review")
        c4 = self.mk_card(board["id"], "Done verified", status="Done")
        c5 = self.mk_card(board["id"], "Expensive card", status="In Progress")
        c6 = self.mk_card(board["id"], "Stale card", status="In Progress")
        c7 = self.mk_card(other["id"], "Other card", status="Ready")
        # claims: c1 active (expiring soon), c5 active (not expiring), c6 expired
        self.conn.execute(
            "UPDATE cards SET owner_id=?, lease_expires_at=?, updated_at=? WHERE id=?",
            (self.worker["id"], now + 120, now - 10, c1["id"]),
        )
        self.conn.execute(
            "UPDATE cards SET owner_id=?, lease_expires_at=?, updated_at=? WHERE id=?",
            (self.worker2["id"], now + 3600, now - 10, c5["id"]),
        )
        self.conn.execute(
            "UPDATE cards SET owner_id=?, lease_expires_at=?, updated_at=? WHERE id=?",
            (self.worker["id"], now - 60, now - 7200, c6["id"]),
        )
        self.conn.execute("UPDATE cards SET verification_result='verified' WHERE id=?", (c4["id"],))
        self.conn.execute("UPDATE cards SET verification_result='disputed', status='Ready' WHERE id=?", (c7["id"],))
        self.conn.execute("UPDATE cards SET review_entered_at=? WHERE id=?", (now - 3600, c3["id"]))
        self.conn.commit()

        # attempt 1: running, over budget_seconds + max_steps on c1
        a1 = self.insert_attempt(
            c1["id"], "running", now - 600, runner="r1", model="m1", prompt_tokens=100, completion_tokens=50,
            cost_usd=0.5, budget_seconds=300, max_steps=5, steps=7, session_id="sess-run",
        )
        self.insert_event(c1["id"], a1, "model_call", {"prompt_tokens": 60, "completion_tokens": 30, "cost_usd": 0.3}, created_at=now - 500)
        self.insert_event(c1["id"], a1, "model_call", {"prompt_tokens": 40, "completion_tokens": 20, "cost_usd": 0.2}, created_at=now - 400)
        self.insert_event(c1["id"], a1, "tool_call", {"tool": "bash", "ok": True}, created_at=now - 300)
        # attempt 2: succeeded on c2, duration 120s, 2h ago
        a2 = self.insert_attempt(
            c2["id"], "succeeded", now - 7200, now - 7080, runner="r1", model="m1", prompt_tokens=200, completion_tokens=100,
            cost_usd=1.0, steps=3, summary="ok",
        )
        # attempt 3: failed on c2
        a3 = self.insert_attempt(
            c2["id"], "failed", now - 7100, now - 7000, runner="r1", model="m2", prompt_tokens=10, completion_tokens=5,
            cost_usd=0.1, summary="boom",
        )
        # attempt 4: preempted by human on c2 (event by human actor)
        a4 = self.insert_attempt(
            c2["id"], "preempted", now - 6900, now - 6800, runner="r2", model="m1", summary="preempted",
        )
        self.insert_event(
            c2["id"], a4, "attempt_finished", {"attempt_id": a4, "status": "preempted", "summary": "preempted"},
            actor_id=self.admin["id"], created_at=now - 6800,
        )
        # attempts 5-7: three failures on c3 -> repeated_failures
        for i in range(3):
            self.insert_attempt(
                c3["id"], "failed", now - 5000 + i * 100, now - 4950 + i * 100, runner="r2", model="m2",
                prompt_tokens=1, completion_tokens=1, cost_usd=0.01, summary=f"fail {i}",
            )
        # attempt 8: old succeeded on c4 (3 days ago, outside hourly window, inside daily)
        self.insert_attempt(
            c4["id"], "succeeded", now - 3 * 86400, now - 3 * 86400 + 60, runner="r1", model="m1",
            prompt_tokens=50, completion_tokens=25, cost_usd=0.25,
        )
        # attempt 9: expensive succeeded on c5 -> over_budget_card (cost > 5)
        self.insert_attempt(
            c5["id"], "succeeded", now - 300, now - 240, runner="r3", model="m3", prompt_tokens=500, completion_tokens=100,
            cost_usd=6.0,
        )
        return now, {"c1": c1, "c2": c2, "c3": c3, "c4": c4, "c5": c5, "c6": c6, "c7": c7, "board": board, "other": other, "a1": a1}

    def test_dashboard_metrics_calculations(self):
        now, cards = self.build_scenario()
        before = {t: self.conn.execute(f"SELECT COUNT(*) AS n FROM {t}").fetchone()["n"] for t in ("cards", "attempts", "events")}
        d = monitoring.dashboard_metrics(self.conn, now=now, max_slots=4, human_reserve=1)
        after = {t: self.conn.execute(f"SELECT COUNT(*) AS n FROM {t}").fetchone()["n"] for t in ("cards", "attempts", "events")}
        self.assertEqual(before, after)  # derived only, no writes
        self.assertEqual(d["generated_at"], now)
        # cards / boards / WIP
        self.assertEqual(d["cards"]["total"], 7)
        self.assertEqual(d["cards"]["by_status"]["In Progress"], 3)
        self.assertEqual(d["cards"]["by_status"]["Ready"], 2)
        self.assertEqual(d["cards"]["by_status"]["Review"], 1)
        self.assertEqual(d["cards"]["by_status"]["Done"], 1)
        self.assertEqual(d["cards"]["wip"], 3)
        self.assertEqual(d["cards"]["in_review"], 1)
        by_board = {b["board_id"]: b for b in d["cards"]["by_board"]}
        self.assertEqual(by_board[cards["board"]["id"]]["total"], 6)
        self.assertEqual(by_board[cards["board"]["id"]]["wip"], 3)
        self.assertEqual(by_board[cards["board"]["id"]]["in_review"], 1)
        self.assertEqual(by_board[cards["other"]["id"]]["total"], 1)
        self.assertEqual(len(d["cards"]["wip_cards"]), 3)
        # queue: c2 Ready + c6 expired In Progress are claimable; c7 disputed set to Ready too
        self.assertEqual(d["queue"]["ready"], 3)
        self.assertEqual(d["queue"]["review"], 1)
        self.assertEqual(d["queue"]["backlog"], 0)
        # claims / leases
        self.assertEqual(d["claims"]["active"], 2)
        self.assertEqual(d["claims"]["expiring_soon"], 1)
        self.assertEqual(d["claims"]["expired"], 1)
        lease_ids = {l["card_id"] for l in d["claims"]["active_leases"]}
        self.assertEqual(lease_ids, {cards["c1"]["id"], cards["c5"]["id"]})
        c1_lease = [l for l in d["claims"]["active_leases"] if l["card_id"] == cards["c1"]["id"]][0]
        self.assertAlmostEqual(c1_lease["seconds_remaining"], 120.0)
        self.assertTrue(c1_lease["expiring_soon"])
        # attempts / running / durations
        self.assertEqual(d["attempts"]["total"], 9)
        self.assertEqual(d["attempts"]["running"], 1)
        self.assertEqual(d["attempts"]["by_status"], {"running": 1, "succeeded": 3, "failed": 4, "preempted": 1})
        run = d["attempts"]["running_attempts"][0]
        self.assertEqual(run["attempt_id"], cards["a1"])
        self.assertEqual(run["card_id"], cards["c1"]["id"])
        self.assertEqual(run["runner"], "r1")
        self.assertEqual(run["model"], "m1")
        self.assertAlmostEqual(run["elapsed_seconds"], 600.0)
        self.assertAlmostEqual(run["budget_remaining_seconds"], -300.0)
        self.assertEqual(run["model_calls"], 2)
        self.assertEqual(run["tool_calls"], 1)
        self.assertEqual(run["event_count"], 3)
        # durations: a2=120, a3=100, a4=100, 3x50=150, old=60, a9=60 -> 8 finished with ended_at; avg/max
        dur = d["attempts"]["duration_seconds"]
        self.assertEqual(dur["count"], 8)
        self.assertEqual(dur["max"], 120.0)
        self.assertAlmostEqual(dur["total"], 120 + 100 + 100 + 50 * 3 + 60 + 60)
        self.assertAlmostEqual(dur["avg"], dur["total"] / 8)
        # slots
        self.assertEqual(d["slots"]["max_slots"], 4)
        self.assertEqual(d["slots"]["human_reserve"], 1)
        self.assertEqual(d["slots"]["swarm_budget"], 3)
        self.assertEqual(d["slots"]["active_slots"], 2)  # max(active claims 2, running 1)
        self.assertEqual(d["slots"]["free_slots"], 1)
        self.assertAlmostEqual(d["slots"]["utilization"], 2 / 3)
        # tokens / cost totals
        self.assertEqual(d["tokens"]["prompt"], 100 + 200 + 10 + 0 + 3 + 50 + 500)
        self.assertEqual(d["tokens"]["completion"], 50 + 100 + 5 + 0 + 3 + 25 + 100)
        self.assertEqual(d["tokens"]["total"], d["tokens"]["prompt"] + d["tokens"]["completion"])
        self.assertAlmostEqual(d["tokens"]["cost_usd"], 0.5 + 1.0 + 0.1 + 0 + 0.03 + 0.25 + 6.0)
        # throughput hourly/daily
        hourly = d["throughput"]["hourly"]
        self.assertEqual(len(hourly), 24)
        current_hour = hourly[-1]
        self.assertEqual(current_hour["attempts"], 2)  # a1 (now-600) and a9 (now-300)
        self.assertEqual(current_hour["prompt_tokens"], 600)
        self.assertEqual(current_hour["completion_tokens"], 150)
        self.assertAlmostEqual(current_hour["cost_usd"], 6.5)
        two_hours_ago = [b for b in hourly if b["bucket_start"] == int((now // 3600) * 3600) - 2 * 3600][0]
        self.assertEqual(two_hours_ago["attempts"], 3)  # a2, a3, a4 started 2h ago
        self.assertEqual(two_hours_ago["prompt_tokens"], 210)
        self.assertAlmostEqual(two_hours_ago["cost_usd"], 1.1)
        one_hour_ago = [b for b in hourly if b["bucket_start"] == int((now // 3600) * 3600) - 3600][0]
        self.assertEqual(one_hour_ago["attempts"], 3)  # the three c3 failures
        self.assertEqual(one_hour_ago["prompt_tokens"], 3)
        self.assertAlmostEqual(one_hour_ago["cost_usd"], 0.03)
        # old attempt (3 days ago) excluded from hourly totals
        self.assertEqual(sum(b["attempts"] for b in hourly), 8)
        daily = d["throughput"]["daily"]
        self.assertEqual(len(daily), 7)
        self.assertEqual(daily[-1]["attempts"], 8)
        self.assertEqual(daily[-4]["attempts"], 1)
        self.assertEqual(sum(b["attempts"] for b in daily), 9)
        # by runner / model / role
        self.assertEqual(d["by_runner"]["r1"]["attempts"], 4)
        self.assertEqual(d["by_runner"]["r1"]["prompt_tokens"], 360)
        self.assertEqual(d["by_runner"]["r1"]["succeeded"], 2)
        self.assertEqual(d["by_runner"]["r1"]["failed"], 1)
        self.assertEqual(d["by_runner"]["r2"]["failed"], 3)
        self.assertEqual(d["by_runner"]["r2"]["preempted"], 1)
        self.assertEqual(d["by_runner"]["r3"]["cost_usd"], 6.0)
        self.assertEqual(d["by_model"]["m2"]["attempts"], 4)
        self.assertEqual(d["by_role"]["backend"]["attempts"], 4)  # a1-a4 on c1/c2
        self.assertEqual(d["by_role"]["general"]["attempts"], 5)
        # failures / retries
        f = d["failures"]
        self.assertEqual(f["finished_attempts"], 8)
        self.assertEqual(f["failed"], 4)
        self.assertEqual(f["preempted"], 1)
        self.assertEqual(f["cancelled"], 0)
        self.assertAlmostEqual(f["failure_rate"], 5 / 8)
        # retryable attempts: c2 has 2 (failed+preempted) -> 1 retry; c3 has 3 -> 2 retries
        self.assertEqual(f["retry_attempts"], 3)
        self.assertEqual(f["retried_cards"], 2)
        self.assertAlmostEqual(f["retry_rate"], 2 / 5)  # 5 cards with attempts (c1..c5)
        self.assertEqual([x["card_id"] for x in f["repeated_failure_cards"]], [cards["c3"]["id"]])
        self.assertEqual(f["repeated_failure_cards"][0]["attempts"], 3)
        self.assertEqual(len(f["recent"]), 5)
        # preemption
        self.assertEqual(d["preemption"]["preempted_attempts"], 1)
        self.assertEqual(d["preemption"]["human_preemption_events"], 1)
        # verification
        self.assertEqual(d["verification"]["verified"], 1)
        self.assertEqual(d["verification"]["disputed"], 1)
        self.assertEqual(d["verification"]["total"], 2)
        self.assertAlmostEqual(d["verification"]["pass_rate"], 0.5)
        self.assertAlmostEqual(d["verification"]["dispute_rate"], 0.5)
        self.assertEqual(d["verification"]["in_review"], 1)
        self.assertAlmostEqual(d["verification"]["avg_time_in_review_seconds"], 3600.0)
        # alerts present in dashboard
        rules = {a["rule"] for a in d["alerts"]}
        self.assertIn("stuck_card", rules)
        self.assertIn("lease_expiring", rules)
        self.assertIn("over_budget_attempt", rules)
        self.assertIn("over_budget_card", rules)
        self.assertIn("repeated_failures", rules)

    def test_alert_rules_and_threshold_overrides(self):
        now, cards = self.build_scenario()
        alerts = monitoring.evaluate_alerts(self.conn, now=now)
        by_rule = {}
        for a in alerts:
            by_rule.setdefault(a["rule"], []).append(a)
        # stuck_card: only c6 (expired lease, critical)
        stuck = by_rule["stuck_card"]
        self.assertEqual([a["card_id"] for a in stuck], [cards["c6"]["id"]])
        self.assertEqual(stuck[0]["severity"], "critical")
        # lease_expiring: c1 (120s remaining)
        self.assertEqual([a["card_id"] for a in by_rule["lease_expiring"]], [cards["c1"]["id"]])
        # over_budget_attempt: a1 (elapsed 600 > 300 and steps 7 > 5)
        oba = by_rule["over_budget_attempt"]
        self.assertEqual([a["attempt_id"] for a in oba], [cards["a1"]])
        self.assertIn("elapsed", oba[0]["message"])
        self.assertIn("steps", oba[0]["message"])
        # over_budget_card: c5 cost 6 > 5
        self.assertEqual([a["card_id"] for a in by_rule["over_budget_card"]], [cards["c5"]["id"]])
        # repeated_failures: c3 with 3 fails (warning; critical at >= 6)
        rf = by_rule["repeated_failures"]
        self.assertEqual([a["card_id"] for a in rf], [cards["c3"]["id"]])
        self.assertEqual(rf[0]["severity"], "warning")
        self.assertEqual(rf[0]["value"], 3)
        # no runaway by default (elapsed 10m, 2 model calls, 1 tool call)
        self.assertNotIn("runaway_loop", by_rule)
        # override thresholds: runaway triggers on model calls > 1; repeated failures critical at >= 2; card cost > 0.2
        custom = monitoring.evaluate_alerts(
            self.conn,
            now=now,
            thresholds={
                "runaway_model_calls": 1,
                "repeated_failure_threshold": 1,
                "card_cost_usd": 0.2,
                "stuck_card_minutes": 1,
                "lease_expiring_seconds": 60,
            },
        )
        rules2 = {}
        for a in custom:
            rules2.setdefault(a["rule"], []).append(a)
        self.assertIn("runaway_loop", rules2)
        self.assertEqual([a["attempt_id"] for a in rules2["runaway_loop"]], [cards["a1"]])
        self.assertIn(cards["c2"]["id"], [a["card_id"] for a in rules2["repeated_failures"]])
        self.assertIn(cards["c3"]["id"], [a["card_id"] for a in rules2["repeated_failures"]])
        self.assertTrue(any(a["severity"] == "critical" for a in rules2["repeated_failures"]))
        self.assertNotIn("lease_expiring", rules2)  # c1 has 120s remaining > 60s
        # stuck_card with 1m threshold picks up c1/c5 too (updated_at now-10 -> not > 60s), still c6
        self.assertEqual([a["card_id"] for a in rules2["stuck_card"]], [cards["c6"]["id"]])
        # alert keys are stable and sorted by severity
        self.assertTrue(all("key" in a for a in custom))
        sev = [monitoring.SEVERITY_ORDER[a["severity"]] for a in custom]
        self.assertEqual(sev, sorted(sev))

    def test_notify_alerts_cooldown_dedupe_and_failures(self):
        now, _cards = self.build_scenario()
        alerts = monitoring.evaluate_alerts(self.conn, now=now)
        state_path = os.path.join(self.tmp.name, "alert_state.json")
        sent_payloads = []

        def poster(url, payload):
            sent_payloads.append((url, payload))

        first = monitoring.notify_alerts(alerts, "http://hook.example/alerts", state_path=state_path, cooldown_seconds=300, now=now, poster=poster)
        self.assertEqual(len(first["sent"]), len(alerts))
        self.assertEqual(first["suppressed"], [])
        self.assertEqual(len(sent_payloads), 1)
        self.assertEqual(sent_payloads[0][1]["kind"], "alerts")
        self.assertEqual(len(sent_payloads[0][1]["alerts"]), len(alerts))
        # within cooldown -> all suppressed, no webhook call
        second = monitoring.notify_alerts(alerts, "http://hook.example/alerts", state_path=state_path, cooldown_seconds=300, now=now + 60, poster=poster)
        self.assertEqual(second["sent"], [])
        self.assertEqual(len(second["suppressed"]), len(alerts))
        self.assertEqual(len(sent_payloads), 1)
        # after cooldown -> sent again
        third = monitoring.notify_alerts(alerts, "http://hook.example/alerts", state_path=state_path, cooldown_seconds=300, now=now + 400, poster=poster)
        self.assertEqual(len(third["sent"]), len(alerts))
        self.assertEqual(len(sent_payloads), 2)
        # failed webhook does not record state -> retries immediately
        state_path2 = os.path.join(self.tmp.name, "alert_state2.json")

        def failing(url, payload):
            raise OSError("webhook down")

        failed = monitoring.notify_alerts(alerts, "http://hook.example/alerts", state_path=state_path2, cooldown_seconds=300, now=now, poster=failing)
        self.assertEqual(failed["sent"], [])
        self.assertTrue(failed["errors"])
        retry = monitoring.notify_alerts(alerts, "http://hook.example/alerts", state_path=state_path2, cooldown_seconds=300, now=now + 1, poster=poster)
        self.assertEqual(len(retry["sent"]), len(alerts))
        # no alerts -> nothing sent
        empty = monitoring.notify_alerts([], "http://hook.example/alerts", state_path=state_path, now=now + 500, poster=poster)
        self.assertEqual(empty["sent"], [])
        self.assertEqual(empty["alerts_total"], 0)

    def test_prometheus_exposition(self):
        now, _cards = self.build_scenario()
        d = monitoring.dashboard_metrics(self.conn, now=now, max_slots=4, human_reserve=1)
        text = monitoring.prometheus_metrics(self.conn, dashboard=d)
        self.assertIn("# HELP swarmboard_cards", text)
        self.assertIn("# TYPE swarmboard_cards gauge", text)
        self.assertIn('swarmboard_cards{status="In Progress"} 3', text)
        self.assertIn("swarmboard_cards_total 7", text)
        self.assertIn("swarmboard_ready_queue 3", text)
        self.assertIn("swarmboard_active_claims 2", text)
        self.assertIn("swarmboard_running_attempts 1", text)
        self.assertIn("swarmboard_slots_budget 3", text)
        self.assertIn("swarmboard_slots_active 2", text)
        self.assertIn("swarmboard_slots_utilization 0.6666666666666666", text)
        self.assertIn('swarmboard_tokens_total{kind="prompt"} 863', text)
        self.assertIn('swarmboard_tokens_total{kind="completion"} 283', text)
        self.assertIn("swarmboard_cost_usd_total 7.88", text)
        self.assertIn('swarmboard_runner_attempts{runner="r1"} 4', text)
        self.assertIn("swarmboard_failed_attempts 4", text)
        self.assertIn("swarmboard_preempted_attempts 1", text)
        self.assertIn("swarmboard_human_preemptions 1", text)
        self.assertIn('swarmboard_verification_total{result="verified"} 1', text)
        self.assertIn("swarmboard_alerts_total", text)
        self.assertTrue(text.endswith("\n"))


class MonitoringAPITest(MonitoringTestBase):
    def test_api_dashboard_alerts_prometheus_and_client_cli(self):
        board = self.mk_board("API Board")
        card = self.mk_card(board["id"], "Working card", status="In Progress")
        self.worker_c.claim(card["id"], lease_seconds=120)
        att = self.worker_c.start_attempt(card["id"], runner="opencode", model="deepseek", budget_seconds=60)
        self.worker_c.attempt_event(att["id"], "model_call", {"prompt_tokens": 10, "completion_tokens": 5, "cost_usd": 0.01})
        # unauthenticated endpoints rejected
        for path in ("/api/dashboard", "/api/alerts", "/api/metrics/prometheus"):
            status, _ctype, _body = self.raw("GET", path)
            self.assertEqual(status, 401, path)
        # dashboard
        status, ctype, d = self.raw("GET", "/api/dashboard?max_slots=6&human_reserve=2", self.worker["token"])
        self.assertEqual(status, 200)
        self.assertIn("application/json", ctype)
        self.assertEqual(d["cards"]["wip"], 1)
        self.assertEqual(d["queue"]["ready"], 0)
        self.assertEqual(d["claims"]["active"], 1)
        self.assertEqual(d["attempts"]["running"], 1)
        self.assertEqual(d["slots"]["max_slots"], 6)
        self.assertEqual(d["slots"]["human_reserve"], 2)
        self.assertEqual(d["slots"]["swarm_budget"], 4)
        self.assertEqual(d["tokens"]["total"], 15)
        self.assertAlmostEqual(d["tokens"]["cost_usd"], 0.01)
        self.assertIn("alerts", d)
        rules = {a["rule"] for a in d["alerts"]}
        self.assertIn("lease_expiring", rules)
        self.assertNotIn("over_budget_attempt", rules)  # attempt just started
        # alerts endpoint with threshold override
        status, _ctype, alerts = self.raw("GET", "/api/alerts?stuck_card_minutes=0&card_cost_usd=0.001", self.admin["token"])
        self.assertEqual(status, 200)
        self.assertIn("alerts", alerts)
        self.assertIn("counts", alerts)
        self.assertEqual(alerts["thresholds"]["stuck_card_minutes"], 0.0)
        self.assertEqual(alerts["thresholds"]["card_cost_usd"], 0.001)
        self.assertTrue(any(a["rule"] == "over_budget_card" for a in alerts["alerts"]))
        # invalid threshold -> 400
        status, _ctype, err = self.raw("GET", "/api/alerts?stuck_card_minutes=abc", self.admin["token"])
        self.assertEqual(status, 400)
        self.assertEqual(err["error"]["code"], "invalid_query")
        # prometheus text
        status, ctype, text = self.raw("GET", "/api/metrics/prometheus", self.worker["token"])
        self.assertEqual(status, 200)
        self.assertIn("text/plain", ctype)
        self.assertIn("swarmboard_cards_total", text)
        self.assertIn("swarmboard_running_attempts 1", text)
        self.assertIn("swarmboard_alerts_total", text)
        # client methods
        cd = self.worker_c.dashboard(max_slots=6, human_reserve=2)
        self.assertEqual(cd["slots"]["swarm_budget"], 4)
        ca = self.admin_c.alerts(card_cost_usd=0.001)
        self.assertTrue(ca["alerts"])
        prom = self.worker_c.prometheus()
        self.assertIn("swarmboard_cards_total", prom)
        # CLI client commands
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["client", "dashboard", "--url", self.url, "--token", self.admin["token"]])
        self.assertEqual(rc, 0)
        self.assertIn("dashboard @", buf.getvalue())
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["client", "alerts", "--url", self.url, "--token", self.admin["token"], "--card-cost-usd", "0.001"])
        self.assertEqual(rc, 0)
        self.assertIn("alert(s)", buf.getvalue())
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["client", "prometheus", "--url", self.url, "--token", self.admin["token"]])
        self.assertEqual(rc, 0)
        self.assertIn("swarmboard_cards_total", buf.getvalue())
        # CLI monitor --once --json and --prometheus
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["monitor", "--db", self.db_path, "--once", "--json"])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertIn("slots", payload)
        self.assertIn("alerts", payload)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["monitor", "--db", self.db_path, "--once", "--prometheus"])
        self.assertEqual(rc, 0)
        self.assertIn("swarmboard_cards_total", buf.getvalue())
        # CLI monitor webhook hook (poster via local monkeypatch would be overkill; verify state file + summary path)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["monitor", "--db", self.db_path, "--once", "--alert-webhook", "http://127.0.0.1:1/unreachable", "--alert-state", os.path.join(self.tmp.name, "state.json")])
        self.assertEqual(rc, 0)
        self.assertIn("dashboard @", buf.getvalue())
        self.assertIn("webhook: sent=0", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
