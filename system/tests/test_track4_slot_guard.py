"""Gate-day canary quarter-hour slot guard and schedule audit pinning.

Run with:
  TMPDIR=/tmp python3 -m unittest system.tests.test_track4_slot_guard -v
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

SYSTEM = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SYSTEM))

from agentsctl import canary_slot, cli, db, restart, scheduler, update as update_mod  # noqa: E402
from agentsctl.config import AgentConfig, Org, Settings  # noqa: E402
from agentsctl.supervisor import Supervisor  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]

SAFE_NOW = datetime(2026, 12, 31, 19, 20, tzinfo=timezone.utc)
IN_WINDOW_NOW = datetime(2026, 12, 31, 20, 0, 30, tzinfo=timezone.utc)


class CanarySlotWindowTests(unittest.TestCase):
    def test_guarded_windows_are_quarter_hour_minus_30s_to_plus_2m(self) -> None:
        inside = (
            "2026-12-31T19:59:30Z",
            "2026-12-31T20:00:00Z",
            "2026-12-31T20:02:00Z",
            "2026-12-31T20:14:30Z",
            "2026-12-31T20:17:00Z",
            "2026-12-31T20:29:30Z",
            "2026-12-31T20:32:00Z",
            "2026-12-31T20:44:30Z",
            "2026-12-31T20:47:00Z",
            "2027-01-01T13:00:19Z",
        )
        outside = (
            "2026-12-31T19:59:29Z",
            "2026-12-31T20:02:01Z",
            "2026-12-31T20:14:29Z",
            "2026-12-31T20:17:01Z",
            "2026-12-31T20:29:29Z",
            "2026-12-31T20:32:01Z",
            "2026-12-31T20:44:29Z",
            "2026-12-31T20:47:01Z",
            "2027-01-01T13:04:05Z",
        )
        for stamp in inside:
            with self.subTest(stamp=stamp):
                self.assertTrue(canary_slot.in_guarded_window(stamp))
        for stamp in outside:
            with self.subTest(stamp=stamp):
                self.assertFalse(canary_slot.in_guarded_window(stamp))

    def test_guard_is_inert_before_canary_window_and_after_gate_close(self) -> None:
        self.assertFalse(canary_slot.pre_close("2026-12-25T13:04:04Z"))
        self.assertFalse(canary_slot.in_guarded_window("2026-12-25T13:03:00Z"))
        self.assertTrue(canary_slot.pre_close("2026-12-25T13:04:05Z"))
        self.assertTrue(canary_slot.in_guarded_window("2026-12-25T13:14:45Z"))
        self.assertFalse(canary_slot.pre_close("2027-01-01T13:04:05Z"))
        self.assertFalse(canary_slot.in_guarded_window("2027-01-01T13:14:45Z"))

    def test_operation_overlap_covers_span_crossing_into_window(self) -> None:
        # pm triage at :57:24 with a 240s span crosses :59:30 and must skip.
        overlap = canary_slot.operation_overlap("2027-01-01T00:57:24Z", 240)
        self.assertIsNotNone(overlap)
        self.assertEqual(canary_slot.iso(overlap[0]), "2027-01-01T00:59:30Z")
        self.assertEqual(canary_slot.iso(overlap[1]), "2027-01-01T01:02:00Z")
        # sched_self_update at :17:24 + 180s ends :20:24, clear of windows.
        self.assertIsNone(canary_slot.operation_overlap("2027-01-01T00:17:24Z", 180))
        self.assertTrue(canary_slot.operation_safe("2027-01-01T00:17:24Z", span_seconds=180))
        # an update starting :29:00 with a 120s envelope crosses :29:30.
        self.assertIsNotNone(canary_slot.operation_overlap("2027-01-01T00:29:00Z", 120))
        # gate closed: guard inert even with a long span.
        self.assertIsNone(canary_slot.operation_overlap("2027-01-01T13:04:05Z", 600))
        self.assertTrue(canary_slot.operation_safe("2027-01-01T13:04:05Z", span_seconds=600))


class CanarySlotCliTests(unittest.TestCase):
    def _run(self, *argv: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [str(REPO_ROOT / "agentsctl"), *argv],
            capture_output=True,
            text=True,
        )

    def test_clear_exit_codes_and_status_json(self) -> None:
        guarded = self._run(
            "canary-slot", "clear", "--span", "240", "--now", "2027-01-01T00:57:24Z"
        )
        self.assertEqual(guarded.returncode, 1, guarded.stdout + guarded.stderr)
        self.assertIn("guarded window 2027-01-01T00:59:30Z..2027-01-01T01:02:00Z", guarded.stdout)
        clear = self._run(
            "canary-slot", "clear", "--span", "180", "--now", "2027-01-01T00:17:24Z"
        )
        self.assertEqual(clear.returncode, 0, clear.stdout + clear.stderr)
        status = self._run(
            "canary-slot", "status", "--json", "--now", "2027-01-01T13:04:05Z"
        )
        self.assertEqual(status.returncode, 0, status.stdout + status.stderr)
        payload = json.loads(status.stdout)
        self.assertFalse(payload["active"])
        self.assertFalse(payload["in_guarded_window"])

    def test_cmd_canary_slot_namespace(self) -> None:
        args = argparse.Namespace(
            canary_slot_command="clear",
            span=240,
            now="2027-01-01T00:30:00Z",
            json=True,
        )
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.cmd_canary_slot(args)
        self.assertEqual(code, 1)
        payload = json.loads(out.getvalue())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["overlap_window_start"], "2027-01-01T00:29:30Z")


class ScheduleSlotAuditTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = json.loads(
            (REPO_ROOT / "system" / "config" / "schedules.json").read_text(
                encoding="utf-8"
            )
        )
        self.by_id = {
            item.get("id"): item for item in self.store if isinstance(item, dict)
        }

    def test_enabled_schedule_set_matches_audit_table(self) -> None:
        audited = {
            "ANON:Standup: review org state and report",
            "ANON:PR triage tick",
            "sched_plan_tick",
            "sched_maintenance",
            "sched_worktree_lifecycle",
            "sched_dead_settle",
            "sched_corpus_refresh",
            "sched_branch_hygiene",
            "sched_panel_hygiene",
            "sched_panel_static_shadow",
            "sched_metrics_v2_shadow",
            "sched_track4_soak_verify",
            "sched_panel_static_soak_verify",
            "sched_metrics_v2_soak_verify",
            "sched_expansion_week_verify",
            "sched_track4_onweek_health",
            "sched_track4_retirement_verify",
            "sched_track4_retirement_reaudit",
            "sched_track4_g5_reaudit",
            "sched_track4_precloseout_1245",
            "sched_track4_precloseout_1302",
            "sched_track4_g2_waiver",
            "sched_track4_lift_finalize",
            "sched_track4_g4_dispatch",
            "sched_resources_weekly",
            "sched_self_improvement",
            "sched_self_update",
            "sched_ops_loopback_weekly",
            "sched_office_catch_up",
            "sched_runtime_prune",
            "sched_public_sync",
        }
        if not (REPO_ROOT / "system" / "agentsctl" / "public_sync.py").is_file():
            # The public mirror projection omits the private-only public_sync
            # module and therefore its sched_public_sync row.
            audited.discard("sched_public_sync")
        enabled = set()
        for item in self.store:
            if not isinstance(item, dict) or item.get("enabled") is False:
                continue
            enabled.add(item.get("id") or "ANON:" + str(item.get("subject")))
        self.assertEqual(enabled, audited)

    def test_gate_day_guards_pinned(self) -> None:
        update_guard = self.by_id["sched_self_update"]["guard"]
        self.assertEqual(
            update_guard,
            "./agentsctl work has-work --idle-agent ops && "
            "./agentsctl canary-slot clear --span 180",
        )
        improvement_guard = self.by_id["sched_self_improvement"]["guard"]
        self.assertIn("--backlog-max-in-progress 3", improvement_guard)
        self.assertNotIn("metrics budget", improvement_guard)
        self.assertNotIn("--max-tokens", improvement_guard)
        self.assertTrue(
            improvement_guard.endswith("./agentsctl canary-slot clear --span 180")
        )
        triage = next(
            item
            for item in self.store
            if item.get("subject") == "PR triage tick"
        )
        self.assertTrue(triage["guard"].endswith("./agentsctl canary-slot clear --span 240"))

    def test_g7_validated_schedules_unchanged(self) -> None:
        expected = {
            "sched_metrics_v2_shadow": ("metrics-v2-shadow", "15m", None, "home"),
            "sched_panel_static_shadow": ("panel-static-shadow", "15m", None, "home"),
            "sched_track4_onweek_health": ("track4-onweek-verify", "6h", None, "home"),
            "sched_track4_retirement_verify": (
                "track4-onweek-verify",
                None,
                "15 13 1 1 *",
                "home",
            ),
            "sched_track4_g5_reaudit": (None, None, "20 13 1 1 *", "home"),
        }
        for schedule_id, (job, every, cron, location) in expected.items():
            with self.subTest(schedule=schedule_id):
                item = self.by_id[schedule_id]
                self.assertIsNot(item.get("enabled"), False)
                self.assertEqual(item.get("job"), job)
                self.assertEqual(item.get("every"), every)
                self.assertEqual(item.get("cron"), cron)
                self.assertEqual(item.get("location"), location)
                self.assertEqual(item.get("agent"), "ops")
                self.assertEqual(str(item.get("type") or "task"), "task")
                if schedule_id not in {
                    "sched_track4_onweek_health",
                    "sched_metrics_v2_shadow",
                    "sched_panel_static_shadow",
                }:
                    self.assertIs(item.get("outside_window"), True)
                    self.assertIn("date(2027,1,1)", item.get("guard") or "")
        self.assertIsNone(self.by_id["sched_track4_precloseout_1245"].get("job"))
        self.assertEqual(
            self.by_id["sched_track4_precloseout_1245"]["cron"], "45 12 1 1 *"
        )
        self.assertEqual(
            self.by_id["sched_track4_precloseout_1302"]["cron"], "2 13 1 1 *"
        )
        self.assertIsNone(self.by_id["sched_track4_g2_waiver"].get("job"))
        self.assertEqual(
            self.by_id["sched_track4_g2_waiver"]["cron"], "6 13 1 1 *"
        )
        self.assertIsNone(self.by_id["sched_track4_lift_finalize"].get("job"))
        self.assertEqual(
            self.by_id["sched_track4_lift_finalize"]["cron"], "45 13 1 1 *"
        )
        self.assertIsNone(self.by_id["sched_track4_g4_dispatch"].get("job"))
        self.assertEqual(
            self.by_id["sched_track4_g4_dispatch"]["cron"], "18 13 1 1 *"
        )

    def test_scheduler_guard_expression_in_isolated_home(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            wrapper = home / "agentsctl"
            wrapper.write_text(
                "#!/bin/sh\n"
                f'exec env PYTHONPATH="{SYSTEM}" python3 -m agentsctl.cli "$@"\n',
                encoding="utf-8",
            )
            wrapper.chmod(0o755)
            settings = Settings(home=home, file_env={}, env={})
            spec = {"guard": "./agentsctl canary-slot clear --span 240"}
            with mock.patch.dict(
                os.environ, {"AGENTS_CANARY_SLOT_NOW": "2027-01-01T00:57:24Z"}
            ):
                ok, detail = scheduler._run_guard(spec, settings)
            self.assertFalse(ok)
            self.assertEqual(detail["exit"], 1)
            self.assertIn("guarded window", detail["stdout"])
            with mock.patch.dict(
                os.environ, {"AGENTS_CANARY_SLOT_NOW": "2027-01-01T00:47:24Z"}
            ):
                ok, detail = scheduler._run_guard(spec, settings)
            self.assertTrue(ok, detail)


class UpdateGateSlotGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.origin = self.root / "origin.git"
        self._git(["init", "--bare", "-b", "main", str(self.origin)])
        seed = self.root / "seed"
        self._git(["init", "-b", "main", str(seed)])
        self._configure(seed)
        (seed / "agentsctl").write_text("#!/bin/sh\n", encoding="utf-8")
        (seed / "README.md").write_text("seed\n", encoding="utf-8")
        (seed / "system" / "pyproject.toml").parent.mkdir(parents=True)
        (seed / "system" / "pyproject.toml").write_text("[project]\nname = 'x'\n", encoding="utf-8")
        self._git(["-C", str(seed), "add", "-A"])
        self._git(["-C", str(seed), "commit", "-m", "seed"])
        self._git(["-C", str(seed), "remote", "add", "origin", str(self.origin)])
        self._git(["-C", str(seed), "push", "-u", "origin", "main"])
        self.home = self.root / "home"
        self._git(["clone", str(self.origin), str(self.home)])
        self._configure(self.home)
        self.settings = Settings(home=self.home, file_env={}, env={})

    def _git(self, argv: list[str]) -> subprocess.CompletedProcess:
        completed = subprocess.run(["git", *argv], capture_output=True, text=True)
        self.assertEqual(0, completed.returncode, completed.stderr)
        return completed

    def _configure(self, path: Path) -> None:
        for key, value in (("user.name", "t"), ("user.email", "t@example.com")):
            self._git(["-C", str(path), "config", key, value])

    def test_update_defers_in_guarded_window_without_mutating(self) -> None:
        head = self._git(["-C", str(self.home), "rev-parse", "HEAD"]).stdout.strip()
        report = update_mod.update(
            self.settings, restart=True, now="2026-12-31T20:00:30Z"
        )
        self.assertEqual(report["changed"], 0)
        self.assertEqual(report["restart"], "deferred:canary-slot")
        self.assertEqual(report["web"], "deferred:canary-slot")
        self.assertEqual(report["release"]["state"], "deferred:canary-slot")
        self.assertEqual(report["from"], head)
        self.assertEqual(report["to"], head)
        self.assertTrue(any("canary slot guard" in w for w in report["warnings"]))
        self.assertFalse((self.settings.runtime_dir / restart.REQUEST_FILE).exists())
        self.assertFalse((self.settings.runtime_dir / restart.WEB_REQUEST_FILE).exists())

    def test_update_runs_outside_window_and_after_gate_close(self) -> None:
        with mock.patch.object(
            update_mod.restart_mod,
            "running_builds",
            return_value={"head": "seed", "stale": [], "supervisor": None, "web": None, "web_running": False},
        ):
            safe = update_mod.update(
                self.settings, restart=True, now="2026-12-31T20:17:24Z"
            )
            after = update_mod.update(
                self.settings, restart=True, now="2027-01-01T13:14:45Z"
            )
        self.assertEqual(safe["restart"], "skipped")
        self.assertEqual(after["restart"], "skipped")
        self.assertEqual(safe["changed"], 0)
        self.assertEqual(after["changed"], 0)


class SupervisorSlotGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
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

    def test_restart_application_deferred_inside_guard_window(self) -> None:
        supervisor = Supervisor(self.settings, self.org)
        try:
            restart.request(self.settings, "gate-day test")
            with mock.patch.object(
                canary_slot, "utcnow", return_value=IN_WINDOW_NOW
            ), mock.patch.object(restart, "managed_unit", return_value=None):
                self.assertTrue(supervisor._restart_if_requested(self.conn))
            self.assertFalse(supervisor._stop.is_set())
            self.assertFalse(supervisor.respawn_requested)
            self.assertTrue((self.settings.runtime_dir / restart.REQUEST_FILE).exists())
            with mock.patch.object(
                canary_slot, "utcnow", return_value=SAFE_NOW
            ), mock.patch.object(restart, "managed_unit", return_value=None):
                self.assertTrue(supervisor._restart_if_requested(self.conn))
            self.assertTrue(supervisor._stop.is_set())
            self.assertTrue(supervisor.respawn_requested)
            self.assertFalse((self.settings.runtime_dir / restart.REQUEST_FILE).exists())
        finally:
            supervisor.close()

    def test_web_restart_deferred_inside_guard_window(self) -> None:
        supervisor = Supervisor(self.settings, self.org)
        try:
            path = restart.request_web(self.settings, "panel stale")
            with mock.patch.object(
                canary_slot, "utcnow", return_value=IN_WINDOW_NOW
            ), mock.patch.object(restart, "ensure_web") as ensure:
                self.assertFalse(supervisor._restart_if_requested(self.conn))
            ensure.assert_not_called()
            self.assertTrue(path.exists())
            with mock.patch.object(
                canary_slot, "utcnow", return_value=SAFE_NOW
            ), mock.patch.object(
                restart, "ensure_web", return_value={"web": "restarted", "pid": 42}
            ) as ensure:
                self.assertFalse(supervisor._restart_if_requested(self.conn))
            ensure.assert_called_once()
            self.assertFalse(path.exists())
        finally:
            supervisor.close()

    def test_shipped_guards_use_clear_span_and_keep_canary_producers(self) -> None:
        store = json.loads(
            (REPO_ROOT / "system" / "config" / "schedules.json").read_text(
                encoding="utf-8"
            )
        )
        guarded = [
            item
            for item in store
            if isinstance(item, dict)
            and "canary-slot clear" in str(item.get("guard") or "")
        ]
        self.assertEqual(len(guarded), 3)
        for item in guarded:
            label = item.get("id") or item.get("subject")
            self.assertNotIn(
                label,
                {
                    "sched_track4_onweek_health",
                    "sched_track4_retirement_verify",
                    "sched_track4_g5_reaudit",
                    "sched_metrics_v2_shadow",
                    "sched_panel_static_shadow",
                },
            )


if __name__ == "__main__":
    unittest.main()
