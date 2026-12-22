"""SI-178: tool-result normalizer for footers and repeated lines.

A result is normalized before budgeting/injection: harness footers
(``[cost: ...]`` and the shell completion line) are stripped and identical
repeated lines >=20 chars collapse to one line plus a
``[collapsed N repeated lines]`` note. The exact original bytes are spilled,
short repeats and non-footer text stay unchanged, and metrics report
``normalized_bytes``.

Run with:  python3 -m unittest system.tests.test_tool_result_normalizer -v
"""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import context_budget, metrics  # noqa: E402
from agentsctl.context_budget import ContextBudget  # noqa: E402


def _complete(call_id: str, content: str) -> dict:
    return {
        "type": "tool.execution_complete",
        "data": {"toolCallId": call_id, "result": {"content": content}},
    }


class ResultNormalizerTests(unittest.TestCase):
    def _budget(self, tmp: str) -> ContextBudget:
        return ContextBudget(0, per_tool_limit=20_000, spill_dir=tmp)

    def test_footer_and_twenty_repeated_lines_are_normalized_and_spilled(self) -> None:
        repeated = "repeated output line that is long enough"
        original = (
            "header line\n"
            + repeated
            + "\n"
            + "\n".join([repeated] * 19)
            + "\n\n[cost: 0% used · $1.50 left]\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            budget = self._budget(tmp)
            event = _complete("c1", original)
            audit = context_budget.truncate_tool_event(event, budget, {})
            kept = event["data"]["result"]["content"]
            self.assertEqual(1, kept.count(repeated))
            self.assertIn("[collapsed 19 repeated lines]", kept)
            self.assertNotIn("[cost:", kept)
            self.assertGreater(budget.normalized_bytes, 0)
            self.assertEqual(1, budget.normalized_calls)
            self.assertEqual(budget.normalized_bytes, budget.stats()["normalized_bytes"])
            self.assertIsNotNone(audit)
            self.assertEqual(
                budget.normalized_bytes, audit["data"]["normalized_bytes"]
            )
            self.assertTrue(budget.spill_files)
            spill = Path(budget.spill_files[-1])
            self.assertTrue(spill.is_file())
            self.assertEqual(original.encode("utf-8"), spill.read_bytes())

    def test_shell_completion_footer_is_stripped(self) -> None:
        original = (
            "body output\n"
            "<shellId: 42 completed with exit code 0>\n\n"
            "[cost: 0% used · $1.50 left]\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            budget = self._budget(tmp)
            kept, _omitted = budget.feed(original, tool="bash")
            self.assertEqual("body output\n", kept)
            self.assertGreater(budget.normalized_bytes, 0)
            self.assertEqual(
                original.encode("utf-8"),
                Path(budget.spill_files[-1]).read_bytes(),
            )

    def test_short_repeats_and_non_footer_text_are_unchanged(self) -> None:
        short = "abc"
        text = (
            "ordinary text\n"
            + "\n".join([short] * 20)
            + "\n[cost is mentioned in prose]\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            budget = self._budget(tmp)
            kept, omitted = budget.feed(text, tool="bash")
            self.assertEqual(text, kept)
            self.assertEqual(0, omitted)
            self.assertEqual(0, budget.normalized_bytes)
            self.assertEqual(0, budget.normalized_calls)
            self.assertEqual([], budget.spill_files)

    def test_two_long_repeats_that_would_grow_are_unchanged(self) -> None:
        line = "twenty-characters-xx"
        text = f"top\n{line}\n{line}\n"
        with tempfile.TemporaryDirectory() as tmp:
            budget = self._budget(tmp)
            kept, _omitted = budget.feed(text, tool="bash")
            self.assertEqual(text, kept)
            self.assertEqual(0, budget.normalized_bytes)


class ResultNormalizerMetricsTests(unittest.TestCase):
    def _conn(self) -> sqlite3.Connection:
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

    def test_metrics_report_normalized_bytes(self) -> None:
        conn = self._conn()
        conn.execute(
            "INSERT INTO runs (id, agent, status, started_at, tokens_json)"
            " VALUES ('run_n', 'ops', 'completed', '2026-12-16T00:00:00Z', ?)",
            (
                json.dumps(
                    {
                        "context": {
                            "normalized_bytes": 1_234,
                            "normalized_calls": 2,
                            "by_tool": {},
                            "by_verb": {},
                        }
                    }
                ),
            ),
        )
        conn.execute(
            "INSERT INTO events (run_id, seq, ts, type, payload)"
            " VALUES ('run_n', 1, '2026-12-16T00:00:01Z', 'context.truncated', ?)",
            (
                json.dumps(
                    {
                        "data": {
                            "tool": "bash",
                            "verb": "bash",
                            "normalized_bytes": 1_234,
                            "bytes": 2_000,
                            "kept_this_call": 766,
                            "omitted_bytes": 0,
                            "evicted_bytes": 0,
                            "deduped": False,
                            "delta_repeat": False,
                        }
                    }
                ),
            ),
        )
        data = metrics.context_report(conn, last=20)
        self.assertEqual(1_234, data["totals"]["normalized_bytes"])
        self.assertEqual(1_234, data["runs"][0]["normalized_bytes"])
        self.assertEqual(1_234, data["runs"][0]["events"][0]["normalized_bytes"])
        rendered = metrics.render_context_report(data)
        self.assertIn("normalized_bytes=1234", rendered)


if __name__ == "__main__":
    unittest.main()
