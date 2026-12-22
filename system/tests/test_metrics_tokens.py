"""Token totals count cached prompt tokens exactly once.

Provider ``inputTokens`` already includes ``cacheReadTokens`` and
``cacheWriteTokens`` (see runner.py usage handling), so the panel/CLI/Prometheus
totals must never add the cache fields on top of input.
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

FIXED_NOW = datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc)
USAGE = {
    "inputTokens": 1_000_000,  # provider total prompt, cache included
    "cacheReadTokens": 900_000,
    "cacheWriteTokens": 50_000,
    "outputTokens": 1_000,
}
TOTAL = 1_001_000
CACHE_MISS = 50_000


def _snapshot_many(tokens_list):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE runs (id TEXT PRIMARY KEY, message_id TEXT, agent TEXT,"
        " project TEXT, status TEXT, started_at TEXT, ended_at TEXT,"
        " tokens_json TEXT, credits REAL, error TEXT)"
    )
    for index, tokens in enumerate(tokens_list):
        conn.execute(
            "INSERT INTO runs (id, message_id, agent, project, status, started_at,"
            " ended_at, tokens_json, credits)"
            " VALUES (?, ?, 'main', 'demo', 'completed', ?, ?, ?, 0)",
            (
                f"run_{index}",
                f"msg_{index}",
                db.iso(FIXED_NOW - timedelta(minutes=index + 1)),
                db.iso(FIXED_NOW),
                json.dumps(tokens),
            ),
        )
    with mock.patch.object(db, "utcnow", return_value=FIXED_NOW):
        return metrics.snapshot(conn, days=7)


def _snapshot(tokens):
    return _snapshot_many([tokens])


class InclusiveInputTests(unittest.TestCase):
    def test_token_split_counts_cache_once(self):
        split = metrics.token_split(USAGE)
        self.assertEqual(split["input"], 1_000_000)
        self.assertEqual(split["cache_read"], 900_000)
        self.assertEqual(split["cache_write"], 50_000)
        self.assertEqual(split["input_cache_miss"], CACHE_MISS)
        self.assertEqual(split["total"], TOTAL)

    def test_every_totals_block_matches_provider_total(self):
        data = _snapshot(USAGE)

        self.assertEqual(data["tokens"]["total"], TOTAL)
        self.assertEqual(data["tokens"]["input"], 1_000_000)
        self.assertEqual(data["tokens"]["cache_read"], 900_000)
        self.assertEqual(data["tokens"]["input_cache_miss"], CACHE_MISS)

        self.assertEqual(data["daily"][0]["total"], TOTAL)
        self.assertEqual(data["daily"][0]["cache_read"], 900_000)

        agent = data["agents"][0]
        self.assertEqual((agent["total"], agent["cache_read"]), (TOTAL, 900_000))

        series = [point for point in data["series"] if point["runs"]]
        self.assertEqual(len(series), 1)
        self.assertEqual(series[0]["total"], TOTAL)
        self.assertEqual(series[0]["cache_read"], 900_000)
        self.assertEqual(series[0]["input_cache_miss"], CACHE_MISS)

        project = data["projects"][0]
        self.assertEqual(project["tokens"]["total"], TOTAL)
        self.assertEqual(data["tasks"][0]["tokens"]["total"], TOTAL)

    def test_headline_equals_sum_of_rows_series_and_daily(self):
        # cache_read is a slice of input, so every rollup must add up to the
        # headline rather than to input + cache_read.
        data = _snapshot(USAGE)
        self.assertGreater(data["tokens"]["cache_read"], 0)
        self.assertEqual(data["tokens"]["total"],
                         data["tokens"]["input"] + data["tokens"]["output"]
                         + data["tokens"]["reasoning"])
        self.assertEqual(sum(point["input"] for point in data["series"]),
                         data["tokens"]["input"])
        self.assertEqual(sum(point["total"] for point in data["series"]),
                         data["tokens"]["total"])
        self.assertEqual(sum(row["input_tokens"] for row in data["daily"]),
                         data["tokens"]["input"])
        self.assertEqual(sum(row["total"] for row in data["daily"]),
                         data["tokens"]["total"])
        self.assertEqual(sum(row["input_tokens"] for row in data["agents"]),
                         data["tokens"]["input"])
        self.assertEqual(sum(row["total"] for row in data["agents"]),
                         data["tokens"]["total"])
        self.assertEqual(
            sum(row["tokens"]["input"] for row in data["projects"]),
            data["tokens"]["input"],
        )
        self.assertEqual(sum(row["tokens"]["total"] for row in data["tasks"]),
                         data["tokens"]["total"])
        # The CLI and Prometheus read the same rollup, so they agree to the token.
        self.assertIn(f"tokens: total={TOTAL}", metrics.render_table(data))
        self.assertIn(f'agents_tokens_total{{kind="total"}} {TOTAL}',
                      metrics.render_prometheus(data))

    def test_models_and_text_use_same_semantics(self):
        data = _snapshot({**USAGE, "models": {"deepseek-flash": USAGE}})
        model = data["models"][0]
        self.assertEqual(model["total"], TOTAL)
        self.assertEqual(model["cache_read"], 900_000)
        self.assertEqual(model["input_cache_miss"], CACHE_MISS)
        self.assertEqual(sum(row["total"] for row in data["models"]),
                         data["tokens"]["total"])
        self.assertTrue(data["models_coverage"]["complete"])
        self.assertEqual(data["models_coverage"]["attributed_total"], TOTAL)

        table = metrics.render_table(data)
        self.assertIn(f"tokens: total={TOTAL}", table)
        self.assertIn("cache_hit=900000", table)
        self.assertIn("cache_miss=50000", table)

    def test_run_without_models_dict_is_unattributed_not_missing(self):
        # A usage file can lack ``models`` entirely; the tokens still belong to
        # the headline. models[] must show them instead of silently covering
        # only part of the total.
        data = _snapshot(USAGE)
        rows = {row["model"]: row for row in data["models"]}
        self.assertEqual(list(rows), [metrics.UNATTRIBUTED_MODEL])
        row = rows[metrics.UNATTRIBUTED_MODEL]
        self.assertEqual(row["total"], TOTAL)
        self.assertEqual(row["input_tokens"], 1_000_000)
        self.assertEqual(row["cache_read"], 900_000)
        self.assertEqual(row["input_cache_miss"], CACHE_MISS)
        self.assertEqual(sum(item["total"] for item in data["models"]),
                         data["tokens"]["total"])
        self.assertEqual(data["models_coverage"], {
            "headline_total": TOTAL,
            "attributed_total": 0,
            "unattributed_total": TOTAL,
            "attributed_percent": 0.0,
            "complete": False,
        })
        self.assertIn(
            f"models coverage: 0 of {TOTAL} tokens (0.0%) attributed;"
            f" unattributed={TOTAL}",
            metrics.render_table(data),
        )
        self.assertIn(f"agents_model_tokens_unattributed {TOTAL}",
                      metrics.render_prometheus(data))

    def test_mixed_runs_split_models_coverage(self):
        other = {
            "inputTokens": 2_000_000,
            "cacheReadTokens": 1_000_000,
            "outputTokens": 500,
        }
        data = _snapshot_many([
            {**USAGE, "models": {"deepseek-flash": USAGE}},
            other,
        ])
        rows = {row["model"]: row for row in data["models"]}
        self.assertEqual(rows["deepseek-flash"]["total"], TOTAL)
        self.assertEqual(rows[metrics.UNATTRIBUTED_MODEL]["total"], 2_000_500)
        self.assertEqual(sum(item["total"] for item in data["models"]),
                         data["tokens"]["total"])
        self.assertEqual(data["models_coverage"]["attributed_total"], TOTAL)
        self.assertEqual(data["models_coverage"]["unattributed_total"], 2_000_500)
        self.assertFalse(data["models_coverage"]["complete"])

    def test_partial_models_dict_attributes_remainder(self):
        partial = {
            "inputTokens": 400_000,
            "cacheReadTokens": 300_000,
            "outputTokens": 400,
        }
        data = _snapshot({**USAGE, "models": {"deepseek-flash": partial}})
        rows = {row["model"]: row for row in data["models"]}
        self.assertEqual(rows["deepseek-flash"]["total"], 400_400)
        self.assertEqual(rows[metrics.UNATTRIBUTED_MODEL]["total"], TOTAL - 400_400)
        self.assertEqual(sum(item["total"] for item in data["models"]),
                         data["tokens"]["total"])

    def test_resumed_session_models_are_clipped_to_the_run(self):
        # A resumed run stores the delta at the top level but the provider's
        # cumulative counters under ``models``; the model roll-up must not
        # re-count the previous run's tokens.
        tokens = {
            **USAGE,
            "models": {
                "deepseek-flash": {
                    "inputTokens": 6_000_000,
                    "cacheReadTokens": 5_400_000,
                    "cacheWriteTokens": 300_000,
                    "outputTokens": 6_000,
                }
            },
        }
        data = _snapshot(tokens)
        model = data["models"][0]
        self.assertEqual(model["input_tokens"], 1_000_000)
        self.assertEqual(model["cache_read"], 900_000)
        self.assertEqual(model["output_tokens"], 1_000)
        self.assertEqual(model["input_cache_miss"], CACHE_MISS)
        self.assertEqual(model["total"], TOTAL)
        self.assertEqual(sum(row["total"] for row in data["models"]),
                         data["tokens"]["total"])

    def test_prometheus_emits_total_and_split_kinds(self):
        data = _snapshot(USAGE)
        text = metrics.render_prometheus(data)
        self.assertIn(f'agents_tokens_total{{kind="total"}} {TOTAL}', text)
        self.assertIn('agents_tokens_total{kind="input"} 1000000', text)
        self.assertIn('agents_tokens_total{kind="cache_read"} 900000', text)
        self.assertIn('agents_tokens_total{kind="input_cache_miss"} 50000', text)

        data = _snapshot({**USAGE, "models": {"deepseek-flash": USAGE}})
        text = metrics.render_prometheus(data)
        self.assertIn(
            f'agents_model_tokens{{model="deepseek-flash",kind="total"}} {TOTAL}',
            text,
        )
        self.assertIn(
            'agents_model_tokens{model="deepseek-flash",kind="cache_read"} 900000',
            text,
        )


if __name__ == "__main__":
    unittest.main()
