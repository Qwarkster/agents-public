"""SI-248: shadowed-program ``tool.pre`` gate (default off).

A bare shell program name is resolved against the run's PATH and denied with
rule ``deny_shadowed_program`` when the resolved file lives in an agent-writable
tree (checkout, ``.venv/bin``, ``node_modules/.bin``, ``~/.local/bin``) or
outside trusted system dirs, unless its identity is pinned in
``tool_guards.witnessed_programs``. Warning-audit mode records the rule and
resolved path without denying; the trace never stores env values.

Run with:  python3 -m unittest system.tests.test_guard_shadowed_program -v
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SYSTEM = Path(__file__).resolve().parents[1]
ROOT = SYSTEM.parent
GUARD = ROOT / "system" / "hooks" / "guard-tool.py"
sys.path.insert(0, str(SYSTEM))

from agentsctl import hooks, runner, trace  # noqa: E402
from agentsctl.config import ConfigError, Org  # noqa: E402


class ShadowedProgramGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.org_root = self.work / "org"
        self.org_root.mkdir()
        self.checkout = self.work / "checkout"
        (self.checkout / ".git").mkdir(parents=True)
        (self.checkout / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        self.fake_bin = self.checkout / "bin"
        self.fake_bin.mkdir()
        self.fake_pytest = self.fake_bin / "pytest"
        self.fake_pytest.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.fake_pytest.chmod(0o755)
        self.resolved_pytest = os.path.realpath(str(self.fake_pytest))

    def _config(self, guards: dict) -> str:
        path = self.work / f"org-{abs(hash(json.dumps(guards, sort_keys=True))) % 100000}.json"
        path.write_text(json.dumps({"tool_guards": guards}), encoding="utf-8")
        return str(path)

    def _run(
        self,
        command: str,
        *,
        config: str | None = None,
        path_value: str | None = None,
        home: str | None = None,
        cwd: str | None = None,
    ) -> dict | None:
        event = {
            "event": "tool.pre",
            "tool": "shell",
            "agent": "ops",
            "arguments": {"command": command},
            "cwd": cwd or str(self.org_root),
        }
        env = dict(
            os.environ,
            AGENTS_ORG_ROOT=str(self.org_root),
            PATH=path_value if path_value is not None else os.environ.get("PATH", ""),
        )
        if config is not None:
            env["AGENTS_ORG_CONFIG"] = config
        if home is not None:
            env["HOME"] = home
        proc = subprocess.run(
            [sys.executable, str(GUARD)],
            input=json.dumps(event),
            text=True,
            capture_output=True,
            env=env,
            cwd=str(self.org_root),
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")
        return json.loads(proc.stdout) if proc.stdout.strip() else None

    def _path_with_fake_first(self) -> str:
        return self.fake_bin.as_posix() + os.pathsep + os.environ.get("PATH", "")

    def test_default_off_is_a_no_op_even_with_shadowed_pytest(self) -> None:
        for config in (None, "/nope", self._config({"deny_shadowed_program": False})):
            with self.subTest(config=config):
                self.assertIsNone(
                    self._run("pytest -q", config=config,
                              path_value=self._path_with_fake_first())
                )

    def test_shipped_config_leaves_the_rule_off(self) -> None:
        config = json.loads(
            (ROOT / "system" / "config" / "org.json").read_text(encoding="utf-8")
        )
        guards = config.get("tool_guards", {})
        self.assertFalse(guards.get("deny_shadowed_program", False))

    def test_enforce_denies_fake_path_pytest_inside_checkout(self) -> None:
        denial = self._run(
            "pytest -q",
            config=self._config({"deny_shadowed_program": True}),
            path_value=self._path_with_fake_first(),
        )
        self.assertIsNotNone(denial)
        assert denial is not None
        self.assertTrue(denial["deny"])
        self.assertEqual(denial["rule"], "deny_shadowed_program")
        self.assertEqual(denial["resolved_path"], self.resolved_pytest)
        self.assertIn(self.resolved_pytest, denial["reason"])

    def test_warning_mode_allows_and_carries_rule_and_resolved_path(self) -> None:
        warning = self._run(
            "pytest -q",
            config=self._config({"deny_shadowed_program": "warning"}),
            path_value=self._path_with_fake_first(),
        )
        self.assertIsNotNone(warning)
        assert warning is not None
        self.assertFalse(warning.get("deny"))
        self.assertEqual(warning["rule"], "deny_shadowed_program")
        self.assertTrue(warning["routed"])
        self.assertTrue(warning["warning"])
        self.assertEqual(warning["resolved_path"], self.resolved_pytest)

    def test_bare_system_program_ls_allows(self) -> None:
        trusted_bin = self.work / "trusted-bin"
        trusted_bin.mkdir()
        fake_ls = trusted_bin / "ls"
        fake_ls.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_ls.chmod(0o755)
        config = self._config(
            {
                "deny_shadowed_program": True,
                "trusted_program_dirs": [str(trusted_bin)],
            }
        )
        # Fixed temp PATH: the bare program resolves inside a trusted dir.
        self.assertIsNone(
            self._run("ls -la", config=config, path_value=trusted_bin.as_posix())
        )
        # With only the fake dir on PATH, ls stays unresolved and allowed.
        self.assertIsNone(
            self._run("ls -la", config=config, path_value=self.fake_bin.as_posix())
        )

    def test_witnessed_programs_pinned_file_allows(self) -> None:
        digest = hashlib.sha256(self.fake_pytest.read_bytes()).hexdigest()
        for witnessed in (
            {str(self.fake_pytest): f"sha256:{digest}"},
            {self.resolved_pytest: digest},
            [{"path": str(self.fake_pytest), "sha256": digest}],
            [f"{self.fake_pytest}={digest}"],
            [digest],
        ):
            with self.subTest(witnessed=witnessed):
                config = self._config(
                    {
                        "deny_shadowed_program": True,
                        "witnessed_programs": witnessed,
                    }
                )
                self.assertIsNone(
                    self._run(
                        "pytest -q",
                        config=config,
                        path_value=self._path_with_fake_first(),
                    )
                )

    def test_wrong_pin_still_denies(self) -> None:
        config = self._config(
            {
                "deny_shadowed_program": True,
                "witnessed_programs": {str(self.fake_pytest): "0" * 64},
            }
        )
        denial = self._run(
            "pytest -q", config=config, path_value=self._path_with_fake_first()
        )
        self.assertTrue(denial and denial.get("deny"))
        self.assertEqual(denial["rule"], "deny_shadowed_program")

    def test_explicit_relative_and_absolute_paths_keep_existing_rules(self) -> None:
        config = self._config({"deny_shadowed_program": True})
        path = self._path_with_fake_first()
        for command in (
            "./pytest -q",
            str(self.fake_pytest) + " -q",
            "../checkout/bin/pytest -q",
        ):
            with self.subTest(command=command):
                self.assertIsNone(
                    self._run(command, config=config, path_value=path,
                              cwd=str(self.checkout))
                )

    def test_non_enumerable_program_forms_keep_existing_rules(self) -> None:
        config = self._config({"deny_shadowed_program": True})
        path = self._path_with_fake_first()
        for command in (
            "$CMD --version",
            "$(command -v pytest)",
            "`pytest`",
            "*.py",
        ):
            with self.subTest(command=command):
                self.assertIsNone(
                    self._run(command, config=config, path_value=path)
                )

    def test_venv_and_node_modules_bin_are_writable_trees(self) -> None:
        config = self._config({"deny_shadowed_program": True})
        for relative in (".venv/bin/pytest", "node_modules/.bin/pytest"):
            with self.subTest(relative=relative):
                root = self.work / relative.split("/")[0].replace(".", "dot")
                if root.exists():
                    shutil.rmtree(root)
                tool = root / relative.split("/", 1)[1]
                tool.parent.mkdir(parents=True)
                tool.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                tool.chmod(0o755)
                bin_dir = tool.parent
                denial = self._run(
                    "pytest -q",
                    config=config,
                    path_value=bin_dir.as_posix() + os.pathsep + os.environ.get("PATH", ""),
                )
                self.assertTrue(denial and denial.get("deny"), (relative, denial))
                self.assertEqual(denial["rule"], "deny_shadowed_program")
                self.assertEqual(denial["resolved_path"], os.path.realpath(str(tool)))

    def test_local_bin_is_a_writable_tree(self) -> None:
        home = self.work / "home"
        local_bin = home / ".local" / "bin"
        local_bin.mkdir(parents=True)
        tool = local_bin / "pytest"
        tool.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        tool.chmod(0o755)
        denial = self._run(
            "pytest -q",
            config=self._config({"deny_shadowed_program": True}),
            path_value=local_bin.as_posix() + os.pathsep + os.environ.get("PATH", ""),
            home=str(home),
        )
        self.assertTrue(denial and denial.get("deny"))
        self.assertEqual(denial["resolved_path"], os.path.realpath(str(tool)))

    def test_trusted_program_dirs_override_allows_outside_dir_program(self) -> None:
        trusted_bin = self.work / "trusted-bin"
        trusted_bin.mkdir()
        tool = trusted_bin / "mytool"
        tool.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        tool.chmod(0o755)
        path = trusted_bin.as_posix() + os.pathsep + os.environ.get("PATH", "")
        denial = self._run(
            "mytool",
            config=self._config({"deny_shadowed_program": True}),
            path_value=path,
        )
        self.assertTrue(denial and denial.get("deny"))
        self.assertIsNone(
            self._run(
                "mytool",
                config=self._config(
                    {
                        "deny_shadowed_program": True,
                        "trusted_program_dirs": [str(trusted_bin)],
                    }
                ),
                path_value=path,
            )
        )

    def test_enforce_resolved_path_reaches_tool_denied_trace(self) -> None:
        config = self._config({"deny_shadowed_program": True})
        path = self._path_with_fake_first()
        wrapper = self._guard_wrapper(config, path)
        run_trace = trace.RunTrace(self.org_root / "out", "run_shadow", "msg_shadow")
        hook_runner = hooks.HookRunner(
            {"tool.pre": [f"{sys.executable} {wrapper}"]}, run_trace
        )
        event = {
            "type": "tool.execution_start",
            "data": {
                "toolName": "shell",
                "toolCallId": "call_1",
                "arguments": {"command": "pytest -q"},
            },
        }
        denial = runner._tool_pre_guard(
            hook_runner,
            event,
            {},
            None,
            cwd=str(self.org_root),
            db_path=None,
            run_id="run_shadow",
        )
        self.assertIsNotNone(denial)
        assert denial is not None
        self.assertEqual(denial["rule"], "deny_shadowed_program")
        self.assertEqual(denial["resolved_path"], self.resolved_pytest)
        run_trace.record(runner._tool_denied_event(denial), 1)
        entries = trace.read_trace(self.org_root / "out", "run_shadow")
        denied = next(e for e in entries if e.get("step") == "tool.denied")
        self.assertEqual(denied["rule"], "deny_shadowed_program")
        self.assertEqual(denied["resolved_path"], self.resolved_pytest)
        raw = json.dumps(denied)
        self.assertNotIn(path, raw)

    def test_warning_resolved_path_reaches_guard_routed_trace(self) -> None:
        config = self._config({"deny_shadowed_program": "warning"})
        path = self._path_with_fake_first()
        wrapper = self._guard_wrapper(config, path)
        run_trace = trace.RunTrace(self.org_root / "out", "run_warn", "msg_warn")
        hook_runner = hooks.HookRunner(
            {"tool.pre": [f"{sys.executable} {wrapper}"]}, run_trace
        )
        event = {
            "type": "tool.execution_start",
            "data": {
                "toolName": "shell",
                "toolCallId": "call_2",
                "arguments": {"command": "pytest -q"},
            },
        }
        routes: list[dict] = []
        denial = runner._tool_pre_guard(
            hook_runner,
            event,
            {},
            None,
            cwd=str(self.org_root),
            db_path=None,
            run_id="run_warn",
            routed_out=routes,
        )
        self.assertIsNone(denial)
        self.assertEqual(len(routes), 1)
        self.assertEqual(routes[0]["rule"], "deny_shadowed_program")
        self.assertEqual(routes[0]["resolved_path"], self.resolved_pytest)
        run_trace.record(runner._guard_routed_event(routes[0]), 1)
        entries = trace.read_trace(self.org_root / "out", "run_warn")
        routed = next(e for e in entries if e.get("step") == "guard.routed")
        self.assertEqual(routed["rule"], "deny_shadowed_program")
        self.assertEqual(routed["resolved_path"], self.resolved_pytest)
        self.assertTrue(routed["warning"])
        self.assertFalse(any(e.get("step") == "tool.denied" for e in entries))
        self.assertNotIn(path, json.dumps(routed))

    def _guard_wrapper(self, config: str, path_value: str) -> Path:
        wrapper = self.work / "guard_hook.py"
        wrapper.write_text(
            "import os, subprocess, sys\n"
            f"env = dict(os.environ, AGENTS_ORG_ROOT={str(self.org_root)!r},"
            f" AGENTS_ORG_CONFIG={config!r}, PATH={path_value!r})\n"
            f"proc = subprocess.run([sys.executable, {str(GUARD)!r}],"
            " input=sys.stdin.read(), text=True, capture_output=True,"
            " env=env)\n"
            "sys.stdout.write(proc.stdout)\n"
            "sys.stderr.write(proc.stderr)\n"
            "sys.exit(proc.returncode)\n",
            encoding="utf-8",
        )
        return wrapper

    def test_config_load_rejects_bad_shadow_mode(self) -> None:
        source = ROOT / "system" / "config" / "org.json"
        config = json.loads(source.read_text(encoding="utf-8"))
        config.setdefault("tool_guards", {})["deny_shadowed_program"] = "maybe"
        path = self.work / "bad-org.json"
        path.write_text(json.dumps(config), encoding="utf-8")
        with self.assertRaisesRegex(ConfigError, "deny_shadowed_program"):
            Org.load(path)


if __name__ == "__main__":
    unittest.main()
