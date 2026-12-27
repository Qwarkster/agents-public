"""SI-042: `agentsctl status` surfaces stale agent branches.

Run with:  python3 -m unittest system.tests.test_status_stale_branches -v
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import cli  # noqa: E402
from agentsctl.config import ProjectConfig  # noqa: E402


def _git(cwd: Path, *args: str, env: dict | None = None) -> str:
    completed = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        env=env,
    )
    if completed.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {completed.stderr.strip()}")
    return completed.stdout.strip()


class StaleBranchTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.origin = self.root / "origin.git"
        self.repo = self.root / "repo"
        self.home = self.root / "home"
        self.old = (datetime.now(timezone.utc) - timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.fresh = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        _git(self.root, "init", "--bare", "-b", "main", str(self.origin))
        _git(self.root, "init", "-b", "main", str(self.repo))
        _git(self.repo, "config", "user.email", "ops@example.com")
        _git(self.repo, "config", "user.name", "ops")
        _git(self.repo, "remote", "add", "origin", str(self.origin))
        self._commit("base", self.fresh)
        _git(self.repo, "push", "-u", "origin", "main")

        # Old, pushed, no PR -> should flag.
        self._branch("agent/ops/stale", commits=2)
        _git(self.repo, "push", "-u", "origin", "agent/ops/stale")
        # Old, local only with unpushed commits -> should flag.
        self._branch("agent/ops/unpushed", commits=2)
        # Branches that must never flag.
        self._branch("agent/ops/fresh", commits=1, when=self.fresh)
        _git(self.repo, "push", "-u", "origin", "agent/ops/fresh")
        self._branch("agent/ops/openpr", commits=1)
        _git(self.repo, "push", "-u", "origin", "agent/ops/openpr")
        self._branch("agent/ops/mergedpr", commits=1)
        _git(self.repo, "push", "-u", "origin", "agent/ops/mergedpr")
        self._branch("agent/ops/live", commits=1)
        _git(self.repo, "push", "-u", "origin", "agent/ops/live")
        self.live_path = self.root / "live-worktree"
        _git(self.repo, "worktree", "add", str(self.live_path), "agent/ops/live")
        # Advance main so behind counts are exercised.
        self._commit("main moves on", self.fresh)
        _git(self.repo, "push", "origin", "main")

        self.project = ProjectConfig(slug="agents", repo="Qwarkster/agents", path=str(self.repo))
        self.prs = {
            "agent/ops/openpr": "OPEN",
            "agent/ops/mergedpr": "MERGED",
        }

    def _commit(self, message: str, when: str) -> None:
        path = self.repo / "work.txt"
        path.write_text(path.read_text() + message + "\n" if path.exists() else message + "\n", encoding="utf-8")
        _git(self.repo, "add", "work.txt")
        env = os.environ.copy()
        env["GIT_AUTHOR_DATE"] = when
        env["GIT_COMMITTER_DATE"] = when
        _git(self.repo, "commit", "-m", message, env=env)

    def _branch(self, name: str, *, commits: int, when: str | None = None) -> None:
        _git(self.repo, "checkout", "-B", name, "main")
        for index in range(commits):
            self._commit(f"{name} {index}", when or self.old)
        _git(self.repo, "checkout", "main")

    def _fake_gh(self, args: list[str]):
        if "-R" not in args:
            return None
        return [
            {"headRefName": head, "state": state}
            for head, state in self.prs.items()
        ]

    def _snapshot(self, *, include_prs: bool = True) -> dict:
        with mock.patch.object(cli, "_gh_json_optional", side_effect=self._fake_gh) as gh:
            payload = cli._stale_branches_snapshot(
                {"agents": self.project},
                self.home,
                include_prs=include_prs,
                now=int(time.time()),
            )
        self.gh_calls = gh.call_count
        return payload

    def test_only_stale_branches_flag(self) -> None:
        payload = self._snapshot()
        names = {item["branch"] for item in payload["branches"]}
        self.assertEqual(names, {"agent/ops/stale", "agent/ops/unpushed"})
        self.assertEqual(payload["count"], 2)
        self.assertEqual(payload["checked_projects"], ["agents"])
        self.assertFalse(payload["gh_unavailable"])
        # One gh call for the whole run, not one per branch.
        self.assertEqual(self.gh_calls, 1)

    def test_stale_entry_carries_age_divergence_and_worktree(self) -> None:
        payload = self._snapshot()
        by_name = {item["branch"]: item for item in payload["branches"]}
        stale = by_name["agent/ops/stale"]
        self.assertEqual(stale["age"], "3d")
        self.assertEqual(stale["ahead"], 2)
        self.assertEqual(stale["behind"], 1)
        self.assertEqual(stale["unpushed"], 0)
        self.assertIsNone(stale["worktree"])
        self.assertEqual(stale["repo"], "Qwarkster/agents")

    def test_unpushed_local_commits_are_counted(self) -> None:
        payload = self._snapshot()
        by_name = {item["branch"]: item for item in payload["branches"]}
        unpushed = by_name["agent/ops/unpushed"]
        self.assertEqual(unpushed["unpushed"], 2)
        self.assertEqual(unpushed["ahead"], 2)
        self.assertFalse(unpushed["remote"])
        self.assertIsNone(unpushed["worktree"])

    def test_census_counts_what_the_triage_view_hides(self) -> None:
        payload = self._snapshot()
        totals = payload["census"]["totals"]
        self.assertEqual(totals["agent_refs"], 6)
        self.assertEqual(totals["local_refs"], 6)
        self.assertEqual(totals["flagged"], 2)
        self.assertEqual(totals["fresh"], 1)
        self.assertEqual(totals["worktree_held"], 1)
        self.assertEqual(totals["pr_open_or_merged"], 2)
        # Every ref is accounted for by exactly one bucket.
        self.assertEqual(
            totals["flagged"] + totals["fresh"] + totals["worktree_held"]
            + totals["pr_open_or_merged"],
            totals["agent_refs"],
        )
        self.assertEqual(payload["census"]["projects"]["agents"]["agent_refs"], 6)

    def test_gh_unavailable_flags_nothing_and_degrades(self) -> None:
        with mock.patch.object(cli, "_gh_json_optional", return_value=None):
            payload = cli._stale_branches_snapshot(
                {"agents": self.project}, self.home, now=int(time.time())
            )
        self.assertEqual(payload["branches"], [])
        self.assertTrue(payload["gh_unavailable"])

    def test_status_json_carries_stale_branch_fields(self) -> None:
        config_dir = self.home / "system" / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "org.json").write_text(
            json.dumps(
                {
                    "agents": {"main": {}},
                    "projects": {
                        "agents": {"repo": "Qwarkster/agents", "path": str(self.repo)}
                    },
                    "schedules": [],
                }
            ),
            encoding="utf-8",
        )
        buffer = io.StringIO()
        with mock.patch.object(cli, "_gh_json_optional", side_effect=self._fake_gh):
            with contextlib.redirect_stdout(buffer):
                code = cli.main(["--home", str(self.home), "status", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(buffer.getvalue())
        branches = payload["stale_branches"]["branches"]
        self.assertEqual(
            {item["branch"] for item in branches}, {"agent/ops/stale", "agent/ops/unpushed"}
        )
        for item in branches:
            for field in ("age", "ahead", "behind", "worktree", "unpushed"):
                self.assertIn(field, item)

    def test_many_stale_branches_do_not_spawn_per_branch_git(self) -> None:
        for index in range(8):
            name = f"agent/ops/bulk-{index}"
            self._branch(name, commits=1)
            _git(self.repo, "push", "-u", "origin", name)
        calls: list[list[str]] = []
        original = cli.worktree_store.git

        def recording(repo, args, *rest, **kwargs):
            calls.append(list(args))
            return original(repo, args, *rest, **kwargs)

        with mock.patch.object(
            cli.worktree_store, "git", side_effect=recording
        ), mock.patch.object(cli, "_gh_json_optional", side_effect=self._fake_gh):
            payload = cli._stale_branches_snapshot(
                {"agents": self.project}, self.home, now=int(time.time())
            )

        self.assertGreaterEqual(payload["count"], 2)
        rev_lists = [args for args in calls if args and args[0] == "rev-list"]
        self.assertEqual([], rev_lists)

    def test_gh_timeout_degrades_to_unavailable(self) -> None:
        with mock.patch.object(
            cli.subprocess, "run", side_effect=subprocess.TimeoutExpired(["gh"], 90)
        ):
            self.assertIsNone(cli._gh_json_optional(["pr", "list", "-R", "Qwarkster/agents"]))


if __name__ == "__main__":
    unittest.main()
