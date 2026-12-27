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

from system.agentsctl import db, inbox, memory, runner
from system.agentsctl.config import AgentConfig, Settings
from system.agentsctl.models import AgentResult, Envelope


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


class StatusKeyTtlTests(LifecycleTestCase):
    def test_status_dated_keys_get_a_90_day_default_expiry(self) -> None:
        before = db.utcnow() + timedelta(days=90)
        self.add("standup.2026-12-22", "yesterday's standup")
        self.add("office.triage-20261222", "triage done")
        after = db.utcnow() + timedelta(days=90)

        for key in ("standup.2026-12-22", "office.triage-20261222"):
            expiry = self.row(key)["expires_at"]
            self.assertIsNotNone(expiry)
            moment = db.parse_iso(expiry)
            self.assertGreaterEqual(moment, before.replace(microsecond=0))
            self.assertLessEqual(moment, after.replace(microsecond=0))

    def test_explicit_expiry_wins_and_non_status_keys_stay_durable(self) -> None:
        self.add("triage.2026-12-22", "keep for review", expires_at="2027-01-01")
        self.add("build.2026-12-22", "dated but not status")
        self.add("ops.tick", "undated status key")
        memory.upsert(
            self.conn,
            scope="agent",
            owner="main",
            key="standup.2026-12-22",
            value="explicit durable",
            expires_at=None,
            default_expiry=False,
        )

        self.assertEqual(self.row("triage.2026-12-22")["expires_at"], "2027-01-01")
        self.assertIsNone(self.row("build.2026-12-22")["expires_at"])
        self.assertIsNone(self.row("ops.tick")["expires_at"])
        self.assertIsNone(self.row("standup.2026-12-22")["expires_at"])

    def test_garden_drops_expired_status_lines_from_facts_mirror(self) -> None:
        self.add("standup.2020-01-01", "old status", expires_at="2020-01-02")
        memory.append_fact(
            self.home, "agent", self.profile, "standup.2020-01-01", "old status", source="test"
        )
        self.add("triage.2020-01-01", "still current", expires_at="2999-01-01")
        memory.append_fact(
            self.home, "agent", self.profile, "triage.2020-01-01", "still current", source="test"
        )

        report = memory.garden(self.conn, self.home, {"main": self.profile})

        self.assertEqual(report["expired"], 1)
        facts = (self.profile / "memory" / "facts.md").read_text(encoding="utf-8")
        self.assertNotIn("standup.2020-01-01", facts)
        self.assertIn("triage.2020-01-01", facts)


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

class MemoryQualityControlTests(LifecycleTestCase):
    def test_shared_facts_size_warning_is_reported_and_audited(self) -> None:
        shared = self.home / "shared" / "memory" / "facts.md"
        shared.parent.mkdir(parents=True, exist_ok=True)
        shared.write_bytes(b"x" * (memory.FACTS_WARN_BYTES + 1))

        report = memory.garden(self.conn, self.home, {"main": self.profile})

        warnings = [
            warning
            for warning in report["warnings"]
            if warning["kind"] == "facts_bytes" and warning.get("scope") == "shared"
        ]
        self.assertEqual(len(warnings), 1, report["warnings"])
        self.assertEqual(warnings[0]["path"], str(shared))
        audited = self.conn.execute(
            "SELECT COUNT(*) AS n FROM audit WHERE action = 'memory.size_warning' "
            "AND target = ?",
            (str(shared),),
        ).fetchone()["n"]
        self.assertEqual(audited, 1)

    def test_forget_removes_the_db_row_and_markdown_mirror(self) -> None:
        self.add("standup.old", "obsolete status fact")
        self.add("standup.old", "obsolete shared fact", owner="shared", scope="shared")
        memory.append_fact(
            self.home, "agent", self.profile, "standup.old", "obsolete status fact", source="test"
        )
        memory.append_fact(
            self.home, "shared", self.profile, "standup.old", "obsolete shared fact", source="test"
        )

        report = memory.forget(
            self.conn, self.home, self.profile, "main", "standup.old"
        )

        self.assertEqual(report["deleted"], 2)
        self.assertEqual(report["removed_lines"], 2)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) AS n FROM memories").fetchone()["n"], 0
        )
        agent_facts = (self.profile / "memory" / "facts.md").read_text(encoding="utf-8")
        shared_facts = (
            self.home / "shared" / "memory" / "facts.md"
        ).read_text(encoding="utf-8")
        self.assertNotIn("standup.old", agent_facts)
        self.assertNotIn("standup.old", shared_facts)
        self.assertIsNotNone(self.audit("memory.forget"))

    def test_forget_scope_agent_leaves_shared_fact(self) -> None:
        self.add("same.key", "agent value")
        self.add("same.key", "shared value", owner="shared", scope="shared")

        report = memory.forget(
            self.conn, self.home, self.profile, "main", "same.key", scope="agent"
        )

        self.assertEqual(report["deleted"], 1)
        self.assertIsNone(
            self.conn.execute(
                "SELECT * FROM memories WHERE key = 'same.key' AND scope = 'agent'"
            ).fetchone()
        )
        self.assertIsNotNone(
            self.conn.execute(
                "SELECT * FROM memories WHERE key = 'same.key' AND scope = 'shared'"
            ).fetchone()
        )

    def test_status_key_write_is_rejected(self) -> None:
        for key in (
            "standup.2026-12-23",
            "pr.triage-healthy-2026-12-23",
            "ops.tick",
            "self-improvement.2026-12-23",
        ):
            error = memory.fact_shape_error(key, "healthy")
            self.assertIsNotNone(error, key)
            self.assertIn("run-status", error)

    def test_value_byte_cap_and_dated_ttl_default(self) -> None:
        self.assertIsNotNone(
            memory.fact_shape_error(
                "incident.api", "x" * (memory.FACT_VALUE_MAX_BYTES + 1)
            )
        )
        self.assertIsNone(memory.fact_shape_error("decision.api", "durable"))
        self.assertIsNotNone(memory.fact_shape_error("", "value"))

        now = db.utcnow()
        dated = memory.default_expires_at("incident.api-2026-12-23", None, now=now)
        self.assertEqual(dated, (now + timedelta(days=14)).strftime("%Y-%m-%d"))
        normal = memory.default_expires_at("run.note-2026-12-23", None, now=now)
        self.assertEqual(normal, (now + timedelta(days=30)).strftime("%Y-%m-%d"))
        self.assertIsNone(
            memory.default_expires_at("decision.note-2026-12-23", None, now=now)
        )
        self.assertEqual(
            memory.default_expires_at("run.note-2026-12-23", "2027-01-01", now=now),
            "2027-01-01",
        )

    def test_result_memories_reject_status_keys_and_derive_dated_ttl(self) -> None:
        agent = AgentConfig(name="main", role="main")
        message = {"id": "msg_quality1"}
        result = AgentResult(
            status="done",
            summary="ok",
            memories=[
                {"key": "standup.2026-12-23", "value": "all healthy", "scope": "agent"},
                {
                    "key": "incident.api-2026-12-23",
                    "value": "api latency spike",
                    "scope": "shared",
                },
                {"key": "decision.keep", "value": "durable decision", "scope": "shared"},
            ],
        )

        runner._persist_memories(self.conn, self.settings, agent, message, "run_q", result)

        self.assertIsNone(self.row("standup.2026-12-23"))
        incident = self.row("incident.api-2026-12-23")
        self.assertIsNotNone(incident)
        self.assertIsNotNone(incident["expires_at"])
        self.assertIsNone(self.row("decision.keep")["expires_at"])
        invalid = self.audit("memory.invalid")
        self.assertIsNotNone(invalid)
        self.assertIn("standup.2026-12-23", invalid["detail_json"])
        shared_facts = (
            self.home / "shared" / "memory" / "facts.md"
        ).read_text(encoding="utf-8")
        self.assertNotIn("standup.2026-12-23", shared_facts)
        self.assertIn("decision.keep", shared_facts)
