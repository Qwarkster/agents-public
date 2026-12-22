"""SI-175: delta-only repeated command output.

A fixture runs `git status` twice with one changed line: the second result is a
delta (`+1 -1` plus the changed lines) and a spill pointer, not the full 10 KB.
The unchanged case still says unchanged; `--full-output` restores the full result.

Run with:  python3 -m unittest system.tests.test_tool_result_delta -v
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import cli, context_budget, runner  # noqa: E402
from agentsctl.config import AgentConfig, Settings  # noqa: E402
from agentsctl.context_budget import ContextBudget  # noqa: E402
import types  # noqa: E402


def _start(call_id: str, command: str, tool: str = "bash") -> dict:
    return {
        "type": "tool.execution_start",
        "data": {
            "toolCallId": call_id,
            "toolName": tool,
            "arguments": {"command": command},
        },
    }


def _complete(call_id: str, content: str) -> dict:
    return {
        "type": "tool.execution_complete",
        "data": {"toolCallId": call_id, "result": {"content": content}},
    }


def _status(lines: list[str]) -> str:
    return "On branch main\n" + "\n".join(lines) + "\n"


_COMMAND = "git  status"
_FIRST_LINES = [f"line {index:03d} " + "x" * 40 for index in range(180)]
_SECOND_LINES = list(_FIRST_LINES)
_SECOND_LINES[90] = "line 090 changed " + "y" * 40


def _feed(budget: ContextBudget, events: list[dict]) -> list[dict | None]:
    names: dict[str, str] = {}
    digests: dict[str, str] = {}
    verbs: dict[str, str] = {}
    commands: dict[str, str] = {}
    audits = []
    for event in events:
        context_budget.remember_tool(event, names, digests, verbs, commands)
        audits.append(
            context_budget.truncate_tool_event(
                event, budget, names, digests, verbs, commands
            )
        )
    return audits


def _spill_path(text: str) -> Path:
    prefix = " at "
    start = text.rindex(prefix) + len(prefix)
    end = text.index("]", start)
    return Path(text[start:end])


class ToolResultDeltaTests(unittest.TestCase):
    def _budget(self, tmp: str, **kwargs) -> ContextBudget:
        return ContextBudget(0, per_tool_limit=20_000, spill_dir=tmp, **kwargs)

    def test_changed_repeat_is_a_delta_not_the_full_ten_kb(self) -> None:
        first_text = _status(_FIRST_LINES)
        second_text = _status(_SECOND_LINES)
        self.assertGreater(len(first_text), 8_000)
        with tempfile.TemporaryDirectory() as tmp:
            budget = self._budget(tmp)
            first = _complete("c1", first_text)
            second = _complete("c2", second_text)
            events = [_start("c1", _COMMAND), first, _start("c2", _COMMAND), second]
            audits = _feed(budget, events)
            self.assertIsNone(audits[1])
            self.assertEqual(first_text, first["data"]["result"]["content"])
            kept = second["data"]["result"]["content"]
            self.assertIn("[delta vs call 1: +1 -1 (1 changed line(s), 180 unchanged)]", kept)
            self.assertIn("+line 090 changed " + "y" * 40, kept)
            self.assertNotIn("line 000 ", kept)
            self.assertNotIn("line 001 ", kept)
            self.assertLess(len(kept.encode("utf-8")), 500)
            self.assertEqual(1, budget.delta_repeats)
            self.assertGreater(budget.delta_saved_bytes, 7_000)
            self.assertGreater(audits[3]["data"]["delta_saved_bytes"], 7_000)
            self.assertIn("full result", kept)
            path = _spill_path(kept)
            self.assertTrue(path.is_file())
            self.assertEqual(second_text.encode("utf-8"), path.read_bytes())

    def test_unchanged_repeat_still_says_unchanged(self) -> None:
        text = _status(_FIRST_LINES)
        with tempfile.TemporaryDirectory() as tmp:
            budget = self._budget(tmp)
            first = _complete("c1", text)
            second = _complete("c2", text)
            _feed(
                budget,
                [_start("c1", _COMMAND), first, _start("c2", _COMMAND), second],
            )
            self.assertEqual(
                "[same output as call 1, unchanged]",
                second["data"]["result"]["content"],
            )
            self.assertEqual(1, budget.duplicates)
            self.assertEqual(0, budget.delta_repeats)

    def test_whitespace_variant_of_the_same_command_is_normalized(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            budget = self._budget(tmp)
            first = _complete("c1", _status(_FIRST_LINES))
            second = _complete("c2", _status(_SECOND_LINES))
            _feed(
                budget,
                [
                    _start("c1", "git status"),
                    first,
                    _start("c2", "git   status"),
                    second,
                ],
            )
            self.assertIn("[delta vs call 1:", second["data"]["result"]["content"])

    def test_different_command_is_not_a_delta(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            budget = self._budget(tmp)
            first = _complete("c1", _status(_FIRST_LINES))
            second = _complete("c2", _status(_SECOND_LINES))
            _feed(
                budget,
                [
                    _start("c1", "git status"),
                    first,
                    _start("c2", "git diff"),
                    second,
                ],
            )
            self.assertEqual(
                _status(_SECOND_LINES), second["data"]["result"]["content"]
            )
            self.assertEqual(0, budget.delta_repeats)

    def test_full_output_escape_skips_the_delta(self) -> None:
        second_text = _status(_SECOND_LINES)
        with tempfile.TemporaryDirectory() as tmp:
            budget = self._budget(tmp, full_output=True)
            first = _complete("c1", _status(_FIRST_LINES))
            second = _complete("c2", second_text)
            _feed(
                budget,
                [_start("c1", _COMMAND), first, _start("c2", _COMMAND), second],
            )
            self.assertEqual(second_text, second["data"]["result"]["content"])
            self.assertEqual(0, budget.delta_repeats)
            self.assertEqual([], budget.spill_files)

    def test_per_call_full_output_argument_skips_the_delta(self) -> None:
        second_text = _status(_SECOND_LINES)
        with tempfile.TemporaryDirectory() as tmp:
            budget = self._budget(tmp)
            budget.feed(_status(_FIRST_LINES), tool="bash", command=_COMMAND)
            kept, _omitted = budget.feed(
                second_text, tool="bash", command=_COMMAND, full_output=True
            )
            self.assertEqual(second_text, kept)
            self.assertEqual(0, budget.delta_repeats)

    def test_delta_walks_from_the_latest_result(self) -> None:
        third_lines = list(_SECOND_LINES)
        third_lines[90] = _FIRST_LINES[90]
        third_lines[7] = "line 007 changed again " + "z" * 20
        with tempfile.TemporaryDirectory() as tmp:
            budget = self._budget(tmp)
            third = _complete("c3", _status(third_lines))
            _feed(
                budget,
                [
                    _start("c1", _COMMAND),
                    _complete("c1", _status(_FIRST_LINES)),
                    _start("c2", _COMMAND),
                    _complete("c2", _status(_SECOND_LINES)),
                    _start("c3", _COMMAND),
                    third,
                ],
            )
            kept = third["data"]["result"]["content"]
            self.assertIn("[delta vs call 2: +2 -2 (2 changed line(s), 179 unchanged)]", kept)
            self.assertIn("+line 007 changed again ", kept)
            self.assertEqual(2, budget.delta_repeats)

    def test_budget_for_reads_full_output_env(self) -> None:
        settings = types.SimpleNamespace(
            context_max_bytes=512_000,
            context_max_bytes_per_tool=20_000,
            context_max_bytes_per_turn=8_000,
            context_evict_oldest=True,
            context_full_output=False,
        )
        agent = types.SimpleNamespace(context_max_bytes_per_tool=None)
        self.assertFalse(context_budget.budget_for(settings, agent).full_output)
        settings.context_full_output = True
        self.assertTrue(context_budget.budget_for(settings, agent).full_output)
        with tempfile.TemporaryDirectory() as tmp:
            env_settings = Settings(
                home=Path(tmp), file_env={}, env={"AGENTS_CONTEXT_FULL_OUTPUT": "1"}
            )
            self.assertTrue(env_settings.context_full_output)


class FullOutputEscapeCliTests(unittest.TestCase):
    def _parse(self, argv: list[str]):
        parser = cli.build_parser()
        return parser.parse_args(argv)

    def test_tick_and_daemon_accept_full_output(self) -> None:
        self.assertTrue(self._parse(["tick", "--full-output"]).full_output)
        self.assertTrue(self._parse(["daemon", "--full-output"]).full_output)
        self.assertFalse(self._parse(["tick"]).full_output)

    def test_flag_sets_the_settings_escape(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            args = self._parse(["--home", tmp, "tick", "--full-output"])
            settings = cli._settings(args)
            self.assertTrue(settings.context_full_output)
            plain = cli._settings(self._parse(["--home", tmp, "tick"]))
            self.assertFalse(plain.context_full_output)
            with mock.patch.dict(os.environ, {}, clear=False):
                runner_env = runner.run_env(
                    settings, AgentConfig(name="ops", role="engineer"), Path(tmp)
                )
            self.assertNotIn("AGENTS_CONTEXT_FULL_OUTPUT", runner_env)


if __name__ == "__main__":
    unittest.main()
