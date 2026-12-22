"""``agentsctl worktree prune --merged``: GC for merged private worktrees (SI-076).

Run with:  python3 -m unittest system.tests.test_worktree_prune -v
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import worktree  # noqa: E402
from agentsctl.config import Settings  # noqa: E402

MERGE_SHA = "d" * 40


class WorktreePruneTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name) / "repo"
        self.repo.mkdir()
        self._git("init", "-b", "main")
        self._git("commit", "--allow-empty", "-m", "init")
        self.settings = Settings(home=self.repo, file_env={}, env={})

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _git(self, *args: str, cwd: Path | None = None, date: str | None = None):
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.com",
        }
        if date:
            env["GIT_AUTHOR_DATE"] = date
            env["GIT_COMMITTER_DATE"] = date
        completed = subprocess.run(
            ["git", "-C", str(cwd or self.repo), *args], capture_output=True, text=True, env=env
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return completed

    def _private(self, task: str, days: int = 10) -> Path:
        info = worktree.private(self.settings, "ops", task, base="main")
        self._git("commit", "--allow-empty", "-m", f"work {task}", cwd=info.path, date=f"@{int(time.time()) - days * 86400} +0000")
        return info.path

    def _lookup(self, state: str = "MERGED", moved: bool = False):
        def lookup(repo: Path, branch: str) -> dict:
            tip = self._git("rev-parse", branch).stdout.strip()
            return {
                "number": 12,
                "state": state,
                "mergeCommit": {"oid": MERGE_SHA},
                "headRefOid": ("f" * 40) if moved else tip,
            }

        return lookup

    def test_dry_run_reports_candidates_and_deletes_nothing(self) -> None:
        path = self._private("clean-task")
        branch = "agent/ops/clean-task"

        report = worktree.prune_private(self.repo, timedelta(days=3), pr_lookup=self._lookup())

        self.assertEqual(len(report["prunable"]), 1)
        item = report["prunable"][0]
        self.assertEqual(item["branch"], branch)
        self.assertEqual(item["pr"], 12)
        self.assertEqual(item["merge_sha"], MERGE_SHA)
        self.assertGreaterEqual(item["age_days"], 9.0)
        self.assertEqual(str(path), item["path"])
        self.assertTrue(path.is_dir())
        self.assertTrue(worktree.branch_exists(self.repo, branch))
        self.assertEqual(report["pruned"], [])

    def test_apply_removes_merged_clean_worktree_and_branch(self) -> None:
        path = self._private("done-task")
        branch = "agent/ops/done-task"

        report = worktree.prune_private(
            self.repo, timedelta(days=3), apply=True, pr_lookup=self._lookup()
        )

        self.assertEqual(len(report["pruned"]), 1)
        self.assertFalse(path.exists())
        self.assertFalse(worktree.branch_exists(self.repo, branch))
        paths = {entry["path"] for entry in worktree.list_worktrees(self.repo)}
        self.assertNotIn(str(path), paths)

    def test_skips_dirty_worktree(self) -> None:
        path = self._private("dirty-task")
        branch = "agent/ops/dirty-task"
        (path / "scratch.txt").write_text("wip\n", encoding="utf-8")

        report = worktree.prune_private(
            self.repo, timedelta(days=3), apply=True, pr_lookup=self._lookup()
        )

        self.assertEqual(report["pruned"], [])
        skipped = {item["branch"]: item for item in report["skipped"]}
        self.assertIn("dirty worktree", skipped[branch]["reason"])
        self.assertTrue(path.is_dir())
        self.assertTrue(worktree.branch_exists(self.repo, branch))

    def test_skips_unmerged_branch_and_protected_main(self) -> None:
        path = self._private("open-task")
        branch = "agent/ops/open-task"

        report = worktree.prune_private(
            self.repo, timedelta(days=3), apply=True, pr_lookup=self._lookup(state="OPEN")
        )

        self.assertEqual(report["pruned"], [])
        skipped = {item["branch"]: item for item in report["skipped"]}
        self.assertIn("open", skipped[branch]["reason"])
        self.assertEqual(skipped[branch]["pr"], 12)
        self.assertTrue(path.is_dir())
        self.assertTrue(worktree.branch_exists(self.repo, branch))
        self.assertTrue(worktree.branch_exists(self.repo, "main"))


if __name__ == "__main__":
    unittest.main()
