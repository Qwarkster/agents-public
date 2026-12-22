"""SI-086: a run naming a project carries that project's notes index once.

The index is capped (``prompt.project_notes_bytes``, default 2000) and lives in
the volatile tail, so it never widens the cache-stable prefix (SI-052).

Offline: no network, no model call.

Run with:
    python3 -m unittest system.tests.test_prompt_project_notes -v
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from system.agentsctl import prompts
from system.agentsctl.config import AgentConfig, Org, ProjectConfig

HEADING = "# Project notes (index)"
CAP = 2000


class ProjectNotesPromptTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="si-086-"))
        self.home = self.root / "home"
        self.home.mkdir()
        self.slug = "demo"
        self.workdir = self.home / "projects" / self.slug
        self.workdir.mkdir(parents=True)
        self.agent = AgentConfig(name="ops", role="Org infrastructure engineer")
        self.message = {
            "id": "msg_si086",
            "root_id": "root_si086",
            "reply_to": None,
            "sender": "main@example.com",
            "type": "task",
            "priority": 1,
            "subject": "work on demo",
            "body": "Do the demo task.",
            "refs_json": "{}",
        }

    def project(self, *, with_notes: bool = True) -> ProjectConfig:
        if with_notes:
            notes = self.workdir / "notes"
            notes.mkdir(exist_ok=True)
            (notes / "README.md").write_text("A" * CAP + "B" * 1000, encoding="utf-8")
        return ProjectConfig(slug=self.slug, path=str(self.workdir))

    def org(self, prompt_cfg: dict | None = None) -> Org:
        return Org(
            agents={self.agent.name: self.agent},
            projects={self.slug: ProjectConfig(slug=self.slug, path=str(self.workdir))},
            schedules=[],
            defaults={},
            source=self.root / "org.json",
            prompt={} if prompt_cfg is None else prompt_cfg,
        )

    def build(
        self, project: ProjectConfig | None, prompt_cfg: dict | None = None
    ) -> tuple[str, dict]:
        meta: dict = {}
        prompt = prompts.build_prompt(
            agent=self.agent,
            project=project,
            message=self.message,
            org=self.org(prompt_cfg),
            home=self.home,
            result_path=self.home / "runtime" / "out" / "run_x" / "result.json",
            cwd=self.workdir,
            meta=meta,
        )
        return prompt, meta

    def test_notes_index_injected_once_and_capped(self) -> None:
        project = self.project()
        prompt, meta = self.build(project)

        self.assertEqual(1, prompt.count(HEADING))
        # The first CAP bytes appear exactly once, verbatim and in full.
        self.assertEqual(1, prompt.count("A" * CAP))
        self.assertNotIn("A" * (CAP + 1), prompt)
        # The tail beyond the cap is not inlined, but is advertised.
        self.assertNotIn("BBB", prompt)
        self.assertIn(
            f"[truncated: 1000 bytes; full file at {self.workdir / 'notes' / 'README.md'}]",
            prompt,
        )
        # The counter is the whole injected block: the CAP bytes of index plus
        # the heading and the truncation marker.
        self.assertGreaterEqual(meta["project_notes_bytes"], CAP)
        self.assertLess(meta["project_notes_bytes"], CAP + 400)
        self.assertEqual(CAP, meta["project_notes_cap"])

    def test_notes_stay_below_the_cache_breakpoint(self) -> None:
        project = self.project()
        first, _ = self.build(project)
        # The notes file is local state that changes between runs; editing it
        # must not disturb the cacheable prefix.
        (self.workdir / "notes" / "README.md").write_text("rewritten index", encoding="utf-8")
        second, _ = self.build(project)

        head_a, sep, tail_a = first.partition(prompts.CACHE_BREAKPOINT)
        head_b, _, tail_b = second.partition(prompts.CACHE_BREAKPOINT)
        self.assertTrue(sep)
        self.assertEqual(head_a, head_b)
        self.assertNotIn(HEADING, head_a)
        self.assertIn(HEADING, tail_a)
        self.assertIn("rewritten index", tail_b)

    def test_absent_notes_dir_injects_nothing(self) -> None:
        project = self.project(with_notes=False)
        absent, absent_meta = self.build(project)
        self.assertNotIn(HEADING, absent)
        self.assertEqual(0, absent_meta["project_notes_bytes"])

        # Proof of a 0-byte delta: the same project with notes present but a
        # zero cap assembles byte-identically.
        with_notes = self.project()
        zero_cap, zero_meta = self.build(with_notes, {"project_notes_bytes": 0})
        self.assertEqual(absent, zero_cap)
        self.assertEqual(absent_meta["bytes"], zero_meta["bytes"])
        self.assertEqual(absent_meta["static_bytes"], zero_meta["static_bytes"])
        self.assertEqual(0, zero_meta["project_notes_bytes"])

    def test_missing_project_injects_nothing(self) -> None:
        prompt, meta = self.build(None)
        self.assertNotIn(HEADING, prompt)
        self.assertEqual(0, meta["project_notes_bytes"])

    def test_notes_dir_without_readme_falls_back_to_first_md(self) -> None:
        notes = self.workdir / "notes"
        notes.mkdir()
        (notes / "PLAN.md").write_text("plan body", encoding="utf-8")
        (notes / "INTAKE.md").write_text("intake body", encoding="utf-8")
        prompt, meta = self.build(ProjectConfig(slug=self.slug, path=str(self.workdir)))
        self.assertIn("intake body", prompt)
        self.assertNotIn("plan body", prompt)
        self.assertGreater(meta["project_notes_bytes"], len("intake body"))

    def test_notes_path_is_not_a_directory_injects_nothing(self) -> None:
        (self.workdir / "notes").write_text("not a dir", encoding="utf-8")
        prompt, meta = self.build(ProjectConfig(slug=self.slug, path=str(self.workdir)))
        self.assertNotIn(HEADING, prompt)
        self.assertEqual(0, meta["project_notes_bytes"])


if __name__ == "__main__":
    unittest.main()
