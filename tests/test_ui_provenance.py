"""Playwright UI tests for v12 slice: Ready-to-integrate queue view (Integrate nav) and
card Provenance timeline, including protected-path styling, desktop + mobile."""

from __future__ import annotations

import io
import json
import os
import subprocess
import tarfile
import tempfile
import threading
import unittest

from swarmboard import browser, db, server as server_mod, service


def _workspace_tar(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _git(repo: str, *args: str) -> None:
    env = dict(os.environ)
    env.update({
        "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.com",
        "GIT_TERMINAL_PROMPT": "0",
    })
    r = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, env=env)
    if r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {r.stderr or r.stdout}")


def _init_repo(repo: str) -> None:
    os.makedirs(repo, exist_ok=True)
    _git(repo, "init")
    _git(repo, "symbolic-ref", "HEAD", "refs/heads/main")
    with open(os.path.join(repo, "app.py"), "wb") as fh:
        fh.write(b"print('base')\n")
    os.makedirs(os.path.join(repo, "tests"), exist_ok=True)
    with open(os.path.join(repo, "tests", "test_app.py"), "wb") as fh:
        fh.write(b"def test_base():\n    assert True\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial commit")


def _provenance_data(db_path: str, storage: str, repo: str) -> dict:
    _init_repo(repo)
    conn = db.connect(db_path)
    try:
        op = service.create_actor(conn, "operator", "human", "Operator")
        b1 = service.create_actor(conn, "builder-1", "agent")
        r1 = service.create_actor(conn, "reviewer-1", "agent")
        planner = service.create_actor(conn, "planner-1", "agent", "Planner 1", role="planner")
        opr = service._get_actor_row(conn, op["id"])
        b1r = service._get_actor_row(conn, b1["id"])
        r1r = service._get_actor_row(conn, r1["id"])
        plr = service._get_actor_row(conn, planner["id"])
        # project seeded from an idea (origin provenance) + plan card
        idea = service.create_idea(conn, b1r, "Provenance idea: greeting service", "seed idea", scope="project")
        promoted = service.promote_idea(
            conn, opr, idea["id"], target="project",
            project_fields={"name": "Provenance Demo", "description": "UI provenance test project", "repo_path": repo, "merge_target": "main", "protected_paths": ["tests/"]},
            request_plan=True,
        )
        proj = promoted["project"]
        board = promoted["board"]
        plan_card = promoted["plan_card"]

        base_files = {
            "app.py": b"print('base')\n",
            "tests/test_app.py": b"def test_base():\n    assert True\n",
        }

        def verified_card(title: str, files: dict[str, bytes], evidence: str, summary: str, link_plan: bool = False):
            task = service.create_card(conn, opr, board["id"], title, acceptance_criteria="feature works", verification_instructions="run tests and inspect diff", status="Pending")
            if link_plan:
                service._edge_add(conn, "card", int(task["id"]), "card", int(plan_card["id"]), "planned_by", opr["id"])
            cl = service.claim_card(conn, b1r, task["id"], session_id=f"sess-{task['id']}")
            att = cl["attempt"]["id"]
            tr = "\n".join(json.dumps(e) for e in [
                {"type": "meta", "schema_version": 1, "producer": "ui-test", "harness": "builtin", "model": "default", "session_id": f"sess-{task['id']}", "card_id": task["id"], "attempt_id": att, "created_at": 1735000000.0},
                {"type": "message", "role": "user", "content": f"Implement {title}"},
                {"type": "message", "role": "assistant", "content": summary},
                {"type": "result", "result": {"summary": summary, "prompt_tokens": 150, "completion_tokens": 40}},
            ]) + "\n"
            service.upload_transcript(conn, b1r, att, tr.encode(), storage)
            service.upload_artifact(conn, b1r, att, "workspace-files.tar.gz", "application/gzip", _workspace_tar({**base_files, **files}), storage, kind="workspace")
            service.upload_artifact(conn, b1r, att, "workspace.diff", "text/x-diff", b"diff --git a/app.py b/app.py\n", storage, kind="diff")
            service.finish_attempt(conn, b1r, att, "succeeded", summary=summary)
            rv = service.claim_review(conn, r1r, task["id"], session_id=f"rev-{task['id']}")
            res = service.finish_attempt(conn, r1r, rv["attempt"]["id"], "verified", evidence=evidence, summary="verified")
            return task, res.get("integration")

        # 1) pending integration
        t_pending, ig_pending = verified_card("Pending integration task", {"app.py": b"print('pending feature')\n"}, "tests pass; diff inspected", "added pending feature", link_plan=True)
        assert ig_pending is not None and ig_pending["status"] == "pending"
        # 2) integrated
        t_integrated, ig_integrated = verified_card("Integrated provenance task", {"app.py": b"print('integrated feature')\n"}, "trusted tests pass; workspace diff inspected", "added integrated feature", link_plan=True)
        assert ig_integrated is not None and ig_integrated["status"] == "pending"
        r = service.integrate_card(conn, opr, t_integrated["id"], storage)
        assert r["integration"]["status"] == "integrated", r
        # 3) protected-path violation
        t_protected, ig_protected = verified_card("Protected path task", {"app.py": b"print('protected change')\n", "tests/test_app.py": b"def test_base():\n    assert False\n"}, "tests pass; diff inspected", "modified protected test", link_plan=True)
        r = service.integrate_card(conn, opr, t_protected["id"], storage)
        assert r["integration"]["status"] == "protected_path_violation", r
        # 4) rejected
        t_rejected, ig_rejected = verified_card("Rejectable integration task", {"app.py": b"print('rejected feature')\n"}, "tests pass; diff inspected", "added rejected feature", link_plan=True)
        service.reject_integration(conn, opr, t_rejected["id"], "not needed for this release")
        # 5) extra pending card used by the desktop UI test to exercise inline reject
        t_pending_ui, ig_pending_ui = verified_card("Pending UI reject task", {"app.py": b"print('ui reject feature')\n"}, "tests pass; diff inspected", "added ui reject feature", link_plan=True)
        assert ig_pending_ui is not None and ig_pending_ui["status"] == "pending"
        return {
            "token": op["token"], "project_id": proj["id"], "board_id": board["id"], "plan_card_id": plan_card["id"],
            "idea_id": idea["id"], "pending_id": t_pending["id"], "integrated_id": t_integrated["id"],
            "protected_id": t_protected["id"], "rejected_id": t_rejected["id"], "pending_ui_id": t_pending_ui["id"],
        }
    finally:
        conn.close()


@unittest.skipUnless(browser.browser_available(), "Playwright not installed")
class ProvenanceUiPlaywrightTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db_path = os.path.join(cls.tmp.name, "ui.db")
        cls.storage = os.path.join(cls.tmp.name, "storage")
        cls.repo = os.path.join(cls.tmp.name, "repo")
        db.init_db(cls.db_path)
        cls.data = _provenance_data(cls.db_path, cls.storage, cls.repo)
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

    def test_desktop_integrate_queue_and_provenance_timeline(self):
        sess = self._new_session()
        self._login(sess, "desktop")
        sess.wait_for(selector='a[data-view="integrate"]')
        sess.click('a[data-view="integrate"]')
        sess.wait_for(text="Ready to integrate")
        snap = sess.snapshot()
        text = snap["text"]
        low = text.lower()
        self.assertIn("pending approval", low)
        self.assertIn("problems", low)
        self.assertIn("integrated", low)
        self.assertIn("rejected", low)
        # default filter is pending: pending task visible, integrated not visible yet
        sess.wait_for(text="Pending integration task")
        self.assertNotIn("Integrated provenance task", sess.snapshot()["text"])
        self.assertEqual(snap["page_errors"], [])
        self.assertLessEqual(snap["scroll_width"], snap["client_width"] + 2, "desktop integrate view overflows horizontally")
        sess.screenshot("desktop-integrate-pending")

        # Problems filter: protected-path violation with protected-path styling + callout
        sess.click('[data-action="integration-filter"][data-filter="problems"]')
        sess.wait_for(text="Protected path task")
        snap = sess.snapshot()
        text = snap["text"]
        self.assertIn("protected-path violation", text)
        self.assertIn("Protected paths modified", text)
        self.assertIn("tests/test_app.py", text)
        self.assertIn("Protected path task", text)
        self.assertEqual(len(sess._page.locator(".integration-card.problem").all()), 1)
        self.assertGreaterEqual(len(sess._page.locator(".file-chip.protected").all()), 1)
        sess.screenshot("desktop-integrate-problems")

        # All filter: integrated + rejected history visible with branch/commit info
        sess.click('[data-action="integration-filter"][data-filter="all"]')
        sess.wait_for(text="Integrated provenance task")
        snap = sess.snapshot()
        text = snap["text"]
        self.assertIn("integrated", text)
        self.assertIn("swarm/card-", text)
        self.assertIn("commit", text)
        self.assertIn("rejected", text)
        self.assertIn("not needed for this release", text)
        self.assertEqual(sess._page.locator('.integration-card[data-status="integrated"]').count(), 1)
        self.assertEqual(sess._page.locator('.integration-card[data-status="rejected"]').count(), 1)
        self.assertLessEqual(snap["scroll_width"], snap["client_width"] + 2, "desktop integrate all filter overflows horizontally")
        sess.screenshot("desktop-integrate-all")

        # Reject a pending integration inline (uses data-id from the list, not state.cardId)
        sess.click('[data-action="integration-filter"][data-filter="pending"]')
        sess.wait_for(text="Pending UI reject task")
        sess.wait_for(text="Pending integration task")
        sess.click('article.integration-card:has-text("Pending UI reject task") [data-action="reject-integration"]')
        sess.wait_for(selector='[name="reason"]')
        sess.fill('[name="reason"]', "rejected from integrate queue UI")
        sess.click("#modal-submit")
        sess.wait_for(text="Integration rejected")
        sess._page.wait_for_selector('article.integration-card:has-text("Pending UI reject task")', state="detached")
        self.assertIn("Pending integration task", sess.snapshot()["text"])
        # switch to rejected: both rejected entries now present
        sess.click('[data-action="integration-filter"][data-filter="rejected"]')
        sess.wait_for(text="Pending UI reject task")
        self.assertIn("rejected from integrate queue UI", sess.snapshot()["text"])
        self.assertIn("Rejectable integration task", sess.snapshot()["text"])
        sess.screenshot("desktop-integrate-rejected")

        # Provenance timeline for the integrated card
        sess.click('[data-action="integration-filter"][data-filter="all"]')
        sess.wait_for(text="Integrated provenance task")
        sess.click('article.integration-card:has-text("Integrated provenance task") a[data-action="open-card"]')
        sess.wait_for(selector="#card-drawer")
        sess.wait_for(selector='[data-tab="provenance"]')
        sess.click('[data-tab="provenance"]')
        sess.wait_for(selector='[data-stage="origin"]')
        snap = sess.snapshot()
        text = snap["text"]
        for stage in ("origin", "planning", "work", "review", "integration", "cost"):
            self.assertEqual(sess._page.locator(f'[data-stage="{stage}"]').count(), 1, f"missing provenance stage {stage}")
        self.assertIn("Provenance idea: greeting service", text)
        self.assertIn("Planning", text)
        self.assertIn("plan project: provenance demo", text.lower())
        self.assertIn("planned by a planner agent", text.lower())
        self.assertIn("Work", text)
        self.assertIn("Attempt #", text)
        self.assertIn("builder-1", text)
        self.assertIn("Review", text)
        self.assertIn("verified", text)
        self.assertIn("trusted tests pass; workspace diff inspected", text)
        self.assertIn("Integration", text)
        self.assertIn("integrated", text)
        self.assertIn("app.py", text)
        self.assertIn("Cost", text)
        self.assertIn("tokens", text)
        self.assertIn("View transcript", text)
        self.assertLessEqual(snap["scroll_width"], snap["client_width"] + 2, "desktop provenance timeline overflows horizontally")
        sess.screenshot("desktop-provenance-timeline")

        # transcript viewer works from the provenance stage
        sess.click('[data-stage="work"] [data-action="view-transcript"]')
        sess.wait_for(selector=".transcript-entry")
        self.assertIn("added integrated feature", sess.snapshot()["text"])
        sess.click('[data-action="close-modal"]')
        sess.click('[data-action="close-card"]')

        # Provenance timeline for the protected-path violation card
        sess.wait_for(text="Ready to integrate")
        sess.click('article.integration-card:has-text("Protected path task") a[data-action="open-card"]')
        sess.wait_for(selector="#card-drawer")
        sess.click('[data-tab="provenance"]')
        sess.wait_for(selector='[data-stage="integration"]')
        snap = sess.snapshot()
        text = snap["text"]
        self.assertIn("protected-path violation", text)
        self.assertIn("Protected paths modified", text)
        self.assertIn("tests/test_app.py", text)
        self.assertGreaterEqual(len(sess._page.locator('[data-stage="integration"] .file-chip.protected').all()), 1)
        self.assertLessEqual(snap["scroll_width"], snap["client_width"] + 2, "desktop protected provenance overflows horizontally")
        sess.screenshot("desktop-provenance-protected")
        self.assertEqual(sess.snapshot()["page_errors"], [])

    def test_mobile_integrate_queue_and_provenance_timeline(self):
        sess = self._new_session()
        self._login(sess, "mobile")
        sess.click('a[data-view="integrate"]')
        sess.wait_for(text="Ready to integrate")
        sess.wait_for(text="Pending integration task")
        snap = sess.snapshot()
        self.assertEqual(snap["page_errors"], [])
        self.assertLessEqual(snap["scroll_width"], snap["client_width"] + 2, "mobile integrate view overflows horizontally")
        sess.screenshot("mobile-integrate-pending")

        sess.click('[data-action="integration-filter"][data-filter="problems"]')
        sess.wait_for(text="Protected path task")
        snap = sess.snapshot()
        self.assertIn("Protected paths modified", snap["text"])
        self.assertIn("tests/test_app.py", snap["text"])
        self.assertLessEqual(snap["scroll_width"], snap["client_width"] + 2, "mobile integrate problems overflows horizontally")
        sess.screenshot("mobile-integrate-problems")

        sess.click('[data-action="integration-filter"][data-filter="all"]')
        sess.wait_for(text="Integrated provenance task")
        sess.click('article.integration-card:has-text("Integrated provenance task") a[data-action="open-card"]')
        sess.wait_for(selector="#card-drawer")
        sess.click('[data-tab="provenance"]')
        sess.wait_for(selector='[data-stage="origin"]')
        snap = sess.snapshot()
        self.assertLessEqual(snap["scroll_width"], snap["client_width"] + 2, "mobile provenance timeline overflows horizontally")
        self.assertIn("Provenance idea: greeting service", snap["text"])
        self.assertIn("builder-1", snap["text"])
        self.assertIn("Cost", snap["text"])
        self.assertEqual(snap["page_errors"], [])
        sess.screenshot("mobile-provenance-timeline")


if __name__ == "__main__":
    unittest.main()
