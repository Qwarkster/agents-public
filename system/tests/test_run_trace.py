"""Contract tests for the per-run tool trace (SI-014).

Run with:  python3 -m unittest discover -s system/tests -v
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import cli, db  # noqa: E402
from agentsctl import trace  # noqa: E402
from agentsctl.config import Settings  # noqa: E402


class RunTraceWriterTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.runtime = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def start(self, name: str, arguments, call_id: str = "c1", ts: str = "2026-11-20T10:00:00Z") -> dict:
        return {
            "type": "tool.execution_start",
            "timestamp": ts,
            "data": {"toolName": name, "arguments": arguments, "toolCallId": call_id},
        }

    def complete(self, call_id: str = "c1", success: bool = True, ts: str = "2026-11-20T10:00:01Z") -> dict:
        return {
            "type": "tool.execution_complete",
            "timestamp": ts,
            "data": {"success": success, "toolCallId": call_id},
        }

    def test_appends_one_line_per_tool_step(self) -> None:
        writer = trace.RunTrace(self.runtime, "run_1", "msg_1")
        writer.record(self.start("bash", {"command": "ls"}), 1)
        writer.record(self.complete(), 2)
        writer.record(self.start("edit", {"path": "a.py"}, call_id="c2"), 3)
        entries = trace.read_trace(self.runtime, "run_1")
        self.assertEqual(len(entries), 3)
        self.assertEqual([e["step"] for e in entries], ["tool.start", "tool.complete", "tool.start"])
        self.assertEqual(entries[0]["tool"], "bash")
        self.assertEqual(entries[0]["message_id"], "msg_1")
        self.assertEqual(entries[1]["status"], "ok")
        self.assertIsInstance(entries[1]["duration_ms"], float)

    def test_failed_call_records_error_status(self) -> None:
        writer = trace.RunTrace(self.runtime, "run_1", "msg_1")
        writer.record(self.start("bash", {"command": "false"}), 1)
        writer.record(self.complete(success=False), 2)
        entries = trace.read_trace(self.runtime, "run_1")
        self.assertEqual(entries[1]["status"], "error")

    def test_order_is_monotonic_and_append_only_on_retry(self) -> None:
        first = trace.RunTrace(self.runtime, "run_1", "msg_1")
        first.record(self.start("bash", {"command": "one"}, call_id="a"), 1)
        first.record(self.complete(call_id="a"), 2)
        retry = trace.RunTrace(self.runtime, "run_1", "msg_1")
        retry.record(self.start("bash", {"command": "two"}, call_id="b"), 3)
        retry.record(self.complete(call_id="b"), 4)
        entries = trace.read_trace(self.runtime, "run_1")
        self.assertEqual(len(entries), 4)
        self.assertEqual([e["seq"] for e in entries], [1, 2, 3, 4])
        self.assertTrue(all(isinstance(e["ts"], str) and e["ts"] for e in entries))

    def test_large_args_are_truncated_and_secrets_redacted(self) -> None:
        writer = trace.RunTrace(self.runtime, "run_1", "msg_1")
        big = "x" * 10_000
        writer.record(self.start("bash", {"data": big, "api_key": "sk-live-secret"}), 1)
        entry = trace.read_trace(self.runtime, "run_1")[0]
        self.assertLessEqual(len(entry["args"]), trace.ARGS_PREVIEW_LIMIT + 3)
        self.assertNotIn("sk-live-secret", entry["args"])
        self.assertTrue(entry["args_digest"].startswith("sha256:"))

    def test_record_prompt_keeps_duration_ms(self) -> None:
        writer = trace.RunTrace(self.runtime, "run_1", "msg_1")
        writer.record_prompt({"bytes": 10, "duration_ms": 42.5})
        entry = trace.read_trace(self.runtime, "run_1")[0]
        self.assertEqual(entry["step"], "prompt.assembled")
        self.assertEqual(entry["duration_ms"], 42.5)

    def test_write_failure_is_best_effort(self) -> None:
        writer = trace.RunTrace(self.runtime, "run_1", "msg_1")
        writer.path = self.runtime / "missing" / "\0bad" / "events.jsonl"
        writer.record(self.start("bash", {"command": "ls"}), 1)  # must not raise
        self.assertTrue(writer.disabled)


class ShowTraceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        config = self.settings.org_config_path
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({"agents": {"ops": {"role": "Ops"}}}), encoding="utf-8")
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        now = "2026-11-20T09:59:00Z"
        self.conn.execute(
            "INSERT INTO messages(id, root_id, sender, recipient, type, subject, created_at, updated_at) "
            "VALUES ('msg_1', 'msg_1', 'test', 'ops', 'task', 'subject', ?, ?)",
            (now, now),
        )
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, status, exit_code, started_at, ended_at) "
            "VALUES ('run_1', 'msg_1', 'ops', 'ok', 0, ?, ?)",
            (now, now),
        )
        self.conn.commit()

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def show(self, **overrides) -> tuple[int, str]:
        args = argparse.Namespace(home=str(self.home), id="msg_1", json=False, trace=True)
        for key, value in overrides.items():
            setattr(args, key, value)
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = cli.cmd_show(args)
        return code, buffer.getvalue()

    def write_trace(self) -> None:
        writer = trace.RunTrace(self.settings.runtime_dir, "run_1", "msg_1")
        writer.record(
            {
                "type": "tool.execution_start",
                "timestamp": "2026-11-20T10:00:00Z",
                "data": {"toolName": "bash", "arguments": {"command": "ls"}, "toolCallId": "c1"},
            },
            1,
        )
        writer.record(
            {
                "type": "tool.execution_complete",
                "timestamp": "2026-11-20T10:00:01Z",
                "data": {"success": True, "toolCallId": "c1"},
            },
            2,
        )

    def test_text_trace_renders_steps(self) -> None:
        self.write_trace()
        code, output = self.show()
        self.assertEqual(code, 0)
        self.assertIn("trace:", output)
        self.assertIn("tool.start", output)
        self.assertIn("bash", output)
        self.assertIn("run run_1", output)

    def test_json_trace_machine_output(self) -> None:
        self.write_trace()
        code, output = self.show(json=True)
        self.assertEqual(code, 0)
        payload = json.loads(output)
        self.assertEqual(payload["trace"][0]["run_id"], "run_1")
        self.assertEqual(len(payload["trace"][0]["entries"]), 2)
        self.assertEqual(payload["trace"][0]["entries"][0]["tool"], "bash")

    def test_missing_trace_degrades_clearly(self) -> None:
        code, output = self.show()
        self.assertEqual(code, 0)
        self.assertIn("no trace recorded", output)
        code, output = self.show(json=True)
        self.assertEqual(json.loads(output)["trace"][0]["entries"], [])


if __name__ == "__main__":
    unittest.main()
