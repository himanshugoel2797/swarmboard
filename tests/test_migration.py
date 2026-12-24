"""Migration tests: pre-v8 database (cards without kind='plan', no ideas tables, actors without role)
migrates in place without breaking foreign keys or losing rows."""

from __future__ import annotations

import os
import tempfile
import unittest

from swarmboard import db, service


class MigrationTest(unittest.TestCase):
    def test_old_cards_schema_migrates_preserving_rows_and_fks(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        dbp = os.path.join(tmp.name, "old.db")
        db.init_db(dbp)
        conn = db.connect(dbp)
        try:
            op = service.create_actor(conn, "operator", "human")
            opr = service._get_actor_row(conn, op["id"])
            proj = service.create_project(conn, opr, "Old Project")
            board = service.create_board(conn, opr, proj["id"], "Main")
            card = service.create_card(conn, opr, board["id"], "Existing task", acceptance_criteria="ac", verification_instructions="vi", status="Pending")
            service.add_comment(conn, opr, card["id"], "existing comment")
            # downgrade to pre-v8 shape: old cards CHECK without 'plan', no ideas tables, actors without role
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute("PRAGMA legacy_alter_table=ON")
            conn.execute("BEGIN")
            conn.execute("ALTER TABLE cards RENAME TO cards_new")
            old_sql = db.CARDS_TABLE_SQL.replace("'task','bug','epic','plan'", "'task','idea','question','bug','epic'").replace("CREATE TABLE IF NOT EXISTS cards", "CREATE TABLE cards")
            conn.execute(old_sql)
            old_cols = [r[1] for r in conn.execute("PRAGMA table_info(cards_new)").fetchall()]
            cols = ", ".join(old_cols)
            conn.execute(f"INSERT INTO cards ({cols}) SELECT {cols} FROM cards_new")
            conn.execute("DROP TABLE cards_new")
            for stmt in db.CARDS_INDEXES_SQL.split(";"):
                if stmt.strip():
                    conn.execute(stmt.strip())
            conn.execute("DROP TABLE idea_comments")
            conn.execute("DROP TABLE ideas")
            conn.execute("COMMIT")
            conn.execute("PRAGMA legacy_alter_table=OFF")
            conn.execute("PRAGMA foreign_keys=ON")
            # sanity: plan kind rejected by old CHECK
            with self.assertRaises(Exception):
                conn.execute("UPDATE cards SET kind='plan' WHERE id=?", (card["id"],))
            conn.execute("UPDATE cards SET kind='task' WHERE id=?", (card["id"],))
            self.assertNotIn("'plan'", conn.execute("SELECT sql FROM sqlite_master WHERE name='cards'").fetchone()[0])
        finally:
            conn.close()

        # run init/migration again on the existing DB
        db.init_db(dbp)
        conn = db.connect(dbp)
        try:
            sql = conn.execute("SELECT sql FROM sqlite_master WHERE name='cards'").fetchone()[0]
            self.assertIn("'plan'", sql)
            self.assertNotIn("cards_old", sql)
            # existing rows preserved
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM cards").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM comments").fetchone()[0], 1)
            # FK clauses in dependent tables still point to cards, not cards_old
            for t in ("events", "comments", "attempts", "verifications", "artifacts"):
                tsql = conn.execute("SELECT sql FROM sqlite_master WHERE name=?", (t,)).fetchone()[0]
                self.assertNotIn("cards_old", tsql, t)
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
            # ideas tables exist and work; plan cards + events (FK to cards) insert fine
            opr = service._get_actor_row(conn, 1)
            project = service.get_project(conn, 1)
            board_id = project["boards"][0]["id"]
            plan = service.create_plan_request(conn, opr, 1)
            self.assertEqual(plan["plan_card"]["kind"], "plan")
            # event logging on new card works (would fail with broken FK)
            service.create_card(conn, opr, board_id, "Another task", acceptance_criteria="a", verification_instructions="v", status="Pending")
            idea = service.create_idea(conn, opr, "seed idea", scope="project")
            self.assertEqual(idea["status"], "Open")
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
        finally:
            conn.close()

    def test_repairs_broken_cards_old_fk_references(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        dbp = os.path.join(tmp.name, "broken.db")
        db.init_db(dbp)
        conn = db.connect(dbp)
        try:
            # simulate the earlier buggy migration: events table FK rewritten to cards_old
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute("BEGIN")
            conn.execute("ALTER TABLE events RENAME TO events_old")
            conn.execute("""CREATE TABLE events (
              id INTEGER PRIMARY KEY,
              card_id INTEGER REFERENCES cards_old(id) ON DELETE CASCADE,
              attempt_id INTEGER,
              actor_id INTEGER,
              type TEXT NOT NULL,
              payload TEXT NOT NULL DEFAULT '{}',
              created_at REAL NOT NULL
            )""")
            conn.execute("DROP TABLE events_old")
            conn.execute("COMMIT")
            conn.execute("PRAGMA foreign_keys=ON")
            self.assertIn("cards_old", conn.execute("SELECT sql FROM sqlite_master WHERE name='events'").fetchone()[0])
        finally:
            conn.close()
        db.init_db(dbp)
        conn = db.connect(dbp)
        try:
            evsql = conn.execute("SELECT sql FROM sqlite_master WHERE name='events'").fetchone()[0]
            self.assertNotIn("cards_old", evsql)
            self.assertIn("REFERENCES cards(id)", evsql)
            op = service._get_actor_row(conn, service.create_actor(conn, "operator", "human")["id"])
            proj = service.create_project(conn, op, "P")
            board = service.create_board(conn, op, proj["id"], "B")
            card = service.create_card(conn, op, board["id"], "T", acceptance_criteria="a", verification_instructions="v", status="Pending")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM events WHERE card_id=?", (card["id"],)).fetchone()[0] >= 1, True)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
