"""Playwright UI test: agent-authored markdown is rendered safely in card overview, comments and transcripts."""

from __future__ import annotations

import os
import tempfile
import threading
import unittest

from swarmboard import browser, db, server as server_mod, service


@unittest.skipUnless(browser.browser_available(), "Playwright not installed")
class UiMarkdownTest(unittest.TestCase):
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
            proj = service.create_project(conn, opr, "MD Project", autonomy="semi_auto")
            board = service.create_board(conn, opr, proj["id"], "Main")
            desc = (
                "# QA Report\n\n"
                "This is **bold** and *italic* and `inline code`.\n\n"
                "- item one\n"
                "- item two\n\n"
                "[Link](https://example.com)\n\n"
                "```js\nconst x = 1;\n```\n\n"
                "<script>window.__xss = 1</script>\n"
            )
            card = service.create_card(
                conn, opr, board["id"], "Markdown card", description=desc,
                acceptance_criteria="1. **First** criterion\n2. Second criterion",
                verification_instructions="Run `npm test` and check **all** pass.",
                status="Pending",
            )
            service.update_card(conn, opr, card["id"], {"result_summary": "Done with **bold** result"})
            service.add_comment(conn, opr, card["id"], "## Finding\n\n- fixed **bug**\n- see `src/game.js`")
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

    def test_markdown_rendered_safely(self):
        sess = browser.BrowserSession(self.shots, [self.base])
        self.addCleanup(sess.close)
        sess.open(self.base + "/", viewport="desktop")
        sess.wait_for(text="Sign in")
        sess.click(text="Sign in")
        sess.wait_for(selector='[name="token"]')
        sess.fill('[name="token"]', self.token)
        sess.click("#modal-submit")
        sess.wait_for(selector="#project-select")
        sess.wait_for(text="Markdown card")
        sess.click(f'.card-tile[data-id="{self.card_id}"]')
        sess.wait_for(selector="#card-drawer")
        sess.wait_for(selector="#drawer-tab-content .prose h1")
        # headings, emphasis, inline code, lists, links, fenced code rendered
        content = "#drawer-tab-content"
        self.assertEqual(sess._page.locator(f'{content} .prose h1').first.inner_text(), "QA Report")
        self.assertGreaterEqual(sess._page.locator(f'{content} .prose strong').count(), 3)
        self.assertIn("inline code", sess._page.locator(f'{content} .prose code').first.inner_text())
        self.assertEqual(sess._page.locator(f'{content} .prose ul li').count(), 2)
        link = sess._page.locator(f'{content} .prose a[href="https://example.com"]')
        self.assertEqual(link.count(), 1)
        self.assertIn("const x = 1;", sess._page.locator(f'{content} .prose pre code').first.inner_text())
        # raw markdown markers not shown as literal text; script tag escaped and not executed
        body_text = sess._page.locator(content).inner_text()
        self.assertNotIn("**bold**", body_text)
        self.assertNotIn("# QA Report", body_text)
        self.assertEqual(sess._page.locator(f'{content} .prose script').count(), 0)
        self.assertIsNone(sess._page.evaluate("() => window.__xss"))
        # discussion comment markdown rendered
        sess.click('[data-tab="discussion"]')
        sess.wait_for(selector=".comment-body h2")
        self.assertEqual(sess._page.locator(".comment-body h2").first.inner_text(), "Finding")
        self.assertGreaterEqual(sess._page.locator(".comment-body strong").count(), 1)
        self.assertEqual(sess._page.locator(".comment-body ul li").count(), 2)
        snap = sess.snapshot()
        self.assertEqual(snap["page_errors"], [])
        sess.screenshot("markdown-card")


if __name__ == "__main__":
    unittest.main()
