"""Crash-loop watchdog: detection evidence and bounded remediation.

The 2026-11-30 outage lasted ~11h because bootstrap drift crash-looped under
systemd with no host-side detector: the supervisor's own health probe could not
run, and the debounced mail was the only signal. These tests pin the host-side
path: a fresh tick is healthy, restart/log evidence is a loop, checkout drift
is repaired rather than rolled back, and an unexplained loop rolls back once.

Run with:  python3 -m unittest system.tests.test_watchdog -v
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import deploy, watchdog  # noqa: E402
from agentsctl.config import Settings  # noqa: E402


class WatchdogTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "agents"
        (self.home / "runtime" / "logs").mkdir(parents=True)
        (self.home / "system" / "config").mkdir(parents=True)
        self.settings = Settings(home=self.home, file_env={}, env={})

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _unit(self, **overrides) -> dict:
        unit = {
            "scope": ["systemctl", "--user"],
            "nrestarts": 0,
            "active_state": "inactive",
            "sub_state": "dead",
            "result": "exit-code",
            "uptime_s": 0.0,
        }
        unit.update(overrides)
        return unit

    def test_healthy_does_nothing(self) -> None:
        with mock.patch.object(watchdog.restart_mod, "describe",
                               return_value={"running": True}), \
             mock.patch.object(watchdog, "tick_age", return_value=5.0), \
             mock.patch.object(watchdog, "unit_status",
                               return_value=self._unit(active_state="active", nrestarts=2)), \
             mock.patch.object(watchdog, "_read_log_tail", return_value=("", time.time())), \
             mock.patch.object(watchdog.notifier, "alert_once") as alert:
            report = watchdog.check_and_remediate(self.settings)
        self.assertEqual(report["state"], "healthy")
        self.assertIsNone(report["action"])
        alert.assert_not_called()

    def test_restart_delta_detects_crashloop_and_rolls_back_once(self) -> None:
        now = time.time()
        state = {"samples": [[now - 300, 4], [now - 120, 5]], "last_action": None}
        watchdog._save_state(self.settings, state)
        with mock.patch.object(watchdog.restart_mod, "describe",
                               return_value={"running": False}), \
             mock.patch.object(watchdog, "tick_age", return_value=1200.0), \
             mock.patch.object(watchdog, "unit_status",
                               return_value=self._unit(active_state="active", nrestarts=7,
                                                       uptime_s=20.0)), \
             mock.patch.object(watchdog, "_read_log_tail", return_value=("", time.time())), \
             mock.patch.object(watchdog.deploy, "gate_state", return_value=None), \
             mock.patch.object(watchdog.deploy, "rollback_target", return_value=("prev", None)), \
             mock.patch.object(watchdog.deploy, "active_release", return_value="active"), \
             mock.patch.object(watchdog.deploy, "load_state",
                               return_value={"updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                                                         time.gmtime())}), \
             mock.patch.object(watchdog.deploy, "rollback",
                               return_value={"ok": True, "release": "prev"}) as rollback, \
             mock.patch.object(watchdog, "_ensure_running",
                               return_value={"attempted": False, "ok": True}), \
             mock.patch.object(watchdog.notifier, "alert_once", return_value=True):
            report = watchdog.check_and_remediate(self.settings, threshold=2)
        self.assertEqual(report["state"], "crashloop")
        self.assertEqual(report["action"]["kind"], "rollback")
        self.assertTrue(report["action"]["ok"])
        rollback.assert_called_once()
        saved = json.loads(watchdog.state_path(self.settings).read_text())
        self.assertEqual(saved["rollback_cycle"]["to"], "prev")

        # The active release is now what the rollback selected: no ping-pong.
        with mock.patch.object(watchdog.restart_mod, "describe",
                               return_value={"running": False}), \
             mock.patch.object(watchdog, "tick_age", return_value=1200.0), \
             mock.patch.object(watchdog, "unit_status",
                               return_value=self._unit(active_state="failed",
                                                       result="start-limit-hit",
                                                       nrestarts=8)), \
             mock.patch.object(watchdog, "_read_log_tail", return_value=("", time.time())), \
             mock.patch.object(watchdog.deploy, "gate_state", return_value=None), \
             mock.patch.object(watchdog.deploy, "rollback_target", return_value=("prev", None)), \
             mock.patch.object(watchdog.deploy, "active_release", return_value="prev"), \
             mock.patch.object(watchdog.deploy, "load_state",
                               return_value={"updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                                                         time.gmtime())}), \
             mock.patch.object(watchdog.deploy, "rollback") as second_rollback, \
             mock.patch.object(watchdog, "_ensure_running",
                               return_value={"attempted": True, "ok": True}), \
             mock.patch.object(watchdog.notifier, "alert_once", return_value=True):
            report = watchdog.check_and_remediate(
                self.settings, threshold=2, grace=0.0,
            )
        self.assertFalse(report["action"]["ok"])
        second_rollback.assert_not_called()

    def test_checkout_drift_is_repaired_not_rolled_back(self) -> None:
        tail = "Bootstrap checkout repair skipped: pr1037gate/" * 3
        with mock.patch.object(watchdog.restart_mod, "describe",
                               return_value={"running": False}), \
             mock.patch.object(watchdog, "tick_age", return_value=1200.0), \
             mock.patch.object(watchdog, "unit_status", return_value=None), \
             mock.patch.object(watchdog, "_read_log_tail", return_value=(tail, time.time())), \
             mock.patch.object(watchdog.checkout_guard, "recover",
                               return_value={"recovered": True,
                                             "actions": ["fast-forwarded main"]}), \
             mock.patch.object(watchdog.deploy, "rollback") as rollback, \
             mock.patch.object(watchdog, "_ensure_running",
                               return_value={"attempted": True, "ok": True}), \
             mock.patch.object(watchdog.notifier, "alert_once", return_value=True):
            report = watchdog.check_and_remediate(self.settings)
        self.assertEqual(report["state"], "crashloop")
        self.assertEqual(report["cause"], "checkout-drift")
        self.assertEqual(report["action"]["kind"], "repair-checkout")
        self.assertTrue(report["action"]["ok"])
        rollback.assert_not_called()

    def test_blocked_checkout_drift_escalates_without_rollback(self) -> None:
        tail = "Bootstrap checkout repair skipped: 1 uncommitted code path(s): pr1037gate/" * 3
        with mock.patch.object(watchdog.restart_mod, "describe",
                               return_value={"running": False}), \
             mock.patch.object(watchdog, "tick_age", return_value=1200.0), \
             mock.patch.object(watchdog, "unit_status", return_value=None), \
             mock.patch.object(watchdog, "_read_log_tail", return_value=(tail, time.time())), \
             mock.patch.object(watchdog.checkout_guard, "recover",
                               return_value={"recovered": False, "actions": [],
                                             "reason": "1 uncommitted code path(s): pr1037gate/"}), \
             mock.patch.object(watchdog.deploy, "rollback") as rollback, \
             mock.patch.object(watchdog, "_ensure_running") as ensure, \
             mock.patch.object(watchdog.notifier, "alert_once", return_value=True) as alert:
            report = watchdog.check_and_remediate(self.settings)
        self.assertFalse(report["action"]["ok"])
        self.assertIn("rollback cannot repair", report["action"]["escalate"])
        self.assertIn("agents/<agent>/artifacts/", report["action"]["escalate"])
        self.assertIn("agentsctl update --json", report["action"]["escalate"])
        rollback.assert_not_called()
        ensure.assert_not_called()
        self.assertTrue(alert.call_args.args[1].startswith("watchdog:escalate:"))
        # The supervisor is the outbox drainer and may be the failed unit.
        self.assertIs(alert.call_args.kwargs.get("direct"), True)

    def test_old_release_is_not_rolled_back(self) -> None:
        tail = "Traceback (most recent call last):\n" * 6
        with mock.patch.object(watchdog.restart_mod, "describe",
                               return_value={"running": False}), \
             mock.patch.object(watchdog, "tick_age", return_value=1200.0), \
             mock.patch.object(watchdog, "unit_status", return_value=None), \
             mock.patch.object(watchdog, "_read_log_tail", return_value=(tail, time.time())), \
             mock.patch.object(watchdog.deploy, "gate_state", return_value=None), \
             mock.patch.object(watchdog.deploy, "rollback_target", return_value=("prev", None)), \
             mock.patch.object(watchdog.deploy, "active_release", return_value="active"), \
             mock.patch.object(watchdog.deploy, "load_state",
                               return_value={"updated_at": "2026-01-01T00:00:00Z"}), \
             mock.patch.object(watchdog.deploy, "rollback") as rollback, \
             mock.patch.object(watchdog, "_ensure_running") as ensure, \
             mock.patch.object(watchdog.notifier, "alert_once", return_value=True):
            report = watchdog.check_and_remediate(self.settings)
        self.assertEqual(report["action"]["kind"], "escalate")
        self.assertIn("environmental", report["action"]["detail"])
        rollback.assert_not_called()
        ensure.assert_not_called()

    def test_dry_run_takes_no_action(self) -> None:
        tail = "Bootstrap checkout repair skipped: pr1037gate/" * 3
        with mock.patch.object(watchdog.restart_mod, "describe",
                               return_value={"running": False}), \
             mock.patch.object(watchdog, "tick_age", return_value=1200.0), \
             mock.patch.object(watchdog, "unit_status", return_value=None), \
             mock.patch.object(watchdog, "_read_log_tail", return_value=(tail, time.time())), \
             mock.patch.object(watchdog.checkout_guard, "recover") as recover, \
             mock.patch.object(watchdog, "_ensure_running") as ensure, \
             mock.patch.object(watchdog.notifier, "alert_once") as alert:
            report = watchdog.check_and_remediate(self.settings, dry_run=True)
        self.assertEqual(report["action"]["kind"], "dry-run")
        recover.assert_not_called()
        ensure.assert_not_called()
        alert.assert_not_called()
        self.assertFalse(watchdog.state_path(self.settings).exists())


    def test_dry_run_works_without_a_runtime_dir(self) -> None:
        home = Path(self._tmp.name) / "bare"
        home.mkdir()
        bare = Settings(home=home, file_env={}, env={})
        with mock.patch.object(watchdog.restart_mod, "describe",
                               return_value={"running": False}), \
             mock.patch.object(watchdog, "tick_age", return_value=None), \
             mock.patch.object(watchdog, "unit_status", return_value=None), \
             mock.patch.object(watchdog, "_read_log_tail", return_value=("", None)):
            report = watchdog.check_and_remediate(bare, dry_run=True)
        self.assertEqual(report["state"], "down")
        self.assertFalse((home / "runtime").exists())


    def test_old_crash_markers_before_a_healthy_start_are_ignored(self) -> None:
        tail = (
            "Traceback (most recent call last):\n" * 6
            + "[2026-11-30T18:13:59Z] supervisor started: pid=1, build=02b9618\n"
        )
        self.assertEqual(watchdog._count_crashes(tail), 0)

    def test_crash_markers_after_the_last_lifecycle_line_count(self) -> None:
        tail = (
            "[2026-11-30T18:13:59Z] supervisor stopping; waiting for running agents\n"
            "Bootstrap checkout repair skipped: pr1037gate/\n"
        )
        self.assertEqual(watchdog._count_crashes(tail), 1)


    def test_startup_window_is_not_a_crashloop(self) -> None:
        now = time.time()
        watchdog._save_state(self.settings, {"samples": [[now - 120, 0]]})
        tail = "[2026-11-30T18:13:59Z] supervisor started: pid=1, build=02b9618\n"
        with mock.patch.object(watchdog.restart_mod, "describe",
                               return_value={"running": True}), \
             mock.patch.object(watchdog, "tick_age", return_value=3600.0), \
             mock.patch.object(watchdog, "unit_status",
                               return_value=self._unit(active_state="active",
                                                       nrestarts=5, uptime_s=2.0)), \
             mock.patch.object(watchdog, "_read_log_tail", return_value=(tail, time.time())):
            report = watchdog.check_and_remediate(self.settings, threshold=3)
        self.assertEqual(report["state"], "starting")
        self.assertIsNone(report["action"])

    def test_start_limit_failure_starts_the_unit(self) -> None:
        completed = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
        with mock.patch.object(watchdog.subprocess, "run", return_value=completed) as run:
            report = watchdog._ensure_running(
                self.settings,
                self._unit(active_state="failed", result="start-limit-hit"),
            )
        self.assertTrue(report["ok"])
        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual(commands[0][-2:], ["reset-failed", watchdog.restart_mod.UNIT])
        self.assertEqual(commands[1][-2:], ["start", watchdog.restart_mod.UNIT])

    def test_failed_unit_with_flat_restart_count_is_still_a_crashloop(self) -> None:
        # After systemd gives up it reports Result=exit-code, NRestarts stops
        # rising and the log ages out. The unit is still parked in the
        # start-limit failure with a current checkout, so the watchdog must
        # start it instead of leaving it down forever (2026-12-11 outage).
        tail = "Bootstrap checkout repair skipped: replay_pid20.log\n"
        with mock.patch.object(watchdog.restart_mod, "describe",
                               return_value={"running": False}), \
             mock.patch.object(watchdog, "tick_age", return_value=3600.0), \
             mock.patch.object(watchdog, "unit_status",
                               return_value=self._unit(active_state="failed",
                                                       nrestarts=82, uptime_s=3600.0)), \
             mock.patch.object(watchdog, "_read_log_tail",
                               return_value=(tail, time.time() - 3600)), \
             mock.patch.object(watchdog.checkout_guard, "recover",
                               return_value={"recovered": False, "actions": [],
                                             "reason": None}) as recover, \
             mock.patch.object(watchdog.deploy, "rollback") as rollback, \
             mock.patch.object(watchdog, "_ensure_running",
                               return_value={"attempted": True, "ok": True}) as ensure, \
             mock.patch.object(watchdog.notifier, "alert_once", return_value=True):
            report = watchdog.check_and_remediate(self.settings)
        self.assertEqual(report["state"], "crashloop")
        self.assertEqual(report["cause"], "checkout-drift")
        self.assertEqual(report["action"]["kind"], "repair-checkout")
        self.assertTrue(report["action"]["ok"])
        self.assertIn("already on main and current", report["action"]["detail"])
        recover.assert_called_once()
        rollback.assert_not_called()
        ensure.assert_called_once()

    def test_failed_unit_without_loop_evidence_stays_down(self) -> None:
        with mock.patch.object(watchdog.restart_mod, "describe",
                               return_value={"running": False}), \
             mock.patch.object(watchdog, "tick_age", return_value=3600.0), \
             mock.patch.object(watchdog, "unit_status",
                               return_value=self._unit(active_state="failed",
                                                       nrestarts=1, uptime_s=60.0)), \
             mock.patch.object(watchdog, "_read_log_tail",
                               return_value=("", time.time() - 3600)):
            report = watchdog.check_and_remediate(self.settings)
        self.assertEqual(report["state"], "down")
        self.assertIsNone(report["action"])

    def test_down_supervisor_alerts_after_threshold(self) -> None:
        # Dead-man's switch: a supervisor that is down without crash-loop
        # evidence must still escalate over direct SMTP, not wait for the
        # next hourly update tick.
        now = time.time()
        watchdog._save_state(self.settings, {"down_since": now - 700})
        with mock.patch.object(watchdog.restart_mod, "describe",
                               return_value={"running": False}), \
             mock.patch.object(watchdog, "tick_age", return_value=1200.0), \
             mock.patch.object(watchdog, "unit_status", return_value=None), \
             mock.patch.object(watchdog, "_read_log_tail",
                               return_value=("", now - 3600)), \
             mock.patch.object(watchdog.notifier, "alert_once", return_value=True) as alert:
            report = watchdog.check_and_remediate(self.settings)
        self.assertEqual(report["state"], "down")
        self.assertIsNone(report["action"])
        self.assertTrue(report["alerted"])
        alert.assert_called_once()
        self.assertTrue(alert.call_args.args[1].startswith("watchdog:down:"))
        self.assertIs(alert.call_args.kwargs.get("direct"), True)

    def test_down_observation_starts_the_clock_without_alerting(self) -> None:
        with mock.patch.object(watchdog.restart_mod, "describe",
                               return_value={"running": False}), \
             mock.patch.object(watchdog, "tick_age", return_value=1200.0), \
             mock.patch.object(watchdog, "unit_status", return_value=None), \
             mock.patch.object(watchdog, "_read_log_tail",
                               return_value=("", time.time() - 3600)), \
             mock.patch.object(watchdog.notifier, "alert_once") as alert:
            report = watchdog.check_and_remediate(self.settings)
        self.assertEqual(report["state"], "down")
        self.assertFalse(report["alerted"])
        alert.assert_not_called()
        saved = json.loads(watchdog.state_path(self.settings).read_text())
        self.assertIn("down_since", saved)


if __name__ == "__main__":
    unittest.main()
