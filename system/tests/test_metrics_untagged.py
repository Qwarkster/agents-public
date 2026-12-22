"""Untagged project bucket (SI-139).

``agentsctl metrics`` no longer reports an ``unassigned`` pseudo-project:
project-less work is bucketed as ``untagged`` in a top-level block, tagged
``projects[]`` rows keep only real projects, and the two together cover the
headline runs, tasks and tokens. A whitespace-only project is normalised.

Run with:  python3 -m unittest system.tests.test_metrics_untagged -v
"""

from __future__ import annotations

import json
import sqlite3
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

SYSTEM = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SYSTEM))

from agentsctl import db, metrics  # noqa: E402

FIXED_NOW = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
USAGE = {"inputTokens": 1000, "outputTokens": 100}


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE runs (id TEXT PRIMARY KEY, message_id TEXT, agent TEXT,"
        " project TEXT, status TEXT, started_at TEXT, ended_at TEXT,"
        " tokens_json TEXT, credits REAL, error TEXT)"
    )
    conn.execute(
        "CREATE TABLE messages (id TEXT PRIMARY KEY, recipient TEXT, sender TEXT,"
        " state TEXT, subject TEXT, project TEXT, created_at TEXT, updated_at TEXT,"
        " completed_at TEXT, cancel_reason TEXT, cancel_detail TEXT,"
        " idempotency_key TEXT)"
    )
    return conn


def _run(conn, run_id, message_id, project, *, message_project=None,
         run_project=None, subject="task", agent="ops", minutes_ago=60) -> None:
    started = FIXED_NOW - timedelta(minutes=minutes_ago)
    conn.execute(
        "INSERT INTO messages (id, recipient, sender, state, subject, project,"
        " created_at) VALUES (?, ?, 'pm', 'done', ?, ?, ?)",
        (
            message_id,
            agent,
            subject,
            project if message_project is None else message_project,
            db.iso(started),
        ),
    )
    conn.execute(
        "INSERT INTO runs (id, message_id, agent, project, status, started_at,"
        " ended_at, tokens_json, credits, error) VALUES (?, ?, ?, ?, 'completed',"
        " ?, ?, ?, 0, NULL)",
        (
            run_id,
            message_id,
            agent,
            project if run_project is None else run_project,
            db.iso(started),
            db.iso(started),
            json.dumps(USAGE),
        ),
    )


def _seeded() -> sqlite3.Connection:
    conn = _connect()
    _run(conn, "r_tag", "msg_tag", "agents", subject="tagged task", minutes_ago=90)
    _run(conn, "r_null", "msg_null", "", subject="untagged task", minutes_ago=60)
    # A whitespace-only project is not a project; it normalises to untagged.
    _run(conn, "r_space", "msg_space", "   ", subject="space task", minutes_ago=30)
    return conn


class UntaggedBucketTests(unittest.TestCase):
    def _data(self, conn=None, **kwargs) -> dict:
        with mock.patch.object(db, "utcnow", return_value=FIXED_NOW):
            return metrics.snapshot(_seeded() if conn is None else conn, days=7, **kwargs)

    def test_no_unassigned_pseudo_project(self) -> None:
        data = self._data()
        self.assertEqual([row["project"] for row in data["projects"]], ["agents"])
        self.assertNotIn("unassigned", json.dumps(data))

    def test_untagged_block_holds_project_less_count(self) -> None:
        data = self._data()
        untagged = data["untagged"]
        self.assertEqual(untagged["project"], "untagged")
        self.assertEqual(untagged["runs"], 2)
        self.assertEqual(untagged["tasks"], 2)
        self.assertEqual(untagged["tokens"]["total"], 2 * 1100)

    def test_tagged_plus_untagged_equals_base_total(self) -> None:
        data = self._data()
        tagged = data["projects"]
        untagged = data["untagged"]
        self.assertEqual(sum(row["runs"] for row in tagged) + untagged["runs"],
                         data["runs"]["total"])
        self.assertEqual(sum(row["tasks"] for row in tagged) + untagged["tasks"],
                         data["tasks_total"])
        self.assertEqual(
            sum(row["tokens"]["total"] for row in tagged)
            + untagged["tokens"]["total"],
            data["tokens"]["total"],
        )

    def test_whitespace_project_is_normalised(self) -> None:
        data = self._data()
        space = next(task for task in data["tasks"] if task["message_id"] == "msg_space")
        self.assertEqual(space["project"], "untagged")
        self.assertEqual([row["project"] for row in data["projects"]], ["agents"])

    def test_task_rows_use_untagged_bucket(self) -> None:
        data = self._data()
        by_id = {task["message_id"]: task for task in data["tasks"]}
        self.assertEqual(by_id["msg_null"]["project"], "untagged")
        self.assertEqual(by_id["msg_space"]["project"], "untagged")
        self.assertEqual(by_id["msg_tag"]["project"], "agents")

    def test_empty_window_still_reports_zero_untagged_block(self) -> None:
        data = self._data(_connect())
        self.assertEqual(data["projects"], [])
        self.assertEqual(data["untagged"]["runs"], 0)
        self.assertEqual(data["untagged"]["tasks"], 0)

    def test_table_names_untagged_not_unassigned(self) -> None:
        table = metrics.render_table(self._data())
        self.assertIn("untagged:", table)
        self.assertNotIn("unassigned", table)

    def test_project_untagged_selects_each_untagged_task_once(self) -> None:
        data = self._data(project="untagged")
        ids = [task["message_id"] for task in data["tasks"]]
        self.assertEqual(sorted(ids), ["msg_null", "msg_space"])
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(data["tasks_total"], 2)
        for task in data["tasks"]:
            self.assertTrue(str(task["subject"]).strip())
            self.assertTrue(str(task["agent"]).strip())
            self.assertEqual(task["project"], "untagged")

    def test_project_slug_selects_only_that_project(self) -> None:
        data = self._data(project="agents")
        self.assertEqual([task["message_id"] for task in data["tasks"]], ["msg_tag"])
        self.assertEqual(data["tasks_total"], 1)

    def test_project_filter_keeps_blank_names_non_empty(self) -> None:
        conn = _connect()
        _run(conn, "r_blank", "msg_blank", "   ", subject="", agent="", minutes_ago=30)
        data = self._data(conn, project="untagged")
        task = data["tasks"][0]
        self.assertTrue(str(task["subject"]).strip())
        self.assertTrue(str(task["agent"]).strip())
        self.assertEqual(data["tasks_total"], 1)

    def test_project_filter_does_not_clip_selected_rows(self) -> None:
        conn = _connect()
        for index in range(metrics.TASK_ROLLUP_LIMIT + 5):
            _run(conn, f"r_{index}", f"msg_{index}", "", subject=f"task {index}",
                 minutes_ago=index + 1)
        data = self._data(conn, project="untagged")
        self.assertEqual(len(data["tasks"]), metrics.TASK_ROLLUP_LIMIT + 5)
        self.assertEqual(data["tasks_total"], metrics.TASK_ROLLUP_LIMIT + 5)
        self.assertEqual(len({task["message_id"] for task in data["tasks"]}),
                         metrics.TASK_ROLLUP_LIMIT + 5)

    def test_cli_accepts_project_selector(self) -> None:
        from agentsctl import cli

        args = cli.build_parser().parse_args(["metrics", "--project", "untagged"])
        self.assertEqual(args.func, cli.cmd_metrics)
        self.assertEqual(args.project, "untagged")


if __name__ == "__main__":
    unittest.main()
