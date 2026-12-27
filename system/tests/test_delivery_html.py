"""Delivery wiring: notification and outbox mail carry a styled HTML part.

The renderer in ``email_html`` is only useful if both SMTP paths actually attach
its multipart/alternative output, so these tests build the real messages and
assert the MIME structure rather than only importing the renderer.
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import db, notifier, outbox  # noqa: E402
from agentsctl.config import Settings  # noqa: E402


class FakeSMTP:
    def __init__(self, *args, **kwargs) -> None:
        self.sent: list = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self):
        pass

    def login(self, user, password):
        pass

    def send_message(self, message):
        self.sent.append(message)


class DeliveryHtmlTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.email_settings = Settings(
            home=self.home,
            file_env={
                "AGENTS_SMTP_HOST": "smtp.example.com",
                "AGENTS_SMTP_USER": "agents@example.com",
                "AGENTS_SMTP_PASSWORD": "app-password",
                "AGENTS_EMAIL_FROM": "agents@example.com",
                "AGENTS_EMAIL_TO": "human@example.com",
            },
            env={},
        )

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def assert_styled_alternative(self, message) -> None:
        self.assertEqual(message.get_content_type(), "multipart/alternative")
        parts = message.get_payload()
        self.assertEqual(len(parts), 2)
        self.assertEqual(parts[0].get_content_type(), "text/plain")
        self.assertEqual(parts[1].get_content_type(), "text/html")
        html = parts[1].get_content()
        self.assertTrue(html.startswith("<!doctype html>"))
        self.assertIn("max-width:600px", html)
        self.assertNotIn("<img", html)
        self.assertNotIn("http://", html.split("<body", 1)[0])

    def test_notify_sends_text_and_html(self) -> None:
        fake = FakeSMTP()
        with mock.patch.object(notifier.smtplib, "SMTP", return_value=fake):
            sent = notifier.notify(
                self.email_settings,
                "needs_input",
                "a question",
                "please answer",
                agent="ops",
                force=True,
            )

        self.assertTrue(sent)
        self.assertEqual(len(fake.sent), 1)
        message = fake.sent[0]
        self.assert_styled_alternative(message)
        text = message.get_payload()[0].get_content()
        self.assertIn("please answer", text)
        self.assertIn("Needs input", message.get_payload()[1].get_content())
        self.assertEqual(message["Message-ID"][:1], "<")

    def test_outbox_notification_sends_text_and_html(self) -> None:
        body = notifier.run_report(
            agent="ops",
            status="needs_input",
            subject="queue contract",
            summary="Need the JSON shape confirmed.",
            questions=["Which key carries the per-agent limit?"],
            message_id="msg_abc",
        )
        item = outbox.enqueue(
            self.conn,
            self.email_settings,
            kind="notification",
            agent="ops",
            subject="ops: needs_input — queue contract",
            body=body,
            agent_message_id="msg_abc",
        )

        fake = FakeSMTP()
        with mock.patch.object(outbox.smtplib, "SMTP", return_value=fake):
            result = outbox.drain(self.conn, self.email_settings)

        self.assertEqual(result["sent"], 1)
        message = fake.sent[0]
        self.assert_styled_alternative(message)
        text = message.get_payload()[0].get_content()
        self.assertIn("Which key carries the per-agent limit?", text)
        html = message.get_payload()[1].get_content()
        self.assertIn("Needs input", html)
        self.assertIn("Which key carries the per-agent limit?", html)
        # The run_report header is not repeated inside the HTML summary block.
        self.assertNotIn("agent: ops", html)
        self.assertEqual(message["Message-ID"], item.message_id)
        self.assertEqual(message["X-Agents-Agent"], "ops")

    def test_outbox_notification_renders_structured_question_and_recommendation(self) -> None:
        body = notifier.run_report(
            agent="ops",
            status="needs_input",
            subject="queue contract",
            summary="Need the JSON shape confirmed.",
            questions=["Which key carries the per-agent limit?"],
            recommendation="Use the per-agent limit key.",
            artifacts=[
                {
                    "type": "pr",
                    "url": "https://github.com/Qwarkster/agents/pull/61",
                    "description": "queue contract PR",
                }
            ],
            message_id="msg_abc",
            action="Reply to this email with the decision; it is routed back to the agent.",
        )
        parsed = notifier.parse_report(body)
        self.assertEqual(parsed["summary"], "Need the JSON shape confirmed.")
        self.assertEqual(parsed["questions"], ["Which key carries the per-agent limit?"])
        self.assertEqual(parsed["recommendation"], "Use the per-agent limit key.")
        self.assertEqual(
            parsed["artifacts"],
            [
                {
                    "type": "pr",
                    "url": "https://github.com/Qwarkster/agents/pull/61",
                    "description": "queue contract PR",
                }
            ],
        )
        self.assertEqual(
            parsed["action"],
            "Reply to this email with the decision; it is routed back to the agent.",
        )
        item = outbox.enqueue(
            self.conn,
            self.email_settings,
            kind="notification",
            agent="ops",
            subject="ops: needs_input — queue contract",
            body=body,
            agent_message_id="msg_abc",
        )
        fake = FakeSMTP()
        with mock.patch.object(outbox.smtplib, "SMTP", return_value=fake):
            result = outbox.drain(self.conn, self.email_settings)

        self.assertEqual(result["sent"], 1)
        message = fake.sent[0]
        text = message.get_payload()[0].get_content()
        html = message.get_payload()[1].get_content()
        self.assertIn("Which key carries the per-agent limit?", text)
        self.assertIn("Use the per-agent limit key.", text)
        self.assertIn("Needs your answer", html)
        self.assertIn("Recommendation</div>", html)
        self.assertIn("Which key carries the per-agent limit?", html)
        self.assertIn("Use the per-agent limit key.", html)
        self.assertIn("https://github.com/Qwarkster/agents/pull/61", html)
        # Structured cards replace the raw run_report section headers in HTML.
        self.assertNotIn("Questions:", html)
        self.assertNotIn("Artifacts:", html)
        self.assertEqual(message["Message-ID"], item.message_id)

    def test_parse_report_keeps_plain_body_as_summary(self) -> None:
        parsed = notifier.parse_report("just a plain reply\n\nsecond paragraph")
        self.assertEqual(parsed["summary"], "just a plain reply\n\nsecond paragraph")
        self.assertEqual(parsed["questions"], [])
        self.assertEqual(parsed["recommendation"], "")
        self.assertEqual(parsed["artifacts"], [])
        self.assertEqual(parsed["action"], "")

    def test_outbox_attachment_keeps_html_alternative(self) -> None:
        source = self.home / "artwork.png"
        source.write_bytes(b"\x89PNG\r\n\x1a\n fake image")
        outbox.enqueue(
            self.conn,
            self.email_settings,
            kind="reply",
            agent="ops",
            subject="artwork",
            body="see attached",
            attachments=[str(source)],
        )

        fake = FakeSMTP()
        with mock.patch.object(outbox.smtplib, "SMTP", return_value=fake):
            result = outbox.drain(self.conn, self.email_settings)

        self.assertEqual(result["sent"], 1)
        message = fake.sent[0]
        self.assertEqual(message.get_content_type(), "multipart/mixed")
        content, attachment = message.get_payload()
        self.assertEqual(content.get_content_type(), "multipart/alternative")
        self.assertEqual(
            [part.get_content_type() for part in content.get_payload()],
            ["text/plain", "text/html"],
        )
        self.assertEqual(attachment.get_content_type(), "image/png")
        self.assertEqual(attachment.get_filename(), "artwork.png")


if __name__ == "__main__":
    unittest.main()
