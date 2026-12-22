"""Coalesce identity for headline item ids and deadlocked gates.

Incident 2026-12-12: two wave-4 batches named the same branch *pattern*
(``agent/ops/si-<id>-<slug>``) and never a literal branch, so
``work_target`` keyed both on the truncated token ``agent/ops/si-`` and
``coalesce_target`` cancelled batch 3/5 as a duplicate of an already-finished
batch 1/5. Every downstream ``depends_on`` row then waited on a cancelled
blocker forever, while ``work has-work`` kept counting them as normal queued
work.

Run with:  python3 -m unittest system.tests.test_coalesce_terminal_gate -v
"""

import argparse
import contextlib
import io
import json
import unittest

from system.agentsctl import cli, db, gates, inbox
from system.agentsctl.models import Envelope
from system.tests.test_core import OrgTestCase

WAVE_SUBJECT = "Sprint 30 wave 4 batch {batch}/5: {items} (ops, two PRs)"
WAVE_BODY = (
    "Wave 30 wave 4, 2 of the 8 remaining items. Repo Qwarkster/agents, project agents. "
    "Branch prefix agent/ops/si-<id>-<slug>. Do not merge (pm merges as lead). "
    "CI advisory per org.ci-advisory-not-gating. Never push to main or force-push."
)


class CoalesceItemIdentityTests(OrgTestCase):
    def send(self, subject: str, body: str = WAVE_BODY, sender: str = "main") -> str:
        return inbox.enqueue(
            self.conn,
            Envelope.from_dict(
                {"to": "ops", "from": sender, "type": "task", "subject": subject, "body": body}
            ),
            self.mailbox,
            ["ops"],
        )

    def batch(self, number: int, items: str) -> str:
        return self.send(WAVE_SUBJECT.format(batch=number, items=items))

    def test_disjoint_item_batches_sharing_branch_pattern_stay_queued(self) -> None:
        first = self.batch(1, "SI-126 + SI-127")
        third = self.batch(3, "SI-128 + SI-131")

        self.assertEqual(self.message_row(first)["state"], "queued")
        third_row = self.message_row(third)
        self.assertEqual(third_row["state"], "queued")
        self.assertIsNone(third_row["cancel_reason"])
        self.assertEqual(
            2, self.conn.execute("SELECT count(*) FROM messages WHERE state = 'queued'").fetchone()[0]
        )

    def test_wave_four_replay_keeps_every_batch(self) -> None:
        # The exact wave-4 set: batches 1/5, 3/5, 4/5, 5/5 dispatched one after
        # another, all sharing the same branch prefix template.
        ids = [
            self.batch(1, "SI-126 + SI-127"),
            self.batch(3, "SI-128 + SI-131"),
            self.batch(4, "SI-132 + SI-133"),
            self.batch(5, "SI-134"),
        ]
        states = {
            message_id: self.message_row(message_id)["state"] for message_id in ids
        }
        self.assertEqual(set(states.values()), {"queued"})
        self.assertEqual(len(states), 4)

    def test_same_item_ids_still_coalesce(self) -> None:
        first = self.batch(3, "SI-128 + SI-131")
        retry = self.send("Sprint 30 wave 4 batch 3/5 (retry): SI-128 + SI-131")

        self.assertEqual(self.message_row(first)["state"], "queued")
        row = self.message_row(retry)
        self.assertEqual(row["state"], "cancelled")
        self.assertIn(first, row["cancel_reason"])

    def test_branch_pattern_token_is_not_a_work_target(self) -> None:
        self.assertTrue(inbox._elided_branch("agent/ops/si-"))
        self.assertTrue(inbox._elided_branch("agent/ops/..."))
        self.assertFalse(inbox._elided_branch("agent/ops/coalesce-terminal-gate-msg"))
        target = inbox.work_target("batch 3/5: SI-128 + SI-131", WAVE_BODY)
        self.assertIsNotNone(target)
        self.assertEqual(target["kind"], "items")
        self.assertEqual(target["ref"], "SI-128,SI-131")

    def test_cancelled_peer_does_not_absorb_a_new_request(self) -> None:
        first = self.send("Rebase agents#501", "agents#501 is dirty.")
        inbox.set_state(
            self.conn, first, "cancelled", reason="operator cancelled", code="operator", actor="test"
        )
        second = self.send("Rebase agents#501", "agents#501 is dirty again.")

        self.assertEqual(self.message_row(first)["state"], "cancelled")
        self.assertEqual(self.message_row(second)["state"], "queued")
        self.assertIsNone(self.message_row(second)["cancel_reason"])


class DeadlockedGateTests(OrgTestCase):
    def write_org(self) -> None:
        config_dir = self.home / "system" / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "org.json").write_text(
            json.dumps({"agents": {"main": {"role": "Chief"}, "ops": {"role": "Infra"}},
                        "projects": {}, "schedules": []}),
            encoding="utf-8",
        )

    def gated(self, blocker: str, subject: str = "dependent work") -> str:
        return self.gated_with_dep(f"msg:{blocker}", subject)

    def gated_with_dep(self, dep: str, subject: str = "dependent work") -> str:
        return inbox.enqueue(
            self.conn,
            Envelope.from_dict(
                {
                    "to": "ops",
                    "from": "main",
                    "type": "task",
                    "subject": subject,
                    "body": "run after the blocker",
                    "refs": {"depends_on": [dep], "gate_deadline": "auto:+12h"},
                }
            ),
            self.mailbox,
            ["ops"],
        )

    def blocker(self, subject: str = "upstream work") -> str:
        return inbox.enqueue(
            self.conn,
            Envelope.from_dict(
                {"to": "ops", "from": "main", "type": "task", "subject": subject, "body": "first"}
            ),
            self.mailbox,
            ["ops"],
        )

    def has_work(self, **extra) -> tuple[int, dict]:
        base = argparse.Namespace(
            home=str(self.home), work_command="has-work", json=True, **extra
        )
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = cli.cmd_work(base)
        return code, json.loads(buffer.getvalue())

    def test_cancelled_blocker_is_reported_as_stranded(self) -> None:
        parent = self.blocker()
        child = self.gated(parent)
        inbox.set_state(
            self.conn, parent, "cancelled", reason="coalesced away", code="duplicate", actor="test"
        )

        stranded = gates.deadlocked(self.conn)
        self.assertEqual([item["id"] for item in stranded], [child])
        self.assertEqual([item["blocker"] for item in stranded[0]["blockers"]], [f"msg:{parent}"])
        self.assertIn("cancelled", stranded[0]["blockers"][0]["reason"])

    def test_has_work_counts_stranded_apart_from_queued(self) -> None:
        self.write_org()
        parent = self.blocker()
        child = self.gated(parent)
        inbox.set_state(
            self.conn, parent, "cancelled", reason="coalesced away", code="duplicate", actor="test"
        )

        code, payload = self.has_work()
        self.assertEqual(code, 0)
        self.assertTrue(payload["work"])
        self.assertEqual(payload["states"]["queued"], 0)
        self.assertEqual(payload["stranded_count"], 1)
        self.assertEqual(payload["stranded"][0]["id"], child)
        self.assertEqual(
            payload["stranded"][0]["blocker_ids"], [f"msg:{parent}"]
        )
        self.assertFalse(payload["only_open_gates"])

    def test_work_doctor_reports_the_blocker_id(self) -> None:
        self.write_org()
        parent = self.blocker()
        child = self.gated(parent)
        inbox.set_state(
            self.conn, parent, "cancelled", reason="coalesced away", code="duplicate", actor="test"
        )

        base = argparse.Namespace(home=str(self.home), work_command="doctor", json=True)
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = cli.cmd_work(base)
        payload = json.loads(buffer.getvalue())
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["stranded"][0]["id"], child)
        self.assertEqual(payload["stranded"][0]["blocker_ids"], [f"msg:{parent}"])

    def test_live_blocker_is_not_stranded(self) -> None:
        self.write_org()
        parent = self.blocker()
        self.gated(parent)

        self.assertEqual(gates.deadlocked(self.conn), [])
        code, payload = self.has_work()
        self.assertEqual(code, 0)
        self.assertEqual(payload["states"]["queued"], 2)
        self.assertEqual(payload["stranded_count"], 0)
        self.assertEqual(payload["attention"], 2)

    def test_queued_row_on_failed_blocker_is_stranded(self) -> None:
        parent = self.blocker()
        child = self.gated(parent)
        inbox.set_state(self.conn, parent, "failed", reason="run died", code="test", actor="test")

        stranded = gates.deadlocked(self.conn)
        self.assertEqual([item["id"] for item in stranded], [child])
        self.assertIn("failed", stranded[0]["blockers"][0]["reason"])

    def test_missing_blocker_message_is_stranded(self) -> None:
        child = self.gated("msg_never_existed")

        stranded = gates.deadlocked(self.conn)
        self.assertEqual([item["id"] for item in stranded], [child])
        self.assertEqual(stranded[0]["blocker_ids"], ["msg:msg_never_existed"])
        self.assertIn("no longer exists", stranded[0]["blockers"][0]["reason"])

    def test_bare_msg_blocker_queued_is_not_stranded(self) -> None:
        # Bare ``msg_<id>`` deps must resolve exactly like ``msg:<id>``: the
        # message id itself keeps its ``msg_`` prefix.
        self.write_org()
        parent = self.blocker()
        self.gated_with_dep(parent)

        self.assertEqual(gates.deadlocked(self.conn), [])
        code, payload = self.has_work()
        self.assertEqual(code, 0)
        self.assertEqual(payload["states"]["queued"], 2)
        self.assertEqual(payload["stranded_count"], 0)
        self.assertEqual(payload["attention"], 2)

    def test_bare_msg_blocker_done_is_not_stranded(self) -> None:
        parent = self.blocker()
        self.gated_with_dep(parent)
        inbox.set_state(self.conn, parent, "done")

        self.assertEqual(gates.deadlocked(self.conn), [])

    def test_bare_msg_missing_blocker_is_stranded(self) -> None:
        child = self.gated_with_dep("msg_never_existed")

        stranded = gates.deadlocked(self.conn)
        self.assertEqual([item["id"] for item in stranded], [child])
        self.assertEqual(stranded[0]["blocker_ids"], ["msg_never_existed"])
        blocker = stranded[0]["blockers"][0]
        self.assertEqual(blocker["blocker"], "msg_never_existed")
        self.assertEqual(blocker["message"], "msg_never_existed")
        self.assertIn("blocker msg_never_existed no longer exists", blocker["reason"])

    def test_bare_msg_failed_or_dead_blocker_is_stranded(self) -> None:
        for terminal in ("failed", "dead"):
            with self.subTest(state=terminal):
                parent = self.blocker(subject=f"upstream {terminal}")
                child = self.gated_with_dep(parent, subject=f"dependent {terminal}")
                inbox.set_state(
                    self.conn, parent, terminal, reason=f"run {terminal}", code="test", actor="test"
                )

                stranded = [item for item in gates.deadlocked(self.conn) if item["id"] == child]
                self.assertEqual(len(stranded), 1)
                blocker = stranded[0]["blockers"][0]
                self.assertEqual(blocker["blocker"], parent)
                self.assertEqual(blocker["message"], parent)
                self.assertEqual(blocker["state"], terminal)
                self.assertIn(f"blocker {parent} is {terminal}", blocker["reason"])


if __name__ == "__main__":
    unittest.main()
