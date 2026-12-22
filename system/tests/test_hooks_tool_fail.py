"""``tool.fail`` lifecycle hook (SI-094).

A failed tool call is its own event: it fires once per failure, never on
success, carries only a digest of the error message, and indexes re-attempts of
the same tool. An unconfigured hook leaves no trace or audit rows.

Run with:  python3 -m unittest system.tests.test_hooks_tool_fail -v
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import db, hooks, inbox, runner, trace  # noqa: E402
from agentsctl.config import AgentConfig, Org, Settings  # noqa: E402


def _write_script(root: Path, name: str, body: str) -> Path:
    path = root / name
    path.write_text(body, encoding="utf-8")
    return path


def _hook_command(root: Path, out: Path, exit_code: int = 0) -> str:
    """Hook command that appends its stdin payload to ``out``."""
    script = _write_script(
        root,
        f"fail_hook_{abs(hash((str(out), exit_code)))}.py",
        "import sys\n"
        "data = sys.stdin.read()\n"
        "open(sys.argv[1], 'a', encoding='utf-8').write(data + '\\n')\n"
        "print('hook.stdout')\n"
        f"sys.exit({exit_code})\n",
    )
    return f"{sys.executable} {script} {out}"


def _failed_event(call_id: str, message: str, *, code: str = "failure", **extra) -> dict:
    data = {"toolCallId": call_id, "success": False, "error": {"code": code, "message": message}}
    data.update(extra)
    return {"type": "tool.execution_complete", "data": data}


class ToolFailConfigTests(unittest.TestCase):
    def test_org_json_accepts_the_tool_fail_event(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "org.json"
        path.write_text(
            json.dumps(
                {
                    "agents": {"main": {"role": "Chief of Staff"}},
                    "projects": {},
                    "schedules": [],
                    "hooks": {"tool.fail": "audit-tool-failure"},
                }
            ),
            encoding="utf-8",
        )
        org = Org.load(path)
        self.assertEqual(org.hooks["tool.fail"], ["audit-tool-failure"])
        self.assertIn("tool.fail", hooks.HOOK_EVENTS)


class ToolFailPayloadTests(unittest.TestCase):
    def test_non_completion_event_has_no_payload(self) -> None:
        self.assertIsNone(
            hooks.tool_fail_payload({"type": "tool.execution_start", "data": {}}, {})
        )

    def test_success_has_no_payload(self) -> None:
        event = {"type": "tool.execution_complete", "data": {"toolCallId": "c1", "success": True}}
        self.assertIsNone(hooks.tool_fail_payload(event, {"c1": "bash"}))

    def test_payload_keys_and_digest_never_carry_the_message(self) -> None:
        message = "Command not executed. The 'pkill' command is not allowed."
        payload = hooks.tool_fail_payload(
            _failed_event("c1", message),
            {"c1": "bash"},
            AgentConfig(name="ops", role="Organisation infrastructure engineer"),
        )
        self.assertEqual(
            set(payload),
            {
                "agent", "tool", "call_id", "phase", "status", "error_class",
                "attempt", "error_digest", "error_bytes",
            },
        )
        self.assertEqual(payload["agent"], "ops")
        self.assertEqual(payload["tool"], "bash")
        self.assertEqual(payload["call_id"], "c1")
        self.assertEqual(payload["phase"], "fail")
        self.assertEqual(payload["status"], "error")
        self.assertEqual(payload["error_class"], "denied")
        self.assertEqual(payload["attempt"], 1)
        self.assertRegex(payload["error_digest"], r"^[0-9a-f]{12}$")
        self.assertEqual(payload["error_bytes"], len(message.encode("utf-8")))
        rendered = json.dumps(payload)
        self.assertNotIn("pkill", rendered)
        self.assertNotIn(message, rendered)

    def test_digest_is_stable_and_message_specific(self) -> None:
        first = hooks.tool_fail_payload(_failed_event("c1", "boom"), {"c1": "bash"})
        second = hooks.tool_fail_payload(_failed_event("c2", "boom"), {"c2": "bash"})
        other = hooks.tool_fail_payload(_failed_event("c3", "different"), {"c3": "bash"})
        self.assertEqual(first["error_digest"], second["error_digest"])
        self.assertNotEqual(first["error_digest"], other["error_digest"])

    def test_error_classes_use_the_tool_taxonomy(self) -> None:
        cases = [
            ({"code": "denied", "message": "Permission denied by policy"}, "denied"),
            ({"code": "failure", "message": "command timed out after 120s"}, "timeout"),
            ({"code": "failure", "message": "rate limit reached"}, "network"),
            ({"code": "failure", "message": "no match found"}, "invalid_args"),
            ({"code": "failure", "message": "Path already exists"}, "already_exists"),
            (
                {"code": "failure", "message": "No such file or directory: /tmp/x"},
                "missing_path",
            ),
            ({"code": "failure", "message": "something nobody has seen"}, "unknown"),
        ]
        for error, expected in cases:
            event = {
                "type": "tool.execution_complete",
                "data": {"toolCallId": "c1", "success": False, "error": error},
            }
            payload = hooks.tool_fail_payload(event, {"c1": "bash"})
            self.assertEqual(payload["error_class"], expected, error)

    def test_non_zero_shell_exit_is_exit_code(self) -> None:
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

    def test_result_content_is_the_message_fallback(self) -> None:
        event = {
            "type": "tool.execution_complete",
            "data": {"toolCallId": "c1", "success": False, "result": {"content": "boom"}},
        }
        payload = hooks.tool_fail_payload(event, {"c1": "bash"})
        self.assertEqual(payload["error_bytes"], 4)
        self.assertEqual(payload["error_digest"], hooks.error_digest("boom"))

    def test_attempt_indexes_each_tool_separately(self) -> None:
        attempts: dict[str, int] = {}
        first = hooks.tool_fail_payload(_failed_event("c1", "one"), {"c1": "bash"}, None, attempts)
        second = hooks.tool_fail_payload(_failed_event("c2", "two"), {"c2": "bash"}, None, attempts)
        other = hooks.tool_fail_payload(_failed_event("c3", "three"), {"c3": "edit"}, None, attempts)
        third = hooks.tool_fail_payload(_failed_event("c4", "four"), {"c4": "bash"}, None, attempts)
        self.assertEqual(
            [first["attempt"], second["attempt"], other["attempt"], third["attempt"]],
            [1, 2, 1, 3],
        )


class ToolFailRunWiringTests(unittest.TestCase):
    """``tool.fail`` fires from the real job path, once per failed call."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.mailbox = inbox.Mailbox(self.settings.mail_dir)
        self.agent = AgentConfig(name="main", role="Chief of Staff")
        self.out = self.home / "hook-events.jsonl"

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def _run_job(self, hook_runner) -> None:
        script = _write_script(
            self.home,
            "fake_copilot.py",
            "import json, sys\n"
            "events = [\n"
            "  {'type': 'tool.execution_start', 'data': {'toolName': 'bash', 'toolCallId': 'c1'}},\n"
            "  {'type': 'tool.execution_complete', 'data': {'toolCallId': 'c1', 'success': True}},\n"
            "  {'type': 'tool.execution_start', 'data': {'toolName': 'edit', 'toolCallId': 'c2'}},\n"
            "  {'type': 'tool.execution_complete', 'data': {'toolCallId': 'c2', 'success': False,"
            " 'error': {'code': 'failure', 'message': 'No match found'}}},\n"
            "  {'type': 'tool.execution_start', 'data': {'toolName': 'bash', 'toolCallId': 'c3'}},\n"
            "  {'type': 'tool.execution_complete', 'data': {'toolCallId': 'c3', 'success': False,"
            " 'error': {'code': 'failure', 'message': 'exit status 1'}}},\n"
            "  {'type': 'tool.execution_start', 'data': {'toolName': 'bash', 'toolCallId': 'c4'}},\n"
            "  {'type': 'tool.execution_complete', 'data': {'toolCallId': 'c4', 'success': False,"
            " 'error': {'code': 'failure', 'message': 'exit status 1'}}},\n"
            "]\n"
            "for event in events:\n"
            "    print(json.dumps(event), flush=True)\n",
        )
        self.conn.execute("PRAGMA foreign_keys = OFF")
        log_path = self.home / "job.log"
        log_path.write_text("", encoding="utf-8")
        runner._execute_job(
            conn=self.conn,
            settings=self.settings,
            argv=[sys.executable, str(script)],
            prompt="hi",
            cwd=self.home,
            env={},
            log_path=log_path,
            transcript_path=self.home / "job.jsonl",
            usage_path=self.home / "job-usage.json",
            run_id="run_job",
            message={"id": "msg_job"},
            timeout=30,
            on_start=None,
            result_path=self.home / "job-result.json",
            agent=self.agent,
            hook_runner=hook_runner,
        )

    def _recorded(self) -> list[dict]:
        if not self.out.exists():
            return []
        return [json.loads(line) for line in self.out.read_text(encoding="utf-8").splitlines()]

    def test_fires_once_per_failed_call_with_attempts(self) -> None:
        command = _hook_command(self.home, self.out)
        run_trace = trace.RunTrace(self.settings.runtime_dir, "run_job", "msg_job")
        hook_runner = hooks.HookRunner(
            {"tool.post": [command], "tool.fail": [command]}, run_trace
        )
        self._run_job(hook_runner)

        events = self._recorded()
        self.assertEqual(
            [e["event"] for e in events],
            ["tool.post", "tool.post", "tool.fail", "tool.post", "tool.fail",
             "tool.post", "tool.fail"],
        )
        failures = [e for e in events if e["event"] == "tool.fail"]
        self.assertEqual([e["tool"] for e in failures], ["edit", "bash", "bash"])
        self.assertEqual([e["attempt"] for e in failures], [1, 1, 2])
        self.assertEqual([e["call_id"] for e in failures], ["c2", "c3", "c4"])
        self.assertEqual({e["error_class"] for e in failures}, {"invalid_args", "exit_code"})
        for failure in failures:
            self.assertEqual(failure["phase"], "fail")
            self.assertEqual(failure["status"], "error")
            self.assertRegex(failure["error_digest"], r"^[0-9a-f]{12}$")
            self.assertNotIn("No match found", json.dumps(failure))
            self.assertNotIn("exit status 1", json.dumps(failure))
        steps = [
            entry["step"]
            for entry in trace.read_trace(self.settings.runtime_dir, "run_job")
            if str(entry.get("step") or "").startswith("hook.")
        ]
        self.assertEqual(steps.count("hook.tool.fail"), 3)

    def test_unconfigured_hook_writes_no_trace_or_audit_rows(self) -> None:
        run_trace = trace.RunTrace(self.settings.runtime_dir, "run_job", "msg_job")
        hook_runner = runner._hook_runner(
            {},
            settings=self.settings,
            run_id="run_job",
            message={"id": "msg_job"},
            agent=self.agent,
            conn=self.conn,
            run_trace=run_trace,
        )
        self._run_job(hook_runner)

        self.assertEqual(self._recorded(), [])
        steps = [
            entry["step"]
            for entry in trace.read_trace(self.settings.runtime_dir, "run_job")
            if str(entry.get("step") or "").startswith("hook.")
        ]
        self.assertEqual(steps, [])
        audited = self.conn.execute(
            "SELECT COUNT(*) FROM audit WHERE action LIKE 'hook.%'"
        ).fetchone()[0]
        self.assertEqual(audited, 0)

    def test_audit_row_carries_the_pairing_key(self) -> None:
        run_trace = trace.RunTrace(self.settings.runtime_dir, "run_job", "msg_job")
        hook_runner = runner._hook_runner(
            {"tool.fail": [_hook_command(self.home, self.out)]},
            settings=self.settings,
            run_id="run_job",
            message={"id": "msg_job"},
            agent=self.agent,
            conn=self.conn,
            run_trace=run_trace,
        )
        payload = hooks.tool_fail_payload(
            _failed_event("c7", "boom"), {"c7": "bash"}, self.agent
        )
        hook_runner.fire(
            "tool.fail", {**payload, "run_id": "run_job", "message_id": "msg_job"}
        )
        row = self.conn.execute(
            "SELECT detail_json FROM audit WHERE action = 'hook.tool.fail'"
        ).fetchone()
        detail = json.loads(row[0])
        self.assertEqual(detail["tool"], "bash")
        self.assertEqual(detail["call_id"], "c7")
        self.assertEqual(detail["error_class"], "unknown")

    def test_a_failing_tool_fail_hook_does_not_abort_the_run(self) -> None:
        command = _hook_command(self.home, self.out, exit_code=3)
        run_trace = trace.RunTrace(self.settings.runtime_dir, "run_job", "msg_job")
        hook_runner = hooks.HookRunner({"tool.fail": [command]}, run_trace)
        self._run_job(hook_runner)

        events = self._recorded()
        self.assertEqual(len(events), 3)
        self.assertEqual({e["event"] for e in events}, {"tool.fail"})
        statuses = [
            entry["status"]
            for entry in trace.read_trace(self.settings.runtime_dir, "run_job")
            if entry.get("step") == "hook.tool.fail"
        ]
        self.assertEqual(statuses, ["error", "error", "error"])


if __name__ == "__main__":
    unittest.main()
