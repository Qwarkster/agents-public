"""Tests for the 2026-12-19 worktree lifecycle and shared build cache."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import cleanup, db, runner, scheduler, worktree  # noqa: E402
from agentsctl.config import AgentConfig, Org, ProjectConfig, Settings  # noqa: E402
from agentsctl.worktree_lifecycle import (  # noqa: E402
    JOB_NAME,
    STALE_CACHE_HOURS,
    prune_stale_build_caches,
    run as lifecycle_run,
)


class LifecycleMixin:
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "home"
        self.home.mkdir()
        self.repo = Path(self._tmp.name) / "repo"
        self.repo.mkdir()
        for command in (
            ["git", "init", "-b", "main"],
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "--allow-empty", "-m", "init"],
        ):
            completed = subprocess.run(command, cwd=self.repo, capture_output=True, text=True)
            self.assertEqual(completed.returncode, 0, completed.stderr)
        (self.repo / ".gitignore").write_text("/target/\n", encoding="utf-8")
        self._commit("add gitignore")
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.agent = AgentConfig(name="ops", role="Org infrastructure engineer")
        self.org = Org(
            agents={"ops": self.agent},
            projects={},
            schedules=[],
            defaults={},
            source=self.home / "system" / "config" / "org.json",
        )
        self._attempt = 0

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def _commit(self, message: str) -> None:
        for command in (
            ["git", "add", "-A"],
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-m", message],
        ):
            subprocess.run(command, cwd=self.repo, capture_output=True, text=True, check=True)

    def _worktree(self, branch: str, *, unmerged: bool = False) -> Path:
        self._attempt += 1
        path = Path(self._tmp.name) / "wts" / f"{self._attempt}-{branch.replace('/', '-')}"
        path.parent.mkdir(parents=True, exist_ok=True)
        completed = subprocess.run(
            ["git", "-C", str(self.repo), "worktree", "add", "-b", branch, str(path)],
            capture_output=True,
            text=True,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        if unmerged:
            (path / "work.txt").write_text("unmerged\n", encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=path, capture_output=True, text=True)
            subprocess.run(
                ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-m", "work"],
                cwd=path, capture_output=True, text=True, check=True,
            )
        return path

    def _message(
        self,
        mid: str,
        state: str,
        path: Path,
        branch: str,
        *,
        minutes_ago: int = 120,
        running: bool = False,
    ) -> None:
        stamp = db.iso(db.utcnow() - timedelta(minutes=minutes_ago))
        self.conn.execute(
            "INSERT INTO messages(id, root_id, recipient, sender, type, subject, body, state,"
            " project, worktree, branch, created_at, updated_at, completed_at, refs_json)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                mid, mid, "ops", "main", "task", "s", "", state, "delve",
                str(path), branch, stamp, stamp, stamp, "{}",
            ),
        )
        if running:
            self.conn.execute(
                "INSERT INTO runs(id, message_id, agent, status, started_at)"
                " VALUES (?,?,?,'running',?)",
                (f"run_{mid}", mid, "ops", stamp),
            )
        self.conn.commit()

class WorktreeLifecycleTests(LifecycleMixin, unittest.TestCase):
    def test_clean_done_worktree_is_queued_and_landed_branch_gets_tip(self) -> None:
        path = self._worktree("agent/ops/clean")
        self._message("msg-clean", "done", path, "agent/ops/clean")
        with mock.patch.object(worktree, "gh_pr_for", return_value={}):
            report = worktree.sweep_completed(self.conn, self.settings, self.org)
        self.assertEqual(report["queued"], 1)
        (item,) = cleanup.pending(self.settings)
        self.assertEqual(item["path"], str(path))
        self.assertTrue(item["delete_branch"])
        self.assertTrue(item["expect_tip"])
        self.assertEqual(item["message_id"], "msg-clean")
        # The message mapping is cleared so the sweep does not re-queue it.
        row = self.conn.execute(
            "SELECT worktree, branch FROM messages WHERE id = 'msg-clean'"
        ).fetchone()
        self.assertIsNone(row["worktree"])
        self.assertIsNone(row["branch"])

        drained = cleanup.drain(self.settings, self.conn)
        self.assertEqual(drained["done"], 1)
        self.assertFalse(path.exists())
        self.assertFalse(worktree.branch_exists(self.repo, "agent/ops/clean"))

    def test_unmerged_branch_is_kept(self) -> None:
        path = self._worktree("agent/ops/unmerged", unmerged=True)
        self._message("msg-unmerged", "done", path, "agent/ops/unmerged")
        with mock.patch.object(worktree, "gh_pr_for", return_value={}):
            report = worktree.sweep_completed(self.conn, self.settings, self.org)
        self.assertEqual(report["queued"], 1)
        (item,) = cleanup.pending(self.settings)
        self.assertFalse(item["delete_branch"])
        self.assertIsNone(item["expect_tip"])

    def test_active_and_recent_worktrees_are_skipped(self) -> None:
        active = self._worktree("agent/ops/active")
        self._message("msg-active", "running", active, "agent/ops/active")
        recent = self._worktree("agent/ops/recent")
        self._message("msg-recent", "done", recent, "agent/ops/recent", minutes_ago=1)
        report = worktree.sweep_completed(self.conn, self.settings, self.org)
        self.assertEqual(report["queued"], 0)
        self.assertEqual(report["live_skipped"], 1)
        self.assertEqual(report["lingered"], 1)
        self.assertEqual(cleanup.pending(self.settings), [])

    def test_running_run_keeps_a_done_message_tree_live(self) -> None:
        path = self._worktree("agent/ops/retry")
        self._message("msg-retry", "done", path, "agent/ops/retry", running=True)
        report = worktree.sweep_completed(self.conn, self.settings, self.org)
        self.assertEqual(report["queued"], 0)
        self.assertEqual(report["live_skipped"], 1)

    def test_cleanup_drain_defers_while_an_unrelated_run_is_active(self) -> None:
        path = self._worktree("agent/ops/queued")
        self._message("msg-queued", "done", path, "agent/ops/queued")
        with mock.patch.object(worktree, "gh_pr_for", return_value={}):
            report = worktree.sweep_completed(self.conn, self.settings, self.org)
        self.assertEqual(report["queued"], 1)

        other = self._worktree("agent/ops/busy")
        self._message("msg-busy", "running", other, "agent/ops/busy", running=True)

        deferred = cleanup.drain(self.settings, self.conn)
        self.assertEqual(deferred["processed"], 0)
        self.assertEqual(deferred["deferred_active_runs"], 1)
        self.assertTrue(path.exists())
        self.assertEqual(len(cleanup.pending(self.settings)), 1)

        self.conn.execute(
            "UPDATE runs SET status = 'completed', ended_at = ? WHERE id = 'run_msg-busy'",
            (db.iso(),),
        )
        self.conn.commit()
        drained = cleanup.drain(self.settings, self.conn)
        self.assertEqual(drained["done"], 1)
        self.assertFalse(path.exists())
        self.assertEqual(cleanup.pending(self.settings), [])

    def test_supervisor_drain_defers_until_runs_finish(self) -> None:
        from agentsctl.supervisor import Supervisor

        path = self._worktree("agent/ops/sup-queued")
        self._message("msg-sup-queued", "done", path, "agent/ops/sup-queued")
        with mock.patch.object(worktree, "gh_pr_for", return_value={}):
            worktree.sweep_completed(self.conn, self.settings, self.org)

        other = self._worktree("agent/ops/sup-busy")
        self._message("msg-sup-busy", "running", other, "agent/ops/sup-busy", running=True)
        supervisor = Supervisor.__new__(Supervisor)
        supervisor.settings = self.settings
        supervisor._worktree_drain_at = 0.0
        supervisor._active = 0
        self.assertIsNone(supervisor._drain_worktree_requests(self.conn))
        self.assertTrue(path.exists())

        self.conn.execute(
            "UPDATE runs SET status = 'completed', ended_at = ? WHERE id = 'run_msg-sup-busy'",
            (db.iso(),),
        )
        self.conn.commit()
        report = supervisor._drain_worktree_requests(self.conn)
        self.assertIsNotNone(report)
        self.assertEqual(report["done"], 1)
        self.assertFalse(path.exists())

    def test_dirty_worktree_keeps_changes_but_purges_build_output(self) -> None:
        path = self._worktree("agent/ops/dirty")
        target = path / "target" / "debug"
        target.mkdir(parents=True)
        (target / "big.bin").write_bytes(b"0" * 4096)
        (path / "scratch.txt").write_text("uncommitted work\n", encoding="utf-8")
        self._message("msg-dirty", "done", path, "agent/ops/dirty")
        report = worktree.sweep_completed(self.conn, self.settings, self.org)
        self.assertEqual(report["dirty_kept"], 1)
        self.assertEqual(report["purged"], 1)
        self.assertEqual(report["purged_bytes"], 4096)
        self.assertEqual(report["queued"], 0)
        self.assertTrue(path.exists())
        self.assertFalse((path / "target").exists())
        self.assertEqual((path / "scratch.txt").read_text(encoding="utf-8"), "uncommitted work\n")
        self.assertEqual(cleanup.pending(self.settings), [])

    def test_dirty_worktree_is_queued_with_patch_permission_when_enabled(self) -> None:
        path = self._worktree("agent/ops/dirty-ok")
        (path / "scratch.txt").write_text("uncommitted work\n", encoding="utf-8")
        self._message("msg-dirty-ok", "done", path, "agent/ops/dirty-ok")
        with mock.patch.object(worktree, "gh_pr_for", return_value={}):
            report = worktree.sweep_completed(
                self.conn, self.settings, self.org, discard_dirty=True
            )
        self.assertEqual(report["queued"], 1)
        (item,) = cleanup.pending(self.settings)
        self.assertTrue(item["discard_dirty"])

    def test_lifecycle_job_purges_and_queues(self) -> None:
        path = self._worktree("agent/ops/job")
        target = path / "target"
        target.mkdir(parents=True)
        (target / "x.bin").write_bytes(b"x" * 2048)
        self._message("msg-job", "done", path, "agent/ops/job")
        with mock.patch.object(worktree, "gh_pr_for", return_value={}):
            summary = lifecycle_run(self.conn, self.org, self.settings)
        self.assertEqual(summary["job"], JOB_NAME)
        self.assertEqual(summary["purged"], 1)
        self.assertEqual(summary["purged_bytes"], 2048)
        self.assertEqual(summary["queued"], 1)
        self.assertFalse(target.exists())


class RunEndHookTests(LifecycleMixin, unittest.TestCase):
    """The run.end hook reclaims immediately, without waiting for the sweep."""

    def test_run_end_hook_purges_build_output_and_queues_removal(self) -> None:
        import json

        path = self._worktree("agent/ops/hook")
        target = path / "target"
        target.mkdir(parents=True)
        (target / "big.bin").write_bytes(b"x" * 1024)
        self._message("msg-hook", "done", path, "agent/ops/hook")
        hook = Path(__file__).resolve().parents[1] / "hooks" / "worktree-reclaim.py"
        payload = {"event": "run.end", "run_id": "run_hook", "message_id": "msg-hook"}
        with mock.patch.object(worktree, "gh_pr_for", return_value={}):
            completed = subprocess.run(
                [sys.executable, str(hook)],
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                env={**os.environ, "AGENTS_HOME": str(self.home)},
                timeout=60,
            )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertFalse(target.exists())
        (item,) = cleanup.pending(self.settings)
        self.assertEqual(item["path"], str(path))
        self.assertEqual(item["message_id"], "msg-hook")
        row = self.conn.execute(
            "SELECT worktree FROM messages WHERE id = 'msg-hook'"
        ).fetchone()
        self.assertIsNone(row["worktree"])

    def test_run_end_hook_leaves_active_worktree_alone(self) -> None:
        import json

        path = self._worktree("agent/ops/hook-live")
        target = path / "target"
        target.mkdir(parents=True)
        (target / "keep.bin").write_bytes(b"x" * 1024)
        self._message("msg-hook-live", "running", path, "agent/ops/hook-live")
        hook = Path(__file__).resolve().parents[1] / "hooks" / "worktree-reclaim.py"
        payload = {"event": "run.end", "run_id": "run_live", "message_id": "msg-hook-live"}
        completed = subprocess.run(
            [sys.executable, str(hook)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env={**os.environ, "AGENTS_HOME": str(self.home)},
            timeout=60,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertTrue(target.exists())
        self.assertEqual(cleanup.pending(self.settings), [])


class LifecycleScheduleTests(LifecycleMixin, unittest.TestCase):
    """The 30m job backstops a missed run.end hook without spending a model run."""

    def test_scheduler_runs_lifecycle_job_without_a_message(self) -> None:
        path = self._worktree("agent/ops/sched")
        target = path / "target"
        target.mkdir(parents=True)
        (target / "x.bin").write_bytes(b"x" * 4096)
        self._message("msg-sched", "done", path, "agent/ops/sched")
        spec = {
            "id": "sched_worktree_lifecycle",
            "job": JOB_NAME,
            "agent": "ops",
            "every": "30m",
            "enabled": True,
            "priority": "low",
        }
        self.conn.execute(
            "INSERT INTO schedules(id, agent, spec_json, next_run, enabled, updated_at)"
            " VALUES (?,?,?,?,1,?)",
            (
                spec["id"], "ops", db.dumps(spec),
                db.iso(db.utcnow() - timedelta(minutes=1)), db.iso(),
            ),
        )
        self.conn.commit()
        self.org.schedules = [spec]
        with mock.patch.object(worktree, "gh_pr_for", return_value={}):
            fired = scheduler.fire_due(self.conn, self.org, self.settings)
        self.assertEqual(fired, [])
        self.assertFalse(target.exists())
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 1)
        row = self.conn.execute(
            "SELECT COUNT(*) FROM audit WHERE action = 'worktree.lifecycle.sweep'"
        ).fetchone()
        self.assertEqual(row[0], 1)


class PrivateCloneLifecycleTests(unittest.TestCase):
    """Private clones under agents/<agent>/worktrees are swept from audit rows."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "home"
        self.home.mkdir()
        self.repo = self.home
        for command in (
            ["git", "init", "-b", "main"],
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "--allow-empty", "-m", "init"],
        ):
            completed = subprocess.run(command, cwd=self.repo, capture_output=True, text=True)
            self.assertEqual(completed.returncode, 0, completed.stderr)
        (self.repo / ".gitignore").write_text("/target/\n", encoding="utf-8")
        for command in (
            ["git", "add", "-A"],
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-m", "gitignore"],
        ):
            subprocess.run(command, cwd=self.repo, capture_output=True, text=True, check=True)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.org = Org(
            agents={"ops": AgentConfig(name="ops", role="Org infrastructure engineer")},
            projects={},
            schedules=[],
            defaults={},
            source=self.home / "system" / "config" / "org.json",
        )

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def _private_clone(self, task: str, *, unmerged: bool = False) -> tuple[Path, str]:
        path = worktree.private_path(self.settings, "ops", task)
        path.parent.mkdir(parents=True, exist_ok=True)
        branch = f"agent/ops/{task}"
        completed = subprocess.run(
            ["git", "clone", "--no-hardlinks", "--single-branch", "-b", "main", str(self.repo), str(path)],
            capture_output=True,
            text=True,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        completed = subprocess.run(
            ["git", "-C", str(path), "checkout", "-b", branch],
            capture_output=True,
            text=True,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        if unmerged:
            (path / "work.txt").write_text("unmerged\n", encoding="utf-8")
            for command in (
                ["git", "-C", str(path), "add", "-A"],
                [
                    "git", "-C", str(path), "-c", "user.name=t", "-c", "user.email=t@example.com",
                    "commit", "-m", "unmerged work",
                ],
            ):
                subprocess.run(command, capture_output=True, text=True, check=True)
        return path, branch

    def _private_message(
        self,
        mid: str,
        state: str,
        path: Path,
        branch: str,
        *,
        minutes_ago: int = 120,
        running: bool = False,
    ) -> None:
        stamp = db.iso(db.utcnow() - timedelta(minutes=minutes_ago))
        refs = {"private_worktree": str(path), "private_worktree_branch": branch}
        self.conn.execute(
            "INSERT INTO messages(id, root_id, recipient, sender, type, subject, body, state,"
            " project, worktree, branch, created_at, updated_at, completed_at, refs_json)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                mid, mid, "ops", "main", "task", "s", "", state, "agents",
                None, None, stamp, stamp, stamp, db.dumps(refs),
            ),
        )
        if running:
            self.conn.execute(
                "INSERT INTO runs(id, message_id, agent, status, started_at)"
                " VALUES (?,?,?,'running',?)",
                (f"run_{mid}", mid, "ops", stamp),
            )
        db.audit(
            self.conn,
            "ops",
            "worktree.private",
            f"run_{mid}",
            {"path": str(path), "branch": branch, "message_id": mid},
        )
        self.conn.commit()

    def test_private_clone_is_purged_queued_and_removed(self) -> None:
        path, branch = self._private_clone("clean")
        target = path / "target" / "debug"
        target.mkdir(parents=True)
        (target / "big.bin").write_bytes(b"x" * 2048)
        self._private_message("msg-priv-clean", "done", path, branch)

        report = worktree.sweep_completed(self.conn, self.settings, self.org)

        self.assertEqual(report["considered"], 1)
        self.assertEqual(report["purged"], 1)
        self.assertEqual(report["purged_bytes"], 2048)
        self.assertEqual(report["queued"], 1)
        (item,) = cleanup.pending(self.settings)
        self.assertEqual(item["path"], str(path))
        self.assertEqual(item["repo"], str(self.repo))
        self.assertTrue(item["delete_branch"])
        self.assertTrue(item["expect_tip"])

        drained = cleanup.drain(self.settings, self.conn)

        self.assertEqual(drained["done"], 1)
        self.assertFalse(path.exists())

    def test_dirty_private_clone_keeps_changes_but_purges_build_output(self) -> None:
        path, branch = self._private_clone("dirty")
        target = path / "target"
        target.mkdir(parents=True)
        (target / "x.bin").write_bytes(b"x" * 1024)
        (path / "scratch.txt").write_text("uncommitted work\n", encoding="utf-8")
        self._private_message("msg-priv-dirty", "done", path, branch)

        summary = lifecycle_run(self.conn, self.org, self.settings)

        self.assertEqual(summary["dirty_kept"], 1)
        self.assertEqual(summary["purged"], 1)
        self.assertEqual(summary["purged_bytes"], 1024)
        self.assertEqual(summary["queued"], 0)
        self.assertTrue(path.exists())
        self.assertFalse(target.exists())
        self.assertEqual((path / "scratch.txt").read_text(encoding="utf-8"), "uncommitted work\n")

    def test_dirty_private_clone_is_queued_with_patch_permission_when_enabled(self) -> None:
        path, branch = self._private_clone("dirty-ok")
        (path / "scratch.txt").write_text("uncommitted work\n", encoding="utf-8")
        self._private_message("msg-priv-dirty-ok", "done", path, branch)

        report = worktree.sweep_completed(
            self.conn, self.settings, self.org, discard_dirty=True
        )

        self.assertEqual(report["queued"], 1)
        (item,) = cleanup.pending(self.settings)
        self.assertTrue(item["discard_dirty"])
        drained = cleanup.drain(self.settings, self.conn)
        self.assertEqual(drained["done"], 1)
        self.assertFalse(path.exists())
        finished = [entry for entry in cleanup.load(self.settings) if entry["status"] == "done"]
        self.assertEqual(len(finished), 1)
        self.assertTrue(Path(finished[0]["patch"]).exists())

    def test_running_run_keeps_private_clone_live(self) -> None:
        path, branch = self._private_clone("live")
        target = path / "target"
        target.mkdir(parents=True)
        (target / "keep.bin").write_bytes(b"x" * 512)
        self._private_message("msg-priv-live", "done", path, branch, running=True)

        report = worktree.sweep_completed(self.conn, self.settings, self.org)

        self.assertEqual(report["considered"], 0)
        self.assertEqual(report["live_skipped"], 1)
        self.assertEqual(cleanup.pending(self.settings), [])
        self.assertTrue(path.exists())
        self.assertTrue(target.exists())

    def test_clean_private_clone_with_unlanded_branch_is_kept(self) -> None:
        path, branch = self._private_clone("unlanded", unmerged=True)
        self._private_message("msg-priv-unlanded", "done", path, branch)

        with mock.patch.object(worktree, "gh_pr_for", return_value={}):
            report = worktree.sweep_completed(self.conn, self.settings, self.org)

        self.assertEqual(report["unlanded_kept"], 1)
        self.assertEqual(report["queued"], 0)
        self.assertEqual(cleanup.pending(self.settings), [])
        self.assertTrue(path.exists())

    def test_cleanup_resolves_relative_clone_path_and_preserves_branch(self) -> None:
        path, branch = self._private_clone("relative")
        relative = path.relative_to(self.repo)
        item = cleanup.request(
            self.settings,
            relative,
            repo=self.repo,
            branch=branch,
            delete_branch=False,
            by="ops",
        )

        result = cleanup.apply_one(self.settings, item, conn=self.conn)

        self.assertEqual(result["status"], "done", result["detail"])
        self.assertFalse(path.exists())
        self.assertTrue(worktree.branch_exists(self.repo, branch))


class StaleBuildCacheTests(LifecycleMixin, unittest.TestCase):
    """Idle per-ticket target dirs beside the shared cache are retired."""

    def _cache_dir(self, name: str, *, age_hours: int, marker: bool = True) -> Path:
        path = self.home / ".cache" / name
        (path / "debug").mkdir(parents=True)
        artifact = path / "debug" / "artifact"
        artifact.write_bytes(b"x" * 1024)
        entries = [artifact, path / "debug", path]
        if marker:
            tag = path / "CACHEDIR.TAG"
            tag.write_text("Signature: 8a477f597d28d172789f06886806bc55\n", encoding="utf-8")
            entries.append(tag)
        old = (db.utcnow() - timedelta(hours=age_hours)).timestamp()
        for entry in entries:
            os.utime(entry, (old, old))
        return path

    def _delve_org(self, active: Path) -> None:
        self.org.projects = {
            "delve": ProjectConfig(
                slug="delve", build_cache={"dir": str(active), "env": {}}
            )
        }

    def test_stale_sibling_targets_are_pruned_and_shared_cache_kept(self) -> None:
        active = self._cache_dir("delve-target", age_hours=500)
        stale = self._cache_dir("delve-ui-target", age_hours=400)
        recent = self._cache_dir("delve-s6-target", age_hours=1)
        untagged = self._cache_dir("delve-sysroot-target", age_hours=400, marker=False)
        other = self._cache_dir("other-ui-target", age_hours=400)
        self._delve_org(active)

        preview = prune_stale_build_caches(self.org, stale_hours=STALE_CACHE_HOURS, dry_run=True)
        self.assertEqual([item["path"] for item in preview["removed"]], [str(stale)])
        self.assertGreater(preview["reclaimed_bytes"], 0)
        self.assertTrue(stale.exists())

        result = prune_stale_build_caches(self.org, stale_hours=STALE_CACHE_HOURS)
        self.assertEqual([item["path"] for item in result["removed"]], [str(stale)])
        self.assertEqual(result["checked"], 2)
        self.assertEqual(result["kept"], 1)
        self.assertFalse(stale.exists())
        self.assertTrue(active.exists())
        self.assertTrue(recent.exists())
        self.assertTrue(untagged.exists())
        self.assertTrue(other.exists())

    def test_lifecycle_job_prunes_stale_build_caches(self) -> None:
        active = self._cache_dir("delve-target", age_hours=500)
        stale = self._cache_dir("delve-review-target", age_hours=200)
        self._delve_org(active)
        settings = Settings(
            home=self.home,
            file_env={},
            env={"AGENTS_BUILD_CACHE_STALE_HOURS": "168"},
        )

        summary = lifecycle_run(self.conn, self.org, settings)

        self.assertEqual(summary["stale_caches_removed"], 1)
        self.assertGreater(summary["stale_cache_bytes"], 0)
        self.assertFalse(stale.exists())
        self.assertTrue(active.exists())


class GitIdentityTests(LifecycleMixin, unittest.TestCase):
    """WI-4c: project worktree setup sets a repo-local identity when unset."""

    def setUp(self) -> None:
        super().setUp()
        injected = {
            key: os.environ.pop(key)
            for key in list(os.environ)
            if key.startswith(("GIT_CONFIG_", "GIT_AUTHOR_", "GIT_COMMITTER_"))
        }
        self.addCleanup(os.environ.update, injected)

    def _config(self, path: Path, key: str) -> str:
        return subprocess.run(
            ["git", "-C", str(path), "config", "--local", "--get", key],
            capture_output=True,
            text=True,
        ).stdout.strip()

    def test_worktree_setup_sets_identity_when_unset(self) -> None:
        project = ProjectConfig(slug="demo", repo="example/demo", path=str(self.repo))
        info = worktree.ensure(self.settings, project, "ops", {"id": "msg_identity"})
        self.assertIsNotNone(info)
        self.assertEqual("agentsctl", self._config(info.path, "user.name"))
        self.assertEqual("agentsctl@localhost", self._config(info.path, "user.email"))

    def test_worktree_setup_preserves_existing_identity(self) -> None:
        for key, value in (("user.name", "Existing Name"), ("user.email", "existing@example.com")):
            subprocess.run(
                ["git", "-C", str(self.repo), "config", "--local", key, value],
                capture_output=True,
                check=True,
            )
        project = ProjectConfig(slug="demo", repo="example/demo", path=str(self.repo))
        info = worktree.ensure(self.settings, project, "ops", {"id": "msg_existing"})
        self.assertIsNotNone(info)
        self.assertEqual("Existing Name", self._config(info.path, "user.name"))
        self.assertEqual("existing@example.com", self._config(info.path, "user.email"))

    def test_private_worktree_sets_identity_when_unset(self) -> None:
        settings = Settings(home=self.repo, file_env={}, env={})
        info = worktree.private(settings, "ops", "identity-task", base="main")
        self.assertEqual("agentsctl", self._config(info.path, "user.name"))
        self.assertEqual("agentsctl@localhost", self._config(info.path, "user.email"))


class BuildCacheEnvTests(unittest.TestCase):
    def test_project_build_env_sets_target_dir_and_sysroot(self) -> None:
        project = ProjectConfig(
            slug="delve",
            build_cache={
                "dir": "/home/user/.cache/delve-target",
                "env": {"C_INCLUDE_PATH": "/x/include", "LIBRARY_PATH": "/x/lib"},
            },
        )
        env = runner.project_build_env(project)
        self.assertEqual(env["CARGO_TARGET_DIR"], "/home/user/.cache/delve-target")
        self.assertEqual(env["C_INCLUDE_PATH"], "/x/include")
        self.assertEqual(env["LIBRARY_PATH"], "/x/lib")

    def test_project_build_env_expands_tilde_in_env_paths(self) -> None:
        project = ProjectConfig(
            slug="delve",
            build_cache={
                "dir": "~/.cache/delve-target",
                "env": {"C_INCLUDE_PATH": "~/.cache/a/include:~/.cache/b/include"},
            },
        )
        with mock.patch.dict(os.environ, {"HOME": "/home/tester"}):
            env = runner.project_build_env(project)
        self.assertEqual(env["CARGO_TARGET_DIR"], "/home/tester/.cache/delve-target")
        self.assertEqual(
            env["C_INCLUDE_PATH"], "/home/tester/.cache/a/include:/home/tester/.cache/b/include"
        )

    def test_project_build_env_absent_is_empty(self) -> None:
        self.assertEqual(runner.project_build_env(None), {})
        self.assertEqual(runner.project_build_env(ProjectConfig(slug="x")), {})

    def test_run_env_adds_project_build_env_without_overriding_run_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            settings = Settings(home=home, file_env={}, env={})
            agent = AgentConfig(name="ops", role="r")
            project = ProjectConfig(
                slug="delve",
                build_cache={"dir": "/tmp/delve-target", "env": {"LIBRARY_PATH": "/x/lib"}},
            )
            env = runner.run_env(settings, agent, home, project=project)
            self.assertEqual(env["CARGO_TARGET_DIR"], "/tmp/delve-target")
            self.assertEqual(env["LIBRARY_PATH"], "/x/lib")
            # An explicitly exported variable wins over the config default.
            with mock.patch.dict(os.environ, {"CARGO_TARGET_DIR": "/custom/target"}):
                env = runner.run_env(settings, agent, home, project=project)
            self.assertEqual(env["CARGO_TARGET_DIR"], "/custom/target")


if __name__ == "__main__":
    unittest.main()
