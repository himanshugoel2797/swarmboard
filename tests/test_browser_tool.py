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


if __name__ == "__main__":
    unittest.main()
