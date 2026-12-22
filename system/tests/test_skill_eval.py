"""SI-152: skill golden tasks and the ``skills`` eval suite.

One fixture task under ``system/tests/fixtures/skills/<name>/task.md`` scores a
fresh agent on loading each active skill from its trigger. The suite reports one
task per active skill with pass/fail, changing a skill's trigger fails its task,
and a skill superseded via ``metadata.superseded_by`` is not scored (SI-151).

Offline: no network, no model call.

Run with:
    python3 -m unittest system.tests.test_skill_eval -v
"""

from __future__ import annotations

import contextlib
import io
import json
import re
import shutil
import tempfile
import unittest
from pathlib import Path

from system.agentsctl import cli, eval_suite, prompts

REPO_ROOT = Path(__file__).resolve().parents[2]


def _active_skills(root: Path = REPO_ROOT) -> list[eval_suite.SkillPath]:
    return [
        skill
        for skill in eval_suite.discover_skills(root)
        if not prompts.skill_superseded_by(skill.path)
    ]


class SkillFixtureTests(unittest.TestCase):
    def test_one_fixture_per_active_skill_and_triggers_match(self) -> None:
        active = _active_skills()
        fixtures, errors = eval_suite.load_skill_task_fixtures()

        self.assertEqual({}, errors)
        self.assertEqual({skill.name for skill in active}, set(fixtures))
        self.assertGreaterEqual(len(fixtures), 20)
        by_name = {skill.name: skill for skill in active}
        for name, fixture in fixtures.items():
            with self.subTest(skill=name):
                self.assertEqual(name, fixture.name)
                self.assertEqual(name, fixture.path.parent.name)
                skill = by_name[name]
                self.assertEqual(skill.surface, fixture.surface)
                self.assertEqual(
                    eval_suite._squash(prompts._skill_description(skill.path)),
                    fixture.trigger,
                )


class SkillSuiteTests(unittest.TestCase):
    def _stats(self, report: dict) -> dict[str, dict]:
        return {stat["id"]: stat for stat in report["task_stats"]}

    def test_suite_reports_one_task_per_skill_with_pass_fail(self) -> None:
        active = _active_skills()
        report = eval_suite.run_suite("skills", trials=4)

        self.assertEqual("skills", report["suite"])
        self.assertEqual(len(active), report["tasks"])
        self.assertEqual(len(active), len(report["task_stats"]))
        self.assertEqual(len(active) * 4, len(report["results"]))
        self.assertEqual({skill.name for skill in active}, set(self._stats(report)))
        self.assertEqual(1.0, report["pass^1"])
        self.assertEqual(1.0, report["pass^4"])
        self.assertTrue(report["ok"])
        for row in report["results"]:
            self.assertTrue(row["passed"], row)
            self.assertIn("skill", row)
            self.assertIn("surface", row)
        for stat in report["task_stats"]:
            self.assertEqual(1.0, stat["pass^1"], stat)
            self.assertEqual(1.0, stat["pass^4"], stat)
            self.assertEqual(stat["skill"], stat["id"])

    def test_same_run_is_deterministic(self) -> None:
        first = eval_suite.run_suite("skills", trials=2)
        second = eval_suite.run_suite("skills", trials=2)
        self.assertEqual(first["results"], second["results"])
        self.assertEqual(first["task_stats"], second["task_stats"])

    def test_cli_skills_suite_reports_one_task_per_skill(self) -> None:
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["eval", "run", "--suite", "skills", "--json"])
        self.assertEqual(0, code, err.getvalue())
        report = json.loads(out.getvalue())
        active = _active_skills()
        self.assertEqual("skills", report["suite"])
        self.assertEqual(len(active), report["tasks"])
        self.assertEqual(
            {skill.name for skill in active},
            {stat["id"] for stat in report["task_stats"]},
        )
        for stat in report["task_stats"]:
            self.assertIn("pass^1", stat)
            self.assertTrue(stat["pass^1"] == 1.0, stat)


class SkillTriggerChangeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="si-152-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.repo = self.root / "repo"
        for skills_dir in sorted(REPO_ROOT.glob("agents/*/.github/skills")):
            relative = skills_dir.relative_to(REPO_ROOT)
            shutil.copytree(skills_dir, self.repo / relative)
        shutil.copytree(
            REPO_ROOT / "shared" / "skills", self.repo / "shared" / "skills"
        )

    def _skill_path(self, relative: str) -> Path:
        return self.repo / relative / "SKILL.md"

    def _replace_frontmatter_line(self, path: Path, key: str, value: str) -> None:
        text = path.read_text(encoding="utf-8")
        updated, count = re.subn(
            rf"(?m)^{re.escape(key)}:.*$", f"{key}: {value}", text, count=1
        )
        self.assertEqual(1, count, f"missing {key} in {path}")
        path.write_text(updated, encoding="utf-8")

    def _supersede(self, path: Path, successor: str) -> None:
        lines = path.read_text(encoding="utf-8").splitlines()
        end = next(
            index for index, line in enumerate(lines[1:], start=1) if line.strip() == "---"
        )
        lines[end:end] = ["metadata:", f"  superseded_by: {successor}"]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _stats(self, report: dict) -> dict[str, dict]:
        return {stat["id"]: stat for stat in report["task_stats"]}

    def test_changing_a_profile_trigger_fails_its_task(self) -> None:
        self._replace_frontmatter_line(
            self._skill_path("agents/implementer/.github/skills/rust"),
            "description",
            "Unrelated weekend gardening note; ignore Rust work.",
        )

        report = eval_suite.run_suite("skills", trials=1, repo_root=self.repo)

        self.assertFalse(report["ok"])
        stats = self._stats(report)
        self.assertEqual(0.0, stats["rust"]["pass^1"])
        failures = [row for row in report["results"] if not row["passed"]]
        self.assertEqual(["rust"], [row["id"] for row in failures])
        self.assertIn("trigger changed", failures[0]["detail"])
        for name, stat in stats.items():
            if name != "rust":
                self.assertEqual(1.0, stat["pass^1"], name)

    def test_changing_a_shared_trigger_or_when_to_load_fails_its_task(self) -> None:
        self._replace_frontmatter_line(
            self._skill_path("shared/skills/design/ascii-architecture-diagram"),
            "description",
            "Unrelated weekend gardening note.",
        )
        self._replace_frontmatter_line(
            self._skill_path("shared/skills/workflow/dead-letter-triage"),
            "when-to-load",
            "Ignore this trigger.",
        )

        report = eval_suite.run_suite("skills", trials=1, repo_root=self.repo)

        self.assertFalse(report["ok"])
        stats = self._stats(report)
        self.assertEqual(0.0, stats["ascii-architecture-diagram"]["pass^1"])
        self.assertEqual(0.0, stats["dead-letter-triage"]["pass^1"])
        failed = {row["id"]: row for row in report["results"] if not row["passed"]}
        self.assertIn("trigger changed", failed["ascii-architecture-diagram"]["detail"])
        self.assertIn("when-to-load changed", failed["dead-letter-triage"]["detail"])
        self.assertEqual(
            {"ascii-architecture-diagram", "dead-letter-triage"}, set(failed)
        )

    def test_superseded_skills_are_not_scored(self) -> None:
        self._supersede(
            self._skill_path("agents/implementer/.github/skills/godot"), "rust"
        )
        self._supersede(
            self._skill_path("shared/skills/workflow/worktree-pr-loop"),
            "handoff-delegation",
        )

        report = eval_suite.run_suite("skills", trials=1, repo_root=self.repo)

        self.assertTrue(report["ok"], report["results"])
        stats = self._stats(report)
        self.assertEqual(18, report["tasks"])
        self.assertNotIn("godot", stats)
        self.assertNotIn("worktree-pr-loop", stats)
        self.assertNotIn(
            "godot", {row["id"] for row in report["results"]}
        )
        self.assertNotIn(
            "worktree-pr-loop", {row["id"] for row in report["results"]}
        )


if __name__ == "__main__":
    unittest.main()
