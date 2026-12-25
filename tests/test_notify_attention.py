"""Tests for ntfy high-severity notifications + attention acknowledgements."""

from __future__ import annotations

import io
import json
import os
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from swarmboard import cli, config as config_mod, db, dispatcher, notify, server as server_mod, service


class _NtfyRecorder:
    def __init__(self):
        self.requests: list[dict] = []
        self.lock = threading.Lock()


def _start_fake_ntfy(recorder: _NtfyRecorder) -> tuple[ThreadingHTTPServer, int]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length).decode("utf-8", errors="replace")
            with recorder.lock:
                recorder.requests.append({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}, "body": body})
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, int(srv.server_address[1])


class NotifyAttentionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "n.db")
        self.storage = os.path.join(self.tmp.name, "storage")
        os.makedirs(self.storage)
        db.init_db(self.db_path)
        self.conn = db.connect(self.db_path)
        self.op = service._get_actor_row(self.conn, service.create_actor(self.conn, "operator", "human")["id"])
        self.agent = service._get_actor_row(self.conn, service.create_actor(self.conn, "builder-1", "agent")["id"])
        self.rec = _NtfyRecorder()
        self.ntfy, self.ntfy_port = _start_fake_ntfy(self.rec)
        self.cfg = {
            "notifications": {
                "enabled": True,
                "ntfy_url": f"http://127.0.0.1:{self.ntfy_port}",
                "topic": "ai_agent",
                "min_interval_seconds": 0,
                "max_per_hour": 10,
                "timeout_seconds": 3,
                "interval_seconds": 60,
            }
        }
        self._fixture()

    def tearDown(self):
        self.ntfy.shutdown()
        self.ntfy.server_close()
        self.conn.close()
        self.tmp.cleanup()

    # -- fixtures -----------------------------------------------------------
    def _project(self, name, notify="ntfy"):
        proj = service.create_project(self.conn, self.op, name, notify=notify)
        board = service.create_board(self.conn, self.op, proj["id"], "Main")
        return proj, board

    def _card(self, board, title):
        return service.create_card(
            self.conn, self.op, board["id"], title, description="SECRET_TOKEN=supersecret123", acceptance_criteria="x", verification_instructions="y", status="Pending"
        )

    def _fixture(self):
        # high-severity blocked card in notify=ntfy project
        self.p_blocked, b1 = self._project("Blocked Project", "ntfy")
        self.c_blocked = self._card(b1, "Blocked card SECRET_TOKEN=supersecret123")
        self.conn.execute("UPDATE cards SET status='Blocked' WHERE id=?", (self.c_blocked["id"],))
        # high-severity budget exhausted in notify=ntfy project
        self.p_budget, b2 = self._project("Budget Project", "ntfy")
        service.update_project(self.conn, self.op, self.p_budget["id"], {"token_budget": 10})
        self.c_budget = self._card(b2, "Budget card")
        now = db.now()
        self.conn.execute(
            "INSERT INTO attempts (card_id, actor_id, kind, status, started_at, created_at, prompt_tokens, completion_tokens) VALUES (?,?,?,?,?,?,?,?)",
            (self.c_budget["id"], self.agent["id"], "work", "succeeded", now, now, 8, 5),
        )
        # high-severity integration problem in notify=ntfy project
        self.p_integ, b3 = self._project("Integ Project", "ntfy")
        self.c_integ = self._card(b3, "Integ card")
        cur = self.conn.execute(
            "INSERT INTO integrations (card_id, attempt_id, project_id, target_branch, status, policy, error, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (self.c_integ["id"], None, self.p_integ["id"], "main", "conflict", "auto", "merge conflict", now),
        )
        self.integ_id = int(cur.lastrowid)
        # medium-severity item in notify=ntfy project (must not notify)
        self.p_medium, b4 = self._project("Medium Project", "ntfy")
        self.c_medium = self._card(b4, "Medium card")
        self.conn.execute("UPDATE cards SET status='Needs Improvement' WHERE id=?", (self.c_medium["id"],))
        # high-severity item in notify=none project (must not notify)
        self.p_none, b5 = self._project("None Project", "none")
        self.c_none = self._card(b5, "None card")
        self.conn.execute("UPDATE cards SET status='Blocked' WHERE id=?", (self.c_none["id"],))
        self.conn.commit()

    def _reset_notifications(self):
        self.conn.execute("DELETE FROM notifications")
        self.conn.execute("DELETE FROM attention_acks")
        self.conn.commit()
        with self.rec.lock:
            self.rec.requests.clear()

    # -- tests --------------------------------------------------------------
    def test_digest_picks_only_high_severity_notify_ntfy_projects(self):
        att = service.get_attention(self.conn)
        keys = {it["key"] for it in att["items"]}
        self.assertTrue(all("key" in it and "acked" in it for it in att["items"]))
        digest = notify.compute_attention_digest(self.conn)
        kinds = sorted(it["kind"] for it in digest["items"])
        self.assertEqual(kinds, ["blocked_card", "integration_problem", "project_budget_exhausted"], digest)
        dkeys = {it["key"] for it in digest["items"]}
        self.assertIn(f"blocked_card:card:{self.c_blocked['id']}", dkeys)
        self.assertIn(f"project_budget_exhausted:project:{self.p_budget['id']}", dkeys)
        self.assertIn(f"integration_problem:integration:{self.integ_id}:conflict", dkeys)
        self.assertNotIn(f"needs_improvement:card:{self.c_medium['id']}", dkeys)
        self.assertNotIn(f"blocked_card:card:{self.c_none['id']}", dkeys)
        self.assertTrue(dkeys.issubset(keys))
        # acknowledged items drop out of digest
        service.ack_attention(self.conn, self.op, f"blocked_card:card:{self.c_blocked['id']}", "looking into it")
        digest2 = notify.compute_attention_digest(self.conn)
        self.assertNotIn(f"blocked_card:card:{self.c_blocked['id']}", {it["key"] for it in digest2["items"]})
        self.assertEqual(digest2["count"], 2)

    def test_disabled_config_sends_nothing(self):
        cfg = {"notifications": {"enabled": False, "ntfy_url": f"http://127.0.0.1:{self.ntfy_port}", "topic": "ai_agent"}}
        res = notify.send_pending_notifications(self.conn, cfg)
        self.assertEqual((res["sent"], res["failed"]), (0, 0))
        self.assertEqual(res["skipped"], 3)
        self.assertEqual(self.rec.requests, [])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM notifications").fetchone()[0], 0)
        # enabled but no URL also sends nothing
        res2 = notify.send_pending_notifications(self.conn, {"notifications": {"enabled": True, "ntfy_url": ""}})
        self.assertEqual(res2["sent"], 0)
        self.assertEqual(self.rec.requests, [])

    def test_send_posts_to_ntfy_with_safe_title_body_and_dedupes(self):
        res = notify.send_pending_notifications(self.conn, self.cfg)
        self.assertEqual((res["sent"], res["failed"], res["deduped"]), (3, 0, 0), res)
        with self.rec.lock:
            reqs = list(self.rec.requests)
        self.assertEqual(len(reqs), 3)
        host = socket.gethostname()
        for r in reqs:
            self.assertEqual(r["path"], "/ai_agent")
            self.assertEqual(r["headers"].get("priority"), "high")
            self.assertTrue(r["headers"].get("x-title", "").startswith(host + ": "), r["headers"])
            self.assertNotIn("supersecret123", r["body"])
            self.assertNotIn("supersecret123", json.dumps(r["headers"]))
            self.assertNotIn("SECRET_TOKEN", r["body"])
        bodies = "\n".join(r["body"] for r in reqs)
        self.assertIn("Blocked card", bodies)
        self.assertIn("Blocked Project", bodies)
        rows = self.conn.execute("SELECT key, status, sent_at, title, body FROM notifications ORDER BY id").fetchall()
        self.assertEqual([r["status"] for r in rows], ["sent", "sent", "sent"])
        self.assertTrue(all(r["sent_at"] is not None for r in rows))
        # dedupe: second call sends nothing and makes no HTTP requests
        res2 = notify.send_pending_notifications(self.conn, self.cfg)
        self.assertEqual((res2["sent"], res2["deduped"]), (0, 3), res2)
        with self.rec.lock:
            self.assertEqual(len(self.rec.requests), 3)

    def test_min_interval_and_max_per_hour_rate_limits(self):
        cfg = {"notifications": dict(self.cfg["notifications"], min_interval_seconds=3600, max_per_hour=10)}
        t0 = 1_800_000_000.0
        r1 = notify.send_pending_notifications(self.conn, cfg, now=t0)
        self.assertEqual((r1["sent"], r1["rate_limited"]), (1, 2), r1)
        r2 = notify.send_pending_notifications(self.conn, cfg, now=t0 + 10)
        self.assertEqual(r2["sent"], 0)
        self.assertEqual(r2["rate_limited"], 2)
        self.assertEqual(r2["deduped"], 1)
        with self.rec.lock:
            self.assertEqual(len(self.rec.requests), 1)
        # after min interval elapses, the next pending item can send
        r3 = notify.send_pending_notifications(self.conn, cfg, now=t0 + 3601)
        self.assertEqual(r3["sent"], 1, r3)
        # max per hour: fresh state, min interval 0, max 2
        self._reset_notifications()
        cfg2 = {"notifications": dict(self.cfg["notifications"], min_interval_seconds=0, max_per_hour=2)}
        t1 = 1_800_100_000.0
        r4 = notify.send_pending_notifications(self.conn, cfg2, now=t1)
        self.assertEqual((r4["sent"], r4["rate_limited"]), (2, 1), r4)
        r5 = notify.send_pending_notifications(self.conn, cfg2, now=t1 + 1)
        self.assertEqual(r5["sent"], 0)
        self.assertEqual(r5["rate_limited"], 1)
        self.assertEqual(r5["deduped"], 2)
        with self.rec.lock:
            self.assertEqual(len(self.rec.requests), 2)

    def test_failed_delivery_recorded_without_raising(self):
        # bind a port then close it so the POST fails
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        cfg = {"notifications": dict(self.cfg["notifications"], ntfy_url=f"http://127.0.0.1:{port}", min_interval_seconds=0)}
        res = notify.send_pending_notifications(self.conn, cfg)
        self.assertEqual(res["sent"], 0)
        self.assertEqual(res["failed"], 3)
        rows = self.conn.execute("SELECT status, error FROM notifications").fetchall()
        self.assertTrue(all(r["status"] == "failed" and r["error"] for r in rows), [dict(r) for r in rows])

    def test_ack_marks_item_and_hides_when_requested(self):
        key = f"blocked_card:card:{self.c_blocked['id']}"
        ack = service.ack_attention(self.conn, self.op, key, "on it")
        self.assertEqual((ack["key"], ack["note"]), (key, "on it"))
        att = service.get_attention(self.conn)
        item = next(it for it in att["items"] if it["key"] == key)
        self.assertTrue(item["acked"])
        self.assertEqual(item["ack"]["note"], "on it")
        self.assertEqual(item["ack"]["acked_by_handle"], "operator")
        self.assertEqual(att["unacked_count"], att["count"] - 1)
        hidden = service.get_attention(self.conn, include_acked=False)
        self.assertNotIn(key, {it["key"] for it in hidden["items"]})
        self.assertTrue(all(not it["acked"] for it in hidden["items"]))
        # agents cannot acknowledge
        with self.assertRaises(service.ApiError) as ctx:
            service.ack_attention(self.conn, self.agent, key)
        self.assertEqual(ctx.exception.status, 403)

    def test_api_ack_and_notifications_test_and_list(self):
        srv = server_mod.create_server("127.0.0.1", 0, self.db_path, self.storage, quiet=True, auth_mode="token", config=self.cfg)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            def call(method, path, body=None, token=None):
                h = {}
                if token:
                    h["Authorization"] = "Bearer " + token
                data = None
                if body is not None:
                    data = json.dumps(body).encode()
                    h["Content-Type"] = "application/json"
                req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method, headers=h)
                try:
                    with urllib.request.urlopen(req) as resp:
                        return resp.status, json.loads(resp.read())
                except urllib.error.HTTPError as e:
                    return e.code, json.loads(e.read())

            # tokens are only returned at creation; use fresh actors for HTTP auth
            op2 = service.create_actor(self.conn, "operator2", "human")
            ag2 = service.create_actor(self.conn, "agent2", "agent")
            st, att = call("GET", "/api/attention", token=op2["token"])
            self.assertEqual(st, 200)
            key = f"blocked_card:card:{self.c_blocked['id']}"
            self.assertIn(key, {it["key"] for it in att["items"]})
            # agent cannot ack; human can
            st, err = call("POST", "/api/attention/ack", {"key": key, "note": "api"}, token=ag2["token"])
            self.assertEqual(st, 403)
            st, ack = call("POST", "/api/attention/ack", {"key": key, "note": "api"}, token=op2["token"])
            self.assertEqual(st, 200)
            self.assertEqual(ack["key"], key)
            st, hidden = call("GET", "/api/attention?include_acked=0", token=op2["token"])
            self.assertEqual(st, 200)
            self.assertNotIn(key, {it["key"] for it in hidden["items"]})
            st, allatt = call("GET", "/api/attention", token=op2["token"])
            it = next(i for i in allatt["items"] if i["key"] == key)
            self.assertTrue(it["acked"])
            # notifications test: human only, sends to fake ntfy
            st, _ = call("POST", "/api/notifications/test", {}, token=ag2["token"])
            self.assertEqual(st, 403)
            before = len(self.rec.requests)
            st, out = call("POST", "/api/notifications/test", {}, token=op2["token"])
            self.assertEqual(st, 200, out)
            self.assertTrue(out["sent"])
            self.assertEqual(len(self.rec.requests), before + 1)
            with self.rec.lock:
                last = self.rec.requests[-1]
            self.assertIn("swarmboard test notification", last["headers"].get("x-title", ""))
            self.assertEqual(last["path"], "/ai_agent")
            # notifications list
            notify.send_pending_notifications(self.conn, self.cfg)
            st, lst = call("GET", "/api/notifications", token=op2["token"])
            self.assertEqual(st, 200)
            self.assertGreaterEqual(len(lst["notifications"]), 1)
            self.assertTrue(all("key" in n and "status" in n for n in lst["notifications"]))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_notifications_config_defaults_and_example_are_merged(self):
        n = config_mod.DEFAULTS["notifications"]
        for key in ("enabled", "ntfy_url", "topic", "min_interval_seconds", "max_per_hour", "interval_seconds", "timeout_seconds"):
            self.assertIn(key, n, f"missing notifications.{key} in DEFAULTS")
        self.assertFalse(n["enabled"])
        self.assertEqual(n["topic"], "ai_agent")
        self.assertEqual((n["min_interval_seconds"], n["max_per_hour"], n["interval_seconds"], n["timeout_seconds"]), (300, 10, 60, 5))
        example = os.path.join(os.path.dirname(os.path.dirname(__file__)), "docs", "config.example.json")
        with open(example, encoding="utf-8") as fh:
            raw = json.load(fh)
        ex = raw.get("notifications") or {}
        for key in ("enabled", "ntfy_url", "topic", "min_interval_seconds", "max_per_hour", "interval_seconds", "timeout_seconds"):
            self.assertIn(key, ex, f"missing notifications.{key} in docs/config.example.json")
        merged = config_mod.load_config(example)
        self.assertEqual(merged["notifications"]["topic"], "ai_agent")
        self.assertEqual(merged["notifications"]["timeout_seconds"], 5)

    def test_live_like_example_config_cli_dry_run_then_fake_endpoint_delivery(self):
        """Verify a live-like config (docs/config.example.json shape) with dry-run first, then real delivery to a local fake ntfy endpoint."""
        example = os.path.join(os.path.dirname(os.path.dirname(__file__)), "docs", "config.example.json")
        with open(example, encoding="utf-8") as fh:
            cfg = json.load(fh)
        cfg["notifications"].update(
            {
                "enabled": True,
                "ntfy_url": f"http://127.0.0.1:{self.ntfy_port}",
                "topic": "ai_agent",
                "min_interval_seconds": 0,
                "max_per_hour": 10,
                "interval_seconds": 60,
                "timeout_seconds": 3,
            }
        )
        cfg_path = os.path.join(self.tmp.name, "live-like-config.json")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh)
        base_args = ["--config", cfg_path, "--db", self.db_path, "--storage", self.storage]
        # 1) dry-run: reports candidates but sends nothing and records nothing
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(["notify", "--dry-run", *base_args])
        self.assertEqual(rc, 0)
        out = json.loads(buf.getvalue())
        self.assertTrue(out["dry_run"])
        self.assertTrue(out["enabled"])
        self.assertEqual((out["eligible"], out["sent"], out["failed"]), (3, 3, 0), out)
        self.assertEqual(self.rec.requests, [])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM notifications").fetchone()[0], 0)
        # 2) real delivery to local fake endpoint using the same config
        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = cli.main(["notify", *base_args])
        self.assertEqual(rc2, 0)
        out2 = json.loads(buf2.getvalue())
        self.assertEqual((out2["sent"], out2["failed"], out2["deduped"]), (3, 0, 0), out2)
        with self.rec.lock:
            reqs = list(self.rec.requests)
        self.assertEqual(len(reqs), 3)
        host = socket.gethostname()
        for r in reqs:
            self.assertEqual(r["path"], "/ai_agent")
            self.assertEqual(r["headers"].get("priority"), "high")
            self.assertTrue(r["headers"].get("x-title", "").startswith(host + ": "))
            self.assertNotIn("supersecret123", r["body"])
            self.assertNotIn("SECRET_TOKEN", r["body"])
        rows = self.conn.execute("SELECT status FROM notifications").fetchall()
        self.assertEqual([r["status"] for r in rows], ["sent", "sent", "sent"])
        # 3) rerun is deduped and makes no further HTTP calls
        buf3 = io.StringIO()
        with redirect_stdout(buf3):
            rc3 = cli.main(["notify", *base_args])
        self.assertEqual(rc3, 0)
        out3 = json.loads(buf3.getvalue())
        self.assertEqual((out3["sent"], out3["deduped"]), (0, 3), out3)
        with self.rec.lock:
            self.assertEqual(len(self.rec.requests), 3)

    def test_cli_notify_dry_run_and_dispatch_loop(self):
        cfg_path = os.path.join(self.tmp.name, "cfg.json")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump(self.cfg, fh)
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(["notify", "--dry-run", "--config", cfg_path, "--db", self.db_path, "--storage", self.storage])
        self.assertEqual(rc, 0)
        out = json.loads(buf.getvalue())
        self.assertTrue(out["dry_run"])
        self.assertEqual(out["eligible"], 3)
        self.assertEqual(out["sent"], 3)  # would-send count
        self.assertEqual(self.rec.requests, [])
        # dispatcher periodic loop sends on its own
        stop = threading.Event()
        t = threading.Thread(target=dispatcher._notify_loop, args=({"db_path": self.db_path}, stop, self.cfg, 0.05), daemon=True)
        t.start()
        try:
            deadline = time.time() + 5
            while time.time() < deadline:
                with self.rec.lock:
                    if len(self.rec.requests) >= 3:
                        break
                time.sleep(0.05)
            with self.rec.lock:
                self.assertEqual(len(self.rec.requests), 3)
        finally:
            stop.set()
            t.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
