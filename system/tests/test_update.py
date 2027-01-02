"""``agentsctl update`` tolerates bookkeeping churn and never overwrites upstream.

The 2026-11-24 repro: ``./agentsctl update`` refused on a dirty
``org/SELF-IMPROVEMENT.md`` even though ``selfcheck`` and the bootstrap guard
treat ``org/`` as bookkeeping. Both now judge dirty paths with
``checkout_guard.is_bookkeeping_path`` and carry them across the fast-forward
with git's autostash.

Run with:  python3 -m unittest system.tests.test_update -v
"""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import update as update_mod  # noqa: E402
from agentsctl.config import Settings  # noqa: E402


class UpdateBookkeepingTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        patcher = mock.patch.object(
            update_mod.canary_slot, "utcnow",
            return_value=datetime(2026, 12, 31, 19, 20, tzinfo=timezone.utc),
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.root = Path(self._tmp.name)
        self.origin = self.root / "origin.git"
        self._run(["git", "init", "--bare", "-b", "main", str(self.origin)])
        seed = self.root / "seed"
        self._run(["git", "init", "-b", "main", str(seed)])
        self._configure(seed)
        (seed / "agentsctl").write_text("#!/bin/sh\n", encoding="utf-8")
        (seed / "README.md").write_text("seed\n", encoding="utf-8")
        (seed / "org").mkdir()
        (seed / "org" / "SELF-IMPROVEMENT.md").write_text("# backlog\nseed\n", encoding="utf-8")
        (seed / "system").mkdir()
        (seed / "system" / "agentsctl").mkdir()
        (seed / "system" / "agentsctl" / "update.py").write_text("# code\n", encoding="utf-8")
        (seed / "system" / "pyproject.toml").write_text("[project]\nname = 'x'\n", encoding="utf-8")
        (seed / "agents" / "ops" / "memory").mkdir(parents=True)
        (seed / "agents" / "ops" / "memory" / "facts.md").write_text("# facts\n", encoding="utf-8")
        (seed / "agents" / "ops" / "artifacts").mkdir(parents=True)
        (seed / "agents" / "ops" / "artifacts" / "provider-400-2026-12-19-1.0.129.md").write_text(
            "seed report\n", encoding="utf-8"
        )
        self._run(["git", "-C", str(seed), "add", "-A"])
        self._run(["git", "-C", str(seed), "commit", "-m", "seed"])
        self._run(["git", "-C", str(seed), "remote", "add", "origin", str(self.origin)])
        self._run(["git", "-C", str(seed), "push", "-u", "origin", "main"])
        self.home = self.root / "home"
        self._run(["git", "clone", str(self.origin), str(self.home)])
        self._configure(self.home)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self._other_count = 0

    def _run(self, argv, check: bool = True) -> subprocess.CompletedProcess:
        completed = subprocess.run(argv, capture_output=True, text=True)
        if check:
            self.assertEqual(0, completed.returncode, completed.stderr)
        return completed

    def _configure(self, path: Path) -> None:
        for key, value in (("user.name", "t"), ("user.email", "t@example.com")):
            self._run(["git", "-C", str(path), "config", key, value])

    def _sha(self, cwd: Path, rev: str = "HEAD") -> str:
        return self._run(["git", "-C", str(cwd), "rev-parse", rev]).stdout.strip()

    def _advance_origin(self, name: str = "README.md", text: str = "changed\n", *, delete: bool = False) -> str:
        self._other_count += 1
        other = self.root / f"other{self._other_count}"
        self._run(["git", "clone", str(self.origin), str(other)])
        self._configure(other)
        target = other / name
        if delete:
            target.unlink()
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        self._run(["git", "-C", str(other), "add", "-A"])
        self._run(["git", "-C", str(other), "commit", "-m", f"origin {self._other_count}"])
        self._run(["git", "-C", str(other), "push", "origin", "main"])
        return self._sha(other)

    def _update(self, **kwargs):
        kwargs.setdefault("restart", False)
        with mock.patch.object(update_mod, "_run_checks", return_value=None):
            return update_mod.update(self.settings, **kwargs)

    def _status(self) -> str:
        return self._run(["git", "-C", str(self.home), "status", "--porcelain"]).stdout

    # -- bookkeeping predicate -------------------------------------------
    def test_dirty_org_bookkeeping_path_still_updates(self) -> None:
        backlog = self.home / "org" / "SELF-IMPROVEMENT.md"
        backlog.write_text("# backlog\nlocal churn\n", encoding="utf-8")
        target = self._advance_origin()
        lines: list[str] = []
        report = self._update(emit=lines.append)
        self.assertEqual(target, self._sha(self.home))
        self.assertEqual(target, report["to"])
        # the local edit survives the fast-forward
        self.assertIn("local churn", backlog.read_text(encoding="utf-8"))
        self.assertFalse(any(line.startswith("dirty: org/") for line in lines), lines)

    def test_stray_root_artifacts_do_not_block_update(self) -> None:
        qa = self.home / "artifacts" / "towerrpg-a5-step1" / "qa"
        qa.mkdir(parents=True)
        png = qa / "hero_fighter-lod-side-by-side.png"
        png.write_text("png", encoding="utf-8")
        target = self._advance_origin()
        report = self._update()
        self.assertEqual(target, self._sha(self.home))
        self.assertEqual(target, report["to"])
        self.assertTrue(png.exists())

    def test_dirty_code_path_still_refuses(self) -> None:
        (self.home / "system" / "agentsctl" / "update.py").write_text("# local\n", encoding="utf-8")
        head = self._sha(self.home)
        self._advance_origin()
        with self.assertRaises(update_mod.UpdateError) as caught:
            self._update()
        self.assertIn("uncommitted code changes", str(caught.exception))
        self.assertEqual(["system/agentsctl/update.py"], caught.exception.paths)
        self.assertEqual(head, self._sha(self.home))

    def test_dirty_path_matching_origin_is_restored_not_refused(self) -> None:
        target = self._advance_origin(name="README.md", text="upstream\n")
        (self.home / "README.md").write_text("upstream\n", encoding="utf-8")
        lines: list[str] = []
        report = self._update(emit=lines.append)
        self.assertEqual(target, report["to"])
        self.assertEqual(target, self._sha(self.home))
        self.assertEqual("upstream\n", (self.home / "README.md").read_text(encoding="utf-8"))
        self.assertEqual("", self._status().strip())
        self.assertTrue(any("already matches" in line for line in lines), lines)

    def test_strict_refuses_a_dirty_path_matching_origin(self) -> None:
        self._advance_origin(name="README.md", text="upstream\n")
        (self.home / "README.md").write_text("upstream\n", encoding="utf-8")
        with self.assertRaises(update_mod.UpdateError):
            self._update(strict=True)

    def test_refusal_names_paths_that_also_changed_upstream(self) -> None:
        (self.home / "README.md").write_text("local work\n", encoding="utf-8")
        self._advance_origin(name="README.md", text="upstream\n")
        lines: list[str] = []
        with self.assertRaises(update_mod.UpdateError) as caught:
            self._update(emit=lines.append)
        self.assertEqual(["README.md"], caught.exception.paths)
        self.assertTrue(any("also changed in the incoming commits" in line for line in lines), lines)

    # -- release step: a fast-forward must reach the supervisor -----------
    def test_fast_forward_builds_and_activates_a_release(self) -> None:
        target = self._advance_origin()
        calls: dict = {}

        def fake_create(settings, ref="HEAD"):
            calls["created"] = ref
            return {"ok": True, "changed": True, "release": target, "sha": target}

        def fake_activate(settings, name, **kwargs):
            calls["activated"] = name
            calls["activate_kwargs"] = kwargs
            return {"ok": True, "changed": True, "release": name,
                    "restart_requested": "restart.request"}

        lines: list[str] = []
        with mock.patch.object(update_mod, "_run_checks", return_value=None), \
             mock.patch.object(update_mod.deploy_mod, "stage2_ready", return_value=True), \
             mock.patch.object(update_mod.deploy_mod, "active_release", return_value=None), \
             mock.patch.object(update_mod.deploy_mod, "create_release", side_effect=fake_create), \
             mock.patch.object(update_mod.deploy_mod, "activate", side_effect=fake_activate), \
             mock.patch.object(update_mod, "_web_outcome", return_value="queued:test"):
            report = update_mod.update(self.settings, restart=True, emit=lines.append)
        self.assertEqual(target, calls["created"])
        self.assertEqual(target, calls["activated"])
        self.assertEqual(calls["activate_kwargs"].get("by"), "agentsctl update")
        self.assertIn("agentsctl update", calls["activate_kwargs"].get("reason", ""))
        self.assertIn("deploy activate", calls["activate_kwargs"].get("reason", ""))
        self.assertEqual("activated", report["release"]["state"])
        self.assertEqual(f"queued:release {target[:12]}", report["restart"])
        self.assertTrue(any("release: activated" in line for line in lines), lines)

    def test_release_step_skips_without_stage2(self) -> None:
        self._advance_origin()
        lines: list[str] = []
        with mock.patch.object(update_mod, "_run_checks", return_value=None), \
             mock.patch.object(update_mod.deploy_mod, "stage2_ready", return_value=False), \
             mock.patch.object(update_mod.deploy_mod, "create_release") as created:
            report = update_mod.update(self.settings, restart=False, emit=lines.append)
        created.assert_not_called()
        self.assertEqual("skipped:stage2", report["release"]["state"])

    def test_no_restart_builds_but_does_not_activate(self) -> None:
        target = self._advance_origin()
        with mock.patch.object(update_mod, "_run_checks", return_value=None), \
             mock.patch.object(update_mod.deploy_mod, "stage2_ready", return_value=True), \
             mock.patch.object(update_mod.deploy_mod, "active_release", return_value=None), \
             mock.patch.object(update_mod.deploy_mod, "create_release",
                               return_value={"ok": True, "changed": True,
                                             "release": target, "sha": target}), \
             mock.patch.object(update_mod.deploy_mod, "activate") as activated:
            report = update_mod.update(self.settings, restart=False)
        activated.assert_not_called()
        self.assertEqual("built", report["release"]["state"])

    # -- autostash conflict ----------------------------------------------
    def test_autostash_conflict_resolves_to_upstream(self) -> None:
        backlog = self.home / "org" / "SELF-IMPROVEMENT.md"
        backlog.write_text("# backlog\nlocal in_progress row\n", encoding="utf-8")
        target = self._advance_origin(name="org/SELF-IMPROVEMENT.md", text="# backlog\nupstream\n")
        lines: list[str] = []
        report = self._update(emit=lines.append)
        self.assertEqual(target, self._sha(self.home))
        self.assertEqual(target, report["to"])
        # upstream wins; the local copy is not written back over a merged change
        self.assertEqual("# backlog\nupstream\n", backlog.read_text(encoding="utf-8"))
        self.assertEqual("", self._status())
        self.assertTrue(
            any("upstream won" in warning for warning in report["warnings"]), report["warnings"]
        )
        # and the displaced edit is still recoverable
        stashed = self._run(["git", "-C", str(self.home), "stash", "list"]).stdout
        self.assertIn("autostash", stashed)


    def test_leftover_autostash_conflict_in_bookkeeping_path_is_cleared(self) -> None:
        backlog = self.home / "org" / "SELF-IMPROVEMENT.md"
        backlog.write_text("# backlog\nlocal in_progress row\n", encoding="utf-8")
        target = self._advance_origin(name="org/SELF-IMPROVEMENT.md", text="# backlog\nupstream\n")
        self._run(["git", "-C", str(self.home), "fetch", "origin"])
        landed = self._run(
            ["git", "-C", str(self.home), "merge", "--ff-only", "--autostash", "origin/main"],
            check=False,
        )
        # Simulate a crashed update: git moved main and left the autostash conflict.
        self.assertEqual(0, landed.returncode, landed.stderr)
        unmerged = self._run(
            ["git", "-C", str(self.home), "diff", "--name-only", "--diff-filter=U"]
        ).stdout.split()
        self.assertIn("org/SELF-IMPROVEMENT.md", unmerged)
        lines: list[str] = []
        report = self._update(emit=lines.append)
        self.assertEqual(target, self._sha(self.home))
        self.assertEqual("# backlog\nupstream\n", backlog.read_text(encoding="utf-8"))
        unmerged = self._run(
            ["git", "-C", str(self.home), "diff", "--name-only", "--diff-filter=U"]
        ).stdout.split()
        self.assertEqual([], unmerged)
        self.assertEqual("", self._status())
        self.assertTrue(
            any("cleared leftover conflict" in warning for warning in report["warnings"]),
            report["warnings"],
        )

    def test_leftover_autostash_conflict_in_path_deleted_upstream_is_cleared(self) -> None:
        # 2026-12-21: an ops artifact report was deleted upstream while the
        # host held a local copy; the autostash conflict left the path unmerged
        # and ``git checkout HEAD -- <path>`` failed with "pathspec did not
        # match any file(s) known to git" on every hourly tick.
        artifact = "agents/ops/artifacts/provider-400-2026-12-19-1.0.129.md"
        (self.home / artifact).parent.mkdir(parents=True, exist_ok=True)
        (self.home / artifact).write_text("local report\n", encoding="utf-8")
        target = self._advance_origin(
            name=artifact, text="", delete=True
        )
        self._run(["git", "-C", str(self.home), "fetch", "origin"])
        landed = self._run(
            ["git", "-C", str(self.home), "merge", "--ff-only", "--autostash", "origin/main"],
            check=False,
        )
        self.assertEqual(0, landed.returncode, landed.stderr)
        unmerged = self._run(
            ["git", "-C", str(self.home), "diff", "--name-only", "--diff-filter=U"]
        ).stdout.split()
        self.assertIn(artifact, unmerged)
        lines: list[str] = []
        report = self._update(emit=lines.append)
        self.assertEqual(target, self._sha(self.home))
        self.assertEqual("", self._status())
        self.assertFalse((self.home / artifact).exists())
        self.assertTrue(
            any("cleared leftover conflict" in warning for warning in report["warnings"]),
            report["warnings"],
        )
        stashed = self._run(["git", "-C", str(self.home), "stash", "list"]).stdout
        self.assertIn("autostash", stashed)

    def test_leftover_conflict_in_code_path_still_refuses(self) -> None:
        code = self.home / "system" / "agentsctl" / "update.py"
        code.write_text("# local code\n", encoding="utf-8")
        target = self._advance_origin(
            name="system/agentsctl/update.py", text="# upstream code\n"
        )
        self._run(["git", "-C", str(self.home), "fetch", "origin"])
        self._run(
            ["git", "-C", str(self.home), "merge", "--ff-only", "--autostash", "origin/main"],
            check=False,
        )
        head = self._sha(self.home)
        with self.assertRaises(update_mod.UpdateError) as caught:
            self._update()
        self.assertIn("unresolved conflict", str(caught.exception))
        self.assertIn("system/agentsctl/update.py", caught.exception.paths)
        # refused loudly instead of moving over the conflict or leaving it hidden
        self.assertEqual(head, self._sha(self.home))
        self.assertTrue(target)


class CliReleaseCheckTests(unittest.TestCase):
    """The update tick's Copilot CLI release watch (ops item)."""

    def _report(self, pinned: str | None, tags: dict | None = None, error: Exception | None = None):
        def fetch():
            if error is not None:
                raise error
            return tags or {}

        return update_mod.cli_release_report(pinned, fetch=fetch)

    def test_newer_stable_release_is_flagged(self) -> None:
        report = self._report("1.0.117", {"latest": "1.0.118", "prerelease": "1.0.119-1"})
        self.assertTrue(report["checked"])
        self.assertTrue(report["update_available"])
        self.assertEqual(("1.0.117", "1.0.118"), (report["pinned"], report["latest"]))

    def test_same_release_is_not_an_update_and_prerelease_is_ignored(self) -> None:
        report = self._report("1.0.117", {"latest": "1.0.117", "prerelease": "1.0.118-2"})
        self.assertTrue(report["checked"])
        self.assertFalse(report["update_available"])
        self.assertEqual("1.0.118-2", report["prerelease"])

    def test_unreachable_registry_degrades_without_raising(self) -> None:
        report = self._report("1.0.117", error=OSError("offline"))
        self.assertFalse(report["checked"])
        self.assertFalse(report["update_available"])
        self.assertIn("OSError: offline", report["reason"])

    def test_invalid_pin_never_reports_an_update(self) -> None:
        report = self._report(None, {"latest": "1.0.118"})
        self.assertTrue(report["checked"])
        self.assertFalse(report["update_available"])

    def test_missing_latest_tag_is_not_an_update(self) -> None:
        report = self._report("1.0.117", {"prerelease": "1.0.118-2"})
        self.assertTrue(report["checked"])
        self.assertIsNone(report["latest"])
        self.assertFalse(report["update_available"])

    def test_print_report_json_carries_the_cli_watch(self) -> None:
        report = {"from": "a", "to": "b", "copilot_cli": self._report("1.0.117", {"latest": "1.0.118"})}
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            update_mod.print_report(report, json_output=True)
        payload = json.loads(buffer.getvalue())
        self.assertTrue(payload["copilot_cli"]["update_available"])
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            update_mod.print_report(report, json_output=False)
        self.assertIn("UPDATE AVAILABLE", buffer.getvalue())


if __name__ == "__main__":
    unittest.main()
