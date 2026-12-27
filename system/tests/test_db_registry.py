"""Registry upserts must not take the write lock when nothing changed.

``agentsctl status`` and the updater's smoke checks open the DB through
``_open``, which calls ``register_agents``/``register_projects``. Running an
upsert per row unconditionally took the write lock even when nothing changed,
so the hourly update tick's ``status --no-prs`` check queued behind the
supervisor's writes on the multi-GB runtime DB and timed out at 300s
(2026-12-27 powerdesk).

Run with:  python3 -m unittest system.tests.test_db_registry -v
"""

from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import db  # noqa: E402
from agentsctl.config import AgentConfig, Org, ProjectConfig  # noqa: E402


class RegistryWriteTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        self.settings_db = self.home / "runtime" / "db" / "agents.sqlite"
        self.conn = db.connect(self.settings_db)
        self.addCleanup(self.conn.close)
        db.init_db(self.conn)
        self.org = Org(
            agents={
                "main": AgentConfig(name="main", role="Chief of Staff"),
                "ops": AgentConfig(name="ops", role="Org infrastructure engineer"),
            },
            projects={
                "agents": ProjectConfig(
                    slug="agents", repo="Qwarkster/agents", path="../agents"
                )
            },
            schedules=[],
            defaults={},
            source=self.home / "system" / "config" / "org.json",
        )

    def test_unchanged_registry_does_not_wait_for_write_lock(self) -> None:
        db.register_agents(self.conn, self.org, self.home)
        db.register_projects(self.conn, self.org)
        reader = db.connect(self.settings_db)
        self.addCleanup(reader.close)
        reader.execute("PRAGMA busy_timeout=50")
        writer = db.connect(self.settings_db)
        self.addCleanup(writer.close)
        writer.execute("BEGIN IMMEDIATE")
        self.addCleanup(
            lambda: writer.execute("ROLLBACK") if writer.in_transaction else None
        )
        # A write attempt under the held lock fails after 50ms (plus retry);
        # the read-only fast path returns without touching the lock.
        with mock.patch.object(db, "BUSY_RETRY_SECONDS", 0.5):
            started = time.monotonic()
            db.register_agents(reader, self.org, self.home)
            db.register_projects(reader, self.org)
            elapsed = time.monotonic() - started
        self.assertLess(elapsed, 0.5)
        self.assertFalse(reader.in_transaction)

    def test_changed_roster_updates_only_changed_rows(self) -> None:
        db.register_agents(self.conn, self.org, self.home)
        self.conn.execute("UPDATE agents SET updated_at = '2020-01-01T00:00:00Z'")
        changed = Org(
            agents={
                "main": AgentConfig(name="main", role="Chief of Staff"),
                "ops": AgentConfig(name="ops", role="Reliability engineer"),
                "scout": AgentConfig(name="scout", role="Low-context scout"),
            },
            projects=self.org.projects,
            schedules=[],
            defaults={},
            source=self.org.source,
        )
        db.register_agents(self.conn, changed, self.home)
        rows = {
            row["name"]: row
            for row in self.conn.execute("SELECT name, role, updated_at FROM agents")
        }
        self.assertEqual(rows["ops"]["role"], "Reliability engineer")
        self.assertNotEqual(rows["ops"]["updated_at"], "2020-01-01T00:00:00Z")
        self.assertEqual(rows["main"]["role"], "Chief of Staff")
        self.assertEqual(rows["main"]["updated_at"], "2020-01-01T00:00:00Z")
        self.assertEqual(rows["scout"]["role"], "Low-context scout")
        self.assertFalse(self.conn.in_transaction)

    def test_changed_project_updates_row(self) -> None:
        db.register_projects(self.conn, self.org)
        changed = Org(
            agents=self.org.agents,
            projects={
                "agents": ProjectConfig(
                    slug="agents", repo="Qwarkster/agents", path="../agents", lead="pm"
                )
            },
            schedules=[],
            defaults={},
            source=self.org.source,
        )
        db.register_projects(self.conn, changed)
        row = self.conn.execute(
            "SELECT lead, updated_at FROM projects WHERE slug = 'agents'"
        ).fetchone()
        self.assertEqual(row["lead"], "pm")
        self.assertTrue(row["updated_at"])
        self.assertFalse(self.conn.in_transaction)
