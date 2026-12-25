"""Playwright UI test: creating multiple projects and switching between them (top-bar switcher + button)."""

from __future__ import annotations

import os
import tempfile
import threading
import unittest

from swarmboard import browser, db, server as server_mod, service


@unittest.skipUnless(browser.browser_available(), "Playwright not installed")
class UiMultipleProjectsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db_path = os.path.join(cls.tmp.name, "ui.db")
        cls.storage = os.path.join(cls.tmp.name, "storage")
        db.init_db(cls.db_path)
        conn = db.connect(cls.db_path)
        try:
            op = service.create_actor(conn, "operator", "human", "Operator")
            opr = service._get_actor_row(conn, op["id"])
            p1 = service.create_project(conn, opr, "First Project", description="first", autonomy="semi_auto")
            b1 = service.create_board(conn, opr, p1["id"], "Main")
            service.create_card(conn, opr, b1["id"], "First project task", acceptance_criteria="a", verification_instructions="v", status="Pending")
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

    def test_create_second_project_and_switch(self):
        sess = browser.BrowserSession(self.shots, [self.base])
        self.addCleanup(sess.close)
        sess.open(self.base + "/", viewport="desktop")
        sess.wait_for(text="Sign in")
        sess.click(text="Sign in")
        sess.wait_for(selector='[name="token"]')
        sess.fill('[name="token"]', self.token)
        sess.click("#modal-submit")
        sess.wait_for(selector="#project-select")
        sess.wait_for(text="First project task")
        # Status page shows generated tokens (not cumulative prompt totals)
        sess.click('a[data-view="status"]')
        sess.wait_for(text="Generated tokens")
        snap_status = sess.snapshot()
        self.assertNotIn("Tokens billed", snap_status["text"])
        self.assertNotIn("billed tokens", snap_status["text"])
        sess.click('a[data-view="board"]')
        sess.wait_for(text="First project task")
        # switcher offers new project option + button for humans
        self.assertTrue(os.path.exists(self.shots))
        html = sess._page.inner_html("#project-switcher")
        self.assertIn("New project", html)
        # create second project from top-bar + button
        sess.click("#new-project-btn")
        sess.wait_for(selector='[name="name"]')
        sess.fill('[name="name"]', "Second Project")
        sess.fill('[name="description"]', "created from UI")
        sess.click("#modal-submit")
        sess.wait_for(text="no boards yet")
        # both projects present in switcher; switch back to First Project
        opts = sess._page.eval_on_selector_all("#project-select option", "els => els.map(e => [e.value, e.textContent])")
        labels = [o[1] for o in opts]
        self.assertIn("First Project", labels)
        self.assertIn("Second Project", labels)
        self.assertTrue(any("New project" in l for l in labels))
        first_val = [o[0] for o in opts if o[1] == "First Project"][0]
        sess.run("select", {"selector": "#project-select", "value": first_val})
        sess.wait_for(text="First project task")
        # create a board in Second Project then switch again
        second_val = [o[0] for o in opts if o[1] == "Second Project"][0]
        sess.run("select", {"selector": "#project-select", "value": second_val})
        sess.wait_for(text="no boards yet")
        sess.click(text="Create a board")
        sess.wait_for(selector='[name="name"]')
        sess.fill('[name="name"]', "Second Board")
        sess.click("#modal-submit")
        sess.wait_for(text="Second Board")
        # no page errors / overflow
        snap = sess.snapshot()
        self.assertEqual(snap["page_errors"], [])
        self.assertLessEqual(snap["scroll_width"], snap["client_width"] + 2)
        sess.screenshot("multi-project-switch")


if __name__ == "__main__":
    unittest.main()
