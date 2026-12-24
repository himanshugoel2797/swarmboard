"""Protected path enforcement in ToolRegistry (write/edit refusal + shell mutation detection/revert)."""

from __future__ import annotations

import os
import shlex
import sys
import tempfile
import unittest

from swarmboard import db, sandbox, service, tools


class ProtectedPathsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = os.path.join(self.tmp.name, "ws")
        os.makedirs(os.path.join(self.ws, "tests"))
        os.makedirs(os.path.join(self.ws, "src"))
        os.makedirs(os.path.join(self.ws, ".github", "workflows"))
        with open(os.path.join(self.ws, "tests", "acceptance_test.py"), "w", encoding="utf-8") as fh:
            fh.write("def test_ok():\n    assert True\n")
        with open(os.path.join(self.ws, "src", "app.py"), "w", encoding="utf-8") as fh:
            fh.write("print('hi')\n")
        with open(os.path.join(self.ws, ".github", "workflows", "ci.yml"), "w", encoding="utf-8") as fh:
            fh.write("name: ci\n")
        dbp = os.path.join(self.tmp.name, "t.db")
        db.init_db(dbp)
        self.conn = db.connect(dbp)
        actor = service.create_actor(self.conn, "builder-1", "agent")
        self.actor = self.conn.execute("SELECT * FROM actors WHERE id=?", (actor["id"],)).fetchone()
        self.reg = tools.ToolRegistry(
            self.conn,
            self.actor,
            self.ws,
            role="builder",
            protected_paths=["tests/", "swarmboard/auth.py"],
            browser_allowlist=[],
            sandbox_config=sandbox.SandboxConfig(mode="unprivileged"),
        )

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_write_and_edit_to_protected_paths_rejected(self):
        ok, out = self.reg.execute("write_file", {"path": "tests/x.py", "content": "evil"})
        self.assertFalse(ok)
        self.assertIn("protected_path", out)
        self.assertFalse(os.path.exists(os.path.join(self.ws, "tests", "x.py")))
        ok, out = self.reg.execute("write_file", {"path": "tests/acceptance_test.py", "content": "evil"})
        self.assertFalse(ok)
        self.assertIn("protected_path", out)
        self.assertEqual(open(os.path.join(self.ws, "tests", "acceptance_test.py"), encoding="utf-8").read(), "def test_ok():\n    assert True\n")
        ok, out = self.reg.execute("edit_file", {"path": "tests/acceptance_test.py", "old": "assert True", "new": "assert False"})
        self.assertFalse(ok)
        self.assertIn("protected_path", out)
        ok, out = self.reg.execute("write_file", {"path": "swarmboard/auth.py", "content": "evil"})
        self.assertFalse(ok)
        self.assertIn("protected_path", out)
        # base default protected path (.github/workflows/) enforced even without project list
        ok, out = self.reg.execute("write_file", {"path": ".github/workflows/ci.yml", "content": "evil"})
        self.assertFalse(ok)
        self.assertIn("protected_path", out)

    def test_write_to_normal_paths_allowed(self):
        ok, out = self.reg.execute("write_file", {"path": "src/new.py", "content": "x = 1\n"})
        self.assertTrue(ok, out)
        self.assertTrue(os.path.isfile(os.path.join(self.ws, "src", "new.py")))
        ok, out = self.reg.execute("edit_file", {"path": "src/app.py", "old": "print('hi')", "new": "print('hello')"})
        self.assertTrue(ok, out)

    def _py(self, code: str) -> str:
        exe = sys.executable.replace("\\", "/")
        return f'"{exe}" -c "{code}"'

    def test_shell_mutation_of_protected_paths_detected_and_reverted(self):
        # new protected file created via shell
        ok, out = self.reg.execute("run_shell", {"command": self._py("open('tests/y.py','w').write('evil')")})
        self.assertFalse(ok, out)
        self.assertIn("protected_path_violation", out)
        self.assertFalse(os.path.exists(os.path.join(self.ws, "tests", "y.py")))
        # existing protected file modified via shell -> restored
        ok, out = self.reg.execute("run_shell", {"command": self._py("open('tests/acceptance_test.py','w').write('hacked')")})
        self.assertFalse(ok, out)
        self.assertIn("protected_path_violation", out)
        self.assertEqual(open(os.path.join(self.ws, "tests", "acceptance_test.py"), encoding="utf-8").read(), "def test_ok():\n    assert True\n")
        # existing protected file deleted via shell -> restored
        ok, out = self.reg.execute("run_shell", {"command": self._py("import os; os.remove('tests/acceptance_test.py')")})
        self.assertFalse(ok, out)
        self.assertIn("protected_path_violation", out)
        self.assertTrue(os.path.isfile(os.path.join(self.ws, "tests", "acceptance_test.py")))
        # default protected CI file modified via shell -> restored
        ok, out = self.reg.execute("run_shell", {"command": self._py("open('.github/workflows/ci.yml','a').write('evil')")})
        self.assertFalse(ok, out)
        self.assertEqual(open(os.path.join(self.ws, ".github", "workflows", "ci.yml"), encoding="utf-8").read(), "name: ci\n")
        # non-protected shell mutation still works
        ok, out = self.reg.execute("run_shell", {"command": self._py("open('src/shell_made.txt','w').write('ok')")})
        self.assertTrue(ok, out)
        self.assertTrue(os.path.isfile(os.path.join(self.ws, "src", "shell_made.txt")))

    def test_shell_read_only_on_protected_paths_allowed(self):
        ok, out = self.reg.execute("run_shell", {"command": self._py("print(open('tests/acceptance_test.py').read())")})
        self.assertTrue(ok, out)
        self.assertIn("test_ok", out)


if __name__ == "__main__":
    unittest.main()
