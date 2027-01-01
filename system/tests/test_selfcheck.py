"""Self-check and health-probe tests: healthy, loud failure, safe self-heal.

Run with:  python3 -m unittest system.tests.test_selfcheck -v
"""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import cli, db, restart as restart_mod, selfcheck  # noqa: E402
from agentsctl.config import Settings  # noqa: E402


class SelfCheckTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # -- fixtures --------------------------------------------------------
    def _git(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", "-C", str(self.home), *args], capture_output=True, text=True, check=False
        )

    def _repo(self) -> None:
        self._git("init", "-b", "main")
        self._git("config", "user.email", "t@t")
        self._git("config", "user.name", "T")
        (self.home / "README").write_text("x", encoding="utf-8")
        self._git("add", "README")
        self._git("-c", "user.email=t@t", "-c", "user.name=T", "commit", "-m", "init")

    def _tick(self, age: float = 1.0) -> None:
        (self.settings.runtime_dir / selfcheck.TICK_FILE).write_text(
            json.dumps({"epoch": time.time() - age, "pid": 4242, "build": "test"}),
            encoding="utf-8",
        )

    @contextlib.contextmanager
    def _alive(self, panel_build: str | None = None):
        build = panel_build if panel_build is not None else restart_mod.build_id(self.settings)
        info = {
            "running": True,
            "state": "running",
            "pid": 4242,
            "host": "127.0.0.1",
            "port": 8787,
            "build": build,
        }
        with (
            mock.patch.object(
                restart_mod, "describe", return_value={"running": True, "state": "running", "pid": 4242}
            ),
            mock.patch.object(restart_mod, "web_info", return_value=info),
            mock.patch.object(
                restart_mod, "_http_health", return_value={"ok": True, "pid": 4242, "build": build}
            ),
        ):
            yield build

    @contextlib.contextmanager
    def _dead_panel(self):
        info = {
            "running": False,
            "state": "stopped",
            "pid": 999999,
            "host": "127.0.0.1",
            "port": 8787,
            "build": None,
        }
        with (
            mock.patch.object(
                restart_mod, "describe", return_value={"running": True, "state": "running", "pid": 4242}
            ),
            mock.patch.object(restart_mod, "web_info", return_value=info),
            mock.patch.object(restart_mod, "_http_health", return_value=None),
            mock.patch.object(
                restart_mod, "ensure_web", return_value={"web": "failed:panel pid 999999 exited"}
            ),
        ):
            yield info

    def _cmd_health(self, **kwargs) -> int:
        args = types.SimpleNamespace(
            home=str(self.home), json=True, fix=False, no_panel=False, **kwargs
        )
        stdout = io.StringIO()
        with (
            mock.patch.object(cli, "_settings", return_value=self.settings),
            contextlib.redirect_stdout(stdout),
        ):
            code = cli.cmd_health(args)
        self.cli_output = stdout.getvalue()
        return code

    # -- healthy ---------------------------------------------------------
    def test_healthy_org_passes(self) -> None:
        self._repo()
        self._tick()
        with self._alive():
            report = selfcheck.verify(self.settings, fix=False)
            self.assertEqual(self._cmd_health(), 0)
        self.assertTrue(report["ok"], report["failures"])
        self.assertEqual(
            [c["name"] for c in report["checks"]],
            [
                "supervisor",
                "tick",
                "panel",
                "panel_origin",
                "checkout",
                "root-strays",
                "disk",
                "cli_version",
                "cli-lanes",
                "backlog",
                "actions-policy",
                "office-registry",
                "project-paths",
                "doc-drift",
                "memory-warnings",
                "routing-warn",
            ],
        )
        self.assertEqual(json.loads(self.cli_output)["ok"], True)

    def _lane_org(self, name: str, version: str) -> None:
        config = self.home / "system" / "config" / "org.json"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(
            json.dumps({"agents": {name: {"cli_version": version}}, "projects": {}, "schedules": []}),
            encoding="utf-8",
        )

    def _fake_lane(self, version: str, reported: str) -> Path:
        launcher = (
            self.home / "runtime" / "cli" / version / "node_modules" / ".bin" / "copilot"
        )
        launcher.parent.mkdir(parents=True, exist_ok=True)
        launcher.write_text(f"#!/bin/sh\necho 'GitHub Copilot CLI {reported}.\n'\n", encoding="utf-8")
        launcher.chmod(0o755)
        return launcher

    def test_cli_lanes_pass_when_the_override_reports_its_version(self) -> None:
        self._lane_org("ops", "1.0.118-2")
        self._fake_lane("1.0.118-2", "1.0.118-2")
        check = selfcheck._check_cli_lanes(self.settings)
        self.assertTrue(check["ok"], check)
        self.assertIn("ops=1.0.118-2", check["detail"])

    def test_cli_lanes_fail_loudly_when_the_version_is_not_installed(self) -> None:
        self._lane_org("ops", "1.0.118-2")
        check = selfcheck._check_cli_lanes(self.settings)
        self.assertFalse(check["ok"])
        self.assertIn("missing", check["detail"])
        self.assertIn("npm install --prefix", check["detail"])

    def test_cli_lanes_fail_when_the_binary_reports_another_version(self) -> None:
        self._lane_org("ops", "1.0.118-2")
        self._fake_lane("1.0.118-2", "1.0.117")
        check = selfcheck._check_cli_lanes(self.settings)
        self.assertFalse(check["ok"])
        self.assertIn("1.0.117", check["detail"])

    def test_cli_lanes_is_a_no_op_without_an_override(self) -> None:
        self._lane_org("main", None)
        check = selfcheck._check_cli_lanes(self.settings)
        self.assertTrue(check["ok"])
        self.assertIn("no per-lane CLI override", check["detail"])

    def test_cli_version_mismatch_names_both_remedies(self) -> None:
        launcher = self.home / "bin" / "copilot"
        launcher.parent.mkdir(parents=True, exist_ok=True)
        launcher.write_text(
            "#!/bin/sh\necho 'GitHub Copilot CLI 1.0.118-2.'\n", encoding="utf-8"
        )
        launcher.chmod(0o755)
        settings = Settings(
            home=self.home, file_env={"AGENTS_COPILOT_BIN": str(launcher)}, env={}
        )
        check = selfcheck._check_cli_version(settings)
        self.assertFalse(check["ok"])
        self.assertIn("pinned", check["detail"])
        self.assertIn("Install the pinned build", check["detail"])
        self.assertIn("update system/config/copilot-version.txt", check["detail"])

    def _fake_launcher(self, version_dir: str, label: str, reported: str) -> Path:
        root = self.home / "runtime" / "cli" / version_dir / "node_modules"
        launcher = root / ".bin" / "copilot"
        launcher.parent.mkdir(parents=True, exist_ok=True)
        launcher.write_text(
            f"#!/bin/sh\necho 'GitHub Copilot CLI {reported}.'\n", encoding="utf-8"
        )
        launcher.chmod(0o755)
        pkg = root / "@github" / "copilot"
        pkg.mkdir(parents=True, exist_ok=True)
        (pkg / "package.json").write_text(
            json.dumps({"name": "@github/copilot", "version": label}), encoding="utf-8"
        )
        return launcher

    def test_cli_version_reports_the_label_when_the_launcher_is_older(self) -> None:
        """2026-12-04: an older shim resolves the pinned payload from the cache."""
        from agentsctl import version_pin

        launcher = self._fake_launcher("1.0.120", "1.0.120", version_pin.pinned_version())
        settings = Settings(
            home=self.home, file_env={"AGENTS_COPILOT_BIN": str(launcher)}, env={}
        )
        check = selfcheck._check_cli_version(settings)
        self.assertTrue(check["ok"], check)
        self.assertIn("launcher label 1.0.120", check["detail"])

    def test_cli_version_fails_when_the_host_is_older_than_the_pin(self) -> None:
        launcher = self._fake_launcher("1.0.121", "1.0.121", "1.0.123")
        settings = Settings(
            home=self.home, file_env={"AGENTS_COPILOT_BIN": str(launcher)}, env={}
        )
        check = selfcheck._check_cli_version(settings)
        self.assertFalse(check["ok"], check)
        self.assertIn("older than the pinned", check["detail"])

    def test_newer_cache_payload_is_a_trailing_record_not_a_failure(self) -> None:
        """A newer unrelated payload wins the cache but must not FAIL or move the pin."""
        from agentsctl import version_pin

        pinned = version_pin.pinned_version()
        major, minor, patch = (int(part) for part in pinned.split("."))
        newer = f"{major}.{minor}.{patch + 1}"
        launcher = self._fake_launcher("1.0.121", "1.0.121", newer)
        settings = Settings(
            home=self.home, file_env={"AGENTS_COPILOT_BIN": str(launcher)}, env={}
        )
        check = selfcheck._check_cli_version(settings)
        self.assertTrue(check["ok"], check)
        self.assertIn("trailing record", check["detail"])
        self.assertIn(newer, check["detail"])
        self.assertEqual(version_pin.pinned_version(), pinned)

    def test_health_survives_non_git_home(self) -> None:
        self._tick()
        with self._alive():
            report = selfcheck.verify(self.settings, fix=False)
        checkout = next(c for c in report["checks"] if c["name"] == "checkout")
        self.assertIsNone(checkout["ok"])
        self.assertTrue(report["ok"])

    def test_office_registry_baseline_is_the_checkout_not_the_code_tree(self) -> None:
        """Under a release deploy, __file__ is the snapshot; data stays in home."""
        shipped_dir = self.home / "release" / "system" / "agentsctl"
        shipped_dir.mkdir(parents=True)
        (shipped_dir / "selfcheck.py").write_text("", encoding="utf-8")
        config = self.home / "release" / "system" / "config"
        config.mkdir(parents=True)
        (config / "org.json").write_text(
            json.dumps({"projects": {"ot": {"site": "office", "repo": "o/ot"}}}),
            encoding="utf-8",
        )
        checkout = self.home / "system" / "config"
        checkout.mkdir(parents=True)
        (checkout / "org.json").write_text(
            json.dumps({"projects": {"home-proj": {"repo": "o/agents"}}}),
            encoding="utf-8",
        )
        with mock.patch.object(selfcheck, "__file__", str(shipped_dir / "selfcheck.py")):
            result = selfcheck._check_office_registry(self.settings)
        self.assertTrue(result["ok"], result)

    def test_missing_tick_at_startup_is_pending_not_failure(self) -> None:
        """#390: a fresh process has not ticked yet; that is pending, not failed."""
        self._repo()
        with self._alive():
            report = selfcheck.verify(self.settings, fix=False, startup=True)
        tick = next(c for c in report["checks"] if c["name"] == "tick")
        self.assertIsNone(tick["ok"])
        self.assertIn("pending", tick["detail"])
        self.assertTrue(report["ok"], report["failures"])
        persisted = json.loads((self.settings.runtime_dir / selfcheck.STATE_FILE).read_text())
        self.assertTrue(persisted["ok"])
        self.assertEqual(persisted["failures"], [])
        journal = self.settings.logs_dir / selfcheck.JOURNAL_FILE
        self.assertFalse(journal.exists() and "SELF-CHECK FAILED" in journal.read_text())

    def test_missing_tick_outside_startup_still_fails(self) -> None:
        self._repo()
        with self._alive():
            report = selfcheck.verify(self.settings, fix=False)
        self.assertFalse(report["ok"])
        self.assertIn("tick", " ".join(report["failures"]))

    def test_restamp_after_first_tick_clears_pending(self) -> None:
        """The startup report is refreshed once the first tick lands."""
        from agentsctl.supervisor import Supervisor

        self._repo()
        supervisor = Supervisor.__new__(Supervisor)
        supervisor.settings = self.settings
        supervisor._selfcheck_at = 0.0
        supervisor._selfcheck_pending_tick = True
        state = self.settings.runtime_dir / selfcheck.STATE_FILE
        # Without a tick the pending flag survives and no report is rewritten.
        with self._alive():
            Supervisor._restamp_after_first_tick(supervisor, None)
        self.assertTrue(supervisor._selfcheck_pending_tick)
        self.assertFalse(state.exists())

        self._tick()
        with self._alive():
            Supervisor._restamp_after_first_tick(supervisor, None)
        second = json.loads(state.read_text())
        tick = next(c for c in second["checks"] if c["name"] == "tick")
        self.assertTrue(tick["ok"], tick)
        self.assertTrue(second["ok"], second["failures"])
        # a third call is a no-op
        self.assertFalse(supervisor._selfcheck_pending_tick)

    def test_sandboxed_pid_with_held_lock_counts_as_alive(self) -> None:
        self._repo()
        self._tick()
        with (
            mock.patch.object(
                restart_mod, "describe", return_value={"running": False, "state": "unknown", "pid": 4242}
            ),
            mock.patch.object(restart_mod, "_lock_held", return_value=True),
            mock.patch.object(
                restart_mod,
                "web_info",
                return_value={
                    "running": True,
                    "state": "running",
                    "pid": 4242,
                    "host": "127.0.0.1",
                    "port": 8787,
                    "build": restart_mod.build_id(self.settings),
                },
            ),
            mock.patch.object(
                restart_mod,
                "_http_health",
                return_value={"ok": True, "pid": 4242, "build": restart_mod.build_id(self.settings)},
            ),
        ):
            report = selfcheck.verify(self.settings, fix=False)
        supervisor = next(c for c in report["checks"] if c["name"] == "supervisor")
        self.assertTrue(supervisor["ok"])
        self.assertIn("lock held", supervisor["detail"])

    # -- failing cases ---------------------------------------------------
    def test_stuck_tick_fails_even_when_supervisor_is_down(self) -> None:
        # The 16:22Z-22:29Z gap was reported as "skipped", not FAIL.
        self._repo()
        self._tick(age=400)
        with (
            mock.patch.object(
                restart_mod, "describe",
                return_value={"running": False, "state": "stopped", "pid": 999999},
            ),
            mock.patch.object(restart_mod, "_lock_held", return_value=False),
        ):
            report = selfcheck.verify(self.settings, probe_panel=False, announce=False)
        tick = next(c for c in report["checks"] if c["name"] == "tick")
        self.assertIs(tick["ok"], False, tick)
        self.assertIn("supervisor is not running", tick["detail"])
        self.assertFalse(report["ok"])

    def _email_settings(self) -> Settings:
        # A run sandbox has no DNS/SMTP, so the alert must reach the host-drained
        # outbox instead of attempting a send itself.
        return Settings(
            home=self.home,
            file_env={
                "AGENTS_SMTP_HOST": "smtp.invalid",
                "AGENTS_EMAIL_TO": "human@example.test",
                "AGENTS_EMAIL_FROM": "agents@example.test",
            },
            env={},
        )

    def test_unhealthy_probe_queues_the_human_one_alert(self) -> None:
        from agentsctl import notifier, outbox

        self._repo()
        self._tick(age=400)
        settings = self._email_settings()
        with (
            mock.patch.object(
                restart_mod, "describe",
                return_value={"running": False, "state": "stopped", "pid": 999999},
            ),
            mock.patch.object(restart_mod, "_lock_held", return_value=False),
            # Any direct SMTP attempt fails the test: the supported path is the outbox.
            mock.patch.object(notifier, "notify", side_effect=AssertionError("direct SMTP")),
        ):
            selfcheck.verify(settings, probe_panel=False, announce=False)
            selfcheck.verify(settings, probe_panel=False, announce=False)

        conn = db.connect(settings.db_path)
        try:
            rows = conn.execute("SELECT kind, subject, status FROM outbox").fetchall()
            watermark = json.loads((settings.runtime_dir / notifier.ALERTS_FILE).read_text())
        finally:
            conn.close()
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0]["status"], "queued")
        self.assertEqual(rows[0]["kind"], "notification")
        self.assertIn("org unhealthy", rows[0]["subject"])
        for key, entry in watermark.items():
            self.assertTrue(key.startswith("health:"), (key, entry))
            self.assertGreater(entry["sent_at"], 0)

        # The supervisor (host process) delivers it; the transport call happens
        # there, not in the sandboxed run.
        sent: list = []
        conn = db.connect(settings.db_path)
        try:
            with mock.patch.object(outbox, "_send", side_effect=lambda *a: sent.append(a)):
                result = outbox.drain(conn, settings)
        finally:
            conn.close()
        self.assertEqual(result["sent"], 1, result)
        self.assertEqual(len(sent), 1, sent)

    def test_alert_cooldown_suppresses_a_second_queue(self) -> None:
        from agentsctl import notifier

        settings = self._email_settings()
        self.assertTrue(notifier.alert_once(settings, "k", "subject", "body"))
        self.assertFalse(notifier.alert_once(settings, "k", "subject", "body"))
        conn = db.connect(settings.db_path)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0], 1)
        finally:
            conn.close()

    def test_dead_panel_is_loud_and_nonzero(self) -> None:
        self._repo()
        self._tick()
        with self._dead_panel():
            report = selfcheck.verify(self.settings, fix=False, announce=True)
        self.assertFalse(report["ok"])
        self.assertIn("panel", " ".join(report["failures"]))
        journal = (self.settings.logs_dir / selfcheck.JOURNAL_FILE).read_text(encoding="utf-8")
        self.assertIn("SELF-CHECK FAILED", journal)
        with self._dead_panel():
            self.assertEqual(self._cmd_health(), 1)
        self.assertIs(json.loads(self.cli_output)["ok"], False)

    def _org_web(self, host: str, port: int = 8787) -> None:
        path = self.settings.org_config_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "agents": {"main": {"profile": "agents/main"}},
                    "web": {"host": host, "port": port},
                }
            ),
            encoding="utf-8",
        )

    def _assert_panel_detail(self, configured: str, live: str, ok: bool) -> dict:
        self._org_web(configured)
        info = {
            "running": True,
            "state": "running",
            "pid": 4242,
            "host": live,
            "port": 8787,
            "build": "abc1234",
        }
        with (
            mock.patch.object(restart_mod, "web_info", return_value=info),
            mock.patch.object(
                restart_mod, "_http_health", return_value={"ok": True, "pid": 4242, "build": "abc1234"}
            ),
            mock.patch.object(restart_mod, "build_id", return_value="abc1234"),
        ):
            check = selfcheck._check_panel(self.settings, fix=False)
        self.assertIs(ok, check["ok"], check["detail"])
        return check

    def test_panel_bind_drift_from_a_lan_review_is_flagged(self) -> None:
        # a loopback-only panel answered /api/health, so the panel check said ok
        # while no LAN peer could connect; both values must be named
        check = self._assert_panel_detail("0.0.0.0", "127.0.0.1", ok=False)
        self.assertIn("127.0.0.1", check["detail"])
        self.assertIn("0.0.0.0:8787", check["detail"])

    def test_panel_bind_agreement_stays_quiet(self) -> None:
        for host in ("127.0.0.1", "0.0.0.0"):
            with self.subTest(configured=host):
                check = self._assert_panel_detail(host, host, ok=True)
                self.assertIn("build abc1234", check["detail"])

    def test_health_fails_on_a_loopback_panel_where_lan_is_configured(self) -> None:
        self._repo()
        self._tick()
        self._org_web("0.0.0.0")
        with self._alive():
            report = selfcheck.verify(self.settings, fix=False)
        self.assertFalse(report["ok"])
        self.assertIn(
            "panel serves loopback 127.0.0.1 but system/config/org.json web.host is 0.0.0.0:8787",
            " ".join(report["failures"]),
        )

    def test_stale_build_is_reported(self) -> None:
        self._repo()
        self._tick()
        with self._alive(panel_build="deadbee"):
            report = selfcheck.verify(self.settings, fix=False)
        self.assertFalse(report["ok"])
        self.assertIn("serves build deadbee", " ".join(report["failures"]))

    def test_stale_tick_is_reported(self) -> None:
        self._repo()
        self._tick(age=3600)
        with self._alive():
            report = selfcheck.verify(self.settings, fix=False)
        self.assertFalse(report["ok"])
        self.assertIn("last completed tick", " ".join(report["failures"]))

    def test_backlog_spike_is_reported(self) -> None:
        self._repo()
        self._tick()
        conn = db.connect(self.settings.db_path)
        db.init_db(conn, fast=True)
        conn.close()
        with self._alive(), mock.patch(
            "agentsctl.inbox.counts", return_value={"dead": 9, "queued": 4}
        ):
            report = selfcheck.verify(self.settings, fix=False)
        self.assertFalse(report["ok"])
        self.assertIn("dead/failed messages", " ".join(report["failures"]))

    # -- remediation -----------------------------------------------------
    def test_wrong_branch_clean_tree_self_heals(self) -> None:
        self._repo()
        self._git("checkout", "-b", "agent/ops/leftover")
        self.assertEqual(self._git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip(), "agent/ops/leftover")
        self._tick()
        with self._alive():
            report = selfcheck.verify(self.settings, fix=True, announce=True)
        self.assertTrue(report["ok"], report["failures"])
        checkout = next(c for c in report["checks"] if c["name"] == "checkout")
        self.assertTrue(checkout["remedied"])
        self.assertEqual(self._git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip(), "main")

    def test_wrong_branch_with_work_refuses(self) -> None:
        self._repo()
        self._git("checkout", "-b", "agent/ops/leftover")
        (self.home / "README").write_text("changed", encoding="utf-8")
        self._tick()
        with self._alive():
            report = selfcheck.verify(self.settings, fix=True)
        self.assertFalse(report["ok"])
        self.assertIn("uncommitted code changes", " ".join(report["failures"]))
        self.assertEqual(self._git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip(), "agent/ops/leftover")

    def test_merge_conflict_refuses(self) -> None:
        self._repo()
        self._git("checkout", "-b", "other")
        (self.home / "README").write_text("other", encoding="utf-8")
        self._git("commit", "-am", "other")
        self._git("checkout", "main")
        (self.home / "README").write_text("main", encoding="utf-8")
        self._git("commit", "-am", "main")
        self._git("-c", "user.email=t@t", "-c", "user.name=T", "merge", "other")
        self._tick()
        with self._alive():
            report = selfcheck.verify(self.settings, fix=True)
        self.assertFalse(report["ok"])
        self.assertIn("merge conflict", " ".join(report["failures"]))

    def test_stale_pid_and_lock_files_are_cleared(self) -> None:
        self._repo()
        self._tick()
        (self.settings.runtime_dir / "supervisor.lock").write_text("999999\n", encoding="utf-8")
        (self.settings.runtime_dir / "web.json").write_text(json.dumps({"pid": 999999}), encoding="utf-8")
        with (
            mock.patch.object(
                restart_mod, "describe", return_value={"running": False, "state": "stopped", "pid": None}
            ),
            mock.patch.object(
                restart_mod,
                "web_info",
                return_value={
                    "running": False,
                    "state": "stopped",
                    "pid": 999999,
                    "host": "127.0.0.1",
                    "port": 8787,
                    "build": None,
                },
            ),
            mock.patch.object(restart_mod, "_http_health", return_value=None),
            mock.patch.object(restart_mod, "ensure_web", return_value={"web": "failed:test"}),
        ):
            report = selfcheck.verify(self.settings, fix=True)
        checks = {c["name"]: c for c in report["checks"]}
        self.assertTrue(checks["lock"]["remedied"])
        self.assertFalse((self.settings.runtime_dir / "supervisor.lock").exists())
        self.assertFalse((self.settings.runtime_dir / "web.json").exists())
        self.assertIsNotNone(checks.get("panel"))
        self.assertFalse(checks["panel"]["ok"])

    def test_actions_policy_probe_loads_the_tool(self) -> None:
        """#538 regression: the probe must load system/tools/check_actions_policy.py.

        A wrong tool path lands in the except branch ('probe error: ...'), which
        reads as an unavailable check instead of auditing the registry.
        """
        self.assertTrue(
            (selfcheck.TOOLS_DIR / "check_actions_policy.py").is_file(),
            f"tool not at {selfcheck.TOOLS_DIR}",
        )
        check = selfcheck._check_actions_policy(self.settings)
        self.assertEqual(check["name"], "actions-policy")
        self.assertNotIn("probe error", check["detail"])
        self.assertIsNotNone(check["ok"], check["detail"])

    def test_inbox_only_dirt_is_bookkeeping(self) -> None:
        self._repo()
        (self.home / "inbox").mkdir()
        (self.home / "inbox" / "msg.json").write_text("{}", encoding="utf-8")
        check = selfcheck._check_checkout(self.settings, fix=False)
        self.assertTrue(check["ok"], check)

    def test_untracked_files_do_not_fail_the_health_probe(self) -> None:
        """2026-12-09..11: three untracked replay_pid*.log failed 'checkout'."""
        self._repo()
        (self.home / "replay_pid5.log").write_text("x", encoding="utf-8")
        (self.home / "replay_pid6.log").write_text("x", encoding="utf-8")
        check = selfcheck._check_checkout(self.settings, fix=False)
        self.assertTrue(check["ok"], check)
        self.assertIn("2 untracked file(s) ignored", check["detail"])

    def test_other_dirty_code_path_still_fails(self) -> None:
        self._repo()
        (self.home / "README").write_text("changed", encoding="utf-8")
        check = selfcheck._check_checkout(self.settings, fix=False)
        self.assertFalse(check["ok"])
        self.assertIn("code path(s) modified", check["detail"])

    def test_root_strays_check_is_clean_on_a_plain_repo(self) -> None:
        self._repo()
        (self.home / "runtime" / "logs").mkdir(parents=True, exist_ok=True)
        (self.home / "runtime" / "logs" / "x.log").write_text("x", encoding="utf-8")
        check = selfcheck._check_root_strays(self.settings)
        self.assertEqual(check["name"], "root-strays")
        self.assertTrue(check["ok"], check)

    def test_root_strays_check_flags_root_artifacts_and_untracked_code(self) -> None:
        self._repo()
        qa = self.home / "artifacts" / "qa"
        qa.mkdir(parents=True)
        (qa / "shot.png").write_text("x", encoding="utf-8")
        check = selfcheck._check_root_strays(self.settings)
        self.assertEqual(check["name"], "root-strays")
        self.assertFalse(check["ok"])
        self.assertIn("artifacts/", check["detail"])
        self.assertIn("agents/<agent>/artifacts/", check["detail"])

        (self.home / "stray.py").write_text("x", encoding="utf-8")
        check = selfcheck._check_root_strays(self.settings)
        self.assertFalse(check["ok"])
        self.assertIn("stray.py", check["detail"])

    def test_root_strays_check_skips_non_git_home(self) -> None:
        other = self.home / "not-a-repo"
        other.mkdir()
        settings = Settings(home=other, file_env={}, env={})
        check = selfcheck._check_root_strays(settings)
        self.assertIsNone(check["ok"])
        self.assertIn("skipped", check["detail"])

    def test_path_containing_inbox_is_not_bookkeeping(self) -> None:
        self._repo()
        target = self.home / "system" / "inbox"
        target.mkdir(parents=True)
        (target / "widget.py").write_text("x", encoding="utf-8")
        self._git("add", "system/inbox/widget.py")
        self._git("-c", "user.email=t@t", "-c", "user.name=T", "commit", "-m", "inbox module")
        (target / "widget.py").write_text("y", encoding="utf-8")
        check = selfcheck._check_checkout(self.settings, fix=False)
        self.assertFalse(check["ok"])
        self.assertIn("system/inbox/widget.py", check["detail"])

    def test_skipped_probe_preserves_previous_failure(self) -> None:
        """SI-102: a sandboxed skip must not mask a host cli_version FAIL."""
        self._repo()
        self._tick()
        settings = Settings(
            home=self.home,
            file_env={"AGENTS_COPILOT_BIN": str(self.home / "missing-copilot")},
            env={},
        )
        state = self.settings.runtime_dir / selfcheck.STATE_FILE
        state.write_text(
            json.dumps(
                {
                    "ok": False,
                    "checks": [
                        {
                            "name": "cli_version",
                            "ok": False,
                            "detail": "reported '1.0.1' is older than the pinned '1.0.2'",
                            "remedied": False,
                        }
                    ],
                    "failures": [
                        "cli_version: reported '1.0.1' is older than the pinned '1.0.2'"
                    ],
                }
            ),
            encoding="utf-8",
        )
        with self._alive():
            report = selfcheck.verify(settings, fix=False, announce=False)
        cli = next(c for c in report["checks"] if c["name"] == "cli_version")
        self.assertIs(cli["ok"], False, cli)
        self.assertIn("older than the pinned", cli["detail"])
        self.assertIn("this probe skipped", cli["detail"])
        self.assertFalse(report["ok"])
        persisted = json.loads(state.read_text(encoding="utf-8"))
        self.assertIs(persisted["ok"], False)
        self.assertIn("cli_version", " ".join(persisted["failures"]))

    def test_skipped_probes_without_history_stay_skips(self) -> None:
        """SI-102: legitimate skips (no history, --no-panel, startup tick) stay ok."""
        self._repo()
        settings = Settings(
            home=self.home,
            file_env={"AGENTS_COPILOT_BIN": str(self.home / "missing-copilot")},
            env={},
        )
        with self._alive():
            report = selfcheck.verify(
                settings, fix=False, probe_panel=False, startup=True, announce=False
            )
        by_name = {c["name"]: c for c in report["checks"]}
        self.assertIsNone(by_name["cli_version"]["ok"])
        self.assertIsNone(by_name["panel"]["ok"])
        self.assertIsNone(by_name["tick"]["ok"])
        self.assertTrue(report["ok"], report["failures"])
        persisted = json.loads(
            (self.settings.runtime_dir / selfcheck.STATE_FILE).read_text(encoding="utf-8")
        )
        self.assertTrue(persisted["ok"])
        self.assertEqual(persisted["failures"], [])

    def test_memory_garden_warnings_surface_in_selfcheck(self) -> None:
        self._repo()
        self._tick()
        conn = db.connect(self.settings.db_path)
        db.init_db(conn, fast=True)
        db.audit(
            conn,
            "memory-gardener",
            "memory.garden",
            None,
            {
                "warnings": [
                    {
                        "kind": "facts_bytes",
                        "scope": "shared",
                        "path": str(self.home / "shared" / "memory" / "facts.md"),
                        "bytes": 2 * 1024 * 1024,
                        "limit": 1024 * 1024,
                    }
                ]
            },
        )
        conn.close()
        with self._alive():
            report = selfcheck.verify(self.settings, fix=False, announce=False)
        self.assertTrue(report["ok"], report["failures"])
        check = next(c for c in report["checks"] if c["name"] == "memory-warnings")
        self.assertIs(check["ok"], True, check)
        self.assertIn("WARN facts_bytes", check["detail"])
        self.assertIn("shared/memory/facts.md", check["detail"])
        persisted = json.loads(
            (self.settings.runtime_dir / selfcheck.STATE_FILE).read_text(encoding="utf-8")
        )
        row = next(c for c in persisted["checks"] if c["name"] == "memory-warnings")
        self.assertIn("WARN facts_bytes", row["detail"])

    def test_routing_warn_count_is_reported_for_the_week(self) -> None:
        self._repo()
        self._tick()
        conn = db.connect(self.settings.db_path)
        db.init_db(conn, fast=True)
        db.audit(
            conn, "ops", "action.routing_warn", "msg_a",
            {"to": "pm", "category": "implement", "subject": "Merge PR"},
        )
        db.audit(
            conn, "ops", "action.routing_warn", "msg_a",
            {"to": "pm", "category": "implement", "subject": "Merge PR"},
        )
        db.audit(
            conn, "ops", "action.routing_warn", "msg_b",
            {"to": "ops", "category": "review", "subject": "review"},
        )
        db.audit(conn, "ops", "run.routing_warned", "msg_a", {"warnings": []})
        conn.execute(
            "INSERT INTO audit(ts, actor, action, target, detail_json) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                db.iso_shift(-8 * 86400),
                "ops",
                "action.routing_warn",
                "msg_old",
                json.dumps({"to": "main", "category": "implement"}),
            ),
        )
        conn.close()
        with self._alive():
            report = selfcheck.verify(self.settings, fix=False, announce=False)
        self.assertTrue(report["ok"], report["failures"])
        check = next(c for c in report["checks"] if c["name"] == "routing-warn")
        self.assertIs(check["ok"], True, check)
        self.assertIn("3 action.routing_warn in 7d", check["detail"])
        self.assertIn("run.routing_warned 1", check["detail"])
        self.assertIn("pm implement 2", check["detail"])

    def test_routing_warn_report_counts_only_the_window(self) -> None:
        conn = db.connect(self.settings.db_path)
        db.init_db(conn, fast=True)
        db.audit(
            conn, "ops", "action.routing_warn", "msg_a",
            {"to": "researcher", "category": "review"},
        )
        conn.close()
        report = selfcheck.routing_warn_report(self.settings)
        self.assertEqual(report["warnings"], 1)
        self.assertEqual(report["top"][0], {"to": "researcher", "category": "review", "count": 1})

    def test_state_file_is_written(self) -> None:
        self._repo()
        self._tick()
        with self._alive():
            selfcheck.verify(self.settings, fix=False)
        payload = json.loads((self.settings.runtime_dir / selfcheck.STATE_FILE).read_text(encoding="utf-8"))
        self.assertTrue(payload["ok"])
        self.assertIn("checked_at", payload)


if __name__ == "__main__":
    unittest.main()


class ProcessReleaseReportTest(unittest.TestCase):
    """Stage 3 P1: the process reports the release it runs, not the checkout."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _release_tree(self, release: str = "abc1234") -> Path:
        root = self.home / "runtime" / "releases" / release
        (root / "system" / "agentsctl").mkdir(parents=True)
        (root / "release.json").write_text(
            json.dumps({"release": release, "sha": release, "status": "released"}),
            encoding="utf-8",
        )
        return root

    def test_release_info_reads_adjacent_manifest(self) -> None:
        root = self._release_tree()
        info = restart_mod.release_info(
            self.settings,
            module_file=root / "system" / "agentsctl" / "restart.py",
        )
        self.assertEqual(info["release"], "abc1234")
        self.assertEqual(info["entry"], str(root / "agentsctl"))

    def test_release_info_without_manifest_is_none(self) -> None:
        root = self.home / "checkout"
        (root / "system" / "agentsctl").mkdir(parents=True)
        info = restart_mod.release_info(
            self.settings,
            module_file=root / "system" / "agentsctl" / "restart.py",
        )
        self.assertIsNone(info["release"])

    def test_process_state_and_tick_carry_release(self) -> None:
        with mock.patch.object(
            restart_mod, "release_info", return_value={"release": "abc1234", "entry": "x"}
        ):
            payload = restart_mod.write_process_state(self.settings)
        self.assertEqual(payload["pid"], __import__("os").getpid())
        self.assertEqual(payload["release"], "abc1234")
        self.assertEqual(restart_mod.process_state(self.settings)["release"], "abc1234")
        selfcheck.record_tick(self.settings)
        tick = json.loads(
            (self.settings.runtime_dir / selfcheck.TICK_FILE).read_text(encoding="utf-8")
        )
        self.assertEqual(tick["release"], "abc1234")

    def test_health_release_requires_the_live_pid(self) -> None:
        state = {"pid": 111, "release": "abc1234"}
        with mock.patch.object(restart_mod, "process_state", return_value=state), \
                mock.patch.object(restart_mod, "supervisor_pid", return_value=111):
            self.assertEqual(selfcheck._reported_release(self.settings), "abc1234")
        with mock.patch.object(restart_mod, "process_state", return_value=state), \
                mock.patch.object(restart_mod, "supervisor_pid", return_value=222):
            self.assertIsNone(selfcheck._reported_release(self.settings))


class LivenessReportTest(unittest.TestCase):
    """SI-107: the liveness report counts every prompt knob and fails an inert one."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _org(self, prompt: dict | None = None) -> None:
        path = self.home / "system" / "config" / "org.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        config = {"agents": {"ops": {}}, "prompt": prompt or {}}
        path.write_text(json.dumps(config), encoding="utf-8")

    def _assembly(self, run_id: str, **fields) -> None:
        path = self.settings.runtime_dir / "runs" / run_id / "events.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        line = {"ts": db.iso(), "run_id": run_id, "step": "prompt.assembled", "status": "ok"}
        line.update(fields)
        path.write_text(json.dumps(line) + "\n", encoding="utf-8")

    def _cmd_health(self, **kwargs) -> int:
        args = types.SimpleNamespace(
            home=str(self.home), json=True, fix=False, no_panel=False, **kwargs
        )
        stdout = io.StringIO()
        with (
            mock.patch.object(cli, "_settings", return_value=self.settings),
            contextlib.redirect_stdout(stdout),
        ):
            code = cli.cmd_health(args)
        self.cli_output = json.loads(stdout.getvalue())
        return code

    def test_report_lists_the_five_knob_counts(self) -> None:
        self._org({"repo_map_bytes": 1500, "journal_limit": 3})
        self._assembly(
            "run_full",
            repo_map_bytes=120,
            skills_index_items=2,
            journal_injected=1,
            deduped=1,
            history_turns=3,
            history_compacted=1,
        )
        self._assembly("run_skills", skills_index_items=1, journal_injected=1)
        self._assembly("run_empty")
        old = self.settings.runtime_dir / "runs" / "run_old" / "events.jsonl"
        old.parent.mkdir(parents=True, exist_ok=True)
        stale = {"ts": db.iso_shift(-8 * 86400), "step": "prompt.assembled", "journal_injected": 1}
        old.write_text(json.dumps(stale) + "\n", encoding="utf-8")

        report = selfcheck.liveness_report(self.settings)

        self.assertTrue(report["ok"], report["failures"])
        self.assertEqual(report["assemblies"], 3)  # the 8-day-old line is outside the window
        by_name = {row["name"]: row for row in report["knobs"]}
        self.assertEqual(
            [row["name"] for row in report["knobs"]],
            list(selfcheck.LIVENESS_KNOBS),
        )
        self.assertEqual(by_name["repo_map"]["nonzero"], 1)
        self.assertEqual(by_name["skills_index"]["nonzero"], 2)
        self.assertEqual(by_name["journal_injected"]["nonzero"], 2)
        self.assertEqual(by_name["dedupe"]["nonzero"], 1)
        self.assertEqual(by_name["history"]["nonzero"], 1)
        self.assertIn("compacted 1", by_name["history"]["detail"])

    def test_disabled_repo_map_knob_exits_nonzero(self) -> None:
        self._org({"repo_map_bytes": 0})
        self.assertEqual(self._cmd_health(liveness=True), 1)
        self.assertFalse(self.cli_output["ok"])
        self.assertTrue(
            any("repo_map" in failure for failure in self.cli_output["failures"]),
            self.cli_output,
        )

    def test_inert_knob_fails_on_trace_evidence(self) -> None:
        self._org({"repo_map_bytes": 1500, "journal_limit": 3})
        self._assembly("run_empty")
        report = selfcheck.liveness_report(self.settings)
        self.assertFalse(report["ok"])
        self.assertTrue(
            any("journal_injected" in failure for failure in report["failures"]),
            report["failures"],
        )

    def test_selfcheck_alias_parses_the_liveness_flag(self) -> None:
        args = cli.build_parser().parse_args(["selfcheck", "--liveness", "--json"])
        self.assertIs(args.func, cli.cmd_health)
        self.assertTrue(args.liveness)
        self.assertTrue(args.json)
