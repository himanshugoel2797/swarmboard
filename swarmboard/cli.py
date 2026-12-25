"""Command-line interface for swarmboard v7."""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
from typing import Any

from . import __version__, backup as backup_mod, config as config_mod, db, service
from .client import ClientError, SwarmboardClient


def _paths(args: argparse.Namespace) -> tuple[dict[str, Any], dict[str, str]]:
    cfg = config_mod.load_config(getattr(args, "config", None))
    if getattr(args, "db", None):
        cfg["storage"]["db_path"] = args.db
    if getattr(args, "storage", None):
        cfg["storage"]["storage_dir"] = args.storage
    paths = config_mod.resolve_paths(cfg)
    return cfg, paths


def _write_token_file(token_file: str, token: str) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(token_file)), exist_ok=True)
    with open(token_file, "w", encoding="utf-8") as fh:
        fh.write(token + "\n")
    try:
        os.chmod(token_file, 0o600)
    except OSError:
        pass


def _ensure_operator(conn, handle: str = "operator", token_file: str | None = None) -> tuple[dict[str, Any], bool]:
    row = service._get_actor_by_handle(conn, handle)
    if row is not None:
        if token_file and not os.path.isfile(token_file):
            # recover from an interrupted init: issue a fresh token and persist it
            rotated = service.rotate_actor_token(conn, handle)
            _write_token_file(token_file, rotated["token"])
            rotated["recovered_token"] = True
            return rotated, False
        return service._actor_public(row), False  # type: ignore[return-value]
    created = service.create_actor(conn, handle, "human", "Operator")
    if token_file:
        _write_token_file(token_file, created["token"])
    return created, True


def cmd_init(args: argparse.Namespace) -> int:
    cfg, paths = _paths(args)
    db.init_db(paths["db_path"])
    os.makedirs(paths["storage_dir"], exist_ok=True)
    os.makedirs(paths["workspace_root"], exist_ok=True)
    conn = db.connect(paths["db_path"])
    try:
        token_file = args.operator_token_file or os.environ.get("SWARMBOARD_OPERATOR_TOKEN_FILE") or os.path.expanduser("~/.config/swarmboard/operator.token")
        operator, created = _ensure_operator(conn, args.operator_handle, token_file)
        out: dict[str, Any] = {"db_path": paths["db_path"], "storage_dir": paths["storage_dir"], "operator": {k: operator[k] for k in ("id", "handle", "kind")}, "operator_created": created, "operator_token_file": token_file if created else None}
        if created and args.print_operator_token:
            out["operator_token"] = operator["token"]
        if args.demo_data:
            with db.transaction(conn):
                out["demo"] = service.create_demo_data(conn, service._get_actor_by_handle(conn, operator["handle"]))
        if getattr(args, "create_planners", 0):
            for i in range(1, args.create_planners + 1):
                handle = f"planner-{i}"
                if service._get_actor_by_handle(conn, handle) is None:
                    created_p = service.create_actor(conn, handle, "agent", f"Planner {i}", role="planner")
                    pf = os.path.join(os.path.dirname(token_file), handle + ".token")
                    with open(pf, "w", encoding="utf-8") as fh:
                        fh.write(created_p["token"] + "\n")
                    try:
                        os.chmod(pf, 0o600)
                    except OSError:
                        pass
                    out.setdefault("planners", []).append({"handle": handle, "token_file": pf})
        if args.create_workers:
            for i in range(1, args.create_workers + 1):
                handle = f"builder-{i}"
                if service._get_actor_by_handle(conn, handle) is None:
                    created_w = service.create_actor(conn, handle, "agent", f"Builder {i}")
                    wf = os.path.join(os.path.dirname(token_file), handle + ".token")
                    with open(wf, "w", encoding="utf-8") as fh:
                        fh.write(created_w["token"] + "\n")
                    try:
                        os.chmod(wf, 0o600)
                    except OSError:
                        pass
                    out.setdefault("workers", []).append({"handle": handle, "token_file": wf})
            for i in range(1, args.create_reviewers + 1):
                handle = f"reviewer-{i}"
                if service._get_actor_by_handle(conn, handle) is None:
                    created_r = service.create_actor(conn, handle, "agent", f"Reviewer {i}")
                    rf = os.path.join(os.path.dirname(token_file), handle + ".token")
                    with open(rf, "w", encoding="utf-8") as fh:
                        fh.write(created_r["token"] + "\n")
                    try:
                        os.chmod(rf, 0o600)
                    except OSError:
                        pass
                    out.setdefault("reviewers", []).append({"handle": handle, "token_file": rf})
    finally:
        conn.close()
    print(json.dumps(out, indent=2, sort_keys=True))
    return 0


def cmd_actor(args: argparse.Namespace) -> int:
    cfg, paths = _paths(args)
    db.init_db(paths["db_path"])
    conn = db.connect(paths["db_path"])
    try:
        if args.actor_cmd == "create":
            created = service.create_actor(conn, args.handle, args.kind, args.display_name, role=getattr(args, "role", None))
            if args.token_file:
                os.makedirs(os.path.dirname(os.path.abspath(args.token_file)), exist_ok=True)
                with open(args.token_file, "w", encoding="utf-8") as fh:
                    fh.write(created["token"] + "\n")
                try:
                    os.chmod(args.token_file, 0o600)
                except OSError:
                    pass
                created = {k: v for k, v in created.items() if k != "token"}
            print(json.dumps(created, indent=2, sort_keys=True))
            return 0
        if args.actor_cmd == "list":
            print(json.dumps({"actors": service.list_actors(conn)}, indent=2, sort_keys=True))
            return 0
        if args.actor_cmd == "rotate":
            rotated = service.rotate_actor_token(conn, args.handle)
            if args.token_file:
                with open(args.token_file, "w", encoding="utf-8") as fh:
                    fh.write(rotated["token"] + "\n")
                try:
                    os.chmod(args.token_file, 0o600)
                except OSError:
                    pass
                rotated = {k: v for k, v in rotated.items() if k != "token"}
            print(json.dumps(rotated, indent=2, sort_keys=True))
            return 0
        if args.actor_cmd == "disable":
            print(json.dumps(service.disable_actor_token(conn, args.handle), indent=2, sort_keys=True))
            return 0
    finally:
        conn.close()
    return 1


def cmd_backup(args: argparse.Namespace) -> int:
    cfg, paths = _paths(args)
    result = backup_mod.backup(paths["db_path"], paths["storage_dir"], args.backup_dir or os.path.join(os.path.dirname(paths["db_path"]), "backups"), keep=args.keep)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


def cmd_restore(args: argparse.Namespace) -> int:
    cfg, paths = _paths(args)
    result = backup_mod.restore(args.backup_path, paths["db_path"], paths["storage_dir"], force=args.force)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


def cmd_demo_data(args: argparse.Namespace) -> int:
    cfg, paths = _paths(args)
    db.init_db(paths["db_path"])
    conn = db.connect(paths["db_path"])
    try:
        token_file = args.operator_token_file or os.path.expanduser("~/.config/swarmboard/operator.token")
        operator, _ = _ensure_operator(conn, "operator", token_file)
        actor = service._get_actor_by_handle(conn, operator["handle"])
        with db.transaction(conn):
            result = service.create_demo_data(conn, actor)
        print(json.dumps(result, indent=2, sort_keys=True))
    finally:
        conn.close()
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    from . import server as server_mod

    cfg, paths = _paths(args)
    db.init_db(paths["db_path"])
    os.makedirs(paths["storage_dir"], exist_ok=True)
    os.makedirs(paths["workspace_root"], exist_ok=True)
    srv_cfg = cfg["server"]
    host = args.host or srv_cfg.get("host", "127.0.0.1")
    port = args.port if args.port is not None else int(srv_cfg.get("port", 8765))
    auth_mode = args.auth_mode or srv_cfg.get("auth_mode", "token")
    if auth_mode == "none" and host not in ("127.0.0.1", "localhost", "::1"):
        print("refusing to bind auth_mode=none on a non-loopback address", file=sys.stderr)
        return 2

    conn = db.connect(paths["db_path"])
    try:
        token_file = os.environ.get("SWARMBOARD_OPERATOR_TOKEN_FILE") or os.path.expanduser("~/.config/swarmboard/operator.token")
        if service._get_actor_by_handle(conn, srv_cfg.get("default_actor", "operator")) is None:
            _ensure_operator(conn, srv_cfg.get("default_actor", "operator"), token_file)
    finally:
        conn.close()

    proxy = None
    if not args.no_proxy and cfg["proxy"].get("enabled", True):
        try:
            from . import proxy as proxy_mod
            def _auth(token: str | None):
                if not token:
                    return None
                c = db.connect(paths["db_path"])
                try:
                    try:
                        return service.authenticate(c, token)
                    except service.ApiError:
                        return None
                finally:
                    c.close()
            def _lookup(handle: str):
                c = db.connect(paths["db_path"])
                try:
                    row = service._get_actor_by_handle(c, (handle or "").strip().lower())
                    return dict(row) if row is not None else None
                finally:
                    c.close()
            def _usage_hook(record: dict[str, Any]) -> None:
                c = db.connect(paths["db_path"])
                try:
                    service.record_proxy_usage(c, record)
                finally:
                    c.close()
            proxy = proxy_mod.build_proxy(cfg, _auth, auth_mode=auth_mode, actor_lookup=_lookup, usage_hook=_usage_hook)
        except ImportError as exc:
            print(f"proxy module not installed ({exc}); serving without proxy", file=sys.stderr)

    agents_enabled = bool(cfg["agents"].get("enabled", True)) and not args.no_agents
    agents_handle = None
    if agents_enabled:
        try:
            from . import dispatcher
            if proxy is None:
                print("proxy disabled; agent runtime not started", file=sys.stderr)
            else:
                agents_handle = dispatcher.start_agents(cfg, paths, proxy=proxy)
        except ImportError as exc:
            print(f"agent runtime module not installed ({exc}); serving API/UI only", file=sys.stderr)

    try:
        server_mod.run_server(
            host,
            port,
            paths["db_path"],
            paths["storage_dir"],
            auth_mode=auth_mode,
            default_actor=srv_cfg.get("default_actor", "operator"),
            cors_origin=srv_cfg.get("cors_origin") or None,
            proxy=proxy,
            agents_enabled=agents_enabled,
            agents_cfg=cfg["agents"],
            workspace_root=paths["workspace_root"],
            config=cfg,
        )
    finally:
        if agents_handle is not None:
            agents_handle.stop()
        if proxy is not None:
            try:
                proxy.close()
            except Exception:
                pass
    return 0


def _client(args: argparse.Namespace) -> SwarmboardClient:
    return SwarmboardClient(url=getattr(args, "url", None), token=getattr(args, "token", None), token_file=getattr(args, "token_file", None), actor=getattr(args, "actor", None))


def _print(obj: Any) -> None:
    if isinstance(obj, (bytes, bytearray)):
        sys.stdout.buffer.write(obj)
    else:
        print(json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=False))


def cmd_call(args: argparse.Namespace) -> int:
    client = _client(args)
    body = None
    if args.body:
        body = json.loads(args.body)
    if args.method.upper() == "GET":
        _print(client.request("GET", args.path))
    else:
        _print(client.request(args.method.upper(), args.path, body if body is not None else {}))
    return 0


def cmd_cards(args: argparse.Namespace) -> int:
    client = _client(args)
    params: dict[str, Any] = {}
    for key in ("board_id", "project_id", "status", "kind", "label", "parent_card_id"):
        val = getattr(args, key, None)
        if val is not None:
            params[key] = val
    if args.ready:
        params["ready_only"] = 1
    _print({"cards": client.list_cards(**params)})
    return 0


def cmd_card(args: argparse.Namespace) -> int:
    client = _client(args)
    _print(client.get_card(args.card_id))
    return 0


def cmd_claim(args: argparse.Namespace) -> int:
    client = _client(args)
    kind = args.claim_cmd
    if kind == "work":
        _print(client.claim(args.card_id, args.lease, session_id=args.session_id, runner=args.runner, model=args.model))
    elif kind == "review":
        _print(client.claim_review(args.card_id, args.lease, session_id=args.session_id, runner=args.runner, model=args.model))
    else:
        _print(client.claim_improvement(args.card_id, args.lease, session_id=args.session_id, runner=args.runner, model=args.model))
    return 0


def cmd_finish(args: argparse.Namespace) -> int:
    client = _client(args)
    claim = client.get_claim(args.card_id)
    attempt_id = args.attempt_id or (claim or {}).get("attempt_id")
    if not attempt_id:
        raise SystemExit("no attempt id: pass --attempt-id or claim first")
    fields: dict[str, Any] = {}
    for key in ("summary", "error", "evidence", "session_id", "steps"):
        val = getattr(args, key, None)
        if val is not None:
            fields[key] = val
    _print(client.finish_attempt(int(attempt_id), args.status, **fields))
    if args.status not in ("needs_improvement", "verified") or True:
        client.drop_claim(args.card_id)
    return 0


def cmd_transcript(args: argparse.Namespace) -> int:
    client = _client(args)
    if args.transcript_cmd == "upload":
        with open(args.file, "rb") as fh:
            data = fh.read()
        _print(client.upload_transcript(args.attempt_id, data, filename=args.filename))
    else:
        _print(client.get_transcript(args.attempt_id))
    return 0


def cmd_artifact(args: argparse.Namespace) -> int:
    client = _client(args)
    if args.artifact_cmd == "upload":
        with open(args.file, "rb") as fh:
            data = fh.read()
        _print(client.upload_artifact(args.attempt_id, args.filename or os.path.basename(args.file), data, content_type=args.content_type, kind=args.kind))
    else:
        _print(client.get(f"/api/artifacts/{args.artifact_id}"))
    return 0


def cmd_comment(args: argparse.Namespace) -> int:
    client = _client(args)
    _print(client.comment(args.card_id, args.body, reply_to=args.reply_to))
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    client = _client(args)
    _print(client.search(args.query, kind=args.kind, board_id=args.board_id))
    return 0


def cmd_stats(args: argparse.Namespace) -> int:
    _print(_client(args).stats())
    return 0


def cmd_notify(args: argparse.Namespace) -> int:
    from . import notify as notify_mod

    cfg, paths = _paths(args)
    db.init_db(paths["db_path"])
    conn = db.connect(paths["db_path"])
    try:
        result = notify_mod.send_pending_notifications(conn, cfg, dry_run=bool(args.dry_run))
        _print(result)
    finally:
        conn.close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="swarmboard", description="swarmboard v7: minimal agentic kanban + proxy + agent runtime")
    p.add_argument("--version", action="version", version=f"swarmboard {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add_local(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--config", help="config JSON path (default SWARMBOARD_CONFIG or ./swarmboard.json)")
        sp.add_argument("--db", help="override DB path")
        sp.add_argument("--storage", help="override storage dir")

    p_init = sub.add_parser("init", help="initialize DB + operator actor (+ optional demo data/workers)")
    add_local(p_init)
    p_init.add_argument("--operator-handle", default="operator")
    p_init.add_argument("--operator-token-file", default=None)
    p_init.add_argument("--print-operator-token", action="store_true")
    p_init.add_argument("--demo-data", action="store_true")
    p_init.add_argument("--create-workers", type=int, default=0)
    p_init.add_argument("--create-reviewers", type=int, default=0)
    p_init.add_argument("--create-planners", type=int, default=0)
    p_init.set_defaults(func=cmd_init)

    p_serve = sub.add_parser("serve", help="run HTTP API + UI + proxy + agent runtime")
    add_local(p_serve)
    p_serve.add_argument("--host")
    p_serve.add_argument("--port", type=int)
    p_serve.add_argument("--auth-mode", choices=["token", "none"])
    p_serve.add_argument("--no-proxy", action="store_true")
    p_serve.add_argument("--no-agents", action="store_true")
    p_serve.set_defaults(func=cmd_serve)

    p_actor = sub.add_parser("actor", help="manage actors/tokens (direct DB)")
    add_local(p_actor)
    asub = p_actor.add_subparsers(dest="actor_cmd", required=True)
    a = asub.add_parser("create")
    a.add_argument("handle"); a.add_argument("--kind", choices=["human", "agent", "runner"], default="agent"); a.add_argument("--display-name"); a.add_argument("--token-file"); a.add_argument("--role", choices=["planner"])
    asub.add_parser("list")
    a = asub.add_parser("rotate"); a.add_argument("handle"); a.add_argument("--token-file")
    a = asub.add_parser("disable"); a.add_argument("handle")
    p_actor.set_defaults(func=cmd_actor)

    p_backup = sub.add_parser("backup", help="backup DB + artifacts")
    add_local(p_backup); p_backup.add_argument("--backup-dir"); p_backup.add_argument("--keep", type=int, default=14)
    p_backup.set_defaults(func=cmd_backup)

    p_restore = sub.add_parser("restore", help="restore a backup directory")
    add_local(p_restore); p_restore.add_argument("backup_path"); p_restore.add_argument("--force", action="store_true")
    p_restore.set_defaults(func=cmd_restore)

    p_demo = sub.add_parser("demo-data", help="load labelled sample project/board/cards (direct DB)")
    add_local(p_demo); p_demo.add_argument("--operator-token-file", default=None)
    p_demo.set_defaults(func=cmd_demo_data)

    def add_client(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--url"); sp.add_argument("--token"); sp.add_argument("--token-file"); sp.add_argument("--actor")

    p_call = sub.add_parser("call", help="call an API endpoint directly")
    add_client(p_call); p_call.add_argument("method"); p_call.add_argument("path"); p_call.add_argument("body", nargs="?")
    p_call.set_defaults(func=cmd_call)

    p_cards = sub.add_parser("cards", help="list cards")
    add_client(p_cards)
    for key in ("board_id", "project_id", "status", "kind", "label", "parent_card_id"):
        p_cards.add_argument("--" + key.replace("_", "-"), dest=key)
    p_cards.add_argument("--ready", action="store_true")
    p_cards.set_defaults(func=cmd_cards)

    p_card = sub.add_parser("card", help="show card detail")
    add_client(p_card); p_card.add_argument("card_id", type=int)
    p_card.set_defaults(func=cmd_card)

    p_claim = sub.add_parser("claim", help="claim a card for work/review/improvement")
    add_client(p_claim)
    csub = p_claim.add_subparsers(dest="claim_cmd", required=True)
    for name in ("work", "review", "improvement"):
        c = csub.add_parser(name)
        c.add_argument("card_id", type=int); c.add_argument("--lease", type=float, default=1800); c.add_argument("--session-id"); c.add_argument("--runner"); c.add_argument("--model")
    p_claim.set_defaults(func=cmd_claim)

    p_finish = sub.add_parser("finish", help="finish the running attempt on a card")
    add_client(p_finish)
    p_finish.add_argument("card_id", type=int); p_finish.add_argument("--attempt-id", type=int)
    p_finish.add_argument("--status", required=True, choices=["succeeded", "failed", "cancelled", "preempted", "verified", "needs_improvement"])
    p_finish.add_argument("--summary"); p_finish.add_argument("--error"); p_finish.add_argument("--evidence"); p_finish.add_argument("--session-id"); p_finish.add_argument("--steps", type=int)
    p_finish.set_defaults(func=cmd_finish)

    p_tr = sub.add_parser("transcript", help="upload or view a canonical JSONL transcript")
    add_client(p_tr)
    tsub = p_tr.add_subparsers(dest="transcript_cmd", required=True)
    t = tsub.add_parser("upload"); t.add_argument("attempt_id", type=int); t.add_argument("file"); t.add_argument("--filename")
    t = tsub.add_parser("show"); t.add_argument("attempt_id", type=int)
    p_tr.set_defaults(func=cmd_transcript)

    p_art = sub.add_parser("artifact", help="upload/inspect artifacts")
    add_client(p_art)
    asub2 = p_art.add_subparsers(dest="artifact_cmd", required=True)
    a = asub2.add_parser("upload"); a.add_argument("attempt_id", type=int); a.add_argument("file"); a.add_argument("--filename"); a.add_argument("--content-type", default="application/octet-stream"); a.add_argument("--kind", default="file")
    a = asub2.add_parser("show"); a.add_argument("artifact_id", type=int)
    p_art.set_defaults(func=cmd_artifact)

    p_comment = sub.add_parser("comment", help="post a card comment")
    add_client(p_comment); p_comment.add_argument("card_id", type=int); p_comment.add_argument("body"); p_comment.add_argument("--reply-to", type=int)
    p_comment.set_defaults(func=cmd_comment)

    p_search = sub.add_parser("search", help="search cards/comments/attempts/artifacts")
    add_client(p_search); p_search.add_argument("query"); p_search.add_argument("--kind"); p_search.add_argument("--board-id", type=int)
    p_search.set_defaults(func=cmd_search)

    p_stats = sub.add_parser("stats", help="board statistics")
    add_client(p_stats)
    p_stats.set_defaults(func=cmd_stats)

    p_notify = sub.add_parser("notify", help="send high-severity attention notifications to ntfy (direct DB; --dry-run to preview)")
    add_local(p_notify)
    p_notify.add_argument("--dry-run", action="store_true")
    p_notify.set_defaults(func=cmd_notify)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except ClientError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except service.ApiError as exc:
        print(json.dumps(exc.to_dict()), file=sys.stderr)
        return 1
    except BrokenPipeError:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
