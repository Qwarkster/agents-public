"""Tests for SI-044: cap handoff payloads at the supervisor boundary.

Run with:  python3 -m unittest system.tests.test_handoff_caps -v
"""

from __future__ import annotations

import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agentsctl import handoff_caps, inbox, runner  # noqa: E402
from agentsctl.config import AgentConfig  # noqa: E402
from agentsctl.models import AgentResult, Envelope  # noqa: E402
from test_core import OrgTestCase  # noqa: E402

MARKER = re.compile(r"\[truncated: (\d+) chars; full text at (.+)\]$")


def action(body: str) -> dict:
    return {"to": "pm", "type": "task", "subject": "handoff", "body": body}


class CapResultTests(unittest.TestCase):
    def test_overlong_body_yields_one_artifact_and_one_marker(self) -> None:
        body = "x" * 9400
        questions = ["q" * 5000]
        result = AgentResult(
            summary="short summary", next_actions=[action(body)], questions=questions
        )
        with tempfile.TemporaryDirectory() as tmp:
            records = handoff_caps.cap_result(result, tmp)

            capped = result.next_actions[0]["body"]
            self.assertLessEqual(len(capped), handoff_caps.BODY_LIMIT)
            match = MARKER.search(capped)
            self.assertIsNotNone(match)
            self.assertEqual(match.group(1), "9400")
            self.assertEqual(len(result.artifacts), 1)
            artifact = Path(result.artifacts[0]["url"])
            self.assertEqual(artifact, Path(match.group(2)))
            self.assertEqual(artifact.read_text(encoding="utf-8"), body)
            # Questions are the decision channel and are never capped.
            self.assertEqual(result.questions, questions)
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]["original_chars"], 9400)

            # A second pass (mid-run handoff then final result) is a no-op.
            self.assertEqual(handoff_caps.cap_result(result, tmp), [])
            self.assertEqual(len(result.artifacts), 1)

    def test_overlong_summary_is_capped(self) -> None:
        summary = "s" * 1756
        result = AgentResult(summary=summary)
        with tempfile.TemporaryDirectory() as tmp:
            handoff_caps.cap_result(result, tmp)

            self.assertLessEqual(len(result.summary), handoff_caps.SUMMARY_LIMIT)
            match = MARKER.search(result.summary)
            self.assertIsNotNone(match)
            self.assertEqual(match.group(1), "1756")
            self.assertEqual(
                Path(match.group(2)).read_text(encoding="utf-8"), summary
            )
            self.assertEqual(len(result.artifacts), 1)

    def test_payload_within_limits_is_untouched(self) -> None:
        result = AgentResult(summary="ok", next_actions=[action("body")])
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(handoff_caps.cap_result(result, tmp), [])
        self.assertEqual(result.summary, "ok")
        self.assertEqual(result.next_actions[0]["body"], "body")
        self.assertEqual(result.artifacts, [])


class HandoffCapRunTests(OrgTestCase):
    """End to end: an overlong child result reaches the receiver capped."""

    def test_enqueued_body_and_stored_summary_are_capped(self) -> None:
        self.org.agents["pm"] = AgentConfig(name="pm", role="Program manager")
        message_id = inbox.enqueue(
            self.conn,
            Envelope.from_dict(
                {
                    "to": "main",
                    "from": "human",
                    "type": "task",
                    "subject": "do a thing",
                    "body": "details",
                }
            ),
            self.mailbox,
            ["main", "pm"],
        )
        inbox.claim(self.conn, "main", 600)
        message = self.message_row(message_id)

        body = "b" * 9400
        payload = {
            "status": "done",
            "summary": "s" * 1756,
            "artifacts": [],
            "questions": ["q" * 5000],
            "next_actions": [action(body)],
            "memories": [],
        }

        def fake_execute(**kwargs):
            kwargs["usage_path"].write_text("{}", encoding="utf-8")
            kwargs["transcript_path"].write_text("", encoding="utf-8")
            kwargs["log_path"].write_text("", encoding="utf-8")
            kwargs["result_path"].write_text(json.dumps(payload), encoding="utf-8")
            return runner.ExecResult(
                exit_code=0, last_text="", usage={}, timed_out=False, error=None
            )

        with mock.patch.object(runner, "_execute_job", side_effect=fake_execute), mock.patch.object(
            runner, "_journal"
        ), mock.patch.object(runner, "_persist_memories"), mock.patch.object(
            runner, "_queue_email"
        ):
            outcome = runner.run_message(
                conn=self.conn,
                settings=self.settings,
                org=self.org,
                message=message,
                mailbox=self.mailbox,
            )

        self.assertEqual(outcome.status, "done")
        self.assertLessEqual(len(outcome.result.summary), handoff_caps.SUMMARY_LIMIT)
        self.assertEqual(outcome.result.questions, ["q" * 5000])

        delivered = self.conn.execute(
            "SELECT body FROM messages WHERE recipient = 'pm'"
        ).fetchone()
        self.assertIsNotNone(delivered)
        self.assertLessEqual(len(delivered["body"]), handoff_caps.BODY_LIMIT)
        match = MARKER.search(delivered["body"])
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), "9400")
        self.assertEqual(Path(match.group(2)).read_text(encoding="utf-8"), body)

        stored = json.loads(
            (self.settings.out_dir / outcome.run_id / "result.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertLessEqual(len(stored["summary"]), handoff_caps.SUMMARY_LIMIT)
        self.assertLessEqual(
            len(stored["next_actions"][0]["body"]), handoff_caps.BODY_LIMIT
        )
        self.assertEqual(stored["questions"], ["q" * 5000])


if __name__ == "__main__":
    unittest.main()
