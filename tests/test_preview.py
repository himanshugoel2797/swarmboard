"""Project app preview endpoint (/preview/<project_id>/...) serves project repo working trees safely."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from swarmboard import db, server as server_mod, service


class PreviewTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db_path = os.path.join(cls.tmp.name, "p.db")
        cls.storage = os.path.join(cls.tmp.name, "storage")
        os.makedirs(cls.storage)
        db.init_db(cls.db_path)
        cls.repo = os.path.join(cls.tmp.name, "app-repo")
        os.makedirs(os.path.join(cls.repo, "src"))
        os.makedirs(os.path.join(cls.repo, ".git"))
        with open(os.path.join(cls.repo, "index.html"), "w", encoding="utf-8") as fh:
            fh.write("<!doctype html><html><body><h1>Game</h1><script type='module' src='src/main.js'></script></body></html>")
        with open(os.path.join(cls.repo, "src", "main.js"), "w", encoding="utf-8") as fh:
            fh.write("export const x = 1;\n")
        with open(os.path.join(cls.repo, "src", "style.css"), "w", encoding="utf-8") as fh:
            fh.write("body { color: red; }\n")
        with open(os.path.join(cls.repo, ".git", "config"), "w", encoding="utf-8") as fh:
            fh.write("[core]\n")
        cls.secret = os.path.join(cls.tmp.name, "secret.txt")
        with open(cls.secret, "w", encoding="utf-8") as fh:
            fh.write("TOP SECRET")
        cls.empty_repo = os.path.join(cls.tmp.name, "empty-repo")
        os.makedirs(cls.empty_repo)
        with open(os.path.join(cls.empty_repo, "README.md"), "w", encoding="utf-8") as fh:
            fh.write("# no app here\n")

        conn = db.connect(cls.db_path)
        try:
            op = service.create_actor(conn, "operator", "human", "Operator")
            opr = service._get_actor_row(conn, op["id"])
            cls.token = op["token"]
            cls.app_project = service.create_project(conn, opr, "Driving", repo_path=cls.repo, autonomy="semi_auto")
            cls.empty_project = service.create_project(conn, opr, "NoApp", repo_path=cls.empty_repo, autonomy="semi_auto")
            cls.no_repo_project = service.create_project(conn, opr, "NoRepo", autonomy="semi_auto")
        finally:
            conn.close()
        cls.srv = server_mod.create_server("127.0.0.1", 0, cls.db_path, cls.storage, quiet=True, auth_mode="token")
        cls.port = cls.srv.server_address[1]
        cls.base = f"http://127.0.0.1:{cls.port}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.tmp.cleanup()

    def _get(self, path, token=None):
        req = urllib.request.Request(self.base + path)
        if token:
            req.add_header("Authorization", "Bearer " + token)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    def test_serves_index_and_assets_without_auth(self):
        st, hdrs, body = self._get(f"/preview/{self.app_project['id']}/")
        self.assertEqual(st, 200)
        self.assertIn("text/html", hdrs.get("Content-Type", ""))
        self.assertIn(b"<h1>Game</h1>", body)
        # sandboxed into an opaque origin so project JS cannot read the board's localStorage token
        csp = hdrs.get("Content-Security-Policy", "")
        self.assertIn("sandbox", csp)
        self.assertIn("allow-scripts", csp)
        self.assertNotIn("allow-same-origin", csp)
        self.assertEqual(hdrs.get("Referrer-Policy"), "no-referrer")
        self.assertEqual(hdrs.get("Access-Control-Allow-Origin"), "*")
        st, hdrs, body = self._get(f"/preview/{self.app_project['id']}/src/main.js")
        self.assertEqual(st, 200)
        self.assertIn("javascript", hdrs.get("Content-Type", ""))
        self.assertEqual(body.replace(b"\r\n", b"\n"), b"export const x = 1;\n")
        st, hdrs, body = self._get(f"/preview/{self.app_project['id']}/src/style.css")
        self.assertEqual(st, 200)
        self.assertIn("text/css", hdrs.get("Content-Type", ""))
        # explicit index.html and SPA fallback for extensionless paths
        st, _, body = self._get(f"/preview/{self.app_project['id']}/index.html")
        self.assertEqual(st, 200)
        self.assertIn(b"<h1>Game</h1>", body)
        st, _, body = self._get(f"/preview/{self.app_project['id']}/some/route")
        self.assertEqual(st, 200)
        self.assertIn(b"<h1>Game</h1>", body)

    def test_blocks_traversal_git_and_outside_files(self):
        for bad in (
            f"/preview/{self.app_project['id']}/../secret.txt",
            f"/preview/{self.app_project['id']}/%2e%2e/secret.txt",
            f"/preview/{self.app_project['id']}/src/../../secret.txt",
            f"/preview/{self.app_project['id']}/.git/config",
            f"/preview/{self.app_project['id']}/.git/HEAD",
        ):
            st, _, body = self._get(bad)
            self.assertIn(st, (400, 403, 404), bad)
            self.assertNotIn(b"TOP SECRET", body)
            self.assertNotIn(b"[core]", body)

    def test_redirect_without_trailing_slash(self):
        st, hdrs, body = self._get(f"/preview/{self.app_project['id']}")
        self.assertEqual(st, 308)
        self.assertEqual(hdrs.get("Location"), f"/preview/{self.app_project['id']}/")
        self.assertEqual(body, b"")

    def test_preview_serves_only_web_assets_not_docs_dotfiles_or_secrets(self):
        with open(os.path.join(self.repo, "README.md"), "w", encoding="utf-8") as fh:
            fh.write("# internal notes\n")
        with open(os.path.join(self.repo, ".env"), "w", encoding="utf-8") as fh:
            fh.write("SECRET_TOKEN=abc\n")
        with open(os.path.join(self.repo, "package.json"), "w", encoding="utf-8") as fh:
            fh.write('{"name": "app"}\n')
        st, _, body = self._get(f"/preview/{self.app_project['id']}/README.md")
        self.assertEqual(st, 404)
        self.assertNotIn(b"internal notes", body)
        st, _, body = self._get(f"/preview/{self.app_project['id']}/.env")
        self.assertIn(st, (403, 404))
        self.assertNotIn(b"SECRET_TOKEN", body)
        st, _, body = self._get(f"/preview/{self.app_project['id']}/package.json")
        self.assertEqual(st, 200)
        self.assertIn(b'"name": "app"', body)

    def test_unknown_or_unpreviewable_projects(self):
        st, _, _ = self._get("/preview/99999/")
        self.assertEqual(st, 404)
        st, _, _ = self._get(f"/preview/{self.empty_project['id']}/")
        self.assertEqual(st, 404)
        st, _, _ = self._get(f"/preview/{self.no_repo_project['id']}/")
        self.assertEqual(st, 404)
        st, _, _ = self._get("/preview/not-an-int/")
        self.assertEqual(st, 404)
        st, _, _ = self._get(f"/preview/{self.app_project['id']}/missing.js")
        self.assertEqual(st, 404)

    def test_project_api_exposes_preview_url_when_app_exists(self):
        st, _, body = self._get(f"/api/projects/{self.app_project['id']}", token=self.token)
        self.assertEqual(st, 200)
        proj = json.loads(body.decode())
        self.assertTrue(proj["preview_available"])
        self.assertEqual(proj["preview_url"], f"/preview/{self.app_project['id']}/")
        st, _, body = self._get(f"/api/projects/{self.empty_project['id']}", token=self.token)
        self.assertEqual(st, 200)
        proj = json.loads(body.decode())
        self.assertFalse(proj["preview_available"])
        self.assertEqual(proj["preview_url"], "")
        st, _, body = self._get("/api/projects", token=self.token)
        self.assertEqual(st, 200)
        by_id = {p["id"]: p for p in json.loads(body.decode())["projects"]}
        self.assertEqual(by_id[self.app_project["id"]]["preview_url"], f"/preview/{self.app_project['id']}/")


if __name__ == "__main__":
    unittest.main()
