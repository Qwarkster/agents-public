"""SI-184: per-tool and per-verb tool-result telemetry.

Covers the runner budget counters, metrics snapshot aggregation and the
``context report --by-tool`` top-10 view.
"""

from __future__ import annotations

import io
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import cli, context_budget, metrics  # noqa: E402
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


def _feed(budget: ContextBudget, events: list[dict]) -> None:
    names: dict[str, str] = {}
    digests: dict[str, str] = {}
    verbs: dict[str, str] = {}
    for event in events:
        context_budget.remember_tool(event, names, digests, verbs)
        context_budget.truncate_tool_event(event, budget, names, digests, verbs)


class ToolOutputTelemetryTests(unittest.TestCase):
    def test_bash_and_view_are_reported_by_tool_and_bash_sed_n_by_verb(self) -> None:
        budget = ContextBudget(0, per_tool_limit=200)
        bash_text = "line of output\n" * 80
        view_text = json.dumps({"items": [1, 2, 3, 4, 5]})
        _feed(
            budget,
            [
                _start("c1", "bash", {"command": "sed -n '1,200p' big.log"}),
                _complete("c1", bash_text),
                _start("c2", "view", {"path": "config.json"}),
                _complete("c2", view_text),
            ],
        )
        stats = budget.stats()
        by_tool = stats["by_tool"]
        by_verb = stats["by_verb"]

        self.assertEqual(set(by_tool), {"bash", "view"})
        self.assertEqual(by_tool["bash"]["calls"], 1)
        self.assertEqual(by_tool["view"]["calls"], 1)
        self.assertIn("bash sed -n", by_verb)
        self.assertEqual(by_verb["bash sed -n"]["calls"], 1)
        self.assertEqual(by_verb["view"]["calls"], 1)
        self.assertEqual(sum(item["bytes"] for item in by_tool.values()), stats["kept_bytes"])
        self.assertEqual(sum(item["bytes"] for item in by_verb.values()), stats["kept_bytes"])
        self.assertEqual(by_tool["bash"]["truncations"], 1)
        self.assertGreater(by_tool["view"]["json_share"], 0.0)
        self.assertEqual(by_tool["view"]["json_bytes"], by_tool["view"]["bytes"])
        self.assertEqual(by_tool["bash"]["deduped_bytes"], by_tool["bash"]["dup_bytes"])

    def test_dedupe_bytes_and_empty_buckets_reconcile(self) -> None:
        budget = ContextBudget(0, per_tool_limit=20_000)
        payload = "same result\n" * 100
        _feed(
            budget,
            [
                _start("c1", "bash", {"command": "sed -n '1,20p' f"}),
                _complete("c1", payload),
                _start("c2", "bash", {"command": "sed -n '1,20p' f"}),
                _complete("c2", payload),
            ],
        )
        stats = budget.stats()
        self.assertEqual(stats["by_tool"]["bash"]["calls"], 2)
        self.assertGreater(stats["by_tool"]["bash"]["deduped_bytes"], 0)
        self.assertEqual(stats["by_tool"]["bash"]["dup_bytes"], stats["by_tool"]["bash"]["deduped_bytes"])
        self.assertEqual(sum(item["bytes"] for item in stats["by_tool"].values()), stats["kept_bytes"])
        empty = ContextBudget(0).stats()
        self.assertEqual(empty["by_tool"], {})
        self.assertEqual(empty["by_verb"], {})

    def test_evicted_oldest_result_keeps_bucket_totals_reconciled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            budget = ContextBudget(150, spill_dir=tmp, evict_oldest=True)
            _feed(
                budget,
                [
                    _start("c1", "bash", {"command": "sed -n '1,5p' a"}),
                    _complete("c1", "a" * 100),
                    _start("c2", "view", {"path": "b"}),
                    _complete("c2", "b" * 100),
                ],
            )
            stats = budget.stats()
            self.assertGreater(stats["evicted_calls"], 0)
            self.assertEqual(
                sum(item["bytes"] for item in stats["by_tool"].values()),
                stats["kept_bytes"],
            )
            self.assertEqual(
                sum(item["bytes"] for item in stats["by_verb"].values()),
                stats["kept_bytes"],
            )


def _db() -> sqlite3.Connection:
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
    conn.execute(
        "CREATE TABLE messages (id TEXT, state TEXT, recipient TEXT, created_at TEXT,"
        " cancel_reason TEXT, idempotency_key TEXT, message_id TEXT,"
        " completed_at TEXT, updated_at TEXT, project TEXT, subject TEXT)"
    )
    conn.execute("CREATE TABLE agents (name TEXT, role TEXT, state TEXT)")
    return conn


class ToolOutputMetricsTests(unittest.TestCase):
    def test_snapshot_exposes_additive_by_tool_and_by_verb(self) -> None:
        conn = _db()
        budget = ContextBudget(0, per_tool_limit=200)
        _feed(
            budget,
            [
                _start("c1", "bash", {"command": "sed -n '1,200p' big.log"}),
                _complete("c1", "line\n" * 80),
                _start("c2", "view", {"path": "config.json"}),
                _complete("c2", json.dumps({"x": 1})),
            ],
        )
        context = budget.stats()
        tokens = {"inputTokens": 20, "outputTokens": 5, "context": context}
        conn.execute(
            "INSERT INTO runs (id, agent, status, started_at, tokens_json, credits)"
            " VALUES ('run_a', 'ops', 'completed', ?, ?, 0)",
            (metrics.db.iso(), json.dumps(tokens)),
        )
        data = metrics.snapshot(conn, days=7)
        output = data["tool_output"]
        self.assertIn("by_tool", output)
        self.assertIn("by_verb", output)
        self.assertEqual(set(output["by_tool"]), {"bash", "view"})
        self.assertIn("bash sed -n", output["by_verb"])
        self.assertEqual(
            sum(item["bytes"] for item in output["by_tool"].values()),
            output["kept_bytes"],
        )
        self.assertEqual(
            sum(item["bytes"] for item in output["by_verb"].values()),
            output["kept_bytes"],
        )
        self.assertEqual(data["context"], output)
        self.assertEqual(output["by_tool"]["view"]["json_share"], 1.0)
        # Existing schema keys remain in place.
        for key in (
            "seen_bytes",
            "omitted_bytes",
            "deduped_bytes",
            "truncations",
            "evicted_bytes",
            "spills_reclaimed_bytes",
        ):
            self.assertIn(key, output)

    def test_empty_run_reports_zero_buckets(self) -> None:
        conn = _db()
        conn.execute(
            "INSERT INTO runs (id, agent, status, started_at, tokens_json, credits)"
            " VALUES ('run_empty', 'ops', 'completed', ?, ?, 0)",
            (metrics.db.iso(), json.dumps({"inputTokens": 2, "outputTokens": 1})),
        )
        data = metrics.snapshot(conn, days=7)
        output = data["tool_output"]
        self.assertEqual(output["by_tool"], {})
        self.assertEqual(output["by_verb"], {})
        self.assertEqual(output["bytes"], 0)
        self.assertEqual(sum(item["bytes"] for item in output["by_tool"].values()), 0)

    def test_context_report_by_tool_lists_top_ten(self) -> None:
        conn = _db()
        by_tool = {
            f"tool{i:02d}": {
                "calls": 1,
                "bytes": 1000 - i,
                "seen_bytes": 1000 - i,
                "truncations": 0,
                "deduped_bytes": 0,
                "json_bytes": 0,
                "json_calls": 0,
                "evicted_bytes": 0,
                "evicted_calls": 0,
            }
            for i in range(12)
        }
        by_verb = {
            "bash sed -n": {
                "calls": 1,
                "bytes": 500,
                "seen_bytes": 500,
                "truncations": 0,
                "deduped_bytes": 0,
                "json_bytes": 0,
                "json_calls": 0,
                "evicted_bytes": 0,
                "evicted_calls": 0,
            }
        }
        conn.execute(
            "INSERT INTO runs (id, agent, status, started_at, tokens_json, credits)"
            " VALUES ('run_a', 'ops', 'completed', ?, ?, 0)",
            (
                metrics.db.iso(),
                json.dumps({"context": {"by_tool": by_tool, "by_verb": by_verb}}),
            ),
        )
        data = metrics.context_report(conn, last=20, by_tool=True)
        self.assertEqual(len(data["by_tool"]), 10)
        self.assertEqual(data["by_tool"][0]["tool"], "tool00")
        self.assertNotIn("tool10", [item["tool"] for item in data["by_tool"]])
        self.assertIn("bash sed -n", [item["verb"] for item in data["by_verb"]])
        rendered = metrics.render_context_report(data)
        self.assertIn("by_tool (top 10 by bytes)", rendered)
        self.assertIn("tool00", rendered)
        self.assertNotIn("tool10", rendered)
        self.assertIn("bash sed -n", rendered)

    def test_cli_context_report_by_tool_flag(self) -> None:
        conn = _db()
        conn.execute(
            "INSERT INTO runs (id, agent, status, started_at, tokens_json, credits)"
            " VALUES ('run_a', 'ops', 'completed', ?, ?, 0)",
            (
                metrics.db.iso(),
                json.dumps(
                    {
                        "context": {
                            "by_tool": {
                                "bash": {"bytes": 12, "calls": 1},
                                "view": {"bytes": 8, "calls": 1},
                            }
                        }
                    }
                ),
            ),
        )
        with mock.patch(
            "agentsctl.cli._open", return_value=(None, None, conn, None)
        ):
            with mock.patch("sys.stdout", io.StringIO()) as out:
                code = cli.main(["context", "report", "--last", "20", "--by-tool"])
        self.assertEqual(code, 0)
        text = out.getvalue()
        self.assertIn("by_tool (top 2 by bytes)", text)
        self.assertIn("bash", text)


if __name__ == "__main__":
    unittest.main()
