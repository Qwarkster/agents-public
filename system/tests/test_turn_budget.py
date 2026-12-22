"""SI-088 model-turn budget: warn at N-2, stop at N with a written result.

Run with:  python3 -m unittest system.tests.test_turn_budget -v
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

for _ambient in [key for key in os.environ if key.startswith("AGENTS_")]:
    del os.environ[_ambient]

from agentsctl import stop_policy  # noqa: E402
from agentsctl.config import Settings  # noqa: E402


def _turn(kind: str = "assistant.turn_start") -> dict:
    return {"type": kind}


class TurnBudgetTests(unittest.TestCase):
    def test_disabled_budget_counts_nothing(self) -> None:
        budget = stop_policy.TurnBudget(0)
        self.assertFalse(budget.enabled)
        for _ in range(50):
            self.assertIsNone(budget.observe(_turn()))
        self.assertEqual(budget.count, 0)

    def test_warn_at_n_minus_two_and_stop_at_n(self) -> None:
        budget = stop_policy.TurnBudget(5)
        actions = [budget.observe(_turn()) for _ in range(6)]
        self.assertEqual(actions, [None, None, "warn", "warn", "stop", "stop"])
        self.assertEqual(budget.count, 6)

    def test_tiny_budgets_still_stop(self) -> None:
        for limit in (1, 2):
            budget = stop_policy.TurnBudget(limit)
            actions = [budget.observe(_turn()) for _ in range(limit)]
            self.assertEqual(actions[-1], "stop")

    def test_falls_back_to_assistant_message_without_turn_start(self) -> None:
        budget = stop_policy.TurnBudget(3)
        self.assertIsNone(budget.observe({"type": "tool.execution_complete"}))
        self.assertEqual(budget.observe(_turn("assistant.message")), "warn")
        self.assertEqual(budget.observe(_turn("assistant.message")), "warn")
        self.assertEqual(budget.observe(_turn("assistant.message")), "stop")

    def test_turn_start_wins_over_message(self) -> None:
        budget = stop_policy.TurnBudget(10)
        budget.observe(_turn())
        budget.observe(_turn("assistant.message"))
        self.assertEqual(budget.count, 1)

    def test_wrap_up_text_names_budget(self) -> None:
        budget = stop_policy.TurnBudget(7)
        budget.observe(_turn())
        text = budget.wrap_up_text()
        self.assertIn("1 of 7", text)
        self.assertIn("result.json", text)


class TurnBudgetConfigTests(unittest.TestCase):
    def _settings(self, payload: dict) -> Settings:
        home = Path(tempfile.mkdtemp())
        config = home / "system" / "config"
        config.mkdir(parents=True)
        (config / "org.json").write_text(json.dumps(payload), encoding="utf-8")
        return Settings(home=home, env={})

    def test_unset_is_disabled(self) -> None:
        self.assertEqual(stop_policy.turn_budget_for(self._settings({})), 0)

    def test_zero_is_disabled(self) -> None:
        settings = self._settings({"stop_policy": {"turn_budget": 0}})
        self.assertEqual(stop_policy.turn_budget_for(settings), 0)

    def test_positive_value_is_read(self) -> None:
        settings = self._settings({"stop_policy": {"turn_budget": 12}})
        self.assertEqual(stop_policy.turn_budget_for(settings), 12)

    def test_env_override(self) -> None:
        home = Path(tempfile.mkdtemp())
        os.environ["AGENTS_TURN_BUDGET"] = "9"
        try:
            self.assertEqual(stop_policy.turn_budget_for(Settings(home=home, env={})), 9)
        finally:
            del os.environ["AGENTS_TURN_BUDGET"]


class ClassifyTurnBudgetTests(unittest.TestCase):
    def test_turn_budget_is_a_stop_cause(self) -> None:
        self.assertIn(stop_policy.TURN_BUDGET, stop_policy.STOP_CAUSES)
        self.assertEqual(
            stop_policy.classify_exit(1, turn_budget=True), stop_policy.TURN_BUDGET
        )
        self.assertEqual(
            stop_policy.classify_exit(137, turn_budget=True), stop_policy.TURN_BUDGET
        )
        self.assertIsNone(stop_policy.classify_exit(0))


if __name__ == "__main__":
    unittest.main()
