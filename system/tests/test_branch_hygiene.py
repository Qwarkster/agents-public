"""Remote stale-branch hygiene: audit origin heads and delete only proven-safe refs.

Run with:  python3 -m unittest system.tests.test_branch_hygiene -v
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import branch_hygiene, db, scheduler  # noqa: E402
from agentsctl.config import AgentConfig, Org, Settings  # noqa: E402


def _git(cwd: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True
    )
    if completed.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {completed.stderr.strip()}")
    return completed.stdout.strip()


class BranchHygieneTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.origin = root / "origin.git"
        self.work = root / "work"
        _git(root, "init", "--bare", "-b", "main", str(self.origin))
        _git(root, "clone", str(self.origin), str(self.work))
        _git(self.work, "config", "user.email", "ops@example.com")
        _git(self.work, "config", "user.name", "ops")
        self._commit("base", {"base.txt": "base\n"})
        _git(self.work, "push", "-u", "origin", "main")
        self._prs: list[dict] = []
        patcher = mock.patch.object(
            branch_hygiene, "_pr_states", side_effect=lambda _slug=None: [dict(p) for p in self._prs]
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        notes = mock.patch.object(branch_hygiene, "_closure_note", return_value="")
        notes.start()
        self.addCleanup(notes.stop)

    def _commit(self, message: str, files: dict[str, str]) -> str:
        for name, text in files.items():
            target = self.work / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
            _git(self.work, "add", name)
        _git(self.work, "commit", "-m", message)
        return _git(self.work, "rev-parse", "HEAD")

    def _branch(self, name: str, files: dict[str, str] | None = None) -> str:
        _git(self.work, "checkout", "-B", name, "main")
        if files:
            self._commit(f"branch {name}", files)
        sha = _git(self.work, "rev-parse", "HEAD")
        _git(self.work, "push", "-u", "origin", name)
        return sha

    def _heads(self) -> set[str]:
        raw = _git(self.work, "ls-remote", "--heads", "origin")
        return {
            line.split("\t", 1)[1].removeprefix("refs/heads/")
            for line in raw.splitlines()
            if line.strip()
        }

    def _audit(self) -> branch_hygiene.Audit:
        return branch_hygiene.audit(self.work, repo_slug="example/repo")

    def test_deletes_only_proven_safe_agent_heads(self) -> None:
        # PR MERGED with head match: safe.
        merged = self._branch("agent/ops/merged-pr", {"merged.txt": "m\n"})
        # Squash-merged content present in main: safe.
        self._branch("agent/ops/squash", {"squash.txt": "one\ntwo\n"})
        _git(self.work, "checkout", "main")
        self._commit("squash land", {"squash.txt": "one\ntwo\n"})
        _git(self.work, "push", "origin", "main")
        # Ancestor: safe.
        _git(self.work, "checkout", "main")
        _git(self.work, "push", "origin", "agent/ops/merged-pr")
        self._branch("agent/ops/ancestor")
        # No PR and unmerged commits: retained.
        self._branch("agent/ops/no-pr", {"unique.txt": "u\n"})
        # OPEN PR head: retained.
        self._branch("agent/ops/open-pr", {"open.txt": "o\n"})
        # Non-agent ref: retained (out of scope).
        self._branch("feat/mbt-tz-report", {"feat.txt": "f\n"})
        # Stacked base: parent has a merged PR but is the base of an OPEN PR.
        self._branch("agent/ops/parent", {"parent.txt": "p\n"})
        self._branch("agent/ops/child", {"child.txt": "c\n"})
        self._prs.extend(
            [
                {"number": 1, "state": "MERGED", "mergedAt": "2026-12-24T00:00:00Z",
                 "headRefName": "agent/ops/merged-pr", "headRefOid": merged, "baseRefName": "main"},
                {"number": 2, "state": "OPEN", "headRefName": "agent/ops/open-pr", "baseRefName": "main"},
                {"number": 3, "state": "OPEN", "headRefName": "agent/ops/child", "baseRefName": "agent/ops/parent"},
                {"number": 4, "state": "MERGED", "mergedAt": "2026-12-24T00:00:00Z",
                 "headRefName": "agent/ops/parent", "headRefOid": _git(self.work, "rev-parse", "origin/agent/ops/parent"),
                 "baseRefName": "main"},
            ]
        )
        report = self._audit()
        by_ref = {head.ref: head for head in report.heads}
        self.assertEqual(by_ref["main"].action, "keep-protected")
        self.assertEqual(by_ref["agent/ops/merged-pr"].action, "delete-pr-merged")
        self.assertEqual(by_ref["agent/ops/squash"].evidence, "content-present")
        self.assertEqual(by_ref["agent/ops/squash"].action, "delete-contained")
        self.assertEqual(by_ref["agent/ops/ancestor"].action, "delete-contained")
        self.assertEqual(by_ref["agent/ops/parent"].action, "keep-base")
        self.assertEqual(by_ref["agent/ops/open-pr"].action, "keep-open-pr")
        self.assertEqual(by_ref["agent/ops/child"].action, "keep-open-pr")
        self.assertEqual(by_ref["agent/ops/no-pr"].action, "keep-unique")
        self.assertEqual(by_ref["feat/mbt-tz-report"].action, "out-of-scope")
        result = branch_hygiene.hygiene(self.work, repo_slug="example/repo", apply=True)
        deleted = {row["ref"] for row in result["deleted"] if row.get("deleted")}
        self.assertEqual(deleted, {"agent/ops/merged-pr", "agent/ops/squash", "agent/ops/ancestor"})
        self.assertEqual(
            self._heads(),
            {
                "main",
                "agent/ops/no-pr",
                "agent/ops/open-pr",
                "agent/ops/child",
                "agent/ops/parent",
                "feat/mbt-tz-report",
            },
        )

    def test_closed_superseded_is_deleted_only_with_contained_content(self) -> None:
        contained_sha = self._branch("agent/ops/closed-contained", {"contained.txt": "x\n"})
        _git(self.work, "checkout", "main")
        _self_commit = self._commit("land contained", {"contained.txt": "x\n"})
        _git(self.work, "push", "origin", "main")
        self._branch("agent/ops/closed-unproven", {"unproven.txt": "y\n"})
        keep_sha = self._branch("agent/ops/kept-history", {"kept.txt": "k\n"})
        self._prs.extend(
            [
                {"number": 10, "state": "CLOSED", "headRefName": "agent/ops/closed-contained",
                 "headRefOid": contained_sha, "baseRefName": "main"},
                {"number": 11, "state": "CLOSED", "headRefName": "agent/ops/closed-unproven",
                 "headRefOid": _git(self.work, "rev-parse", "origin/agent/ops/closed-unproven"),
                 "baseRefName": "main"},
                {"number": 12, "state": "CLOSED", "headRefName": "agent/ops/kept-history",
                 "headRefOid": keep_sha, "baseRefName": "main"},
                {"number": 13, "state": "MERGED", "mergedAt": "2026-12-24T00:00:00Z",
                 "headRefName": "agent/ops/superseder", "baseRefName": "main"},
            ]
        )
        notes = {
            10: "Superseded by #13.",
            11: "Superseded by #13.",
            12: "Closed; branch kept for history per human request.",
        }
        with mock.patch.object(
            branch_hygiene, "_closure_note", side_effect=lambda _slug, n: notes.get(n, "")
        ):
            report = self._audit()
        by_ref = {head.ref: head for head in report.heads}
        self.assertEqual(by_ref["agent/ops/closed-contained"].action, "delete-superseded")
        self.assertIn(by_ref["agent/ops/closed-contained"].evidence, ("closed-superseded-content-present", "closed-superseded-patch-equivalent"))
        self.assertEqual(by_ref["agent/ops/closed-unproven"].action, "keep-unique")
        self.assertEqual(by_ref["agent/ops/kept-history"].action, "keep-closed-retained")

    def test_noop_audit_does_not_delete_and_json_reports_nothing(self) -> None:
        self._branch("agent/ops/unique-only", {"only.txt": "z\n"})
        result = branch_hygiene.hygiene(self.work, repo_slug="example/repo", apply=True)
        deleted = {row["ref"] for row in result["deleted"] if row.get("deleted")}
        self.assertEqual(deleted, set())
        self.assertIn("agent/ops/unique-only", self._heads())
        self.assertEqual(result["summary"]["to_delete"], 0)

    def test_scheduler_runs_branch_hygiene_job(self) -> None:
        home = Path(self._tmp.name) / "home"
        settings = Settings(home=home, file_env={}, env={})
        settings.ensure_dirs()
        conn = db.connect(settings.db_path)
        db.init_db(conn)
        self.addCleanup(conn.close)
        org = Org(
            agents={"main": AgentConfig(name="main", role="lead"), "ops": AgentConfig(name="ops", role="ops")},
            projects={},
            schedules=[],
            defaults={},
            source=home / "system" / "config" / "org.json",
        )
        spec = {
            "id": "sched_branch_hygiene",
            "job": branch_hygiene.JOB_NAME,
            "agent": "ops",
            "cron": "5 8 * * tue",
            "tz": "UTC",
            "location": "home",
            "enabled": True,
            "priority": "low",
            "outside_window": True,
        }
        now = datetime(2026, 12, 29, 8, 5, tzinfo=timezone.utc)
        conn.execute(
            "INSERT INTO schedules(id, agent, spec_json, next_run, last_run, enabled, updated_at)"
            " VALUES (?, ?, ?, ?, NULL, 1, ?)",
            (spec["id"], spec["agent"], db.dumps(spec), db.iso(now), db.iso(now)),
        )
        conn.commit()
        detail = {"job": branch_hygiene.JOB_NAME, "deleted": [], "retained": [], "nothing_to_delete": True}
        with mock.patch.object(branch_hygiene, "run", return_value=detail) as run:
            fired = scheduler.fire_due(conn, org, settings, now=now, location="home")
        self.assertEqual(fired, [])
        run.assert_called_once()
        audit = conn.execute(
            "SELECT detail_json FROM audit WHERE action = 'schedule.job'"
        ).fetchone()
        self.assertEqual(db.loads(audit["detail_json"], {})["job"], branch_hygiene.JOB_NAME)

    def test_shipped_schedule_is_weekly_home_enabled_outside_peak(self) -> None:
        repo_root = Path(__file__).resolve().parents[2]
        store = json.loads(
            (repo_root / "system" / "config" / "schedules.json").read_text(encoding="utf-8")
        )
        entry = next(item for item in store if item.get("id") == "sched_branch_hygiene")
        self.assertEqual(entry["job"], branch_hygiene.JOB_NAME)
        self.assertEqual(entry["agent"], "ops")
        self.assertEqual(entry["cron"], "5 8 * * tue")
        self.assertEqual(entry["tz"], "UTC")
        self.assertEqual(entry["location"], "home")
        self.assertTrue(entry["outside_window"])
        self.assertTrue(entry["enabled"])
        self.assertEqual(entry["priority"], "low")
        org = Org.load(repo_root / "system" / "config" / "org.json")
        planned = {
            row["id"]: row
            for row in scheduler.plan(
                org, "home", now=datetime(2026, 12, 23, 0, 0, tzinfo=timezone.utc)
            )["schedules"]
        }["sched_branch_hygiene"]
        self.assertEqual(planned["state"], "scheduled")
        next_run = datetime.fromisoformat(planned["next_run"].replace("Z", "+00:00"))
        self.assertEqual(next_run.weekday(), 1)  # Tuesday
        self.assertEqual((next_run.hour, next_run.minute), (8, 5))
        self.assertNotIn(
            (next_run.hour * 60 + next_run.minute),
            [60, 120, 180, 240, 360, 420, 480, 540, 600],
        )

    def test_stale_cli_lists_evidence_classes(self) -> None:
        from agentsctl import cli

        report = branch_hygiene.hygiene(self.work, repo_slug="example/repo", apply=False)
        self.assertIn("summary", report)
        self.assertIn("heads", report)
        for row in report["heads"]:
            self.assertIn("evidence", row)
            self.assertIn("action", row)
        args = mock.Mock(
            home=str(self.work),
            repo=str(self.work),
            remote="origin",
            base="main",
            repo_slug="example/repo",
            apply=False,
            json=True,
        )
        with mock.patch("sys.stdout") as stdout:
            code = cli.cmd_branch_stale(args)
        self.assertEqual(code, 0)
        payload = json.loads("".join(call.args[0] for call in stdout.write.call_args_list))
        self.assertEqual(payload["summary"]["heads"], len(payload["heads"]))


if __name__ == "__main__":
    unittest.main()
