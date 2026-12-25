"""Project interaction graph: backend project graph + Playwright DAG view (not a radial circle)."""

from __future__ import annotations

import os
import tempfile
import threading
import unittest

from swarmboard import browser, db, server as server_mod, service


@unittest.skipUnless(browser.browser_available(), "Playwright not installed")
class ProjectGraphTest(unittest.TestCase):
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
            proj = service.create_project(conn, opr, "Graph Project", autonomy="semi_auto")
            board = service.create_board(conn, opr, proj["id"], "Main")
            a = service.create_card(conn, opr, board["id"], "Foundation task", acceptance_criteria="a", verification_instructions="v", status="Done", priority=50)
            b = service.create_card(conn, opr, board["id"], "Second task needs foundation", acceptance_criteria="a", verification_instructions="v", status="Pending", priority=50)
            c = service.create_card(conn, opr, board["id"], "Final integration", acceptance_criteria="a", verification_instructions="v", status="Pending", priority=40)
            service.add_link(conn, opr, b["id"], a["id"], "needs")
            service.add_link(conn, opr, c["id"], b["id"], "needs")
            cls.ids = (a["id"], b["id"], c["id"])
            cls.project_id = proj["id"]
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

    def test_project_graph_api(self):
        import json, urllib.request
        req = urllib.request.Request(f"{self.base}/api/graph/project?project_id={self.project_id}", headers={"Authorization": "Bearer " + self.token})
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read().decode())
        self.assertEqual(len(data["nodes"]), 3)
        kinds = sorted(e["kind"] for e in data["edges"])
        self.assertEqual(kinds, ["needs", "needs"])
        self.assertTrue(all("status" in n and "title" in n for n in data["nodes"]))

    def test_graph_view_is_layered_dag_with_clickable_cards(self):
        sess = browser.BrowserSession(self.shots, [self.base])
        self.addCleanup(sess.close)
        sess.open(self.base + "/", viewport="desktop")
        sess.wait_for(text="Sign in")
        sess.click(text="Sign in")
        sess.wait_for(selector='[name="token"]')
        sess.fill('[name="token"]', self.token)
        sess.click("#modal-submit")
        sess.wait_for(selector="#project-select")
        sess.click('a[data-view="graph"]')
        sess.wait_for(selector="#graph-content svg .gnode")
        self.assertEqual(sess._page.locator("#graph-content svg .gnode").count(), 3)
        self.assertEqual(sess._page.locator("#graph-content svg path.gedge").count(), 2)
        # needs chain laid out left-to-right by dependency depth: a < b < c
        xs = {}
        for cid in self.ids:
            tr = sess._page.locator(f'.gnode[data-node-id="{cid}"]').get_attribute("transform")
            xs[cid] = float(tr.split("translate(")[1].split(",")[0])
        a, b, c = self.ids
        self.assertLess(xs[a], xs[b])
        self.assertLess(xs[b], xs[c])
        # clicking a card node opens the card drawer
        sess.click(f'.gnode[data-node-id="{c}"]')
        sess.wait_for(selector="#card-drawer:not(.hidden)")
        self.assertIn(f"#{c}", sess._page.locator("#card-drawer h2").inner_text())
        snap = sess.snapshot()
        self.assertEqual(snap["page_errors"], [])
        sess.screenshot("graph-dag")


if __name__ == "__main__":
    unittest.main()
