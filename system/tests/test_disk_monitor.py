"""Disk free-space and project-growth monitoring (2026-12-16 incident).

Run with:  python3 -m unittest system.tests.test_disk_monitor -v
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
for _ambient in [key for key in os.environ if key.startswith("AGENTS_")]:
    del os.environ[_ambient]

from agentsctl import db, diskhygiene, diskmon, maintenance, outbox  # noqa: E402
from agentsctl.config import Org, Settings  # noqa: E402

GIB = diskmon.GIB


def _write(path: Path, size: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return path


class DiskMonitorTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "agents"
        self.home.mkdir()
        self.projects = Path(self._tmp.name) / "projects"
        self.projects.mkdir()
        self.settings = Settings(
            home=self.home,
            file_env={
                "AGENTS_SMTP_HOST": "smtp.invalid",
                "AGENTS_EMAIL_TO": "human@example.test",
                "AGENTS_EMAIL_FROM": "agents@example.test",
            },
            env={},
        )
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def _config(self, **overrides) -> None:
        disk = {
            "roots": [],
            "warn_free_percent": 20,
            "warn_free_gib": 0,
            "fail_free_percent": 10,
            "fail_free_gib": 0,
            "project_root": str(self.projects),
            "entry_cap_gib": 50,
            "growth_ratio": 0.5,
            "growth_delta_gib": 10,
            "growth_min_gib": 0,
            "max_depth": 3,
            "top": 5,
            "scan_min_interval_s": 0,
        }
        disk.update(overrides)
        path = self.home / "system" / "config" / "org.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"disk": disk}), encoding="utf-8")

    def _outbox_rows(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT kind, subject, body, status FROM outbox ORDER BY id"
        ).fetchall()
        return [dict(row) for row in rows]


class SpaceReportTests(DiskMonitorTestCase):
    def _usage(self, total_gib: float, free_gib: float, dev: int = 1) -> dict:
        return {"total": total_gib * GIB, "free": free_gib * GIB, "dev": dev}

    def test_reports_bytes_percent_and_threshold_statuses(self) -> None:
        self._config(roots=[str(self.projects)])
        with mock.patch.object(
            diskmon, "_usage", return_value=self._usage(1000, 300)
        ):
            report = diskmon.space_report(self.settings)
        self.assertEqual(report["status"], "ok")
        self.assertTrue(report["ok"])
        item = report["spaces"][0]
        self.assertEqual(item["total_bytes"], 1000 * GIB)
        self.assertEqual(item["free_bytes"], 300 * GIB)
        self.assertEqual(item["used_bytes"], 700 * GIB)
        self.assertEqual(item["free_percent"], 30.0)
        self.assertEqual(item["used_percent"], 70.0)

        with mock.patch.object(
            diskmon, "_usage", return_value=self._usage(1000, 150)
        ):
            warn = diskmon.space_report(self.settings)
        self.assertEqual(warn["status"], "warn")
        self.assertFalse(warn["ok"])

        with mock.patch.object(
            diskmon, "_usage", return_value=self._usage(1000, 50)
        ):
            fail = diskmon.space_report(self.settings)
        self.assertEqual(fail["status"], "fail")
        self.assertFalse(fail["ok"])

    def test_absolute_byte_floor_can_fail_even_when_percent_is_high(self) -> None:
        self._config(
            roots=[str(self.projects)],
            warn_free_gib=200,
            fail_free_gib=200,
        )
        with mock.patch.object(
            diskmon, "_usage", return_value=self._usage(1000, 150)
        ):
            report = diskmon.space_report(self.settings)
        self.assertEqual(report["status"], "fail")
        self.assertEqual(report["spaces"][0]["free_percent"], 15.0)

    def test_same_filesystem_is_reported_once_and_missing_root_is_an_error(self) -> None:
        other = Path(self._tmp.name) / "other"
        other.mkdir()
        self._config(roots=[str(self.projects), str(other), "/no/such/root"])

        def usage(path: Path) -> dict:
            if str(path) == "/no/such/root":
                raise FileNotFoundError(path)
            return self._usage(1000, 300, dev=7)

        with mock.patch.object(diskmon, "_usage", side_effect=usage):
            report = diskmon.space_report(self.settings)
        self.assertEqual(len(report["spaces"]), 1)
        self.assertEqual(len(report["errors"]), 1)
        self.assertIn("/no/such/root", report["errors"][0])

    def test_relative_roots_resolve_against_org_home(self) -> None:
        self._config(roots=["../projects"], project_root="../projects")
        cfg = diskmon.load_config(self.settings)
        self.assertEqual(cfg["roots"], [str(self.projects)])
        self.assertEqual(cfg["project_root"], str(self.projects))

    def test_missing_configuration_skips_instead_of_failing(self) -> None:
        report = diskmon.space_report(self.settings)
        self.assertEqual(report["status"], "skipped")
        self.assertTrue(report["ok"])

    def test_org_json_and_env_threshold_overrides(self) -> None:
        self._config(roots=[str(self.projects)], warn_free_percent=10)
        self.assertEqual(diskmon.load_config(self.settings)["warn_free_percent"], 10.0)
        settings = Settings(
            home=self.home,
            file_env={},
            env={
                "AGENTS_DISK_WARN_FREE_PERCENT": "35",
                "AGENTS_DISK_ROOTS": f"{self.projects}{os.pathsep}{self.home}",
                "AGENTS_DISK_ENTRY_CAP_GIB": "12.5",
            },
        )
        cfg = diskmon.load_config(settings)
        self.assertEqual(cfg["warn_free_percent"], 35.0)
        self.assertEqual(cfg["entry_cap_gib"], 12.5)
        self.assertEqual([Path(item) for item in cfg["roots"]], [self.projects, self.home])

    def test_health_probe_fails_below_fail_and_warns_below_warn(self) -> None:
        self._config(roots=[str(self.projects)])
        _write(self.projects / "delve.worktrees" / "wt1" / "target" / "x.bin", 3000)
        with mock.patch.object(
            diskmon, "_usage", return_value=self._usage(1000, 50)
        ):
            check = diskmon.check_health(self.settings, conn=self.conn)
        self.assertEqual(check["status"], "fail")
        rows = self._outbox_rows()
        self.assertEqual(len(rows), 1)
        self.assertIn("low disk space (fail)", rows[0]["subject"])
        self.assertIn("delve.worktrees", rows[0]["body"])
        watermark = json.loads(
            (self.settings.runtime_dir / "health-alerts.json").read_text()
        )
        self.assertTrue(any(key.startswith("disk:space:fail:") for key in watermark))

        with mock.patch.object(
            diskmon, "_usage", return_value=self._usage(1000, 150)
        ):
            diskmon.check_health(self.settings, conn=self.conn)
            diskmon.check_health(self.settings, conn=self.conn)
        rows = self._outbox_rows()
        self.assertEqual(len(rows), 2)
        self.assertIn("low disk space (warn)", rows[1]["subject"])

    def test_selfcheck_disk_check_fails_loudly_and_surfaces_warning(self) -> None:
        from agentsctl import selfcheck

        self._config(roots=[str(self.projects)])
        with mock.patch.object(
            diskmon, "_usage", return_value=self._usage(1000, 50)
        ):
            fail = selfcheck._check_disk(self.settings, self.conn)
        self.assertIs(fail["ok"], False)
        self.assertIn("50.0 GiB free", fail["detail"])

        with mock.patch.object(
            diskmon, "_usage", return_value=self._usage(1000, 150)
        ):
            warn = selfcheck._check_disk(self.settings, self.conn)
        self.assertIs(warn["ok"], True)
        self.assertTrue(warn["detail"].startswith("WARN "))


class GrowthReportTests(DiskMonitorTestCase):
    def test_baseline_then_steady_state_has_no_anomaly_or_alert(self) -> None:
        self._config()
        _write(self.projects / "delve" / "src" / "a.bin", 1000)
        _write(self.projects / "delve.worktrees" / "wt1" / "target" / "x.bin", 2000)

        first = diskmon.maintenance_tick(
            self.settings, now=1000.0, conn=self.conn
        )
        self.assertIsNotNone(first["growth"]["sampled_at"])
        self.assertTrue(first["growth"]["baseline"])
        self.assertTrue(first["growth"]["ok"])
        self.assertEqual(first["growth"]["anomalies"], [])
        self.assertEqual(self._outbox_rows(), [])
        state_path = self.settings.runtime_dir / diskmon.STATE_FILE
        self.assertTrue(state_path.exists())
        saved = json.loads(state_path.read_text())
        self.assertEqual(saved["entries"]["delve.worktrees"]["bytes"], 2000)
        self.assertEqual(saved["entries"]["delve.worktrees/wt1"]["bytes"], 2000)

        second = diskmon.maintenance_tick(
            self.settings, now=2000.0, conn=self.conn
        )
        self.assertFalse(second["growth"]["baseline"])
        self.assertTrue(second["growth"]["ok"])
        self.assertEqual(second["growth"]["anomalies"], [])
        self.assertEqual(self._outbox_rows(), [])

    def test_growth_over_ratio_and_large_cap_flags_top_offenders(self) -> None:
        self._config()
        big = _write(self.projects / "delve.worktrees" / "wt1" / "target" / "x.bin", 1000)
        diskmon.growth_report(self.settings, now=1000.0)

        big.write_bytes(b"x" * 4000)
        report = diskmon.growth_report(self.settings, now=2000.0)
        self.assertFalse(report["ok"])
        self.assertEqual(report["status"], "anomaly")
        self.assertTrue(report["baseline"] is False)
        names = report["offenders"]
        self.assertIn("delve.worktrees", names)
        self.assertIn("delve.worktrees/wt1", names)
        flagged = {row["name"]: row for row in report["anomalies"]}
        self.assertTrue(flagged["delve.worktrees"]["growth"])
        self.assertGreaterEqual(flagged["delve.worktrees"]["growth_ratio"], 0.5)
        self.assertIn(
            "delve.worktrees", [row["name"] for row in report["top"]]
        )
        self.assertTrue(big.exists())

    def test_absolute_cap_flags_on_the_baseline_sample(self) -> None:
        self._config(entry_cap_gib=1500 / GIB)
        _write(self.projects / "delve.worktrees" / "wt1" / "target" / "x.bin", 3000)

        report = diskmon.growth_report(self.settings, now=1000.0)
        self.assertTrue(report["baseline"])
        self.assertFalse(report["ok"])
        self.assertEqual(report["offenders"], ["delve.worktrees", "delve.worktrees/wt1"])
        self.assertTrue(all(row["over_cap"] for row in report["anomalies"]))

    def test_large_delta_flags_even_when_ratio_is_small(self) -> None:
        self._config(growth_delta_gib=500 / GIB, growth_ratio=0.5)
        target = _write(self.projects / "delve" / "a.bin", 10000)
        diskmon.growth_report(self.settings, now=1000.0)

        target.write_bytes(b"x" * (10000 + 600))
        report = diskmon.growth_report(self.settings, now=2000.0)
        self.assertEqual(report["offenders"], ["delve"])
        self.assertTrue(report["anomalies"][0]["growth"])
        self.assertLess(report["anomalies"][0]["growth_ratio"], 0.5)

    def test_depth_limited_walk_and_symlinks(self) -> None:
        root = Path(self._tmp.name) / "depth"
        _write(root / "top.bin", 10)
        _write(root / "one" / "one.bin", 20)
        _write(root / "one" / "two" / "two.bin", 40)
        outside = _write(Path(self._tmp.name) / "outside.bin", 100)
        os.symlink(outside, root / "link.bin")
        self.assertEqual(diskmon.tree_bytes(root, 0), 10)
        self.assertEqual(diskmon.tree_bytes(root, 1), 30)
        self.assertEqual(diskmon.tree_bytes(root, 2), 70)

    def test_scan_interval_skips_heavy_rescan_until_due(self) -> None:
        self._config(scan_min_interval_s=600)
        _write(self.projects / "delve" / "a.bin", 1000)
        first = diskmon.growth_report(self.settings, now=1000.0)
        self.assertEqual(first["status"], "ok")
        second = diskmon.growth_report(self.settings, now=1300.0)
        self.assertEqual(second["status"], "skipped")
        self.assertIn("interval", second["skipped"])
        forced = diskmon.growth_report(self.settings, now=1300.0, force=True)
        self.assertEqual(forced["status"], "ok")

    def test_alert_includes_top_offenders_and_suppresses_unchanged_repeat(self) -> None:
        self._config(entry_cap_gib=1500 / GIB)
        _write(self.projects / "delve.worktrees" / "wt1" / "target" / "x.bin", 3000)

        first = diskmon.maintenance_tick(
            self.settings, now=1000.0, conn=self.conn
        )
        self.assertTrue(first["alerts"]["growth"])
        rows = self._outbox_rows()
        self.assertEqual(len(rows), 1)
        self.assertIn("disk growth anomaly", rows[0]["subject"])
        self.assertIn("delve.worktrees", rows[0]["body"])
        self.assertIn("Top consumers:", rows[0]["body"])

        second = diskmon.maintenance_tick(
            self.settings, now=2000.0, conn=self.conn
        )
        self.assertTrue(second["growth"]["anomalies"])
        self.assertFalse(second["alerts"]["growth"])
        self.assertEqual(len(self._outbox_rows()), 1)

    def test_maintenance_report_includes_disk_sections_and_summary(self) -> None:
        self._config(roots=[str(self.projects)], entry_cap_gib=1500 / GIB)
        _write(self.projects / "delve.worktrees" / "wt1" / "target" / "x.bin", 3000)
        cache = Path(self._tmp.name) / "cache"
        cache.mkdir()
        self.addCleanup(os.environ.pop, diskhygiene.ROOTS_ENV, None)
        os.environ[diskhygiene.ROOTS_ENV] = str(cache)
        os.environ["COPILOT_CACHE_HOME"] = str(cache.parent / "copilot")
        self.addCleanup(os.environ.pop, diskhygiene.ROOTS_ENV, None)
        self.addCleanup(os.environ.pop, "COPILOT_CACHE_HOME", None)
        org = Org(
            agents={},
            projects={},
            schedules=[],
            defaults={},
            source=self.home / "system" / "config" / "org.json",
        )
        usage = {"total": 1000 * GIB, "free": 300 * GIB, "dev": 9}
        now = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
        with mock.patch.object(diskmon, "_usage", return_value=usage):
            summary = maintenance.run(self.conn, org, self.settings, now=now)
        payload = json.loads(Path(summary["report"]).read_text(encoding="utf-8"))
        self.assertIn("disk_space", payload)
        self.assertIn("disk_growth", payload)
        self.assertEqual(payload["disk_space"]["status"], "ok")
        self.assertIn("delve.worktrees", payload["disk_growth"]["offenders"])
        self.assertEqual(summary["disk_space_status"], "ok")
        self.assertIn("delve.worktrees", summary["disk_growth_offenders"])
        self.assertIn("disk_space", payload)
        self.assertLessEqual(len(Path(summary["report"]).read_bytes()), maintenance.MAX_REPORT_BYTES)


class NoMutationTests(DiskMonitorTestCase):
    def test_monitoring_never_removes_project_files(self) -> None:
        self._config(entry_cap_gib=1)
        keep = _write(self.projects / "delve.worktrees" / "wt1" / "target" / "x.bin", 4096)
        self.assertTrue(keep.exists())
        diskmon.maintenance_tick(self.settings, now=1000.0, conn=self.conn)
        diskmon.maintenance_tick(self.settings, now=2000.0, conn=self.conn)
        self.assertTrue(keep.exists())
        self.assertEqual(keep.stat().st_size, 4096)


if __name__ == "__main__":
    unittest.main()
