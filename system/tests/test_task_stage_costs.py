"""Per-task stage cost (SI-141).

Each ``agentsctl metrics`` task row gains ``stages``: the task's runs grouped
into ``fetch`` (advisory/recon roles), ``implement`` (execution roles) and
``verify`` (reviewer/pm), each with its run count and input tokens. A one-run
task reports exactly one stage, and the stage runs always sum to the task runs.

Run with:  python3 -m unittest system.tests.test_task_stage_costs -v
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


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE runs (id TEXT PRIMARY KEY, message_id TEXT, agent TEXT,"
        " project TEXT, status TEXT, started_at TEXT, ended_at TEXT,"
        " tokens_json TEXT, credits REAL, error TEXT)"
    )
    return conn


def _run(conn, run_id, message_id, agent, *, input_tokens=0, status="completed", minutes_ago=60) -> None:
    started = FIXED_NOW - timedelta(minutes=minutes_ago)
    tokens = {"inputTokens": input_tokens, "outputTokens": 10}
    conn.execute(
        "INSERT INTO runs (id, message_id, agent, project, status, started_at,"
        " ended_at, tokens_json, credits, error) VALUES (?, ?, ?, 'demo', ?, ?, ?, ?, 0, NULL)",
        (
            run_id,
            message_id,
            agent,
            status,
            db.iso(started),
            db.iso(started),
            json.dumps(tokens),
        ),
    )


def _seeded() -> sqlite3.Connection:
    conn = _connect()
    # One task with all three stages: fetch, two implement runs (a retry), verify.
    _run(conn, "r_fetch", "msg_task1", "triage", input_tokens=100, minutes_ago=180)
    _run(conn, "r_impl1", "msg_task1", "implementer", input_tokens=200, minutes_ago=150)
    _run(
        conn,
        "r_impl2",
        "msg_task1",
        "implementer",
        input_tokens=300,
        status="failed",
        minutes_ago=120,
    )
    _run(conn, "r_verify", "msg_task1", "reviewer", input_tokens=50, minutes_ago=90)
    # A one-run task reports only its own stage.
    _run(conn, "r_single", "msg_task2", "ops", input_tokens=400, minutes_ago=60)
    return conn


class TaskStageCostTests(unittest.TestCase):
    def _tasks(self) -> dict[str, dict]:
        with mock.patch.object(db, "utcnow", return_value=FIXED_NOW):
            data = metrics.snapshot(_seeded(), days=7)
        return {task["message_id"]: task for task in data["tasks"]}

    def test_task_reports_all_three_stages(self) -> None:
        task = self._tasks()["msg_task1"]
        stages = task["stages"]
        self.assertEqual(stages["fetch"], {"runs": 1, "input_tokens": 100})
        self.assertEqual(stages["implement"], {"runs": 2, "input_tokens": 500})
        self.assertEqual(stages["verify"], {"runs": 1, "input_tokens": 50})
        self.assertTrue(all(stage["runs"] > 0 for stage in stages.values()))

    def test_stage_runs_sum_to_task_runs(self) -> None:
        task = self._tasks()["msg_task1"]
        self.assertEqual(sum(stage["runs"] for stage in task["stages"].values()), task["runs"])
        self.assertEqual(task["runs"], 4)

    def test_one_run_task_reports_one_stage(self) -> None:
        task = self._tasks()["msg_task2"]
        self.assertEqual(list(task["stages"]), ["implement"])
        self.assertEqual(task["stages"]["implement"], {"runs": 1, "input_tokens": 400})
        self.assertEqual(sum(stage["runs"] for stage in task["stages"].values()), task["runs"])

    def test_stage_input_tokens_sum_to_task_input(self) -> None:
        task = self._tasks()["msg_task1"]
        self.assertEqual(
            sum(stage["input_tokens"] for stage in task["stages"].values()),
            task["tokens"]["input"],
        )


if __name__ == "__main__":
    unittest.main()
