"""Fast init must apply the outbox transport migration on old databases."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from system.agentsctl import db


class OutboxTransportMigrationTests(unittest.TestCase):
    def test_fast_init_adds_transport_to_a_stamped_database(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            conn = db.connect(Path(tmp) / "old.sqlite")
            db.init_db(conn)
            conn.execute("ALTER TABLE outbox DROP COLUMN transport")
            conn.execute("ALTER TABLE outbox DROP COLUMN next_attempt_at")
            conn.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION - 1}")

            db.init_db(conn, fast=True)

            columns = {row["name"] for row in conn.execute("PRAGMA table_info(outbox)")}
            self.assertIn("transport", columns)
            self.assertIn("next_attempt_at", columns)
            self.assertEqual(
                conn.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION
            )
            conn.close()
