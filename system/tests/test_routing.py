"""Location boundary: an agents-repo request redirects to its owning site."""

from __future__ import annotations

import contextlib
import dataclasses
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

for _ambient in [key for key in os.environ if key.startswith("AGENTS_")]:
    del os.environ[_ambient]

from agentsctl import cli, db, docs, inbox, routing  # noqa: E402
from agentsctl.config import AgentConfig, ConfigError, Org, ProjectConfig, Settings  # noqa: E402
from agentsctl.models import AgentResult  # noqa: E402


def _org(**project_overrides) -> Org:
    project = ProjectConfig(
        slug="agents",
        repo="Qwarkster/agents",
        path="/home/user/projects/agents",
        lead="ops",
        contributors=["main"],
        pr_triage=False,
        site="home",
        scope="maintenance",
    )
    for key, value in project_overrides.items():
        setattr(project, key, value)
    return Org(
        agents={
            "main": AgentConfig(name="main", role="Chief of Staff"),
            "ops": AgentConfig(name="ops", role="Infra"),
            "pm": AgentConfig(name="pm", role="Lead"),
        },
        projects={
            "agents": project,
            "upstream-app": ProjectConfig(
                slug="upstream-app", repo="example-org/UpstreamApp", lead="pm", pr_triage=True
            ),
        },
        schedules=[],
        defaults={},
        source=Path("/tmp/org.json"),
    )


class RouteClassifyTests(unittest.TestCase):
    def test_deliverable_agents_request_redirects_to_home(self) -> None:
        decision = routing.classify(
            _org(),
            project_slug="agents",
            subject="Add a new endpoint to agentsctl",
            body="Implement it and open a PR on Qwarkster/agents.",
            site="office",
        )
        self.assertTrue(decision.redirect)
        self.assertEqual(decision.owner, "home")
        self.assertEqual(decision.peer, "home")
        self.assertIn("[ACTION][agents]", routing.redirect_subject("Add a new endpoint"))

    def test_read_install_and_panel_carve_outs_stay_local(self) -> None:
        org = _org()
        for body in (
            "Read the repo and explain the scheduler",
            "Update the local install with ./agentsctl init",
            "Restart the panel and check the binary",
        ):
            with self.subTest(body=body):
                decision = routing.classify(
                    org,
                    project_slug="agents",
                    subject="agents repo upkeep",
                    body=body,
                    site="office",
                )
                self.assertFalse(decision.redirect)
                self.assertIsNotNone(decision.carve_out)

    def test_registry_site_mismatch_redirects_without_a_repo_field(self) -> None:
        org = _org()
        org.projects["agents-local"] = ProjectConfig(
            slug="agents-local", path="/home/user/projects/agents", site="home", scope="maintenance"
        )
        decision = routing.classify(
            org,
            project_slug="agents-local",
            subject="Add a new endpoint to agentsctl",
            body="Implement it and open a PR.",
            site="office",
        )
        self.assertTrue(decision.redirect)
        self.assertEqual(decision.owner, "home")

    def test_upstream_app_office_hours_gate(self) -> None:
        from datetime import datetime, timezone

        from agentsctl.config import LocationWindow

        org = _org()
        office_window = LocationWindow(
            days=(0, 1, 2, 3, 4),
            start_minute=8 * 60,
            end_minute=18 * 60,
            tz="America/New_York",
        )
        org.locations = {"office": office_window}
        org.projects["upstream-app"].exclusive_window = "office"
        org.projects["upstream-app-home"] = ProjectConfig(
            slug="upstream-app-home",
            repo="example-org/UpstreamApp",
            path="/home/user/projects/UpstreamApp",
            lead="pm",
            site="home",
            exclusive_window="office",
            scope="deliverable",
        )
        # Monday 15:00 UTC is 10:00 America/New_York: inside the office window.
        business = datetime(2026, 12, 21, 15, 0, tzinfo=timezone.utc)
        # Monday 02:00 UTC is Sunday 21:00 America/New_York: outside it.
        off_hours = datetime(2026, 12, 21, 2, 0, tzinfo=timezone.utc)
        home_business = routing.classify(
            org, project_slug="upstream-app-home", subject="Fix the parser",
            body="Implement it.", site="home", now=business,
        )
        self.assertTrue(home_business.redirect)
        self.assertEqual(home_business.owner, "office")
        office_business = routing.classify(
            org, project_slug="upstream-app-home", subject="Fix the parser",
            body="Implement it.", site="office", now=business,
        )
        self.assertFalse(office_business.redirect)
        home_off = routing.classify(
            org, project_slug="upstream-app-home", subject="Fix the parser",
            body="Implement it.", site="home", now=off_hours,
        )
        self.assertFalse(home_off.redirect)
        self.assertEqual(home_off.owner, "home")
        office_off = routing.classify(
            org, project_slug="upstream-app-home", subject="Fix the parser",
            body="Implement it.", site="office", now=off_hours,
        )
        self.assertTrue(office_off.redirect)
        self.assertEqual(office_off.owner, "home")

    def test_upstream_app_routing_is_unchanged(self) -> None:
        decision = routing.classify(
            _org(),
            project_slug="upstream-app",
            subject="Fix the parser",
            body="Implement and open a PR.",
            site="office",
        )
        self.assertFalse(decision.redirect)

    def test_local_owner_is_never_redirected(self) -> None:
        decision = routing.classify(
            _org(), project_slug="agents", subject="Fix a bug", body="Implement it.", site="home"
        )
        self.assertFalse(decision.redirect)

    def test_office_site_field_does_not_make_the_agents_repo_office_owned(self) -> None:
        # Bootstrap writes the run's location into a project's `site`, so an
        # office row for its local install can say `site: office`. Ownership of
        # Qwarkster/agents is still home's.
        decision = routing.classify(
            _org(site="office", scope="deliverable"),
            project_slug="agents",
            subject="Add a new endpoint to agentsctl",
            body="Implement it and open a PR.",
            site="office",
        )
        self.assertTrue(decision.redirect)
        self.assertEqual(decision.owner, "home")

    def test_office_install_carve_out_survives_a_deliverable_site_row(self) -> None:
        decision = routing.classify(
            _org(site="office", scope="deliverable"),
            project_slug="agents",
            subject="agents repo upkeep",
            body="Update the local install with ./agentsctl init",
            site="office",
        )
        self.assertFalse(decision.redirect)
        self.assertEqual(decision.carve_out, "install")

    def test_repo_less_local_checkout_row_is_home_owned(self) -> None:
        checkout = str(Path(__file__).resolve().parents[2])
        org = _org()
        org.projects["agents-local"] = ProjectConfig(
            slug="agents-local", path=checkout, site="office", scope="deliverable"
        )
        decision = routing.classify(
            org,
            project_slug="agents-local",
            subject="Add a new endpoint to agentsctl",
            body="Implement it.",
            site="office",
        )
        self.assertTrue(decision.redirect)
        self.assertEqual(decision.owner, "home")


class SchedulerBoundaryTests(unittest.TestCase):
    def test_cross_site_tick_returns_the_redirect(self) -> None:
        from agentsctl import scheduler

        decision = scheduler._externally_owned_tick(
            _org(site="office", scope="deliverable"),
            {"project": "agents", "subject": "Add a feature", "body": "Implement it."},
            "office",
        )
        self.assertIsNotNone(decision)
        self.assertEqual(decision.owner, "home")

    def test_local_install_tick_is_not_redirected(self) -> None:
        from agentsctl import scheduler

        decision = scheduler._externally_owned_tick(
            _org(site="office"),
            {"project": "agents", "subject": "Upkeep", "body": "Update the local install."},
            "office",
        )
        self.assertIsNone(decision)

    def test_tick_without_a_project_is_not_redirected(self) -> None:
        from agentsctl import scheduler

        self.assertIsNone(
            scheduler._externally_owned_tick(_org(), {"subject": "no project"}, "office")
        )


class HomeDispatchWindowTests(unittest.TestCase):
    def test_owner_at_switches_on_the_office_window(self) -> None:
        from datetime import datetime, timezone

        from agentsctl.config import LocationWindow

        org = _org()
        org.locations = {
            "office": LocationWindow(
                days=(0, 1, 2, 3, 4), start_minute=8 * 60, end_minute=18 * 60,
                tz="America/New_York",
            )
        }
        org.projects["upstream-app-home"] = ProjectConfig(
            slug="upstream-app-home", repo="example-org/UpstreamApp", site="home",
            exclusive_window="office", scope="deliverable",
        )
        project = org.projects["upstream-app-home"]
        business = datetime(2026, 12, 21, 15, 0, tzinfo=timezone.utc)
        off_hours = datetime(2026, 12, 21, 2, 0, tzinfo=timezone.utc)
        self.assertEqual(routing.owner_at(org, project, now=business), "office")
        self.assertEqual(routing.owner_at(org, project, now=off_hours), "home")

    def test_home_next_action_to_upstream_app_is_refused_in_window(self) -> None:
        from datetime import datetime, timezone
        from test_core import OrgTestCase
        from agentsctl import runner
        from agentsctl.config import LocationWindow

        class Case(OrgTestCase):
            def runTest(self) -> None:
                org = dataclasses.replace(
                    self.org,
                    agents={
                        "main": self.agent,
                        "implementer": AgentConfig(name="implementer", role="Engineer"),
                    },
                    projects={
                        "upstream-app-home": ProjectConfig(
                            slug="upstream-app-home", repo="example-org/UpstreamApp",
                            site="home", exclusive_window="office", scope="deliverable",
                        )
                    },
                    locations={
                        "office": LocationWindow(
                            days=(0, 1, 2, 3, 4), start_minute=8 * 60,
                            end_minute=18 * 60, tz="America/New_York",
                        )
                    },
                )
                message_id = self.enqueue(
                    type="task", subject="delegate it", project="upstream-app-home"
                )
                result = AgentResult.from_dict(
                    {
                        "status": "done",
                        "summary": "delegating",
                        "next_actions": [
                            {
                                "to": "implementer",
                                "type": "task",
                                "subject": "Fix the parser",
                                "body": "Implement it.",
                                "project": "upstream-app-home",
                            }
                        ],
                    }
                )
                business = datetime(2026, 12, 21, 15, 0, tzinfo=timezone.utc)
                failures: list[dict] = []
                created = runner._enqueue_actions(
                    self.conn, org, AgentConfig(name="main"),
                    self.message_row(message_id), result, self.mailbox,
                    run_id="run_window", failures=failures, site="home",
                    now=business,
                )
                self.assertEqual(created, [])
                self.assertEqual(failures[0]["reason"], "office_window")
                rows = self.conn.execute(
                    "SELECT COUNT(*) FROM messages WHERE project = 'upstream-app-home' "
                    "AND recipient = 'implementer'"
                ).fetchone()
                self.assertEqual(rows[0], 0)
                off_hours = datetime(2026, 12, 21, 2, 0, tzinfo=timezone.utc)
                created = runner._enqueue_actions(
                    self.conn, org, AgentConfig(name="main"),
                    self.message_row(message_id), result, self.mailbox,
                    run_id="run_window_off", failures=[],
                    site="home", now=off_hours,
                )
                self.assertEqual(len(created), 1)
                rows = self.conn.execute(
                    "SELECT COUNT(*) FROM messages WHERE project = 'upstream-app-home' "
                    "AND recipient = 'implementer'"
                ).fetchone()
                self.assertEqual(rows[0], 1)

        case = Case()
        case.setUp()
        try:
            case.runTest()
        finally:
            case.tearDown()


class RegistryLoadTests(unittest.TestCase):
    def test_shipped_registry_gates_upstream_app_on_office_hours(self) -> None:
        shipped = Path(__file__).resolve().parents[2] / "system" / "config" / "org.json"
        org = Org.load(shipped)
        self.assertEqual(org.projects["upstream-app"].exclusive_window, "office")
        self.assertIsNone(org.projects["upstream-app-home"].exclusive_window)
        self.assertTrue(org.projects["upstream-app-home"].pr_triage)
        self.assertIn("office", org.locations)

    def test_site_and_scope_load_from_registry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "org.json"
            path.write_text(
                json.dumps(
                    {
                        "agents": {"main": {"role": "Chief of Staff"}},
                        "projects": {
                            "agents": {
                                "repo": "Qwarkster/agents",
                                "path": "/x",
                                "site": "home",
                                "scope": "maintenance",
                                "pr_triage": False,
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            org = Org.load(path)
            self.assertEqual(org.projects["agents"].site, "home")
            self.assertEqual(org.projects["agents"].scope, "maintenance")
            self.assertFalse(org.projects["agents"].pr_triage)

    def test_legacy_managed_by_still_loads_as_site(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "org.json"
            path.write_text(
                json.dumps(
                    {
                        "agents": {"main": {"role": "Chief of Staff"}},
                        "projects": {
                            "agents": {
                                "repo": "Qwarkster/agents",
                                "managed_by": "home",
                                "scope": "maintenance",
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(Org.load(path).projects["agents"].site, "home")

    def test_conflicting_site_and_managed_by_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "org.json"
            path.write_text(
                json.dumps(
                    {
                        "agents": {"main": {"role": "Chief of Staff"}},
                        "projects": {
                            "agents": {
                                "site": "home",
                                "managed_by": "office",
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError):
                Org.load(path)

    def test_bad_scope_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "org.json"
            path.write_text(
                json.dumps(
                    {
                        "agents": {"main": {"role": "Chief of Staff"}},
                        "projects": {"agents": {"scope": "sometimes"}},
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(Exception):
                Org.load(path)


class SendRedirectTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(
            home=self.home,
            file_env={},
            env={
                "AGENTS_LOCATION": "office",
                "AGENTS_LOCATION_PEERS": "home=agents@example.com",
            },
        )
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.mailbox = inbox.Mailbox(self.settings.mail_dir)
        self.org = _org()

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def _send(self, **overrides):
        args = mock.Mock(
            to="main",
            sender="human",
            type="task",
            subject="Add a feature to agentsctl",
            body="Implement it and open a PR on Qwarkster/agents.",
            body_file=None,
            project="agents",
            priority="normal",
            reply_to=None,
            root_id=None,
            idempotency_key="route-test",
            max_attempts=None,
            expects_reply=False,
            runner="job",
            run=False,
            json=True,
            allow_local=False,
            sha=None,
            pr=None,
            force=False,
            allow_ack=False,
            operator=True,
            depends_on=None,
            gate_deadline=None,
        )
        for key, value in overrides.items():
            setattr(args, key, value)
        buffer = io.StringIO()
        with mock.patch.object(
            cli, "_open", return_value=(self.settings, self.org, self.conn, self.mailbox)
        ), contextlib.redirect_stdout(buffer):
            code = cli.cmd_send(args)
        return code, buffer.getvalue()

    def test_agents_request_redirects_and_dispatches_nothing_locally(self) -> None:
        code, output = self._send()
        self.assertEqual(code, 0)
        payload = json.loads(output)
        self.assertTrue(payload["redirected"])
        self.assertEqual(payload["owner"], "home")
        self.assertEqual(payload["peer_address"], "agents@example.com")
        fresh = db.connect(self.settings.db_path)
        try:
            count = fresh.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        finally:
            fresh.close()
        self.assertEqual(count, 0, "no local worker message may be enqueued")

    def test_inferred_project_redirects_before_enqueue(self) -> None:
        code, output = self._send(
            project=None,
            subject="Fix /home/user/projects/agents/x.py",
        )
        self.assertEqual(code, 0)
        payload = json.loads(output)
        self.assertTrue(payload["redirected"])
        self.assertEqual(payload["project"], "agents")
        self.assertEqual(payload["owner"], "home")
        fresh = db.connect(self.settings.db_path)
        try:
            count = fresh.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        finally:
            fresh.close()
        self.assertEqual(count, 0, "no local worker message may be enqueued")

    def test_allow_local_keeps_a_carve_out_local(self) -> None:
        code, output = self._send(
            subject="Update the local install", body="Run agentsctl init.", allow_local=True
        )
        self.assertEqual(code, 0)
        payload = json.loads(output)
        self.assertFalse(payload.get("redirected", False))
        self.assertEqual(payload["to"], "main")


class ListingTests(unittest.TestCase):
    def test_docs_payload_exposes_site(self) -> None:
        payload = docs.projects_payload(Path("/tmp"), _org())
        entry = next(item for item in payload["projects"] if item["slug"] == "agents")
        self.assertEqual(entry["site"], "home")
        self.assertEqual(entry["owner"], "home")
        self.assertEqual(entry["scope"], "maintenance")

    def test_cli_summary_exposes_site(self) -> None:
        summary = cli._projects_summary(_org())
        self.assertIn("agents (owner=home, scope=maintenance)", summary)
        self.assertIn("upstream-app (owner=local, scope=deliverable)", summary)


if __name__ == "__main__":
    unittest.main()
