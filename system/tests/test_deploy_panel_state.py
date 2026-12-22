"""Read-only deploy/release state for the panel header widget.

Run with:  python3 -m unittest system.tests.test_deploy_panel_state -v
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from system.agentsctl import deploy
from system.agentsctl.config import Settings

SHA_A = "a" * 40
SHA_B = "b" * 40


def _settings(home: Path) -> Settings:
    return Settings.load(home=home, env={})


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _activate(home: Path, sha: str, *, created_at: str = "2026-12-01T10:00:00Z") -> None:
    tree = home / "runtime" / "releases" / sha
    tree.mkdir(parents=True, exist_ok=True)
    _write_json(tree / "release.json", {
        "name": sha, "sha": sha, "created_at": created_at,
        "status": "released", "in_main": True,
    })
    link = home / "runtime" / "releases" / "current"
    if link.is_symlink() or link.exists():
        link.unlink()
    os.symlink(str(tree), link)


def _ledger(home: Path, rows: list[tuple[str, str, str, str]]) -> None:
    path = home / "runtime" / "deploy" / "ledger.tsv"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["ts\trelease\tsha\tstatus"]
    lines.extend("\t".join(row) for row in rows)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


class DeployPanelStateTests(unittest.TestCase):
    def test_missing_state_reports_missing_without_in_progress(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            body = deploy.panel_state(_settings(Path(tmp)))
        self.assertEqual("missing", body["state"])
        self.assertFalse(body["in_progress"])
        self.assertIsNone(body["deployed"])
        self.assertIsNone(body["deploy"])

    def test_deployed_release_is_the_live_symlink_not_the_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            _activate(home, SHA_A, created_at="2026-12-01T10:00:00Z")
            _ledger(home, [("2026-12-01T10:05:00Z", SHA_A, SHA_A, "activated")])
            # A newer unactivated tree (and any checkout HEAD) is not live.
            _write_json(home / "runtime" / "releases" / SHA_B / "release.json",
                        {"name": SHA_B, "sha": SHA_B})
            body = deploy.panel_state(_settings(home))
        self.assertEqual("deployed", body["state"])
        self.assertFalse(body["in_progress"])
        self.assertIsNone(body["deploy"])
        self.assertEqual(SHA_A, body["deployed"]["release"])
        self.assertEqual(SHA_A, body["deployed"]["sha"])
        self.assertEqual("2026-12-01T10:00:00Z", body["deployed"]["created_at"])
        self.assertEqual("2026-12-01T10:05:00Z", body["deployed"]["activated_at"])

    def test_in_progress_requires_the_apply_lock_to_be_held(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            settings = _settings(home)
            _activate(home, SHA_A)
            _write_json(deploy.apply_state_path(settings), {
                "status": "running", "operation": "apply", "release": SHA_B,
                "started_at": "2026-12-02T03:00:00Z",
                "by": "secret-agent", "host": "private-host",
                "ref": "origin/main",
            })
            # Leftover apply.json without the lock is stale, never in progress.
            stale = deploy.panel_state(settings)
            self.assertEqual("deployed", stale["state"])
            self.assertFalse(stale["in_progress"])
            self.assertFalse(stale["deploy"]["active"])

            fd, error = deploy._acquire_lock(deploy.apply_lock_path(settings))
            self.assertIsNone(error)
            try:
                live = deploy.panel_state(settings)
            finally:
                deploy._release_lock(fd)
            self.assertEqual("in_progress", live["state"])
            self.assertTrue(live["in_progress"])
            self.assertTrue(live["deploy"]["active"])
            self.assertEqual("apply", live["deploy"]["operation"])
            self.assertEqual("running", live["deploy"]["status"])
            self.assertEqual(SHA_B, live["deploy"]["release"])
            self.assertEqual("2026-12-02T03:00:00Z", live["deploy"]["started_at"])
            # Sensitive requester/host fields never reach the panel payload.
            dumped = json.dumps(live)
            self.assertNotIn("secret-agent", dumped)
            self.assertNotIn("private-host", dumped)
            self.assertNotIn(str(home), dumped)

            cleared = deploy.panel_state(settings)
            self.assertEqual("deployed", cleared["state"])
            self.assertFalse(cleared["in_progress"])

    def test_gating_and_deferred_are_in_progress_only_while_locked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            settings = _settings(home)
            _activate(home, SHA_A)
            for status in ("gating", "deferred"):
                _write_json(deploy.apply_state_path(settings), {
                    "status": status, "operation": "apply", "release": SHA_B,
                    "defer_expires_at": deploy._iso_after(3600),
                })
                self.assertFalse(deploy.panel_state(settings)["in_progress"])
                fd, error = deploy._acquire_lock(deploy.apply_lock_path(settings))
                self.assertIsNone(error)
                try:
                    body = deploy.panel_state(settings)
                finally:
                    deploy._release_lock(fd)
                self.assertEqual("in_progress", body["state"], status)
                self.assertTrue(body["in_progress"], status)

    def test_failed_aborted_and_expired_clear_in_progress(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            settings = _settings(home)
            _activate(home, SHA_A)
            cases = [
                ("failed", "failed_at"),
                ("rolled-back", "cleared_at"),
                ("deferred-expired", "defer_expires_at"),
            ]
            for status, stamp in cases:
                payload = {
                    "status": status, "operation": "apply", "release": SHA_B,
                    stamp: "2026-12-02T03:05:00Z" if stamp != "defer_expires_at"
                    else "2000-01-01T00:00:00Z",
                }
                _write_json(deploy.apply_state_path(settings), payload)
                body = deploy.panel_state(settings)
                self.assertEqual("failed", body["state"], status)
                self.assertFalse(body["in_progress"], status)
                self.assertFalse(body["deploy"]["active"], status)
                self.assertEqual(SHA_B, body["deploy"]["release"], status)
                # The live release is still reported for the widget fallback.
                self.assertEqual(SHA_A, body["deployed"]["release"], status)

    def test_rollback_tracks_running_then_complete_and_failed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            settings = _settings(home)
            deploy._save_state(settings, active=SHA_A, previous=SHA_B)
            observed = {}
            def fake_activate(_settings, name):
                observed.update(deploy.panel_state(settings))
                return {"ok": True, "changed": True, "release": name,
                        "previous": SHA_A}
            with mock.patch.object(deploy, "stage2_ready", return_value=True), \
                    mock.patch.object(deploy, "activate", side_effect=fake_activate), \
                    mock.patch.object(deploy, "ledger_append"):
                report = deploy.rollback(settings)
            self.assertTrue(report["ok"], report)
            self.assertEqual("in_progress", observed["state"])
            self.assertTrue(observed["deploy"]["active"])
            self.assertEqual("rollback", observed["deploy"]["operation"])
            self.assertEqual(SHA_B, observed["deploy"]["release"])
            state = deploy.apply_state(settings)
            self.assertEqual("passed", state["status"])
            self.assertEqual(SHA_B, state["release"])

            _write_json(deploy.apply_state_path(settings), {
                "status": "running", "operation": "rollback", "release": SHA_B})
            with mock.patch.object(deploy, "stage2_ready", return_value=True), \
                    mock.patch.object(deploy, "activate",
                                      return_value={"ok": False, "error": "no"}), \
                    mock.patch.object(deploy, "ledger_append"):
                failed = deploy.rollback(settings)
            self.assertFalse(failed["ok"])
            self.assertEqual("failed", deploy.apply_state(settings)["status"])
            self.assertEqual("failed", deploy.panel_state(settings)["state"])

    def test_apply_marks_in_progress_then_clears_after_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            settings = _settings(home)
            observed = {}
            def fake_release(_settings, _ref):
                observed.update(deploy.panel_state(settings))
                return {"ok": False, "error": "nope", "checks": [],
                        "release": SHA_B}
            with mock.patch.object(deploy, "_unattended_refusal", return_value=None), \
                    mock.patch.object(deploy, "_foreign_restart_pending", return_value=None), \
                    mock.patch.object(deploy, "_acquire_tick_lock",
                                      return_value=(None, None, None)), \
                    mock.patch.object(deploy, "create_release", side_effect=fake_release):
                report = deploy.apply(settings, "origin/main", timeout=0)
            self.assertFalse(report["ok"])
            self.assertEqual("in_progress", observed["state"])
            self.assertTrue(observed["in_progress"])
            self.assertEqual("apply", observed["deploy"]["operation"])
            after = deploy.panel_state(settings)
            self.assertFalse(after["in_progress"])
            self.assertEqual("failed", after["state"])


if __name__ == "__main__":
    unittest.main()
