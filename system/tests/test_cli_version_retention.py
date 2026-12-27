"""Retention of side-by-side Copilot CLI installs under ``runtime/cli``.

Run with:  python3 -m unittest system.tests.test_cli_version_retention -v
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import db, retention, version_pin  # noqa: E402
from agentsctl.config import Settings  # noqa: E402

ALL_VERSIONS = [
    "1.0.117",
    "1.0.118-2",
    "1.0.119",
    "1.0.120",
    "1.0.121",
    "1.0.122",
    "1.0.123",
    "1.0.125",
    "1.0.127",
    "1.0.129",
]


class CliVersionPruneTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.root = self.home / "runtime" / "cli"
        self.root.mkdir(parents=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _install(self, *versions: str) -> None:
        for version in versions:
            prefix = self.root / version / "node_modules" / "@github" / "copilot"
            prefix.mkdir(parents=True)
            (prefix / "package.json").write_text(
                json.dumps({"name": "@github/copilot", "version": version}),
                encoding="utf-8",
            )

    def test_keeps_pinned_plus_last_three_and_removes_older(self) -> None:
        self._install(*ALL_VERSIONS)

        dry = version_pin.prune_versions(
            self.root, pinned="1.0.129", keep_previous=3, dry_run=True
        )

        self.assertEqual(
            dry["kept"], ["1.0.129", "1.0.127", "1.0.125", "1.0.123"]
        )
        self.assertEqual(
            dry["would_remove"],
            ["1.0.122", "1.0.121", "1.0.120", "1.0.119", "1.0.118-2", "1.0.117"],
        )
        self.assertEqual(dry["removed"], [])
        self.assertEqual(dry["freed_bytes"], 0)
        self.assertGreater(dry["would_free_bytes"], 0)
        self.assertEqual(len(list(self.root.iterdir())), len(ALL_VERSIONS))

        real = version_pin.prune_versions(
            self.root, pinned="1.0.129", keep_previous=3
        )

        self.assertEqual(
            real["kept"], ["1.0.129", "1.0.127", "1.0.125", "1.0.123"]
        )
        self.assertEqual(real["removed"], dry["would_remove"])
        self.assertEqual(real["freed_bytes"], dry["would_free_bytes"])
        self.assertEqual(sorted(p.name for p in self.root.iterdir()),
                         ["1.0.123", "1.0.125", "1.0.127", "1.0.129"])
        self.assertIn("1.0.129", sorted(p.name for p in self.root.iterdir()))

        again = version_pin.prune_versions(
            self.root, pinned="1.0.129", keep_previous=3
        )
        self.assertEqual(again["removed"], [])
        self.assertEqual(again["freed_bytes"], 0)
        self.assertEqual(len(list(self.root.iterdir())), 4)

    def test_pinned_version_never_removed_even_when_older(self) -> None:
        self._install(*ALL_VERSIONS)

        report = version_pin.prune_versions(
            self.root, pinned="1.0.117", keep_previous=3
        )

        self.assertIn("1.0.117", report["kept"])
        self.assertNotIn("1.0.117", report["removed"])
        self.assertTrue((self.root / "1.0.117").is_dir())
        self.assertEqual(
            report["kept"], ["1.0.129", "1.0.127", "1.0.125", "1.0.117"]
        )
        self.assertEqual(len(list(self.root.iterdir())), 4)

    def test_agent_cli_version_pin_is_kept_and_warned(self) -> None:
        self._install(*ALL_VERSIONS)

        report = version_pin.prune_versions(
            self.root,
            pinned="1.0.129",
            keep_previous=3,
            agent_pins={"ops": "1.0.120", "frontend": "1.0.127"},
        )

        self.assertIn("1.0.120", report["kept"])
        self.assertIn("1.0.127", report["kept"])
        self.assertTrue((self.root / "1.0.120").is_dir())
        self.assertEqual(report["agent_pins"]["1.0.120"], ["ops"])
        self.assertEqual(len(report["warnings"]), 1)
        self.assertIn("1.0.120", report["warnings"][0])
        self.assertIn("ops", report["warnings"][0])
        self.assertNotIn("1.0.127", " ".join(report["warnings"]))

    def test_keep_previous_is_configurable_and_zero_keeps_only_pinned(self) -> None:
        self._install(*ALL_VERSIONS)

        one = version_pin.prune_versions(
            self.root, pinned="1.0.129", keep_previous=1, dry_run=True
        )
        self.assertEqual(one["kept"], ["1.0.129", "1.0.127"])

        zero = version_pin.prune_versions(
            self.root, pinned="1.0.129", keep_previous=0
        )
        self.assertEqual(zero["kept"], ["1.0.129"])
        self.assertEqual([p.name for p in self.root.iterdir()], ["1.0.129"])

    def test_non_version_entries_are_untouched(self) -> None:
        self._install(*ALL_VERSIONS)
        (self.root / "notes").mkdir()
        (self.root / "README").write_text("keep\n", encoding="utf-8")

        report = version_pin.prune_versions(
            self.root, pinned="1.0.129", keep_previous=3
        )

        self.assertNotIn("notes", report["would_remove"])
        self.assertNotIn("README", report["would_remove"])
        self.assertTrue((self.root / "notes").is_dir())
        self.assertTrue((self.root / "README").is_file())


class CliVersionRetentionIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.root = self.settings.runtime_dir / "cli"
        self.root.mkdir(parents=True)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def _write_org(self, retention_block: dict | None, agents: dict | None = None) -> None:
        config = {"agents": agents or {}}
        if retention_block is not None:
            config["retention"] = retention_block
        path = self.home / "system" / "config" / "org.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(config), encoding="utf-8")

    def _install(self, *versions: str) -> None:
        for version in versions:
            prefix = self.root / version / "node_modules" / "@github" / "copilot"
            prefix.mkdir(parents=True)
            (prefix / "payload.bin").write_bytes(b"x" * 128)

    def test_retention_prune_enforces_cap_dry_run_and_real(self) -> None:
        self._write_org({"cli_versions": {"enabled": True, "keep_previous": 1}})
        pinned = version_pin.pinned_version()
        self.assertIsNotNone(pinned)
        older = ["1.0.117", "1.0.118-2", "1.0.119", "1.0.120"]
        self._install(*older, pinned)

        dry = retention.prune(self.conn, self.settings, days=30, dry_run=True)

        cli = dry["cli_versions"]
        self.assertTrue(cli["dry_run"])
        self.assertEqual(cli["kept"], [pinned, older[-1]])
        self.assertEqual(cli["would_remove"], list(reversed(older[:-1])))
        self.assertEqual(cli["removed"], [])
        self.assertEqual(len(list(self.root.iterdir())), 5)

        real = retention.prune(self.conn, self.settings, days=30)

        cli = real["cli_versions"]
        self.assertFalse(cli["dry_run"])
        self.assertEqual(sorted(p.name for p in self.root.iterdir()),
                         sorted([pinned, older[-1]]))
        self.assertGreater(cli["freed_bytes"], 0)
        self.assertEqual(cli["freed_bytes"], dry["cli_versions"]["would_free_bytes"])

    def test_retention_keeps_agent_cli_version_pin_and_warns(self) -> None:
        self._write_org(
            {"cli_versions": {"enabled": True, "keep_previous": 1}},
            agents={"ops": {"cli_version": "1.0.118-2"}},
        )
        pinned = version_pin.pinned_version()
        self.assertIsNotNone(pinned)
        self._install("1.0.118-2", "1.0.120", "1.0.123", pinned)

        report = retention.prune(self.conn, self.settings, days=30)

        cli = report["cli_versions"]
        self.assertIn("1.0.118-2", cli["kept"])
        self.assertTrue((self.root / "1.0.118-2").is_dir())
        self.assertTrue((self.root / pinned).is_dir())
        self.assertTrue((self.root / "1.0.123").is_dir())
        self.assertFalse((self.root / "1.0.120").is_dir())
        self.assertTrue(any("1.0.118-2" in warning for warning in cli["warnings"]))

    def test_retention_cli_versions_can_be_disabled(self) -> None:
        self._write_org({"cli_versions": {"enabled": False, "keep_previous": 0}})
        pinned = version_pin.pinned_version()
        self.assertIsNotNone(pinned)
        self._install("1.0.117", pinned)

        report = retention.prune(self.conn, self.settings, days=30)

        self.assertEqual(report["cli_versions"], {"enabled": False, "skipped": True})
        self.assertEqual(len(list(self.root.iterdir())), 2)


if __name__ == "__main__":
    unittest.main()
