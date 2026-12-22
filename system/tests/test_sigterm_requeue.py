"""SI-116: an external SIGTERM requeues with the session instead of dying.

The operator can opt out (``AGENTS_SIGTERM_RESUME=off``), and the ordinary
attempt bound still dead-letters, so a host that keeps sending SIGTERM cannot
requeue forever.

Run with:  python3 -m unittest system.tests.test_sigterm_requeue -v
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

for _ambient in [key for key in os.environ if key.startswith("AGENTS_")]:
    del os.environ[_ambient]

from agentsctl import db, inbox, runner  # noqa: E402
from agentsctl.config import AgentConfig, Org, Settings  # noqa: E402
from agentsctl.models import Envelope  # noqa: E402

SESSION = "sess_continue_after_sigterm"
SIGTERM_TEXT = "copilot exited with code -15"


class SigtermRequeueTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.launcher = self.home / "bin" / "copilot"
        self.launcher.parent.mkdir(parents=True)
        self.launcher.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.launcher.chmod(0o755)
        self.settings = Settings(
            home=self.home, file_env={}, env={"AGENTS_COPILOT_BIN": str(self.launcher)}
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
        self.message_id = inbox.enqueue(
            self.conn,
            Envelope.from_dict(
                {"to": "main", "from": "human", "type": "task", "subject": "do", "body": "it"}
            ),
            self.mailbox,
            ["main"],
        )
        self.conn.execute(
            "UPDATE messages SET session_id = ? WHERE id = ?", (SESSION, self.message_id)
        )

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def _run(self):
        # A previous failure may still be in its backoff window.
        self.conn.execute(
            "UPDATE messages SET not_before = NULL WHERE id = ?", (self.message_id,)
        )
        inbox.claim(self.conn, "main", self.settings.lease_seconds)
        message = self.conn.execute(
            "SELECT * FROM messages WHERE id = ?", (self.message_id,)
        ).fetchone()

        def fake_execute(**kwargs):
            kwargs["usage_path"].write_text("{}", encoding="utf-8")
            kwargs["transcript_path"].write_text("", encoding="utf-8")
            kwargs["log_path"].write_text(SIGTERM_TEXT + "\n", encoding="utf-8")
            return runner.ExecResult(
                exit_code=-15,
                last_text="",
                usage={},
                timed_out=False,
                error=SIGTERM_TEXT,
                stderr_tail="",
            )

        with mock.patch.object(runner, "_execute_job", side_effect=fake_execute), mock.patch.object(
            runner, "_journal"
        ), mock.patch.object(runner, "_persist_memories"), mock.patch.object(
            runner, "_enqueue_actions"
        ):
            outcome = runner.run_message(
                conn=self.conn,
                settings=self.settings,
                org=self.org,
                message=message,
                mailbox=self.mailbox,
            )
        row = self.conn.execute(
            "SELECT * FROM messages WHERE id = ?", (self.message_id,)
        ).fetchone()
        return outcome, row

    def _resume_audit(self):
        return self.conn.execute(
            "SELECT detail_json FROM audit WHERE action = 'run.retry_resume'"
            " AND json_extract(detail_json, '$.reason') = 'external_sigterm'"
            " ORDER BY id DESC LIMIT 1"
        ).fetchone()

    def test_sigterm_requeues_with_resume(self) -> None:
        outcome, row = self._run()
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(outcome.message_state, "queued")
        self.assertEqual(row["state"], "queued")
        self.assertEqual(row["session_id"], SESSION)
        audit = self._resume_audit()
        self.assertIsNotNone(audit, "run.retry_resume=resume was not recorded")
        self.assertEqual(json.loads(audit["detail_json"])["action"], "resume")
        self.assertEqual(self.conn.execute(
            "SELECT stop_cause FROM runs WHERE id = ?", (outcome.run_id,)
        ).fetchone()["stop_cause"], "external_sigterm")

    def test_operator_opt_out_starts_fresh(self) -> None:
        self.settings.env["AGENTS_SIGTERM_RESUME"] = "off"
        outcome, row = self._run()
        self.assertEqual(outcome.message_state, "queued")
        self.assertIsNone(row["session_id"])
        self.assertIsNone(self._resume_audit())

    def test_repeated_sigterm_dead_letters(self) -> None:
        first, row = self._run()
        self.assertEqual(row["state"], "queued")
        second, row = self._run()
        self.assertEqual(first.message_state, "queued")
        self.assertEqual(second.message_state, "dead")
        self.assertEqual(row["state"], "dead")
        # The attempt count advanced and was not reset by the resume path.
        self.assertEqual(row["attempts"], 2)
        audit = self._resume_audit()
        self.assertEqual(json.loads(audit["detail_json"])["action"], "dead")


if __name__ == "__main__":
    unittest.main()
