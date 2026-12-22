"""Deploy-path tests: reviewed panel bind and drop-in drift detection.

Run with:  python3 -m unittest system.tests.test_deploy -v
"""

from __future__ import annotations

import contextlib
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import cli, deploy
from agentsctl.config import ConfigError, Org, Settings, valid_web_host

REPO = Path(__file__).resolve().parents[2]


class DeployBindTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="agents-deploy-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        (self.home / "system" / "deploy").mkdir(parents=True)
        shutil.copy(
            REPO / "system" / "deploy" / deploy.WEB_TEMPLATE,
            self.home / "system" / "deploy" / deploy.WEB_TEMPLATE,
        )
        self.settings = Settings.load(self.home, env={})

    def org(self, web: dict | None = None) -> Org:
        return Org(
            agents={},
            projects={},
            schedules=[],
            defaults={},
            source=self.home / "system" / "config" / "org.json",
            web=web or {},
        )

    def test_default_renders_loopback(self) -> None:
        text = deploy.rendered_web_unit(self.settings, self.org())
        self.assertIn("--host 127.0.0.1 --port 8787", text)
        self.assertNotIn("0.0.0.0", text)

    def test_web_unit_follows_the_supervisor_lifecycle(self) -> None:
        # The daemon skips ensure_web when this unit is enabled, so a supervisor
        # restart has to carry the panel or the old build keeps serving.
        text = deploy.rendered_web_unit(self.settings, self.org())
        self.assertIn("PartOf=agentsctl.service", text)

    def test_non_loopback_config_renders_exposed_bind(self) -> None:
        org = self.org({"host": "0.0.0.0", "port": 8787})
        text = deploy.rendered_web_unit(self.settings, org)
        self.assertIn("--host 0.0.0.0 --port 8787", text)
        report = deploy.check(self.settings, org)
        self.assertFalse(report["bind"]["loopback"])
        self.assertEqual(report["bind"]["host"], "0.0.0.0")

    def test_render_is_idempotent(self) -> None:
        path, changed = deploy.write_rendered_unit(self.settings, self.org())
        self.assertTrue(changed)
        again, changed_again = deploy.write_rendered_unit(self.settings, self.org())
        self.assertEqual(path, again)
        self.assertFalse(changed_again)
        self.assertIn("--host 127.0.0.1", again.read_text(encoding="utf-8"))

    def test_injected_web_host_is_rejected(self) -> None:
        config = self.home / "system" / "config" / "org.json"
        config.parent.mkdir(parents=True)
        config.write_text(
            json.dumps(
                {
                    "web": {"host": "0.0.0.0 --port 1\nExecStart=/bin/true", "port": 8787},
                    "agents": {"main": {"profile": "agents/main"}},
                }
            ),
            encoding="utf-8",
        )
        with self.assertRaises(ConfigError):
            Org.load(config)

    def test_web_host_token_validation(self) -> None:
        for good in ("127.0.0.1", "0.0.0.0", "::1", "localhost", "panel.internal", "host-1.example"):
            self.assertTrue(valid_web_host(good), good)
        for bad in ("", " ", "0.0.0.0 --port 1\nExecStart=/bin/true", "--host", "-x", "a b", "a\nb"):
            self.assertFalse(valid_web_host(bad), repr(bad))

    def test_is_loopback_matches_exact_addresses_only(self) -> None:
        self.assertTrue(deploy.is_loopback("127.0.0.1"))
        self.assertTrue(deploy.is_loopback("127.5.5.5"))
        self.assertTrue(deploy.is_loopback("::1"))
        self.assertFalse(deploy.is_loopback("127.0.0.1.evil.com"))
        self.assertFalse(deploy.is_loopback("0.0.0.0"))

    def test_invalid_web_port_is_rejected(self) -> None:
        config = self.home / "system" / "config" / "org.json"
        config.parent.mkdir(parents=True)
        config.write_text(
            json.dumps(
                {
                    "web": {"host": "127.0.0.1", "port": 70000},
                    "agents": {"main": {"profile": "agents/main"}},
                }
            ),
            encoding="utf-8",
        )
        with self.assertRaises(ConfigError):
            Org.load(config)


class DeployCliTest(unittest.TestCase):
    """`agentsctl deploy check` must not mask an invalid org.json."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="agents-deploy-cli-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        (self.home / "system" / "deploy").mkdir(parents=True)
        shutil.copy(
            REPO / "system" / "deploy" / deploy.WEB_TEMPLATE,
            self.home / "system" / "deploy" / deploy.WEB_TEMPLATE,
        )
        self.unit_dir = self.tmp / "units"
        self.unit_dir.mkdir()
        self.config = self.home / "system" / "config" / "org.json"
        self.config.parent.mkdir(parents=True)

    def _run(self, argv: list[str]) -> tuple[int, str]:
        out = io.StringIO()
        with mock.patch.dict("os.environ", {"AGENTSCTL_UNIT_DIRS": str(self.unit_dir)}):
            with contextlib.redirect_stdout(out):
                code = cli.main(["--home", str(self.home), *argv])
        return code, out.getvalue()

    def _invalid_config(self) -> None:
        self.config.write_text(
            json.dumps(
                {
                    "web": {"host": "127.0.0.1", "port": 70000},
                    "agents": {"main": {"profile": "agents/main"}},
                }
            ),
            encoding="utf-8",
        )

    def test_check_surfaces_invalid_config_as_error(self) -> None:
        self._invalid_config()
        code, output = self._run(["deploy", "check", "--json"])
        report = json.loads(output)
        self.assertEqual(code, 1)
        self.assertFalse(report["ok"])
        self.assertIn("web.port", report["error"])

    def test_check_text_mode_exits_nonzero_on_invalid_config(self) -> None:
        self._invalid_config()
        code, output = self._run(["deploy", "check"])
        self.assertEqual(code, 1)
        self.assertIn("web.port", output)

    def test_json_flag_before_subcommand_is_honoured(self) -> None:
        self.config.write_text(json.dumps({"agents": {"main": {"profile": "agents/main"}}}), encoding="utf-8")
        code, output = self._run(["deploy", "--json", "check"])
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(output)["ok"])


class DeployDriftTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="agents-drift-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        (self.home / "system" / "deploy").mkdir(parents=True)
        shutil.copy(
            REPO / "system" / "deploy" / deploy.WEB_TEMPLATE,
            self.home / "system" / "deploy" / deploy.WEB_TEMPLATE,
        )
        self.unit_dir = self.tmp / "units"
        self.unit_dir.mkdir()
        self.settings = Settings.load(self.home, env={})
        self.org = Org(
            agents={},
            projects={},
            schedules=[],
            defaults={},
            source=self.home / "system" / "config" / "org.json",
        )

    def _dropin(self, unit: str, relative: str, body: str) -> Path:
        path = self.unit_dir / f"{unit}.d" / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
        return path

    def test_no_dropins_is_clean(self) -> None:
        with mock.patch.dict("os.environ", {"AGENTSCTL_UNIT_DIRS": str(self.unit_dir)}):
            report = deploy.check(self.settings, self.org)
        self.assertTrue(report["ok"])
        self.assertEqual(report["dropins"], [])

    def test_scan_covers_every_agentsctl_service_d(self) -> None:
        expected = [
            self._dropin("agentsctl.service", "a.conf", "[Service]\nEnvironment=A=1\n"),
            self._dropin("agentsctl-web.service", "b.conf", "[Service]\nEnvironment=B=1\n"),
            self._dropin("agentsctl-extra.service", "c.conf", "[Service]\nEnvironment=C=1\n"),
        ]
        self._dropin("other.service", "ignored.conf", "[Service]\nEnvironment=D=1\n")
        with mock.patch.dict("os.environ", {"AGENTSCTL_UNIT_DIRS": str(self.unit_dir)}):
            report = deploy.check(self.settings, self.org)
        self.assertEqual(sorted(item["path"] for item in report["dropins"]), sorted(str(p) for p in expected))

    def test_unit_dirs_include_systemd_user_and_run(self) -> None:
        dirs = deploy.unit_dirs()
        for path in ("/etc/systemd/user", "/run/systemd/user", "/run/systemd/system"):
            self.assertIn(Path(path), dirs)

    def test_unexpected_network_conf_is_drift(self) -> None:
        path = self._dropin(
            "agentsctl-web.service",
            "network.conf",
            "[Service]\nExecStart=\nExecStart=/home/user/projects/agents/agentsctl web --host 0.0.0.0 --port 8787\n",
        )
        with mock.patch.dict("os.environ", {"AGENTSCTL_UNIT_DIRS": str(self.unit_dir)}):
            report = deploy.check(self.settings, self.org)
        self.assertFalse(report["ok"])
        self.assertEqual([item["path"] for item in report["dropins"]], [str(path)])
        overrides = {item["key"]: item for item in report["dropins"][0]["overrides"]}
        self.assertIn("ExecStart", overrides)
        self.assertIn("0.0.0.0", overrides["ExecStart"]["dropin"])
        self.assertIn(str(path), deploy.describe_dropin(report["dropins"][0]))


if __name__ == "__main__":
    unittest.main()
