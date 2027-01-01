"""Delivered run limits: the caps that can stop a run are stated in the prompt.

A job-mode child reads its prompt once on stdin and the runner closes the pipe
immediately, so without in-band delivery the ``session.warning`` notices for the
turn budget and the loop guard never reach the model's context
(``test_guard_notice_delivery`` pins that default as ``trace_only``; with
``stop_policy.in_band_notices`` the CLI postToolUse hook delivers them). Stating
both caps in the prompt is still the earliest notice a run receives. It is
gated by ``stop_policy.notice_in_prompt`` (default off) and stays in the
volatile tail so the cache-stable prefix is unchanged (SI-052).

Offline: no network, no model call.

Run with:
    python3 -m unittest system.tests.test_prompt_limits -v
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

from agentsctl import prompts  # noqa: E402
from agentsctl.config import AgentConfig, Org, Settings  # noqa: E402

HEADING = "# Limits"


class PromptsLimitsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="prompt-limits-"))
        self.home = self.root / "home"
        self.home.mkdir()
        self.agent = AgentConfig(name="ops", role="Org infrastructure engineer")
        self.message = {
            "id": "msg_limits",
            "root_id": "root_limits",
            "reply_to": None,
            "sender": "main@example.com",
            "type": "task",
            "priority": 1,
            "subject": "limits",
            "body": "Do the task.",
            "refs_json": "{}",
        }

    def settings(
        self, *, turn_budget: int | None = None, notice: bool | None = True
    ) -> Settings:
        config = self.home / "system" / "config"
        config.mkdir(parents=True, exist_ok=True)
        policy: dict = {}
        if turn_budget is not None:
            policy["turn_budget"] = turn_budget
        if notice is not None:
            policy["notice_in_prompt"] = notice
        payload = {} if not policy else {"stop_policy": policy}
        (config / "org.json").write_text(json.dumps(payload), encoding="utf-8")
        return Settings(home=self.home, env={})

    def build(self, settings: Settings, meta: dict | None = None) -> str:
        return prompts.build_prompt(
            agent=self.agent,
            project=None,
            message=self.message,
            org=Org(
                agents={self.agent.name: self.agent},
                projects={},
                schedules=[],
                defaults={},
                source=self.home / "system" / "config" / "org.json",
                prompt={},
            ),
            home=self.home,
            result_path=self.home / "runtime" / "out" / "run_x" / "result.json",
            cwd=self.home,
            settings=settings,
            meta=meta,
        )

    def test_needs_input_contract_states_structured_recommendation(self) -> None:
        prompt = self.build(self.settings())
        flat = " ".join(prompt.split())
        self.assertIn('"recommendation": "optional: advised answer when asking a human; omit if none"', flat)
        self.assertIn(
            "put one clearly identifiable question sentence per decision in `questions[]`",
            flat,
        )
        self.assertIn("Put your advised answer in the optional `recommendation` string", flat)
        self.assertIn("give alternatives only when they are genuinely different choices", flat)
        self.assertIn(
            "do not restate the same proposal across `questions`, `summary` and the body",
            flat,
        )
        self.assertNotIn(
            "State the decision, the options, and your recommendation in one line each",
            flat,
        )

    def test_file_tool_names_are_stated(self) -> None:
        prompt = self.build(self.settings())
        flat = " ".join(prompt.split())
        self.assertIn(
            "File tools are `view(path, view_range)` and `create(path, file_text)`",
            flat,
        )
        self.assertIn("there is no `read` or `write` tool", flat)

    def test_question_contract_states_dedicated_answer(self) -> None:
        prompt = self.build(self.settings())
        flat = " ".join(prompt.split())
        self.assertIn('"answer": { "body": "dedicated response for a question message', flat)
        self.assertIn("when the inbox message `type` is `question`", flat)
        self.assertIn("a `done` result MUST carry a dedicated `answer`", flat)
        self.assertIn("implied question", flat)

    def test_turn_budget_and_repeat_rule_are_stated(self) -> None:
        settings = self.settings(turn_budget=80)
        prompt = self.build(settings)

        self.assertEqual(1, prompt.count(HEADING))
        self.assertIn("at most 80 model turns", prompt)
        self.assertIn("turn 78", prompt)
        self.assertIn("result.json", prompt)
        # The guard notice is trace-only too, so the prompt must carry the
        # rule: the run ends on the next identical call after the cap.
        repeat = settings.max_repeat_calls
        self.assertIn(f"repeat {repeat + 1}", prompt)
        self.assertIn("Never rerun a call unchanged", prompt)

    def test_notice_is_off_by_default(self) -> None:
        prompt = self.build(self.settings(turn_budget=80, notice=None))
        self.assertNotIn(HEADING, prompt)

        # An explicit false is off too, even with a budget.
        self.assertNotIn(HEADING, self.build(self.settings(turn_budget=80, notice=False)))

        # The env override turns it on when the org config is silent.
        with mock.patch.dict(os.environ, {"AGENTS_STOP_NOTICE_IN_PROMPT": "true"}):
            env_prompt = self.build(self.settings(turn_budget=80, notice=None))
        self.assertIn(HEADING, env_prompt)
        self.assertIn("at most 80 model turns", env_prompt)

    def test_without_a_budget_only_the_repeat_rule_is_stated(self) -> None:
        prompt = self.build(self.settings())
        self.assertNotIn("Turn budget:", prompt)
        # The loop guard runs regardless, so its rule is the only line left.
        self.assertEqual(1, prompt.count(HEADING))
        self.assertIn("Repeated tool calls:", prompt)

    def test_result_path_names_the_existing_checkpoint_and_edit(self) -> None:
        prompt = self.build(self.settings(turn_budget=80))
        section = prompt[prompt.rindex("# Output path") :]
        self.assertIn("result.json", section)
        self.assertIn("already exists", section)
        self.assertIn("checkpoint", section)
        self.assertIn("`./agentsctl finish` first", section)
        self.assertIn("`edit`", section)
        self.assertIn("not `create`", section)
        self.assertIn("omitting `--summary` preserves the existing summary", section)

    def test_limits_stay_below_the_cache_breakpoint(self) -> None:
        prompt = self.build(self.settings(turn_budget=80))
        head, sep, tail = prompt.partition(prompts.CACHE_BREAKPOINT)
        self.assertTrue(sep)
        self.assertNotIn(HEADING, head)
        self.assertIn(HEADING, tail)

    def test_meta_records_the_delivered_notice(self) -> None:
        meta: dict = {}
        self.build(self.settings(turn_budget=80), meta=meta)

        self.assertGreater(meta["limits_bytes"], 0)
        self.assertEqual(meta["limits_turn_budget"], 80)
        self.assertEqual(meta["limits_repeat_calls"], 3)


if __name__ == "__main__":
    unittest.main()
