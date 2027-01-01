"""Project-services allowlist, status API and safe systemctl action tests.

Run with:  python3 -m unittest system.tests.test_project_services -v
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import db, project_services, web  # noqa: E402
from agentsctl.config import ConfigError, Org, Settings  # noqa: E402
from system.tests.web_peers import LanPeer  # noqa: E402

SECRET = "super-secret-env-value-should-never-leak"
TOKEN = "panel-secret-token"


def base_org(projects: dict) -> dict:
    return {
        "agents": {"main": {"role": "Chief"}, "pm": {"role": "Lead"}},
        "projects": projects,
        "schedules": [],
    }


class FakeSystemctl:
    """Argv-only fake runner that records every invocation."""

    def __init__(self, units: dict | None = None, *, action_rc: dict | None = None,
                 after_action: dict | None = None, timeout: set | None = None):
        self.units = dict(units or {})
        self.action_rc = dict(action_rc or {})
        self.after_action = dict(after_action or {})
        self.timeout = set(timeout or ())
        self.calls: list[list[str]] = []

    def action_calls(self) -> list[list[str]]:
        return [call for call in self.calls if "show" not in call]

    def __call__(self, argv: list[str], timeout: float):
        self.calls.append(list(argv))
        if "show" in argv:
            unit = argv[argv.index("show") + 1]
            props = self.units.get(unit)
            if props is None:
                return SimpleNamespace(
                    returncode=0,
                    stdout=f"LoadState=not-found\nEnvironment={SECRET}\n",
                    stderr="",
                )
            lines = [f"{key}={value}" for key, value in props.items()]
            lines.append(f"Environment={SECRET}")
            return SimpleNamespace(returncode=0, stdout="\n".join(lines) + "\n", stderr=SECRET)
        action = next(token for token in argv if token in project_services.ALLOWED_ACTIONS)
        unit = argv[-1]
        if (action, unit) in self.timeout or unit in self.timeout:
            raise subprocess.TimeoutExpired(argv, timeout)
        if unit in self.after_action:
            self.units[unit] = self.after_action[unit]
        rc = self.action_rc.get((action, unit), 0)
        return SimpleNamespace(returncode=rc, stdout="", stderr=f"failed {SECRET}")


class ProjectServicesTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        conn = db.connect(self.settings.db_path)
        db.init_db(conn)
        conn.close()
        self.org_doc = base_org({
            "alpha": {
                "repo": "o/alpha",
                "site": "home",
                "services": [
                    {"id": "alpha-web", "label": "Alpha web", "unit": "alpha-web.service"},
                    {"id": "alpha-worker", "label": "Alpha worker", "unit": "alpha-worker.service"},
                    {"id": "alpha-failed", "label": "Alpha failed", "unit": "alpha-failed.service"},
                    {"id": "alpha-unknown", "label": "Alpha unknown", "unit": "alpha-unknown.service"},
                ],
            },
            "plain": {"repo": "o/plain", "site": "home"},
            "office-app": {
                "repo": "o/office",
                "site": "office",
                "services": [
                    {"id": "office-web", "label": "Office web", "unit": "office-web.service"},
                ],
            },
        })
        self.write_org(self.org_doc)
        self.org = Org.load(self.settings.org_config_path)
        self._servers: list[ThreadingHTTPServer] = []
        self._opener = build_opener(ProxyHandler({}))

    def write_org(self, doc: dict) -> None:
        path = self.settings.org_config_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(doc), encoding="utf-8")

    def tearDown(self) -> None:
        for httpd in self._servers:
            httpd.shutdown()
            httpd.server_close()

    def load_org(self, doc: dict) -> Org:
        self.write_org(doc)
        return Org.load(self.settings.org_config_path)

    def serve(self, *, lan: bool = False, runner=None, env: dict | None = None) -> str:
        merged_env = dict(env or {})
        settings = Settings(home=self.home, file_env={}, env=merged_env)
        bases = (LanPeer, web.Handler) if lan else (web.Handler,)
        attrs = {
            "settings": settings,
            "org": self.org,
            "project_service_runner": runner,
        }
        bound = type("BoundHandler", bases, attrs)
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), bound)
        httpd.daemon_threads = True
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self._servers.append(httpd)
        return f"http://127.0.0.1:{httpd.server_address[1]}"

    def request(self, method: str, url: str, payload: dict | None = None,
                headers: dict | None = None) -> tuple[int, bytes, dict]:
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers = {**(headers or {}), "Content-Type": "application/json"}
        request = Request(url, data=data, method=method, headers=headers or {})
        try:
            with self._opener.open(request, timeout=5) as response:
                return response.status, response.read(), dict(response.headers)
        except HTTPError as exc:
            return exc.code, exc.read() or b"{}", dict(exc.headers)

    # -- registry validation --------------------------------------------
    def test_registry_accepts_valid_and_rejects_duplicates_and_bad_units(self) -> None:
        org = self.load_org(base_org({
            "alpha": {
                "repo": "o/alpha",
                "site": "home",
                "services": [
                    {"id": "web", "label": "Web", "unit": "alpha-web.service"},
                ],
            },
        }))
        self.assertEqual(
            org.projects["alpha"].services,
            [{"id": "web", "label": "Web", "unit": "alpha-web.service"}],
        )
        bad_cases = [
            [{"id": "web", "label": "Web", "unit": "alpha-web.service"},
             {"id": "web", "label": "Again", "unit": "other.service"}],
            [{"id": "web", "label": "Web", "unit": "alpha-web.service"},
             {"id": "other", "label": "Other", "unit": "alpha-web.service"}],
            [{"id": "web", "label": "Web", "unit": "alpha-web.service; rm -rf /"}],
            [{"id": "web", "label": "Web", "unit": "../escape.service"}],
            [{"id": "web", "label": "Web", "unit": "-bad.service"}],
            [{"id": "web", "label": "Web", "unit": "agentsctl.service"}],
            [{"id": "web", "label": "Web", "unit": "agentsctl-web.service"}],
            [{"id": "web", "label": "Web", "unit": "not-a-unit"}],
            [{"id": "Web", "label": "Web", "unit": "alpha-web.service"}],
            [{"id": "web", "label": "", "unit": "alpha-web.service"}],
            [{"id": "web", "label": "Web", "unit": "alpha-web.service", "secret": "x"}],
            {"id": "web", "label": "Web", "unit": "alpha-web.service"},
        ]
        for services in bad_cases:
            with self.subTest(services=services):
                with self.assertRaises(ConfigError):
                    self.load_org(base_org({
                        "alpha": {"repo": "o/alpha", "services": services},
                    }))
        with self.assertRaises(ConfigError):
            self.load_org(base_org({
                "one": {"services": [{"id": "web", "label": "Web", "unit": "same.service"}]},
                "two": {"services": [{"id": "web", "label": "Web", "unit": "same.service"}]},
            }))

    def test_registry_accepts_optional_port_and_rejects_invalid_ports(self) -> None:
        org = self.load_org(base_org({
            "alpha": {
                "repo": "o/alpha",
                "site": "home",
                "services": [
                    {"id": "web", "label": "Web", "unit": "alpha-web.service", "port": 8788},
                    {"id": "worker", "label": "Worker", "unit": "alpha-worker.service"},
                ],
            },
        }))
        self.assertEqual(
            org.projects["alpha"].services,
            [
                {"id": "web", "label": "Web", "unit": "alpha-web.service", "port": 8788},
                {"id": "worker", "label": "Worker", "unit": "alpha-worker.service"},
            ],
        )
        for bad_port in (0, 65536, -1, True, False, "8788", 8788.0, [8788], {"port": 8788}):
            with self.subTest(port=bad_port):
                with self.assertRaises(ConfigError):
                    self.load_org(base_org({
                        "alpha": {
                            "repo": "o/alpha",
                            "services": [
                                {"id": "web", "label": "Web", "unit": "alpha-web.service",
                                 "port": bad_port},
                            ],
                        },
                    }))

    def test_shipped_registry_seeds_only_home_project_units(self) -> None:
        shipped = Org.load(Path(__file__).resolve().parents[1] / "config" / "org.json")
        mapped = {slug: project for slug, project in shipped.projects.items() if project.services}
        self.assertIn("minecraft", mapped)
        self.assertIn("showcase", mapped)
        self.assertIn("labyrinth", mapped)
        self.assertIn("delve", mapped)
        self.assertIn("chess-trainer", mapped)
        self.assertIn("towerrpg", mapped)
        for slug, project in mapped.items():
            self.assertEqual(project.site, "home", slug)
            for service in project.services:
                self.assertTrue(service["unit"].endswith(".service"), service)
                self.assertFalse(service["unit"].startswith("agentsctl"), service)
        delve_services = {item["id"]: item for item in mapped["delve"].services}
        self.assertEqual(set(delve_services), {"delve", "delve-backup"})
        self.assertEqual(delve_services["delve"]["unit"], "delve.service")
        self.assertEqual(delve_services["delve"]["port"], 8090)
        self.assertEqual(delve_services["delve-backup"]["unit"], "delve-backup.service")
        self.assertNotIn("port", delve_services["delve-backup"])
        chess_services = {item["id"]: item for item in mapped["chess-trainer"].services}
        self.assertEqual(set(chess_services), {"chess-trainer", "chess-trainer-backup"})
        self.assertEqual(chess_services["chess-trainer"]["unit"], "chess-trainer.service")
        self.assertEqual(chess_services["chess-trainer"]["port"], 8791)
        self.assertEqual(chess_services["chess-trainer-backup"]["unit"], "chess-trainer-backup.service")
        self.assertNotIn("port", chess_services["chess-trainer-backup"])
        tower_services = {item["id"]: item for item in mapped["towerrpg"].services}
        self.assertEqual(set(tower_services), {"towerrpg", "towerrpg-health", "towerrpg-backup"})
        self.assertEqual(tower_services["towerrpg"]["unit"], "towerrpg.service")
        self.assertEqual(tower_services["towerrpg"]["port"], 8792)
        self.assertEqual(tower_services["towerrpg-health"]["unit"], "towerrpg-health.service")
        self.assertNotIn("port", tower_services["towerrpg-health"])
        self.assertEqual(tower_services["towerrpg-backup"]["unit"], "towerrpg-backup.service")
        self.assertNotIn("port", tower_services["towerrpg-backup"])
        keel_services = {item["id"]: item for item in mapped["keel"].services}
        self.assertEqual(set(keel_services), {"keel-web"})
        self.assertEqual(keel_services["keel-web"]["unit"], "keel-web.service")
        self.assertEqual(keel_services["keel-web"]["port"], 8794)
        for slug in ("upstream-app", "showcase-local", "agents"):
            self.assertEqual(shipped.projects[slug].services, [], slug)

    def test_shipped_delve_registry_reports_port_and_active_status(self) -> None:
        shipped_doc = json.loads(
            (Path(__file__).resolve().parents[1] / "config" / "org.json").read_text(encoding="utf-8")
        )
        self.org = self.load_org(shipped_doc)
        runner = FakeSystemctl({
            "delve.service": {
                "LoadState": "loaded", "ActiveState": "active",
                "SubState": "running", "UnitFileState": "enabled",
            },
            "delve-backup.service": {
                "LoadState": "loaded", "ActiveState": "inactive",
                "SubState": "dead", "UnitFileState": "static",
            },
        })
        base = self.serve(runner=runner)
        code, raw, _ = self.request("GET", base + "/api/projects/services?project=delve")
        self.assertEqual(code, 200)
        project = json.loads(raw)["projects"]["delve"]
        self.assertTrue(project["controllable"])
        services = {item["id"]: item for item in project["services"]}
        self.assertEqual(services["delve"]["port"], 8090)
        self.assertEqual(services["delve"]["status"], "active")
        self.assertEqual(services["delve"]["substate"], "running")
        self.assertEqual(services["delve-backup"]["status"], "inactive")
        self.assertNotIn("port", services["delve-backup"])

    def test_shipped_chess_registry_reports_port_and_active_status(self) -> None:
        shipped_doc = json.loads(
            (Path(__file__).resolve().parents[1] / "config" / "org.json").read_text(encoding="utf-8")
        )
        self.org = self.load_org(shipped_doc)
        runner = FakeSystemctl({
            "chess-trainer.service": {
                "LoadState": "loaded", "ActiveState": "active",
                "SubState": "running", "UnitFileState": "enabled",
            },
            "chess-trainer-backup.service": {
                "LoadState": "loaded", "ActiveState": "inactive",
                "SubState": "dead", "UnitFileState": "static",
            },
        })
        base = self.serve(runner=runner)
        code, raw, _ = self.request("GET", base + "/api/projects/services?project=chess-trainer")
        self.assertEqual(code, 200)
        project = json.loads(raw)["projects"]["chess-trainer"]
        self.assertTrue(project["controllable"])
        services = {item["id"]: item for item in project["services"]}
        self.assertEqual(services["chess-trainer"]["port"], 8791)
        self.assertEqual(services["chess-trainer"]["status"], "active")
        self.assertEqual(services["chess-trainer"]["substate"], "running")
        self.assertEqual(services["chess-trainer-backup"]["status"], "inactive")
        self.assertNotIn("port", services["chess-trainer-backup"])

    def test_shipped_towerrpg_registry_reports_port_and_active_status(self) -> None:
        shipped_doc = json.loads(
            (Path(__file__).resolve().parents[1] / "config" / "org.json").read_text(encoding="utf-8")
        )
        self.org = self.load_org(shipped_doc)
        runner = FakeSystemctl({
            "towerrpg.service": {
                "LoadState": "loaded", "ActiveState": "active",
                "SubState": "running", "UnitFileState": "enabled",
            },
            "towerrpg-health.service": {
                "LoadState": "loaded", "ActiveState": "inactive",
                "SubState": "dead", "UnitFileState": "static",
            },
            "towerrpg-backup.service": {
                "LoadState": "loaded", "ActiveState": "inactive",
                "SubState": "dead", "UnitFileState": "static",
            },
        })
        base = self.serve(runner=runner)
        code, raw, _ = self.request("GET", base + "/api/projects/services?project=towerrpg")
        self.assertEqual(code, 200)
        project = json.loads(raw)["projects"]["towerrpg"]
        self.assertTrue(project["controllable"])
        services = {item["id"]: item for item in project["services"]}
        self.assertEqual(set(services), {"towerrpg", "towerrpg-health", "towerrpg-backup"})
        self.assertEqual(services["towerrpg"]["port"], 8792)
        self.assertEqual(services["towerrpg"]["status"], "active")
        self.assertEqual(services["towerrpg"]["substate"], "running")
        self.assertEqual(services["towerrpg-health"]["status"], "inactive")
        self.assertNotIn("port", services["towerrpg-health"])
        self.assertEqual(services["towerrpg-backup"]["status"], "inactive")
        self.assertNotIn("port", services["towerrpg-backup"])

    # -- status listing --------------------------------------------------
    def test_status_lists_projects_services_and_never_queries_remote(self) -> None:
        runner = FakeSystemctl({
            "alpha-web.service": {
                "LoadState": "loaded", "ActiveState": "active",
                "SubState": "running", "UnitFileState": "enabled",
            },
            "alpha-worker.service": {
                "LoadState": "loaded", "ActiveState": "inactive",
                "SubState": "dead", "UnitFileState": "disabled",
            },
            "alpha-failed.service": {
                "LoadState": "loaded", "ActiveState": "failed",
                "SubState": "failed", "UnitFileState": "enabled",
            },
        })
        base = self.serve(runner=runner)
        code, raw, headers = self.request("GET", base + "/api/projects/services")
        self.assertEqual(code, 200)
        self.assertNotIn("Access-Control-Allow-Origin", headers)
        payload = json.loads(raw)
        self.assertEqual(payload["site"], "home")
        projects = payload["projects"]
        self.assertEqual(set(projects), {"alpha", "office-app", "plain"})
        services = {item["id"]: item for item in projects["alpha"]["services"]}
        self.assertEqual(services["alpha-web"]["status"], "active")
        self.assertEqual(services["alpha-web"]["substate"], "running")
        self.assertEqual(services["alpha-web"]["unit_file"], "enabled")
        self.assertEqual(services["alpha-worker"]["status"], "inactive")
        self.assertEqual(services["alpha-failed"]["status"], "failed")
        self.assertEqual(services["alpha-unknown"]["status"], "unknown")
        self.assertEqual(projects["plain"]["services"], [])
        self.assertTrue(projects["plain"]["controllable"])
        office = projects["office-app"]
        self.assertFalse(office["controllable"])
        self.assertIn("office", office["reason"])
        self.assertEqual(office["services"][0]["status"], "unknown")
        self.assertFalse(office["services"][0]["controllable"])
        # Remote project unit is never handed to systemctl.
        self.assertFalse(any("office-web.service" in call for call in runner.calls))
        self.assertNotIn(SECRET, raw.decode("utf-8"))
        self.assertNotIn("Environment=", raw.decode("utf-8"))

    def test_status_reports_optional_port_and_action_payload_is_unchanged(self) -> None:
        self.org = self.load_org(base_org({
            "alpha": {
                "repo": "o/alpha",
                "site": "home",
                "services": [
                    {"id": "alpha-web", "label": "Alpha web", "unit": "alpha-web.service",
                     "port": 8788},
                    {"id": "alpha-worker", "label": "Alpha worker",
                     "unit": "alpha-worker.service"},
                ],
            },
        }))
        runner = FakeSystemctl({
            "alpha-web.service": {
                "LoadState": "loaded", "ActiveState": "active",
                "SubState": "running", "UnitFileState": "enabled",
            },
            "alpha-worker.service": {
                "LoadState": "loaded", "ActiveState": "inactive",
                "SubState": "dead", "UnitFileState": "disabled",
            },
        })
        base = self.serve(runner=runner)
        code, raw, _ = self.request("GET", base + "/api/projects/services?project=alpha")
        self.assertEqual(code, 200)
        services = {item["id"]: item for item in json.loads(raw)["projects"]["alpha"]["services"]}
        self.assertEqual(services["alpha-web"]["port"], 8788)
        self.assertEqual(services["alpha-web"]["status"], "active")
        self.assertNotIn("port", services["alpha-worker"])
        self.assertEqual(
            set(services["alpha-worker"]),
            {"id", "label", "unit", "status", "substate", "unit_file",
             "load_state", "controllable", "detail"},
        )
        code, raw, _ = self.request("POST", base + "/api/projects/services/action", {
            "project": "alpha", "service": "alpha-web",
            "action": "restart", "confirm": True,
        })
        self.assertEqual(code, 200, raw)
        payload = json.loads(raw)
        self.assertEqual(set(payload["service"]), {"id", "label", "unit"})
        self.assertNotIn("port", payload["status"])

    def test_status_filter_rejects_unknown_project(self) -> None:
        runner = FakeSystemctl()
        base = self.serve(runner=runner)
        code, raw, _ = self.request("GET", base + "/api/projects/services?project=missing")
        self.assertEqual(code, 404)
        self.assertIn(b"unknown project", raw)
        code, raw, _ = self.request("GET", base + "/api/projects/services?project=plain")
        self.assertEqual(code, 200)
        self.assertEqual(set(json.loads(raw)["projects"]), {"plain"})

    # -- action validation and safety -----------------------------------
    def test_action_requires_confirm_valid_enum_and_allowlisted_unit(self) -> None:
        runner = FakeSystemctl({"alpha-web.service": {
            "LoadState": "loaded", "ActiveState": "active",
            "SubState": "running", "UnitFileState": "enabled",
        }})
        base = self.serve(runner=runner)
        url = base + "/api/projects/services/action"
        bad = [
            {"project": "alpha", "service": "alpha-web", "action": "restart"},
            {"project": "alpha", "service": "alpha-web", "action": "restart", "confirm": False},
            {"project": "alpha", "service": "alpha-web", "action": "enable", "confirm": True},
            {"project": "alpha", "service": "alpha-web", "action": "restart; rm -rf /", "confirm": True},
            {"project": "alpha", "unit": "alpha-web.service --now", "action": "restart", "confirm": True},
            {"project": "alpha", "unit": "../alpha-web.service", "action": "restart", "confirm": True},
            {"project": "alpha", "service": "not-registered", "action": "restart", "confirm": True},
            {"project": "alpha", "service": "alpha-web", "action": "restart", "confirm": True,
             "command": "rm -rf /"},
            {"project": "missing", "service": "alpha-web", "action": "restart", "confirm": True},
            {"project": "alpha", "service": "alpha-web", "action": "restart", "confirm": True,
             "unit": "alpha-worker.service"},
        ]
        for payload in bad:
            with self.subTest(payload=payload):
                code, raw, _ = self.request("POST", url, payload)
                self.assertGreaterEqual(code, 400)
                self.assertLess(code, 600)
                self.assertIn(b"error", raw)
        self.assertEqual(runner.action_calls(), [])

    def test_action_rejects_office_project_without_systemctl(self) -> None:
        runner = FakeSystemctl()
        base = self.serve(runner=runner)
        code, raw, _ = self.request("POST", base + "/api/projects/services/action", {
            "project": "office-app", "service": "office-web",
            "action": "restart", "confirm": True,
        })
        self.assertEqual(code, 409)
        self.assertIn(b"office", raw)
        self.assertEqual(runner.calls, [])

    # -- successful actions ---------------------------------------------
    def test_start_stop_restart_execute_argv_systemctl_and_return_fresh_status(self) -> None:
        runner = FakeSystemctl({
            "alpha-web.service": {
                "LoadState": "loaded", "ActiveState": "inactive",
                "SubState": "dead", "UnitFileState": "enabled",
            },
        }, after_action={
            "alpha-web.service": {
                "LoadState": "loaded", "ActiveState": "active",
                "SubState": "running", "UnitFileState": "enabled",
            },
        })
        base = self.serve(runner=runner)
        url = base + "/api/projects/services/action"
        for action in ("start", "restart", "stop"):
            with self.subTest(action=action):
                runner.calls.clear()
                code, raw, _ = self.request("POST", url, {
                    "project": "alpha", "service": "alpha-web",
                    "action": action, "confirm": True,
                })
                self.assertEqual(code, 200, raw)
                payload = json.loads(raw)
                self.assertTrue(payload["ok"])
                self.assertEqual(payload["project"], "alpha")
                self.assertEqual(payload["service"]["unit"], "alpha-web.service")
                self.assertEqual(payload["action"], action)
                self.assertEqual(payload["status"]["status"], "active")
                self.assertEqual(payload["status"]["substate"], "running")
                self.assertNotIn(SECRET, raw.decode("utf-8"))
                action_calls = runner.action_calls()
                self.assertEqual(len(action_calls), 1)
                self.assertEqual(
                    action_calls[0],
                    ["systemctl", "--user", action, "alpha-web.service"],
                )
        # Unit lookup by unit name works too.
        code, raw, _ = self.request("POST", url, {
            "project": "alpha", "unit": "alpha-web.service",
            "action": "restart", "confirm": True,
        })
        self.assertEqual(code, 200, raw)

    def test_action_error_timeout_and_failed_unit_are_structured(self) -> None:
        runner = FakeSystemctl({
            "alpha-web.service": {
                "LoadState": "loaded", "ActiveState": "active",
                "SubState": "running", "UnitFileState": "enabled",
            },
            "alpha-worker.service": {
                "LoadState": "loaded", "ActiveState": "inactive",
                "SubState": "dead", "UnitFileState": "enabled",
            },
            "alpha-failed.service": {
                "LoadState": "loaded", "ActiveState": "inactive",
                "SubState": "dead", "UnitFileState": "enabled",
            },
        }, action_rc={("restart", "alpha-web.service"): 1},
           after_action={"alpha-worker.service": {
               "LoadState": "loaded", "ActiveState": "failed",
               "SubState": "failed", "UnitFileState": "enabled",
           }},
           timeout={("restart", "alpha-failed.service")})
        base = self.serve(runner=runner)
        url = base + "/api/projects/services/action"

        code, raw, _ = self.request("POST", url, {
            "project": "alpha", "service": "alpha-web",
            "action": "restart", "confirm": True,
        })
        self.assertEqual(code, 502)
        failed = json.loads(raw)
        self.assertFalse(failed["ok"])
        self.assertEqual(failed["code"], "action_failed")
        self.assertIn("exit 1", failed["error"])
        self.assertNotIn(SECRET, raw.decode("utf-8"))

        code, raw, _ = self.request("POST", url, {
            "project": "alpha", "service": "alpha-worker",
            "action": "start", "confirm": True,
        })
        self.assertEqual(code, 409)
        unit_failed = json.loads(raw)
        self.assertEqual(unit_failed["code"], "unit_failed")
        self.assertEqual(unit_failed["status"]["status"], "failed")

        code, raw, _ = self.request("POST", url, {
            "project": "alpha", "service": "alpha-failed",
            "action": "restart", "confirm": True,
        })
        self.assertEqual(code, 504)
        timeout = json.loads(raw)
        self.assertEqual(timeout["code"], "timeout")
        self.assertIn("timed out", timeout["error"])

    # -- auth and CSRF ---------------------------------------------------
    def test_action_requires_panel_token_for_lan_and_same_origin(self) -> None:
        runner = FakeSystemctl({"alpha-web.service": {
            "LoadState": "loaded", "ActiveState": "active",
            "SubState": "running", "UnitFileState": "enabled",
        }})
        base = self.serve(lan=True, runner=runner, env={"AGENTS_WEB_TOKEN": TOKEN})
        code, raw, _ = self.request("GET", base + "/api/projects/services")
        self.assertEqual(code, 401)
        self.assertNotIn(b"alpha-web.service", raw)
        code, raw, _ = self.request(
            "GET", base + "/api/projects/services",
            headers={"X-Agents-Token": TOKEN},
        )
        self.assertEqual(code, 200)
        self.assertIn(b"alpha-web.service", raw)

        payload = {"project": "alpha", "service": "alpha-web",
                   "action": "restart", "confirm": True}
        code, raw, _ = self.request("POST", base + "/api/projects/services/action", payload)
        self.assertEqual(code, 401)
        self.assertEqual(runner.action_calls(), [])

        code, raw, _ = self.request(
            "POST", base + "/api/projects/services/action", payload,
            headers={"X-Agents-Token": TOKEN, "Origin": "https://evil.example"},
        )
        self.assertEqual(code, 403)
        self.assertIn(b"cross-origin", raw)
        self.assertEqual(runner.action_calls(), [])

        code, raw, headers = self.request(
            "POST", base + "/api/projects/services/action", payload,
            headers={"X-Agents-Token": TOKEN},
        )
        self.assertEqual(code, 200, raw)
        self.assertNotIn("Access-Control-Allow-Origin", headers)
        self.assertEqual(len(runner.action_calls()), 1)

    def test_action_audits_without_secrets(self) -> None:
        runner = FakeSystemctl({"alpha-web.service": {
            "LoadState": "loaded", "ActiveState": "active",
            "SubState": "running", "UnitFileState": "enabled",
        }})
        base = self.serve(runner=runner)
        code, _, _ = self.request("POST", base + "/api/projects/services/action", {
            "project": "alpha", "service": "alpha-web",
            "action": "restart", "confirm": True,
        })
        self.assertEqual(code, 200)
        conn = db.connect(self.settings.db_path)
        try:
            rows = conn.execute("SELECT action, detail_json FROM audit").fetchall()
        finally:
            conn.close()
        self.assertIn("project.service.action", {row["action"] for row in rows})
        text = "\n".join(row["detail_json"] for row in rows)
        self.assertNotIn(SECRET, text)


if __name__ == "__main__":
    unittest.main()
