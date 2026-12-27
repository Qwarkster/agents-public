"""Prerequisite gating (``docs/gating.md``).

Run with:  python3 -m unittest system.tests.test_gating -v
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

for _ambient in [key for key in os.environ if key.startswith("AGENTS_")]:
    del os.environ[_ambient]

from agentsctl import cli, db, gates, inbox, runner  # noqa: E402
from agentsctl.config import AgentConfig, Org, Settings  # noqa: E402
from agentsctl.models import AgentResult, Envelope  # noqa: E402


class GatingTest(unittest.TestCase):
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

    def enqueue(self, subject: str, **refs) -> str:
        envelope = Envelope.from_dict(
            {
                "to": "ops",
                "from": "main",
                "type": "task",
                "subject": subject,
                "refs": refs,
            }
        )
        return inbox.enqueue(self.conn, envelope, self.mailbox)

    def row(self, message_id: str):
        return self.conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()

    def audit(self, message_id: str, action: str) -> list:
        return self.conn.execute(
            "SELECT * FROM audit WHERE target = ? AND action = ?", (message_id, action)
        ).fetchall()

    def test_no_deps_is_claimable_exactly_as_before(self) -> None:
        """Regression: an undeclared message is claimed on the first pass."""
        message_id = self.enqueue("plain work")
        claimed = inbox.claim(self.conn, "ops", 60)
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["id"], message_id)
        self.assertEqual(claimed["attempts"], 1)
        refs = db.loads(self.row(message_id)["refs_json"], {})
        self.assertNotIn("depends_on", refs)
        self.assertNotIn("gate_released_at", refs)
        self.assertEqual(self.audit(message_id, "message.gate_released"), [])

    def test_unmet_dependency_is_never_claimed(self) -> None:
        prerequisite = self.enqueue("bootstrap repo")
        dependent = self.enqueue("use repo", depends_on=[prerequisite])
        claimed = inbox.claim(self.conn, "ops", 60)
        self.assertEqual(claimed["id"], prerequisite)
        # The prerequisite now runs; the dependent must still not be claimable.
        self.assertIsNone(inbox.claim(self.conn, "ops", 60))
        row = self.row(dependent)
        self.assertEqual(row["state"], "queued")
        self.assertEqual(row["attempts"], 0)
        runs = self.conn.execute(
            "SELECT COUNT(*) AS n FROM runs WHERE message_id = ?", (dependent,)
        ).fetchone()["n"]
        self.assertEqual(runs, 0)

    def test_status_names_the_blocker_and_dependent(self) -> None:
        prerequisite = self.enqueue("bootstrap repo")
        dependent = self.enqueue("use repo", depends_on=[prerequisite])
        snapshot = cli._gated_snapshot(self.conn)
        self.assertEqual(len(snapshot), 1)
        self.assertEqual(snapshot[0]["id"], dependent)
        self.assertEqual(snapshot[0]["agent"], "ops")
        self.assertEqual(snapshot[0]["on"], [prerequisite])

    def test_release_is_exactly_once_when_the_prerequisite_finishes_done(self) -> None:
        prerequisite = self.enqueue("bootstrap repo")
        dependent = self.enqueue("use repo", depends_on=[prerequisite])
        inbox.claim(self.conn, "ops", 60)
        inbox.set_state(self.conn, prerequisite, "done")
        first = inbox.claim(self.conn, "ops", 60)
        self.assertEqual(first["id"], dependent)
        self.assertEqual(len(self.audit(dependent, "message.gate_released")), 1)
        # A second pass over the queue finds nothing: the release was one-shot
        # and the only claim was the one above.
        self.assertIsNone(inbox.claim(self.conn, "ops", 60))
        self.assertEqual(len(self.audit(dependent, "message.gate_released")), 1)

    def test_failed_prerequisite_escalates_past_the_deadline(self) -> None:
        prerequisite = self.enqueue("bootstrap repo")
        past = db.iso(db.utcnow() - timedelta(hours=1))
        dependent = self.enqueue("use repo", depends_on=[prerequisite], gate_deadline=past)
        inbox.claim(self.conn, "ops", 60)
        inbox.set_state(self.conn, prerequisite, "failed", error="clone failed")
        self.assertIsNone(inbox.claim(self.conn, "ops", 60))
        row = self.row(dependent)
        self.assertEqual(row["state"], "needs_input")
        self.assertIn(f"gated on {prerequisite}", row["last_error"] or "")
        self.assertEqual(row["attempts"], 0)
        self.assertEqual(len(self.audit(dependent, "message.gate_escalated")), 1)

    def test_blocked_before_the_deadline_stays_gated_not_escalated(self) -> None:
        prerequisite = self.enqueue("bootstrap repo")
        dependent = self.enqueue("use repo", depends_on=[prerequisite])
        inbox.claim(self.conn, "ops", 60)
        inbox.set_state(self.conn, prerequisite, "failed", error="clone failed")
        self.assertIsNone(inbox.claim(self.conn, "ops", 60))
        self.assertEqual(self.row(dependent)["state"], "queued")

    def test_cancelled_prerequisite_escalates_without_waiting_for_deadline(self) -> None:
        prerequisite = self.enqueue("bootstrap repo")
        dependent = self.enqueue("use repo", depends_on=[f"msg:{prerequisite}"])
        inbox.claim(self.conn, "ops", 60)
        inbox.set_state(
            self.conn, prerequisite, "cancelled", reason="coalesced duplicate", code="duplicate"
        )
        self.assertIsNone(inbox.claim(self.conn, "ops", 60))
        row = self.row(dependent)
        self.assertEqual(row["state"], "needs_input")
        self.assertIn(f"prerequisite msg:{prerequisite} was cancelled", row["last_error"] or "")
        self.assertEqual(row["attempts"], 0)
        audits = self.audit(dependent, "message.gate_escalated")
        self.assertEqual(len(audits), 1)
        detail = dict(audits[0])
        self.assertIn(f"msg:{prerequisite}", str(detail))

    def test_unevaluable_precondition_fails_closed(self) -> None:
        # Bypass CLI validation to simulate a precondition no resolver knows.
        dependent = self.enqueue("use repo", depends_on=["mystery:thing"])
        other = self.enqueue("ordinary work")
        claimed = inbox.claim(self.conn, "ops", 60)
        self.assertEqual(claimed["id"], other)
        self.assertEqual(self.row(dependent)["state"], "queued")
        self.assertEqual(self.row(dependent)["attempts"], 0)
        self.assertIsNone(inbox.claim(self.conn, "ops", 60))

    def test_unknown_message_dependency_is_rejected_at_send(self) -> None:
        with self.assertRaises(ValueError):
            gates.validate_deps(self.conn, ["msg_does_not_exist"])

    def test_unknown_precondition_kind_is_rejected_at_send(self) -> None:
        with self.assertRaises(ValueError):
            gates.validate_deps(self.conn, ["mystery:thing"])

    def test_project_message_rejects_bare_pr_dep_at_send(self) -> None:
        with self.assertRaises(ValueError) as caught:
            gates.validate_deps(self.conn, ["pr:261"], project="ot-python")
        message = str(caught.exception)
        self.assertIn("pr:261", message)
        self.assertIn("pr:Qwarkster/OT-Python#261", message)
        self.assertEqual(
            gates.validate_deps(
                self.conn, ["pr:Qwarkster/OT-Python#261"], project="ot-python"
            ),
            ["pr:Qwarkster/OT-Python#261"],
        )
        # Non-project messages keep the bare default-repo form.
        self.assertEqual(gates.validate_deps(self.conn, ["pr:261"]), ["pr:261"])

    def test_project_bare_pr_evaluates_unknown_even_if_default_repo_pr_merged(self) -> None:
        gates._GH_CACHE.clear()
        merged = (0, '{"state": "MERGED"}', "")
        with mock.patch.object(gates, "_gh", return_value=merged) as gh:
            self.assertEqual(
                gates.evaluate(self.conn, "pr:261", project="ot-python"), "unknown"
            )
            gh.assert_not_called()
            # Untagged/ops messages still resolve the bare form against the default repo.
            self.assertEqual(gates.evaluate(self.conn, "pr:261"), "done")
            gh.assert_called_once_with(
                ["pr", "view", "261", "--repo", "Qwarkster/agents", "--json", "state"],
                "pr:Qwarkster/agents#261",
            )
            gates._GH_CACHE.clear()
            gh.reset_mock()
            self.assertEqual(
                gates.evaluate(
                    self.conn, "pr:Qwarkster/OT-Python#261", project="ot-python"
                ),
                "done",
            )
            gh.assert_called_once_with(
                ["pr", "view", "261", "--repo", "Qwarkster/OT-Python", "--json", "state"],
                "pr:Qwarkster/OT-Python#261",
            )

    def test_project_gate_release_audits_resolved_repo(self) -> None:
        gates._GH_CACHE.clear()
        dep = "pr:Qwarkster/OT-Python#261"
        envelope = Envelope.from_dict(
            {
                "to": "ops",
                "from": "main",
                "type": "task",
                "subject": "release ot-python",
                "project": "ot-python",
                "refs": {"depends_on": [dep]},
            }
        )
        message_id = inbox.enqueue(self.conn, envelope, self.mailbox)
        with mock.patch.object(
            gates, "_gh", return_value=(0, '{"state": "MERGED"}', "")
        ):
            outcome = inbox.sweep_gates(self.conn)
        self.assertEqual(outcome["released"], [message_id])
        detail = json.loads(
            self.audit(message_id, "message.gate_released")[0]["detail_json"]
        )
        self.assertEqual(detail["resolved"], {dep: "Qwarkster/OT-Python"})

    def test_project_bare_pr_stays_gated_even_if_default_repo_pr_merged(self) -> None:
        gates._GH_CACHE.clear()
        envelope = Envelope.from_dict(
            {
                "to": "ops",
                "from": "main",
                "type": "task",
                "subject": "stale bare gate",
                "project": "ot-python",
                "refs": {"depends_on": ["pr:261"]},
            }
        )
        message_id = inbox.enqueue(self.conn, envelope, self.mailbox)
        with mock.patch.object(
            gates, "_gh", return_value=(0, '{"state": "MERGED"}', "")
        ) as gh:
            outcome = inbox.sweep_gates(self.conn)
        self.assertEqual(outcome["released"], [])
        gh.assert_not_called()
        self.assertEqual(self.row(message_id)["state"], "queued")

    def test_merge_task_cannot_gate_on_its_own_pr(self) -> None:
        """showcase#52: a merge gated on the PR it merges can never release."""
        with self.assertRaises(ValueError) as caught:
            gates.validate_deps(
                self.conn,
                ["pr:example-org/showcase#52"],
                subject="Merge showcase PR #52",
                body="pm merges #52 under project policy.",
            )
        message = str(caught.exception)
        self.assertIn("pr:example-org/showcase#52", message)
        self.assertIn("MERGED", message)

    def test_merge_order_in_the_body_is_refused_too(self) -> None:
        with self.assertRaises(ValueError):
            gates.validate_deps(
                self.conn,
                ["pr:example-org/showcase#52"],
                subject="showcase release",
                body="Please merge #52 once CI is green.",
            )
        with self.assertRaises(ValueError):
            gates.validate_deps(
                self.conn,
                ["pr:example-org/showcase#52"],
                subject="CI is green",
                body="After CI is green, merge #52.",
            )

    def test_descriptive_merge_mention_is_not_an_order(self) -> None:
        for body in (
            "Verify showcase after the merge of #52 lands.",
            "Check the live site after #52 merges.",
            "Confirm #52 was merged before the demo.",
            "Do not merge #52 until a reviewer approves.",
            "The merge scope rule names #52; merge only what this dispatch names.",
        ):
            with self.subTest(body=body):
                deps = gates.validate_deps(
                    self.conn, ["pr:example-org/showcase#52"], body=body
                )
                self.assertEqual(deps, ["pr:example-org/showcase#52"])

    def test_caller_side_gate_on_a_pr_still_enqueues(self) -> None:
        """frontend's countdown task legitimately waits for #52 to merge."""
        subject = "Countdown project: start once showcase #52 is in"
        deps = gates.validate_deps(
            self.conn,
            ["pr:example-org/showcase#52"],
            subject=subject,
            body="After the merge of #52, scaffold the countdown project.",
        )
        message_id = self.enqueue(subject, depends_on=deps)
        self.assertEqual(gates.deps_for(self.row(message_id)), ["pr:example-org/showcase#52"])
        self.assertEqual(self.row(message_id)["state"], "queued")

    def test_cli_send_refuses_a_self_gated_merge(self) -> None:
        self.write_org_config()
        with contextlib.redirect_stderr(io.StringIO()):
            code = cli.main(
                [
                    "--home",
                    str(self.home),
                    "send",
                    "--to",
                    "ops",
                    "--subject",
                    "Merge showcase PR #52",
                    "--body",
                    "Squash-merge #52.",
                    "--depends-on",
                    "pr:example-org/showcase#52",
                ]
            )
        self.assertEqual(code, 2)
        self.assertEqual(
            self.conn.execute("SELECT 1 FROM messages").fetchall(), []
        )

    def test_override_releases_once_and_is_audited(self) -> None:
        prerequisite = self.enqueue("bootstrap repo")
        dependent = self.enqueue("use repo", depends_on=[prerequisite])
        result = gates.override(self.conn, dependent, "human", "human waived the repo")
        self.assertEqual(result["id"], dependent)
        audit = self.audit(dependent, "message.gate_override")
        self.assertEqual(len(audit), 1)
        self.assertIn("human waived the repo", audit[0]["detail_json"])
        with self.assertRaises(ValueError):
            gates.override(self.conn, dependent, "human", "again")
        claimed = inbox.claim(self.conn, "ops", 60)
        self.assertEqual(claimed["id"], prerequisite)
        released = inbox.claim(self.conn, "ops", 60)
        self.assertEqual(released["id"], dependent)
        inbox.set_state(self.conn, prerequisite, "done")

    def test_override_refuses_an_ungated_message(self) -> None:
        message_id = self.enqueue("plain work")
        with self.assertRaises(ValueError):
            gates.override(self.conn, message_id, "human", "nothing to waive")

    def test_approval_precondition_reads_shared_memory(self) -> None:
        dependent = self.enqueue("merge release", depends_on=["approval:release-2026-12"])
        self.assertEqual(gates.evaluate(self.conn, "approval:release-2026-12"), "pending")
        now = db.iso()
        self.conn.execute(
            "INSERT INTO memories(id, scope, agent, key, value, created_at, updated_at)"
            " VALUES ('m1', 'shared', 'human', 'gate.approval.release-2026-12',"
            " 'approved by human', ?, ?)",
            (now, now),
        )
        self.assertEqual(gates.evaluate(self.conn, "approval:release-2026-12"), "done")
        prerequisite_free = self.enqueue("ordinary work")
        claimed_ids = set()
        for _ in range(2):
            claimed = inbox.claim(self.conn, "ops", 60)
            self.assertIsNotNone(claimed)
            claimed_ids.add(claimed["id"])
        self.assertEqual(claimed_ids, {dependent, prerequisite_free})

    def test_send_and_ungate_flags_are_wired(self) -> None:
        parser = cli.build_parser()
        args = parser.parse_args(
            [
                "send",
                "--to",
                "ops",
                "--subject",
                "dependent",
                "--depends-on",
                "msg_a",
                "--depends-on",
                "repo:example-org/falling-blocks",
                "--gate-deadline",
                "2026-12-06T00:00:00Z",
            ]
        )
        self.assertEqual(args.depends_on, ["msg_a", "repo:example-org/falling-blocks"])
        self.assertEqual(args.gate_deadline, "2026-12-06T00:00:00Z")
        ungate = parser.parse_args(["ungate", "msg_a", "--as", "ops", "--reason", "approved"])
        self.assertEqual(ungate.func, cli.cmd_ungate)
        self.assertEqual(ungate.actor, "ops")

    def write_org_config(self) -> None:
        config = self.settings.org_config_path
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({"agents": {"ops": {"role": "Ops"}}}), encoding="utf-8")

    def test_ls_json_with_a_gated_row_stays_valid_json(self) -> None:
        """B1: the human gate line must never land on the JSON document."""
        self.write_org_config()
        prerequisite = self.enqueue("bootstrap repo")
        dependent = self.enqueue("use repo", depends_on=[f"msg:{prerequisite}"])
        args = argparse.Namespace(
            home=str(self.home), json=True, agent=None, state=None, limit=50, category=None
        )
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = cli.cmd_ls(args)
        self.assertEqual(code, 0)
        payload = json.loads(buffer.getvalue())
        by_id = {item["id"]: item for item in payload}
        self.assertNotIn("gate", by_id[prerequisite])
        self.assertEqual(by_id[dependent]["gate"]["on"], [f"msg:{prerequisite}"])

    def test_show_text_names_the_live_dependency_result(self) -> None:
        """N1: the text path uses the live verdict, not the JSON payload."""
        self.write_org_config()
        prerequisite = self.enqueue("bootstrap repo")
        dependent = self.enqueue("use repo", depends_on=[f"msg:{prerequisite}"])
        args = argparse.Namespace(
            home=str(self.home), id=dependent, json=False, trace=False, full_body=False, payload=False
        )
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = cli.cmd_show(args)
        self.assertEqual(code, 0)
        self.assertIn(f"gated on msg:{prerequisite} (pending)", buffer.getvalue())


class ChainTest(unittest.TestCase):
    """Chain declarations: depends_on_previous, atomic apply, release deadlines."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.mailbox = inbox.Mailbox(self.settings.mail_dir)
        self.agent = AgentConfig(name="main", role="Lead")
        self.org = Org(
            agents={
                "main": self.agent,
                "ops": AgentConfig(name="ops", role="Ops"),
                "pm": AgentConfig(name="pm", role="PM"),
            },
            projects={},
            schedules=[],
            defaults={},
            source=self.home / "system" / "config" / "org.json",
        )

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def enqueue(self, subject: str, **refs) -> str:
        envelope = Envelope.from_dict(
            {"to": "ops", "from": "main", "type": "task", "subject": subject, "refs": refs}
        )
        return inbox.enqueue(self.conn, envelope, self.mailbox)

    def row(self, message_id: str):
        return self.conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()

    def audit(self, message_id: str, action: str) -> list:
        return self.conn.execute(
            "SELECT * FROM audit WHERE target = ? AND action = ?", (message_id, action)
        ).fetchall()

    def run_actions(self, actions: list[dict], *, failures: list[dict] | None = None) -> list[str]:
        parent = self.enqueue("chain parent")
        inbox.set_state(self.conn, parent, "done")
        result = AgentResult.from_dict(
            {"status": "done", "summary": "plan", "next_actions": actions}
        )
        return runner._enqueue_actions(
            self.conn,
            self.org,
            self.agent,
            self.row(parent),
            result,
            self.mailbox,
            failures=failures,
        )

    def test_depends_on_previous_orders_a_three_link_chain(self) -> None:
        created = self.run_actions(
            [
                {"to": "ops", "subject": "L1 deliver", "body": "one"},
                {
                    "to": "pm",
                    "subject": "L2 release",
                    "body": "two",
                    "depends_on_previous": True,
                    "gate_deadline": "auto:+48h",
                },
                {
                    "to": "ops",
                    "subject": "L3 deliver",
                    "body": "three",
                    "depends_on_previous": True,
                },
            ]
        )
        self.assertEqual(len(created), 3)
        l1, l2, l3 = created
        self.assertEqual(gates.deps_for(self.row(l2)), [f"msg:{l1}"])
        self.assertEqual(gates.deps_for(self.row(l3)), [f"msg:{l2}"])
        self.assertEqual(len(self.audit(l2, "action.gated")), 1)

        # Only the head is claimable; links 2 and 3 hold with zero attempts.
        self.assertEqual(inbox.claim(self.conn, "ops", 60)["id"], l1)
        self.assertIsNone(inbox.claim(self.conn, "pm", 60))
        self.assertIsNone(inbox.claim(self.conn, "ops", 60))
        self.assertEqual(self.row(l2)["attempts"], 0)
        self.assertEqual(self.row(l3)["attempts"], 0)

        inbox.set_state(self.conn, l1, "done")
        self.assertEqual(inbox.claim(self.conn, "pm", 60)["id"], l2)
        self.assertIsNone(inbox.claim(self.conn, "ops", 60))
        inbox.set_state(self.conn, l2, "done")
        self.assertEqual(inbox.claim(self.conn, "ops", 60)["id"], l3)
        self.assertIsNone(inbox.claim(self.conn, "ops", 60))
        # Each link released exactly once, and each dependency only when its
        # immediate predecessor finished.
        self.assertEqual(len(self.audit(l2, "message.gate_released")), 1)
        self.assertEqual(len(self.audit(l3, "message.gate_released")), 1)

    def test_auto_deadline_is_anchored_to_release_not_enqueue(self) -> None:
        created = self.run_actions(
            [
                {"to": "ops", "subject": "head", "body": "one"},
                {
                    "to": "ops",
                    "subject": "tail",
                    "body": "two",
                    "depends_on_previous": True,
                    "gate_deadline": "auto:+48h",
                },
            ]
        )
        head, tail = created
        # Before the release there is no clock: a far-future "now" is still gated.
        self.assertEqual(
            gates.verdict(self.conn, self.row(tail), now="2027-01-01T00:00:00Z")["state"],
            "gated",
        )
        self.assertIsNone(gates.deadline_for(self.row(tail)))
        inbox.set_state(self.conn, head, "done")
        release_at = "2026-12-05T10:00:00Z"
        self.assertEqual(inbox.claim(self.conn, "ops", 60, now=release_at)["id"], tail)
        refs = gates.refs_of(self.row(tail))
        self.assertEqual(refs["gate_deadline"], "2026-12-07T10:00:00Z")
        self.assertEqual(refs["gate_released_at"], release_at)
        self.assertEqual(len(self.audit(tail, "message.gate_deadline_anchored")), 1)

    def test_malformed_dependency_drops_only_that_action(self) -> None:
        failures: list[dict] = []
        created = self.run_actions(
            [
                {"to": "ops", "subject": "valid head", "body": "one"},
                {"to": "ops", "subject": "bad dep", "body": "two", "depends_on": ["msg_nope"]},
                {
                    "to": "ops",
                    "subject": "orphan",
                    "body": "three",
                    "depends_on_previous": True,
                },
            ],
            failures=failures,
        )
        self.assertEqual(len(created), 1)
        self.assertEqual(len(failures), 2)
        self.assertIn("unknown message", failures[0]["error"])
        self.assertIn("preceding next_action was not created", failures[1]["error"])
        self.assertEqual(
            len(self.conn.execute("SELECT 1 FROM messages WHERE subject = 'bad dep'").fetchall()), 0
        )
        self.assertEqual(
            len(self.conn.execute("SELECT 1 FROM messages WHERE subject = 'orphan'").fetchall()), 0
        )

    def test_action_gate_rejects_bare_pr_on_project_action(self) -> None:
        deps, deadline, error = runner._action_gate(
            self.conn,
            {"depends_on": ["pr:261"], "subject": "project work", "body": ""},
            None,
            project="ot-python",
        )
        self.assertEqual(deps, [])
        self.assertIsNone(deadline)
        self.assertIn("pr:Qwarkster/OT-Python#261", error)

    def test_self_gated_merge_action_is_dropped_not_queued(self) -> None:
        """A next_action to merge #52 must not gate on pr:#52 (showcase#52)."""
        failures: list[dict] = []
        created = self.run_actions(
            [
                {
                    "to": "pm",
                    "subject": "Merge showcase PR #52",
                    "body": "Squash-merge #52 per project policy.",
                    "depends_on": ["pr:example-org/showcase#52"],
                    "gate_deadline": "auto:+48h",
                },
                {"to": "ops", "subject": "countdown scaffold", "body": "independent work"},
            ],
            failures=failures,
        )
        self.assertEqual(len(created), 1)
        self.assertEqual(
            self.conn.execute(
                "SELECT 1 FROM messages WHERE subject = 'Merge showcase PR #52'"
            ).fetchall(),
            [],
        )
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0]["reason"], "gate")
        self.assertIn("MERGED", failures[0]["error"])
        self.assertEqual(
            len(
                self.conn.execute(
                    "SELECT 1 FROM audit WHERE action = 'action.invalid_gate'"
                ).fetchall()
            ),
            1,
        )

    def test_auto_deadline_waits_for_every_dependency(self) -> None:
        first = self.enqueue("dep one")
        second = self.enqueue("dep two")
        tail = self.enqueue(
            "multi-dep tail",
            depends_on=[f"msg:{first}", f"msg:{second}"],
            gate_deadline="auto:+48h",
        )
        inbox.set_state(self.conn, first, "done")
        # One of two deps is done; a far-future sweep must neither anchor the
        # clock nor escalate while `second` is still live.
        inbox.sweep_gates(self.conn, now="2030-01-01T00:00:00Z")
        row = self.row(tail)
        self.assertEqual(gates.refs_of(row)["gate_deadline"], "auto:+48h")
        self.assertNotIn("gate_released_at", gates.refs_of(row))
        self.assertEqual(row["state"], "queued")
        claimed = inbox.claim(self.conn, "ops", 60, now="2030-01-01T00:00:00Z")
        self.assertIsNotNone(claimed)
        self.assertNotEqual(claimed["id"], tail)
        self.assertEqual(self.row(tail)["state"], "queued")

        # The whole gate resolves: anchor to that moment and release together.
        inbox.set_state(self.conn, second, "done")
        release_at = "2030-01-01T00:00:00Z"
        claimed = inbox.claim(self.conn, "ops", 60, now=release_at)
        self.assertEqual(claimed["id"], tail)
        refs = gates.refs_of(self.row(tail))
        self.assertEqual(refs["gate_deadline"], "2030-01-03T00:00:00Z")
        self.assertEqual(refs["gate_released_at"], release_at)

    def test_wrongly_shaped_chain_fields_drop_the_action(self) -> None:
        failures: list[dict] = []
        created = self.run_actions(
            [
                {"to": "ops", "subject": "bad depends_on", "depends_on": 42},
                {"to": "ops", "subject": "bad previous", "depends_on_previous": "yes"},
                {"to": "ops", "subject": "bad deadline", "gate_deadline": 48},
                {"to": "ops", "subject": "good link"},
            ],
            failures=failures,
        )
        self.assertEqual(len(created), 1)
        self.assertEqual(len(failures), 3)
        self.assertTrue(
            all("invalid chain declaration" in item["error"] for item in failures)
        )
        for subject in ("bad depends_on", "bad previous", "bad deadline"):
            rows = self.conn.execute(
                "SELECT 1 FROM messages WHERE subject = ?", (subject,)
            ).fetchall()
            self.assertEqual(len(rows), 0, subject)

    def test_chain_cli_refuses_depends_on_previous_on_the_head(self) -> None:
        self.write_org()
        path = self.write_chain(
            [
                {"to": "ops", "subject": "H1", "body": "one", "depends_on_previous": True},
                {"to": "ops", "subject": "H2", "body": "two", "gate": "previous"},
            ]
        )
        for action in ("plan", "apply"):
            buffer = io.StringIO()
            with contextlib.redirect_stderr(buffer):
                code = cli.main(["--home", str(self.home), "chain", action, "--file", path])
            self.assertEqual(code, 2)
            self.assertIn("depends_on_previous has no preceding link", buffer.getvalue())
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) AS n FROM messages").fetchone()["n"], 0
        )

    def test_chain_apply_is_unclaimable_until_every_link_exists(self) -> None:
        self.write_org()
        path = self.write_chain(
            [
                {"to": "ops", "subject": "A1", "body": "one"},
                {"to": "pm", "subject": "A2", "body": "two", "gate": "previous"},
                {"to": "ops", "subject": "A3", "body": "three", "gate": "previous"},
            ]
        )
        original = inbox.enqueue
        state: dict = {"calls": 0}

        def flaky(conn, envelope, *args, **kwargs):
            state["calls"] += 1
            if state["calls"] == 3:
                raise RuntimeError("simulated failure")
            message_id = original(conn, envelope, *args, **kwargs)
            if state["calls"] == 2:
                head = conn.execute(
                    "SELECT * FROM messages WHERE subject = 'A1'"
                ).fetchone()
                state["mid_verdict"] = gates.verdict(conn, head)["state"]
                state["mid_claim"] = inbox.claim(conn, "ops", 60)
            return message_id

        with mock.patch.object(inbox, "enqueue", flaky):
            buffer = io.StringIO()
            with contextlib.redirect_stderr(buffer):
                code = cli.main(["--home", str(self.home), "chain", "apply", "--file", path])
        self.assertEqual(code, 1)
        self.assertIn("simulated failure", buffer.getvalue())
        self.assertEqual(state["mid_verdict"], "gated")
        self.assertIsNone(state["mid_claim"])
        rows = self.conn.execute(
            "SELECT subject, state, idempotency_key FROM messages ORDER BY created_at"
        ).fetchall()
        self.assertEqual([row["subject"] for row in rows], ["A1", "A2"])
        self.assertTrue(all(row["state"] == "cancelled" for row in rows))
        self.assertTrue(all(row["idempotency_key"] is None for row in rows))
        self.assertIsNone(inbox.claim(self.conn, "ops", 60))

    def test_chain_apply_replays_instead_of_duplicating(self) -> None:
        self.write_org()
        path = self.write_chain(
            [
                {"to": "ops", "subject": "R1", "body": "one"},
                {"to": "pm", "subject": "R2", "body": "two", "gate": "previous"},
            ]
        )

        def apply_chain() -> dict:
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                code = cli.main(
                    ["--home", str(self.home), "chain", "apply", "--file", path, "--json"]
                )
            self.assertEqual(code, 0)
            return json.loads(buffer.getvalue())

        first = apply_chain()
        second = apply_chain()
        self.assertFalse(first.get("replayed"))
        self.assertTrue(second.get("replayed"))
        self.assertEqual(
            [link["id"] for link in second["links"]],
            [link["id"] for link in first["links"]],
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) AS n FROM messages").fetchone()["n"], 2
        )

    def write_org(self) -> None:
        config = self.settings.org_config_path
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(
            json.dumps(
                {
                    "agents": {
                        "main": {"role": "Lead"},
                        "ops": {"role": "Ops"},
                        "pm": {"role": "PM"},
                    }
                }
            ),
            encoding="utf-8",
        )

    def write_chain(self, links: list[dict]) -> str:
        path = self.home / "chain.json"
        path.write_text(json.dumps(links), encoding="utf-8")
        return str(path)

    def test_chain_cli_apply_creates_ordered_ids_and_show_walks_them(self) -> None:
        self.write_org()
        path = self.write_chain(
            [
                {"to": "ops", "subject": "C1", "body": "one", "gate_deadline": "auto:+48h"},
                {"to": "pm", "subject": "C2", "body": "two", "gate": "previous"},
                {"to": "ops", "subject": "C3", "body": "three", "gate": "previous"},
            ]
        )
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = cli.main(["--home", str(self.home), "chain", "apply", "--file", path, "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(buffer.getvalue())
        self.assertEqual(len(payload["links"]), 3)
        ids = [link["id"] for link in payload["links"]]
        self.assertEqual(gates.deps_for(self.row(ids[1])), [f"msg:{ids[0]}"])
        self.assertEqual(gates.deps_for(self.row(ids[2])), [f"msg:{ids[1]}"])
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = cli.main(
                ["--home", str(self.home), "chain", "show", ids[1], "--json"]
            )
        self.assertEqual(code, 0)
        shown = json.loads(buffer.getvalue())
        self.assertEqual([link["id"] for link in shown["links"]], ids)
        self.assertEqual(shown["links"][1]["gate"], "gated")

    def test_chain_cli_refuses_a_malformed_chain_and_creates_nothing(self) -> None:
        self.write_org()
        path = self.write_chain(
            [
                {"to": "ops", "subject": "C1", "body": "one"},
                {"to": "ops", "subject": "C2", "body": "two", "depends_on": ["mystery:thing"]},
            ]
        )
        buffer = io.StringIO()
        with contextlib.redirect_stderr(buffer):
            code = cli.main(["--home", str(self.home), "chain", "apply", "--file", path])
        self.assertEqual(code, 2)
        self.assertIn("nothing created", buffer.getvalue())
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) AS n FROM messages").fetchone()["n"], 0
        )


class HandoffInputsTest(unittest.TestCase):
    """SI-221: typed handoff inputs round-trip and persist in message refs."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.mailbox = inbox.Mailbox(self.settings.mail_dir)
        self.agent = AgentConfig(name="main", role="Lead")
        self.org = Org(
            agents={
                "main": self.agent,
                "ops": AgentConfig(name="ops", role="Ops"),
            },
            projects={},
            schedules=[],
            defaults={},
            source=self.home / "system" / "config" / "org.json",
        )

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def row(self, message_id: str):
        return self.conn.execute(
            "SELECT * FROM messages WHERE id = ?", (message_id,)
        ).fetchone()

    def run_actions(self, actions: list[dict], *, failures: list[dict] | None = None) -> list[str]:
        envelope = Envelope.from_dict(
            {"to": "ops", "from": "main", "type": "task", "subject": "parent"}
        )
        parent = inbox.enqueue(self.conn, envelope, self.mailbox)
        inbox.set_state(self.conn, parent, "done")
        result = AgentResult.from_dict(
            {"status": "done", "summary": "plan", "next_actions": actions}
        )
        return runner._enqueue_actions(
            self.conn,
            self.org,
            self.agent,
            self.row(parent),
            result,
            self.mailbox,
            failures=failures,
        )

    def test_inputs_persist_in_message_refs(self) -> None:
        created = self.run_actions(
            [
                {
                    "to": "ops",
                    "subject": "delegate",
                    "body": "b",
                    "inputs": {"reason": "dup", "priority": 2},
                }
            ]
        )
        self.assertEqual(len(created), 1)
        refs = gates.refs_of(self.row(created[0]))
        self.assertEqual(refs["inputs"], {"reason": "dup", "priority": 2})

    def test_action_without_inputs_has_no_inputs_ref(self) -> None:
        created = self.run_actions(
            [{"to": "ops", "subject": "plain", "body": "b"}]
        )
        self.assertEqual(len(created), 1)
        self.assertNotIn("inputs", gates.refs_of(self.row(created[0])))

    def test_invalid_or_oversized_inputs_drop_only_that_action(self) -> None:
        failures: list[dict] = []
        created = self.run_actions(
            [
                {"to": "ops", "subject": "not object", "body": "b", "inputs": "x"},
                {
                    "to": "ops",
                    "subject": "nested value",
                    "body": "b",
                    "inputs": {"k": {"nested": 1}},
                },
                {
                    "to": "ops",
                    "subject": "too many keys",
                    "body": "b",
                    "inputs": {f"k{i}": i for i in range(13)},
                },
                {
                    "to": "ops",
                    "subject": "oversized",
                    "body": "b",
                    "inputs": {"k": "x" * 2048},
                },
                {"to": "ops", "subject": "good", "body": "b", "inputs": {"ok": True}},
            ],
            failures=failures,
        )
        self.assertEqual(len(created), 1)
        self.assertEqual(len(failures), 4)
        self.assertTrue(all(item["reason"] == "inputs" for item in failures))
        self.assertEqual(gates.refs_of(self.row(created[0]))["inputs"], {"ok": True})
        for subject in ("not object", "nested value", "too many keys", "oversized"):
            rows = self.conn.execute(
                "SELECT 1 FROM messages WHERE subject = ?", (subject,)
            ).fetchall()
            self.assertEqual(rows, [], subject)


if __name__ == "__main__":
    unittest.main()
