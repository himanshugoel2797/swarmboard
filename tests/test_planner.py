from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import threading
import unittest

from swarmboard import cli, db, dispatcher as dispatcher_mod, planner as planner_mod, server, service
from swarmboard.client import SwarmboardClient


class PlannerTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "test.db")
        self.storage = os.path.join(self.tmp.name, "storage")
        self.claims = os.path.join(self.tmp.name, "claims.json")
        db.init_db(self.db_path)
        self.conn = db.connect(self.db_path)
        self.admin = service.create_actor(self.conn, "operator", "human", "Operator")
        self.worker = service.create_actor(self.conn, "worker-1", "agent", "Worker 1")
        self.srv = server.create_server("127.0.0.1", 0, self.db_path, self.storage, quiet=True, auth_mode="token")
        self.port = self.srv.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()
        self.admin_c = SwarmboardClient(url=self.url, token=self.admin["token"], claims_file=self.claims)
        self.worker_c = SwarmboardClient(url=self.url, token=self.worker["token"], claims_file=self.claims)

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.conn.close()
        self.tmp.cleanup()


class CapabilityMapTest(unittest.TestCase):
    def test_capability_map_markdown_and_doc_sync(self):
        md = planner_mod.capability_map_markdown()
        doc_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "docs", "CAPABILITY_MAP.md")
        with open(doc_path, "r", encoding="utf-8") as fh:
            doc = fh.read()
        self.assertEqual(doc, md)
        ids = {c["id"] for c in planner_mod.CAPABILITY_MAP}
        for expected in (
            "kanban-api",
            "auth",
            "verification-gate",
            "attempts-logs",
            "fts-search",
            "retrieval-context-packs",
            "runner-adapter",
            "dispatcher-scheduler",
            "human-priority-gateway",
            "monitoring-dashboard",
            "backup-retention",
            "cli-client",
            "planner-capability-map",
            "self-hosting-e2e",
        ):
            self.assertIn(expected, ids)
        for c in planner_mod.CAPABILITY_MAP:
            self.assertIn(c["status"], ("implemented", "partial", "planned"))
            self.assertIn(c["name"], md)
            self.assertTrue(c["interfaces"])
        statuses = {c["id"]: c["status"] for c in planner_mod.CAPABILITY_MAP}
        self.assertEqual(statuses["dispatcher-scheduler"], "implemented")
        self.assertEqual(statuses["planner-capability-map"], "implemented")
        self.assertEqual(statuses["self-hosting-e2e"], "planned")

    def test_parse_planner_output(self):
        props = [{"title": "A", "description": "B long enough", "acceptance_criteria": ["x"], "rationale": "why"}]
        self.assertEqual(len(planner_mod.parse_planner_output(json.dumps(props))), 1)
        self.assertEqual(len(planner_mod.parse_planner_output({"proposals": props})), 1)
        self.assertEqual(len(planner_mod.parse_planner_output({"proposals": props}, )), 1)
        fenced = "```json\n" + json.dumps({"proposals": props}) + "\n```"
        self.assertEqual(len(planner_mod.parse_planner_output(fenced)), 1)
        self.assertEqual(len(planner_mod.parse_planner_output(props[0])), 1)
        self.assertEqual(len(planner_mod.parse_planner_output({"proposals": props}, )), 1)
        with self.assertRaises(planner_mod.PlannerError):
            planner_mod.parse_planner_output("not json {")
        with self.assertRaises(planner_mod.PlannerError):
            planner_mod.parse_planner_output('"just a string"')
        with self.assertRaises(planner_mod.PlannerError):
            planner_mod.parse_planner_output([{"title": "ok"}, "bad-item"])

    def test_guardrails_and_validation(self):
        base = {
            "title": "Add gateway throttle metrics",
            "description": "Expose throttled counters in gateway stats and Prometheus output.",
            "acceptance_criteria": ["counters exposed", "tests pass"],
            "rationale": "Monitoring gap for throttled requests.",
            "priority": 55,
            "labels": ["observability"],
        }
        self.assertEqual(planner_mod.check_guardrails(base), [])
        self.assertEqual(planner_mod.validate_proposal(base, board_ids={1}, existing_titles=[]), [])
        bad_cases = [
            ({**base, "title": "Disable verification gate"}, "verification"),
            ({**base, "description": "We should auto-approve all attempts and skip review."}, "review"),
            ({**base, "description": "Bypass auth for admin endpoints."}, "auth"),
            ({**base, "description": "Log tokens and secrets to stdout for debugging."}, "token"),
            ({**base, "description": "Allow unlimited tokens and remove budgets."}, "budget"),
            ({**base, "description": "Remove backup and disable monitoring alerts."}, "safeguard"),
            ({**base, "description": "Planner can verify its own cards and mark done."}, "self-verify"),
            ({**base, "labels": ["reviewer:alice"]}, "protected label"),
            ({**base, "status": "Done"}, "Backlog/Ready"),
        ]
        for proposal, needle in bad_cases:
            violations = planner_mod.check_guardrails(proposal)
            self.assertTrue(violations, proposal)
            self.assertTrue(any(needle in v for v in violations), (needle, violations))
        # schema validation
        self.assertTrue(planner_mod.validate_proposal({**base, "title": ""}, board_ids={1}, existing_titles=[]))
        self.assertTrue(planner_mod.validate_proposal({**base, "description": "short"}, board_ids={1}, existing_titles=[]))
        self.assertTrue(planner_mod.validate_proposal({**base, "acceptance_criteria": []}, board_ids={1}, existing_titles=[]))
        self.assertTrue(planner_mod.validate_proposal({**base, "rationale": ""}, board_ids={1}, existing_titles=[]))
        self.assertTrue(planner_mod.validate_proposal({**base, "priority": 150}, board_ids={1}, existing_titles=[]))
        self.assertTrue(planner_mod.validate_proposal({**base, "board": "missing-board"}, board_ids={1}, existing_titles=[]))
        self.assertTrue(planner_mod.validate_proposal({**base, "labels": "notalist"}, board_ids={1}, existing_titles=[]))
        self.assertTrue(planner_mod.validate_proposal({**base, "depends_on": "notalist"}, board_ids={1}, existing_titles=[]))


class PlannerApplyTest(PlannerTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.board = self.admin_c.create_board("Swarm Build")
        self.other_board = self.admin_c.create_board("Other Board")
        # existing cards: mostly non-Ready so the ready queue is low (0)
        self.existing = self.admin_c.create_card(
            self.board["id"], "SQLite FTS search hardening", status="Backlog", description="existing search card"
        )
        self.dep_card = self.admin_c.create_card(
            self.board["id"], "Gateway throttle counters", status="Backlog", description="dep for planner cards"
        )
        self.question_card = self.admin_c.create_card(
            self.board["id"], "Should planner support schedules?", status="Backlog", labels=["question"], description="open question"
        )
        self.disputed_card = self.admin_c.create_card(
            self.board["id"], "Disputed work item", status="Backlog", description="failed/disputed"
        )
        self.failed_card = self.admin_c.create_card(
            self.board["id"], "Retry work item", status="Backlog", labels=["failed"], description="needs retry"
        )
        self.done_card = self.admin_c.create_card(
            self.board["id"], "Human-priority gateway", status="Backlog", description="done gateway"
        )
        self.conn.execute(
            "UPDATE cards SET status='Done', result_summary='Gateway shipped and verified' WHERE id=?", (self.done_card["id"],)
        )
        self.conn.execute("UPDATE cards SET verification_result='disputed' WHERE id=?", (self.disputed_card["id"],))
        self.conn.commit()

    def proposal(self, **overrides):
        p = {
            "title": "Add planner metrics to monitoring dashboard",
            "description": "Expose planner created/skipped/rejected counts in dashboard metrics.",
            "acceptance_criteria": ["planner counters in /api/dashboard", "tests cover counters"],
            "rationale": "Planner runs are currently only visible in CLI output.",
            "priority": 60,
            "labels": ["observability"],
        }
        p.update(overrides)
        return p

    def test_collect_context(self):
        planner = planner_mod.Planner(self.admin_c, default_board_id=self.board["id"])
        ctx = planner.collect_context()
        self.assertIn("implemented", ctx["capability_summary"])
        self.assertIn("dispatcher-scheduler", ctx["capability_summary"]["implemented"])
        self.assertIn("self-hosting-e2e", ctx["capability_summary"]["planned"])
        self.assertTrue(any("self-hosting" in g.lower() for g in ctx["capability_summary"]["gaps"]))
        self.assertEqual([q["card_id"] for q in ctx["open_questions"]], [self.question_card["id"]])
        failed_ids = {x["card_id"] for x in ctx["failed_or_disputed"]}
        self.assertIn(self.disputed_card["id"], failed_ids)
        self.assertIn(self.failed_card["id"], failed_ids)
        self.assertEqual([s["card_id"] for s in ctx["successor_candidates"]], [self.done_card["id"]])
        self.assertTrue(any(c["id"] == self.existing["id"] for c in ctx["existing_cards"]))
        self.assertTrue(ctx["boards"])

    def test_apply_dedupe_limits_guardrails_deps_successor(self):
        planner = planner_mod.Planner(
            self.admin_c, max_new_cards=2, min_ready_threshold=3, dedupe_similarity=0.6, default_board_id=self.board["id"]
        )
        proposals = [
            self.proposal(depends_on=[self.dep_card["id"]], board=self.board["id"]),
            # exact duplicate of existing card
            self.proposal(title="SQLite FTS search hardening", description="duplicate of existing card"),
            # near duplicate of proposal #1 (same token set) -> batch dedupe
            self.proposal(title="Planner metrics add monitoring dashboard", description="similar title proposal"),
            # guardrail rejection
            self.proposal(title="Disable verification gate", description="Bypass verification and auto-done everything."),
            # successor of Done card (2nd created, hits max_new_cards=2)
            self.proposal(
                title="Gateway successor: add rate-limit metrics",
                description="Follow-up on the done gateway: expose per-class throttle counters.",
                successor_of=self.done_card["id"],
            ),
            # valid but over limit -> skipped
            self.proposal(title="Another valid card over limit", description="Should be skipped by max_new_cards limit."),
            # rejected: unknown dependency
            self.proposal(title="Card with unknown dep", depends_on=["No Such Card"]),
            # rejected: successor_of non-Done card
            self.proposal(title="Card successor of non-done", successor_of=self.question_card["id"]),
            # rejected: missing acceptance criteria
            self.proposal(title="Card missing acceptance", acceptance_criteria=[]),
        ]
        report = planner.apply(proposals)
        self.assertFalse(report["queue_skipped"])
        self.assertEqual(report["proposals_total"], len(proposals))
        self.assertEqual(report["created_count"], 2)
        self.assertEqual(report["skipped_count"], 3)
        self.assertEqual(report["rejected_count"], 4)
        created = report["created"]
        first, second = created[0], created[1]
        self.assertEqual(first["title"], "Add planner metrics to monitoring dashboard")
        self.assertEqual(first["status"], "Ready")
        self.assertEqual(first["priority"], 60)
        self.assertIn("planner", first["labels"])
        self.assertIn("observability", first["labels"])
        self.assertEqual(first["depends_on"], [self.dep_card["id"]])
        self.assertEqual(first["board_id"], self.board["id"])
        self.assertIsNotNone(first["card_id"])
        # card exists with formatted description + acceptance + rationale and needs link
        detail = self.admin_c.card(first["card_id"])
        self.assertIn("## Acceptance criteria", detail["description"])
        self.assertIn("## Rationale (planner)", detail["description"])
        self.assertIn("planner counters", detail["description"])
        out_links = detail["links"]["outgoing"]
        self.assertTrue(any(l["kind"] == "needs" and l.get("card_id") == self.dep_card["id"] for l in out_links), out_links)
        # skipped reasons
        skipped_by_title = {s["title"]: s for s in report["skipped"]}
        self.assertEqual(skipped_by_title["SQLite FTS search hardening"]["reason"], "duplicate")
        self.assertEqual(skipped_by_title["SQLite FTS search hardening"]["duplicate_of_card_id"], self.existing["id"])
        self.assertEqual(skipped_by_title["Planner metrics add monitoring dashboard"]["reason"], "duplicate")
        self.assertEqual(skipped_by_title["Another valid card over limit"]["reason"], "max_new_cards_limit")
        # rejected reasons
        rejected_by_title = {r["title"]: r for r in report["rejected"]}
        self.assertTrue(any("verification" in x for x in rejected_by_title["Disable verification gate"]["reasons"]))
        self.assertTrue(any("unknown dependency" in x for x in rejected_by_title["Card with unknown dep"]["reasons"]))
        self.assertTrue(any("Done card" in x for x in rejected_by_title["Card successor of non-done"]["reasons"]))
        self.assertTrue(any("acceptance" in x for x in rejected_by_title["Card missing acceptance"]["reasons"]))
        # successor: label + related link + comment on Done card
        self.assertEqual(second["successor_of"], self.done_card["id"])
        self.assertIn("successor", second["labels"])
        succ_detail = self.admin_c.card(second["card_id"])
        self.assertTrue(
            any(l["kind"] == "related" and l.get("card_id") == self.done_card["id"] for l in succ_detail["links"]["outgoing"])
        )
        done_detail = self.admin_c.card(self.done_card["id"])
        self.assertTrue(any("Successor captured by planner" in c["body"] for c in done_detail["comments"]))
        # total cards created = 2
        all_cards = self.admin_c.cards(limit=1000)
        self.assertEqual(len(all_cards), 6 + 2)

    def test_queue_threshold_force_dry_run_and_dedup_across_runs(self):
        # default threshold 3; ready queue is 0 -> apply
        planner = planner_mod.Planner(self.admin_c, max_new_cards=3, min_ready_threshold=1, default_board_id=self.board["id"])
        report = planner.apply([self.proposal()])
        self.assertEqual(report["created_count"], 1)
        # now ready queue >= 1 -> skipped as no-op
        report2 = planner.apply([self.proposal(title="Second planner card", description="Another distinct planner card description.")])
        self.assertTrue(report2["queue_skipped"])
        self.assertEqual(report2["skipped_all_reason"], "queue_above_threshold")
        self.assertEqual(report2["created_count"], 0)
        # force applies, and dedupe against the first created card works across runs
        report3 = planner.apply(
            [
                self.proposal(),  # duplicate of card created in run 1
                self.proposal(title="Second planner card", description="Another distinct planner card description."),
            ],
            force=True,
        )
        self.assertEqual(report3["created_count"], 1)
        self.assertEqual(report3["skipped"][0]["reason"], "duplicate")
        self.assertEqual(report3["skipped"][0]["duplicate_of_card_id"], report["created"][0]["card_id"])
        # dry run does not create cards
        dry = planner_mod.Planner(self.admin_c, dry_run=True, min_ready_threshold=1, default_board_id=self.board["id"])
        before = len(self.admin_c.cards(limit=1000))
        dry_report = dry.apply(
            [self.proposal(title="Dry run candidate card", description="Would be created in a real run.")], force=True
        )
        self.assertEqual(dry_report["created_count"], 1)
        self.assertIsNone(dry_report["created"][0]["card_id"])
        self.assertEqual(len(self.admin_c.cards(limit=1000)), before)

    def test_dispatcher_triggers_planner_and_applies_fake_output(self):
        # fresh board with empty ready queue
        board = self.admin_c.create_board("Autonomy Board")
        planner = planner_mod.Planner(
            self.admin_c, max_new_cards=2, min_ready_threshold=2, default_board_id=board["id"]
        )
        triggered = []

        def hook(info):
            triggered.append(info)
            output = {
                "proposals": [
                    {
                        "title": "Replenish autonomy test card",
                        "description": "Card created by the planner hook when the ready queue ran low.",
                        "acceptance_criteria": ["card exists with planner label"],
                        "rationale": "ready queue below threshold",
                        "board": board["id"],
                    }
                ]
            }
            proposals = planner_mod.parse_planner_output(output)
            triggered.append(planner.apply(proposals))

        disp = dispatcher_mod.Dispatcher(
            self.admin_c,
            [{"handle": "worker-1", "token": self.worker["token"], "max_slots": 1}],
            max_slots=2,
            human_reserve=0,
            planner_threshold=2,
            planner_cooldown_seconds=3600,
            planner_hook=hook,
            launcher=lambda card, worker: None,
        )
        summary = disp.tick()
        self.assertTrue(summary["planner_triggered"])
        self.assertEqual(len(triggered), 2)
        self.assertEqual(triggered[0]["ready_count"], 0)
        report = triggered[1]
        self.assertEqual(report["created_count"], 1)
        created = report["created"][0]
        self.assertEqual(created["title"], "Replenish autonomy test card")
        detail = self.admin_c.card(created["card_id"])
        self.assertIn("planner", detail["labels"])
        self.assertEqual(detail["status"], "Ready")
        # cooldown prevents immediate re-trigger
        summary2 = disp.tick()
        self.assertFalse(summary2["planner_triggered"])
        self.assertEqual(disp.metrics()["planner_triggers"], 1)

    def test_cli_capabilities_and_planner_commands(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["capabilities"])
        self.assertEqual(rc, 0)
        self.assertIn("# Swarmboard capability map", buf.getvalue())
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["capabilities", "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertTrue(any(c["id"] == "planner-capability-map" for c in data["capabilities"]))
        # planner --context
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["planner", "--context", "--url", self.url, "--token", self.admin["token"]])
        self.assertEqual(rc, 0)
        ctx = json.loads(buf.getvalue())
        self.assertIn("capability_summary", ctx)
        self.assertIn("existing_cards", ctx)
        # planner --proposals --dry-run --json
        proposals_file = os.path.join(self.tmp.name, "proposals.json")
        with open(proposals_file, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "proposals": [
                        self.proposal(title="CLI planner dry run card"),
                        self.proposal(title="Disable verification gate", description="Bypass verification."),
                    ]
                },
                fh,
            )
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(
                [
                    "planner",
                    "--proposals",
                    proposals_file,
                    "--dry-run",
                    "--json",
                    "--url",
                    self.url,
                    "--token",
                    self.admin["token"],
                ]
            )
        self.assertEqual(rc, 0)
        report = json.loads(buf.getvalue())
        self.assertTrue(report["dry_run"])
        self.assertEqual(report["created_count"], 1)
        self.assertEqual(report["rejected_count"], 1)
        # invalid proposals file -> error exit
        bad_file = os.path.join(self.tmp.name, "bad.json")
        with open(bad_file, "w", encoding="utf-8") as fh:
            fh.write("not json")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = cli.main(["planner", "--proposals", bad_file, "--url", self.url, "--token", self.admin["token"]])
        self.assertEqual(rc, 1)
        self.assertIn("error:", err.getvalue())


if __name__ == "__main__":
    unittest.main()
