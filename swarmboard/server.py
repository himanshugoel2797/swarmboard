"""HTTP server wrapper for swarmboard v7."""

from __future__ import annotations

import os
from http.server import ThreadingHTTPServer
from typing import Any

from .api import Handler


class SwarmboardServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        addr: tuple[str, int],
        db_path: str,
        storage_dir: str,
        quiet: bool = False,
        auth_mode: str = "token",
        default_actor: str = "operator",
        cors_origin: str | None = None,
        proxy: Any = None,
        agents_enabled: bool = False,
        agents_cfg: dict[str, Any] | None = None,
        workspace_root: str | None = None,
        config: dict[str, Any] | None = None,
    ):
        super().__init__(addr, Handler)
        self.db_path = db_path
        self.storage_dir = storage_dir
        self.quiet = quiet
        self.auth_mode = auth_mode
        self.default_actor = default_actor
        self.cors_origin = cors_origin
        self.proxy = proxy
        self.agents_enabled = agents_enabled
        self.agents_cfg = agents_cfg or {}
        self.workspace_root = workspace_root
        self.config = config


def create_server(
    host: str,
    port: int,
    db_path: str,
    storage_dir: str,
    quiet: bool = False,
    auth_mode: str = "token",
    default_actor: str = "operator",
    cors_origin: str | None = None,
    proxy: Any = None,
    agents_enabled: bool = False,
    agents_cfg: dict[str, Any] | None = None,
    workspace_root: str | None = None,
    config: dict[str, Any] | None = None,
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
        proxy=proxy,
        agents_enabled=agents_enabled,
        agents_cfg=agents_cfg,
        workspace_root=workspace_root,
        config=config,
    )


def run_server(
    host: str,
    port: int,
    db_path: str,
    storage_dir: str,
    quiet: bool = False,
    auth_mode: str = "token",
    default_actor: str = "operator",
    cors_origin: str | None = None,
    proxy: Any = None,
    agents_enabled: bool = False,
    agents_cfg: dict[str, Any] | None = None,
    workspace_root: str | None = None,
    config: dict[str, Any] | None = None,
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
        proxy=proxy,
        agents_enabled=agents_enabled,
        agents_cfg=agents_cfg,
        workspace_root=workspace_root,
        config=config,
    )
    actual_host, actual_port = server.server_address[0], server.server_address[1]
    print(
        f"swarmboard listening on http://{actual_host}:{actual_port}  "
        f"(db={db_path}, storage={storage_dir}, auth={auth_mode}, proxy={'on' if proxy else 'off'})",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
