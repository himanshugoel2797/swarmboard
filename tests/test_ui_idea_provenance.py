"""Playwright UI tests for idea split/derived-task provenance in the Integrate view, the card
Provenance timeline and the Ideas modal (desktop + mobile)."""

from __future__ import annotations

import os
import tempfile
import threading
import unittest

from swarmboard import browser, db, server as server_mod, service


def _idea_provenance_data(db_path: str, storage: str) -> dict:
    conn = db.connect(db_path)
    try:
        op = service.create_actor(conn, "operator", "human", "Operator")
        b1 = service.create_actor(conn, "builder-1", "agent")
        r1 = service.create_actor(conn, "reviewer-1", "agent")
        opr = service._get_actor_row(conn, op["id"])
        b1r = service._get_actor_row(conn, b1["id"])
        r1r = service._get_actor_row(conn, r1["id"])
        # project seeded from an idea -> plan card derived from that idea
        idea = service.create_idea(conn, b1r, "Tetris game", "browser tetris with tests", scope="project")
        promoted = service.promote_idea(conn, opr, idea["id"], target="project", project_fields={"name": "Tetris Provenance", "description": "idea split provenance UI test"}, request_plan=True)
        proj, board, plan_card = promoted["project"], promoted["board"], promoted["plan_card"]
        # project-scoped idea split into two linked tasks (source idea + sibling tasks)
        split_idea = service.create_idea(conn, opr, "add red squares", "red squares look nice", scope="task", project_id=proj["id"], board_id=board["id"])
        split = service.split_idea(conn, opr, split_idea["id"], [
            {"title": "Render red squares", "acceptance_criteria": "red squares visible on the board", "verification_instructions": "browser screenshot + unit test"},
            {"title": "Score red squares", "acceptance_criteria": "clearing a red square awards bonus", "verification_instructions": "unit test for bonus scoring"},
        ], rationale="split into rendering + scoring", source_card_id=plan_card["id"])
        t_render, t_score = split["tasks"]
        # verify the first split task -> pending integration carrying idea provenance
        cl = service.claim_card(conn, b1r, t_render["id"], session_id="sess-render")
        service.finish_attempt(conn, b1r, cl["attempt"]["id"], "succeeded", summary="rendered red squares")
        rv = service.claim_review(conn, r1r, t_render["id"], session_id="rev-render")
        res = service.finish_attempt(conn, r1r, rv["attempt"]["id"], "verified", evidence="tests pass; red squares rendered", summary="verified")
        assert res.get("integration") is not None and res["integration"]["status"] == "pending"
        # an open project-scoped idea to exercise the Split/Plan actions in the Ideas modal
        open_idea = service.create_idea(conn, opr, "polish ui", "make it look nice", scope="task", project_id=proj["id"], board_id=board["id"])
        return {
            "token": op["token"], "project_id": proj["id"], "board_id": board["id"], "plan_card_id": plan_card["id"],
            "origin_idea_id": idea["id"], "split_idea_id": split_idea["id"], "open_idea_id": open_idea["id"],
            "render_id": t_render["id"], "score_id": t_score["id"],
        }
    finally:
        conn.close()


@unittest.skipUnless(browser.browser_available(), "Playwright not installed")
class IdeaProvenanceUiPlaywrightTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db_path = os.path.join(cls.tmp.name, "ui.db")
        cls.storage = os.path.join(cls.tmp.name, "storage")
        db.init_db(cls.db_path)
        cls.data = _idea_provenance_data(cls.db_path, cls.storage)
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

    def _new_session(self):
        sess = browser.BrowserSession(self.shots, [self.base])
        self.addCleanup(sess.close)
        return sess

    def _login(self, sess, viewport):
        sess.open(self.base + "/", viewport=viewport)
        sess.wait_for(text="Sign in")
        sess.click(text="Sign in")
        sess.wait_for(selector='[name="token"]')
        sess.fill('[name="token"]', self.data["token"])
        sess.click("#modal-submit")
        sess.wait_for(text="operator (human)")
        sess.wait_for(selector="#project-select")

    def test_desktop_idea_split_provenance_integrate_and_timeline(self):
        sess = self._new_session()
        self._login(sess, "desktop")
        # Integrate queue shows the source idea chip on the pending split-task integration
        sess.click('a[data-view="integrate"]')
        sess.wait_for(text="Ready to integrate")
        sess.wait_for(text="Render red squares")
        snap = sess.snapshot()
        text = snap["text"]
        self.assertIn("add red squares", text)
        self.assertIn("idea split", text)
        self.assertIn("+1 sibling derived", text)
        card_sel = f'article.integration-card[data-card-id="{self.data["render_id"]}"]'
        self.assertEqual(sess._page.locator(f'{card_sel} [data-lineage="idea"]').count(), 1)
        self.assertEqual(sess._page.locator(f'{card_sel} [data-lineage="siblings"]').count(), 1)
        self.assertEqual(snap["page_errors"], [])
        self.assertLessEqual(snap["scroll_width"], snap["client_width"] + 2, "desktop integrate view overflows horizontally")
        sess.screenshot("desktop-idea-integrate-chip")

        # Provenance timeline for the split task: source idea + sibling derived task
        sess.click('article.integration-card:has-text("Render red squares") a[data-action="open-card"]')
        sess.wait_for(selector="#card-drawer")
        sess.click('[data-tab="provenance"]')
        sess.wait_for(selector='[data-stage="origin"]')
        snap = sess.snapshot()
        text = snap["text"]
        self.assertIn("split from idea", text)
        self.assertIn("idea #%d" % self.data["split_idea_id"], text)
        self.assertIn("add red squares", text)
        self.assertIn("idea split", text)
        self.assertIn("Derived from idea #%d" % self.data["split_idea_id"], text)
        self.assertIn("sibling cards (1)", text)
        self.assertIn("Score red squares", text)
        self.assertIn("Render red squares", text)
        self.assertEqual(sess._page.locator('[data-stage="origin"] [data-lineage="siblings"]').count(), 1)
        self.assertLessEqual(snap["scroll_width"], snap["client_width"] + 2, "desktop provenance timeline overflows horizontally")
        self.assertEqual(snap["page_errors"], [])
        sess.screenshot("desktop-idea-provenance-timeline")
        # click the sibling in the provenance timeline opens that card
        sess.click('[data-stage="origin"] a[data-id="%d"]' % self.data["score_id"])
        sess.wait_for(selector="#card-drawer")
        sess.click('[data-tab="provenance"]')
        sess.wait_for(selector='[data-stage="origin"]')
        text2 = sess.snapshot()["text"]
        self.assertIn("Render red squares", text2)
        self.assertIn("Score red squares", text2)
        sess.click('[data-action="close-card"]')

        # Ideas modal lists derived tasks/plan cards and offers Split/Plan actions for Open ideas
        sess.click('a[data-view="ideas"]')
        sess.wait_for(text="Promoted / dismissed")
        sess.click('.list-item:has-text("add red squares")')
        sess.wait_for(text="Derived tasks (2)")
        text = sess.snapshot()["text"]
        self.assertIn("Render red squares", text)
        self.assertIn("Score red squares", text)
        sess.click('[data-action="close-modal"]')
        # open the open idea to check the action buttons exist
        sess.click('.list-item:has-text("polish ui")')
        sess.wait_for(selector='[data-action="split-idea"]')
        self.assertEqual(sess._page.locator('[data-action="plan-idea"]').count(), 1)
        self.assertEqual(sess._page.locator('[data-action="split-idea"]').count(), 1)
        sess.click('[data-action="split-idea"]')
        sess.wait_for(text="Split idea #%d into tasks" % self.data["open_idea_id"])
        self.assertGreaterEqual(sess._page.locator("#split-rows .split-row").count(), 2)
        self.assertEqual(sess.snapshot()["page_errors"], [])
        sess.screenshot("desktop-idea-modal-split-form")

    def test_mobile_idea_provenance_integrate_and_timeline(self):
        sess = self._new_session()
        self._login(sess, "mobile")
        sess.click('a[data-view="integrate"]')
        sess.wait_for(text="Ready to integrate")
        sess.wait_for(text="Render red squares")
        snap = sess.snapshot()
        self.assertIn("add red squares", snap["text"])
        self.assertIn("idea split", snap["text"])
        self.assertIn("+1 sibling derived", snap["text"])
        self.assertLessEqual(snap["scroll_width"], snap["client_width"] + 2, "mobile integrate view overflows horizontally")
        self.assertEqual(snap["page_errors"], [])
        sess.screenshot("mobile-idea-integrate-chip")
        sess.click('article.integration-card:has-text("Render red squares") a[data-action="open-card"]')
        sess.wait_for(selector="#card-drawer")
        sess.click('[data-tab="provenance"]')
        sess.wait_for(selector='[data-stage="origin"]')
        snap = sess.snapshot()
        text = snap["text"]
        self.assertIn("split from idea", text)
        self.assertIn("add red squares", text)
        self.assertIn("Score red squares", text)
        self.assertIn("sibling cards (1)", text)
        self.assertLessEqual(snap["scroll_width"], snap["client_width"] + 2, "mobile provenance timeline overflows horizontally")
        self.assertEqual(snap["page_errors"], [])
        sess.screenshot("mobile-idea-provenance-timeline")


if __name__ == "__main__":
    unittest.main()
