"""A human email reply must not hand a worker's live session to the lead.

``email_intake.ingest`` used to copy the prior agent message's ``session_id``
onto the enqueued reply unconditionally, then route human replies to the lead.
That handed the lead a session owned by a different agent's live run, which
fails with SessionInUseError (the same class PR #1013 fixed for ``send``).
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

for _ambient in [key for key in os.environ if key.startswith("AGENTS_")]:
    del os.environ[_ambient]

from agentsctl import db, email_intake, inbox, outbox  # noqa: E402
from agentsctl.config import AgentConfig, Org, Settings  # noqa: E402
from agentsctl.models import Envelope  # noqa: E402

AGENTS = ["main", "implementer"]


class HumanEmailReplySessionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(
            home=self.home,
            file_env={
                "AGENTS_SMTP_HOST": "smtp.gmail.com",
                "AGENTS_SMTP_USER": "agents@example.com",
                "AGENTS_SMTP_PASSWORD": "app-password",
                "AGENTS_EMAIL_FROM": "agents@example.com",
                "AGENTS_EMAIL_TO": "human@example.com",
            },
            env={},
        )
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.mailbox = inbox.Mailbox(self.settings.mail_dir)
        self.org = Org(
            agents={
                "main": AgentConfig(name="main", role="Chief of Staff"),
                "implementer": AgentConfig(name="implementer"),
            },
            projects={},
            schedules=[],
            defaults={},
            source=self.home / "system" / "config" / "org.json",
        )
        self.counter = 0

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def _worker_message(self, *, to: str, session_id: str) -> str:
        message_id = inbox.enqueue(
            self.conn,
            Envelope.from_dict(
                {
                    "to": to,
                    "from": "main",
                    "type": "task",
                    "subject": "investigate the build",
                    "body": "which lane should we use?",
                }
            ),
            self.mailbox,
            AGENTS,
        )
        self.conn.execute(
            "UPDATE messages SET session_id = ? WHERE id = ?", (session_id, message_id)
        )
        return message_id

    def _notification(self, worker_message: str, agent: str):
        item = outbox.enqueue(
            self.conn,
            self.settings,
            kind="notification",
            agent=agent,
            subject=f"{agent}: needs_input — which lane?",
            body="which lane?",
            agent_message_id=worker_message,
            root_id=worker_message,
        )
        self.assertIsNotNone(item)
        return item

    def _human_reply(self, outbox_message_id: str) -> dict:
        self.counter += 1
        reply = EmailMessage()
        reply["From"] = "human@example.com"
        reply["To"] = "agents@example.com"
        reply["Subject"] = "Re: [agents] which lane?"
        reply["Message-ID"] = f"<reply{self.counter}@example.test>"
        reply["Date"] = "Mon, 16 Nov 2026 03:00:00 +0000"
        reply["In-Reply-To"] = outbox_message_id
        reply["Authentication-Results"] = "mx.example.test; dkim=pass spf=pass dmarc=pass"
        reply.set_content("use the test lane")
        return email_intake.parse_message(reply.as_bytes(), settings=self.settings, org=self.org)

    def test_lead_override_drops_a_session_owned_by_another_agent(self) -> None:
        worker = self._worker_message(to="implementer", session_id="sess_implementer_live")
        item = self._notification(worker, "implementer")

        result = email_intake.ingest(
            self.conn, self.settings, self.org, self._human_reply(item.message_id)
        )

        self.assertEqual(result["status"], "accepted")
        self.assertEqual(result["target"], "main")
        row = self.conn.execute(
            "SELECT recipient, session_id, reply_to, root_id FROM messages WHERE id = ?",
            (result["agent_message_id"],),
        ).fetchone()
        self.assertEqual(row["recipient"], "main")
        self.assertIsNone(row["session_id"])
        self.assertEqual(row["reply_to"], worker)
        self.assertEqual(row["root_id"], worker)

    def test_lead_keeps_the_session_when_it_owns_the_prior_message(self) -> None:
        worker = self._worker_message(to="main", session_id="sess_main_live")
        item = self._notification(worker, "main")

        result = email_intake.ingest(
            self.conn, self.settings, self.org, self._human_reply(item.message_id)
        )

        self.assertEqual(result["status"], "accepted")
        self.assertEqual(result["target"], "main")
        row = self.conn.execute(
            "SELECT recipient, session_id FROM messages WHERE id = ?",
            (result["agent_message_id"],),
        ).fetchone()
        self.assertEqual(row["recipient"], "main")
        self.assertEqual(row["session_id"], "sess_main_live")


if __name__ == "__main__":
    unittest.main()
