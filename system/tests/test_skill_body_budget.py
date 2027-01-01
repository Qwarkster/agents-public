"""SI-148: a skill body over ``skill_bytes`` is flagged, never inlined.

The prompt carries one index line per skill; the body is read from disk only
when the trigger applies. ``agentsctl doctor`` names a body over the budget
(default 4000 B) so its owner trims it, and the flag changes neither the
index line nor the way the body loads.

Offline: no network, no model call.

Run with:
    python3 -m unittest system.tests.test_skill_body_budget -v
"""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from system.agentsctl import cli, prompts
from system.agentsctl.config import AgentConfig, Org


class SkillBodyBudgetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="si-148-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.home = self.root / "home"
        self.agent = AgentConfig(name="ops", role="Org infrastructure engineer")
        self.profile = self.home / "agents" / "ops"
        self.skills = self.profile / ".github" / "skills"
        self.message = {
            "id": "msg_si148",
            "root_id": "root_si148",
            "reply_to": None,
            "sender": "main@example.com",
            "type": "task",
            "priority": 1,
            "subject": "do the task",
            "body": "Do it.",
            "refs_json": "{}",
        }

    def org(self, prompt_cfg: dict | None = None) -> Org:
        return Org(
            agents={self.agent.name: self.agent},
            projects={},
            schedules=[],
            defaults={},
            source=self.root / "org.json",
            prompt={} if prompt_cfg is None else prompt_cfg,
        )

    def skill_text(self, name: str, size: int) -> str:
        head = f"---\ndescription: Use when {name} applies.\n---\n"
        return head + "B" * (size - len(head))

    def write_skill(self, name: str, text: str) -> Path:
        path = self.skills / name / "SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def build(self) -> tuple[str, dict]:
        meta: dict = {}
        prompt = prompts.build_prompt(
            agent=self.agent,
            project=None,
            message=self.message,
            org=self.org(),
            home=self.home,
            result_path=self.home / "runtime" / "out" / "run_x" / "result.json",
            cwd=self.home,
            meta=meta,
        )
        return prompt, meta

    def test_budget_defaults_to_4000_and_honours_the_override(self) -> None:
        self.assertEqual(4000, prompts._skill_body_limit(None))
        self.assertEqual(4000, prompts._skill_body_limit(self.org()))
        self.assertEqual(5000, prompts._skill_body_limit(self.org({"skill_bytes": 5000})))
        self.assertEqual(4000, prompts._skill_body_limit(self.org({"skill_bytes": "nope"})))
        self.assertEqual(0, prompts._skill_body_limit(self.org({"skill_bytes": 0})))

    def test_418_byte_body_passes(self) -> None:
        self.write_skill("small", self.skill_text("small", 418))

        ok, detail = cli._skill_body_check(self.org(), self.home)

        self.assertTrue(ok)
        self.assertEqual("none over 4000 B", detail)

    def test_5000_byte_fixture_is_flagged(self) -> None:
        path = self.write_skill("big", self.skill_text("big", 5000))
        self.assertEqual(5000, path.stat().st_size)

        ok, detail = cli._skill_body_check(self.org(), self.home)

        self.assertFalse(ok)
        self.assertIn("1 over 4000 B", detail)
        self.assertIn("ops/big 5000 B", detail)

    def test_zero_cap_flags_nothing(self) -> None:
        self.write_skill("big", self.skill_text("big", 5000))

        ok, _ = cli._skill_body_check(self.org({"skill_bytes": 0}), self.home)

        self.assertTrue(ok)
        self.assertEqual([], prompts.oversized_skill_bodies([self.profile], 0))

    def test_flagged_body_loads_only_by_explicit_read_and_index_line_is_unchanged(self) -> None:
        self.write_skill("small", self.skill_text("small", 418))
        big = self.write_skill("big", self.skill_text("big", 5000))

        prompt, meta = self.build()

        self.assertIn(
            "- `big` — Use when big applies."
            " (loaded via the `skill` tool; if not loaded,"
            " read `agents/ops/.github/skills/big/SKILL.md`)",
            prompt,
        )
        self.assertIn(
            "- `small` — Use when small applies."
            " (loaded via the `skill` tool; if not loaded,"
            " read `agents/ops/.github/skills/small/SKILL.md`)",
            prompt,
        )
        # Neither body is inlined: each loads only by an explicit read.
        self.assertNotIn("B" * 40, prompt)
        self.assertEqual(2, meta["skills_index_items"])
        self.assertEqual(5000, len(big.read_bytes()))
        self.assertIn("B" * 40, big.read_text(encoding="utf-8"))
