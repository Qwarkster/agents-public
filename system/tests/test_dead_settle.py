"""Scheduled dead-row settlement (sched_dead_settle / dead-settle job).

Run with:  python3 -m unittest system.tests.test_dead_settle -v
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
for _ambient in [key for key in os.environ if key.startswith("AGENTS_")]:
    del os.environ[_ambient]

from agentsctl import db, dead_settle, gates, inbox, maintenance, scheduler, settle  # noqa: E402
from agentsctl.config import Org, Settings  # noqa: E402
from agentsctl.models import Envelope  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
JOB = {
    "id": "sched_dead_settle",
    "job": "dead-settle",
    "agent": "ops",
    "every": "30m",
    "enabled": True,
    "priority": "low",
}


class DeadSettleJobTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.mailbox = inbox.Mailbox(self.settings.mail_dir)
        self.org = Org(
            agents={"main": {}, "ops": {}},
            projects={},
            schedules=[],
            defaults={},
            source=self.home / "system" / "config" / "org.json",
        )
        self.now = db.utcnow()

    def tearDown(self) -> None:
        gates._GH_CACHE.clear()
        self.conn.close()
        self._tmp.cleanup()

    def enqueue(self, **overrides) -> str:
        data = {
            "to": "main",
            "from": "main",
            "type": "task",
            "subject": "work",
            "body": "do it",
        }
        data.update(overrides)
        return inbox.enqueue(
            self.conn, Envelope.from_dict(data), self.mailbox, org=self.org
        )

    def dead(self, state: str = "dead", *, age_hours: float = 0, **overrides) -> str:
        message_id = self.enqueue(**overrides)
        inbox.set_state(self.conn, message_id, state, mailbox=self.mailbox, actor="test")
        if age_hours:
            created = db.iso(self.now - timedelta(hours=age_hours))
            self.conn.execute(
                "UPDATE messages SET created_at = ? WHERE id = ?", (created, message_id)
            )
            self.conn.commit()
        return message_id

    def add_run(
        self,
        message_id: str,
        *,
        run_id: str = "run_1",
        status: str = "completed",
        result: dict | None = None,
    ) -> None:
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, status, result_json, started_at) "
            "VALUES (?, ?, 'main', ?, ?, ?)",
            (
                run_id,
                message_id,
                status,
                db.dumps(result) if result is not None else None,
                db.iso(self.now - timedelta(hours=1)),
            ),
        )
        self.conn.commit()

    def insert_due_schedule(self) -> None:
        self.conn.execute(
            "INSERT INTO schedules(id, agent, spec_json, next_run, last_run, enabled, updated_at) "
            "VALUES (?, ?, ?, ?, NULL, 1, ?)",
            (
                JOB["id"],
                JOB["agent"],
                db.dumps(JOB),
                db.iso(self.now - timedelta(minutes=1)),
                db.iso(),
            ),
        )
        self.conn.commit()

    def audit_count(self, action: str) -> int:
        return self.conn.execute(
            "SELECT COUNT(*) AS n FROM audit WHERE action = ?", (action,)
        ).fetchone()["n"]

    def message_state(self, message_id: str) -> str:
        return self.conn.execute(
            "SELECT state FROM messages WHERE id = ?", (message_id,)
        ).fetchone()["state"]

    @staticmethod
    def _pr_states(states: dict):
        def fake_gh(args, key):
            number = int(args[2])
            repo = args[args.index("--repo") + 1]
            state = states.get((repo, number), states.get(f"{repo}#{number}"))
            if state is None:
                return 1, "", "not found"
            return 0, json.dumps({"state": state}), ""

        return mock.patch.object(gates, "_gh", side_effect=fake_gh)

    def test_clean_completed_dry_run_reports_but_apply_dismisses(self) -> None:
        message_id = self.dead(subject="landed slice", age_hours=2)
        self.add_run(
            message_id,
            run_id="run_done_1",
            result={
                "status": "done",
                "artifacts": [
                    {
                        "type": "pr",
                        "url": "https://github.com/Qwarkster/agents/pull/42",
                        "description": "slice",
                    }
                ],
            },
        )
        dry = settle.clean_completed(
            self.conn, org=self.org, apply=False, now=self.now
        )
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["would_cancel_count"], 1)
        self.assertEqual(dry["cancelled_count"], 0)
        self.assertEqual(self.message_state(message_id), "dead")
        self.assertEqual(self.audit_count("message.dismissed"), 0)

        applied = settle.clean_completed(
            self.conn, org=self.org, apply=True, now=self.now
        )
        self.assertEqual(applied["cancelled_count"], 1)
        self.assertEqual(self.message_state(message_id), "cancelled")
        self.assertEqual(self.audit_count("message.dismissed"), 1)

    def test_scheduler_auto_dismisses_eligible_rows_once_and_is_idempotent(self) -> None:
        merged = self.dead(
            subject="Merge PR #42",
            body="land it",
            refs={"pr": 42},
            age_hours=5,
        )
        failed = self.dead(
            state="failed",
            subject="landed failed run",
            age_hours=4,
        )
        self.add_run(
            failed,
            run_id="run_failed_done",
            status="completed",
            result={
                "status": "done",
                "artifacts": [
                    {
                        "type": "pr",
                        "url": "https://github.com/Qwarkster/agents/pull/43",
                        "description": "landed",
                    }
                ],
            },
        )
        self.insert_due_schedule()
        with self._pr_states({("Qwarkster/agents", 42): "MERGED"}):
            fired = scheduler.fire_due(
                self.conn, self.org, self.settings, self.mailbox, now=self.now
            )
        self.assertEqual(fired, [])
        self.assertEqual(self.message_state(merged), "cancelled")
        self.assertEqual(self.message_state(failed), "cancelled")
        detail = db.loads(
            self.conn.execute(
                "SELECT cancel_detail FROM messages WHERE id = ?", (merged,)
            ).fetchone()["cancel_detail"],
            {},
        )
        self.assertEqual(detail["code"], "obsolete")
        self.assertTrue(detail["auto"])
        self.assertEqual(self.audit_count("message.dismissed"), 2)
        self.assertEqual(self.audit_count("dead.settle"), 1)
        self.assertEqual(self.audit_count("schedule.job"), 1)
        report = json.loads(
            dead_settle.report_path(self.settings).read_text(encoding="utf-8")
        )
        self.assertEqual(report["cancelled_count"], 2)
        self.assertEqual(report["unclear_count"], 0)

        with self._pr_states({("Qwarkster/agents", 42): "MERGED"}):
            scheduler.fire_due(
                self.conn,
                self.org,
                self.settings,
                self.mailbox,
                now=self.now + timedelta(minutes=31),
            )
        self.assertEqual(self.audit_count("message.dismissed"), 2)
        self.assertEqual(self.audit_count("dead.settle"), 2)
        again = json.loads(
            dead_settle.report_path(self.settings).read_text(encoding="utf-8")
        )
        self.assertEqual(again["cancelled_count"], 0)
        self.assertEqual(again["unclear_count"], 0)

    def test_unclear_dead_rows_are_surfaced_not_dismissed(self) -> None:
        dead_no_run = self.dead(subject="dead with no evidence", age_hours=3)
        failed_run = self.dead(state="failed", subject="failed slice", age_hours=3)
        self.add_run(
            failed_run,
            run_id="run_fail_1",
            status="failed",
            result={"status": "failed"},
        )
        summary = dead_settle.run(
            self.conn, self.org, self.settings, now=self.now, mailbox=self.mailbox
        )
        self.assertEqual(summary["cancelled"], 0)
        self.assertEqual(summary["unclear"], 2)
        self.assertEqual(self.message_state(dead_no_run), "dead")
        self.assertEqual(self.message_state(failed_run), "failed")
        self.assertEqual(self.audit_count("message.dismissed"), 0)
        self.assertEqual(self.audit_count("dead.settle"), 1)

        report = json.loads(
            dead_settle.report_path(self.settings).read_text(encoding="utf-8")
        )
        rows = {row["id"]: row for row in report["unclear"]}
        self.assertEqual(set(rows), {dead_no_run, failed_run})
        failed_row = rows[failed_run]
        self.assertEqual(failed_row["recipient"], "main")
        self.assertEqual(failed_row["run"], "run_fail_1")
        self.assertGreaterEqual(failed_row["age_minutes"], 179)
        self.assertIn("run_fail_1", failed_row["reason"])
        self.assertIn("failed", failed_row["reason"])

        audit = self.conn.execute(
            "SELECT detail_json FROM audit WHERE action = 'dead.settle'"
        ).fetchone()
        detail = db.loads(audit["detail_json"], {})
        self.assertEqual(detail["unclear"], 2)
        self.assertEqual(
            {row["id"] for row in detail["unclear_rows"]}, {dead_no_run, failed_run}
        )

        payload = maintenance.compose(
            self.conn,
            self.settings,
            {},
            now=self.now,
            disk={"ok": True, "count": 0, "findings": [], "prune": {"reclaimed_bytes": 0, "removed": []}},
            disk_monitor={
                "space": {"status": "ok", "spaces": []},
                "growth": {
                    "status": "skipped",
                    "skipped": None,
                    "root": None,
                    "sampled_at_iso": None,
                    "baseline": False,
                    "total_bytes": 0,
                    "top": [],
                    "anomalies": [],
                    "offenders": [],
                    "thresholds": {},
                },
            },
        )
        self.assertEqual(payload["dead_rows"]["unclear_count"], 2)
        self.assertEqual(
            {row["id"] for row in payload["dead_rows"]["unclear"]},
            {dead_no_run, failed_run},
        )

        dry = settle.clean_completed(
            self.conn, org=self.org, apply=False, now=self.now
        )
        self.assertEqual(dry["would_cancel_count"], 0)
        self.assertEqual(dry["unclear_count"], 2)
        self.assertTrue(all(row.get("age_minutes") is not None for row in dry["unclear"]))

    def test_shipped_schedules_select_dead_settle_and_policy_text(self) -> None:
        store = json.loads(
            (REPO_ROOT / "system" / "config" / "schedules.json").read_text(
                encoding="utf-8"
            )
        )
        by_id = {item.get("id"): item for item in store}
        job = by_id["sched_dead_settle"]
        self.assertEqual(job["job"], dead_settle.JOB_NAME)
        self.assertEqual(job["every"], "30m")
        self.assertTrue(job["enabled"])
        self.assertEqual(job["agent"], "ops")
        standup = next(
            item for item in store if item.get("subject") == "Standup: review org state and report"
        )
        body = standup["body"]
        self.assertIn("standup.auto-clean-completed-dead", body)
        self.assertIn("clean-completed --json", body)
        self.assertIn("unclear", body)
        org = Org.load(REPO_ROOT / "system" / "config" / "org.json")
        loaded = {item.get("id"): item for item in org.schedules}
        self.assertEqual(loaded["sched_dead_settle"]["job"], dead_settle.JOB_NAME)

        spec = loaded["sched_dead_settle"]
        self.conn.execute(
            "INSERT INTO schedules(id, agent, spec_json, next_run, last_run, enabled, updated_at) "
            "VALUES (?, ?, ?, ?, NULL, 1, ?)",
            (
                spec["id"],
                spec["agent"],
                db.dumps(spec),
                db.iso(self.now - timedelta(minutes=1)),
                db.iso(),
            ),
        )
        self.conn.commit()
        fired = scheduler.fire_due(
            self.conn, org, self.settings, self.mailbox, now=self.now
        )
        self.assertEqual(fired, [])
        audit = self.conn.execute(
            "SELECT detail_json FROM audit WHERE action = 'schedule.job'"
        ).fetchone()
        detail = db.loads(audit["detail_json"], {})
        self.assertEqual(detail["job"], dead_settle.JOB_NAME)
        self.assertEqual(self.audit_count("dead.settle"), 1)


if __name__ == "__main__":
    unittest.main()
