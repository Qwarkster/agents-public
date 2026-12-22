"""SI-114: resolve the CLI launcher before a run spends tokens.

A host whose PATH has no ``copilot`` must fail with the typed ``binary_missing``
class naming the requested path; a healthy executable passes. The runner test
also proves the failure is recorded on the run row before a worktree or prompt.

Run with:  python3 -m unittest system.tests.test_runner_binary_preflight -v
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Throwaway homes: never inherit the live org's AGENTS_* overrides.
for _ambient in [key for key in os.environ if key.startswith("AGENTS_")]:
    del os.environ[_ambient]

from agentsctl import db, inbox, runner  # noqa: E402
from agentsctl.config import AgentConfig, Org, Settings  # noqa: E402
from agentsctl.models import AgentResult, Envelope  # noqa: E402


class BinaryResolutionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.agent = AgentConfig(name="main", role="Chief of Staff")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _settings(self, **env) -> Settings:
        settings = Settings(home=self.home, file_env={}, env=env)
        settings.ensure_dirs()
        return settings

    def test_missing_bare_name_is_typed_and_names_launcher(self) -> None:
        settings = self._settings()
        with mock.patch.object(runner.shutil, "which", return_value=None):
            with self.assertRaises(runner.BinaryPreflightError) as caught:
                runner.preflight_cli_binary(settings, self.agent)
        self.assertEqual(caught.exception.code, "binary_missing")
        message = str(caught.exception)
        self.assertIn("copilot binary not found on PATH: copilot", message)

    def test_missing_absolute_path_names_that_path(self) -> None:
        missing = self.home / "runtime" / "cli" / "1.0.120" / "copilot"
        settings = self._settings(AGENTS_COPILOT_BIN=str(missing))
        with self.assertRaises(runner.BinaryPreflightError) as caught:
            runner.preflight_cli_binary(settings, self.agent)
        self.assertEqual(caught.exception.code, "binary_missing")
        self.assertIn(str(missing), str(caught.exception))

    def test_healthy_host_passes(self) -> None:
        executable = self.home / "bin" / "copilot"
        executable.parent.mkdir(parents=True)
        executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        executable.chmod(0o755)
        settings = self._settings(AGENTS_COPILOT_BIN=str(executable))
        self.assertEqual(runner.preflight_cli_binary(settings, self.agent), str(executable))

    def test_bare_name_resolves_through_supplied_path(self) -> None:
        executable = self.home / "bin" / "copilot"
        executable.parent.mkdir(parents=True)
        executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        executable.chmod(0o755)
        self.assertEqual(
            runner.resolve_cli_binary("copilot", path_env=str(executable.parent)),
            str(executable),
        )


class PreflightBeforeSpawnTests(unittest.TestCase):
    """The typed failure lands on the run row without building a worktree."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.missing = self.home / "runtime" / "cli" / "copilot"
        self.settings = Settings(
            home=self.home,
            file_env={},
            env={"AGENTS_COPILOT_BIN": str(self.missing)},
        )
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.mailbox = inbox.Mailbox(self.settings.mail_dir)
        self.agent = AgentConfig(name="main", role="Chief of Staff")
        self.org = Org(
            agents={"main": self.agent},
            projects={},
            schedules=[],
            defaults={},
            source=self.home / "system" / "config" / "org.json",
        )
        message_id = inbox.enqueue(
            self.conn,
            Envelope.from_dict(
                {"to": "main", "from": "human", "type": "task", "subject": "do", "body": "it"}
            ),
            self.mailbox,
            ["main"],
        )
        inbox.claim(self.conn, "main", self.settings.lease_seconds)
        self.message = self.conn.execute(
            "SELECT * FROM messages WHERE id = ?", (message_id,)
        ).fetchone()

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def test_fail_fast_records_typed_error_before_spawn(self) -> None:
        with mock.patch.object(runner, "_execute_job") as execute:
            outcome = runner.run_message(
                conn=self.conn,
                settings=self.settings,
                org=self.org,
                message=self.message,
                mailbox=self.mailbox,
            )
        execute.assert_not_called()
        self.assertEqual(outcome.status, "failed")
        self.assertIsNotNone(outcome.error)
        self.assertTrue(outcome.error.startswith("binary_missing:"), outcome.error)
        self.assertIn(str(self.missing), outcome.error)
        run = self.conn.execute(
            "SELECT status, error FROM runs WHERE id = ?", (outcome.run_id,)
        ).fetchone()
        self.assertEqual(run["status"], "failed")
        row = self.conn.execute(
            "SELECT state FROM messages WHERE id = ?", (self.message["id"],)
        ).fetchone()
        self.assertEqual(row["state"], "queued")
        audit = self.conn.execute(
            "SELECT COUNT(*) FROM audit WHERE action = 'run.rejected'"
        ).fetchone()[0]
        self.assertEqual(audit, 1)


if __name__ == "__main__":
    unittest.main()
