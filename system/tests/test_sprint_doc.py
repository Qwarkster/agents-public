"""Lint for the sprint coordination page in org/WORKFLOWS.md (SI-077).

Run with:  python3 -m unittest system.tests.test_sprint_doc -v
"""

from __future__ import annotations

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / "org" / "WORKFLOWS.md"
TEMPLATE_REF = "agents/pm/notes/sprint-kickoff-template-2026-11-22.md"

HEADING = "## Coalesced sprint kickoff (SI-057)"
REQUIRED_HEADINGS = (
    "### Kickoff template",
    "### Backlog row lifecycle",
    "### Merge order",
)
REQUIRED_PHRASES = (
    "agentsctl wave send",
    "backlog set-status",
    "in_progress",
    "done",
    "merged <sha>",
    TEMPLATE_REF,
)
MAX_SECTION_BYTES = 4096


def section() -> str:
    text = WORKFLOWS.read_text(encoding="utf-8")
    start = text.find(HEADING)
    if start < 0:
        raise AssertionError(f"missing heading: {HEADING}")
    end = text.find("\n## ", start + len(HEADING))
    return text[start:] if end < 0 else text[start:end]


class SprintDocTests(unittest.TestCase):
    def test_section_heading_exists(self) -> None:
        self.assertIn(HEADING, WORKFLOWS.read_text(encoding="utf-8"))

    def test_required_headings_exist(self) -> None:
        body = section()
        for heading in REQUIRED_HEADINGS:
            with self.subTest(heading=heading):
                self.assertIn(heading, body)

    def test_field_reference_and_commands_documented(self) -> None:
        body = section()
        for phrase in REQUIRED_PHRASES:
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, body)

    def test_section_stays_within_four_kilobytes(self) -> None:
        size = len(section().encode("utf-8"))
        self.assertLessEqual(size, MAX_SECTION_BYTES, f"section is {size} bytes")


if __name__ == "__main__":
    unittest.main()
