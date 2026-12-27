"""Typed top-level org.json schema enforced by Org.load (Track 1, option C).

Run with:  python3 -m unittest system.tests.test_org_json_schema -v
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import backlog, cli  # noqa: E402
from agentsctl.config import (  # noqa: E402
    ConfigError,
    ORG_CONFIG_NO_DEFAULT,
    ORG_CONFIG_TOP_LEVEL_TYPES,
    Org,
    Settings,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
SHIPPED = REPO_ROOT / "system" / "config" / "org.json"


class OrgJsonSchemaTests(unittest.TestCase):
    def _write(self, tmp: str, data: object) -> Path:
        path = Path(tmp) / "org.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_shipped_defaults_load_under_the_typed_schema(self) -> None:
        data = json.loads(SHIPPED.read_text(encoding="utf-8"))
        org = Org.load(SHIPPED)
        self.assertEqual(org.source, SHIPPED)
        self.assertTrue(org.agents)
        for key, value in data.items():
            self.assertIn(key, ORG_CONFIG_TOP_LEVEL_TYPES)
            self.assertIsInstance(value, ORG_CONFIG_TOP_LEVEL_TYPES[key])

    def test_schema_covers_every_audited_key(self) -> None:
        data = json.loads(SHIPPED.read_text(encoding="utf-8"))
        report = backlog.org_config_audit(data)
        self.assertTrue(report["ok"])
        self.assertEqual(report["counts"]["unread"], 0)
        self.assertEqual(report["read_with_no_default"], sorted(ORG_CONFIG_NO_DEFAULT))
        self.assertEqual(report["defaults_with_no_reader"], [])
        self.assertEqual(report["unread"], 0)
        for row in report["keys"]:
            self.assertIn(row["key"], ORG_CONFIG_TOP_LEVEL_TYPES)

    def test_shipped_schedules_live_in_their_own_store(self) -> None:
        org_data = json.loads(SHIPPED.read_text(encoding="utf-8"))
        store_path = SHIPPED.with_name("schedules.json")
        self.assertEqual(org_data["schedules"], [])
        store = json.loads(store_path.read_text(encoding="utf-8"))
        ids = {item.get("id") for item in store if isinstance(item, dict)}
        self.assertNotIn("sched_status_update_away_20261219", ids)
        self.assertNotIn("sched_status_update_away_cleanup_20261219", ids)
        org = Org.load(SHIPPED)
        self.assertEqual(len(org.schedules), len(store))
        self.assertIn("sched_office_catch_up", {item.get("id") for item in org.schedules})
        catch_up = next(item for item in org.schedules if item.get("id") == "sched_office_catch_up")
        self.assertEqual(catch_up["location"], "office")
        self.assertTrue(catch_up["outside_window"])

    def test_host_config_loader_uses_sibling_schedule_store(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            shipped_dir = home / "system" / "config"
            shipped_dir.mkdir(parents=True)
            shipped = shipped_dir / "org.json"
            shipped.write_text(
                json.dumps({"agents": {"main": {}}, "projects": {}, "schedules": []}),
                encoding="utf-8",
            )
            (shipped_dir / "schedules.json").write_text(
                json.dumps(
                    [
                        {
                            "id": "sched_shipped",
                            "agent": "main",
                            "every": "1h",
                            "subject": "shipped",
                        }
                    ]
                ),
                encoding="utf-8",
            )
            overlay = home / "org.office.json"
            overlay.write_text(
                json.dumps({"agents": {"pm": {}}, "projects": {}, "schedules": []}),
                encoding="utf-8",
            )
            (home / "schedules.json").write_text(
                json.dumps(
                    [
                        {
                            "id": "sched_office",
                            "agent": "pm",
                            "location": "office",
                            "outside_window": True,
                            "cron": "30 7 * * mon-fri",
                            "tz": "America/New_York",
                            "subject": "office",
                        }
                    ]
                ),
                encoding="utf-8",
            )
            org = Org.load(overlay)
            self.assertEqual([item["id"] for item in org.schedules], ["sched_office"])
            self.assertEqual(org.schedules[0]["location"], "office")
            self.assertTrue(org.schedules[0]["outside_window"])

    def test_cli_config_validates_shipped_and_host_loader(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            shipped_dir = home / "system" / "config"
            shipped_dir.mkdir(parents=True)
            shipped = shipped_dir / "org.json"
            shipped.write_text(
                json.dumps(
                    {
                        "agents": {"main": {}},
                        "projects": {},
                        "schedules": [],
                    }
                ),
                encoding="utf-8",
            )
            (shipped_dir / "schedules.json").write_text(
                json.dumps(
                    [
                        {
                            "id": "sched_shipped",
                            "agent": "main",
                            "every": "1h",
                            "subject": "shipped",
                        }
                    ]
                ),
                encoding="utf-8",
            )
            overlay = home / "org.office.json"
            overlay.write_text(
                json.dumps({"agents": {"pm": {}}, "projects": {}, "schedules": []}),
                encoding="utf-8",
            )
            (home / "schedules.json").write_text(
                json.dumps(
                    [
                        {
                            "id": "sched_office",
                            "agent": "pm",
                            "every": "1h",
                            "subject": "office",
                        }
                    ]
                ),
                encoding="utf-8",
            )
            args = argparse.Namespace(home=str(home), file=str(overlay), json=True, format="json")
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                code = cli.cmd_config(args)
            payload = json.loads(buffer.getvalue())
            self.assertEqual(code, 0, payload)
            self.assertTrue(payload["ok"])
            self.assertTrue(payload["load_ok"])
            self.assertEqual([item["label"] for item in payload["load"]], ["shipped", "host"])
            self.assertEqual([item["schedules"] for item in payload["load"]], [1, 1])
            self.assertEqual(payload["schedule_store"]["schedules"], 1)

    def test_unknown_top_level_key_fails_with_config_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write(
                tmp, {"agents": {"main": {}}, "brand_new_key": {}}
            )
            with self.assertRaisesRegex(
                ConfigError, r"unknown top-level key\(s\): brand_new_key"
            ):
                Org.load(path)

    def test_wrong_top_level_type_fails_with_config_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for key, value, message in (
                ("schedules", {}, "'schedules' must be a list"),
                ("projects", [], "'projects' must be an object"),
                ("provider_lanes", [], "'provider_lanes' must be an object"),
            ):
                path = self._write(tmp, {"agents": {"main": {}}, key: value})
                with self.assertRaisesRegex(ConfigError, re.escape(message)):
                    Org.load(path)

    def test_optional_supported_top_level_keys_still_load(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write(
                tmp,
                {
                    "agents": {"main": {}},
                    "defaults": {"model": "m1"},
                    "fallback_models": ["m1"],
                    "branches": {"prune": {"apply": True}},
                },
            )
            org = Org.load(path)
            self.assertEqual(org.defaults, {"model": "m1"})
            self.assertEqual(org.fallback_models, ["m1"])
            self.assertEqual(org.branches, {"apply": True})

    def test_host_overlay_replaces_whole_blocks_without_merge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            shipped = home / "system" / "config" / "org.json"
            shipped.parent.mkdir(parents=True)
            shipped.write_text(
                json.dumps(
                    {
                        "web": {"port": 8787},
                        "agents": {"main": {}, "implementer": {}},
                        "projects": {
                            "agents": {"repo": "example-org/agents", "lead": "main"},
                            "mine": {"repo": "example-org/mine", "lead": "main"},
                        },
                        "schedules": [
                            {
                                "agent": "main",
                                "every": "1h",
                                "subject": "shipped tick",
                                "body": "shipped",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            overlay = home / "org.office.json"
            overlay.write_text(
                json.dumps(
                    {
                        "agents": {"pm": {"role": "lead"}},
                        "projects": {
                            "office-app": {
                                "repo": "example-org/office-app",
                                "lead": "pm",
                            }
                        },
                        "schedules": [],
                    }
                ),
                encoding="utf-8",
            )
            settings = Settings.load(
                home, env={"AGENTS_ORG_CONFIG": str(overlay)}
            )
            self.assertEqual(settings.org_config_path, overlay.resolve())
            org = Org.load(settings.org_config_path)
            self.assertEqual(set(org.agents), {"pm"})
            self.assertEqual(set(org.projects), {"office-app"})
            self.assertEqual(org.schedules, [])
            self.assertEqual(org.web, {})

    def test_shipped_defaults_still_load_without_overlay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            shipped = home / "system" / "config" / "org.json"
            shipped.parent.mkdir(parents=True)
            shipped.write_text(
                json.dumps(
                    {
                        "agents": {"main": {}},
                        "projects": {},
                        "schedules": [],
                    }
                ),
                encoding="utf-8",
            )
            settings = Settings.load(home, env={})
            self.assertEqual(settings.org_config_path, shipped.resolve())
            org = Org.load(settings.org_config_path)
            self.assertEqual(set(org.agents), {"main"})


if __name__ == "__main__":
    unittest.main()
