"""Per-agent worktree cap and dry-run sweep report (Track 1 deliverable 4).

Run with:  python3 -m unittest system.tests.test_worktree_cap_report -v
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import backlog, cli, db, gc, worktree  # noqa: E402
from agentsctl.config import Org, Settings  # noqa: E402


class WorktreeCapReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.repo = self.root / "home"
        self.repo.mkdir()
        for command in (
            ["git", "init", "-b", "main"],
            [
                "git",
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@example.com",
                "commit",
                "--allow-empty",
                "-m",
                "init",
            ],
        ):
            completed = subprocess.run(
                command, cwd=self.repo, capture_output=True, text=True
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
        self.settings = Settings(home=self.repo, file_env={}, env={})

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write_org_config(self, extra: dict | None = None) -> None:
        path = self.repo / "system" / "config" / "org.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "agents": {"ops": {"role": "Org infrastructure engineer"}, "pm": {"role": "PM"}},
            "projects": {},
            "schedules": [],
        }
        if extra:
            data.update(extra)
        path.write_text(json.dumps(data), encoding="utf-8")

    def _git(self, cwd: Path, *args: str, days: int | None = None) -> str:
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.com",
        }
        if days is not None:
            stamp = f"@{int(time.time()) - days * 86400} +0000"
            env["GIT_AUTHOR_DATE"] = stamp
            env["GIT_COMMITTER_DATE"] = stamp
        completed = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return completed.stdout

    def _commit(self, path: Path, name: str, days: int) -> None:
        (path / name).write_text(f"work {name}\n", encoding="utf-8")
        self._git(path, "add", "-A")
        self._git(path, "commit", "-m", f"commit {name}", days=days)

    def test_shipped_org_config_has_cap_and_audit_is_clean(self) -> None:
        config_path = Path(__file__).resolve().parents[1] / "config" / "org.json"
        data = json.loads(config_path.read_text(encoding="utf-8"))
        cap = data["retention"]["worktrees"]["max_per_agent"]
        self.assertIsInstance(cap, int)
        self.assertGreater(cap, 0)
        audit = backlog.org_config_audit(data)
        self.assertTrue(audit["ok"])
        self.assertEqual(audit["counts"]["unread"], 0)
        home = config_path.parents[2]
        policy = gc.load_policy(Settings(home=home, file_env={}, env={}))
        self.assertEqual(policy["worktrees"]["max_per_agent"], cap)

    def test_private_worktree_cap_enforced_on_creation(self) -> None:
        self._write_org_config(
            {"retention": {"worktrees": {"max_per_agent": 2}}}
        )
        first = worktree.private(self.settings, "ops", "one", base="main")
        (first.path / "payload.bin").write_bytes(b"x" * 2048)
        usage = worktree.agent_usage(self.repo, "ops")
        self.assertEqual(usage["count"], 1)
        self.assertGreaterEqual(usage["bytes"], 2048)

        worktree.private(self.settings, "ops", "two", base="main")
        usage = worktree.agent_usage(self.repo, "ops")
        self.assertEqual(usage["count"], 2)

        with self.assertRaises(worktree.WorktreeError) as caught:
            worktree.private(self.settings, "ops", "three", base="main")
        text = str(caught.exception)
        self.assertIn("max_per_agent=2", text)
        self.assertIn("2 existing", text)
        self.assertIn(str(usage["bytes"]), text)
        self.assertFalse((self.repo / "agents" / "ops" / "worktrees" / "three").exists())

        # Reusing an existing checkout is not creation, so it still works at the cap.
        again = worktree.private(self.settings, "ops", "one", base="main")
        self.assertFalse(again.created)
        # The cap is per agent.
        other = worktree.private(self.settings, "pm", "three", base="main")
        self.assertTrue(other.created)

    def test_dry_run_report_counts_bytes_by_age_and_agent(self) -> None:
        project_repo = self.root / "proj"
        project_repo.mkdir()
        for command in (
            ["git", "init", "-b", "main"],
            [
                "git",
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@example.com",
                "commit",
                "--allow-empty",
                "-m",
                "init",
            ],
        ):
            completed = subprocess.run(
                command, cwd=project_repo, capture_output=True, text=True
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
        project_wt_root = self.root / "proj-wts"
        self._write_org_config(
            {
                "projects": {
                    "demo": {
                        "path": str(project_repo),
                        "worktrees": str(project_wt_root),
                    }
                }
            }
        )
        settings = Settings(home=self.repo, file_env={}, env={})
        settings.ensure_dirs()
        conn = db.connect(settings.db_path)
        db.init_db(conn)

        old = worktree.private(settings, "ops", "old-task", base="main")
        self._commit(old.path, "old.bin", days=10)
        live = worktree.private(settings, "ops", "live-task", base="main")
        self._commit(live.path, "live.bin", days=0)

        project_wt_root.mkdir(parents=True, exist_ok=True)
        project_wt = project_wt_root / "proj-task"
        self._git(
            project_repo,
            "worktree",
            "add",
            "-b",
            "agent/ops/proj-task",
            str(project_wt),
        )
        self._commit(project_wt, "proj.bin", days=10)

        stamp = db.iso(db.utcnow())
        conn.execute(
            "INSERT INTO messages(id, root_id, recipient, sender, type, subject, body, state,"
            " project, worktree, branch, created_at, updated_at, completed_at, refs_json)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "msg_live",
                "msg_live",
                "ops",
                "main",
                "task",
                "live",
                "",
                "running",
                "",
                str(live.path),
                live.branch,
                stamp,
                stamp,
                None,
                "{}",
            ),
        )
        conn.execute(
            "INSERT INTO messages(id, root_id, recipient, sender, type, subject, body, state,"
            " project, worktree, branch, created_at, updated_at, completed_at, refs_json)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "msg_proj",
                "msg_proj",
                "ops",
                "main",
                "task",
                "project",
                "",
                "done",
                "demo",
                str(project_wt),
                "agent/ops/proj-task",
                stamp,
                stamp,
                stamp,
                "{}",
            ),
        )
        conn.commit()

        now = datetime.now(timezone.utc)
        org = Org.load(settings.org_config_path)
        report = worktree.sweep_report(
            settings, org, repo=self.repo, conn=conn, now=now
        )
        self.assertTrue(report["dry_run"])
        entries = {entry["path"]: entry for entry in report["entries"]}
        old_path = str(old.path.resolve())
        live_path = str(live.path.resolve())
        project_path = str(project_wt.resolve())
        self.assertEqual(set(entries), {old_path, live_path, project_path})

        self.assertEqual(entries[old_path]["agent"], "ops")
        self.assertEqual(entries[old_path]["age_bucket"], "7-14d")
        self.assertFalse(entries[old_path]["live"])
        self.assertGreater(entries[old_path]["bytes"], 0)
        self.assertTrue(entries[live_path]["live"])
        self.assertEqual(entries[live_path]["age_bucket"], "0-1d")
        self.assertEqual(entries[project_path]["agent"], "ops")
        self.assertEqual(entries[project_path]["project"], "demo")
        self.assertEqual(entries[project_path]["age_bucket"], "7-14d")
        self.assertGreater(entries[project_path]["bytes"], 0)

        later = [entries[old_path], entries[project_path]]
        self.assertEqual(report["by_age"]["7-14d"]["count"], 2)
        self.assertEqual(
            report["by_age"]["7-14d"]["bytes"], sum(entry["bytes"] for entry in later)
        )
        self.assertEqual(report["by_age"]["0-1d"]["count"], 1)
        self.assertEqual(report["by_age"]["0-1d"]["bytes"], entries[live_path]["bytes"])
        self.assertEqual(report["by_agent"]["ops"]["count"], 3)
        self.assertEqual(
            report["by_agent"]["ops"]["bytes"],
            sum(entry["bytes"] for entry in entries.values()),
        )
        self.assertEqual(report["by_agent"]["ops"]["live"], 1)
        self.assertEqual(report["summary"]["worktrees"], 3)
        self.assertEqual(report["summary"]["live"], 1)
        self.assertEqual(report["summary"]["private"], 2)
        self.assertEqual(report["summary"]["project"], 1)

        # The report is dry-run only: every checkout and file is still there.
        self.assertTrue(old.path.is_dir())
        self.assertTrue((old.path / "old.bin").is_file())
        self.assertTrue(live.path.is_dir())
        self.assertTrue(project_wt.is_dir())
        self.assertTrue((project_wt / "proj.bin").is_file())

        # The CLI dry-run report returns the same JSON shape and removes nothing.
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = cli.main(
                ["--home", str(self.repo), "worktree", "report", "--json"]
            )
        self.assertEqual(code, 0)
        payload = json.loads(buffer.getvalue())
        self.assertTrue(payload["dry_run"])
        self.assertEqual(payload["summary"]["worktrees"], 3)
        self.assertTrue(old.path.is_dir())
        self.assertTrue(project_wt.is_dir())
        conn.close()


if __name__ == "__main__":
    unittest.main()
