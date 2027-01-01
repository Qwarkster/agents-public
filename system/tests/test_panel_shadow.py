"""Host-day canary for the split panel static-v2 router.

Run with:  python3 -m unittest system.tests.test_panel_shadow -v
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
# Import both before stripping the ambient AGENTS_* env so the corpus path is
# still readable (unittest imports every Step 2 suite before any test runs, and
# a bare loop here used to delete AGENTS_PROMPT_CORPUS for later modules).
from agentsctl import db, panel_router, panel_shadow, scheduler, shadow, web  # noqa: E402
from agentsctl.config import Org, Settings  # noqa: E402

_CORPUS_ENV = {key: os.environ[key] for key in
               ("AGENTS_PROMPT_CORPUS", "AGENTS_CORPUS_DIR") if key in os.environ}
for _ambient in [key for key in os.environ if key.startswith("AGENTS_")]:
    del os.environ[_ambient]
os.environ.update(_CORPUS_ENV)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _responses():
    stamp = web.build_stamp(REPO_ROOT)
    legacy = web.index_html(REPO_ROOT)
    shell = panel_router.shell_html(stamp)
    assets = {
        name: panel_router.asset_path(name).read_bytes()
        for name in panel_router.asset_names()
    }
    raw = (panel_router.STATIC_DIR / "index.html").read_bytes()
    return legacy, shell, assets, raw, stamp


class PanelShadowCompareTests(unittest.TestCase):
    def test_live_static_assets_match_the_equivalence_contract(self) -> None:
        legacy, shell, assets, raw, stamp = _responses()
        record = panel_shadow.compare_responses(
            legacy, shell, assets, raw_legacy=raw, stamp=stamp
        )
        self.assertTrue(record["matched"], record["differences"])
        self.assertEqual(record["differences"], [])
        self.assertEqual(record["flag"], panel_router.MODE_OFF)
        self.assertEqual(record["v2"]["asset_count"], len(assets))
        statuses = {row["path"]: (row["v1"]["status"], row["v2"]["status"])
                    for row in record["routes"]}
        self.assertEqual(statuses["/"], (200, 200))
        self.assertEqual(statuses["/static/index.html"], (200, 404))
        for name in panel_router.asset_names():
            self.assertEqual(statuses[f"/static/panel/{name}"], (404, 200), name)

    def test_tampered_asset_is_reported_as_unmatched(self) -> None:
        legacy, shell, assets, raw, stamp = _responses()
        bad = dict(assets)
        bad["panel.css"] = bad["panel.css"] + b"\n/* canary drift */\n"
        record = panel_shadow.compare_responses(
            legacy, shell, bad, raw_legacy=raw, stamp=stamp
        )
        self.assertFalse(record["matched"])
        self.assertIn("style", record["differences"])

    def test_missing_or_changed_js_is_reported(self) -> None:
        legacy, shell, assets, raw, stamp = _responses()
        changed = dict(assets)
        changed["panel-dock.js"] = changed["panel-dock.js"] + b"\n// drift\n"
        record = panel_shadow.compare_responses(
            legacy, shell, changed, raw_legacy=raw, stamp=stamp
        )
        self.assertIn("script", record["differences"])
        missing = dict(assets)
        del missing["panel-dock.js"]
        record = panel_shadow.compare_responses(
            legacy, shell, missing, raw_legacy=raw, stamp=stamp
        )
        self.assertIn("asset_missing:panel-dock.js", record["differences"])
        self.assertIn("route:/static/panel/panel-dock.js", record["differences"])


class PanelShadowJobTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.org = Org(
            agents={"main": {}, "ops": {}},
            projects={},
            schedules=[],
            defaults={},
            source=self.home / "system" / "config" / "org.json",
        )

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def test_run_logs_keys_only_shadow_row_and_audit(self) -> None:
        detail = panel_shadow.run(self.conn, self.org, self.settings)
        self.assertTrue(detail["matched"], detail)
        self.assertEqual(detail["stage"], panel_shadow.STAGE)
        self.assertEqual(detail["flag"], panel_router.MODE_OFF)
        rows = shadow.read_records(self.home, panel_shadow.STAGE)
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["matched"])
        self.assertEqual(rows[0]["differences"], [])
        self.assertIn(panel_shadow.STAGE, shadow.KNOWN_STAGES)
        log_text = shadow.shadow_log_path(self.home, panel_shadow.STAGE).read_text(
            encoding="utf-8"
        )
        self.assertNotIn("<html", log_text)
        self.assertNotIn("<style", log_text)
        self.assertNotIn("<script", log_text)
        audit = self.conn.execute(
            "SELECT detail_json FROM audit WHERE action = 'panel.shadow'"
        ).fetchone()
        self.assertEqual(db.loads(audit["detail_json"], {})["job"], panel_shadow.JOB_NAME)

    def test_shipped_schedules_arm_canary_and_soak_verification(self) -> None:
        store = json.loads(
            (REPO_ROOT / "system" / "config" / "schedules.json").read_text(
                encoding="utf-8"
            )
        )
        by_id = {item.get("id"): item for item in store}
        canary = by_id["sched_panel_static_shadow"]
        self.assertEqual(canary["job"], panel_shadow.JOB_NAME)
        self.assertEqual(canary["every"], "15m")
        self.assertEqual(canary["location"], "home")
        self.assertTrue(canary["enabled"])
        soak = by_id["sched_track4_soak_verify"]
        self.assertEqual(soak["cron"], "17 9 25 12 *")
        self.assertEqual(soak["tz"], "UTC")
        self.assertEqual(soak["location"], "home")
        self.assertTrue(soak["outside_window"])
        self.assertTrue(soak["enabled"])
        self.assertIn("date(2026,12,25)", soak["guard"])
        self.assertNotIn("date(2026,12,24)", soak["guard"])
        self.assertIn("AGENTS_GUARD_ENGINE_V2=shadow", soak["body"])
        self.assertIn("AGENTS_PANEL_STATIC_V2", soak["body"])
        self.assertIn("rewrite.freeze", soak["body"])
        self.assertIn("do NOT flip any flag", soak["body"])
        self.assertIn("Tfix=2026-12-24T09:04:48Z", soak["body"])
        self.assertIn("6b19534badb44cef3db29b32437c0ab19c5da4c", soak["body"])
        self.assertIn("test_0354z_regression_under_expansion_profile_shadows_matched", soak["body"])
        self.assertIn("2026-12-24T03:54:44Z..Tfix", soak["body"])
        self.assertIn("pre-baseline", soak["body"])
        self.assertIn("ts >= 2026-12-24T09:04:48Z", soak["body"])
        after = datetime(2026, 12, 23, 23, 28, 11, tzinfo=timezone.utc)
        self.assertEqual(
            scheduler.next_fire(soak, after),
            datetime(2026, 12, 25, 9, 17, tzinfo=timezone.utc),
        )
        panel_soak = by_id["sched_panel_static_soak_verify"]
        self.assertEqual(panel_soak["agent"], "ops")
        self.assertEqual(panel_soak["cron"], "30 1 25 12 *")
        self.assertEqual(panel_soak["tz"], "UTC")
        self.assertEqual(panel_soak["location"], "home")
        self.assertTrue(panel_soak["outside_window"])
        self.assertTrue(panel_soak["enabled"])
        self.assertEqual(panel_soak["priority"], "normal")
        self.assertIn("date(2026,12,25)", panel_soak["guard"])
        self.assertIn("AGENTS_PANEL_STATIC_V2", panel_soak["body"])
        self.assertIn("2026-12-24T01:16:24Z", panel_soak["body"])
        self.assertIn("Panel static v2 canary host-day verdict 2026-12-25T01:30Z", panel_soak["body"])
        self.assertIn("rewrite.freeze", panel_soak["body"])
        self.assertIn("never flip", panel_soak["body"])
        self.assertEqual(
            scheduler.next_fire(panel_soak, after),
            datetime(2026, 12, 25, 1, 30, tzinfo=timezone.utc),
        )
        loaded = {item.get("id"): item for item in Org.load(
            REPO_ROOT / "system" / "config" / "org.json"
        ).schedules}
        self.assertEqual(loaded["sched_panel_static_shadow"]["job"], panel_shadow.JOB_NAME)

    def test_rebaselined_soak_window_and_guard(self) -> None:
        store = json.loads(
            (REPO_ROOT / "system" / "config" / "schedules.json").read_text(
                encoding="utf-8"
            )
        )
        by_id = {item.get("id"): item for item in store}
        soak = by_id["sched_track4_soak_verify"]
        tfix = datetime(2026, 12, 24, 9, 4, 48, tzinfo=timezone.utc)
        window_end = tfix + timedelta(hours=24)
        fire = scheduler.next_fire(soak, tfix)
        self.assertEqual(fire, datetime(2026, 12, 25, 9, 17, tzinfo=timezone.utc))
        self.assertGreaterEqual(fire, window_end)
        self.assertLessEqual(fire - window_end, timedelta(minutes=15))
        # The guard is restricted to the Tfix+24h fire date, not Tfix's date.
        self.assertIn(
            f"date({fire.year},{fire.month},{fire.day})", soak["guard"]
        )
        # Pre-baseline regression rows (03:54:44Z..Tfix) are excluded; only
        # rows with ts >= Tfix count toward the soak verdict.
        rows = [
            {"ts": "2026-12-24T03:54:44Z", "matched": False},
            {"ts": "2026-12-24T09:04:47Z", "matched": False},
            {"ts": "2026-12-24T09:04:48Z", "matched": True},
            {"ts": "2026-12-25T09:00:00Z", "matched": True},
        ]
        win = [r for r in rows if r["ts"] >= "2026-12-24T09:04:48Z"]
        bad = [r for r in win if r.get("matched") is not True or r.get("error")]
        self.assertEqual([r["ts"] for r in win], ["2026-12-24T09:04:48Z", "2026-12-25T09:00:00Z"])
        self.assertEqual(bad, [])
        self.assertIn("pre-baseline", soak["note"])
        self.assertIn("6b195f3", soak["note"])

    def test_scheduler_dispatches_panel_shadow_job(self) -> None:
        spec = {
            "id": "sched_panel_static_shadow",
            "job": panel_shadow.JOB_NAME,
            "agent": "ops",
            "every": "15m",
            "location": "home",
            "enabled": True,
            "priority": "low",
        }
        now = datetime(2026, 12, 24, 0, 0, tzinfo=timezone.utc)
        self.conn.execute(
            "INSERT INTO schedules(id, agent, spec_json, next_run, last_run, enabled, updated_at) "
            "VALUES (?, ?, ?, ?, NULL, 1, ?)",
            (
                spec["id"],
                spec["agent"],
                db.dumps(spec),
                db.iso(now),
                db.iso(now),
            ),
        )
        self.conn.commit()
        fired = scheduler.fire_due(self.conn, self.org, self.settings, now=now, location="home")
        self.assertEqual(fired, [])
        rows = shadow.read_records(self.home, panel_shadow.STAGE)
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["matched"])
        audit = self.conn.execute(
            "SELECT detail_json FROM audit WHERE action = 'schedule.job'"
        ).fetchone()
        detail = db.loads(audit["detail_json"], {})
        self.assertEqual(detail["job"], panel_shadow.JOB_NAME)
        self.assertTrue(detail["matched"])


if __name__ == "__main__":
    unittest.main()
