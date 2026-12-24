"""HTTP server wrapper for swarmboard."""

from __future__ import annotations

import os
from http.server import ThreadingHTTPServer

from .api import Handler


class SwarmboardServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr: tuple[str, int], db_path: str, storage_dir: str, quiet: bool = False):
        super().__init__(addr, Handler)
        self.db_path = db_path
        self.storage_dir = storage_dir
        self.quiet = quiet


def create_server(host: str, port: int, db_path: str, storage_dir: str, quiet: bool = False) -> SwarmboardServer:
    os.makedirs(storage_dir, exist_ok=True)
    return SwarmboardServer((host, port), db_path, storage_dir, quiet=quiet)


def run_server(host: str, port: int, db_path: str, storage_dir: str, quiet: bool = False) -> None:
    server = create_server(host, port, db_path, storage_dir, quiet=quiet)
    actual_host, actual_port = server.server_address[0], server.server_address[1]
    print(f"swarmboard listening on http://{actual_host}:{actual_port}  (db={db_path}, storage={storage_dir})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
