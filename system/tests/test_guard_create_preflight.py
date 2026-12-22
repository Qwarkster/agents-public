"""SI-110: ``create`` on an existing path is denied with a reason naming ``edit``.

The guard is a ``tool.pre`` tripwire, so a create that would fail after the turn
is spent is refused before the tool runs. A new path still passes, and every
other tool is untouched.

Run with:  python3 -m unittest system.tests.test_guard_create_preflight -v
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SYSTEM = Path(__file__).resolve().parents[1]
ROOT = SYSTEM.parent
GUARD = ROOT / "system" / "hooks" / "guard-tool.py"


class CreatePreflightTests(unittest.TestCase):
    """End-to-end runs of the shipped guard against the shipped config."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.org_root = self.work / "org"
        self.org_root.mkdir()

    def _run(self, event: dict, config: str | None = None) -> dict | None:
        env = dict(os.environ, AGENTS_ORG_ROOT=str(self.org_root))
        if config is not None:
            env["AGENTS_ORG_CONFIG"] = config
        proc = subprocess.run(
            [sys.executable, str(GUARD)],
            input=json.dumps(event),
            text=True,
            capture_output=True,
            env=env,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")
        return json.loads(proc.stdout) if proc.stdout.strip() else None

    def _create(self, path: str, cwd: str | None = None) -> dict:
        return {
            "event": "tool.pre",
            "tool": "create",
            "agent": "ops",
            "arguments": {"path": path, "file_text": "hello\n"},
            "cwd": cwd or str(self.org_root),
        }

    def _checkpoint(self, run_id: str = "run_1") -> tuple[Path, str]:
        target = self.org_root / "runtime" / "out" / run_id / "result.json"
        target.parent.mkdir(parents=True)
        target.write_text('{"checkpoint": true}\n', encoding="utf-8")
        return target, str(target)

    def _write_config(self, guards: dict) -> str:
        path = self.work / "org.json"
        path.write_text(json.dumps({"tool_guards": guards}), encoding="utf-8")
        return str(path)

    def test_second_create_on_existing_path_is_denied_naming_edit(self) -> None:
        target = self.org_root / "notes.md"
        self.assertIsNone(self._run(self._create("notes.md")))
        target.write_text("first\n", encoding="utf-8")
        denial = self._run(self._create("notes.md"))
        self.assertTrue(denial["deny"])
        self.assertEqual(denial["rule"], "deny_create_existing_path")
        self.assertIn("edit", denial["reason"])
        self.assertIn("already exists", denial["reason"])

    def test_new_path_still_passes(self) -> None:
        self.assertIsNone(self._run(self._create("new/dir/file.md")))

    def test_existing_directory_is_denied(self) -> None:
        (self.org_root / "pkg").mkdir()
        denial = self._run(self._create("pkg"))
        self.assertTrue(denial["deny"])
        self.assertIn("edit", denial["reason"])

    def test_absolute_path_is_resolved_from_the_event_cwd(self) -> None:
        elsewhere = self.work / "other"
        elsewhere.mkdir()
        target = elsewhere / "taken.txt"
        target.write_text("x\n", encoding="utf-8")
        denial = self._run(self._create(str(target)))
        self.assertTrue(denial["deny"])
        # A relative path resolves against cwd, not the process cwd.
        denial = self._run(self._create("taken.txt", cwd=str(elsewhere)))
        self.assertTrue(denial["deny"])

    def test_other_tools_on_an_existing_path_are_allowed(self) -> None:
        target = self.org_root / "notes.md"
        target.write_text("first\n", encoding="utf-8")
        for tool in ("edit", "write", "apply_patch"):
            with self.subTest(tool=tool):
                event = self._create("notes.md")
                event["tool"] = tool
                self.assertIsNone(self._run(event))

    def test_own_result_checkpoint_is_one_clear_guidance_denial(self) -> None:
        target, result_path = self._checkpoint()
        event = self._create(str(target))
        event["result_path"] = result_path
        denial = self._run(event)
        self.assertIsNotNone(denial)
        assert denial is not None
        self.assertTrue(denial["deny"])
        self.assertEqual(denial["rule"], "deny_create_result_checkpoint")
        self.assertIn("result.json", denial["reason"])
        self.assertIn("checkpoint", denial["reason"])
        self.assertIn("already exists", denial["reason"])
        self.assertIn("edit", denial["reason"])

    def test_another_runs_result_json_stays_an_ordinary_existing_file(self) -> None:
        target, _result_path = self._checkpoint("run_1")
        event = self._create(str(target))
        event["result_path"] = str(self.org_root / "runtime" / "out" / "run_2" / "result.json")
        denial = self._run(event)
        self.assertIsNotNone(denial)
        assert denial is not None
        self.assertEqual(denial["rule"], "deny_create_existing_path")

    def test_own_result_checkpoint_rule_can_be_disabled(self) -> None:
        target, result_path = self._checkpoint()
        event = self._create(str(target))
        event["result_path"] = result_path
        config = self._write_config({"deny_create_existing_path": False})
        self.assertIsNone(self._run(event, config=config))

    def test_missing_path_argument_is_allowed(self) -> None:
        event = self._create("")
        event["arguments"] = {"file_text": "hello\n"}
        self.assertIsNone(self._run(event))

    def test_rule_can_be_disabled(self) -> None:
        target = self.org_root / "notes.md"
        target.write_text("first\n", encoding="utf-8")
        config = self._write_config({"deny_create_existing_path": False})
        self.assertIsNone(self._run(self._create("notes.md"), config=config))


if __name__ == "__main__":
    unittest.main()
