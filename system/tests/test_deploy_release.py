"""Stage 0/1 deploy tests: naming, retention, rollback target, preflight, script gate."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from system.agentsctl import deploy
from system.agentsctl.config import Settings

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "deploy" / "host-stage2-setup.sh"


def _settings(home: Path) -> Settings:
    return Settings.load(home=home, env={})


def _release(root: Path, name: str, created: str, in_main: bool = True) -> Path:
    path = root / "runtime" / "releases" / name
    path.mkdir(parents=True)
    (path / "agentsctl").write_text("#!/bin/sh\n", encoding="utf-8")
    (path / "agentsctl").chmod(0o755)
    (path / "release.json").write_text(
        json.dumps({"name": name, "sha": name, "created_at": created,
                    "status": "released", "in_main": in_main}),
        encoding="utf-8",
    )
    return path


def _git(home: Path, *args: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e"}
    return subprocess.run(["git", "-C", str(home), *args], capture_output=True,
                          text=True, env=env, check=True)


def _git_repo(home: Path) -> str:
    """A minimal repo whose HEAD is also refs/remotes/origin/main."""
    subprocess.run(["git", "init", "-q", "-b", "main", str(home)], check=True,
                   capture_output=True)
    (home / "agentsctl").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (home / "agentsctl").chmod(0o755)
    package = home / "system" / "agentsctl"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "cli.py").write_text("def main():\n    return 0\n", encoding="utf-8")
    _git(home, "add", "-A")
    _git(home, "commit", "-q", "-m", "init")
    _git(home, "update-ref", "refs/remotes/origin/main", "HEAD")
    return _git(home, "rev-parse", "HEAD").stdout.strip()


SCRIPT_STUB = """#!/usr/bin/env bash
echo "$*" >> "$SYSTEMCTL_LOG"
case "$*" in
  *daemon-reload*) exit "${SYSTEMCTL_DAEMON_RELOAD_RC:-0}" ;;
  *restart*) exit "${SYSTEMCTL_RESTART_RC:-0}" ;;
esac
exit 0
"""


def _script_fixture(home: Path, health: str = '{"ok": true}') -> tuple[Path, Path, str]:
    """Layout the Stage 2 script expects, plus stubbed systemctl/systemd-analyze."""
    home.mkdir(parents=True, exist_ok=True)
    (home / "copilot.env").write_text("", encoding="utf-8")
    (home / "scripts" / "deploy").mkdir(parents=True)
    shutil.copy(SCRIPT.parent / "agentsctl.user.service.template",
                home / "scripts" / "deploy" / "agentsctl.user.service.template")
    (home / "agentsctl").write_text(f"#!/bin/sh\necho '{health}'\n", encoding="utf-8")
    (home / "agentsctl").chmod(0o755)
    bin_dir = home / "bin"
    bin_dir.mkdir()
    (bin_dir / "systemctl").write_text(SCRIPT_STUB, encoding="utf-8")
    (bin_dir / "systemctl").chmod(0o755)
    (bin_dir / "systemd-analyze").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (bin_dir / "systemd-analyze").chmod(0o755)
    unit = home / "agentsctl.service"
    original = "[Service]\nExecStart=/old/checkout/agentsctl daemon\n"
    unit.write_text(original, encoding="utf-8")
    return unit, bin_dir, original


def _script_env(home: Path, bin_dir: Path) -> dict:
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("GITHUB_COPILOT_") and k not in
           {"AGENTS_AGENT", "AGENTS_AGENT_NAME", "CI", "COPILOT_AGENT_ID"}}
    env["HOME"] = str(home)
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '/usr/bin:/bin')}"
    env["SYSTEMCTL_LOG"] = str(home / "systemctl.log")
    return env


def _human_shell():
    """Neutralise agent/CI markers so a test exercises the post-guard logic."""
    return mock.patch.dict(os.environ, {
        name: "" for name in ("AGENTS_AGENT", "AGENTS_AGENT_NAME", "CI",
                              "COPILOT_AGENT_ID")})


class DeployReleaseTests(unittest.TestCase):
    def test_release_name_accepts_sha_and_rejects_junk(self):
        self.assertEqual(deploy.normalize_release_name("ABCDEF1"), "abcdef1")
        self.assertEqual(deploy.normalize_release_name("a" * 40), "a" * 40)
        self.assertIsNone(deploy.normalize_release_name("HEAD"))
        self.assertIsNone(deploy.normalize_release_name("../evil"))
        self.assertIsNone(deploy.normalize_release_name(None))

    def test_release_refuses_while_incoming_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / "runtime" / "releases" / ".incoming").mkdir(parents=True)
            result = deploy.create_release(_settings(home))
            self.assertFalse(result["ok"])
            self.assertIn(".incoming", result["error"])

    def test_release_refuses_bad_ref_without_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            result = deploy.create_release(_settings(home), "does-not-exist")
            self.assertFalse(result["ok"])
            self.assertFalse((home / "runtime" / "releases").exists())

    def test_preflight_fails_for_empty_tree(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            tree = home / "candidate"
            tree.mkdir()
            checks = deploy.preflight(_settings(home), tree)
            by_name = {item["name"]: item for item in checks}
            self.assertFalse(by_name["import"]["ok"])
            self.assertFalse(by_name["agentsctl-help"]["ok"])
            self.assertTrue(by_name["disk-space"]["ok"])

    def test_gc_never_removes_active_or_previous(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            root = home / "runtime" / "releases"
            root.mkdir(parents=True)
            for name, created in (("aaaaaaaa", "2026-01-01"), ("bbbbbbbb", "2026-01-02"),
                                   ("cccccccc", "2026-01-03"), ("dddddddd", "2026-01-04")):
                _release(root.parent.parent, name, created)
            os.symlink(root / "cccccccc", root / "current")
            deploy._save_state(_settings(home), active="cccccccc", previous="bbbbbbbb")
            result = deploy.gc(_settings(home), keep=1)
            self.assertTrue(result["ok"])
            remaining = {p.name for p in root.iterdir() if p.is_dir() and not p.is_symlink()}
            self.assertEqual(remaining, {"bbbbbbbb", "cccccccc", "dddddddd"})
            self.assertEqual(set(result["removed"]), {"aaaaaaaa"})

    def test_rollback_target_is_only_the_retained_previous(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            deploy._save_state(_settings(home), active="bbbbbbbb", previous="aaaaaaaa")
            name, error = deploy.rollback_target(_settings(home), "aaaaaaaa")
            self.assertIsNone(error)
            self.assertEqual(name, "aaaaaaaa")
            name, error = deploy.rollback_target(_settings(home), "cccccccc")
            self.assertIsNone(name)
            self.assertIn("previous-good", error)
            name, error = deploy.rollback_target(_settings(home))
            self.assertIsNone(error)
            self.assertEqual(name, "aaaaaaaa")

    def test_rollback_without_previous_refuses(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            name, error = deploy.rollback_target(_settings(home))
            self.assertIsNone(name)
            self.assertIn("no previous-good", error)


    def test_activate_refuses_before_stage2(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            _release(home, "abcdef1", "2026-01-01")
            with _human_shell():
                result = deploy.activate(_settings(home), "abcdef1")
            self.assertFalse(result["ok"])
            self.assertTrue(result.get("stage2_required"))
            self.assertFalse((home / "runtime" / "releases" / "current").exists())

    def test_agent_environment_may_change_the_live_release(self):
        with mock.patch.dict(os.environ, {"AGENTS_AGENT": "ops"}):
            self.assertIsNone(deploy._unattended_refusal("guard"))
    def test_setup_script_refuses_in_agent_env(self):
        env = dict(os.environ)
        env["AGENTS_AGENT"] = "ops"
        completed = subprocess.run(["bash", str(SCRIPT)], capture_output=True, text=True, env=env)
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("REFUSED", completed.stderr)
        self.assertIn("AGENTS_AGENT", completed.stderr)

    def test_setup_script_dry_run_changes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            _release(home, "abcdef1", "2026-01-01")
            (home / "copilot.env").write_text("", encoding="utf-8")
            (home / "scripts" / "deploy").mkdir(parents=True)
            (home / "scripts" / "deploy" / "agentsctl.user.service.template").write_text(
                (REPO / "scripts" / "deploy" / "agentsctl.user.service.template").read_text(),
                encoding="utf-8",
            )
            unit = home / "agentsctl.service"
            original = "[Service]\nExecStart=/old/checkout/agentsctl daemon\n"
            unit.write_text(original, encoding="utf-8")
            env = {k: v for k, v in os.environ.items()
                   if not k.startswith("GITHUB_COPILOT_") and k not in
                   {"AGENTS_AGENT", "AGENTS_AGENT_NAME", "CI", "COPILOT_AGENT_ID"}}
            env["HOME"] = str(home)
            completed = subprocess.run(
                ["bash", str(SCRIPT), "--root", str(home), "--unit", str(unit)],
                capture_output=True, text=True, env=env,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertIn("DRY RUN", completed.stdout)
            self.assertIn("release:  abcdef1", completed.stdout)
            self.assertEqual(unit.read_text(encoding="utf-8"), original)
            self.assertFalse((home / "runtime" / "releases" / "current").exists())

    def test_release_accepts_commit_in_origin_main(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "repo"
            sha = _git_repo(home)
            result = deploy.create_release(_settings(home))
            self.assertTrue(result["ok"], result.get("error"))
            self.assertEqual(result["release"], sha)
            manifest = json.loads(
                (home / "runtime" / "releases" / sha / "release.json").read_text())
            self.assertIs(manifest["in_main"], True)
            self.assertEqual(manifest["origin_main"], sha)
            ledger = (home / "runtime" / "deploy" / "ledger.tsv").read_text()
            self.assertIn(f"{sha}\t{sha}\treleased", ledger)

    def test_release_refuses_commit_not_in_origin_main(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "repo"
            _git_repo(home)
            _git(home, "checkout", "-q", "-b", "topic")
            _git(home, "commit", "-q", "--allow-empty", "-m", "unreviewed")
            result = deploy.create_release(_settings(home), "topic")
            self.assertFalse(result["ok"])
            self.assertIn("origin/main", result["error"])
            self.assertFalse((home / "runtime" / "releases").exists())

    def test_candidate_env_scrubs_tokens_and_agent_markers(self):
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "a", "GH_TOKEN": "b",
                                          "MY_API_KEY": "c", "AGENTS_AGENT": "ops",
                                          "CI": "1"}, clear=False):
            env = deploy.candidate_env(Path("/tmp/tree"))
        for name in ("GITHUB_TOKEN", "GH_TOKEN", "MY_API_KEY", "AGENTS_AGENT", "CI"):
            self.assertNotIn(name, env)
        self.assertEqual(env["PYTHONPATH"], "/tmp/tree")
        self.assertIn("PATH", env)

    def test_preflight_runs_candidate_with_scrubbed_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "secret"}, clear=False), \
                    mock.patch.object(deploy, "_run", return_value=(0, "ok")) as run:
                deploy.preflight(_settings(home), home / "tree")
            self.assertTrue(run.called)
            for call in run.call_args_list:
                self.assertNotIn("GITHUB_TOKEN", call.args[2])

    def test_activate_refuses_release_not_verified_against_origin_main(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            _release(home, "abcdef1", "2026-01-01", in_main=False)
            with _human_shell():
                result = deploy.activate(_settings(home), "abcdef1")
            self.assertFalse(result["ok"])
            self.assertIn("origin/main", result["error"])
            self.assertFalse(result.get("stage2_required"))

    def test_stage2_ready_true_and_honours_dropin_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            release = _release(home, "abcdef1", "2026-01-01")
            os.symlink(release, home / "runtime" / "releases" / "current")
            units = home / "units"
            units.mkdir()
            unit = units / "agentsctl.service"
            entry = home / "runtime" / "releases" / "current" / "agentsctl"
            unit.write_text(f"[Service]\nExecStart={entry} daemon\n", encoding="utf-8")
            dropin_dir = units / "agentsctl.service.d"
            dropin_dir.mkdir()
            with mock.patch.object(deploy, "unit_dirs", return_value=[units]):
                self.assertTrue(deploy.stage2_ready(_settings(home)))
                (dropin_dir / "override.conf").write_text(
                    "[Service]\nExecStart=/opt/old/agentsctl daemon\n", encoding="utf-8")
                self.assertFalse(deploy.stage2_ready(_settings(home)))
                (dropin_dir / "override.conf").write_text(
                    f"[Service]\nExecStart={entry} daemon\n", encoding="utf-8")
                self.assertTrue(deploy.stage2_ready(_settings(home)))

    def test_setup_script_picks_newest_release_by_created_at(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            unit, bin_dir, _ = _script_fixture(home)
            _release(home, "ffffffff", "2026-01-01T00:00:00Z")  # lexicographically last
            _release(home, "abcdef1", "2026-02-01T00:00:00Z")   # actually newest
            completed = subprocess.run(
                ["bash", str(SCRIPT), "--root", str(home), "--unit", str(unit)],
                capture_output=True, text=True, env=_script_env(home, bin_dir))
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertIn("release:  abcdef1", completed.stdout)

    def test_setup_script_apply_restores_unit_and_current_on_restart_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            unit, bin_dir, original = _script_fixture(home)
            old = _release(home, "aaaaaaaa", "2026-01-01T00:00:00Z")
            _release(home, "bbbbbbbb", "2026-02-01T00:00:00Z")
            os.symlink(old, home / "runtime" / "releases" / "current")
            env = _script_env(home, bin_dir)
            env["SYSTEMCTL_RESTART_RC"] = "1"
            completed = subprocess.run(
                ["bash", str(SCRIPT), "--root", str(home), "--unit", str(unit), "--apply"],
                capture_output=True, text=True, env=env)
            self.assertEqual(completed.returncode, 5, completed.stdout + completed.stderr)
            self.assertNotIn("DONE", completed.stdout)
            self.assertIn("restoring the previous unit", completed.stderr)
            self.assertEqual(unit.read_text(encoding="utf-8"), original)
            self.assertEqual(os.readlink(home / "runtime" / "releases" / "current"), str(old))

    def test_setup_script_apply_fails_on_daemon_reload(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            unit, bin_dir, original = _script_fixture(home)
            _release(home, "abcdef1", "2026-01-01T00:00:00Z")
            env = _script_env(home, bin_dir)
            env["SYSTEMCTL_DAEMON_RELOAD_RC"] = "1"
            completed = subprocess.run(
                ["bash", str(SCRIPT), "--root", str(home), "--unit", str(unit), "--apply"],
                capture_output=True, text=True, env=env)
            self.assertEqual(completed.returncode, 5, completed.stdout + completed.stderr)
            self.assertIn("FAILED: daemon-reload failed", completed.stderr)
            self.assertIn("daemon-reload failed while restoring", completed.stderr)
            self.assertNotIn("DONE", completed.stdout)
            self.assertEqual(unit.read_text(encoding="utf-8"), original)
            self.assertFalse((home / "runtime" / "releases" / "current").exists())


    def test_setup_script_apply_fails_before_changing_anything_when_backup_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            unit, bin_dir, original = _script_fixture(home)
            _release(home, "abcdef1", "2026-01-01T00:00:00Z")
            old = _release(home, "aaaaaaaa", "2025-12-01T00:00:00Z")
            current = home / "runtime" / "releases" / "current"
            os.symlink(old, current)
            (bin_dir / "cp").write_text(
                "#!/usr/bin/env bash\n"
                "for last; do :; done\n"
                "case \"$last\" in */runtime/deploy/units/*) exit 1;; esac\n"
                "exec /bin/cp \"$@\"\n",
                encoding="utf-8")
            (bin_dir / "cp").chmod(0o755)
            completed = subprocess.run(
                ["bash", str(SCRIPT), "--root", str(home), "--unit", str(unit), "--apply"],
                capture_output=True, text=True, env=_script_env(home, bin_dir))
            self.assertEqual(completed.returncode, 5, completed.stdout + completed.stderr)
            self.assertNotIn("DONE", completed.stdout)
            self.assertIn("could not back up", completed.stderr)
            self.assertEqual(unit.read_text(encoding="utf-8"), original)
            self.assertEqual(os.readlink(current), str(old))

    def test_setup_script_apply_restores_unit_and_current_on_install_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            unit, bin_dir, original = _script_fixture(home)
            old = _release(home, "aaaaaaaa", "2025-12-01T00:00:00Z")
            _release(home, "bbbbbbbb", "2026-02-01T00:00:00Z")
            current = home / "runtime" / "releases" / "current"
            os.symlink(old, current)
            (bin_dir / "install").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            (bin_dir / "install").chmod(0o755)
            completed = subprocess.run(
                ["bash", str(SCRIPT), "--root", str(home), "--unit", str(unit), "--apply"],
                capture_output=True, text=True, env=_script_env(home, bin_dir))
            self.assertEqual(completed.returncode, 5, completed.stdout + completed.stderr)
            self.assertNotIn("DONE", completed.stdout)
            self.assertIn("could not install", completed.stderr)
            self.assertEqual(unit.read_text(encoding="utf-8"), original)
            self.assertEqual(os.readlink(current), str(old))

    def test_setup_script_apply_pins_agents_home_to_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            unit, bin_dir, _ = _script_fixture(home)
            _release(home, "abcdef1", "2026-01-01T00:00:00Z")
            completed = subprocess.run(
                ["bash", str(SCRIPT), "--root", str(home), "--unit", str(unit), "--apply"],
                capture_output=True, text=True, env=_script_env(home, bin_dir))
            self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
            text = unit.read_text(encoding="utf-8")
            self.assertIn(f"Environment=AGENTS_HOME={home}", text)
            self.assertIn(
                f"ExecStart={home}/runtime/releases/current/agentsctl daemon", text)
            self.assertIn("DONE", completed.stdout)

    def test_setup_script_health_gate_rejects_nested_ok(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            unit, bin_dir, original = _script_fixture(
                home, health='{"ok": false, "checks": [{"ok": true}]}')
            (bin_dir / "sleep").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            (bin_dir / "sleep").chmod(0o755)
            _release(home, "abcdef1", "2026-01-01T00:00:00Z")
            current = home / "runtime" / "releases" / "current"
            completed = subprocess.run(
                ["bash", str(SCRIPT), "--root", str(home), "--unit", str(unit), "--apply"],
                capture_output=True, text=True, env=_script_env(home, bin_dir))
            self.assertEqual(completed.returncode, 5, completed.stdout + completed.stderr)
            self.assertIn("health gate did not pass", completed.stderr)
            self.assertNotIn("DONE", completed.stdout)
            self.assertEqual(unit.read_text(encoding="utf-8"), original)
            self.assertFalse(current.exists())

    def test_setup_script_dry_run_prints_undo_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            unit, bin_dir, original = _script_fixture(home)
            _release(home, "abcdef1", "2026-01-01T00:00:00Z")
            completed = subprocess.run(
                ["bash", str(SCRIPT), "--root", str(home), "--unit", str(unit)],
                capture_output=True, text=True, env=_script_env(home, bin_dir))
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertIn("Undo if applied: cp '", completed.stdout)
            self.assertIn("agentsctl.user.service.", completed.stdout)
            self.assertEqual(unit.read_text(encoding="utf-8"), original)
            self.assertFalse((home / "runtime" / "deploy" / "units").exists())


class ReleaseStatusDriftTests(unittest.TestCase):
    """deploy status reports the activated release, not just the checkout build."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        self.head = _git_repo(self.home)
        self.settings = _settings(self.home)
        (self.home / "runtime" / "deploy").mkdir(parents=True, exist_ok=True)

    def _activate(self, sha: str) -> None:
        root = self.home / "runtime" / "releases"
        target = root / sha
        target.mkdir(parents=True, exist_ok=True)
        (target / "agentsctl").write_text("#!/bin/sh\n", encoding="utf-8")
        (target / "release.json").write_text(
            json.dumps({"name": sha, "sha": sha, "in_main": True}), encoding="utf-8")
        link = root / "current"
        if link.is_symlink() or link.exists():
            link.unlink()
        os.symlink(str(target), link)

    def _running(self, sha: str) -> None:
        (self.home / "runtime" / "process.json").write_text(
            json.dumps({"release": sha, "build": sha[:7]}), encoding="utf-8")

    def test_stale_release_is_reported_as_drift(self):
        old = "a" * 40
        self._activate(old)
        self._running(old)
        with mock.patch.object(deploy, "stage2_ready", return_value=True):
            report = deploy.release_status(self.settings)
        self.assertTrue(report["drift"])
        self.assertFalse(report["matches_checkout"])
        self.assertEqual(old, report["activated"])
        self.assertEqual(self.head, report["checkout"])
        self.assertTrue(any("activated" in reason for reason in report["reasons"]), report)

    def test_matching_release_has_no_drift(self):
        self._activate(self.head)
        self._running(self.head)
        with mock.patch.object(deploy, "stage2_ready", return_value=True):
            report = deploy.release_status(self.settings)
        self.assertFalse(report["drift"])
        self.assertTrue(report["matches_checkout"])


if __name__ == "__main__":
    unittest.main()
