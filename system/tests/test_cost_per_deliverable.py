"""SI-123: estimated USD per merged PR and per artifact for the window."""

from __future__ import annotations

import json
import unittest
from datetime import timedelta
from pathlib import Path
from tempfile import mkdtemp

from system.agentsctl import db, metrics


def _write_merge_intents(home: Path, count: int, stamp: str) -> None:
    run_dir = home / "runtime" / "out" / "run_fixture"
    run_dir.mkdir(parents=True)
    lines = [
        json.dumps(
            {
                "ts": stamp,
                "event": "merge-intent",
                "run_id": "run_fixture",
                "agent": "pm",
                "repo": "Qwarkster/agents",
                "pr": number,
                "head": f"sha{number}",
                "base": "main",
            }
        )
        for number in range(1, count + 1)
    ]
    (run_dir / metrics.MERGE_INTENT_FILENAME).write_text(
        "\n".join(lines) + "\n", encoding="utf-8"
    )


def _write_artifact(home: Path, created_at: str) -> None:
    directory = home / "shared" / "artifacts" / "2026-12" / "art-20261211-abcdef"
    directory.mkdir(parents=True)
    (directory / "meta.json").write_text(
        json.dumps(
            {
                "id": "art-20261211-abcdef",
                "type": "image",
                "created_at": created_at,
                "title": "fixture",
            }
        ),
        encoding="utf-8",
    )


class CostPerDeliverableTests(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Path(mkdtemp(prefix="si-123-home-"))
        self.now = db.utcnow()
        self.stamp = db.iso(self.now - timedelta(hours=1))
        self.conn = db.connect(":memory:", timeout=1)
        db.init_db(self.conn)
        self.conn.execute(
            "INSERT INTO messages (id, root_id, sender, recipient, type, state,"
            " subject, created_at, updated_at)"
            " VALUES ('msg_fixture', 'msg_fixture', 'pm', 'ops', 'task', 'done',"
            " 'fixture', ?, ?)",
            (self.stamp, self.stamp),
        )
        self.conn.execute(
            "INSERT INTO runs (id, message_id, agent, status, tokens_json, started_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (
                "run_fixture",
                "msg_fixture",
                "ops",
                "completed",
                json.dumps(
                    {
                        "inputTokens": 1_000_000,
                        "outputTokens": 0,
                        "cacheReadTokens": 0,
                        "cacheWriteTokens": 0,
                        "reasoningTokens": 0,
                    }
                ),
                self.stamp,
            ),
        )

    def tearDown(self) -> None:
        self.conn.close()

    def test_two_merges_and_one_artifact_produce_the_expected_ratios(self) -> None:
        _write_merge_intents(self.home, 2, self.stamp)
        _write_artifact(self.home, self.stamp)
        data = metrics.snapshot(self.conn, days=7, home=self.home)

        usd = data["cost"]["est_usd"]
        self.assertGreater(usd, 0)
        self.assertEqual(2, data["deliverables"]["merges"])
        self.assertEqual(1, data["deliverables"]["artifacts"])
        self.assertEqual(round(usd / 2, 4), data["cost_per_merge"])
        self.assertEqual(round(usd, 4), data["cost_per_artifact"])

    def test_no_deliverables_reports_none_not_zero(self) -> None:
        data = metrics.snapshot(self.conn, days=7, home=self.home)
        self.assertEqual(0, data["deliverables"]["merges"])
        self.assertIsNone(data["cost_per_merge"])
        self.assertIsNone(data["cost_per_artifact"])

    def test_snapshot_without_home_still_reports_the_keys(self) -> None:
        data = metrics.snapshot(self.conn, days=7)
        self.assertIn("cost_per_merge", data)
        self.assertIn("cost_per_artifact", data)
        self.assertIsNone(data["cost_per_merge"])


if __name__ == "__main__":
    unittest.main()
