"""Event-driven PR triage dispatch: PR events start pm triage promptly.

Run with: python3 -m unittest system.tests.test_pr_events -v
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import hmac
import io
import json
import sys
import tempfile
import threading
import unittest
from datetime import timedelta
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import cli, db, inbox, pr_events, web  # noqa: E402
from agentsctl.config import AgentConfig, ConfigError, Org, ProjectConfig, Settings  # noqa: E402
from agentsctl.models import Envelope  # noqa: E402
from system.tests.web_peers import LanPeer  # noqa: E402

WEBHOOK_SECRET = "whsec-test"
PANEL_TOKEN = "panel-token"


def github_payload(project_repo: str, number: int, action: str, sha: str = "a" * 40) -> dict:
    return {
        "action": action,
        "number": number,
        "pull_request": {
            "number": number,
            "title": f"PR {number}",
            "html_url": f"https://github.com/{project_repo}/pull/{number}",
            "draft": action == "ready_for_review",
            "head": {"sha": sha},
            "base": {"repo": {"full_name": project_repo}},
        },
        "repository": {"full_name": project_repo},
    }


class PrEventTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(
            home=self.home,
            file_env={},
            env={
                "GITHUB_WEBHOOK_SECRET": WEBHOOK_SECRET,
                "AGENTS_WEB_TOKEN": PANEL_TOKEN,
            },
        )
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.mailbox = inbox.Mailbox(self.settings.mail_dir)
        self.config_path = self.settings.org_config_path
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        self.write_config()
        self.org = Org.load(self.config_path)
        db.register_agents(self.conn, self.org, self.home)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def write_config(self, *, enabled: bool = True, dedupe_seconds: int = 300) -> None:
        self.config_path.write_text(
            json.dumps(
                {
                    "agents": {"main": {}, "ops": {}, "pm": {}},
                    "tool_guards": {"lead_agents": ["main", "pm", "ops"]},
                    "projects": {
                        "agents": {"repo": "Qwarkster/agents", "lead": "pm"},
                        "showcase": {"repo": "example-org/showcase", "lead": "pm"},
                        "other-lead": {"repo": "example-org/other", "lead": "ops"},
                        "notri": {
                            "repo": "example-org/notri",
                            "lead": "pm",
                            "pr_triage": False,
                        },
                        "office-app": {
                            "repo": "example-org/office",
                            "lead": "pm",
                            "site": "office",
                        },
                    },
                    "schedules": [
                        {
                            "agent": "pm",
                            "every": "20m",
                            "enabled": True,
                            "type": "task",
                            "subject": "PR triage tick",
                            "body": "Triage pull requests.",
                            "guard": "./agentsctl pr has-work --lead pm --skip-queued",
                        }
                    ],
                    "pr_events": {"enabled": enabled, "dedupe_seconds": dedupe_seconds},
                }
            ),
            encoding="utf-8",
        )

    def reload_org(self) -> None:
        self.org = Org.load(self.config_path)

    def event(self, payload: dict, **kwargs) -> dict:
        return pr_events.handle_event(
            self.conn, self.settings, self.org, payload, mailbox=self.mailbox, **kwargs
        )

    def rows(self):
        return self.conn.execute(
            "SELECT * FROM messages ORDER BY created_at, id"
        ).fetchall()

    def seed_task(
        self,
        *,
        to: str = "pm",
        sender: str = "scheduler",
        subject: str = "PR triage tick",
        body: str = "Triage pull requests.",
        project: str | None = None,
        state: str | None = None,
        age_seconds: int = 0,
    ) -> str:
        message_id = inbox.enqueue(
            self.conn,
            Envelope.from_dict(
                {
                    "to": to,
                    "from": sender,
                    "type": "task",
                    "subject": subject,
                    "body": body,
                    "project": project,
                }
            ),
            self.mailbox,
            list(self.org.agents),
            org=self.org,
        )
        if state:
            inbox.set_state(self.conn, message_id, state)
        if age_seconds:
            old = db.iso(db.utcnow() - timedelta(seconds=age_seconds))
            self.conn.execute(
                "UPDATE messages SET created_at = ?, updated_at = ?, completed_at = ? WHERE id = ?",
                (old, old, old if state else None, message_id),
            )
        return message_id


class PrEventDispatchTests(PrEventTestCase):
    def test_each_submission_action_enqueues_pm_triage_promptly(self) -> None:
        for index, action in enumerate(pr_events.PR_EVENT_ACTIONS, start=10):
            result = self.event(github_payload("Qwarkster/agents", index, action))
            self.assertTrue(result["dispatched"], (action, result))
            self.assertEqual(result["status"], "queued")
            self.assertEqual(result["recipient"], "pm")
            self.assertEqual(result["project"], "agents")
            self.assertEqual(result["pr"], index)
            self.assertEqual(result["action"], action)
            row = self.conn.execute(
                "SELECT * FROM messages WHERE id = ?", (result["task_id"],)
            ).fetchone()
            self.assertEqual(row["state"], "queued")
            self.assertEqual(row["recipient"], "pm")
            self.assertEqual(row["type"], "task")
            self.assertEqual(row["sender"], "pr-event")
            self.assertEqual(row["category"], "triage")
            self.assertEqual(row["project"], "agents")
            self.assertIn(f"#{index}", row["subject"])
            self.assertIn(f"./agentsctl pr status --project agents --json", row["body"])
            refs = db.loads(row["refs_json"], {})
            self.assertEqual(refs["pr"], index)
            self.assertEqual(refs["head_sha"], "a" * 40)
            self.assertEqual(refs["event_action"], action)
            self.assertEqual(refs["source"], "pr_event")
        self.assertEqual(len(self.rows()), len(pr_events.PR_EVENT_ACTIONS))

    def test_flat_payload_resolves_project_from_repo(self) -> None:
        result = self.event(
            {
                "project": None,
                "pr": 42,
                "action": "ready-for-review",
                "sha": "b" * 40,
                "repo": "example-org/showcase",
                "url": "https://github.com/example-org/showcase/pull/42",
                "title": "Ready",
            }
        )
        self.assertTrue(result["dispatched"], result)
        self.assertEqual(result["project"], "showcase")
        self.assertEqual(result["action"], "ready_for_review")
        self.assertEqual(result["recipient"], "pm")

    def test_non_submission_actions_and_other_events_are_ignored(self) -> None:
        closed = self.event(github_payload("Qwarkster/agents", 5, "closed"))
        self.assertEqual(closed["status"], "ignored")
        self.assertEqual(closed["reason"], "action-not-submission")
        pushed = self.event(github_payload("Qwarkster/agents", 6, "opened"), event="push")
        self.assertEqual(pushed["status"], "ignored")
        self.assertEqual(pushed["reason"], "event-not-pull_request")
        self.assertEqual(self.rows(), [])

    def test_out_of_scope_projects_are_ignored(self) -> None:
        no_triage = self.event(github_payload("example-org/notri", 1, "opened"))
        self.assertEqual(no_triage["reason"], "not-triaged")
        unknown = self.event(github_payload("example-org/missing", 2, "opened"))
        self.assertEqual(unknown["reason"], "project-unknown")
        missing_project = self.event(
            {"project": "nope", "pr": 3, "action": "opened"}
        )
        self.assertEqual(missing_project["reason"], "project-unknown")
        other_site = self.event(github_payload("example-org/office", 4, "opened"))
        self.assertEqual(other_site["reason"], "other-site")
        self.assertEqual(self.rows(), [])

    def test_non_pm_lead_is_ignored(self) -> None:
        result = self.event(github_payload("example-org/other", 9, "opened"))
        self.assertEqual(result["status"], "ignored")
        self.assertEqual(result["reason"], "lead-not-pm")
        self.assertEqual(self.rows(), [])

    def test_merge_policy_is_unchanged_and_no_gh_runs(self) -> None:
        with mock.patch("subprocess.run", side_effect=AssertionError("gh must not run")):
            result = self.event(github_payload("Qwarkster/agents", 12, "opened"))
        self.assertTrue(result["dispatched"], result)
        row = self.conn.execute(
            "SELECT body FROM messages WHERE id = ?", (result["task_id"],)
        ).fetchone()
        body = row["body"]
        self.assertIn("./agentsctl pr status --project agents --json", body)
        self.assertIn("unchanged merge policy", body)
        self.assertIn("never auto-merge", body)
        self.assertIn("20m PR triage tick remains the fallback backstop", body)

    def test_disabled_config_skips_events_and_keeps_backstop_tick(self) -> None:
        self.write_config(enabled=False)
        self.reload_org()
        result = self.event(github_payload("Qwarkster/agents", 15, "opened"))
        self.assertEqual(result["status"], "disabled")
        self.assertEqual(result["reason"], "disabled")
        self.assertFalse(result["dispatched"])
        self.assertEqual(result["backstop"], "sched_pr_triage")
        self.assertEqual(self.rows(), [])
        tick = next(s for s in self.org.schedules if s.get("subject") == "PR triage tick")
        self.assertTrue(tick["enabled"])
        self.assertEqual(tick["every"], "20m")
        self.assertEqual(tick["guard"], "./agentsctl pr has-work --lead pm --skip-queued")

    def test_shipped_config_enables_events_and_keeps_backstop_tick(self) -> None:
        shipped = Path(__file__).resolve().parents[2] / "system" / "config" / "org.json"
        org = Org.load(shipped)
        self.assertEqual(org.pr_events, {"enabled": True, "dedupe_seconds": 300})
        tick = next(s for s in org.schedules if s.get("subject") == "PR triage tick")
        self.assertTrue(tick["enabled"])
        self.assertEqual(tick["every"], "20m")
        self.assertEqual(
            tick["guard"],
            "./agentsctl pr has-work --lead pm --skip-queued && "
            "./agentsctl canary-slot clear --span 240",
        )

    def test_pr_events_config_is_validated(self) -> None:
        base = json.loads(self.config_path.read_text(encoding="utf-8"))
        for broken in (
            ["not", "an", "object"],
            {"enabled": "yes"},
            {"dedupe_seconds": -1},
            {"dedupe_seconds": True},
            {"unexpected": 1},
        ):
            data = dict(base, pr_events=broken)
            self.config_path.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaises(ConfigError, msg=repr(broken)):
                Org.load(self.config_path)


class PrEventDedupeTests(PrEventTestCase):
    def test_second_event_for_same_pr_while_first_is_in_flight_is_deduped(self) -> None:
        first = self.event(github_payload("Qwarkster/agents", 20, "opened"))
        second = self.event(github_payload("Qwarkster/agents", 20, "synchronize"))
        self.assertTrue(first["dispatched"], first)
        self.assertEqual(second["status"], "deduped")
        self.assertFalse(second["dispatched"])
        self.assertEqual(second["reason"], "in-flight")
        self.assertEqual(second["duplicate_of"], first["task_id"])
        self.assertEqual(len(self.rows()), 1)

    def test_recently_finished_triage_task_absorbs_a_repeat_event(self) -> None:
        first = self.event(github_payload("Qwarkster/agents", 21, "opened"))
        inbox.set_state(self.conn, first["task_id"], "done")
        second = self.event(github_payload("Qwarkster/agents", 21, "ready_for_review"))
        self.assertEqual(second["status"], "deduped")
        self.assertEqual(second["reason"], "recent")
        self.assertEqual(second["duplicate_of"], first["task_id"])
        self.assertEqual(len(self.rows()), 1)

    def test_finished_triage_task_outside_window_does_not_absorb_new_event(self) -> None:
        first = self.event(github_payload("Qwarkster/agents", 22, "opened"))
        inbox.set_state(self.conn, first["task_id"], "done")
        old = db.iso(db.utcnow() - timedelta(seconds=600))
        self.conn.execute(
            "UPDATE messages SET created_at = ?, updated_at = ?, completed_at = ? WHERE id = ?",
            (old, old, old, first["task_id"]),
        )
        second = self.event(github_payload("Qwarkster/agents", 22, "synchronize"))
        self.assertTrue(second["dispatched"], second)
        self.assertEqual(len(self.rows()), 2)

    def test_in_flight_broad_triage_tick_absorbs_event(self) -> None:
        tick = self.seed_task()
        result = self.event(github_payload("Qwarkster/agents", 23, "opened"))
        self.assertEqual(result["status"], "deduped")
        self.assertEqual(result["reason"], "in-flight-triage")
        self.assertEqual(result["duplicate_of"], tick)
        self.assertEqual(len(self.rows()), 1)

    def test_recently_finished_broad_tick_does_not_absorb_a_new_pr(self) -> None:
        tick = self.seed_task(state="done")
        result = self.event(github_payload("Qwarkster/agents", 24, "opened"))
        self.assertTrue(result["dispatched"], (result, tick))
        self.assertEqual(len(self.rows()), 2)

    def test_different_pr_or_project_is_not_deduped(self) -> None:
        first = self.event(github_payload("Qwarkster/agents", 30, "opened"))
        second = self.event(github_payload("Qwarkster/agents", 31, "opened"))
        third = self.event(github_payload("example-org/showcase", 30, "opened"))
        self.assertTrue(first["dispatched"], first)
        self.assertTrue(second["dispatched"], second)
        self.assertTrue(third["dispatched"], third)
        self.assertEqual(len(self.rows()), 3)

    def test_existing_task_naming_same_pr_is_deduped(self) -> None:
        existing = self.seed_task(
            sender="pm",
            subject="Triage PR #32 for agents under policy",
            body="Check readiness with agentsctl pr status.",
            project="agents",
        )
        result = self.event(github_payload("Qwarkster/agents", 32, "opened"))
        self.assertEqual(result["status"], "deduped")
        self.assertEqual(result["duplicate_of"], existing)
        self.assertEqual(len(self.rows()), 1)

    def test_delivery_id_replay_is_idempotent(self) -> None:
        first = self.event(
            github_payload("Qwarkster/agents", 40, "opened"), delivery_id="delivery-1"
        )
        self.assertTrue(first["dispatched"], first)
        inbox.set_state(self.conn, first["task_id"], "done")
        old = db.iso(db.utcnow() - timedelta(seconds=600))
        self.conn.execute(
            "UPDATE messages SET created_at = ?, updated_at = ?, completed_at = ? WHERE id = ?",
            (old, old, old, first["task_id"]),
        )
        replay = self.event(
            github_payload("Qwarkster/agents", 40, "opened"), delivery_id="delivery-1"
        )
        self.assertEqual(replay["status"], "deduped")
        self.assertEqual(replay["reason"], "delivery-replay")
        self.assertTrue(replay["idempotent_replay"])
        self.assertEqual(replay["task_id"], first["task_id"])
        self.assertEqual(len(self.rows()), 1)


class PrEventCliTests(PrEventTestCase):
    def _run(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--home", str(self.home), *argv])
        return code, out.getvalue(), err.getvalue()

    def test_cli_event_flags_queue_json(self) -> None:
        code, out, err = self._run(
            [
                "pr",
                "event",
                "--project",
                "showcase",
                "--pr",
                "50",
                "--action",
                "opened",
                "--sha",
                "c" * 40,
                "--repo",
                "example-org/showcase",
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertTrue(payload["dispatched"], payload)
        self.assertEqual(payload["recipient"], "pm")
        self.assertEqual(payload["project"], "showcase")

    def test_cli_event_submitted_alias_and_payload_file(self) -> None:
        path = self.home / "event.json"
        path.write_text(
            json.dumps(github_payload("Qwarkster/agents", 51, "synchronize")),
            encoding="utf-8",
        )
        code, out, err = self._run(
            ["pr", "submitted", "--payload-file", str(path), "--json"]
        )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertTrue(payload["dispatched"], payload)
        self.assertEqual(payload["pr"], 51)
        self.assertEqual(payload["action"], "synchronize")

    def test_cli_event_returns_zero_for_ignored_and_deduped(self) -> None:
        first = self._run(
            ["pr", "event", "--project", "agents", "--pr", "52", "--action", "opened", "--json"]
        )
        self.assertEqual(first[0], 0)
        second = self._run(
            ["pr", "event", "--project", "agents", "--pr", "52", "--action", "synchronize", "--json"]
        )
        self.assertEqual(second[0], 0)
        self.assertEqual(json.loads(second[1])["status"], "deduped")


class PrEventWebhookTests(PrEventTestCase):
    def setUp(self) -> None:
        super().setUp()
        self._servers: list[ThreadingHTTPServer] = []
        self._opener = build_opener(ProxyHandler({}))
        self.base = self._serve()

    def _serve(self) -> str:
        bound = type(
            "BoundHandler",
            (LanPeer, web.Handler),
            {"settings": self.settings, "org": self.org},
        )
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), bound)
        httpd.daemon_threads = True
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self._servers.append(httpd)
        return f"http://127.0.0.1:{httpd.server_address[1]}"

    def tearDown(self) -> None:
        for httpd in self._servers:
            httpd.shutdown()
            httpd.server_close()
        super().tearDown()

    def post(self, payload: dict, headers: dict | None = None, path: str = "/api/pr/events"):
        raw = json.dumps(payload).encode("utf-8")
        request_headers = {"Content-Type": "application/json", **(headers or {})}
        request = Request(
            self.base + path, data=raw, method="POST", headers=request_headers
        )
        try:
            with self._opener.open(request, timeout=5) as response:
                return response.status, json.loads(response.read() or b"{}")
        except HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"{}")

    def signature(self, payload: dict) -> str:
        raw = json.dumps(payload).encode("utf-8")
        return "sha256=" + hmac.new(
            WEBHOOK_SECRET.encode("utf-8"), raw, hashlib.sha256
        ).hexdigest()

    def test_valid_github_signature_dispatches_without_panel_token(self) -> None:
        payload = github_payload("Qwarkster/agents", 60, "opened")
        status, body = self.post(
            payload,
            {
                "X-GitHub-Event": "pull_request",
                "X-GitHub-Delivery": "delivery-web-1",
                "X-Hub-Signature-256": self.signature(payload),
            },
        )
        self.assertEqual(status, 202, body)
        self.assertTrue(body["dispatched"], body)
        self.assertEqual(body["recipient"], "pm")
        self.assertEqual(len(self.rows()), 1)

    def test_missing_or_bad_signature_is_rejected(self) -> None:
        payload = github_payload("Qwarkster/agents", 61, "opened")
        status, _ = self.post(payload, {"X-GitHub-Event": "pull_request"})
        self.assertEqual(status, 401)
        status, _ = self.post(
            payload,
            {
                "X-GitHub-Event": "pull_request",
                "X-Hub-Signature-256": "sha256=" + "0" * 64,
            },
        )
        self.assertEqual(status, 401)
        self.assertEqual(self.rows(), [])

    def test_panel_token_is_accepted_for_local_relay(self) -> None:
        payload = github_payload("Qwarkster/agents", 62, "opened")
        status, body = self.post(
            payload,
            {"X-GitHub-Event": "pull_request", "X-Agents-Token": PANEL_TOKEN},
        )
        self.assertEqual(status, 202, body)
        self.assertTrue(body["dispatched"], body)

    def test_other_github_event_is_ignored_with_200(self) -> None:
        payload = github_payload("Qwarkster/agents", 63, "opened")
        status, body = self.post(
            payload,
            {
                "X-GitHub-Event": "push",
                "X-Hub-Signature-256": self.signature(payload),
            },
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["status"], "ignored")
        self.assertEqual(body["reason"], "event-not-pull_request")
        self.assertEqual(self.rows(), [])

    def test_webhook_replay_is_deduped_by_delivery_id(self) -> None:
        payload = github_payload("Qwarkster/agents", 64, "opened")
        headers = {
            "X-GitHub-Event": "pull_request",
            "X-GitHub-Delivery": "delivery-web-2",
            "X-Hub-Signature-256": self.signature(payload),
        }
        first_status, first = self.post(payload, headers)
        second_status, second = self.post(payload, headers)
        self.assertEqual(first_status, 202, first)
        self.assertEqual(second_status, 200, second)
        self.assertEqual(second["status"], "deduped")
        self.assertEqual(second["reason"], "delivery-replay")
        self.assertEqual(second["duplicate_of"], first["task_id"])
        self.assertEqual(len(self.rows()), 1)

    def test_disabled_webhook_returns_disabled_and_queues_nothing(self) -> None:
        self.write_config(enabled=False)
        payload = github_payload("Qwarkster/agents", 65, "opened")
        status, body = self.post(
            payload,
            {
                "X-GitHub-Event": "pull_request",
                "X-Hub-Signature-256": self.signature(payload),
            },
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["status"], "disabled")
        self.assertEqual(self.rows(), [])

    def test_aliases_accept_the_same_event(self) -> None:
        for index, path in enumerate(pr_events.ENDPOINTS, start=70):
            payload = github_payload("Qwarkster/agents", index, "opened")
            status, body = self.post(
                payload,
                {
                    "X-GitHub-Event": "pull_request",
                    "X-Hub-Signature-256": self.signature(payload),
                },
                path=path,
            )
            self.assertEqual(status, 202, (path, body))
            self.assertTrue(body["dispatched"], (path, body))


class PrHasWorkSkipQueuedTests(PrEventTestCase):
    """sched_pr_triage's guard skips while pm already has triage work in flight."""

    def _has_work(self, **overrides) -> tuple[int, dict]:
        payload = {
            "home": str(self.home),
            "pr_command": "has-work",
            "project": None,
            "repo": None,
            "lead": "pm",
            "json": True,
            "skip_queued": True,
        }
        payload.update(overrides)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.cmd_pr(argparse.Namespace(**payload))
        return code, json.loads(out.getvalue())

    def test_queued_tick_skips_before_gh(self) -> None:
        tick = self.seed_task(subject="PR triage tick")
        with mock.patch.object(cli, "_gh_json", side_effect=AssertionError("gh must not run")):
            code, payload = self._has_work()
        self.assertEqual(code, 1)
        self.assertFalse(payload["work"])
        self.assertEqual(payload["skipped"], "in-flight-triage")
        self.assertEqual(payload["triage"]["id"], tick)
        self.assertEqual(payload["triage"]["state"], "queued")

    def test_running_pr_event_triage_also_skips(self) -> None:
        dispatched = self.event(github_payload("Qwarkster/agents", 30, "opened"))
        self.assertTrue(dispatched["dispatched"], dispatched)
        inbox.set_state(self.conn, dispatched["task_id"], "running")
        with mock.patch.object(cli, "_gh_json", side_effect=AssertionError("gh must not run")):
            code, payload = self._has_work()
        self.assertEqual(code, 1)
        self.assertEqual(payload["skipped"], "in-flight-triage")
        self.assertEqual(payload["triage"]["id"], dispatched["task_id"])
        self.assertEqual(payload["triage"]["state"], "running")

    def test_finished_or_other_agent_triage_does_not_skip(self) -> None:
        self.seed_task(subject="PR triage tick", state="done")
        self.seed_task(to="ops", subject="PR triage tick")
        open_pr = {"number": 9, "title": "pr 9", "url": "https://example.test/9"}
        with mock.patch.object(cli, "_gh_json", return_value=[open_pr]):
            code, payload = self._has_work()
        self.assertEqual(code, 0)
        self.assertTrue(payload["work"])
        self.assertEqual(
            [item["project"] for item in payload["repos"]], ["agents", "showcase", "notri"]
        )

    def test_triage_for_project_outside_this_site_scan_does_not_skip(self) -> None:
        self.seed_task(
            subject="PR triage: office-app#1 opened", project="office-app", state="queued"
        )
        open_pr = {"number": 9, "title": "pr 9", "url": "https://example.test/9"}
        with mock.patch.object(cli, "_gh_json", return_value=[open_pr]):
            code, payload = self._has_work()
        self.assertEqual(code, 0)
        self.assertTrue(payload["work"])

    def test_without_skip_queued_flag_queued_tick_does_not_block(self) -> None:
        self.seed_task(subject="PR triage tick")
        open_pr = {"number": 9, "title": "pr 9", "url": "https://example.test/9"}
        with mock.patch.object(cli, "_gh_json", return_value=[open_pr]):
            code, payload = self._has_work(skip_queued=False)
        self.assertEqual(code, 0)
        self.assertTrue(payload["work"])

    def test_skip_queued_needs_lead(self) -> None:
        with self.assertRaises(ConfigError):
            self._has_work(lead=None, project="agents")


if __name__ == "__main__":
    unittest.main()
