"""Playwright UI test: refreshing preserves view, open card drawer, drawer tab and filters."""

from __future__ import annotations

import os
import tempfile
import threading
import unittest

from swarmboard import browser, db, server as server_mod, service


@unittest.skipUnless(browser.browser_available(), "Playwright not installed")
class UiRefreshStateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db_path = os.path.join(cls.tmp.name, "ui.db")
        cls.storage = os.path.join(cls.tmp.name, "storage")
        os.makedirs(cls.storage)
        db.init_db(cls.db_path)
        conn = db.connect(cls.db_path)
        try:
            op = service.create_actor(conn, "operator", "human", "Operator")
            opr = service._get_actor_row(conn, op["id"])
            proj = service.create_project(conn, opr, "Refresh Project", autonomy="semi_auto")
            board = service.create_board(conn, opr, proj["id"], "Main")
            card = service.create_card(conn, opr, board["id"], "Refresh card", description="Some **desc**", acceptance_criteria="a", verification_instructions="v", status="Pending")
            service.add_comment(conn, opr, card["id"], "Refresh comment marker")
            cls.card_id = card["id"]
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
        sess.wait_for(text="Refresh card")

    def _reload(self, sess):
        sess._page.reload(wait_until="load")

    def test_card_drawer_and_tab_survive_refresh(self):
        sess = browser.BrowserSession(self.shots, [self.base])
        self.addCleanup(sess.close)
        self._login(sess)
        sess.click(f'.card-tile[data-id="{self.card_id}"]')
        sess.wait_for(selector="#card-drawer:not(.hidden)")
        sess.click('[data-tab="discussion"]')
        sess.wait_for(text="Refresh comment marker")
        self.assertIn(f"/card/{self.card_id}/discussion", sess._page.evaluate("() => location.hash"))
        self._reload(sess)
        sess.wait_for(selector="#card-drawer:not(.hidden)")
        sess.wait_for(text="Refresh comment marker")
        self.assertEqual(sess._page.locator('[data-tab="discussion"].active').count(), 1)
        self.assertIn(f"/card/{self.card_id}/discussion", sess._page.evaluate("() => location.hash"))
        snap = sess.snapshot()
        self.assertEqual(snap["page_errors"], [])

    def test_view_under_drawer_survives_refresh(self):
        sess = browser.BrowserSession(self.shots, [self.base])
        self.addCleanup(sess.close)
        self._login(sess)
        # open card over the Status view on the Attempts tab via hash, then refresh
        sess._page.evaluate(f"() => {{ location.hash = '#/status/card/{self.card_id}/attempts'; }}")
        sess.wait_for(selector="#card-drawer:not(.hidden)")
        sess.wait_for(selector='[data-tab="attempts"].active')
        self.assertEqual(sess._page.locator('#main-nav a[data-view="status"].active').count(), 1)
        self._reload(sess)
        sess.wait_for(selector="#card-drawer:not(.hidden)")
        sess.wait_for(selector='[data-tab="attempts"].active')
        self.assertEqual(sess._page.locator('#main-nav a[data-view="status"].active').count(), 1)
        self.assertIn("#/status/card/", sess._page.evaluate("() => location.hash"))
        # closing the drawer leaves you on Status
        sess.click('[data-action="close-card"]')
        sess._page.wait_for_selector("#card-drawer.hidden", state="attached")
        self.assertEqual(sess._page.evaluate("() => location.hash"), "#/status")
        self.assertEqual(sess._page.locator('#main-nav a[data-view="status"].active').count(), 1)

    def test_integrate_view_and_filter_survive_refresh(self):
        sess = browser.BrowserSession(self.shots, [self.base])
        self.addCleanup(sess.close)
        self._login(sess)
        sess.click('a[data-view="integrate"]')
        sess.wait_for(text="Ready to integrate")
        sess.click('[data-action="integration-filter"][data-filter="all"]')
        self.assertEqual(sess._page.evaluate("() => location.hash"), "#/integrate")
        self._reload(sess)
        sess.wait_for(text="Ready to integrate")
        self.assertEqual(sess._page.locator('#main-nav a[data-view="integrate"].active').count(), 1)
        # 'all' filter button is the non-ghost active button after reload
        self.assertEqual(sess._page.locator('[data-action="integration-filter"][data-filter="all"]:not(.btn-ghost)').count(), 1)
        snap = sess.snapshot()
        self.assertEqual(snap["page_errors"], [])


if __name__ == "__main__":
    unittest.main()
