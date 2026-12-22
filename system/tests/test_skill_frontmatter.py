"""SI-149: skill frontmatter lint in ``./agentsctl doctor``.

A skill is indexed by its directory name, so ``name`` must match the directory,
``description`` must exist, and no two directories may claim one ``name``.

Run with:
    python3 -m unittest system.tests.test_skill_frontmatter -v
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl.config import skill_frontmatter_issue, skill_frontmatter_issues  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]


def _skill(root: Path, directory: str, name: str | None, description: str | None = None) -> Path:
    path = root / directory / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["---"]
    if name is not None:
        lines.append(f"name: {name}")
    if description is not None:
        lines.append(f"description: {description}")
    lines.append("---")
    lines.append("")
    lines.append("# Skill")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


class SkillFrontmatterTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_name_mismatch_fails_naming_both(self) -> None:
        path = _skill(self.root, "alpha", "beta", "A skill.")
        issue = skill_frontmatter_issue(path)
        self.assertIsNotNone(issue)
        assert issue is not None
        self.assertIn("beta", issue)
        self.assertIn("alpha", issue)

    def test_missing_description_fails(self) -> None:
        path = _skill(self.root, "alpha", "alpha")
        issue = skill_frontmatter_issue(path)
        self.assertIsNotNone(issue)
        assert issue is not None
        self.assertIn("description", issue)

    def test_two_directories_with_one_name_fail(self) -> None:
        first = _skill(self.root / "one", "shared", "shared", "One.")
        second = _skill(self.root / "two", "shared", "shared", "Two.")
        issues = skill_frontmatter_issues([first, second])
        self.assertEqual(1, len(issues))
        self.assertIn("shared", issues[0])
        self.assertIn(str(first), issues[0])
        self.assertIn(str(second), issues[0])

    def test_live_skills_pass(self) -> None:
        files = sorted(REPO_ROOT.glob("agents/*/.github/skills/*/SKILL.md"))
        self.assertEqual(8, len(files))
        self.assertEqual([], skill_frontmatter_issues(files))


if __name__ == "__main__":
    unittest.main()
