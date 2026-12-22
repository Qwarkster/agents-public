"""GET /api/state exposes queued restarts for the panel header indicator.

Run with:  python3 -m unittest system.tests.test_web_state -v
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.request import ProxyHandler, Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import deploy  # noqa: E402
from agentsctl import restart as restart_mod  # noqa: E402
from agentsctl import web  # noqa: E402
from agentsctl.config import Settings  # noqa: E402


class WebStateRestartTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self._servers: list[ThreadingHTTPServer] = []

    def tearDown(self) -> None:
        for httpd in self._servers:
            httpd.shutdown()
            httpd.server_close()
        self._tmp.cleanup()

    def _serve(self) -> str:
        bound = type("BoundHandler", (web.Handler,), {"settings": self.settings, "org": None})
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), bound)
        httpd.daemon_threads = True
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self._servers.append(httpd)
        return f"http://127.0.0.1:{httpd.server_address[1]}/api/state"

    def _get(self, url: str) -> dict:
        opener = build_opener(ProxyHandler({}))
        with opener.open(Request(url), timeout=5) as response:
            return json.loads(response.read().decode("utf-8"))

    def _restart_pending(self, url: str) -> dict:
        return self._get(url)["restart_pending"]

    def test_no_request_returns_not_queued(self) -> None:
        body = self._restart_pending(self._serve())
        self.assertFalse(body["queued"])
        self.assertIsNone(body["target"])
        self.assertIsNone(body["requested_at"])
        self.assertIsNone(body["age_seconds"])
        self.assertEqual([], body["targets"])
        self.assertEqual("", body["reason"])

    def test_supervisor_request_then_taken(self) -> None:
        url = self._serve()
        restart_mod.request(self.settings, "new build", by="test")

        body = self._restart_pending(url)
        self.assertTrue(body["queued"])
        self.assertEqual("supervisor", body["target"])
        self.assertEqual(["supervisor"], body["targets"])
        self.assertEqual("new build", body["reason"])
        self.assertIsNotNone(body["requested_at"])
        datetime.strptime(body["requested_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        self.assertGreaterEqual(body["age_seconds"], 0)

        restart_mod.take_request(self.settings)
        self.assertFalse(self._restart_pending(url)["queued"])

    def test_web_request_then_taken(self) -> None:
        url = self._serve()
        restart_mod.request_web(self.settings, "panel code changed")

        body = self._restart_pending(url)
        self.assertTrue(body["queued"])
        self.assertEqual("web", body["target"])
        self.assertEqual("panel code changed", body["reason"])
        self.assertIsNotNone(body["requested_at"])
        self.assertGreaterEqual(body["age_seconds"], 0)

        restart_mod.take_web_request(self.settings)
        self.assertFalse(self._restart_pending(url)["queued"])

    def test_both_targets_are_reported(self) -> None:
        url = self._serve()
        restart_mod.request(self.settings, "supervisor work", by="test")
        restart_mod.request_web(self.settings, "web work")

        body = self._restart_pending(url)
        self.assertTrue(body["queued"])
        self.assertEqual({"supervisor", "web"}, set(body["targets"]))
        self.assertIn(body["target"], {"supervisor", "web"})

    def test_missing_runtime_dir_does_not_raise(self) -> None:
        shutil.rmtree(self.settings.runtime_dir)
        body = self._restart_pending(self._serve())
        self.assertFalse(body["queued"])

    def _deploy(self, url: str) -> dict:
        return self._get(url)["deploy"]

    def _write_json(self, path: Path, payload: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")

    def _activate(self, sha: str) -> None:
        tree = self.home / "runtime" / "releases" / sha
        tree.mkdir(parents=True, exist_ok=True)
        self._write_json(tree / "release.json", {
            "name": sha, "sha": sha, "created_at": "2026-12-01T10:00:00Z"})
        link = self.home / "runtime" / "releases" / "current"
        if link.is_symlink() or link.exists():
            link.unlink()
        os.symlink(str(tree), link)

    def test_missing_deploy_state_reports_missing(self) -> None:
        body = self._deploy(self._serve())
        self.assertEqual("missing", body["state"])
        self.assertFalse(body["in_progress"])
        self.assertIsNone(body["deployed"])
        self.assertIsNone(body["deploy"])

    def test_deployed_release_is_reported_from_current(self) -> None:
        sha = "a" * 40
        self._activate(sha)
        body = self._deploy(self._serve())
        self.assertEqual("deployed", body["state"])
        self.assertFalse(body["in_progress"])
        self.assertEqual(sha, body["deployed"]["release"])
        self.assertEqual("2026-12-01T10:00:00Z", body["deployed"]["created_at"])

    def test_in_progress_clears_when_the_apply_lock_releases(self) -> None:
        sha = "a" * 40
        target = "b" * 40
        self._activate(sha)
        self._write_json(deploy.apply_state_path(self.settings), {
            "status": "running", "operation": "apply", "release": target,
            "started_at": "2026-12-02T03:00:00Z"})
        url = self._serve()
        # Leftover apply.json without the lock is never in progress.
        stale = self._deploy(url)
        self.assertEqual("deployed", stale["state"])
        self.assertFalse(stale["in_progress"])
        fd, error = deploy._acquire_lock(deploy.apply_lock_path(self.settings))
        self.assertIsNone(error)
        try:
            live = self._deploy(url)
        finally:
            deploy._release_lock(fd)
        self.assertEqual("in_progress", live["state"])
        self.assertTrue(live["in_progress"])
        self.assertEqual(target, live["deploy"]["release"])
        self.assertEqual("apply", live["deploy"]["operation"])
        self._write_json(deploy.apply_state_path(self.settings), {
            "status": "passed", "operation": "apply", "release": target,
            "passed_at": "2026-12-02T03:01:00Z"})
        done = self._deploy(url)
        self.assertEqual("deployed", done["state"])
        self.assertFalse(done["in_progress"])
        self.assertEqual(sha, done["deployed"]["release"])
        self.assertEqual("passed", done["deploy"]["status"])

    def test_failed_and_aborted_deploy_states(self) -> None:
        sha = "a" * 40
        target = "b" * 40
        self._activate(sha)
        url = self._serve()
        for status, stamp in (("failed", "failed_at"),
                              ("rolled-back", "cleared_at")):
            self._write_json(deploy.apply_state_path(self.settings), {
                "status": status, "operation": "apply", "release": target,
                stamp: "2026-12-02T03:05:00Z",
                "by": "secret-agent", "host": "private-host"})
            body = self._deploy(url)
            self.assertEqual("failed", body["state"], status)
            self.assertFalse(body["in_progress"], status)
            self.assertEqual(status, body["deploy"]["status"])
            self.assertEqual(sha, body["deployed"]["release"])
            dumped = json.dumps(body)
            self.assertNotIn("secret-agent", dumped)
            self.assertNotIn("private-host", dumped)
            self.assertNotIn(str(self.home), dumped)


if __name__ == "__main__":
    unittest.main()
