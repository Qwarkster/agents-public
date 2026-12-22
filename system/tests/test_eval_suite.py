"""SI-133: the canonical org eval suite with pass^k.

The suite must define twenty canonical tasks across dispatch, gate, create/edit,
result contract and merge scope; run offline against a seeded fixture repo; and
report ``pass^1`` and ``pass^4`` per role.

Run with:  python3 -m unittest system.tests.test_eval_suite -v
"""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SYSTEM = Path(__file__).resolve().parents[1]
ROOT = SYSTEM.parent
sys.path.insert(0, str(SYSTEM))

from agentsctl import cli, eval_suite  # noqa: E402
from agentsctl.config import Org  # noqa: E402


class SuiteShapeTests(unittest.TestCase):
    def test_twenty_tasks_cover_five_categories_and_every_role(self) -> None:
        suite = eval_suite.SUITE
        self.assertEqual(len(suite), 20)
        self.assertEqual(len({task.id for task in suite}), 20)
        counts = {name: 0 for name in eval_suite.CATEGORIES}
        for task in suite:
            counts[task.category] += 1
        self.assertEqual(counts, {name: 4 for name in eval_suite.CATEGORIES})
        self.assertEqual({task.role for task in suite}, set(eval_suite.ROLES))
        self.assertEqual(len({task.title for task in suite}), 20)

    def test_roles_match_the_org_roster(self) -> None:
        org = Org.load(SYSTEM / "config" / "org.json")
        for role in eval_suite.ROLES:
            self.assertIn(role, org.agents)


class PassKEstimatorTests(unittest.TestCase):
    def test_all_four_trials_must_pass_for_pass_four(self) -> None:
        self.assertEqual(eval_suite.pass_hat(4, 4, 4), 1.0)
        self.assertEqual(eval_suite.pass_hat(3, 4, 4), 0.0)
        self.assertEqual(eval_suite.pass_hat(0, 4, 4), 0.0)

    def test_estimator_is_the_combination_ratio(self) -> None:
        self.assertAlmostEqual(eval_suite.pass_hat(2, 4, 2), 1 / 6)
        self.assertAlmostEqual(eval_suite.pass_hat(4, 5, 4), 1 / 5)
        self.assertEqual(eval_suite.pass_hat(4, 4, 1), 1.0)

    def test_fewer_trials_than_k_has_no_estimate(self) -> None:
        self.assertIsNone(eval_suite.pass_hat(2, 2, 4))


class FixtureRepoTests(unittest.TestCase):
    def _head(self, path: Path) -> str:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=path,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout.strip()

    def test_same_seed_reproduces_the_same_repo_and_commit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            first = eval_suite.build_fixture_repo(Path(tmp) / "a", 4242, 0)
            second = eval_suite.build_fixture_repo(Path(tmp) / "b", 4242, 0)
            self.assertEqual(first.digest, second.digest)
            self.assertEqual(self._head(first.path), self._head(second.path))

    def test_a_different_seed_changes_the_fixture(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            first = eval_suite.build_fixture_repo(Path(tmp) / "a", 4242, 0)
            other = eval_suite.build_fixture_repo(Path(tmp) / "b", 4243, 0)
            self.assertNotEqual(first.digest, other.digest)
            self.assertNotEqual(first.value("pr", "number"), other.value("pr", "number"))


class SuiteRunTests(unittest.TestCase):
    def test_reports_pass_1_and_pass_4_per_role(self) -> None:
        report = eval_suite.run_suite(trials=4)
        self.assertEqual(report["suite"], "canonical")
        self.assertEqual(report["seed"], eval_suite.BASE_SEED)
        self.assertEqual(report["tasks"], 20)
        self.assertEqual(len(report["results"]), 80)
        self.assertEqual(report["pass^1"], 1.0, self._failures(report))
        self.assertEqual(report["pass^4"], 1.0, self._failures(report))
        self.assertTrue(report["ok"])
        self.assertEqual(set(report["by_role"]), set(eval_suite.ROLES))
        for role, stats in report["by_role"].items():
            self.assertIsNotNone(stats["pass^1"], role)
            self.assertIsNotNone(stats["pass^4"], role)
            self.assertGreaterEqual(stats["pass^1"], 0.0)
            self.assertLessEqual(stats["pass^1"], 1.0)
            self.assertGreaterEqual(stats["pass^4"], 0.0)
            self.assertLessEqual(stats["pass^4"], 1.0)
            self.assertEqual(stats["trials"], stats["tasks"] * 4)
        self.assertEqual(set(report["by_category"]), set(eval_suite.CATEGORIES))

    def test_same_seed_is_deterministic(self) -> None:
        first = eval_suite.run_suite(trials=2)
        second = eval_suite.run_suite(trials=2)
        self.assertEqual(first["results"], second["results"])

    def test_suite_runs_with_networking_disabled(self) -> None:
        blockers = [
            mock.patch("socket.socket.connect", side_effect=AssertionError("network used")),
            mock.patch("socket.create_connection", side_effect=AssertionError("network used")),
            mock.patch("socket.getaddrinfo", side_effect=AssertionError("network used")),
        ]
        with contextlib.ExitStack() as stack:
            for blocker in blockers:
                stack.enter_context(blocker)
            report = eval_suite.run_suite(trials=4)
        self.assertEqual(report["pass^1"], 1.0, self._failures(report))
        self.assertEqual(report["pass^4"], 1.0, self._failures(report))

    def test_cli_prints_both_pass_metrics(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(["eval", "run", "--suite", "canonical", "--json"])
        self.assertEqual(code, 0)
        report = json.loads(out.getvalue())
        self.assertIn("pass^1", report)
        self.assertIn("pass^4", report)
        self.assertEqual(report["tasks"], 20)
        self.assertEqual(report["by_role"]["pm"]["pass^4"], 1.0)

    def _failures(self, report: dict) -> str:
        failed = [
            f"{row['id']} seed={row['seed']}: {row['detail']}"
            for row in report["results"]
            if not row["passed"]
        ]
        return "\n".join(failed)


class ScheduleEntryTests(unittest.TestCase):
    def test_weekly_eval_schedule_is_registered_but_disabled(self) -> None:
        org = Org.load(SYSTEM / "config" / "org.json")
        rows = [row for row in org.schedules if row.get("id") == "sched_eval_weekly"]
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertFalse(row["enabled"], "recurring spend must stay a human decision")
        self.assertEqual(row["agent"], "researcher")
        self.assertEqual(row["cron"], "0 4 * * mon")
        self.assertIn("human", row["note"].lower())
        self.assertIn("sched_self_improvement", row["note"])


if __name__ == "__main__":
    unittest.main()
