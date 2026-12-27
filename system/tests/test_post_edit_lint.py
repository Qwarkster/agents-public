"""Post-edit lint feedback (SI-091).

Run with:  python3 -m unittest system.tests.test_hooks system.tests.test_post_edit_lint -v
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import config, hooks, runner, trace  # noqa: E402


def _script(root: Path, name: str, body: str) -> Path:
    path = root / name
    path.write_text(body, encoding="utf-8")
    return path


def _write_org(root: Path, hooks_value) -> Path:
    path = root / "org.json"
    data = {
        "agents": {"main": {"role": "Chief of Staff"}},
        "projects": {},
        "schedules": [],
    }
    if hooks_value is not None:
        data["hooks"] = hooks_value
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _start(call_id: str = "c1", tool: str = "edit", path: str = "pkg/mod.py") -> dict:
    return {
        "type": "tool.execution_start",
        "data": {"toolCallId": call_id, "toolName": tool, "arguments": {"file_path": path}},
    }


def _complete(call_id: str = "c1", success: bool = True) -> dict:
    return {
        "type": "tool.execution_complete",
        "data": {"toolCallId": call_id, "success": success},
    }


class ConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_absent_knob_is_disabled(self) -> None:
        self.assertIsNone(config.Org.load(_write_org(self.root, {"tool.post": ["audit"]})).post_edit_lint)
        self.assertIsNone(config.Org.load(_write_org(self.root, None)).post_edit_lint)

    def test_knob_parses_command_and_max_lines(self) -> None:
        org = config.Org.load(
            _write_org(
                self.root,
                {"post_edit_lint": {"command": "ruff check", "max_lines": 5, "timeout": 2}},
            )
        )
        self.assertEqual(org.post_edit_lint, hooks.PostEditLint("ruff check", 5, 2.0))
        self.assertEqual(org.hooks, {})

    def test_bad_knob_is_a_config_error(self) -> None:
        for bad in ({"command": ""}, {"command": "x", "max_lines": 0}, {"command": "x", "timeout": 0}):
            with self.subTest(bad=bad), self.assertRaises(config.ConfigError):
                config.Org.load(_write_org(self.root, {"post_edit_lint": bad}))


class TargetTests(unittest.TestCase):
    def test_edit_and_write_on_source_files(self) -> None:
        self.assertEqual(
            hooks.edit_target("edit", {"file_path": "a/b.py"}),
            {"path": "a/b.py", "operation": "edit"},
        )
        self.assertEqual(
            hooks.edit_target("create", {"path": "a/b.ts"}),
            {"path": "a/b.ts", "operation": "write"},
        )

    def test_non_edit_tool_and_non_source_path_are_ignored(self) -> None:
        self.assertIsNone(hooks.edit_target("bash", {"file_path": "a/b.py"}))
        self.assertIsNone(hooks.edit_target("edit", {"file_path": "notes/readme.md"}))
        self.assertIsNone(hooks.edit_target("edit", {"file_path": "node_modules/x/index.js"}))
        self.assertIsNone(hooks.edit_target("apply_patch", None))


class FeedbackTests(unittest.TestCase):
    def test_caps_lines_and_marks_truncation(self) -> None:
        result = {"status": "ok", "stdout": "\n".join(f"line {n}" for n in range(50))}
        lines = hooks.lint_feedback([result])
        self.assertEqual(len(lines), 21)
        self.assertEqual(lines[0], "line 0")
        self.assertIn("truncated at 20 lines", lines[-1])

    def test_sanitises_ansi_and_control_characters(self) -> None:
        result = {"status": "ok", "stdout": "\x1b[31merror\x1b[0m: bad\x00byte\r\nsecond"}
        lines = hooks.lint_feedback([result])
        self.assertEqual(lines, ["error: badbyte", "second"])

    def test_non_ok_results_never_reach_the_prompt(self) -> None:
        for status in ("error", "timeout"):
            with self.subTest(status=status):
                self.assertEqual(hooks.lint_feedback([{"status": status, "stdout": "boom"}]), [])

    def test_total_byte_cap(self) -> None:
        result = {"status": "ok", "stdout": "\n".join("x" * 399 for _ in range(200))}
        lines = hooks.lint_feedback([result], max_lines=200)
        self.assertLess(sum(len(line) + 1 for line in lines), hooks.FEEDBACK_TOTAL_LIMIT + 100)


class WiringTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.trace = trace.RunTrace(self.root / "runtime", "run_lint", "msg_lint")
        self.events = self.root / "events.jsonl"

    def _lint(self, body: str, **kwargs) -> hooks.PostEditLint:
        script = _script(self.root, f"lint_{abs(hash(body))}.py", body)
        return hooks.PostEditLint(
            command=f"{sys.executable} {script} {self.events}", **kwargs
        )

    def _feedback(self, lint, start: dict, done: dict):
        hook_runner = hooks.HookRunner({}, self.trace, post_edit_lint=lint)
        pending: dict[str, dict] = {}
        hooks.remember_edit_target(start, {}, pending)
        return runner._post_edit_feedback(
            hook_runner, done, {}, None, pending, cwd=str(self.root), db_path=None, run_id="run_lint"
        )

    def test_disabled_knob_spawns_nothing(self) -> None:
        with mock.patch.object(hooks.subprocess, "Popen") as popen:
            feedback = self._feedback(None, _start(), _complete())
        self.assertIsNone(feedback)
        popen.assert_not_called()
        self.assertEqual(trace.read_trace(self.root / "runtime", "run_lint"), [])

    def test_edit_on_source_returns_capped_feedback(self) -> None:
        lint = self._lint(
            "import sys\n"
            "open(sys.argv[1], 'w', encoding='utf-8').write(sys.stdin.read())\n"
            "print('\\n'.join('diag %d' % n for n in range(40)))\n"
        )
        feedback = self._feedback(lint, _start(path="pkg/mod.py"), _complete())
        self.assertIsNotNone(feedback)
        self.assertEqual(feedback["type"], "session.warning")
        message = feedback["data"]["message"]
        self.assertIn("pkg/mod.py", message)
        self.assertEqual(message.count("diag "), 20)
        self.assertIn("truncated", message)
        payload = json.loads(self.events.read_text(encoding="utf-8"))
        self.assertEqual(payload["path"], "pkg/mod.py")
        self.assertEqual(payload["operation"], "edit")
        self.assertEqual(payload["event"], "tool.post.lint")
        steps = [entry["step"] for entry in trace.read_trace(self.root / "runtime", "run_lint")]
        self.assertIn("hook.tool.post.lint", steps)

    def test_in_band_lint_feedback_queues_notice_file(self) -> None:
        lint = self._lint("print('diag one')\n")
        hook_runner = hooks.HookRunner({}, self.trace, post_edit_lint=lint)
        pending: dict[str, dict] = {}
        hooks.remember_edit_target(_start(path="pkg/mod.py"), {}, pending)
        notice_dir = self.root / "out" / "notices"
        feedback = runner._post_edit_feedback(
            hook_runner,
            _complete(),
            {},
            None,
            pending,
            cwd=str(self.root),
            db_path=None,
            run_id="run_lint",
            notice_dir=notice_dir,
            delivery="steer",
        )
        self.assertIsNotNone(feedback)
        self.assertEqual(feedback["data"]["delivery"], "steer")
        files = list(notice_dir.glob("*.json"))
        self.assertEqual(len(files), 1)
        doc = json.loads(files[0].read_text(encoding="utf-8"))
        self.assertEqual(doc["actor"], "post_edit_lint")
        self.assertIn("pkg/mod.py", doc["text"])

    def test_read_only_tool_spawns_nothing(self) -> None:
        lint = self._lint("print('never')\n")
        with mock.patch.object(hooks.subprocess, "Popen") as popen:
            feedback = self._feedback(
                lint, _start(tool="bash", path="pkg/mod.py"), _complete()
            )
        self.assertIsNone(feedback)
        popen.assert_not_called()

    def test_linter_crash_and_timeout_are_silent(self) -> None:
        crash = self._lint("print('boom')\nraise SystemExit(3)\n")
        self.assertIsNone(self._feedback(crash, _start(), _complete()))
        slow = self._lint("import time\ntime.sleep(2)\nprint('late')\n", timeout=0.2)
        self.assertIsNone(self._feedback(slow, _start(), _complete()))
        statuses = [entry["status"] for entry in trace.read_trace(self.root / "runtime", "run_lint")]
        self.assertEqual(statuses, ["error", "timeout"])


if __name__ == "__main__":
    unittest.main()
