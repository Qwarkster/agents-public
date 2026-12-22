"""SI-080 outbox subject lint: advisory at send time.

A subject missing a bracketed prefix (``[SELF-IMPROVE]``, ``[PROJECT]``, ...) or
longer than 78 chars is still sent; the send result just carries the reason.

Run with:  python3 -m unittest system.tests.test_outbox_subject_lint -v
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import cli, db, outbox  # noqa: E402
from agentsctl.config import Settings  # noqa: E402

MAX = outbox.SUBJECT_MAX_CHARS


class OutboxSubjectLintTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        (self.home / "copilot.env").write_text(
            "AGENTS_SMTP_HOST=smtp.example.test\n"
            "AGENTS_EMAIL_TO=agents@example.test\n"
            "AGENTS_EMAIL_FROM=home@example.test\n",
            encoding="utf-8",
        )
        config = self.home / "system" / "config" / "org.json"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(
            json.dumps({"agents": {"main": {"role": "Chief of Staff"}}, "projects": {}, "schedules": []}),
            encoding="utf-8",
        )
        self.settings = Settings.load(self.home, env={})
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def send(self, subject: str):
        return outbox.enqueue(
            self.conn,
            self.settings,
            kind="reply",
            agent="main",
            subject=subject,
            body="body",
        )

    def test_long_subject_sends_and_carries_length_reason(self) -> None:
        subject = "[PROJECT] " + "x" * (MAX + 5)
        item = self.send(subject)

        self.assertIsNotNone(item)
        self.assertEqual(len(subject), MAX + 15)
        row = self.conn.execute("SELECT status FROM outbox WHERE id = ?", (item.id,)).fetchone()
        self.assertEqual(row["status"], "queued")

        lint = outbox.lint_subject(item.subject)
        self.assertFalse(lint["ok"])
        self.assertTrue(any("chars" in reason for reason in lint["reasons"]))
        audit = self.conn.execute(
            "SELECT detail_json FROM audit WHERE action = 'outbox.queued'"
        ).fetchone()
        self.assertEqual(json.loads(audit["detail_json"])["subject_lint"], lint)

    def test_unprefixed_subject_sends_and_carries_prefix_reason(self) -> None:
        item = self.send("standup notes")

        self.assertIsNotNone(item)
        row = self.conn.execute("SELECT status FROM outbox WHERE id = ?", (item.id,)).fetchone()
        self.assertEqual(row["status"], "queued")

        lint = outbox.lint_subject(item.subject)
        self.assertFalse(lint["ok"])
        self.assertTrue(any("prefix" in reason for reason in lint["reasons"]))
        self.assertFalse(any("chars" in reason for reason in lint["reasons"]))

    def test_good_subject_has_no_lint_reasons(self) -> None:
        lint = outbox.lint_subject("[SELF-IMPROVE] SI-080 outbox subject lint")
        self.assertEqual(lint, {"ok": True, "reasons": []})
        # Exactly at the limit is fine; one char over is not.
        at_limit = "[PROJECT] " + "y" * (MAX - len("[PROJECT] "))
        self.assertEqual(len(at_limit), MAX)
        self.assertTrue(outbox.lint_subject(at_limit)["ok"])
        self.assertFalse(outbox.lint_subject(at_limit + "z")["ok"])

    def test_cli_send_json_exposes_lint(self) -> None:
        args = argparse.Namespace(
            home=str(self.home),
            outbox_command="send",
            agent="main",
            to=None,
            subject="unprefixed subject",
            body="body",
            body_file=None,
            reply_to=None,
            in_reply_to=None,
            json=True,
        )
        buffer = io.StringIO()
        with mock.patch.dict(os.environ, {"AGENTS_HOME": str(self.home)}, clear=True), \
                contextlib.redirect_stdout(buffer):
            self.assertEqual(cli.cmd_outbox(args), 0)

        payload = json.loads(buffer.getvalue())
        self.assertEqual(payload["subject"], "unprefixed subject")
        lint = payload["subject_lint"]
        self.assertFalse(lint["ok"])
        self.assertTrue(any("prefix" in reason for reason in lint["reasons"]))


if __name__ == "__main__":
    unittest.main()
