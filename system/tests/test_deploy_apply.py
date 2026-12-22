"""Stage 3 deploy tests: apply, health gate, deferred rollback, human-only guard."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from system.agentsctl import deploy
from system.agentsctl.config import Settings


def _settings(home: Path) -> Settings:
    return Settings.load(home=home, env={})


def _probe_ok(settings, release):
    return {"ok": True, "detail": "healthy"}


def _probe_bad(settings, release):
    return {"ok": False, "detail": "supervisor down", "failures": ["supervisor"]}


def _no_pending(settings):
    return None


def _restart_queued(settings):
    return {"requested": True, "reason": "deploy activate"}


_UNATTENDED = ("AGENTS_AGENT", "AGENTS_AGENT_NAME", "CI", "COPILOT_AGENT_ID")


@mock.patch("system.agentsctl.restart.pending", _no_pending)
class DeployApplyTests(unittest.TestCase):
    def setUp(self):
        self._saved = {
            name: os.environ.pop(name)
            for name in list(os.environ)
            if name in _UNATTENDED or name.startswith("GITHUB_COPILOT_")
        }
        self._tick = tempfile.TemporaryDirectory()
        self.addCleanup(self._tick.cleanup)
        self._tick_env = mock.patch.dict(
            os.environ, {"AGENTS_TICK_STATE": self._tick.name})
        self._tick_env.start()
        self.addCleanup(self._tick_env.stop)
    def tearDown(self):
        os.environ.update(self._saved)

    def _apply(self, home, *, probe, restarted=True, timeout=0):
        with mock.patch.object(deploy, "create_release",
                               return_value={"ok": True, "release": "b" * 8}) as release, \
                mock.patch.object(deploy, "activate",
                                  side_effect=[{"ok": True, "changed": True,
                                                "previous": "a" * 8}]) as activate, \
                mock.patch.object(deploy, "ledger_append"), \
                mock.patch.object(deploy, "_restarted_since", return_value=restarted):
            report = deploy.apply(_settings(home), "origin/main", timeout=timeout,
                                  probe=probe, sleeper=lambda _s: None)
        return report, release, activate

    def test_apply_activates_and_passes_the_health_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            report, _, _ = self._apply(home, probe=_probe_ok)
            self.assertTrue(report["ok"], report)
            self.assertEqual(report["health_gate"], "ok")
            self.assertEqual(report["release"], "b" * 8)
            self.assertEqual(report["previous"], "a" * 8)
            self.assertIsNone(deploy.gate_state(_settings(home)))

    def test_apply_rolls_back_when_health_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            with mock.patch.object(deploy, "create_release",
                                   return_value={"ok": True, "release": "b" * 8}), \
                    mock.patch.object(deploy, "activate",
                                      side_effect=[{"ok": True, "changed": True,
                                                    "previous": "a" * 8},
                                                   {"ok": True, "changed": True,
                                                    "previous": "b" * 8}]) as activate, \
                    mock.patch.object(deploy, "ledger_append"), \
                    mock.patch.object(deploy, "_restarted_since", return_value=True):
                report = deploy.apply(_settings(home), "origin/main", timeout=0,
                                      probe=_probe_bad, sleeper=lambda _s: None)
            self.assertFalse(report["ok"])
            self.assertEqual(report["health_gate"], "failed")
            self.assertTrue(report["rolled_back"])
            self.assertEqual(activate.call_args_list[1].args[1], "a" * 8)

    def test_apply_no_rollback_leaves_the_release_active(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            with mock.patch.object(deploy, "create_release",
                                   return_value={"ok": True, "release": "b" * 8}), \
                    mock.patch.object(deploy, "activate",
                                      return_value={"ok": True, "changed": True,
                                                    "previous": "a" * 8}) as activate, \
                    mock.patch.object(deploy, "ledger_append"), \
                    mock.patch.object(deploy, "_restarted_since", return_value=True):
                report = deploy.apply(_settings(home), "origin/main", timeout=0,
                                      probe=_probe_bad, sleeper=lambda _s: None,
                                      rollback_on_failure=False)
            self.assertFalse(report["ok"])
            self.assertEqual(report["health_gate"], "failed")
            self.assertFalse(report["rolled_back"])
            # Only the forward activation happened; 'a' was never re-activated.
            self.assertEqual(activate.call_count, 1)
            self.assertEqual(activate.call_args_list[0].args[1], "b" * 8)
            self.assertEqual(deploy.apply_state(_settings(home))["status"], "failed")
            self.assertEqual(deploy.load_state(_settings(home)).get("last_gate", {}
                             ).get("blocked"), "b" * 8)

    def test_apply_defers_gate_while_a_restart_is_queued(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            with mock.patch("system.agentsctl.restart.pending", _restart_queued):
                report, _, _ = self._apply(home, probe=_probe_ok, restarted=False)
            self.assertTrue(report["ok"], report)
            self.assertEqual(report["health_gate"], "deferred")
            self.assertFalse(report["passed"])
            gate = deploy.gate_state(_settings(home))
            self.assertEqual(gate["release"], "b" * 8)
            self.assertEqual(gate["previous"], "a" * 8)
            self.assertEqual(deploy.apply_state(_settings(home))["status"], "deferred")

    def test_apply_refuses_while_another_gate_is_pending(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            deploy._save_state(_settings(home), pending_gate={
                "release": "b" * 8, "previous": "a" * 8,
                "deadline": "2000-01-01T00:00:00Z"})
            report = deploy.apply(_settings(home), "origin/main")
            self.assertFalse(report["ok"])
            self.assertEqual(report["stage"], "gate")

    def test_gate_rolls_back_when_the_deadline_expired(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            deploy._save_state(_settings(home), pending_gate={
                "release": "b" * 8, "previous": "a" * 8,
                "deadline": "2000-01-01T00:00:00Z",
                "activated_at": "2000-01-01T00:00:00Z"})
            with mock.patch.object(deploy, "activate",
                                   return_value={"ok": True, "changed": True}) as activate, \
                    mock.patch.object(deploy, "ledger_append"), \
                    mock.patch.object(deploy, "_restarted_since", return_value=False):
                report = deploy.gate(_settings(home), timeout=0, probe=_probe_bad,
                                     sleeper=lambda _s: None)
            self.assertFalse(report["ok"])
            self.assertTrue(report["rolled_back"])
            self.assertEqual(activate.call_args.args[1], "a" * 8)
            self.assertIsNone(deploy.gate_state(_settings(home)))

    def test_apply_runs_gc_after_a_successful_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = _settings(Path(tmp))
            with mock.patch.object(deploy, "gc",
                                   return_value={"ok": True, "removed": []}) as gc, \
                    mock.patch.object(deploy, "create_release",
                                      return_value={"ok": True, "release": "b" * 8}), \
                    mock.patch.object(deploy, "activate",
                                      return_value={"ok": True, "changed": True,
                                                    "previous": "a" * 8}), \
                    mock.patch.object(deploy, "ledger_append"), \
                    mock.patch.object(deploy, "_restarted_since", return_value=True):
                report = deploy.apply(settings, "origin/main", timeout=0,
                                      probe=_probe_ok, sleeper=lambda _s: None)
            self.assertTrue(report["ok"], report)
            self.assertEqual(report["gc"], {"ok": True, "removed": []})
            gc.assert_called_once()
            self.assertEqual(gc.call_args.args[1], deploy.DEFAULT_KEEP)

    def test_apply_does_not_gc_after_a_rolled_back_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = _settings(Path(tmp))
            with mock.patch.object(deploy, "gc") as gc, \
                    mock.patch.object(deploy, "create_release",
                                      return_value={"ok": True, "release": "b" * 8}), \
                    mock.patch.object(deploy, "activate",
                                      side_effect=[{"ok": True, "changed": True,
                                                    "previous": "a" * 8},
                                                   {"ok": True, "changed": True,
                                                    "previous": "b" * 8}]), \
                    mock.patch.object(deploy, "ledger_append"), \
                    mock.patch.object(deploy, "_restarted_since", return_value=True):
                report = deploy.apply(settings, "origin/main", timeout=0,
                                      probe=_probe_bad, sleeper=lambda _s: None)
            self.assertFalse(report["ok"])
            self.assertFalse(gc.called)

    def _fake_activate(self, settings, release):
        previous = deploy.load_state(settings).get("active")
        deploy._save_state(settings, active=release, previous=previous)
        return {"ok": True, "changed": True, "previous": previous}

    def test_gate_failure_records_the_blocked_sha(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = _settings(Path(tmp))
            deploy._save_state(settings, active="a" * 8, previous="c" * 8)
            with mock.patch.object(deploy, "create_release",
                                   return_value={"ok": True, "release": "b" * 8}), \
                    mock.patch.object(deploy, "activate", side_effect=self._fake_activate), \
                    mock.patch.object(deploy, "ledger_append"), \
                    mock.patch.object(deploy, "_restarted_since", return_value=True):
                report = deploy.apply(settings, "origin/main", timeout=0,
                                      probe=_probe_bad, sleeper=lambda _s: None)
            self.assertFalse(report["ok"])
            self.assertTrue(report["rolled_back"])
            state = deploy.load_state(settings)
            self.assertEqual(state["last_gate"]["result"], "failed")
            self.assertEqual(state["last_gate"]["blocked"], "b" * 8)
            self.assertEqual(deploy.blocked_release(settings), "b" * 8)

    def test_auto_rollback_preserves_the_pre_apply_previous(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = _settings(Path(tmp))
            deploy._save_state(settings, active="a" * 8, previous="c" * 8)
            with mock.patch.object(deploy, "create_release",
                                   return_value={"ok": True, "release": "b" * 8}), \
                    mock.patch.object(deploy, "activate", side_effect=self._fake_activate), \
                    mock.patch.object(deploy, "ledger_append"), \
                    mock.patch.object(deploy, "_restarted_since", return_value=True):
                report = deploy.apply(settings, "origin/main", timeout=0,
                                      probe=_probe_bad, sleeper=lambda _s: None)
            self.assertTrue(report["rolled_back"])
            state = deploy.load_state(settings)
            self.assertEqual(state["active"], "a" * 8)
            self.assertEqual(state["previous"], "c" * 8)
            self.assertEqual(deploy.blocked_release(settings), "b" * 8)


    def test_apply_refuses_while_the_update_tick_holds_its_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            fd, error = deploy._acquire_lock(deploy.tick_lock_path())
            self.assertIsNone(error)
            try:
                with mock.patch.object(deploy, "create_release") as release:
                    report = deploy.apply(_settings(home), "origin/main", timeout=0)
            finally:
                deploy._release_lock(fd)
            self.assertFalse(report["ok"])
            self.assertEqual(report["stage"], "tick")
            self.assertFalse(release.called)

    def test_apply_reverifies_the_tick_lock_before_activation(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            with mock.patch.object(deploy, "create_release",
                                   return_value={"ok": True, "release": "b" * 8}), \
                    mock.patch.object(deploy, "activate") as activate, \
                    mock.patch.object(deploy, "_lock_still_held", return_value=False), \
                    mock.patch.object(deploy, "ledger_append"):
                report = deploy.apply(_settings(home), "origin/main", timeout=0)
            self.assertFalse(report["ok"])
            self.assertEqual(report["stage"], "tick")
            self.assertFalse(activate.called)

    def test_restart_that_appears_after_activation_defers_the_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            with mock.patch.object(deploy, "create_release",
                                   return_value={"ok": True, "release": "b" * 8}), \
                    mock.patch.object(deploy, "activate",
                                      return_value={"ok": True, "changed": True,
                                                    "previous": "a" * 8}) as activate, \
                    mock.patch.object(deploy, "ledger_append") as ledger, \
                    mock.patch("system.agentsctl.restart.pending",
                               side_effect=[None, {"reason": "task drain"}]):
                report = deploy.apply(_settings(home), "origin/main", timeout=0,
                                      probe=_probe_bad, sleeper=lambda _s: None)
            self.assertTrue(report["ok"], report)
            self.assertEqual(report["health_gate"], "deferred")
            self.assertFalse(report["rolled_back"])
            self.assertFalse(report["passed"])
            self.assertEqual(activate.call_count, 1)
            self.assertIn("gate-deferred",
                          [call.args[3] for call in ledger.call_args_list])
            state = deploy.apply_state(_settings(home))
            self.assertEqual(state["status"], "deferred")
            self.assertFalse(state["passed"])

    def test_deferred_expired_apply_blocks_a_new_apply(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            deploy._save_apply(_settings(home), status="deferred", release="b" * 8,
                               defer_expires_at="2000-01-01T00:00:00Z")
            with mock.patch.object(deploy, "create_release") as release:
                report = deploy.apply(_settings(home), "origin/main")
            self.assertFalse(report["ok"])
            self.assertEqual(report["stage"], "deferred")
            self.assertEqual(report["status"], "deferred-expired")
            self.assertIn("deferred-expired", report["error"])
            self.assertFalse(release.called)

    def test_status_renders_deferred_as_not_passed(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            deploy._save_apply(_settings(home), status="deferred", release="b" * 8,
                               defer_expires_at=deploy._iso_after(3600))
            report = deploy.status(_settings(home))
            self.assertFalse(report["apply"]["passed"])
            self.assertEqual(report["apply"]["status"], "deferred")


class DeployHumanShellTests(unittest.TestCase):
    def setUp(self):
        self._saved = {
            name: os.environ.pop(name)
            for name in list(os.environ)
            if name in _UNATTENDED or name.startswith("GITHUB_COPILOT_")
        }
        self._tick = tempfile.TemporaryDirectory()
        self.addCleanup(self._tick.cleanup)
        self._tick_env = mock.patch.dict(
            os.environ, {"AGENTS_TICK_STATE": self._tick.name})
        self._tick_env.start()
        self.addCleanup(self._tick_env.stop)
    def tearDown(self):
        os.environ.update(self._saved)



    def test_human_shell_has_no_refusal(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = _settings(Path(tmp))
            self.assertIsNone(deploy.unattended_reason())
            with mock.patch.object(deploy, "gate_state", return_value=None):
                report = deploy.gate(settings, timeout=0)
        self.assertTrue(report["ok"])
        self.assertEqual(report["health_gate"], "none")


    def test_agent_environment_may_change_the_live_release(self):
        with mock.patch.dict(os.environ, {"AGENTS_AGENT": "ops"}):
            self.assertIsNone(deploy._unattended_refusal("guard"))
    def test_standalone_rollback_refuses_while_an_apply_holds_apply_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = _settings(Path(tmp))
            deploy._save_state(settings, previous="a" * 8)
            fd, error = deploy._acquire_lock(deploy.apply_lock_path(settings))
            self.assertIsNone(error)
            try:
                with mock.patch.object(deploy, "activate") as activate:
                    report = deploy.rollback(settings)
            finally:
                deploy._release_lock(fd)
            self.assertFalse(report["ok"])
            self.assertEqual(report["stage"], "lock")
            self.assertFalse(activate.called)

    def test_rollback_clears_a_gate_for_the_release_it_rolls_off(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = _settings(Path(tmp))
            deploy._save_state(settings, previous="a" * 8, pending_gate={
                "release": "b" * 8, "previous": "a" * 8,
                "deadline": "2999-01-01T00:00:00Z"})
            deploy._save_apply(settings, status="deferred", release="b" * 8,
                               previous="a" * 8)
            with mock.patch.object(deploy, "stage2_ready", return_value=True), \
                    mock.patch.object(deploy, "activate",
                                      return_value={"ok": True, "changed": True,
                                                    "release": "a" * 8,
                                                    "previous": "b" * 8}), \
                    mock.patch.object(deploy, "ledger_append"):
                report = deploy.rollback(settings)
            self.assertTrue(report["ok"], report)
            self.assertIsNone(deploy.gate_state(settings))
            state = deploy.apply_state(settings)
            self.assertEqual(state["status"], "rolled-back")
            self.assertEqual(state["release"], "b" * 8)
            self.assertNotIn(state["status"], {"deferred", "deferred-expired"})

    def test_rollback_keeps_a_gate_for_the_release_it_rolls_onto(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = _settings(Path(tmp))
            deploy._save_state(settings, previous="a" * 8, pending_gate={
                "release": "a" * 8, "previous": "b" * 8,
                "deadline": "2999-01-01T00:00:00Z"})
            with mock.patch.object(deploy, "stage2_ready", return_value=True), \
                    mock.patch.object(deploy, "activate",
                                      return_value={"ok": True, "changed": True,
                                                    "release": "a" * 8,
                                                    "previous": "b" * 8}), \
                    mock.patch.object(deploy, "ledger_append"):
                report = deploy.rollback(settings)
            self.assertTrue(report["ok"], report)
            self.assertIsNotNone(deploy.gate_state(settings))

    def test_gate_refuses_a_pending_gate_for_an_inactive_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = _settings(Path(tmp))
            link = deploy.current_path(settings)
            link.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(str(link.parent / ("a" * 8)), link)
            deploy._save_state(settings, pending_gate={
                "release": "b" * 8, "previous": "a" * 8,
                "deadline": "2999-01-01T00:00:00Z"})
            deploy._save_apply(settings, status="deferred", release="b" * 8,
                               previous="a" * 8)
            with mock.patch.object(deploy, "_gate_result") as verdict:
                report = deploy.gate(settings, timeout=0, probe=_probe_ok,
                                     sleeper=lambda _s: None)
            self.assertFalse(report["ok"])
            self.assertEqual(report["health_gate"], "stale")
            self.assertEqual(report["release"], "b" * 8)
            self.assertEqual(report["active"], "a" * 8)
            self.assertFalse(verdict.called)
            self.assertIsNone(deploy.gate_state(settings))
            self.assertEqual(deploy.apply_state(settings)["status"], "rolled-back")

    def test_gate_still_runs_for_the_active_pending_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = _settings(Path(tmp))
            link = deploy.current_path(settings)
            link.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(str(link.parent / ("b" * 8)), link)
            deploy._save_state(settings, pending_gate={
                "release": "b" * 8, "previous": "a" * 8,
                "deadline": "2999-01-01T00:00:00Z"})
            with mock.patch.object(deploy, "_restarted_since", return_value=True), \
                    mock.patch.object(deploy, "ledger_append"):
                report = deploy.gate(settings, timeout=0, probe=_probe_ok,
                                     sleeper=lambda _s: None)
            self.assertTrue(report["ok"], report)
            self.assertEqual(report["health_gate"], "ok")
            self.assertIsNone(deploy.gate_state(settings))


if __name__ == "__main__":
    unittest.main()
