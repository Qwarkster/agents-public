"""A reply must not hand another agent's live session to a new run.

``send --reply-to`` used to copy the parent message's ``session_id`` onto the
envelope for any recipient. A session id belongs to the run that owned the
parent message, so a cross-agent reply made the child run resume a session that
was live elsewhere and die with SessionInUseError.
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

from agentsctl import cli, db, inbox  # noqa: E402
from agentsctl.config import Settings  # noqa: E402
from agentsctl.models import Envelope  # noqa: E402

AGENTS = ["main", "pm", "reviewer"]


class SendReplySessionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        config = self.settings.org_config_path
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(
            json.dumps(
                {
                    "agents": {
                        "main": {"role": "Chief"},
                        "pm": {"role": "Lead"},
                        "reviewer": {"role": "Reviewer"},
                    }
                }
            ),
            encoding="utf-8",
        )
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.mailbox = inbox.Mailbox(self.settings.mail_dir)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def _parent(self, *, sender: str, recipient: str, session_id: str) -> str:
        message_id = inbox.enqueue(
            self.conn,
            Envelope.from_dict(
                {
                    "to": recipient,
                    "from": sender,
                    "type": "task",
                    "subject": "ask about the build",
                    "body": "which lane?",
                }
            ),
            self.mailbox,
            AGENTS,
        )
        self.conn.execute(
            "UPDATE messages SET session_id = ? WHERE id = ?", (session_id, message_id)
        )
        return message_id

    def _send(self, *, to: str, reply_to: str) -> str:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(
                [
                    "--home", str(self.home), "send",
                    "--to", to,
                    "--from", "pm",
                    "--reply-to", reply_to,
                    "--subject", "re: ask about the build",
                    "--body", "use the test lane",
                    "--json",
                ]
            )
        self.assertEqual(code, 0, out.getvalue())
        return json.loads(out.getvalue())["id"]

    def test_cross_agent_reply_drops_the_parent_session_but_keeps_the_thread(self) -> None:
        parent = self._parent(sender="pm", recipient="pm", session_id="pm-live-session")
        root_id = self.conn.execute(
            "SELECT root_id FROM messages WHERE id = ?", (parent,)
        ).fetchone()["root_id"]

        reply_id = self._send(to="reviewer", reply_to=parent)

        row = self.conn.execute("SELECT * FROM messages WHERE id = ?", (reply_id,)).fetchone()
        self.assertIsNone(row["session_id"])
        self.assertEqual(row["recipient"], "reviewer")
        self.assertEqual(row["root_id"], root_id)
        self.assertEqual(row["reply_to"], parent)

    def test_same_agent_reply_keeps_the_session_for_continuity(self) -> None:
        parent = self._parent(sender="main", recipient="reviewer", session_id="reviewer-session")

        reply_id = self._send(to="reviewer", reply_to=parent)

        row = self.conn.execute("SELECT * FROM messages WHERE id = ?", (reply_id,)).fetchone()
        self.assertEqual(row["session_id"], "reviewer-session")
        self.assertEqual(row["reply_to"], parent)


if __name__ == "__main__":
    unittest.main()
