"""Command-line admin tool for swarmboard.

Usage:
  python -m swarmboard init --db data/swarmboard.db
  python -m swarmboard actor create --db data/swarmboard.db --handle worker-1 --kind agent
  python -m swarmboard seed import --db data/swarmboard.db --file seeds/seed_tasks.json --actor operator
  python -m swarmboard serve --db data/swarmboard.db --port 8765
"""

from __future__ import annotations

import argparse
import os
import sys
from typing import Any

from . import __version__, db, seed as seed_mod, server as server_mod, service
from .service import ApiError


def _connect(db_path: str):
    if not os.path.exists(db_path):
        print(f"error: database not found: {db_path} (run `python -m swarmboard init --db {db_path}` first)", file=sys.stderr)
        raise SystemExit(2)
    return db.connect(db_path)


def _print_token(actor: dict[str, Any]) -> None:
    print(f"created actor {actor['handle']} (id={actor['id']}, kind={actor['kind']})")
    print("token (shown once; store it securely):")
    print(actor["token"])


def cmd_init(args: argparse.Namespace) -> int:
    db.init_db(args.db)
    print(f"initialized database: {args.db}")
    if args.admin_handle:
        conn = db.connect(args.db)
        try:
            existing = service._get_actor_by_handle(conn, args.admin_handle.lower())
            if existing is not None:
                print(f"admin actor '{existing['handle']}' already exists (token unchanged)")
            else:
                actor = service.create_actor(conn, args.admin_handle, "human", args.admin_name)
                _print_token(actor)
        finally:
            conn.close()
    return 0


def cmd_bootstrap(args: argparse.Namespace) -> int:
    db.init_db(args.db)
    conn = db.connect(args.db)
    try:
        handle = args.admin_handle.lower()
        admin = service._get_actor_by_handle(conn, handle)
        new_admin = None
        if admin is None:
            new_admin = service.create_actor(conn, handle, "human", args.admin_name)
            admin = service._get_actor_by_handle(conn, handle)
        assert admin is not None
        seed = seed_mod.load_seed(args.seed)
        summary = seed_mod.import_seed(conn, admin, seed)
        print(f"initialized database: {args.db}")
        print(
            "seed imported: board={board_slug} (id={board_id}) tasks={tasks} "
            "created_main={created_main} skipped_main={skipped_main} "
            "created_verify={created_verify} skipped_verify={skipped_verify}".format(**summary)
        )
        if new_admin is not None:
            print("admin token (shown once; store it securely):")
            print(new_admin["token"])
        else:
            print(f"admin actor '{handle}' already existed (token unchanged)")
    finally:
        conn.close()
    return 0


def cmd_actor_create(args: argparse.Namespace) -> int:
    conn = _connect(args.db)
    try:
        actor = service.create_actor(conn, args.handle, args.kind, args.display_name)
        _print_token(actor)
    except ApiError as exc:
        print(f"error: {exc.message}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    return 0


def cmd_actor_list(args: argparse.Namespace) -> int:
    conn = _connect(args.db)
    try:
        actors = service.list_actors(conn)
        if not actors:
            print("(no actors)")
            return 0
        for a in actors:
            print(f"{a['id']:>4}  {a['kind']:<6}  {a['handle']:<32}  {a.get('display_name') or ''}")
    finally:
        conn.close()
    return 0


def cmd_seed_import(args: argparse.Namespace) -> int:
    conn = _connect(args.db)
    try:
        actor = service._get_actor_by_handle(conn, args.actor.lower())
        if actor is None:
            print(f"error: actor '{args.actor}' not found; create it with `actor create`", file=sys.stderr)
            return 1
        seed = seed_mod.load_seed(args.file)
        summary = seed_mod.import_seed(conn, actor, seed)
        print(
            "seed imported: board={board_slug} (id={board_id}) tasks={tasks} "
            "created_main={created_main} skipped_main={skipped_main} "
            "created_verify={created_verify} skipped_verify={skipped_verify}".format(**summary)
        )
    except (ApiError, ValueError, OSError) as exc:
        msg = exc.message if isinstance(exc, ApiError) else str(exc)
        print(f"error: {msg}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    _connect(args.db).close()
    storage = args.storage or os.path.join(os.path.dirname(os.path.abspath(args.db)), "storage")
    server_mod.run_server(args.host, args.port, args.db, storage, quiet=args.quiet)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="swarmboard", description="Minimal kanban + record-keeping substrate for a self-building agent swarm")
    parser.add_argument("--version", action="version", version=f"swarmboard {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="initialize the SQLite database (and optionally an admin human actor)")
    p_init.add_argument("--db", required=True, help="path to sqlite database file")
    p_init.add_argument("--admin-handle", default="operator", help="human admin actor handle (default: operator; use '' to skip)")
    p_init.add_argument("--admin-name", default="Operator", help="display name for the admin actor")
    p_init.set_defaults(func=cmd_init)

    p_boot = sub.add_parser("bootstrap", help="init database + create admin + import seed task queue")
    p_boot.add_argument("--db", required=True)
    p_boot.add_argument("--seed", default=os.path.join("seeds", "seed_tasks.json"))
    p_boot.add_argument("--admin-handle", default="operator")
    p_boot.add_argument("--admin-name", default="Operator")
    p_boot.set_defaults(func=cmd_bootstrap)

    p_actor = sub.add_parser("actor", help="manage actors/tokens")
    actor_sub = p_actor.add_subparsers(dest="actor_command", required=True)
    p_ac = actor_sub.add_parser("create", help="create an actor and print its token once")
    p_ac.add_argument("--db", required=True)
    p_ac.add_argument("--handle", required=True)
    p_ac.add_argument("--kind", choices=list(service.ACTOR_KINDS), default="agent")
    p_ac.add_argument("--display-name")
    p_ac.set_defaults(func=cmd_actor_create)
    p_al = actor_sub.add_parser("list", help="list actors (without tokens)")
    p_al.add_argument("--db", required=True)
    p_al.set_defaults(func=cmd_actor_list)

    p_seed = sub.add_parser("seed", help="seed task queue operations")
    seed_sub = p_seed.add_subparsers(dest="seed_command", required=True)
    p_si = seed_sub.add_parser("import", help="import the seed task queue as cards + verification children")
    p_si.add_argument("--db", required=True)
    p_si.add_argument("--file", default=os.path.join("seeds", "seed_tasks.json"))
    p_si.add_argument("--actor", default="operator", help="actor handle recorded as creator")
    p_si.set_defaults(func=cmd_seed_import)

    p_serve = sub.add_parser("serve", help="run the HTTP API + UI server")
    p_serve.add_argument("--db", required=True)
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8765)
    p_serve.add_argument("--storage", default=None, help="artifact storage directory (default: <db_dir>/storage)")
    p_serve.add_argument("--quiet", action="store_true", help="suppress per-request logging")
    p_serve.set_defaults(func=cmd_serve)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args) or 0)


if __name__ == "__main__":
    raise SystemExit(main())
