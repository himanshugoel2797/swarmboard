from __future__ import annotations

import http.client
import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from swarmboard import proxy as proxy_mod


class FakeUpstreamHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    calls: list[dict] = []
    lock = threading.Lock()
    required_auth = "Bearer upstream-secret"

    def log_message(self, fmt, *args):
        return

    @classmethod
    def reset(cls):
        with cls.lock:
            cls.calls = []

    def _record(self, method: str, body: dict | None = None):
        with FakeUpstreamHandler.lock:
            FakeUpstreamHandler.calls.append(
                {
                    "method": method,
                    "path": self.path,
                    "auth": self.headers.get("Authorization"),
                    "body": body,
                }
            )

    def _send_json(self, status: int, obj: dict):
        data = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):  # noqa: N802
        self._record("GET")
        if self.path.startswith("/bad/"):
            self._send_json(404, {"error": {"message": "not found"}})
            return
        if self.path.endswith("/models"):
            if self.headers.get("Authorization") != self.required_auth:
                self._send_json(401, {"error": {"message": "bad upstream auth"}})
                return
            models = [
                {
                    "id": "default",
                    "object": "model",
                    "owned_by": "fake",
                    "context_length": 100000,
                    "max_output_tokens": 4096,
                    "architecture": {"input_modalities": ["text", "image"]},
                    "supported_parameters": ["tools", "reasoning", "temperature"],
                    "pricing": {"prompt": "0", "completion": "0"},
                },
                {
                    "id": "text-only",
                    "object": "model",
                    "owned_by": "fake",
                    "context_length": 1000,
                    "max_output_tokens": 100,
                    "architecture": {"input_modalities": ["text"]},
                    "supported_parameters": ["temperature"],
                    "pricing": {"prompt": "0.000001", "completion": "0.000002"},
                },
                {
                    "id": "vision-no-tools",
                    "object": "model",
                    "owned_by": "fake",
                    "context_length": 2000,
                    "max_output_tokens": 500,
                    "architecture": {"input_modalities": ["text", "image", "video"]},
                    "supported_parameters": ["temperature"],
                },
            ]
            self._send_json(200, {"object": "list", "data": models})
            return
        if self.path.startswith("/bad/"):
            self._send_json(404, {"error": {"message": "not found"}})
            return
        self._send_json(404, {"error": {"message": "not found"}})

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError:
            body = {}
        self._record("POST", body)
        if not self.path.endswith("/chat/completions"):
            self._send_json(404, {"error": {"message": "not found"}})
            return
        if self.headers.get("Authorization") != self.required_auth:
            self._send_json(401, {"error": {"message": "bad upstream auth"}})
            return
        model = str(body.get("model") or "")
        text = ""
        for m in body.get("messages") or []:
            if isinstance(m, dict):
                c = m.get("content")
                if isinstance(c, str):
                    text += c
                elif isinstance(c, list):
                    text += " ".join(str(p.get("text") or "") for p in c if isinstance(p, dict))
        if model == "upstream-error":
            self._send_json(500, {"error": {"message": "boom"}})
            return
        if model == "context-error":
            self._send_json(400, {"error": {"message": "maximum context length exceeded"}})
            return
        slow = "SLOW" in text
        stream = bool(body.get("stream"))
        if stream:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            chunks = ["chunk0 ", "chunk1 ", "chunk2"]
            for i, part in enumerate(chunks):
                if slow:
                    time.sleep(0.12)
                obj = {
                    "id": "chatcmpl-stream-1",
                    "object": "chat.completion.chunk",
                    "model": model,
                    "choices": [{"index": 0, "delta": {"content": part}, "finish_reason": None}],
                }
                data = ("data: " + json.dumps(obj) + "\n\n").encode("utf-8")
                self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
                self.wfile.flush()
            final = {
                "id": "chatcmpl-stream-1",
                "object": "chat.completion.chunk",
                "model": model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17},
            }
            data = ("data: " + json.dumps(final) + "\n\n").encode("utf-8")
            self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
            done = b"data: [DONE]\n\n"
            self.wfile.write(f"{len(done):x}\r\n".encode() + done + b"\r\n")
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
            return
        if slow:
            time.sleep(0.35)
        else:
            time.sleep(0.01)
        self._send_json(
            200,
            {
                "id": "chatcmpl-test-1",
                "object": "chat.completion",
                "model": model,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok " + text[:40]}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
            },
        )


class QuietHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        return


class ProxyTestBase(unittest.TestCase):
    def setUp(self) -> None:
        FakeUpstreamHandler.reset()
        FakeUpstreamHandler.required_auth = "Bearer upstream-secret"
        self.upstream = QuietHTTPServer(("127.0.0.1", 0), FakeUpstreamHandler)
        self.up_port = self.upstream.server_address[1]
        self.up_thread = threading.Thread(target=self.upstream.serve_forever, daemon=True)
        self.up_thread.start()
        self.proxies: list[proxy_mod.ProxyServer] = []

    def tearDown(self) -> None:
        for srv in self.proxies:
            srv.shutdown()
            srv.server_close()
        self.upstream.shutdown()
        self.upstream.server_close()

    def start_proxy(self, **overrides):
        kwargs = dict(
            upstream_base_url=f"http://127.0.0.1:{self.up_port}/v1",
            upstream_api_key="upstream-secret",
            human_keys={"human-key"},
            swarm_keys={"swarm-key"},
            discovery_enabled=True,
            discovery_interval_seconds=0.0,
        )
        kwargs.update(overrides)
        cfg = proxy_mod.ProxyConfig(**kwargs)
        srv = proxy_mod.create_proxy_server("127.0.0.1", 0, cfg)
        self.proxies.append(srv)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv, f"http://127.0.0.1:{srv.server_address[1]}", srv.server_address[1]

    def request(self, port: int, method: str, path: str, *, key: str | None = None, body: dict | None = None, timeout: float = 10.0, headers: dict | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        hdrs = dict(headers or {})
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        if key:
            hdrs["Authorization"] = "Bearer " + key
        start = time.monotonic()
        conn.request(method, path, body=data, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read()
        elapsed = time.monotonic() - start
        status = resp.status
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        conn.close()
        return status, resp_headers, raw, elapsed

    def json_req(self, port: int, method: str, path: str, **kwargs):
        status, headers, raw, elapsed = self.request(port, method, path, **kwargs)
        try:
            data = json.loads(raw.decode("utf-8")) if raw else None
        except ValueError:
            data = None
        return status, headers, data, raw, elapsed


class ProxyDiscoveryAndValidationTest(ProxyTestBase):
    def test_auto_discovery_all_models_aliases_overrides_and_proxy(self):
        srv, base, port = self.start_proxy(
            model_aliases={"fast": "default"},
            model_overrides={"text-only": {"max_output_tokens": 120}},
        )
        status, _headers, data, _raw, _elapsed = self.json_req(port, "GET", "/v1/models", key="human-key")
        self.assertEqual(status, 200)
        models = {m["id"]: m for m in data["data"]}
        self.assertEqual(set(models), {"default", "text-only", "vision-no-tools", "fast"})
        self.assertEqual(models["default"]["context_length"], 100000)
        self.assertEqual(models["default"]["max_output_tokens"], 4096)
        self.assertTrue(models["default"]["capabilities"]["tools"])
        self.assertTrue(models["default"]["capabilities"]["image"])
        self.assertFalse(models["text-only"]["capabilities"]["tools"])
        self.assertEqual(models["text-only"]["max_output_tokens"], 120)  # override
        self.assertEqual(models["fast"]["upstream_id"], "default")
        # /v1/models/{id}
        status, _h, one, _r, _e = self.json_req(port, "GET", "/v1/models/text-only", key="human-key")
        self.assertEqual(status, 200)
        self.assertEqual(one["id"], "text-only")
        # proxy all models incl alias; upstream receives upstream key + resolved model
        status, _h, resp, _r, _e = self.json_req(
            port, "POST", "/v1/chat/completions", key="human-key", body={"model": "fast", "messages": [{"role": "user", "content": "hi"}]}
        )
        self.assertEqual(status, 200)
        self.assertEqual(resp["model"], "default")
        posts = [c for c in FakeUpstreamHandler.calls if c["method"] == "POST"]
        self.assertEqual(posts[-1]["body"]["model"], "default")
        self.assertEqual(posts[-1]["auth"], "Bearer upstream-secret")
        self.assertNotIn("human-key", json.dumps(posts[-1]))
        # unknown model is proxied through without validation
        status, _h, resp, _r, _e = self.json_req(
            port, "POST", "/v1/chat/completions", key="human-key", body={"model": "unlisted-model", "messages": [{"role": "user", "content": "hi"}]}
        )
        self.assertEqual(status, 200)
        self.assertEqual(resp["model"], "unlisted-model")
        # status endpoint exposes discovery and no upstream secret
        status, _h, st, _r, _e = self.json_req(port, "GET", "/api/proxy/status", key="human-key")
        self.assertEqual(status, 200)
        self.assertEqual(st["models"]["count"], 4)
        self.assertEqual(st["total_concurrency"], 16)
        self.assertEqual(st["swarm_concurrency"], 14)
        self.assertEqual(st["human_reserve"], 2)
        self.assertNotIn("upstream-secret", json.dumps(st))
        self.assertIn("default", st["models"]["ids"])
        # health
        status, _h, health, _r, _e = self.json_req(port, "GET", "/health")
        self.assertEqual(status, 200)
        self.assertEqual(health["status"], "ok")

    def test_auth_classification_require_auth_and_token_classifier(self):
        srv, base, port = self.start_proxy(require_auth=True, human_idle_seconds=0.0)
        # no/invalid key rejected
        for key in (None, "wrong-key"):
            status, _h, data, _r, _e = self.json_req(port, "GET", "/v1/models", key=key)
            self.assertEqual(status, 401)
            self.assertEqual(data["error"]["code"], "unauthorized")
            status, _h, data, _r, _e = self.json_req(
                port, "POST", "/v1/chat/completions", key=key, body={"model": "default", "messages": [{"role": "user", "content": "hi"}]}
            )
            self.assertEqual(status, 401)
        # bare priority header is NOT trusted by default
        status, _h, _r, _e = self.request(
            port,
            "POST",
            "/v1/chat/completions",
            headers={"X-Swarmboard-Priority": "human", "Content-Type": "application/json"},
            body={"model": "default", "messages": [{"role": "user", "content": "hi"}]},
        )
        self.assertEqual(status, 401)
        # human/swarm keys work
        for key in ("human-key", "swarm-key"):
            status, _h, _data, _r, _e = self.json_req(
                port, "POST", "/v1/chat/completions", key=key, body={"model": "default", "messages": [{"role": "user", "content": "hi"}]}
            )
            self.assertEqual(status, 200)
        # token_classifier callable maps board actor tokens -> human/swarm
        mapping = {"actor-human": "human", "actor-swarm": "swarm"}
        srv2, _base2, port2 = self.start_proxy(
            require_auth=True,
            human_keys=set(),
            swarm_keys=set(),
            token_classifier=lambda k: mapping.get(k),
            human_idle_seconds=0.3,
            admission_timeout_seconds=0.05,
        )
        status, _h, _data, _r, _e = self.json_req(
            port2, "POST", "/v1/chat/completions", key="actor-human", body={"model": "default", "messages": [{"role": "user", "content": "hi"}]}
        )
        self.assertEqual(status, 200)
        # human active now -> swarm actor gets 429 swarm_paused
        status, headers, data, _r, _e = self.json_req(
            port2, "POST", "/v1/chat/completions", key="actor-swarm", body={"model": "default", "messages": [{"role": "user", "content": "hi"}]}
        )
        self.assertEqual(status, 429)
        self.assertEqual(data["error"]["code"], "swarm_paused")
        self.assertGreaterEqual(int(headers["retry-after"]), 1)
        status, _h, _data, _r, _e = self.json_req(port2, "POST", "/v1/chat/completions", key="unknown", body={"model": "default", "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(status, 401)

    def test_capability_context_and_max_tokens_validation(self):
        srv, base, port = self.start_proxy()
        before = len([c for c in FakeUpstreamHandler.calls if c["method"] == "POST"])

        def post(model, **fields):
            body = {"model": model, "messages": [{"role": "user", "content": "hi"}]}
            body.update(fields)
            return self.json_req(port, "POST", "/v1/chat/completions", key="human-key", body=body)

        # image on text-only -> unsupported_capability
        status, _h, data, _r, _e = post("text-only", messages=[{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,xx"}}]}])
        self.assertEqual(status, 400)
        self.assertEqual(data["error"]["code"], "unsupported_capability")
        # tools on text-only -> unsupported_capability
        status, _h, data, _r, _e = post("text-only", tools=[{"type": "function", "function": {"name": "x", "parameters": {}}}])
        self.assertEqual(status, 400)
        self.assertEqual(data["error"]["code"], "unsupported_capability")
        # tools on default allowed
        status, _h, data, _r, _e = post("default", tools=[{"type": "function", "function": {"name": "x", "parameters": {}}}])
        self.assertEqual(status, 200)
        # image/video on vision-no-tools allowed; audio not
        status, _h, data, _r, _e = post("vision-no-tools", messages=[{"role": "user", "content": [{"type": "video_url", "video_url": {"url": "x"}}]}])
        self.assertEqual(status, 200)
        status, _h, data, _r, _e = post("vision-no-tools", messages=[{"role": "user", "content": [{"type": "input_audio", "input_audio": {"data": "x"}}]}])
        self.assertEqual(status, 400)
        self.assertEqual(data["error"]["code"], "unsupported_capability")
        # max_tokens over max_output (override 120) -> error; within allowed
        status, _h, data, _r, _e = post("text-only", max_tokens=121)
        self.assertEqual(status, 400)
        self.assertEqual(data["error"]["code"], "max_tokens_too_large")
        status, _h, data, _r, _e = post("text-only", max_tokens=50)
        self.assertEqual(status, 200)
        # approximate context check: context_length 1000 -> huge prompt rejected
        huge = "x" * 5000
        status, _h, data, _r, _e = post("text-only", messages=[{"role": "user", "content": huge}])
        self.assertEqual(status, 400)
        self.assertEqual(data["error"]["code"], "context_too_long")
        # unknown model skips validation and proxies through
        status, _h, data, _r, _e = post("unlisted-model", messages=[{"role": "user", "content": huge}], max_tokens=999999)
        self.assertEqual(status, 200)
        # upstream context error mapped to clear code
        status, _h, data, _r, _e = post("context-error")
        self.assertEqual(status, 400)
        self.assertEqual(data["error"]["code"], "context_too_long")
        # upstream 500 passed through
        status, _h, data, _r, _e = post("upstream-error")
        self.assertEqual(status, 500)
        # invalid JSON / missing model
        status, _h, raw, _e = self.request(port, "POST", "/v1/chat/completions", key="human-key", headers={"Content-Type": "application/json"}, body=None)
        self.assertEqual(status, 400)

    def test_streaming_usage_and_metrics(self):
        srv, base, port = self.start_proxy(human_idle_seconds=0.0)
        status, headers, raw, elapsed = self.request(
            port,
            "POST",
            "/v1/chat/completions",
            key="human-key",
            body={"model": "default", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
        )
        self.assertEqual(status, 200)
        text = raw.decode("utf-8")
        self.assertIn("chunk0", text)
        self.assertIn("chunk2", text)
        self.assertIn("[DONE]", text)
        # non-stream request with pricing table model
        status, _h, data, _r, _e = self.json_req(
            port, "POST", "/v1/chat/completions", key="swarm-key", body={"model": "text-only", "messages": [{"role": "user", "content": "hi"}]}
        )
        self.assertEqual(status, 200)
        status, _h, st, _r, _e = self.json_req(port, "GET", "/api/proxy/status", key="human-key")
        self.assertEqual(status, 200)
        m = st["metrics"]
        self.assertEqual(m["admitted_human"], 1)
        self.assertEqual(m["admitted_swarm"], 1)
        self.assertEqual(m["completed_human"], 1)
        self.assertEqual(m["completed_swarm"], 1)
        self.assertEqual(m["human_ttft_ms"]["count"], 1)
        self.assertEqual(m["swarm_ttft_ms"]["count"], 1)
        self.assertEqual(st["models"]["count"], 3)
        by_model = m["by_model"]
        self.assertEqual(by_model["default"]["requests"], 1)
        self.assertEqual(by_model["default"]["prompt_tokens"], 12)
        self.assertEqual(by_model["default"]["completion_tokens"], 5)
        self.assertEqual(by_model["default"]["total_tokens"], 17)
        self.assertEqual(by_model["text-only"]["requests"], 1)
        self.assertEqual(by_model["text-only"]["prompt_tokens"], 11)
        self.assertEqual(by_model["text-only"]["completion_tokens"], 7)
        self.assertAlmostEqual(by_model["text-only"]["cost_usd"], 11 * 0.000001 + 7 * 0.000002, places=9)
        self.assertIsNotNone(m["last_request"])

    def test_discovery_failure_static_fallback_and_overrides(self):
        # static fallback + overrides when discovery disabled/fails
        cfg = proxy_mod.ProxyConfig(
            upstream_base_url=f"http://127.0.0.1:{self.up_port}/bad",
            upstream_api_key="upstream-secret",
            discovery_enabled=True,
            discovery_interval_seconds=0.0,
            static_models=[{"id": "fallback-model", "context_length": 500, "max_output_tokens": 50}],
            model_overrides={"fallback-model": {"max_output_tokens": 60}},
        )
        reg = proxy_mod.ModelRegistry(cfg)
        st = reg.status()
        self.assertIsNotNone(st["last_error"])
        self.assertEqual(st["ids"], ["fallback-model"])
        info = reg.get("fallback-model")
        self.assertEqual(info.context_length, 500)
        self.assertEqual(info.max_output_tokens, 60)
        # proxy request uses static model validation + upstream path /bad/chat/completions (fake returns 200 for chat)
        srv = proxy_mod.create_proxy_server("127.0.0.1", 0, cfg)
        self.proxies.append(srv)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        port = srv.server_address[1]
        status, _h, data, _r, _e = self.json_req(
            port, "POST", "/v1/chat/completions", key="human-key", body={"model": "fallback-model", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 61}
        )
        self.assertEqual(status, 400)
        self.assertEqual(data["error"]["code"], "max_tokens_too_large")
        status, _h, data, _r, _e = self.json_req(
            port, "POST", "/v1/chat/completions", key="human-key", body={"model": "fallback-model", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 10}
        )
        # fake upstream only accepts POST ending /chat/completions -> /bad/chat/completions matches endswith
        self.assertEqual(status, 200)


class ProxyPreemptionTest(ProxyTestBase):
    def test_concurrency_reserve_pause_after_turn_and_resume(self):
        srv, base, port = self.start_proxy(
            total_concurrency=3,
            swarm_concurrency=2,
            human_idle_seconds=0.35,
            admission_timeout_seconds=0.1,
        )
        results: dict[str, tuple] = {}
        lock = threading.Lock()

        def run(name, key, content, stream=False):
            st, hdrs, raw, elapsed = self.request(
                port,
                "POST",
                "/v1/chat/completions",
                key=key,
                body={"model": "default", "stream": stream, "messages": [{"role": "user", "content": content}]},
                timeout=10,
            )
            with lock:
                results[name] = (st, raw, elapsed)

        # two slow swarm streams occupy the full swarm budget (2)
        t1 = threading.Thread(target=run, args=("s1", "swarm-key", "SLOW", True))
        t2 = threading.Thread(target=run, args=("s2", "swarm-key", "SLOW", True))
        t1.start()
        t2.start()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            st = srv.policy.status()
            if st["active_swarm"] == 2:
                break
            time.sleep(0.01)
        self.assertEqual(srv.policy.status()["active_swarm"], 2)
        # third swarm waits/fails with swarm_busy (no human active)
        st, hdrs, data, _r, _e = self.json_req(
            port, "POST", "/v1/chat/completions", key="swarm-key", body={"model": "default", "messages": [{"role": "user", "content": "hi"}]}
        )
        self.assertEqual(st, 429)
        self.assertEqual(data["error"]["code"], "swarm_busy")
        self.assertIn("retry-after", hdrs)
        # human request is admitted immediately via reserve slot even while 2 swarm active
        st, hdrs, raw, h_elapsed = self.request(
            port, "POST", "/v1/chat/completions", key="human-key", body={"model": "default", "messages": [{"role": "user", "content": "hi"}]}, timeout=10
        )
        self.assertEqual(st, 200)
        self.assertLess(h_elapsed, 0.3)
        # human-active now -> new swarm request rejected with swarm_paused + Retry-After
        st, hdrs, data, _r, _e = self.json_req(
            port, "POST", "/v1/chat/completions", key="swarm-key", body={"model": "default", "messages": [{"role": "user", "content": "hi"}]}
        )
        self.assertEqual(st, 429)
        self.assertEqual(data["error"]["code"], "swarm_paused")
        self.assertGreaterEqual(int(hdrs["retry-after"]), 1)
        # in-flight swarm turns complete untouched (no mid-stream truncation)
        t1.join(timeout=5)
        t2.join(timeout=5)
        self.assertEqual(results["s1"][0], 200)
        self.assertEqual(results["s2"][0], 200)
        self.assertIn("chunk2", results["s1"][1].decode())
        self.assertIn("chunk2", results["s2"][1].decode())
        # still inside human idle window -> swarm paused
        st, _h, data, _r, _e = self.json_req(
            port, "POST", "/v1/chat/completions", key="swarm-key", body={"model": "default", "messages": [{"role": "user", "content": "hi"}]}
        )
        self.assertEqual(st, 429)
        self.assertEqual(data["error"]["code"], "swarm_paused")
        # after idle window -> swarm admitted again
        time.sleep(0.45)
        st, _h, data, _r, _e = self.json_req(
            port, "POST", "/v1/chat/completions", key="swarm-key", body={"model": "default", "messages": [{"role": "user", "content": "hi"}]}
        )
        self.assertEqual(st, 200)
        status = srv.policy.status()
        self.assertFalse(status["human_active"])
        self.assertGreaterEqual(status["metrics"]["admitted_human"], 1)
        self.assertGreaterEqual(status["metrics"]["admitted_swarm"], 3)
        self.assertGreaterEqual(status["metrics"]["throttled_swarm"], 2)
        self.assertEqual(status["metrics"]["human_ttft_ms"]["count"], 1)
        self.assertLess(status["metrics"]["human_ttft_ms"]["max"], 300)
        self.assertGreaterEqual(status["human_active_events"], 1)
        # status endpoint shows no active slots after completion (allow the handler's release to finish)
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            status = srv.policy.status()
            if status["active_human"] == 0 and status["active_swarm"] == 0:
                break
            time.sleep(0.01)
        self.assertEqual(status["active_human"], 0)
        self.assertEqual(status["active_swarm"], 0)

    def test_human_waiting_for_total_slots_and_timeout(self):
        srv, base, port = self.start_proxy(
            total_concurrency=2,
            swarm_concurrency=1,
            human_idle_seconds=0.0,
            admission_timeout_seconds=0.05,
        )
        # 1 swarm slow + 1 human fast hold both slots briefly
        t1 = threading.Thread(
            target=lambda: self.request(
                port, "POST", "/v1/chat/completions", key="swarm-key", body={"model": "default", "messages": [{"role": "user", "content": "SLOW"}]}, timeout=10
            )
        )
        t1.start()
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and srv.policy.status()["active_swarm"] < 1:
            time.sleep(0.01)
        # start a slow human request (will hold reserve slot)
        t2 = threading.Thread(
            target=lambda: self.request(
                port, "POST", "/v1/chat/completions", key="human-key", body={"model": "default", "messages": [{"role": "user", "content": "SLOW"}]}, timeout=10
            )
        )
        t2.start()
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and srv.policy.status()["active_human"] < 1:
            time.sleep(0.01)
        # second human cannot be admitted beyond total=2; short timeout -> 429 human_busy
        st, hdrs, data, _r, _e = self.json_req(
            port, "POST", "/v1/chat/completions", key="human-key", body={"model": "default", "messages": [{"role": "user", "content": "hi"}]}
        )
        self.assertEqual(st, 429)
        self.assertEqual(data["error"]["code"], "human_busy")
        t1.join(timeout=5)
        t2.join(timeout=5)
        deadline = time.time() + 1.0
        while time.time() < deadline and srv.policy.status()["human_active"]:
            time.sleep(0.01)
        self.assertFalse(srv.policy.status()["human_active"])

    def test_options_not_found_and_unknown_paths(self):
        srv, base, port = self.start_proxy()
        status, headers, raw, elapsed = self.request(port, "OPTIONS", "/v1/chat/completions")
        self.assertEqual(status, 204)
        self.assertIn("POST", headers.get("allow", ""))
        status, _h, data, _r, _e = self.json_req(port, "GET", "/v1/nope")
        self.assertEqual(status, 404)
        self.assertEqual(data["error"]["code"], "not_found")
        status, _h, data, _r, _e = self.json_req(port, "POST", "/v1/nope", key="human-key", body={})
        self.assertEqual(status, 404)
        self.assertEqual(data["error"]["code"], "not_found")


if __name__ == "__main__":
    unittest.main()


class FakeBoardHandler:
    def __init__(self, headers=None, body=b"", command="POST"):
        self.headers = dict(headers or {})
        self._body = body
        self.command = command
        self.sent = []
        self.wfile = __import__("io").BytesIO()
        self.close_connection = False
        self._status = None
        self._headers = []

    def _read_body(self):
        return self._body

    def _send_json(self, status, payload, extra=None):
        self.sent.append(("json", status, payload, extra or {}))

    def _send_bytes(self, status, data, content_type, extra=None):
        self.sent.append(("bytes", status, data, content_type, extra or {}))

    def send_response(self, status):
        self._status = status

    def send_header(self, key, value):
        self._headers.append((key, value))

    def end_headers(self):
        pass


class ProxyAppIntegrationTest(ProxyTestBase):
    def test_build_proxy_config_and_embedded_handle_request(self):
        usage_records = []

        def authenticate(token):
            mapping = {"tok-human": {"id": 1, "kind": "human"}, "tok-agent": {"id": 2, "kind": "agent"}}
            return mapping.get(token)

        cfg_dict = {
            "proxy": {
                "enabled": True,
                "upstream_base_url": f"http://127.0.0.1:{self.up_port}/v1",
                "upstream_api_key": "upstream-secret",
                "discovery": {"format": "openrouter", "refresh_seconds": 0},
                "total_concurrency": 4,
                "swarm_concurrency": 3,
                "human_idle_seconds": 0.3,
                "models": {"text-only": {"max_output_tokens": 150}},
            }
        }
        app = proxy_mod.build_proxy(cfg_dict, authenticate, auth_mode="token", usage_hook=usage_records.append)
        self.addCleanup(app.close)
        self.assertEqual(app.config.total_concurrency, 4)
        self.assertEqual(app.config.swarm_concurrency, 3)
        self.assertEqual(app.config.human_reserve, 1)
        self.assertEqual(app.registry.get("text-only").max_output_tokens, 150)
        # status path
        h = FakeBoardHandler({}, command="GET")
        self.assertTrue(app.handle_request(h, "GET", "/api/proxy/status", {}))
        kind, status, payload, _extra = h.sent[-1]
        self.assertEqual(kind, "json")
        self.assertEqual(status, 200)
        self.assertEqual(payload["models"]["count"], 3)
        self.assertEqual(payload["total_concurrency"], 4)
        self.assertNotIn("upstream-secret", json.dumps(payload))
        # models requires auth in token mode
        h = FakeBoardHandler({}, command="GET")
        self.assertTrue(app.handle_request(h, "GET", "/v1/models", {}))
        self.assertEqual(h.sent[-1][1], 401)
        h = FakeBoardHandler({"Authorization": "Bearer tok-human"}, command="GET")
        self.assertTrue(app.handle_request(h, "GET", "/v1/models", {}))
        self.assertEqual(h.sent[-1][1], 200)
        self.assertEqual(len(h.sent[-1][2]["data"]), 3)
        # chat completion via embedded app (human)
        body = json.dumps({"model": "default", "messages": [{"role": "user", "content": "hi"}]}).encode()
        h = FakeBoardHandler({"Authorization": "Bearer tok-human", "Content-Type": "application/json"}, body)
        self.assertTrue(app.handle_request(h, "POST", "/v1/chat/completions", {}))
        kind, status, data, ctype, _extra = h.sent[-1]
        self.assertEqual(kind, "bytes")
        self.assertEqual(status, 200)
        resp = json.loads(data.decode())
        self.assertEqual(resp["usage"]["total_tokens"], 18)
        self.assertEqual(len(usage_records), 1)
        self.assertEqual(usage_records[0]["class"], "human")
        self.assertEqual(usage_records[0]["prompt_tokens"], 11)
        # human-active now: agent request gets 429 swarm_paused with Retry-After
        body2 = json.dumps({"model": "default", "messages": [{"role": "user", "content": "hi"}]}).encode()
        h2 = FakeBoardHandler({"Authorization": "Bearer tok-agent", "Content-Type": "application/json"}, body2)
        self.assertTrue(app.handle_request(h2, "POST", "/v1/chat/completions", {}))
        kind, status, payload, extra = h2.sent[-1]
        self.assertEqual(kind, "json")
        self.assertEqual(status, 429)
        self.assertEqual(payload["error"]["code"], "swarm_paused")
        self.assertIn("Retry-After", extra)
        # invalid token 401
        h3 = FakeBoardHandler({"Authorization": "Bearer nope", "Content-Type": "application/json"}, body2)
        self.assertTrue(app.handle_request(h3, "POST", "/v1/chat/completions", {}))
        self.assertEqual(h3.sent[-1][1], 401)
        # unknown path under /v1 handled with 404; non-proxy path returns False
        h4 = FakeBoardHandler({}, command="GET")
        self.assertTrue(app.handle_request(h4, "GET", "/v1/nope", {}))
        self.assertEqual(h4.sent[-1][1], 404)
        h5 = FakeBoardHandler({}, command="GET")
        self.assertFalse(app.handle_request(h5, "GET", "/api/cards", {}))
        # auth none mode: external request defaults human, actor handle lookup can classify agent
        app2 = proxy_mod.build_proxy(cfg_dict, authenticate, auth_mode="none", actor_lookup=lambda h: {"id": 2, "kind": "agent"} if h == "worker-1" else None)
        self.addCleanup(app2.close)
        h6 = FakeBoardHandler({"X-Swarmboard-Actor": "worker-1", "Content-Type": "application/json"}, body)
        self.assertTrue(app2.handle_request(h6, "POST", "/v1/chat/completions", {}))
        self.assertEqual(h6.sent[-1][1], 200)
        st = app2.policy.status()
        self.assertEqual(st["metrics"]["admitted_swarm"], 1)
        self.assertEqual(st["metrics"]["admitted_human"], 0)
