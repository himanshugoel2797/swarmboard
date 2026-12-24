from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest

from swarmboard import db, server, service, worker as worker_mod
from swarmboard.client import SwarmboardClient


class RunnerLoopTest(unittest.TestCase):
    auth_mode = "token"

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "test.db")
        self.storage = os.path.join(self.tmp.name, "storage")
        self.claims = os.path.join(self.tmp.name, "claims.json")
        self.workspaces = os.path.join(self.tmp.name, "workspaces")
        db.init_db(self.db_path)
        self.conn = db.connect(self.db_path)
        self.admin = service.create_actor(self.conn, "operator", "human", "Operator")
        self.worker_actor = service.create_actor(self.conn, "worker-1", "agent", "Worker 1")
        self.reviewer_actor = service.create_actor(self.conn, "worker-2", "agent", "Worker 2")
        self.srv = server.create_server("127.0.0.1", 0, self.db_path, self.storage, quiet=True, auth_mode="token")
        self.port = self.srv.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()
        self.admin_client = SwarmboardClient(url=self.url, token=self.admin["token"], claims_file=self.claims)
        self.worker_client = SwarmboardClient(url=self.url, token=self.worker_actor["token"], claims_file=self.claims)
        self.board = self.admin_client.request("POST", "/api/boards", json_body={"name": "Runner Board"})

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.conn.close()
        self.tmp.cleanup()

    def make_card(self, title="Runner task", **fields):
        payload = {"title": title, "status": "Ready"}
        payload.update(fields)
        return self.admin_client.create_card(self.board["id"], **payload)

    def adapter(self, name: str, body: str) -> str:
        path = os.path.join(self.tmp.name, f"{name}.py")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(body)
        return f'"{sys.executable}" "{path}"'

    def run_worker(self, exec_cmd: str, **kwargs):
        return worker_mod.run_worker_once(
            self.worker_client, exec_cmd=exec_cmd, workspace_root=self.workspaces, timeout=30, **kwargs
        )

    # -- tests ------------------------------------------------------------
    def test_success_captures_session_artifacts_transcript_and_budget_fields(self):
        card = self.make_card("Success card")
        cmd = self.adapter(
            "success",
            """
import json, os
ctx = json.load(open(os.environ['SWARMBOARD_CONTEXT'], encoding='utf-8'))
os.makedirs('artifacts', exist_ok=True)
open('artifacts/out.txt', 'w').write('workspace=' + ctx['workspace'] + '\\n')
print('adapter stdout line')
json.dump({'summary': 'did the thing', 'session_id': 'sess-abc', 'prompt_tokens': 10, 'completion_tokens': 5, 'steps': 2}, open('result.json', 'w'))
""",
        )
        result = self.run_worker(cmd, budget_seconds=20, max_steps=5, max_tokens=100)
        assert result is not None
        self.assertEqual(result["card"]["status"], "Review")
        self.assertEqual(result["attempt"]["status"], "succeeded")
        self.assertEqual(result["session_id"], "sess-abc")
        self.assertEqual(result["reason"], None)
        attempt = result["attempt"]
        self.assertEqual(attempt["session_id"], "sess-abc")
        self.assertEqual(attempt["steps"], 2)
        self.assertEqual(attempt["budget_seconds"], 20)
        self.assertEqual(attempt["max_steps"], 5)
        self.assertEqual(len(result["artifacts"]), 2)  # out.txt + result.json
        detail = self.worker_client.card(card["id"])
        self.assertEqual(len(detail["attempts"]), 1)
        self.assertEqual(len(detail["attempts"][0]["transcript_artifacts"]), 1)
        self.assertEqual(detail["attempts"][0]["transcript_artifacts"][0]["kind"], "transcript")
        event_types = [e["type"] for e in detail["events"]]
        self.assertIn("budget", event_types)
        self.assertNotIn("budget_exceeded", event_types)
        workspace = result["workspace"]
        self.assertEqual(os.path.commonpath([os.path.abspath(self.workspaces), workspace]), os.path.abspath(self.workspaces))
        self.assertIn(f"card-{card['id']}-attempt-{attempt['id']}", workspace)

    def test_failure_returns_card_to_ready_with_logs(self):
        card = self.make_card("Failing card")
        cmd = self.adapter(
            "fail",
            """
import sys
print('boom on stderr', file=sys.stderr)
sys.exit(3)
""",
        )
        result = self.run_worker(cmd)
        assert result is not None
        self.assertEqual(result["card"]["status"], "Ready")
        self.assertEqual(result["attempt"]["status"], "failed")
        self.assertEqual(result["exit_code"], 3)
        detail = self.worker_client.card(card["id"])
        transcript = [a for a in detail["artifacts"] if a["kind"] == "transcript"]
        self.assertEqual(len(transcript), 1)

    def test_timeout_and_budget_exceeded_kills_adapter(self):
        card = self.make_card("Slow card")
        cmd = self.adapter(
            "slow",
            """
import time
print('starting slow adapter', flush=True)
time.sleep(5)
""",
        )
        started = time.monotonic()
        result = self.run_worker(cmd, budget_seconds=0.4)
        elapsed = time.monotonic() - started
        assert result is not None
        self.assertLess(elapsed, 4.5)
        self.assertEqual(result["card"]["status"], "Ready")
        self.assertEqual(result["attempt"]["status"], "failed")
        self.assertEqual(result["reason"], "budget_exceeded")
        self.assertTrue(result["attempt"]["summary"].startswith("[budget_exceeded]"))
        detail = self.worker_client.card(card["id"])
        event_types = [e["type"] for e in detail["events"]]
        self.assertIn("budget_exceeded", event_types)

    def test_max_steps_and_max_tokens_budgets_fail_attempt(self):
        card = self.make_card("Steps card")
        cmd = self.adapter(
            "steps",
            """
import json
json.dump({'summary': 'many steps', 'steps': 9, 'prompt_tokens': 80, 'completion_tokens': 40}, open('result.json', 'w'))
""",
        )
        result = self.run_worker(cmd, max_steps=3)
        assert result is not None
        self.assertEqual(result["attempt"]["status"], "failed")
        self.assertEqual(result["reason"], "steps_exceeded")
        self.assertEqual(result["card"]["status"], "Ready")
        # Card returns to Ready; run again with token budget exceeded.
        result2 = self.run_worker(cmd, max_steps=20, max_tokens=100)
        assert result2 is not None
        self.assertEqual(result2["attempt"]["status"], "failed")
        self.assertEqual(result2["reason"], "token_budget_exceeded")
        self.assertEqual(result2["card"]["status"], "Ready")

    def test_resume_session_id_propagates_to_next_attempt(self):
        card = self.make_card("Resume card")
        first = self.adapter(
            "first",
            """
import json, sys
json.dump({'summary': 'first try failed', 'session_id': 'sess-resume-42', 'steps': 1}, open('result.json', 'w'))
sys.exit(2)
""",
        )
        r1 = self.run_worker(first)
        assert r1 is not None
        self.assertEqual(r1["attempt"]["status"], "failed")
        self.assertEqual(r1["attempt"]["session_id"], "sess-resume-42")
        self.assertEqual(r1["card"]["status"], "Ready")
        second = self.adapter(
            "second",
            """
import json, os
ctx = json.load(open(os.environ['SWARMBOARD_CONTEXT'], encoding='utf-8'))
os.makedirs('artifacts', exist_ok=True)
open('artifacts/resume.txt', 'w').write('resume=' + str(ctx.get('resume_session_id')) + ' env=' + str(os.environ.get('SWARMBOARD_RESUME_SESSION_ID')) + '\\n')
json.dump({'summary': 'resumed ok', 'steps': 1}, open('result.json', 'w'))
""",
        )
        r2 = self.run_worker(second)
        assert r2 is not None
        self.assertEqual(r2["card"]["status"], "Review")
        self.assertEqual(r2["attempt"]["status"], "succeeded")
        self.assertEqual(r2["attempt"]["session_id"], "sess-resume-42")
        detail = self.worker_client.card(card["id"])
        transcript = [a for a in detail["artifacts"] if a["kind"] == "transcript"]
        self.assertTrue(transcript)
        # The adapter artifact records that resume_session_id was passed in context + env.
        from swarmboard import service as svc

        conn = db.connect(self.db_path)
        try:
            rows = conn.execute("SELECT * FROM artifacts WHERE card_id=? AND filename='resume.txt'", (card["id"],)).fetchall()
            self.assertEqual(len(rows), 1)
            path = os.path.join(self.storage, rows[0]["storage_path"])
            with open(path, "r", encoding="utf-8") as fh:
                text = fh.read()
            self.assertIn("resume=sess-resume-42", text)
            self.assertIn("env=sess-resume-42", text)
        finally:
            conn.close()

    def test_secret_redaction_in_transcript_and_artifacts(self):
        card = self.make_card("Secret card")
        token = self.worker_actor["token"]
        cmd = self.adapter(
            "leak",
            """
import json, os
os.makedirs('artifacts', exist_ok=True)
tok = os.environ.get('SWARMBOARD_TOKEN', '')
print('my token is ' + tok)
open('artifacts/leak.txt', 'w').write('token=' + tok + '\\n')
json.dump({'summary': 'leaked ' + tok, 'steps': 1}, open('result.json', 'w'))
""",
        )
        result = self.run_worker(cmd)
        assert result is not None
        self.assertEqual(result["card"]["status"], "Review")
        detail = self.worker_client.card(card["id"])
        transcript_arts = [a for a in detail["artifacts"] if a["kind"] == "transcript"]
        self.assertEqual(len(transcript_arts), 1)
        conn = db.connect(self.db_path)
        try:
            row = conn.execute("SELECT storage_path FROM artifacts WHERE id=?", (transcript_arts[0]["id"],)).fetchone()
            with open(os.path.join(self.storage, row["storage_path"]), "r", encoding="utf-8") as fh:
                transcript_text = fh.read()
            self.assertNotIn(token, transcript_text)
            self.assertIn("[REDACTED]", transcript_text)
            leak_rows = conn.execute("SELECT storage_path FROM artifacts WHERE card_id=? AND filename='leak.txt'", (card["id"],)).fetchall()
            self.assertEqual(len(leak_rows), 1)
            with open(os.path.join(self.storage, leak_rows[0]["storage_path"]), "r", encoding="utf-8") as fh:
                leak_text = fh.read()
            self.assertNotIn(token, leak_text)
            self.assertIn("[REDACTED]", leak_text)
            # summary/result_summary are redacted too
            card_row = conn.execute("SELECT result_summary FROM cards WHERE id=?", (card["id"],)).fetchone()
            self.assertNotIn(token, card_row["result_summary"] or "")
        finally:
            conn.close()

    def test_cancel_event_preempts_adapter(self):
        card = self.make_card("Cancel card")
        cmd = self.adapter(
            "sleepy",
            """
import time
print('sleeping', flush=True)
time.sleep(5)
""",
        )
        cancel = threading.Event()
        timer = threading.Timer(0.4, cancel.set)
        timer.start()
        started = time.monotonic()
        try:
            result = self.run_worker(cmd, cancel_event=cancel)
        finally:
            timer.cancel()
        elapsed = time.monotonic() - started
        assert result is not None
        self.assertLess(elapsed, 4.5)
        self.assertEqual(result["reason"], "preempted")
        self.assertEqual(result["attempt"]["status"], "preempted")
        self.assertEqual(result["card"]["status"], "Ready")


if __name__ == "__main__":
    unittest.main()
