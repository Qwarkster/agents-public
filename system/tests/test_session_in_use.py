"""SI-115: a live session is replaced by a fresh one, never a hard crash.

The second attempt records ``run.session_in_use``, clears the stored session and
requeues; the retry therefore plans a fresh conversation.

Run with:  python3 -m unittest system.tests.test_session_in_use -v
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

LIVE_SESSION = "sess_live_owned_by_another_process"
USED_TEXT = (
    "copilot exited with code 1: SessionInUseError: "
    f"session {LIVE_SESSION} is already in use"
)


class SessionInUseRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        # A healthy launcher so SI-114's preflight does not mask this path.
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
            "UPDATE messages SET session_id = ? WHERE id = ?",
            (LIVE_SESSION, self.message_id),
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
            kwargs["log_path"].write_text(USED_TEXT + "\n", encoding="utf-8")
            return runner.ExecResult(
                exit_code=1,
                last_text="",
                usage={},
                timed_out=False,
                error=USED_TEXT,
                stderr_tail=USED_TEXT,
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

    def test_live_session_records_recovery_and_requeues_fresh(self) -> None:
        outcome, row = self._run()

        # No hard crash: the run finishes as a failed attempt and is queued.
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(outcome.message_state, "queued")
        self.assertEqual(row["state"], "queued")
        self.assertIsNone(row["session_id"])

        audit = self.conn.execute(
            "SELECT detail_json FROM audit WHERE action = ?",
            (runner.SESSION_IN_USE_ACTION,),
        ).fetchone()
        self.assertIsNotNone(audit, "run.session_in_use was not recorded")
        detail = json.loads(audit["detail_json"])
        self.assertEqual(detail["action"], "fresh")
        self.assertEqual(detail["session"], LIVE_SESSION)
        self.assertEqual(detail["message_id"], self.message_id)

        # The retry plans a fresh conversation, not the live one.
        session_id, resume, _ = runner.plan_session(row, self.settings)
        self.assertFalse(resume)
        self.assertNotEqual(session_id, LIVE_SESSION)

    def test_recovery_requeues_at_max_attempts(self) -> None:
        # Incident shape: the crash requeue already consumed the attempt budget
        # (attempts=2, max_attempts=2). The fresh-session recovery is still
        # granted once and must not dead-letter the message.
        self.conn.execute(
            "UPDATE messages SET attempts = 1, max_attempts = 2 WHERE id = ?",
            (self.message_id,),
        )
        outcome, row = self._run()
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(outcome.message_state, "queued")
        self.assertEqual(row["state"], "queued")
        self.assertIsNone(row["session_id"])
        count = self.conn.execute(
            "SELECT COUNT(*) FROM audit WHERE action = ?",
            (runner.SESSION_IN_USE_ACTION,),
        ).fetchone()[0]
        self.assertEqual(count, 1)

    def test_recovery_is_bounded_to_one_per_message(self) -> None:
        self._run()
        # Pretend a second live session somehow arrives: the one-shot guard must
        # not clear and requeue again forever.
        self.conn.execute(
            "UPDATE messages SET session_id = ? WHERE id = ?",
            (LIVE_SESSION, self.message_id),
        )
        outcome, row = self._run()
        self.assertEqual(outcome.message_state, "dead")
        self.assertEqual(row["state"], "dead")
        count = self.conn.execute(
            "SELECT COUNT(*) FROM audit WHERE action = ?",
            (runner.SESSION_IN_USE_ACTION,),
        ).fetchone()[0]
        self.assertEqual(count, 1)


if __name__ == "__main__":
    unittest.main()
