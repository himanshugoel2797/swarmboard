"""Playwright UI test: board column card ordering (Done newest-finished first; active columns priority desc)."""

from __future__ import annotations

import os
import tempfile
import threading
import unittest

from swarmboard import browser, db, server as server_mod, service


@unittest.skipUnless(browser.browser_available(), "Playwright not installed")
class UiCardOrderTest(unittest.TestCase):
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
            proj = service.create_project(conn, opr, "Order Project", autonomy="semi_auto")
            board = service.create_board(conn, opr, proj["id"], "Main")
            cls.token = op["token"]
            cls.board_id = board["id"]

            def mk(title, priority, status="Pending", sort_key=0.0):
                c = service.create_card(conn, opr, board["id"], title, acceptance_criteria="a", verification_instructions="v", status=status, priority=priority, sort_key=sort_key)
                return c["id"]

            # Done cards: priorities deliberately scrambled vs finish order
            d_old = mk("done-oldest", 10)
            d_new = mk("done-newest", 50)
            d_mid = mk("done-middle", 30)
            for cid, ts in ((d_old, 1000.0), (d_new, 3000.0), (d_mid, 2000.0)):
                conn.execute("UPDATE cards SET status='Done', updated_at=? WHERE id=?", (ts, cid))
            cls.done_expected = [str(d_new), str(d_mid), str(d_old)]

            # Pending cards: priority desc, sort_key asc, id asc
            p_low = mk("pending-low", 10, sort_key=1.0)
            p_high = mk("pending-high", 50, sort_key=1.0)
            p_mid = mk("pending-mid", 30, sort_key=1.0)
            p_high2 = mk("pending-high-second", 50, sort_key=2.0)
            cls.pending_expected = [str(p_high), str(p_high2), str(p_mid), str(p_low)]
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

    def test_column_order(self):
        sess = browser.BrowserSession(self.shots, [self.base])
        self.addCleanup(sess.close)
        sess.open(self.base + "/", viewport="desktop")
        sess.wait_for(text="Sign in")
        sess.click(text="Sign in")
        sess.wait_for(selector='[name="token"]')
        sess.fill('[name="token"]', self.token)
        sess.click("#modal-submit")
        sess.wait_for(selector="#project-select")
        sess.wait_for(text="done-newest")
        done_ids = sess._page.eval_on_selector_all('.column[data-status="Done"] .card-tile', "els => els.map(e => e.getAttribute('data-id'))")
        pending_ids = sess._page.eval_on_selector_all('.column[data-status="Pending"] .card-tile', "els => els.map(e => e.getAttribute('data-id'))")
        self.assertEqual(done_ids, self.done_expected, f"Done column should be newest-finished first: {done_ids}")
        self.assertEqual(pending_ids, self.pending_expected, f"Pending column should be priority desc, sort_key asc: {pending_ids}")
        snap = sess.snapshot()
        self.assertEqual(snap["page_errors"], [])
        sess.screenshot("board-card-order")


if __name__ == "__main__":
    unittest.main()
