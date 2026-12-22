"""SI-164: cache-miss causes cover tool-output-only runs and sum to 100%.

A run without a ``prompt_cache_prefix_change`` event but with a tool completion
changed only by tool output, so its miss tokens belong to
``tool_output_unchanged`` instead of ``no_prefix_change``. A recorded
environment-context contribution keeps its existing cause, and the per-cause
shares always add up to the full window miss total.

Offline: no network, no model call.

Run with:
    python3 -m unittest system.tests.test_cache_miss_causes -v
"""

from __future__ import annotations

import json
import sqlite3
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import db, metrics  # noqa: E402

FIXED_NOW = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)


class CauseFixture:
    def __init__(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.execute(
            "CREATE TABLE runs (id TEXT PRIMARY KEY, message_id TEXT, agent TEXT,"
            " started_at TEXT, tokens_json TEXT)"
        )
        self.conn.execute(
            "CREATE TABLE messages (id TEXT PRIMARY KEY, idempotency_key TEXT)"
        )
        self.conn.execute(
            "CREATE TABLE schedules (id TEXT PRIMARY KEY)"
        )
        self.conn.execute("INSERT INTO schedules (id) VALUES ('sched_a')")
        self.seq = 0

    def run(
        self,
        run_id: str,
        *,
        input_tokens: int = 1000,
        cache_read: int = 900,
        agent: str = "ops",
    ) -> None:
        message_id = f"msg_{run_id}"
        self.conn.execute(
            "INSERT INTO messages (id, idempotency_key) VALUES (?, ?)",
            (message_id, f"sched_a:{run_id}"),
        )
        self.conn.execute(
            "INSERT INTO runs (id, message_id, agent, started_at, tokens_json)"
            " VALUES (?, ?, ?, ?, ?)",
            (
                run_id,
                message_id,
                agent,
                db.iso(FIXED_NOW - timedelta(minutes=5)),
                json.dumps(
                    {
                        "inputTokens": input_tokens,
                        "cacheReadTokens": cache_read,
                        "outputTokens": 10,
                    }
                ),
            ),
        )

    def _event(self, run_id: str, event_type: str, data: dict) -> None:
        self.seq += 1
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS events (run_id TEXT, seq INTEGER,"
            " ts TEXT, type TEXT, payload TEXT)"
        )
        payload = {"type": event_type, "data": data}
        self.conn.execute(
            "INSERT INTO events (run_id, seq, ts, type, payload)"
            " VALUES (?, ?, ?, ?, ?)",
            (
                run_id,
                self.seq,
                db.iso(FIXED_NOW - timedelta(minutes=4)),
                event_type,
                json.dumps(payload),
            ),
        )

    def prefix_change(self, run_id: str, contributions: list[str]) -> None:
        self._event(
            run_id,
            "prompt_cache_prefix_change",
            {
                "changes": [
                    {"contribution": name, "before": "aaaa", "after": "bbbb"}
                    for name in contributions
                ]
            },
        )

    def tool_output(self, run_id: str) -> None:
        self._event(
            run_id,
            "tool.execution_complete",
            {
                "toolCallId": f"call_{run_id}",
                "success": True,
                "result": {"content": "tool output"},
            },
        )

    def report(self, **kwargs) -> dict:
        with mock.patch.object(db, "utcnow", return_value=FIXED_NOW):
            return metrics.cache_attribution(self.conn, **kwargs)

    def causes(self, **kwargs) -> dict[str, dict]:
        data = self.report(miss_report=True, **kwargs)
        return {item["contribution"]: item for item in data["miss_report"]["causes"]}


class CacheMissCauseTests(unittest.TestCase):
    def test_tool_output_only_run_is_tool_output_unchanged(self) -> None:
        fixture = CauseFixture()
        fixture.run("tool_run", input_tokens=1000, cache_read=100)
        fixture.tool_output("tool_run")

        data = fixture.report(miss_report=True)
        causes = {c["contribution"]: c for c in data["miss_report"]["causes"]}
        self.assertIn(metrics.TOOL_OUTPUT_UNCHANGED_CAUSE, causes)
        self.assertNotIn(metrics.NO_PREFIX_CHANGE_CAUSE, causes)
        tool = causes[metrics.TOOL_OUTPUT_UNCHANGED_CAUSE]
        self.assertEqual(tool["runs"], 1)
        self.assertEqual(tool["misses"], 1)
        self.assertEqual(tool["cache_miss"], 900)
        self.assertEqual(data["top_runs"][0]["cause"], metrics.TOOL_OUTPUT_UNCHANGED_CAUSE)
        self.assertEqual(
            data["top_runs"][0]["causes"], [metrics.TOOL_OUTPUT_UNCHANGED_CAUSE]
        )

        text = metrics.render_cache_report(data)
        self.assertIn("tool_output_unchanged", text)
        self.assertIn("cause=tool_output_unchanged", text)

    def test_cause_shares_sum_to_100_percent(self) -> None:
        fixture = CauseFixture()
        fixture.run("tool_run", input_tokens=1100, cache_read=1000)
        fixture.tool_output("tool_run")
        fixture.run("env_run", input_tokens=1100, cache_read=1000)
        fixture.prefix_change("env_run", ["system:environment_context"])
        fixture.run("quiet_run", input_tokens=1100, cache_read=1000)

        data = fixture.report(miss_report=True)
        report = data["miss_report"]
        self.assertEqual(len(report["causes"]), 3)
        shares = [item["share"] for item in report["causes"]]
        self.assertAlmostEqual(sum(shares), 1.0, places=6)
        self.assertEqual(round(sum(shares) * 100, 2), 100.0)
        printed = [
            float(line.rsplit("share=", 1)[1].rstrip("%"))
            for line in metrics.render_cache_report(data).splitlines()
            if "share=" in line
        ]
        self.assertEqual(len(printed), 3)
        self.assertAlmostEqual(sum(printed), 100.0, places=2)

    def test_environment_context_only_run_keeps_existing_cause(self) -> None:
        fixture = CauseFixture()
        fixture.run("env_run", input_tokens=1000, cache_read=100)
        fixture.prefix_change("env_run", ["system:environment_context"])

        data = fixture.report(miss_report=True)
        causes = {c["contribution"]: c for c in data["miss_report"]["causes"]}
        self.assertEqual(
            causes["system:environment_context"]["cache_miss"], 900
        )
        self.assertNotIn(metrics.TOOL_OUTPUT_UNCHANGED_CAUSE, causes)
        self.assertEqual(data["top_runs"][0]["cause"], "system:environment_context")
        self.assertEqual(data["miss_report"]["attributed_runs"], 1)
        self.assertEqual(data["miss_report"]["attributed_share"], 1.0)

    def test_prefix_change_wins_over_tool_output(self) -> None:
        fixture = CauseFixture()
        fixture.run("both_run", input_tokens=1000, cache_read=100)
        fixture.prefix_change("both_run", ["system:environment_context"])
        fixture.tool_output("both_run")

        causes = fixture.causes()
        self.assertIn("system:environment_context", causes)
        self.assertNotIn(metrics.TOOL_OUTPUT_UNCHANGED_CAUSE, causes)
        self.assertEqual(causes["system:environment_context"]["runs"], 1)

    def test_no_recorded_change_stays_no_prefix_change(self) -> None:
        fixture = CauseFixture()
        fixture.run("quiet_run", input_tokens=1000, cache_read=100)

        causes = fixture.causes()
        self.assertIn(metrics.NO_PREFIX_CHANGE_CAUSE, causes)
        self.assertNotIn(metrics.TOOL_OUTPUT_UNCHANGED_CAUSE, causes)
        self.assertEqual(causes[metrics.NO_PREFIX_CHANGE_CAUSE]["cache_miss"], 900)


if __name__ == "__main__":
    unittest.main()
