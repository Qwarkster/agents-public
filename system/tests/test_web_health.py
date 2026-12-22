"""GET /api/health reports the served checkout, not a per-process cached stamp.

Run with:  python3 -m unittest system.tests.test_web_health -v
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.request import ProxyHandler, Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import web  # noqa: E402
from agentsctl.config import Settings  # noqa: E402


class WebHealthTests(unittest.TestCase):
    """Move the checkout under a running panel and watch /api/health follow it."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self._git("init", "-q")
        self._git("config", "user.email", "test@example.invalid")
        self._git("config", "user.name", "Test")
        (self.home / "file.txt").write_text("one\n", encoding="utf-8")
        self.first = self._commit("one")
        self._servers: list[ThreadingHTTPServer] = []
        web._PROCESS_BUILDS.clear()

    def tearDown(self) -> None:
        for httpd in self._servers:
            httpd.shutdown()
            httpd.server_close()
        web._PROCESS_BUILDS.clear()
        self._tmp.cleanup()

    def _git(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", "-C", str(self.home), *args], capture_output=True, text=True, check=True
        )

    def _commit(self, message: str) -> str:
        self._git("add", "-A")
        self._git("commit", "-q", "-m", message)
        return self._git("rev-parse", "--short", "HEAD").stdout.strip()

    def _serve(self) -> str:
        settings = Settings(home=self.home, file_env={}, env={})
        settings.ensure_dirs()
        bound = type("BoundHandler", (web.Handler,), {"settings": settings, "org": None})
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), bound)
        httpd.daemon_threads = True
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self._servers.append(httpd)
        return f"http://127.0.0.1:{httpd.server_address[1]}/api/health"

    def _get(self, url: str) -> dict:
        opener = build_opener(ProxyHandler({}))
        with opener.open(Request(url), timeout=5) as response:
            return json.loads(response.read().decode("utf-8"))

    def test_health_reports_new_commit_without_restart(self) -> None:
        url = self._serve()
        before = self._get(url)
        self.assertEqual(self.first, before["build"])
        self.assertEqual(self.first, before["process_build"])
        self.assertFalse(before["stale"])

        (self.home / "file.txt").write_text("two\n", encoding="utf-8")
        second = self._commit("two")

        after = self._get(url)  # same server, no restart
        self.assertEqual(second, after["build"])
        self.assertEqual(self.first, after["process_build"])
        self.assertTrue(after["stale"])

    def test_health_names_the_working_tree_checkout(self) -> None:
        body = self._get(self._serve())
        self.assertTrue(body["ok"])
        self.assertEqual(os.getpid(), body["pid"])
        self.assertEqual(str(self.home), body["served_from"])
        self.assertEqual("working-tree", body["served_source"])
