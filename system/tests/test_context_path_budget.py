"""SI-174: per-path read budget across view/sed/grep/cat in one run.

Run with:  python3 -m unittest system.tests.test_context_path_budget -v
"""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import context_budget, metrics  # noqa: E402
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


class PathBudgetTests(unittest.TestCase):
    def _text(self) -> str:
        lines = [f"line {i:04d} " + "x" * 44 for i in range(600)]
        text = "\n".join(lines) + "\n"
        self.assertGreater(len(text.encode("utf-8")), 20_000)
        return text

    def _budget(self, tmp: str) -> ContextBudget:
        # No per-call/run ceilings: only the SI-174 per-path cap applies.
        return ContextBudget(0, per_tool_limit=0, per_turn_limit=0, spill_dir=tmp)

    def test_path_bytes_stop_at_16kb_and_stub_names_unread(self) -> None:
        path = "/tmp/si174-big.py"
        text = self._text()
        lines = text.splitlines(keepends=True)
        with tempfile.TemporaryDirectory() as tmp:
            budget = self._budget(tmp)
            first, omitted = budget.feed(
                text,
                tool="view",
                call_id="c1",
                path=path,
                args={"path": path, "view_range": [1, 350]},
            )
            self.assertEqual(first, text)
            self.assertEqual(omitted, 0)
            # Other paths must not spend this path's budget; dedupe is a
            # separate SI-036 rule, so change one byte to avoid it.
            other, other_omitted = budget.feed(
                text.replace("line 0000", "line 0000!"),
                tool="view",
                call_id="c-other",
                path="/tmp/si174-other.py",
                args={"path": "/tmp/si174-other.py"},
            )
            self.assertEqual(other_omitted, 0)
            self.assertIn("line 0599", other)
            mid = "".join(lines[200:450])
            second, omitted = budget.feed(
                mid,
                tool="bash",
                call_id="c2",
                path=path,
                args={"command": f"sed -n '201,450p' {path}"},
            )
            self.assertIn("same path as call 1", second)
            self.assertEqual(omitted, len(mid.encode("utf-8")))
            self.assertTrue(second.startswith("\n[same path as call "))
            self.assertTrue(second.endswith("]") or ".log" in second)
            tail = "".join(lines[500:])
            third, omitted = budget.feed(
                tail,
                tool="bash",
                call_id="c3",
                path=path,
                args={"command": f"sed -n '501,600p' {path}"},
            )
            self.assertIn("same path as call 1, 3", third)
            self.assertIn("full ", third)
            spill = Path(third.split("full ", 1)[1].split("]", 1)[0])
            self.assertIn("unread ", third)
            self.assertTrue(spill.is_file())
            self.assertEqual(spill.read_text(), tail)
            self.assertEqual(
                budget.path_omitted_bytes,
                len(mid.encode("utf-8")) + len(tail.encode("utf-8")),
            )
            stats = budget.stats()
            self.assertEqual(stats["path_omitted_bytes"], budget.path_omitted_bytes)
            bucket = stats["by_path"][path]
            self.assertEqual(bucket["stubs"], 2)
            self.assertGreaterEqual(bucket["admitted_bytes"], 16_000)
            # the unread range names the lines the stubbed read did not see
            combined = second + third
            self.assertIn("unread lines", combined)

    def test_distinct_paths_are_unaffected(self) -> None:
        text = self._text()
        with tempfile.TemporaryDirectory() as tmp:
            budget = self._budget(tmp)
            one, _ = budget.feed(
                text,
                tool="view",
                call_id="c1",
                path="/tmp/one.py",
                args={"path": "/tmp/one.py"},
            )
            two, omitted = budget.feed(
                text.replace("line 0000", "line 9999"),
                tool="view",
                call_id="c2",
                path="/tmp/two.py",
                args={"path": "/tmp/two.py"},
            )
            self.assertEqual(one, text)
            self.assertIn("line 0599", two)
            self.assertNotIn("same path", two)
            self.assertEqual(omitted, 0)
            self.assertEqual(budget.path_omitted_bytes, 0)
            self.assertEqual(len(budget.stats()["by_path"]), 2)

    def test_sed_then_grep_share_one_path_budget(self) -> None:
        text = self._text()
        with tempfile.TemporaryDirectory() as tmp:
            budget = self._budget(tmp)
            budget.feed(
                text[:20_000],
                tool="bash",
                call_id="c1",
                args={"command": "sed -n '1,200p' /tmp/shared.py"},
            )
            audit, event = _feed(
                budget,
                [
                    _start("c2", "bash", {"command": "grep -n x /tmp/shared.py"}),
                    _complete("c2", text),
                ],
            )
            self.assertIsNotNone(audit)
            self.assertEqual(audit["data"]["path"], "/tmp/shared.py")
            self.assertIn("same path as call 1", event["data"]["result"]["content"])

    def test_path_limit_is_configurable_and_zero_disables(self) -> None:
        settings = types.SimpleNamespace(
            context_max_bytes=512_000,
            context_max_bytes_per_tool=20_000,
        )
        agent = types.SimpleNamespace(
            context_max_bytes_per_tool=None,
            context_max_bytes_by_verb=None,
            context_max_bytes_per_path=None,
        )
        configured = context_budget.budget_for(
            settings, agent, {"context_max_bytes_per_path": 1_000}
        )
        self.assertEqual(configured.path_limit, 1_000)
        disabled = context_budget.budget_for(
            settings, agent, {"context_max_bytes_per_path": 0}
        )
        self.assertEqual(disabled.path_limit, 0)
        default = context_budget.budget_for(settings, agent, {})
        self.assertEqual(default.path_limit, context_budget.DEFAULT_PATH_BYTES)


class PathBudgetReportTests(unittest.TestCase):
    def _db(self) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE runs (id TEXT PRIMARY KEY, message_id TEXT, agent TEXT,"
            " project TEXT, status TEXT, started_at TEXT, ended_at TEXT,"
            " tokens_json TEXT, credits REAL, error TEXT)"
        )
        conn.execute(
            "CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT,"
            " seq INTEGER, ts TEXT, type TEXT, agent_id TEXT, payload TEXT)"
        )
        return conn

    def test_context_report_shows_path_omitted_bytes(self) -> None:
        conn = self._db()
        conn.execute(
            "INSERT INTO runs (id, agent, status, started_at, tokens_json)"
            " VALUES ('run_a', 'ops', 'completed', '2026-12-17T00:00:00Z', ?)",
            (
                json.dumps(
                    {
                        "context": {
                            "truncations": 1,
                            "path_omitted_bytes": 21_000,
                            "by_path": {"/tmp/one.py": {"stubs": 1}},
                        }
                    }
                ),
            ),
        )
        conn.execute(
            "INSERT INTO events (run_id, seq, ts, type, payload) VALUES"
            " ('run_a', 1, '2026-12-17T00:00:01Z', 'context.truncated', ?)",
            (
                json.dumps(
                    {
                        "type": "context.truncated",
                        "data": {
                            "tool": "bash",
                            "verb": "bash sed -n",
                            "verb_limit": 4_000,
                            "bytes": 21_000,
                            "kept_this_call": 100,
                            "omitted_bytes": 21_000,
                            "path": "/tmp/one.py",
                            "path_omitted_bytes": 21_000,
                        },
                    }
                ),
            ),
        )
        data = metrics.context_report(conn, last=20)
        self.assertEqual(data["totals"]["path_omitted_bytes"], 21_000)
        self.assertEqual(data["runs"][0]["path_omitted_bytes"], 21_000)
        self.assertEqual(data["runs"][0]["events"][0]["path_omitted_bytes"], 21_000)
        rendered = metrics.render_context_report(data)
        self.assertIn("path_omitted_bytes=21000", rendered)
        self.assertIn("path_omitted=21000", rendered)


if __name__ == "__main__":
    unittest.main()
