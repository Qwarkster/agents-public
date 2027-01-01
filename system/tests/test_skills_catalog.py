"""Shared skills catalog lint and per-agent on-demand linking tests.

Run with:
    python3 -m unittest system.tests.test_skills_catalog -v
"""

from __future__ import annotations

import contextlib
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from system.agentsctl import cli, prompts, skills
from system.agentsctl.config import AgentConfig, Org

HEADING = "# Agent skills (index)"
REPO_ROOT = Path(__file__).resolve().parents[2]

VALID_SKILL = """---
name: alpha
description: Use when alpha applies.
when-to-load: Alpha work needs its one procedure.
inputs: The target path and the outcome to pin.
outputs: One checked result and the command that proved it.
---

# Alpha

Run `./agentsctl status` before editing.
"""


def _capture(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main(argv)
    return code, out.getvalue(), err.getvalue()


class CatalogFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="skills-lint-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.index = self.root / "org" / "SKILLS.md"
        self.catalog = self.root / "org" / "SKILLS.md"

    def skill_path(self, name: str = "alpha", category: str = "programming") -> Path:
        return self.root / "shared" / "skills" / category / name / "SKILL.md"

    def write_skill(
        self, name: str = "alpha", category: str = "programming", text: str | None = None
    ) -> Path:
        path = self.skill_path(name, category)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(VALID_SKILL if text is None else text, encoding="utf-8")
        return path

    def write_index(
        self,
        rows: list[tuple[str, str]] | None = None,
        always_on: list[tuple[str, str]] | None = None,
    ) -> None:
        rows = [("alpha", "programming")] if rows is None else rows
        lines = [
            "# Skills catalog",
            "",
            "## Shared on-demand skills (1)",
            "",
            "| Skill | Category | When to use | Provenance | Owner | Status |",
            "|---|---|---|---|---|---|",
        ]
        for name, category in rows:
            lines.append(
                f"| `{name}` | {category} | When `{name}` applies | seed | ops | seed |"
            )
        if always_on:
            lines.extend(
                [
                    "",
                    "## Always-on profiles (catalogued, not relocatable)",
                    "",
                    "| Skill | Agent | Why always-on |",
                    "|---|---|---|",
                ]
            )
            for name, agent in always_on:
                lines.append(f"| `{name}` | `{agent}` | Fires without a trigger |")
        self.catalog.parent.mkdir(parents=True, exist_ok=True)
        self.catalog.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def rules(self, report: dict) -> set[str]:
        return {finding["rule"] for finding in report["findings"]}


class CheckedInCatalogTests(unittest.TestCase):
    def test_checked_in_catalog_is_clean(self) -> None:
        report = skills.lint(REPO_ROOT)
        self.assertTrue(report["ok"], report["findings"])
        self.assertEqual(0, report["count"])
        self.assertGreaterEqual(report["skills"], 12)
        self.assertGreaterEqual(report["catalog_rows"], report["skills"])

    def test_shipped_agents_link_every_seed_with_a_machine_trigger(self) -> None:
        from system.agentsctl.config import Org

        org = Org.load(REPO_ROOT / "system" / "config" / "org.json")
        shared = {
            path.parent.name: path
            for path in (REPO_ROOT / "shared" / "skills").rglob("SKILL.md")
        }
        linked: dict[str, list[str]] = {}
        for agent_name, agent in org.agents.items():
            for skill in agent.skills:
                linked.setdefault(skill, []).append(agent_name)
        self.assertEqual(sorted(shared), sorted(linked))
        self.assertEqual(14, len(shared))
        for name, path in shared.items():
            with self.subTest(skill=name):
                triggers = prompts.skill_triggers(path)
                self.assertTrue(
                    triggers["keywords"] or triggers["commands"] or triggers["paths"],
                    f"{name} has no machine trigger",
                )
                block, items = prompts._skills_index_block(
                    REPO_ROOT / "agents" / linked[name][0],
                    REPO_ROOT,
                    prompts.DEFAULT_SKILLS_BYTES,
                    linked_skills=[name],
                )
                self.assertIn(f"- `{name}`", block)
                self.assertGreaterEqual(items, 1)
        entries = prompts.triggered_skill_entries(
            REPO_ROOT / "agents" / "main",
            REPO_ROOT,
            linked_skills=list(shared),
        )
        triggered_names = {entry["skill"] for entry in entries}
        for name in shared:
            self.assertIn(name, triggered_names)


class SharedSkillLintTests(CatalogFixture):
    def setUp(self) -> None:
        super().setUp()
        self.write_skill()
        self.write_index()

    def test_valid_fixture_is_clean(self) -> None:
        report = skills.lint(self.root)
        self.assertTrue(report["ok"], report["findings"])
        self.assertEqual(1, report["skills"])
        self.assertEqual(1, report["catalog_rows"])

    def test_ascii_cap_and_frontmatter_keys_are_flagged(self) -> None:
        cases = {
            "ascii": VALID_SKILL.replace("before editing", "before editing café"),
            "frontmatter": VALID_SKILL.replace("inputs: The target", "input: The target"),
            "name": VALID_SKILL.replace("name: alpha", "name: other"),
            "body": VALID_SKILL + "".join(f"line {i}\n" for i in range(61)),
            "keys": VALID_SKILL.replace(
                "outputs: One checked result and the command that proved it.",
                "outputs: One checked result.\nextra-a: a\nextra-b: b",
            ),
        }
        expected = {
            "ascii": "ascii",
            "frontmatter": "frontmatter",
            "name": "frontmatter",
            "body": "body",
            "keys": "frontmatter",
        }
        for label, text in cases.items():
            with self.subTest(case=label):
                self.write_skill(text=text)
                report = skills.lint(self.root)
                self.assertIn(expected[label], self.rules(report))
        self.write_skill()

    def test_unlisted_skill_and_dangling_row_are_sync_findings(self) -> None:
        self.write_skill(
            "beta",
            "programming",
            VALID_SKILL.replace("name: alpha", "name: beta"),
        )
        self.write_index([("alpha", "programming"), ("ghost", "design")])
        report = skills.lint(self.root)
        messages = " ".join(finding["message"] for finding in report["findings"])
        self.assertIn("beta", messages)
        self.assertIn("ghost", messages)
        self.assertEqual(2, sum(1 for f in report["findings"] if f["rule"] == "sync"))

    def test_shared_skill_cannot_duplicate_an_always_on_profile(self) -> None:
        self.write_index(
            [("alpha", "programming"), ("ops-actions-policy", "workflow")],
            always_on=[("ops-actions-policy", "ops")],
        )
        self.write_skill(
            "ops-actions-policy",
            "workflow",
            VALID_SKILL.replace("name: alpha", "name: ops-actions-policy"),
        )
        always_on = (
            self.root / "agents" / "ops" / ".github" / "skills"
            / "ops-actions-policy" / "SKILL.md"
        )
        always_on.parent.mkdir(parents=True, exist_ok=True)
        always_on.write_text(
            "---\nname: ops-actions-policy\ndescription: Audit CI.\n---\nBODY\n",
            encoding="utf-8",
        )
        report = skills.lint(self.root)
        self.assertIn("always-on-duplicate", self.rules(report))

    def test_cli_json_exit_code_tracks_findings(self) -> None:
        code, out, _ = _capture(["--home", str(self.root), "skills", "lint", "--json"])
        self.assertEqual(0, code)
        self.assertTrue(json.loads(out)["ok"])

        self.write_skill(
            text=VALID_SKILL.replace("before editing", "before editing café")
        )
        code, out, _ = _capture(["--home", str(self.root), "skills", "lint", "--json"])
        self.assertEqual(1, code)
        payload = json.loads(out)
        self.assertFalse(payload["ok"])
        self.assertEqual(1, payload["count"])


class LinkedSharedSkillTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="skills-link-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.home = self.root / "home"
        self.home.mkdir()
        self.message = {
            "id": "msg_skills_link",
            "root_id": "root_skills_link",
            "reply_to": None,
            "sender": "pm@example.com",
            "type": "task",
            "priority": 1,
            "subject": "do the task",
            "body": "Do it.",
            "refs_json": "{}",
        }
        self.shared = (
            self.home
            / "shared"
            / "skills"
            / "programming"
            / "python-test-slice"
            / "SKILL.md"
        )
        self.shared.parent.mkdir(parents=True)
        self.shared.write_text(
            "---\nname: python-test-slice\n"
            "description: Use when a Python change needs one regression test.\n"
            "when-to-load: A Python change needs a focused test.\n"
            "inputs: The module and behaviour.\n"
            "outputs: The pass line.\n"
            "triggers:\n"
            "  keywords: [regression test]\n---\n\n"
            "# Python test slice\n\n"
            "LINKED SKILL BODY\n",
            encoding="utf-8",
        )

    def build(
        self, skills_list: list[str], message: dict | None = None
    ) -> tuple[str, dict]:
        agent = AgentConfig(
            name="ops",
            role="Org infrastructure engineer",
            skills=skills_list,
        )
        meta: dict = {}
        prompt = prompts.build_prompt(
            agent=agent,
            project=None,
            message=message or self.message,
            org=Org(
                agents={agent.name: agent},
                projects={},
                schedules=[],
                defaults={},
                source=self.root / "org.json",
                prompt={},
            ),
            home=self.home,
            result_path=self.home / "runtime" / "out" / "run_skills" / "result.json",
            cwd=self.home,
            meta=meta,
        )
        return prompt, meta

    def test_linked_skill_is_indexed_on_demand_without_copying(self) -> None:
        prompt, meta = self.build(["python-test-slice"])
        self.assertEqual(1, prompt.count(HEADING))
        self.assertIn(
            "- `python-test-slice` — Use when a Python change needs one regression test.",
            prompt,
        )
        self.assertIn(
            "loaded via the `skill` tool; if not loaded,"
            " read `shared/skills/programming/python-test-slice/SKILL.md`",
            prompt,
        )
        self.assertNotIn("LINKED SKILL BODY", prompt)
        self.assertEqual(1, meta["skills_index_items"])
        self.assertGreater(meta["skills_index_bytes"], 0)
        # No copy of the shared file exists in the agent's scoped profile.
        self.assertFalse((self.home / "agents" / "ops" / ".github" / "skills").exists())

    def test_linked_skill_with_matching_trigger_is_indexed_and_loaded(self) -> None:
        message = {
            **self.message,
            "subject": "Add a regression test",
            "body": "Pin the fix with a regression test.",
        }
        prompt, meta = self.build(["python-test-slice"], message=message)
        self.assertEqual(1, prompt.count(HEADING))
        self.assertIn("- `python-test-slice`", prompt)
        self.assertIn(prompts.SKILL_TRIGGER_HEADING, prompt)
        self.assertIn("LINKED SKILL BODY", prompt)
        self.assertEqual(1, meta["skills_index_items"])
        self.assertEqual(1, meta["triggered_skill_items"])
        self.assertEqual("python-test-slice", meta["skill_triggers"][0]["skill"])
        self.assertEqual("keyword", meta["skill_triggers"][0]["trigger_kind"])
        self.assertEqual("regression test", meta["skill_triggers"][0]["trigger"])

    def test_unlinked_shared_skill_is_not_surfaced(self) -> None:
        prompt, meta = self.build([])
        self.assertNotIn(HEADING, prompt)
        self.assertNotIn("python-test-slice", prompt)
        self.assertEqual(0, meta["skills_index_items"])
        self.assertEqual(0, meta["skills_index_bytes"])

    def test_unlinked_skill_with_trigger_stays_out_of_the_index(self) -> None:
        message = {
            **self.message,
            "subject": "Add a regression test",
            "body": "Pin the fix with a regression test.",
        }
        prompt, meta = self.build([], message=message)
        self.assertNotIn(HEADING, prompt)
        self.assertNotIn("- `python-test-slice`", prompt)
        self.assertEqual(0, meta["skills_index_items"])
        self.assertEqual(0, meta["skills_index_bytes"])

    def test_linked_skill_stays_below_the_cache_breakpoint(self) -> None:
        first, _ = self.build(["python-test-slice"])
        self.shared.write_text(
            self.shared.read_text(encoding="utf-8").replace(
                "one regression test", "one focused regression test"
            ),
            encoding="utf-8",
        )
        second, _ = self.build(["python-test-slice"])
        head_a, sep, tail_a = first.partition(prompts.CACHE_BREAKPOINT)
        head_b, _, tail_b = second.partition(prompts.CACHE_BREAKPOINT)
        self.assertTrue(sep)
        self.assertEqual(head_a, head_b)
        self.assertNotIn(HEADING, head_a)
        self.assertIn(HEADING, tail_a)
        self.assertIn("focused regression test", tail_b)

    def test_org_load_reads_the_agent_skills_list(self) -> None:
        path = self.root / "org.json"
        path.write_text(
            json.dumps(
                {
                    "agents": {
                        "ops": {
                            "role": "Org infrastructure engineer",
                            "skills": ["python-test-slice"],
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        org = Org.load(path)
        self.assertEqual(["python-test-slice"], org.agents["ops"].skills)


if __name__ == "__main__":
    unittest.main()
