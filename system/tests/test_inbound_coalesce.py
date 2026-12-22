"""SI-041: a replayed inbound message spends one run, not two.

Identity is the thread root plus the SI-024 content hash of subject and body:
the second copy is inserted (so it stays visible) and dismissed with the
SI-025 ``duplicate`` reason code.

Run with:  python3 -m unittest system.tests.test_inbound_coalesce -v
"""

import unittest

from system.agentsctl import db, inbox
from system.agentsctl.models import Envelope
from system.tests.test_core import OrgTestCase

SUBJECT = "Review the coalescing change"
BODY = "Please review the coalescing change and report."


class InboundCoalesceTests(OrgTestCase):
    def send(self, *, root_id: str | None = None, subject: str = SUBJECT, body: str = BODY) -> str:
        return self.enqueue(root_id=root_id, subject=subject, body=body)

    def in_flight(self) -> int:
        return self.conn.execute(
            "SELECT COUNT(*) FROM messages WHERE state IN ('queued', 'claimed', 'running')"
        ).fetchone()[0]

    def test_replayed_pair_is_one_run_and_one_duplicate_dismissal(self) -> None:
        root = self.send()
        replay = self.send(root_id=root)

        self.assertNotEqual(root, replay)
        self.assertEqual(self.message_row(root)["state"], "queued")
        self.assertEqual(self.in_flight(), 1)
        row = self.message_row(replay)
        self.assertEqual(row["state"], "cancelled")
        self.assertEqual(db.loads(row["cancel_detail"], {})["code"], "duplicate")
        self.assertIn(root, row["cancel_reason"])
        audits = self.conn.execute(
            "SELECT COUNT(*) FROM audit WHERE action = 'message.inbound_duplicate'"
        ).fetchone()[0]
        self.assertEqual(audits, 1)

    def test_identical_content_in_distinct_threads_is_two_runs(self) -> None:
        first = self.send(root_id="msg_thread_a")
        second = self.send(root_id="msg_thread_b")

        self.assertNotEqual(first, second)
        self.assertEqual(self.message_row(second)["state"], "queued")
        self.assertEqual(self.in_flight(), 2)

    def test_changed_body_in_one_thread_is_two_runs(self) -> None:
        root = self.send()
        second = self.send(root_id=root, body=BODY + " Also check the tests.")

        self.assertEqual(self.message_row(second)["state"], "queued")
        self.assertEqual(self.in_flight(), 2)

    def test_changed_subject_in_one_thread_is_two_runs(self) -> None:
        root = self.send()
        second = self.send(root_id=root, subject=SUBJECT + " (follow-up)")

        self.assertEqual(self.message_row(second)["state"], "queued")
        self.assertEqual(self.in_flight(), 2)

    def test_finished_copy_does_not_swallow_a_later_repeat(self) -> None:
        root = self.send()
        inbox.set_state(self.conn, root, "done")
        second = self.send(root_id=root)

        self.assertEqual(self.message_row(second)["state"], "queued")
        self.assertEqual(self.in_flight(), 1)

    def test_content_key_matches_si_024_hash(self) -> None:
        self.assertEqual(
            inbox.inbound_content_key("main", "msg_root", SUBJECT, BODY),
            inbox.dispatch_idempotency_key("main", SUBJECT, BODY, "msg_root"),
        )


if __name__ == "__main__":
    unittest.main()
