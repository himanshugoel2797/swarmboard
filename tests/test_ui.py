"""UI verification with Playwright (desktop + mobile): real server, demo data, full lifecycle data, screenshots.

Skipped cleanly when Playwright is not installed (e.g. minimal CI without the dev dependency).
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest

from swarmboard import browser, db, server as server_mod, service


def _lifecycle_data(db_path: str, storage: str) -> dict:
    conn = db.connect(db_path)
    try:
        op = service.create_actor(conn, "operator", "human", "Operator")
        b1 = service.create_actor(conn, "builder-1", "agent")
        b2 = service.create_actor(conn, "builder-2", "agent")
        r1 = service.create_actor(conn, "reviewer-1", "agent")
        opr = service._get_actor_row(conn, op["id"])
        b2r = service._get_actor_row(conn, b2["id"])
        r1r = service._get_actor_row(conn, r1["id"])
        proj = service.create_project(conn, opr, "UI Demo Project", description="Project used by the UI test", repo_path="/tmp/ui-demo", test_command="pytest -q", protected_paths=["tests/"])
        board = service.create_board(conn, opr, proj["id"], "Main Board")
        epic = service.create_card(conn, opr, board["id"], "UI Epic", kind="epic", description="Epic container")
        task = service.create_card(conn, opr, board["id"], "Verified UI task", parent_card_id=epic["id"], description="Build a mobile responsive thing.", acceptance_criteria="Works on desktop and mobile", verification_instructions="Playwright checks", status="Pending")
        idea = service.create_idea(conn, b1, "Idea: dark mode toggle", "A vague idea for discussion", scope="task", project_id=proj["id"], board_id=board["id"])
        service.add_idea_comment(conn, b1, idea["id"], "Would be nice for night driving")
        project_idea = service.create_idea(conn, b1, "Project idea: multiplayer racing", "Race against friends", scope="project")
        # full lifecycle on task: builder-2 works, reviewer requests improvement, builder resumes, fresh reviewer verifies
        cl = service.claim_card(conn, b2r, task["id"], session_id="sess-b2")
        att = cl["attempt"]["id"]
        tr = "\n".join(json.dumps(e) for e in [
            {"type": "meta", "schema_version": 1, "producer": "ui-test", "harness": "builtin", "model": "default", "session_id": "sess-b2", "card_id": task["id"], "attempt_id": att, "created_at": 1735000000.0},
            {"type": "message", "role": "user", "content": "Build a mobile responsive thing."},
            {"type": "tool_call", "id": "c1", "name": "shell", "arguments": {"command": "pytest -q"}},
            {"type": "tool_result", "tool_call_id": "c1", "ok": True, "output": "3 passed"},
            {"type": "message", "role": "assistant", "content": "Implemented and tested."},
            {"type": "compaction", "summary": "older turns summarized for context", "tokens_before": 120000, "tokens_after": 18000, "fallback": False},
            {"type": "result", "result": {"summary": "implemented", "prompt_tokens": 120, "completion_tokens": 30}},
        ]) + "\n"
        service.upload_transcript(conn, b2r, att, tr.encode(), storage)
        service.upload_artifact(conn, b2r, att, "run.log", "text/plain", b"test log\n", storage, kind="log")
        service.finish_attempt(conn, b2r, att, "succeeded", summary="implemented feature")
        rv = service.claim_review(conn, r1r, task["id"], session_id="sess-r1")
        service.finish_attempt(conn, r1r, rv["attempt"]["id"], "needs_improvement", evidence="edge case test_x fails", summary="fix edge case")
        imp = service.claim_improvement(conn, b2r, task["id"])
        service.finish_attempt(conn, b2r, imp["attempt"]["id"], "succeeded", summary="fixed edge case")
        r2 = service.create_actor(conn, "reviewer-2", "agent")
        r2r = service._get_actor_row(conn, r2["id"])
        rv2 = service.claim_review(conn, r2r, task["id"])
        service.finish_attempt(conn, r2r, rv2["attempt"]["id"], "verified", evidence="pytest passes; transcript checked", summary="verified")
        # a pending review task and a blocked/backlog task for column variety
        t2 = service.create_card(conn, opr, board["id"], "Pending review task", acceptance_criteria="ac", verification_instructions="vi", status="Pending")
        cl2 = service.claim_card(conn, b2r, t2["id"])
        service.finish_attempt(conn, b2r, cl2["attempt"]["id"], "succeeded", summary="done")
        service.add_comment(conn, opr, task["id"], "Looks good overall, one edge case noted.")
        return {"token": op["token"], "task_id": task["id"], "epic_id": epic["id"], "idea_id": idea["id"], "attempt_id": att, "project_id": proj["id"], "board_id": board["id"]}
    finally:
        conn.close()


@unittest.skipUnless(browser.browser_available(), "Playwright not installed")
class UiPlaywrightTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db_path = os.path.join(cls.tmp.name, "ui.db")
        cls.storage = os.path.join(cls.tmp.name, "storage")
        db.init_db(cls.db_path)
        cls.data = _lifecycle_data(cls.db_path, cls.storage)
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
        # not signed in -> Sign in button visible
        sess.wait_for(text="Sign in")
        sess.click(text="Sign in")
        sess.wait_for(selector='[name="token"]')
        sess.fill('[name="token"]', self.data["token"])
        sess.click("#modal-submit")
        sess.wait_for(text="operator (human)")
        sess.wait_for(selector="#project-select")

    def test_desktop_board_drawer_transcript_and_views(self):
        sess = self._new_session()
        self._login(sess, "desktop")
        sess.wait_for(text="Main Board")
        sess.wait_for(text="Verified UI task")
        snap = sess.snapshot()
        snap_lower = snap["text"].lower()
        for col in ("Backlog", "Pending", "In Progress", "Pending Review", "Needs Improvement", "Done"):
            self.assertIn(col.lower(), snap_lower, f"missing column {col}")
        self.assertIn("UI Epic", snap["text"])
        self.assertIn("Plan project", snap["text"])
        self.assertEqual(snap["page_errors"], [])
        # no horizontal page overflow on desktop
        self.assertLessEqual(snap["scroll_width"], snap["client_width"] + 2, "desktop page overflows horizontally")
        sess.screenshot("desktop-board")

        # open the verified task card
        sess.click(text="Verified UI task")
        sess.wait_for(selector="#card-drawer")
        sess.wait_for(text="ACCEPTANCE CRITERIA")
        snap = sess.snapshot()
        self.assertIn("Works on desktop and mobile", snap["text"])
        self.assertIn("playwright checks", snap["text"].lower())
        self.assertIn("verification history", snap["text"].lower())
        self.assertIn("pytest passes; transcript checked", snap["text"])
        sess.screenshot("desktop-card-overview")

        # discussion tab
        sess.click('[data-tab="discussion"]')
        sess.wait_for(text="Looks good overall")
        sess.fill("#comment-body", "UI test comment from Playwright")
        sess.click(text="Post comment")
        sess.wait_for(text="UI test comment from Playwright")

        # attempts tab + transcript viewer
        sess.click('[data-tab="attempts"]')
        sess.wait_for(text="Attempt #")
        snap = sess.snapshot()
        self.assertIn("work", snap["text"])
        self.assertIn("review", snap["text"])
        self.assertIn("improvement", snap["text"])
        sess.click(text="View transcript")
        sess.wait_for(selector=".transcript-entry")
        snap = sess.snapshot()
        self.assertIn("Build a mobile responsive thing.", snap["text"])
        self.assertIn("pytest -q", snap["text"])
        self.assertIn("3 passed", snap["text"])
        self.assertIn("Implemented and tested.", snap["text"])
        self.assertIn("older turns summarized for context", snap["text"])
        self.assertIn("compaction", snap["text"].lower())
        self.assertIn("tokens 120,000", snap["text"])
        sess.screenshot("desktop-transcript")
        sess.click('[data-action="close-modal"]')

        # artifacts tab
        sess.click('[data-tab="artifacts"]')
        sess.wait_for(text="run.log")

        # graph tab in drawer
        sess.click('[data-tab="graph"]')
        sess.wait_for(selector="#card-graph-box svg")

        # timeline tab
        sess.click('[data-tab="timeline"]')
        sess.wait_for(text="attempt_finished")
        sess.click('[data-action="close-card"]')

        # ideas view (seeds for projects & tasks)
        sess.click('a[data-view="ideas"]')
        sess.wait_for(text="Idea: dark mode toggle")
        sess.wait_for(text="Project idea: multiplayer racing")
        snap = sess.snapshot()
        low = snap["text"].lower()
        self.assertIn("new project ideas", low)
        self.assertIn("task ideas", low)
        sess.screenshot("desktop-ideas")
        # open idea modal: comments + promote/dismiss actions for human
        sess.click(text="Idea: dark mode toggle")
        sess.wait_for(text="Promote → task")
        snap = sess.snapshot()
        self.assertIn("Would be nice for night driving", snap["text"])
        self.assertIn("Promote → task", snap["text"])
        self.assertIn("Dismiss", snap["text"])
        sess.screenshot("desktop-idea-modal")
        sess.click('[data-action="close-modal"]')

        # graph view
        sess.click('a[data-view="graph"]')
        sess.wait_for(selector="#graph-content svg")
        self.assertGreater(len(sess.snapshot()["text"]), 20)
        sess.screenshot("desktop-graph")

        # search view
        sess.click('a[data-view="search"]')
        sess.wait_for(selector="#search-input")
        sess.fill("#search-input", "mobile")
        sess.click('[data-action="search-run"]')
        sess.wait_for(text="Verified UI task")

        # status view
        sess.click('a[data-view="status"]')
        sess.wait_for(text="Ready queue")
        snap = sess.snapshot()
        self.assertIn("cards by status", snap["text"].lower())
        self.assertIn("recent activity", snap["text"].lower())
        self.assertIn("llm proxy", snap["text"].lower())
        sess.screenshot("desktop-status")

        # admin view
        sess.click('a[data-view="admin"]')
        sess.wait_for(text="Actors")
        admin_text = sess.snapshot()["text"]
        self.assertIn("UI Demo Project", admin_text)
        self.assertIn("operator", admin_text)
        sess.screenshot("desktop-admin")
        self.assertEqual(sess.snapshot()["page_errors"], [])

    def test_mobile_responsive(self):
        sess = self._new_session()
        self._login(sess, "mobile")
        sess.wait_for(text="Verified UI task")
        snap = sess.snapshot()
        # no page-level horizontal overflow on mobile (board columns scroll inside their container)
        self.assertLessEqual(snap["scroll_width"], snap["client_width"] + 2, "mobile page overflows horizontally")
        self.assertEqual(snap["page_errors"], [])
        sess.screenshot("mobile-board")

        # mobile card drawer is full-screen and usable
        sess.click(text="Verified UI task")
        sess.wait_for(selector="#card-drawer")
        sess.wait_for(text="ACCEPTANCE CRITERIA")
        snap = sess.snapshot()
        self.assertLessEqual(snap["scroll_width"], snap["client_width"] + 2, "mobile card drawer overflows horizontally")
        sess.screenshot("mobile-card")

        # tabs scrollable, transcript viewer readable on mobile
        sess.click('[data-tab="attempts"]')
        sess.wait_for(text="View transcript")
        sess.click(text="View transcript")
        sess.wait_for(selector=".transcript-entry")
        self.assertIn("Implemented and tested.", sess.snapshot()["text"])
        sess.screenshot("mobile-transcript")
        sess.click('[data-action="close-modal"]')
        sess.click('[data-action="close-card"]')

        # status view mobile
        sess.click('a[data-view="status"]')
        sess.wait_for(text="Ready queue")
        snap = sess.snapshot()
        self.assertLessEqual(snap["scroll_width"], snap["client_width"] + 2, "mobile status overflows horizontally")
        sess.screenshot("mobile-status")
        self.assertEqual(sess.snapshot()["page_errors"], [])


if __name__ == "__main__":
    unittest.main()
