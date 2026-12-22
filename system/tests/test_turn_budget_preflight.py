"""SI-134 turn-budget decomposition preflight.

A task whose *stated* scope exceeds the run's turn budget is refused at
enqueue, before a run can spend its whole budget on it. A normal task, a
budget-sized task, and a non-task message are unchanged.

Run with:  python3 -m unittest system.tests.test_turn_budget_preflight -v
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

for _ambient in [key for key in os.environ if key.startswith("AGENTS_")]:
    del os.environ[_ambient]

from agentsctl import cli, db, inbox, turn_budget_preflight  # noqa: E402
from agentsctl.config import AgentConfig, Org, Settings  # noqa: E402
from agentsctl.models import Envelope  # noqa: E402


class ScopeParsingTests(unittest.TestCase):
    def test_explicit_prose_estimates_are_read(self) -> None:
        cases = {
            "estimated 120 turns": 120,
            "this will take ~140 turns": 140,
            "requires about 160 turns": 160,
            "at least 200 turns": 200,
            "a 120-turn scope": 120,
            "scope of 90 turns": 90,
            "120 turns of work": 120,
            "turns: 95": 95,
        }
        for body, expected in cases.items():
            with self.subTest(body=body):
                self.assertEqual(turn_budget_preflight.stated_scope_turns(body=body), expected)

    def test_budget_mentions_are_not_scope(self) -> None:
        cases = (
            "the run budget is 80 turns; write result.json by turn 78",
            "turn budget reached (80 turns, limit 80)",
            "the 80-turn budget",
            "within 80 turns",
            "write result.json by turn 78",
            "no turn statement here",
        )
        for body in cases:
            with self.subTest(body=body):
                self.assertIsNone(turn_budget_preflight.stated_scope_turns(body=body))

    def test_refs_state_scope_without_prose(self) -> None:
        self.assertEqual(
            turn_budget_preflight.stated_scope_turns(refs={"scope_turns": 240}), 240
        )
        self.assertEqual(
            turn_budget_preflight.stated_scope_turns(body="split this", refs={"turns": "~120"}),
            120,
        )

    def test_largest_stated_number_wins(self) -> None:
        body = "first item ~40 turns, total scope 120 turns"
        self.assertEqual(turn_budget_preflight.stated_scope_turns(body=body), 120)


class PolicyTests(unittest.TestCase):
    def _org(self, payload: dict | None = None) -> Org:
        home = Path(tempfile.mkdtemp())
        source = home / "org.json"
        if payload is not None:
            source.write_text(json.dumps(payload), encoding="utf-8")
        return Org(agents={}, projects={}, schedules=[], defaults={}, source=source)

    def test_unconfigured_org_uses_the_80_turn_default(self) -> None:
        self.assertEqual(turn_budget_preflight.policy(self._org()), {"enabled": True, "limit": 80})

    def test_stop_policy_turn_budget_sets_the_limit(self) -> None:
        org = self._org({"stop_policy": {"turn_budget": 40}})
        self.assertEqual(turn_budget_preflight.policy(org), {"enabled": True, "limit": 40})

    def test_zero_turn_budget_disables_the_preflight(self) -> None:
        org = self._org({"stop_policy": {"turn_budget": 0}})
        self.assertFalse(turn_budget_preflight.policy(org)["enabled"])

    def test_enabled_false_disables_the_preflight(self) -> None:
        org = self._org({"policies": {"turn_budget_preflight": {"enabled": False}}})
        self.assertFalse(turn_budget_preflight.policy(org)["enabled"])

    def test_explicit_limit_wins(self) -> None:
        org = self._org(
            {
                "stop_policy": {"turn_budget": 80},
                "policies": {"turn_budget_preflight": {"limit": 120}},
            }
        )
        self.assertEqual(turn_budget_preflight.policy(org)["limit"], 120)


class VerdictTests(unittest.TestCase):
    def verdict(self, body: str, **kwargs) -> dict:
        # Pin the limit so these cases do not drift with the live org config.
        kwargs.setdefault("limit", 80)
        return turn_budget_preflight.verdict(body=body, **kwargs)

    def test_scope_above_the_limit_is_refused_with_a_split_count(self) -> None:
        result = self.verdict("estimated 120 turns")
        self.assertFalse(result["allowed"])
        self.assertEqual(result["reason"], "turn_budget")
        self.assertEqual(result["scope_turns"], 120)
        self.assertEqual(result["limit"], 80)
        self.assertEqual(result["batches"], 2)
        self.assertIn("split into 2 messages", result["detail"])

    def test_scope_at_the_limit_is_allowed(self) -> None:
        result = self.verdict("needs 80 turns")
        self.assertTrue(result["allowed"])
        self.assertEqual(result["scope_turns"], 80)

    def test_a_task_without_stated_scope_is_unchanged(self) -> None:
        self.assertTrue(self.verdict("open a PR and report").get("allowed"))

    def test_non_task_messages_are_unchanged(self) -> None:
        result = self.verdict("estimated 400 turns", msg_type="report")
        self.assertTrue(result["allowed"])
        self.assertEqual(result["detail"], "report is not a task dispatch")


class EnqueuePreflightTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.mailbox = inbox.Mailbox(self.settings.mail_dir)
        self.org = Org(
            agents={"main": AgentConfig(name="main", role="Chief of Staff")},
            projects={},
            schedules=[],
            defaults={},
            source=self.home / "system" / "config" / "org.json",
        )

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def enqueue(self, body: str, **overrides) -> str:
        payload = {
            "to": "main",
            "from": "human",
            "type": "task",
            "subject": "do a thing",
            "body": body,
        }
        payload.update(overrides)
        return inbox.enqueue(
            self.conn, Envelope.from_dict(payload), self.mailbox, list(self.org.agents), org=self.org
        )

    def row(self, message_id: str):
        return self.conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()

    def test_oversized_task_is_cancelled_with_a_reason(self) -> None:
        message_id = self.enqueue("estimated 120 turns of work")
        row = self.row(message_id)
        self.assertEqual(row["state"], "cancelled")
        detail = db.loads(row["cancel_detail"], {})
        self.assertEqual(detail["code"], "turn_budget")
        self.assertEqual(detail["scope_turns"], 120)
        self.assertEqual(detail["limit"], 80)
        self.assertEqual(detail["batches"], 2)
        self.assertIn("split into 2 messages", row["cancel_reason"])
        audit = self.conn.execute(
            "SELECT COUNT(*) FROM audit WHERE action = ? AND target = ?",
            ("message.rejected_turn_scope", message_id),
        ).fetchone()[0]
        self.assertEqual(audit, 1)

    def test_normal_task_is_unchanged(self) -> None:
        message_id = self.enqueue("implement the fix and open a PR")
        self.assertEqual(self.row(message_id)["state"], "queued")

    def test_task_at_the_budget_is_unchanged(self) -> None:
        message_id = self.enqueue("needs 80 turns")
        self.assertEqual(self.row(message_id)["state"], "queued")

    def test_report_that_mentions_turns_is_unchanged(self) -> None:
        message_id = self.enqueue("estimated 400 turns were spent", type="report")
        self.assertEqual(self.row(message_id)["state"], "queued")

    def test_rejected_row_does_not_block_the_split_resend(self) -> None:
        first = self.enqueue("estimated 160 turns")
        self.assertEqual(self.row(first)["state"], "cancelled")
        second = self.enqueue("estimated 60 turns")
        self.assertEqual(self.row(second)["state"], "queued")

    def test_disabled_policy_leaves_the_task_queued(self) -> None:
        config = self.home / "system" / "config" / "org.json"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(
            json.dumps({"policies": {"turn_budget_preflight": {"enabled": False}}}),
            encoding="utf-8",
        )
        message_id = self.enqueue("estimated 120 turns")
        self.assertEqual(self.row(message_id)["state"], "queued")


class SendCommandPreflightTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.mailbox = inbox.Mailbox(self.settings.mail_dir)
        self.org = Org(
            agents={"main": AgentConfig(name="main", role="Chief of Staff")},
            projects={},
            schedules=[],
            defaults={},
            source=self.home / "system" / "config" / "org.json",
        )

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def send(self, body: str) -> tuple[int, str, str]:
        args = mock.Mock(
            to="main",
            sender="human",
            type="task",
            subject="do a thing",
            body=body,
            body_file=None,
            project=None,
            priority="normal",
            reply_to=None,
            root_id=None,
            idempotency_key=None,
            max_attempts=None,
            expects_reply=False,
            runner="job",
            run=False,
            json=True,
            allow_local=True,
            sha=None,
            pr=None,
            force=False,
            allow_ack=False,
            operator=True,
            depends_on=None,
            gate_deadline=None,
        )
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(
            cli, "_open", return_value=(self.settings, self.org, self.conn, self.mailbox)
        ), contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.cmd_send(args)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_send_refuses_an_oversized_task(self) -> None:
        code, stdout, stderr = self.send("estimated 120 turns of work")
        self.assertEqual(code, 3)
        self.assertIn("turn_budget", stderr)
        payload = json.loads(stdout)
        self.assertEqual(payload["state"], "cancelled")
        self.assertEqual(payload["turn_budget"]["scope_turns"], 120)

    def test_send_queues_a_normal_task(self) -> None:
        code, stdout, _ = self.send("implement the fix and open a PR")
        self.assertEqual(code, 0)
        message_id = json.loads(stdout)["id"]
        fresh = db.connect(self.settings.db_path)
        try:
            row = fresh.execute("SELECT state FROM messages WHERE id = ?", (message_id,)).fetchone()
            self.assertEqual(row["state"], "queued")
        finally:
            fresh.close()


if __name__ == "__main__":
    unittest.main()
