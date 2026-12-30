"""SI-108: every ``prompt`` key in the shipped config survives ``Org.load``.

SI-086 and SI-092 added ``project_notes_bytes`` and ``repo_map_bytes`` to the
shipped config and to prompt assembly, but ``Org.load`` only parsed
``journal_limit`` and ``memory_values``. The byte budgets never left the file,
so the repo-map default of 0 kept the feature inert. These tests pin the load
path and prove the shipped repo map now reaches a coding prompt.

Run with:
    python3 -m unittest system.tests.test_config_prompt_keys -v
"""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from system.agentsctl import prompts
from system.agentsctl.config import ConfigError, Org, ProjectConfig

REPO_ROOT = Path(__file__).resolve().parents[2]
SHIPPED = REPO_ROOT / "system" / "config" / "org.json"


class ShippedPromptKeysTests(unittest.TestCase):
    def test_all_five_prompt_keys_survive_load(self) -> None:
        shipped = json.loads(SHIPPED.read_text(encoding="utf-8"))["prompt"]
        org = Org.load(SHIPPED)

        self.assertEqual(shipped["journal_limit"], org.prompt["journal_limit"])
        self.assertEqual(shipped["memory_values"], org.prompt["memory_values"])
        self.assertEqual(shipped["preflight_bytes"], org.prompt["preflight_bytes"])
        self.assertEqual(1200, org.prompt["preflight_bytes"])
        self.assertEqual(shipped["project_notes_bytes"], org.prompt["project_notes_bytes"])
        self.assertEqual(shipped["repo_map_bytes"], org.prompt["repo_map_bytes"])
        self.assertEqual(shipped["skills_bytes"], org.prompt["skills_bytes"])

    def test_shipped_repo_map_reaches_a_coding_prompt(self) -> None:
        root = Path(tempfile.mkdtemp(prefix="si-108-"))
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        home = root / "home"
        workdir = home / "projects" / "demo"
        workdir.mkdir(parents=True)
        (workdir / "engine.py").write_text(
            "class Engine:\n    def run(self):\n        return 1\n", encoding="utf-8"
        )

        org = Org.load(SHIPPED)
        meta: dict = {}
        prompt = prompts.build_prompt(
            agent=org.agents["implementer"],
            project=ProjectConfig(slug="demo", path=str(workdir)),
            message={
                "id": "msg_si108",
                "root_id": "root_si108",
                "reply_to": None,
                "sender": "pm@example.com",
                "type": "task",
                "priority": 1,
                "subject": "work on demo",
                "body": "Do the demo task.",
                "refs_json": "{}",
            },
            org=org,
            home=home,
            result_path=home / "runtime" / "out" / "run_si108" / "result.json",
            cwd=workdir,
            meta=meta,
        )

        self.assertGreater(meta["repo_map_bytes"], 0)
        self.assertEqual(org.prompt["repo_map_bytes"], meta["repo_map_cap"])
        self.assertIn("# Repo map (symbols)", prompt)


class PromptKeyValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="si-108-cfg-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.path = self.root / "org.json"
        shutil.copy(SHIPPED, self.path)

    def write_prompt(self, key: str, value) -> None:
        config = json.loads(SHIPPED.read_text(encoding="utf-8"))
        config.setdefault("prompt", {})[key] = value
        self.path.write_text(json.dumps(config), encoding="utf-8")

    def test_zero_is_a_valid_byte_budget(self) -> None:
        for key in ("preflight_bytes", "project_notes_bytes", "repo_map_bytes", "skills_bytes"):
            with self.subTest(key=key):
                self.write_prompt(key, 0)
                self.assertEqual(0, Org.load(self.path).prompt[key])

    def test_invalid_byte_budgets_are_refused(self) -> None:
        for key in ("preflight_bytes", "project_notes_bytes", "repo_map_bytes", "skills_bytes"):
            for value in (-1, True, "1500", 1.5):
                with self.subTest(key=key, value=value):
                    self.write_prompt(key, value)
                    with self.assertRaisesRegex(ConfigError, rf"prompt\.{key}"):
                        Org.load(self.path)


if __name__ == "__main__":
    unittest.main()
