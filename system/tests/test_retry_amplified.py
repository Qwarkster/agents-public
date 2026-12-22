"""Retry amplification (SI-142).

Each ``agentsctl metrics`` task row reports the input tokens of its first two
runs chronologically and ``retry_amplified``: true only when the second run
costs more input tokens than the first. A one-run task reports false.

Run with:  python3 -m unittest system.tests.test_retry_amplified -v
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
    # Retried task whose second run costs more input tokens than its first.
    _run(conn, "r_amp1", "msg_amp", "implementer", input_tokens=100, minutes_ago=180)
    _run(
        conn,
        "r_amp2",
        "msg_amp",
        "implementer",
        input_tokens=300,
        status="failed",
        minutes_ago=150,
    )
    # Retried task where the retry is cheaper: inserted in reverse order so the
    # reported first/second follow started_at, not row order.
    _run(conn, "r_cheap2", "msg_cheap", "implementer", input_tokens=100, minutes_ago=90)
    _run(conn, "r_cheap1", "msg_cheap", "implementer", input_tokens=400, minutes_ago=120)
    # One-run task reports no retry amplification.
    _run(conn, "r_single", "msg_single", "implementer", input_tokens=200, minutes_ago=60)
    return conn


class RetryAmplifiedTests(unittest.TestCase):
    def _tasks(self) -> dict[str, dict]:
        with mock.patch.object(db, "utcnow", return_value=FIXED_NOW):
            data = metrics.snapshot(_seeded(), days=7)
        return {task["message_id"]: task for task in data["tasks"]}

    def test_retry_costing_more_is_flagged_with_both_totals(self) -> None:
        task = self._tasks()["msg_amp"]
        self.assertEqual(task["first_run_input_tokens"], 100)
        self.assertEqual(task["second_run_input_tokens"], 300)
        self.assertTrue(task["retry_amplified"])
        self.assertEqual(task["runs"], 2)

    def test_cheaper_retry_is_not_flagged(self) -> None:
        task = self._tasks()["msg_cheap"]
        self.assertEqual(task["first_run_input_tokens"], 400)
        self.assertEqual(task["second_run_input_tokens"], 100)
        self.assertFalse(task["retry_amplified"])

    def test_one_run_task_reports_false(self) -> None:
        task = self._tasks()["msg_single"]
        self.assertEqual(task["first_run_input_tokens"], 200)
        self.assertIsNone(task["second_run_input_tokens"])
        self.assertFalse(task["retry_amplified"])


if __name__ == "__main__":
    unittest.main()
