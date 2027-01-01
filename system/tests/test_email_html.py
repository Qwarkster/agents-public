"""Presentation tests for the notification email renderer.

The renderer is the styling boundary: it must escape untrusted agent output,
never emit external assets, stay within the 600px mobile column, and still
produce a readable plain-text part.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import email_html  # noqa: E402

BASE = {
    "agent": "ops",
    "status": "needs_input",
    "subject": "Queue visibility contract",
    "summary": "Need the JSON shape confirmed.",
    "questions": ["Which key carries the per-agent limit?"],
    "artifacts": [{"type": "pr", "url": "https://github.com/Qwarkster/agents/pull/61", "description": "scope split"}],
    "message_id": "msg_1",
    "project": "agents",
    "created_at": "2026-11-19T02:00:00Z",
}


class EmailHtmlTests(unittest.TestCase):
    def test_render_returns_text_and_html_parts(self) -> None:
        text, html = email_html.render(**BASE)
        self.assertIn("status: needs_input", text)
        self.assertIn("Which key carries the per-agent limit?", text)
        self.assertIn("https://github.com/Qwarkster/agents/pull/61", text)
        self.assertTrue(html.startswith("<!doctype html>"))
        self.assertIn("Needs input", html)
        self.assertIn("max-width:600px", html)

    def test_html_escapes_untrusted_output(self) -> None:
        _, html = email_html.render(
            **{**BASE, "summary": "<script>alert(1)</script>", "subject": "a & b <c>"}
        )
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;script&gt;", html)
        self.assertIn("a &amp; b &lt;c&gt;", html)

    def test_html_escapes_agent_name_and_subject_metacharacters(self) -> None:
        # Agent names and subjects arrive from untrusted mail/agentsctl data.
        agent = 'ops"<b>&co\'s'
        subject = '<img src=x onerror="alert(\'x\')"> & "quoted" & \'single\''
        text, html = email_html.render(**{**BASE, "agent": agent, "subject": subject})
        self.assertNotIn("<b>&co", html)
        self.assertNotIn("<img", html)
        self.assertNotIn("onerror=\"alert", html)
        self.assertIn("&lt;b&gt;&amp;co&#x27;s", html)
        self.assertIn("&quot;quoted&quot;", html)
        self.assertIn("&#x27;single&#x27;", html)
        # The text part stays readable and unescaped.
        self.assertIn(agent, text)
        self.assertIn("&", text)

    def test_html_has_no_external_assets_or_tracking(self) -> None:
        _, html = email_html.render(**BASE)
        lowered = html.lower()
        for forbidden in ("<link", "<img", "<script", "src=", "background-image",
                          "url(", "@import", "open.gif", "utm_"):
            self.assertNotIn(forbidden, lowered)
        self.assertEqual(lowered.count("<table"), 2)  # outer + single 600px column
        self.assertIn("max-width:600px", html)

    def test_unknown_status_falls_back_to_report(self) -> None:
        text, html = email_html.render(**{**BASE, "status": "teleported"})
        self.assertIn("status: report", text)
        self.assertIn("Report", html)

    def test_malformed_fields_do_not_raise(self) -> None:
        text, html = email_html.render(
            agent=None,
            status=None,
            subject=None,
            summary=None,
            questions="not-a-list",
            artifacts=[None, {"type": "note"}, "bare artifact"],
            message_id=None,
            action=None,
            project=None,
            created_at="not-a-date",
        )
        self.assertIn("unknown agent", text)
        self.assertIn("(no subject)", text)
        self.assertIn("bare artifact", text)
        self.assertIn("<!doctype html>", html)

    def test_unsafe_urls_are_not_linked(self) -> None:
        _, html = email_html.render(
            **{**BASE, "artifacts": [{"type": "url", "url": "javascript:alert(1)"}]}
        )
        self.assertNotIn('href="javascript:', html)
        self.assertIn("javascript:alert(1)", html)

    def test_html_preview_order_subject_before_sender(self) -> None:
        # Mobile clients clip the preview after the first lines: badge, then
        # subject, then meta, and "sent this" only after the timestamp.
        _, html = email_html.render(**BASE)
        body = html.index("<body")
        subject = html.index("Queue visibility contract", body)
        sender = html.index("sent this", body)
        ticket = html.index("msg_1", body)
        stamp = html.index("2026-11-18 21:00 MBT", body)
        self.assertLess(subject, sender)
        self.assertLess(ticket, sender)
        self.assertLess(stamp, sender)
        # Status badge still leads the card.
        self.assertLess(html.index("Needs input", body), subject)

    def test_text_preview_order_status_subject_meta_then_agent(self) -> None:
        text = email_html.render_text(**BASE)
        status = text.index("status: needs_input")
        subject = text.index("subject: Queue visibility contract")
        ticket = text.index("ticket: msg_1")
        when = text.index("when: ")
        agent = text.index("agent: ops")
        self.assertLess(status, subject)
        self.assertLess(subject, ticket)
        self.assertLess(subject, when)
        self.assertLess(ticket, agent)
        self.assertLess(when, agent)
        # Sender line trails the meta block, never precedes the subject.
        self.assertLess(agent, text.index("SUMMARY"))
        self.assertEqual(text.splitlines()[0], "status: needs_input")

    def test_payload_is_bounded(self) -> None:
        text, html = email_html.render(**{**BASE, "summary": "x" * 20000, "questions": [str(i) for i in range(50)]})
        self.assertLessEqual(len(text), email_html.MAX_TEXT_CHARS)
        self.assertLessEqual(html.count("<li"), email_html.MAX_QUESTIONS + 1)  # questions + artifact


    def test_recommendation_is_rendered_and_escaped(self):
        text, html = email_html.render(
            **{**BASE, "recommendation": "Approve <as proposed> & ship"}
        )
        self.assertIn("RECOMMENDATION", text)
        self.assertIn("Approve <as proposed> & ship", text)
        self.assertIn("Recommendation</div>", html)
        self.assertIn("Approve &lt;as proposed&gt; &amp; ship", html)
        self.assertNotIn("<as proposed>", html)

    def test_recommendation_only_gets_its_own_card(self):
        text, html = email_html.render(
            **{**BASE, "questions": [], "recommendation": "Approve as proposed."}
        )
        self.assertIn("Approve as proposed.", text)
        self.assertNotIn(">Needs your answer</div>", html)
        self.assertIn("Recommendation</div>", html)

    def test_recommendation_is_bounded(self):
        marker = "y" * 5000
        text, html = email_html.render(**{**BASE, "recommendation": marker})
        self.assertLessEqual(len(text), email_html.MAX_TEXT_CHARS)
        self.assertIn("y" * (email_html.MAX_RECOMMENDATION_CHARS - 1), html)
        self.assertNotIn("y" * email_html.MAX_RECOMMENDATION_CHARS, html)


    def test_user_review_badge_is_distinct_from_done(self):
        style = email_html.style_for("user_review")
        self.assertEqual(style["label"], "Review")
        self.assertNotEqual(style, email_html.style_for("done"))
        text, html = email_html.render(
            **{**BASE, "status": "user_review", "subject": "[REVIEW] msg_1 Needs a read"}
        )
        self.assertEqual(text.splitlines()[0], "status: user_review")
        self.assertIn("badge st-user_review", html)
        self.assertIn(">Review</span>", html)
        self.assertIn(".badge.st-user_review", html)
        self.assertIn("[REVIEW] msg_1 Needs a read", html)
        # The done styling must not leak into this status.
        self.assertNotIn(">Done</span>", html)


    def test_user_answer_badge_is_distinct_from_review_and_done(self):
        style = email_html.style_for("user_answer")
        self.assertEqual(style["label"], "Answer")
        self.assertNotEqual(style, email_html.style_for("user_review"))
        self.assertNotEqual(style, email_html.style_for("done"))
        text, html = email_html.render(
            **{**BASE, "status": "user_answer", "subject": "[ANSWER] msg_1 Needs a read"}
        )
        self.assertEqual(text.splitlines()[0], "status: user_answer")
        self.assertIn("badge st-user_answer", html)
        self.assertIn(">Answer</span>", html)
        self.assertIn(".badge.st-user_answer", html)

    def test_timestamp_renders_mbt_golden(self):
        # 16:13 UTC is 11:13 MBT for the same instant.
        stamp = email_html._timestamp("2026-11-26T16:13:00Z")
        self.assertEqual(stamp, "2026-11-26 11:13 MBT")
        text, html = email_html.render(**{**BASE, "created_at": "2026-11-26T16:13:00Z"})
        self.assertIn("2026-11-26 11:13 MBT", text)
        self.assertIn("2026-11-26 11:13 MBT", html)
        # No absolute instant may leak as UTC in either visible part.
        self.assertNotIn(" UTC", text)
        self.assertNotIn(" UTC", html)
        self.assertNotIn("T16:13:00Z", text)
        self.assertNotIn("T16:13:00Z", html)

    def test_late_evening_mbt_date_differs_from_utc(self):
        # 02:00 UTC on the 19th is 21:00 MBT on the 18th: the visible date shifts.
        text, html = email_html.render(**{**BASE, "created_at": "2026-11-19T02:00:00Z"})
        self.assertIn("2026-11-18 21:00 MBT", text)
        self.assertIn("2026-11-18 21:00 MBT", html)
        self.assertNotIn("2026-11-19 02:00 UTC", text)
        self.assertNotIn(" UTC", html)

    def test_relative_age_stays_zone_free(self):
        # '3m ago' is a duration, not an instant, so it never carries a zone.
        age = email_html.humanize_age("2026-11-26T16:13:00Z", now=email_html.datetime(2026, 11, 26, 16, 16, tzinfo=email_html.timezone.utc))
        self.assertEqual(age, "3m ago")

    def test_timestamp_falls_back_for_unparseable_input(self):
        self.assertEqual(email_html._timestamp(""), "")
        self.assertEqual(email_html._timestamp("not-a-date"), "not-a-date")


if __name__ == "__main__":
    unittest.main()
