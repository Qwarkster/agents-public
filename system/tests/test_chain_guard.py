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
        root_id = parent
        for _ in range(depth - 1):
            parent = self.enqueue(
                type=msg_type,
                reply_to=parent,
                root_id=root_id,
                **{"from": "main"},
            )
        return parent

    def run_actions(
        self,
        message_id: str,
        actions: list[dict],
        *,
        failures: list[dict] | None = None,
    ) -> list[str]:
        result = AgentResult.from_dict({"status": "done", "summary": "s", "next_actions": actions})
        with mock.patch.object(runner.chain_guard, "policy", return_value=dict(ENABLED)):
            return runner._enqueue_actions(
                self.conn,
                self.org,
                self.agent,
                self.row(message_id),
                result,
                self.mailbox,
                failures=failures,
            )

    def audit_rows(self, action: str) -> list:
        return self.conn.execute(
            "SELECT * FROM audit WHERE action = ?", (action,)
        ).fetchall()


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

    def test_next_action_past_the_cap_is_rerooted_and_enqueued(self) -> None:
        deepest = self.chain(4)
        root_id = self.row(deepest)["root_id"]
        failures: list[dict] = []
        created = self.run_actions(
            deepest,
            [{"to": "main", "type": "task", "subject": "chain on", "body": "more"}],
            failures=failures,
        )
        self.assertEqual(len(created), 1)
        self.assertEqual(failures, [])
        row = self.row(created[0])
        self.assertEqual(row["reply_to"], root_id)
        self.assertEqual(row["root_id"], root_id)
        self.assertEqual(chain_guard.depth(self.conn, created[0]), 2)
        refs = json.loads(row["refs_json"])
        self.assertEqual(refs["root_message"], deepest)
        self.assertEqual(refs["chain_rerooted"]["from_message"], deepest)
        self.assertEqual(refs["chain_rerooted"]["reply_to"], root_id)
        rerooted = self.audit_rows("action.chain_rerooted")
        self.assertEqual(len(rerooted), 1)
        detail = json.loads(rerooted[0]["detail_json"])
        self.assertEqual(detail["root_id"], root_id)
        self.assertEqual(detail["depth"], 4)

    def test_chain_depth_refusal_without_a_usable_root_is_recorded(self) -> None:
        # A dangling root id cannot reset the depth, so the original refusal stands.
        deepest = self.chain(4)
        self.conn.execute(
            "UPDATE messages SET root_id = 'msg_missing_root' WHERE id = ?", (deepest,)
        )
        failures: list[dict] = []
        created = self.run_actions(
            deepest,
            [{"to": "main", "type": "task", "subject": "chain on", "body": "more"}],
            failures=failures,
        )
        self.assertEqual(created, [])
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0]["reason"], chain_guard.REASON_DEPTH)
        self.assertEqual(len(self.audit_rows("action.rejected_chain")), 1)

    def test_both_actions_past_the_cap_are_rerooted_not_dropped(self) -> None:
        deepest = self.chain(4)
        root_id = self.row(deepest)["root_id"]
        failures: list[dict] = []
        created = self.run_actions(
            deepest,
            [
                {"to": "main", "type": "task", "subject": "quasar leak", "body": "a"},
                {"to": "main", "type": "task", "subject": "zephyr drift", "body": "b"},
            ],
            failures=failures,
        )
        self.assertEqual(len(created), 2)
        self.assertEqual(failures, [])
        for message_id in created:
            row = self.row(message_id)
            self.assertEqual(row["reply_to"], root_id)
            self.assertEqual(row["root_id"], root_id)
            self.assertEqual(chain_guard.depth(self.conn, message_id), 2)
        self.assertEqual(len(self.audit_rows("action.chain_rerooted")), 2)
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM messages WHERE subject IN ('quasar leak', 'zephyr drift')"
            ).fetchone()[0],
            2,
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
        failures: list[dict] = []
        created = self.run_actions(
            report,
            [
                {"to": "main", "type": "task", "subject": "meta A", "body": "a"},
                {"to": "main", "type": "task", "subject": "meta B", "body": "b"},
            ],
            failures=failures,
        )
        self.assertEqual(len(created), 1)
        self.assertEqual(self.row(created[0])["subject"], "meta A")
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0]["reason"], chain_guard.REASON_FANOUT)
        self.assertEqual(failures[0]["subject"], "meta B")
        self.assertEqual(len(self.audit_rows("action.rejected_chain")), 1)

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


class FinalizeDelegationTests(ChainGuardTestCase):
    """Stored results and show must expose refused actions, never clean done."""

    def _run_finalize(self, message_id: str, result: AgentResult):
        inbox.claim(self.conn, "main", 600)
        message = self.row(message_id)
        execution = runner.ExecResult(
            exit_code=0, last_text="", usage={}, timed_out=False, error=None
        )

        def fake_execute(**kwargs):
            kwargs["usage_path"].write_text("{}", encoding="utf-8")
            kwargs["transcript_path"].write_text("", encoding="utf-8")
            kwargs["log_path"].write_text("", encoding="utf-8")
            kwargs["usage_path"].parent.joinpath("result.json").write_text(
                json.dumps(result.to_dict()), encoding="utf-8"
            )
            return execution

        with mock.patch.object(runner, "_execute_job", side_effect=fake_execute), \
            mock.patch.object(runner, "_persist_memories"), \
            mock.patch.object(runner, "_queue_email"), \
            mock.patch.object(runner, "preflight_cli_binary", return_value="/bin/true"), \
            mock.patch.object(
                runner.chain_guard, "policy", return_value=dict(ENABLED)
            ):
            return runner.run_message(
                conn=self.conn,
                settings=self.settings,
                org=self.org,
                message=message,
                mailbox=self.mailbox,
            )

    def test_refused_delegation_is_persisted_in_result_json_and_run_row(self) -> None:
        deepest = self.chain(4)
        self.conn.execute(
            "UPDATE messages SET root_id = 'msg_missing_root' WHERE id = ?", (deepest,)
        )
        result = AgentResult.from_dict(
            {
                "status": "done",
                "summary": "finished",
                "next_actions": [
                    {"to": "main", "type": "task", "subject": "dropped one", "body": "b"}
                ],
            }
        )
        outcome = self._run_finalize(deepest, result)
        stored_file = json.loads(
            (self.settings.out_dir / outcome.run_id / "result.json").read_text(encoding="utf-8")
        )
        run_row = self.conn.execute(
            "SELECT result_json FROM runs WHERE id = ?", (outcome.run_id,)
        ).fetchone()
        stored_row = json.loads(run_row["result_json"])
        for stored in (stored_file, stored_row):
            self.assertIn("FAILED DELEGATIONS", stored["summary"])
            self.assertIn("dropped one", stored["summary"])
            self.assertEqual(len(stored["delegation_failures"]), 1)
            self.assertEqual(
                stored["delegation_failures"][0]["reason"], chain_guard.REASON_DEPTH
            )
            self.assertEqual(stored["delegation_failures"][0]["subject"], "dropped one")
        self.assertIsNotNone(
            self.conn.execute(
                "SELECT 1 FROM audit WHERE action = 'run.delegation_failed'"
            ).fetchone()
        )
        lines = inbox.delegation_failure_lines(stored_row)
        self.assertEqual(len(lines), 1)
        self.assertIn("dropped one", lines[0])
        rendered = inbox.render_show(
            db.row_to_dict(self.row(deepest)),
            [
                {
                    "id": outcome.run_id,
                    "status": "completed",
                    "exit_code": 0,
                    "tokens": {},
                    "started_at": db.iso(),
                    "error": None,
                    "result": stored_row,
                    "transcript_path": None,
                }
            ],
            0,
            concise_mode=True,
        )
        self.assertIn("delegation failures (not enqueued)", rendered)

    def test_both_actions_past_the_cap_are_enqueued_on_finalize(self) -> None:
        deepest = self.chain(4)
        root_id = self.row(deepest)["root_id"]
        result = AgentResult.from_dict(
            {
                "status": "done",
                "summary": "finished",
                "next_actions": [
                    {"to": "main", "type": "task", "subject": "quasar leak", "body": "a"},
                    {"to": "main", "type": "task", "subject": "zephyr drift", "body": "b"},
                ],
            }
        )
        outcome = self._run_finalize(deepest, result)
        created = self.conn.execute(
            "SELECT * FROM messages WHERE subject IN ('quasar leak', 'zephyr drift')"
        ).fetchall()
        self.assertEqual(len(created), 2)
        for row in created:
            self.assertEqual(row["reply_to"], root_id)
            self.assertEqual(row["root_id"], root_id)
        stored = json.loads(
            (self.settings.out_dir / outcome.run_id / "result.json").read_text(encoding="utf-8")
        )
        self.assertNotIn("FAILED DELEGATIONS", stored["summary"])
        self.assertNotIn("delegation_failures", stored)
        self.assertEqual(
            len(self.audit_rows("action.chain_rerooted")), 2
        )


if __name__ == "__main__":
    unittest.main()
