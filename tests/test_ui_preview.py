"""Playwright UI test: project app preview link is discoverable from the board toolbar and Admin projects."""

from __future__ import annotations

import os
import tempfile
import threading
import unittest
import urllib.request

from swarmboard import browser, db, server as server_mod, service


@unittest.skipUnless(browser.browser_available(), "Playwright not installed")
class UiPreviewLinkTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db_path = os.path.join(cls.tmp.name, "ui.db")
        cls.storage = os.path.join(cls.tmp.name, "storage")
        cls.repo = os.path.join(cls.tmp.name, "app-repo")
        os.makedirs(cls.repo)
        with open(os.path.join(cls.repo, "index.html"), "w", encoding="utf-8") as fh:
            fh.write("<!doctype html><html><body><h1>My App</h1></body></html>")
        db.init_db(cls.db_path)
        conn = db.connect(cls.db_path)
        try:
            op = service.create_actor(conn, "operator", "human", "Operator")
            opr = service._get_actor_row(conn, op["id"])
            p1 = service.create_project(conn, opr, "App Project", repo_path=cls.repo, autonomy="semi_auto")
            b1 = service.create_board(conn, opr, p1["id"], "Main")
            service.create_card(conn, opr, b1["id"], "Task one", acceptance_criteria="a", verification_instructions="v", status="Pending")
            p2 = service.create_project(conn, opr, "No App Project", autonomy="semi_auto")
            service.create_board(conn, opr, p2["id"], "Main")
            cls.app_project_id = p1["id"]
            cls.token = op["token"]
        finally:
            conn.close()
        cls.srv = server_mod.create_server("127.0.0.1", 0, cls.db_path, cls.storage, quiet=True, auth_mode="token")
        cls.port = cls.srv.server_address[1]
        cls.base = f"http://127.0.0.1:{cls.port}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.shots = os.path.join(cls.tmp.name, "shots")
        os.makedirs(cls.shots, exist_ok=True)

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.tmp.cleanup()

    def _login(self, sess):
        sess.open(self.base + "/", viewport="desktop")
        sess.wait_for(text="Sign in")
        sess.click(text="Sign in")
        sess.wait_for(selector='[name="token"]')
        sess.fill('[name="token"]', self.token)
        sess.click("#modal-submit")
        sess.wait_for(selector="#project-select")

    def test_board_toolbar_and_admin_show_open_app_link(self):
        sess = browser.BrowserSession(self.shots, [self.base])
        self.addCleanup(sess.close)
        self._login(sess)
        sess.wait_for(text="Task one")
        link = sess._page.locator("#open-app-link")
        link.wait_for(state="visible")
        href = link.get_attribute("href")
        self.assertEqual(href, f"/preview/{self.app_project_id}/")
        self.assertEqual(link.get_attribute("target"), "_blank")
        self.assertIn("Open app", link.inner_text())
        # preview URL actually serves the app
        with urllib.request.urlopen(self.base + href, timeout=10) as r:
            self.assertEqual(r.status, 200)
            self.assertIn(b"My App", r.read())
        snap = sess.snapshot()
        self.assertEqual(snap["page_errors"], [])
        self.assertLessEqual(snap["scroll_width"], snap["client_width"] + 2)
        sess.screenshot("preview-link-board")
        # Admin -> Projects shows Open app only for previewable projects
        sess.click('a[data-view="admin"]')
        sess.wait_for(text="Admin")
        admin_text = sess.snapshot()["text"]
        self.assertIn("Open app", admin_text)
        hrefs = sess._page.eval_on_selector_all('a[href^="/preview/"]', "els => els.map(e => e.getAttribute('href'))")
        self.assertIn(f"/preview/{self.app_project_id}/", hrefs)
        # switch to the project without an app: no toolbar link
        opts = sess._page.eval_on_selector_all("#project-select option", "els => els.map(e => [e.value, e.textContent])")
        noapp_val = [o[0] for o in opts if o[1] == "No App Project"][0]
        sess.run("select", {"selector": "#project-select", "value": noapp_val})
        sess.wait_for(text="No boards yet" if False else "Main")
        sess.wait_for(text="Refresh")
        self.assertEqual(sess._page.locator("#open-app-link").count(), 0)

    def test_mobile_toolbar_preview_link_no_overflow(self):
        sess = browser.BrowserSession(self.shots, [self.base])
        self.addCleanup(sess.close)
        sess.open(self.base + "/", viewport="mobile")
        sess.wait_for(text="Sign in")
        sess.click(text="Sign in")
        sess.wait_for(selector='[name="token"]')
        sess.fill('[name="token"]', self.token)
        sess.click("#modal-submit")
        sess.wait_for(selector="#project-select")
        sess.wait_for(text="Task one")
        link = sess._page.locator("#open-app-link")
        link.wait_for(state="visible")
        self.assertEqual(link.get_attribute("href"), f"/preview/{self.app_project_id}/")
        snap = sess.snapshot()
        self.assertEqual(snap["page_errors"], [])
        self.assertLessEqual(snap["scroll_width"], snap["client_width"] + 2)
        sess.screenshot("preview-link-mobile")


if __name__ == "__main__":
    unittest.main()
