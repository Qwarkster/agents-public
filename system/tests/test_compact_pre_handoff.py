"""SI-097: pre-compaction handoff and the ``compact.pre`` hook.

Before ``context_budget.compact_history`` stubs old tool payloads (SI-037), one
hook call composes a short handoff (goal, decisions, next step, files touched)
and writes it under ``runtime/handoff``; the next prompt build for the same
thread injects that text once. The ``compact.pre`` lifecycle hook fires exactly
once per compaction and may override the text via stdout.

Offline: no network, no model call.

Run with:
    python3 -m unittest system.tests.test_compact_pre_handoff -v
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import context_budget, handoff, hooks, prompts, trace  # noqa: E402
from agentsctl.config import AgentConfig, Org  # noqa: E402

ROOT_ID = "root_si097"
PAYLOAD = "tool output line\n" * 400


def history(turns: int = 20, *, payload: str = PAYLOAD) -> list[dict]:
    events: list[dict] = [
        {"type": "user.message", "data": {"content": "ship the compact.pre handoff"}}
    ]
    for turn in range(turns):
        events.append(
            {"type": "assistant.message", "data": {"content": f"turn {turn} reply"}}
        )
        if turn % 5 == 0:
            events.append(
                {
                    "type": "tool.execution_start",
                    "data": {
                        "toolCallId": f"c{turn}",
                        "toolName": "edit",
                        "arguments": {"path": "system/agentsctl/handoff.py"},
                    },
                }
            )
        events.append(
            {
                "type": "tool.execution_complete",
                "data": {"toolCallId": f"c{turn}", "result": {"content": payload}},
            }
        )
    return events


class CompactPreHookTests(unittest.TestCase):
    """The pre-hook fires once, only when context is really about to be lost."""

    def test_pre_hook_fires_once_before_any_payload_is_rewritten(self) -> None:
        calls: list[tuple[dict, str]] = []

        def pre_hook(payload: dict) -> None:
            # The payload carries the live replayed copy, so capture what the
            # transcript looked like at call time.
            calls.append((payload, payload["events"][3]["data"]["result"]["content"]))

        compacted, stats = context_budget.compact_history(
            history(), keep_turns=10, pre_hook=pre_hook
        )

        self.assertEqual(1, len(calls))
        self.assertEqual(1, stats["pre_hook_calls"])
        self.assertEqual(10, stats["turns_compacted"])
        self.assertEqual(10, stats["compacted"])
        # "before": at call time the payloads were still intact.
        payload, payload_at_call = calls[0]
        self.assertEqual(PAYLOAD, payload_at_call)
        self.assertEqual(10, payload["keep_turns"])
        self.assertEqual(10, payload["turns_compacted"])
        # ... and afterwards every old payload is a stub.
        self.assertTrue(
            compacted[3]["data"]["result"]["content"].startswith(
                "[tool result elided: edit call c0,"
            )
        )

    def test_pre_hook_skipped_when_nothing_is_compacted(self) -> None:
        calls: list[dict] = []

        def pre_hook(payload: dict) -> None:
            calls.append(payload)

        _, disabled = context_budget.compact_history(
            history(), keep_turns=0, pre_hook=pre_hook
        )
        _, short = context_budget.compact_history(
            history(turns=5, payload="small"), keep_turns=10, pre_hook=pre_hook
        )
        _, tiny = context_budget.compact_history(
            history(turns=20, payload="small"), keep_turns=10, pre_hook=pre_hook
        )

        self.assertEqual([], calls)
        self.assertEqual(0, disabled["pre_hook_calls"])
        self.assertEqual(0, short["pre_hook_calls"])
        self.assertEqual(10, tiny["turns_compacted"])
        self.assertEqual(0, tiny["compacted"])  # below COMPACT_MIN_BYTES: no loss
        self.assertEqual(0, tiny["pre_hook_calls"])

    def test_pre_hook_error_is_recorded_and_never_aborts_compaction(self) -> None:
        def pre_hook(payload: dict) -> None:
            raise RuntimeError("handoff disk full")

        compacted, stats = context_budget.compact_history(
            history(), keep_turns=10, pre_hook=pre_hook
        )

        self.assertIn("handoff disk full", stats["pre_hook_error"])
        self.assertEqual(1, stats["pre_hook_calls"])
        self.assertEqual(10, stats["compacted"])
        self.assertTrue(compacted[3]["data"]["result"]["content"].startswith("[tool result elided"))


class ComposeTests(unittest.TestCase):
    def test_compose_reports_goal_decisions_next_step_and_files(self) -> None:
        text = handoff.compose(history(turns=4))

        self.assertIn("Goal: ship the compact.pre handoff", text)
        self.assertIn("Decisions: turn 2 reply", text)
        self.assertIn("Next step: turn 3 reply", text)
        self.assertIn("Files touched: system/agentsctl/handoff.py", text)
        self.assertNotIn("tool output line", text)
        self.assertLessEqual(len(text), handoff.DEFAULT_HANDOFF_BYTES)

    def test_compose_without_history_says_not_captured(self) -> None:
        text = handoff.compose([])

        self.assertIn("Goal: (not captured)", text)
        self.assertIn("Files touched: (none recorded)", text)


class PromptHandoffTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="si-097-"))
        self.agent = AgentConfig(name="main", role="Chief of Staff")
        self.message = {
            "id": "msg_si097",
            "root_id": ROOT_ID,
            "reply_to": None,
            "sender": "main@example.com",
            "type": "task",
            "priority": 1,
            "subject": "handoff",
            "body": "compact then keep going",
            "refs_json": "{}",
        }
        self.target = handoff.path_for(self.root, self.agent.name, ROOT_ID)

    def org(self, limits: dict | None = None) -> Org:
        return Org(
            agents={self.agent.name: self.agent},
            projects={},
            schedules=[],
            defaults={},
            source=self.root / "org.json",
            limits=limits or {},
        )

    def build(self, *, events=None, limits=None, runner=None) -> tuple[str, dict]:
        meta: dict = {}
        prompt = prompts.build_prompt(
            agent=self.agent,
            project=None,
            message=self.message,
            org=self.org(limits),
            home=self.root,
            result_path=self.root / "runtime" / "out" / "run_x" / "result.json",
            cwd=self.root,
            meta=meta,
            history=events,
            hook_runner=runner,
        )
        return prompt, meta

    def test_compaction_writes_handoff_and_next_build_injects_it_once(self) -> None:
        first, meta = self.build(events=history())

        self.assertTrue(self.target.is_file())
        stored = self.target.read_text(encoding="utf-8")
        self.assertIn("Goal: ship the compact.pre handoff", stored)
        self.assertIn("system/agentsctl/handoff.py", stored)
        self.assertEqual(1, meta["handoff_pre_hook_calls"])
        self.assertGreater(meta["handoff_written_bytes"], 0)
        self.assertNotIn(handoff.INJECT_HEADING, first)

        second, meta2 = self.build()
        self.assertIn(handoff.INJECT_HEADING, second)
        self.assertIn("Goal: ship the compact.pre handoff", second)
        self.assertGreater(meta2["handoff_injected_bytes"], 0)
        self.assertFalse(self.target.exists())  # consumed

        third, _ = self.build()
        self.assertNotIn(handoff.INJECT_HEADING, third)

    def test_zero_cap_disables_compose_hook_and_injection(self) -> None:
        self.target.parent.mkdir(parents=True, exist_ok=True)
        self.target.write_text("Goal: stale handoff\n", encoding="utf-8")
        calls: list[dict] = []

        class Runner:
            def wants(self, name):
                if name == "compact.post":
                    return False  # no compact.post hook configured
                calls.append(name)
                return True

            def fire(self, name, payload):
                calls.append(name)
                return []

        prompt, meta = self.build(
            events=history(), limits={"context_handoff_bytes": 0}, runner=Runner()
        )

        self.assertEqual([], calls)
        self.assertEqual(0, meta["handoff_cap"])
        self.assertEqual(0, meta["handoff_pre_hook_calls"])
        self.assertNotIn(handoff.INJECT_HEADING, prompt)
        # The stale file is left alone rather than injected.
        self.assertTrue(self.target.is_file())

    def test_configured_hook_fires_once_and_overrides_the_handoff(self) -> None:
        capture = self.root / "compact.pre.jsonl"
        script = self.root / "compact_pre.py"
        script.write_text(
            "import sys\n"
            "data = sys.stdin.read()\n"
            f"open({str(capture)!r}, 'a', encoding='utf-8').write(data + '\\n')\n"
            "print('Goal: handoff from the hook')\n",
            encoding="utf-8",
        )
        runner = hooks.HookRunner(
            {"compact.pre": [f"{sys.executable} {script}"]},
            trace.RunTrace(self.root / "runtime" / "runs", "run_si097", "msg_si097"),
            cwd=self.root,
        )

        _, meta = self.build(events=history(), runner=runner)

        payloads = [
            json.loads(line)
            for line in capture.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(1, len(payloads))
        self.assertEqual("compact.pre", payloads[0]["event"])
        self.assertEqual(10, payloads[0]["turns_compacted"])
        self.assertEqual(str(self.target), payloads[0]["handoff_path"])
        self.assertIn("Goal: ship the compact.pre handoff", payloads[0]["handoff"])
        self.assertEqual(1, meta["handoff_hook_fired"])
        self.assertEqual(1, meta["handoff_hook_override"])
        self.assertEqual(
            "Goal: handoff from the hook", self.target.read_text(encoding="utf-8").strip()
        )

    def test_failing_hook_keeps_the_composed_handoff(self) -> None:
        script = self.root / "compact_pre_fail.py"
        script.write_text("import sys\nsys.exit(3)\n", encoding="utf-8")
        runner = hooks.HookRunner(
            {"compact.pre": [f"{sys.executable} {script}"]},
            trace.RunTrace(self.root / "runtime" / "runs", "run_si097b", "msg_si097"),
            cwd=self.root,
        )

        _, meta = self.build(events=history(), runner=runner)

        self.assertEqual(1, meta["handoff_hook_fired"])
        self.assertNotIn("handoff_hook_override", meta)
        self.assertIn(
            "Goal: ship the compact.pre handoff", self.target.read_text(encoding="utf-8")
        )


class HookEventRegistrationTests(unittest.TestCase):
    def test_compact_pre_is_a_lifecycle_event(self) -> None:
        self.assertIn("compact.pre", hooks.HOOK_EVENTS)


if __name__ == "__main__":
    unittest.main()
