from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
import unittest

from swarmboard import sandbox


def py_cmd(code: str) -> str:
    return f'"{sys.executable}" -c "{code}"'


class SandboxShellTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = os.path.realpath(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_info_and_bwrap_argv(self):
        info = sandbox.sandbox_info(sandbox.SandboxConfig(mode="unprivileged"))
        self.assertEqual(info["mode"], "unprivileged")
        self.assertFalse(info["strong_isolation"])
        self.assertFalse(info["network_isolated"])
        self.assertIn("weaker", info["notes"].lower())
        argv = sandbox.build_bwrap_argv("bwrap", "echo hi", self.ws, sandbox.SandboxConfig(network="none"))
        self.assertEqual(argv[0], "bwrap")
        self.assertIn("--die-with-parent", argv)
        self.assertIn("--unshare-pid", argv)
        self.assertIn("--unshare-net", argv)
        self.assertIn("--ro-bind", argv)
        self.assertIn("--bind", argv)
        self.assertIn(self.ws, argv)
        self.assertIn("--chdir", argv)
        self.assertIn("--cap-drop", argv)
        self.assertIn("--clearenv", argv)
        self.assertEqual(argv[-3:], ["/bin/sh", "-c", "echo hi"])
        argv_host = sandbox.build_bwrap_argv("bwrap", "echo hi", self.ws, sandbox.SandboxConfig(network="host"))
        self.assertNotIn("--unshare-net", argv_host)
        with self.assertRaises(ValueError):
            sandbox.SandboxConfig(mode="bad")
        with self.assertRaises(ValueError):
            sandbox.SandboxConfig(network="bad")

    def test_run_shell_echo_cwd_env_and_ok(self):
        cfg = sandbox.SandboxConfig(mode="unprivileged")
        os.environ["SWARMBOARD_TEST_SECRET"] = "do-not-leak"
        try:
            res = sandbox.run_shell(py_cmd("import os; print(os.getcwd()); print(os.environ.get('SWARMBOARD_TEST_SECRET'))"), self.ws, config=cfg)
        finally:
            os.environ.pop("SWARMBOARD_TEST_SECRET", None)
        self.assertEqual(res["exit_code"], 0)
        self.assertTrue(res["ok"])
        self.assertFalse(res["timed_out"])
        self.assertEqual(res["mode"], "unprivileged")
        self.assertEqual(res["isolation"], "weak_fallback")
        lines = res["stdout"].strip().splitlines()
        self.assertEqual(os.path.realpath(lines[0]), self.ws)
        self.assertEqual(lines[1], "None")
        # non-zero exit
        res2 = sandbox.run_shell(py_cmd("import sys; sys.exit(3)"), self.ws, config=cfg)
        self.assertEqual(res2["exit_code"], 3)
        self.assertFalse(res2["ok"])
        # env extra passed explicitly
        res3 = sandbox.run_shell(py_cmd("import os; print(os.environ.get('FOO'))"), self.ws, config=cfg, env={"FOO": "bar"})
        self.assertEqual(res3["stdout"].strip(), "bar")

    def test_timeout_cancel_and_output_cap(self):
        cfg = sandbox.SandboxConfig(mode="unprivileged", max_output_bytes=1024, default_timeout_seconds=5.0)
        res = sandbox.run_shell(py_cmd("import time; time.sleep(5)"), self.ws, timeout=0.3, config=cfg)
        self.assertTrue(res["timed_out"])
        self.assertEqual(res["exit_code"], 124)
        self.assertLess(res["duration_ms"], 3000)
        # output truncation
        res2 = sandbox.run_shell(py_cmd("print('x' * 5000)"), self.ws, timeout=5, config=cfg)
        self.assertTrue(res2["ok"])
        self.assertLessEqual(len(res2["stdout"]), 1024)
        self.assertTrue(res2["stdout_truncated"])
        # cancel_event
        ev = threading.Event()

        def cancel():
            time.sleep(0.15)
            ev.set()

        threading.Thread(target=cancel, daemon=True).start()
        res3 = sandbox.run_shell(py_cmd("import time; time.sleep(5)"), self.ws, timeout=5, config=cfg, cancel_event=ev)
        self.assertTrue(res3["cancelled"])
        self.assertEqual(res3["exit_code"], 130)
        self.assertLess(res3["duration_ms"], 3000)

    def test_workspace_validation(self):
        cfg = sandbox.SandboxConfig(mode="unprivileged", workspace_root=self.ws)
        with self.assertRaises(sandbox.SandboxError) as ctx:
            sandbox.run_shell("echo hi", os.path.join(self.ws, "missing"), config=cfg)
        self.assertEqual(ctx.exception.code, "workspace_missing")
        other = tempfile.TemporaryDirectory()
        try:
            with self.assertRaises(sandbox.SandboxError) as ctx:
                sandbox.run_shell("echo hi", other.name, config=cfg)
            self.assertEqual(ctx.exception.code, "workspace_outside_root")
        finally:
            other.cleanup()


class WorkspaceToolsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = os.path.realpath(self.tmp.name)
        self.tools = sandbox.WorkspaceTools(self.ws, max_file_bytes=4096, max_results=50)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_write_read_edit_list_search(self):
        out = self.tools.write_file("src/a.txt", "hello world\nsecond line\n")
        self.assertEqual(out["path"], "src/a.txt")
        self.assertEqual(out["bytes"], len("hello world\nsecond line\n"))
        self.assertEqual(self.tools.read_file("src/a.txt"), "hello world\nsecond line\n")
        edit = self.tools.edit_file("src/a.txt", "world", "swarm")
        self.assertEqual(edit["replaced"], 1)
        self.assertIn("hello swarm", self.tools.read_file("src/a.txt"))
        with self.assertRaises(sandbox.SandboxError) as ctx:
            self.tools.edit_file("src/a.txt", "missing", "x")
        self.assertEqual(ctx.exception.code, "edit_not_found")
        self.tools.write_file("src/sub/b.txt", "second file\n")
        self.tools.write_file(".git/config", "ignored\n")
        listing = self.tools.list_files()
        paths = {x["path"] for x in listing}
        self.assertIn("src/a.txt", paths)
        self.assertIn("src/sub/b.txt", paths)
        self.assertIn("src/sub/", paths)
        self.assertNotIn(".git/config", paths)
        # list cap
        self.assertEqual(len(self.tools.list_files(max_entries=1)), 1)
        hits = self.tools.search_files("swarm", "src")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["path"], "src/a.txt")
        self.assertEqual(hits[0]["line"], 1)
        with self.assertRaises(sandbox.SandboxError) as ctx:
            self.tools.search_files("[unclosed", "src")
        self.assertEqual(ctx.exception.code, "invalid_pattern")
        self.assertEqual(self.tools.search_files("nope"), [])

    def test_path_containment_and_size_limits(self):
        for bad in ("/etc/passwd", "C:\\Windows\\win.ini", "../escape.txt", "a/../../escape.txt", ""):
            with self.subTest(bad=bad):
                with self.assertRaises(sandbox.SandboxError) as ctx:
                    self.tools.write_file(bad, "x")
                self.assertIn(ctx.exception.code, ("path_escape", "invalid_path"))
        with self.assertRaises(sandbox.SandboxError) as ctx:
            self.tools.read_file("missing.txt")
        self.assertEqual(ctx.exception.code, "not_found")
        with self.assertRaises(sandbox.SandboxError) as ctx:
            self.tools.read_file(".")
        self.assertEqual(ctx.exception.code, "not_file")
        # size limits
        with self.assertRaises(sandbox.SandboxError) as ctx:
            self.tools.write_file("big.txt", "x" * 5000)
        self.assertEqual(ctx.exception.code, "file_too_large")
        self.tools.write_file("ok.txt", "x" * 4000)
        # file larger than max_file_bytes created outside tool -> read rejected
        with open(os.path.join(self.ws, "huge.bin"), "wb") as fh:
            fh.write(b"y" * 5000)
        with self.assertRaises(sandbox.SandboxError) as ctx:
            self.tools.read_file("huge.bin")
        self.assertEqual(ctx.exception.code, "file_too_large")
        # symlink escape if supported
        try:
            outside = tempfile.TemporaryDirectory()
            target = os.path.join(outside.name, "secret.txt")
            with open(target, "w", encoding="utf-8") as fh:
                fh.write("secret")
            link = os.path.join(self.ws, "link.txt")
            try:
                os.symlink(target, link)
            except (OSError, NotImplementedError):
                outside.cleanup()
                return
            with self.assertRaises(sandbox.SandboxError) as ctx:
                self.tools.read_file("link.txt")
            self.assertEqual(ctx.exception.code, "path_escape")
            outside.cleanup()
        finally:
            pass


if __name__ == "__main__":
    unittest.main()
