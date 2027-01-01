"""`agentsctl runs --failed` contract tests.

Run with:  python3 -m unittest discover -s system/tests -v
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Tests build throwaway homes. On a live host the ambient environment carries
# AGENTS_* overrides (AGENTS_ORG_CONFIG names the real registry, AGENTS_LOCATION
# the real site), and CLI entry points re-read them, so a fixture would write
# over the running org's config instead of its own. Drop them before any test
# runs; tests inject the overrides they need explicitly.
for _ambient in [key for key in os.environ if key.startswith("AGENTS_")]:
    del os.environ[_ambient]

from agentsctl import cli, db, metrics  # noqa: E402
from agentsctl.config import Settings  # noqa: E402


class RunsFailedTests(unittest.TestCase):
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

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def add_run(
        self,
        run_id: str,
        *,
        agent: str = "ops",
        status: str = "failed",
        exit_code: int | None = 1,
        error: str | None = None,
        log_path: str | None = None,
        started_at: str | None = None,
        loop_guard: dict | None = None,
    ) -> None:
        # Relative to now: snapshot(days=7) windows rows against the wall clock,
        # so a pinned literal silently ages out of the window on the seventh day.
        started_at = started_at or db.iso_shift(-86400)
        message_id = f"msg_{run_id}"
        now = db.iso_shift(-86460)
        self.conn.execute(
            "INSERT INTO messages(id, root_id, sender, recipient, type, subject, created_at, updated_at) "
            "VALUES (?, ?, 'test', ?, 'task', 'subject', ?, ?)",
            (message_id, message_id, agent, now, now),
        )
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, status, exit_code, error, log_path,"
            " started_at, ended_at, loop_guard_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                run_id,
                message_id,
                agent,
                status,
                exit_code,
                error,
                log_path,
                started_at,
                started_at,
                json.dumps(loop_guard) if loop_guard is not None else None,
            ),
        )

    def runs(self, **overrides) -> tuple[int, str]:
        args = argparse.Namespace(home=str(self.home), failed=True, agent=None, limit=20, json=False)
        for key, value in overrides.items():
            setattr(args, key, value)
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = cli.cmd_runs(args)
        return code, buffer.getvalue()

    def test_failed_run_shows_agent_exit_and_error(self) -> None:
        self.add_run("run_a", agent="implementer", exit_code=2, error="boom: provider timed out")
        code, output = self.runs()
        self.assertEqual(code, 0)
        self.assertIn("run_a", output)
        self.assertIn("implementer", output)
        self.assertIn("failed", output)
        self.assertIn("2", output)
        self.assertIn("boom: provider timed out", output)

    def test_missing_log_falls_back_to_error_column(self) -> None:
        missing = self.home / "logs" / "gone.log"
        self.add_run("run_gone", error="exit status 127", log_path=str(missing))
        code, output = self.runs()
        self.assertEqual(code, 0)
        self.assertIn("run_gone", output)
        self.assertIn("exit status 127", output)

    def test_log_file_supplies_last_error_line(self) -> None:
        log = self.settings.logs_dir / "run_log.log"
        log.write_text("starting\nlast words before dying\n\n", encoding="utf-8")
        self.add_run("run_log", error="ignored column", log_path=str(log))
        code, output = self.runs()
        self.assertEqual(code, 0)
        self.assertIn("last words before dying", output)
        self.assertNotIn("ignored column", output)

    def test_successful_runs_excluded(self) -> None:
        self.add_run("run_ok", status="completed", exit_code=0, error=None)
        self.add_run("run_bad", error="kaput")
        code, output = self.runs()
        self.assertEqual(code, 0)
        self.assertIn("run_bad", output)
        self.assertNotIn("run_ok", output)

    def test_restarted_runs_are_not_failures(self) -> None:
        self.add_run(
            "run_restart",
            status="restarted",
            exit_code=143,
            error="supervisor stopped run for restart: external_sigterm",
        )
        self.add_run("run_bad", error="kaput")
        code, output = self.runs()
        self.assertEqual(code, 0)
        self.assertIn("run_bad", output)
        self.assertNotIn("run_restart", output)
        code, output = self.runs(failed=False)
        self.assertEqual(code, 0)
        self.assertIn("run_restart", output)
        self.assertIn("restarted", output)

    def test_json_shape_and_newest_first(self) -> None:
        self.add_run("run_old", error="old failure", started_at="2026-11-18T10:00:00Z")
        self.add_run("run_new", error="new failure", started_at="2026-11-19T10:00:00Z")
        code, output = self.runs(json=True)
        self.assertEqual(code, 0)
        payload = json.loads(output)
        self.assertEqual([item["id"] for item in payload], ["run_new", "run_old"])
        self.assertEqual(
            set(payload[0]),
            {"id", "agent", "status", "exit_code", "stop_cause", "error", "loop_guard",
             "error_class", "tests", "last_green", "started_at"},
        )
        self.assertIsNone(payload[0]["loop_guard"])
        self.assertEqual(payload[0]["exit_code"], 1)
        self.assertEqual(payload[0]["error"], "new failure")
        self.assertEqual(payload[0]["error_class"], "unknown")
        self.assertEqual(payload[0]["tests"], [])
        self.assertIsNone(payload[0]["last_green"])

    def test_empty_result_is_clear_and_exits_zero(self) -> None:
        code, output = self.runs()
        self.assertEqual(code, 0)
        self.assertIn("no failed runs", output)

    def test_agent_filter(self) -> None:
        self.add_run("run_ops", agent="ops", error="ops failed")
        self.add_run("run_imp", agent="implementer", error="impl failed")
        code, output = self.runs(agent="ops")
        self.assertEqual(code, 0)
        self.assertIn("run_ops", output)
        self.assertNotIn("run_imp", output)

    def test_error_class_taxonomy_pins_known_strings(self) -> None:
        cases = {
            "repeated similar tool call loop: edit x6: runner.py": "loop_guard",
            "run stopped: budget exhausted (stop-loss at 500000 fresh input tokens)": "budget_exhausted",
            "copilot exited with code -15": "external_sigterm",
            "timed out after 1800s": "exit_timeout",
            "agent did not write result.json; recovered from final message": "result_missing",
            "stale: worker lost": "worker_lost",
            "copilot exited with code 1: Custom agent 'main' failed to load": "agent_load",
            "provider returned 429 rate limit": "provider",
            "something nobody has seen yet": "unknown",
            "": "unknown",
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(metrics.classify_error(text), expected)
                self.assertIn(expected, metrics.ERROR_CLASSES)

    def test_failed_rows_carry_error_class_in_json(self) -> None:
        self.add_run("run_signal", error="copilot exited with code -15")
        self.add_run("run_loop", error="repeated tool call loop: bash x3")
        code, output = self.runs(json=True)
        self.assertEqual(code, 0)
        payload = {item["id"]: item for item in json.loads(output)}
        self.assertEqual(payload["run_signal"]["error_class"], "external_sigterm")
        self.assertEqual(payload["run_loop"]["error_class"], "loop_guard")

    def test_thinking_400_session_error_is_named_beside_the_exit_code(self) -> None:
        transcript = self.settings.transcripts_dir / "run_think.jsonl"
        transcript.write_text(
            json.dumps(
                {
                    "type": "session.error",
                    "data": {
                        "message": "400 The `content[].thinking` in the thinking mode"
                        " must be passed back to the API.",
                        "statusCode": 400,
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )
        self.add_run("run_think", exit_code=1, error="copilot exited with code 1")
        self.conn.execute(
            "UPDATE runs SET transcript_path = ? WHERE id = ?", (str(transcript), "run_think")
        )
        self.conn.commit()
        code, output = self.runs(json=True)
        self.assertEqual(code, 0)
        item = json.loads(output)[0]
        self.assertEqual(item["exit_code"], 1)
        self.assertEqual(item["error_class"], "thinking_400")
        self.assertIn("session.error", item["error"])
        self.assertIn("must be passed back", item["error"])
        code, output = self.runs()
        self.assertEqual(code, 0)
        row = next(line for line in output.splitlines() if "run_think" in line)
        self.assertIn(" 1 ", row)
        self.assertIn("thinking_400", row)

    def test_loop_guard_no_progress_renders_distinct_calls(self) -> None:
        """120 distinct calls must not render as one signature repeated."""
        self.add_run(
            "run_np",
            error="loop guard handoff: tool call loop without progress: 120 tool calls",
            loop_guard={
                "action": "handoff",
                "kind": "no_progress",
                "tool": "bash",
                "signature": "",
                "repeat_count": 120,
                "distinct_calls": 119,
                "message": "loop guard handoff: tool call loop without progress",
            },
        )
        code, output = self.runs()
        self.assertEqual(code, 0)
        self.assertIn("[no_progress x120, 119 distinct calls]", output)
        self.assertNotIn("[signature", output)

    def test_loop_guard_repeat_renders_signature(self) -> None:
        self.add_run(
            "run_repeat",
            error="loop guard handoff: repeated tool call loop: bash x4",
            loop_guard={
                "action": "handoff",
                "kind": "repeat",
                "tool": "bash",
                "signature": "bash#sha256:abcd1234",
                "repeat_count": 4,
                "distinct_calls": 0,
                "message": "loop guard handoff: repeated tool call loop: bash x4",
            },
        )
        code, output = self.runs()
        self.assertEqual(code, 0)
        self.assertIn("[signature bash#sha256:abcd1234 x4]", output)
        self.assertNotIn("distinct calls", output)

    def test_loop_guard_payload_without_kind_keeps_signature_format(self) -> None:
        """Rows recorded before `kind` existed still render their signature."""
        self.add_run(
            "run_old",
            loop_guard={
                "action": "handoff",
                "tool": "bash",
                "signature": "bash#sha256:0123456789abcdef",
                "repeat_count": 6,
                "message": "loop guard handoff",
            },
        )
        code, output = self.runs()
        self.assertEqual(code, 0)
        self.assertIn("[signature bash#sha256:0123456789abcdef x6]", output)

    def test_metrics_by_class_sums_to_failed_total(self) -> None:
        self.add_run("run_signal", error="copilot exited with code -15")
        self.add_run("run_loop", error="repeated similar tool call loop: edit x6")
        self.add_run("run_timeout", error="timed out after 1200s")
        self.add_run("run_result", error="agent did not write result.json")
        self.add_run("run_lost", error="stale: worker lost")
        self.add_run("run_other", error="mystery")
        self.add_run("run_ok", status="completed", exit_code=0, error=None)
        snapshot = metrics.snapshot(self.conn)
        failed_total = snapshot["runs"]["by_status"]["failed"]
        failures = snapshot["failures"]
        self.assertEqual(failed_total, 6)
        self.assertEqual(failures["total"], failed_total)
        self.assertEqual(sum(failures["by_class"].values()), failed_total)
        self.assertEqual(set(failures["by_class"]), set(metrics.ERROR_CLASSES))
        self.assertEqual(failures["by_class"]["external_sigterm"], 1)
        self.assertEqual(failures["by_class"]["loop_guard"], 1)
        self.assertEqual(failures["by_class"]["exit_timeout"], 1)
        self.assertEqual(failures["by_class"]["result_missing"], 1)
        self.assertEqual(failures["by_class"]["worker_lost"], 1)
        self.assertEqual(failures["by_class"]["unknown"], 1)
        self.assertIn("failures:", metrics.render_table(snapshot))
        self.assertIn("loop_guard=1", metrics.render_table(snapshot))

    def test_snapshot_tolerates_missing_messages_table(self) -> None:
        """#366 follow-up: runs.message_id must not force a join to a missing table."""
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE runs(id TEXT PRIMARY KEY, message_id TEXT, agent TEXT,"
            " status TEXT, credits REAL, tokens_json TEXT, started_at TEXT)"
        )
        conn.execute("CREATE TABLE agents(name TEXT, role TEXT, state TEXT)")
        conn.execute("CREATE TABLE schedules(id TEXT)")
        conn.execute(
            "INSERT INTO runs VALUES ('run_orphan', 'msg_missing', 'ops', 'completed', 0, '{}', ?)",
            (db.iso_shift(-86400),),
        )
        try:
            data = metrics.snapshot(conn, days=7, schedules=True)
        finally:
            conn.close()
        self.assertEqual(data["messages"], {})
        self.assertEqual(data["queued"], 0)
        self.assertEqual(data["running"], 0)
        self.assertEqual(data["runs"]["total"], 1)
        self.assertEqual(data["cancellations"]["total"], 0)
        self.assertEqual(data["schedules"], [])
        ops = next(item for item in data["agents"] if item["name"] == "ops")
        self.assertEqual(ops["messages"], {})
        self.assertEqual(ops["runs"], 1)

    def test_failing_ci_log_tail_surfaces_test_ids_and_last_green(self) -> None:
        green = "a" * 40
        log = self.settings.logs_dir / "ci_red.log"
        log.write_text(
            "##[group]Environment\n"
            "GITHUB_REPOSITORY=Qwarkster/agents\n"
            "GITHUB_REF_NAME=agent/ops/fix\n"
            "##[endgroup]\n"
            "test_ok (test_core.CommandTests.test_ok) ... ok\n"
            "FAIL: test_paths (system.tests.test_core.CommandTests.test_paths)\n"
            "ERROR: test_web (system.tests.test_web.WebTests.test_web)\n"
            "FAILED system/tests/test_core.py::test_other - AssertionError\n"
            "FAIL: test_paths (system.tests.test_core.CommandTests.test_paths)\n",
            encoding="utf-8",
        )
        self.add_run("run_ci", error="exit status 1", log_path=str(log))
        gh_runs = [{"headSha": green, "status": "COMPLETED", "conclusion": "SUCCESS"}]
        with mock.patch.object(cli, "_gh_json_optional", return_value=gh_runs) as gh:
            code, output = self.runs(json=True)
        self.assertEqual(code, 0)
        payload = json.loads(output)[0]
        self.assertEqual(payload["tests"], ["test_paths", "test_web", "system/tests/test_core.py::test_other"])
        self.assertEqual(payload["last_green"], green)
        gh.assert_called_once_with(
            ["run", "list", "-R", "Qwarkster/agents", "--branch", "agent/ops/fix",
             "--limit", "50", "--json", "headSha,status,conclusion"]
        )

        with mock.patch.object(cli, "_gh_json_optional", return_value=gh_runs):
            code, output = self.runs()
        self.assertEqual(code, 0)
        self.assertIn("test=test_paths", output)
        self.assertIn(f"last_green={green}", output)

    def test_green_log_reports_nothing_extra(self) -> None:
        log = self.settings.logs_dir / "ci_green.log"
        log.write_text(
            "GITHUB_REPOSITORY=Qwarkster/agents\nGITHUB_REF_NAME=main\n"
            "test_ok (test_core.CommandTests.test_ok) ... ok\nRan 12 tests in 0.4s\nOK\n",
            encoding="utf-8",
        )
        self.add_run("run_green", status="completed", exit_code=0, log_path=str(log))
        with mock.patch.object(cli, "_gh_json_optional") as gh:
            code, output = self.runs(failed=False, json=True)
        self.assertEqual(code, 0)
        payload = json.loads(output)[0]
        self.assertEqual(payload["tests"], [])
        self.assertIsNone(payload["last_green"])
        gh.assert_not_called()

    def test_last_green_marker_in_log_wins_over_gh(self) -> None:
        log = self.settings.logs_dir / "ci_marker.log"
        log.write_text(
            "FAIL: test_a (mod.Class.test_a)\nlast_green=abcdef1234567890abcdef1234567890abcdef12\n",
            encoding="utf-8",
        )
        self.add_run("run_marker", log_path=str(log))
        with mock.patch.object(cli, "_gh_json_optional") as gh:
            code, output = self.runs(json=True)
        self.assertEqual(code, 0)
        payload = json.loads(output)[0]
        self.assertEqual(payload["tests"], ["test_a"])
        self.assertEqual(payload["last_green"], "abcdef1234567890abcdef1234567890abcdef12")
        gh.assert_not_called()

    def test_parse_ci_log_tail_ignores_testnames_in_pass_lines(self) -> None:
        info = cli.parse_ci_log_tail("test_ok (mod.Class.test_ok) ... ok\nOK\n")
        self.assertEqual(info["tests"], [])


        # Fixtures and pre-SI-026 DBs build runs without `error`; snapshot()
        # must still reconcile failures.total instead of raising OperationalError.
        self.conn.execute("DROP TABLE runs")
        self.conn.execute(
            "CREATE TABLE runs (id TEXT PRIMARY KEY, agent TEXT, status TEXT,"
            " started_at TEXT, tokens_json TEXT, credits REAL)"
        )
        now = db.iso(db.utcnow())
        self.conn.execute(
            "INSERT INTO runs (id, agent, status, started_at, tokens_json, credits)"
            " VALUES ('run_bad', 'ops', 'failed', ?, NULL, 0)",
            (now,),
        )
        self.conn.execute(
            "INSERT INTO runs (id, agent, status, started_at, tokens_json, credits)"
            " VALUES ('run_ok', 'ops', 'completed', ?, NULL, 0)",
            (now,),
        )
        data = metrics.snapshot(self.conn, days=7)
        failures = data["failures"]
        self.assertEqual(data["runs"]["by_status"]["failed"], 1)
        self.assertEqual(failures["total"], 1)
        self.assertEqual(set(failures["by_class"]), set(metrics.ERROR_CLASSES))
        self.assertEqual(sum(failures["by_class"].values()), failures["total"])
        self.assertEqual(failures["by_class"]["unknown"], 1)


if __name__ == "__main__":
    unittest.main()
