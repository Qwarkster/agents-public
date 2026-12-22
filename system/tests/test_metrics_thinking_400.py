"""``agentsctl metrics thinking400``: the SI-113 recovery metric.

The unit is one failed run whose ``runs.error`` or ``session.error`` payload
carries the provider thinking-block 400, inside an exact ``now - days*24h``
window. The window is not calendar-day aligned: a day-aligned 7d window spans
8 UTC days and reads ~20% high, which is how the pre-SI-113 baseline 84/133 was
measured (the same rows at 7x24h are 55/111).

Run with:  python3 -m unittest system.tests.test_metrics_thinking_400 -v
"""

from __future__ import annotations

import json
import sqlite3
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import cli, db, metrics  # noqa: E402

FIXED_NOW = datetime(2026, 12, 11, 23, 43, tzinfo=timezone.utc)
THINKING = (
    "400 Bad Request: messages.3.content[].thinking in the thinking mode "
    "must be passed back to the API"
)


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE runs (id TEXT PRIMARY KEY, message_id TEXT, agent TEXT,"
        " status TEXT, started_at TEXT, error TEXT)"
    )
    conn.execute(
        "CREATE TABLE events (run_id TEXT, seq INTEGER, ts TEXT, type TEXT,"
        " agent_id TEXT, payload TEXT)"
    )
    conn.execute(
        "CREATE TABLE audit (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT,"
        " actor TEXT, action TEXT, target TEXT, detail_json TEXT)"
    )
    return conn


def _run(conn, run_id, *, message_id=None, agent="main", status="failed",
         hours_ago=1, error=None) -> None:
    started = db.iso(FIXED_NOW - timedelta(hours=hours_ago))
    conn.execute(
        "INSERT INTO runs (id, message_id, agent, status, started_at, error)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (run_id, message_id or f"msg_{run_id}", agent, status, started, error),
    )


def _event(conn, run_id, *, event_type="session.error", payload, hours_ago=1) -> None:
    ts = db.iso(FIXED_NOW - timedelta(hours=hours_ago))
    conn.execute(
        "INSERT INTO events (run_id, seq, ts, type, agent_id, payload)"
        " VALUES (?, 1, ?, ?, NULL, ?)",
        (run_id, ts, event_type, json.dumps({"type": event_type, "data": {"message": payload}})),
    )


def _report(conn, **kwargs) -> dict:
    return metrics.thinking_400_report(conn, now=FIXED_NOW, **kwargs)


class Thinking400Tests(unittest.TestCase):
    def test_counts_failed_runs_matched_on_error_or_session_event(self) -> None:
        conn = _connect()
        _run(conn, "run_err", agent="pm", error=f"exit 1: {THINKING}")
        _run(conn, "run_evt", agent="ops")
        _event(conn, "run_evt", payload=THINKING)
        _run(conn, "run_other", agent="ops", error="exit 1: tests failed")
        _run(conn, "run_completed", agent="main", status="completed")
        _event(conn, "run_completed", payload=THINKING)

        data = _report(conn)

        self.assertEqual(data["failed_runs"], 3)
        self.assertEqual(data["thinking_400_failed_runs"], 2)
        self.assertEqual(data["by_agent"], {"ops": 1, "pm": 1})
        self.assertEqual(data["thinking_400_share"], 0.667)
        self.assertEqual(data["messages"], 2)
        self.assertEqual(data["attempts_per_message"], {"1": 2})

    def test_attempts_are_grouped_per_message(self) -> None:
        conn = _connect()
        # One message, two failing attempts: the shape SI-113 caps at one
        # recovery plus one exhausted row.
        _run(conn, "run_first", message_id="msg_repeat", error=THINKING)
        _run(conn, "run_second", message_id="msg_repeat", error=THINKING)
        _run(conn, "run_single", error=THINKING)

        data = _report(conn)

        self.assertEqual(data["thinking_400_failed_runs"], 3)
        self.assertEqual(data["messages"], 2)
        self.assertEqual(data["attempts_per_message"], {"1": 1, "2": 1})

    def test_text_in_tool_output_is_not_a_provider_rejection(self) -> None:
        conn = _connect()
        _run(conn, "run_echo", error="exit 1: turn budget")
        # A tool echoed the provider text (e.g. reading this file); only the
        # session.error event is the rejection itself.
        _event(conn, "run_echo", event_type="tool.execution_complete", payload=THINKING)

        self.assertEqual(_report(conn)["thinking_400_failed_runs"], 0)

    def test_window_is_exact_hours_not_calendar_days(self) -> None:
        conn = _connect()
        _run(conn, "inside", hours_ago=167)
        _run(conn, "outside", hours_ago=169, error=THINKING)

        data = _report(conn, days=7)

        self.assertEqual(data["window"]["days"], 7)
        self.assertEqual(data["failed_runs"], 1)
        self.assertEqual(data["thinking_400_failed_runs"], 0)

    def test_recovery_counts_read_the_audit_window(self) -> None:
        conn = _connect()
        for action, count, hours_ago in (
            (metrics.THINKING_400_RECOVERY_ACTION, 2, 5),
            (metrics.THINKING_400_EXHAUSTED_ACTION, 1, 6),
            (metrics.THINKING_400_RECOVERY_ACTION, 9, 200),
        ):
            for _ in range(count):
                conn.execute(
                    "INSERT INTO audit (ts, actor, action, detail_json) VALUES (?, 'runner', ?, '{}')",
                    (db.iso(FIXED_NOW - timedelta(hours=hours_ago)), action),
                )

        data = _report(conn)

        self.assertEqual(data["recovery"], {"granted": 2, "exhausted": 1})

    def test_render_names_the_window_and_the_recovery_counts(self) -> None:
        conn = _connect()
        _run(conn, "run_err", agent="pm", error=THINKING)

        text = metrics.render_thinking_400(_report(conn))

        self.assertIn("thinking-block 400, last 7d", text)
        self.assertIn("2026-12-04T23:43:00Z..2026-12-11T23:43:00Z", text)
        self.assertIn("failed runs 1 | with 400 1 (100%)", text)
        self.assertIn("by agent: pm 1", text)
        self.assertIn("messages: 1 | attempts per message: 1x1", text)
        self.assertIn("granted=0 exhausted=0", text)

    def test_parses_as_a_metrics_subcommand(self) -> None:
        args = cli.build_parser().parse_args(["metrics", "thinking400", "--days", "3"])

        self.assertEqual(args.func, cli.cmd_metrics_thinking_400)
        self.assertEqual(args.days, 3)
        self.assertEqual(args.format, "table")


if __name__ == "__main__":
    unittest.main()
