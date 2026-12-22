"""SI-185: segment fresh/cache cost ledger in metrics --json.

The provider reports only run-level input and cache-read tokens, so per-segment
fresh tokens are an estimate at the house 4 bytes/token convention and est_usd is
an estimate at FLASH_PRICING rates. Output tokens have no prompt segment, so the
per-segment est_usd column reconciles to the run's input-side estimated USD.
"""

from __future__ import annotations

import json
import sqlite3
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import metrics  # noqa: E402

PROMPT = (
    "s" * 100
    + metrics.CACHE_BREAKPOINT
    + "h" * 200
    + "\n# Memory\n"
    + "m" * 100
    + metrics.OUTPUT_HEADING
    + "\nout.json"
)
TOOL_BYTES = 400


def _input_usd(tokens: dict, basis: str) -> float:
    resolved, rates = metrics._segment_rates(basis)
    split = metrics.token_split(tokens)
    return (
        split["cache_read"] * rates["input_cache_hit"]
        + metrics.run_fresh_tokens(tokens) * rates["input_cache_miss"]
    ) / metrics.FLASH_PRICING["unit_tokens"]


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


class SegmentCostLedgerTests(unittest.TestCase):
    def test_prompt_segments_report_fresh_cache_and_usd(self) -> None:
        segments = metrics.prompt_segments(
            PROMPT,
            meta={"agent_prompt_bytes": 40},
            cache_read_tokens=800,
            fresh_tokens=200,
            tool_result_bytes=TOOL_BYTES,
            basis="off_peak",
        )
        self.assertEqual(set(segments), set(metrics.PROMPT_SEGMENTS))
        for item in segments.values():
            self.assertIn("bytes", item)
            self.assertIn("cache_read", item)
            self.assertIn("fresh_tokens_est", item)
            self.assertIn("est_usd", item)
        self.assertEqual(sum(item["bytes"] for item in segments.values()),
                         len(PROMPT.encode("utf-8")) + TOOL_BYTES)
        self.assertEqual(sum(item["cache_read"] for item in segments.values()), 800)
        self.assertEqual(
            sum(item["fresh_tokens_est"] for item in segments.values()), 200
        )
        # tool_results gets bytes/4 fresh tokens (400/4 = 100); the remaining
        # 100 run miss tokens are distributed over the prompt segments.
        self.assertEqual(segments["tool_results"]["fresh_tokens_est"], 100)
        self.assertEqual(
            sum(
                segments[name]["fresh_tokens_est"]
                for name in ("system", "agent_prompt", "history", "memory")
            ),
            100,
        )
        expected_usd = _input_usd(
            {"inputTokens": 1000, "cacheReadTokens": 800}, "off_peak"
        )
        self.assertAlmostEqual(
            sum(item["est_usd"] for item in segments.values()), expected_usd, places=6
        )

    def test_tool_results_fresh_estimate_capped_at_run_miss(self) -> None:
        capped = metrics.prompt_segments(
            PROMPT,
            cache_read_tokens=950,
            fresh_tokens=50,
            tool_result_bytes=TOOL_BYTES,
            basis="off_peak",
        )
        self.assertEqual(capped["tool_results"]["fresh_tokens_est"], 50)
        self.assertEqual(
            sum(item["fresh_tokens_est"] for item in capped.values()), 50
        )
        prompt_only = metrics.prompt_segments(
            PROMPT,
            cache_read_tokens=800,
            fresh_tokens=200,
            tool_result_bytes=0,
            basis="off_peak",
        )
        self.assertEqual(prompt_only["tool_results"]["fresh_tokens_est"], 0)
        self.assertEqual(
            sum(item["fresh_tokens_est"] for item in prompt_only.values()), 200
        )

    def test_peak_basis_uses_peak_rates(self) -> None:
        with mock.patch.object(metrics, "_PEAK_WINDOW", None):
            segments = metrics.prompt_segments(
                PROMPT,
                cache_read_tokens=800,
                fresh_tokens=200,
                basis="peak",
            )
        self.assertAlmostEqual(
            sum(item["est_usd"] for item in segments.values()),
            _input_usd({"inputTokens": 1000, "cacheReadTokens": 800}, "peak"),
            places=6,
        )

    def test_fixture_run_metrics_json_reconciles_to_run_totals(self) -> None:
        conn = _db()
        started_at = metrics.db.iso()
        basis = metrics.cost_basis(started_at)
        segments = metrics.prompt_segments(
            PROMPT,
            meta={"agent_prompt_bytes": 40},
            cache_read_tokens=800,
            fresh_tokens=200,
            tool_result_bytes=TOOL_BYTES,
            basis=basis,
        )
        tokens = {
            "inputTokens": 1000,
            "outputTokens": 100,
            "cacheReadTokens": 800,
            "context": {"kept_bytes": TOOL_BYTES},
            "prompt": {"bytes": len(PROMPT.encode("utf-8")), "segments": segments},
        }
        conn.execute(
            "INSERT INTO runs (id, agent, status, started_at, tokens_json, credits)"
            " VALUES ('run_ledger', 'ops', 'completed', ?, ?, 0)",
            (started_at, json.dumps(tokens)),
        )

        data = metrics.snapshot(conn, days=7)
        output = data["context"]
        self.assertEqual(output["segment_runs"], 1)
        per_segment = output["segments"]
        for name in metrics.PROMPT_SEGMENTS:
            self.assertEqual(per_segment[name]["bytes"], segments[name]["bytes"])
            self.assertEqual(per_segment[name]["cache_read"], segments[name]["cache_read"])
            self.assertEqual(
                per_segment[name]["fresh_tokens_est"],
                segments[name]["fresh_tokens_est"],
            )
            self.assertAlmostEqual(
                per_segment[name]["est_usd"], segments[name]["est_usd"], places=6
            )
        self.assertEqual(
            sum(item["cache_read"] for item in per_segment.values()), 800
        )
        self.assertEqual(
            sum(item["fresh_tokens_est"] for item in per_segment.values()), 200
        )
        # Input-side USD reconciles; output cost is the separate remainder.
        run_cost = metrics.usage_cost(tokens, basis=basis)
        output_cost = (
            metrics.token_split(tokens)["output"]
            * metrics._segment_rates(basis)[1]["output"]
            / metrics.FLASH_PRICING["unit_tokens"]
        )
        self.assertAlmostEqual(
            sum(item["est_usd"] for item in per_segment.values()),
            run_cost["usd"] - output_cost,
            places=5,
        )
        assumption = output["segment_cost"]
        self.assertTrue(assumption["estimate"])
        self.assertTrue(assumption["fresh_split_estimate"])
        self.assertEqual(assumption["bytes_per_token"], 4)
        self.assertIn("4 bytes/token", assumption["fresh_allocation"])
        self.assertEqual(
            assumption["pricing_rates_usd_per_million"],
            metrics.FLASH_PRICING["rates"],
        )
        self.assertEqual(assumption["unit_tokens"], 1_000_000)
        self.assertEqual(data["tool_output"]["segments"], per_segment)

    def test_normalisation_keeps_existing_keys_and_defaults_new(self) -> None:
        segments = metrics.normalise_segments({"tool_results": {"bytes": 12}})
        self.assertEqual(segments["tool_results"]["bytes"], 12)
        self.assertEqual(segments["tool_results"]["cache_read"], 0)
        self.assertEqual(segments["tool_results"]["fresh_tokens_est"], 0)
        self.assertEqual(segments["tool_results"]["est_usd"], 0.0)


if __name__ == "__main__":
    unittest.main()
