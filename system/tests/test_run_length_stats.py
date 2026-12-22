"""SI-060 phase 1: offline run-length distribution and advisory stop-loss."""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "system"))
sys.path.insert(0, str(ROOT / "system" / "tools"))

from agentsctl import db  # noqa: E402
import run_length_stats as stats  # noqa: E402

FIXED_NOW = datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc)


class PercentileTests(unittest.TestCase):
    def test_empty_and_single(self):
        self.assertIsNone(stats.percentile([], 0.5))
        self.assertEqual(stats.percentile([42], 0.95), 42.0)

    def test_linear_interpolation(self):
        values = [0, 10, 20, 30, 40]
        self.assertEqual(stats.percentile(values, 0.5), 20.0)
        self.assertEqual(stats.percentile(values, 0.95), 38.0)


class FreshInputTests(unittest.TestCase):
    def test_cache_slices_are_removed(self):
        usage = {"inputTokens": 300_000, "cacheReadTokens": 250_000, "cacheWriteTokens": 10_000}
        self.assertEqual(stats.fresh_input(usage), 40_000)

    def test_missing_and_negative_are_clamped(self):
        self.assertEqual(stats.fresh_input(None), 0)
        self.assertEqual(stats.fresh_input({"inputTokens": 10, "cacheReadTokens": 50}), 0)


class StatsTests(unittest.TestCase):
    def test_summarise_reports_p50_p95_max_and_threshold(self):
        samples = [{"fresh_input": value, "wall_seconds": 60.0, "turns": 2} for value in
                   (100_000, 200_000, 300_000, 400_000, 1_000_000)]
        report = stats.summarise(samples, days=7)
        fresh = report["fresh_input_tokens"]
        self.assertEqual(fresh["n"], 5)
        self.assertEqual(fresh["p50"], 300_000)
        self.assertEqual(fresh["p95"], 880_000)
        self.assertEqual(fresh["max"], 1_000_000)
        self.assertEqual(report["recommended_fresh_input_threshold"], 2_200_000)
        self.assertTrue(report["advisory"])

    def test_threshold_absent_without_samples(self):
        report = stats.summarise([], days=7)
        self.assertIsNone(report["recommended_fresh_input_threshold"])
        self.assertIn("N=0", stats.render(report))


class CollectTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.runs_dir = self.root / "runs"
        self.runs_dir.mkdir()
        self.db_path = self.root / "agents.sqlite"
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "CREATE TABLE runs (id TEXT PRIMARY KEY, status TEXT, started_at TEXT,"
            " ended_at TEXT, tokens_json TEXT)"
        )
        self.add_run(
            "run_fresh", FIXED_NOW - timedelta(hours=1), tokens={
                "inputTokens": 200_000, "cacheReadTokens": 150_000, "cacheWriteTokens": 0
            },
        )
        self.add_run("run_old", FIXED_NOW - timedelta(days=30), tokens={"inputTokens": 5})
        self.add_run("run_running", FIXED_NOW - timedelta(hours=1), ended=None,
                     tokens={"inputTokens": 5})
        self.add_run("run_bad", FIXED_NOW - timedelta(hours=1), tokens=None)
        conn.commit()
        conn.close()

    def tearDown(self):
        self.tmp.cleanup()

    def add_run(self, run_id, started, tokens, ended="auto", status="completed"):
        ended_at = (
            db.iso(started + timedelta(minutes=2)) if ended == "auto"
            else (db.iso(ended) if ended is not None else None)
        )
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "INSERT INTO runs (id, status, started_at, ended_at, tokens_json)"
                " VALUES (?, ?, ?, ?, ?)",
                (run_id, status, db.iso(started), ended_at,
                 json.dumps(tokens) if tokens is not None else None),
            )

    def test_window_status_and_missing_data_are_filtered(self):
        samples = stats.collect(self.db_path, self.runs_dir, days=7, now=FIXED_NOW)
        self.assertEqual([row["id"] for row in samples], ["run_fresh"])
        self.assertEqual(samples[0]["fresh_input"], 50_000)
        self.assertEqual(samples[0]["wall_seconds"], 120.0)

    def test_turns_fall_back_to_jsonl(self):
        run_dir = self.runs_dir / "run_fresh"
        run_dir.mkdir()
        lines = [
            {"step": "prompt.assembled"},
            {"step": "run.model"},
            {"step": "tool.start"},
            {"step": "run.model"},
        ]
        (run_dir / "events.jsonl").write_text(
            "\n".join(json.dumps(line) for line in lines), encoding="utf-8"
        )
        samples = stats.collect(self.db_path, self.runs_dir, days=7, now=FIXED_NOW)
        self.assertEqual(samples[0]["turns"], 2)

    def test_cli_reports_offline(self):
        code = stats.main([
            "--db", str(self.db_path), "--runs-dir", str(self.runs_dir),
            "--days", "7", "--json",
        ])
        self.assertEqual(code, 0)

    def test_cli_missing_db_exits_two(self):
        code = stats.main(["--db", str(self.root / "absent.db"), "--runs-dir", str(self.runs_dir)])
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
