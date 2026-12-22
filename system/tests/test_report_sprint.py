"""`agentsctl report sprint --ids ... --json` contract tests (SI-075).

Run with:  python3 -m unittest system.tests.test_report_sprint -v
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Drop ambient AGENTS_* overrides so a fixture home is used, not the live org.
for _ambient in [key for key in os.environ if key.startswith("AGENTS_")]:
    del os.environ[_ambient]

from agentsctl import backlog as backlog_store, cli  # noqa: E402

KEYS = ["id", "state", "owner", "pr", "pr_state", "merge_sha"]

SAMPLE = """# Self-improvement backlog

## Backlog

| ID | Area | Item | Size | Status | Notes |
|---|---|---|---|---|---|
| SI-074 | ops | Peak deferral | S | done 2026-11-23 | merged PR #541 (agent/ops/SI-074, head 54fe8b4) as aeab33e; owner ops |
| SI-075 | tooling | Sprint rollup | S | in_progress | W2; owner ops; PR #577 (branch agent/ops/si-075-report-sprint) |
| SI-078 | performance | Budget headroom | S | ready | table names the cap in force (250M after PR #564) |
| SI-079 | ui | Panel sprint view | S | ready | W2; owner frontend |

Status values: `ready`, `in_progress`, `done`.
"""

PR_STATES = {
    541: {"state": "MERGED", "merge_sha": "aeab33e1234567890"},
    577: {"state": "OPEN", "merge_sha": None},
}


class ReportSprintTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        org = self.home / "org"
        org.mkdir(parents=True)
        self.path = org / "SELF-IMPROVEMENT.md"
        self.path.write_text(SAMPLE, encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def run_cli(self, *argv: str):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--home", str(self.home), "report", "sprint", *argv])
        return code, out.getvalue(), err.getvalue()

    def test_merged_open_and_missing_in_one_call(self) -> None:
        with mock.patch.object(
            cli, "_gh_pr_merge_state", side_effect=lambda number, cwd: PR_STATES.get(number)
        ):
            code, out, err = self.run_cli("--ids", "SI-074,SI-075,SI-999", "--json")
        self.assertEqual(code, 0, err)
        rows = json.loads(out)
        self.assertEqual([row["id"] for row in rows], ["SI-074", "SI-075", "SI-999"])
        for row in rows:
            self.assertEqual(sorted(row), sorted(KEYS))
        merged, open_row, missing = rows
        self.assertEqual(merged["state"], "done")
        self.assertEqual(merged["owner"], "ops")
        self.assertEqual(merged["pr"], 541)
        self.assertEqual(merged["pr_state"], "merged")
        self.assertEqual(merged["merge_sha"], "aeab33e1234567890")
        self.assertEqual(open_row["state"], "in_progress")
        self.assertEqual(open_row["pr"], 577)
        self.assertEqual(open_row["pr_state"], "open")
        self.assertIsNone(open_row["merge_sha"])
        self.assertEqual(missing["state"], "missing")
        self.assertIsNone(missing["pr"])
        self.assertIsNone(missing["merge_sha"])

    def test_pr_state_degrades_to_unknown_when_gh_unavailable(self) -> None:
        with mock.patch.object(cli, "_gh_pr_merge_state", return_value=None):
            code, out, _ = self.run_cli("--ids", "SI-074", "--json")
        self.assertEqual(code, 0)
        row = json.loads(out)[0]
        self.assertEqual(row["pr"], 541)
        self.assertEqual(row["pr_state"], "unknown")
        self.assertIsNone(row["merge_sha"])

    def test_unrelated_pr_mention_is_not_this_rows_pr(self) -> None:
        with mock.patch.object(cli, "_gh_pr_merge_state", return_value=None) as gh:
            code, out, _ = self.run_cli("--ids", "SI-078", "--json")
        self.assertEqual(code, 0)
        row = json.loads(out)[0]
        self.assertIsNone(row["pr"])
        self.assertEqual(row["pr_state"], "none")
        gh.assert_not_called()

    def test_read_only_and_table_output(self) -> None:
        before = self.path.read_bytes()
        with mock.patch.object(
            cli, "_gh_pr_merge_state", side_effect=lambda number, cwd: PR_STATES.get(number)
        ):
            code, out, _ = self.run_cli("--ids", "SI-074")
        self.assertEqual(code, 0)
        self.assertIn("merge_sha", out)
        self.assertIn("#541", out)
        self.assertEqual(self.path.read_bytes(), before)

    def test_empty_ids_is_a_bad_argument(self) -> None:
        code, _, err = self.run_cli("--ids", " , ", "--json")
        self.assertEqual(code, 2)
        self.assertIn("--ids", err)

    def test_owner_of_tolerates_missing_notes(self) -> None:
        self.assertEqual(backlog_store.owner_of(""), "")
        self.assertEqual(backlog_store.owner_of("Owner: ops"), "ops")


if __name__ == "__main__":
    unittest.main()
