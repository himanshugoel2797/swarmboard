"""Autonomous exploration loop: idle human + idle project -> exploration plan card (research/bug-fix proposals)."""

from __future__ import annotations

import os
import tempfile
import unittest

from swarmboard import db, dispatcher, service


class FakeProxy:
    def __init__(self, active=False):
        self.active = active

    def human_active(self):
        return self.active


class FakeProxyApp:
    """ProxyApp-shaped object: human_active lives on .policy (as in the real server)."""
    def __init__(self, active=False):
        self.policy = FakeProxy(active)


class ExplorationLoopTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "t.db")
        self.storage = os.path.join(self.tmp.name, "storage")
        os.makedirs(self.storage)
        db.init_db(self.db_path)
        self.conn = db.connect(self.db_path)
        self.human = service.create_actor(self.conn, "operator", "human")
        self.planner = service.create_actor(self.conn, "planner-1", "agent", "Planner 1", role="planner")
        self.hr = service._get_actor_row(self.conn, self.human["id"])
        self.project = service.create_project(self.conn, self.hr, "Research Project", description="Explore ideas", autonomy="auto")
        self.board = service.create_board(self.conn, self.hr, self.project["id"], "Main")
        self.paths = {"db_path": self.db_path, "storage_dir": self.storage}
        self.cfg = {
            "agents": {
                "exploration": {
                    "enabled": True,
                    "idle_only": True,
                    "cooldown_seconds": 600,
                    "max_cycles_per_hour": 2,
                    "max_projects_per_cycle": 1,
                    "max_proposals": 4,
                    "project_ids": [],
                },
                "workers": [{"handle": "planner-1", "role": "planner"}],
            }
        }

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _plans(self):
        rows = self.conn.execute("SELECT * FROM cards WHERE kind='plan' ORDER BY id").fetchall()
        return [dict(r) for r in rows]

    def test_creates_exploration_plan_when_human_idle_and_project_idle(self):
        created = dispatcher.run_exploration_cycle(self.paths, self.cfg, proxy=FakeProxy(active=False), conn=self.conn)
        self.assertEqual(len(created), 1)
        plans = self._plans()
        self.assertEqual(len(plans), 1)
        self.assertEqual(plans[0]["status"], "Pending")
        self.assertTrue(plans[0]["title"].startswith("Explore: Research Project"))
        self.assertIn("Autonomous exploration cycle", plans[0]["description"])
        self.assertIn("Bug/fix review", plans[0]["description"])
        self.assertIn("Research and iterative development", plans[0]["description"])
        self.assertIn("at most 4 new tasks", plans[0]["description"])
        ev = self.conn.execute("SELECT * FROM events WHERE type='exploration_requested'").fetchall()
        self.assertEqual(len(ev), 1)
        # planner can claim the plan card through the normal planner flow
        self.assertEqual(plans[0]["kind"], "plan")

    def test_does_not_run_while_human_active_or_disabled(self):
        self.assertEqual(dispatcher.run_exploration_cycle(self.paths, self.cfg, proxy=FakeProxy(active=True), conn=self.conn), [])
        # ProxyApp exposes human_active() on .policy, not directly
        self.assertEqual(dispatcher.run_exploration_cycle(self.paths, self.cfg, proxy=FakeProxyApp(active=True), conn=self.conn), [])
        self.assertEqual(len(dispatcher.run_exploration_cycle(self.paths, self.cfg, proxy=FakeProxyApp(active=False), conn=self.conn)), 1)
        cfg2 = {**self.cfg, "agents": {**self.cfg["agents"], "exploration": {**self.cfg["agents"]["exploration"], "enabled": False}}}
        self.assertEqual(dispatcher.run_exploration_cycle(self.paths, cfg2, proxy=FakeProxy(active=False), conn=self.conn), [])
        self.assertEqual(len(self._plans()), 1)

    def test_does_not_run_with_active_or_pending_work_or_backlog(self):
        # pending task blocks exploration
        t = service.create_card(self.conn, self.hr, self.board["id"], "Existing task", acceptance_criteria="a", verification_instructions="v", status="Pending")
        self.assertEqual(dispatcher.run_exploration_cycle(self.paths, self.cfg, proxy=FakeProxy(active=False), conn=self.conn), [])
        # active (In Progress) blocks
        self.conn.execute("UPDATE cards SET status='In Progress' WHERE id=?", (t["id"],))
        self.assertEqual(dispatcher.run_exploration_cycle(self.paths, self.cfg, proxy=FakeProxy(active=False), conn=self.conn), [])
        # Done leaves project idle again
        self.conn.execute("UPDATE cards SET status='Done' WHERE id=?", (t["id"],))
        self.assertEqual(len(dispatcher.run_exploration_cycle(self.paths, self.cfg, proxy=FakeProxy(active=False), conn=self.conn)), 1)

    def test_cooldown_rate_limit_and_paused_project(self):
        created = dispatcher.run_exploration_cycle(self.paths, self.cfg, proxy=FakeProxy(active=False), conn=self.conn)
        self.assertEqual(len(created), 1)
        # second call: active pending plan card blocks
        self.assertEqual(dispatcher.run_exploration_cycle(self.paths, self.cfg, proxy=FakeProxy(active=False), conn=self.conn), [])
        # mark plan done and expire event -> cooldown still blocks
        self.conn.execute("UPDATE cards SET status='Done' WHERE kind='plan'")
        self.assertEqual(dispatcher.run_exploration_cycle(self.paths, self.cfg, proxy=FakeProxy(active=False), conn=self.conn), [])
        # expire event beyond cooldown: next cycle allowed; max_cycles_per_hour=2 stops the third
        self.conn.execute("UPDATE events SET created_at=created_at-1000 WHERE type='exploration_requested'")
        self.conn.execute("UPDATE cards SET status='Done' WHERE kind='plan'")
        created2 = dispatcher.run_exploration_cycle(self.paths, self.cfg, proxy=FakeProxy(active=False), conn=self.conn)
        self.assertEqual(len(created2), 1)
        self.conn.execute("UPDATE cards SET status='Done' WHERE kind='plan'")
        self.conn.execute("UPDATE events SET created_at=created_at-1000 WHERE type='exploration_requested'")
        # two events within the hour -> max_cycles_per_hour=2 blocks a third
        self.assertEqual(dispatcher.run_exploration_cycle(self.paths, self.cfg, proxy=FakeProxy(active=False), conn=self.conn), [])
        # paused project is skipped even with a fresh config
        self.conn.execute("DELETE FROM events WHERE type='exploration_requested'")
        self.conn.execute("UPDATE cards SET status='Done' WHERE kind='plan'")
        service.set_project_paused(self.conn, self.hr, self.project["id"], True)
        self.assertEqual(dispatcher.run_exploration_cycle(self.paths, self.cfg, proxy=FakeProxy(active=False), conn=self.conn), [])


if __name__ == "__main__":
    unittest.main()
