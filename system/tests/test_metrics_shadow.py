"""Regression tests for metrics-v2 shadow canary emission and job deadlines.

The 2026-12-27T06:00:42Z..07:25:17Z canary gap happened because the detached
metrics-v2-shadow job (dual 7-day snapshot, ~6s idle) took 596-644s under host
contention, past the 600s AGENTS_SCHED_JOB_TIMEOUT deadline, so ``reap`` killed
every slot before the job appended its row. These tests pin the per-job deadline
that keeps it below the 15m cadence and the surfaced error/timeout output.

Run with: python3 -m unittest system.tests.test_metrics_shadow -v
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

SYSTEM = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SYSTEM))

from agentsctl import (  # noqa: E402
    db,
    metrics_shadow,
    scheduler,
    scheduler_job,
    shadow,
)
from agentsctl.config import Org, Settings  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXED_NOW = datetime(2026, 12, 27, 8, 0, tzinfo=timezone.utc)
GLOBAL_TIMEOUT = scheduler.DEFAULT_JOB_TIMEOUT_SECONDS


class _HomeFixture(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        org_path = self.settings.org_config_path
        org_path.parent.mkdir(parents=True, exist_ok=True)
        org_path.write_text(
            json.dumps(
                {
                    "agents": {"main": {"role": "Chief of Staff"}},
                    "projects": {},
                    "schedules": [],
                }
            ),
            encoding="utf-8",
        )
        self.org = Org.load(org_path)

    @staticmethod
    def _sleep_command(seconds: float, marker: str = "") -> list[str]:
        body = f"import time; time.sleep({seconds})"
        if marker:
            body = f"print({marker!r}, flush=True); " + body
        return [sys.executable, "-c", body]

    def _wait_reap(self, jobs: scheduler.BackgroundJobs, timeout: float = 5.0) -> list[dict]:
        deadline = time.monotonic() + timeout
        events: list[dict] = []
        while time.monotonic() < deadline:
            events.extend(jobs.reap(self.conn))
            if not jobs.active():
                return events
            time.sleep(0.05)
        return events


class MetricsShadowDeadlineTests(_HomeFixture):
    def test_shipped_metrics_shadow_job_has_per_job_deadline_below_cadence(self) -> None:
        store = json.loads(
            (REPO_ROOT / "system" / "config" / "schedules.json").read_text(
                encoding="utf-8"
            )
        )
        canary = next(
            item for item in store if item.get("id") == "sched_metrics_v2_shadow"
        )
        self.assertEqual(canary["job"], metrics_shadow.JOB_NAME)
        cadence_seconds = 15 * 60
        jobs = scheduler.BackgroundJobs(self.settings)
        deadline = jobs.timeout_for(metrics_shadow.JOB_NAME)
        # Observed elapsed in the 2026-12-27T06:15-07:25Z contention window.
        self.assertGreater(deadline, 644.1)
        self.assertLess(deadline, cadence_seconds)
        self.assertEqual(deadline, 840.0)
        # Other jobs keep the 600s global default.
        self.assertEqual(GLOBAL_TIMEOUT, 600)
        self.assertEqual(jobs.timeout_for("worktree-lifecycle"), GLOBAL_TIMEOUT)
        self.assertEqual(jobs.timeout, GLOBAL_TIMEOUT)

    def test_explicit_timeout_parameter_still_bounds_every_job(self) -> None:
        jobs = scheduler.BackgroundJobs(self.settings, timeout=15)
        self.assertEqual(jobs.timeout_for(metrics_shadow.JOB_NAME), 15.0)

    def test_slow_metrics_shadow_job_completes_past_global_default(self) -> None:
        jobs = scheduler.BackgroundJobs(
            self.settings,
            timeout=0.25,
            grace=0.5,
            job_timeouts={metrics_shadow.JOB_NAME: 5.0},
        )
        self.addCleanup(jobs.stop)
        with mock.patch.object(
            jobs, "_command", return_value=self._sleep_command(0.6)
        ):
            info = jobs.submit(
                metrics_shadow.JOB_NAME,
                "sched_metrics_v2_shadow",
                "2026-12-27T06:15:00Z",
                FIXED_NOW,
            )
        self.assertEqual(info["timeout_seconds"], 5.0)
        events = self._wait_reap(jobs, timeout=5.0)
        self.assertEqual(events, [])
        self.assertEqual(jobs.active(), [])
        count = self.conn.execute(
            "SELECT COUNT(*) AS n FROM audit"
            " WHERE action IN ('schedule.error', 'schedule.timeout')"
        ).fetchone()["n"]
        self.assertEqual(count, 0)

    def test_other_jobs_are_still_killed_at_the_global_default(self) -> None:
        jobs = scheduler.BackgroundJobs(self.settings, timeout=0.3, grace=0.5)
        self.addCleanup(jobs.stop)
        with mock.patch.object(
            jobs, "_command", return_value=self._sleep_command(30)
        ):
            jobs.submit("public-sync", "sched_public_sync", "slot", FIXED_NOW)
        time.sleep(0.45)
        with contextlib.redirect_stderr(io.StringIO()):
            events = jobs.reap(self.conn)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["job"], "public-sync")
        self.assertEqual(events[0]["timeout_seconds"], 0.3)


class FailedJobSurfacingTests(_HomeFixture):
    def test_timeout_kill_surfaces_output_tail_in_audit_and_supervisor_log(self) -> None:
        jobs = scheduler.BackgroundJobs(self.settings, timeout=0.3, grace=0.5)
        self.addCleanup(jobs.stop)
        command = self._sleep_command(30, marker="partial-progress")
        with mock.patch.object(jobs, "_command", return_value=command):
            jobs.submit(
                metrics_shadow.JOB_NAME,
                "sched_metrics_v2_shadow",
                "2026-12-27T06:15:00Z",
                FIXED_NOW,
            )
        time.sleep(0.5)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            events = jobs.reap(self.conn)
        self.assertEqual(len(events), 1)
        self.assertIn("partial-progress", events[0]["error_tail"])
        audit = self.conn.execute(
            "SELECT detail_json FROM audit WHERE action = 'schedule.timeout'"
        ).fetchone()
        detail = db.loads(audit["detail_json"], {})
        self.assertIn("partial-progress", detail["error_tail"])
        logged = stderr.getvalue()
        self.assertIn("scheduler job metrics-v2-shadow", logged)
        self.assertIn("timed out", logged)
        self.assertIn("partial-progress", logged)
        shared = (self.home / "runtime" / "logs" / "scheduler-jobs.log").read_text(
            encoding="utf-8"
        )
        self.assertIn("partial-progress", shared)

    def test_nonzero_exit_surfaces_child_error_output(self) -> None:
        jobs = scheduler.BackgroundJobs(self.settings, timeout=5)
        self.addCleanup(jobs.stop)
        command = [
            sys.executable,
            "-c",
            "import sys; print('boom: snapshot exploded', file=sys.stderr); sys.exit(2)",
        ]
        with mock.patch.object(jobs, "_command", return_value=command):
            jobs.submit("public-sync", "sched_public_sync", "slot", FIXED_NOW)
        stderr = io.StringIO()
        events: list[dict] = []
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            with contextlib.redirect_stderr(stderr):
                events.extend(jobs.reap(self.conn))
            if not jobs.active():
                break
            time.sleep(0.05)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["exit"], 2)
        self.assertIn("boom: snapshot exploded", events[0]["error_tail"])
        audit = self.conn.execute(
            "SELECT detail_json FROM audit WHERE action = 'schedule.error'"
        ).fetchone()
        detail = db.loads(audit["detail_json"], {})
        self.assertEqual(detail["exit"], 2)
        self.assertIn("boom: snapshot exploded", detail["error_tail"])
        logged = stderr.getvalue()
        self.assertIn("scheduler job public-sync", logged)
        self.assertIn("exited 2", logged)
        shared = (self.home / "runtime" / "logs" / "scheduler-jobs.log").read_text(
            encoding="utf-8"
        )
        self.assertIn("boom: snapshot exploded", shared)


class MetricsShadowEmissionTests(_HomeFixture):
    def test_run_appends_flag_on_matched_row(self) -> None:
        with mock.patch.dict(os.environ, {"AGENTS_METRICS_V2": "on"}):
            with mock.patch.object(db, "utcnow", return_value=FIXED_NOW):
                detail = metrics_shadow.run(self.conn, self.org, self.settings)
        self.assertTrue(detail["matched"], detail)
        self.assertEqual(detail["flag"], "on")
        self.assertTrue(detail["logged"])
        rows = shadow.read_records(self.home, shadow.STAGE_METRICS_V2)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["flag"], "on")
        self.assertTrue(rows[0]["matched"])
        self.assertNotIn("error", rows[0])
        self.assertEqual(rows[0]["changed_blocks"], [])

    def test_run_with_explicit_now_stamps_that_ts_not_wall_clock(self) -> None:
        explicit = datetime(2026, 12, 27, 8, 0, 25, tzinfo=timezone.utc)
        wall = datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc)

        class FixedDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return wall if tz else wall.replace(tzinfo=None)

        with mock.patch.dict(os.environ, {"AGENTS_METRICS_V2": "on"}), mock.patch.object(
            db, "utcnow", return_value=FIXED_NOW
        ), mock.patch.object(shadow, "datetime", FixedDatetime):
            detail = metrics_shadow.run(
                self.conn, self.org, self.settings, now=explicit
            )
        self.assertTrue(detail["matched"], detail)
        self.assertEqual(detail["flag"], "on")
        self.assertTrue(detail["logged"])
        rows = shadow.read_records(self.home, shadow.STAGE_METRICS_V2)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["ts"], "2026-12-27T08:00:25Z")
        self.assertEqual(rows[0]["flag"], "on")
        self.assertIs(rows[0]["matched"], True)
        self.assertEqual(rows[0]["changed_blocks"], [])

    def test_run_default_path_stamps_wall_clock_equivalent_ts(self) -> None:
        wall = datetime(2026, 12, 27, 8, 0, 30, tzinfo=timezone.utc)

        class FixedDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return wall if tz else wall.replace(tzinfo=None)

        with mock.patch.dict(os.environ, {"AGENTS_METRICS_V2": "on"}), mock.patch.object(
            shadow, "datetime", FixedDatetime
        ):
            detail = metrics_shadow.run(self.conn, self.org, self.settings)
        self.assertTrue(detail["matched"], detail)
        rows = shadow.read_records(self.home, shadow.STAGE_METRICS_V2)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["ts"], "2026-12-27T08:00:30Z")
        self.assertEqual(rows[0]["flag"], "on")
        self.assertIs(rows[0]["matched"], True)
        self.assertEqual(rows[0]["changed_blocks"], [])

    def test_read_mark_timeout_still_emits_bounded_error_row(self) -> None:
        with mock.patch.dict(os.environ, {"AGENTS_METRICS_V2": "on"}):
            with mock.patch.object(
                metrics_shadow, "SNAPSHOT_WAIT_SECONDS", 0.2
            ), mock.patch.object(
                metrics_shadow, "_wait_for_read_mark", return_value=False
            ):
                detail = metrics_shadow.run(self.conn, self.org, self.settings)
        self.assertFalse(detail["matched"])
        self.assertEqual(detail["error"], "LockTimeoutError")
        rows = shadow.read_records(self.home, shadow.STAGE_METRICS_V2)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["error"], "LockTimeoutError")
        self.assertEqual(rows[0]["flag"], "on")

    def test_run_bounds_sqlite_retry_wait_inside_deadline(self) -> None:
        original = db.BUSY_RETRY_SECONDS
        with mock.patch.dict(os.environ, {"AGENTS_METRICS_V2": "on"}):
            metrics_shadow.run(self.conn, self.org, self.settings)
        self.assertEqual(db.BUSY_RETRY_SECONDS, original)
        self.assertIsNone(db.BUSY_RETRY_DEADLINE)
        self.assertLessEqual(
            metrics_shadow.CONNECT_TIMEOUT_SECONDS + metrics_shadow.SNAPSHOT_WAIT_SECONDS,
            scheduler.JOB_TIMEOUTS[metrics_shadow.JOB_NAME],
        )

    def test_snapshot_budget_interrupts_long_query_with_lock_timeout_row(self) -> None:
        def slow_query(conn, **kwargs):
            conn.execute(
                "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c"
                " WHERE x < 50000000) SELECT sum(x) FROM c"
            ).fetchone()
            return {}

        with mock.patch.object(
            metrics_shadow, "SNAPSHOT_BUDGET_SECONDS", 0.2
        ), mock.patch.object(
            metrics_shadow.metrics, "snapshot", side_effect=slow_query
        ):
            started = time.monotonic()
            detail = metrics_shadow.run(self.conn, self.org, self.settings)
            elapsed = time.monotonic() - started
        self.assertEqual(detail.get("error"), "LockTimeoutError")
        self.assertFalse(detail["matched"])
        self.assertLess(elapsed, 5.0)
        rows = shadow.read_records(self.home, shadow.STAGE_METRICS_V2)
        self.assertEqual(rows[-1]["error"], "LockTimeoutError")
        self.assertFalse(rows[-1]["matched"])

    def test_snapshot_budget_stops_before_second_snapshot(self) -> None:
        real_legacy = metrics_shadow.metrics.snapshot

        def slow_legacy(conn, **kwargs):
            time.sleep(0.15)
            return real_legacy(conn, **kwargs)

        with mock.patch.object(
            metrics_shadow, "SNAPSHOT_BUDGET_SECONDS", 0.05
        ), mock.patch.object(
            metrics_shadow.metrics, "snapshot", side_effect=slow_legacy
        ), mock.patch.object(
            metrics_shadow.metrics_v2, "snapshot"
        ) as v2_snapshot:
            detail = metrics_shadow.run(self.conn, self.org, self.settings)
        self.assertEqual(detail.get("error"), "LockTimeoutError")
        v2_snapshot.assert_not_called()
        rows = shadow.read_records(self.home, shadow.STAGE_METRICS_V2)
        self.assertEqual(rows[-1]["error"], "LockTimeoutError")

    def test_second_15m_slot_appends_second_row(self) -> None:
        with mock.patch.dict(os.environ, {"AGENTS_METRICS_V2": "on"}):
            with mock.patch.object(db, "utcnow", return_value=FIXED_NOW):
                first = metrics_shadow.run(self.conn, self.org, self.settings)
                second = metrics_shadow.run(self.conn, self.org, self.settings)
        self.assertTrue(first["matched"] and second["matched"])
        rows = shadow.read_records(self.home, shadow.STAGE_METRICS_V2)
        self.assertEqual(len(rows), 2)
        self.assertEqual([row["flag"] for row in rows], ["on", "on"])
        self.assertEqual([row["matched"] for row in rows], [True, True])

    def test_merge_intent_appended_between_reads_stays_matched(self) -> None:
        real_legacy = metrics_shadow.metrics.snapshot

        def legacy_then_merge(conn, **kwargs):
            result = real_legacy(conn, **kwargs)
            intent = self.home / "runtime" / "out" / "run_race" / "merge-intent.jsonl"
            intent.parent.mkdir(parents=True, exist_ok=True)
            with intent.open("a", encoding="utf-8") as handle:
                handle.write(
                    json.dumps(
                        {
                            "ts": db.iso(FIXED_NOW),
                            "repo": "Qwarkster/towerrpg",
                            "pr": 4,
                            "head": "deadbeef",
                        }
                    )
                    + "\n"
                )
            return result

        with mock.patch.dict(os.environ, {"AGENTS_METRICS_V2": "on"}), mock.patch.object(
            db, "utcnow", return_value=FIXED_NOW
        ), mock.patch.object(
            metrics_shadow.metrics, "snapshot", side_effect=legacy_then_merge
        ):
            detail = metrics_shadow.run(self.conn, self.org, self.settings)
        self.assertTrue(detail["matched"], detail)
        self.assertEqual(detail.get("changed_blocks"), [])
        rows = shadow.read_records(self.home, shadow.STAGE_METRICS_V2)
        self.assertTrue(rows[-1]["matched"])
        self.assertEqual(rows[-1]["changed_blocks"], [])

    def test_dual_read_freezes_clock_across_cancellation_boundary(self) -> None:
        boundary = FIXED_NOW - timedelta(days=7) + timedelta(seconds=5)
        self.conn.execute(
            "INSERT INTO messages (id, root_id, sender, recipient, type, project,"
            " state, subject, body, created_at, updated_at, completed_at,"
            " cancel_reason, cancel_detail) VALUES"
            " ('msg_boundary', 'msg_boundary', 'human', 'main', 'task', 'demo',"
            " 'cancelled', 'boundary task', 'details', ?, ?, ?, 'cancelled by"
            " hand', '{\"code\":\"manual\"}')",
            (db.iso(boundary), db.iso(boundary), db.iso(boundary)),
        )
        self.conn.commit()
        clock = {"now": FIXED_NOW}
        real_legacy = metrics_shadow.metrics.snapshot

        def legacy_then_tick(conn, **kwargs):
            result = real_legacy(conn, **kwargs)
            # A cancellation on the 7-day boundary entered only the second
            # render before the snapshot clock was frozen in build_record.
            clock["now"] = FIXED_NOW + timedelta(seconds=10)
            return result

        with mock.patch.dict(os.environ, {"AGENTS_METRICS_V2": "on"}), mock.patch.object(
            db, "utcnow", side_effect=lambda: clock["now"]
        ), mock.patch.object(
            metrics_shadow.metrics, "snapshot", side_effect=legacy_then_tick
        ):
            detail = metrics_shadow.run(self.conn, self.org, self.settings)
        self.assertTrue(detail["matched"], detail)
        self.assertEqual(detail.get("changed_blocks"), [])
        rows = shadow.read_records(self.home, shadow.STAGE_METRICS_V2)
        self.assertTrue(rows[-1]["matched"])
        self.assertEqual(rows[-1]["changed_blocks"], [])


class BusyRetryDeadlineTests(unittest.TestCase):
    def test_busy_retry_stops_at_total_deadline(self) -> None:
        def always_busy():
            raise sqlite3.OperationalError("database is locked")

        with mock.patch.object(db, "BUSY_RETRY_SECONDS", 30.0), mock.patch.object(
            db, "BUSY_RETRY_DEADLINE", time.monotonic() + 0.15
        ):
            started = time.monotonic()
            with self.assertRaises(sqlite3.OperationalError):
                db.busy_retry(always_busy)
            elapsed = time.monotonic() - started
        self.assertLess(elapsed, 1.0)


class SchedulerJobDeadlineTests(_HomeFixture):
    def test_child_deadline_keeps_snapshot_inside_metrics_job_timeout(self) -> None:
        metrics_timeout = scheduler.JOB_TIMEOUTS[metrics_shadow.JOB_NAME]
        budget = scheduler_job.job_deadline_seconds(
            metrics_shadow.JOB_NAME, self.settings
        )
        self.assertEqual(
            budget,
            metrics_timeout - scheduler_job.CHILD_DEADLINE_RESERVE_SECONDS,
        )
        self.assertGreater(
            budget,
            metrics_shadow.SNAPSHOT_BUDGET_SECONDS
            + metrics_shadow.SNAPSHOT_FINISH_RESERVE_SECONDS,
        )
        self.assertEqual(
            scheduler_job.job_deadline_seconds("public-sync", self.settings),
            GLOBAL_TIMEOUT - scheduler_job.CHILD_DEADLINE_RESERVE_SECONDS,
        )

    def test_child_sets_total_busy_retry_deadline_and_restores_it(self) -> None:
        seen: dict = {}

        def fake_run_job(job, conn, org, settings, **kwargs):
            seen["deadline"] = db.BUSY_RETRY_DEADLINE
            return {"ok": True}

        before = db.BUSY_RETRY_DEADLINE
        with mock.patch.object(
            scheduler_job.scheduler, "run_job", side_effect=fake_run_job
        ), contextlib.redirect_stdout(io.StringIO()):
            code = scheduler_job.main(
                [
                    "--home",
                    str(self.home),
                    "--job",
                    metrics_shadow.JOB_NAME,
                    "--schedule-id",
                    "sched_metrics_v2_shadow",
                    "--slot",
                    "2026-12-27T16:18:40Z",
                ]
            )
        self.assertEqual(code, 0)
        self.assertIsNotNone(seen.get("deadline"))
        self.assertGreater(seen["deadline"], time.monotonic() - 1.0)
        self.assertEqual(db.BUSY_RETRY_DEADLINE, before)


if __name__ == "__main__":
    unittest.main()
