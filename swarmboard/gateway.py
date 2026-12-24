"""Human-priority gateway in front of dsfront / an OpenAI-compatible upstream.

Thin stdlib HTTP proxy that:
- classifies requests as human vs swarm (header or API key lists),
- reserves human slots (default 2 of 16) and caps swarm concurrency,
- stops admitting new swarm requests while a human is active and preempts excess in-flight
  swarm requests at a stream-chunk boundary (configurable),
- publishes a pause file while human-active so the dispatcher pauses new admissions,
- records human/swarm TTFT, preemption and admission metrics at /gateway/stats.

No model calls and no token logging here. Bind to localhost by default; put TLS/reverse-proxy
auth in front for untrusted networks.
"""

from __future__ import annotations

import http.client
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


@dataclass
class Lease:
    cls: str
    cancel_event: threading.Event = field(default_factory=threading.Event)
    acquired_at: float = field(default_factory=time.time)


class GatewayPolicy:
    def __init__(
        self,
        *,
        total_slots: int = 16,
        human_reserve: int = 2,
        swarm_throttle_target: int = 2,
        human_active_window_seconds: float = 30.0,
        admission_timeout_seconds: float = 10.0,
        preempt_inflight: bool = True,
        pause_file: str | None = None,
        human_keys: list[str] | None = None,
        swarm_keys: list[str] | None = None,
        default_class: str = "swarm",
    ):
        self.total_slots = max(1, int(total_slots))
        self.human_reserve = max(0, min(int(human_reserve), self.total_slots))
        self.swarm_budget = max(0, self.total_slots - self.human_reserve)
        self.swarm_throttle_target = max(0, min(int(swarm_throttle_target), self.swarm_budget))
        self.human_active_window_seconds = max(0.0, float(human_active_window_seconds))
        self.admission_timeout_seconds = max(0.0, float(admission_timeout_seconds))
        self.preempt_inflight = bool(preempt_inflight)
        self.pause_file = pause_file
        self.human_keys = {k for k in (human_keys or []) if k}
        self.swarm_keys = {k for k in (swarm_keys or []) if k}
        self.default_class = default_class if default_class in ("human", "swarm") else "swarm"
        self._cond = threading.Condition()
        self.active_human = 0
        self.active_swarm = 0
        self.last_human_activity: float | None = None
        self._swarm_leases: dict[int, Lease] = {}
        self._next_lease = 1
        self._pause_present = False
        self.metrics: dict[str, Any] = {
            "admitted_human": 0,
            "admitted_swarm": 0,
            "rejected_human": 0,
            "rejected_swarm": 0,
            "throttled_swarm": 0,
            "preempted_swarm": 0,
            "completed_human": 0,
            "completed_swarm": 0,
            "errors_human": 0,
            "errors_swarm": 0,
            "human_ttft_ms": [],
            "swarm_ttft_ms": [],
            "human_duration_ms": [],
            "swarm_duration_ms": [],
            "human_active_events": 0,
        }

    # -- classification ---------------------------------------------------
    def classify(self, headers: Any) -> str:
        for name in ("X-Swarmboard-Priority", "X-Swarmboard-Class"):
            value = headers.get(name)
            if value and value.strip().lower() in ("human", "swarm"):
                return value.strip().lower()
        api_key = None
        auth = headers.get("Authorization") or ""
        if auth.lower().startswith("bearer "):
            api_key = auth[7:].strip()
        if not api_key:
            api_key = headers.get("x-api-key")
        if api_key:
            if api_key in self.human_keys:
                return "human"
            if api_key in self.swarm_keys:
                return "swarm"
        return self.default_class

    # -- state ------------------------------------------------------------
    def _human_active_locked(self, now: float) -> bool:
        if self.active_human > 0:
            return True
        return bool(self.last_human_activity is not None and (now - self.last_human_activity) < self.human_active_window_seconds)

    def is_human_active(self) -> bool:
        with self._cond:
            return self._human_active_locked(time.time())

    def _sync_pause_file_locked(self, now: float) -> None:
        if not self.pause_file:
            return
        active = self._human_active_locked(now)
        try:
            if active:
                if not self._pause_present or not os.path.exists(self.pause_file):
                    parent = os.path.dirname(os.path.abspath(self.pause_file))
                    if parent:
                        os.makedirs(parent, exist_ok=True)
                    with open(self.pause_file, "w", encoding="utf-8") as fh:
                        fh.write(json.dumps({"reason": "human_active", "ts": now}) + "\n")
                    self._pause_present = True
            elif self._pause_present or os.path.exists(self.pause_file):
                try:
                    os.remove(self.pause_file)
                except OSError:
                    pass
                self._pause_present = False
        except OSError:
            pass

    def refresh(self) -> bool:
        """Sync pause file / wake waiters when the human-active window expires."""
        now = time.time()
        with self._cond:
            active = self._human_active_locked(now)
            self._sync_pause_file_locked(now)
            self._cond.notify_all()
            return active

    # -- admission --------------------------------------------------------
    def acquire(self, cls: str, timeout: float | None = None) -> tuple[Lease | None, str | None]:
        """Acquire a slot. Returns (lease, None) or (None, error_code)."""
        wait_for = self.admission_timeout_seconds if timeout is None else max(0.0, float(timeout))
        deadline = time.monotonic() + wait_for
        with self._cond:
            while True:
                now = time.time()
                self._sync_pause_file_locked(now)
                total_active = self.active_human + self.active_swarm
                if cls == "human":
                    if total_active < self.total_slots:
                        was_active = self._human_active_locked(now)
                        self.active_human += 1
                        self.last_human_activity = now
                        self.metrics["admitted_human"] += 1
                        if not was_active:
                            self.metrics["human_active_events"] += 1
                        self._preempt_excess_swarm_locked()
                        self._sync_pause_file_locked(now)
                        return Lease(cls="human"), None
                    reason = "human_busy"
                else:
                    if self._human_active_locked(now):
                        # Do not admit new swarm work while a human is active.
                        reason = "swarm_throttled"
                    elif self.active_swarm >= self.swarm_budget or total_active >= self.total_slots:
                        reason = "swarm_busy"
                    else:
                        lease = Lease(cls="swarm")
                        lease_id = self._next_lease
                        self._next_lease += 1
                        self._swarm_leases[lease_id] = lease
                        lease.lease_id = lease_id  # type: ignore[attr-defined]
                        self.active_swarm += 1
                        self.metrics["admitted_swarm"] += 1
                        return lease, None
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if cls == "human":
                        self.metrics["rejected_human"] += 1
                    else:
                        self.metrics["rejected_swarm"] += 1
                        if reason == "swarm_throttled":
                            self.metrics["throttled_swarm"] += 1
                    return None, reason
                self._cond.wait(timeout=min(remaining, 0.25))

    def _preempt_excess_swarm_locked(self) -> None:
        if not self.preempt_inflight:
            return
        excess = self.active_swarm - self.swarm_throttle_target
        if excess <= 0:
            return
        # Signal the newest swarm leases first; handlers abort at the next stream chunk.
        for lease in reversed(list(self._swarm_leases.values())):
            if excess <= 0:
                break
            if not lease.cancel_event.is_set():
                lease.cancel_event.set()
                self.metrics["preempted_swarm"] += 1
                excess -= 1

    def release(self, lease: Lease | None) -> None:
        if lease is None:
            return
        now = time.time()
        with self._cond:
            if lease.cls == "human":
                self.active_human = max(0, self.active_human - 1)
                self.last_human_activity = now
            else:
                self.active_swarm = max(0, self.active_swarm - 1)
                lease_id = getattr(lease, "lease_id", None)
                if lease_id is not None:
                    self._swarm_leases.pop(lease_id, None)
            self._sync_pause_file_locked(now)
            self._cond.notify_all()

    # -- metrics ----------------------------------------------------------
    def record_request(self, cls: str, *, ttft_ms: float | None, duration_ms: float, status: int, preempted: bool, error: str | None = None) -> None:
        with self._cond:
            if ttft_ms is not None:
                key = "human_ttft_ms" if cls == "human" else "swarm_ttft_ms"
                self.metrics[key].append(round(ttft_ms, 3))
                if len(self.metrics[key]) > 2000:
                    self.metrics[key] = self.metrics[key][-2000:]
            dkey = "human_duration_ms" if cls == "human" else "swarm_duration_ms"
            self.metrics[dkey].append(round(duration_ms, 3))
            if len(self.metrics[dkey]) > 2000:
                self.metrics[dkey] = self.metrics[dkey][-2000:]
            if error:
                self.metrics["errors_human" if cls == "human" else "errors_swarm"] += 1
            elif 200 <= status < 400 and not preempted:
                self.metrics["completed_human" if cls == "human" else "completed_swarm"] += 1

    def stats(self) -> dict[str, Any]:
        now = time.time()
        with self._cond:
            self._sync_pause_file_locked(now)
            human_ttfts = list(self.metrics["human_ttft_ms"])
            swarm_ttfts = list(self.metrics["swarm_ttft_ms"])
            human_durs = list(self.metrics["human_duration_ms"])
            swarm_durs = list(self.metrics["swarm_duration_ms"])
            return {
                "total_slots": self.total_slots,
                "human_reserve": self.human_reserve,
                "swarm_budget": self.swarm_budget,
                "swarm_throttle_target": self.swarm_throttle_target,
                "human_active_window_seconds": self.human_active_window_seconds,
                "preempt_inflight": self.preempt_inflight,
                "pause_file": self.pause_file,
                "pause_file_present": bool(self.pause_file and os.path.exists(self.pause_file)),
                "active_human": self.active_human,
                "active_swarm": self.active_swarm,
                "human_active": self._human_active_locked(now),
                "last_human_activity": self.last_human_activity,
                "admitted_human": self.metrics["admitted_human"],
                "admitted_swarm": self.metrics["admitted_swarm"],
                "rejected_human": self.metrics["rejected_human"],
                "rejected_swarm": self.metrics["rejected_swarm"],
                "throttled_swarm": self.metrics["throttled_swarm"],
                "preempted_swarm": self.metrics["preempted_swarm"],
                "completed_human": self.metrics["completed_human"],
                "completed_swarm": self.metrics["completed_swarm"],
                "errors_human": self.metrics["errors_human"],
                "errors_swarm": self.metrics["errors_swarm"],
                "human_active_events": self.metrics["human_active_events"],
                "human_ttft_ms": {
                    "count": len(human_ttfts),
                    "avg": (sum(human_ttfts) / len(human_ttfts)) if human_ttfts else None,
                    "max": max(human_ttfts) if human_ttfts else None,
                },
                "swarm_ttft_ms": {
                    "count": len(swarm_ttfts),
                    "avg": (sum(swarm_ttfts) / len(swarm_ttfts)) if swarm_ttfts else None,
                    "max": max(swarm_ttfts) if swarm_ttfts else None,
                },
                "human_duration_ms": {
                    "count": len(human_durs),
                    "avg": (sum(human_durs) / len(human_durs)) if human_durs else None,
                    "max": max(human_durs) if human_durs else None,
                },
                "swarm_duration_ms": {
                    "count": len(swarm_durs),
                    "avg": (sum(swarm_durs) / len(swarm_durs)) if swarm_durs else None,
                    "max": max(swarm_durs) if swarm_durs else None,
                },
            }


class GatewayServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        addr: tuple[str, int],
        upstream: str,
        policy: GatewayPolicy,
        *,
        upstream_timeout: float = 300.0,
        quiet: bool = True,
    ):
        self.upstream = upstream.rstrip("/")
        parsed = urllib.parse.urlsplit(self.upstream)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError(f"invalid upstream URL: {upstream}")
        self.upstream_scheme = parsed.scheme
        self.upstream_host = parsed.hostname
        self.upstream_port = parsed.port or (443 if parsed.scheme == "https" else 80)
        self.upstream_base_path = parsed.path.rstrip("/")
        self.policy = policy
        self.upstream_timeout = float(upstream_timeout)
        self.quiet = quiet
        super().__init__(addr, GatewayHandler)
        self._stop_refresh = threading.Event()
        self._refresh_thread = threading.Thread(target=self._refresh_loop, name="swarmboard-gateway-refresh", daemon=True)
        self._refresh_thread.start()

    def _refresh_loop(self) -> None:
        while not self._stop_refresh.wait(0.25):
            self.policy.refresh()

    def server_close(self) -> None:
        self._stop_refresh.set()
        self.policy.refresh()
        super().server_close()


class GatewayHandler(BaseHTTPRequestHandler):
    server_version = "swarmboard-gateway/0.1"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        if getattr(self.server, "quiet", True):
            return
        # Never log headers/keys; only method/path/status.
        super().log_message(fmt, *args)

    def _send_json(self, status: int, obj: Any, extra_headers: dict[str, str] | None = None) -> None:
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802
        self._handle("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._handle("POST")

    def _read_body(self) -> bytes:
        length = self.headers.get("Content-Length")
        if not length:
            return b""
        try:
            n = int(length)
        except ValueError:
            return b""
        if n < 0 or n > 100 * 1024 * 1024:
            return b""
        return self.rfile.read(n)

    def _handle(self, method: str) -> None:
        server: GatewayServer = self.server  # type: ignore[assignment]
        policy = server.policy
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path == "/gateway/health" and method == "GET":
            self._send_json(200, {"status": "ok", "service": "swarmboard-gateway"})
            return
        if parsed.path == "/gateway/stats" and method == "GET":
            self._send_json(200, policy.stats())
            return

        cls = policy.classify(self.headers)
        body = self._read_body() if method in ("POST", "PUT", "PATCH") else None
        lease, reason = policy.acquire(cls)
        if lease is None:
            retry_after = str(max(1, int(round(policy.human_active_window_seconds or 1))))
            self._send_json(
                429,
                {"error": {"code": reason or "busy", "message": "gateway admission throttled"}},
                extra_headers={"Retry-After": retry_after},
            )
            return
        started = time.monotonic()
        ttft_ms: float | None = None
        preempted = False
        status = 502
        error: str | None = None
        headers_sent = False
        try:
            target_path = server.upstream_base_path + parsed.path
            if parsed.query:
                target_path += "?" + parsed.query
            headers: dict[str, str] = {}
            for k, v in self.headers.items():
                lk = k.lower()
                if lk in ("host", "connection", "proxy-connection", "keep-alive", "transfer-encoding", "te", "trailer", "upgrade", "content-length"):
                    continue
                headers[k] = v
            if body is not None:
                headers["Content-Length"] = str(len(body))
            conn_cls = http.client.HTTPSConnection if server.upstream_scheme == "https" else http.client.HTTPConnection
            conn = conn_cls(server.upstream_host, server.upstream_port, timeout=server.upstream_timeout)
            try:
                conn.request(method, target_path, body=body, headers=headers)
                resp = conn.getresponse()
                read_chunk = getattr(resp, "read1", resp.read)
                # Wait for first chunk before sending headers so a preempted request can still get 503.
                first = read_chunk(4096)
                if lease.cancel_event.is_set():
                    preempted = True
                    status = 503
                    self._send_json(503, {"error": {"code": "swarm_preempted", "message": "swarm request preempted for human priority"}})
                    return
                ttft_ms = (time.monotonic() - started) * 1000.0
                status = resp.status
                self.send_response(status)
                content_length = resp.getheader("Content-Length")
                for k, v in resp.getheaders():
                    lk = k.lower()
                    if lk in ("transfer-encoding", "connection", "keep-alive", "content-length"):
                        continue
                    self.send_header(k, v)
                if content_length is not None:
                    self.send_header("Content-Length", content_length)
                else:
                    self.send_header("Connection", "close")
                    self.close_connection = True
                self.end_headers()
                headers_sent = True
                if first:
                    self.wfile.write(first)
                    self.wfile.flush()
                while True:
                    if lease.cancel_event.is_set():
                        preempted = True
                        self.close_connection = True
                        break
                    chunk = read_chunk(4096)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                error = "client_disconnected"
                status = 499
            except (OSError, http.client.HTTPException) as exc:
                error = type(exc).__name__
                if headers_sent:
                    self.close_connection = True
                else:
                    try:
                        self._send_json(502, {"error": {"code": "upstream_unavailable", "message": "upstream request failed"}})
                        headers_sent = True
                    except Exception:
                        pass
                status = 502
            finally:
                conn.close()
        finally:
            duration_ms = (time.monotonic() - started) * 1000.0
            if lease.cancel_event.is_set() and not preempted and status == 502:
                preempted = True
            policy.record_request(cls, ttft_ms=ttft_ms, duration_ms=duration_ms, status=status, preempted=preempted, error=error)
            policy.release(lease)


def create_gateway_server(
    host: str,
    port: int,
    upstream: str,
    policy: GatewayPolicy,
    *,
    upstream_timeout: float = 300.0,
    quiet: bool = True,
) -> GatewayServer:
    return GatewayServer((host, port), upstream, policy, upstream_timeout=upstream_timeout, quiet=quiet)


def run_gateway(
    host: str,
    port: int,
    upstream: str,
    policy: GatewayPolicy,
    *,
    upstream_timeout: float = 300.0,
    quiet: bool = True,
) -> None:
    server = create_gateway_server(host, port, upstream, policy, upstream_timeout=upstream_timeout, quiet=quiet)
    print(
        f"swarmboard gateway listening on http://{host}:{server.server_address[1]} -> {upstream} "
        f"(total_slots={policy.total_slots}, human_reserve={policy.human_reserve}, swarm_budget={policy.swarm_budget})",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
