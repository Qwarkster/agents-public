"""Token series buckets for the panel chart (1h for 1d, 4h for 3d, daily else)."""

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

FIXED_NOW = datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc)


def _conn(*runs):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE runs (id TEXT PRIMARY KEY, message_id TEXT, agent TEXT,"
        " project TEXT, status TEXT, started_at TEXT, ended_at TEXT,"
        " tokens_json TEXT, credits REAL, error TEXT)"
    )
    for index, (started_at, tokens) in enumerate(runs):
        conn.execute(
            "INSERT INTO runs (id, agent, status, started_at, tokens_json)"
            " VALUES (?, 'ops', 'completed', ?, ?)",
            (f"run_{index}", started_at, json.dumps(tokens)),
        )
    return conn


def _snapshot(days, *runs):
    conn = _conn(*runs)
    with mock.patch.object(db, "utcnow", return_value=FIXED_NOW):
        return metrics.snapshot(conn, days=days)


def _snapshot_at(now, days, *runs):
    conn = _conn(*runs)
    with mock.patch.object(db, "utcnow", return_value=now):
        return metrics.snapshot(conn, days=days)


def _starts(series):
    return [datetime.fromisoformat(point["start"].replace("Z", "+00:00")) for point in series]


class SeriesTests(unittest.TestCase):
    def test_series_spec_widths_and_counts(self):
        self.assertEqual(metrics.series_spec(1), (timedelta(hours=1), 24))
        self.assertEqual(metrics.series_spec(3), (timedelta(hours=4), 18))
        self.assertEqual(metrics.series_spec(7), (timedelta(days=1), 7))
        self.assertEqual(metrics.series_spec(30), (timedelta(days=1), 30))

    def test_one_day_series_is_zero_filled_hourly_and_gap_free(self):
        series = _snapshot(1)["series"]
        self.assertEqual(len(series), 24)
        starts = _starts(series)
        self.assertTrue(all(
            later - earlier == timedelta(hours=1)
            for earlier, later in zip(starts, starts[1:])
        ))
        for point in series:
            self.assertEqual(
                point,
                {"start": point["start"], "input": 0, "output": 0,
                 "cache_read": 0, "cache_write": 0, "reasoning": 0,
                 "input_cache_miss": 0, "total": 0, "runs": 0,
                 "est_usd": 0.0, "est_usd_off_peak": 0.0, "est_usd_peak": 0.0,
                 "peak_runs": 0, "off_peak_runs": 0},
            )

    def test_hourly_boundary_attribution(self):
        series = _snapshot(
            1,
            ("2026-11-22T00:59:00Z", {"inputTokens": 10, "outputTokens": 1}),
            ("2026-11-22T01:00:00Z",
             {"inputTokens": 20, "outputTokens": 2, "cacheReadTokens": 5}),
        )["series"]
        by_start = {point["start"]: point for point in series}
        before = by_start["2026-11-22T00:00:00Z"]
        after = by_start["2026-11-22T01:00:00Z"]
        self.assertNotEqual(before, after)
        self.assertEqual((before["input"], before["runs"], before["cache_read"]), (10, 1, 0))
        self.assertEqual((after["input"], after["runs"], after["cache_read"]), (20, 1, 5))
        self.assertEqual(sum(point["runs"] for point in series), 2)

    def test_series_tokens_reconcile_with_window_totals(self):
        data = _snapshot(
            1,
            ("2026-11-21T12:30:00Z", {"inputTokens": 3, "outputTokens": 1}),
            ("2026-11-21T13:30:00Z", {"inputTokens": 5}),
            ("2026-11-22T11:00:00Z", {"inputTokens": 4, "cacheReadTokens": 2}),
        )
        self.assertEqual(sum(point["input"] for point in data["series"]), data["tokens"]["input"])
        self.assertEqual(sum(point["runs"] for point in data["series"]), data["runs"]["total"])
        # The window starts at the first bucket (11-21T13:00Z): the run before
        # it is outside the window rather than folded into bar 0.
        self.assertEqual(data["series"][0]["start"], "2026-11-21T13:00:00Z")
        self.assertEqual(data["tokens"]["input"], 9)
        self.assertEqual(data["series"][0]["input"], 5)
        self.assertEqual(sum(row["input_tokens"] for row in data["daily"]),
                         data["tokens"]["input"])

    def test_three_day_series_is_four_hourly(self):
        series = _snapshot(
            3,
            ("2026-11-22T03:59:00Z", {"inputTokens": 1}),
            ("2026-11-22T04:00:00Z", {"inputTokens": 2}),
        )["series"]
        self.assertEqual(len(series), 18)
        starts = _starts(series)
        self.assertTrue(all(
            later - earlier == timedelta(hours=4)
            for earlier, later in zip(starts, starts[1:])
        ))
        by_start = {point["start"]: point for point in series}
        self.assertEqual(by_start["2026-11-22T00:00:00Z"]["input"], 1)
        self.assertEqual(by_start["2026-11-22T04:00:00Z"]["input"], 2)

    def test_seven_day_series_stays_daily_and_daily_is_unchanged(self):
        data = _snapshot(7, ("2026-11-21T00:00:00Z", {"inputTokens": 7}))
        self.assertEqual(len(data["series"]), 7)
        starts = _starts(data["series"])
        self.assertTrue(all(
            later - earlier == timedelta(days=1)
            for earlier, later in zip(starts, starts[1:])
        ))
        off_peak = metrics.usage_cost({"inputTokens": 7}, basis="off_peak")["usd"]
        peak = metrics.usage_cost({"inputTokens": 7}, basis="peak")["usd"]
        self.assertEqual(data["daily"], [{
            "date": "2026-11-21",
            "runs": 1,
            "completed": 1,
            "failed": 0,
            "input_tokens": 7,
            "output_tokens": 0,
            "cache_read": 0,
            "cache_write": 0,
            "reasoning": 0,
            "input_cache_miss": 7,
            "total": 7,
            "nano_aiu": 0.0,
            "est_usd": off_peak,
            "est_usd_off_peak": off_peak,
            "est_usd_peak": peak,
            "peak_runs": 0,
            "off_peak_runs": 1,
        }])
        index = starts.index(datetime(2026, 11, 21, tzinfo=timezone.utc))
        self.assertEqual(data["series"][index]["input"], 7)

    def test_seven_day_bars_are_whole_utc_days_without_a_leading_fold(self):
        now = datetime(2026, 11, 28, 9, 29, tzinfo=timezone.utc)
        data = _snapshot_at(
            now,
            7,
            # Before the old window start (now - 7d = 11-21T09:29Z) and before
            # the first whole day: both are outside the 7d window now.
            ("2026-11-21T09:00:00Z", {"inputTokens": 1_000, "outputTokens": 100}),
            ("2026-11-21T23:59:00Z", {"inputTokens": 2_000, "outputTokens": 200}),
            ("2026-11-22T00:00:00Z", {"inputTokens": 10, "outputTokens": 1}),
            ("2026-11-22T23:59:00Z", {"inputTokens": 20, "outputTokens": 2}),
            ("2026-11-27T12:00:00Z", {"inputTokens": 30, "outputTokens": 3}),
            ("2026-11-28T01:00:00Z", {"inputTokens": 40, "outputTokens": 4}),
        )
        series = data["series"]
        daily = {row["date"]: row for row in data["daily"]}
        self.assertEqual(series[0]["start"], "2026-11-22T00:00:00Z")
        self.assertEqual(series[-1]["start"], "2026-11-28T00:00:00Z")
        self.assertEqual(len(series), 7)
        # Bar 0 is exactly the 11-22 day: no 11-21 remainder folded in.
        self.assertEqual(series[0]["total"], daily["2026-11-22"]["total"])
        self.assertEqual(series[0]["input"], 30)
        self.assertEqual(series[0]["input_cache_miss"], 30)
        self.assertEqual(sorted(daily), ["2026-11-22", "2026-11-27", "2026-11-28"])
        self.assertEqual(data["tokens"]["input"], 10 + 20 + 30 + 40)
        self.assertEqual(sum(point["total"] for point in series), data["tokens"]["total"])
        self.assertEqual(sum(row["total"] for row in data["daily"]), data["tokens"]["total"])
        # No bar carries more than the largest single real day.
        self.assertLessEqual(max(point["total"] for point in series),
                             max(row["total"] for row in data["daily"]))

    def test_thirty_day_keeps_the_whole_2026_11_21_row(self):
        now = datetime(2026, 11, 28, 9, 29, tzinfo=timezone.utc)
        data = _snapshot_at(
            now,
            30,
            ("2026-11-21T00:10:00Z", {"inputTokens": 10, "cacheReadTokens": 6}),
            ("2026-11-21T23:50:00Z", {"inputTokens": 20, "cacheReadTokens": 14}),
            ("2026-11-22T00:00:00Z", {"inputTokens": 7}),
        )
        daily = {row["date"]: row for row in data["daily"]}
        self.assertEqual(data["series"][0]["start"], "2026-10-30T00:00:00Z")
        self.assertEqual(len(data["series"]), 30)
        self.assertEqual(daily["2026-11-21"]["input_tokens"], 30)
        self.assertEqual(daily["2026-11-21"]["cache_read"], 20)
        self.assertEqual(daily["2026-11-22"]["input_tokens"], 7)
        self.assertEqual(data["tokens"]["input"], 37)
        self.assertEqual(sum(point["total"] for point in data["series"]), data["tokens"]["total"])
        self.assertEqual(sum(row["total"] for row in data["daily"]), data["tokens"]["total"])

    def test_intraday_windows_also_start_at_the_first_bucket(self):
        now = datetime(2026, 11, 28, 9, 29, tzinfo=timezone.utc)
        one_day = _snapshot_at(
            now,
            1,
            ("2026-11-27T09:45:00Z", {"inputTokens": 100}),
            ("2026-11-27T10:00:00Z", {"inputTokens": 1}),
        )
        self.assertEqual(one_day["series"][0]["start"], "2026-11-27T10:00:00Z")
        self.assertEqual(one_day["tokens"]["input"], 1)
        self.assertEqual(one_day["series"][0]["input"], 1)

        three_day = _snapshot_at(
            now,
            3,
            ("2026-11-25T11:59:00Z", {"inputTokens": 100}),
            ("2026-11-25T12:00:00Z", {"inputTokens": 2}),
        )
        self.assertEqual(three_day["series"][0]["start"], "2026-11-25T12:00:00Z")
        self.assertEqual(three_day["tokens"]["input"], 2)
        self.assertEqual(three_day["series"][0]["input"], 2)

    def test_every_window_reconciles_series_daily_and_headline(self):
        now = datetime(2026, 11, 28, 9, 29, tzinfo=timezone.utc)
        runs = (
            ("2026-11-21T09:45:00Z", {"inputTokens": 1, "outputTokens": 1}),
            ("2026-11-21T23:59:00Z", {"inputTokens": 2, "outputTokens": 2}),
            ("2026-11-22T00:00:00Z", {"inputTokens": 3, "cacheReadTokens": 1}),
            ("2026-11-27T09:59:00Z", {"inputTokens": 4}),
            ("2026-11-27T10:00:00Z", {"inputTokens": 5}),
            ("2026-11-28T09:00:00Z", {"inputTokens": 6}),
        )
        for days in (1, 3, 7, 30, 90):
            data = _snapshot_at(now, days, *runs)
            self.assertEqual(sum(point["total"] for point in data["series"]),
                             data["tokens"]["total"], f"{days}d series")
            self.assertEqual(sum(row["total"] for row in data["daily"]),
                             data["tokens"]["total"], f"{days}d daily")
            self.assertEqual(data["since"], data["series"][0]["start"])

    def test_cli_and_prometheus_describe_whole_utc_days(self):
        now = datetime(2026, 11, 28, 9, 29, tzinfo=timezone.utc)
        data = _snapshot_at(now, 7, ("2026-11-22T00:00:00Z", {"inputTokens": 1}))
        expected = "window: last 7 whole UTC days 2026-11-22..2026-11-28"
        self.assertIn(expected, metrics.render_table(data))
        self.assertIn(f"# {expected}", metrics.render_prometheus(data))

    def test_series_and_daily_carry_server_priced_usd_per_bucket(self):
        # Pricing lives in metrics.py, so the panel reads these fields instead
        # of re-implementing the DeepSeek table. Friday 02:00Z is peak, 11:00Z
        # (and any weekend hour) is not.
        tokens = {"inputTokens": 1_000_000, "outputTokens": 200_000,
                  "cacheReadTokens": 400_000}
        data = _snapshot(
            3,
            ("2026-11-20T02:00:00Z", tokens),
            ("2026-11-20T11:00:00Z", tokens),
        )
        series = data["series"]
        self.assertAlmostEqual(sum(point["est_usd"] for point in series),
                               data["cost"]["est_usd"], places=4)
        by_start = {point["start"]: point for point in series}
        peak = by_start["2026-11-20T00:00:00Z"]
        off_peak = by_start["2026-11-20T08:00:00Z"]
        self.assertEqual((peak["peak_runs"], peak["off_peak_runs"]), (1, 0))
        self.assertEqual((off_peak["peak_runs"], off_peak["off_peak_runs"]), (0, 1))
        self.assertGreater(peak["est_usd"], off_peak["est_usd"])
        self.assertAlmostEqual(peak["est_usd"],
                               metrics.usage_cost(tokens, basis="peak")["usd"], places=9)
        daily = {row["date"]: row for row in data["daily"]}
        self.assertAlmostEqual(daily["2026-11-20"]["est_usd"],
                               sum(point["est_usd"] for point in series), places=9)
        # Cached input is counted once: the cost uses inclusive input tokens,
        # not input + cache_read.
        self.assertEqual(data["tokens"]["cache_read"], 800_000)
        self.assertLess(peak["est_usd"],
                        metrics.usage_cost({"inputTokens": 1_000_000,
                                            "outputTokens": 200_000},
                                           basis="peak")["usd"] +
                        metrics.usage_cost({"inputTokens": 400_000}, basis="peak")["usd"])


if __name__ == "__main__":
    unittest.main()
