"""HTTP server wrapper for swarmboard."""

from __future__ import annotations

import json
import os
import urllib.request
from http.server import ThreadingHTTPServer

from .api import Handler


def _make_notifier(url: str | None):
    if not url:
        return None

    def notify(payload: dict) -> None:
        try:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(
                url,
                data=data,
                method="POST",
                headers={"Content-Type": "application/json", "User-Agent": "swarmboard"},
            )
            with urllib.request.urlopen(req, timeout=2.0) as resp:
                resp.read()
        except Exception:
            # Best-effort notification; the review_requested event is the durable record.
            pass

    return notify


class SwarmboardServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        addr: tuple[str, int],
        db_path: str,
        storage_dir: str,
        quiet: bool = False,
        auth_mode: str = "none",
        default_actor: str = "operator",
        cors_origin: str | None = None,
        notify_webhook: str | None = None,
    ):
        super().__init__(addr, Handler)
        self.db_path = db_path
        self.storage_dir = storage_dir
        self.quiet = quiet
        self.auth_mode = auth_mode
        self.default_actor = default_actor
        self.cors_origin = cors_origin
        self.notify_webhook_url = notify_webhook
        self.notify_webhook = _make_notifier(notify_webhook)


def create_server(
    host: str,
    port: int,
    db_path: str,
    storage_dir: str,
    quiet: bool = False,
    auth_mode: str = "none",
    default_actor: str = "operator",
    cors_origin: str | None = None,
    notify_webhook: str | None = None,
) -> SwarmboardServer:
    os.makedirs(storage_dir, exist_ok=True)
    return SwarmboardServer(
        (host, port),
        db_path,
        storage_dir,
        quiet=quiet,
        auth_mode=auth_mode,
        default_actor=default_actor,
        cors_origin=cors_origin,
        notify_webhook=notify_webhook,
    )


def run_server(
    host: str,
    port: int,
    db_path: str,
    storage_dir: str,
    quiet: bool = False,
    auth_mode: str = "none",
    default_actor: str = "operator",
    cors_origin: str | None = None,
    notify_webhook: str | None = None,
) -> None:
    server = create_server(
        host,
        port,
        db_path,
        storage_dir,
        quiet=quiet,
        auth_mode=auth_mode,
        default_actor=default_actor,
        cors_origin=cors_origin,
        notify_webhook=notify_webhook,
    )
    actual_host, actual_port = server.server_address[0], server.server_address[1]
    print(
        f"swarmboard listening on http://{actual_host}:{actual_port}  "
        f"(db={db_path}, storage={storage_dir}, auth={auth_mode})",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
