"""Panel drift guard: in sync, behind origin/main, and not-a-checkout.

Run with:  python3 -m unittest system.tests.test_panel_drift -v
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import panel_drift  # noqa: E402
from agentsctl.config import Settings  # noqa: E402

REL = "system/agentsctl/static/index.html"


class PanelDriftTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.home = root / "home"
        self.remote = root / "remote.git"
        self.home.mkdir()
        self.page = self.home / REL
        self.page.parent.mkdir(parents=True)
        self.page.write_text("<html>v1</html>\n", encoding="utf-8")
        self._git(self.home, "init", "-q", "-b", "main")
        self._git(self.home, "config", "user.email", "t@example.invalid")
        self._git(self.home, "config", "user.name", "T")
        self._commit("v1")
        subprocess.run(["git", "init", "-q", "--bare", str(self.remote)], check=True)
        self._git(self.home, "remote", "add", "origin", str(self.remote))
        self._git(self.home, "push", "-q", "-u", "origin", "main")
        self.settings = Settings(home=self.home, file_env={}, env={})

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _git(self, cwd: Path, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True
        )

    def _commit(self, message: str) -> None:
        self._git(self.home, "add", "-A")
        self._git(self.home, "commit", "-q", "-m", message)

    def _check(self, **kwargs) -> dict:
        return panel_drift.check(
            self.settings, static_path=self.page, repo_path=REL, **kwargs
        )

    def test_in_sync(self) -> None:
        report = self._check()
        self.assertEqual("in_sync", report["status"])
        self.assertTrue(report["ok"])
        self.assertEqual(0, report["behind"])
        self.assertEqual(report["served_sha"], report["origin_sha"])

    def test_behind_origin_main(self) -> None:
        # The merged page lands on origin/main while this checkout stays behind,
        # exactly the #559 loss.
        self.page.write_text("<html>v2 merged</html>\n", encoding="utf-8")
        self._commit("v2")
        self._git(self.home, "push", "-q", "origin", "main")
        self._git(self.home, "reset", "-q", "--hard", "HEAD~1")
        self._git(self.home, "fetch", "-q", "origin")

        report = self._check()
        self.assertEqual("behind", report["status"])
        self.assertFalse(report["ok"])
        self.assertEqual(1, report["behind"])
        self.assertNotEqual(report["served_sha"], report["origin_sha"])
        self.assertIn(panel_drift.FIX, report["detail"])

    def test_not_a_checkout_is_unknown(self) -> None:
        plain = Path(self._tmp.name) / "plain"
        plain.mkdir()
        report = panel_drift.check(
            Settings(home=plain, file_env={}, env={}),
            static_path=self.page,
            repo_path=REL,
        )
        self.assertEqual("unknown", report["status"])
        self.assertTrue(report["ok"])


if __name__ == "__main__":
    unittest.main()
