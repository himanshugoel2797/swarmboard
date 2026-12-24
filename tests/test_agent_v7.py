from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from swarmboard import agent, db, proxy, service


class FakeLLMHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    calls: list[dict] = []

    def log_message(self, fmt, *args):
        return

    def _json(self, status, obj):
        data = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path.endswith("/models"):
            self._json(200, {"data": [{"id": "default", "context_length": 100000, "max_output_tokens": 4096, "architecture": {"input_modalities": ["text"]}, "supported_parameters": ["tools"]}]})
            return
        self._json(404, {"error": {"message": "not found"}})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n).decode()) if n else {}
        FakeLLMHandler.calls.append(body)
        msgs = body.get("messages") or []
        tool_msgs = [m for m in msgs if isinstance(m, dict) and m.get("role") == "tool"]
        if len(tool_msgs) == 0:
            tc = {"id": "call_write", "type": "function", "function": {"name": "write_file", "arguments": json.dumps({"path": "artifacts/response.md", "content": "hello from agent\n"})}}
            content = "Writing the response artifact."
        elif len(tool_msgs) == 1:
            tc = {"id": "call_finish", "type": "function", "function": {"name": "finish_task", "arguments": json.dumps({"summary": "wrote response.md and finished"})}}
            content = ""
        else:
            tc = None
            content = "done"
        msg = {"role": "assistant", "content": content}
        if tc:
            msg["tool_calls"] = [tc]
        self._json(
            200,
            {
                "id": "chatcmpl-agent-test",
                "object": "chat.completion",
                "model": "default",
                "choices": [{"index": 0, "message": msg, "finish_reason": "tool_calls" if tc else "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            },
        )


class QuietServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        return


class AgentLoopTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "sb.db")
        self.storage = os.path.join(self.tmp.name, "storage")
        os.makedirs(self.storage, exist_ok=True)
        db.init_db(self.db_path)
        self.conn = db.connect(self.db_path)
        self.human = service.create_actor(self.conn, "operator", "human", "Operator")
        self.agent = service.create_actor(self.conn, "builder-1", "agent", "Builder 1")
        self.human_row = self.conn.execute("SELECT * FROM actors WHERE id=?", (self.human["id"],)).fetchone()
        self.agent_row = self.conn.execute("SELECT * FROM actors WHERE id=?", (self.agent["id"],)).fetchone()
        project = service.create_project(self.conn, self.human_row, "Demo", slug="demo")
        self.board = service.create_board(self.conn, self.human_row, project["id"], "Main", slug="main")
        self.card = service.create_card(
            self.conn,
            self.human_row,
            self.board["id"],
            "Write response artifact",
            description="Create artifacts/response.md with hello.",
            acceptance_criteria="response.md exists with hello",
            verification_instructions="check file",
            status="Pending",
        )
        FakeLLMHandler.calls = []
        self.upstream = QuietServer(("127.0.0.1", 0), FakeLLMHandler)
        threading.Thread(target=self.upstream.serve_forever, daemon=True).start()
        up_port = self.upstream.server_address[1]
        cfg = proxy.ProxyConfig(
            upstream_base_url=f"http://127.0.0.1:{up_port}/v1",
            upstream_api_key="upstream-secret",
            swarm_keys={self.agent["token"]},
            human_keys={self.human["token"]},
            human_idle_seconds=0.0,
            discovery_enabled=True,
            discovery_interval_seconds=0.0,
        )
        self.proxy_srv = proxy.create_proxy_server("127.0.0.1", 0, cfg)
        threading.Thread(target=self.proxy_srv.serve_forever, daemon=True).start()
        self.proxy_port = self.proxy_srv.server_address[1]

    def tearDown(self):
        self.proxy_srv.shutdown()
        self.proxy_srv.server_close()
        self.upstream.shutdown()
        self.upstream.server_close()
        self.conn.close()
        self.tmp.cleanup()

    def test_builder_loop_claims_runs_tools_uploads_transcript_and_finishes(self):
        cfg = agent.AgentConfig(
            proxy_url=f"http://127.0.0.1:{self.proxy_port}/v1",
            model="default",
            token=self.agent["token"],
            actor_handle=self.agent["handle"],
            role="builder",
            workspace_root=os.path.join(self.tmp.name, "workspaces"),
            max_steps=5,
            context_length=100000,
            max_output_tokens=4096,
        )
        runtime = agent.AgentRuntime(self.conn, self.agent_row, self.storage, cfg)
        res = runtime.run_once()
        self.assertIsNotNone(res)
        self.assertEqual(res["mode"], "work")
        self.assertEqual(res["status"], "succeeded", res)
        self.assertEqual(res["card_id"], self.card["id"])
        self.assertEqual(res["steps"], 2)
        self.assertEqual(res["tokens"], {"prompt": 20, "completion": 10})
        self.assertEqual(res["uploaded_artifacts"], 1)
        detail = service.get_card_detail(self.conn, self.card["id"])
        self.assertEqual(detail["status"], "Pending Review")
        self.assertEqual(len(detail["attempts"]), 1)
        attempt = detail["attempts"][0]
        self.assertEqual(attempt["status"], "succeeded")
        self.assertEqual(attempt["prompt_tokens"], 20)
        self.assertEqual(attempt["completion_tokens"], 10)
        self.assertEqual(attempt["steps"], 2)
        self.assertEqual(attempt["kind"], "work")
        self.assertTrue(any(a["filename"] == "response.md" for a in detail.get("artifacts") or []))
        ws_file = os.path.join(cfg.workspace_root, f"card-{self.card['id']}-attempt-{attempt['id']}", "artifacts", "response.md")
        self.assertTrue(os.path.isfile(ws_file))
        with open(ws_file, encoding="utf-8") as fh:
            self.assertIn("hello from agent", fh.read())
        # transcript uploaded and valid canonical JSONL with real tool calls/results
        tr = service.get_attempt_transcript(self.conn, attempt["id"], self.storage)
        self.assertIn("entries", tr)
        entries = tr["entries"]
        types = [e.get("type") for e in entries]
        self.assertEqual(types[0], "meta")
        self.assertIn("tool_call", types)
        self.assertIn("tool_result", types)
        self.assertIn("result", types)
        tool_calls = [e for e in entries if e.get("type") == "tool_call"]
        self.assertEqual([e["name"] for e in tool_calls], ["write_file", "finish_task"])
        self.assertTrue(any(e.get("type") == "tool_result" and e.get("ok") for e in entries))
        self.assertEqual(entries[0]["attempt_id"], attempt["id"])
        self.assertEqual(entries[0]["card_id"], self.card["id"])
        # no remaining claimable work for this actor
        self.assertIsNone(runtime.run_once())


if __name__ == "__main__":
    unittest.main()
