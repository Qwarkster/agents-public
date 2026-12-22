"""SI-131: every cancel carries a named code and metrics reports coverage.

Run with:  python3 -m unittest system.tests.test_cancel_coverage -v
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import db, inbox, metrics  # noqa: E402


class CancelCoverageTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.conn = db.connect(Path(self.tmp.name) / "agents.sqlite")
        self.addCleanup(self.conn.close)
        db.init_db(self.conn)

    def _insert(self, message_id: str, *, state: str = "queued") -> str:
        now = db.iso()
        self.conn.execute(
            "INSERT INTO messages (id, root_id, sender, recipient, type, subject,"
            " body, state, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (message_id, message_id, "main", "ops", "task", "work", "", state, now, now),
        )
        return message_id

    def _row(self, message_id: str):
        return self.conn.execute(
            "SELECT * FROM messages WHERE id = ?", (message_id,)
        ).fetchone()

    def test_cancel_without_a_code_defaults_to_a_named_code(self) -> None:
        message_id = self._insert("msg_cancel_1")
        inbox.set_state(
            self.conn, message_id, "cancelled", reason="operator stopped it"
        )
        row = self._row(message_id)
        self.assertEqual(row["cancel_reason"], "operator stopped it")
        detail = json.loads(row["cancel_detail"])
        self.assertEqual(detail["code"], inbox.DEFAULT_CANCEL_CODE)
        self.assertIn(detail["code"], inbox.CANCEL_CODES)

    def test_cancel_without_a_reason_names_reason_and_code(self) -> None:
        message_id = self._insert("msg_cancel_2")
        inbox.set_state(self.conn, message_id, "cancelled")
        row = self._row(message_id)
        self.assertEqual(row["cancel_reason"], "unspecified")
        self.assertEqual(json.loads(row["cancel_detail"])["code"], "unspecified")

    def test_explicit_code_survives_a_re_cancel_without_one(self) -> None:
        message_id = self._insert("msg_cancel_3")
        inbox.set_state(
            self.conn, message_id, "cancelled", reason="duplicate of x", code="duplicate"
        )
        inbox.set_state(self.conn, message_id, "cancelled")
        row = self._row(message_id)
        detail = json.loads(row["cancel_detail"])
        self.assertEqual(detail["code"], "duplicate")
        self.assertEqual(detail["text"], "duplicate of x")
        self.assertEqual(row["cancel_reason"], "duplicate of x")

    def test_invalid_code_is_rejected(self) -> None:
        message_id = self._insert("msg_cancel_4")
        with self.assertRaises(ValueError):
            inbox.set_state(self.conn, message_id, "cancelled", code="not-a-code")

    def test_metrics_reports_coverage_and_explains_unrecorded_rows(self) -> None:
        coded = self._insert("msg_cancel_5")
        inbox.set_state(self.conn, coded, "cancelled", reason="dup", code="duplicate")
        defaulted = self._insert("msg_cancel_6")
        inbox.set_state(self.conn, defaulted, "cancelled")
        # A row cancelled before the reason/code columns were written.
        legacy = self._insert("msg_cancel_7")
        now = db.iso()
        self.conn.execute(
            "UPDATE messages SET state = 'cancelled', completed_at = ?,"
            " cancel_reason = NULL, cancel_detail = NULL WHERE id = ?",
            (now, legacy),
        )

        data = metrics.cancellations(self.conn, days=14)
        self.assertEqual(data["total"], 3)
        self.assertEqual(data["by_reason"]["unrecorded"], 1)
        self.assertEqual(data["by_code"]["unrecorded"], 1)
        coverage = data["coverage"]
        self.assertEqual(coverage["total"], 3)
        self.assertEqual(coverage["reason_recorded"], 2)
        self.assertEqual(coverage["reason_unrecorded"], 1)
        self.assertEqual(coverage["code_recorded"], 2)
        self.assertEqual(coverage["code_unrecorded"], 1)
        self.assertAlmostEqual(coverage["reason_ratio"], round(2 / 3, 4))
        self.assertAlmostEqual(coverage["code_ratio"], round(2 / 3, 4))
        self.assertIn("no recoverable reason", coverage["explanation"])
        lifetime = data["lifetime"]
        self.assertEqual(lifetime["total"], 3)
        self.assertEqual(lifetime["reason_unrecorded"], 1)
        self.assertEqual(lifetime["code_unrecorded"], 1)
        self.assertIn("no recoverable reason", lifetime["explanation"])

    def test_metrics_table_prints_coverage(self) -> None:
        message_id = self._insert("msg_cancel_8")
        inbox.set_state(self.conn, message_id, "cancelled", reason="dup", code="duplicate")
        text = metrics.render_table(metrics.snapshot(self.conn, days=14))
        self.assertIn("coverage: reason 1/1", text)
        self.assertIn("code 1/1", text)
        self.assertIn("lifetime: 1 cancelled; reason unrecorded=0", text)


if __name__ == "__main__":
    unittest.main()
