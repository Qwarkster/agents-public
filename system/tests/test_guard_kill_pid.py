"""SI-112: a shell ``kill`` with a non-numeric PID is denied before it runs.

``kill $PID``, ``kill ${PID}``, command substitution and job specs all expand
after the guard sees the command text, so a preflight that accepts them can
signal the wrong process. A literal integer passes, with or without signal
flags, and every other command is untouched.

Run with:  python3 -m unittest system.tests.test_guard_kill_pid -v
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SYSTEM = Path(__file__).resolve().parents[1]
ROOT = SYSTEM.parent
GUARD = ROOT / "system" / "hooks" / "guard-tool.py"


class KillPreflightTests(unittest.TestCase):
    """End-to-end runs of the shipped guard against the shipped config."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.org_root = self.work / "org"
        self.org_root.mkdir()

    def _run(self, event: dict, config: str | None = None) -> dict | None:
        env = dict(os.environ, AGENTS_ORG_ROOT=str(self.org_root))
        if config is not None:
            env["AGENTS_ORG_CONFIG"] = config
        proc = subprocess.run(
            [sys.executable, str(GUARD)],
            input=json.dumps(event),
            text=True,
            capture_output=True,
            env=env,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")
        return json.loads(proc.stdout) if proc.stdout.strip() else None

    def _shell(self, command: str, tool: str = "shell") -> dict:
        return {
            "event": "tool.pre",
            "tool": tool,
            "agent": "ops",
            "arguments": {"command": command},
            "cwd": str(self.org_root),
        }

    def _write_config(self, guards: dict) -> str:
        path = self.work / "org.json"
        path.write_text(json.dumps({"tool_guards": guards}), encoding="utf-8")
        return str(path)

    def _assert_denied_naming_numeric_pid(self, command: str) -> None:
        denial = self._run(self._shell(command))
        self.assertIsNotNone(denial, command)
        assert denial is not None
        self.assertTrue(denial["deny"], command)
        self.assertEqual(denial["rule"], "deny_kill_non_numeric_pid", command)
        self.assertIn("numeric PID", denial["reason"], command)

    def test_variable_pid_is_denied(self) -> None:
        self._assert_denied_naming_numeric_pid("kill $PID")

    def test_braced_variable_is_denied(self) -> None:
        self._assert_denied_naming_numeric_pid("kill ${PID}")

    def test_command_substitution_is_denied(self) -> None:
        self._assert_denied_naming_numeric_pid("kill $(pgrep -f worker)")

    def test_backtick_substitution_is_denied(self) -> None:
        self._assert_denied_naming_numeric_pid("kill `pgrep -f worker`")

    def test_job_spec_is_denied(self) -> None:
        self._assert_denied_naming_numeric_pid("kill %1")

    def test_non_numeric_name_is_denied(self) -> None:
        self._assert_denied_naming_numeric_pid("kill worker")

    def test_variable_after_signal_flag_is_denied(self) -> None:
        self._assert_denied_naming_numeric_pid("kill -9 $PID")

    def test_kill_after_a_separator_is_denied(self) -> None:
        self._assert_denied_naming_numeric_pid("sleep 1 && kill $PID")

    def test_literal_pid_passes(self) -> None:
        self.assertIsNone(self._run(self._shell("kill 1234")))

    def test_signal_flags_with_a_literal_pid_pass(self) -> None:
        commands = (
            "kill -9 1234",
            "kill -TERM 1234",
            "kill -s TERM 1234",
            "kill --signal=KILL 1234",
        )
        for command in commands:
            with self.subTest(command=command):
                self.assertIsNone(self._run(self._shell(command)))

    def test_kill_list_passes(self) -> None:
        self.assertIsNone(self._run(self._shell("kill -l")))

    def test_other_commands_mentioning_kill_pass(self) -> None:
        self.assertIsNone(self._run(self._shell("echo kill $PID")))

    def test_non_shell_tool_is_untouched(self) -> None:
        self.assertIsNone(self._run(self._shell("kill $PID", tool="view")))

    def test_same_script_job_pid_variable_passes(self) -> None:
        self.assertIsNone(
            self._run(self._shell("server & pid=$!; curl -s localhost; kill $pid"))
        )
        self.assertIsNone(self._run(self._shell("SRV=$!; kill \"$SRV\"")))

    def test_pidfile_substitution_and_assignment_pass(self) -> None:
        self.assertIsNone(self._run(self._shell("kill $(cat /tmp/srv.pid)")))
        self.assertIsNone(
            self._run(self._shell("pid=$(cat /tmp/srv.pid); kill $pid"))
        )

    def test_unknown_variable_denial_has_improved_hint(self) -> None:
        denial = self._run(self._shell("kill $UNKNOWN_PID"))
        self.assertIsNotNone(denial)
        assert denial is not None
        self.assertEqual(denial["rule"], "deny_kill_non_numeric_pid")
        self.assertIn("numeric PID", denial["reason"])
        self.assertIn("separate call", denial["reason"])
        self.assertIn("pidfile", denial["reason"])

    def test_rule_can_be_disabled(self) -> None:
        config = self._write_config({"deny_kill_non_numeric_pid": False})
        self.assertIsNone(self._run(self._shell("kill $PID"), config=config))


if __name__ == "__main__":
    unittest.main()
