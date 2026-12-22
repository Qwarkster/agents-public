"""Regression tests for docs/reports/render_markdown_report.py heading lookup.

Run with:  python3 -m unittest discover -s system/tests -v
"""

from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

MODULE_PATH = (
    Path(__file__).resolve().parents[2] / "docs" / "reports" / "render_markdown_report.py"
)
SPEC = importlib.util.spec_from_file_location("render_markdown_report", MODULE_PATH)
assert SPEC and SPEC.loader
renderer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(renderer)

LONG_TITLE = "8. Confidence, unknowns and what would change the recommendation"


class HeadingPagesTests(unittest.TestCase):
    def resolve(self, pages: list[str], titles: list[str]) -> list[int]:
        found = [{"level": 2, "title": title} for title in titles]
        return renderer.heading_pages(pages, found)

    def test_heading_wrapped_onto_two_lines_resolves_to_page(self) -> None:
        pages = [
            "1. Introduction\nSome prose that mentions nothing relevant.",
            "7. Method\nMore prose.",
            "8. Confidence, unknowns and what would change\nthe recommendation\n"
            "Body text follows the wrapped heading.",
        ]

        self.assertEqual(self.resolve(pages, ["7. Method", LONG_TITLE]), [2, 3])

    def test_single_line_heading_still_resolves_to_same_page(self) -> None:
        pages = [
            "1. Introduction\nOpening prose.",
            "2. Background\nBackground prose.",
        ]

        self.assertEqual(self.resolve(pages, ["1. Introduction", "2. Background"]), [1, 2])

    def test_absent_heading_still_raises_runtime_error(self) -> None:
        pages = ["1. Introduction\nOpening prose."]

        with self.assertRaisesRegex(RuntimeError, "not found in the converted PDF"):
            self.resolve(pages, ["1. Introduction", "9. Never Written"])

    def test_two_line_join_does_not_match_a_different_heading_page(self) -> None:
        # Page 1 contains the wanted title only as a substring of a longer
        # two-line join; page 2 contains the exact composed title. The exact
        # composed match must win over containment on an earlier page.
        pages = [
            "Preamble about the wrapped heading\ntitle in running prose.",
            "Wrapped heading\ntitle\nBody text.",
        ]

        self.assertEqual(self.resolve(pages, ["Wrapped heading title"]), [2])


if __name__ == "__main__":
    unittest.main()
