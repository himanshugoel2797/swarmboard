import os, tempfile, unittest
from swarmboard import sandbox

class SandboxMaskingTest(unittest.TestCase):
    def test_workspace_root_masked_with_tmpfs_before_bind(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "workspaces")
            ws = os.path.join(root, "builder-1", "card-1-attempt-1")
            os.makedirs(ws)
            cfg = sandbox.SandboxConfig(network="none", workspace_root=root)
            argv = sandbox.build_bwrap_argv("bwrap", "echo hi", ws, cfg)
            self.assertIn("--tmpfs", argv)
            i = argv.index("--tmpfs", argv.index("--tmpfs") + 1)  # second tmpfs is the data-dir mask
            self.assertEqual(argv[i + 1], os.path.dirname(os.path.realpath(root)))
            self.assertLess(i, argv.index("--bind"))
            self.assertIn(ws, argv)
            self.assertIn("--dir", argv)
            self.assertEqual(argv[-3:], ["/bin/sh", "-c", "echo hi"])

if __name__ == "__main__":
    unittest.main()
