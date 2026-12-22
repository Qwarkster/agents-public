"""SI-153: the skills index cap keeps the most recently read skills.

The prompt carries one line per skill under ``prompt.skills_bytes``. When the
cap cuts the index, the lines are now ordered by the skill body's last read
time (atime) before truncating, so a skill a run read yesterday survives the
cap; ties keep the SI-109 directory order. Index assembly reads each skill
head without bumping atime when ``O_NOATIME`` is available.

Offline: no network, no model call.

Run with:
    python3 -m unittest system.tests.test_skills_index_order -v
"""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from pathlib import Path

from system.agentsctl import prompts
from system.agentsctl.config import AgentConfig, Org

CAP = 400


class SkillsIndexOrderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="si-153-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.home = self.root / "home"
        self.home.mkdir()
        self.agent = AgentConfig(name="ops", role="Org infrastructure engineer")
        self.skills = self.home / "agents" / "ops" / ".github" / "skills"
        self.message = {
            "id": "msg_si153",
            "root_id": "root_si153",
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

    def build(self, prompt_cfg: dict | None = None) -> tuple[str, dict]:
        meta: dict = {}
        prompt = prompts.build_prompt(
            agent=self.agent,
            project=None,
            message=self.message,
            org=self.org(prompt_cfg),
            home=self.home,
            result_path=self.home / "runtime" / "out" / "run_x" / "result.json",
            cwd=self.home,
            meta=meta,
        )
        return prompt, meta

    def write_skill(self, name: str, when: int | None = None) -> Path:
        path = self.skills / name / "SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"---\ndescription: Use when {name} applies.\n---\nBODY {name}\n",
            encoding="utf-8",
        )
        if when is not None:
            os.utime(path, (when, when))
        return path

    def kept_names(self, prompt: str) -> list[str]:
        return [
            line.split("`")[1]
            for line in prompt.splitlines()
            if line.startswith("- `skill-")
        ]

    def test_400_byte_cap_keeps_the_most_recently_read_skills(self) -> None:
        names = [f"skill-{index:02d}" for index in range(8)]
        base = 1_700_000_000
        for index, name in enumerate(names):
            self.write_skill(name, when=base + index * 100)

        prompt, meta = self.build({"skills_bytes": CAP})

        kept = self.kept_names(prompt)
        self.assertEqual(meta["skills_index_items"], len(kept))
        self.assertGreater(len(kept), 0)
        self.assertLess(len(kept), len(names))
        # Most recently read first: skill-07, skill-06, ...
        newest_first = names[::-1]
        self.assertEqual(newest_first[: len(kept)], kept)
        dropped = len(names) - len(kept)
        self.assertIn(
            f"[skills index truncated: {dropped} more in {self.skills}]",
            prompt,
        )

    def test_unread_ties_keep_directory_order(self) -> None:
        stamp = 1_700_000_000
        for name in ("alpha", "beta", "gamma"):
            self.write_skill(name, when=stamp)

        prompt, meta = self.build()

        self.assertIn("- `alpha`", prompt)
        self.assertIn("- `beta`", prompt)
        self.assertIn("- `gamma`", prompt)
        self.assertLess(prompt.index("- `alpha`"), prompt.index("- `beta`"))
        self.assertLess(prompt.index("- `beta`"), prompt.index("- `gamma`"))
        self.assertEqual(3, meta["skills_index_items"])

    @unittest.skipUnless(hasattr(os, "O_NOATIME"), "O_NOATIME is Linux-only")
    def test_prompt_assembly_does_not_bump_skill_atimes(self) -> None:
        first = self.write_skill("alpha", when=1_700_000_000)
        second = self.write_skill("beta", when=1_700_000_100)
        before = (first.stat().st_atime_ns, second.stat().st_atime_ns)

        self.build({"skills_bytes": CAP})

        after = (first.stat().st_atime_ns, second.stat().st_atime_ns)
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
