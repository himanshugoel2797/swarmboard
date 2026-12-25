"""Playwright UI tests for project result access: 'Open app' preview links in the board toolbar/header
and Admin -> Projects list (desktop + mobile), plus opening the preview app itself."""

from __future__ import annotations

import os
import tempfile
import threading
import unittest
import urllib.request

from swarmboard import browser, db, server as server_mod, service


def _write(path: str, content: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)


@unittest.skipUnless(browser.browser_available(), "Playwright not installed")
class PreviewUiPlaywrightTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db_path = os.path.join(cls.tmp.name, "ui.db")
        cls.storage = os.path.join(cls.tmp.name, "storage")
        cls.repo_app = os.path.join(cls.tmp.name, "repo-app")
        cls.repo_plain = os.path.join(cls.tmp.name, "repo-plain")
        os.makedirs(cls.storage)
        _write(os.path.join(cls.repo_app, "index.html"), "<!doctype html><html><head><title>Preview App Marker</title><link rel=\"stylesheet\" href=\"src/style.css\"></head><body><h1>Preview App Marker</h1><div id=\"app\"></div><script type=\"module\" src=\"src/main.js\"></script></body></html>\n")
        _write(os.path.join(cls.repo_app, "src", "main.js"), "document.getElementById('app').textContent = 'preview js loaded';\n")
        _write(os.path.join(cls.repo_app, "src", "style.css"), "body { color: #123456; }\n")
        os.makedirs(cls.repo_plain)
        _write(os.path.join(cls.repo_plain, "README.md"), "no app here\n")
        db.init_db(cls.db_path)
        conn = db.connect(cls.db_path)
        try:
            op = service.create_actor(conn, "operator", "human", "Operator")
            opr = service._get_actor_row(conn, op["id"])
            app_proj = service.create_project(conn, opr, "Preview App Project", description="has a web app", repo_path=cls.repo_app)
            app_board = service.create_board(conn, opr, app_proj["id"], "Main")
            service.create_card(conn, opr, app_board["id"], "Preview task", acceptance_criteria="a", verification_instructions="v", status="Pending")
            plain_proj = service.create_project(conn, opr, "Plain Project", description="no index.html", repo_path=cls.repo_plain)
            plain_board = service.create_board(conn, opr, plain_proj["id"], "Main")
            service.create_card(conn, opr, plain_board["id"], "Plain task", acceptance_criteria="a", verification_instructions="v", status="Pending")
            cls.app_id = app_proj["id"]
            cls.plain_id = plain_proj["id"]
            cls.token = op["token"]
        finally:
            conn.close()
        cls.srv = server_mod.create_server("127.0.0.1", 0, cls.db_path, cls.storage, quiet=True, auth_mode="token")
        cls.port = cls.srv.server_address[1]
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.preview_url = f"/preview/{cls.app_id}/"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.shots = os.path.join(cls.tmp.name, "shots")
        os.makedirs(cls.shots, exist_ok=True)

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.tmp.cleanup()

    def _new_session(self):
        sess = browser.BrowserSession(self.shots, [self.base])
        self.addCleanup(sess.close)
        return sess

    def _login(self, sess, viewport):
        sess.open(self.base + "/", viewport=viewport)
        sess.wait_for(text="Sign in")
        sess.click(text="Sign in")
        sess.wait_for(selector='[name="token"]')
        sess.fill('[name="token"]', self.token)
        sess.click("#modal-submit")
        sess.wait_for(text="operator (human)")
        sess.wait_for(selector="#project-select")

    def _switch_project(self, sess, project_id: int):
        sess.run("select", {"selector": "#project-select", "value": str(project_id)})
        sess._page.wait_for_function(
            "(pid) => { const sel = document.querySelector('#project-select'); return sel && String(sel.value) === String(pid); }",
            arg=project_id,
        )

    def test_desktop_preview_links_board_header_admin_and_opens_app(self):
        sess = self._new_session()
        self._login(sess, "desktop")
        sess.wait_for(text="Preview task")
        # board toolbar: prominent Open app link with correct href/target/rel
        link = sess._page.locator('a[data-preview-link]')
        self.assertEqual(link.count(), 1)
        self.assertEqual(link.get_attribute("href"), self.preview_url)
        self.assertEqual(link.get_attribute("target"), "_blank")
        self.assertEqual(link.get_attribute("rel"), "noopener")
        self.assertIn("Open app", link.inner_text())
        # board header preview bar shows the full URL + copy-link button
        bar = sess._page.locator("[data-preview-bar]")
        self.assertEqual(bar.count(), 1)
        self.assertIn(self.base + self.preview_url, bar.inner_text())
        self.assertEqual(sess._page.locator("[data-preview-bar] a[data-preview-url]").get_attribute("href"), self.preview_url)
        snap = sess.snapshot()
        self.assertEqual(snap["page_errors"], [])
        self.assertLessEqual(snap["scroll_width"], snap["client_width"] + 2, "desktop board preview bar overflows horizontally")
        sess.screenshot("desktop-board-preview-link")

        # copy-link button confirms with the URL
        sess.click('[data-action="copy-preview-url"]')
        sess.wait_for(text="Preview link copied")
        self.assertIn(self.base + self.preview_url, sess.snapshot()["text"])

        # the preview endpoint returns the app (index.html + assets)
        with urllib.request.urlopen(self.base + self.preview_url, timeout=10) as r:
            self.assertEqual(r.status, 200)
            body = r.read().decode("utf-8", errors="replace")
        self.assertIn("Preview App Marker", body)
        with urllib.request.urlopen(self.base + self.preview_url + "src/main.js", timeout=10) as r:
            self.assertEqual(r.status, 200)
            self.assertIn("preview js loaded", r.read().decode("utf-8", errors="replace"))

        # clicking Open app opens the app in a new tab
        with sess._page.expect_popup(timeout=15000) as pop_info:
            sess.click("a[data-preview-link]")
        popup = pop_info.value
        popup.wait_for_load_state()
        popup.wait_for_function("() => document.body && document.body.innerText.includes('Preview App Marker')")
        self.assertIn("Preview App Marker", popup.inner_text("body"))
        self.assertTrue(popup.url.startswith(self.base + self.preview_url), popup.url)
        popup.close()

        # non-previewable project shows no preview link/bar
        self._switch_project(sess, self.plain_id)
        sess.wait_for(text="Plain task")
        self.assertEqual(sess._page.locator("a[data-preview-link]").count(), 0)
        self.assertEqual(sess._page.locator("[data-preview-bar]").count(), 0)
        snap_plain = sess.snapshot()
        self.assertEqual(snap_plain["page_errors"], [])
        self.assertLessEqual(snap_plain["scroll_width"], snap_plain["client_width"] + 2, "desktop plain board overflows horizontally")
        sess.screenshot("desktop-board-no-preview")

        # Admin -> Projects list: only the previewable project gets an Open app link
        sess.click('a[data-view="admin"]')
        sess.wait_for(text="Admin")
        admin_links = sess._page.locator('a[data-preview-link]')
        self.assertEqual(admin_links.count(), 1)
        self.assertEqual(admin_links.first.get_attribute("href"), self.preview_url)
        self.assertEqual(admin_links.first.get_attribute("target"), "_blank")
        self.assertEqual(admin_links.first.get_attribute("rel"), "noopener")
        admin_text = sess.snapshot()["text"]
        self.assertIn("Preview App Project", admin_text)
        self.assertIn("Plain Project", admin_text)
        snap_admin = sess.snapshot()
        self.assertEqual(snap_admin["page_errors"], [])
        self.assertLessEqual(snap_admin["scroll_width"], snap_admin["client_width"] + 2, "desktop admin projects overflow horizontally")
        sess.screenshot("desktop-admin-preview-link")

        # switching back to the app project restores the link
        self._switch_project(sess, self.app_id)
        sess.wait_for(text="Preview task")
        self.assertEqual(sess._page.locator("a[data-preview-link]").count(), 1)
        self.assertEqual(sess.snapshot()["page_errors"], [])

    def test_mobile_preview_links_no_overflow(self):
        sess = self._new_session()
        self._login(sess, "mobile")
        sess.wait_for(text="Preview task")
        link = sess._page.locator("a[data-preview-link]")
        self.assertEqual(link.count(), 1)
        self.assertEqual(link.get_attribute("href"), self.preview_url)
        self.assertIn("Open app", link.inner_text())
        self.assertEqual(sess._page.locator("[data-preview-bar]").count(), 1)
        snap = sess.snapshot()
        self.assertEqual(snap["page_errors"], [])
        self.assertLessEqual(snap["scroll_width"], snap["client_width"] + 2, "mobile board preview link/bar overflows horizontally")
        sess.screenshot("mobile-board-preview-link")
        # preview app loads on mobile viewport too
        sess.open(self.base + self.preview_url, viewport="mobile")
        sess.wait_for(text="Preview App Marker")
        snap_app = sess.snapshot()
        self.assertEqual(snap_app["page_errors"], [])
        self.assertLessEqual(snap_app["scroll_width"], snap_app["client_width"] + 2, "mobile preview app overflows horizontally")
        sess.screenshot("mobile-preview-app")
        # Admin projects list link visible on mobile without overflow
        self._login(sess, "mobile")
        sess.click('a[data-view="admin"]')
        sess.wait_for(text="Admin")
        self.assertEqual(sess._page.locator('a[data-preview-link]').count(), 1)
        snap_admin = sess.snapshot()
        self.assertEqual(snap_admin["page_errors"], [])
        self.assertLessEqual(snap_admin["scroll_width"], snap_admin["client_width"] + 2, "mobile admin preview link overflows horizontally")
        sess.screenshot("mobile-admin-preview-link")


    def test_preview_is_sandboxed_cannot_read_board_localstorage_token(self):
        sess = browser.BrowserSession(self.shots, [self.base])
        self.addCleanup(sess.close)
        self._login(sess, "desktop")
        tok_before = sess._page.evaluate("() => localStorage.getItem('sb_token')")
        self.assertTrue(tok_before, "board UI should have stored the bearer token in localStorage")
        # load the preview app in the same browser context; CSP sandbox makes it an opaque origin
        sess.open(self.base + self.preview_url, viewport="desktop")
        sess.wait_for(text="Preview App Marker")
        result = sess._page.evaluate("""() => {
            try { const v = localStorage.getItem('sb_token'); return { blocked: false, token: v }; }
            catch (e) { return { blocked: true, name: e.name }; }
        }""")
        self.assertTrue(result.get("blocked"), f"preview JS could read board localStorage: {result}")
        # scripts still run in the sandboxed preview
        self.assertEqual(sess._page.locator("#app").inner_text(), "preview js loaded")
        snap = sess.snapshot()
        self.assertEqual(snap["page_errors"], [])


if __name__ == "__main__":
    unittest.main()
