"""Local agent-branch census and safe prune.

Run with:  python3 -m unittest system.tests.test_branch_census -v
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import branches  # noqa: E402


def _git(cwd: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True
    )
    if completed.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {completed.stderr.strip()}")
    return completed.stdout.strip()


class BranchCensusTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = Path(self._tmp.name) / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-b", "main")
        _git(self.repo, "config", "user.email", "ops@example.com")
        _git(self.repo, "config", "user.name", "ops")
        self._commit("base", {"base.txt": "base\n"})

    def _commit(self, message: str, files: dict[str, str]) -> str:
        for name, text in files.items():
            target = self.repo / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
            _git(self.repo, "add", name)
        _git(self.repo, "commit", "-m", message)
        return _git(self.repo, "rev-parse", "HEAD")

    def _branch(self, name: str) -> None:
        _git(self.repo, "checkout", "-B", name, "main")

    def _build_repo(self) -> None:
        # ancestor: a bare pointer that is already in main once main moves on.
        self._branch("agent/ops/ancestor")
        # behind-only: an empty commit changes nothing against the merge-base.
        self._branch("agent/ops/behind-only")
        _git(self.repo, "commit", "--allow-empty", "-m", "noop")
        # patch-equivalent: the same patch exists in main under a new sha.
        self._branch("agent/ops/patch-equivalent")
        self._commit("landed change", {"patch.txt": "patch\n"})
        _git(self.repo, "checkout", "main")
        # Diverge first: cherry-picking a child of HEAD would fast-forward.
        self._commit("main moves on", {"main.txt": "main\n"})
        cherry = _git(self.repo, "rev-parse", "agent/ops/patch-equivalent")
        _git(self.repo, "cherry-pick", cherry)
        # content-present: two branch commits squash-land as one main commit.
        self._branch("agent/ops/content-present")
        self._commit("add squash file", {"squash.txt": "one\n"})
        self._commit("extend squash file", {"squash.txt": "one\ntwo\n"})
        _git(self.repo, "checkout", "main")
        self._commit("squash landed", {"squash.txt": "one\ntwo\n"})
        # unique: content main never received.
        self._branch("agent/ops/unique")
        self._commit("unlanded work", {"never.txt": "never\n"})
        # held: unique work checked out in a worktree.
        self._branch("agent/ops/held")
        self._commit("held work", {"held.txt": "held\n"})
        _git(self.repo, "checkout", "main")
        _git(self.repo, "worktree", "add", str(self.repo.parent / "held-wt"), "agent/ops/held")
        self.addCleanup(
            lambda: subprocess.run(
                ["git", "-C", str(self.repo), "worktree", "remove", "--force",
                 str(self.repo.parent / "held-wt")],
                capture_output=True,
            )
        )
        _git(self.repo, "checkout", "main")

    def test_census_classifies_every_shape(self) -> None:
        self._build_repo()
        report = branches.census(self.repo)
        by_ref = {row.ref: row.verdict for row in report.refs}
        self.assertEqual(by_ref["agent/ops/ancestor"], "ancestor")
        self.assertEqual(by_ref["agent/ops/behind-only"], "behind-only")
        self.assertEqual(by_ref["agent/ops/patch-equivalent"], "patch-equivalent")
        self.assertEqual(by_ref["agent/ops/content-present"], "content-present")
        self.assertEqual(by_ref["agent/ops/unique"], "unique")
        self.assertEqual(by_ref["agent/ops/held"], "unique")
        self.assertEqual(report.counts["ancestor"], 1)

    def test_held_ref_is_reported_and_never_pruned(self) -> None:
        self._build_repo()
        report = branches.census(self.repo)
        held = {row.ref for row in report.refs if row.held}
        self.assertEqual(held, {"agent/ops/held"})
        rows = report.select(safe_only=True, held=False)
        self.assertNotIn("agent/ops/held", {row.ref for row in rows})

    def test_prune_dry_run_lists_without_deleting(self) -> None:
        self._build_repo()
        before = set(_git(self.repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/agent").splitlines())
        report = branches.census(self.repo)
        rows = report.select(safe_only=True, held=False)
        result = branches.prune(self.repo, rows, apply=False)
        self.assertEqual({row["ref"] for row in result["deleted"]}, {
            "agent/ops/ancestor",
            "agent/ops/behind-only",
            "agent/ops/patch-equivalent",
            "agent/ops/content-present",
        })
        after = set(_git(self.repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/agent").splitlines())
        self.assertEqual(before, after)

    def test_prune_apply_deletes_only_the_safe_unheld_set(self) -> None:
        self._build_repo()
        report = branches.census(self.repo)
        rows = report.select(safe_only=True, held=False)
        result = branches.prune(self.repo, rows, apply=True)
        self.assertEqual(result["refused"], [])
        remaining = set(
            _git(self.repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/agent").splitlines()
        )
        self.assertEqual(remaining, {"agent/ops/unique", "agent/ops/held"})
        # A refused row is never deleted even when handed straight to prune.
        forced = [
            row for row in report.refs if row.ref in {"agent/ops/unique", "agent/ops/held"}
        ]
        again = branches.prune(self.repo, forced, apply=True)
        self.assertEqual(again["deleted"], [])
        self.assertEqual(len(again["refused"]), 2)

    def test_moved_tip_is_refused(self) -> None:
        self._build_repo()
        report = branches.census(self.repo)
        rows = [row for row in report.refs if row.ref == "agent/ops/content-present"]
        self.assertEqual(rows[0].verdict, "content-present")
        # Someone commits on the branch between the census and the delete.
        _git(self.repo, "checkout", "-B", "agent/ops/content-present")
        self._commit("late work", {"late.txt": "late\n"})
        _git(self.repo, "checkout", "main")
        result = branches.prune(self.repo, rows, apply=True)
        self.assertEqual(result["deleted"], [])
        self.assertEqual(result["refused"][0]["reason"], "tip moved after the census")
        self.assertTrue(
            _git(self.repo, "rev-parse", "--verify", "--quiet", "refs/heads/agent/ops/content-present")
        )

    def test_unknown_base_is_a_clean_error(self) -> None:
        with self.assertRaises(branches.BranchError):
            branches.census(self.repo, base="nope")


if __name__ == "__main__":
    unittest.main()
