"""Track 3 phase 5: metrics v2 SQL views, router flag and CLI/web parity.

Run with:
  python3 -m unittest system.tests.test_metrics_v2 -v
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.request import ProxyHandler, Request, build_opener

SYSTEM = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SYSTEM))

from agentsctl import (  # noqa: E402
    cli,
    db,
    metrics,
    metrics_router,
    metrics_shadow,
    metrics_v2,
    metrics_views,
    scheduler,
    shadow,
)
from agentsctl.config import Org, Settings  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXED_NOW = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)


def _seed(home: Path) -> tuple[Settings, Org, str]:
    settings = Settings(home=home, file_env={}, env={})
    settings.ensure_dirs()
    path = settings.org_config_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "agents": {"main": {"role": "Chief of Staff"}},
                "projects": {"demo": {"repo": "Qwarkster/agents"}},
                "schedules": [],
            }
        ),
        encoding="utf-8",
    )
    org = Org.load(path)
    conn = db.connect(settings.db_path)
    db.init_db(conn)
    try:
        conn.execute(
            "INSERT OR REPLACE INTO agents (name, role, state, updated_at)"
            " VALUES ('main', 'Chief of Staff', 'idle', ?)",
            (db.iso(FIXED_NOW),),
        )
        conn.execute(
            "INSERT INTO messages (id, root_id, sender, recipient, type, project,"
            " state, subject, body, created_at, updated_at, completed_at,"
            " cancel_reason, cancel_detail) VALUES"
            " ('msg_1', 'msg_1', 'human', 'main', 'task', 'demo', 'done',"
            " 'fixture task', 'details', ?, ?, ?, NULL, NULL)",
            (
                db.iso(FIXED_NOW - timedelta(days=1)),
                db.iso(FIXED_NOW - timedelta(hours=11)),
                db.iso(FIXED_NOW - timedelta(hours=10)),
            ),
        )
        conn.execute(
            "INSERT INTO messages (id, root_id, sender, recipient, type, project,"
            " state, subject, body, created_at, updated_at, cancel_reason,"
            " cancel_detail) VALUES"
            " ('msg_q', 'msg_q', 'human', 'main', 'task', 'demo', 'queued',"
            " 'queued task', 'details', ?, ?, 'cancelled by hand', '{}')",
            (
                db.iso(FIXED_NOW - timedelta(hours=2)),
                db.iso(FIXED_NOW - timedelta(hours=1)),
            ),
        )
        conn.execute(
            "INSERT INTO runs (id, message_id, agent, project, status, credits,"
            " tokens_json, started_at, ended_at)"
            " VALUES ('run_1', 'msg_1', 'main', 'demo', 'completed', 12, ?, ?, ?)",
            (
                json.dumps(
                    {
                        "inputTokens": 1000,
                        "outputTokens": 200,
                        "cacheReadTokens": 400,
                        "models": {"flash": {"inputTokens": 1000, "outputTokens": 200}},
                        "prompt": {"bytes": 500, "skills_index_items": 2},
                        "context": {"kept_bytes": 300, "by_tool": {"view": 120}},
                    }
                ),
                db.iso(FIXED_NOW - timedelta(hours=10)),
                db.iso(FIXED_NOW - timedelta(hours=9)),
            ),
        )
        conn.execute(
            "INSERT INTO events (run_id, seq, ts, type, agent_id, payload)"
            " VALUES ('run_1', 1, ?, 'tool.denied', NULL, ?)",
            (
                db.iso(FIXED_NOW - timedelta(hours=10)),
                json.dumps(
                    {
                        "type": "tool.denied",
                        "data": {
                            "toolName": "shell",
                            "toolCallId": "call_1",
                            "reason": "force-push is forbidden",
                            "rule": "deny_force_push",
                            "success": False,
                        },
                    }
                ),
            ),
        )
        conn.execute(
            "INSERT INTO audit (ts, actor, action, target, detail_json)"
            " VALUES (?, 'main', 'cli.read', 'ls', ?)",
            (
                db.iso(FIXED_NOW - timedelta(hours=3)),
                json.dumps(
                    {
                        "verb": "ls",
                        "concise": True,
                        "detailed_bytes": 200,
                        "concise_bytes": 80,
                        "bytes_saved": 120,
                    }
                ),
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return settings, org, "msg_1"


class MetricsV2SnapshotTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.settings, self.org, self.message_id = _seed(self.home)
        self.conn = db.connect(self.settings.db_path)
        self.conn.row_factory = __import__("sqlite3").Row
        self.addCleanup(self.conn.close)

    def test_snapshot_matches_legacy_on_fixture(self) -> None:
        with mock.patch.object(db, "utcnow", return_value=FIXED_NOW):
            legacy = metrics.snapshot(self.conn, days=7, home=self.home)
            candidate = metrics_v2.snapshot(self.conn, days=7, home=self.home)
        self.assertEqual(candidate, legacy)
        self.assertEqual(candidate["tokens"]["input"], 1000)
        self.assertEqual(candidate["denials"]["by_rule"]["deny_force_push"], 1)
        self.assertEqual(candidate["concise"]["concise_calls"], 1)

    def test_views_are_temporary_and_leave_schema_unchanged(self) -> None:
        before = self.conn.execute(
            "SELECT type, name, sql FROM main.sqlite_master ORDER BY name"
        ).fetchall()
        installed = metrics_views.install(self.conn)
        after = self.conn.execute(
            "SELECT type, name, sql FROM main.sqlite_master ORDER BY name"
        ).fetchall()
        self.assertEqual(before, after)
        self.assertIn("metrics_runs", installed)
        self.assertIn("runs", installed)
        temp = {
            row["name"]
            for row in self.conn.execute(
                "SELECT name FROM sqlite_temp_master WHERE type = 'view'"
            )
        }
        self.assertIn("metrics_runs", temp)
        self.assertIn("runs", temp)

    def test_window_run_rows_come_from_the_view(self) -> None:
        metrics_views.install(self.conn)
        with mock.patch.object(db, "utcnow", return_value=FIXED_NOW):
            data = metrics_v2.snapshot(self.conn, days=7, home=self.home)
        self.assertEqual(data["runs"]["total"], 1)
        self.assertEqual(data["messages"], {"done": 1, "queued": 1})
        self.assertEqual(data["queued"], 1)
        row = self.conn.execute(
            "SELECT * FROM metrics_runs WHERE id = 'run_1'"
        ).fetchone()
        self.assertEqual(row["message_project"], "demo")
        self.assertEqual(row["message_subject"], "fixture task")

    def _queue_row(self, message_id: str, created_at: datetime, not_before) -> None:
        self.conn.execute(
            "INSERT INTO messages (id, root_id, sender, recipient, type, project,"
            " state, subject, body, created_at, updated_at, not_before)"
            " VALUES (?, ?, 'human', 'main', 'task', 'demo', 'queued', ?,"
            " 'details', ?, ?, ?)",
            (
                message_id,
                message_id,
                message_id,
                db.iso(created_at),
                db.iso(created_at),
                db.iso(not_before) if not_before is not None else None,
            ),
        )
        self.conn.commit()

    def test_deferred_queued_rows_do_not_age_the_queue_in_v2(self) -> None:
        self._queue_row(
            "msg_held", FIXED_NOW - timedelta(days=12), FIXED_NOW + timedelta(hours=3)
        )
        self._queue_row("msg_ready", FIXED_NOW - timedelta(days=2), FIXED_NOW)
        with mock.patch.object(db, "utcnow", return_value=FIXED_NOW):
            legacy = metrics.snapshot(self.conn, days=7, home=self.home)
            candidate = metrics_v2.snapshot(self.conn, days=7, home=self.home)
            oldest = metrics_views.oldest_queued(self.conn)
        self.assertEqual(legacy["queued"], 3)
        self.assertEqual(legacy["oldest_queued_seconds"], 2 * 86400)
        self.assertEqual(candidate["oldest_queued_seconds"], 2 * 86400)
        self.assertEqual(candidate, legacy)
        self.assertEqual(oldest["created_at"], db.iso(FIXED_NOW - timedelta(days=2)))

    def test_all_queued_deferred_reports_null_oldest_in_v2(self) -> None:
        self.conn.execute(
            "UPDATE messages SET not_before = ? WHERE id = 'msg_q'",
            (db.iso(FIXED_NOW + timedelta(hours=1)),),
        )
        self._queue_row(
            "msg_held", FIXED_NOW - timedelta(days=12), FIXED_NOW + timedelta(hours=3)
        )
        with mock.patch.object(db, "utcnow", return_value=FIXED_NOW):
            legacy = metrics.snapshot(self.conn, days=7, home=self.home)
            candidate = metrics_v2.snapshot(self.conn, days=7, home=self.home)
            oldest = metrics_views.oldest_queued(self.conn)
        self.assertEqual(candidate["queued"], 2)
        self.assertIsNone(legacy["oldest_queued_seconds"])
        self.assertIsNone(candidate["oldest_queued_seconds"])
        self.assertIsNone(oldest)
        self.assertEqual(candidate, legacy)

    def test_missing_messages_table_still_reports_zero(self) -> None:
        conn = db.connect(":memory:")
        conn.row_factory = __import__("sqlite3").Row
        self.addCleanup(conn.close)
        conn.execute(
            "CREATE TABLE runs (id TEXT PRIMARY KEY, message_id TEXT, agent TEXT,"
            " status TEXT, started_at TEXT, ended_at TEXT, tokens_json TEXT,"
            " credits REAL)"
        )
        with mock.patch.object(db, "utcnow", return_value=FIXED_NOW):
            legacy = metrics.snapshot(conn, days=7)
            candidate = metrics_v2.snapshot(conn, days=7)
        self.assertEqual(candidate, legacy)
        self.assertEqual(candidate["messages"], {})


class MetricsRouterTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.settings, self.org, _ = _seed(self.home)
        self.conn = db.connect(self.settings.db_path)
        self.conn.row_factory = __import__("sqlite3").Row
        self.addCleanup(self.conn.close)

    def test_flag_defaults_off_and_modes_are_normalized(self) -> None:
        self.assertEqual(metrics_router.flag_mode({}), "off")
        self.assertEqual(metrics_router.flag_mode({"AGENTS_METRICS_V2": "shadow"}), "shadow")
        self.assertEqual(metrics_router.flag_mode({"AGENTS_METRICS_V2": "on"}), "on")
        self.assertEqual(metrics_router.flag_mode({"AGENTS_METRICS_V2": "wat"}), "off")

    def test_shadow_returns_legacy_and_writes_keys_only_row(self) -> None:
        with mock.patch.object(db, "utcnow", return_value=FIXED_NOW):
            legacy = metrics.snapshot(self.conn, days=7, home=self.home)
            result = metrics_router.snapshot(
                self.conn,
                home=self.home,
                env={"AGENTS_METRICS_V2": "shadow"},
                days=7,
            )
        self.assertEqual(result, legacy)
        records = shadow.read_records(self.home, shadow.STAGE_METRICS_V2)
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertTrue(record["matched"])
        self.assertEqual(record["changed_blocks"], [])
        self.assertNotIn("fixture task", json.dumps(record))
        self.assertEqual(record["legacy_sha256"], record["v2_sha256"])

    def test_on_answers_from_v2_and_falls_back_on_error(self) -> None:
        with mock.patch.object(db, "utcnow", return_value=FIXED_NOW):
            legacy = metrics.snapshot(self.conn, days=7, home=self.home)
            result = metrics_router.snapshot(
                self.conn, home=self.home, env={"AGENTS_METRICS_V2": "on"}, days=7
            )
        self.assertEqual(result, legacy)
        with mock.patch.object(
            metrics_v2, "snapshot", side_effect=RuntimeError("boom")
        ):
            with mock.patch.object(db, "utcnow", return_value=FIXED_NOW):
                fallback = metrics_router.snapshot(
                    self.conn,
                    home=self.home,
                    env={"AGENTS_METRICS_V2": "on"},
                    days=7,
                )
        self.assertEqual(fallback["tokens"]["input"], 1000)


    def test_on_fallback_records_bounded_signal(self) -> None:
        with mock.patch.object(db, "utcnow", return_value=FIXED_NOW):
            result = metrics_router.snapshot(
                self.conn,
                home=self.home,
                env={"AGENTS_METRICS_V2": "on"},
                days=7,
            )
        self.assertIn("tokens", result)
        self.assertEqual(
            shadow.read_records(self.home, shadow.STAGE_ROUTER_FALLBACK), []
        )
        with mock.patch.object(
            metrics_v2, "snapshot", side_effect=RuntimeError("boom")
        ):
            with mock.patch.object(db, "utcnow", return_value=FIXED_NOW):
                fallback = metrics_router.snapshot(
                    self.conn,
                    home=self.home,
                    env={"AGENTS_METRICS_V2": "on"},
                    days=7,
                )
        self.assertEqual(fallback["tokens"]["input"], 1000)
        records = shadow.read_records(self.home, shadow.STAGE_ROUTER_FALLBACK)
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record["event"], "on_fallback")
        self.assertEqual(record["router"], "metrics")
        self.assertEqual(record["shadow_stage"], shadow.STAGE_METRICS_V2)
        self.assertEqual(record["error"], "RuntimeError")
        self.assertIn(shadow.STAGE_ROUTER_FALLBACK, shadow.KNOWN_STAGES)


class MetricsShadowTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.settings, self.org, self.message_id = _seed(self.home)
        self.conn = db.connect(self.settings.db_path)
        self.addCleanup(self.conn.close)

    def test_run_logs_keys_only_matched_row_and_audit(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGENTS_METRICS_V2", None)
            with mock.patch.object(db, "utcnow", return_value=FIXED_NOW):
                detail = metrics_shadow.run(self.conn, self.org, self.settings)
        self.assertTrue(detail["matched"], detail)
        self.assertEqual(detail["stage"], shadow.STAGE_METRICS_V2)
        self.assertEqual(detail["flag"], "off")
        self.assertEqual(detail["changed_blocks"], [])
        self.assertTrue(detail["logged"])
        rows = shadow.read_records(self.home, shadow.STAGE_METRICS_V2)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(
            set(row),
            {
                "ts",
                "stage",
                "check",
                "flag",
                "window_days",
                "legacy_sha256",
                "v2_sha256",
                "legacy_bytes",
                "v2_bytes",
                "changed_blocks",
                "matched",
            },
        )
        self.assertEqual(row["check"], metrics_shadow.CHECK_NAME)
        self.assertEqual(row["window_days"], 7)
        self.assertTrue(row["matched"])
        self.assertEqual(row["changed_blocks"], [])
        self.assertEqual(row["legacy_sha256"], row["v2_sha256"])
        log_text = shadow.shadow_log_path(self.home, shadow.STAGE_METRICS_V2).read_text(
            encoding="utf-8"
        )
        self.assertNotIn("fixture task", log_text)
        self.assertNotIn("details", log_text)
        self.assertNotIn("demo", log_text)
        audit = self.conn.execute(
            "SELECT detail_json FROM audit WHERE action = 'metrics.shadow'"
        ).fetchone()
        self.assertEqual(db.loads(audit["detail_json"], {})["job"], metrics_shadow.JOB_NAME)

    def test_mismatch_and_exception_rows_are_unmatched_and_class_only(self) -> None:
        with mock.patch.object(
            metrics_v2, "snapshot", return_value={"tokens": {"input": 1}}
        ):
            with mock.patch.object(db, "utcnow", return_value=FIXED_NOW):
                detail = metrics_shadow.run(self.conn, self.org, self.settings)
        self.assertFalse(detail["matched"])
        self.assertTrue(detail["changed_blocks"])
        self.assertNotIn("error", detail)
        with mock.patch.object(
            metrics_v2, "snapshot", side_effect=RuntimeError("secret metric value")
        ):
            with mock.patch.object(db, "utcnow", return_value=FIXED_NOW):
                detail = metrics_shadow.run(self.conn, self.org, self.settings)
        self.assertFalse(detail["matched"])
        self.assertEqual(detail["error"], "RuntimeError")
        rows = shadow.read_records(self.home, shadow.STAGE_METRICS_V2)
        self.assertEqual(len(rows), 2)
        self.assertFalse(rows[1]["matched"])
        self.assertEqual(rows[1]["error"], "RuntimeError")
        log_text = shadow.shadow_log_path(self.home, shadow.STAGE_METRICS_V2).read_text(
            encoding="utf-8"
        )
        self.assertNotIn("secret metric value", log_text)
        with mock.patch.object(
            metrics, "snapshot", side_effect=ValueError("secret legacy value")
        ):
            detail = metrics_shadow.run(self.conn, self.org, self.settings)
        self.assertFalse(detail["matched"])
        self.assertEqual(detail["error"], "ValueError")
        self.assertNotIn("secret legacy value", log_text)

    def test_clock_derived_fields_do_not_break_match(self) -> None:
        real_snapshot = metrics_v2.snapshot

        def shifted(conn, **kwargs):
            data = real_snapshot(conn, **kwargs)
            data["generated_at"] = "1999-01-01T00:00:00Z"
            data["oldest_queued_seconds"] = 999999
            return data

        with mock.patch.object(metrics_v2, "snapshot", side_effect=shifted):
            with mock.patch.object(db, "utcnow", return_value=FIXED_NOW):
                detail = metrics_shadow.run(self.conn, self.org, self.settings)
        self.assertTrue(detail["matched"], detail)
        self.assertEqual(detail["changed_blocks"], [])
        row = shadow.read_records(self.home, shadow.STAGE_METRICS_V2)[0]
        self.assertTrue(row["matched"])
        self.assertEqual(row["legacy_sha256"], row["v2_sha256"])

    def test_flag_stays_off_and_router_response_is_unchanged(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGENTS_METRICS_V2", None)
            self.assertNotIn("AGENTS_METRICS_V2", os.environ)
            self.assertEqual(metrics_router.flag_mode(), "off")
            with mock.patch.object(db, "utcnow", return_value=FIXED_NOW):
                legacy = metrics.snapshot(self.conn, days=7, home=self.home)
                routed = metrics_router.snapshot(
                    self.conn, home=self.home, env={}, days=7
                )
                detail = metrics_shadow.run(self.conn, self.org, self.settings)
            self.assertTrue(detail["matched"])
            self.assertEqual(routed, legacy)
            self.assertEqual(metrics_router.flag_mode(), "off")
            self.assertNotIn("AGENTS_METRICS_V2", os.environ)

    def test_scheduler_dispatches_metrics_shadow_job(self) -> None:
        org = Org(
            agents={"main": {}, "ops": {}},
            projects={},
            schedules=[],
            defaults={},
            source=self.home / "system" / "config" / "org.json",
        )
        spec = {
            "id": "sched_metrics_v2_shadow",
            "job": metrics_shadow.JOB_NAME,
            "agent": "ops",
            "every": "15m",
            "location": "home",
            "enabled": True,
            "priority": "low",
        }
        now = datetime(2026, 12, 24, 0, 0, tzinfo=timezone.utc)
        self.conn.execute(
            "INSERT INTO schedules(id, agent, spec_json, next_run, last_run, enabled, updated_at) "
            "VALUES (?, ?, ?, ?, NULL, 1, ?)",
            (
                spec["id"],
                spec["agent"],
                db.dumps(spec),
                db.iso(now),
                db.iso(now),
            ),
        )
        self.conn.commit()
        with mock.patch.object(db, "utcnow", return_value=FIXED_NOW):
            fired = scheduler.fire_due(
                self.conn, org, self.settings, now=now, location="home"
            )
        self.assertEqual(fired, [])
        rows = shadow.read_records(self.home, shadow.STAGE_METRICS_V2)
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["matched"])
        audit = self.conn.execute(
            "SELECT detail_json FROM audit WHERE action = 'schedule.job'"
        ).fetchone()
        detail = db.loads(audit["detail_json"], {})
        self.assertEqual(detail["job"], metrics_shadow.JOB_NAME)
        self.assertTrue(detail["matched"])

    def test_shipped_schedule_arms_canary_every_15m_on_home(self) -> None:
        store = json.loads(
            (REPO_ROOT / "system" / "config" / "schedules.json").read_text(
                encoding="utf-8"
            )
        )
        by_id = {item.get("id"): item for item in store}
        canary = by_id["sched_metrics_v2_shadow"]
        self.assertEqual(canary["job"], metrics_shadow.JOB_NAME)
        self.assertEqual(canary["agent"], "ops")
        self.assertEqual(canary["every"], "15m")
        self.assertEqual(canary["location"], "home")
        self.assertTrue(canary["enabled"])
        self.assertEqual(canary["priority"], "low")
        after = datetime(2026, 12, 24, 0, 0, tzinfo=timezone.utc)
        nxt = scheduler.next_fire(canary, after)
        self.assertGreater(nxt, after)
        self.assertLessEqual((nxt - after).total_seconds(), 15 * 60)
        loaded = {item.get("id"): item for item in Org.load(
            REPO_ROOT / "system" / "config" / "org.json"
        ).schedules}
        self.assertEqual(loaded["sched_metrics_v2_shadow"]["job"], metrics_shadow.JOB_NAME)
        self.assertIn(shadow.STAGE_METRICS_V2, shadow.KNOWN_STAGES)

    def test_shipped_schedule_arms_metrics_v2_soak_verify(self) -> None:
        store = json.loads(
            (REPO_ROOT / "system" / "config" / "schedules.json").read_text(
                encoding="utf-8"
            )
        )
        by_id = {item.get("id"): item for item in store}
        verify = by_id["sched_metrics_v2_soak_verify"]
        self.assertEqual(verify["agent"], "ops")
        self.assertEqual(verify["cron"], "15 11 25 12 *")
        self.assertEqual(verify["tz"], "UTC")
        self.assertEqual(verify["location"], "home")
        self.assertTrue(verify["outside_window"])
        self.assertTrue(verify["enabled"])
        self.assertEqual(verify["type"], "task")
        self.assertEqual(verify["priority"], "normal")
        self.assertEqual(
            verify["subject"],
            "Metrics v2 shadow canary host-day verification (2026-12-25T11:15Z)",
        )
        self.assertIn("date(2026,12,25)", verify["guard"])
        self.assertNotIn("date(2026,12,24)", verify["guard"])
        text = verify["body"] + " " + verify["note"]
        for marker in (
            "AGENTS_METRICS_V2",
            "ts >= 2026-12-24T10:45:35Z",
            "2026-12-24T10:45:35Z",
            "runtime/usage/shadow/metrics_v2.window.json",
            "sched_metrics_v2_soak_verify",
            "Metrics v2 shadow canary host-day verdict 2026-12-25T11:15Z",
            "rewrite.freeze",
            "never flip",
        ):
            self.assertIn(marker, text)
        after = datetime(2026, 12, 24, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(
            scheduler.next_fire(verify, after),
            datetime(2026, 12, 25, 11, 15, tzinfo=timezone.utc),
        )
        loaded = {item.get("id"): item for item in Org.load(
            REPO_ROOT / "system" / "config" / "org.json"
        ).schedules}
        self.assertEqual(
            loaded["sched_metrics_v2_soak_verify"]["cron"], "15 11 25 12 *"
        )


class MetricsV2CliTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.settings, self.org, self.message_id = _seed(self.home)

    def _run(
        self,
        argv: list[str],
        env: dict[str, str] | None = None,
        home: Path | None = None,
    ) -> tuple[int, str]:
        out, err = io.StringIO(), io.StringIO()
        base = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith("AGENTS_")
        }
        if env:
            base.update(env)
        with mock.patch.dict(os.environ, base, clear=True):
            with mock.patch.object(db, "utcnow", return_value=FIXED_NOW):
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = cli.main(["--home", str(home or self.home), *argv])
        if code != 0:
            raise AssertionError(f"{argv} failed: {out.getvalue()}{err.getvalue()}")
        return code, out.getvalue()

    def test_cli_verbs_keep_output_with_v2_on(self) -> None:
        cases = [
            ["ls"],
            ["show", self.message_id],
            ["runs"],
            ["status", "--no-prs"],
            ["metrics", "--format", "table"],
            ["metrics", "--format", "json"],
            ["metrics", "--concise"],
        ]
        for argv in cases:
            with self.subTest(argv=argv):
                with tempfile.TemporaryDirectory() as left, tempfile.TemporaryDirectory() as right:
                    left_home, right_home = Path(left), Path(right)
                    _seed(left_home)
                    _seed(right_home)
                    _, legacy = self._run(argv, home=left_home)
                    _, candidate = self._run(
                        argv, {"AGENTS_METRICS_V2": "on"}, home=right_home
                    )
                if argv[-1] == "json":
                    legacy_data = json.loads(legacy)
                    candidate_data = json.loads(candidate)
                    self.assertEqual(candidate_data, legacy_data)
                else:
                    self.assertEqual(candidate, legacy)

    def test_web_metrics_endpoint_keeps_payload_with_v2_on(self) -> None:
        self.settings.ensure_dirs()
        servers: list[ThreadingHTTPServer] = []
        try:
            bound = type(
                "BoundHandler",
                (web.Handler,),
                {"settings": self.settings, "org": self.org},
            )
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), bound)
            httpd.daemon_threads = True
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            servers.append(httpd)
            url = f"http://127.0.0.1:{httpd.server_address[1]}/api/metrics?days=7"
            opener = build_opener(ProxyHandler({}))
            base = {
                key: value
                for key, value in os.environ.items()
                if not key.startswith("AGENTS_")
            }
            with mock.patch.dict(os.environ, base, clear=True):
                with mock.patch.object(db, "utcnow", return_value=FIXED_NOW):
                    with opener.open(Request(url), timeout=5) as response:
                        legacy = json.loads(response.read().decode("utf-8"))
            with mock.patch.dict(os.environ, {**base, "AGENTS_METRICS_V2": "on"}, clear=True):
                with mock.patch.object(db, "utcnow", return_value=FIXED_NOW):
                    with opener.open(Request(url), timeout=5) as response:
                        candidate = json.loads(response.read().decode("utf-8"))
            self.assertEqual(candidate, legacy)
        finally:
            for httpd in servers:
                httpd.shutdown()
                httpd.server_close()


from agentsctl import web  # noqa: E402


if __name__ == "__main__":
    unittest.main()
