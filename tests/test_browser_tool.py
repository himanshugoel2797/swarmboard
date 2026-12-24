"""Browser tool tests: egress allowlist, Playwright availability, and (when installed) real UI verification."""

from __future__ import annotations

import os
import tempfile
import unittest

from swarmboard import browser


class BrowserEgressTest(unittest.TestCase):
    def test_allowlist_enforced(self):
        with self.assertRaises(browser.BrowserError) as ctx:
            browser.check_egress("http://evil.example/", ["http://127.0.0.1:8765"])
        self.assertEqual(ctx.exception.code, "egress_blocked")
        with self.assertRaises(browser.BrowserError) as ctx:
            browser.check_egress("file:///etc/passwd", ["http://127.0.0.1:8765"])
        self.assertEqual(ctx.exception.code, "invalid_url")
        with self.assertRaises(browser.BrowserError) as ctx:
            browser.check_egress("http://127.0.0.1:8765/", [])
        self.assertEqual(ctx.exception.code, "egress_blocked")
        browser.check_egress("http://127.0.0.1:8765/", ["http://127.0.0.1:8765"])
        browser.check_egress("http://127.0.0.1:8765/board?x=1", ["http://127.0.0.1:8765/"])

    def test_schema(self):
        schema = browser.tool_schema()
        self.assertEqual(schema["function"]["name"], "browser")
        self.assertIn("open", schema["function"]["parameters"]["properties"]["action"]["enum"])

    def test_unavailable_or_working(self):
        with tempfile.TemporaryDirectory() as tmp:
            sess = browser.BrowserSession(tmp, ["http://127.0.0.1:1"])
            try:
                if not browser.browser_available():
                    with self.assertRaises(browser.BrowserUnavailable):
                        sess.open("http://127.0.0.1:1/")
                else:
                    # browser available: navigating to an unreachable port must raise a browser error, not crash
                    with self.assertRaises(Exception):
                        sess.open("http://127.0.0.1:1/")
            finally:
                sess.close()


@unittest.skipUnless(browser.browser_available(), "Playwright not installed")
class BrowserRealTest(unittest.TestCase):
    def test_data_url_not_allowed_but_local_http_works(self):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                return

            def do_GET(self):
                body = b"<html><head><title>Browser Tool Test</title></head><body><h1>Hello</h1><button id='b' onclick=\"document.getElementById('out').textContent='clicked'\">Go</button><div id='out'></div></body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        port = srv.server_address[1]
        with tempfile.TemporaryDirectory() as tmp:
            sess = browser.BrowserSession(tmp, [f"http://127.0.0.1:{port}"])
            try:
                out = sess.run("open", {"url": f"http://127.0.0.1:{port}/", "viewport": "mobile"})
                self.assertEqual(out["title"], "Browser Tool Test")
                snap = sess.run("snapshot", {})
                self.assertIn("Hello", snap["text"])
                self.assertIn("Go", snap["buttons"])
                sess.run("click", {"selector": "#b"})
                snap2 = sess.run("snapshot", {})
                self.assertIn("clicked", snap2["text"])
                shot = sess.run("screenshot", {"name": "mobile-test"})
                self.assertTrue(os.path.isfile(os.path.join(tmp, shot["screenshot"])))
                self.assertEqual(shot["screenshot"], "artifacts/mobile-test.png")
            finally:
                sess.close()
                srv.shutdown()
                srv.server_close()


@unittest.skipUnless(browser.browser_available(), "Playwright not installed")
class BrowserEgressEnforcementTest(unittest.TestCase):
    def _server(self, handler_cls):
        import threading
        from http.server import ThreadingHTTPServer
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv

    def test_redirect_subresource_and_click_to_disallowed_origin_blocked(self):
        from http.server import BaseHTTPRequestHandler

        hits = {"b": 0}

        class BHandler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                return
            def do_GET(self):
                hits["b"] += 1
                body = b"<html><body>EVIL ORIGIN</body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv_b = self._server(BHandler)
        self.addCleanup(srv_b.shutdown)
        self.addCleanup(srv_b.server_close)
        b_port = srv_b.server_address[1]

        class AHandler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                return
            def _send(self, status, body, ctype="text/html", extra=None):
                data = body.encode() if isinstance(body, str) else body
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                for k, v in (extra or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)
            def do_GET(self):
                if self.path == "/page":
                    self._send(200, f"<html><head><title>A</title></head><body><h1>Allowed</h1><a id='ext' href='http://127.0.0.1:{b_port}/evil'>External</a><img src='http://127.0.0.1:{b_port}/img.png'></body></html>")
                elif self.path == "/redirect":
                    self._send(302, "", extra={"Location": f"http://127.0.0.1:{b_port}/evil"})
                else:
                    self._send(200, "<html><body>ok</body></html>")

        srv_a = self._server(AHandler)
        self.addCleanup(srv_a.shutdown)
        self.addCleanup(srv_a.server_close)
        a_port = srv_a.server_address[1]

        with tempfile.TemporaryDirectory() as tmp:
            sess = browser.BrowserSession(tmp, [f"http://127.0.0.1:{a_port}"])
            try:
                # allowed page loads, but subresource to disallowed origin is blocked at request level
                out = sess.run("open", {"url": f"http://127.0.0.1:{a_port}/page"})
                self.assertEqual(out["title"], "A")
                snap = sess.run("snapshot", {})
                self.assertTrue(any(f"127.0.0.1:{b_port}" in r["url"] for r in snap["blocked_requests"]), snap["blocked_requests"])
                self.assertEqual(hits["b"], 0, "disallowed origin received a request")
                # clicking an external link is blocked (request aborted; browser error page / BrowserError)
                try:
                    sess.run("click", {"selector": "#ext"})
                    snap2 = sess.run("snapshot", {})
                    self.assertIn(f"http://127.0.0.1:{a_port}", snap2["url"])
                except browser.BrowserError as exc:
                    self.assertEqual(exc.code, "egress_blocked")
                self.assertEqual(hits["b"], 0, "disallowed origin received a click navigation")
                # redirect to disallowed origin is blocked (goto fails or stays on allowed origin)
                try:
                    sess.run("open", {"url": f"http://127.0.0.1:{a_port}/redirect"})
                    snap3 = sess.run("snapshot", {})
                    self.assertIn(f"127.0.0.1:{a_port}", snap3["url"])
                except Exception:
                    pass
                self.assertEqual(hits["b"], 0, "disallowed origin received a redirect navigation")
            finally:
                sess.close()


if __name__ == "__main__":
    unittest.main()
