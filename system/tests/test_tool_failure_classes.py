"""SI-111: a tool-error taxonomy from stored failure messages.

A failed tool call is a different unit from a failed run (SI-026/SI-117): the
run often recovers, and the message names the provider or shell layer. These
tests pin one fixture per class, prove that reclassifying stored completions
yields at least five non-generic classes, and prove that the run-level
``failures.by_class`` and the tool-level ``failures.tool_by_class`` stay
separate blocks.

Run with:  python3 -m unittest system.tests.test_tool_failure_classes -v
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

from agentsctl import db, hooks, metrics  # noqa: E402

FIXED_NOW = datetime(2026, 12, 12, 2, 0, tzinfo=timezone.utc)

# One representative message per class, matching shapes observed in the live
# 14-day window (the create and kill fixtures are also SI-132 corpus members).
SAMPLES = {
    "already_exists": "Path already exists",
    "result_checkpoint": (
        "Tool error: create was blocked before it ran (guard: tool.pre)."
        " Reason: create targets '/org/runtime/out/run_1/result.json', this"
        " run's own result.json; the supervisor pre-created it as the result"
        " checkpoint and it already exists. Write your final result with edit"
    ),
    "missing_path": "Parent directory does not exist",
    "invalid_args": "'kill' command must specify at least one numeric PID",
    "denied": (
        "Permission to run this tool was denied due to the following rules:"
        " `shell(git push)`"
    ),
    "timeout": "command timed out after 120s",
    "network": "Error: Failed to fetch https://example.com/doc - status code 404",
    "exit_code": "exit status 1",
}
GENERIC = "unknown"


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


def _run(conn, run_id, *, status="completed", error=None, minutes_ago=60) -> None:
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
        "INSERT INTO events (run_id, seq, ts, type, agent_id, payload)"
        " VALUES (?, ?, ?, ?, NULL, ?)",
        (run_id, seq, ts, event_type, payload),
    )


def _failed_call(conn, run_id, seq, tool, call_id, message, *, code="failure", **data):
    _event(conn, run_id, seq, "tool.execution_start", {"toolName": tool, "toolCallId": call_id})
    payload = {"toolCallId": call_id, "success": False, "error": {"code": code, "message": message}}
    payload.update(data)
    _event(conn, run_id, seq + 1, "tool.execution_complete", payload)


def _hook(conn, run_id, *, tool="bash", call_id=None, stored_class=None, stdout="") -> None:
    detail = {"event": "tool.fail", "status": "ok", "tool": tool}
    if call_id:
        detail["call_id"] = call_id
    if stored_class:
        detail["error_class"] = stored_class
    if stdout:
        detail["stdout"] = stdout
    conn.execute(
        "INSERT INTO audit (ts, actor, action, target, detail_json)"
        " VALUES (?, 'main', 'hook.tool.fail', ?, ?)",
        (db.iso(FIXED_NOW - timedelta(minutes=60)), run_id, json.dumps(detail)),
    )


class ClassifierTests(unittest.TestCase):
    def test_one_fixture_per_named_class(self) -> None:
        for expected, message in SAMPLES.items():
            with self.subTest(expected=expected):
                self.assertEqual(metrics.classify_tool_error(message), expected)
        self.assertGreaterEqual(
            len({name for name in SAMPLES if name != GENERIC}), 5
        )

    def test_every_class_is_in_the_enum(self) -> None:
        self.assertEqual(set(SAMPLES) | {GENERIC}, set(metrics.TOOL_ERROR_CLASSES))

    def test_unrecognised_and_empty_text_is_the_generic_class(self) -> None:
        for message in ("", None, "something nobody has seen yet"):
            with self.subTest(message=message):
                self.assertEqual(metrics.classify_tool_error(message), GENERIC)

    def test_provider_code_and_shell_exit_are_fallbacks(self) -> None:
        self.assertEqual(
            metrics.classify_tool_error("opaque", code="denied"), "denied"
        )
        self.assertEqual(metrics.classify_tool_error("", exit_code=2), "exit_code")
        self.assertEqual(metrics.classify_tool_error("", exit_code=0), GENERIC)

    def test_run_and_tool_taxonomies_are_separate(self) -> None:
        # A turn-budget stop is a run class, not a tool class; a create clash
        # is a tool class, not a run class.
        self.assertEqual(
            metrics.classify_error("turn budget reached (80 turns, limit 80)"),
            "turn_budget",
        )
        self.assertEqual(
            metrics.classify_tool_error("turn budget reached (80 turns, limit 80)"),
            GENERIC,
        )
        self.assertEqual(metrics.classify_error("Path already exists"), GENERIC)
        self.assertEqual(
            metrics.classify_tool_error("Path already exists"), "already_exists"
        )


class HookPayloadTests(unittest.TestCase):
    def test_payload_carries_the_tool_class(self) -> None:
        cases = {
            "Path already exists": "already_exists",
            "'kill' command must specify at least one numeric PID": "invalid_args",
            "No such file or directory": "missing_path",
            "blocked by policy": "denied",
            "timed out after 5s": "timeout",
            "connection reset by peer": "network",
            "exit status 2": "exit_code",
        }
        for message, expected in cases.items():
            event = {
                "type": "tool.execution_complete",
                "data": {
                    "toolCallId": "c1",
                    "success": False,
                    "error": {"code": "failure", "message": message},
                },
            }
            with self.subTest(expected=expected):
                payload = hooks.tool_fail_payload(event, {"c1": "bash"})
                self.assertEqual(payload["error_class"], expected)

    def test_shell_exit_code_without_a_message_is_exit_code(self) -> None:
        event = {
            "type": "tool.execution_complete",
            "data": {
                "toolCallId": "c1",
                "success": False,
                "shellExecution": {"exitCode": 2},
            },
        }
        payload = hooks.tool_fail_payload(event, {"c1": "bash"})
        self.assertEqual(payload["error_class"], "exit_code")


class StoredReclassifyTests(unittest.TestCase):
    def _seeded(self) -> sqlite3.Connection:
        conn = _connect()
        _run(conn, "r1", status="completed")
        seq = 0
        for index, message in enumerate(SAMPLES.values()):
            _failed_call(conn, "r1", seq, f"tool{index}", f"c{index}", message)
            seq += 2
        # A duplicate completion for c0 must still count once.
        _event(
            conn,
            "r1",
            seq,
            "tool.execution_complete",
            {
                "toolCallId": "c0",
                "success": False,
                "error": {"code": "failure", "message": SAMPLES["already_exists"]},
            },
        )
        return conn

    def _counts(self, conn) -> dict:
        with mock.patch.object(db, "utcnow", return_value=FIXED_NOW):
            return metrics.tool_failure_counts(
                conn, db.iso(FIXED_NOW - timedelta(days=14))
            )

    def test_reclassifying_stored_calls_yields_five_plus_classes(self) -> None:
        failures = self._counts(self._seeded())
        non_generic = {
            name: count
            for name, count in failures["by_class"].items()
            if name != GENERIC and count
        }
        self.assertGreaterEqual(len(non_generic), 5)
        self.assertEqual(failures["by_class"]["unknown"], 0)
        self.assertEqual(sum(failures["by_class"].values()), failures["tool_total"])
        self.assertEqual(set(failures["by_class"]), set(metrics.TOOL_ERROR_CLASSES))
        self.assertEqual(failures["by_class"], {
            "already_exists": 1,
            "result_checkpoint": 1,
            "missing_path": 1,
            "invalid_args": 1,
            "denied": 1,
            "timeout": 1,
            "network": 1,
            "exit_code": 1,
            "unknown": 0,
        })

    def test_legacy_stored_class_is_normalised_when_the_message_is_gone(self) -> None:
        conn = _connect()
        _run(conn, "r1", status="completed")
        _run(conn, "r2", status="completed")
        _run(conn, "r3", status="completed")
        _hook(conn, "r1", tool="edit", stdout="tool.fail tool=edit class=is_error\n")
        _hook(conn, "r2", tool="bash", stdout="tool.fail tool=bash class=exit_timeout\n")
        _hook(conn, "r3", tool="create", stored_class="create_exists", call_id="c9")
        failures = self._counts(conn)
        self.assertEqual(failures["by_class"]["unknown"], 1)
        self.assertEqual(failures["by_class"]["timeout"], 1)
        self.assertEqual(failures["by_class"]["already_exists"], 1)

    def test_result_checkpoint_is_counted_apart_from_ordinary_exists(self) -> None:
        conn = _connect()
        _run(conn, "r1", status="completed")
        _failed_call(
            conn, "r1", 0, "create", "ordinary",
            "Path already exists",
        )
        _failed_call(
            conn, "r1", 2, "create", "checkpoint",
            "Tool error: create was blocked before it ran (guard: tool.pre)."
            " Reason: create targets '/org/runtime/out/run_1/result.json', this"
            " run's own result.json; the supervisor pre-created it as the result"
            " checkpoint and it already exists. Write your final result with edit",
        )
        _hook(
            conn, "r1", tool="create", call_id="checkpoint",
            stored_class="result_checkpoint",
        )
        failures = self._counts(conn)
        self.assertEqual(failures["by_class"]["already_exists"], 1)
        self.assertEqual(failures["by_class"]["result_checkpoint"], 1)
        self.assertEqual(failures["tool_total"], 2)

    def test_snapshot_keeps_run_and_tool_class_blocks_apart(self) -> None:
        conn = _connect()
        _run(conn, "r1", status="failed", error="turn budget reached (80 turns, limit 80)")
        _failed_call(conn, "r1", 0, "create", "c1", "Path already exists")
        with mock.patch.object(db, "utcnow", return_value=FIXED_NOW):
            data = metrics.snapshot(conn, days=14)
        failures = data["failures"]
        # The run block is still the SI-026/SI-117 taxonomy.
        self.assertEqual(failures["by_class"]["turn_budget"], 1)
        self.assertEqual(failures["by_class"]["unknown"], 0)
        # The tool block is SI-111's, and does not overwrite by_class.
        self.assertEqual(failures["tool_by_class"]["already_exists"], 1)
        self.assertEqual(failures["tool_by_class"]["unknown"], 0)
        table = metrics.render_table(data)
        self.assertIn("tool failure classes:", table)
        self.assertIn("already_exists=1", table)


if __name__ == "__main__":
    unittest.main()
