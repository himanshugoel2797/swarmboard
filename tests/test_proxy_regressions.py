"""Regression tests for mounted ProxyApp: concurrency slots must always be released and metrics recorded
on streaming upstream errors (500 / context-too-long / connection error)."""

from __future__ import annotations

import json
import os
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from swarmboard import db, proxy as proxy_mod, server as server_mod, service


class UpstreamHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    mode = "500"

    def log_message(self, *a):
        return

    def _json(self, status, obj):
        data = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path.endswith("/models"):
            self._json(200, {"data": [{"id": "default", "context_length": 100000, "max_output_tokens": 4096, "architecture": {"input_modalities": ["text"]}, "supported_parameters": ["tools"]}]})
            return
        self._json(404, {"error": {"message": "not found"}})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(n)
        if UpstreamHandler.mode == "500":
            self._json(500, {"error": {"message": "upstream exploded"}})
        elif UpstreamHandler.mode == "context":
            self._json(400, {"error": {"message": "This model's maximum context length is 100000 tokens"}})
        else:
            self._json(200, {"id": "x", "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}], "usage": {"prompt_tokens": 1, "completion_tokens": 1}})


class QuietServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        return


class ProxyLeaseRegressionTest(unittest.TestCase):
    def _start(self, upstream_url: str, discovery: bool = False):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        dbp = os.path.join(tmp.name, "sb.db")
        db.init_db(dbp)
        conn = db.connect(dbp)
        try:
            op = service.create_actor(conn, "operator", "human")
            ag = service.create_actor(conn, "builder-1", "agent")
        finally:
            conn.close()

        def auth(token):
            c = db.connect(dbp)
            try:
                try:
                    return service.authenticate(c, token)
                except service.ApiError:
                    return None
            finally:
                c.close()

        cfg = {
            "proxy": {
                "upstream_base_url": upstream_url,
                "upstream_api_key": "EMPTY",
                "total_concurrency": 4,
                "swarm_concurrency": 2,
                "human_idle_seconds": 0.0,
                "discovery": {"enabled": discovery, "refresh_seconds": 300},
            }
        }
        proxy_app = proxy_mod.build_proxy(cfg, auth, auth_mode="token")
        srv = server_mod.create_server("127.0.0.1", 0, dbp, os.path.join(tmp.name, "storage"), quiet=True, auth_mode="token", proxy=proxy_app)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.addCleanup(proxy_app.close)
        return proxy_app, f"http://127.0.0.1:{port}", ag["token"]

    def _wait_released(self, proxy_app, timeout=2.0):
        deadline = time.time() + timeout
        status = proxy_app.policy.status()
        while time.time() < deadline and (status["active_swarm"] or status["active_total"]):
            time.sleep(0.01)
            status = proxy_app.policy.status()
        return status

    def _post_stream(self, base, token, stream=True):
        body = {"model": "default", "stream": stream, "messages": [{"role": "user", "content": "hi"}]}
        req = urllib.request.Request(base + "/v1/chat/completions", data=json.dumps(body).encode(), method="POST", headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    def test_streaming_upstream_500_releases_slot_and_records_error(self):
        UpstreamHandler.mode = "500"
        upstream = QuietServer(("127.0.0.1", 0), UpstreamHandler)
        threading.Thread(target=upstream.serve_forever, daemon=True).start()
        self.addCleanup(upstream.server_close)
        self.addCleanup(upstream.shutdown)
        proxy_app, base, token = self._start(f"http://127.0.0.1:{upstream.server_address[1]}/v1")
        for i in range(4):
            st, body = self._post_stream(base, token, stream=True)
            self.assertEqual(st, 500, f"iteration {i}: {body[:200]}")
            status = self._wait_released(proxy_app)
            self.assertEqual(status["active_swarm"], 0, f"slot leaked after stream error: {status}")
            self.assertEqual(status["active_total"], 0, f"total leaked: {status}")
        # no permanent throttle: a normal (non-stream) success still works and is admitted
        UpstreamHandler.mode = "ok"
        st, body = self._post_stream(base, token, stream=False)
        self.assertEqual(st, 200, body[:200])
        status = self._wait_released(proxy_app)
        self.assertEqual(status["active_swarm"], 0)
        self.assertGreaterEqual(status["metrics"].get("errors_swarm", 0), 1)

    def test_streaming_context_error_releases_slot(self):
        UpstreamHandler.mode = "context"
        upstream = QuietServer(("127.0.0.1", 0), UpstreamHandler)
        threading.Thread(target=upstream.serve_forever, daemon=True).start()
        self.addCleanup(upstream.server_close)
        self.addCleanup(upstream.shutdown)
        proxy_app, base, token = self._start(f"http://127.0.0.1:{upstream.server_address[1]}/v1")
        st, body = self._post_stream(base, token, stream=True)
        self.assertEqual(st, 400, body[:200])
        self.assertIn("context_too_long", body)
        self.assertEqual(self._wait_released(proxy_app)["active_swarm"], 0)

    def test_streaming_connection_error_releases_slot(self):
        # allocate a free port then close it so the connection is refused
        s = socket.socket(); s.bind(("127.0.0.1", 0)); dead_port = s.getsockname()[1]; s.close()
        proxy_app, base, token = self._start(f"http://127.0.0.1:{dead_port}/v1")
        st, body = self._post_stream(base, token, stream=True)
        self.assertEqual(st, 502, body[:200])
        self.assertEqual(self._wait_released(proxy_app)["active_swarm"], 0)
        # second attempt also admitted (no leaked slot)
        st2, _ = self._post_stream(base, token, stream=True)
        self.assertEqual(st2, 502)
        self.assertEqual(self._wait_released(proxy_app)["active_swarm"], 0)


if __name__ == "__main__":
    unittest.main()
