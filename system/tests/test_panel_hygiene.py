"""Weekly advisory panel-asset hygiene job and its shipped schedule.

Run with:  python3 -m unittest system.tests.test_panel_hygiene -v
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import db, inbox, panel_hygiene, routines, scheduler  # noqa: E402
from agentsctl.config import AgentConfig, Org, Settings  # noqa: E402
from agentsctl.models import Envelope  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 12, 30, 9, 0, tzinfo=timezone.utc)


class PanelHygieneTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        self.panel = self.root / "panel"
        self.panel.mkdir()
        self.org = Org(
            agents={
                "ops": AgentConfig(name="ops", role="ops"),
                "frontend": AgentConfig(name="frontend", role="frontend"),
            },
            projects={},
            schedules=[],
            defaults={},
            source=self.home / "system" / "config" / "org.json",
        )

    def _asset(self, name: str, lines: int) -> None:
        (self.panel / name).write_text("\n".join(["x"] * lines) + "\n", encoding="utf-8")

    def _messages(self):
        return self.conn.execute("SELECT * FROM messages ORDER BY created_at, id").fetchall()

    def _run(self, now: datetime = NOW) -> dict:
        return panel_hygiene.run(
            self.conn, self.org, self.settings, now=now, panel_dir=self.panel
        )

    def test_crossing_enqueues_one_low_priority_refactor_task(self) -> None:
        self._asset("panel-core.js", 3001)
        self._asset("panel-dock.js", 3000)
        detail = self._run()

        rows = self._messages()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["recipient"], "frontend")
        self.assertEqual(row["sender"], "ops")
        self.assertEqual(row["type"], "task")
        self.assertEqual(row["project"], "agents")
        self.assertEqual(row["priority"], 0)  # low
        self.assertEqual(row["state"], "queued")
        self.assertEqual(
            row["subject"], "refactor phase: split panel-core.js over 3,000 lines"
        )
        for needle in (
            "Split along the existing view boundaries",
            "legacy mirror/reassembly",
            "system.tests.test_panel_split",
        ):
            self.assertIn(needle, row["body"])
        refs = db.loads(row["refs_json"], {})
        self.assertEqual(refs["panel_refactor"], "panel-core.js")
        self.assertEqual(refs["source"], panel_hygiene.JOB_NAME)

        self.assertEqual([item["asset"] for item in detail["opened"]], ["panel-core.js"])
        self.assertEqual(detail["message_id"], row["id"])
        state = json.loads(
            (self.home / "runtime" / "panel-hygiene" / "state.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(state["assets"]["panel-core.js"]["message_id"], row["id"])
        audit = self.conn.execute(
            "SELECT detail_json FROM audit WHERE action = 'panel.hygiene'"
        ).fetchone()
        self.assertIsNotNone(audit)
        self.assertEqual(db.loads(audit["detail_json"], {})["job"], "panel-hygiene")
        self.assertTrue(
            (self.home / "runtime" / "panel-hygiene" / "2026-12-30.json").is_file()
        )

    def test_no_crossing_is_a_silent_noop(self) -> None:
        self._asset("panel-core.js", 3000)
        self._asset("panel-dock.js", 1000)
        detail = self._run()
        self.assertEqual(self._messages(), [])
        self.assertEqual(detail["opened"], [])
        self.assertEqual(detail["deduped"], [])
        self.assertEqual(detail["rearmed"], [])
        self.assertFalse(detail["changed"])
        self.assertFalse(
            (self.home / "runtime" / "panel-hygiene" / "state.json").exists()
        )

    def test_repeated_ticks_dedupe_until_the_asset_rearms(self) -> None:
        self._asset("panel-core.js", 3001)
        first = self._run(NOW)
        second = self._run(NOW + timedelta(hours=1))
        self.assertEqual(len(first["opened"]), 1)
        self.assertEqual(second["opened"], [])
        self.assertEqual(len(self._messages()), 1)

        message_id = first["message_id"]
        self.conn.execute(
            "UPDATE messages SET state = 'done', completed_at = ?, updated_at = ?"
            " WHERE id = ?",
            (db.iso(NOW), db.iso(NOW), message_id),
        )
        self._asset("panel-core.js", 3000)
        rearmed = self._run(NOW + timedelta(hours=2))
        self.assertEqual(rearmed["rearmed"], ["panel-core.js"])
        self.assertEqual(len(self._messages()), 1)

        self._asset("panel-core.js", 3001)
        recrossed = self._run(NOW + timedelta(hours=3))
        self.assertEqual([item["asset"] for item in recrossed["opened"]], ["panel-core.js"])
        self.assertEqual(len(self._messages()), 2)

    def test_existing_open_refactor_task_dedupes_a_new_crossing(self) -> None:
        envelope = Envelope.from_dict(
            {
                "to": "frontend",
                "from": "ops",
                "type": "task",
                "project": "agents",
                "priority": "low",
                "subject": "refactor phase: split panel-core.js over 3,000 lines",
                "body": "already queued",
                "refs": {"panel_refactor": "panel-core.js"},
            }
        )
        existing_id = inbox.enqueue(
            self.conn,
            envelope,
            None,
            agents=list(self.org.agents),
            org=self.org,
        )
        self._asset("panel-core.js", 3001)
        detail = self._run()
        self.assertEqual(detail["opened"], [])
        self.assertEqual(detail["deduped"][0]["message_id"], existing_id)
        self.assertEqual(len(self._messages()), 1)

    def test_shipped_schedule_is_weekly_home_enabled_outside_peak(self) -> None:
        store = json.loads(
            (REPO_ROOT / "system" / "config" / "schedules.json").read_text(
                encoding="utf-8"
            )
        )
        entry = next(item for item in store if item.get("id") == "sched_panel_hygiene")
        self.assertEqual(entry["job"], panel_hygiene.JOB_NAME)
        self.assertEqual(entry["agent"], "ops")
        self.assertEqual(entry["cron"], "15 8 * * wed")
        self.assertEqual(entry["tz"], "UTC")
        self.assertEqual(entry["location"], "home")
        self.assertTrue(entry["outside_window"])
        self.assertTrue(entry["enabled"])
        self.assertEqual(entry["priority"], "low")
        self.assertNotIn("subject", entry)

        org = Org.load(REPO_ROOT / "system" / "config" / "org.json")
        loaded = {item.get("id"): item for item in org.schedules}
        self.assertEqual(loaded["sched_panel_hygiene"]["job"], panel_hygiene.JOB_NAME)
        planned = {
            row["id"]: row
            for row in scheduler.plan(
                org, "home", now=datetime(2026, 12, 30, 0, 0, tzinfo=timezone.utc)
            )["schedules"]
        }["sched_panel_hygiene"]
        self.assertEqual(planned["state"], "scheduled")
        next_run = datetime.fromisoformat(planned["next_run"].replace("Z", "+00:00"))
        self.assertEqual(next_run.weekday(), 2)  # Wednesday
        self.assertEqual((next_run.hour, next_run.minute), (8, 15))
        self.assertNotIn(
            next_run.hour * 60 + next_run.minute,
            [60, 120, 180, 240, 360, 420, 480, 540, 600],
        )
        self.assertEqual(routines._job_label(panel_hygiene.JOB_NAME), "Panel asset hygiene")

    def test_scheduler_runs_panel_hygiene_job(self) -> None:
        spec = {
            "id": "sched_panel_hygiene",
            "job": panel_hygiene.JOB_NAME,
            "agent": "ops",
            "cron": "15 8 * * wed",
            "tz": "UTC",
            "location": "home",
            "enabled": True,
            "priority": "low",
            "outside_window": True,
        }
        now = datetime(2026, 12, 30, 8, 15, tzinfo=timezone.utc)
        self.conn.execute(
            "INSERT INTO schedules(id, agent, spec_json, next_run, last_run, enabled, updated_at)"
            " VALUES (?, ?, ?, ?, NULL, 1, ?)",
            (spec["id"], spec["agent"], db.dumps(spec), db.iso(now), db.iso(now)),
        )
        detail = {
            "job": panel_hygiene.JOB_NAME,
            "opened": [],
            "deduped": [],
            "rearmed": [],
            "changed": False,
        }
        with mock.patch.object(panel_hygiene, "run", return_value=detail) as run:
            fired = scheduler.fire_due(
                self.conn, self.org, self.settings, now=now, location="home"
            )
        self.assertEqual(fired, [])
        run.assert_called_once()
        audit = self.conn.execute(
            "SELECT detail_json FROM audit WHERE action = 'schedule.job'"
        ).fetchone()
        self.assertEqual(db.loads(audit["detail_json"], {})["job"], panel_hygiene.JOB_NAME)


if __name__ == "__main__":
    unittest.main()
