"""SI-024/W9: content-derived idempotency for dispatched and inbound mail.

``runner._enqueue_actions`` dedupes on scope, content and intent keys; the
enqueue boundary itself rejects a byte-identical re-send to the same recipient
inside the dedupe window (scheduled ticks excepted). Explicit keys stay
authoritative.

Run with:  python3 -m unittest system.tests.test_dispatch_idempotency -v
"""

from __future__ import annotations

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

from agentsctl import db, inbox, runner  # noqa: E402
from agentsctl.config import AgentConfig, Org, Settings  # noqa: E402
from agentsctl.models import AgentResult, Envelope  # noqa: E402


class DispatchIdempotencyTest(unittest.TestCase):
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
            agents={
                "main": self.agent,
                "reviewer": AgentConfig(name="reviewer", role="Reviewer"),
            },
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
        return inbox.enqueue(self.conn, Envelope.from_dict(payload), self.mailbox, list(self.org.agents))

    def message_row(self, message_id: str):
        return self.conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()

    def dispatch(self, message, actions, run_id: str = "run_a") -> list[str]:
        result = AgentResult.from_dict(
            {"status": "done", "summary": "delegating", "next_actions": actions}
        )
        return runner._enqueue_actions(
            self.conn, self.org, self.agent, message, result, self.mailbox, run_id=run_id
        )

    def age(self, message_id: str, *, state: str = "done", hours: int = 2) -> None:
        old = db.iso(db.utcnow() - timedelta(hours=hours))
        self.conn.execute(
            "UPDATE messages SET state = ?, completed_at = ?, updated_at = ? WHERE id = ?",
            (state, old, old, message_id),
        )
        self.conn.commit()

    def children(self, parent_id: str) -> list:
        return self.conn.execute(
            "SELECT * FROM messages WHERE reply_to = ? ORDER BY created_at", (parent_id,)
        ).fetchall()

    def dispatched_count(self, recipient: str, sender: str | None = None) -> int:
        sql = "SELECT COUNT(*) AS n FROM messages WHERE recipient = ?"
        params: list = [recipient]
        if sender is not None:
            sql += " AND sender = ?"
            params.append(sender)
        return self.conn.execute(sql, params).fetchone()["n"]

    def dispatch_from_new_source(self, actions, subject: str = "tick") -> list[str]:
        """One scheduler tick: a new source message id, same delegation."""
        parent_id = self.enqueue(subject=subject)
        return self.dispatch(self.message_row(parent_id), actions)

    def dedup_audits(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM audit WHERE action = 'message.deduplicated' ORDER BY rowid"
        ).fetchall()
        return [json.loads(row["detail_json"]) for row in rows]

    def test_identical_actions_in_one_thread_enqueue_once(self) -> None:
        parent_id = self.enqueue()
        message = self.message_row(parent_id)
        actions = [{"to": "reviewer", "type": "task", "subject": "review X", "body": "please"}]

        first = self.dispatch(message, actions, "run_a")
        # A later run in the same thread repeats the action byte for byte.
        second = self.dispatch(message, actions, "run_b")

        self.assertEqual(len(first), 1)
        self.assertEqual(second, first)
        self.assertEqual(len(self.children(parent_id)), 1)

        audits = self.dedup_audits()
        self.assertEqual(len(audits), 1)
        self.assertEqual(audits[0]["message"], first[0])
        self.assertEqual(audits[0]["key"], inbox.dispatch_scope_key(
            "main", message["id"], "reviewer", "review X"
        ))
        self.assertEqual(audits[0]["content_key"], inbox.dispatch_idempotency_key(
            "reviewer", "review X", "please", message["root_id"]
        ))

    def test_reworded_handoff_and_final_collapse(self) -> None:
        """2026-11-21 postmortem: handoff and final of one run reworded the body."""
        parent_id = self.enqueue()
        message = self.message_row(parent_id)
        handoff_actions = [
            {"to": "reviewer", "type": "task", "subject": "Fix the panel", "body": "first wording"}
        ]
        final_actions = [
            {"to": "reviewer", "type": "task", "subject": "Fix the panel ", "body": "reworded body"}
        ]
        handoff = AgentResult.from_dict(
            {"status": "handoff", "summary": "delegating", "next_actions": handoff_actions}
        )
        created = runner._handoff(
            self.conn, self.settings, self.org, self.agent, message, "run_reword", handoff, self.mailbox
        )
        self.assertEqual(len(created), 1)
        # The final result repeats the same delegation with a different body.
        self.assertEqual(self.dispatch(message, final_actions, "run_reword"), created)
        self.assertEqual(len(self.children(parent_id)), 1)
        audits = self.dedup_audits()
        self.assertEqual(len(audits), 1)
        self.assertEqual(audits[0]["message"], created[0])

    def test_reworded_subject_handoff_and_final_collapse(self) -> None:
        """2026-12-03: handoff and final of one run reworded the *subject*.

        The incident pair is reproduced verbatim from main's run for the
        human's Send work task; had these enqueued twice, frontend would have
        opened a competing branch/PR next to #1113.
        """
        parent_id = self.enqueue(subject="send work panel tasks")
        message = self.message_row(parent_id)
        handoff_actions = [
            {
                "to": "reviewer",
                "type": "task",
                "subject": "Add Panel dropdown: move Send work icon inside the menu",
                "body": "first wording of the directive",
            }
        ]
        handoff = AgentResult.from_dict(
            {"status": "handoff", "summary": "delegating", "next_actions": handoff_actions}
        )
        created = runner._handoff(
            self.conn, self.settings, self.org, self.agent, message, "run_reword_subject", handoff, self.mailbox
        )
        self.assertEqual(len(created), 1)
        final_actions = [
            {
                "to": "reviewer",
                "type": "task",
                "subject": "Add Panel menu: move hidden Send work chip inside the dropdown, drop #dock-hidden strip",
                "body": "rewritten directive with different acceptance criteria",
            }
        ]
        self.assertEqual(self.dispatch(message, final_actions, "run_reword_subject"), created)
        self.assertEqual(len(self.children(parent_id)), 1)
        audits = self.dedup_audits()
        self.assertEqual(len(audits), 1)
        self.assertEqual(audits[0]["message"], created[0])
        self.assertEqual(audits[0]["match"], "subject_variant")
        # The rewritten body is not dropped: it lands as a coalesced note so
        # any new detail survives on the task that will run.
        row = self.message_row(created[0])
        self.assertIn("rewritten directive", row["body"])
        self.assertEqual(json.loads(row["refs_json"])["coalesced_count"], 1)

    def test_reworded_subject_different_work_still_dispatches(self) -> None:
        parent_id = self.enqueue()
        message = self.message_row(parent_id)
        self.dispatch(
            message,
            [{"to": "reviewer", "type": "task", "subject": "Add a dark mode toggle to settings", "body": "a"}],
        )
        self.dispatch(
            message,
            [{"to": "reviewer", "type": "task", "subject": "Move the Send work chip inside the dropdown", "body": "b"}],
        )
        self.assertEqual(len(self.children(parent_id)), 2)
        self.assertEqual(self.dedup_audits(), [])

    def test_same_target_different_verb_still_dispatches(self) -> None:
        """Review and merge of one PR are distinct asks, not a reworded copy."""
        parent_id = self.enqueue()
        message = self.message_row(parent_id)
        self.dispatch(
            message,
            [{"to": "reviewer", "type": "task", "subject": "Review PR #1113 at head cd4e2e6", "body": "a"}],
        )
        self.dispatch(
            message,
            [{"to": "reviewer", "type": "task", "subject": "Merge PR #1113 once approved", "body": "b"}],
        )
        self.assertEqual(len(self.children(parent_id)), 2)

    def test_reworded_review_request_naming_pr_collapses(self) -> None:
        """2026-12-04 review 6183253170: review_request rewordings must collapse.

        The stored row is a ``review_request``, which ``_row_work_target`` gates
        to task-only (None); comparing that against the incoming PR target
        skipped the row and double-dispatched, so this pair spawned two children
        instead of one.
        """
        parent_id = self.enqueue(subject="review dispatch")
        message = self.message_row(parent_id)
        handoff_actions = [
            {
                "to": "reviewer",
                "type": "review_request",
                "subject": "Review agents#1115 dispatch dedupe",
                "body": "first wording",
            }
        ]
        handoff = AgentResult.from_dict(
            {"status": "handoff", "summary": "delegating", "next_actions": handoff_actions}
        )
        created = runner._handoff(
            self.conn, self.settings, self.org, self.agent, message, "run_review_request", handoff, self.mailbox
        )
        self.assertEqual(len(created), 1)
        final_actions = [
            {
                "to": "reviewer",
                "type": "review_request",
                "subject": "Verdict-only review agents#1115 dispatch reworded dedupe",
                "body": "reworded wording",
            }
        ]
        self.assertEqual(self.dispatch(message, final_actions, "run_review_request"), created)
        self.assertEqual(len(self.children(parent_id)), 1)
        audits = self.dedup_audits()
        self.assertEqual(len(audits), 1)
        self.assertEqual(audits[0]["match"], "subject_variant")

    def test_review_request_review_vs_merge_on_one_pr_still_dispatches(self) -> None:
        """A review and a merge of one PR stay distinct review_requests."""
        parent_id = self.enqueue()
        message = self.message_row(parent_id)
        self.dispatch(
            message,
            [{"to": "reviewer", "type": "review_request", "subject": "Review PR #1113 at head cd4e2e6", "body": "a"}],
        )
        self.dispatch(
            message,
            [{"to": "reviewer", "type": "review_request", "subject": "Merge PR #1113 once approved", "body": "b"}],
        )
        self.assertEqual(len(self.children(parent_id)), 2)

    def test_reworded_subject_outside_window_is_new_work(self) -> None:
        parent_id = self.enqueue()
        message = self.message_row(parent_id)
        handoff = runner._enqueue_actions(
            self.conn,
            self.org,
            self.agent,
            message,
            AgentResult.from_dict(
                {
                    "status": "done",
                    "summary": "delegating",
                    "next_actions": [
                        {
                            "to": "reviewer",
                            "type": "task",
                            "subject": "Add Panel dropdown: move Send work icon inside the menu",
                            "body": "a",
                        }
                    ],
                }
            ),
            self.mailbox,
            run_id="run_old",
        )
        self.age(handoff[0], state="done", hours=2)
        second = self.dispatch(
            message,
            [
                {
                    "to": "reviewer",
                    "type": "task",
                    "subject": "Add Panel menu: move hidden Send work chip inside the dropdown",
                    "body": "b",
                }
            ],
        )
        self.assertEqual(len(second), 1)
        self.assertNotEqual(second, handoff)
        self.assertEqual(len(self.children(parent_id)), 2)

    def test_same_run_handoff_and_final_collapse(self) -> None:
        parent_id = self.enqueue()
        message = self.message_row(parent_id)
        actions = [
            {"to": "reviewer", "type": "task", "subject": "A", "body": "a"},
            {"to": "reviewer", "type": "task", "subject": "B", "body": "b"},
        ]
        handoff = AgentResult.from_dict(
            {"status": "handoff", "summary": "delegating", "next_actions": actions}
        )
        created = runner._handoff(
            self.conn, self.settings, self.org, self.agent, message, "run_dup", handoff, self.mailbox
        )
        self.assertEqual(len(created), 2)
        self.assertEqual(self.dispatch(message, actions, "run_dup"), created)
        self.assertEqual(len(self.children(parent_id)), 2)

    def test_distinct_content_is_never_collapsed(self) -> None:
        parent_id = self.enqueue()
        message = self.message_row(parent_id)

        # Different recipient: the same text to another agent is new work.
        same_text = {"to": "reviewer", "type": "task", "subject": "review X", "body": "please"}
        self.dispatch(message, [same_text])
        self.dispatch(message, [{**same_text, "to": "main"}])

        # A reworded body is the same delegation; a different subject is new work.
        self.dispatch(message, [{**same_text, "body": "other"}])
        self.dispatch(message, [{**same_text, "subject": "review Y"}])

        # A different root is not a new identity any more: the intent key
        # (recipient + subject) deliberately ignores the source message, which
        # is what collapses recurring scheduler ticks.
        other_parent = self.enqueue(subject="another parent")
        self.dispatch(self.message_row(other_parent), [same_text])

        self.assertEqual(len(self.children(parent_id)), 3)
        self.assertEqual(len(self.children(other_parent)), 0)
        # The reworded-body repeat and the same intent from a fresh parent.
        audits = self.dedup_audits()
        self.assertEqual(len(audits), 2)
        self.assertEqual([a["subject"] for a in audits], ["review X", "review X"])

    def test_finished_row_outside_window_is_enqueued_again(self) -> None:
        parent_id = self.enqueue()
        message = self.message_row(parent_id)
        actions = [{"to": "reviewer", "type": "task", "subject": "review X", "body": "please"}]

        first = self.dispatch(message, actions)
        self.age(first[0], state="done", hours=2)
        second = self.dispatch(message, actions)

        self.assertEqual(len(second), 1)
        self.assertNotEqual(second, first)
        self.assertEqual(len(self.children(parent_id)), 2)

    def test_terminal_failure_outside_window_does_not_block(self) -> None:
        for state in ("failed", "cancelled"):
            with self.subTest(state=state):
                parent_id = self.enqueue(subject=f"parent {state}")
                message = self.message_row(parent_id)
                # Distinct intents per state: the previous iteration leaves a
                # queued message behind, and in-flight work is always reused.
                subject = f"review X {state}"
                actions = [{"to": "reviewer", "type": "task", "subject": subject, "body": "please"}]
                first = self.dispatch(message, actions)
                self.age(first[0], state=state, hours=2)
                second = self.dispatch(message, actions)
                self.assertEqual(len(second), 1)
                self.assertNotEqual(second, first)
                self.assertEqual(len(self.children(parent_id)), 2)

    def test_in_flight_row_is_reused_even_when_old(self) -> None:
        parent_id = self.enqueue()
        message = self.message_row(parent_id)
        actions = [{"to": "reviewer", "type": "task", "subject": "review X", "body": "please"}]
        first = self.dispatch(message, actions)
        # Still queued after two hours: the work is in flight, not stale.
        old = db.iso(db.utcnow() - timedelta(hours=2))
        self.conn.execute(
            "UPDATE messages SET created_at = ?, updated_at = ? WHERE id = ?", (old, old, first[0])
        )
        self.conn.commit()
        self.assertEqual(self.dispatch(message, actions), first)

    def test_finished_row_inside_window_is_reused(self) -> None:
        parent_id = self.enqueue()
        message = self.message_row(parent_id)
        actions = [{"to": "reviewer", "type": "task", "subject": "review X", "body": "please"}]
        first = self.dispatch(message, actions)
        self.age(first[0], state="done", hours=0)
        self.assertEqual(self.dispatch(message, actions), first)

    def test_explicit_key_is_authoritative(self) -> None:
        parent_id = self.enqueue()
        message = self.message_row(parent_id)
        actions = [
            {
                "to": "reviewer",
                "type": "task",
                "subject": "review X",
                "body": "please",
                "idempotency_key": "explicit-key-1",
            }
        ]
        first = self.dispatch(message, actions)
        # Not overwritten by the content-derived key.
        self.assertEqual(self.message_row(first[0])["idempotency_key"], "explicit-key-1")
        # An explicit key keeps the pre-existing forever-dedupe semantics.
        self.age(first[0], state="done", hours=2)
        self.assertEqual(self.dispatch(message, actions), first)
        self.assertEqual(len(self.children(parent_id)), 1)
        # Explicit dedupe does not emit the content-dedupe audit.
        self.assertEqual(self.dedup_audits(), [])

    def test_explicit_key_enqueue_blocks_later_intent_dispatch(self) -> None:
        """2026-12-01: explicit-key mail must be visible to the intent lookup.

        A message sent with its own key (the human handoff) stored only that
        key, so the agent's later dispatch -- which derives just the intent key
        -- queued the same recipient+subject again. The body is reworded here
        so only the intent alias can match.
        """
        earlier = self.enqueue(
            to="reviewer",
            subject="D-1080 attribution: one pass, checkpointed",
            body="handoff wording",
            idempotency_key="d1080-attribution-2026-12-01",
        )
        self.assertEqual(self.message_row(earlier)["state"], "queued")

        parent_id = self.enqueue(subject="parent")
        later = self.dispatch(
            self.message_row(parent_id),
            [
                {
                    "to": "reviewer",
                    "type": "task",
                    "subject": "D-1080 attribution: one pass, checkpointed",
                    "body": "final wording",
                }
            ],
            "run_b",
        )

        self.assertEqual(later, [earlier])
        self.assertEqual(self.dispatched_count("reviewer"), 1)

    def test_explicit_handoff_then_plain_final_collapse(self) -> None:
        """2026-11-21: explicit-key handoff and unkeyed final were both queued."""
        parent_id = self.enqueue()
        message = self.message_row(parent_id)
        handoff = [
            {
                "to": "reviewer",
                "type": "task",
                "subject": "Land the staged game",
                "body": "handoff wording",
                "idempotency_key": "lunar-lander-bootstrap-impl-task",
            }
        ]
        first = self.dispatch(message, handoff, "run_a")
        # Same run's final result repeats the work without the explicit key.
        final = [
            {
                "to": "reviewer",
                "type": "task",
                "subject": "Land the staged game",
                "body": "final wording",
            }
        ]
        second = self.dispatch(message, final, "run_a")

        self.assertEqual(second, first)
        self.assertEqual(self.dispatched_count("reviewer"), 1)
        self.assertEqual(
            self.message_row(first[0])["idempotency_key"],
            "lunar-lander-bootstrap-impl-task",
        )

    def test_plain_dispatch_then_explicit_handoff_collapse(self) -> None:
        """The alias must work in either write order."""
        parent_id = self.enqueue()
        message = self.message_row(parent_id)
        plain = [{"to": "reviewer", "type": "task", "subject": "Land it", "body": "one"}]
        first = self.dispatch(message, plain, "run_a")
        explicit = [
            {
                "to": "reviewer",
                "type": "task",
                "subject": "Land it",
                "body": "two",
                "idempotency_key": "handoff-key",
            }
        ]
        second = self.dispatch(message, explicit, "run_a")

        self.assertEqual(second, first)
        self.assertEqual(self.dispatched_count("reviewer"), 1)

    def test_explicit_key_from_new_source_still_dedupes_by_intent(self) -> None:
        parent_id = self.enqueue(subject="tick 1")
        handoff = [
            {
                "to": "reviewer",
                "type": "task",
                "subject": "Merge PR #277",
                "body": "handoff",
                "idempotency_key": "tick-explicit-key",
            }
        ]
        first = self.dispatch(self.message_row(parent_id), handoff, "run_a")
        second = self.dispatch_from_new_source(
            [{"to": "reviewer", "type": "task", "subject": "Merge PR #277", "body": "final"}],
            "tick 2",
        )

        self.assertEqual(second, first)
        self.assertEqual(self.dispatched_count("reviewer"), 1)

    def drop_aliases(self, message_id: str) -> None:
        """Make a row look like one written before the alias rule existed."""
        self.conn.execute("DELETE FROM dispatch_aliases WHERE message_id = ?", (message_id,))
        self.conn.commit()

    def test_explicit_key_replay_backfills_aliases_from_the_stored_row(self) -> None:
        """A pre-fix explicit-key row becomes discoverable on replay."""
        earlier = self.enqueue(
            to="reviewer",
            subject="Task A",
            body="original wording",
            idempotency_key="replayed-key",
        )
        self.drop_aliases(earlier)

        again = self.enqueue(
            to="reviewer",
            subject="Task A",
            body="original wording",
            idempotency_key="replayed-key",
        )
        self.assertEqual(again, earlier)

        parent_id = self.enqueue(subject="parent")
        dispatched = self.dispatch(
            self.message_row(parent_id),
            [{"to": "reviewer", "type": "task", "subject": "Task A", "body": "reworded"}],
            "run_b",
        )

        self.assertEqual(dispatched, [earlier])
        self.assertEqual(self.dispatched_count("reviewer"), 1)

    def test_explicit_key_reused_for_other_work_does_not_steal_aliases(self) -> None:
        """A replay with different content must not alias the new work.

        Review 6140730287: the backfill took its keys from the incoming
        envelope, so replaying key K with subject "Task B" attached Task B's
        intent key to the "Task A" row, and the later dispatch of Task B was
        suppressed into a row that never carried it.
        """
        earlier = self.enqueue(
            to="reviewer",
            subject="Task A",
            body="original wording",
            idempotency_key="reused-key",
        )
        self.drop_aliases(earlier)

        # Explicit keys are authoritative: this returns Task A's row as before.
        again = self.enqueue(
            to="reviewer",
            subject="Task B",
            body="unrelated wording",
            idempotency_key="reused-key",
        )
        self.assertEqual(again, earlier)

        parent_id = self.enqueue(subject="parent")
        dispatched = self.dispatch(
            self.message_row(parent_id),
            [{"to": "reviewer", "type": "task", "subject": "Task B", "body": "unrelated wording"}],
            "run_b",
        )

        self.assertNotEqual(dispatched, [earlier])
        self.assertEqual(len(dispatched), 1)
        self.assertEqual(self.message_row(dispatched[0])["subject"], "Task B")
        self.assertEqual(self.dispatched_count("reviewer"), 2)

    def test_dispatch_reusing_explicit_key_does_not_steal_aliases(self) -> None:
        """The runner keeps the same rule the enqueue backfill got in #1087.

        Review 6143524 on agents#1087: a dispatch matched only by its explicit
        key recorded the incoming action's aliases on the matched row, so a
        plain dispatch of that other work later collapsed into a row that never
        carried it.
        """
        parent = self.message_row(self.enqueue(subject="parent"))
        first = self.dispatch(
            parent,
            [
                {
                    "to": "reviewer",
                    "type": "task",
                    "subject": "Task A",
                    "body": "original wording",
                    "idempotency_key": "reused-key",
                }
            ],
            "run_a",
        )
        self.assertEqual(len(first), 1)
        earlier = first[0]

        # Explicit keys stay authoritative: the reuse collapses into Task A.
        again = self.dispatch(
            parent,
            [
                {
                    "to": "reviewer",
                    "type": "task",
                    "subject": "Task B",
                    "body": "unrelated wording",
                    "idempotency_key": "reused-key",
                }
            ],
            "run_b",
        )
        self.assertEqual(again, [earlier])

        # A plain dispatch of Task B is new work, not the Task A row.
        other = self.message_row(self.enqueue(subject="parent"))
        plain = self.dispatch(
            other,
            [{"to": "reviewer", "type": "task", "subject": "Task B", "body": "unrelated wording"}],
            "run_c",
        )
        self.assertEqual(len(plain), 1)
        self.assertNotEqual(plain, [earlier])
        self.assertEqual(self.message_row(plain[0])["subject"], "Task B")

        aliases = {
            row["key"]
            for row in self.conn.execute(
                "SELECT key FROM dispatch_aliases WHERE message_id = ?", (earlier,)
            )
        }
        row = self.message_row(earlier)
        self.assertIn(inbox.dispatch_intent_key("reviewer", "Task A"), aliases)
        self.assertIn(
            inbox.dispatch_idempotency_key(
                row["recipient"], row["subject"], row["body"], row["root_id"]
            ),
            aliases,
        )
        self.assertNotIn(inbox.dispatch_intent_key("reviewer", "Task B"), aliases)

    def test_identical_content_inside_window_is_rejected(self) -> None:
        """W9: a byte-identical re-send to the same recipient does not run twice."""
        first = self.enqueue(**{"from": "ops"})
        second = self.enqueue(**{"from": "ops"})
        self.assertNotEqual(first, second)
        rows = self.conn.execute(
            "SELECT state FROM messages WHERE recipient = 'main' AND subject = 'do a thing'"
            " ORDER BY rowid"
        ).fetchall()
        self.assertEqual([row["state"] for row in rows], ["queued", "cancelled"])
        audit = self.conn.execute(
            "SELECT detail_json FROM audit WHERE action = 'message.content_duplicate'"
        ).fetchone()
        self.assertIsNotNone(audit)
        self.assertEqual(json.loads(audit["detail_json"])["of"], first)

    def test_human_mail_keeps_the_si_024_carve_out(self) -> None:
        """A person may repeat themselves; W9 polices agent and system sends."""
        first = self.enqueue()
        second = self.enqueue()
        self.assertNotEqual(first, second)
        rows = self.conn.execute(
            "SELECT state FROM messages WHERE recipient = 'main' AND subject = 'do a thing'"
            " ORDER BY rowid"
        ).fetchall()
        self.assertEqual([row["state"] for row in rows], ["queued", "queued"])

    def test_identical_content_after_window_is_new_work(self) -> None:
        first = self.enqueue(**{"from": "ops"})
        self.age(first, state="done", hours=2)
        second = self.enqueue(**{"from": "ops"})
        self.assertNotEqual(second, first)
        self.assertEqual(self.message_row(second)["state"], "queued")

    def test_different_body_or_recipient_is_new_work(self) -> None:
        self.enqueue(**{"from": "ops"})
        self.enqueue(body="slightly different details", **{"from": "ops"})
        self.enqueue(to="reviewer", **{"from": "ops"})
        queued = self.conn.execute(
            "SELECT COUNT(*) AS n FROM messages WHERE state = 'queued'"
        ).fetchone()["n"]
        self.assertEqual(queued, 3)

    def test_third_identical_send_cites_the_copy_that_ran(self) -> None:
        first = self.enqueue(**{"from": "ops"})
        self.enqueue(**{"from": "ops"})
        third = self.enqueue(**{"from": "ops"})
        detail = json.loads(self.message_row(third)["cancel_detail"])
        self.assertIn(first, detail["text"])
        self.assertEqual(self.message_row(third)["state"], "cancelled")

    def test_a_cancelled_copy_never_anchors_the_window(self) -> None:
        """A rejected duplicate did no work, so it cannot extend suppression."""
        first = self.enqueue(**{"from": "ops"})
        self.age(first, state="cancelled", hours=0)
        second = self.enqueue(**{"from": "ops"})
        self.assertEqual(self.message_row(second)["state"], "queued")

    def test_scheduler_tick_repeats_are_cadence_not_duplicates(self) -> None:
        """A scheduled tick fires on schedule; only an overlapping one collapses."""
        first = self.enqueue(**{"from": "scheduler"})
        second = self.enqueue(**{"from": "scheduler"})
        self.assertNotEqual(first, second)
        self.assertEqual(self.message_row(second)["state"], "queued")

    def test_explicit_key_stays_authoritative(self) -> None:
        third = self.enqueue(idempotency_key="human-explicit", **{"from": "ops"})
        fourth = self.enqueue(idempotency_key="human-explicit", **{"from": "ops"})
        self.assertEqual(third, fourth)

    # -- recurring-tick intent dedupe (2026-11-21 bug) ---------------------

    def test_intent_same_subject_different_source_is_one_task(self) -> None:
        actions = [
            {"to": "reviewer", "type": "task", "subject": "Merge PR #277: cadence 2h", "body": "please"}
        ]
        first = self.dispatch_from_new_source(actions, "tick 1")
        # Scheduler tick: fresh message id, identical intent 14s later.
        second = self.dispatch_from_new_source(actions, "tick 2")

        self.assertEqual(len(first), 1)
        self.assertEqual(second, first)
        self.assertEqual(self.dispatched_count("reviewer"), 1)
        audits = self.dedup_audits()
        self.assertEqual(len(audits), 1)
        self.assertEqual(
            audits[0]["intent_key"],
            inbox.dispatch_intent_key("reviewer", "Merge PR #277: cadence 2h"),
        )

    def test_intent_ignores_reworded_body(self) -> None:
        first = self.dispatch_from_new_source(
            [{"to": "reviewer", "type": "task", "subject": "Fix sqlite binding on #274", "body": "wording A"}],
            "tick 1",
        )
        second = self.dispatch_from_new_source(
            [{"to": "reviewer", "type": "task", "subject": " fix  SQLITE binding on #274 ", "body": "wording B"}],
            "tick 2",
        )

        self.assertEqual(second, first)
        self.assertEqual(self.dispatched_count("reviewer"), 1)

    def test_intent_after_window_is_new_task(self) -> None:
        actions = [{"to": "reviewer", "type": "task", "subject": "Merge PR #277", "body": "please"}]
        first = self.dispatch_from_new_source(actions, "tick 1")
        self.age(first[0], state="done", hours=2)
        second = self.dispatch_from_new_source(actions, "tick 2")

        self.assertEqual(len(second), 1)
        self.assertNotEqual(second, first)
        self.assertEqual(self.dispatched_count("reviewer"), 2)

    def test_intent_is_per_recipient(self) -> None:
        self.assertEqual(
            inbox.dispatch_intent_key("reviewer", "Review X"),
            inbox.dispatch_intent_key("reviewer", "  review   x "),
        )
        self.assertNotEqual(
            inbox.dispatch_intent_key("reviewer", "Review X"),
            inbox.dispatch_intent_key("main", "Review X"),
        )
        first = self.dispatch_from_new_source(
            [{"to": "reviewer", "type": "task", "subject": "Review X", "body": "please"}], "tick 1"
        )
        second = self.dispatch_from_new_source(
            [{"to": "main", "type": "task", "subject": "Review X", "body": "please"}], "tick 2"
        )

        self.assertEqual(len(first), 1)
        self.assertEqual(len(second), 1)
        self.assertNotEqual(first, second)
        self.assertEqual(self.dispatched_count("reviewer"), 1)
        self.assertEqual(self.dispatched_count("main", sender="main"), 1)

    def test_window_knob_env_override(self) -> None:
        self.assertEqual(inbox.dispatch_dedupe_window(), 3600)
        with mock.patch.dict(os.environ, {"AGENTSCTL_DISPATCH_DEDUPE_WINDOW_SECONDS": "0"}):
            self.assertEqual(inbox.dispatch_dedupe_window(), 0)
            parent_id = self.enqueue()
            message = self.message_row(parent_id)
            actions = [{"to": "reviewer", "type": "task", "subject": "review X", "body": "please"}]
            first = self.dispatch(message, actions)
            # A zero window means only in-flight rows are reused, so finish the
            # first message a minute ago before re-dispatching.
            old = db.iso(db.utcnow() - timedelta(minutes=1))
            self.conn.execute(
                "UPDATE messages SET state = 'done', completed_at = ?, updated_at = ? WHERE id = ?",
                (old, old, first[0]),
            )
            self.conn.commit()
            second = self.dispatch(message, actions)
            self.assertNotEqual(first, second)
        with mock.patch.dict(os.environ, {"AGENTSCTL_DISPATCH_DEDUPE_WINDOW_SECONDS": "bogus"}):
            self.assertEqual(inbox.dispatch_dedupe_window(), 3600)


if __name__ == "__main__":
    unittest.main()
