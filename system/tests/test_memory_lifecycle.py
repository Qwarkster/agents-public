"""R7: fact TTL expiry, citation protection and near-duplicate merge.

Run with:
    python3 -m unittest system.tests.test_memory_lifecycle -v
"""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from system.agentsctl import db, inbox, memory
from system.agentsctl.config import Settings
from system.agentsctl.models import Envelope


class LifecycleTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.profile = self.home / "agents" / "main"

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def add(
        self,
        key: str,
        value: str,
        *,
        owner: str = "main",
        scope: str = "agent",
        confidence: float = 0.7,
        expires_at: str | None = None,
    ) -> None:
        memory.upsert(
            self.conn,
            scope=scope,
            owner=owner,
            key=key,
            value=value,
            confidence=confidence,
            expires_at=expires_at,
        )

    def row(self, key: str):
        return self.conn.execute("SELECT * FROM memories WHERE key = ?", (key,)).fetchone()

    def audit(self, action: str):
        return self.conn.execute(
            "SELECT * FROM audit WHERE action = ? ORDER BY id DESC LIMIT 1", (action,)
        ).fetchone()

    def write_backlog(self, notes: str) -> None:
        path = self.home / "org" / "SELF-IMPROVEMENT.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "## Backlog\n\n"
            "| ID | Area | Item | Size | Status | Notes |\n"
            "|---|---|---|---|---|---|\n"
            f"| SI-001 | memory | rotate journals | M | in_progress | {notes} |\n",
            encoding="utf-8",
        )


class FactExpiryTests(LifecycleTestCase):
    def test_expired_fact_is_deleted_and_audited(self) -> None:
        self.add("trial.feature", "trial window closed", expires_at="2020-01-01")
        self.add("live.fact", "keep this", expires_at="2999-01-01")

        report = memory.garden(self.conn, self.home, {"main": self.profile})

        self.assertEqual(report["expired"], 1)
        self.assertEqual(report["expired_keys"], ["trial.feature"])
        self.assertIsNone(self.row("trial.feature"))
        self.assertIsNotNone(self.row("live.fact"))
        audit = self.audit("memory.garden.expire")
        self.assertIsNotNone(audit)
        detail = json.loads(audit["detail_json"])
        self.assertIn("trial.feature", detail["keys"])

    def test_fact_cited_by_in_progress_backlog_row_is_protected(self) -> None:
        self.write_backlog("see decision.cited-fact before deleting")
        self.add("decision.cited-fact", "interim decision", expires_at="2020-01-01")

        report = memory.garden(self.conn, self.home, {"main": self.profile})

        self.assertEqual(report["expired"], 0)
        self.assertEqual(report["expiry_protected"], 1)
        self.assertIsNotNone(self.row("decision.cited-fact"))

    def test_fact_cited_by_live_message_is_protected(self) -> None:
        mailbox = inbox.Mailbox(self.settings.mail_dir)
        inbox.enqueue(
            self.conn,
            Envelope.from_dict(
                {
                    "to": "main",
                    "from": "human",
                    "type": "task",
                    "subject": "finish the trial rollout",
                    "body": "this ticket depends on trial.feature staying visible",
                }
            ),
            mailbox,
            ["main"],
        )
        self.add("trial.feature", "trial window closed", expires_at="2020-01-01")

        report = memory.garden(self.conn, self.home, {"main": self.profile})

        self.assertEqual(report["expired"], 0)
        self.assertEqual(report["expiry_protected"], 1)
        self.assertIsNotNone(self.row("trial.feature"))

    def test_dry_run_counts_expired_without_deleting(self) -> None:
        self.add("trial.feature", "trial window closed", expires_at="2020-01-01")

        report = memory.garden(self.conn, self.home, {"main": self.profile}, dry_run=True)

        self.assertEqual(report["expired"], 1)
        self.assertIsNotNone(self.row("trial.feature"))
        self.assertIsNone(self.audit("memory.garden.expire"))

    def test_upsert_keeps_the_existing_ttl_when_omitted(self) -> None:
        self.add("trial.feature", "first", expires_at="2027-01-01")
        self.add("trial.feature", "second")

        row = self.row("trial.feature")
        self.assertEqual(row["value"], "second")
        self.assertEqual(row["expires_at"], "2027-01-01")

    def test_expires_after_days_is_a_date(self) -> None:
        moment = db.utcnow()
        value = memory.expires_after_days(7, moment)
        expected = (moment + timedelta(days=7)).strftime("%Y-%m-%d")
        self.assertEqual(value, expected)

    def test_normalize_expires_at_accepts_date_and_instant(self) -> None:
        self.assertEqual(memory.normalize_expires_at("2026-12-01"), "2026-12-01")
        self.assertEqual(
            memory.normalize_expires_at("2026-12-01T10:00:00"),
            "2026-12-01T10:00:00Z",
        )
        self.assertIsNone(memory.normalize_expires_at("none"))
        with self.assertRaises(ValueError):
            memory.normalize_expires_at("next tuesday")


class NearDuplicateMergeTests(LifecycleTestCase):
    def test_same_value_near_keys_merge_into_the_best_row(self) -> None:
        self.add("policy.merge", "leads merge on green", confidence=0.8)
        self.add("policy-merge-behavior", "leads merge on green", confidence=0.6)

        report = memory.garden(self.conn, self.home, {"main": self.profile})

        self.assertEqual(report["near_merged_keys"], 1)
        self.assertEqual(report["near_deleted"], 1)
        rows = self.conn.execute("SELECT key, confidence FROM memories").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["key"], "policy.merge")
        self.assertAlmostEqual(rows[0]["confidence"], 0.8)
        self.assertIsNotNone(self.audit("memory.near-merge"))

    def test_different_values_are_not_merged(self) -> None:
        self.add("policy.merge", "leads merge on green")
        self.add("policy-merge-behavior", "leads merge on approval only")

        report = memory.garden(self.conn, self.home, {"main": self.profile})

        self.assertEqual(report["near_merged_keys"], 0)
        self.assertEqual(len(self.conn.execute("SELECT id FROM memories").fetchall()), 2)

    def test_different_owners_are_not_merged(self) -> None:
        self.add("policy.merge", "leads merge on green", owner="main")
        self.add("policy-merge-behavior", "leads merge on green", owner="pm")

        report = memory.garden(self.conn, self.home, {"main": self.profile})

        self.assertEqual(report["near_merged_keys"], 0)
        self.assertEqual(len(self.conn.execute("SELECT id FROM memories").fetchall()), 2)

    def test_dry_run_counts_without_deleting(self) -> None:
        self.add("policy.merge", "leads merge on green", confidence=0.8)
        self.add("policy-merge-behavior", "leads merge on green", confidence=0.6)

        report = memory.garden(self.conn, self.home, {"main": self.profile}, dry_run=True)

        self.assertEqual(report["near_merged_keys"], 1)
        self.assertEqual(len(self.conn.execute("SELECT id FROM memories").fetchall()), 2)


class FactLifecycleMigrationTests(unittest.TestCase):
    def test_expires_at_is_added_to_an_existing_database_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            conn = db.connect(Path(tmp) / "old.sqlite")
            db.init_db(conn)
            conn.execute("ALTER TABLE memories DROP COLUMN expires_at")
            conn.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION - 1}")

            db.init_db(conn, fast=True)
            db.init_db(conn, fast=True)

            columns = {row["name"] for row in conn.execute("PRAGMA table_info(memories)")}
            self.assertIn("expires_at", columns)
            self.assertEqual(
                conn.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION
            )
            conn.close()
