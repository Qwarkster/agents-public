"""SI-182: byte-triggered history compaction.

History compaction fires before the K-turn window once replayed tool bytes
exceed 8 KB, or after turn 2 when they exceed 4 KB. The last K turns stay
byte-identical, a run under 4 KB still waits for K turns, and stats record
the trigger and saved bytes.

Run with:
    python3 -m unittest system.tests.test_compact_byte_trigger -v
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import context_budget, prompts  # noqa: E402
from agentsctl.config import AgentConfig, Org  # noqa: E402


def history(turns: int, payload_bytes: int, *, tool: str = "edit") -> list[dict]:
    payload = "tool output line\n" * (payload_bytes // 17 + 1)
    events: list[dict] = [
        {"type": "user.message", "data": {"content": "first user message"}}
    ]
    for turn in range(turns):
        events.append(
            {"type": "assistant.message", "data": {"content": f"turn {turn} reply"}}
        )
        events.append(
            {
                "type": "tool.execution_start",
                "data": {
                    "toolCallId": f"c{turn}",
                    "toolName": tool,
                    "arguments": {"path": "system/agentsctl/big.py"},
                },
            }
        )
        events.append(
            {
                "type": "tool.execution_complete",
                "data": {
                    "toolCallId": f"c{turn}",
                    "result": {"content": payload},
                },
            }
        )
    return events


def content(events: list[dict], call_id: str) -> str:
    for event in events:
        if (
            event.get("type") == "tool.execution_complete"
            and event.get("data", {}).get("toolCallId") == call_id
        ):
            return event["data"]["result"]["content"]
    raise AssertionError(f"missing tool result {call_id}")


class CompactByteTriggerTests(unittest.TestCase):
    def test_8kb_by_turn_3_compacts_with_trigger_bytes(self) -> None:
        original = history(turns=3, payload_bytes=3_000)  # > 8 KB by turn 3
        compacted, stats = context_budget.compact_history(original, keep_turns=10)

        self.assertEqual("bytes", stats["trigger"])
        self.assertGreater(stats["tool_bytes"], context_budget.BYTE_TRIGGER_BYTES)
        self.assertGreater(stats["compacted"], 0)
        self.assertTrue(stats["saved_bytes"] > 0)
        self.assertTrue(
            content(compacted, "c0").startswith("[tool result elided: edit call c0,")
        )
        self.assertTrue(
            content(compacted, "c1").startswith("[tool result elided: edit call c1,")
        )
        # The newest turn stays intact so the next turn sees its own output.
        self.assertEqual(content(original, "c2"), content(compacted, "c2"))
        # Only the injected copy is rewritten.
        self.assertEqual(original, history(turns=3, payload_bytes=3_000))

    def test_over_4kb_after_turn_2_compacts(self) -> None:
        compacted, stats = context_budget.compact_history(
            history(turns=3, payload_bytes=1_500)  # ~4.5 KB over 3 turns
            ,
            keep_turns=10,
        )
        self.assertEqual("bytes", stats["trigger"])
        self.assertGreater(stats["tool_bytes"], context_budget.BYTE_TRIGGER_EARLY_BYTES)
        self.assertLessEqual(stats["tool_bytes"], context_budget.BYTE_TRIGGER_BYTES)
        self.assertGreater(stats["compacted"], 0)
        self.assertTrue(content(compacted, "c0").startswith("[tool result elided"))

        # At turn 2 (two turns, not after turn 2) the 4 KB threshold has not
        # fired yet: wait for K. Keep each payload over 2 KB so the total is
        # already above 4 KB but under 8 KB.
        waiting, early = context_budget.compact_history(
            history(turns=2, payload_bytes=2_300), keep_turns=10
        )
        self.assertGreater(early["tool_bytes"], context_budget.BYTE_TRIGGER_EARLY_BYTES)
        self.assertEqual("none", early["trigger"])
        self.assertEqual(0, early["compacted"])
        self.assertEqual(history(turns=2, payload_bytes=2_300), waiting)

    def test_under_4kb_waits_for_k_turns(self) -> None:
        for turns in (3, 10):
            untouched, stats = context_budget.compact_history(
                history(turns=turns, payload_bytes=200), keep_turns=10
            )
            self.assertLess(stats["tool_bytes"], context_budget.BYTE_TRIGGER_EARLY_BYTES)
            self.assertEqual("none", stats["trigger"])
            self.assertEqual(0, stats["compacted"])
            self.assertEqual(history(turns=turns, payload_bytes=200), untouched)

        compacted, stats = context_budget.compact_history(
            history(turns=11, payload_bytes=200), keep_turns=10
        )
        self.assertEqual("turns", stats["trigger"])
        self.assertEqual(1, stats["compacted"])
        self.assertTrue(content(compacted, "c0").startswith("[tool result elided"))
        self.assertEqual(compacted[-30:], history(turns=11, payload_bytes=200)[-30:])

    def test_last_k_turns_are_not_compacted_with_byte_trigger(self) -> None:
        original = history(turns=20, payload_bytes=1_000)  # ~20 KB > 8 KB
        compacted, stats = context_budget.compact_history(original, keep_turns=10)

        self.assertEqual("bytes", stats["trigger"])
        self.assertEqual(10, stats["compacted"])
        self.assertGreater(stats["saved_bytes"], 0)
        # Last K = 10 turns (30 events: assistant, start, complete) untouched.
        self.assertEqual(original[-30:], compacted[-30:])
        self.assertEqual(content(original, "c10"), content(compacted, "c10"))
        self.assertEqual(content(original, "c19"), content(compacted, "c19"))
        self.assertTrue(content(compacted, "c0").startswith("[tool result elided"))

        # At exactly K turns all turns are still inside the K-turn window.
        exact = history(turns=10, payload_bytes=1_000)
        waiting, exact_stats = context_budget.compact_history(exact, keep_turns=10)
        self.assertGreater(exact_stats["tool_bytes"], context_budget.BYTE_TRIGGER_BYTES)
        self.assertEqual("none", exact_stats["trigger"])
        self.assertEqual(0, exact_stats["compacted"])
        self.assertEqual(exact, waiting)

    def test_prompt_meta_records_history_trigger(self) -> None:
        agent = AgentConfig(name="main", role="Chief of Staff")
        message = {
            "id": "msg_si182_prompt",
            "root_id": "msg_si182_prompt",
            "reply_to": None,
            "sender": "human",
            "type": "task",
            "priority": 1,
            "subject": "byte trigger",
            "body": "body",
            "refs_json": "{}",
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            org = Org(
                agents={"main": agent},
                projects={},
                schedules=[],
                defaults={},
                source=root / "org.json",
                limits={"context_compact_after_turns": 10},
            )
            meta: dict = {}
            prompts.build_prompt(
                agent=agent,
                project=None,
                message=message,
                org=org,
                home=root,
                result_path=root / "runtime" / "out" / "run_x" / "result.json",
                cwd=root,
                meta=meta,
                history=history(turns=3, payload_bytes=3_000),
            )
        self.assertEqual("bytes", meta["history_trigger"])
        self.assertGreater(meta["history_compacted"], 0)
        self.assertGreater(meta["history_saved_bytes"], 0)


if __name__ == "__main__":
    unittest.main()
