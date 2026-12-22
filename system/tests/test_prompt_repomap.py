"""SI-092: a coding run carries a capped symbol outline of the named checkout.

The outline is file paths plus top-level defs/signatures, never bodies. It is
capped by ``prompt.repo_map_bytes`` (default 0 = inject nothing), lives in the
volatile tail, and is injected only for coding roles whose checkout exists.

Offline: no network, no model call.

Run with:
    python3 -m unittest system.tests.test_prompt_repomap -v
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from system.agentsctl import prompts
from system.agentsctl.config import AgentConfig, Org, ProjectConfig

HEADING = "# Repo map (symbols)"
CAP = 1200
BODY_MARKER = "RETURNED_BODY_SECRET"


class RepoMapPromptTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="si-092-"))
        self.home = self.root / "home"
        self.home.mkdir()
        self.slug = "demo"
        self.workdir = self.home / "projects" / self.slug
        self.workdir.mkdir(parents=True)
        self.message = {
            "id": "msg_si092",
            "root_id": "root_si092",
            "reply_to": None,
            "sender": "main@example.com",
            "type": "task",
            "priority": 1,
            "subject": "work on demo",
            "body": "Do the demo task.",
            "refs_json": "{}",
        }

    def write_source_tree(self) -> None:
        (self.workdir / "pkg").mkdir()
        (self.workdir / "pkg" / "core.py").write_text(
            "import os\n\n\n"
            "class Engine(Base):\n"
            f"    def run(self):\n        return {BODY_MARKER}\n\n\n"
            "def build(config, retries=2):\n"
            f"    return {BODY_MARKER}\n",
            encoding="utf-8",
        )
        (self.workdir / "pkg" / "web.ts").write_text(
            "export function start(port: number) {\n"
            f"  return {BODY_MARKER};\n"
            "}\n\n"
            "export const ROUTES = loadRoutes();\n",
            encoding="utf-8",
        )
        (self.workdir / "README.md").write_text("prose only", encoding="utf-8")
        (self.workdir / "node_modules").mkdir()
        (self.workdir / "node_modules" / "dep.js").write_text(
            "function hidden() {}\n", encoding="utf-8"
        )

    def agent(self, role: str = "Software engineer") -> AgentConfig:
        return AgentConfig(name="implementer", role=role)

    def org(self, prompt_cfg: dict | None = None) -> Org:
        return Org(
            agents={"implementer": self.agent()},
            projects={self.slug: ProjectConfig(slug=self.slug, path=str(self.workdir))},
            schedules=[],
            defaults={},
            source=self.root / "org.json",
            prompt={} if prompt_cfg is None else prompt_cfg,
        )

    def build(
        self,
        *,
        project_path: str | None = None,
        prompt_cfg: dict | None = None,
        role: str = "Software engineer",
    ) -> tuple[str, dict]:
        patch = {"repo_map_bytes": CAP}
        patch.update(prompt_cfg or {})
        project = ProjectConfig(
            slug=self.slug,
            path=str(self.workdir) if project_path is None else project_path,
        )
        meta: dict = {}
        prompt = prompts.build_prompt(
            agent=self.agent(role),
            project=project,
            message=self.message,
            org=self.org(patch),
            home=self.home,
            result_path=self.home / "runtime" / "out" / "run_x" / "result.json",
            cwd=self.workdir,
            meta=meta,
        )
        return prompt, meta

    def test_outline_is_capped_paths_and_top_level_symbols_only(self) -> None:
        self.write_source_tree()
        prompt, meta = self.build()

        self.assertEqual(1, prompt.count(HEADING))
        self.assertIn("- pkg/core.py: class Engine(Base), def build(config, retries=2)", prompt)
        self.assertIn("- pkg/web.ts: export function start(port: number), export const ROUTES", prompt)
        # Non-source files and dependency dirs stay out.
        self.assertNotIn("README.md", prompt)
        self.assertNotIn("node_modules", prompt)
        # Bodies never make it in.
        self.assertNotIn(BODY_MARKER, prompt)
        self.assertLessEqual(meta["repo_map_bytes"], CAP)
        self.assertEqual(CAP, meta["repo_map_cap"])
        self.assertEqual(2, meta["repo_map_files"])
        self.assertEqual(4, meta["repo_map_symbols"])

    def test_cap_is_honoured_with_a_truncation_marker(self) -> None:
        for index in range(80):
            (self.workdir / f"mod_{index:03d}.py").write_text(
                f"def handler_{index}(a, b):\n    return a\n", encoding="utf-8"
            )
        small = 600
        prompt, meta = self.build(prompt_cfg={"repo_map_bytes": small})

        self.assertEqual(1, prompt.count(HEADING))
        self.assertLessEqual(meta["repo_map_bytes"], small)
        self.assertIn("[repo map truncated:", prompt)
        self.assertLess(meta["repo_map_files"], 80)

    def test_unset_or_zero_cap_injects_nothing(self) -> None:
        self.write_source_tree()
        unset, unset_meta = self.build(prompt_cfg={"repo_map_bytes": 0})
        self.assertNotIn(HEADING, unset)
        self.assertEqual(0, unset_meta["repo_map_bytes"])

        # An explicitly absent key uses the default cap of 0 as well.
        meta: dict = {}
        prompt = prompts.build_prompt(
            agent=self.agent(),
            project=ProjectConfig(slug=self.slug, path=str(self.workdir)),
            message=self.message,
            org=self.org({}),
            home=self.home,
            result_path=self.home / "runtime" / "out" / "run_x" / "result.json",
            cwd=self.workdir,
            meta=meta,
        )
        self.assertNotIn(HEADING, prompt)
        self.assertEqual(0, meta["repo_map_bytes"])
        self.assertEqual(unset, prompt)

    def test_absent_path_injects_nothing(self) -> None:
        self.write_source_tree()
        absent, absent_meta = self.build(project_path=str(self.workdir / "nope"))
        self.assertNotIn(HEADING, absent)
        self.assertEqual(0, absent_meta["repo_map_bytes"])

        # Proof of a 0-byte delta: the same absent path with a zero cap is
        # byte-identical (the missing-path warning is not the repo map).
        zero, zero_meta = self.build(
            project_path=str(self.workdir / "nope"), prompt_cfg={"repo_map_bytes": 0}
        )
        self.assertEqual(absent, zero)
        self.assertEqual(absent_meta["repo_map_bytes"], zero_meta["repo_map_bytes"])

    def test_empty_checkout_injects_nothing(self) -> None:
        prompt, meta = self.build()
        self.assertNotIn(HEADING, prompt)
        self.assertEqual(0, meta["repo_map_bytes"])

    def test_non_coding_roles_get_byte_identical_prompts(self) -> None:
        self.write_source_tree()
        for role in ("Email clerk", "Researcher", "Chief of Staff"):
            capped, capped_meta = self.build(role=role)
            zero, zero_meta = self.build(role=role, prompt_cfg={"repo_map_bytes": 0})
            self.assertEqual(capped, zero, role)
            self.assertEqual(capped_meta["bytes"], zero_meta["bytes"], role)
            self.assertEqual(capped_meta["static_bytes"], zero_meta["static_bytes"], role)
            self.assertNotIn(HEADING, capped)
            self.assertEqual(0, capped_meta["repo_map_bytes"])

    def test_outline_is_deterministic_and_sorted(self) -> None:
        self.write_source_tree()
        first, first_meta = self.build()
        second, second_meta = self.build()
        self.assertEqual(first, second)
        self.assertEqual(first_meta["repo_map_bytes"], second_meta["repo_map_bytes"])

        core = first.index("- pkg/core.py")
        web = first.index("- pkg/web.ts")
        self.assertLess(core, web)


if __name__ == "__main__":
    unittest.main()
