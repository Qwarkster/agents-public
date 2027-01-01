"""WS2: external-service contract v0 envelope, expiry and terminal payload.

Run with:  python3 -m unittest system.tests.test_external_contract -v
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import random
import sys
import tempfile
import unittest
from datetime import timedelta
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

for _ambient in [key for key in os.environ if key.startswith("AGENTS_")]:
    del os.environ[_ambient]

from agentsctl import cli, db, external, inbox  # noqa: E402
from agentsctl.config import Settings  # noqa: E402


class ExternalContractTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.mailbox = inbox.Mailbox(self.settings.mail_dir)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    # -- helpers -----------------------------------------------------------
    def payload(self, **overrides) -> dict:
        base = {
            "envelope_version": "0",
            "caller": {"id": "upstream-app-ai", "secret_ref": "callback-hmac"},
            "caller_task_id": "task-1",
            "agent": "implementer",
            "task_class": "task",
            "subject": "Do the thing",
            "body": "Body with acceptance criteria.",
        }
        base.update(overrides)
        return base

    def accept(self, **overrides) -> dict:
        return external.accept_task(
            self.conn,
            self.payload(**overrides),
            allowed_agents={"implementer"},
            projects={"upstream-app"},
        )

    def count(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) AS n FROM messages").fetchone()["n"])

    def row(self, message_id: str):
        return self.conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()

    def refs(self, message_id: str) -> dict:
        return db.loads(self.row(message_id)["refs_json"], {}) or {}

    def add_run(self, message_id: str, result: dict, *, status: str = "done") -> str:
        run_id = db.new_id("run")
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, status, result_json, started_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (run_id, message_id, "implementer", status, json.dumps(result), db.iso()),
        )
        self.conn.commit()
        return run_id

    def force(self, message_id: str, state: str, deadline_at: str) -> None:
        refs = self.refs(message_id)
        refs["deadline_at"] = deadline_at
        self.conn.execute(
            "UPDATE messages SET state = ?, refs_json = ?, updated_at = ? WHERE id = ?",
            (state, db.dumps(refs), db.iso(), message_id),
        )
        self.conn.commit()

    # -- envelope validation ----------------------------------------------
    def test_accept_stores_deadline_and_tolerated_blocks(self):
        response = self.accept(
            project="upstream-app",
            priority="high",
            deadline_seconds=120,
            refs={
                "correlation_id": "corr-1",
                "callback": {
                    "mode": "webhook",
                    "url": "https://office.example/hook",
                    "secret_ref": "callback-hmac",
                    "events": ["terminal"],
                },
                "wait": {"mode": "sync", "timeout_seconds": 5},
            },
        )
        self.assertFalse(response["idempotent_replay"])
        self.assertEqual(response["state"], "queued")
        self.assertEqual(self.count(), 1)
        refs = self.refs(response["task_id"])
        self.assertEqual(refs["deadline_seconds"], 120)
        self.assertIsNotNone(refs["deadline_at"])
        self.assertEqual(refs["callback"]["mode"], "webhook")
        self.assertEqual(refs["wait"], {"mode": "sync", "timeout_seconds": 5})
        row = self.row(response["task_id"])
        self.assertEqual(row["sender"], "upstream-app-ai")
        self.assertEqual(row["recipient"], "implementer")
        self.assertEqual(row["idempotency_key"], "external:upstream-app-ai:task-1")
        self.assertEqual(row["max_attempts"], 2)

    def test_rejects_invalid_fields_without_creating_rows(self):
        cases = {
            "missing caller_task_id": {k: v for k, v in self.payload().items() if k != "caller_task_id"},
            "unknown field": self.payload(nonsense="x"),
            "privileged branch": self.payload(branch="agent/evil"),
            "privileged scope": self.payload(scope={"tools": ["all"]}),
            "bad envelope_version": self.payload(envelope_version="1"),
            "integer envelope_version": self.payload(envelope_version=0),
            "bad task_class": self.payload(task_class="deploy"),
            "bad priority": self.payload(priority="urgent-ish"),
            "bad deadline": self.payload(deadline_seconds=30),
            "bad max_attempts": self.payload(max_attempts=9),
            "bad subject": self.payload(subject=""),
            "bad body type": self.payload(body=3),
            "bad expects_reply": self.payload(expects_reply="yes"),
            "bad callback": self.payload(refs={"callback": {"mode": "pigeon"}}),
            "bad wait": self.payload(refs={"wait": {"timeout_seconds": 30}}),
            "oversized refs": self.payload(refs={"blob": "x" * 5000}),
        }
        for label, payload in cases.items():
            with self.subTest(label):
                with self.assertRaises(external.Rejection) as raised:
                    external.accept_task(
                        self.conn, payload, allowed_agents={"implementer"}, projects={"upstream-app"}
                    )
                self.assertEqual(raised.exception.code, "envelope_invalid")
                self.assertEqual(raised.exception.status, 400)
                self.assertTrue(raised.exception.field)
        self.assertEqual(self.count(), 0)

    def test_refs_control_keys_are_rejected_before_enqueue(self):
        control = (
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
            "deadline_seconds",
        )
        for key in control:
            with self.subTest(key):
                with self.assertRaises(external.Rejection) as raised:
                    self.accept(refs={key: "x"})
                self.assertEqual(raised.exception.code, "envelope_invalid")
                self.assertEqual(raised.exception.field, f"refs.{key}")
        self.assertEqual(self.count(), 0)

    def test_refs_nested_secret_and_unknown_keys_are_rejected(self):
        cases = {
            "callback secret": {"callback": {"mode": "webhook", "url": "https://x.example/h", "secret": "s"}},
            "callback unknown": {"callback": {"mode": "pull", "signature": "s"}},
            "wait unknown": {"wait": {"mode": "sync", "poll": True}},
        }
        for label, refs in cases.items():
            with self.subTest(label):
                with self.assertRaises(external.Rejection) as raised:
                    self.accept(refs=refs)
                self.assertEqual(raised.exception.code, "envelope_invalid")
        self.assertEqual(self.count(), 0)

    def test_refs_contract_keys_are_accepted(self):
        response = self.accept(
            refs={
                "correlation_id": "corr-9",
                "client_version": "0.3.1",
                "callback": {"mode": "pull"},
                "wait": {"mode": "async"},
            }
        )
        self.assertEqual(response["state"], "queued")
        self.assertEqual(self.count(), 1)

    def test_envelope_version_and_task_class_are_required(self):
        for field in ("envelope_version", "task_class"):
            with self.subTest(field):
                payload = {k: v for k, v in self.payload().items() if k != field}
                with self.assertRaises(external.Rejection) as raised:
                    external.accept_task(
                        self.conn, payload, allowed_agents={"implementer"}, projects={"upstream-app"}
                    )
                self.assertEqual(raised.exception.code, "envelope_invalid")
                self.assertEqual(raised.exception.field, field)
        self.assertEqual(self.count(), 0)

    def test_rejection_agent_not_allowed(self):
        with self.assertRaises(external.Rejection) as raised:
            external.accept_task(
                self.conn,
                self.payload(agent="main"),
                allowed_agents={"implementer", "generalist"},
                projects={"upstream-app"},
            )
        self.assertEqual(raised.exception.code, "agent_not_allowed")
        self.assertEqual(raised.exception.status, 403)
        self.assertEqual(raised.exception.field, "agent")
        self.assertEqual(self.count(), 0)

    def test_rejection_project_unknown(self):
        with self.assertRaises(external.Rejection) as raised:
            external.accept_task(
                self.conn,
                self.payload(project="not-registered"),
                allowed_agents={"implementer"},
                projects={"upstream-app"},
            )
        self.assertEqual(raised.exception.code, "project_unknown")
        self.assertEqual(raised.exception.status, 422)
        self.assertEqual(self.count(), 0)

    def test_caller_identity_must_match_authenticated_caller(self):
        with self.assertRaises(external.Rejection) as raised:
            external.accept_task(
                self.conn,
                self.payload(caller={"id": "someone-else"}),
                caller_id="upstream-app-ai",
                allowed_agents={"implementer"},
            )
        self.assertEqual(raised.exception.code, "envelope_invalid")
        self.assertEqual(raised.exception.field, "caller.id")

    def test_priority_and_deadline_clamped_to_caller_max(self):
        response = external.accept_task(
            self.conn,
            self.payload(priority="urgent", deadline_seconds=80000),
            allowed_agents={"implementer"},
            max_priority="normal",
            max_deadline_seconds=3600,
        )
        row = self.row(response["task_id"])
        self.assertEqual(row["priority"], 1)
        self.assertEqual(self.refs(response["task_id"])["deadline_seconds"], 3600)
        self.assertIn("priority", self.refs(response["task_id"])["external"]["clamps"])

    def test_max_deadline_below_minimum_fails_closed(self):
        with self.assertRaises(external.Rejection) as raised:
            external.accept_task(
                self.conn,
                self.payload(deadline_seconds=3600),
                allowed_agents={"implementer"},
                max_deadline_seconds=30,
            )
        self.assertEqual(raised.exception.code, "envelope_invalid")
        self.assertEqual(raised.exception.field, "deadline_seconds")
        self.assertEqual(self.count(), 0)

    # -- idempotency ------------------------------------------------------
    def test_replay_returns_same_task_and_one_row(self):
        first = self.accept()
        second = self.accept()
        self.assertEqual(first["task_id"], second["task_id"])
        self.assertTrue(second["idempotent_replay"])
        self.assertEqual(self.count(), 1)

    def test_same_key_different_body_is_idempotency_conflict(self):
        self.accept()
        with self.assertRaises(external.Rejection) as raised:
            self.accept(body="A different ask.")
        self.assertEqual(raised.exception.code, "idempotency_conflict")
        self.assertEqual(raised.exception.status, 409)
        self.assertEqual(self.count(), 1)

    def test_replay_tolerates_existing_explicit_key(self):
        message_id = inbox.enqueue(
            self.conn,
            self._payload_envelope(),
            mailbox=self.mailbox,
        )
        response = self.accept()
        self.assertEqual(response["task_id"], message_id)
        self.assertTrue(response["idempotent_replay"])
        self.assertEqual(self.count(), 1)

    def test_replay_tolerates_dispatch_alias(self):
        from agentsctl.models import Envelope

        key = external.external_key("upstream-app-ai", "task-1")
        message_id = inbox.enqueue(
            self.conn,
            Envelope(
                to="implementer",
                sender="upstream-app-ai",
                subject="Do the thing",
                body="Body with acceptance criteria.",
                idempotency_key="legacy-explicit-key",
            ).finalize(),
            mailbox=self.mailbox,
        )
        inbox.record_dispatch_keys(self.conn, message_id, [key])
        self.conn.commit()
        response = self.accept()
        self.assertEqual(response["task_id"], message_id)
        self.assertTrue(response["idempotent_replay"])
        self.assertEqual(self.count(), 1)

    def _payload_envelope(self):
        from agentsctl.models import Envelope

        return Envelope(
            to="implementer",
            sender="upstream-app-ai",
            subject="Do the thing",
            body="Body with acceptance criteria.",
            idempotency_key=external.external_key("upstream-app-ai", "task-1"),
            refs={"deadline_at": "2030-01-01T00:00:00Z"},
        ).finalize()

    # -- deadline sweep ---------------------------------------------------
    def test_sweep_expires_all_non_terminal_states_after_grace(self):
        ids = {}
        for index, state in enumerate(external.EXPIRING_STATES):
            response = self.accept(caller_task_id=f"task-{index}")
            self.force(response["task_id"], state, db.iso_shift(-120))
            ids[state] = response["task_id"]
        not_yet = self.accept(caller_task_id="task-future")
        self.force(not_yet["task_id"], "queued", db.iso_shift(300))

        expired = external.reap_deadlines(self.conn, grace_seconds=60)
        self.assertEqual({item["id"] for item in expired}, set(ids.values()))
        for state, message_id in ids.items():
            row = self.row(message_id)
            self.assertEqual(row["state"], "dead", state)
            self.assertEqual(self.refs(message_id)["reason"], "expired")
            self.assertEqual(external.public_state(row), "expired")
        self.assertEqual(self.row(not_yet["task_id"])["state"], "queued")

    def test_sweep_respects_grace_and_is_idempotent(self):
        response = self.accept(deadline_seconds=60)
        self.force(response["task_id"], "running", db.iso_shift(-30))
        self.assertEqual(external.reap_deadlines(self.conn, grace_seconds=60), [])
        self.assertEqual(self.row(response["task_id"])["state"], "running")
        expired = external.reap_deadlines(self.conn, grace_seconds=0)
        self.assertEqual(len(expired), 1)
        self.assertEqual(self.row(response["task_id"])["state"], "dead")
        self.assertEqual(external.reap_deadlines(self.conn, grace_seconds=0), [])

    def test_sweep_cancels_test_child_of_expired_waiting_parent(self):
        response = self.accept()
        child = inbox.queue_test_request(
            self.conn,
            parent_id=response["task_id"],
            to="implementer",
            sender="upstream-app-ai",
            subject="child",
            body="child body",
            mailbox=self.mailbox,
        )
        self.force(response["task_id"], "waiting", db.iso_shift(-120))
        external.reap_deadlines(self.conn, grace_seconds=0)
        self.assertEqual(self.row(response["task_id"])["state"], "dead")
        self.assertIn(self.row(child)["state"], {"cancelled"})

    def test_property_no_task_past_deadline_plus_grace_is_non_terminal(self):
        rng = random.Random(20261123)
        states = list(external.EXPIRING_STATES) + ["done", "failed", "dead", "cancelled"]
        for index in range(40):
            response = self.accept(caller_task_id=f"prop-{index}")
            offset = rng.randint(-600, 600)
            state = rng.choice(states)
            self.force(response["task_id"], state, db.iso_shift(offset))
        external.reap_deadlines(self.conn, grace_seconds=60)
        cutoff = db.iso_shift(-60)
        non_terminal = set(external.EXPIRING_STATES)
        leftovers = self.conn.execute(
            f"""
            SELECT id FROM messages
            WHERE state IN ({', '.join('?' for _ in non_terminal)})
              AND json_extract(refs_json, '$.deadline_at') < ?
            """,
            (*external.EXPIRING_STATES, cutoff),
        ).fetchall()
        self.assertEqual([row["id"] for row in leftovers], [])
        self.assertIn("needs_input", external.EXPIRING_STATES)

    def test_mail_without_deadline_is_untouched(self):
        from agentsctl.models import Envelope

        message_id = inbox.enqueue(
            self.conn,
            Envelope(to="main", sender="human", subject="plain", body="plain").finalize(),
            mailbox=self.mailbox,
        )
        external.reap_deadlines(self.conn, grace_seconds=0)
        self.assertEqual(self.row(message_id)["state"], "queued")

    def _ingress_shaped_row(self, *, deadline_seconds: int, created_offset: int) -> str:
        """A row exactly as WS1's ingress builds it: refs.deadline_seconds only."""
        from agentsctl.models import Envelope

        message_id = inbox.enqueue(
            self.conn,
            Envelope(
                to="implementer",
                sender="external:upstream-app-ai",
                subject="ingress task",
                body="ingress body",
                idempotency_key="external:upstream-app-ai:ingress-1",
                refs={
                    "caller": {
                        "id": "upstream-app-ai",
                        "caller_task_id": "ingress-1",
                        "mode": "pull",
                        "remote": "",
                        "content_hash": "abc123",
                    },
                    "envelope_version": "0",
                    "deadline_seconds": deadline_seconds,
                },
            ).finalize(),
            mailbox=self.mailbox,
        )
        self.conn.execute(
            "UPDATE messages SET created_at = ? WHERE id = ?",
            (db.iso_shift(created_offset), message_id),
        )
        self.conn.commit()
        self.assertNotIn("deadline_at", self.refs(message_id))
        return message_id

    def test_sweep_expires_ingress_rows_with_deadline_seconds_only(self):
        message_id = self._ingress_shaped_row(deadline_seconds=60, created_offset=-120)
        derived = external.deadline_at_for(self.row(message_id))
        self.assertEqual(external.terminal_payload(self.conn, message_id)["deadline_at"], derived)
        expired = external.reap_deadlines(self.conn, grace_seconds=0)
        self.assertEqual([item["id"] for item in expired], [message_id])
        self.assertEqual(self.row(message_id)["state"], "dead")
        self.assertEqual(self.refs(message_id)["reason"], "expired")
        payload = external.terminal_payload(self.conn, message_id)
        self.assertEqual(payload["state"], "expired")
        self.assertEqual(payload["deadline_at"], derived)

    def test_ingress_row_with_future_deadline_is_not_expired(self):
        message_id = self._ingress_shaped_row(deadline_seconds=600, created_offset=-120)
        self.assertEqual(external.reap_deadlines(self.conn, grace_seconds=0), [])
        self.assertEqual(self.row(message_id)["state"], "queued")
        self.assertIsNotNone(external.terminal_payload(self.conn, message_id)["deadline_at"])

    # -- terminal payload -------------------------------------------------
    def test_user_review_maps_to_done_with_flag(self):
        response = self.accept()
        message_id = response["task_id"]
        inbox.set_state(self.conn, message_id, "user_review")
        self.add_run(message_id, {"status": "done", "summary": "finished", "artifacts": []})
        payload = external.terminal_payload(self.conn, message_id)
        self.assertEqual(payload["state"], "done")
        self.assertEqual(payload["status"], "done")
        self.assertTrue(payload["requires_human_review"])
        self.assertIsNone(payload["failure"])
        self.assertEqual(payload["result"]["summary"], "finished")
        self.assertIsNotNone(payload["finished_at"])

    def test_user_answer_maps_to_done_with_answer_result(self):
        response = self.accept()
        message_id = response["task_id"]
        inbox.set_state(self.conn, message_id, "user_answer")
        self.add_run(
            message_id,
            {
                "status": "done",
                "summary": "answered",
                "answer": {"body": "Yes, proceed.", "format": "text"},
            },
        )
        payload = external.terminal_payload(self.conn, message_id)
        self.assertEqual(payload["state"], "done")
        self.assertTrue(payload["requires_human_review"])
        self.assertEqual(payload["result"]["answer"]["body"], "Yes, proceed.")

    def test_done_payload_carries_result_branch_and_pr(self):
        response = self.accept()
        message_id = response["task_id"]
        inbox.set_state(self.conn, message_id, "done")
        run_id = self.add_run(
            message_id,
            {
                "status": "done",
                "summary": "opened PR",
                "artifacts": [
                    {"type": "pr", "url": "https://github.com/example-org/UpstreamApp/pull/42", "description": "fix"}
                ],
                "questions": [],
                "branch": "agent/ot/task-1",
            },
        )
        payload = external.terminal_payload(self.conn, message_id)
        self.assertEqual(payload["run_id"], run_id)
        self.assertEqual(payload["result"]["pr"], 42)
        self.assertEqual(payload["result"]["branch"], "agent/ot/task-1")
        self.assertEqual(payload["artifacts"][0]["type"], "pr")
        self.assertEqual(payload["attempts"], 0)

    def test_needs_input_payload_has_question_and_non_success_failure(self):
        response = self.accept()
        message_id = response["task_id"]
        inbox.set_state(self.conn, message_id, "needs_input")
        self.add_run(
            message_id,
            {"status": "needs_input", "summary": "blocked", "questions": ["Which repo?"]},
        )
        payload = external.terminal_payload(self.conn, message_id)
        self.assertEqual(payload["state"], "needs_input")
        self.assertEqual(payload["status"], "needs_input")
        self.assertEqual(payload["question"]["text"], "Which repo?")
        self.assertEqual(payload["question"]["resume"]["thread_id"], response["thread_id"])
        self.assertEqual(payload["failure"]["category"], "needs_input")
        self.assertTrue(payload["failure"]["retryable"])
        self.assertFalse(payload["requires_human_review"])

    def test_needs_input_payload_carries_optional_recommendation(self):
        response = self.accept()
        message_id = response["task_id"]
        inbox.set_state(self.conn, message_id, "needs_input")
        self.add_run(
            message_id,
            {
                "status": "needs_input",
                "summary": "blocked",
                "questions": ["Which repo?"],
                "recommendation": "Use upstream-app-home.",
            },
        )
        payload = external.terminal_payload(self.conn, message_id)
        self.assertEqual(payload["recommendation"], "Use upstream-app-home.")
        self.assertEqual(payload["result"]["recommendation"], "Use upstream-app-home.")
        # Absent recommendation adds neither key, keeping the old payload bytes.
        other = self.accept(caller_task_id="no-recommendation")
        plain_id = other["task_id"]
        inbox.set_state(self.conn, plain_id, "needs_input")
        self.add_run(
            plain_id,
            {"status": "needs_input", "summary": "blocked", "questions": ["Which repo?"]},
        )
        plain = external.terminal_payload(self.conn, plain_id)
        self.assertNotIn("recommendation", plain)
        self.assertNotIn("recommendation", plain["result"])

    def test_failed_and_cancelled_payloads_are_distinguishable(self):
        failed = self.accept(caller_task_id="failed")
        inbox.set_state(self.conn, failed["task_id"], "failed", error="agent crashed")
        payload = external.terminal_payload(self.conn, failed["task_id"])
        self.assertEqual(payload["state"], "failed")
        self.assertEqual(payload["failure"]["category"], "agent_error")
        self.assertFalse(payload["failure"]["retryable"])

        cancelled = self.accept(caller_task_id="cancelled")
        inbox.set_state(self.conn, cancelled["task_id"], "cancelled", reason="operator withdrew")
        payload = external.terminal_payload(self.conn, cancelled["task_id"])
        self.assertEqual(payload["state"], "cancelled")
        self.assertEqual(payload["failure"]["category"], "cancelled")
        self.assertIn("operator", payload["failure"]["detail"])

    def test_expired_payload_reports_expired_not_dead(self):
        response = self.accept(caller_task_id="expiring")
        self.force(response["task_id"], "queued", db.iso_shift(-120))
        external.reap_deadlines(self.conn, grace_seconds=0)
        payload = external.terminal_payload(self.conn, response["task_id"])
        self.assertEqual(payload["state"], "expired")
        self.assertEqual(payload["status"], "failed")
        self.assertEqual(payload["failure"]["category"], "expired")
        self.assertFalse(payload["failure"]["retryable"])

    def test_poll_and_callback_payload_are_byte_identical(self):
        response = self.accept()
        inbox.set_state(self.conn, response["task_id"], "done")
        self.add_run(response["task_id"], {"status": "done", "summary": "same"})
        poll = external.payload_bytes(self.conn, response["task_id"])
        callback = external.callback_payload(self.conn, response["task_id"])
        self.assertEqual(poll, callback)
        target = self.home / "result.json"
        external.write_terminal_payload(self.conn, response["task_id"], target)
        self.assertEqual(target.read_bytes(), poll)

    def test_cli_poll_surfaces_emit_callback_bytes(self):
        response = self.accept()
        inbox.set_state(self.conn, response["task_id"], "done")
        self.add_run(response["task_id"], {"status": "done", "summary": "same"})
        expected = external.callback_payload(self.conn, response["task_id"])

        def open_fresh(_args):
            return self.settings, None, db.connect(self.settings.db_path), self.mailbox

        task_id = response["task_id"]
        parser = cli.build_parser()
        surfaces = (
            ("result", ["result", task_id], cli.cmd_result, {}),
            ("show", ["show", task_id, "--payload"], cli.cmd_show, {"payload": True, "json": False}),
        )
        with mock.patch.object(cli, "_open", side_effect=open_fresh):
            for label, argv, expected_func, expected_flags in surfaces:
                args = parser.parse_args(argv)
                self.assertIs(args.func, expected_func, label)
                for name, value in expected_flags.items():
                    self.assertEqual(getattr(args, name), value, f"{label}.{name}")
                buffer = io.BytesIO()
                stream = io.TextIOWrapper(buffer, encoding="utf-8", write_through=True)
                with contextlib.redirect_stdout(stream):
                    code = args.func(args)
                stream.flush()
                self.assertEqual(code, 0, label)
                self.assertEqual(buffer.getvalue(), expected, label)

    def test_payload_is_deterministic_across_reads(self):
        response = self.accept()
        self.assertEqual(
            external.payload_bytes(self.conn, response["task_id"]),
            external.payload_bytes(self.conn, response["task_id"]),
        )

    def test_resolve_status_by_message_id(self):
        response = self.accept()
        inbox.set_state(self.conn, response["task_id"], "done")
        run_id = self.add_run(response["task_id"], {"status": "done", "summary": "resolved"})
        status = external.resolve_status(self.conn, response["task_id"])
        self.assertEqual(status["task_id"], response["task_id"])
        self.assertEqual(status["run_id"], run_id)
        self.assertTrue(status["terminal"])
        self.assertEqual(status["result"]["summary"], "resolved")
        self.assertEqual(status["payload"]["state"], "done")

    def test_unknown_task_raises(self):
        with self.assertRaises(external.UnknownTask):
            external.terminal_payload(self.conn, "msg_missing")


if __name__ == "__main__":
    unittest.main()
