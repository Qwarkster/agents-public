"""SI-051: zero-LLM maintenance tick.

Run with:  python3 -m unittest system.tests.test_maintenance -v
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
for _ambient in [key for key in os.environ if key.startswith("AGENTS_")]:
    del os.environ[_ambient]

from agentsctl import db, inbox, maintenance, scheduler  # noqa: E402
from agentsctl.config import Org, ProjectConfig, Settings  # noqa: E402
from agentsctl.models import Envelope  # noqa: E402

JOB = {"id": "sched_maintenance", "job": "maintenance", "agent": "main", "every": "24h",
       "enabled": True, "priority": "low"}


class MaintenanceTickTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.mailbox = inbox.Mailbox(self.settings.mail_dir)
        # Pin to a midday UTC hour: the report assertions add two hours and
        # must stay on the same UTC date (a late-evening run crossed midnight
        # and wrote two dated reports).
        self.now = db.utcnow().replace(hour=10, minute=0, second=0, microsecond=0)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def org(self, schedules=None) -> Org:
        return Org(agents={}, projects={}, schedules=schedules or [], defaults={},
                   source=self.home / "system" / "config" / "org.json")

    def reports(self) -> list[Path]:
        return sorted(maintenance.report_dir(self.settings).glob("*.json"))

    def test_run_writes_one_bounded_report_and_no_messages(self) -> None:
        org = self.org()
        first = maintenance.run(self.conn, org, self.settings, now=self.now)
        second = maintenance.run(self.conn, org, self.settings, now=self.now + timedelta(hours=2))
        reports = self.reports()
        self.assertEqual(len(reports), 1)
        self.assertLessEqual(len(reports[0].read_bytes()), maintenance.MAX_REPORT_BYTES)
        self.assertEqual(first["report"], second["report"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) n FROM messages").fetchone()["n"], 0)
        payload = json.loads(reports[0].read_text(encoding="utf-8"))
        self.assertEqual(payload["job"], "maintenance")
        for section in ("backlog", "staleness", "standup"):
            self.assertIn(section, payload)

    def test_scheduler_runs_job_without_opening_an_agent_run(self) -> None:
        org = self.org([JOB])
        self.conn.execute(
            "INSERT INTO schedules(id, agent, spec_json, next_run, last_run, enabled, updated_at) "
            "VALUES (?, ?, ?, ?, NULL, 1, ?)",
            ("sched_maintenance", "main", db.dumps(JOB),
             db.iso(self.now - timedelta(minutes=1)), db.iso()),
        )
        fired = scheduler.fire_due(
            self.conn, org, self.settings, self.mailbox, now=self.now + timedelta(days=2)
        )
        self.assertEqual(fired, [])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) n FROM messages").fetchone()["n"], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) n FROM runs").fetchone()["n"], 0)
        self.assertEqual(len(self.reports()), 1)
        audit = self.conn.execute(
            "SELECT COUNT(*) n FROM audit WHERE action = 'schedule.job'"
        ).fetchone()["n"]
        self.assertEqual(audit, 1)


    def _git(self, repo: Path, *args: str) -> str:
        completed = subprocess.run(
            ["git", "-C", str(repo), *args], capture_output=True, text=True
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return completed.stdout.strip()

    def _commit(self, repo: Path, message: str, files: dict[str, str]) -> str:
        for name, text in files.items():
            target = repo / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
            self._git(repo, "add", name)
        self._git(repo, "commit", "-m", message)
        return self._git(repo, "rev-parse", "HEAD")

    def _build_branch_repo(self) -> Path:
        """One ancestor, patch-equivalent, content-present, unique and held ref."""
        repo = self.home / "fixture-repo"
        repo.mkdir()
        self._git(repo, "init", "-b", "main")
        self._git(repo, "config", "user.email", "ops@example.com")
        self._git(repo, "config", "user.name", "ops")
        self._commit(repo, "base", {"base.txt": "base\n"})
        self._git(repo, "branch", "agent/ops/ancestor", "main")
        # patch-equivalent: main receives the same patch under a new sha.
        self._git(repo, "checkout", "-B", "agent/ops/patch-equivalent", "main")
        self._commit(repo, "patch work", {"patch.txt": "patch\n"})
        self._git(repo, "checkout", "main")
        self._commit(repo, "main moves on", {"main.txt": "main\n"})
        cherry = self._git(repo, "rev-parse", "agent/ops/patch-equivalent")
        self._git(repo, "cherry-pick", cherry)
        # content-present: two branch commits squash-land as one main commit.
        self._git(repo, "checkout", "-B", "agent/ops/content-present", "main")
        self._commit(repo, "squash one", {"squash.txt": "one\n"})
        self._commit(repo, "squash two", {"squash.txt": "one\ntwo\n"})
        self._git(repo, "checkout", "main")
        self._commit(repo, "squash landed", {"squash.txt": "one\ntwo\n"})
        # unique: content main never received.
        self._git(repo, "checkout", "-B", "agent/ops/unique", "main")
        self._commit(repo, "unlanded work", {"never.txt": "never\n"})
        self._git(repo, "checkout", "main")
        # held: a safe verdict (ancestor) checked out in a worktree.
        worktree = self.home / "held-wt"
        self._git(repo, "worktree", "add", "-b", "agent/ops/held", str(worktree), "main")
        self.addCleanup(
            lambda: subprocess.run(
                ["git", "-C", str(repo), "worktree", "remove", "--force", str(worktree)],
                capture_output=True,
            )
        )
        self._git(repo, "checkout", "main")
        return repo

    def _branch_org(self, repo: Path, *, branches: dict | None = None) -> Org:
        project = ProjectConfig(slug="fixture", path=str(repo))
        return Org(
            agents={},
            projects={"fixture": project},
            schedules=[],
            defaults={},
            source=self.home / "system" / "config" / "org.json",
            branches=branches or {},
        )

    def _agent_refs(self, repo: Path) -> set[str]:
        return set(
            self._git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/agent").splitlines()
        )

    def test_branch_prune_dry_run_lists_safe_unheld_only(self) -> None:
        repo = self._build_branch_repo()
        org = self._branch_org(repo)
        payload = maintenance.compose(self.conn, self.settings, org.projects, now=self.now)
        section = payload["branches"]
        self.assertIn("branches", payload)
        self.assertIn("branches", maintenance.SECTIONS)
        self.assertFalse(section["apply"])
        self.assertTrue(section["ok"])
        self.assertEqual(section["safe_count"], 3)
        safe = {row["ref"] for row in section["refs"]}
        self.assertEqual(
            safe,
            {
                "agent/ops/ancestor",
                "agent/ops/patch-equivalent",
                "agent/ops/content-present",
            },
        )
        self.assertEqual({row["action"] for row in section["refs"]}, {"would-delete"})
        self.assertEqual(section["deleted_count"], 0)
        self.assertEqual(section["unique_count"], 1)
        self.assertEqual(section["held_count"], 1)
        self.assertEqual(
            self._agent_refs(repo),
            safe | {"agent/ops/unique", "agent/ops/held"},
        )
        # Default dry-run is deterministic and repeats without changing refs.
        again = maintenance.compose(self.conn, self.settings, org.projects, now=self.now)
        self.assertEqual(again["branches"], section)
        self.assertEqual(
            self._agent_refs(repo),
            safe | {"agent/ops/unique", "agent/ops/held"},
        )

    def test_branch_prune_apply_deletes_safe_unheld_and_audits(self) -> None:
        repo = self._build_branch_repo()
        org = self._branch_org(repo, branches={"apply": True})
        summary = maintenance.run(self.conn, org, self.settings, now=self.now)
        payload = json.loads(Path(summary["report"]).read_text(encoding="utf-8"))
        section = payload["branches"]
        self.assertTrue(section["apply"])
        self.assertEqual(section["safe_count"], 3)
        self.assertEqual(section["deleted_count"], 3)
        deleted = {row["ref"] for row in section["refs"]}
        self.assertEqual(
            deleted,
            {
                "agent/ops/ancestor",
                "agent/ops/patch-equivalent",
                "agent/ops/content-present",
            },
        )
        self.assertEqual({row["action"] for row in section["refs"]}, {"deleted"})
        self.assertEqual(self._agent_refs(repo), {"agent/ops/unique", "agent/ops/held"})
        self.assertEqual(summary["branches_deleted"], 3)
        rows = self.conn.execute(
            "SELECT target, detail_json FROM audit WHERE action = 'maintenance.branches'"
        ).fetchall()
        self.assertEqual(len(rows), 1)
        detail = json.loads(rows[0]["detail_json"])
        self.assertTrue(detail["apply"])
        self.assertEqual(detail["counts"]["safe_unheld"], 3)
        self.assertEqual(detail["counts"]["deleted"], 3)
        self.assertEqual(detail["counts"]["unique"], 1)
        self.assertEqual(detail["counts"]["held"], 1)
        self.assertEqual({row["ref"] for row in detail["refs"]}, deleted)
        self.assertEqual(detail["refs"][0]["action"], "deleted")

    def test_branches_config_defaults_to_dry_run_and_accepts_apply(self) -> None:
        path = self.settings.org_config_path
        path.parent.mkdir(parents=True, exist_ok=True)
        base = {"agents": {"main": {"role": "Lead"}}, "projects": {}, "schedules": []}
        path.write_text(json.dumps(base), encoding="utf-8")
        self.assertEqual(Org.load(path).branches, {})
        base["branches"] = {"prune": {"apply": True}}
        path.write_text(json.dumps(base), encoding="utf-8")
        self.assertEqual(Org.load(path).branches, {"apply": True})
        base["branches"] = {"apply": False}
        path.write_text(json.dumps(base), encoding="utf-8")
        self.assertEqual(Org.load(path).branches, {"apply": False})

    def test_drift_is_reported_not_hidden(self) -> None:
        inbox.enqueue(
            self.conn,
            Envelope(to="main", sender="pm", type="task", subject="stuck", body="stuck work"),
            self.mailbox,
        )
        self.conn.execute("UPDATE messages SET state = 'dead'")
        payload = maintenance.compose(self.conn, self.settings, {})
        self.assertTrue(payload["drift"])
        self.assertEqual(payload["standup"]["counts"]["dead"], 1)


if __name__ == "__main__":
    unittest.main()
