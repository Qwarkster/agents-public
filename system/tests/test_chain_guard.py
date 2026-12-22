"""Chain-depth guard: work about work must converge (2026-12-02, #1100).

The human complaint (msg_179618377177958fed5) is that one question produced a PR,
then process PRs about it, then tasks about those, each spawning more. These tests
pin the two structural limits and the exemptions:

* a reply chain deeper than ``max_depth`` is refused, and replying to the root is
  still allowed;
* a ``report``-type message spawns at most ``max_tasks_from_report`` task actions;
* human senders, ``question`` type and a disabled policy are unaffected.

Run with:
    python3 -m unittest system.tests.test_chain_guard -v
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import chain_guard, db, inbox, runner  # noqa: E402
from agentsctl.config import AgentConfig, Org, Settings  # noqa: E402
from agentsctl.models import AgentResult, Envelope  # noqa: E402

ENABLED = {"enabled": True, "max_depth": 3, "max_tasks_from_report": 1, "exempt_types": ("question",)}


class ChainPolicyTests(unittest.TestCase):
    def test_default_policy_is_disabled(self) -> None:
        with mock.patch.dict("os.environ", {"AGENTS_HOME": "/nonexistent-agents-home"}):
            self.assertFalse(chain_guard.policy()["enabled"])

    def test_policy_reads_the_org_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "org.json"
            source.write_text(
                json.dumps({"policies": {"chain_guard": {"enabled": True, "max_depth": 9}}}),
                encoding="utf-8",
            )
            org = Org(agents={}, projects={}, schedules=[], defaults={}, source=source)
            policy = chain_guard.policy(org)
        self.assertTrue(policy["enabled"])
        self.assertEqual(policy["max_depth"], 9)
        self.assertEqual(policy["max_tasks_from_report"], 1)


class ChainGuardTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.mailbox = inbox.Mailbox(self.settings.mail_dir)
        self.agent = AgentConfig(name="main", role="Chief of Staff")
        self.org = Org(
            agents={"main": self.agent},
            projects={},
            schedules=[],
            defaults={},
            source=self.home / "system" / "config" / "org.json",
        )

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def enqueue(self, **overrides) -> str:
        payload = {
            "to": "main",
            "from": "human",
            "type": "task",
            "subject": "do a thing",
            "body": "details",
        }
        payload.update(overrides)
        return inbox.enqueue(self.conn, Envelope.from_dict(payload), self.mailbox, ["main"])

    def row(self, message_id: str):
        return self.conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()

    def chain(self, depth: int, msg_type: str = "task") -> str:
        """A ``depth``-hop reply chain; returns the id of its deepest message."""
        parent = self.enqueue(type=msg_type)
        for _ in range(depth - 1):
            parent = self.enqueue(type=msg_type, reply_to=parent, **{"from": "main"})
        return parent

    def run_actions(self, message_id: str, actions: list[dict]) -> list[str]:
        result = AgentResult.from_dict({"status": "done", "summary": "s", "next_actions": actions})
        with mock.patch.object(runner.chain_guard, "policy", return_value=dict(ENABLED)):
            return runner._enqueue_actions(
                self.conn, self.org, self.agent, self.row(message_id), result, self.mailbox
            )


class DepthTests(ChainGuardTestCase):
    def test_depth_counts_ancestors(self) -> None:
        deepest = self.chain(4)
        self.assertEqual(chain_guard.depth(self.conn, deepest), 4)
        self.assertEqual(chain_guard.depth(self.conn, None), 0)

    def test_verdict_refuses_a_chain_past_the_cap(self) -> None:
        deepest = self.chain(4)  # cap is 3
        verdict = chain_guard.verdict(
            self.conn, sender="main", msg_type="task", reply_to=deepest, chain_policy=ENABLED
        )
        self.assertFalse(verdict["allowed"])
        self.assertEqual(verdict["reason"], chain_guard.REASON_DEPTH)

    def test_human_and_question_are_exempt(self) -> None:
        deepest = self.chain(4)
        human = chain_guard.verdict(
            self.conn, sender="human", msg_type="task", reply_to=deepest, chain_policy=ENABLED
        )
        question = chain_guard.verdict(
            self.conn, sender="main", msg_type="question", reply_to=deepest, chain_policy=ENABLED
        )
        self.assertTrue(human["allowed"])
        self.assertTrue(question["allowed"])

    def test_disabled_policy_allows_everything(self) -> None:
        deepest = self.chain(8)
        verdict = chain_guard.verdict(
            self.conn,
            sender="main",
            msg_type="task",
            reply_to=deepest,
            chain_policy={**ENABLED, "enabled": False},
        )
        self.assertTrue(verdict["allowed"])
        self.assertFalse(verdict["enforced"])

    def test_next_action_past_the_cap_is_refused_and_writes_no_row(self) -> None:
        deepest = self.chain(4)
        created = self.run_actions(
            deepest, [{"to": "main", "type": "task", "subject": "chain on", "body": "more"}]
        )
        self.assertEqual(created, [])
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM messages WHERE subject = 'chain on'").fetchone()[0],
            0,
        )

    def test_replying_to_the_root_still_enqueues(self) -> None:
        root = self.chain(4)
        created = self.run_actions(
            self.enqueue(), [{"to": "main", "type": "task", "subject": "short hop", "body": "b"}]
        )
        self.assertEqual(len(created), 1)
        self.assertEqual(chain_guard.depth(self.conn, created[0]), 2)


class ReportFanOutTests(ChainGuardTestCase):
    def test_a_report_spawns_at_most_one_task(self) -> None:
        report = self.enqueue(type="report", **{"from": "reviewer"})
        created = self.run_actions(
            report,
            [
                {"to": "main", "type": "task", "subject": "meta A", "body": "a"},
                {"to": "main", "type": "task", "subject": "meta B", "body": "b"},
            ],
        )
        self.assertEqual(len(created), 1)
        self.assertEqual(self.row(created[0])["subject"], "meta A")

    def test_a_task_parent_is_not_fanned_out_capped(self) -> None:
        task = self.enqueue()
        created = self.run_actions(
            task,
            [
                {"to": "main", "type": "task", "subject": "work A", "body": "a"},
                {"to": "main", "type": "task", "subject": "work B", "body": "b"},
            ],
        )
        self.assertEqual(len(created), 2)


if __name__ == "__main__":
    unittest.main()
