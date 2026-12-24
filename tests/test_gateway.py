from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from swarmboard import gateway as gateway_mod


class FakeUpstreamHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    lock = threading.Lock()
    active = 0
    active_by_class: dict[str, int] = {}
    max_active = 0
    max_active_by_class: dict[str, int] = {}

    def log_message(self, fmt, *args):
        return

    @classmethod
    def reset(cls):
        with cls.lock:
            cls.active = 0
            cls.active_by_class = {}
            cls.max_active = 0
            cls.max_active_by_class = {}

    def do_POST(self):  # noqa: N802
        self._handle()

    def do_GET(self):  # noqa: N802
        self._handle()

    def _handle(self):
        parsed = urlsplit(self.path)
        q = parse_qs(parsed.query)
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        cls = self.headers.get("X-Swarmboard-Priority") or self.headers.get("X-Swarmboard-Class")
        if not cls:
            auth = self.headers.get("Authorization") or ""
            if auth == "Bearer human-key":
                cls = "human"
            else:
                cls = "swarm"
        with FakeUpstreamHandler.lock:
            FakeUpstreamHandler.active += 1
            FakeUpstreamHandler.max_active = max(FakeUpstreamHandler.max_active, FakeUpstreamHandler.active)
            FakeUpstreamHandler.active_by_class[cls] = FakeUpstreamHandler.active_by_class.get(cls, 0) + 1
            FakeUpstreamHandler.max_active_by_class[cls] = max(
                FakeUpstreamHandler.max_active_by_class.get(cls, 0), FakeUpstreamHandler.active_by_class[cls]
            )
        try:
            if parsed.path.endswith("/stream"):
                chunks = int(q.get("chunks", ["5"])[0])
                chunk_ms = float(q.get("chunk_ms", ["50"])[0])
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                for i in range(chunks):
                    data = f"chunk{i}\n".encode()
                    self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
                    self.wfile.flush()
                    time.sleep(chunk_ms / 1000.0)
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            else:
                ms = float(q.get("ms", ["50"])[0])
                time.sleep(ms / 1000.0)
                body = json.dumps({"ok": True, "path": self.path, "cls": cls}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            with FakeUpstreamHandler.lock:
                FakeUpstreamHandler.active -= 1
                FakeUpstreamHandler.active_by_class[cls] = max(0, FakeUpstreamHandler.active_by_class.get(cls, 0) - 1)


class QuietUpstreamServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        return


class GatewayTest(unittest.TestCase):
    def setUp(self) -> None:
        FakeUpstreamHandler.reset()
        self.tmp = tempfile.TemporaryDirectory()
        self.upstream = QuietUpstreamServer(("127.0.0.1", 0), FakeUpstreamHandler)
        self.upstream.daemon_threads = True
        self.upstream_url = f"http://127.0.0.1:{self.upstream.server_address[1]}"
        self.up_thread = threading.Thread(target=self.upstream.serve_forever, daemon=True)
        self.up_thread.start()
        self.servers: list[gateway_mod.GatewayServer] = []

    def tearDown(self) -> None:
        for srv in self.servers:
            srv.shutdown()
            srv.server_close()
        self.upstream.shutdown()
        self.upstream.server_close()
        self.tmp.cleanup()

    def start_gateway(self, **kwargs) -> tuple[gateway_mod.GatewayServer, str, gateway_mod.GatewayPolicy]:
        policy = gateway_mod.GatewayPolicy(**kwargs)
        srv = gateway_mod.create_gateway_server("127.0.0.1", 0, self.upstream_url, policy, quiet=True)
        self.servers.append(srv)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        return srv, f"http://127.0.0.1:{srv.server_address[1]}", policy

    def request(self, url: str, *, headers: dict[str, str] | None = None, data: bytes | None = None, method: str = "GET", timeout: float = 10.0):
        req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
        start = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                return resp.status, raw, time.monotonic() - start
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            return exc.code, raw, time.monotonic() - start

    def test_policy_classification_throttle_pause_and_preemption(self):
        pause_file = os.path.join(self.tmp.name, "pause")
        policy = gateway_mod.GatewayPolicy(
            total_slots=4,
            human_reserve=1,
            swarm_throttle_target=1,
            human_active_window_seconds=0.25,
            admission_timeout_seconds=0.05,
            preempt_inflight=True,
            pause_file=pause_file,
            human_keys=["hk"],
            swarm_keys=["sk"],
        )
        self.assertEqual(policy.classify({"X-Swarmboard-Priority": "human"}), "human")
        self.assertEqual(policy.classify({"Authorization": "Bearer hk"}), "human")
        self.assertEqual(policy.classify({"Authorization": "Bearer sk"}), "swarm")
        self.assertEqual(policy.classify({"x-api-key": "sk"}), "swarm")
        self.assertEqual(policy.classify({}), "swarm")
        # swarm budget = 3; acquire 2 swarm leases
        s1, err = policy.acquire("swarm", timeout=0)
        self.assertIsNotNone(s1)
        s2, err = policy.acquire("swarm", timeout=0)
        self.assertIsNotNone(s2)
        # human gets reserved slot immediately; human active signals excess swarm over target=1
        h, err = policy.acquire("human", timeout=0)
        self.assertIsNotNone(h)
        self.assertTrue(s2.cancel_event.is_set())
        self.assertTrue(os.path.exists(pause_file))
        # new swarm admission is throttled while human active
        s3, err = policy.acquire("swarm", timeout=0.01)
        self.assertIsNone(s3)
        self.assertEqual(err, "swarm_throttled")
        # release human, wait past active window -> pause file removed and swarm admission resumes
        policy.release(h)
        time.sleep(0.3)
        policy.refresh()
        self.assertFalse(os.path.exists(pause_file))
        s3, err = policy.acquire("swarm", timeout=0.05)
        self.assertIsNotNone(s3)
        policy.release(s1)
        policy.release(s2)
        policy.release(s3)
        stats = policy.stats()
        self.assertGreaterEqual(stats["preempted_swarm"], 1)
        self.assertGreaterEqual(stats["throttled_swarm"], 1)

    def test_gateway_concurrency_reserve_and_human_latency(self):
        srv, base, policy = self.start_gateway(
            total_slots=4,
            human_reserve=1,
            swarm_throttle_target=1,
            human_active_window_seconds=0.3,
            admission_timeout_seconds=3.0,
            preempt_inflight=False,
            human_keys=["human-key"],
            swarm_keys=["swarm-key"],
        )
        results: list[tuple[int, float]] = []
        lock = threading.Lock()

        def swarm_call():
            status, raw, elapsed = self.request(
                base + "/fast?ms=250", headers={"Authorization": "Bearer swarm-key"}, timeout=10
            )
            with lock:
                results.append((status, elapsed))

        threads = [threading.Thread(target=swarm_call) for _ in range(5)]
        for t in threads:
            t.start()
        time.sleep(0.12)
        h_status, h_raw, h_elapsed = self.request(
            base + "/fast?ms=30", headers={"Authorization": "Bearer human-key"}, timeout=10
        )
        for t in threads:
            t.join()
        self.assertEqual(h_status, 200)
        self.assertLess(h_elapsed, 0.25)
        self.assertEqual([s for s, _ in results], [200] * 5)
        self.assertLessEqual(FakeUpstreamHandler.max_active_by_class.get("swarm", 0), 3)
        self.assertLessEqual(FakeUpstreamHandler.max_active_by_class.get("human", 0), 1)
        self.assertLessEqual(FakeUpstreamHandler.max_active, 4)
        stats = policy.stats()
        self.assertEqual(stats["admitted_human"], 1)
        self.assertEqual(stats["admitted_swarm"], 5)
        self.assertEqual(stats["completed_human"], 1)
        self.assertEqual(stats["completed_swarm"], 5)
        self.assertEqual(stats["human_ttft_ms"]["count"], 1)
        self.assertLess(stats["human_ttft_ms"]["max"], 250)
        self.assertEqual(stats["swarm_ttft_ms"]["count"], 5)

    def test_human_active_throttles_new_swarm_and_resumes_after_idle(self):
        pause_file = os.path.join(self.tmp.name, "gw.pause")
        srv, base, policy = self.start_gateway(
            total_slots=2,
            human_reserve=1,
            human_active_window_seconds=0.35,
            admission_timeout_seconds=0.1,
            pause_file=pause_file,
        )
        status, raw, _ = self.request(base + "/fast?ms=20", headers={"X-Swarmboard-Priority": "human"})
        self.assertEqual(status, 200)
        # immediate swarm request should be throttled and pause file present
        status, raw, _ = self.request(base + "/fast?ms=20", headers={"X-Swarmboard-Priority": "swarm"})
        self.assertEqual(status, 429)
        body = json.loads(raw.decode())
        self.assertEqual(body["error"]["code"], "swarm_throttled")
        self.assertTrue(os.path.exists(pause_file))
        # after human idle window, pause file is removed and swarm admissions resume
        time.sleep(0.45)
        policy.refresh()
        self.assertFalse(os.path.exists(pause_file))
        status, raw, _ = self.request(base + "/fast?ms=20", headers={"X-Swarmboard-Priority": "swarm"})
        self.assertEqual(status, 200)
        stats = policy.stats()
        self.assertGreaterEqual(stats["throttled_swarm"], 1)
        self.assertEqual(stats["admitted_swarm"], 1)

    def test_preempt_inflight_swarm_stream_on_human_request(self):
        pause_file = os.path.join(self.tmp.name, "preempt.pause")
        srv, base, policy = self.start_gateway(
            total_slots=3,
            human_reserve=1,
            swarm_throttle_target=1,
            human_active_window_seconds=0.4,
            admission_timeout_seconds=0.5,
            preempt_inflight=True,
            pause_file=pause_file,
        )
        swarm_times: list[float] = []
        lock = threading.Lock()

        def stream_call():
            req = urllib.request.Request(base + "/stream?chunks=20&chunk_ms=100", headers={"X-Swarmboard-Priority": "swarm"})
            start = time.monotonic()
            try:
                with urllib.request.urlopen(req, timeout=10) as resp:
                    while resp.read(1024):
                        pass
            except Exception:
                pass
            with lock:
                swarm_times.append(time.monotonic() - start)

        threads = [threading.Thread(target=stream_call) for _ in range(2)]
        for t in threads:
            t.start()
        # wait until both swarm streams are active
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and policy.stats()["active_swarm"] < 2:
            time.sleep(0.02)
        self.assertEqual(policy.stats()["active_swarm"], 2)
        h_status, _, h_elapsed = self.request(base + "/fast?ms=20", headers={"X-Swarmboard-Priority": "human"})
        self.assertEqual(h_status, 200)
        self.assertLess(h_elapsed, 0.3)
        self.assertTrue(os.path.exists(pause_file))
        for t in threads:
            t.join(timeout=5)
        self.assertGreaterEqual(policy.stats()["preempted_swarm"], 1)
        self.assertLess(min(swarm_times), 1.5)  # one stream was preempted early
        self.assertGreater(max(swarm_times), 1.5)  # the other stream continued to completion

    def test_upstream_failure_returns_502_without_leaking_details(self):
        bad_policy = gateway_mod.GatewayPolicy(total_slots=2, human_reserve=1, admission_timeout_seconds=0.5)
        srv = gateway_mod.create_gateway_server("127.0.0.1", 0, "http://127.0.0.1:1", bad_policy, quiet=True)
        self.servers.append(srv)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        status, raw, _ = self.request(base + "/fast", headers={"X-Swarmboard-Priority": "swarm"})
        self.assertEqual(status, 502)
        body = json.loads(raw.decode())
        self.assertEqual(body["error"]["code"], "upstream_unavailable")
        stats = bad_policy.stats()
        self.assertGreaterEqual(stats["errors_swarm"], 1)
        self.assertEqual(stats["active_swarm"], 0)


if __name__ == "__main__":
    unittest.main()
