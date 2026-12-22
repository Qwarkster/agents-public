"""Final-message recovery contract tests.

A run killed before writing ``result.json`` is recovered from its transcript.
The recovery must carry the run's real text, and must never report ``done``
with an empty summary (pm run_1795666368506ccd5fe regressed here).

Run with:  python3 -m unittest system.tests.test_result_recovery -v
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import runner


class DeltaTailTests(unittest.TestCase):
    def test_deltas_reconstruct_a_message_with_empty_content(self) -> None:
        tail = runner._DeltaTail()
        tail.delta("Delivered: ")
        tail.delta("Qwarkster/agents#682")
        self.assertEqual(tail.commit(""), "Delivered: Qwarkster/agents#682")

    def test_tool_call_ends_the_streamed_message(self) -> None:
        tail = runner._DeltaTail()
        tail.delta("let me check")
        tail.reset()
        tail.delta("final answer")
        self.assertEqual(tail.commit(""), "final answer")

    def test_pending_deltas_survive_a_mid_message_kill(self) -> None:
        tail = runner._DeltaTail()
        tail.delta("merged at ")
        tail.delta("04:15Z")
        self.assertEqual(tail.pending(), "merged at 04:15Z")
        self.assertEqual(tail.commit(), "merged at 04:15Z")

    def test_commit_keeps_the_previous_message_when_nothing_is_pending(self) -> None:
        tail = runner._DeltaTail()
        tail.delta("first message")
        tail.commit("")
        tail.commit("")
        self.assertEqual(tail.committed, "first message")


class TranscriptTruncationTests(unittest.TestCase):
    """A transcript that stops mid-turn cannot yield a done result."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "run.jsonl"

    def _write(self, events) -> None:
        self.path.write_text(
            "".join(json.dumps(event) + "\n" for event in events), encoding="utf-8"
        )

    def test_unterminated_turn_and_in_flight_tool_are_named(self) -> None:
        self._write([
            {"type": "assistant.turn_start", "data": {"turnId": "1"}},
            {"type": "tool.execution_start", "data": {"toolCallId": "c1", "toolName": "bash"}},
        ])
        reason = runner.transcript_truncation(self.path)
        self.assertIsNotNone(reason)
        self.assertIn("assistant.turn_start with no assistant.turn_end", reason)
        self.assertIn("tool.execution_start with no tool.execution_complete", reason)
        self.assertIn("bash", reason)

    def test_finished_turn_and_completed_tool_are_clean(self) -> None:
        self._write([
            {"type": "assistant.turn_start", "data": {"turnId": "1"}},
            {"type": "tool.execution_start", "data": {"toolCallId": "c1", "toolName": "bash"}},
            {"type": "tool.execution_complete", "data": {"toolCallId": "c1", "success": True}},
            {"type": "assistant.turn_end", "data": {"turnId": "1"}},
        ])
        self.assertIsNone(runner.transcript_truncation(self.path))

    def test_missing_transcript_is_not_evidence(self) -> None:
        self.assertIsNone(runner.transcript_truncation(self.path))
        self.assertIsNone(runner.transcript_truncation(None))


class LastActivityTests(unittest.TestCase):
    """A failed run keeps what it was doing when the final message is empty."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "run.jsonl"

    def _write(self, events) -> None:
        self.path.write_text(
            "".join(json.dumps(event) + "\n" for event in events), encoding="utf-8"
        )

    def test_failed_run_keeps_turn_tool_and_error(self) -> None:
        self._write([
            {"type": "assistant.turn_start", "data": {"turnId": "7"},
             "timestamp": "2026-12-18T00:10:00.000Z"},
            {"type": "tool.execution_start", "data": {"toolName": "bash"}, "timestamp": "2026-12-18T00:10:01.000Z"},
            {"type": "tool.execution_complete",
             "data": {"success": False, "error": {"message": "command timed out"}},
             "timestamp": "2026-12-18T00:15:00.000Z"},
            {"type": "model.call_failure",
             "data": {"errorMessage": "connection reset by peer"},
             "timestamp": "2026-12-18T00:20:00.000Z"},
        ])
        activity = runner.transcript_last_activity(self.path)
        self.assertIsNotNone(activity)
        self.assertEqual(activity["turn"], "7")
        self.assertEqual(activity["tool"], "bash")
        self.assertFalse(activity["tool_in_flight"])
        self.assertIn("connection reset by peer", activity["error"])
        text = runner.last_activity_text(activity)
        self.assertIn("turn 7", text)
        self.assertIn("tool bash", text)
        self.assertIn("connection reset", text)

    def test_in_flight_tool_is_named(self) -> None:
        self._write([
            {"type": "assistant.turn_start", "data": {"turnId": "3"}},
            {"type": "tool.execution_start", "data": {"toolName": "bash"}},
        ])
        activity = runner.transcript_last_activity(self.path)
        self.assertTrue(activity["tool_in_flight"])
        self.assertIn("tool bash (in flight)", runner.last_activity_text(activity))

    def test_failed_result_without_summary_gets_activity_and_round_trips(self) -> None:
        self._write([
            {"type": "assistant.turn_start", "data": {"turnId": "4"}},
            {"type": "tool.execution_start", "data": {"toolName": "bash"}},
        ])
        result = runner.AgentResult(
            status="failed",
            summary="incomplete run (recovered from final message): no recoverable summary or artifacts",
        )
        runner.annotate_failed_result(result, self.path)
        self.assertEqual(result.last_activity["tool"], "bash")
        self.assertIn("last activity: turn 4; tool bash (in flight)", result.summary)
        restored = runner.AgentResult.from_dict(result.to_dict())
        self.assertEqual(restored.last_activity, result.last_activity)

    def test_done_result_is_not_annotated(self) -> None:
        self._write([
            {"type": "assistant.turn_start", "data": {"turnId": "1"}},
        ])
        result = runner.AgentResult(status="done", summary="ok")
        runner.annotate_failed_result(result, self.path)
        self.assertIsNone(result.last_activity)
        self.assertNotIn("last_activity", result.to_dict())

    def test_missing_transcript_is_ignored(self) -> None:
        self.assertIsNone(runner.transcript_last_activity(self.path))


class RecoveredResultTests(unittest.TestCase):
    def test_recovered_text_becomes_the_summary(self) -> None:
        result = runner.recovered_result("PR #682 merged; deviation closed.")
        self.assertEqual(result.status, "done")
        self.assertEqual(result.summary, "PR #682 merged; deviation closed.")

    def test_recovered_json_block_is_parsed(self) -> None:
        payload = (
            '{"status": "done", "summary": "merged #682", '
            '"artifacts": [{"type": "pr", "url": "https://x/682"}], '
            '"questions": [], "next_actions": [], "memories": []}'
        )
        result = runner.recovered_result(payload)
        self.assertEqual(result.status, "done")
        self.assertEqual(result.summary, "merged #682")
        self.assertEqual(result.artifacts[0]["url"], "https://x/682")

    def test_empty_recovery_is_never_done(self) -> None:
        result = runner.recovered_result("")
        self.assertEqual(result.status, "failed")
        self.assertTrue(result.summary.strip())


if __name__ == "__main__":
    unittest.main()
