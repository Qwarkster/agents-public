"""SI-245: one-shot guard approval tokens (``agentsctl guard approve``).

Run with:  python3 -m unittest system.tests.test_guard_approval -v
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

SYSTEM = Path(__file__).resolve().parents[1]
ROOT = SYSTEM.parent
sys.path.insert(0, str(SYSTEM))

from agentsctl import cli, hooks, runner, trace  # noqa: E402

GUARD = ROOT / "system" / "hooks" / "guard-tool.py"
MESSAGE_ID = "msg_guard_approval_test"
RUN_ID = "run_guard_approval_test"
FORCE_PUSH = "git push --force origin main"


class GuardApprovalTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.config = self.home / "org-guards.json"
        self.config.write_text(
            json.dumps({"tool_guards": {"deny_guard_approve": True}}),
            encoding="utf-8",
        )

    # -- helpers ---------------------------------------------------------

    def _event(
        self,
        command: str = FORCE_PUSH,
        *,
        message_id: str = MESSAGE_ID,
        run_id: str = RUN_ID,
        tool: str = "shell",
        agent: str = "ops",
    ) -> dict:
        return {
            "event": "tool.pre",
            "tool": tool,
            "agent": agent,
            "arguments": {"command": command},
            "cwd": str(self.home),
            "message_id": message_id,
            "run_id": run_id,
        }

    def _guard(self, event: dict, config: str | None = None) -> dict | None:
        env = dict(
            os.environ,
            AGENTS_ORG_ROOT=str(self.home),
            AGENTS_ORG_CONFIG=str(config or self.config),
        )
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

    def _approve(
        self,
        *,
        message_id: str = MESSAGE_ID,
        rule: str = "deny_force_push",
        operator: bool = True,
        ttl_seconds: int = 600,
    ) -> tuple[int, str, str]:
        args = SimpleNamespace(
            message_id=message_id,
            rule=rule,
            operator=operator,
            ttl_seconds=ttl_seconds,
            json=True,
            home=str(self.home),
            full_output=False,
        )
        out = io.StringIO()
        err = io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            code = cli.cmd_guard_approve(args)
        return code, out.getvalue(), err.getvalue()

    def _pending(self, rule: str = "deny_force_push") -> Path:
        return (
            self.home
            / "runtime"
            / "approvals"
            / MESSAGE_ID
            / f"pending-{rule}.json"
        )

    def _token(self, rule: str = "deny_force_push") -> Path:
        return (
            self.home / "runtime" / "approvals" / MESSAGE_ID / f"token-{rule}.json"
        )

    # -- acceptance ------------------------------------------------------

    def test_denied_call_writes_pending_and_approval_allows_once(self) -> None:
        denied = self._guard(self._event())
        self.assertIsNotNone(denied)
        self.assertTrue(denied["deny"])
        self.assertEqual(denied["rule"], "deny_force_push")

        pending = self._pending()
        self.assertTrue(pending.is_file())
        record = json.loads(pending.read_text(encoding="utf-8"))
        self.assertEqual(record["rule"], "deny_force_push")
        self.assertEqual(record["tool"], "shell")
        self.assertEqual(record["message_id"], MESSAGE_ID)
        self.assertEqual(record["run_id"], RUN_ID)
        self.assertTrue(record["ts"])
        self.assertTrue(record["args_digest"].startswith("sha256:"))

        code, out, err = self._approve()
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertTrue(payload["approved"])
        self.assertEqual(payload["rule"], "deny_force_push")
        token = self._token()
        self.assertTrue(token.is_file())
        self.assertFalse(pending.exists(), "pending entry is consumed into the token")

        allowed = self._guard(self._event())
        self.assertIsNotNone(allowed)
        self.assertFalse(allowed["deny"])
        self.assertEqual(allowed["rule"], "guard_approved")
        self.assertTrue(allowed["guard_approved"])
        self.assertFalse(token.exists(), "the token is consumed by the allowed call")

        again = self._guard(self._event())
        self.assertTrue(again["deny"])
        self.assertEqual(again["rule"], "deny_force_push")

    def test_approve_requires_the_operator_marker(self) -> None:
        self._guard(self._event())
        code, _out, err = self._approve(operator=False)
        self.assertEqual(code, 2)
        self.assertIn("--operator", err)
        self.assertFalse(self._token().exists())
        # A caller without the marker still sees the ordinary denial.
        denied = self._guard(self._event())
        self.assertTrue(denied["deny"])
        self.assertEqual(denied["rule"], "deny_force_push")

    def test_approve_without_pending_record_refuses(self) -> None:
        code, _out, err = self._approve()
        self.assertEqual(code, 1)
        self.assertIn("no pending guard denial", err)
        self.assertFalse(self._token().exists())

    def test_token_for_another_rule_is_ignored(self) -> None:
        self._guard(self._event())
        self.assertEqual(self._approve()[0], 0)
        token = self._token()
        data = json.loads(token.read_text(encoding="utf-8"))
        data["rule"] = "deny_pr_merge_non_lead"
        token.write_text(json.dumps(data), encoding="utf-8")
        denied = self._guard(self._event())
        self.assertTrue(denied["deny"])
        self.assertEqual(denied["rule"], "deny_force_push")

    def test_token_for_another_args_digest_is_ignored(self) -> None:
        self._guard(self._event())
        self.assertEqual(self._approve()[0], 0)
        token = self._token()
        data = json.loads(token.read_text(encoding="utf-8"))
        data["args_digest"] = "sha256:" + "0" * 64
        data["digest"] = data["args_digest"]
        token.write_text(json.dumps(data), encoding="utf-8")
        denied = self._guard(self._event("git push --force origin other-branch"))
        self.assertTrue(denied["deny"])
        self.assertEqual(denied["rule"], "deny_force_push")

    def test_expired_token_is_ignored_and_cleaned(self) -> None:
        self._guard(self._event())
        self.assertEqual(self._approve(ttl_seconds=0)[0], 0)
        token = self._token()
        self.assertTrue(token.is_file())
        denied = self._guard(self._event())
        self.assertTrue(denied["deny"])
        self.assertEqual(denied["rule"], "deny_force_push")
        self.assertFalse(token.exists(), "an expired token is cleaned without allowing")

    def test_no_token_keeps_the_current_deny(self) -> None:
        denied = self._guard(self._event())
        self.assertTrue(denied["deny"])
        self.assertEqual(denied["rule"], "deny_force_push")
        again = self._guard(self._event())
        self.assertTrue(again["deny"])
        self.assertEqual(again["rule"], "deny_force_push")

    def test_agent_shell_cannot_run_guard_approve(self) -> None:
        for command in (
            f"./agentsctl guard approve {MESSAGE_ID} --rule deny_force_push --operator",
            f"/tmp/agentsctl guard approve {MESSAGE_ID} --rule deny_force_push --operator",
            f"./agentsctl --home /tmp guard approve {MESSAGE_ID} --rule deny_force_push --operator",
            f"echo ready && ./agentsctl guard approve {MESSAGE_ID} --rule deny_force_push --operator",
            f"./agentsctl guard approve {MESSAGE_ID} --rule deny_force_push",
        ):
            with self.subTest(command=command):
                denial = self._guard(self._event(command))
                self.assertIsNotNone(denial)
                self.assertTrue(denial["deny"])
                self.assertEqual(denial["rule"], "deny_guard_approve")
                self.assertIn("human-only", denial["reason"])

    def test_shipped_config_enables_guard_approve_rule(self) -> None:
        config = json.loads(
            (ROOT / "system" / "config" / "org.json").read_text(encoding="utf-8")
        )
        self.assertIs(config["tool_guards"]["deny_guard_approve"], True)

    # -- trace / parser --------------------------------------------------

    def test_approved_decision_is_parsed_and_traced(self) -> None:
        self._guard(self._event())
        self.assertEqual(self._approve()[0], 0)
        allowed = self._guard(self._event())
        result = {
            "status": "ok",
            "command": "python3 system/hooks/guard-tool.py",
            "stdout": json.dumps(allowed),
        }
        approved = hooks.parse_approved(result)
        self.assertIsNotNone(approved)
        self.assertEqual(approved["rule"], "guard_approved")
        self.assertEqual(approved["approval_rule"], "deny_force_push")
        self.assertEqual(hooks.first_approved([result])["rule"], "guard_approved")
        event = runner._guard_approved_event(
            {**approved, "tool": "shell", "call_id": "call_1"}
        )
        run = trace.RunTrace(self.home / "runtime", RUN_ID, MESSAGE_ID)
        run.record(event)
        entries = trace.read_trace(self.home / "runtime", RUN_ID)
        lines = [entry for entry in entries if entry.get("step") == "guard.approved"]
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["status"], "approved")
        self.assertEqual(lines[0]["rule"], "guard_approved")
        self.assertEqual(lines[0]["tool"], "shell")

    def test_parser_wires_guard_approve(self) -> None:
        args = cli.build_parser().parse_args(
            ["guard", "approve", MESSAGE_ID, "--rule", "deny_force_push", "--operator"]
        )
        self.assertIs(args.func, cli.cmd_guard_approve)
        self.assertEqual(args.message_id, MESSAGE_ID)
        self.assertEqual(args.rule, "deny_force_push")
        self.assertTrue(args.operator)
        self.assertEqual(args.ttl_seconds, 600)
        self.assertFalse(args.json)
        with mock.patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
            cli.build_parser().parse_args(["guard", "approve", MESSAGE_ID])


if __name__ == "__main__":
    unittest.main()
