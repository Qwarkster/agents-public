"""SI-137: `metrics cache` accepts `--days` and `--window-days` interchangeably.

Both flags share the same argparse destination and window semantics, so the
printed report and JSON window are identical for a fixed clock.

Run with:  python3 -m unittest system.tests.test_metrics_cache_alias -v
"""

from __future__ import annotations

import contextlib
import io
import json
import sqlite3
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

SYSTEM = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SYSTEM))

from agentsctl import cli, db  # noqa: E402

FIXED_NOW = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)


def _fixture() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE runs (id TEXT PRIMARY KEY, message_id TEXT, agent TEXT,"
        " started_at TEXT, tokens_json TEXT)"
    )
    conn.execute("CREATE TABLE messages (id TEXT PRIMARY KEY, idempotency_key TEXT)")
    conn.execute("CREATE TABLE schedules (id TEXT PRIMARY KEY)")
    conn.execute("CREATE TABLE events (run_id TEXT, seq INTEGER, ts TEXT,"
                 " type TEXT, payload TEXT)")
    conn.execute("INSERT INTO schedules (id) VALUES ('sched_a')")
    started = db.iso(FIXED_NOW - timedelta(hours=1))
    conn.execute(
        "INSERT INTO messages (id, idempotency_key) VALUES ('msg_run', 'sched_a:1')"
    )
    conn.execute(
        "INSERT INTO runs (id, message_id, agent, started_at, tokens_json)"
        " VALUES ('run_a', 'msg_run', 'ops', ?, ?)",
        (
            started,
            json.dumps(
                {"inputTokens": 1000, "outputTokens": 10, "cacheReadTokens": 800}
            ),
        ),
    )
    payload = {
        "type": "prompt_cache_prefix_change",
        "data": {
            "changes": [
                {"contribution": "system:environment_context", "before": "a", "after": "b"}
            ]
        },
    }
    conn.execute(
        "INSERT INTO events (run_id, seq, ts, type, payload) VALUES (?, 1, ?, ?, ?)",
        ("run_a", started, "prompt_cache_prefix_change", json.dumps(payload)),
    )
    return conn


class MetricsCacheAliasTests(unittest.TestCase):
    def _run(self, *extra: str) -> tuple[int, str]:
        output = io.StringIO()
        with (
            mock.patch.object(db, "utcnow", return_value=FIXED_NOW),
            mock.patch.object(cli, "_open", side_effect=lambda args: (None, None, _fixture(), None)),
            contextlib.redirect_stdout(output),
        ):
            code = cli.main(["metrics", "cache", *extra])
        return code, output.getvalue()

    def test_days_alias_exits_zero_with_miss_report(self) -> None:
        code, output = self._run("--days", "7", "--miss-report", "--json")
        self.assertEqual(code, 0)
        data = json.loads(output)
        self.assertEqual(data["window_days"], 7)
        self.assertIn("miss_report", data)

    def test_days_and_window_days_agree(self) -> None:
        code_days, out_days = self._run("--days", "7", "--miss-report")
        code_window, out_window = self._run("--window-days", "7", "--miss-report")
        self.assertEqual((code_days, code_window), (0, 0))
        self.assertIn("window: 7d", out_days)
        self.assertEqual(out_days, out_window)

    def test_both_flags_share_destination_and_last_wins(self) -> None:
        parser = cli.build_parser()
        days = parser.parse_args(["metrics", "cache", "--days", "7", "--miss-report"])
        window = parser.parse_args(
            ["metrics", "cache", "--window-days", "7", "--miss-report"]
        )
        self.assertEqual(days.func, cli.cmd_metrics_cache)
        self.assertEqual(window.func, cli.cmd_metrics_cache)
        self.assertEqual((days.days, days.miss_report), (window.days, window.miss_report))
        self.assertEqual(days.days, 7)
        both = parser.parse_args(
            ["metrics", "cache", "--days", "3", "--window-days", "9"]
        )
        self.assertEqual(both.days, 9)


if __name__ == "__main__":
    unittest.main()
