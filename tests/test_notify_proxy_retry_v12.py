"""Tests for v12: attention notification delivery (ntfy opt-in per project, dedupe,
retry, dry-run, API) and proxy upstream 429/5xx retry/backoff (mounted ProxyApp + standalone)."""

from __future__ import annotations

import http.client
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from swarmboard import db, proxy as proxy_mod, server as server_mod, service


class NotifyBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "t.db")
        db.init_db(self.db_path)
        self.conn = db.connect(self.db_path)
        op = service.create_actor(self.conn, "operator", "human")
        self.op = service._get_actor_row(self.conn, op["id"])
        self.op_token = op["token"]
        b1 = service.create_actor(self.conn, "builder-1", "agent")
        self.b1 = service._get_actor_row(self.conn, b1["id"])
        self.b1_token = b1["token"]
        self.project = service.create_project(self.conn, self.op, "NotifyP", repo_path="", notify="ntfy")
        self.board = service.create_board(self.conn, self.op, self.project["id"], "Main")

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _quarantine_task(self, title="Stuck task"):
        t = service.create_card(self.conn, self.op, self.board["id"], title, acceptance_criteria="ac", verification_instructions="vi", status="Pending")
        for i in range(service.MAX_WORK_ATTEMPTS):
            c = service.claim_card(self.conn, self.b1, t["id"])
            service.finish_attempt(self.conn, self.b1, c["attempt"]["id"], "failed", summary=f"fail {i}", error="boom")
        return t


class NotificationDispatchTest(NotifyBase):
    def test_high_severity_notification_sent_once_per_issue(self):
        t = self._quarantine_task()
        calls = []

        def sender(url, title, body, priority="high", timeout=5.0):
            calls.append({"url": url, "title": title, "body": body, "priority": priority})

        r1 = service.dispatch_notifications(self.conn, enabled=True, ntfy_url="http://ntfy.test/ai_agent", sender=sender)
        self.assertEqual((r1["sent"], r1["failed"]), (1, 0))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["url"], "http://ntfy.test/ai_agent")
        self.assertEqual(calls[0]["priority"], "high")
        self.assertIn("NotifyP", calls[0]["title"])
        self.assertIn(t["title"], calls[0]["body"])
        # second run is deduplicated
        r2 = service.dispatch_notifications(self.conn, enabled=True, ntfy_url="http://ntfy.test/ai_agent", sender=sender)
        self.assertEqual(r2["sent"], 0)
        self.assertEqual(len(calls), 1)
        rows = service.list_notifications(self.conn)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "sent")
        self.assertEqual(rows[0]["type"], "blocked_card")
        ev = self.conn.execute("SELECT COUNT(*) FROM events WHERE type='notification_sent'").fetchone()[0]
        self.assertEqual(ev, 1)

    def test_project_with_notify_none_is_not_notified(self):
        p2 = service.create_project(self.conn, self.op, "QuietP", repo_path="", notify="none")
        b2 = service.create_board(self.conn, self.op, p2["id"], "Main")
        t = service.create_card(self.conn, self.op, b2["id"], "Quiet task", acceptance_criteria="ac", verification_instructions="vi", status="Pending")
        for i in range(service.MAX_WORK_ATTEMPTS):
            c = service.claim_card(self.conn, self.b1, t["id"])
            service.finish_attempt(self.conn, self.b1, c["attempt"]["id"], "failed", summary=f"fail {i}", error="boom")
        calls = []
        r = service.dispatch_notifications(self.conn, enabled=True, ntfy_url="http://ntfy.test/ai_agent", sender=lambda *a, **k: calls.append(a))
        self.assertEqual(r["candidates"], 0)
        self.assertEqual(calls, [])
        self.assertEqual(service.list_notifications(self.conn), [])

    def test_failed_delivery_recorded_and_retried_after_cooldown(self):
        self._quarantine_task()
        attempts = []

        def failing(*a, **k):
            attempts.append(1)
            raise OSError("ntfy down")

        r1 = service.dispatch_notifications(self.conn, enabled=True, ntfy_url="http://ntfy.test/ai_agent", sender=failing, retry_failed_seconds=300)
        self.assertEqual((r1["sent"], r1["failed"]), (0, 1))
        row = service.list_notifications(self.conn)[0]
        self.assertEqual(row["status"], "failed")
        self.assertIn("ntfy down", row["error"])
        # within cooldown -> not retried
        r2 = service.dispatch_notifications(self.conn, enabled=True, ntfy_url="http://ntfy.test/ai_agent", sender=failing, retry_failed_seconds=300)
        self.assertEqual(r2["candidates"], 0)
        self.assertEqual(len(attempts), 1)
        # after cooldown -> retried and succeeds
        self.conn.execute("UPDATE notifications SET sent_at=? WHERE id=?", (db.now() - 1000, row["id"]))
        self.conn.commit()
        r3 = service.dispatch_notifications(self.conn, enabled=True, ntfy_url="http://ntfy.test/ai_agent", sender=lambda *a, **k: None, retry_failed_seconds=300)
        self.assertEqual(r3["sent"], 1)
        row2 = service.list_notifications(self.conn)[0]
        self.assertEqual(row2["status"], "sent")
        self.assertGreaterEqual(row2["attempts"], 2)

    def test_dry_run_and_disabled_do_not_send_or_record(self):
        self._quarantine_task()
        r = service.dispatch_notifications(self.conn, enabled=True, ntfy_url="http://ntfy.test/ai_agent", dry_run=True)
        self.assertTrue(r["dry_run"])
        self.assertEqual(r["candidates"], 1)
        self.assertEqual(service.list_notifications(self.conn), [])
        r2 = service.dispatch_notifications(self.conn, enabled=False, ntfy_url="http://ntfy.test/ai_agent")
        self.assertEqual(r2["sent"], 0)
        self.assertEqual(service.list_notifications(self.conn), [])

    def test_api_notify_endpoint_human_only_and_dry_run(self):
        self._quarantine_task()
        cfg = {"notifications": {"enabled": False, "ntfy_url": "", "timeout_seconds": 5, "retry_failed_seconds": 300}}
        srv = server_mod.create_server("127.0.0.1", 0, self.db_path, os.path.join(self.tmp.name, "storage"), quiet=True, auth_mode="token", config=cfg)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            def call(path, body, token):
                req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=json.dumps(body).encode(), method="POST", headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
                try:
                    with urllib.request.urlopen(req) as r:
                        return r.status, json.loads(r.read())
                except urllib.error.HTTPError as e:
                    return e.code, json.loads(e.read())
            st, err = call("/api/maintenance/notify", {"dry_run": True}, self.b1_token)
            self.assertEqual((st, err["error"]["code"]), (403, "forbidden"))
            st, res = call("/api/maintenance/notify", {"dry_run": True}, self.op_token)
            self.assertEqual(st, 200)
            self.assertEqual(res["candidates"], 1)
            st, err = call("/api/maintenance/notify", {"dry_run": False}, self.op_token)
            self.assertEqual((st, err["error"]["code"]), (400, "notifications_not_configured"))
        finally:
            srv.shutdown()
            srv.server_close()


# ---------------------------------------------------------------------------
# proxy upstream retry/backoff tests


class ScriptedUpstreamHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    lock = threading.Lock()
    script: list[tuple[int, str | None]] = []
    posts: list[dict] = []

    def log_message(self, fmt, *args):
        return

    @classmethod
    def reset(cls, script):
        with cls.lock:
            cls.script = list(script)
            cls.posts = []

    @classmethod
    def post_count(cls):
        with cls.lock:
            return len(cls.posts)

    def _send_json(self, status, obj, extra_headers=None):
        data = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):  # noqa: N802
        if self.path.endswith("/models"):
            self._send_json(200, {"object": "list", "data": [{"id": "default", "object": "model", "context_length": 100000, "max_output_tokens": 4096, "supported_parameters": ["tools"]}]})
            return
        self._send_json(404, {"error": {"message": "not found"}})

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError:
            body = {}
        with ScriptedUpstreamHandler.lock:
            ScriptedUpstreamHandler.posts.append(body)
            if ScriptedUpstreamHandler.script:
                status, retry_after = ScriptedUpstreamHandler.script.pop(0)
            else:
                status, retry_after = 200, None
        if status != 200:
            extra = {"Retry-After": retry_after} if retry_after else None
            self._send_json(status, {"error": {"message": f"scripted {status}"}}, extra)
            return
        model = str(body.get("model") or "default")
        if body.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            chunks = [
                {"id": "c1", "object": "chat.completion.chunk", "model": model, "choices": [{"index": 0, "delta": {"content": "hi"}, "finish_reason": None}]},
                {"id": "c1", "object": "chat.completion.chunk", "model": model, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}},
            ]
            for obj in chunks:
                data = ("data: " + json.dumps(obj) + "\n\n").encode("utf-8")
                self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
            done = b"data: [DONE]\n\n"
            self.wfile.write(f"{len(done):x}\r\n".encode() + done + b"\r\n")
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
            return
        self._send_json(200, {
            "id": "chatcmpl-1", "object": "chat.completion", "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
        })


class QuietServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        return


class ProxyRetryTest(unittest.TestCase):
    def setUp(self):
        ScriptedUpstreamHandler.reset([])
        self.upstream = QuietServer(("127.0.0.1", 0), ScriptedUpstreamHandler)
        self.up_port = self.upstream.server_address[1]
        threading.Thread(target=self.upstream.serve_forever, daemon=True).start()

    def tearDown(self):
        self.upstream.shutdown()
        self.upstream.server_close()

    def _req(self, port, body, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        h = {"Content-Type": "application/json"}
        h.update(headers or {})
        conn.request("POST", "/v1/chat/completions", body=json.dumps(body).encode(), headers=h)
        resp = conn.getresponse()
        raw = resp.read()
        status = resp.status
        conn.close()
        return status, raw

    def test_standalone_proxy_retries_429_5xx_then_succeeds(self):
        ScriptedUpstreamHandler.reset([(503, None), (429, "0.01"), (200, None)])
        cfg = proxy_mod.ProxyConfig(
            upstream_base_url=f"http://127.0.0.1:{self.up_port}/v1",
            upstream_api_key="EMPTY",
            human_keys={"human-key"},
            discovery_enabled=True,
            discovery_interval_seconds=0.0,
            upstream_max_retries=2,
            upstream_retry_backoff_seconds=0.01,
            upstream_retry_max_delay_seconds=0.05,
        )
        srv = proxy_mod.create_proxy_server("127.0.0.1", 0, cfg)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            port = srv.server_address[1]
            srv.registry.refresh()
            status, raw = self._req(port, {"model": "default", "messages": [{"role": "user", "content": "hi"}]}, {"Authorization": "Bearer human-key"})
            self.assertEqual(status, 200)
            self.assertEqual(ScriptedUpstreamHandler.post_count(), 3)
            self.assertEqual(srv.policy.status()["active_total"], 0)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_standalone_proxy_does_not_retry_400_and_caps_retries(self):
        ScriptedUpstreamHandler.reset([(400, None)])
        cfg = proxy_mod.ProxyConfig(
            upstream_base_url=f"http://127.0.0.1:{self.up_port}/v1",
            upstream_api_key="EMPTY",
            human_keys={"human-key"},
            discovery_enabled=True,
            discovery_interval_seconds=0.0,
            upstream_max_retries=2,
            upstream_retry_backoff_seconds=0.01,
            upstream_retry_max_delay_seconds=0.05,
        )
        srv = proxy_mod.create_proxy_server("127.0.0.1", 0, cfg)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            port = srv.server_address[1]
            srv.registry.refresh()
            status, _ = self._req(port, {"model": "default", "messages": [{"role": "user", "content": "hi"}]}, {"Authorization": "Bearer human-key"})
            self.assertEqual(status, 400)
            self.assertEqual(ScriptedUpstreamHandler.post_count(), 1)
        finally:
            srv.shutdown()
            srv.server_close()
        ScriptedUpstreamHandler.reset([(503, None), (503, None), (503, None)])
        cfg2 = proxy_mod.ProxyConfig(
            upstream_base_url=f"http://127.0.0.1:{self.up_port}/v1",
            upstream_api_key="EMPTY",
            human_keys={"human-key"},
            discovery_enabled=True,
            discovery_interval_seconds=0.0,
            upstream_max_retries=2,
            upstream_retry_backoff_seconds=0.01,
            upstream_retry_max_delay_seconds=0.05,
        )
        srv2 = proxy_mod.create_proxy_server("127.0.0.1", 0, cfg2)
        threading.Thread(target=srv2.serve_forever, daemon=True).start()
        try:
            port = srv2.server_address[1]
            srv2.registry.refresh()
            status, _ = self._req(port, {"model": "default", "messages": [{"role": "user", "content": "hi"}]}, {"Authorization": "Bearer human-key"})
            self.assertEqual(status, 503)
            self.assertEqual(ScriptedUpstreamHandler.post_count(), 3)
            self.assertEqual(srv2.policy.status()["active_total"], 0)
        finally:
            srv2.shutdown()
            srv2.server_close()

    def test_mounted_proxy_app_retries_before_streaming(self):
        ScriptedUpstreamHandler.reset([(502, None), (200, None)])
        cfg = proxy_mod.config_from_dict({
            "proxy": {
                "upstream_base_url": f"http://127.0.0.1:{self.up_port}/v1",
                "upstream_api_key": "EMPTY",
                "discovery": {"enabled": False},
                "upstream_max_retries": 2,
                "upstream_retry_backoff_seconds": 0.01,
                "upstream_retry_max_delay_seconds": 0.05,
            }
        })
        cfg.discovery_enabled = True
        cfg.discovery_interval_seconds = 0.0
        app = proxy_mod.build_proxy(cfg, lambda token: {"id": 1, "kind": "human", "handle": "operator"} if token == "op" else None, auth_mode="token")
        app.registry.refresh()
        tmp = tempfile.TemporaryDirectory()
        db_path = os.path.join(tmp.name, "t.db")
        db.init_db(db_path)
        srv = server_mod.create_server("127.0.0.1", 0, db_path, os.path.join(tmp.name, "storage"), quiet=True, auth_mode="token", proxy=app)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            status, raw = self._req(port, {"model": "default", "messages": [{"role": "user", "content": "hi"}], "stream": True}, {"Authorization": "Bearer op"})
            self.assertEqual(status, 200)
            self.assertIn(b"data:", raw)
            self.assertEqual(ScriptedUpstreamHandler.post_count(), 2)
            self.assertEqual(app.policy.status()["active_total"], 0)
        finally:
            srv.shutdown()
            srv.server_close()
            app.close()
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
