"""Track 4 on-week gate job, schedules and retirement eligibility checks.

Run with:
  python3 -m unittest system.tests.test_track4_onweek -v
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

SYSTEM = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SYSTEM))

from agentsctl import (  # noqa: E402
    cli,
    db,
    scheduler,
    selfcheck,
    track4_onweek,
)
from agentsctl.config import Org, Settings  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]

ENV_LINES = (
    "AGENTS_GUARD_ENGINE_V2=on\n"
    "AGENTS_PROMPT_BUILDER_V2=on\n"
    "AGENTS_RUNNER_STAGES_V2=on\n"
    "AGENTS_PANEL_STATIC_V2=on\n"
    "AGENTS_METRICS_V2=on\n"
    "AGENTS_EXPANSION_PROFILE=track3-expansion-2026-12\n"
)

EXPANSION_SCHEDULE = {
    "id": "sched_expansion_week_verify",
    "agent": "ops",
    "cron": "30 3 31 12 *",
    "tz": "UTC",
    "location": "home",
    "outside_window": True,
    "enabled": True,
    "type": "task",
    "priority": "normal",
    "subject": "Track 3 phase 6 expansion-profile one-week shadow close-out (2026-12-31T03:30Z)",
    "guard": (
        "python3 -c \"import datetime,sys; sys.exit(0 if "
        "datetime.datetime.now(datetime.timezone.utc).date()==datetime.date(2026,12,31) else 1)\""
    ),
}


class Track4OnWeekFixture(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        self.config = self.home / "system" / "config"
        self.config.mkdir(parents=True)
        self.docs = self.home / "docs"
        self.docs.mkdir(parents=True)
        self.shadow_dir = self.home / "runtime" / "usage" / "shadow"
        self.shadow_dir.mkdir(parents=True)

        self.env_path = self.home / "copilot.env"
        self.env_path.write_text(ENV_LINES, encoding="utf-8")
        self.env_sha = hashlib.sha256(self.env_path.read_bytes()).hexdigest()
        patcher = mock.patch.object(
            track4_onweek, "EXPECTED_ENV_SHA256", self.env_sha
        )
        patcher.start()
        self.addCleanup(patcher.stop)

        (self.config / "schedules.json").write_text(
            json.dumps([EXPANSION_SCHEDULE]), encoding="utf-8"
        )
        (self.config / "org.json").write_text(
            json.dumps(
                {
                    "agents": {"main": {"role": "Chief of Staff"}, "ops": {"role": "ops"}},
                    "projects": {},
                    "schedules": [],
                }
            ),
            encoding="utf-8",
        )
        (self.shadow_dir / "expansion_profile.window.json").write_text(
            json.dumps(
                {
                    "profile": "track3-expansion-2026-12",
                    "since": "2026-12-24T03:15:00Z",
                    "until": "2026-12-31T03:15:00Z",
                }
            ),
            encoding="utf-8",
        )
        self._write_doc(pending=True)
        self._write_canary(
            "metrics_v2",
            [
                {"ts": "2026-12-25T13:00:25Z", "flag": "off", "matched": True},
                {"ts": "2026-12-25T13:15:25Z", "flag": "on", "matched": True},
                {"ts": "2026-12-25T13:30:25Z", "flag": "on", "matched": True},
            ],
        )
        self._write_canary(
            "panel_static_v2",
            [
                {"ts": "2026-12-25T13:01:25Z", "flag": "off", "matched": True},
                {"ts": "2026-12-25T13:16:25Z", "flag": "on", "matched": True},
                {"ts": "2026-12-25T13:31:25Z", "flag": "on", "matched": True},
            ],
        )
        self._write_shadow(
            "guard_engine_v2",
            [{"ts": "2026-12-25T13:03:34Z", "matched": True}],
        )
        self._write_shadow(
            "prompt_builder_v2",
            [{"ts": "2026-12-25T12:47:38Z", "matched": True}],
        )
        self._write_shadow(
            "runner_stages_v2",
            [{"ts": "2026-12-25T13:03:55Z", "matched": True}],
        )

    def _write_full_week(
        self, stage: str, *, start: str, end: str, until: str | None = None
    ) -> None:
        """Write the 660+ 15m-cadence rows the gate needs for a full week.

        15m cadence from start+20m (inside the 30m edge tolerance) through
        `until` (default `end`, the window end); at least 660 rows, max gap
        15m. Before the window end the rows are compressed into the elapsed
        period so every test that runs early still has 660 rows.
        """
        start_dt = datetime.fromisoformat(start.replace("Z", "+00:00"))
        last_dt = datetime.fromisoformat((until or end).replace("Z", "+00:00"))
        first = start_dt + timedelta(minutes=20)
        total = int((last_dt - first).total_seconds() // 900) + 1
        if total >= 660:
            stamps = [first + timedelta(minutes=15) * i for i in range(total)]
        else:
            step = (last_dt - first) / 659
            stamps = [first + step * i for i in range(660)]
        rows = [
            {"ts": moment.strftime("%Y-%m-%dT%H:%M:%SZ"), "flag": "on", "matched": True}
            for moment in stamps
        ]
        self._write_canary(stage, rows)

    def _write_doc(self, *, pending: bool) -> None:
        after_row = (
            "**After row: pending** until the window ends."
            if pending
            else "After row: baseline 0/0 vs expansion 0/0 recorded."
        )
        (self.docs / "behaviour-contract.md").write_text(
            f"# Contract\n\n## 14. Limits, spend and provider\n\n{after_row}\n",
            encoding="utf-8",
        )

    def _write_canary(self, stage: str, rows: list[dict]) -> None:
        path = self.shadow_dir / f"{stage}.jsonl"
        path.write_text(
            "".join(json.dumps({"stage": stage, **row}) + "\n" for row in rows),
            encoding="utf-8",
        )

    def _append_row(self, stage: str, row: dict) -> None:
        path = self.shadow_dir / f"{stage}.jsonl"
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"stage": stage, **row}) + "\n")

    def _write_shadow(self, stage: str, rows: list[dict]) -> None:
        path = self.shadow_dir / f"{stage}.jsonl"
        path.write_text(
            "".join(json.dumps({"stage": stage, **row}) + "\n" for row in rows),
            encoding="utf-8",
        )

    def _verify(self, iso: str, **kwargs) -> dict:
        now = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        return track4_onweek.verify(self.home, now=now, **kwargs)

    def _full_week(self, *, until: str | None = None) -> None:
        self._write_full_week(
            "metrics_v2",
            start="2026-12-25T13:04:05Z",
            end="2027-01-01T13:04:05Z",
            until=until,
        )
        self._write_full_week(
            "panel_static_v2",
            start="2026-12-25T13:04:03Z",
            end="2027-01-01T13:04:03Z",
            until=until,
        )

    def _full_week_before_closeout(self) -> None:
        """660 rows per stage in a window that ends before the close-out."""
        self._full_week(until="2026-12-30T23:00:00Z")

    def _write_env_without_profile(self) -> str:
        """Remove the AGENTS_EXPANSION_PROFILE line and return the new sha."""
        text = ENV_LINES.replace(
            "AGENTS_EXPANSION_PROFILE=track3-expansion-2026-12\n", ""
        )
        self.env_path.write_text(text, encoding="utf-8")
        return hashlib.sha256(self.env_path.read_bytes()).hexdigest()


class Track4OnWeekVerifyTests(Track4OnWeekFixture):
    def test_health_check_before_eligibility_is_clean_but_not_ok(self) -> None:
        self._full_week_before_closeout()
        report = self._verify("2026-12-30T23:00:00Z")
        self.assertFalse(report["ok"])
        self.assertFalse(report["eligible"])
        self.assertFalse(report["flags_eligible"])
        self.assertFalse(report["clock_eligible"])
        self.assertEqual(report["drift"], [])
        self.assertTrue(report["env"]["sha256_ok"])
        self.assertTrue(all(item["on"] for item in report["env"]["flags"].values()))
        self.assertTrue(all(not item["eligible"] for item in report["env"]["flags"].values()))
        self.assertTrue(all(item["ok"] for item in report["canaries"].values()))
        self.assertTrue(all(item["static"] for item in report["shadow_static"].values()))
        self.assertEqual(report["expansion"]["status"], "pending")
        self.assertFalse(report["expansion"]["satisfied"])
        text = json.dumps(report)
        self.assertNotIn("fixture task", text)

    def test_eligibility_boundaries_per_flag_and_retirement_ok(self) -> None:
        self._write_doc(pending=False)
        self._full_week()
        before = self._verify("2027-01-01T13:04:02Z")
        self.assertFalse(before["clock_eligible"])
        self.assertFalse(before["env"]["flags"]["AGENTS_PANEL_STATIC_V2"]["clock_eligible"])
        panel_only = self._verify("2027-01-01T13:04:03Z")
        self.assertTrue(panel_only["env"]["flags"]["AGENTS_PANEL_STATIC_V2"]["eligible"])
        self.assertFalse(panel_only["env"]["flags"]["AGENTS_GUARD_ENGINE_V2"]["eligible"])
        self.assertFalse(panel_only["flags_eligible"])
        self.assertFalse(panel_only["ok"])
        at_gate = self._verify("2027-01-01T13:04:05Z")
        self.assertTrue(at_gate["flags_eligible"])
        self.assertTrue(at_gate["clock_eligible"])
        self.assertEqual(at_gate["drift"], [])
        self.assertEqual(at_gate["expansion"]["status"], "verified")
        self.assertTrue(at_gate["ok"])
        self.assertTrue(at_gate["eligible"])
        for info in at_gate["env"]["flags"].values():
            self.assertTrue(info["eligible"])
            self.assertEqual(info["seconds_to_eligible"], 0)

    def test_flag_rollback_and_env_hash_mismatch_are_drift(self) -> None:
        self._write_doc(pending=False)
        self._full_week()
        self.env_path.write_text(
            ENV_LINES.replace("AGENTS_GUARD_ENGINE_V2=on", "AGENTS_GUARD_ENGINE_V2=shadow"),
            encoding="utf-8",
        )
        new_sha = hashlib.sha256(self.env_path.read_bytes()).hexdigest()
        with mock.patch.object(track4_onweek, "EXPECTED_ENV_SHA256", new_sha):
            report = self._verify("2027-01-01T13:15:00Z")
        self.assertFalse(report["ok"])
        self.assertIn("flag_not_on:AGENTS_GUARD_ENGINE_V2", report["drift"])
        self.assertFalse(report["env"]["flags"]["AGENTS_GUARD_ENGINE_V2"]["on"])
        self.assertFalse(report["env"]["flags"]["AGENTS_GUARD_ENGINE_V2"]["eligible"])
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertIn("copilot_env_sha_mismatch", report["drift"])
        self.assertFalse(report["env"]["sha256_ok"])
        self.assertFalse(report["ok"])

    def test_canary_mismatch_error_or_flag_off_post_flip_is_drift(self) -> None:
        self._write_doc(pending=False)
        self._full_week()
        self._append_row(
            "metrics_v2",
            {"ts": "2026-12-25T14:00:25Z", "flag": "on", "matched": False},
        )
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertIn("canary_unmatched:metrics_v2", report["drift"])
        self.assertFalse(report["canaries"]["metrics_v2"]["ok"])

        self._full_week()
        self._append_row(
            "metrics_v2",
            {"ts": "2026-12-25T14:00:25Z", "flag": "on", "matched": True, "error": "RuntimeError"},
        )
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertIn("canary_error:metrics_v2", report["drift"])
        self.assertFalse(report["ok"])

        self._full_week()
        self._append_row(
            "panel_static_v2",
            {"ts": "2026-12-25T14:00:25Z", "flag": "off", "matched": True},
        )
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertIn("canary_flag_not_on:panel_static_v2", report["drift"])
        self.assertEqual(
            report["canaries"]["panel_static_v2"]["flag_modes"],
            {"on": report["canaries"]["panel_static_v2"]["post_flip_rows"] - 1, "off": 1},
        )
        self.assertFalse(report["ok"])

    def test_shadow_log_static_requires_no_post_flip_rows(self) -> None:
        self._write_doc(pending=False)
        self._full_week()
        self._append_row(
            "guard_engine_v2",
            {"ts": "2026-12-26T00:00:00Z", "matched": True},
        )
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertIn("shadow_not_static:guard_engine_v2", report["drift"])
        self.assertFalse(report["shadow_static"]["guard_engine_v2"]["static"])
        self.assertEqual(report["shadow_static"]["guard_engine_v2"]["after_flip_rows"], 1)
        self.assertFalse(report["ok"])

    def test_expansion_closeout_dependency(self) -> None:
        self._full_week()
        at_gate = self._verify("2027-01-01T13:15:00Z")
        self.assertIn("expansion_closeout_missing", at_gate["drift"])
        self.assertEqual(at_gate["expansion"]["status"], "missing")
        self.assertFalse(at_gate["expansion"]["satisfied"])
        self.assertFalse(at_gate["ok"])

        self._write_doc(pending=False)
        verified = self._verify("2027-01-01T13:15:00Z")
        self.assertEqual(verified["expansion"]["status"], "verified")
        self.assertTrue(verified["expansion"]["satisfied"])
        self.assertTrue(verified["ok"])

        (self.shadow_dir / "expansion_profile.window.json").write_text(
            json.dumps({"profile": "other", "until": "2026-12-31T03:15:00Z"}),
            encoding="utf-8",
        )
        changed = self._verify("2027-01-01T13:15:00Z")
        self.assertIn("expansion_window_missing_or_changed", changed["drift"])
        self.assertFalse(changed["ok"])

    def test_coverage_gap_and_stale_edges_are_drift(self) -> None:
        self._write_doc(pending=False)
        # Low coverage: only the 2-row fixture, far below 660.
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertIn("canary_coverage_low:metrics_v2", report["drift"])
        self.assertIn("canary_coverage_low:panel_static_v2", report["drift"])
        self.assertFalse(report["ok"])

        # Gap: drop a middle slot from an otherwise full week.
        self._full_week()
        path = self.shadow_dir / "metrics_v2.jsonl"
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        mid = next(
            i for i, row in enumerate(rows) if row["ts"] >= "2026-12-29T00:00:00Z"
        )
        self._write_canary("metrics_v2", rows[:mid] + rows[mid + 4 :])
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertIn("canary_gap:metrics_v2", report["drift"])
        self.assertGreater(
            report["canaries"]["metrics_v2"]["coverage"]["max_gap_seconds"], 1800
        )
        self.assertFalse(report["ok"])

        # Pre-eligibility (elapsed < 7 days): the row threshold scales to the
        # elapsed slots, so an on-track early canary is not coverage drift.
        self._full_week_before_closeout()
        report = self._verify("2026-12-30T23:00:00Z")
        self.assertEqual(report["drift"], [])
        self.assertLess(
            report["canaries"]["metrics_v2"]["coverage"]["min_rows"], 660
        )

        # Stale end: the week stops an hour before the window end.
        self._write_full_week(
            "metrics_v2",
            start="2026-12-25T13:04:05Z",
            end="2027-01-01T13:04:05Z",
            until="2027-01-01T12:00:00Z",
        )
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertIn("canary_stale_end:metrics_v2", report["drift"])
        self.assertFalse(report["ok"])

        # Stale start: the first row arrives an hour after the live start.
        self._write_full_week(
            "metrics_v2",
            start="2026-12-25T14:04:05Z",
            end="2027-01-01T13:04:05Z",
            until="2027-01-01T12:00:00Z",
        )
        row = {"ts": "2027-01-01T13:04:05Z", "flag": "on", "matched": True}
        self._append_row("metrics_v2", row)
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertIn("canary_stale_start:metrics_v2", report["drift"])
        self.assertFalse(report["ok"])

    def test_missing_canary_is_only_missing_drift(self) -> None:
        self._write_doc(pending=False)
        self._full_week()
        (self.shadow_dir / "metrics_v2.jsonl").unlink()
        report = self._verify("2027-01-01T13:15:00Z")
        self.assertEqual(
            [item for item in report["drift"] if "metrics_v2" in item],
            ["canary_missing:metrics_v2"],
        )
        self.assertFalse(report["ok"])

    def test_env_sha_reconciles_with_expansion_closeout(self) -> None:
        self._write_doc(pending=False)
        self._full_week()
        self.assertEqual(self._verify("2027-01-01T13:15:00Z")["drift"], [])

        # Close-out removes only the AGENTS_EXPANSION_PROFILE line: accepted.
        post_sha = self._write_env_without_profile()
        with mock.patch.object(track4_onweek, "POST_CLOSEOUT_ENV_SHA256", post_sha):
            report = self._verify("2027-01-01T13:15:00Z")
        self.assertEqual(report["env"]["sha_mode"], "post_closeout")
        self.assertEqual(report["env"]["expected_sha256"], post_sha)
        self.assertTrue(report["env"]["sha256_ok"])
        self.assertNotIn("copilot_env_sha_mismatch", report["drift"])

        # Any other edit is still drift.
        self.env_path.write_text(
            self.env_path.read_text(encoding="utf-8").replace(
                "AGENTS_METRICS_V2=on", "AGENTS_METRICS_V2=shadow"
            ),
            encoding="utf-8",
        )
        with mock.patch.object(track4_onweek, "POST_CLOSEOUT_ENV_SHA256", post_sha):
            report = self._verify("2027-01-01T13:15:00Z")
        self.assertIn("copilot_env_sha_mismatch", report["drift"])
        self.assertIn("flag_not_on:AGENTS_METRICS_V2", report["drift"])
        self.assertFalse(report["ok"])

    def test_cli_exit_codes_and_keys_only_json(self) -> None:
        self._full_week()
        with mock.patch.dict(
            os.environ, {"AGENTS_ORG_CONFIG": "", "AGENTS_SCHEDULES_CONFIG": ""}
        ):
            args = argparse.Namespace(
                home=str(self.home), track4_command="onweek", now="2026-12-26T00:00:00Z", json=True
            )
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = cli.cmd_track4(args)
            self.assertEqual(code, 1)
            payload = json.loads(out.getvalue())
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["job"], track4_onweek.JOB_NAME)
            self.assertEqual(
                set(payload["env"]["flags"]), set(track4_onweek.V2_FLAGS)
            )

            args = argparse.Namespace(
                home=str(self.home),
                track4_command="onweek",
                now="2027-01-01T13:15:00Z",
                json=True,
            )
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = cli.cmd_track4(args)
            self.assertEqual(code, 1)  # expansion after row still pending
            self._write_doc(pending=False)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = cli.cmd_track4(args)
            self.assertEqual(code, 0)
            self.assertTrue(json.loads(out.getvalue())["ok"])


class Track4OnWeekScheduleAndJobTests(Track4OnWeekFixture):
    def test_shipped_schedules_and_loader(self) -> None:
        store = json.loads(
            (REPO_ROOT / "system" / "config" / "schedules.json").read_text(
                encoding="utf-8"
            )
        )
        by_id = {item.get("id"): item for item in store}
        health = by_id["sched_track4_onweek_health"]
        self.assertEqual(health["job"], track4_onweek.JOB_NAME)
        self.assertEqual(health["agent"], "ops")
        self.assertEqual(health["every"], "6h")
        self.assertEqual(health["location"], "home")
        self.assertTrue(health["enabled"])
        self.assertEqual(health["priority"], "low")
        after = datetime(2026, 12, 25, 13, 30, tzinfo=timezone.utc)
        nxt = scheduler.next_fire(health, after)
        self.assertEqual(nxt, datetime(2026, 12, 25, 19, 30, tzinfo=timezone.utc))

        retirement = by_id["sched_track4_retirement_verify"]
        self.assertEqual(retirement["job"], track4_onweek.JOB_NAME)
        self.assertEqual(retirement["agent"], "ops")
        self.assertEqual(retirement["cron"], "15 13 1 1 *")
        self.assertEqual(retirement["tz"], "UTC")
        self.assertEqual(retirement["location"], "home")
        self.assertTrue(retirement["outside_window"])
        self.assertTrue(retirement["enabled"])
        self.assertEqual(retirement["priority"], "normal")
        self.assertIn("date(2027,1,1)", retirement["guard"])
        self.assertEqual(
            scheduler.next_fire(retirement, datetime(2026, 12, 26, 0, 0, tzinfo=timezone.utc)),
            datetime(2027, 1, 1, 13, 15, tzinfo=timezone.utc),
        )
        self.assertEqual(
            scheduler.next_fire(retirement, datetime(2027, 1, 1, 13, 15, tzinfo=timezone.utc)),
            datetime(2028, 1, 1, 13, 15, tzinfo=timezone.utc),
        )

        loaded = {
            item.get("id"): item
            for item in Org.load(REPO_ROOT / "system" / "config" / "org.json").schedules
        }
        self.assertEqual(loaded["sched_track4_onweek_health"]["job"], track4_onweek.JOB_NAME)
        self.assertEqual(
            loaded["sched_track4_retirement_verify"]["job"], track4_onweek.JOB_NAME
        )
        planned = {
            row["id"]: row
            for row in scheduler.plan(
                Org.load(REPO_ROOT / "system" / "config" / "org.json"),
                "home",
                now=datetime(2026, 12, 25, 14, 0, tzinfo=timezone.utc),
            )["schedules"]
        }
        self.assertEqual(planned["sched_track4_onweek_health"]["state"], "scheduled")
        self.assertEqual(planned["sched_track4_retirement_verify"]["state"], "scheduled")

    def test_selfcheck_doc_drift_still_passes_with_new_schedules(self) -> None:
        settings = Settings(home=REPO_ROOT, file_env={}, env={})
        check = selfcheck._check_doc_drift(settings)
        self.assertTrue(check["ok"], check["detail"])

    def test_scheduler_dispatches_job_and_reports_to_main(self) -> None:
        self._write_doc(pending=False)
        self._full_week()
        settings = Settings(home=self.home, file_env={}, env={})
        settings.ensure_dirs()
        conn = db.connect(settings.db_path)
        db.init_db(conn)
        self.addCleanup(conn.close)
        org = Org(
            agents={"main": {}, "ops": {}},
            projects={},
            schedules=[],
            defaults={},
            source=settings.org_config_path,
        )
        spec = {
            "id": "sched_track4_retirement_verify",
            "job": track4_onweek.JOB_NAME,
            "agent": "ops",
            "cron": "15 13 1 1 *",
            "tz": "UTC",
            "location": "home",
            "outside_window": True,
            "enabled": True,
            "priority": "normal",
        }
        now = datetime(2027, 1, 1, 13, 15, tzinfo=timezone.utc)
        conn.execute(
            "INSERT INTO schedules(id, agent, spec_json, next_run, last_run, enabled, updated_at) "
            "VALUES (?, ?, ?, ?, NULL, 1, ?)",
            (spec["id"], spec["agent"], db.dumps(spec), db.iso(now), db.iso(now)),
        )
        conn.commit()
        fired = scheduler.fire_due(conn, org, settings, now=now, location="home")
        self.assertEqual(fired, [])
        audit = conn.execute(
            "SELECT detail_json FROM audit WHERE action = 'schedule.job'"
        ).fetchone()
        detail = db.loads(audit["detail_json"], {})
        self.assertEqual(detail["job"], track4_onweek.JOB_NAME)
        self.assertTrue(detail["eligible"])
        self.assertEqual(detail["drift"], [])
        self.assertTrue(detail["message_id"])
        report_path = self.home / "runtime" / "usage" / "track4_onweek" / "report.json"
        self.assertTrue(report_path.is_file())
        report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertTrue(report["ok"])
        message = conn.execute(
            "SELECT sender, recipient, type, subject FROM messages WHERE recipient = 'main'"
        ).fetchone()
        self.assertIsNotNone(message)
        self.assertEqual(message["sender"], "ops")
        self.assertEqual(message["type"], "report")
        self.assertIn("retirement eligible", message["subject"])

    def test_health_check_before_eligibility_stays_silent(self) -> None:
        self._full_week_before_closeout()
        settings = Settings(home=self.home, file_env={}, env={})
        settings.ensure_dirs()
        conn = db.connect(settings.db_path)
        db.init_db(conn)
        self.addCleanup(conn.close)
        org = Org(
            agents={"main": {}, "ops": {}},
            projects={},
            schedules=[],
            defaults={},
            source=settings.org_config_path,
        )
        now = datetime(2026, 12, 30, 23, 0, tzinfo=timezone.utc)
        detail = track4_onweek.run(conn, org, settings, now=now)
        self.assertEqual(detail["job"], track4_onweek.JOB_NAME)
        self.assertFalse(detail["eligible"])
        self.assertEqual(detail["drift"], [])
        self.assertIsNone(detail["message_id"])
        count = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        self.assertEqual(count, 0)

    def test_health_check_reports_drift_before_eligibility(self) -> None:
        self._full_week_before_closeout()
        settings = Settings(home=self.home, file_env={}, env={})
        settings.ensure_dirs()
        conn = db.connect(settings.db_path)
        db.init_db(conn)
        self.addCleanup(conn.close)
        org = Org(
            agents={"main": {}, "ops": {}},
            projects={},
            schedules=[],
            defaults={},
            source=settings.org_config_path,
        )
        self._append_row(
            "guard_engine_v2", {"ts": "2026-12-26T00:00:00Z", "matched": True}
        )
        now = datetime(2026, 12, 30, 23, 0, tzinfo=timezone.utc)
        detail = track4_onweek.run(conn, org, settings, now=now)
        self.assertEqual(
            detail["drift"],
            ["shadow_not_static:guard_engine_v2"],
        )
        self.assertTrue(detail["message_id"])
        message = conn.execute(
            "SELECT recipient, type, subject FROM messages WHERE recipient = 'main'"
        ).fetchone()
        self.assertIsNotNone(message)
        self.assertEqual(message["type"], "report")
        self.assertIn("drift", message["subject"])


class KnownStallGapWaiverTests(unittest.TestCase):
    def test_documented_2026_12_26_gaps_are_waived_but_new_gaps_fail(self) -> None:
        start = datetime(2026, 12, 25, 13, 4, 5, tzinfo=timezone.utc)
        now = datetime(2027, 1, 1, 13, 15, tzinfo=timezone.utc)
        first_gap = track4_onweek._canary_coverage(
            "metrics_v2",
            [
                {"ts": "2026-12-26T12:30:27Z"},
                {"ts": "2026-12-26T13:01:20Z"},
            ],
            start,
            now,
        )
        self.assertTrue(first_gap["gap_ok"])
        self.assertEqual(first_gap["max_unwaived_gap_seconds"], 0)
        self.assertEqual(
            [item["seconds"] for item in first_gap["waived_gaps"]], [1853]
        )
        second_gap = track4_onweek._canary_coverage(
            "metrics_v2",
            [
                {"ts": "2026-12-26T16:15:28Z"},
                {"ts": "2026-12-26T17:01:09Z"},
            ],
            start,
            now,
        )
        self.assertTrue(second_gap["gap_ok"])
        self.assertEqual(
            [item["seconds"] for item in second_gap["waived_gaps"]], [2741]
        )
        # A gap one second different from the documented anomaly is not waived.
        changed = [
            {"ts": "2026-12-26T12:30:27Z"},
            {"ts": "2026-12-26T13:01:21Z"},
        ]
        drift = track4_onweek._canary_coverage("metrics_v2", changed, start, now)
        self.assertFalse(drift["gap_ok"])
        self.assertEqual(drift["waived_gaps"], [])
        self.assertEqual(drift["max_unwaived_gap_seconds"], 1854)
        panel = track4_onweek._canary_coverage(
            "panel_static_v2",
            [
                {"ts": "2026-12-26T16:16:24Z"},
                {"ts": "2026-12-26T17:01:11Z"},
            ],
            start,
            now,
        )
        self.assertTrue(panel["gap_ok"])
        self.assertEqual(panel["waived_gaps"][0]["seconds"], 2687)


if __name__ == "__main__":
    unittest.main()
