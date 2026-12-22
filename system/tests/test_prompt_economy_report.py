"""Prompt-economy attribution in ``agentsctl metrics`` (SI-136).

Each prompt assembly stored on a run (``tokens_json.prompt``) is reported in
the metrics JSON ``prompts`` block with ``journal_injected``,
``project_notes_bytes`` and ``skills_index_items`` unchanged. A fixture with a
zero and a nonzero assembly proves both fields survive the snapshot and JSON
serialisation, so an inert journal or project-notes knob is visible without a
selfcheck liveness run.

Run with:  python3 -m unittest system.tests.test_prompt_economy_report -v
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


def _run(
    conn,
    run_id: str,
    *,
    prompt: dict | None,
    agent: str = "ops",
    minutes_ago: int = 60,
) -> None:
    started = FIXED_NOW - timedelta(minutes=minutes_ago)
    tokens: dict = {"inputTokens": 10, "outputTokens": 5}
    if prompt is not None:
        tokens["prompt"] = prompt
    conn.execute(
        "INSERT INTO runs (id, message_id, agent, project, status, started_at,"
        " ended_at, tokens_json, credits, error) VALUES (?, ?, ?, 'agents',"
        " 'completed', ?, ?, ?, 0, NULL)",
        (
            run_id,
            f"msg_{run_id}",
            agent,
            db.iso(started),
            db.iso(started),
            json.dumps(tokens),
        ),
    )


def _snapshot(conn: sqlite3.Connection) -> dict:
    with mock.patch.object(db, "utcnow", return_value=FIXED_NOW):
        return metrics.snapshot(conn, days=7)


class PromptEconomyReportTests(unittest.TestCase):
    def test_zero_and_three_round_trip_unchanged(self) -> None:
        conn = _connect()
        self.addCleanup(conn.close)
        _run(
            conn,
            "run_zero",
            prompt={
                "journal_injected": 0,
                "project_notes_bytes": 0,
                "skills_index_items": 1,
            },
            minutes_ago=60,
        )
        _run(
            conn,
            "run_three",
            prompt={
                "journal_injected": 3,
                "project_notes_bytes": 512,
                "skills_index_items": 4,
            },
            minutes_ago=30,
        )

        data = _snapshot(conn)

        self.assertEqual(
            [
                {
                    "journal_injected": item["journal_injected"],
                    "project_notes_bytes": item["project_notes_bytes"],
                    "skills_index_items": item["skills_index_items"],
                }
                for item in data["prompts"]
            ],
            [
                {
                    "journal_injected": 0,
                    "project_notes_bytes": 0,
                    "skills_index_items": 1,
                },
                {
                    "journal_injected": 3,
                    "project_notes_bytes": 512,
                    "skills_index_items": 4,
                },
            ],
        )
        self.assertEqual(
            json.loads(json.dumps(data["prompts"])), data["prompts"]
        )

    def test_both_fields_are_carried_next_to_skills_index_items(self) -> None:
        conn = _connect()
        self.addCleanup(conn.close)
        _run(
            conn,
            "run_partial",
            prompt={"skills_index_items": 2},
            minutes_ago=30,
        )

        data = _snapshot(conn)
        entry = data["prompts"][0]

        self.assertEqual(entry["journal_injected"], 0)
        self.assertEqual(entry["project_notes_bytes"], 0)
        self.assertEqual(entry["skills_index_items"], 2)
        self.assertEqual(entry["run_id"], "run_partial")
        self.assertEqual(entry["agent"], "ops")

    def test_runs_without_prompt_meta_are_not_assemblies(self) -> None:
        conn = _connect()
        self.addCleanup(conn.close)
        _run(conn, "run_no_prompt", prompt=None, minutes_ago=60)
        _run(
            conn,
            "run_old",
            prompt={
                "journal_injected": 3,
                "project_notes_bytes": 100,
                "skills_index_items": 1,
            },
            minutes_ago=9 * 24 * 60,
        )

        data = _snapshot(conn)

        self.assertEqual(data["prompts"], [])


if __name__ == "__main__":
    unittest.main()
