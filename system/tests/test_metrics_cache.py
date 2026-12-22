"""Cache attribution: per-schedule and per-agent hit ratios plus top-N miss runs.

The fixture mirrors what the runner writes: ``inputTokens`` is the provider
total prompt, ``cacheReadTokens`` is a subset of it, and the schedule comes from
the message idempotency key (``<schedule-id>:<slot>``) exactly as
``schedule_costs`` attributes it.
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

FIXED_NOW = datetime(2026, 11, 27, 12, 0, tzinfo=timezone.utc)


def _usage(input_tokens: int, cache_read: int | None = None) -> dict:
    usage = {"inputTokens": input_tokens, "outputTokens": 1}
    if cache_read is not None:
        usage["cacheReadTokens"] = cache_read
    return usage


class CacheFixture:
    def __init__(self, now: datetime = FIXED_NOW):
        self.now = now
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.execute(
            "CREATE TABLE runs (id TEXT PRIMARY KEY, message_id TEXT, agent TEXT,"
            " started_at TEXT, tokens_json TEXT)"
        )
        self.conn.execute("CREATE TABLE messages (id TEXT PRIMARY KEY, idempotency_key TEXT)")
        self.conn.execute("CREATE TABLE schedules (id TEXT PRIMARY KEY)")
        self.conn.execute("INSERT INTO schedules (id) VALUES ('sched_a'), ('sched_b')")

    def run(self, run_id: str, agent: str, key: str | None, tokens: dict) -> None:
        message_id = None if key is None else f"msg_{run_id}"
        if key is not None:
            self.conn.execute(
                "INSERT INTO messages (id, idempotency_key) VALUES (?, ?)",
                (message_id, key),
            )
        self.conn.execute(
            "INSERT INTO runs (id, message_id, agent, started_at, tokens_json)"
            " VALUES (?, ?, ?, ?, ?)",
            (
                run_id,
                message_id,
                agent,
                db.iso(self.now - timedelta(minutes=5)),
                json.dumps(tokens),
            ),
        )

    def report(self, **kwargs) -> dict:
        with mock.patch.object(db, "utcnow", return_value=self.now):
            return metrics.cache_attribution(self.conn, **kwargs)

    def prefix_change(self, run_id: str, contributions: list[str]) -> None:
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS events (run_id TEXT, seq INTEGER,"
            " ts TEXT, type TEXT, payload TEXT)"
        )
        payload = {
            "type": "prompt_cache_prefix_change",
            "data": {
                "changes": [
                    {"contribution": name, "before": "aaaa", "after": "bbbb"}
                    for name in contributions
                ]
            },
        }
        self.conn.execute(
            "INSERT INTO events (run_id, seq, ts, type, payload)"
            " VALUES (?, ?, ?, ?, ?)",
            (
                run_id,
                1,
                db.iso(self.now - timedelta(minutes=4)),
                "prompt_cache_prefix_change",
                json.dumps(payload),
            ),
        )


def standard_fixture() -> CacheFixture:
    fixture = CacheFixture()
    # sched_a: 80% hit; sched_b: 10% hit. Window average is 56.67%.
    fixture.run("a_run1", "main", "sched_a:1", _usage(1000, 800))
    fixture.run("a_run2", "main", "sched_a:2", _usage(1000, 800))
    fixture.run("b_run1", "worker", "sched_b:1", _usage(1000, 100))
    return fixture


class RatioTests(unittest.TestCase):
    def test_per_schedule_ratios_ranked_worst_first(self):
        data = standard_fixture().report()
        self.assertEqual([b["schedule"] for b in data["schedules"]], ["sched_b", "sched_a"])
        by_id = {b["schedule"]: b for b in data["schedules"]}

        self.assertEqual(by_id["sched_a"]["runs"], 2)
        self.assertEqual(by_id["sched_a"]["input_tokens"], 2000)
        self.assertEqual(by_id["sched_a"]["cache_read"], 1600)
        self.assertEqual(by_id["sched_a"]["cache_miss"], 400)
        self.assertEqual(by_id["sched_a"]["hit_ratio"], 0.8)

        self.assertEqual(by_id["sched_b"]["cache_miss"], 900)
        self.assertEqual(by_id["sched_b"]["hit_ratio"], 0.1)

        self.assertEqual(data["totals"]["input"], 3000)
        self.assertEqual(data["totals"]["cache_miss"], 1300)
        self.assertEqual(data["window_hit_ratio"], round(1700 / 3000, 4))

    def test_per_agent_ratios_ranked_worst_first(self):
        data = standard_fixture().report()
        self.assertEqual([b["agent"] for b in data["agents"]], ["worker", "main"])
        by_agent = {b["agent"]: b for b in data["agents"]}
        self.assertEqual(by_agent["main"]["hit_ratio"], 0.8)
        self.assertEqual(by_agent["worker"]["hit_ratio"], 0.1)
        self.assertEqual(by_agent["worker"]["cache_miss"], 900)

    def test_top_runs_order_and_tie_break(self):
        data = standard_fixture().report(top=2)
        self.assertEqual([r["run"] for r in data["top_runs"]], ["b_run1", "a_run1"])
        self.assertEqual(data["top_runs"][0]["cache_miss"], 900)

        tie = CacheFixture()
        tie.run("z_run", "main", "sched_a:1", _usage(1000, 0))
        tie.run("a_run", "main", "sched_a:2", _usage(1000, 0))
        tied = tie.report(top=5)
        self.assertEqual([r["run"] for r in tied["top_runs"]], ["a_run", "z_run"])

    def test_top_caps_the_list(self):
        data = standard_fixture().report(top=1)
        self.assertEqual(len(data["top_runs"]), 1)
        self.assertEqual(data["top_runs"][0]["run"], "b_run1")


class ThresholdTests(unittest.TestCase):
    def test_default_warns_only_the_dropping_schedule(self):
        data = standard_fixture().report()
        self.assertAlmostEqual(data["warn"]["delta_pp"], 5.0)
        self.assertAlmostEqual(
            data["warn"]["threshold_ratio"],
            round(round(1700 / 3000, 4) - 0.05, 4),
            places=4,
        )
        self.assertEqual(data["warn"]["warned_schedules"], ["sched_b"])
        self.assertEqual(data["warn"]["warned_agents"], ["worker"])
        self.assertTrue(data["warn"]["warn_only"])

    def test_large_delta_disables_warnings(self):
        data = standard_fixture().report(warn_delta_pp=100)
        self.assertEqual(data["warn"]["warned_schedules"], [])
        self.assertEqual(data["warn"]["warned_agents"], [])
        self.assertFalse(any(b["warn"] for b in data["schedules"]))

    def test_explicit_zero_delta_warns_on_below_average(self):
        data = standard_fixture().report(warn_delta_pp=0)
        self.assertEqual(data["warn"]["warned_schedules"], ["sched_b"])


class AttributionTests(unittest.TestCase):
    def test_missing_attribution_buckets_as_unlisted(self):
        fixture = standard_fixture()
        fixture.run("x_run", "main", "ghost:1", _usage(1000, 500))
        fixture.run("n_run", "main", None, _usage(1000, 500))
        data = fixture.report()

        unlisted = data["unlisted"]
        self.assertIsNotNone(unlisted)
        self.assertEqual(unlisted["runs"], 2)
        self.assertEqual(unlisted["cache_read"], 1000)
        self.assertEqual(
            [b["schedule"] for b in data["schedules"]],
            ["sched_b", metrics.UNLISTED_SCHEDULE, "sched_a"],
        )

        text = metrics.render_cache_report(data)
        self.assertIn("no schedule attribution", text)
        self.assertIn("'unlisted'", text)

    def test_missing_cache_split_is_assumed_not_a_hit(self):
        fixture = CacheFixture()
        fixture.run("assumed_run", "main", "sched_a:1", _usage(1000))
        data = fixture.report()

        self.assertEqual(data["assumed_runs"], 1)
        bucket = data["schedules"][0]
        self.assertEqual(bucket["assumed_runs"], 1)
        self.assertEqual(bucket["cache_read"], 0)
        self.assertEqual(bucket["hit_ratio"], 0.0)
        self.assertEqual(data["top_runs"][0]["assumed"], True)

        text = metrics.render_cache_report(data)
        self.assertIn("no cache-hit split", text)
        self.assertIn("(assumed all-miss)", text)

    def test_empty_window(self):
        fixture = CacheFixture()
        data = fixture.report()

        self.assertEqual(data["schedules"], [])
        self.assertEqual(data["agents"], [])
        self.assertEqual(data["top_runs"], [])
        self.assertIsNone(data["window_hit_ratio"])
        self.assertIsNone(data["warn"]["threshold_ratio"])
        self.assertEqual(data["assumed_runs"], 0)

        text = metrics.render_cache_report(data)
        self.assertIn("no runs in window", text)
        self.assertIn("(none)", text)


class MissReportTests(unittest.TestCase):
    def test_one_env_context_change_attributes_one_miss(self):
        fixture = standard_fixture()
        fixture.prefix_change("b_run1", ["system:environment_context"])

        data = fixture.report(miss_report=True, top=3)
        causes = {c["contribution"]: c for c in data["miss_report"]["causes"]}
        env = causes["system:environment_context"]
        self.assertEqual(env["runs"], 1)
        self.assertEqual(env["misses"], 1)
        self.assertEqual(env["cache_miss"], 900)
        self.assertAlmostEqual(env["share"], round(900 / 1300, 4), places=4)

        top_b = next(r for r in data["top_runs"] if r["run"] == "b_run1")
        self.assertEqual(top_b["cause"], "system:environment_context")
        self.assertEqual(top_b["causes"], ["system:environment_context"])

        no_change = causes[metrics.NO_PREFIX_CHANGE_CAUSE]
        self.assertEqual(no_change["runs"], 2)
        self.assertEqual(no_change["cache_miss"], 400)
        self.assertAlmostEqual(
            data["miss_report"]["attributed_share"], round(900 / 1300, 4), places=4
        )
        self.assertEqual(data["miss_report"]["attributed_misses"], 1)

    def test_two_contributions_in_one_event_use_one_bucket(self):
        fixture = standard_fixture()
        fixture.prefix_change(
            "b_run1", ["system:environment_context", "system:tool_instructions"]
        )

        data = fixture.report(miss_report=True)
        causes = {c["contribution"]: c for c in data["miss_report"]["causes"]}
        combined = causes["system:environment_context+system:tool_instructions"]
        self.assertEqual(combined["runs"], 1)
        self.assertEqual(combined["cache_miss"], 900)
        self.assertEqual(
            sum(c["cache_miss"] for c in data["miss_report"]["causes"]),
            data["totals"]["cache_miss"],
        )

    def test_report_without_events_table_is_all_unattributed(self):
        fixture = standard_fixture()

        data = fixture.report(miss_report=True)
        report = data["miss_report"]
        self.assertEqual(len(report["causes"]), 1)
        self.assertEqual(report["causes"][0]["contribution"], metrics.NO_PREFIX_CHANGE_CAUSE)
        self.assertEqual(report["causes"][0]["cache_miss"], 1300)
        self.assertEqual(report["attributed_runs"], 0)
        self.assertEqual(report["attributed_misses"], 0)
        self.assertFalse(report["events_table"])
        self.assertEqual(data["top_runs"][0]["cause"], metrics.NO_PREFIX_CHANGE_CAUSE)

    def test_miss_report_renders_cause_shares(self):
        fixture = standard_fixture()
        fixture.prefix_change("b_run1", ["system:environment_context"])

        text = metrics.render_cache_report(fixture.report(miss_report=True))
        self.assertIn("cache-miss causes", text)
        self.assertIn("system:environment_context runs=1 misses=1", text)
        self.assertIn("share=69.23%", text)
        self.assertIn("cause=system:environment_context", text)
        self.assertIn("attributed: 1 run(s) with a prefix-change event", text)

    def test_report_absent_without_flag(self):
        data = standard_fixture().report()
        self.assertNotIn("miss_report", data)
        self.assertNotIn("cause=", metrics.render_cache_report(data))


if __name__ == "__main__":
    unittest.main()
