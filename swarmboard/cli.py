"""Command-line admin tool + API client + reference worker for swarmboard.

Admin commands (run on the server host against the SQLite DB):
  python -m swarmboard init --db data/swarmboard.db [--demo]
  python -m swarmboard bootstrap --db data/swarmboard.db --seed seeds/seed_tasks.json
  python -m swarmboard actor create --db data/swarmboard.db --handle worker-1 --kind agent --token-file /path/token
  python -m swarmboard actor rotate --db data/swarmboard.db --handle worker-1 --token-file /path/token
  python -m swarmboard actor disable --db data/swarmboard.db --handle worker-1
  python -m swarmboard seed import --db data/swarmboard.db --file seeds/seed_tasks.json --actor operator
  python -m swarmboard serve --db data/swarmboard.db --auth none --host 127.0.0.1 --port 8765
  python -m swarmboard backup --db ... --storage ... --backup-dir ...
  python -m swarmboard restore --backup PATH --db ... --storage ...

Client/worker commands (run anywhere; configure with SWARMBOARD_URL + SWARMBOARD_ACTOR or token):
  python -m swarmboard demo
  python -m swarmboard worker --exec mock
  python -m swarmboard client ready
  python -m swarmboard client claim-next
  python -m swarmboard client verify <card_id> --result verified --evidence "..."
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import shutil
import signal
import sys
import tempfile
import threading
import time
from typing import Any

from . import __version__, backup as backup_mod, client as client_mod, db, dispatcher as dispatcher_mod, gateway as gateway_mod, monitoring as monitoring_mod, planner as planner_mod, retrieval as retrieval_mod, seed as seed_mod, server as server_mod, service, worker as worker_mod
from .client import ClientError, SwarmboardClient
from .formatting import WORKER_PROTOCOL, fmt_card_brief, fmt_card_line, fmt_duration, fmt_time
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


def _ensure_demo_content(conn, actor_row) -> dict[str, Any]:
    for handle, kind, display in (("demo-worker", "agent", "Demo Worker"), ("demo-reviewer", "agent", "Demo Reviewer")):
        if service._get_actor_by_handle(conn, handle) is None:
            service.create_actor(conn, handle, kind, display)
    row = conn.execute("SELECT * FROM boards WHERE slug='demo'").fetchone()
    if row is None:
        board = service.create_board(
            conn,
            actor_row,
            name="Demo",
            slug="demo",
            description="Demo board created by `swarmboard init --demo`.",
        )
        board_id = int(board["id"])
    else:
        board_id = int(row["id"])
    existing = conn.execute(
        "SELECT * FROM cards WHERE board_id=? AND title LIKE 'Try swarmboard:%' ORDER BY id LIMIT 1", (board_id,)
    ).fetchone()
    if existing is not None:
        return {"board_id": board_id, "card_id": int(existing["id"]), "created": False}
    description = (
        "This is a demo card for a fresh swarmboard install.\n\n"
        "## Try it\n"
        "1. Run `python -m swarmboard worker --exec mock` (or `python -m swarmboard demo` for a full ephemeral demo).\n"
        "2. The worker claims this card, starts an attempt, records a transcript/artifact, and finishes -> **Review**.\n"
        "3. A different actor verifies it: `python -m swarmboard client verify <card_id> --result verified --evidence \"...\"` -> **Done**.\n\n"
        "## Acceptance criteria\n"
        "- A worker attempt completes and the card reaches Review.\n"
        "- A different actor verifies it and the card reaches Done.\n"
    )
    card = service.create_card(
        conn,
        actor_row,
        board_id,
        title="Try swarmboard: claim this card and run a worker",
        description=description,
        status="Ready",
        labels=["demo"],
    )
    return {"board_id": board_id, "card_id": int(card["id"]), "created": True}


def cmd_init(args: argparse.Namespace) -> int:
    db.init_db(args.db)
    print(f"initialized database: {args.db}")
    admin_row = None
    new_admin = None
    conn = db.connect(args.db)
    try:
        if args.admin_handle:
            existing = service._get_actor_by_handle(conn, args.admin_handle.lower())
            if existing is not None:
                admin_row = existing
                print(f"admin actor '{existing['handle']}' already exists (token unchanged; use `actor rotate` to replace)")
            else:
                new_admin = service.create_actor(conn, args.admin_handle, "human", args.admin_name)
                admin_row = service._get_actor_by_handle(conn, args.admin_handle.lower())
                _print_token(new_admin, args.admin_token_file)
        if args.demo:
            if admin_row is None:
                print("error: --demo needs an admin actor (do not pass --admin-handle '')", file=sys.stderr)
                return 1
            demo = _ensure_demo_content(conn, admin_row)
            print(
                f"demo board ready: board id {demo['board_id']}, card #{demo['card_id']} "
                f"({'created' if demo['created'] else 'already exists'})"
            )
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
            "created={created_main} skipped={skipped_main}".format(**summary)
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


def cmd_actor_disable(args: argparse.Namespace) -> int:
    conn = _connect(args.db)
    try:
        actor = service.disable_actor_token(conn, args.handle)
        print(f"disabled token for actor {actor['handle']} (id={actor['id']}); existing token can no longer authenticate")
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
            "created={created_main} skipped={skipped_main}".format(**summary)
        )
    except (ApiError, ValueError, OSError) as exc:
        msg = exc.message if isinstance(exc, ApiError) else str(exc)
        print(f"error: {msg}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    return 0


def cmd_reindex(args: argparse.Namespace) -> int:
    conn = _connect(args.db)
    try:
        counts = service.reindex_fts(conn)
        print("reindexed FTS: " + " ".join(f"{k}={v}" for k, v in counts.items()))
    except (ApiError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    return 0


def cmd_retrieval_rebuild(args: argparse.Namespace) -> int:
    conn = _connect(args.db)
    try:
        db.migrate(conn)
        result = retrieval_mod.reindex_retrieval(conn, backend=args.backend)
    except (ApiError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    if getattr(args, "json_output", False):
        _emit_json(result)
    else:
        src = " ".join(f"{k}={v}" for k, v in sorted((result.get("sources") or {}).items()))
        print(
            f"rebuilt retrieval index: chunks={result['chunks']} vectors={result['vectors']} "
            f"backend={result['backend']} dim={result['embed_dim']} sources=[{src}]"
        )
    return 0


def cmd_retrieval_status(args: argparse.Namespace) -> int:
    conn = _connect(args.db)
    try:
        db.migrate(conn)
        result = retrieval_mod.retrieval_status(conn)
    except (ApiError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    if getattr(args, "json_output", False):
        _emit_json(result)
    else:
        src = " ".join(f"{k}={v}" for k, v in sorted((result.get("sources") or {}).items()))
        print(
            f"retrieval index: built={result['built']} chunks={result['chunks']} vectors={result['vectors']} "
            f"sources=[{src}] meta={result.get('meta')}"
        )
    return 0


def cmd_retrieval_eval(args: argparse.Namespace) -> int:
    conn = _connect(args.db)
    try:
        db.migrate(conn)
        result = retrieval_mod.evaluate_retrieval(conn, k=args.k, backend=args.backend)
    except (ApiError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    if getattr(args, "json_output", False):
        _emit_json(result)
    else:
        print(f"retrieval evaluation (k={result['k']}, cases={len(result['cases'])})")
        for mode, r in result["results"].items():
            hr = "-" if r["hit_rate"] is None else f"{100 * r['hit_rate']:.1f}%"
            mrr = "-" if r["mrr"] is None else f"{r['mrr']:.3f}"
            print(f"  {mode:<8} hit_rate={hr} mrr={mrr} hits={r['hits']}/{r['cases']}")
    return 0


def _monitor_print(dash: dict[str, Any]) -> None:
    slots = dash["slots"]
    tok = dash["tokens"]
    fail = dash["failures"]
    ver = dash["verification"]
    util = "-" if slots["utilization"] is None else ("%.1f%%" % (100 * slots["utilization"]))
    fail_rate = "-" if fail["failure_rate"] is None else ("%.1f%%" % (100 * fail["failure_rate"]))
    pass_rate = "-" if ver["pass_rate"] is None else ("%.1f%%" % (100 * ver["pass_rate"]))
    print(
        f"dashboard @ {fmt_time(dash['generated_at'])}: "
        f"cards={dash['cards']['total']} wip={dash['cards']['wip']} ready={dash['queue']['ready']} "
        f"review={dash['queue']['review']} backlog={dash['queue']['backlog']}"
    )
    print(
        f"  slots: active={slots['active_slots']}/{slots['swarm_budget']} "
        f"(max={slots['max_slots']} human_reserve={slots['human_reserve']} free={slots['free_slots']} util={util})"
    )
    print(
        f"  claims: active={dash['claims']['active']} expiring_soon={dash['claims']['expiring_soon']} "
        f"expired={dash['claims']['expired']}; running attempts={dash['attempts']['running']} "
        f"avg_duration={fmt_duration(dash['attempts']['duration_seconds'].get('avg'))}"
    )
    print(
        f"  tokens={tok['prompt']}+{tok['completion']} cost=${tok['cost_usd']:.4f} "
        f"failure_rate={fail_rate} retry_attempts={fail['retry_attempts']} "
        f"human_preemptions={dash['preemption']['human_preemption_events']} verification_pass={pass_rate}"
    )
    for title, key in (("runner", "by_runner"), ("model", "by_model"), ("role", "by_role")):
        rows = dash.get(key) or {}
        if rows:
            print(f"  by {title}:")
            for name, b in sorted(rows.items()):
                print(
                    f"    {name:<24} attempts={b['attempts']:<3} ok={b['succeeded']:<3} fail={b['failed'] + b['preempted']:<3} "
                    f"tokens={b['prompt_tokens']}+{b['completion_tokens']} cost=${b['cost_usd']:.4f}"
                )
    alerts = dash.get("alerts") or []
    print(f"  alerts: {len(alerts)}")
    for a in alerts:
        print(f"    [{a['severity']}] {a['rule']}: {a['message']}")


def cmd_monitor(args: argparse.Namespace) -> int:
    thresholds: dict[str, Any] = {}
    if args.thresholds_json:
        try:
            loaded = json.loads(args.thresholds_json)
            if not isinstance(loaded, dict):
                raise ValueError("thresholds JSON must be an object")
            thresholds = loaded
        except ValueError as exc:
            print(f"error: invalid --thresholds-json: {exc}", file=sys.stderr)
            return 2
    state_file = args.alert_state or os.path.join(os.path.dirname(os.path.abspath(args.db)), "alert_state.json")
    conn = _connect(args.db)
    rc = 0
    try:
        db.migrate(conn)
        while True:
            dash = monitoring_mod.dashboard_metrics(
                conn,
                max_slots=args.max_slots,
                human_reserve=args.human_reserve,
                thresholds=thresholds,
            )
            dispatch = None
            if args.alert_webhook:
                dispatch = monitoring_mod.notify_alerts(
                    dash.get("alerts") or [],
                    args.alert_webhook,
                    state_path=state_file,
                    cooldown_seconds=args.alert_cooldown,
                )
                dash["alert_dispatch"] = dispatch
            if args.prometheus:
                print(monitoring_mod.prometheus_metrics(conn, dashboard=dash), end="")
            elif args.json_output:
                _emit_json(dash)
            else:
                _monitor_print(dash)
                if dispatch is not None:
                    print(
                        f"  webhook: sent={len(dispatch['sent'])} suppressed={len(dispatch['suppressed'])} "
                        f"errors={len(dispatch['errors'])}"
                    )
            if args.once:
                break
            time.sleep(max(0.1, float(args.interval)))
    except KeyboardInterrupt:
        pass
    except (ApiError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        rc = 1
    finally:
        conn.close()
    return rc


def _client_dashboard(args: argparse.Namespace) -> int:
    data = _make_client(args).dashboard(max_slots=args.max_slots, human_reserve=args.human_reserve)
    if args.json_output:
        _emit_json(data)
    else:
        _monitor_print(data)
    return 0


def _client_alerts(args: argparse.Namespace) -> int:
    data = _make_client(args).alerts(
        stuck_card_minutes=args.stuck_minutes,
        card_cost_usd=args.card_cost_usd,
        repeated_failure_threshold=args.repeated_failures,
    )
    if args.json_output:
        _emit_json(data)
        return 0
    alerts = data.get("alerts") or []
    print(f"{len(alerts)} alert(s)")
    for a in alerts:
        print(f"[{a['severity']}] {a['rule']}: {a['message']}")
    return 0


def _client_prometheus(args: argparse.Namespace) -> int:
    print(_make_client(args).prometheus(max_slots=args.max_slots, human_reserve=args.human_reserve), end="")
    return 0


def cmd_capabilities(args: argparse.Namespace) -> int:
    if args.json_output:
        _emit_json({"capabilities": planner_mod.CAPABILITY_MAP})
    else:
        print(planner_mod.capability_map_markdown(), end="")
    return 0


def cmd_planner(args: argparse.Namespace) -> int:
    client = _make_client(args)
    planner = planner_mod.Planner(
        client,
        max_new_cards=args.max_new_cards,
        min_ready_threshold=args.min_ready_threshold,
        dedupe_similarity=args.dedupe_similarity,
        default_board_id=args.board,
        dry_run=args.dry_run,
    )
    try:
        if args.context:
            context = planner.collect_context()
            _emit_json(context)
            return 0
        if args.proposals:
            with open(args.proposals, "r", encoding="utf-8") as fh:
                text = fh.read()
        elif args.proposals_cmd:
            import subprocess

            proc = subprocess.run(args.proposals_cmd, shell=True, capture_output=True, text=True, timeout=120)
            if proc.returncode != 0:
                print(f"error: proposals command failed ({proc.returncode}): {proc.stderr.strip()}", file=sys.stderr)
                return 2
            text = proc.stdout
        else:
            print("error: planner requires --proposals FILE, --proposals-cmd CMD, or --context", file=sys.stderr)
            return 2
        proposals = planner_mod.parse_planner_output(text)
        report = planner.apply(proposals, force=args.force)
    except (planner_mod.PlannerError, ApiError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.json_output:
        _emit_json(report)
        return 0
    print(
        f"planner: proposals={report['proposals_total']} created={report.get('created_count', 0)} "
        f"skipped={report.get('skipped_count', 0)} rejected={report.get('rejected_count', 0)} "
        f"dry_run={report['dry_run']} ready={report.get('ready_count')} threshold={report['min_ready_threshold']}"
    )
    if report.get("queue_skipped"):
        print("  skipped: queue above threshold")
    for c in report.get("created", []):
        deps = ",".join(str(d) for d in c.get("depends_on") or []) or "-"
        print(f"  created #{c['card_id']} [{c['status']}] P{c['priority']} {c['title']} (deps={deps})")
    for s in report.get("skipped", []):
        extra = f" of #{s['duplicate_of_card_id']} {s['duplicate_of_title']}" if s.get("duplicate_of_card_id") else ""
        print(f"  skipped '{s['title']}': {s['reason']}{extra}")
    for r in report.get("rejected", []):
        print(f"  rejected '{r['title']}': {'; '.join(r['reasons'])}")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    conn = _connect(args.db)
    try:
        db.migrate(conn)
    finally:
        conn.close()
    storage = args.storage or os.path.join(os.path.dirname(os.path.abspath(args.db)), "storage")
    auth = args.auth or os.environ.get("SWARMBOARD_AUTH", "none")
    if auth not in ("none", "token"):
        print("error: --auth must be 'none' or 'token'", file=sys.stderr)
        return 2
    loopback = args.host in ("127.0.0.1", "localhost", "::1")
    if auth == "none" and not loopback and not getattr(args, "insecure", False):
        print(
            "error: refusing --auth none on a non-loopback bind address "
            f"({args.host}); anyone on the network could impersonate the default human actor. "
            "Use --auth token for LAN/multi-machine deployments, or pass --insecure if you really "
            "intend unauthenticated network access.",
            file=sys.stderr,
        )
        return 2
    server_mod.run_server(
        args.host,
        args.port,
        args.db,
        storage,
        quiet=args.quiet,
        auth_mode=auth,
        default_actor=args.default_actor,
        cors_origin=args.cors_origin,
        notify_webhook=getattr(args, "notify_webhook", None) or os.environ.get("SWARMBOARD_NOTIFY_WEBHOOK"),
    )
    return 0


# ---------------------------------------------------------------------------
# client commands


def _make_client(args: argparse.Namespace) -> SwarmboardClient:
    c = SwarmboardClient(url=args.url, token=args.token, token_file=args.token_file, actor=getattr(args, "actor", None))
    warning = c.token_file_warning()
    if warning and not getattr(args, "_token_warning_shown", False):
        print(warning, file=sys.stderr)
        try:
            args._token_warning_shown = True
        except Exception:
            pass
    return c


def _emit_json(data: Any) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True))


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
            print(fmt_card_line(card))
    return 0


def _client_review(args: argparse.Namespace) -> int:
    cards = _make_client(args).review(board_id=args.board, label=args.label, limit=args.limit)
    if args.json_output:
        _emit_json(cards)
        return 0
    if not cards:
        print("review queue is empty")
        return 0
    for c in cards:
        creator = (c.get("creator") or {}).get("handle") or "?"
        authors = ", ".join("@" + a["handle"] for a in (c.get("attempt_authors") or [])) or "none"
        assigned = (c.get("assigned_reviewer") or {}).get("handle")
        eligible = ", ".join("@" + a["handle"] for a in (c.get("eligible_reviewers") or [])) or "none"
        artifacts = c.get("artifacts") or []
        transcripts = [a for a in artifacts if a.get("kind") == "transcript"]
        print(
            f"#{c['id']} [{fmt_duration(c.get('time_in_review_seconds'))} in review] {c['title']}\n"
            f"    creator=@{creator}  attempt_authors={authors}\n"
            f"    reviewer={('@' + assigned) if assigned else 'unassigned'}  eligible={eligible}\n"
            f"    artifacts={len(artifacts)} transcripts={len(transcripts)}"
            + (f"  summary: {c.get('result_summary', '')[:160]}" if c.get("result_summary") else "")
        )
    return 0


def _client_actors(args: argparse.Namespace) -> int:
    actors = _make_client(args).actors()
    if args.json_output:
        _emit_json(actors)
    else:
        for a in actors:
            print(f"{a['id']:>4}  {a['kind']:<6}  {a['handle']:<32}  {a.get('display_name') or ''}")
    return 0


def _client_download(args: argparse.Namespace) -> int:
    c = _make_client(args)
    dest = args.output
    if not dest:
        meta = c.artifact(args.artifact_id)
        dest = meta.get("filename") or f"artifact-{args.artifact_id}"
    result = c.download_artifact(args.artifact_id, dest, verify=not args.no_verify)
    if args.json_output:
        _emit_json(result)
    else:
        print(
            f"Downloaded artifact #{result['artifact_id']} -> {result['path']} "
            f"({result['size_bytes']} bytes, sha256={result['sha256']}, verified={result['verified']})"
        )
    return 0


def _client_keepalive(args: argparse.Namespace) -> int:
    c = _make_client(args)
    hb = c.heartbeat_loop(args.card_id, lease_seconds=args.lease, interval=args.interval)
    hb.start()
    print(f"Renewing lease for card #{args.card_id} every {hb.interval:.1f}s (Ctrl+C to stop)", flush=True)
    try:
        while True:
            time.sleep(0.5)
            if hb.error is not None:
                raise hb.error
    except KeyboardInterrupt:
        pass
    finally:
        hb.stop()
    if hb.error is not None:
        raise hb.error
    if args.json_output:
        _emit_json({"card_id": args.card_id, "heartbeats": hb.beats})
    else:
        print(f"Stopped after {hb.beats} heartbeat(s)")
    return 0


def _client_show(args: argparse.Namespace) -> int:
    card = _make_client(args).card(args.card_id)
    if args.json_output:
        _emit_json(card)
    else:
        print(fmt_card_brief(card))
    return 0


def _client_brief(args: argparse.Namespace) -> int:
    c = _make_client(args)
    card = c.card(args.card_id)
    if args.json_output:
        _emit_json(card)
    else:
        print(fmt_card_brief(card))
        print(WORKER_PROTOCOL.format(id=card["id"]))
        stored = c.get_claim(card["id"])
        if stored:
            print(f"Stored claim token for this card: yes (lease until {fmt_time(stored.get('lease_expires_at'))})")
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
            f"Claimed card #{args.card_id} until {fmt_time(result['lease_expires_at'])} "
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
            f"Claimed card #{card['id']} until {fmt_time(result['claim']['lease_expires_at'])} "
            f"(version {result['claim']['version']}); claim token stored in {c.claims_file}"
        )
        print()
        print(fmt_card_brief(card))
        print(WORKER_PROTOCOL.format(id=card["id"]))
    return 0


def _client_heartbeat(args: argparse.Namespace) -> int:
    result = _make_client(args).heartbeat(args.card_id, lease_seconds=args.lease)
    if args.json_output:
        _emit_json(result)
    else:
        print(f"Lease for card #{args.card_id} extended until {fmt_time(result['lease_expires_at'])}")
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


def _client_verify(args: argparse.Namespace) -> int:
    evidence = args.evidence
    if evidence is None:
        evidence = sys.stdin.read()
    evidence = (evidence or "").strip()
    if not evidence:
        print("error: verification evidence is required (pass --evidence or pipe stdin)", file=sys.stderr)
        return 2
    card = _make_client(args).verify(args.card_id, args.result, evidence)
    if args.json_output:
        _emit_json(card)
    else:
        print(f"Card #{card['id']} verification: {args.result}; status is now {card['status']}")
    return 0


def _client_search(args: argparse.Namespace) -> int:
    res = _make_client(args).search_full(
        args.query,
        kind=args.kind,
        board_id=args.board,
        limit=args.limit,
        status=args.status,
        label=args.label,
        card_id=args.card,
        offset=args.offset,
    )
    hits = res.get("hits", [])
    if args.json_output:
        _emit_json(hits)
    elif not hits:
        print("no results")
    else:
        print(f"{len(hits)} hit(s) of {res.get('total', len(hits))} (mode={res.get('mode')}, offset={res.get('offset', 0)})")
        for h in hits:
            print(f"[{h['kind']}] {h['title']}  (card #{h.get('card_id')}, board {h.get('board_name')}, status {h.get('status')})")
            print(f"    {h.get('snippet', '')}")
    return 0


def _client_reindex(args: argparse.Namespace) -> int:
    result = _make_client(args).reindex()
    if args.json_output:
        _emit_json(result)
    else:
        counts = result.get("reindexed", {})
        print("reindexed FTS: " + " ".join(f"{k}={v}" for k, v in counts.items()))
    return 0


def _client_context(args: argparse.Namespace) -> int:
    data = _make_client(args).context_pack(
        args.card_id,
        budget_tokens=args.budget_tokens,
        q=args.q,
        include_links=not args.no_links,
        backend=args.backend,
    )
    if args.json_output:
        _emit_json(data)
    else:
        print(
            f"Context pack for card #{data['card_id']} (budget={data['budget_tokens']} used={data['used_tokens']} "
            f"remaining={data['remaining_tokens']}, items={len(data['items'])})"
        )
        if data.get("query"):
            print(f"Query: {data['query']}")
        print(data.get("text") or "")
    return 0


def _client_retrieval_rebuild(args: argparse.Namespace) -> int:
    result = _make_client(args).retrieval_rebuild(backend=args.backend)
    if args.json_output:
        _emit_json(result)
    else:
        r = result.get("rebuilt", {})
        src = " ".join(f"{k}={v}" for k, v in sorted((r.get("sources") or {}).items()))
        print(f"rebuilt retrieval index: chunks={r.get('chunks')} vectors={r.get('vectors')} backend={r.get('backend')} sources=[{src}]")
    return 0


def _client_retrieval_status(args: argparse.Namespace) -> int:
    data = _make_client(args).retrieval_status()
    if args.json_output:
        _emit_json(data)
    else:
        src = " ".join(f"{k}={v}" for k, v in sorted((data.get("sources") or {}).items()))
        print(f"retrieval index: built={data.get('built')} chunks={data.get('chunks')} vectors={data.get('vectors')} sources=[{src}]")
    return 0


def _client_retrieval_search(args: argparse.Namespace) -> int:
    data = _make_client(args).retrieval_search(
        args.query,
        limit=args.limit,
        card_id=args.card,
        board_id=args.board,
        mode=args.mode,
        backend=args.backend,
    )
    hits = data.get("hits", [])
    if args.json_output:
        _emit_json(hits)
    elif not hits:
        print("no results")
    else:
        print(f"{len(hits)} hit(s) (mode={data.get('mode')})")
        for h in hits:
            print(f"{h['citation']} [{h['kind']} #{h['ref_id']}] card #{h.get('card_id')} score={h['score']:.4f} fts={h['fts_score']:.3f} vec={h['vector_score']:.3f}")
            print(f"    {h.get('snippet', '')}")
    return 0


def _client_stats(args: argparse.Namespace) -> int:
    data = _make_client(args).stats()
    if args.json_output:
        _emit_json(data)
    else:
        print(json.dumps(data, indent=2, sort_keys=True))
    return 0


def _client_metrics(args: argparse.Namespace) -> int:
    data = _make_client(args).metrics(board_id=args.board)
    if args.json_output:
        _emit_json(data)
        return 0
    lat = data.get("latency_seconds") or {}
    tok = data.get("tokens") or {}
    print(
        f"attempts={data.get('attempts_total', 0)} running={data.get('running_attempts', 0)} "
        f"tokens={tok.get('prompt', 0)}+{tok.get('completion', 0)} cost=${float(data.get('cost_usd', 0.0)):.4f} "
        f"avg_duration={fmt_duration(lat.get('avg'))} max_duration={fmt_duration(lat.get('max'))}"
    )
    for title, key in (("By runner", "by_runner"), ("By model", "by_model")):
        rows = data.get(key) or {}
        print(f"{title}:")
        if not rows:
            print("  (none)")
        for name, b in sorted(rows.items()):
            print(
                f"  {name:<28} attempts={b['attempts']:<3} ok={b['by_status'].get('succeeded', 0):<3} "
                f"tokens={b['prompt_tokens']}+{b['completion_tokens']} cost=${b['cost_usd']:.4f} "
                f"avg={fmt_duration(b.get('avg_seconds'))}"
            )
    return 0


def _client_transcript(args: argparse.Namespace) -> int:
    data = _make_client(args).transcript_preview(args.attempt_id, limit=args.limit)
    if args.json_output:
        _emit_json(data)
        return 0
    print(
        f"Transcript for attempt #{data['attempt_id']} ({data['filename']}, sha256={data.get('sha256')}, "
        f"showing {len(data.get('lines') or [])}/{data.get('total_lines', 0)} lines)"
    )
    if data.get("summary"):
        print(f"Summary: {data['summary']}")
    for entry in data.get("lines") or []:
        t = entry.get("type")
        if "line" in entry:
            print(f"[{t}] {entry.get('line')}")
        elif t == "exit":
            print(f"[exit] code={entry.get('code')}")
        elif t == "result":
            print(f"[result] {json.dumps(entry.get('result'), ensure_ascii=False)}")
        else:
            print(json.dumps(entry, ensure_ascii=False))
    return 0


def cmd_cleanup(args: argparse.Namespace) -> int:
    conn = _connect(args.db)
    try:
        db.migrate(conn)
        storage = args.storage or os.path.join(os.path.dirname(os.path.abspath(args.db)), "storage")
        result = service.cleanup_artifacts(conn, storage, args.older_than_days, dry_run=args.dry_run)
    finally:
        conn.close()
    if getattr(args, "json_output", False):
        _emit_json(result)
    else:
        mode = "would delete" if result["dry_run"] else "deleted"
        print(
            f"retention cleanup: {mode} {result['count']} artifact(s), {result['bytes']} bytes "
            f"(older than {result['older_than_days']} days, cutoff {fmt_time(result['cutoff'])})"
        )
        for a in result["artifacts"][:50]:
            print(f"  #{a['id']} {a['kind']} {a['filename']} ({a['size_bytes']} bytes, card {a['card_id']})")
    return 0


def _client_attempt_start(args: argparse.Namespace) -> int:
    result = _make_client(args).start_attempt(
        args.card_id,
        runner=args.runner,
        model=args.model,
        session_id=args.session_id,
        budget_seconds=getattr(args, "budget_seconds", None),
        max_steps=getattr(args, "max_steps", None),
    )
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
        result_summary=args.result_summary,
        release=not args.keep_lease,
        session_id=args.session_id,
        steps=getattr(args, "steps", None),
    )
    if not args.keep_lease:
        c.clear_claim(result["card"]["id"])
    if args.json_output:
        _emit_json(result)
    else:
        card = result["card"]
        print(f"Finished attempt #{args.attempt_id} ({result['attempt']['status']}); card #{card['id']} is now {card['status']}")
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
# worker / demo / backup commands


def cmd_worker(args: argparse.Namespace) -> int:
    client = SwarmboardClient(
        url=args.url, token=args.token, token_file=args.token_file, actor=args.actor
    )
    cancel_event = threading.Event()

    def _request_cancel(signum, frame):  # noqa: ARG001
        cancel_event.set()

    old_handlers: dict[int, Any] = {}
    for signame in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, signame, None)
        if sig is None:
            continue
        try:
            old_handlers[sig] = signal.getsignal(sig)
            signal.signal(sig, _request_cancel)
        except (ValueError, OSError):
            pass
    worker_kwargs = dict(
        exec_cmd=args.exec,
        workspace_root=args.workspace,
        timeout=args.timeout,
        runner=args.runner,
        model=args.model,
        lease_seconds=args.lease,
        budget_seconds=getattr(args, "budget_seconds", None),
        max_steps=getattr(args, "max_steps", None),
        max_tokens=getattr(args, "max_tokens", None),
        resume=not getattr(args, "no_resume", False),
        cancel_event=cancel_event,
        card_id=getattr(args, "card", None),
    )
    try:
        if args.loop:
            while not cancel_event.is_set():
                result = worker_mod.run_worker_once(client, **worker_kwargs)
                if result is None:
                    deadline = time.monotonic() + args.poll
                    while time.monotonic() < deadline and not cancel_event.is_set():
                        time.sleep(min(0.2, max(0.0, deadline - time.monotonic())))
                    continue
                _print_worker_result(result, args)
            return 0
        result = worker_mod.run_worker_once(client, **worker_kwargs)
        if result is None:
            if args.json_output:
                _emit_json(None)
            else:
                print("no ready cards available")
            return 0
        _print_worker_result(result, args)
        return 0
    except KeyboardInterrupt:
        return 0
    finally:
        for sig, handler in old_handlers.items():
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError):
                pass


def _print_worker_result(result: dict[str, Any], args: argparse.Namespace) -> None:
    if getattr(args, "json_output", False):
        _emit_json(
            {
                "card": result["card"],
                "attempt": result["attempt"],
                "workspace": result["workspace"],
                "exit_code": result["exit_code"],
                "reason": result.get("reason"),
                "session_id": result.get("session_id"),
            }
        )
    else:
        card = result["card"]
        attempt = result["attempt"]
        reason_txt = f" reason={result.get('reason')}" if result.get("reason") else ""
        print(
            f"Worker finished card #{card['id']} attempt #{attempt['id']}: card is now {card['status']} "
            f"(workspace: {result['workspace']}{reason_txt})"
        )
        print("Next: a different actor should verify it: "
              f"`python -m swarmboard client verify {card['id']} --result verified --evidence \"...\"`")


def cmd_dispatch(args: argparse.Namespace) -> int:
    client = SwarmboardClient(
        url=args.url, token=args.token, token_file=args.token_file, actor=args.actor
    )
    workers: list[dict[str, Any]]
    if args.workers_file:
        try:
            with open(args.workers_file, "r", encoding="utf-8") as fh:
                workers = json.load(fh)
        except (OSError, ValueError) as exc:
            print(f"error: cannot read workers file {args.workers_file}: {exc}", file=sys.stderr)
            return 2
        if not isinstance(workers, list) or not workers:
            print("error: workers file must contain a non-empty JSON list", file=sys.stderr)
            return 2
    else:
        workers = [
            {
                "handle": args.actor or "worker",
                "actor": args.actor,
                "token": args.token,
                "token_file": args.token_file,
            }
        ]
    disp = dispatcher_mod.Dispatcher(
        client,
        workers,
        exec_cmd=args.exec,
        max_slots=args.max_slots,
        human_reserve=args.human_reserve,
        max_attempts=args.max_attempts,
        backoff_seconds=args.backoff_seconds,
        planner_threshold=args.planner_threshold,
        planner_cooldown_seconds=args.planner_cooldown,
        planner_cmd=args.planner_cmd,
        pause_file=args.pause_file,
        log_file=args.log_file,
        lease_seconds=args.lease,
        workspace_root=args.workspace,
        model=args.model,
        poll_seconds=args.poll,
    )
    metrics = disp.run(once=args.once, max_ticks=args.max_ticks, poll_seconds=args.poll)
    if args.json_output:
        _emit_json(metrics)
    else:
        last = metrics.get("last_tick") or {}
        print(
            f"dispatcher: ticks={metrics['ticks']} launches={metrics['launches']} "
            f"worker_exits={metrics['worker_exits']} failures={metrics['worker_failures']} "
            f"conflicts={metrics['conflicts']} planner_triggers={metrics['planner_triggers']} "
            f"paused={metrics['paused']}"
        )
        if last:
            print(
                f"last tick: ready={last.get('ready_count')} active_slots={last.get('active_slots')} "
                f"budget={last.get('swarm_budget')} free={last.get('free_slots')} "
                f"launched={len(last.get('launched') or [])} stale_leases={last.get('stale_leases')}"
            )
    return 0


def cmd_gateway(args: argparse.Namespace) -> int:
    human_keys = list(args.human_key or []) + [k.strip() for k in os.environ.get("SWARMBOARD_GATEWAY_HUMAN_KEYS", "").split(",") if k.strip()]
    swarm_keys = list(args.swarm_key or []) + [k.strip() for k in os.environ.get("SWARMBOARD_GATEWAY_SWARM_KEYS", "").split(",") if k.strip()]
    policy = gateway_mod.GatewayPolicy(
        total_slots=args.total_slots,
        human_reserve=args.human_reserve,
        swarm_throttle_target=args.swarm_throttle_target,
        human_active_window_seconds=args.human_active_window,
        admission_timeout_seconds=args.admission_timeout,
        preempt_inflight=args.preempt_inflight,
        pause_file=args.pause_file,
        human_keys=human_keys,
        swarm_keys=swarm_keys,
        default_class=args.default_class,
    )
    gateway_mod.run_gateway(
        args.listen_host,
        args.listen_port,
        args.upstream,
        policy,
        upstream_timeout=args.upstream_timeout,
        quiet=not args.verbose,
    )
    return 0


def cmd_demo(args: argparse.Namespace) -> int:
    base_dir = os.path.abspath(args.dir) if args.dir else tempfile.mkdtemp(prefix="swarmboard-demo-")
    os.makedirs(base_dir, exist_ok=True)
    db_path = os.path.join(base_dir, "swarmboard.db")
    storage_dir = os.path.join(base_dir, "storage")
    claims_file = os.path.join(base_dir, "claims.json")
    db.init_db(db_path)
    conn = db.connect(db_path)
    try:
        operator = service._get_actor_by_handle(conn, "operator") or service.create_actor(conn, "operator", "human", "Operator")
        operator_row = service._get_actor_by_handle(conn, "operator")
        assert operator_row is not None
        if service._get_actor_by_handle(conn, "demo-worker") is None:
            service.create_actor(conn, "demo-worker", "agent", "Demo Worker")
        if service._get_actor_by_handle(conn, "demo-reviewer") is None:
            service.create_actor(conn, "demo-reviewer", "agent", "Demo Reviewer")
        demo = _ensure_demo_content(conn, operator_row)
        card_id = demo["card_id"]
    finally:
        conn.close()
    srv = server_mod.create_server("127.0.0.1", 0, db_path, storage_dir, quiet=True, auth_mode="none", default_actor="operator")
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{port}"
    try:
        worker_client = SwarmboardClient(url=url, actor="demo-worker", claims_file=claims_file)
        result = worker_mod.run_worker_once(
            worker_client, exec_cmd=args.exec, workspace_root=os.path.join(base_dir, "workspaces"), timeout=args.timeout
        )
        if result is None:
            print("error: demo card was not claimable", file=sys.stderr)
            return 1
        card_after_work = result["card"]
        reviewer_client = SwarmboardClient(url=url, actor="demo-reviewer", claims_file=claims_file)
        verified = reviewer_client.verify(
            card_id, "verified", f"Demo verification by demo-reviewer: inspected {card_after_work['title']} artifacts/transcript."
        )
    finally:
        srv.shutdown()
        srv.server_close()
    print("swarmboard demo complete")
    print(f"  directory:   {base_dir}")
    print(f"  board/card:  board #{demo['board_id']} / card #{card_id}")
    print(f"  worker:      demo-worker attempt #{result['attempt']['id']} -> status {card_after_work['status']}")
    print(f"  verification: demo-reviewer verified -> status {verified['status']}")
    print(f"  artifacts:   {len(result.get('artifacts') or [])} uploaded; transcript uploaded")
    print()
    print("Try it live:")
    print(f"  python -m swarmboard serve --db {db_path} --port 8765 --auth none")
    print("  open http://127.0.0.1:8765 (no token needed in none-auth mode; actor defaults to operator)")
    if not args.keep and not args.dir:
        shutil.rmtree(base_dir, ignore_errors=True)
        print("  (temporary demo directory cleaned up; pass --keep or --dir to keep it)")
    return 0


def cmd_backup(args: argparse.Namespace) -> int:
    storage = args.storage or os.path.join(os.path.dirname(os.path.abspath(args.db)), "storage")
    result = backup_mod.backup(args.db, storage, args.backup_dir, keep=args.keep)
    manifest = result["manifest"]
    print(f"backup written: {result['backup']}")
    print(f"  db: {manifest['database']['size_bytes']} bytes sha256={manifest['database']['sha256']}")
    print(f"  storage included: {manifest['storage']['included']} ({manifest['storage']['size_bytes']} bytes)")
    for path in result["pruned"]:
        print(f"  pruned old backup: {path}")
    return 0


def cmd_restore(args: argparse.Namespace) -> int:
    storage = args.storage or os.path.join(os.path.dirname(os.path.abspath(args.db)), "storage")
    result = backup_mod.restore(args.backup, args.db, storage, force=args.force)
    print(f"restored database: {result['database']} (integrity: {result['integrity_check']})")
    print(f"restored storage: {result['storage']}")
    return 0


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
    p_init = sub.add_parser("init", help="initialize the SQLite database (optionally admin actor + demo board/card)")
    p_init.add_argument("--db", required=True, help="path to sqlite database file")
    p_init.add_argument("--admin-handle", default="operator", help="human admin actor handle (default: operator; use '' to skip)")
    p_init.add_argument("--admin-name", default="Operator", help="display name for the admin actor")
    p_init.add_argument("--admin-token-file", default=None, help="write the admin token to this file (mode 0600) instead of printing it")
    p_init.add_argument("--demo", action="store_true", help="create a demo board with one Ready card (fresh-install default)")
    p_init.set_defaults(func=cmd_init)

    p_boot = sub.add_parser("bootstrap", help="init database + create admin + import a seed task queue")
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
    p_ad = actor_sub.add_parser("disable", help="disable an actor's token (keeps actor row for audit)")
    p_ad.add_argument("--db", required=True)
    p_ad.add_argument("--handle", required=True)
    p_ad.set_defaults(func=cmd_actor_disable)
    p_al = actor_sub.add_parser("list", help="list actors (without tokens)")
    p_al.add_argument("--db", required=True)
    p_al.set_defaults(func=cmd_actor_list)

    p_seed = sub.add_parser("seed", help="seed task queue operations")
    seed_sub = p_seed.add_subparsers(dest="seed_command", required=True)
    p_si = seed_sub.add_parser("import", help="import the seed task queue as cards")
    p_si.add_argument("--db", required=True)
    p_si.add_argument("--file", default=os.path.join("seeds", "seed_tasks.json"))
    p_si.add_argument("--actor", default="operator", help="actor handle recorded as creator")
    p_si.set_defaults(func=cmd_seed_import)

    p_reindex = sub.add_parser("reindex", help="rebuild the derived FTS index from source tables")
    p_reindex.add_argument("--db", required=True)
    p_reindex.set_defaults(func=cmd_reindex)

    p_ret = sub.add_parser("retrieval", help="derived retrieval index + context packs (rebuild/status/eval)")
    ret_sub = p_ret.add_subparsers(dest="retrieval_command", required=True)
    p_rr = ret_sub.add_parser("rebuild", help="rebuild the derived retrieval chunks/vectors/FTS index")
    p_rr.add_argument("--db", required=True)
    p_rr.add_argument("--backend", default=None, help="vector backend (default: local; externals behind SWARMBOARD_ENABLE_EXTERNAL_VECTOR=1)")
    p_rr.add_argument("--json", dest="json_output", action="store_true")
    p_rr.set_defaults(func=cmd_retrieval_rebuild)
    p_rs = ret_sub.add_parser("status", help="show retrieval index status")
    p_rs.add_argument("--db", required=True)
    p_rs.add_argument("--json", dest="json_output", action="store_true")
    p_rs.set_defaults(func=cmd_retrieval_status)
    p_re = ret_sub.add_parser("eval", help="evaluate hybrid/fts/vector retrieval on seeded card queries")
    p_re.add_argument("--db", required=True)
    p_re.add_argument("--k", type=int, default=5)
    p_re.add_argument("--backend", default=None)
    p_re.add_argument("--json", dest="json_output", action="store_true")
    p_re.set_defaults(func=cmd_retrieval_eval)

    p_monitor = sub.add_parser("monitor", help="monitoring dashboard/alerts loop (Prometheus text, JSON, optional alert webhook)")
    p_monitor.add_argument("--db", default="/var/lib/swarmboard/swarmboard.db")
    p_monitor.add_argument("--max-slots", type=int, default=monitoring_mod.DEFAULT_MAX_SLOTS)
    p_monitor.add_argument("--human-reserve", type=int, default=monitoring_mod.DEFAULT_HUMAN_RESERVE)
    p_monitor.add_argument("--thresholds-json", default=None, help="JSON object overriding alert thresholds")
    p_monitor.add_argument("--alert-webhook", default=None, help="POST new alerts to this webhook URL (with cooldown/dedupe)")
    p_monitor.add_argument("--alert-cooldown", type=float, default=300.0, help="seconds before repeating the same alert (default 300)")
    p_monitor.add_argument("--alert-state", default=None, help="alert cooldown state file (default: <db_dir>/alert_state.json)")
    p_monitor.add_argument("--prometheus", action="store_true", help="print Prometheus text exposition instead of a summary")
    p_monitor.add_argument("--json", dest="json_output", action="store_true", help="print dashboard JSON")
    p_monitor.add_argument("--once", action="store_true", help="run one tick and exit")
    p_monitor.add_argument("--interval", type=float, default=60.0, help="loop interval seconds (default 60)")
    p_monitor.set_defaults(func=cmd_monitor)

    p_caps = sub.add_parser("capabilities", help="print the living capability map (markdown or --json)")
    p_caps.add_argument("--json", dest="json_output", action="store_true")
    p_caps.set_defaults(func=cmd_capabilities)

    p_serve = sub.add_parser("serve", help="run the HTTP API + UI server")
    p_serve.add_argument("--db", required=True)
    p_serve.add_argument("--host", default="127.0.0.1", help="bind address (default 127.0.0.1; use 0.0.0.0 for LAN with --auth token)")
    p_serve.add_argument("--port", type=int, default=8765)
    p_serve.add_argument("--storage", default=None, help="artifact storage directory (default: <db_dir>/storage)")
    p_serve.add_argument("--auth", choices=["none", "token"], default=None, help="auth mode (default: $SWARMBOARD_AUTH or none)")
    p_serve.add_argument("--default-actor", default="operator", help="actor handle used in --auth none mode when no X-Swarmboard-Actor header is sent")
    p_serve.add_argument("--cors-origin", default=None, help="optional single allowed CORS origin (default: disabled/same-origin)")
    p_serve.add_argument("--notify-webhook", default=None, help="optional webhook URL to POST review_requested notifications (default: $SWARMBOARD_NOTIFY_WEBHOOK)")
    p_serve.add_argument("--insecure", action="store_true", help="allow --auth none on a non-loopback bind (unsafe on untrusted networks)")
    p_serve.add_argument("--quiet", action="store_true", help="suppress per-request logging")
    p_serve.set_defaults(func=cmd_serve)

    p_backup = sub.add_parser("backup", help="backup SQLite DB + artifact storage into a timestamped directory")
    p_backup.add_argument("--db", default="/var/lib/swarmboard/swarmboard.db")
    p_backup.add_argument("--storage", default=None)
    p_backup.add_argument("--backup-dir", default="/var/backups/swarmboard")
    p_backup.add_argument("--keep", type=int, default=14)
    p_backup.set_defaults(func=cmd_backup)

    p_restore = sub.add_parser("restore", help="restore a backup directory (DB + artifacts)")
    p_restore.add_argument("--backup", required=True, help="backup directory (e.g. /var/backups/swarmboard/swarmboard-YYYYmmdd-HHMMSS)")
    p_restore.add_argument("--db", default="/var/lib/swarmboard/swarmboard.db")
    p_restore.add_argument("--storage", default=None)
    p_restore.add_argument("--force", action="store_true", help="overwrite existing DB/storage")
    p_restore.set_defaults(func=cmd_restore)

    # -- client/worker/demo ----------------------------------------------
    client_common = argparse.ArgumentParser(add_help=False)
    client_common.add_argument("--url", default=None, help="server URL (default: $SWARMBOARD_URL or http://127.0.0.1:8765)")
    client_common.add_argument("--token", default=None, help="bearer token (default: $SWARMBOARD_TOKEN or token file)")
    client_common.add_argument("--token-file", default=None, help="token file (default: $SWARMBOARD_TOKEN_FILE or ~/.config/swarmboard/token)")
    client_common.add_argument("--actor", default=None, help="actor handle for --auth none mode (default: $SWARMBOARD_ACTOR or operator)")
    client_common.add_argument("--json", action="store_true", dest="json_output", help="print raw JSON")

    def add_worker_args(p):
        p.add_argument("--exec", default="mock", help="adapter command run in the workspace (default: mock built-in worker)")
        p.add_argument("--workspace", default=None, help="workspace root (default: ./swarmboard-workspaces)")
        p.add_argument("--timeout", type=float, default=600.0, help="adapter timeout seconds")
        p.add_argument("--lease", type=float, default=1800.0, help="claim lease seconds (renewed by background heartbeat while running)")
        p.add_argument("--runner", default=None)
        p.add_argument("--model", default=None)
        p.add_argument("--budget-seconds", type=float, default=None, help="wall-clock budget seconds (default: --timeout)")
        p.add_argument("--max-steps", type=int, default=None, help="max adapter-reported steps before failing the attempt")
        p.add_argument("--max-tokens", type=int, default=None, help="max prompt+completion tokens before failing the attempt")
        p.add_argument("--no-resume", action="store_true", help="do not pass the previous attempt's session_id as resume_session_id")
        p.add_argument("--card", type=int, default=None, help="claim and run this specific card id (dispatcher-directed mode)")
        p.add_argument("--loop", action="store_true", help="keep polling for ready cards")
        p.add_argument("--poll", type=float, default=5.0, help="poll interval seconds with --loop")
        p.set_defaults(func=cmd_worker)

    add_worker_args(sub.add_parser("worker", parents=[client_common], help="claim a ready card and run an adapter command (use --exec mock for a demo worker)"))
    add_worker_args(sub.add_parser("runner", parents=[client_common], help="production runner loop (alias of worker, with budget/max-steps/max-tokens/resume controls)"))

    p_cleanup = sub.add_parser("cleanup", help="retention cleanup: delete artifact files/rows older than N days (dry-run supported)")
    p_cleanup.add_argument("--db", default="/var/lib/swarmboard/swarmboard.db")
    p_cleanup.add_argument("--storage", default=None)
    p_cleanup.add_argument("--older-than-days", type=float, required=True)
    p_cleanup.add_argument("--dry-run", action="store_true")
    p_cleanup.add_argument("--json", dest="json_output", action="store_true")
    p_cleanup.set_defaults(func=cmd_cleanup)

    p_dispatch = sub.add_parser("dispatch", parents=[client_common], help="dispatcher/scheduler loop: launch runner workers up to the slot budget, retry policy, planner hook, pause file")
    p_dispatch.add_argument("--workers-file", default=None, help="JSON file with worker configs [{handle, token/token_file/actor, labels, max_slots, exec, model, workspace}]")
    p_dispatch.add_argument("--exec", default="mock", help="default adapter command for workers (default: mock)")
    p_dispatch.add_argument("--max-slots", type=int, default=16, help="total slot budget (default 16)")
    p_dispatch.add_argument("--human-reserve", type=int, default=2, help="slots reserved for human requests (default 2)")
    p_dispatch.add_argument("--max-attempts", type=int, default=3, help="max failed/preempted attempts per card before skipping (default 3)")
    p_dispatch.add_argument("--backoff-seconds", type=float, default=30.0, help="backoff after a failed attempt before relaunch (default 30)")
    p_dispatch.add_argument("--planner-threshold", type=int, default=3, help="trigger planner when ready queue is below this (default 3)")
    p_dispatch.add_argument("--planner-cooldown", type=float, default=300.0, help="seconds between planner triggers (default 300)")
    p_dispatch.add_argument("--planner-cmd", default=None, help="external planner hook command (no LLM calls in dispatcher; env SWARMBOARD_PLANNER_*)")
    p_dispatch.add_argument("--pause-file", default=None, help="pause file path; while it exists no new admissions/planner triggers")
    p_dispatch.add_argument("--log-file", default=None, help="append JSONL dispatch events to this file")
    p_dispatch.add_argument("--lease", type=float, default=1800.0, help="claim lease seconds for launched workers")
    p_dispatch.add_argument("--workspace", default=None, help="workspace root for launched workers")
    p_dispatch.add_argument("--model", default=None, help="default model for launched workers")
    p_dispatch.add_argument("--poll", type=float, default=5.0, help="poll interval seconds")
    p_dispatch.add_argument("--once", action="store_true", help="run a single dispatch tick and exit")
    p_dispatch.add_argument("--max-ticks", type=int, default=None, help="stop after N ticks")
    p_dispatch.set_defaults(func=cmd_dispatch)

    p_plan = sub.add_parser("planner", parents=[client_common], help="planner role: consume capability map/board state and apply deduped, guardrailed proposals within limits")
    p_plan.add_argument("--context", action="store_true", help="print planner context JSON (capability map, stats, open questions, failures, successors, existing cards)")
    p_plan.add_argument("--proposals", default=None, help="JSON file with planner proposals (list or {\"proposals\": [...]})")
    p_plan.add_argument("--proposals-cmd", default=None, help="external command printing planner proposals JSON (no LLM calls in swarmboard itself)")
    p_plan.add_argument("--dry-run", action="store_true", help="validate/dedupe/limit without creating cards")
    p_plan.add_argument("--force", action="store_true", help="apply even when the ready queue is at/above --min-ready-threshold")
    p_plan.add_argument("--max-new-cards", type=int, default=3, help="max cards created per run (default 3)")
    p_plan.add_argument("--min-ready-threshold", type=int, default=3, help="skip when ready queue >= this (default 3)")
    p_plan.add_argument("--dedupe-similarity", type=float, default=0.6, help="title token Jaccard threshold for duplicates (default 0.6)")
    p_plan.add_argument("--board", type=int, default=None, help="default board id for proposals without a board")
    p_plan.set_defaults(func=cmd_planner)

    p_gateway = sub.add_parser("gateway", help="human-priority gateway in front of dsfront/OpenAI-compatible upstream (slot reserve, human-active throttle, preemption, pause file, TTFT metrics)")
    p_gateway.add_argument("--listen-host", default="127.0.0.1")
    p_gateway.add_argument("--listen-port", type=int, default=8088)
    p_gateway.add_argument("--upstream", required=True, help="upstream base URL, e.g. http://spark0:8888")
    p_gateway.add_argument("--total-slots", type=int, default=16)
    p_gateway.add_argument("--human-reserve", type=int, default=2)
    p_gateway.add_argument("--swarm-throttle-target", type=int, default=2, help="in-flight swarm requests to keep when a human becomes active (0-4 typical)")
    p_gateway.add_argument("--human-active-window", type=float, default=30.0, help="seconds after human activity before swarm admissions resume")
    p_gateway.add_argument("--admission-timeout", type=float, default=10.0, help="max seconds a request waits for a slot before 429")
    p_gateway.add_argument("--upstream-timeout", type=float, default=300.0)
    p_gateway.add_argument("--preempt-inflight", action=argparse.BooleanOptionalAction, default=True, help="cancel excess in-flight swarm streams when a human becomes active")
    p_gateway.add_argument("--pause-file", default=None, help="pause file published while human-active (point dispatcher --pause-file here)")
    p_gateway.add_argument("--human-key", action="append", default=[], help="API key classified as human (repeatable; or SWARMBOARD_GATEWAY_HUMAN_KEYS)")
    p_gateway.add_argument("--swarm-key", action="append", default=[], help="API key classified as swarm (repeatable; or SWARMBOARD_GATEWAY_SWARM_KEYS)")
    p_gateway.add_argument("--default-class", choices=["human", "swarm"], default="swarm", help="classification when no header/key matches (default: swarm)")
    p_gateway.add_argument("--verbose", action="store_true", help="log method/path/status (never headers or keys)")
    p_gateway.set_defaults(func=cmd_gateway)

    p_demo = sub.add_parser("demo", help="run a self-contained demo: temp DB + server + mock worker + independent verification")
    p_demo.add_argument("--dir", default=None, help="demo directory (default: temp dir)")
    p_demo.add_argument("--keep", action="store_true", help="keep temporary demo directory")
    p_demo.add_argument("--exec", default="mock")
    p_demo.add_argument("--timeout", type=float, default=120.0)
    p_demo.set_defaults(func=cmd_demo)

    p_client = sub.add_parser("client", help="API client for agents/runners/humans (uses SWARMBOARD_URL + actor or token env/file)")
    client_sub = p_client.add_subparsers(dest="client_command", required=True)

    def add_client(name: str, help_text: str, handler):
        sp = client_sub.add_parser(name, parents=[client_common], help=help_text)
        sp.set_defaults(client_handler=handler)
        return sp

    add_client("whoami", "show the actor for the current credentials", _client_whoami)
    add_client("boards", "list boards", _client_boards)
    add_client("actors", "list actors (human tokens only)", _client_actors)

    sp = add_client("ready", "list ready cards", _client_ready)
    sp.add_argument("--board", type=int, default=None)
    sp.add_argument("--label", default=None)
    sp.add_argument("--limit", type=int, default=100)

    sp = add_client("review", "list cards in Review with author/attempt/artifact/reviewer context", _client_review)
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

    sp = add_client("keepalive", "renew a card lease in the foreground until interrupted", _client_keepalive)
    sp.add_argument("card_id", type=int)
    sp.add_argument("--lease", type=float, default=1800)
    sp.add_argument("--interval", type=float, default=None)

    sp = add_client("download", "download an artifact and verify its sha256", _client_download)
    sp.add_argument("artifact_id", type=int)
    sp.add_argument("-o", "--output", default=None, help="destination file (default: artifact filename in cwd)")
    sp.add_argument("--no-verify", action="store_true", help="skip sha256 verification")

    sp = add_client("comment", "comment on a card (message arg or stdin)", _client_comment)
    sp.add_argument("card_id", type=int)
    sp.add_argument("message", nargs="?", default=None)
    sp.add_argument("--reply-to", type=int, default=None)

    sp = add_client("link", "add a link between cards", _client_link)
    sp.add_argument("card_id", type=int)
    sp.add_argument("to_card_id", type=int)
    sp.add_argument("kind", choices=list(service.LINK_KINDS))

    sp = add_client("verify", "verify a Review card (VERIFIED -> Done, DISPUTED -> Ready); must be a different actor", _client_verify)
    sp.add_argument("card_id", type=int)
    sp.add_argument("--result", required=True, choices=["verified", "disputed"])
    sp.add_argument("--evidence", default=None, help="evidence text (or pipe stdin)")

    sp = add_client("search", "search cards/comments/attempts/artifacts", _client_search)
    sp.add_argument("query")
    sp.add_argument("--kind", default=None)
    sp.add_argument("--board", type=int, default=None)
    sp.add_argument("--status", default=None)
    sp.add_argument("--label", default=None)
    sp.add_argument("--card", type=int, default=None)
    sp.add_argument("--limit", type=int, default=50)
    sp.add_argument("--offset", type=int, default=0)

    add_client("reindex", "rebuild the derived FTS index (human actor)", _client_reindex)
    add_client("stats", "show ledger stats", _client_stats)

    sp = add_client("dashboard", "monitoring dashboard: WIP, queue, claims, slots, tokens/cost, failures, alerts", _client_dashboard)
    sp.add_argument("--max-slots", type=int, default=None)
    sp.add_argument("--human-reserve", type=int, default=None)

    sp = add_client("alerts", "list active monitoring alerts", _client_alerts)
    sp.add_argument("--stuck-minutes", type=float, default=None)
    sp.add_argument("--card-cost-usd", type=float, default=None)
    sp.add_argument("--repeated-failures", type=int, default=None)

    sp = add_client("prometheus", "print Prometheus text exposition of dashboard metrics", _client_prometheus)
    sp.add_argument("--max-slots", type=int, default=None)
    sp.add_argument("--human-reserve", type=int, default=None)

    sp = add_client("context", "get a budgeted, cited context pack for a card", _client_context)
    sp.add_argument("card_id", type=int)
    sp.add_argument("--budget-tokens", type=int, default=1500)
    sp.add_argument("--q", default=None, help="optional query to focus retrieval (hybrid search)")
    sp.add_argument("--no-links", action="store_true", help="do not include linked cards")
    sp.add_argument("--backend", default=None)

    sp = add_client("retrieval-rebuild", "rebuild the derived retrieval index (human actor)", _client_retrieval_rebuild)
    sp.add_argument("--backend", default=None)
    add_client("retrieval-status", "show retrieval index status", _client_retrieval_status)

    sp = add_client("retrieval-search", "hybrid (FTS + vector) retrieval over indexed chunks", _client_retrieval_search)
    sp.add_argument("query")
    sp.add_argument("--limit", type=int, default=10)
    sp.add_argument("--card", type=int, default=None)
    sp.add_argument("--board", type=int, default=None)
    sp.add_argument("--mode", choices=["hybrid", "fts", "vector"], default="hybrid")
    sp.add_argument("--backend", default=None)

    sp = add_client("metrics", "show attempt metrics (tokens/cost/latency by runner/model)", _client_metrics)
    sp.add_argument("--board", type=int, default=None)

    sp = add_client("transcript", "show a preview of an attempt transcript JSONL", _client_transcript)
    sp.add_argument("attempt_id", type=int)
    sp.add_argument("--limit", type=int, default=200)

    p_attempt = client_sub.add_parser("attempt", help="attempt lifecycle commands")
    attempt_sub = p_attempt.add_subparsers(dest="attempt_command", required=True)

    sp = attempt_sub.add_parser("start", parents=[client_common], help="start an attempt on a claimed card")
    sp.add_argument("card_id", type=int)
    sp.add_argument("--runner", default=None)
    sp.add_argument("--model", default=None)
    sp.add_argument("--session-id", default=None, help="external harness session id")
    sp.add_argument("--budget-seconds", type=float, default=None, help="wall-clock budget recorded on the attempt")
    sp.add_argument("--max-steps", type=int, default=None, help="max adapter steps recorded on the attempt")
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

    sp = attempt_sub.add_parser("finish", parents=[client_common], help="finish an attempt (succeeded -> Review; never Done)")
    sp.add_argument("attempt_id", type=int)
    sp.add_argument("--status", required=True, choices=list(service.FINAL_ATTEMPT_STATUSES))
    sp.add_argument("--summary", default=None)
    sp.add_argument("--summary-file", default=None)
    sp.add_argument("--result-summary", default=None)
    sp.add_argument("--session-id", default=None)
    sp.add_argument("--steps", type=int, default=None, help="steps executed (adapter-reported)")
    sp.add_argument("--keep-lease", action="store_true", help="do not release the card lease on finish")
    sp.set_defaults(client_handler=_client_attempt_finish)

    p_client.set_defaults(func=_run_client)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except (ClientError, ApiError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
