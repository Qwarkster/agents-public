"""SI-095: ``agentsctl runs explain <id>`` prints one ordered read-only timeline.

Run with:  python3 -m unittest system.tests.test_runs_explain -v
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
for _ambient in [key for key in os.environ if key.startswith("AGENTS_")]:
    del os.environ[_ambient]

from agentsctl import cli, db, inbox, trace  # noqa: E402
from agentsctl.config import Settings  # noqa: E402
from agentsctl.inbox import Mailbox  # noqa: E402
from agentsctl.models import Envelope  # noqa: E402

RUN_ID = "run_si095"
NOTRACE_ID = "run_notrace"
PAYLOAD_KEYS = {
    "id",
    "agent",
    "message_id",
    "started_at",
    "status",
    "exit_code",
    "stop_cause",
    "error",
    "timeline",
    "trace_present",
}
ENTRY_KEYS = {"ts", "seq", "step", "tool", "status", "duration_ms", "detail"}


class RunsExplainTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.message_id = inbox.enqueue(
            self.conn,
            Envelope(to="ops", sender="main", type="task", subject="SI-095 fixture", body="fixture run"),
            Mailbox(self.settings.mail_dir),
        )
        self.add_run(RUN_ID, "completed", 0, "completed", "")
        self.add_run(NOTRACE_ID, "failed", 1, "tool_error", "exit 1: edit failed")

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def add_run(self, run_id: str, status: str, exit_code: int, stop_cause: str, error: str) -> None:
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, status, exit_code, stop_cause, error,"
            " log_path, started_at, ended_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                run_id,
                self.message_id,
                "ops",
                status,
                exit_code,
                stop_cause,
                error,
                None,
                "2026-11-28T03:00:00.000Z",
                "2026-11-28T03:00:10.000Z",
            ),
        )
        self.conn.commit()

    def write_trace(self, run_id: str, lines) -> Path:
        path = trace.trace_path(self.settings.runtime_dir, run_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        body = "".join(
            line if isinstance(line, str) else json.dumps(line) + "\n" for line in lines
        )
        path.write_text(body, encoding="utf-8")
        return path

    def explain(self, run_id: str = RUN_ID, *extra: str):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--home", str(self.home), "runs", "explain", run_id, *extra])
        return code, out.getvalue(), err.getvalue()

    def fixture_events(self) -> list:
        return [
            {
                "ts": "2026-11-28T03:00:01.000Z",
                "seq": 5,
                "step": "tool.start",
                "tool": "bash",
                "call_id": "c1",
                "status": "started",
            },
            {
                "ts": "2026-11-28T03:00:02.500Z",
                "seq": 6,
                "step": "tool.complete",
                "tool": "bash",
                "call_id": "c1",
                "status": "ok",
                "duration_ms": 1500.0,
            },
            {
                "ts": "2026-11-28T03:00:04.000Z",
                "seq": 9,
                "step": "tool.start",
                "tool": "edit",
                "call_id": "c2",
                "status": "started",
            },
            {
                "ts": "2026-11-28T03:00:04.900Z",
                "seq": 10,
                "step": "tool.complete",
                "tool": "edit",
                "call_id": "c2",
                "status": "error",
            },
            {
                "ts": "2026-11-28T03:00:05.000Z",
                "seq": 11,
                "step": "compact.pre",
                "status": "ok",
                "turns": 12,
                "kept": 4,
            },
            {
                "ts": "2026-11-28T03:00:06.000Z",
                "seq": 12,
                "step": "tool.start",
                "tool": "bash",
                "call_id": "c3",
                "status": "started",
            },
        ]

    def test_ordered_timeline_pairs_tool_calls_and_compaction(self) -> None:
        self.write_trace(RUN_ID, self.fixture_events())
        code, out, err = self.explain(RUN_ID, "--json")
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(set(payload), PAYLOAD_KEYS)
        self.assertTrue(payload["trace_present"])
        self.assertEqual(payload["id"], RUN_ID)
        self.assertEqual(payload["agent"], "ops")
        self.assertEqual(payload["message_id"], self.message_id)
        self.assertEqual(payload["started_at"], "2026-11-28T03:00:00.000Z")
        steps = [item["step"] for item in payload["timeline"]]
        self.assertEqual(steps, ["run.start", "tool", "tool", "compact.pre", "tool", "run.stop"])
        for item in payload["timeline"]:
            self.assertEqual(set(item), ENTRY_KEYS)
        tools = [item for item in payload["timeline"] if item["step"] == "tool"]
        self.assertEqual(
            [(t["tool"], t["status"], t["duration_ms"]) for t in tools],
            [("bash", "ok", 1500.0), ("edit", "error", None), ("bash", "started", None)],
        )
        compact = payload["timeline"][3]
        self.assertIn("turns=12", compact["detail"])
        self.assertIn("kept=4", compact["detail"])
        stop = payload["timeline"][-1]
        self.assertIn("stop_cause=completed", stop["detail"])
        self.assertIn("exit=0", stop["detail"])

    def test_text_output_is_compact_and_ordered(self) -> None:
        self.write_trace(RUN_ID, self.fixture_events())
        code, out, err = self.explain(RUN_ID)
        self.assertEqual(code, 0, err)
        self.assertNotIn("no trace", out)
        marks = [
            "run.start" in out,
            "bash  ok  1500ms" in out,
            "edit  error  -" in out,
            "compact.pre" in out,
            "started" in out,
            "stop_cause=completed exit=0 status=completed" in out,
        ]
        self.assertTrue(all(marks), out)
        positions = [
            out.index("bash  ok  1500ms"),
            out.index("edit  error  -"),
            out.index("compact.pre"),
            out.index("stop_cause=completed"),
        ]
        self.assertEqual(positions, sorted(positions), out)
        self.assertNotIn("error  0ms", out)

    def test_json_keys_stable_without_trace_and_no_trace_marker(self) -> None:
        self.write_trace(RUN_ID, self.fixture_events())
        with_trace = json.loads(self.explain(RUN_ID, "--json")[1])
        code, out, err = self.explain(NOTRACE_ID, "--json")
        self.assertEqual(code, 0, err)
        without_trace = json.loads(out)
        self.assertEqual(set(without_trace), set(with_trace))
        self.assertFalse(without_trace["trace_present"])
        self.assertEqual(
            [item["step"] for item in without_trace["timeline"]], ["run.start", "run.stop", "run.error"]
        )
        for item in without_trace["timeline"]:
            self.assertEqual(set(item), ENTRY_KEYS)
        self.assertEqual(without_trace["exit_code"], 1)
        self.assertEqual(without_trace["stop_cause"], "tool_error")
        self.assertEqual(without_trace["error"], "exit 1: edit failed")
        code, out, _ = self.explain(NOTRACE_ID)
        self.assertEqual(code, 0)
        self.assertIn("run.start", out)
        self.assertIn("stop_cause=tool_error exit=1 status=failed", out)
        self.assertIn("no trace", out)

    def test_duration_is_never_guessed_as_zero(self) -> None:
        self.write_trace(
            RUN_ID,
            [
                {
                    "ts": "2026-11-28T03:00:01.000Z",
                    "seq": 1,
                    "step": "tool.start",
                    "tool": "bash",
                    "call_id": "c1",
                    "status": "started",
                },
                {
                    "ts": "2026-11-28T03:00:01.400Z",
                    "seq": 2,
                    "step": "tool.complete",
                    "tool": "bash",
                    "call_id": "c1",
                    "status": "ok",
                },
            ],
        )
        code, out, _ = self.explain(RUN_ID, "--json")
        self.assertEqual(code, 0)
        tool = [item for item in json.loads(out)["timeline"] if item["step"] == "tool"][0]
        self.assertIsNone(tool["duration_ms"])
        _, text, _ = self.explain(RUN_ID)
        self.assertIn("bash  ok  -", text)
        self.assertNotIn("0ms", text)

    def test_truncated_and_corrupt_lines_are_skipped(self) -> None:
        good = json.dumps(
            {
                "ts": "2026-11-28T03:00:01.000Z",
                "seq": 1,
                "step": "tool.start",
                "tool": "bash",
                "call_id": "c1",
                "status": "started",
            }
        )
        truncated = '{"ts": "2026-11-28T03:00:02.000Z", "step": "tool.compl'
        self.write_trace(RUN_ID, [good + "\n", "not json\n", truncated])
        code, out, err = self.explain(RUN_ID, "--json")
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertTrue(payload["trace_present"])
        tools = [item for item in payload["timeline"] if item["step"] == "tool"]
        self.assertEqual(len(tools), 1)
        self.assertEqual(tools[0]["status"], "started")

    def test_complete_without_start_still_renders(self) -> None:
        self.write_trace(
            RUN_ID,
            [
                {
                    "ts": "2026-11-28T03:00:02.000Z",
                    "seq": 3,
                    "step": "tool.complete",
                    "tool": "bash",
                    "call_id": "c9",
                    "status": "ok",
                    "duration_ms": 7.5,
                }
            ],
        )
        code, out, err = self.explain(RUN_ID, "--json")
        self.assertEqual(code, 0, err)
        tools = [item for item in json.loads(out)["timeline"] if item["step"] == "tool"]
        self.assertEqual(len(tools), 1)
        self.assertEqual((tools[0]["status"], tools[0]["duration_ms"]), ("ok", 7.5))
        self.assertIn("bash  ok  7.5ms  - -> 2026-11-28T03:00:02.000Z", self.explain(RUN_ID)[1])

    def test_unknown_run_id_exits_nonzero_with_one_line(self) -> None:
        code, out, err = self.explain("run_does_not_exist")
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertEqual(err.strip().splitlines(), ["no run found for run_does_not_exist"])
        self.assertNotIn("Traceback", err)

    def test_run_prefix_is_accepted(self) -> None:
        self.write_trace(RUN_ID, self.fixture_events())
        code, out, err = self.explain("run_si09", "--json")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["id"], RUN_ID)

    def test_log_tail_fallback_only_for_unfinished_or_failed_runs(self) -> None:
        failed_log = self.home / "failed.log"
        failed_log.write_text("boom: command failed\n")
        green_log = self.home / "green.log"
        green_log.write_text('{"type": "result", "exitCode": 0}\n')
        self.conn.execute(
            "UPDATE runs SET log_path = ?, error = '' WHERE id = ?", (str(failed_log), NOTRACE_ID)
        )
        self.conn.execute("UPDATE runs SET log_path = ? WHERE id = ?", (str(green_log), RUN_ID))
        self.conn.commit()
        _, failed_out, _ = self.explain(NOTRACE_ID)
        self.assertIn("run.error", failed_out)
        self.assertIn("boom: command failed", failed_out)
        _, green_out, _ = self.explain(RUN_ID)
        self.assertNotIn("run.error", green_out)
        self.assertNotIn('"exitCode": 0', green_out)

    def test_read_only_leaves_trace_and_run_row_unchanged(self) -> None:
        path = self.write_trace(RUN_ID, self.fixture_events())
        before = (path.read_bytes(), path.stat().st_mtime_ns)
        code, _, err = self.explain(RUN_ID)
        self.assertEqual(code, 0, err)
        self.assertEqual(path.read_bytes(), before[0])
        self.assertEqual(path.stat().st_mtime_ns, before[1])
        row = self.conn.execute(
            "SELECT status, exit_code, stop_cause, error FROM runs WHERE id = ?", (RUN_ID,)
        ).fetchone()
        self.assertEqual(
            (row["status"], row["exit_code"], row["stop_cause"], row["error"]),
            ("completed", 0, "completed", ""),
        )


if __name__ == "__main__":
    unittest.main()
