"""Tests for off-loop zero-LLM scheduler jobs, deadlines and events plans.

Run with: python3 -m unittest system.tests.test_scheduler_jobs -v
"""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "system"))

from agentsctl import db, metrics_views, scheduler, selfcheck  # noqa: E402
from agentsctl.config import AgentConfig, Org, Settings  # noqa: E402
from agentsctl.supervisor import Supervisor  # noqa: E402


class EventsIndexPlanTests(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = db.connect(":memory:")
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        # This fixture only exercises query plans, not message FK integrity.
        self.conn.execute("PRAGMA foreign_keys=OFF")
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, status, started_at)"
            " VALUES ('run_1', 'msg_1', 'main', 'done', '2026-12-25T00:00:00Z')"
        )
        for seq, event_type in enumerate(
            (
                "tool.execution_complete",
                "tool.denied",
                "assistant.turn_retry",
                "guard.routed",
                "session.skills_loaded",
            ),
            start=1,
        ):
            self.conn.execute(
                "INSERT INTO events(run_id, seq, ts, type, payload)"
                " VALUES ('run_1', ?, '2026-12-25T00:00:01Z', ?, ?)",
                (seq, event_type, json.dumps({"data": {}})),
            )

    def test_events_type_run_index_exists(self) -> None:
        names = {
            row["name"]
            for row in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'events'"
            )
        }
        self.assertIn("idx_events_type_run", names)

    def test_snapshot_events_queries_use_type_run_index(self) -> None:
        metrics_views.install(self.conn)
        since = "2026-12-19T00:00:00Z"
        queries = [
            (
                "SELECT events.run_id, events.seq, events.payload FROM events"
                " JOIN runs ON runs.id = events.run_id"
                " WHERE runs.started_at >= ? AND events.type = 'tool.execution_complete'"
                " AND events.payload LIKE ?",
                (since, '%"success": false%'),
            ),
            (
                "SELECT events.run_id, events.payload FROM events"
                " JOIN runs ON runs.id = events.run_id"
                " WHERE runs.started_at >= ? AND events.type = 'tool.denied'",
                (since,),
            ),
            (
                "SELECT events.run_id, events.payload FROM events"
                " JOIN runs ON runs.id = events.run_id"
                " WHERE runs.started_at >= ? AND events.type = 'assistant.turn_retry'",
                (since,),
            ),
            (
                "SELECT events.run_id, events.payload FROM events"
                " JOIN runs ON runs.id = events.run_id"
                " WHERE runs.started_at >= ? AND events.type = 'guard.routed'",
                (since,),
            ),
            (
                "SELECT events.run_id, events.type, events.payload FROM events"
                " JOIN runs ON runs.id = events.run_id"
                " WHERE runs.started_at >= ? AND events.type IN (?, ?)",
                (since, "session.skills_loaded", "session.skill_load_fail"),
            ),
        ]
        for query, params in queries:
            plan = " ".join(
                str(tuple(row))
                for row in self.conn.execute("EXPLAIN QUERY PLAN " + query, params)
            )
            self.assertIn("idx_events_type_run", plan)
            self.assertNotIn("SCAN main.events", plan)

    def test_migration_from_v14_adds_index_under_fast_init(self) -> None:
        conn = db.connect(":memory:")
        self.addCleanup(conn.close)
        db.init_db(conn)
        conn.execute("DROP INDEX idx_events_type_run")
        conn.execute("PRAGMA user_version = 14")
        db.init_db(conn, fast=True)
        self.assertEqual(
            conn.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION
        )
        index = conn.execute(
            "SELECT name FROM sqlite_master"
            " WHERE type = 'index' AND name = 'idx_events_type_run'"
        ).fetchone()
        self.assertIsNotNone(index)


class BackgroundJobsTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        self.now = datetime(2026, 12, 26, 16, 0, tzinfo=timezone.utc)

    @staticmethod
    def _sleep_command(seconds: float):
        return [sys.executable, "-c", f"import time; time.sleep({seconds})"]

    def _wait_reap(self, jobs: scheduler.BackgroundJobs, timeout: float = 5.0):
        deadline = time.monotonic() + timeout
        events: list[dict] = []
        while time.monotonic() < deadline:
            events.extend(jobs.reap(self.conn))
            if not jobs.active():
                return events
            time.sleep(0.05)
        return events

    def test_default_timeout_is_bounded_below_1800s(self) -> None:
        self.assertLessEqual(scheduler.DEFAULT_JOB_TIMEOUT_SECONDS, 1800)
        self.assertEqual(scheduler.BackgroundJobs(self.settings).timeout, 600)
        bounded = Settings(
            home=self.home, file_env={}, env={"AGENTS_SCHED_JOB_TIMEOUT": "120"}
        )
        self.assertEqual(scheduler.BackgroundJobs(bounded).timeout, 120)

    def test_submit_is_non_blocking_and_duplicate_is_busy(self) -> None:
        jobs = scheduler.BackgroundJobs(self.settings, timeout=30)
        with mock.patch.object(jobs, "_command", return_value=self._sleep_command(10)):
            started = time.monotonic()
            first = jobs.submit("metrics-v2-shadow", "sched_metrics", "2026-12-26T16:00:00Z", self.now)
            elapsed = time.monotonic() - started
            self.assertLess(elapsed, 1.0)
            self.assertTrue(first["async"])
            second = jobs.submit("metrics-v2-shadow", "sched_metrics", "2026-12-26T16:00:00Z", self.now)
            self.assertTrue(second.get("busy"))
            self.assertEqual(second["pid"], first["pid"])
        self.addCleanup(jobs.stop)
        self.assertEqual(len(jobs.active()), 1)
        jobs.stop()
        self.assertEqual(jobs.active(), [])

    def test_timeout_kills_job_and_audits(self) -> None:
        jobs = scheduler.BackgroundJobs(self.settings, timeout=0.3, grace=0.5)
        with mock.patch.object(jobs, "_command", return_value=self._sleep_command(30)):
            info = jobs.submit("worktree-lifecycle", "sched_wt", "slot", self.now)
        time.sleep(0.5)
        events = jobs.reap(self.conn)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["job"], "worktree-lifecycle")
        self.assertEqual(events[0]["timeout_seconds"], 0.3)
        self.assertEqual(jobs.active(), [])
        audit = self.conn.execute(
            "SELECT target, detail_json FROM audit WHERE action = 'schedule.timeout'"
        ).fetchone()
        self.assertIsNotNone(audit)
        self.assertEqual(audit["target"], "sched_wt")
        self.assertEqual(db.loads(audit["detail_json"], {})["job"], "worktree-lifecycle")
        self.assertGreater(info["pid"], 0)

    def test_nonzero_exit_is_audited_as_schedule_error(self) -> None:
        jobs = scheduler.BackgroundJobs(self.settings, timeout=5)
        with mock.patch.object(
            jobs, "_command", return_value=[sys.executable, "-c", "import sys; sys.exit(3)"]
        ):
            jobs.submit("public-sync", "sched_sync", "slot", self.now)
        events = self._wait_reap(jobs)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["exit"], 3)
        audit = self.conn.execute(
            "SELECT target, detail_json FROM audit WHERE action = 'schedule.error'"
        ).fetchone()
        self.assertIsNotNone(audit)
        self.assertEqual(audit["target"], "sched_sync")
        self.assertEqual(db.loads(audit["detail_json"], {})["exit"], 3)

    def test_successful_job_is_reaped_without_error(self) -> None:
        jobs = scheduler.BackgroundJobs(self.settings, timeout=5)
        with mock.patch.object(
            jobs, "_command", return_value=[sys.executable, "-c", "print('ok')"]
        ):
            jobs.submit("metrics-v2-shadow", "sched_metrics", "slot", self.now)
        events = self._wait_reap(jobs)
        self.assertEqual(events, [])
        self.assertEqual(jobs.active(), [])
        count = self.conn.execute(
            "SELECT COUNT(*) AS n FROM audit WHERE action IN ('schedule.error', 'schedule.timeout')"
        ).fetchone()["n"]
        self.assertEqual(count, 0)


class FireDueJobRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        self.org = Org(
            agents={"main": AgentConfig(name="main", role="Chief of Staff")},
            projects={},
            schedules=[],
            defaults={},
            source=self.home / "system" / "config" / "org.json",
        )
        self.spec = {
            "id": "sched_metrics_v2_shadow",
            "job": "metrics-v2-shadow",
            "agent": "ops",
            "every": "15m",
            "location": "home",
            "enabled": True,
            "priority": "low",
        }

    def test_next_run_is_persisted_before_job_runner_is_called(self) -> None:
        now = datetime(2026, 12, 26, 16, 15, tzinfo=timezone.utc)
        self.conn.execute(
            "INSERT INTO schedules(id, agent, spec_json, next_run, last_run, enabled, updated_at)"
            " VALUES (?, ?, ?, ?, NULL, 1, ?)",
            (
                self.spec["id"],
                self.spec["agent"],
                db.dumps(self.spec),
                db.iso(now),
                db.iso(now),
            ),
        )
        calls: list[tuple] = []

        def runner(job, schedule_id, slot, fire_now):
            row = self.conn.execute(
                "SELECT next_run, last_run FROM schedules WHERE id = ?",
                (schedule_id,),
            ).fetchone()
            calls.append((job, schedule_id, slot, row["next_run"], row["last_run"]))
            return {"async": True, "pid": 1}

        with mock.patch.object(
            scheduler.metrics_shadow, "run", side_effect=AssertionError("ran inline")
        ):
            fired = scheduler.fire_due(
                self.conn, self.org, self.settings, now=now, location="home",
                job_runner=runner,
            )
        self.assertEqual(fired, [])
        self.assertEqual(len(calls), 1)
        job, schedule_id, slot, next_run, last_run = calls[0]
        self.assertEqual(job, "metrics-v2-shadow")
        self.assertEqual(schedule_id, self.spec["id"])
        self.assertEqual(slot, db.iso(now))
        self.assertEqual(next_run, "2026-12-26T16:30:00Z")
        self.assertEqual(last_run, db.iso(now))
        row = self.conn.execute(
            "SELECT next_run FROM schedules WHERE id = ?", (self.spec["id"],)
        ).fetchone()
        self.assertEqual(row["next_run"], "2026-12-26T16:30:00Z")
        audit = self.conn.execute(
            "SELECT detail_json FROM audit WHERE action = 'schedule.job.dispatch'"
        ).fetchone()
        self.assertIsNotNone(audit)
        self.assertEqual(db.loads(audit["detail_json"], {})["job"], "metrics-v2-shadow")

    def test_runner_exception_does_not_lose_next_run(self) -> None:
        now = datetime(2026, 12, 26, 16, 15, tzinfo=timezone.utc)
        self.conn.execute(
            "INSERT INTO schedules(id, agent, spec_json, next_run, last_run, enabled, updated_at)"
            " VALUES (?, ?, ?, ?, NULL, 1, ?)",
            (
                self.spec["id"],
                self.spec["agent"],
                db.dumps(self.spec),
                db.iso(now),
                db.iso(now),
            ),
        )

        def runner(*args):
            raise OSError("spawn failed")

        scheduler.fire_due(
            self.conn, self.org, self.settings, now=now, location="home",
            job_runner=runner,
        )
        row = self.conn.execute(
            "SELECT next_run FROM schedules WHERE id = ?", (self.spec["id"],)
        ).fetchone()
        self.assertEqual(row["next_run"], "2026-12-26T16:30:00Z")
        audit = self.conn.execute(
            "SELECT detail_json FROM audit WHERE action = 'schedule.error'"
        ).fetchone()
        self.assertIn("spawn failed", db.loads(audit["detail_json"], {})["error"])


class SelfcheckNonBlockingTests(unittest.TestCase):
    def test_selfcheck_if_due_does_not_block_supervisor_loop(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        settings = Settings(
            home=home, file_env={}, env={"AGENTS_SELFCHECK_SECONDS": "1"}
        )
        settings.ensure_dirs()
        org = Org(
            agents={"main": AgentConfig(name="main", role="Chief of Staff")},
            projects={},
            schedules=[],
            defaults={},
            source=home / "system" / "config" / "org.json",
        )
        supervisor = Supervisor(settings, org)
        self.addCleanup(supervisor.close)
        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()
        seen: list[dict] = []

        def fake_verify(settings_arg, **kwargs):
            seen.append(kwargs)
            started.set()
            release.wait(5)
            finished.set()
            return {"ok": True}

        supervisor._selfcheck_at = 0.0
        with mock.patch.object(selfcheck, "verify", side_effect=fake_verify):
            began = time.monotonic()
            supervisor._selfcheck_if_due(None)
            self.assertLess(time.monotonic() - began, 0.5)
            self.assertTrue(started.wait(2))
            # A still-running probe is not started twice.
            supervisor._selfcheck_at = 0.0
            supervisor._selfcheck_if_due(None)
            release.set()
            self.assertTrue(finished.wait(2))
            if supervisor._selfcheck_thread is not None:
                supervisor._selfcheck_thread.join(2)
        self.assertEqual(len(seen), 1)
        self.assertIsNone(seen[0]["conn"])


if __name__ == "__main__":
    unittest.main()
