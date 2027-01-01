"""Common backup area: store, check, prune, migrate and snapshot retention.

Run with: python3 -m unittest system.tests.test_backup_area -v
"""

from __future__ import annotations

import contextlib
import io
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import attribution, backup, backup_area, cli, db  # noqa: E402
from agentsctl.config import Settings  # noqa: E402


class BackupAreaCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.home = self.base / "projects" / "agents"
        self.home.mkdir(parents=True)
        (self.home / "runtime" / "db").mkdir(parents=True)
        (self.home / "system" / "config").mkdir(parents=True)
        (self.home / "system" / "config" / "org.json").write_text("{}\n", encoding="utf-8")
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.root = self.home / "runtime" / "backups"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _touch(self, path: Path, data: bytes = b"x", age_hours: float = 0.0) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        if age_hours:
            stamp = (datetime.now(timezone.utc) - timedelta(hours=age_hours)).timestamp()
            os.utime(path, (stamp, stamp))
        return path

    def _make_db(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path))
        try:
            conn.execute("create table if not exists t (x integer)")
            conn.execute("insert into t values (1)")
            conn.commit()
        finally:
            conn.close()


class PutAndPruneTests(BackupAreaCase):
    def test_put_stores_file_and_prunes_old_series(self) -> None:
        src_dir = self.base / "src"
        for index, name in enumerate(
            [
                "world-20261201T090000Z.tar.gz",
                "world-20261202T090000Z.tar.gz",
                "world-20261203T090000Z.tar.gz",
            ]
        ):
            source = self._touch(src_dir / name, b"data" * (index + 1), age_hours=48 - index)
            backup_area.put(self.settings, "minecraft", source)

        minecraft = self.root / "minecraft"
        self.assertEqual(
            sorted(item.name for item in minecraft.iterdir()),
            ["world-20261202T090000Z.tar.gz", "world-20261203T090000Z.tar.gz"],
        )
        self.assertTrue((minecraft / "world-20261202T090000Z.tar.gz").is_file())
        self.assertEqual(
            os.stat(minecraft / "world-20261202T090000Z.tar.gz").st_mode & 0o777, 0o600
        )

    def test_put_dry_run_writes_nothing(self) -> None:
        source = self._touch(self.base / "src" / "delve.db", b"db")
        result = backup_area.put(self.settings, "delve", source, dry_run=True)
        self.assertEqual(result["planned"], "copy")
        self.assertFalse((self.root / "delve").exists())
        self.assertTrue(source.exists())

    def test_prune_dry_run_reports_without_deleting(self) -> None:
        project = self.root / "delve"
        for index, stamp in enumerate(["20261201", "20261202", "20261203"]):
            self._touch(
                project / f"delve-{stamp}T082000Z.db", b"x" * (index + 1), age_hours=30 - index
            )
        result = backup_area.prune(self.settings, project="delve")
        self.assertTrue(result["dry_run"])
        self.assertEqual(result["removed"], 1)
        self.assertEqual(len(list(project.glob("*.db"))), 3)
        self.assertIn("delve-20261201T082000Z.db", [path.name for path in project.iterdir()])

    def test_prune_keeps_two_newest_and_drops_sidecars(self) -> None:
        project = self.root / "agents"
        newest = self._touch(
            project / "agents.sqlite.pre-retag-20261226-120501.sqlite", b"n", age_hours=1
        )
        previous = self._touch(
            project / "agents.sqlite.pre-backfill-20261225-223637.sqlite", b"p", age_hours=2
        )
        old = self._touch(
            project / "agents.sqlite.pre-backfill-20261215-104012.sqlite", b"o", age_hours=50
        )
        for base in (newest, previous):
            self._touch(Path(str(base) + "-wal"), b"", age_hours=1)
            self._touch(Path(str(base) + "-shm"), b"x", age_hours=1)
        self._touch(Path(str(old) + "-wal"), b"", age_hours=50)
        self._touch(Path(str(old) + "-shm"), b"x", age_hours=50)
        self._touch(project / "removed.db-shm", b"x", age_hours=99)
        non_wal = self._touch(project / "other-20261220T000000Z.bak", b"keep", age_hours=3)
        self._touch(Path(str(non_wal) + "-wal"), b"pending", age_hours=3)

        result = backup_area.prune(self.settings, project="agents", keep=2, apply=True)
        self.assertFalse(result["dry_run"])
        names = sorted(item.name for item in project.iterdir())
        self.assertIn(newest.name, names)
        self.assertIn(previous.name, names)
        self.assertNotIn(old.name, names)
        self.assertNotIn(old.name + "-wal", names)
        self.assertNotIn(old.name + "-shm", names)
        # stale sidecars of kept snapshots are gone, non-empty WAL is preserved
        self.assertNotIn(newest.name + "-shm", names)
        self.assertIn(non_wal.name, names)
        self.assertIn(non_wal.name + "-wal", names)
        self.assertNotIn("removed.db-shm", names)

    def test_prune_separates_series(self) -> None:
        project = self.root / "ot-python-production"
        for stamp, age in (("20261222", 80), ("20261223", 60), ("20261224", 5)):
            self._touch(project / f"otsys_production_{stamp}T030000.dump", b"d", age_hours=age)
            self._touch(project / f"config-{stamp}T030000", b"c", age_hours=age - 1)
        backup_area.prune(self.settings, project="ot-python-production", keep=2, apply=True)
        self.assertEqual(len(list(project.glob("otsys_production_*.dump"))), 2)
        self.assertEqual(len(list(project.glob("config-*"))), 2)


class CheckTests(BackupAreaCase):
    def test_check_lists_latest_per_project_and_freshness(self) -> None:
        self._touch(
            self.root / "minecraft" / "world-20261231T090000Z.tar.gz", b"new", age_hours=2
        )
        self._touch(self.root / "minecraft" / "world-20261230T090000Z.tar.gz", b"old", age_hours=26)
        self._touch(self.root / "delve" / "delve-20261229T082000Z.db", b"old", age_hours=72)

        report = backup_area.check(self.settings)
        self.assertFalse(report["ok"])
        rows = {row["project"]: row for row in report["projects"]}
        self.assertTrue(rows["minecraft"]["ok"])
        self.assertEqual(rows["minecraft"]["latest"]["name"], "world-20261231T090000Z.tar.gz")
        self.assertEqual(rows["minecraft"]["backups"], 2)
        self.assertFalse(rows["delve"]["ok"])
        self.assertFalse(rows["delve"]["latest"]["fresh"])

    def test_check_missing_root_is_not_ok(self) -> None:
        report = backup_area.check(self.settings)
        self.assertFalse(report["exists"])
        self.assertFalse(report["ok"])

    def test_check_project_filter(self) -> None:
        self._touch(self.root / "minecraft" / "world-20261231T090000Z.tar.gz", b"new", age_hours=1)
        self._touch(self.root / "delve" / "delve-20261229T082000Z.db", b"old", age_hours=72)
        report = backup_area.check(self.settings, project="minecraft")
        self.assertTrue(report["ok"])
        self.assertEqual([row["project"] for row in report["projects"]], ["minecraft"])


class SnapshotDbTests(BackupAreaCase):
    def test_snapshot_db_writes_to_common_area_and_prunes(self) -> None:
        self._make_db(self.settings.db_path)
        stamps = [
            datetime(2026, 12, 1, 0, 0, 0, tzinfo=timezone.utc),
            datetime(2026, 12, 2, 0, 0, 0, tzinfo=timezone.utc),
            datetime(2026, 12, 3, 0, 0, 0, tzinfo=timezone.utc),
        ]
        paths = []
        for stamp in stamps:
            with mock.patch.object(db, "utcnow", return_value=stamp):
                paths.append(attribution.snapshot_db(self.settings, label="retag"))
        project = self.root / "agents"
        remaining = sorted(path.name for path in project.iterdir())
        self.assertEqual(
            remaining,
            [
                "agents.sqlite.pre-retag-20261202-000000.sqlite",
                "agents.sqlite.pre-retag-20261203-000000.sqlite",
            ],
        )
        for path in paths:
            self.assertEqual(path.parent, project)
        self.assertFalse(any(name.endswith(("-wal", "-shm")) for name in remaining))
        self.assertTrue(self.settings.db_path.is_file())
        # snapshot content is a valid SQLite database
        conn = sqlite3.connect(str(project / "agents.sqlite.pre-retag-20261203-000000.sqlite"))
        try:
            self.assertEqual(conn.execute("select count(*) from t").fetchone()[0], 1)
        finally:
            conn.close()

    def test_backup_create_default_lands_in_common_area(self) -> None:
        self._make_db(self.settings.db_path)
        for name in ("org", "agents", "shared", "projects"):
            (self.home / name).mkdir(parents=True, exist_ok=True)
        info = backup.create(self.settings)
        created = Path(info["path"])
        self.assertEqual(created.parent, self.root / "agents")
        self.assertTrue(created.is_file())
        listed = backup.list_backups(self.settings)
        self.assertIn(str(created), [item["path"] for item in listed])


class MigrateTests(BackupAreaCase):
    def _fixture(self) -> None:
        projects = self.home.parent
        self._touch(projects / "minecraft" / "backups" / "world-20261231T090000Z.tar.gz", b"m")
        self._touch(projects / "delve-deploy" / "backups" / "delve-20261231T082000Z.db", b"d")
        self._touch(
            projects / "ot-python-production" / "backups" / "otsys_production_20261224T213855.dump",
            b"p",
        )
        (projects / "ot-python-production" / "db-backups").mkdir(parents=True)
        self._touch(projects / "ot-python-snapshots" / "otsys_production.dump", b"s")
        self._touch(projects / "ot-python-snapshots" / "restore-home-db.sh", b"#!/bin/sh\n")
        self._touch(self.base / ".local" / "share" / "towerrpg-backups" / "towerrpg-state-1.trpgbak", b"t")
        self._touch(self.base / "towerrpg-backups-mirror" / "towerrpg-state-1.trpgbak", b"t")
        self._touch(self.root / "agents.sqlite.pre-old.sqlite", b"a")

    def test_migrate_dry_run_does_not_move(self) -> None:
        self._fixture()
        result = backup_area.migrate(self.settings)
        self.assertTrue(result["dry_run"])
        self.assertTrue((self.home.parent / "minecraft" / "backups" / "world-20261231T090000Z.tar.gz").exists())
        self.assertFalse((self.root / "minecraft").exists())
        self.assertEqual(result["errors"], [])

    def test_migrate_apply_moves_and_symlinks_idempotently(self) -> None:
        self._fixture()
        result = backup_area.migrate(self.settings, apply=True)
        self.assertEqual(result["errors"], [])
        projects = self.home.parent
        minecraft_backups = projects / "minecraft" / "backups"
        self.assertTrue(minecraft_backups.is_symlink())
        self.assertEqual(minecraft_backups.resolve(), (self.root / "minecraft").resolve())
        self.assertTrue((self.root / "minecraft" / "world-20261231T090000Z.tar.gz").is_file())
        # a script writing through the old path lands in the common area
        (minecraft_backups / "world-new.tar.gz").write_bytes(b"new")
        self.assertTrue((self.root / "minecraft" / "world-new.tar.gz").is_file())

        delve_backups = projects / "delve-deploy" / "backups"
        self.assertTrue(delve_backups.is_symlink())
        self.assertTrue((self.root / "delve" / "delve-20261231T082000Z.db").is_file())

        # two directories mapped to one project merge into the same common dir
        ot_backups = projects / "ot-python-production" / "backups"
        ot_empty = projects / "ot-python-production" / "db-backups"
        self.assertTrue(ot_backups.is_symlink())
        self.assertEqual(ot_backups.resolve(), (self.root / "ot-python-production").resolve())
        self.assertEqual(ot_empty.resolve(), (self.root / "ot-python-production").resolve())

        # loose file moved and old path left as a symlink for restore scripts
        dump = projects / "ot-python-snapshots" / "otsys_production.dump"
        self.assertTrue(dump.is_symlink())
        self.assertEqual(dump.resolve(), (self.root / "ot-python-snapshots" / "otsys_production.dump").resolve())
        self.assertFalse((projects / "ot-python-snapshots" / "restore-home-db.sh").is_symlink())

        # old runtime/backups loose files moved into agents/
        self.assertTrue((self.root / "agents" / "agents.sqlite.pre-old.sqlite").is_file())

        # towerrpg primary and mirror are both inside the common area
        trpg = self.base / ".local" / "share" / "towerrpg-backups"
        self.assertTrue(trpg.is_symlink())
        self.assertTrue((self.root / "towerrpg" / "towerrpg-state-1.trpgbak").is_file())
        self.assertTrue((self.root / "towerrpg-mirror" / "towerrpg-state-1.trpgbak").is_file())

        second = backup_area.migrate(self.settings, apply=True)
        self.assertEqual(second["errors"], [])
        self.assertTrue(all(action["action"] == "already" for action in second["actions"]))
        self.assertTrue((self.root / "minecraft" / "world-20261231T090000Z.tar.gz").is_file())


class CliTests(BackupAreaCase):
    def test_cli_check_and_prune_round_trip(self) -> None:
        self._touch(self.root / "minecraft" / "world-20261231T090000Z.tar.gz", b"new", age_hours=1)
        self._touch(self.root / "minecraft" / "world-20261202T090000Z.tar.gz", b"mid", age_hours=200)
        self._touch(self.root / "minecraft" / "world-20261201T090000Z.tar.gz", b"old", age_hours=400)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(["--home", str(self.home), "backup", "check"])
        self.assertEqual(code, 0)
        self.assertIn("minecraft", out.getvalue())
        self.assertIn("FRESH", out.getvalue())

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(["--home", str(self.home), "backup", "prune", "--project", "minecraft"])
        self.assertEqual(code, 0)
        self.assertIn("DRY-RUN", out.getvalue())
        self.assertTrue((self.root / "minecraft" / "world-20261201T090000Z.tar.gz").exists())

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(
                ["--home", str(self.home), "backup", "prune", "--project", "minecraft", "--apply"]
            )
        self.assertEqual(code, 0)
        self.assertIn("APPLIED", out.getvalue())
        self.assertFalse((self.root / "minecraft" / "world-20261201T090000Z.tar.gz").exists())

    def test_cli_put_and_migrate_dry_run(self) -> None:
        source = self._touch(self.base / "delve-20261231T082000Z.db", b"d")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(
                ["--home", str(self.home), "backup", "put", "delve", str(source), "--move"]
            )
        self.assertEqual(code, 0)
        self.assertTrue((self.root / "delve" / "delve-20261231T082000Z.db").is_file())
        self.assertFalse(source.exists())

        self._touch(self.home.parent / "minecraft" / "backups" / "world-x.tar.gz", b"m")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(["--home", str(self.home), "backup", "migrate"])
        self.assertEqual(code, 0)
        self.assertIn("DRY-RUN", out.getvalue())
        self.assertFalse((self.home.parent / "minecraft" / "backups").is_symlink())


if __name__ == "__main__":
    unittest.main()
