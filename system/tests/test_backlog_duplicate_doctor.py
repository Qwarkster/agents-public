"""Tests for the SI-156 duplicate-row backlog doctor."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import backlog  # noqa: E402

HEADER = "## Backlog\n\n| ID | Area | Item | Size | Status | Notes |\n|---|---|---|---|---|---|\n"

SAME_WORDS = "add duplicate row doctor and check repeated item wording backlog"
DUPLICATE = HEADER + (
    f"| SI-401 | verification | {SAME_WORDS} | S | ready | docs/behaviour-contract.md §6 |\n"
    f"| SI-402 | verification | {SAME_WORDS} | S | pending | appended later; docs/behaviour-contract.md §6 |\n"
)

NEAR = HEADER + (
    "| SI-411 | verification | compare normalised item text across backlog ids and flag repeats | S | ready | docs/behaviour-contract.md §6 |\n"
    "| SI-412 | verification | compare normalised task text across backlog ids and flag repeats | S | ready | docs/behaviour-contract.md §6 |\n"
)


class DuplicateRowTests(unittest.TestCase):
    def test_two_rows_with_same_ten_words_are_flagged_with_both_ids_and_survivor(self) -> None:
        report = backlog.doctor(backlog.parse(DUPLICATE), lambda _number: None)
        self.assertEqual(len(report["findings"]), 1)
        finding = report["findings"][0]
        self.assertEqual(finding["kind"], "duplicate_row")
        self.assertEqual(finding["ids"], ["SI-401", "SI-402"])
        self.assertEqual(finding["survivor"], "SI-401")
        self.assertEqual(finding["duplicate"], "SI-402")
        self.assertIn("SI-401", finding["message"])
        self.assertIn("SI-402", finding["message"])

    def test_near_identical_wording_below_threshold_passes(self) -> None:
        self.assertLess(
            backlog.item_similarity(
                "compare normalised item text across backlog ids and flag repeats",
                "compare normalised task text across backlog ids and flag repeats",
            ),
            backlog.DUPLICATE_SIMILARITY,
        )
        report = backlog.doctor(backlog.parse(NEAR), lambda _number: None)
        self.assertEqual(report["findings"], [])

    def test_case_and_punctuation_are_normalised(self) -> None:
        text = HEADER + (
            "| SI-421 | verification | Add duplicate-row doctor; check wording. | S | ready | docs/behaviour-contract.md §6 |\n"
            "| SI-422 | verification | add duplicate row doctor check wording | S | ready | docs/behaviour-contract.md §6 |\n"
        )
        report = backlog.doctor(backlog.parse(text), lambda _number: None)
        self.assertEqual([row["id"] for row in report["findings"]], ["SI-422"])
        self.assertEqual(report["findings"][0]["survivor"], "SI-421")


if __name__ == "__main__":
    unittest.main()
