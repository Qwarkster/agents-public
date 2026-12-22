"""Per-tool failure counts in ``agentsctl metrics`` (SI-094).

``failures.by_tool`` counts failed tool calls for runs in the same window as
``failures.by_class``, so a flaky tool is visible even when the run completed
after recovering. The block sums to ``failures.tool_total``; the failed-run
total stays a separate unit. ``failures.tool_by_class`` is the SI-111
tool-error taxonomy (``by_class`` stays the run taxonomy).
"""

from __future__ import annotations

import json
import sqlite3
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import db, metrics  # noqa: E402

FIXED_NOW = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE runs (id TEXT PRIMARY KEY, message_id TEXT, agent TEXT,"
        " project TEXT, status TEXT, started_at TEXT, ended_at TEXT,"
        " tokens_json TEXT, credits REAL, error TEXT)"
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


def _run(conn, run_id, *, status="completed", minutes_ago=60, error=None) -> None:
    started = FIXED_NOW - timedelta(minutes=minutes_ago)
    conn.execute(
        "INSERT INTO runs (id, message_id, agent, project, status, started_at,"
        " ended_at, tokens_json, credits, error) VALUES (?, ?, 'main', 'demo', ?, ?, ?, '{}', 0, ?)",
        (run_id, f"msg_{run_id}", status, db.iso(started), db.iso(started), error),
    )


def _event(conn, run_id, seq, event_type, data, *, minutes_ago=60) -> None:
    ts = db.iso(FIXED_NOW - timedelta(minutes=minutes_ago))
    payload = json.dumps({"type": event_type, "data": data})
    conn.execute(
        "INSERT INTO events (run_id, seq, ts, type, agent_id, payload) VALUES (?, ?, ?, ?, NULL, ?)",
        (run_id, seq, ts, event_type, payload),
    )


def _start(conn, run_id, seq, tool, call_id, **kwargs) -> None:
    _event(conn, run_id, seq, "tool.execution_start", {"toolName": tool, "toolCallId": call_id}, **kwargs)


def _complete(conn, run_id, seq, call_id, success, **kwargs) -> None:
    data = {"toolCallId": call_id, "success": success}
    if not success:
        data["error"] = {"code": "failure", "message": "boom"}
    _event(conn, run_id, seq, "tool.execution_complete", data, **kwargs)


def _hook(conn, run_id, *, tool=None, call_id=None, stdout="", **kwargs) -> None:
    """One ``tool.fail`` audit row; SI-106 rows carry tool and call_id."""
    ts = db.iso(FIXED_NOW - timedelta(minutes=kwargs.get("minutes_ago", 60)))
    detail = {"event": "tool.fail", "status": "ok"}
    if tool:
        detail["tool"] = tool
    if call_id:
        detail["call_id"] = call_id
    if stdout:
        detail["stdout"] = stdout
    conn.execute(
        "INSERT INTO audit (ts, actor, action, target, detail_json)"
        " VALUES (?, 'main', 'hook.tool.fail', ?, ?)",
        (ts, run_id, json.dumps(detail)),
    )


def _seeded() -> sqlite3.Connection:
    conn = _connect()
    # r1 completed after two tool failures and one success.
    _run(conn, "r1", status="completed", minutes_ago=60)
    _start(conn, "r1", 1, "bash", "c1")
    _complete(conn, "r1", 2, "c1", False)
    _start(conn, "r1", 3, "edit", "c2")
    _complete(conn, "r1", 4, "c2", False)
    _start(conn, "r1", 5, "bash", "c3")
    _complete(conn, "r1", 6, "c3", True)
    # r2 failed with one failed bash call.
    _run(conn, "r2", status="failed", minutes_ago=120, error="worker lost")
    _start(conn, "r2", 1, "bash", "c4")
    _complete(conn, "r2", 2, "c4", False)
    # r3 is outside the 7d window and must not contribute.
    _run(conn, "r3", status="completed", minutes_ago=9 * 24 * 60)
    _start(conn, "r3", 1, "bash", "c5", minutes_ago=9 * 24 * 60)
    _complete(conn, "r3", 2, "c5", False, minutes_ago=9 * 24 * 60)
    # r1c: a failed completion whose start event is missing.
    _run(conn, "r1c", status="completed", minutes_ago=30)
    _complete(conn, "r1c", 1, "c6", False, minutes_ago=30)
    return conn


class ToolFailureMetricTests(unittest.TestCase):
    def _snapshot(self, conn) -> dict:
        with mock.patch.object(db, "utcnow", return_value=FIXED_NOW):
            return metrics.snapshot(conn, days=7)

    def test_counts_failed_calls_by_tool_and_reconciles_with_its_total(self) -> None:
        data = self._snapshot(_seeded())
        failures = data["failures"]
        self.assertEqual(
            failures["by_tool"],
            {"bash": 2, "edit": 1, "(unattributed)": 1},
        )
        self.assertEqual(failures["tool_total"], 4)
        self.assertEqual(sum(failures["by_tool"].values()), failures["tool_total"])
        self.assertEqual(sum(failures["tool_by_class"].values()), failures["tool_total"])
        self.assertEqual(failures["tool_by_class"]["unknown"], 4)
        self.assertEqual(data["failures"]["tool_by_class"], failures["tool_by_class"])

    def test_failed_run_block_is_unchanged(self) -> None:
        data = self._snapshot(_seeded())
        failures = data["failures"]
        self.assertEqual(failures["total"], 1)
        self.assertEqual(sum(failures["by_class"].values()), failures["total"])
        self.assertEqual(failures["by_class"]["worker_lost"], 1)

    def test_success_and_old_runs_are_not_counted(self) -> None:
        failures = metrics.tool_failure_counts(_seeded(), db.iso(FIXED_NOW - timedelta(days=7)))
        self.assertNotIn("r3", json.dumps(failures))
        self.assertEqual(failures["by_tool"].get("view", 0), 0)
        # One success (c3) in r1 and one in-window completed run's failure set.
        self.assertEqual(failures["tool_total"], 4)

    def test_renders_table_line_and_prometheus_counters(self) -> None:
        data = self._snapshot(_seeded())
        table = metrics.render_table(data)
        self.assertIn("tool failures: bash=2  (unattributed)=1  edit=1  (total=4)", table)
        text = metrics.render_prometheus(data)
        self.assertIn("agents_tool_failures_total", text)
        self.assertIn('agents_tool_failures_total{tool="bash"} 2', text)
        self.assertIn('agents_tool_failures_total{tool="edit"} 1', text)
        self.assertIn('agents_tool_failures_total{tool="(unattributed)"} 1', text)
        concise = metrics.render_concise(data)
        self.assertIn("tools=4", concise)

    def test_concise_omits_tools_when_there_are_none(self) -> None:
        conn = _connect()
        _run(conn, "r1", status="completed", minutes_ago=60)
        text = metrics.render_concise(self._snapshot(conn))
        self.assertNotIn("tools=", text)

    def test_one_failure_fixture_agrees_between_both_counts(self) -> None:
        conn = _connect()
        _run(conn, "r1", status="completed", minutes_ago=60)
        _start(conn, "r1", 1, "bash", "c1")
        _complete(conn, "r1", 2, "c1", False)
        _hook(conn, "r1", tool="bash", call_id="c1")
        failures = metrics.tool_failure_counts(
            conn, db.iso(FIXED_NOW - timedelta(days=7))
        )
        self.assertEqual(failures["tool_total"], 1)
        self.assertEqual(failures["by_tool"], {"bash": 1})
        self.assertEqual(sum(failures["by_class"].values()), 1)
        report = metrics.tool_failure_reconciliation(
            conn, db.iso(FIXED_NOW - timedelta(days=7))
        )
        self.assertEqual(report["hook_rows"], 1)
        self.assertEqual(report["db_paired"], 1)
        self.assertEqual(report["overlap"], 1)
        self.assertEqual(report["counted"], 1)
        self.assertIsNotNone(report["events_since"])

    def test_hook_row_covers_a_call_whose_events_were_pruned(self) -> None:
        conn = _connect()
        _run(conn, "r1", status="completed", minutes_ago=60)
        _hook(conn, "r1", tool="create", call_id="c9")
        failures = metrics.tool_failure_counts(
            conn, db.iso(FIXED_NOW - timedelta(days=7))
        )
        self.assertEqual(failures["tool_total"], 1)
        self.assertEqual(failures["by_tool"], {"create": 1})
        self.assertEqual(failures["by_class"]["unknown"], 1)
        report = metrics.tool_failure_reconciliation(
            conn, db.iso(FIXED_NOW - timedelta(days=7))
        )
        self.assertEqual(report["db_paired"], 0)
        self.assertEqual(report["hook_rows"], 1)
        self.assertEqual(report["counted"], 1)

    def test_legacy_hook_row_is_attributed_from_stdout(self) -> None:
        conn = _connect()
        _run(conn, "r1", status="completed", minutes_ago=60)
        _hook(conn, "r1", stdout="tool.fail agent=pm tool=edit class=is_error\n")
        failures = metrics.tool_failure_counts(
            conn, db.iso(FIXED_NOW - timedelta(days=7))
        )
        self.assertEqual(failures["tool_total"], 1)
        self.assertEqual(failures["by_tool"], {"edit": 1})
        self.assertEqual(failures["by_class"]["unknown"], 1)

    def test_legacy_hook_row_does_not_double_count_a_db_pair(self) -> None:
        conn = _connect()
        _run(conn, "r1", status="completed", minutes_ago=60)
        _start(conn, "r1", 1, "bash", "c1")
        _complete(conn, "r1", 2, "c1", False)
        _hook(conn, "r1", stdout="tool.fail agent=pm tool=bash class=is_error\n")
        failures = metrics.tool_failure_counts(
            conn, db.iso(FIXED_NOW - timedelta(days=7))
        )
        self.assertEqual(failures["tool_total"], 1)
        self.assertEqual(failures["by_tool"], {"bash": 1})
        self.assertEqual(sum(failures["by_class"].values()), 1)

    def test_duplicate_completion_events_count_once(self) -> None:
        conn = _connect()
        _run(conn, "r1", status="completed", minutes_ago=60)
        _start(conn, "r1", 1, "bash", "c1")
        _complete(conn, "r1", 2, "c1", False)
        _complete(conn, "r1", 3, "c1", False)
        _hook(conn, "r1", tool="bash", call_id="c1")
        _hook(conn, "r1", tool="bash", call_id="c1")
        failures = metrics.tool_failure_counts(
            conn, db.iso(FIXED_NOW - timedelta(days=7))
        )
        self.assertEqual(failures["tool_total"], 1)
        self.assertEqual(failures["by_tool"], {"bash": 1})
        self.assertEqual(sum(failures["by_class"].values()), 1)

    def test_renders_both_reconciliation_counts(self) -> None:
        conn = _connect()
        _run(conn, "r1", status="completed", minutes_ago=60)
        _start(conn, "r1", 1, "bash", "c1")
        _complete(conn, "r1", 2, "c1", False)
        _hook(conn, "r1", tool="bash", call_id="c1")
        report = metrics.tool_failure_reconciliation(
            conn, db.iso(FIXED_NOW - timedelta(days=7))
        )
        text = metrics.render_tool_failure_reconciliation(report)
        self.assertIn("tool.fail hook rows: 1", text)
        self.assertIn("db paired calls:     1", text)
        self.assertIn("counted once:        1", text)

    def test_missing_events_table_reports_zero(self) -> None:
        conn = _connect()
        conn.execute("DROP TABLE events")
        _run(conn, "r1", status="completed", minutes_ago=60)
        with mock.patch.object(db, "utcnow", return_value=FIXED_NOW):
            data = metrics.snapshot(conn, days=7)
        self.assertEqual(data["failures"]["by_tool"], {})
        self.assertEqual(data["failures"]["tool_total"], 0)
        self.assertEqual(sum(data["failures"]["tool_by_class"].values()), 0)


if __name__ == "__main__":
    unittest.main()
