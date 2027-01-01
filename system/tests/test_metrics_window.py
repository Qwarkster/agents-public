"""SI-105/SI-135: the ``metrics`` messages block follows the ``--days`` window.

Before SI-105 the ``messages`` aggregate grouped every row, so a 7d read and a
14d read returned identical lifetime counts. The block now filters on
``created_at >= since`` (the same anchor the run window uses). Queue depth
(``queued``/``running``) and ``oldest_queued_seconds`` stay current gauges: a
queued message older than the window still needs a worker.

SI-135 pins the anchor itself: ``since`` is the first series bucket's
``start``, not ``now - days``, so a 14d read spans at most 14 whole UTC days
and the ``messages`` block counts the same bucket edges as the bars.
"""

from __future__ import annotations

import sqlite3
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import db, metrics  # noqa: E402

FIXED_NOW = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE messages (id TEXT PRIMARY KEY, recipient TEXT NOT NULL,"
        " state TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT,"
        " completed_at TEXT, idempotency_key TEXT, cancel_reason TEXT,"
        " cancel_detail TEXT, not_before TEXT)"
    )
    conn.execute(
        "CREATE TABLE runs (id TEXT PRIMARY KEY, message_id TEXT, agent TEXT,"
        " status TEXT, credits REAL, tokens_json TEXT, started_at TEXT)"
    )
    conn.execute("CREATE TABLE agents (name TEXT, role TEXT, state TEXT)")
    conn.execute("CREATE TABLE schedules (id TEXT)")
    return conn


class MessageWindowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = _connect()
        self.addCleanup(self.conn.close)

    def message(
        self,
        message_id: str,
        state: str,
        created_at: datetime,
        not_before: datetime | None = None,
    ) -> None:
        self.conn.execute(
            "INSERT INTO messages (id, recipient, state, created_at, not_before)"
            " VALUES (?, 'main', ?, ?, ?)",
            (
                message_id,
                state,
                db.iso(created_at),
                db.iso(not_before) if not_before is not None else None,
            ),
        )

    def pair(self, message_id: str, at: datetime) -> None:
        """One message and the single run it produced, both stamped at ``at``."""
        self.message(message_id, "done", at)
        self.conn.execute(
            "INSERT INTO runs (id, message_id, agent, status, tokens_json,"
            " started_at) VALUES (?, ?, 'main', 'completed', '{}', ?)",
            (message_id, message_id, db.iso(at)),
        )

    def snapshot(self, days: int) -> dict:
        with mock.patch.object(db, "utcnow", return_value=FIXED_NOW):
            return metrics.snapshot(self.conn, days=days)

    def test_seven_days_drops_a_message_older_than_the_window(self) -> None:
        self.message("m-old", "done", FIXED_NOW - timedelta(days=12))
        self.message("m-recent", "done", FIXED_NOW - timedelta(days=2))

        seven = self.snapshot(7)
        fourteen = self.snapshot(14)

        self.assertEqual(seven["messages"], {"done": 1})
        self.assertEqual(fourteen["messages"], {"done": 2})
        self.assertEqual(seven["since"], "2026-11-22T00:00:00Z")
        self.assertEqual(fourteen["since"], "2026-11-15T00:00:00Z")

    def test_per_state_counts_use_the_same_window(self) -> None:
        self.message("m-old", "done", FIXED_NOW - timedelta(days=12))
        self.message("m-recent", "cancelled", FIXED_NOW - timedelta(days=2))

        seven = self.snapshot(7)

        self.assertEqual(seven["messages"], {"cancelled": 1})
        self.assertNotIn("done", seven["messages"])

    def test_per_agent_counts_use_the_same_window(self) -> None:
        self.message("m-old", "done", FIXED_NOW - timedelta(days=12))
        self.message("m-recent", "done", FIXED_NOW - timedelta(days=2))

        main = next(item for item in self.snapshot(7)["agents"] if item["name"] == "main")

        self.assertEqual(main["messages"], {"done": 1})

    def test_message_at_the_window_edge_counts(self) -> None:
        self.message("m-edge", "queued", datetime(2026, 11, 22, 0, 0, tzinfo=timezone.utc))

        self.assertEqual(self.snapshot(7)["messages"], {"queued": 1})

    def test_bucket_edges_land_in_messages_and_series_the_same(self) -> None:
        # SI-135: a paired message+run just outside either end of the bars is
        # counted by ``messages`` and ``series`` alike, because ``since`` is the
        # first bucket's ``start``. Anchoring on ``now - 7d`` instead would put
        # part of one bucket before the first bar and still count its message.
        first = datetime(2026, 11, 22, 0, 0, tzinfo=timezone.utc)
        last_end = datetime(2026, 11, 29, 0, 0, tzinfo=timezone.utc)
        self.pair("m-before-first-bucket", first - timedelta(seconds=1))
        self.pair("m-after-last-bucket", last_end + timedelta(seconds=1))

        data = self.snapshot(7)

        self.assertEqual(data["since"], data["series"][0]["start"])
        self.assertEqual(sum(data["messages"].values()), 1)
        self.assertEqual(sum(point["runs"] for point in data["series"]), 1)

    def test_fourteen_days_is_shorter_than_twenty_one(self) -> None:
        self.message("m-16d", "done", FIXED_NOW - timedelta(days=16))
        self.message("m-1d", "done", FIXED_NOW - timedelta(days=1))

        fourteen = self.snapshot(14)
        twenty_one = self.snapshot(21)

        self.assertEqual(sum(fourteen["messages"].values()), 1)
        self.assertEqual(sum(twenty_one["messages"].values()), 2)
        # SI-135: 14 bars of one UTC day each end at the last bar's end, so the
        # window is exactly 14 whole days, never 14 days plus a partial bucket.
        span = (
            db.parse_iso(fourteen["series"][-1]["start"])
            + timedelta(days=1)
            - db.parse_iso(fourteen["since"])
        )
        self.assertEqual(span, timedelta(days=14))

    def test_queue_gauges_stay_current(self) -> None:
        self.message("m-old-queued", "queued", FIXED_NOW - timedelta(days=12))
        self.message("m-new-queued", "queued", FIXED_NOW - timedelta(days=2))

        data = self.snapshot(7)

        self.assertEqual(data["messages"], {"queued": 1})
        self.assertEqual(data["queued"], 2)
        self.assertGreaterEqual(data["oldest_queued_seconds"], 12 * 86400 - 60)

    def test_deferred_queued_rows_do_not_age_the_queue(self) -> None:
        self.message(
            "m-old-held",
            "queued",
            FIXED_NOW - timedelta(days=12),
            not_before=FIXED_NOW + timedelta(hours=3),
        )
        # not_before == now is eligible, matching the claim predicate.
        self.message(
            "m-ready",
            "queued",
            FIXED_NOW - timedelta(days=2),
            not_before=FIXED_NOW,
        )

        data = self.snapshot(7)

        self.assertEqual(data["queued"], 2)
        self.assertEqual(data["oldest_queued_seconds"], 2 * 86400)

    def test_all_queued_deferred_reports_null_oldest(self) -> None:
        self.message(
            "m-held-old",
            "queued",
            FIXED_NOW - timedelta(days=12),
            not_before=FIXED_NOW + timedelta(hours=3),
        )
        self.message(
            "m-held-new",
            "queued",
            FIXED_NOW - timedelta(days=2),
            not_before=FIXED_NOW + timedelta(hours=1),
        )

        data = self.snapshot(7)

        self.assertEqual(data["queued"], 2)
        self.assertIsNone(data["oldest_queued_seconds"])

    def test_missing_messages_table_still_reports_zero(self) -> None:
        conn = _connect()
        conn.execute("DROP TABLE messages")
        self.addCleanup(conn.close)
        with mock.patch.object(db, "utcnow", return_value=FIXED_NOW):
            data = metrics.snapshot(conn, days=7)
        self.assertEqual(data["messages"], {})
        self.assertEqual(data["queued"], 0)


if __name__ == "__main__":
    unittest.main()
