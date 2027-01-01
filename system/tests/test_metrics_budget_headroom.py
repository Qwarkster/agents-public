"""SI-078: `agentsctl metrics budget` reports headroom, not just a band.

These tests cover `metrics budget` itself. The live guard carried a 250M
`sched_self_improvement` cap after PR #564 until the 2026-12-31 human decision
removed the budget segment (the command stays available standalone), so the
JSON and the one-line reason carry used, remaining, cap, override cap, pct and
the next rolling-window relief date. Exit codes stay 0 under/warn and 1 over.

Run with:  python3 -m unittest system.tests.test_metrics_budget_headroom -v
"""

from __future__ import annotations

import json
import sqlite3
import sys
import unittest
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import db, metrics  # noqa: E402

SCHEDULE = "sched_budget"
CAP_250M = 250_000_000


def _db(ticks: list[tuple[int, int]]) -> sqlite3.Connection:
    """In-memory DB with one schedule and ``(hours_ago, tokens)`` ticks."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE schedules (id TEXT PRIMARY KEY)")
    conn.execute("CREATE TABLE messages (id TEXT PRIMARY KEY, idempotency_key TEXT, refs_json TEXT)")
    conn.execute(
        "CREATE TABLE runs (id TEXT PRIMARY KEY, message_id TEXT, agent TEXT,"
        " status TEXT, started_at TEXT, tokens_json TEXT, credits REAL)"
    )
    conn.execute("INSERT INTO schedules (id) VALUES (?)", (SCHEDULE,))
    now = db.utcnow()
    for index, (hours_ago, tokens) in enumerate(ticks):
        message_id = f"msg_{index}"
        conn.execute(
            "INSERT INTO messages VALUES (?, ?, ?)",
            (message_id, f"{SCHEDULE}:slot{index}", "{}"),
        )
        conn.execute(
            "INSERT INTO runs VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                f"run_{index}",
                message_id,
                "main",
                "completed",
                db.iso(now - timedelta(hours=hours_ago)),
                json.dumps({"inputTokens": tokens, "outputTokens": 0}),
                0.0,
            ),
        )
    return conn


class BudgetHeadroomTests(unittest.TestCase):
    def test_under_cap_reports_headroom_and_relief_date(self) -> None:
        conn = _db([(24, 1_000_000), (12, 650_000)])

        result = metrics.budget_check(conn, schedule=SCHEDULE, max_tokens=CAP_250M)

        self.assertFalse(result["over_budget"])
        self.assertEqual(result["band"], "under")
        self.assertEqual(result["used"], 1_650_000)
        self.assertEqual(result["cap"], CAP_250M)
        self.assertEqual(result["remaining"], CAP_250M - 1_650_000)
        self.assertEqual(result["pct"], 0.7)
        self.assertTrue(result["reset_at"].endswith("Z"))
        self.assertGreater(result["reset_at"], db.iso())
        self.assertIn("cap 250.00M", result["reason"])
        self.assertIn("remaining 248.35M", result["reason"])
        self.assertIn(result["reset_at"], result["reason"])

    def test_warn_zone_reports_remaining(self) -> None:
        conn = _db([(24, 8_300_000)])

        result = metrics.budget_check(conn, schedule=SCHEDULE, max_tokens=10_000_000)

        self.assertEqual(result["band"], "warning")
        self.assertFalse(result["over_budget"])
        self.assertEqual(result["pct"], 83.0)
        self.assertEqual(result["remaining"], 1_700_000)
        self.assertIn("83.0%", result["reason"])

    def test_over_cap_reports_zero_remaining_and_relief_date(self) -> None:
        conn = _db([(24, 6_000_000), (2, 6_000_000)])

        result = metrics.budget_check(conn, schedule=SCHEDULE, max_tokens=10_000_000)

        self.assertTrue(result["over_budget"])
        self.assertEqual(result["band"], "over")
        self.assertEqual(result["used"], 12_000_000)
        self.assertEqual(result["remaining"], 0)
        self.assertEqual(result["pct"], 120.0)
        self.assertIsNotNone(result["reset_at"])
        self.assertIn("over budget", result["reason"])
        self.assertIn("cap 10.00M", result["reason"])

    def test_override_cap_is_reported_and_defaults_to_double(self) -> None:
        conn = _db([(24, 1_000_000)])

        explicit = metrics.budget_check(
            conn, schedule=SCHEDULE, max_tokens=CAP_250M, override_tokens=350_000_000
        )
        default = metrics.budget_check(conn, schedule=SCHEDULE, max_tokens=CAP_250M)

        self.assertEqual(explicit["override_cap"], 350_000_000)
        self.assertEqual(default["override_cap"], 2 * CAP_250M)
        self.assertIn("override cap 350.00M", explicit["reason"])
        args = __import__("agentsctl.cli", fromlist=["build_parser"]).build_parser().parse_args(
            [
                "metrics", "budget", "--schedule", SCHEDULE,
                "--max-tokens", str(CAP_250M), "--override-tokens", "350000000", "--json",
            ]
        )
        self.assertEqual(args.override_tokens, 350_000_000)


if __name__ == "__main__":
    unittest.main()
