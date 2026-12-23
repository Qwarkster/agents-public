"""Disk hotspot guard (2026-11-28 tgrep index incident).

Run with:  python3 -m unittest system.tests.test_disk_hygiene -v
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
for _ambient in [key for key in os.environ if key.startswith("AGENTS_")]:
    del os.environ[_ambient]

from agentsctl import db, diskhygiene, maintenance  # noqa: E402
from agentsctl.config import Org, Settings  # noqa: E402


def _write(path: Path, size: int, mtime: float | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


class ScanTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_flags_only_files_at_or_above_the_cap(self) -> None:
        big = _write(self.root / "cache" / "big.bin", 2048)
        _write(self.root / "cache" / "small.bin", 512)

        report = diskhygiene.scan([str(self.root / "cache")], max_bytes=1024)

        self.assertFalse(report["ok"])
        self.assertEqual(report["count"], 1)
        self.assertEqual(report["total_bytes"], 2048)
        self.assertEqual(report["files"][0]["path"], str(big))
        clean = diskhygiene.scan([str(self.root / "cache")], max_bytes=4096)
        self.assertTrue(clean["ok"])
        self.assertEqual(clean["count"], 0)

    def test_symlink_to_a_big_file_is_not_counted(self) -> None:
        outside = _write(self.root / "outside.bin", 4096)
        cache = self.root / "cache"
        cache.mkdir()
        os.symlink(outside, cache / "link.bin")

        report = diskhygiene.scan([str(cache)], max_bytes=1024)

        self.assertEqual(report["count"], 0)
        self.assertTrue(report["ok"])

    def test_env_roots_apply_unless_explicit_roots_given(self) -> None:
        first = self.root / "one"
        second = self.root / "two"
        self.addCleanup(os.environ.pop, diskhygiene.ROOTS_ENV, None)
        os.environ[diskhygiene.ROOTS_ENV] = f"{first}{os.pathsep}{second}"
        self.addCleanup(os.environ.pop, diskhygiene.ROOTS_ENV, None)

        self.assertEqual(diskhygiene.configured_roots(), [first, second])
        self.assertEqual(
            diskhygiene.configured_roots([str(second)]), [second]
        )


class PruneTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.cache = Path(self._tmp.name) / "copilot"
        self.index = self.cache / "tgrep-index"
        self.now = time.time()
        self.old = self.now - 72 * 3600
        self.fresh = self.now - 60

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_reclaims_retired_generations_and_a_stale_over_cap_index(self) -> None:
        retired = self.index / "repo-a"
        _write(retired / "index.bin", 512, self.old)
        old_generation = _write(
            retired / ".retired" / "generation-1" / "index.bin", 4096, self.old
        )
        keep_generation = _write(
            retired / ".retired" / "generation-2" / "index.bin", 1024, self.fresh
        )
        over_cap = _write(self.index / "repo-b" / "index.bin", 4096, self.old)
        over_cap_fresh = _write(self.index / "repo-c" / "index.bin", 4096, self.fresh)
        outside = _write(self.cache / "keep-me.txt", 10, self.old)

        dry = diskhygiene.prune(
            max_bytes=2048, stale_hours=24, cache=self.cache, now=self.now
        )
        self.assertEqual(dry["reclaimed_bytes"], 4096 + 4096)
        self.assertEqual(
            sorted(item["reason"] for item in dry["removed"]),
            ["over-cap-stale-index", "retired-generation"],
        )
        self.assertEqual(len(dry["removed"]), 2)
        self.assertIn(
            {"path": str(keep_generation.parent), "bytes": 1024, "reason": "recent"},
            dry["kept"],
        )
        self.assertIn(
            {
                "path": str(over_cap_fresh.parent),
                "bytes": 4096,
                "reason": "over-cap-but-active",
            },
            dry["kept"],
        )
        # A dry run must not delete anything.
        self.assertTrue(old_generation.exists())
        self.assertTrue(over_cap.exists())

        applied = diskhygiene.prune(
            apply=True, max_bytes=2048, stale_hours=24, cache=self.cache, now=self.now
        )
        self.assertEqual(applied["reclaimed_bytes"], 4096 + 4096)
        self.assertFalse(old_generation.exists())
        self.assertFalse(over_cap.exists())
        self.assertTrue(keep_generation.exists())
        self.assertTrue(over_cap_fresh.exists())
        self.assertTrue(outside.exists())

    def test_no_index_is_a_noop(self) -> None:
        result = diskhygiene.prune(apply=True, cache=self.cache)
        self.assertEqual(result["reclaimed_bytes"], 0)
        self.assertTrue(result["ok"])

    def test_maintenance_tick_prunes_once_the_cache_exceeds_the_cap(self) -> None:
        _write(self.index / "repo-a" / ".retired" / "g1" / "index.bin", 4096, self.old)
        _write(self.index / "repo-a" / "index.bin", 4096, self.old)
        previous = os.environ.get("COPILOT_CACHE_HOME")
        self.addCleanup(os.environ.pop, "COPILOT_CACHE_HOME", None)
        os.environ["COPILOT_CACHE_HOME"] = str(self.cache)
        self.addCleanup(
            lambda: os.environ.pop("COPILOT_CACHE_HOME", None)
            if previous is None
            else os.environ.__setitem__("COPILOT_CACHE_HOME", previous)
        )

        report = diskhygiene.maintenance_tick(
            roots=[str(self.cache)], max_bytes=2048, stale_hours=24
        )

        self.assertGreater(report["prune"]["reclaimed_bytes"], 0)
        self.assertEqual(report["count"], 2)
        self.assertFalse((self.index / "repo-a").exists())


class MaintenanceReportTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.cache = self.home / "copilot-cache"
        self.scan_root = self.home / "scan-root"
        self.scan_root.mkdir()
        self.addCleanup(os.environ.pop, diskhygiene.ROOTS_ENV, None)
        os.environ[diskhygiene.ROOTS_ENV] = str(self.scan_root)
        os.environ["COPILOT_CACHE_HOME"] = str(self.cache)
        self.addCleanup(os.environ.pop, diskhygiene.ROOTS_ENV, None)
        self.addCleanup(os.environ.pop, "COPILOT_CACHE_HOME", None)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def test_disk_section_feeds_the_report_and_the_ok_verdict(self) -> None:
        org = Org(
            agents={},
            projects={},
            schedules=[],
            defaults={},
            source=self.home / "system" / "config" / "org.json",
        )
        clean = maintenance.compose(
            self.conn, self.settings, disk={"ok": True, "count": 0, "files": []}
        )
        self.assertIn("disk", clean)
        self.assertTrue(clean["ok"])

        hot = maintenance.compose(
            self.conn,
            self.settings,
            disk={
                "ok": False,
                "count": 1,
                "total_bytes": 3 * diskhygiene.GIB,
                "files": [{"path": "/tmp/x", "bytes": 3 * diskhygiene.GIB}],
            },
        )
        self.assertFalse(hot["ok"])
        self.assertTrue(hot["drift"])

        summary = maintenance.run(self.conn, org, self.settings)
        payload = json.loads(Path(summary["report"]).read_text(encoding="utf-8"))
        self.assertIn("disk", payload)
        self.assertIn("disk_hotspots", summary)
        self.assertIn("disk_reclaimed_bytes", summary)


if __name__ == "__main__":
    unittest.main()
