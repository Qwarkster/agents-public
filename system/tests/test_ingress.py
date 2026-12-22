"""WS1: authenticated external-caller ingress (contract v0).

Run with: python3 -m unittest system.tests.test_ingress -v
"""

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.request import ProxyHandler, Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import cli, db, ingress, web  # noqa: E402
from agentsctl.config import AgentConfig, Org, ProjectConfig, Settings  # noqa: E402
from agentsctl.inbox import Mailbox  # noqa: E402


class IngressTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={"TEST_CALLER_SECRET": "s3cret"})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.mailbox = Mailbox(self.settings.mail_dir)
        self.org = Org(
            agents={
                "main": AgentConfig(name="main"),
                "implementer": AgentConfig(
                    name="implementer",
                    allow=["bash", "edit"],
                    deny=["web_fetch"],
                    available_tools=["bash"],
                    enable_memory=True,
                    timeout=1800,
                ),
            },
            projects={
                "demo": ProjectConfig(
                    slug="demo",
                    repo="example-org/demo",
                    path="checkouts/demo",
                    branch_prefix="agent/implementer/",
                    deny=["deploy"],
                ),
                "archive": ProjectConfig(
                    slug="archive",
                    repo="example-org/archive",
                    path="checkouts/archive",
                    scope="maintenance",
                ),
            },
            schedules=[],
            defaults={},
            source=self.home / "org.json",
            external_callers={
                "upstream-app-ai": {
                    "agents": ["implementer"],
                    "projects": [],
                    "max_priority": "normal",
                    "mode": "pull",
                    "secret_env": "TEST_CALLER_SECRET",
                    "callback_secret_env": "",
                    "max_deadline_seconds": 86400,
                    "enabled": True,
                }
            },
        )

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def payload(self, **overrides):
        data = {
            "envelope_version": "0",
            "caller": "upstream-app-ai",
            "caller_task_id": "task-1",
            "agent": "implementer",
            "task_class": "task",
            "subject": "fix the thing",
            "body": "please fix it",
            "priority": "normal",
        }
        data.update(overrides)
        return data

    def submit(self, payload=None, secret="s3cret"):
        return ingress.submit(
            self.conn, self.settings, self.org, payload or self.payload(), self.mailbox,
            presented_secret=secret, remote="127.0.0.1",
        )

    def count(self) -> int:
        return self.conn.execute("SELECT COUNT(*) AS n FROM messages").fetchone()["n"]

    # -- acceptance: one row, real identity ---------------------------------
    def test_valid_envelope_creates_exactly_one_row(self) -> None:
        body, status = self.submit()
        self.assertEqual(status, 202)
        self.assertEqual(self.count(), 1)
        row = self.conn.execute("SELECT * FROM messages").fetchone()
        self.assertEqual(row["id"], body["task_id"])
        self.assertEqual(row["recipient"], "implementer")
        self.assertEqual(row["sender"], "external:upstream-app-ai")
        refs = db.loads(row["refs_json"], {})
        self.assertEqual(refs["caller"]["id"], "upstream-app-ai")
        self.assertEqual(refs["caller"]["caller_task_id"], "task-1")

    def test_replay_returns_same_id_and_no_second_row(self) -> None:
        first, _ = self.submit()
        second, status = self.submit()
        self.assertEqual(status, 200)
        self.assertTrue(second["idempotent_replay"])
        self.assertEqual(first["task_id"], second["task_id"])
        self.assertEqual(self.count(), 1)

    def test_same_key_different_body_is_409(self) -> None:
        self.submit()
        with self.assertRaises(ingress.CallerError) as caught:
            self.submit(self.payload(body="a different ask"))
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.code, "idempotency_conflict")
        self.assertEqual(self.count(), 1)

    # -- rejections: zero rows ----------------------------------------------
    def test_unknown_caller_is_401_zero_rows(self) -> None:
        with self.assertRaises(ingress.CallerError) as caught:
            self.submit(self.payload(caller="nobody"))
        self.assertEqual(caught.exception.status, 401)
        self.assertEqual(self.count(), 0)

    def test_bad_secret_is_401_zero_rows(self) -> None:
        with self.assertRaises(ingress.CallerError) as caught:
            self.submit(secret="wrong")
        self.assertEqual(caught.exception.status, 401)
        self.assertEqual(self.count(), 0)

    def test_unconfigured_secret_fails_closed(self) -> None:
        bare = Settings(home=self.home, file_env={}, env={})
        with self.assertRaises(ingress.CallerError) as caught:
            ingress.submit(self.conn, bare, self.org, self.payload(), self.mailbox, presented_secret="anything")
        self.assertEqual(caught.exception.status, 401)
        self.assertEqual(self.count(), 0)

    def test_agent_not_in_allowlist_is_403_no_main_fallback(self) -> None:
        for agent in ("main", "generalist"):
            with self.assertRaises(ingress.CallerError) as caught:
                self.submit(self.payload(agent=agent))
            self.assertEqual(caught.exception.status, 403)
        self.assertEqual(self.count(), 0)

    def test_privileged_field_is_400_zero_rows(self) -> None:
        for field in ("branch", "scope", "worktree", "from"):
            with self.assertRaises(ingress.CallerError) as caught:
                self.submit(self.payload(**{field: "agent/x"}))
            self.assertEqual(caught.exception.status, 400, field)
            self.assertEqual(caught.exception.code, "envelope_invalid")
        self.assertEqual(self.count(), 0)

    def test_integer_envelope_version_is_400(self) -> None:
        with self.assertRaises(ingress.CallerError) as caught:
            self.submit(self.payload(envelope_version=0))
        self.assertEqual(caught.exception.status, 400)
        self.assertEqual(caught.exception.code, "envelope_invalid")
        self.assertEqual(self.count(), 0)

    def test_non_string_envelope_version_is_400(self) -> None:
        for value in (0, 1, 0.0, True, None):
            with self.assertRaises(ingress.CallerError) as caught:
                self.submit(self.payload(envelope_version=value))
            self.assertEqual(caught.exception.status, 400, value)
            self.assertEqual(caught.exception.code, "envelope_invalid", value)
        self.assertEqual(self.count(), 0)

    def test_unknown_field_is_400(self) -> None:
        with self.assertRaises(ingress.CallerError) as caught:
            self.submit(self.payload(tools=["bash"]))
        self.assertEqual(caught.exception.status, 400)
        self.assertEqual(self.count(), 0)

    def test_priority_is_clamped_to_caller_cap(self) -> None:
        self.submit(self.payload(priority="urgent"))
        row = self.conn.execute("SELECT priority FROM messages").fetchone()
        self.assertEqual(row["priority"], 1)  # normal == 1

    # -- registry validation -------------------------------------------------
    def test_registry_rejects_main_and_unknown_agents(self) -> None:
        with self.assertRaises(ValueError):
            ingress.validate_registry(
                {"c": {"agents": ["main"], "secret_env": "S"}}, {"main": object()}
            )
        with self.assertRaises(ValueError):
            ingress.validate_registry(
                {"c": {"agents": ["ghost"], "secret_env": "S"}}, {"main": object()}
            )

    def test_disabled_target_agent_is_403_zero_rows(self) -> None:
        self.org.agents["implementer"].enabled = False
        with self.assertRaises(ingress.CallerError) as caught:
            self.submit()
        self.assertEqual(caught.exception.status, 403)
        self.assertEqual(caught.exception.code, "agent_disabled")
        self.assertEqual(self.count(), 0)

    def test_registry_rejects_webhook_without_callback_secret(self) -> None:
        with self.assertRaises(ValueError):
            ingress.validate_registry(
                {"c": {"agents": ["implementer"], "mode": "webhook", "secret_env": "S"}},
                {"implementer": object()},
            )


class CallerScopeTests(IngressTests):
    """WS4: the echoed scope block is server-declared and not caller-widenable."""

    def test_scope_block_is_echoed_and_persisted(self) -> None:
        body, status = self.submit(self.payload(project="demo"))
        self.assertEqual(status, 202)
        scope = body["scope"]
        self.assertEqual(scope["version"], ingress.SCOPE_VERSION)
        self.assertEqual(scope["caller"], "upstream-app-ai")
        self.assertEqual(scope["agent"], "implementer")
        self.assertEqual(scope["project"], "demo")
        self.assertEqual(scope["repos"], ["example-org/demo"])
        self.assertEqual(scope["workdir"], "checkouts/demo")
        self.assertEqual(scope["tools"]["allow"], ["bash", "edit"])
        self.assertEqual(scope["tools"]["deny"], ["web_fetch", "deploy"])
        self.assertEqual(scope["tools"]["available"], ["bash"])
        self.assertFalse(scope["branch"]["caller_may_choose"])
        self.assertEqual(scope["branch"]["prefix"], "agent/implementer/")
        self.assertEqual(scope["max_runtime_s"], 1800)
        self.assertEqual(scope["memory_scope"]["write"], "agents/implementer/memory")
        self.assertEqual(scope["memory_scope"]["enforcement"], "advisory")
        row = self.conn.execute("SELECT refs_json FROM messages").fetchone()
        self.assertEqual(db.loads(row["refs_json"], {})["scope"], scope)

    def test_scope_without_project_uses_agent_grant(self) -> None:
        body, _ = self.submit()
        scope = body["scope"]
        self.assertIsNone(scope["project"])
        self.assertEqual(scope["repos"], [])
        self.assertEqual(scope["workdir"], "agents/implementer")
        self.assertEqual(scope["branch"]["prefix"], "agent/implementer/")

    def test_scope_cannot_be_smuggled_through_refs(self) -> None:
        for field in sorted(ingress.SCOPE_REF_FIELDS):
            with self.assertRaises(ingress.CallerError) as caught:
                self.submit(self.payload(refs={field: "x"}))
            self.assertEqual(caught.exception.status, 400, field)
            self.assertEqual(caught.exception.code, "scope_not_callable")
        self.assertEqual(self.count(), 0)

    def test_maintenance_only_project_is_403_zero_rows(self) -> None:
        with self.assertRaises(ingress.CallerError) as caught:
            self.submit(self.payload(project="archive"))
        self.assertEqual(caught.exception.status, 403)
        self.assertEqual(caught.exception.code, "project_not_deliverable")
        self.assertEqual(self.count(), 0)

    def test_replay_echoes_same_scope_without_second_row(self) -> None:
        first, _ = self.submit(self.payload(project="demo"))
        second, status = self.submit(self.payload(project="demo"))
        self.assertEqual(status, 200)
        self.assertEqual(second["scope"], first["scope"])
        self.assertEqual(self.count(), 1)


class ControlRefsTests(IngressTests):
    """WS2 control refs are not callable through the live WS1 ingress."""

    CONTROL_REFS = (
        "tier",
        "runner",
        "outside_window",
        "reason",
        "failure",
        "question",
        "external",
        "test_child",
        "test_result",
        "deadline_at",
        # A caller must never be able to claim the human answered a gate.
        "operator",
    )

    def test_control_refs_are_rejected_before_enqueue(self) -> None:
        for field in self.CONTROL_REFS:
            with self.subTest(field=field):
                with self.assertRaises(ingress.CallerError) as caught:
                    self.submit(self.payload(refs={field: "x"}))
                self.assertEqual(caught.exception.status, 400)
                self.assertEqual(caught.exception.code, "envelope_invalid")
                self.assertEqual(self.count(), 0)

    def test_caller_deadline_cannot_override_deadline_seconds(self) -> None:
        # ``deadline_at_for`` reads both spellings, so a far-future absolute
        # deadline would suppress expiry for a 60 s task.
        for refs in (
            {"deadline_at": "9999-12-31T23:59:59Z"},
            {"external": {"deadline_at": "9999-12-31T23:59:59Z"}},
        ):
            with self.subTest(refs=refs):
                with self.assertRaises(ingress.CallerError) as caught:
                    self.submit(self.payload(deadline_seconds=60, refs=refs))
                self.assertEqual(caught.exception.status, 400)
                self.assertEqual(caught.exception.code, "envelope_invalid")
                self.assertEqual(self.count(), 0)

    def test_unknown_nested_callback_and_wait_fields_are_rejected(self) -> None:
        for refs in (
            {"callback": {"secret": "leak", "mode": "pull"}},
            {"callback": {"mode": "pull", "bogus": 1}},
            {"wait": {"mode": "async", "bogus": 1}},
        ):
            with self.subTest(refs=refs):
                with self.assertRaises(ingress.CallerError) as caught:
                    self.submit(self.payload(refs=refs))
                self.assertEqual(caught.exception.status, 400)
                self.assertEqual(caught.exception.code, "envelope_invalid")
                self.assertEqual(self.count(), 0)

    def test_non_object_wait_is_rejected(self) -> None:
        for wait in ("async", 5, ["async"], True):
            with self.subTest(wait=wait):
                with self.assertRaises(ingress.CallerError) as caught:
                    self.submit(self.payload(refs={"wait": wait}))
                self.assertEqual(caught.exception.status, 400)
                self.assertEqual(caught.exception.code, "envelope_invalid")
                self.assertEqual(self.count(), 0)

    def test_wait_semantics_mirror_external_contract(self) -> None:
        for wait in (
            {"mode": "now"},
            {"mode": 1},
            {"timeout_seconds": 0},
            {"timeout_seconds": 21},
            {"timeout_seconds": "5"},
            {"timeout_seconds": True},
        ):
            with self.subTest(wait=wait):
                with self.assertRaises(ingress.CallerError) as caught:
                    self.submit(self.payload(refs={"wait": wait}))
                self.assertEqual(caught.exception.status, 400)
                self.assertEqual(caught.exception.code, "envelope_invalid")
                self.assertEqual(self.count(), 0)

        body, status = self.submit(
            self.payload(refs={"wait": {"mode": "sync", "timeout_seconds": 20}})
        )
        self.assertEqual(status, 202)
        self.assertEqual(self.count(), 1)
        row = self.conn.execute("SELECT refs_json FROM messages WHERE id = ?", (body["task_id"],)).fetchone()
        refs = db.loads(row["refs_json"], {})
        self.assertEqual(refs["wait"], {"mode": "sync", "timeout_seconds": 20})

    def test_allowlisted_refs_still_accepted_and_stored(self) -> None:
        body, status = self.submit(
            self.payload(refs={"correlation_id": "corr-1", "client_version": "1.2.3"})
        )
        self.assertEqual(status, 202)
        self.assertEqual(self.count(), 1)
        row = self.conn.execute("SELECT refs_json FROM messages WHERE id = ?", (body["task_id"],)).fetchone()
        refs = db.loads(row["refs_json"], {})
        self.assertEqual(refs["correlation_id"], "corr-1")
        self.assertEqual(refs["client_version"], "1.2.3")


class HeaderIdentityTests(unittest.TestCase):
    """Contract F15: caller id and secret may arrive as headers, not the body."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        home = Path(self._tmp.name)
        self.settings = Settings(
            home=home, file_env={}, env={"TEST_CALLER_SECRET": "s3cret"}
        )
        self.settings.ensure_dirs()
        conn = db.connect(self.settings.db_path)
        db.init_db(conn)
        conn.close()
        self.org = Org(
            agents={"implementer": AgentConfig(name="implementer")},
            projects={},
            schedules=[],
            defaults={},
            source=home / "org.json",
            external_callers={
                "upstream-app-ai": {
                    "agents": ["implementer"],
                    "projects": [],
                    "max_priority": "normal",
                    "mode": "pull",
                    "secret_env": "TEST_CALLER_SECRET",
                    "callback_secret_env": "",
                    "max_deadline_seconds": 86400,
                    "enabled": True,
                }
            },
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_header_caller_and_secret_return_202(self) -> None:
        bound = type("BoundHandler", (web.Handler,), {"settings": self.settings, "org": self.org})
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), bound)
        httpd.daemon_threads = True
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)

        body = {
            "envelope_version": "0",
            "caller_task_id": "header-task-1",
            "agent": "implementer",
            "task_class": "task",
            "subject": "fix the thing",
            "body": "please fix it",
        }
        request = Request(
            f"http://127.0.0.1:{httpd.server_address[1]}/api/messages",
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "X-Agents-Caller": "upstream-app-ai",
                "X-Agents-Caller-Secret": "s3cret",
            },
        )
        with build_opener(ProxyHandler({})).open(request, timeout=10) as response:
            self.assertEqual(response.status, 202)
            accepted = json.loads(response.read())
        self.assertEqual(accepted["caller"], "upstream-app-ai")


class CliSubmitThreadIdTests(unittest.TestCase):
    """F22 follow-up: cmd_submit exposes a --thread-id passthrough."""

    def run_submit(self, *extra: str) -> dict:
        captured: dict = {}

        def fake_submit(conn, settings, org, payload, mailbox, **kwargs):
            captured.update(payload)
            return {"task_id": "msg_1", "thread_id": payload.get("thread_id"), "state": "queued"}, 202

        argv = [
            "submit",
            "--caller", "upstream-app-ai",
            "--caller-task-id", "task-1",
            "--to", "implementer",
            "--subject", "continue the thread",
            *extra,
            "--json",
        ]
        with contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.object(cli, "_open", return_value=(None, None, mock.Mock(), None)), \
                mock.patch.object(cli.ingress, "submit", side_effect=fake_submit):
            code = cli.main(argv)
        self.assertEqual(code, 0)
        return captured

    def test_thread_id_reaches_the_payload(self) -> None:
        self.assertEqual(self.run_submit("--thread-id", "msg_parent")["thread_id"], "msg_parent")

    def test_thread_id_is_absent_without_the_flag(self) -> None:
        self.assertNotIn("thread_id", self.run_submit())


if __name__ == "__main__":
    unittest.main()
