"""SI-157: a done run's verify is receipted in the trace and shown.

Run with:  python3 -m unittest system.tests.test_verify_receipt -v
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agentsctl import cli, inbox, runner, trace  # noqa: E402
from test_core import OrgTestCase  # noqa: E402

PASS_COMMAND = 'python3 -c "print(\'ok\')"'


def done_result(**overrides) -> dict:
    payload = {
        "status": "done",
        "summary": "shipped the thing",
        "artifacts": [],
        "questions": [],
        "next_actions": [],
        "memories": [],
    }
    payload.update(overrides)
    return payload


class VerifyReceiptTraceTests(unittest.TestCase):
    def setUp(self) -> None:
        import tempfile

        self._tmp = tempfile.TemporaryDirectory()
        self.runtime = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_passing_verify_records_exit_zero_and_duration(self) -> None:
        writer = trace.RunTrace(self.runtime, "run_1", "msg_1")
        writer.record_verify(
            {"command": "pytest -q", "exit_code": 0, "duration_ms": 1234, "output_tail": "ok\n"}
        )
        entries = trace.read_trace(self.runtime, "run_1")
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["step"], "verify.receipt")
        self.assertEqual(entries[0]["exit_code"], 0)
        self.assertEqual(entries[0]["duration_ms"], 1234)
        self.assertEqual(entries[0]["status"], "ok")
        self.assertEqual(entries[0]["tool"], "pytest -q")
        self.assertIsNone(entries[0]["first_failing_line"])

    def test_failing_verify_records_first_failing_line_only(self) -> None:
        writer = trace.RunTrace(self.runtime, "run_1", "msg_1")
        output = "\n  FAILED test_a.py::test_one\nAssertionError: nope\n"
        writer.record_verify(
            {"command": "pytest -q", "exit_code": 1, "duration_ms": 42, "output_tail": output}
        )
        entry = trace.read_trace(self.runtime, "run_1")[0]
        self.assertEqual(entry["status"], "failed")
        self.assertEqual(entry["exit_code"], 1)
        self.assertEqual(entry["first_failing_line"], "FAILED test_a.py::test_one")

    def test_no_verify_command_records_nothing(self) -> None:
        writer = trace.RunTrace(self.runtime, "run_1", "msg_1")
        writer.record_verify({"command": "", "exit_code": 0})
        writer.record_verify({"exit_code": 0})
        self.assertEqual(trace.read_trace(self.runtime, "run_1"), [])


class VerifyReceiptRunTests(OrgTestCase):
    def setUp(self) -> None:
        super().setUp()
        subprocess.run(["git", "init", "-q"], cwd=self.home, check=True, capture_output=True)
        path = self.home / "system" / "config" / "org.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "agents": {"main": {"role": "x"}},
                    "projects": {},
                    "schedules": [],
                    "policies": {"result_verify": {"mode": "enforce"}},
                }
            ),
            encoding="utf-8",
        )

    def _run(self, attempt: dict):
        message_id = self.enqueue()
        inbox.claim(self.conn, "main", 600)
        message = self.message_row(message_id)

        def fake_execute(**kwargs):
            kwargs["usage_path"].write_text("{}", encoding="utf-8")
            kwargs["transcript_path"].write_text("", encoding="utf-8")
            kwargs["log_path"].write_text("", encoding="utf-8")
            kwargs["result_path"].write_text(json.dumps(attempt), encoding="utf-8")
            return runner.ExecResult(
                exit_code=0, last_text="", usage={}, timed_out=False, error=None
            )

        with mock.patch.object(runner, "_execute_job", side_effect=fake_execute), mock.patch.object(
            runner, "_journal"
        ), mock.patch.object(runner, "_persist_memories"), mock.patch.object(
            runner, "_enqueue_actions"
        ), mock.patch.object(runner, "_queue_email"), mock.patch.object(
            runner, "preflight_cli_binary", return_value="/bin/true"
        ):
            outcome = runner.run_message(
                conn=self.conn,
                settings=self.settings,
                org=self.org,
                message=message,
                mailbox=self.mailbox,
            )
        return outcome, message_id

    def test_passing_verify_leaves_a_trace_receipt_for_show(self) -> None:
        outcome, _message = self._run(done_result(verify=PASS_COMMAND))
        self.assertEqual(outcome.status, "done")
        entries = trace.read_trace(self.settings.runtime_dir, outcome.run_id)
        receipts = [e for e in entries if e.get("step") == "verify.receipt"]
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0]["exit_code"], 0)
        self.assertEqual(receipts[0]["tool"], PASS_COMMAND)
        self.assertIsInstance(receipts[0]["duration_ms"], (int, float))

    def test_failing_verify_is_not_a_done_and_traces_the_failing_line(self) -> None:
        command = 'python3 -c "import sys; print(\'FAILED boom\'); sys.exit(2)"'
        outcome, _message = self._run(done_result(verify=command))
        self.assertEqual(outcome.status, "failed")
        entries = trace.read_trace(self.settings.runtime_dir, outcome.run_id)
        receipts = [e for e in entries if e.get("step") == "verify.receipt"]
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0]["status"], "failed")
        self.assertEqual(receipts[0]["exit_code"], 2)
        self.assertIn("FAILED boom", receipts[0]["first_failing_line"])

    def test_show_prints_the_receipt_and_says_none_without_a_verify(self) -> None:
        outcome, message_id = self._run(done_result(verify=PASS_COMMAND))
        code, output = self._show(message_id)
        self.assertEqual(code, 0)
        self.assertIn("verify:", output)
        self.assertIn("exit=0", output)
        self.assertIn("duration=", output)

        message_id = self.enqueue()
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, status, started_at)"
            " VALUES ('run_none', ?, 'main', 'completed', '2026-12-15T00:00:00Z')",
            (message_id,),
        )
        self.conn.commit()
        trace.RunTrace(self.settings.runtime_dir, "run_none", message_id).record_run(
            model="m", tier="default"
        )
        code, output = self._show(message_id)
        self.assertEqual(code, 0)
        self.assertIn("run run_none: none", output)

    def _show(self, message_id: str) -> tuple[int, str]:
        args = argparse.Namespace(
            home=str(self.home), id=message_id, json=False, trace=True
        )
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = cli.cmd_show(args)
        return code, buffer.getvalue()


if __name__ == "__main__":
    unittest.main()
