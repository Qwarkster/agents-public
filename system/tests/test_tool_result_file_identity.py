"""SI-180: file-identity re-read stub across view/sed/cat in one run.

Run with:  python3 -m unittest system.tests.test_tool_result_file_identity -v
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import context_budget  # noqa: E402
from agentsctl.context_budget import ContextBudget  # noqa: E402


def _start(call_id: str, tool: str, arguments: dict) -> dict:
    return {
        "type": "tool.execution_start",
        "data": {"toolCallId": call_id, "toolName": tool, "arguments": arguments},
    }


def _complete(call_id: str, content: str) -> dict:
    return {
        "type": "tool.execution_complete",
        "data": {"toolCallId": call_id, "result": {"content": content}},
    }


def _feed(budget: ContextBudget, events: list[dict]) -> tuple[dict | None, dict]:
    names: dict[str, str] = {}
    digests: dict[str, str] = {}
    verbs: dict[str, str] = {}
    commands: dict[str, str] = {}
    paths: dict[str, str] = {}
    arg_values: dict[str, object] = {}
    audit = None
    for event in events:
        context_budget.remember_tool(
            event, names, digests, verbs, commands, paths, arg_values
        )
        audit = context_budget.truncate_tool_event(
            event, budget, names, digests, verbs, commands, paths, arg_values
        )
    return audit, events[-1]


class FileIdentityTests(unittest.TestCase):
    def _fixture(self, directory: str, name: str = "fixture.py") -> tuple[str, str]:
        path = os.path.join(directory, name)
        text = "".join(
            f"{i:04d}: fixture source line {'x' * 30}\n" for i in range(1, 41)
        )
        Path(path).write_text(text)
        return path, text

    def _budget(self, tmp: str) -> ContextBudget:
        return ContextBudget(0, per_tool_limit=0, per_turn_limit=0, spill_dir=tmp)

    def test_view_then_sed_on_unchanged_file_is_stubbed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path, text = self._fixture(tmp)
            lines = text.splitlines(keepends=True)
            range_text = "".join(lines[10:20])
            budget = self._budget(tmp)
            first, first_omitted = budget.feed(
                text,
                tool="view",
                call_id="c1",
                path=path,
                args={"path": path},
            )
            self.assertEqual(first, text)
            self.assertEqual(first_omitted, 0)
            second, omitted = budget.feed(
                range_text,
                tool="bash",
                call_id="c2",
                path=path,
                args={"command": f"sed -n '11,20p' {path}"},
            )
            self.assertEqual(
                second,
                "[same file as call 1, unchanged; lines 11-20]",
            )
            self.assertEqual(omitted, len(range_text.encode("utf-8")))
            stats = budget.stats()
            self.assertEqual(stats["file_identity_stubs"], 1)
            self.assertEqual(stats["deduped_bytes"], 0)

    def test_view_then_cat_on_unchanged_file_is_stubbed_via_events(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path, text = self._fixture(tmp)
            budget = self._budget(tmp)
            audit, _ = _feed(
                budget,
                [
                    _start("c1", "view", {"path": path}),
                    _complete("c1", text),
                ],
            )
            self.assertIsNone(audit)
            audit, event = _feed(
                budget,
                [
                    _start("c2", "bash", {"command": f"cat {path}"}),
                    _complete("c2", text),
                ],
            )
            self.assertIsNotNone(audit)
            self.assertEqual(
                event["data"]["result"]["content"],
                "[same file as call 1, unchanged; lines 1-40]",
            )

    def test_view_reread_with_explicit_view_range_reports_true_lines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path, text = self._fixture(tmp)
            lines = text.splitlines(keepends=True)
            range_text = "".join(lines[10:20])
            budget = self._budget(tmp)
            audit, _ = _feed(
                budget,
                [
                    _start("c1", "view", {"path": path}),
                    _complete("c1", text),
                ],
            )
            self.assertIsNone(audit)
            audit, event = _feed(
                budget,
                [
                    _start(
                        "c2", "view", {"path": path, "view_range": [11, 20]}
                    ),
                    _complete("c2", range_text),
                ],
            )
            self.assertIsNotNone(audit)
            self.assertEqual(
                event["data"]["result"]["content"],
                "[same file as call 1, unchanged; lines 11-20]",
            )

    def test_view_range_clamps_to_returned_lines_not_slice_length(self) -> None:
        range_text = "".join(f"line {i}\n" for i in range(31, 41))
        self.assertEqual(
            context_budget.read_line_range(
                "view", {"view_range": [31, 60]}, range_text
            ),
            (31, 40),
        )

    def test_changing_one_byte_disables_the_stub(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path, text = self._fixture(tmp)
            budget = self._budget(tmp)
            budget.feed(
                text,
                tool="view",
                call_id="c1",
                path=path,
                args={"path": path},
            )
            changed = text.replace("0001:", "0001!", 1)
            self.assertEqual(len(changed), len(text))
            Path(path).write_text(changed)
            second, omitted = budget.feed(
                changed.replace("0002:", "0002!"),
                tool="view",
                call_id="c2",
                path=path,
                args={"path": path},
            )
            self.assertNotIn("same file", second)
            self.assertIn("0002!", second)
            self.assertEqual(omitted, 0)
            self.assertEqual(budget.file_identity_stubs, 0)

    def test_changing_mtime_disables_the_stub(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path, text = self._fixture(tmp)
            budget = self._budget(tmp)
            budget.feed(
                text,
                tool="view",
                call_id="c1",
                path=path,
                args={"path": path},
            )
            info = os.stat(path)
            os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000))
            second, omitted = budget.feed(
                text,
                tool="view",
                call_id="c2",
                path=path,
                args={"path": path},
            )
            self.assertEqual(second, text)
            self.assertEqual(omitted, 0)
            self.assertEqual(budget.file_identity_stubs, 0)

    def test_different_file_is_unaffected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            one, text = self._fixture(tmp, "one.py")
            two, _ = self._fixture(tmp, "two.py")
            budget = self._budget(tmp)
            budget.feed(
                text,
                tool="view",
                call_id="c1",
                path=one,
                args={"path": one},
            )
            second, omitted = budget.feed(
                text,
                tool="bash",
                call_id="c2",
                path=two,
                args={"command": f"cat {two}"},
            )
            self.assertEqual(second, text)
            self.assertEqual(omitted, 0)
            self.assertEqual(budget.file_identity_stubs, 0)

    def test_file_identity_is_isolated_between_runs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path, text = self._fixture(tmp)
            first_run = self._budget(tmp)
            first_run.feed(
                text,
                tool="view",
                call_id="c1",
                path=path,
                args={"path": path},
            )
            second_run = self._budget(tmp)
            second, omitted = second_run.feed(
                text,
                tool="bash",
                call_id="c1",
                path=path,
                args={"command": f"cat {path}"},
            )
            self.assertEqual(second, text)
            self.assertEqual(omitted, 0)
            self.assertEqual(second_run.file_identity_stubs, 0)


if __name__ == "__main__":
    unittest.main()
