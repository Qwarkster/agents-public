"""SI-117: the failure taxonomy covers the messages actually observed.

The stored failure mix is dominated by thinking-400, external SIGTERM and
binary-missing rows. With those (and the other observed shapes) classified,
``unknown`` must stay below 15% of failed runs.

Run with:  python3 -m unittest system.tests.test_classify_coverage -v
"""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

for _ambient in [key for key in os.environ if key.startswith("AGENTS_")]:
    del os.environ[_ambient]

from agentsctl import metrics  # noqa: E402

# One representative message per class, using the live 14-day shapes.
SAMPLES = {
    "binary_missing": "copilot binary not found: copilot",
    "thinking_400": (
        "copilot exited with code 1: session.error: 400 The `content[].thinking` "
        "in the thinking mode must be passed back to the API."
    ),
    "session_in_use": "SessionInUseError: session abc123 is already in use",
    "external_sigterm": "copilot exited with code -15: tail",
    "turn_budget": "turn budget reached (80 turns, limit 80)",
    "loop_guard": "repeated similar tool call loop: edit x6: runner.py",
    "result_missing": (
        "run left only a supervisor checkpoint; recovered from final message"
    ),
    "abandoned": "abandoned: message already done",
    "create_exists": "path /tmp/x already exists as a directory",
    "kill_pid": "'kill' command must specify at least one numeric PID",
    "exit_timeout": "timed out after 1800s",
    "exit_nonzero": "copilot exited with code 1: opaque tail",
    "provider": "provider returned 429 rate limit",
}

# Observed 14-day counts (427 failed runs): the three named causes plus the
# long tail. One empty row is genuinely unclassifiable.
OBSERVED_COUNTS = {
    "thinking_400": 168,
    "external_sigterm": 111,
    "exit_nonzero": 51,
    "turn_budget": 42,
    "loop_guard": 18,
    "binary_missing": 14,
    "result_missing": 12,
    "exit_timeout": 3,
    "abandoned": 3,
    "session_in_use": 2,
    "provider": 2,
}


class ClassifyCoverageTests(unittest.TestCase):
    def test_named_observed_messages(self) -> None:
        cases = {
            "copilot binary not found: copilot": "binary_missing",
            "copilot binary not found on PATH: copilot": "binary_missing",
            "GitHub Copilot CLI: no platform package found. Reinstall with "
            "`npm install -g @github/copilot`": "binary_missing",
            SAMPLES["thinking_400"]: "thinking_400",
            SAMPLES["session_in_use"]: "session_in_use",
            "copilot exited with code -15": "external_sigterm",
            "copilot exited with code 143: tail": "external_sigterm",
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(metrics.classify_error(text), expected)

    def test_unknown_share_below_15_percent(self) -> None:
        rows = [
            {"error": SAMPLES[name]}
            for name, n in OBSERVED_COUNTS.items()
            for _ in range(n)
        ]
        rows.append({"error": ""})
        failures = metrics.failure_classes(rows)
        self.assertEqual(failures["total"], 427)
        self.assertEqual(sum(failures["by_class"].values()), failures["total"])
        self.assertEqual(set(failures["by_class"]), set(metrics.ERROR_CLASSES))
        unknown = failures["by_class"]["unknown"]
        self.assertLess(unknown / failures["total"], 0.15)
        self.assertEqual(unknown, 1)

    def test_every_sample_classifies_to_its_own_class(self) -> None:
        for expected, text in SAMPLES.items():
            with self.subTest(expected=expected):
                self.assertEqual(metrics.classify_error(text), expected)

    def test_empty_and_unknown_stay_unknown(self) -> None:
        self.assertEqual(metrics.classify_error(None), "unknown")
        self.assertEqual(metrics.classify_error(""), "unknown")
        self.assertEqual(metrics.classify_error("something nobody has seen yet"), "unknown")


if __name__ == "__main__":
    unittest.main()
