"""Project plans: discovery, durable state, CLI/API, guard and plan tick.

Run with:  python3 -m unittest system.tests.test_plans -v
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import cli, db, inbox, plans, scheduler, schedule_store, web  # noqa: E402
from agentsctl.config import Org, Settings  # noqa: E402
from agentsctl.models import Envelope  # noqa: E402
from system.tests.web_peers import LanPeer  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
SHIPPED_ORG = REPO_ROOT / "system" / "config" / "org.json"
SHIPPED_SCHEDULES = REPO_ROOT / "system" / "config" / "schedules.json"
TOKEN = "panel-secret-token"


class PlanTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self._seq = 0
        self._make_checkouts()
        self.org_doc = {
            "agents": {"main": {}, "pm": {}, "ops": {}, "implementer": {}},
            "tool_guards": {"lead_agents": ["main", "pm", "ops"]},
            "projects": {
                "alpha": {
                    "repo": "example-org/alpha",
                    "path": "proj-alpha",
                    "lead": "pm",
                    "site": "home",
                },
                "beta": {
                    "repo": "example-org/beta",
                    "path": "proj-beta",
                    "lead": "pm",
                    "site": "home",
                },
                "plain": {
                    "repo": "example-org/plain",
                    "path": "proj-plain",
                    "lead": "ops",
                    "site": "home",
                },
                "office": {
                    "repo": "example-org/office",
                    "path": "proj-office",
                    "lead": "pm",
                    "site": "office",
                },
            },
            "schedules": [],
        }
        self.write_org(self.org_doc)
        self.org = Org.load(self.settings.org_config_path)
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        db.register_agents(self.conn, self.org, self.home)
        db.register_projects(self.conn, self.org)
        self.mailbox = inbox.Mailbox(self.settings.mail_dir)
        self._servers: list[ThreadingHTTPServer] = []
        self._opener = build_opener(ProxyHandler({}))

    def tearDown(self) -> None:
        for httpd in self._servers:
            httpd.shutdown()
            httpd.server_close()
        self.conn.close()

    def write_org(self, doc: dict) -> None:
        path = self.settings.org_config_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(doc), encoding="utf-8")

    def _write(self, rel: str, text: str) -> Path:
        path = self.home / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def _make_checkouts(self) -> None:
        self._write("proj-alpha/PLAN.md", "# Alpha Root Plan\n\nsteps\n")
        self._write("proj-alpha/README.md", "# Alpha Readme\n")
        self._write("proj-alpha/docs/PLAN.md", "# Alpha Docs Plan\n")
        self._write("proj-alpha/docs/ROADMAP.md", "# Alpha Roadmap\n")
        self._write("proj-alpha/docs/DESIGN.md", "# Design notes\n")
        self._write("proj-alpha/docs/public-sync-plan-2026-12-23.md", "# Sync Plan\n")
        self._write("proj-alpha/docs/plans/epic.md", "# Epic Plan\n")
        self._write("proj-alpha/docs/plans/notes.markdown", "no heading here\n")
        self._write("proj-beta/docs/PLAN.md", "# Beta Plan\n")
        self._write("proj-beta/docs/guide.md", "# Guide\n")
        self._write("proj-plain/README.md", "# Plain\n")
        self._write("proj-office/docs/PLAN.md", "# Office Plan\n")

    def _cli(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--home", str(self.home), "plan", *argv])
        return code, out.getvalue(), err.getvalue()

    def _add_task(
        self,
        *,
        to: str = "implementer",
        project: str | None = "alpha",
        subject: str | None = None,
        refs: dict | None = None,
        state: str | None = None,
        not_before: str | None = None,
    ) -> str:
        self._seq += 1
        message_id = inbox.enqueue(
            self.conn,
            Envelope.from_dict(
                {
                    "to": to,
                    "from": "pm",
                    "type": "task",
                    "subject": subject or f"Advance plan {self._seq}",
                    "body": f"advance plan work item {self._seq}",
                    "project": project,
                    "refs": refs or {},
                }
            ),
            self.mailbox,
            list(self.org.agents),
            org=self.org,
        )
        if state:
            inbox.set_state(self.conn, message_id, state)
        if not_before is not None:
            row = self.conn.execute(
                "SELECT refs_json FROM messages WHERE id = ?", (message_id,)
            ).fetchone()
            refs_doc = db.loads(row["refs_json"], {})
            self.conn.execute(
                "UPDATE messages SET not_before = ?, refs_json = ? WHERE id = ?",
                (not_before, db.dumps(refs_doc), message_id),
            )
            self.conn.commit()
        return message_id

    def _audit_actions(self) -> list[str]:
        return [
            row["action"]
            for row in self.conn.execute("SELECT action FROM audit ORDER BY id").fetchall()
        ]

    def _set_active(self, project: str, path: str, state: str = "active") -> dict:
        return plans.set_state(self.org, self.settings, f"{project}:{path}", state)


class PlanDiscoveryAndStoreTests(PlanTestCase):
    def test_discovery_rule_finds_convention_and_token_docs_only(self) -> None:
        found = plans.discover_plan_docs(self.home / "proj-alpha")
        self.assertEqual(
            found,
            [
                "PLAN.md",
                "docs/PLAN.md",
                "docs/ROADMAP.md",
                "docs/plans/epic.md",
                "docs/plans/notes.markdown",
                "docs/public-sync-plan-2026-12-23.md",
            ],
        )
        self.assertEqual(plans.discover_plan_docs(self.home / "proj-beta"), ["docs/PLAN.md"])
        self.assertEqual(plans.discover_plan_docs(self.home / "proj-plain"), [])

    def test_discovery_skips_symlinks_and_missing_checkouts(self) -> None:
        outside = self._write("outside-secret.md", "# Outside\n")
        link = self.home / "proj-alpha" / "docs" / "linked-plan.md"
        try:
            os.symlink(outside, link)
        except OSError:  # pragma: no cover - platform dependent
            self.skipTest("symlinks unavailable")
        self.assertNotIn("docs/linked-plan.md", plans.discover_plan_docs(self.home / "proj-alpha"))
        self.assertEqual(plans.discover_plan_docs(self.home / "missing"), [])
        self.assertEqual(plans.discover_plan_docs(None), [])

    def test_list_defaults_discovered_plans_to_inactive_and_hides_ignored_state(self) -> None:
        payload = plans.list_payload(self.org, self.settings, project="alpha")
        self.assertEqual(payload["project"], "alpha")
        self.assertEqual(len(payload["plans"]), 6)
        self.assertEqual(payload["counts"]["inactive"], 6)
        self.assertEqual(payload["counts"]["active"], 0)
        first = next(item for item in payload["plans"] if item["path"] == "PLAN.md")
        self.assertEqual(first["id"], "alpha:PLAN.md")
        self.assertEqual(first["title"], "Alpha Root Plan")
        self.assertEqual(first["state"], "inactive")
        self.assertFalse(first["active"])
        self.assertTrue(first["discovered"])
        self.assertFalse(first["registered"])
        self.assertTrue(first["exists"])
        self.assertEqual(first["site"], "home")
        by_project = plans.list_payload(self.org, self.settings)
        self.assertEqual(by_project["counts"]["inactive"], 8)
        self.assertNotIn("plain", {item["project"] for item in by_project["plans"]})

    def test_unknown_project_or_plan_and_invalid_state_are_typed_errors(self) -> None:
        with self.assertRaises(plans.PlanError) as unknown_project:
            plans.list_payload(self.org, self.settings, project="missing")
        self.assertEqual(unknown_project.exception.status, 404)
        self.assertEqual(unknown_project.exception.code, "unknown_project")
        with self.assertRaises(plans.PlanError) as unknown_plan:
            plans.set_state(self.org, self.settings, "alpha:docs/NOPE.md", "active")
        self.assertEqual(unknown_plan.exception.status, 404)
        self.assertEqual(unknown_plan.exception.code, "unknown_plan")
        with self.assertRaises(plans.PlanError) as bad_state:
            self._set_active("alpha", "PLAN.md", "on")
        self.assertEqual(bad_state.exception.status, 400)
        self.assertEqual(bad_state.exception.code, "invalid_state")
        with self.assertRaises(plans.PlanError) as bad_id:
            plans.set_state(self.org, self.settings, "no-colon", "active")
        self.assertEqual(bad_id.exception.status, 400)

    def test_state_persists_atomically_and_previous_state_is_reported(self) -> None:
        first = self._set_active("alpha", "PLAN.md", "active")
        self.assertTrue(first["ok"])
        self.assertEqual(first["previous_state"], "inactive")
        self.assertEqual(first["plan"]["state"], "active")
        self.assertTrue(first["plan"]["active"])
        self.assertEqual(first["plan"]["updated_by"], "cli")
        store_file = self.settings.runtime_dir / "plans.json"
        self.assertTrue(store_file.is_file())
        stored = json.loads(store_file.read_text(encoding="utf-8"))
        entry = stored["plans"]["alpha:PLAN.md"]
        self.assertEqual(entry["state"], "active")
        self.assertEqual(entry["project"], "alpha")
        self.assertEqual(entry["path"], "PLAN.md")
        # A fresh settings/org load sees the durable choice.
        reloaded = Settings(home=self.home, file_env={}, env={})
        org = Org.load(reloaded.org_config_path)
        records = plans.list_payload(org, reloaded, project="alpha")["plans"]
        self.assertEqual(
            next(item for item in records if item["id"] == "alpha:PLAN.md")["state"],
            "active",
        )
        second = self._set_active("alpha", "PLAN.md", "inactive")
        self.assertEqual(second["previous_state"], "active")
        self.assertEqual(second["plan"]["state"], "inactive")
        # No temp files left behind by the atomic write.
        self.assertEqual(
            [p.name for p in self.settings.runtime_dir.glob(".plans.json.*.tmp")], []
        )

    def test_register_pins_non_discovered_doc_and_validates_paths(self) -> None:
        result = plans.register_plan(
            self.org, self.settings, "alpha", "docs/DESIGN.md", state="active"
        )
        self.assertTrue(result["plan"]["registered"])
        self.assertFalse(result["plan"]["discovered"])
        self.assertEqual(result["plan"]["state"], "active")
        listed = plans.list_payload(self.org, self.settings, project="alpha")
        self.assertIn("alpha:docs/DESIGN.md", {item["id"] for item in listed["plans"]})
        self.assertEqual(
            next(item for item in listed["plans"] if item["id"] == "alpha:docs/DESIGN.md")["state"],
            "active",
        )
        # Registering without a state keeps an existing state.
        again = plans.register_plan(self.org, self.settings, "alpha", "docs/DESIGN.md")
        self.assertEqual(again["plan"]["state"], "active")
        for bad_project, bad_path, status in (
            ("missing", "docs/DESIGN.md", 404),
            ("alpha", "docs/NOPE.md", 404),
            ("alpha", "../outside-secret.md", 400),
            ("alpha", "/etc/passwd", 400),
            ("alpha", "docs/DESIGN.txt", 400),
        ):
            with self.subTest(project=bad_project, path=bad_path):
                with self.assertRaises(plans.PlanError) as caught:
                    plans.register_plan(self.org, self.settings, bad_project, bad_path)
                self.assertEqual(caught.exception.status, status)

    def test_ignored_plan_stays_listed_and_is_not_ticked(self) -> None:
        result = self._set_active("alpha", "docs/ROADMAP.md", "ignored")
        self.assertEqual(result["plan"]["state"], "ignored")
        self.assertFalse(result["plan"]["active"])
        records = plans.list_payload(self.org, self.settings, project="alpha")
        counts = records["counts"]
        self.assertEqual(counts["ignored"], 1)
        self.assertEqual(counts["inactive"], 5)
        self.assertIn(
            "alpha:docs/ROADMAP.md", {item["id"] for item in records["plans"]}
        )

    def test_corrupt_store_is_reported_and_left_untouched(self) -> None:
        path = self.settings.runtime_dir / "plans.json"
        path.write_text("{not json", encoding="utf-8")
        with self.assertRaises(plans.PlanError) as caught:
            plans.list_payload(self.org, self.settings)
        self.assertEqual(caught.exception.status, 503)
        self.assertEqual(caught.exception.code, "plan_store_corrupt")
        self.assertEqual(path.read_text(encoding="utf-8"), "{not json")


class PlanCliTests(PlanTestCase):
    def _json(self, *argv: str) -> tuple[int, dict]:
        code, out, _err = self._cli(*argv, "--json")
        return code, json.loads(out)

    def test_plan_list_and_set_cli_persist_and_audit(self) -> None:
        code, payload = self._json("list", "--project", "alpha")
        self.assertEqual(code, 0)
        self.assertEqual(len(payload["plans"]), 6)
        code, payload = self._json("set", "alpha:PLAN.md", "--state", "active")
        self.assertEqual(code, 0)
        self.assertEqual(payload["plan"]["state"], "active")
        self.assertEqual(payload["previous_state"], "inactive")
        code, listed = self._json("list", "--project", "alpha")
        self.assertEqual(
            next(item for item in listed["plans"] if item["id"] == "alpha:PLAN.md")["state"],
            "active",
        )
        rows = self.conn.execute(
            "SELECT actor, action, target, detail_json FROM audit WHERE action = 'plan.state.set'"
        ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["actor"], "cli")
        self.assertEqual(rows[0]["target"], "alpha:PLAN.md")
        detail = db.loads(rows[0]["detail_json"], {})
        self.assertEqual(detail["state"], "active")
        self.assertEqual(detail["previous_state"], "inactive")

    def test_plan_cli_errors_exit_two_and_human_list_prints_counts(self) -> None:
        code, out, _ = self._cli("list", "--project", "missing")
        self.assertEqual(code, 2)
        code, out, err = self._cli("set", "alpha:docs/NOPE.md", "--state", "active")
        self.assertEqual(code, 2)
        self.assertIn("unknown plan", err)
        code, out, _ = self._cli("list", "--project", "alpha")
        self.assertEqual(code, 0)
        self.assertIn("active=0", out)
        self.assertIn("alpha:PLAN.md", out)

    def test_register_ignore_and_record_cli_write_audit_and_metrics(self) -> None:
        code, registered = self._json(
            "register", "--project", "alpha", "--path", "docs/DESIGN.md", "--state", "active"
        )
        self.assertEqual(code, 0)
        self.assertTrue(registered["plan"]["registered"])
        code, ignored = self._json("ignore", "alpha:docs/ROADMAP.md")
        self.assertEqual(code, 0)
        self.assertEqual(ignored["plan"]["state"], "ignored")
        code, recorded = self._json(
            "record",
            "--tick", "msg_plan_tick_run",
            "--plan", "alpha:docs/DESIGN.md",
            "--status", "created",
            "--created", "msg_child_1",
            "--note", "queued next step",
        )
        self.assertEqual(code, 0)
        self.assertTrue(recorded["ok"])
        self.assertEqual(recorded["record"]["plan"], "alpha:docs/DESIGN.md")
        self.assertEqual(recorded["record"]["created"], ["msg_child_1"])
        actions = self._audit_actions()
        self.assertIn("plan.register", actions)
        self.assertIn("plan.state.set", actions)
        self.assertIn("plan.tick.record", actions)
        row = self.conn.execute(
            "SELECT actor, target, detail_json FROM audit WHERE action = 'plan.tick.record'"
        ).fetchone()
        self.assertEqual(row["target"], "msg_plan_tick_run")
        detail = db.loads(row["detail_json"], {})
        self.assertEqual(detail["status"], "created")
        self.assertEqual(detail["created"], ["msg_child_1"])
        metrics_file = self.settings.runtime_dir / "usage" / "plan_tick.jsonl"
        self.assertTrue(metrics_file.is_file())
        line = json.loads(metrics_file.read_text(encoding="utf-8").strip())
        self.assertEqual(line["tick"], "msg_plan_tick_run")
        self.assertEqual(line["plan"], "alpha:docs/DESIGN.md")
        self.assertEqual(line["status"], "created")
        # Unknown plan and malformed ids are rejected before writing.
        code, _out, err = self._cli(
            "record", "--tick", "msg_plan_tick_run", "--plan", "alpha:docs/NOPE.md",
            "--status", "created",
        )
        self.assertEqual(code, 2)
        self.assertIn("unknown plan", err)
        code, _out, _err = self._cli(
            "record", "--tick", "bad-tick", "--plan", "alpha:PLAN.md", "--status", "created"
        )
        self.assertEqual(code, 2)
        code, _out, _err = self._cli(
            "record", "--tick", "msg_plan_tick_run", "--plan", "alpha:PLAN.md",
            "--status", "created", "--created", "not-a-msg",
        )
        self.assertEqual(code, 2)


class PlanGuardTests(PlanTestCase):
    def _guard(self, *argv: str) -> tuple[int, dict]:
        code, out, _err = self._cli("has-work", *argv, "--json")
        return code, json.loads(out)

    def test_active_uncovered_plan_fires_and_audits(self) -> None:
        self._set_active("alpha", "PLAN.md", "active")
        code, payload = self._guard("--project", "alpha")
        self.assertEqual(code, 0)
        self.assertTrue(payload["work"])
        self.assertEqual(payload["active"], 1)
        self.assertEqual(payload["covered"], 0)
        self.assertEqual([item["id"] for item in payload["uncovered"]], ["alpha:PLAN.md"])
        self.assertIsNone(payload["skipped"])
        rows = self.conn.execute(
            "SELECT actor, action, detail_json FROM audit WHERE action = 'plan.has_work'"
        ).fetchall()
        self.assertEqual(len(rows), 1)
        detail = db.loads(rows[0]["detail_json"], {})
        self.assertTrue(detail["work"])
        self.assertEqual(detail["uncovered"], ["alpha:PLAN.md"])

    def test_inactive_ignored_and_plain_plans_do_not_fire(self) -> None:
        self._set_active("alpha", "docs/ROADMAP.md", "ignored")
        code, payload = self._guard("--project", "alpha")
        self.assertEqual(code, 1)
        self.assertFalse(payload["work"])
        self.assertEqual(payload["active"], 0)
        code, payload = self._guard("--project", "plain")
        self.assertEqual(code, 1)
        self.assertEqual(payload["active"], 0)

    def test_queued_deferred_gated_task_counts_as_covered(self) -> None:
        self._set_active("alpha", "PLAN.md", "active")
        future = db.iso(db.utcnow() + timedelta(hours=6))
        task_id = self._add_task(
            project="alpha",
            state="queued",
            refs={"depends_on": ["msg_upstream"]},
            not_before=future,
        )
        code, payload = self._guard("--project", "alpha")
        self.assertEqual(code, 1)
        self.assertFalse(payload["work"])
        self.assertEqual(payload["active"], 1)
        self.assertEqual(payload["covered"], 1)
        self.assertEqual(payload["uncovered"], [])
        self.assertEqual(
            [task["id"] for task in payload["covered_plans"][0]["tasks"]], [task_id]
        )
        row = self.conn.execute(
            "SELECT state, not_before, refs_json FROM messages WHERE id = ?", (task_id,)
        ).fetchone()
        self.assertEqual(row["state"], "queued")
        self.assertEqual(row["not_before"], future)

    def test_claimed_running_and_deferred_count_but_dead_done_needs_input_do_not(self) -> None:
        self._set_active("alpha", "PLAN.md", "active")
        for state in ("claimed", "running"):
            with self.subTest(covering=state):
                task_id = self._add_task(project="alpha", state=state)
                code, payload = self._guard("--project", "alpha")
                self.assertEqual(code, 1)
                self.assertFalse(payload["work"])
                self.assertEqual(payload["covered_plans"][0]["tasks"][0]["id"], task_id)
                inbox.set_state(self.conn, task_id, "done")
        for state in ("done", "dead", "needs_input", "failed", "cancelled"):
            with self.subTest(non_covering=state):
                self._add_task(project="alpha", state=state)
        code, payload = self._guard("--project", "alpha")
        self.assertEqual(code, 0)
        self.assertTrue(payload["work"])
        self.assertEqual([item["id"] for item in payload["uncovered"]], ["alpha:PLAN.md"])

    def test_task_with_explicit_plan_ref_covers_even_untagged(self) -> None:
        self._set_active("alpha", "PLAN.md", "active")
        task_id = self._add_task(project=None, refs={"plan": "alpha:PLAN.md", "plan_id": "alpha:PLAN.md"})
        code, payload = self._guard("--project", "alpha")
        self.assertEqual(code, 1)
        self.assertFalse(payload["work"])
        self.assertEqual(payload["covered_plans"][0]["tasks"][0]["id"], task_id)

    def test_plan_tick_task_itself_never_covers_and_skip_queued_skips(self) -> None:
        self._set_active("alpha", "PLAN.md", "active")
        tick_id = self._add_task(
            to="pm", project=None, subject="Plan tick", state="queued"
        )
        code, payload = self._guard("--project", "alpha")
        self.assertEqual(code, 0)
        self.assertTrue(payload["work"], "the plan tick task must not cover the plan")
        code, payload = self._guard("--project", "alpha", "--skip-queued")
        self.assertEqual(code, 1)
        self.assertFalse(payload["work"])
        self.assertEqual(payload["skipped"], "in-flight-plan-tick")
        self.assertEqual(payload["tick"]["id"], tick_id)
        self.assertEqual(payload["tick"]["state"], "queued")
        inbox.set_state(self.conn, tick_id, "done")
        code, payload = self._guard("--project", "alpha", "--skip-queued")
        self.assertEqual(code, 0)
        self.assertTrue(payload["work"])
        self.assertIsNone(payload["skipped"])

    def test_skip_queued_matches_lead_and_schedule_id_and_skips_other_project_ticks(self) -> None:
        self._set_active("alpha", "PLAN.md", "active")
        # A tick tagged to another project outside the --project scan does not skip.
        other = self._add_task(
            to="pm", project="beta", subject="Plan tick", state="queued"
        )
        code, payload = self._guard("--project", "alpha", "--skip-queued")
        self.assertEqual(code, 0)
        self.assertTrue(payload["work"])
        inbox.set_state(self.conn, other, "done")
        # A tick flagged by refs.schedule_id (even with a different subject) skips
        # when it matches the lead filter.
        self._add_task(
            to="pm",
            project=None,
            subject="Scheduled advance",
            refs={"schedule_id": plans.PLAN_TICK_SCHEDULE_ID},
            state="running",
        )
        code, payload = self._guard("--lead", "pm", "--skip-queued")
        self.assertEqual(code, 1)
        self.assertFalse(payload["work"])
        self.assertEqual(payload["skipped"], "in-flight-plan-tick")
        self.assertEqual(payload["tick"]["state"], "running")

    def test_skip_queued_works_without_lead_or_project(self) -> None:
        self._set_active("alpha", "PLAN.md", "active")
        tick_id = self._add_task(to="pm", project=None, subject="Plan tick", state="queued")
        code, payload = self._guard("--skip-queued")
        self.assertEqual(code, 1)
        self.assertFalse(payload["work"])
        self.assertEqual(payload["skipped"], "in-flight-plan-tick")
        self.assertEqual(payload["tick"]["id"], tick_id)
        # Without --skip-queued the same queued tick does not hide the uncovered plan.
        code, payload = self._guard()
        self.assertEqual(code, 0)
        self.assertTrue(payload["work"])

    def test_site_and_lead_scoping_mirror_pr_has_work(self) -> None:
        self._set_active("office", "docs/PLAN.md", "active")
        self._set_active("alpha", "PLAN.md", "active")
        code, payload = self._guard()
        self.assertEqual(code, 0)
        self.assertTrue(payload["work"])
        self.assertEqual(payload["projects"], ["alpha", "beta", "plain"])
        self.assertEqual([item["id"] for item in payload["uncovered"]], ["alpha:PLAN.md"])
        # Explicit --project reaches an office-owned project read/scan target.
        code, payload = self._guard("--project", "office")
        self.assertEqual(code, 0)
        self.assertEqual([item["id"] for item in payload["uncovered"]], ["office:docs/PLAN.md"])
        # --lead restricts to that lead on this site.
        code, payload = self._guard("--lead", "ops")
        self.assertEqual(code, 1)
        self.assertEqual(payload["projects"], ["plain"])
        self.assertEqual(payload["active"], 0)
        code, payload = self._guard("--lead", "pm")
        self.assertEqual(code, 0)
        self.assertEqual(payload["projects"], ["alpha", "beta"])
        self.assertEqual([item["id"] for item in payload["uncovered"]], ["alpha:PLAN.md"])

    def test_no_work_guard_still_records_audit_evidence(self) -> None:
        self._set_active("alpha", "PLAN.md", "active")
        self._add_task(project="alpha", state="queued")
        code, payload = self._guard("--project", "alpha")
        self.assertEqual(code, 1)
        detail = db.loads(
            self.conn.execute(
                "SELECT detail_json FROM audit WHERE action = 'plan.has_work'"
            ).fetchone()["detail_json"],
            {},
        )
        self.assertFalse(detail["work"])
        self.assertEqual(detail["covered"], 1)
        self.assertEqual(detail["uncovered"], [])


class PlanApiTests(PlanTestCase):
    def serve(self, *, lan: bool = False, env: dict | None = None) -> str:
        settings = Settings(home=self.home, file_env={}, env=dict(env or {}))
        bases = (LanPeer, web.Handler) if lan else (web.Handler,)
        bound = type("BoundHandler", bases, {"settings": settings, "org": self.org})
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), bound)
        httpd.daemon_threads = True
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self._servers.append(httpd)
        return f"http://127.0.0.1:{httpd.server_address[1]}"

    def request(self, method: str, url: str, payload=None, headers: dict | None = None):
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers = {**(headers or {}), "Content-Type": "application/json"}
        request = Request(url, data=data, method=method, headers=headers or {})
        try:
            with self._opener.open(request, timeout=5) as response:
                return response.status, json.loads(response.read() or b"{}"), dict(response.headers)
        except HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"{}"), dict(exc.headers)

    def test_get_list_filters_and_validates_project(self) -> None:
        base = self.serve()
        code, payload, _ = self.request("GET", base + "/api/projects/plans?project=alpha")
        self.assertEqual(code, 200)
        self.assertEqual(payload["project"], "alpha")
        self.assertEqual(len(payload["plans"]), 6)
        expected_fields = {
            "id", "project", "path", "title", "state", "active", "discovered",
            "registered", "exists", "site", "updated_at", "updated_by",
        }
        self.assertEqual(set(payload["plans"][0]), expected_fields)
        self.assertEqual(payload["counts"], {"active": 0, "inactive": 6, "ignored": 0})
        code, payload, _ = self.request("GET", base + "/api/projects/plans")
        self.assertEqual(code, 200)
        self.assertEqual(len(payload["plans"]), 8)
        code, payload, _ = self.request("GET", base + "/api/projects/plans?project=missing")
        self.assertEqual(code, 404)
        self.assertEqual(payload["code"], "unknown_project")
        self.assertIn("error", payload)

    def test_post_state_persists_and_audits(self) -> None:
        base = self.serve()
        url = base + "/api/projects/plans/state"
        code, payload, _ = self.request(
            "POST", url, {"plan": "alpha:PLAN.md", "state": "active"}
        )
        self.assertEqual(code, 200, payload)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["plan"]["id"], "alpha:PLAN.md")
        self.assertEqual(payload["plan"]["state"], "active")
        self.assertEqual(payload["previous_state"], "inactive")
        self.assertTrue(payload["plan"]["active"])
        self.assertEqual(payload["plan"]["updated_by"], "web")
        stored = json.loads(
            (self.settings.runtime_dir / "plans.json").read_text(encoding="utf-8")
        )
        self.assertEqual(stored["plans"]["alpha:PLAN.md"]["state"], "active")
        rows = self.conn.execute(
            "SELECT actor, action, target, detail_json FROM audit WHERE action = 'plan.state.set'"
        ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["actor"], "web")
        self.assertEqual(rows[0]["target"], "alpha:PLAN.md")
        detail = db.loads(rows[0]["detail_json"], {})
        self.assertEqual(detail["state"], "active")
        self.assertEqual(detail["updated_by"], "web")
        # Toggling back keeps the previous state for the audit row.
        code, payload, _ = self.request(
            "POST", url, {"plan": "alpha:PLAN.md", "state": "inactive"}
        )
        self.assertEqual(code, 200, payload)
        self.assertEqual(payload["previous_state"], "active")
        self.assertEqual(payload["plan"]["state"], "inactive")
        code, payload, _ = self.request(
            "POST", url, {"plan": "alpha:PLAN.md", "state": "ignored"}
        )
        self.assertEqual(code, 200, payload)
        self.assertEqual(payload["plan"]["state"], "ignored")
        self.assertFalse(payload["plan"]["active"])
        # `/api/plans` is a read/write alias of the project-scoped endpoints.
        code, payload, _ = self.request("GET", base + "/api/plans?project=alpha")
        self.assertEqual(code, 200)
        self.assertEqual(payload["project"], "alpha")
        code, payload, _ = self.request(
            "POST", base + "/api/plans/state",
            {"plan": "alpha:PLAN.md", "state": "active"},
        )
        self.assertEqual(code, 200, payload)
        self.assertEqual(payload["plan"]["state"], "active")

    def test_post_state_validation_errors(self) -> None:
        base = self.serve()
        url = base + "/api/projects/plans/state"
        cases = [
            ({}, 400, "invalid_request"),
            ({"plan": "alpha:PLAN.md"}, 400, "invalid_request"),
            ({"state": "active"}, 400, "invalid_request"),
            ({"plan": "alpha:PLAN.md", "state": "on"}, 400, "invalid_state"),
            ({"plan": "alpha:PLAN.md", "state": "active", "extra": 1}, 400, "invalid_request"),
            ({"plan": "no-colon", "state": "active"}, 400, "invalid_plan_id"),
            ({"plan": "missing:PLAN.md", "state": "active"}, 404, "unknown_project"),
            ({"plan": "alpha:docs/NOPE.md", "state": "active"}, 404, "unknown_plan"),
        ]
        for body, status, code_name in cases:
            with self.subTest(body=body):
                code, payload, _ = self.request("POST", url, body)
                self.assertEqual(code, status, payload)
                self.assertEqual(payload["code"], code_name)
                self.assertIn("error", payload)
        code, payload, _ = self.request("POST", url, ["not", "an", "object"])
        self.assertEqual(code, 400)
        self.assertIn("error", payload)

    def test_api_auth_and_same_origin(self) -> None:
        base = self.serve(lan=True, env={"AGENTS_WEB_TOKEN": TOKEN})
        code, payload, _ = self.request("GET", base + "/api/projects/plans")
        self.assertEqual(code, 401)
        self.assertEqual(payload, {"error": "unauthorized"})
        code, payload, _ = self.request(
            "GET", base + "/api/projects/plans", headers={"X-Agents-Token": TOKEN}
        )
        self.assertEqual(code, 200)
        self.assertEqual(len(payload["plans"]), 8)
        url = base + "/api/projects/plans/state"
        body = {"plan": "alpha:PLAN.md", "state": "active"}
        code, payload, _ = self.request("POST", url, body)
        self.assertEqual(code, 401)
        self.assertFalse((self.settings.runtime_dir / "plans.json").exists())
        code, payload, _ = self.request(
            "POST", url, body,
            headers={"X-Agents-Token": TOKEN, "Origin": "https://evil.example"},
        )
        self.assertEqual(code, 403)
        self.assertEqual(payload, {"error": "cross-origin write refused"})
        self.assertFalse((self.settings.runtime_dir / "plans.json").exists())
        code, payload, headers = self.request(
            "POST", url, body, headers={"X-Agents-Token": TOKEN}
        )
        self.assertEqual(code, 200, payload)
        self.assertNotIn("Access-Control-Allow-Origin", headers)
        self.assertEqual(payload["plan"]["state"], "active")
        code, payload, _ = self.request(
            "POST", url,
            {"plan": "alpha:PLAN.md", "state": "inactive"},
            headers={"X-Agents-Token": TOKEN, "Origin": base},
        )
        self.assertEqual(code, 200, payload)
        self.assertEqual(payload["plan"]["state"], "inactive")


class PlanScheduleTests(unittest.TestCase):
    def test_shipped_schedule_is_enabled_pm_tick_with_guard_and_body(self) -> None:
        store = json.loads(SHIPPED_SCHEDULES.read_text(encoding="utf-8"))
        by_id = {item.get("id"): item for item in store}
        spec = by_id["sched_plan_tick"]
        self.assertEqual(spec["agent"], "pm")
        self.assertEqual(spec["every"], "20m")
        self.assertTrue(spec["enabled"])
        self.assertEqual(spec["type"], "task")
        self.assertEqual(spec["priority"], "normal")
        self.assertEqual(spec["subject"], "Plan tick")
        self.assertEqual(spec["guard"], "./agentsctl plan has-work --lead pm --skip-queued")
        body = spec["body"]
        for marker in (
            "./agentsctl plan list --json",
            "./agentsctl plan has-work --json",
            "inactive/ignored plans are ignored",
            "not_before",
            "plan record",
            "plan.has_work",
            "plan.tick.record",
            "runtime/usage/plan_tick.jsonl",
            "./agentsctl retry <id>",
            "No work: 0 uncovered active plans, verified via ./agentsctl plan has-work --json",
        ):
            self.assertIn(marker, body)
        self.assertIn("/api/projects/plans/state", spec["note"])
        agents = Org.load(SHIPPED_ORG).agents
        validated = schedule_store.validate_schedules(store, agents, SHIPPED_SCHEDULES)
        self.assertEqual(len(validated), len(store))
        after = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
        nxt = scheduler.next_fire(spec, after)
        self.assertGreater(nxt, after)
        self.assertLessEqual((nxt - after).total_seconds(), 20 * 60)
        loaded = {item.get("id"): item for item in Org.load(SHIPPED_ORG).schedules}
        self.assertIn("sched_plan_tick", loaded)

    def test_schedule_store_validation_rejects_bad_guard_and_missing_cadence(self) -> None:
        good = {
            "id": "sched_plan_tick",
            "agent": "pm",
            "every": "20m",
            "enabled": True,
            "type": "task",
            "priority": "normal",
            "subject": "Plan tick",
            "guard": "./agentsctl plan has-work --lead pm --skip-queued",
            "body": "advance active plans",
        }
        agents = {"pm": {}}
        self.assertEqual(
            schedule_store.validate_schedules([good], agents, "schedules.json")[0]["guard"],
            good["guard"],
        )
        for bad in (
            dict(good, guard=True),
            dict(good, every=None, cron=None),
            dict(good, agent="nobody"),
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(Exception):
                    schedule_store.validate_schedules([bad], agents, "schedules.json")


if __name__ == "__main__":
    unittest.main()
