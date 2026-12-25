"""Playwright tests for provenance/Integrate polish (idea-split derived tasks + planner auto-intake
cards) and the attention Acknowledge button / dimmed acked items, desktop + mobile."""

from __future__ import annotations

import io
import json
import os
import re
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


def _lineage_ack_data(db_path: str, storage: str, repo: str) -> dict:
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
        # project seeded from a global idea (project origin), created by operator
        project_idea = service.create_idea(conn, b1r, "Project seed idea: lineage app", "seed", scope="project")
        promoted = service.promote_idea(
            conn, opr, project_idea["id"], target="project",
            project_fields={"name": "Lineage Demo", "description": "lineage/ack UI test", "repo_path": repo, "merge_target": "main", "protected_paths": ["tests/"]},
            request_plan=False,
        )
        proj = promoted["project"]
        board = promoted["board"]
        # project-scoped idea -> planner auto-intake creates a plan card (derived_from idea)
        split_idea = service.create_idea(conn, b1r, "Split me into tasks", "needs decomposition", scope="task", project_id=proj["id"], board_id=board["id"])
        plan_res = service.create_idea_plan_request(conn, plr, split_idea["id"])
        plan_card = plan_res["plan_card"]
        # planner splits the idea into derived tasks linked to idea + source plan card
        split = service.split_idea(
            conn, plr, split_idea["id"],
            tasks=[
                {"title": "Split derived task A", "acceptance_criteria": "A works", "verification_instructions": "run tests A"},
                {"title": "Split derived task B", "acceptance_criteria": "B works", "verification_instructions": "run tests B"},
            ],
            source_card_id=plan_card["id"],
            rationale="planner intake split: two concrete tasks",
        )
        task_a = split["tasks"][0]
        base_files = {
            "app.py": b"print('base')\n",
            "tests/test_app.py": b"def test_base():\n    assert True\n",
        }
        # verify task A -> pending integration (with lineage)
        cl = service.claim_card(conn, b1r, task_a["id"], session_id=f"sess-{task_a['id']}")
        att = cl["attempt"]["id"]
        tr = "\n".join(json.dumps(e) for e in [
            {"type": "meta", "schema_version": 1, "producer": "ui-test", "harness": "builtin", "model": "default", "session_id": f"sess-{task_a['id']}", "card_id": task_a["id"], "attempt_id": att, "created_at": 1735000000.0},
            {"type": "message", "role": "user", "content": "Implement Split derived task A"},
            {"type": "message", "role": "assistant", "content": "implemented split derived task A"},
            {"type": "result", "result": {"summary": "implemented split derived task A", "prompt_tokens": 100, "completion_tokens": 30}},
        ]) + "\n"
        service.upload_transcript(conn, b1r, att, tr.encode(), storage)
        service.upload_artifact(conn, b1r, att, "workspace-files.tar.gz", "application/gzip", _workspace_tar({**base_files, "app.py": b"print('split feature')\n"}), storage, kind="workspace")
        service.finish_attempt(conn, b1r, att, "succeeded", summary="implemented split derived task A")
        rv = service.claim_review(conn, r1r, task_a["id"], session_id=f"rev-{task_a['id']}")
        res = service.finish_attempt(conn, r1r, rv["attempt"]["id"], "verified", evidence="tests pass; diff inspected", summary="verified")
        assert res.get("integration") and res["integration"]["status"] == "pending", res
        # blocked cards for attention ack tests (desktop + mobile use separate items)
        blocked_ids = {}
        for key, title in (("desktop", "Blocked ack desktop task"), ("mobile", "Blocked ack mobile task")):
            t = service.create_card(conn, opr, board["id"], title, acceptance_criteria="ac", verification_instructions="vi", status="Pending")
            service.block_card(conn, opr, t["id"], "needs human decision")
            blocked_ids[key] = int(t["id"])
        att_data = service.get_attention(conn)
        keys = {}
        for it in att_data["items"]:
            if it.get("type") == "blocked_card" and it.get("card_id") in blocked_ids.values():
                for k, cid in blocked_ids.items():
                    if cid == it["card_id"]:
                        keys[k] = it["key"]
        assert keys.get("desktop") and keys.get("mobile"), keys
        return {
            "token": op["token"], "project_id": proj["id"], "board_id": board["id"],
            "idea_title": split_idea["title"], "plan_card_id": int(plan_card["id"]), "plan_card_title": plan_card["title"],
            "task_a_id": int(task_a["id"]), "task_b_id": int(split["tasks"][1]["id"]),
            "blocked_desktop_id": blocked_ids["desktop"], "blocked_mobile_id": blocked_ids["mobile"],
            "ack_key_desktop": keys["desktop"], "ack_key_mobile": keys["mobile"],
        }
    finally:
        conn.close()


@unittest.skipUnless(browser.browser_available(), "Playwright not installed")
class ProvenanceLineageAckPlaywrightTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db_path = os.path.join(cls.tmp.name, "ui.db")
        cls.storage = os.path.join(cls.tmp.name, "storage")
        cls.repo = os.path.join(cls.tmp.name, "repo")
        db.init_db(cls.db_path)
        cls.data = _lineage_ack_data(cls.db_path, cls.storage, cls.repo)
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

    def test_desktop_lineage_auto_intake_and_ack(self):
        sess = self._new_session()
        self._login(sess, "desktop")

        # Integrate queue shows lineage chips for the idea-split derived task
        sess.click('a[data-view="integrate"]')
        sess.wait_for(text="Ready to integrate")
        sess.wait_for(text="Split derived task A")
        lin = sess._page.locator(f'[data-lineage-for="{self.data["task_a_id"]}"]')
        self.assertEqual(lin.count(), 1)
        lin_text = lin.inner_text()
        self.assertIn("idea #", lin_text)
        self.assertIn(self.data["idea_title"], lin_text)
        self.assertIn("idea split", lin_text)
        self.assertIn("plan #", lin_text)
        self.assertIn(self.data["plan_card_title"], lin_text)
        self.assertIn("planner intake split: two concrete tasks", lin_text)
        self.assertEqual(sess._page.locator(f'[data-lineage-for="{self.data["task_a_id"]}"] [data-lineage="split"]').count(), 1)
        snap = sess.snapshot()
        self.assertEqual(snap["page_errors"], [])
        self.assertLessEqual(snap["scroll_width"], snap["client_width"] + 2, "desktop integrate lineage overflows horizontally")
        sess.screenshot("desktop-integrate-lineage")

        # Provenance timeline for the split task: card-level origin idea + split + plan card
        sess.click('article.integration-card:has-text("Split derived task A") a[data-action="open-card"]')
        sess.wait_for(selector="#card-drawer")
        sess.click('[data-tab="provenance"]')
        sess.wait_for(selector='[data-stage="origin"]')
        snap = sess.snapshot()
        text = snap["text"]
        self.assertIn(self.data["idea_title"], text)
        self.assertIn("split from idea", text)
        self.assertIn("idea split", text)
        self.assertIn("planner intake split: two concrete tasks", text)
        self.assertEqual(sess._page.locator('[data-stage="origin"] [data-lineage="split"]').count(), 1)
        self.assertEqual(sess._page.locator('[data-stage="origin"] [data-lineage="idea"]').count(), 1)
        self.assertIn(self.data["plan_card_title"], text)
        self.assertIn("planned by a planner agent", text.lower())
        self.assertEqual(sess._page.locator('[data-stage="planning"] [data-lineage="plan"]').count(), 1)
        self.assertLessEqual(snap["scroll_width"], snap["client_width"] + 2, "desktop split provenance overflows horizontally")
        sess.screenshot("desktop-provenance-split-derived")
        sess.click('[data-action="close-card"]')

        # Auto-intake plan card: open from board, check origin/planning stages
        sess.click('a[data-view="board"]')
        sess.wait_for(text=self.data["plan_card_title"])
        sess.click(text=self.data["plan_card_title"])
        sess.wait_for(selector="#card-drawer")
        sess.wait_for(selector='[data-tab="overview"]')
        # Overview card-origin row shows lineage chips too
        sess.click('[data-tab="overview"]')
        sess.wait_for(text="Card origin")
        ov = sess.snapshot()["text"]
        self.assertIn("Card origin", ov)
        self.assertIn("planner intake", ov)
        sess.click('[data-tab="provenance"]')
        sess.wait_for(selector='[data-stage="origin"]')
        snap = sess.snapshot()
        text = snap["text"]
        self.assertIn("derived from idea (planning request)", text)
        self.assertIn(self.data["idea_title"], text)
        self.assertIn("planner intake", text)
        self.assertIn("Project origin", text)
        self.assertIn("Plan card for project", text)
        self.assertIn("Idea planning request by planner-1", text)
        self.assertIn("Planner auto-intake: planner picked this up from the Ideas inbox (planner-1)", text)
        self.assertEqual(sess._page.locator('[data-stage="origin"] [data-lineage="intake"]').count(), 1)
        self.assertEqual(sess._page.locator('[data-stage="origin"] [data-lineage="idea"]').count(), 1)
        self.assertEqual(sess._page.locator('[data-stage="planning"] [data-lineage="plan-request"]').count(), 1)
        self.assertEqual(sess._page.locator('[data-stage="planning"] [data-lineage="intake-detail"]').count(), 1)
        self.assertLessEqual(snap["scroll_width"], snap["client_width"] + 2, "desktop auto-intake provenance overflows horizontally")
        sess.screenshot("desktop-provenance-auto-intake")
        sess.click('[data-action="close-card"]')

        # Attention Acknowledge: click button, item dims, pill shows acknowledged by operator, count drops
        sess.click('a[data-view="status"]')
        sess.wait_for(text="Needs attention")
        snap = sess.snapshot()
        m = re.search(r"Needs attention \((\d+)\)", snap["text"])
        self.assertIsNotNone(m, snap["text"][:500])
        before = int(m.group(1))
        btn = sess._page.locator(f'[data-action="ack-attention"][data-key="{self.data["ack_key_desktop"]}"]')
        self.assertEqual(btn.count(), 1)
        btn.click()
        sess.wait_for(text="Attention item acknowledged")
        sess._page.wait_for_selector('.art-item.acked:has-text("Blocked ack desktop task")')
        acked = sess._page.locator('.art-item.acked:has-text("Blocked ack desktop task")')
        self.assertEqual(acked.count(), 1)
        self.assertIn("opacity:.55", acked.get_attribute("style") or "")
        self.assertIn("acknowledged by operator", acked.inner_text().lower())
        self.assertEqual(sess._page.locator(f'[data-action="ack-attention"][data-key="{self.data["ack_key_desktop"]}"]').count(), 0)
        snap = sess.snapshot()
        m2 = re.search(r"Needs attention \((\d+)\)", snap["text"])
        self.assertEqual(int(m2.group(1)), before - 1)
        self.assertEqual(snap["page_errors"], [])
        self.assertLessEqual(snap["scroll_width"], snap["client_width"] + 2, "desktop status ack overflows horizontally")
        sess.screenshot("desktop-attention-acked")
        # ack persists across navigation
        sess.click('a[data-view="board"]')
        sess.wait_for(text=self.data["plan_card_title"])
        sess.click('a[data-view="status"]')
        sess.wait_for(text="Needs attention")
        self.assertEqual(sess._page.locator('.art-item.acked:has-text("Blocked ack desktop task")').count(), 1)

    def test_mobile_lineage_and_ack(self):
        sess = self._new_session()
        self._login(sess, "mobile")
        sess.click('a[data-view="integrate"]')
        sess.wait_for(text="Ready to integrate")
        sess.wait_for(text="Split derived task A")
        lin = sess._page.locator(f'[data-lineage-for="{self.data["task_a_id"]}"]')
        self.assertEqual(lin.count(), 1)
        self.assertIn("idea split", lin.inner_text())
        snap = sess.snapshot()
        self.assertEqual(snap["page_errors"], [])
        self.assertLessEqual(snap["scroll_width"], snap["client_width"] + 2, "mobile integrate lineage overflows horizontally")
        sess.screenshot("mobile-integrate-lineage")

        sess.click('a[data-view="status"]')
        sess.wait_for(text="Needs attention")
        btn = sess._page.locator(f'[data-action="ack-attention"][data-key="{self.data["ack_key_mobile"]}"]')
        self.assertEqual(btn.count(), 1)
        btn.click()
        sess.wait_for(text="Attention item acknowledged")
        sess._page.wait_for_selector('.art-item.acked:has-text("Blocked ack mobile task")')
        acked = sess._page.locator('.art-item.acked:has-text("Blocked ack mobile task")')
        self.assertEqual(acked.count(), 1)
        self.assertIn("opacity:.55", acked.get_attribute("style") or "")
        self.assertIn("acknowledged by operator", acked.inner_text().lower())
        snap = sess.snapshot()
        self.assertEqual(snap["page_errors"], [])
        self.assertLessEqual(snap["scroll_width"], snap["client_width"] + 2, "mobile status ack overflows horizontally")
        sess.screenshot("mobile-attention-acked")


if __name__ == "__main__":
    unittest.main()
