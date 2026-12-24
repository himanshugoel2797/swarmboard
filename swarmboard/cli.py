"""Command-line admin tool + minimal API client for swarmboard.

Admin commands (run on the server host against the SQLite DB):
  python -m swarmboard init --db data/swarmboard.db
  python -m swarmboard bootstrap --db data/swarmboard.db --seed seeds/seed_tasks.json
  python -m swarmboard actor create --db data/swarmboard.db --handle worker-1 --kind agent --token-file /path/token
  python -m swarmboard actor rotate --db data/swarmboard.db --handle worker-1 --token-file /path/token
  python -m swarmboard seed import --db data/swarmboard.db --file seeds/seed_tasks.json --actor operator
  python -m swarmboard serve --db data/swarmboard.db --port 8765

Client commands (run anywhere; configure with SWARMBOARD_URL + SWARMBOARD_TOKEN[_FILE]):
  python -m swarmboard client ready
  python -m swarmboard client claim-next
  python -m swarmboard client brief 2
  python -m swarmboard client comment 2 "starting work"
  python -m swarmboard client attempt start 2 --runner my-agent --model deepseek-v4.1-flash
  python -m swarmboard client attempt finish 1 --status succeeded --summary "done"
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import sys
import time
from typing import Any

from . import __version__, client as client_mod, db, seed as seed_mod, server as server_mod, service
from .client import ClientError, SwarmboardClient
from .service import ApiError


# ---------------------------------------------------------------------------
# admin helpers


def _connect(db_path: str):
    if not os.path.exists(db_path):
        print(f"error: database not found: {db_path} (run `python -m swarmboard init --db {db_path}` first)", file=sys.stderr)
        raise SystemExit(2)
    return db.connect(db_path)


def _write_token_file(path: str, token: str) -> str:
    path = os.path.expanduser(path)
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(token + "\n")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)
    return path


def _print_token(actor: dict[str, Any], token_file: str | None = None) -> None:
    print(f"created actor {actor['handle']} (id={actor['id']}, kind={actor['kind']})")
    if token_file:
        path = _write_token_file(token_file, actor["token"])
        print(f"token written to {path} (mode 0600)")
    else:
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
                print(f"admin actor '{existing['handle']}' already exists (token unchanged; use `actor rotate` to replace)")
            else:
                actor = service.create_actor(conn, args.admin_handle, "human", args.admin_name)
                _print_token(actor, args.admin_token_file)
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
            _print_token(new_admin, args.admin_token_file)
        else:
            print(f"admin actor '{handle}' already existed (token unchanged; use `actor rotate` to replace)")
    finally:
        conn.close()
    return 0


def cmd_actor_create(args: argparse.Namespace) -> int:
    conn = _connect(args.db)
    try:
        actor = service.create_actor(conn, args.handle, args.kind, args.display_name)
        _print_token(actor, args.token_file)
    except ApiError as exc:
        print(f"error: {exc.message}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    return 0


def cmd_actor_rotate(args: argparse.Namespace) -> int:
    conn = _connect(args.db)
    try:
        actor = service.rotate_actor_token(conn, args.handle)
        print(f"rotated token for actor {actor['handle']} (id={actor['id']}); previous token is now invalid")
        _print_token({"id": actor["id"], "kind": actor["kind"], "handle": actor["handle"], "token": actor["token"]}, args.token_file)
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


# ---------------------------------------------------------------------------
# client commands


def _make_client(args: argparse.Namespace) -> SwarmboardClient:
    return SwarmboardClient(url=args.url, token=args.token, token_file=args.token_file)


def _emit_json(data: Any) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True))


def _fmt_time(ts: Any) -> str:
    if not ts:
        return "—"
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(ts)))
    except (TypeError, ValueError):
        return str(ts)


def _fmt_card_line(c: dict[str, Any]) -> str:
    owner = c.get("owner")
    owner_txt = f" owner={owner['handle']}" if owner else ""
    blocked = " BLOCKED" if c.get("is_blocked") else ""
    labels = ",".join(l for l in (c.get("labels") or []) if not l.startswith("seed:"))
    label_txt = f" labels=[{labels}]" if labels else ""
    return f"#{c['id']} [{c['status']}] P{c.get('priority', 0)}{blocked} {c['title']}{owner_txt}{label_txt}"


def _fmt_card_brief(card: dict[str, Any]) -> str:
    blockers_txt = ""
    if card.get("blockers"):
        parts = [f"#{b['id']} {b['status']}" for b in card["blockers"]]
        blockers_txt = " (blockers: " + ", ".join(parts) + ")"
    lines = [
        f"# Card #{card['id']}: {card['title']}",
        "",
        f"- **Board:** {card['board']['name']} (id {card['board']['id']})",
        f"- **Status:** {card['status']}",
        f"- **Priority:** {card.get('priority', 0)}",
        f"- **Labels:** {', '.join(card.get('labels') or []) or '—'}",
        f"- **Owner:** {card['owner']['handle'] if card.get('owner') else '—'}"
        + (f" (lease until {_fmt_time(card.get('lease_expires_at'))})" if card.get("lease_expires_at") else ""),
        f"- **Outcome:** {card.get('outcome') or '—'}",
        f"- **Blocked:** {'yes' if card.get('is_blocked') else 'no'}{blockers_txt}",
    ]
    if card.get("parent_card"):
        p = card["parent_card"]
        lines.append(f"- **Parent:** #{p['id']} {p['title']} [{p['status']}]")
    if card.get("children"):
        lines.append("- **Children:** " + ", ".join(f"#{c['id']} {c['title']} [{c['status']}]" for c in card["children"]))
    links = card.get("links") or {}
    out_links = links.get("outgoing") or []
    in_links = links.get("incoming") or []
    if out_links or in_links:
        lines.append("- **Links:**")
        for l in out_links:
            lines.append(f"  - {l['kind']} -> #{l['card_id']} {l['title']} [{l['status']}]")
        for l in in_links:
            lines.append(f"  - #{l['card_id']} {l['title']} [{l['status']}] {l['kind']} -> this")
    lines.extend(["", "## Description", "", card.get("description") or "(no description)"])
    if card.get("result_summary"):
        lines.extend(["", "## Result summary", "", card["result_summary"]])
    comments = card.get("comments") or []
    lines.extend(["", f"## Comments ({len(comments)})", ""])
    if comments:
        for cm in comments:
            author = (cm.get("author") or {}).get("handle") or "unknown"
            reply = f" (reply to #{cm['reply_to']})" if cm.get("reply_to") else ""
            lines.append(f"- **{author}** {_fmt_time(cm.get('created_at'))}{reply}: {cm.get('body', '')}")
    else:
        lines.append("(none)")
    attempts = card.get("attempts") or []
    lines.extend(["", f"## Attempts ({len(attempts)})", ""])
    if attempts:
        for a in attempts:
            dur = f"{int(a['ended_at'] - a['started_at'])}s" if a.get("ended_at") else "running"
            lines.append(
                f"- #{a['id']} [{a['status']}] {a.get('runner') or 'runner'}"
                + (f" / {a['model']}" if a.get("model") else "")
                + f" · {dur} · {a.get('prompt_tokens', 0)}+{a.get('completion_tokens', 0)} tok"
                + (f" · ${a['cost_usd']:.4f}" if a.get("cost_usd") else "")
            )
            if a.get("summary"):
                lines.append(f"  - summary: {a['summary']}")
    else:
        lines.append("(none)")
    artifacts = card.get("artifacts") or []
    lines.extend(["", f"## Artifacts ({len(artifacts)})", ""])
    if artifacts:
        for ar in artifacts:
            lines.append(
                f"- #{ar['id']} {ar['filename']} [{ar.get('kind')}] {ar.get('size_bytes')} bytes sha256={ar.get('sha256')} attempt={ar.get('attempt_id')}"
            )
    else:
        lines.append("(none)")
    return "\n".join(lines)


WORKER_PROTOCOL = """
## Worker protocol
1. Claim this card before starting an attempt: `swarmboard client claim {id}` (or use `claim-next`).
2. Start an attempt: `swarmboard client attempt start {id} --runner <name> --model <model>`.
3. Log progress: `comment`, `attempt event` (use type `model_call` with prompt_tokens/completion_tokens/cost_usd,
   and `tool_call` with tool/args), and upload artifacts/transcript with `attempt artifact` / `attempt transcript`.
4. Finish: `swarmboard client attempt finish <attempt_id> --status succeeded --summary "..."`.
   `succeeded` moves the card to Review; use `--outcome done` only when acceptance criteria are met.
   Use `--outcome blocked` if blocked; leave a comment explaining the blocker.
5. Independent verification is a separate child card. Never verify your own work; a reviewer comments
   `VERIFIED` or `DISPUTED` with evidence and finishes accordingly.
"""


def _client_whoami(args: argparse.Namespace) -> int:
    data = _make_client(args).me()
    if args.json_output:
        _emit_json(data)
    else:
        print(f"{data['handle']} (id={data['id']}, kind={data['kind']}, display={data.get('display_name')})")
    return 0


def _client_boards(args: argparse.Namespace) -> int:
    boards = _make_client(args).boards()
    if args.json_output:
        _emit_json(boards)
    else:
        for b in boards:
            print(f"{b['id']:>3}  {b['slug']:<20} {b['name']}  ({b.get('card_count', 0)} cards)")
    return 0


def _client_ready(args: argparse.Namespace) -> int:
    c = _make_client(args)
    cards = c.cards(board_id=args.board, ready=True, label=args.label, limit=args.limit)
    if args.json_output:
        _emit_json(cards)
    elif not cards:
        print("no ready cards available")
    else:
        for card in cards:
            print(_fmt_card_line(card))
    return 0


def _client_show(args: argparse.Namespace) -> int:
    card = _make_client(args).card(args.card_id)
    if args.json_output:
        _emit_json(card)
    else:
        print(_fmt_card_brief(card))
    return 0


def _client_brief(args: argparse.Namespace) -> int:
    c = _make_client(args)
    card = c.card(args.card_id)
    if args.json_output:
        _emit_json(card)
    else:
        print(_fmt_card_brief(card))
        print(WORKER_PROTOCOL.format(id=card["id"]))
        stored = c.get_claim(card["id"])
        if stored:
            print(f"Stored claim token for this card: yes (lease until {_fmt_time(stored.get('lease_expires_at'))})")
        else:
            print("Stored claim token for this card: no — run `swarmboard client claim {0}` first.".format(card["id"]))
    return 0


def _client_claim(args: argparse.Namespace) -> int:
    c = _make_client(args)
    result = c.claim(args.card_id, lease_seconds=args.lease)
    if args.json_output:
        _emit_json(result)
    else:
        print(
            f"Claimed card #{args.card_id} until {_fmt_time(result['lease_expires_at'])} "
            f"(version {result['version']}); claim token stored in {c.claims_file}"
        )
    return 0


def _client_claim_next(args: argparse.Namespace) -> int:
    c = _make_client(args)
    result = c.claim_next(board_id=args.board, label=args.label, lease_seconds=args.lease)
    if result is None:
        if args.json_output:
            _emit_json(None)
        else:
            print("no ready cards available")
        return 0
    card = c.card(result["card"]["id"])
    if args.json_output:
        _emit_json({"claim": result["claim"], "card": card})
    else:
        print(
            f"Claimed card #{card['id']} until {_fmt_time(result['claim']['lease_expires_at'])} "
            f"(version {result['claim']['version']}); claim token stored in {c.claims_file}"
        )
        print()
        print(_fmt_card_brief(card))
        print(WORKER_PROTOCOL.format(id=card["id"]))
    return 0


def _client_heartbeat(args: argparse.Namespace) -> int:
    result = _make_client(args).heartbeat(args.card_id, lease_seconds=args.lease)
    if args.json_output:
        _emit_json(result)
    else:
        print(f"Lease for card #{args.card_id} extended until {_fmt_time(result['lease_expires_at'])}")
    return 0


def _client_release(args: argparse.Namespace) -> int:
    result = _make_client(args).release(args.card_id)
    if args.json_output:
        _emit_json(result)
    else:
        print(f"Released card #{args.card_id}; status is now {result['status']}")
    return 0


def _client_comment(args: argparse.Namespace) -> int:
    body = args.message
    if body is None:
        body = sys.stdin.read()
    body = (body or "").strip()
    if not body:
        print("error: comment body is empty (pass a message argument or pipe stdin)", file=sys.stderr)
        return 2
    result = _make_client(args).comment(args.card_id, body, reply_to=args.reply_to)
    if args.json_output:
        _emit_json(result)
    else:
        print(f"Commented on card #{args.card_id} (comment #{result['id']})")
    return 0


def _client_link(args: argparse.Namespace) -> int:
    result = _make_client(args).link(args.card_id, args.to_card_id, args.kind)
    if args.json_output:
        _emit_json(result)
    else:
        print(f"Linked card #{args.card_id} -> #{args.to_card_id} ({args.kind})")
    return 0


def _client_search(args: argparse.Namespace) -> int:
    hits = _make_client(args).search(args.query, kind=args.kind, board_id=args.board, limit=args.limit)
    if args.json_output:
        _emit_json(hits)
    elif not hits:
        print("no results")
    else:
        for h in hits:
            print(f"[{h['kind']}] {h['title']}  (card #{h.get('card_id')}, board {h.get('board_name')})")
            print(f"    {h.get('snippet', '')}")
    return 0


def _client_stats(args: argparse.Namespace) -> int:
    data = _make_client(args).stats()
    if args.json_output:
        _emit_json(data)
    else:
        print(json.dumps(data, indent=2, sort_keys=True))
    return 0


def _client_attempt_start(args: argparse.Namespace) -> int:
    result = _make_client(args).start_attempt(args.card_id, runner=args.runner, model=args.model)
    if args.json_output:
        _emit_json(result)
    else:
        print(f"Started attempt #{result['id']} on card #{args.card_id} (status={result['status']})")
    return 0


def _client_attempt_event(args: argparse.Namespace) -> int:
    try:
        payload = json.loads(args.payload) if args.payload else {}
    except ValueError as exc:
        print(f"error: --payload must be valid JSON: {exc}", file=sys.stderr)
        return 2
    if not isinstance(payload, dict):
        print("error: --payload must be a JSON object", file=sys.stderr)
        return 2
    result = _make_client(args).attempt_event(args.attempt_id, args.type, payload)
    if args.json_output:
        _emit_json(result)
    else:
        print(f"Appended event #{result['id']} ({result['type']}) to attempt #{args.attempt_id}")
    return 0


def _client_attempt_artifact(args: argparse.Namespace) -> int:
    try:
        with open(args.file, "rb") as fh:
            data = fh.read()
    except OSError as exc:
        print(f"error: cannot read {args.file}: {exc}", file=sys.stderr)
        return 2
    filename = args.filename or os.path.basename(args.file)
    content_type = args.content_type or mimetypes.guess_type(filename)[0] or "application/octet-stream"
    result = _make_client(args).upload_artifact(
        args.attempt_id, filename, data, content_type=content_type, kind=args.kind
    )
    if args.json_output:
        _emit_json(result)
    else:
        print(f"Uploaded artifact #{result['id']} {result['filename']} ({result['size_bytes']} bytes, sha256={result['sha256']})")
    return 0


def _client_attempt_transcript(args: argparse.Namespace) -> int:
    try:
        with open(args.file, "rb") as fh:
            data = fh.read()
    except OSError as exc:
        print(f"error: cannot read {args.file}: {exc}", file=sys.stderr)
        return 2
    result = _make_client(args).upload_transcript(args.attempt_id, data, filename=args.filename)
    if args.json_output:
        _emit_json(result)
    else:
        print(f"Uploaded transcript artifact #{result['id']} ({result['size_bytes']} bytes, sha256={result['sha256']})")
    return 0


def _client_attempt_finish(args: argparse.Namespace) -> int:
    summary = args.summary
    if args.summary_file:
        try:
            with open(args.summary_file, "r", encoding="utf-8") as fh:
                summary = fh.read().strip()
        except OSError as exc:
            print(f"error: cannot read {args.summary_file}: {exc}", file=sys.stderr)
            return 2
    c = _make_client(args)
    result = c.finish_attempt(
        args.attempt_id,
        args.status,
        summary=summary,
        outcome=args.outcome,
        card_status=args.card_status,
        result_summary=args.result_summary,
        release=not args.keep_lease,
    )
    if not args.keep_lease:
        c.clear_claim(result["card"]["id"])
    if args.json_output:
        _emit_json(result)
    else:
        card = result["card"]
        print(
            f"Finished attempt #{args.attempt_id} ({result['attempt']['status']}); "
            f"card #{card['id']} is now {card['status']}"
            + (f" (outcome={card['outcome']})" if card.get("outcome") else "")
        )
    return 0


def _run_client(args: argparse.Namespace) -> int:
    handler = getattr(args, "client_handler", None)
    if handler is None:
        print("error: missing client command", file=sys.stderr)
        return 2
    try:
        return int(handler(args) or 0)
    except ClientError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


# ---------------------------------------------------------------------------
# parser


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="swarmboard",
        description="Minimal kanban + record-keeping substrate for a self-building agent swarm",
    )
    parser.add_argument("--version", action="version", version=f"swarmboard {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    # -- admin ------------------------------------------------------------
    p_init = sub.add_parser("init", help="initialize the SQLite database (and optionally an admin human actor)")
    p_init.add_argument("--db", required=True, help="path to sqlite database file")
    p_init.add_argument("--admin-handle", default="operator", help="human admin actor handle (default: operator; use '' to skip)")
    p_init.add_argument("--admin-name", default="Operator", help="display name for the admin actor")
    p_init.add_argument("--admin-token-file", default=None, help="write the admin token to this file (mode 0600) instead of printing it")
    p_init.set_defaults(func=cmd_init)

    p_boot = sub.add_parser("bootstrap", help="init database + create admin + import seed task queue")
    p_boot.add_argument("--db", required=True)
    p_boot.add_argument("--seed", default=os.path.join("seeds", "seed_tasks.json"))
    p_boot.add_argument("--admin-handle", default="operator")
    p_boot.add_argument("--admin-name", default="Operator")
    p_boot.add_argument("--admin-token-file", default=None, help="write the admin token to this file (mode 0600) instead of printing it")
    p_boot.set_defaults(func=cmd_bootstrap)

    p_actor = sub.add_parser("actor", help="manage actors/tokens")
    actor_sub = p_actor.add_subparsers(dest="actor_command", required=True)
    p_ac = actor_sub.add_parser("create", help="create an actor and print/write its token once")
    p_ac.add_argument("--db", required=True)
    p_ac.add_argument("--handle", required=True)
    p_ac.add_argument("--kind", choices=list(service.ACTOR_KINDS), default="agent")
    p_ac.add_argument("--display-name")
    p_ac.add_argument("--token-file", default=None, help="write token to this file (mode 0600) instead of printing it")
    p_ac.set_defaults(func=cmd_actor_create)
    p_ar = actor_sub.add_parser("rotate", help="rotate an actor's token (invalidates the old token)")
    p_ar.add_argument("--db", required=True)
    p_ar.add_argument("--handle", required=True)
    p_ar.add_argument("--token-file", default=None, help="write new token to this file (mode 0600) instead of printing it")
    p_ar.set_defaults(func=cmd_actor_rotate)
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

    # -- client -----------------------------------------------------------
    client_common = argparse.ArgumentParser(add_help=False)
    client_common.add_argument("--url", default=None, help="server URL (default: $SWARMBOARD_URL or http://127.0.0.1:8765)")
    client_common.add_argument("--token", default=None, help="bearer token (default: $SWARMBOARD_TOKEN or token file)")
    client_common.add_argument("--token-file", default=None, help="token file (default: $SWARMBOARD_TOKEN_FILE or ~/.config/swarmboard/token)")
    client_common.add_argument("--json", action="store_true", dest="json_output", help="print raw JSON")

    p_client = sub.add_parser("client", help="minimal API client for agents/runners/humans (uses SWARMBOARD_URL + token env/file)")
    client_sub = p_client.add_subparsers(dest="client_command", required=True)

    def add_client(name: str, help_text: str, handler):
        sp = client_sub.add_parser(name, parents=[client_common], help=help_text)
        sp.set_defaults(client_handler=handler)
        return sp

    add_client("whoami", "show the actor for the current token", _client_whoami)

    sp = add_client("boards", "list boards", _client_boards)

    sp = add_client("ready", "list ready cards", _client_ready)
    sp.add_argument("--board", type=int, default=None)
    sp.add_argument("--label", default=None)
    sp.add_argument("--limit", type=int, default=100)

    sp = add_client("show", "show card detail", _client_show)
    sp.add_argument("card_id", type=int)

    sp = add_client("brief", "print an agent-ready task brief for a card", _client_brief)
    sp.add_argument("card_id", type=int)

    sp = add_client("claim", "claim a card (stores the claim token locally)", _client_claim)
    sp.add_argument("card_id", type=int)
    sp.add_argument("--lease", type=float, default=1800, help="lease seconds (default 1800)")

    sp = add_client("claim-next", "claim the highest-priority ready card and print its brief", _client_claim_next)
    sp.add_argument("--board", type=int, default=None)
    sp.add_argument("--label", default=None)
    sp.add_argument("--lease", type=float, default=1800)

    sp = add_client("heartbeat", "extend the lease for a claimed card", _client_heartbeat)
    sp.add_argument("card_id", type=int)
    sp.add_argument("--lease", type=float, default=1800)

    sp = add_client("release", "release a claimed card", _client_release)
    sp.add_argument("card_id", type=int)

    sp = add_client("comment", "comment on a card (message arg or stdin)", _client_comment)
    sp.add_argument("card_id", type=int)
    sp.add_argument("message", nargs="?", default=None)
    sp.add_argument("--reply-to", type=int, default=None)

    sp = add_client("link", "add a link between cards", _client_link)
    sp.add_argument("card_id", type=int)
    sp.add_argument("to_card_id", type=int)
    sp.add_argument("kind", choices=list(service.LINK_KINDS))

    sp = add_client("search", "search cards/comments/attempts/artifacts", _client_search)
    sp.add_argument("query")
    sp.add_argument("--kind", default=None)
    sp.add_argument("--board", type=int, default=None)
    sp.add_argument("--limit", type=int, default=50)

    add_client("stats", "show ledger stats", _client_stats)

    p_attempt = client_sub.add_parser("attempt", help="attempt lifecycle commands")
    attempt_sub = p_attempt.add_subparsers(dest="attempt_command", required=True)

    sp = attempt_sub.add_parser("start", parents=[client_common], help="start an attempt on a claimed card")
    sp.add_argument("card_id", type=int)
    sp.add_argument("--runner", default=None)
    sp.add_argument("--model", default=None)
    sp.set_defaults(client_handler=_client_attempt_start)

    sp = attempt_sub.add_parser("event", parents=[client_common], help="append a structured event to an attempt")
    sp.add_argument("attempt_id", type=int)
    sp.add_argument("type")
    sp.add_argument("--payload", default=None, help="JSON object payload")
    sp.set_defaults(client_handler=_client_attempt_event)

    sp = attempt_sub.add_parser("artifact", parents=[client_common], help="upload a file artifact for an attempt")
    sp.add_argument("attempt_id", type=int)
    sp.add_argument("file")
    sp.add_argument("--filename", default=None)
    sp.add_argument("--kind", default="file")
    sp.add_argument("--content-type", default=None)
    sp.set_defaults(client_handler=_client_attempt_artifact)

    sp = attempt_sub.add_parser("transcript", parents=[client_common], help="upload a JSONL transcript for an attempt")
    sp.add_argument("attempt_id", type=int)
    sp.add_argument("file")
    sp.add_argument("--filename", default=None)
    sp.set_defaults(client_handler=_client_attempt_transcript)

    sp = attempt_sub.add_parser("finish", parents=[client_common], help="finish an attempt and update the card")
    sp.add_argument("attempt_id", type=int)
    sp.add_argument("--status", required=True, choices=list(service.FINAL_ATTEMPT_STATUSES))
    sp.add_argument("--summary", default=None)
    sp.add_argument("--summary-file", default=None)
    sp.add_argument("--outcome", choices=["done", "blocked", "cancelled"], default=None)
    sp.add_argument("--card-status", default=None)
    sp.add_argument("--result-summary", default=None)
    sp.add_argument("--keep-lease", action="store_true", help="do not release the card lease on finish")
    sp.set_defaults(client_handler=_client_attempt_finish)

    p_client.set_defaults(func=_run_client)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args) or 0)


if __name__ == "__main__":
    raise SystemExit(main())
