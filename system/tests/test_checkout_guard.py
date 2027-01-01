"""Bootstrap checkout guard: safe repair of a leftover branch.

The 2026-11-23 outage: a run left the shared checkout on an agent branch, the
bootstrap guard raised, and systemd restarted the daemon every five seconds
without ever reaching ``_verify_startup``'s self-heal. ``recover`` closes that
loop without discarding work.

Run with:  python3 -m unittest system.tests.test_checkout_guard -v
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import checkout_guard  # noqa: E402
from agentsctl.config import Settings  # noqa: E402


class CheckoutGuardTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / "agents"
        self.home.mkdir()
        self.settings = Settings(home=self.home, file_env={}, env={})

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _git(self, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", "-C", str(cwd or self.home), *args],
            capture_output=True,
            text=True,
            check=False,
        )

    def _commit(self, message: str, *, cwd: Path | None = None) -> None:
        self._git("-c", "user.email=t@t", "-c", "user.name=T", "commit", "-am", message, cwd=cwd)

    def _repo(self) -> None:
        self._git("init", "-b", "main")
        (self.home / "README").write_text("x", encoding="utf-8")
        self._git("add", "README")
        self._commit("init")

    def _branch(self) -> str:
        return self._git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()

    # -- recovery --------------------------------------------------------
    def test_clean_leftover_branch_is_switched_to_main(self) -> None:
        self._repo()
        self._git("checkout", "-b", "agent/generalist/leftover")

        report = checkout_guard.recover(self.settings)

        self.assertTrue(report["recovered"], report)
        self.assertEqual(self._branch(), "main")
        self.assertIn("checked out 'main'", " ".join(report["actions"]))
        # the branch itself survives
        self.assertIn(
            "agent/generalist/leftover",
            self._git("branch", "--list").stdout,
        )

    def test_uncommitted_code_blocks_recovery(self) -> None:
        self._repo()
        self._git("checkout", "-b", "agent/generalist/leftover")
        (self.home / "README").write_text("dirty", encoding="utf-8")

        report = checkout_guard.recover(self.settings)

        self.assertFalse(report["recovered"])
        self.assertIn("uncommitted code", report["reason"])
        self.assertEqual(self._branch(), "agent/generalist/leftover")

    def test_inbox_attachments_are_bookkeeping(self) -> None:
        self.assertTrue(
            checkout_guard.is_bookkeeping_path("inbox/attachments/msg_1/report.pdf")
        )
        self.assertFalse(checkout_guard.is_bookkeeping_path("system/config/org.json"))

    def test_log_files_are_bookkeeping(self) -> None:
        # 2026-12-11: empty replay_pid*.log files at the root were counted as
        # uncommitted code, blocking the bootstrap repair and the watchdog.
        for path in ("replay_pid20.log", "agents/ops/logs/run.log"):
            self.assertTrue(checkout_guard.is_bookkeeping_path(path), path)
        self.assertFalse(checkout_guard.is_bookkeeping_path("system/agentsctl/watchdog.py"))

    def test_root_artifacts_are_bookkeeping(self) -> None:
        # 2026-12-28: stray QA PNGs under a root-level artifacts/ directory
        # blocked recover() and crash-looped the supervisor.
        self.assertTrue(
            checkout_guard.is_bookkeeping_path(
                "artifacts/towerrpg-a5-step1/qa/hero_fighter-lod-side-by-side.png"
            )
        )
        self.assertTrue(checkout_guard.is_bookkeeping_path("artifacts/"))
        self.assertFalse(checkout_guard.is_bookkeeping_path("artifacts_notes.py"))

    def test_root_strays_reports_unexpected_root_output(self) -> None:
        self._repo()
        (self.home / "artifacts" / "qa").mkdir(parents=True)
        (self.home / "artifacts" / "qa" / "shot.png").write_text("x", encoding="utf-8")
        (self.home / "screenshots").mkdir()
        (self.home / "screenshots" / "shot.png").write_text("x", encoding="utf-8")
        (self.home / "stray.py").write_text("x", encoding="utf-8")
        (self.home / "runtime" / "logs").mkdir(parents=True)
        (self.home / "runtime" / "logs" / "x.log").write_text("x", encoding="utf-8")
        (self.home / "replay_pid5.log").write_text("", encoding="utf-8")

        self.assertEqual(
            checkout_guard.root_strays(self.home),
            ["artifacts/", "screenshots/", "stray.py"],
        )
        other = self.root / "not-a-repo"
        other.mkdir()
        self.assertIsNone(checkout_guard.root_strays(other))

    def test_bookkeeping_dirt_does_not_block_recovery(self) -> None:
        self._repo()
        (self.home / "agents" / "ops" / "memory").mkdir(parents=True)
        memory = self.home / "agents" / "ops" / "memory" / "facts.md"
        memory.write_text("one", encoding="utf-8")
        self._git("add", ".")
        self._commit("memory")
        self._git("checkout", "-b", "agent/ops/leftover")
        memory.write_text("two", encoding="utf-8")

        report = checkout_guard.recover(self.settings)

        self.assertTrue(report["recovered"], report)
        self.assertEqual(self._branch(), "main")

    def test_pre_shrink_snapshot_does_not_block_fast_forward(self) -> None:
        # The 2026-11-23 crashloop: two untracked org.json.pre-shrink-* files
        # made recover() refuse, so every systemd respawn died in bootstrap.
        origin = self.root / "origin.git"
        subprocess.run(
            ["git", "init", "--bare", "-b", "main", str(origin)],
            check=True, capture_output=True,
        )
        self._repo()
        self._git("remote", "add", "origin", str(origin))
        config = self.home / "system" / "config"
        config.mkdir(parents=True)
        (config / "keep.txt").write_text("k", encoding="utf-8")
        self._git("add", "system/config/keep.txt")
        self._commit("config dir")
        self._git("push", "-u", "origin", "main")
        (config / "org.json.pre-shrink-20261123T143239Z").write_text("{}", encoding="utf-8")

        other = self.root / "other"
        subprocess.run(["git", "clone", str(origin), str(other)], check=True, capture_output=True)
        (other / "new.txt").write_text("y", encoding="utf-8")
        self._git("add", "new.txt", cwd=other)
        self._git("-c", "user.email=t@t", "-c", "user.name=T", "commit", "-m", "upstream", cwd=other)
        self._git("push", "origin", "main", cwd=other)

        self.assertTrue(
            checkout_guard.is_bookkeeping_path(
                "system/config/org.json.pre-shrink-20261123T143239Z"
            )
        )
        self.assertFalse(checkout_guard.is_bookkeeping_path("system/config/org.json"))
        result = checkout_guard.recover(self.settings)
        self.assertTrue(result["recovered"], result)
        self.assertEqual(self._branch(), "main")

    def test_stray_root_log_does_not_block_fast_forward(self) -> None:
        # 2026-12-11: three empty replay_pid*.log files at the checkout root
        # were counted as uncommitted code, so recover() refused to
        # fast-forward and the watchdog escalated instead of healing.
        origin = self.root / "origin.git"
        subprocess.run(
            ["git", "init", "--bare", "-b", "main", str(origin)],
            check=True, capture_output=True,
        )
        self._repo()
        self._git("remote", "add", "origin", str(origin))
        self._git("push", "-u", "origin", "main")
        (self.home / "replay_pid20.log").write_text("", encoding="utf-8")

        other = self.root / "other"
        subprocess.run(["git", "clone", str(origin), str(other)], check=True, capture_output=True)
        (other / "new.txt").write_text("y", encoding="utf-8")
        self._git("add", "new.txt", cwd=other)
        self._git("-c", "user.email=t@t", "-c", "user.name=T", "commit", "-m", "upstream", cwd=other)
        self._git("push", "origin", "main", cwd=other)

        result = checkout_guard.recover(self.settings)

        self.assertTrue(result["recovered"], result)
        self.assertEqual(self._branch(), "main")
        self.assertTrue((self.home / "replay_pid20.log").exists())

    def test_stray_root_artifacts_do_not_block_fast_forward(self) -> None:
        # 2026-12-28: untracked artifacts/towerrpg-a5-step1/qa/*.png at the
        # checkout root made recover() refuse to fast-forward, so systemd
        # restarted the supervisor until StartLimitBurst and the watchdog
        # escalated without healing.
        origin = self.root / "origin.git"
        subprocess.run(
            ["git", "init", "--bare", "-b", "main", str(origin)],
            check=True, capture_output=True,
        )
        self._repo()
        (self.home / ".gitignore").write_text("/artifacts/\n", encoding="utf-8")
        self._git("add", ".gitignore")
        self._commit(".gitignore")
        self._git("remote", "add", "origin", str(origin))
        self._git("push", "-u", "origin", "main")
        qa = self.home / "artifacts" / "towerrpg-a5-step1" / "qa"
        qa.mkdir(parents=True)
        png = qa / "hero_fighter-lod-side-by-side.png"
        png.write_text("png", encoding="utf-8")

        other = self.root / "other"
        subprocess.run(["git", "clone", str(origin), str(other)], check=True, capture_output=True)
        (other / "new.txt").write_text("y", encoding="utf-8")
        self._git("add", "new.txt", cwd=other)
        self._git("-c", "user.email=t@t", "-c", "user.name=T", "commit", "-m", "upstream", cwd=other)
        self._git("push", "origin", "main", cwd=other)

        result = checkout_guard.recover(self.settings)

        self.assertTrue(result["recovered"], result)
        self.assertEqual(
            self._git("rev-parse", "HEAD").stdout, self._git("rev-parse", "origin/main").stdout
        )
        self.assertTrue(png.exists())

    def test_untracked_root_code_path_still_blocks_fast_forward(self) -> None:
        origin = self.root / "origin.git"
        subprocess.run(
            ["git", "init", "--bare", "-b", "main", str(origin)],
            check=True, capture_output=True,
        )
        self._repo()
        self._git("remote", "add", "origin", str(origin))
        self._git("push", "-u", "origin", "main")
        (self.home / "new_script.py").write_text("print('x')\n", encoding="utf-8")

        other = self.root / "other"
        subprocess.run(["git", "clone", str(origin), str(other)], check=True, capture_output=True)
        (other / "new.txt").write_text("y", encoding="utf-8")
        self._git("add", "new.txt", cwd=other)
        self._git("-c", "user.email=t@t", "-c", "user.name=T", "commit", "-m", "upstream", cwd=other)
        self._git("push", "origin", "main", cwd=other)

        result = checkout_guard.recover(self.settings)

        self.assertFalse(result["recovered"])
        self.assertIn("uncommitted code", result["reason"])
        self.assertIn("new_script.py", result["reason"])
        self.assertNotEqual(
            self._git("rev-parse", "HEAD").stdout, self._git("rev-parse", "origin/main").stdout
        )
        self.assertTrue((self.home / "new_script.py").exists())

    def test_merge_conflict_blocks_recovery(self) -> None:
        self._repo()
        self._git("checkout", "-b", "agent/ops/leftover")
        (self.home / "README").write_text("branch", encoding="utf-8")
        self._commit("branch")
        self._git("checkout", "main")
        (self.home / "README").write_text("main", encoding="utf-8")
        self._commit("main")
        self._git("checkout", "agent/ops/leftover")
        self._git("-c", "user.email=t@t", "-c", "user.name=T", "merge", "main")

        report = checkout_guard.recover(self.settings)

        self.assertFalse(report["recovered"])
        self.assertIn("merge conflict", report["reason"])
        self.assertEqual(self._branch(), "agent/ops/leftover")

    def test_main_behind_origin_is_fast_forwarded(self) -> None:
        origin = self.root / "origin.git"
        subprocess.run(["git", "init", "--bare", "-b", "main", str(origin)], check=True, capture_output=True)
        self._repo()
        self._git("remote", "add", "origin", str(origin))
        self._git("push", "-u", "origin", "main")

        other = self.root / "other"
        subprocess.run(["git", "clone", str(origin), str(other)], check=True, capture_output=True)
        (other / "README").write_text("newer", encoding="utf-8")
        self._git("-c", "user.email=t@t", "-c", "user.name=T", "commit", "-am", "upstream", cwd=other)
        self._git("push", "origin", "main", cwd=other)

        before = self._git("rev-parse", "--short", "HEAD").stdout.strip()
        report = checkout_guard.recover(self.settings)

        self.assertTrue(report["recovered"], report)
        self.assertEqual(
            self._git("rev-parse", "HEAD").stdout, self._git("rev-parse", "origin/main").stdout
        )
        self.assertIn("fast-forwarded main", " ".join(report["actions"]))
        self.assertNotEqual(self._git("rev-parse", "--short", "HEAD").stdout.strip(), before)

    def _registry_checkout(self, *, upstream_extra, upstream_projects):
        """Build a checkout one commit behind origin/main's registry."""
        origin = self.root / "origin.git"
        subprocess.run(
            ["git", "init", "--bare", "-b", "main", str(origin)],
            check=True, capture_output=True,
        )
        self._repo()
        config = self.home / "system" / "config"
        config.mkdir(parents=True)
        registry = config / "org.json"
        base = {"projects": {"agents": {}}, "workspace": {"extra_dirs": ["/projects"]}}
        registry.write_text(json.dumps(base), encoding="utf-8")
        self._git("add", ".")
        self._commit("registry")
        self._git("remote", "add", "origin", str(origin))
        self._git("push", "-u", "origin", "main")

        other = self.root / "other"
        subprocess.run(["git", "clone", str(origin), str(other)], check=True, capture_output=True)
        upstream = {
            "projects": {**base["projects"], **upstream_projects},
            "workspace": {"extra_dirs": upstream_extra},
        }
        (other / "system" / "config" / "org.json").write_text(json.dumps(upstream), encoding="utf-8")
        self._git(
            "-c", "user.email=t@t", "-c", "user.name=T", "commit", "-am", "upstream", cwd=other
        )
        self._git("push", "origin", "main", cwd=other)
        return registry, upstream

    def test_redundant_workspace_grant_does_not_block_fast_forward(self) -> None:
        # 2026-12-12: ``workspace add`` left a grant in the tracked registry,
        # the merged commit granted the same dir plus the project block, and
        # autostash could not re-apply the redundant half. The checkout stayed
        # behind main, so ``pr status --project delve`` said "unknown project".
        registry, upstream = self._registry_checkout(
            upstream_extra=["/projects", "/projects/delve"],
            upstream_projects={"delve": {"repo": "example-org/delve"}},
        )
        local = {
            "projects": {"agents": {}},
            "workspace": {"extra_dirs": ["/projects", "/projects/delve"]},
        }
        registry.write_text(json.dumps(local), encoding="utf-8")

        report = checkout_guard.recover(self.settings)

        self.assertTrue(report["recovered"], report)
        self.assertEqual(
            self._git("rev-parse", "HEAD").stdout, self._git("rev-parse", "origin/main").stdout
        )
        self.assertEqual(json.loads(registry.read_text(encoding="utf-8")), upstream)
        self.assertIn("redundant", " ".join(report["actions"]))
        self.assertEqual(self._git("status", "--porcelain").stdout.strip(), "")

    def test_relative_upstream_grant_matches_absolute_workspace_add(self) -> None:
        # ``workspace add`` writes the resolved absolute path; committed grants
        # are site-neutral relative entries. Both name the same directory, so
        # the dirty edit holds no work and must not block the fast-forward.
        relative = "../outside-grant"
        absolute = str((self.home / relative).resolve())
        registry, upstream = self._registry_checkout(
            upstream_extra=["/projects", relative],
            upstream_projects={},
        )
        local = {
            "projects": {"agents": {}},
            "workspace": {"extra_dirs": ["/projects", absolute]},
        }
        registry.write_text(json.dumps(local), encoding="utf-8")

        report = checkout_guard.recover(self.settings)

        self.assertTrue(report["recovered"], report)
        self.assertEqual(json.loads(registry.read_text(encoding="utf-8")), upstream)
        self.assertEqual(self._git("status", "--porcelain").stdout.strip(), "")

    def test_unmerged_workspace_grant_still_blocks_fast_forward(self) -> None:
        registry, _ = self._registry_checkout(
            upstream_extra=["/projects", "/projects/delve"],
            upstream_projects={"delve": {"repo": "example-org/delve"}},
        )
        local = {
            "projects": {"agents": {}},
            "workspace": {"extra_dirs": ["/projects", "/projects/scratch"]},
        }
        registry.write_text(json.dumps(local), encoding="utf-8")

        report = checkout_guard.recover(self.settings)

        self.assertFalse(report["recovered"])
        self.assertIn("uncommitted code", report["reason"])
        self.assertIn("/projects/scratch", registry.read_text(encoding="utf-8"))
        self.assertNotEqual(
            self._git("rev-parse", "HEAD").stdout, self._git("rev-parse", "origin/main").stdout
        )

    def test_local_registry_project_edit_still_blocks_fast_forward(self) -> None:
        registry, _ = self._registry_checkout(
            upstream_extra=["/projects"],
            upstream_projects={"delve": {"repo": "example-org/delve"}},
        )
        local = {
            "projects": {"agents": {"lead": "pm"}},
            "workspace": {"extra_dirs": ["/projects"]},
        }
        registry.write_text(json.dumps(local), encoding="utf-8")

        report = checkout_guard.recover(self.settings)

        self.assertFalse(report["recovered"])
        self.assertIn("uncommitted code", report["reason"])
        self.assertEqual(json.loads(registry.read_text(encoding="utf-8")), local)

    def test_bookkeeping_edit_overlapping_upstream_is_autostashed(self) -> None:
        # The 2026-11-24 crashloop: org/SELF-IMPROVEMENT.md was dirty locally
        # (SI-081 flipped to in_progress) and PR #568 edited the same file, so
        # a plain `git merge --ff-only` aborted and systemd restarted for six
        # hours. recover() must carry the local edit across the fast-forward.
        origin = self.root / "origin.git"
        subprocess.run(
            ["git", "init", "--bare", "-b", "main", str(origin)],
            check=True, capture_output=True,
        )
        self._repo()
        self._git("remote", "add", "origin", str(origin))
        doc = self.home / "org" / "SELF-IMPROVEMENT.md"
        doc.parent.mkdir(parents=True)
        doc.write_text("row-1\nrow-2\nrow-3\n", encoding="utf-8")
        self._git("add", ".")
        self._commit("backlog")
        self._git("push", "-u", "origin", "main")

        other = self.root / "other"
        subprocess.run(["git", "clone", str(origin), str(other)], check=True, capture_output=True)
        (other / "org" / "SELF-IMPROVEMENT.md").write_text(
            "row-1-upstream\nrow-2\nrow-3\n", encoding="utf-8"
        )
        self._git("-c", "user.email=t@t", "-c", "user.name=T", "commit", "-am", "upstream", cwd=other)
        self._git("push", "origin", "main", cwd=other)

        # Local edit on a different line, exactly the backlog-flip shape.
        doc.write_text("row-1\nrow-2\nrow-3-local\n", encoding="utf-8")

        report = checkout_guard.recover(self.settings)

        self.assertTrue(report["recovered"], report)
        self.assertEqual(
            self._git("rev-parse", "HEAD").stdout, self._git("rev-parse", "origin/main").stdout
        )
        self.assertEqual(
            doc.read_text(encoding="utf-8"), "row-1-upstream\nrow-2\nrow-3-local\n"
        )
        self.assertIn("re-applied", " ".join(report["actions"]))

    def test_local_main_commits_block_fast_forward(self) -> None:
        origin = self.root / "origin.git"
        subprocess.run(["git", "init", "--bare", "-b", "main", str(origin)], check=True, capture_output=True)
        self._repo()
        self._git("remote", "add", "origin", str(origin))
        self._git("push", "-u", "origin", "main")
        (self.home / "README").write_text("local", encoding="utf-8")
        self._commit("local")

        other = self.root / "other"
        subprocess.run(["git", "clone", str(origin), str(other)], check=True, capture_output=True)
        (other / "README").write_text("upstream", encoding="utf-8")
        self._git("-c", "user.email=t@t", "-c", "user.name=T", "commit", "-am", "upstream", cwd=other)
        self._git("push", "origin", "main", cwd=other)

        report = checkout_guard.recover(self.settings)

        self.assertFalse(report["recovered"])
        self.assertIn("reconcile manually", report["reason"])
        self.assertEqual(self._branch(), "main")

    def test_repair_can_be_disabled(self) -> None:
        self._repo()
        self._git("checkout", "-b", "agent/ops/leftover")
        settings = Settings(
            home=self.home, file_env={}, env={"AGENTS_BOOTSTRAP_CHECKOUT_REPAIR": "0"}
        )

        report = checkout_guard.recover(settings)

        self.assertFalse(report["recovered"])
        self.assertIn("disabled", report["reason"])
        self.assertEqual(self._branch(), "agent/ops/leftover")


if __name__ == "__main__":
    unittest.main()
