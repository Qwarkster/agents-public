"""SI-057: a sprint wave is one envelope, one root_id, one row per item.

Run with:  python3 -m unittest system.tests.test_wave -v
"""

import unittest

from system.agentsctl import claims, wave
from system.agentsctl.models import Envelope
from system.tests.test_core import OrgTestCase

ITEMS = [
    {"id": f"SI-{n:03d}", "seq": i, "title": f"item {i}", "acceptance": f"cmd {i}", "goal": f"Goal {i}!"}
    for i, n in enumerate([481, 482, 483, 484, 485], start=1)
]


class WaveKickoffTests(OrgTestCase):
    def dispatch(self, items, key="sprint-3-wave-2", root=None, dedupe=True):
        dropped = wave.find_claimed(self.conn, "main", items) if dedupe else {}
        kept = [item for item in items if item["id"] not in dropped]
        body = wave.build_body(
            sprint=3, wave=2, owner="main", items=kept, dropped=dropped,
        )
        message = self.enqueue(
            subject=f"Sprint 3 wave 2: {len(kept)} items",
            body=body, idempotency_key=key, root_id=root,
        )
        for item in items:
            claims.record(self.conn, self.envelope, wave.item_fingerprint("main", item))
        return message

    @property
    def envelope(self):
        row = self.conn.execute("SELECT * FROM messages ORDER BY created_at DESC LIMIT 1").fetchone()
        return Envelope.from_dict({"id": row["id"], "to": row["recipient"], "root_id": row["root_id"]})

    def enqueued(self):
        return self.conn.execute("SELECT COUNT(*) FROM messages WHERE idempotency_key LIKE 'sprint-3-wave-2%'").fetchone()[0]

    def test_five_items_one_enqueue_one_root_and_every_id_visible(self):
        kickoff = self.dispatch(ITEMS)
        row = self.message_row(kickoff)
        self.assertEqual(self.enqueued(), 1)
        self.assertEqual(row["root_id"], kickoff)
        self.assertEqual(wave.parse_item_ids(row["body"]), [i["id"] for i in ITEMS])
        status = wave.wave_status(self.conn, "sprint-3-wave-2")
        self.assertEqual([s["id"] for s in status], [i["id"] for i in ITEMS])
        print(f"\nenqueues={self.enqueued()} root_id={row['root_id']} ids={len(wave.parse_item_ids(row['body']))}")

    def test_idempotent_key_is_a_noop(self):
        first = self.dispatch(ITEMS)
        second = self.dispatch(ITEMS)
        self.assertEqual(first, second)
        self.assertEqual(self.enqueued(), 1)

    def test_partial_failure_reopens_and_re_enqueues_only_failed_item(self):
        kickoff = self.dispatch(ITEMS)
        failed = ITEMS[2]["id"]
        kept = [i["id"] for i in ITEMS if i["id"] != failed]
        retry = self.dispatch([ITEMS[2]], key="sprint-3-wave-2-retry1", root="msg_retry_root", dedupe=False)
        self.assertEqual(self.message_row(retry)["root_id"], "msg_retry_root")
        self.assertEqual(self.message_row(retry)["idempotency_key"], "sprint-3-wave-2-retry1")
        self.assertEqual(wave.wave_status(self.conn, "sprint-3-wave-2-retry1")[0]["id"], failed)
        for item_id in kept:
            self.assertEqual(
                self.conn.execute(
                    "SELECT COUNT(*) FROM messages WHERE idempotency_key LIKE 'sprint-3-wave-2%' AND body LIKE ?",
                    (f"%| {item_id} |%",),
                ).fetchone()[0],
                1,
            )
        print(f"\nfailed={failed} retried=1 others_not_resent={len(kept)} retry_root={self.message_row(retry)['root_id']}")

    def test_stray_duplicate_is_dropped_advisory_and_rest_proceed(self):
        stray = self.enqueue(subject="SI-483 stray", body="Goal 3!", to="main")
        claims.record(self.conn, Envelope.from_dict({"id": stray, "to": "main", "root_id": "msg_stray_root"}), wave.item_fingerprint("main", ITEMS[2]))
        kickoff = self.dispatch(ITEMS)
        body = self.message_row(kickoff)["body"]
        self.assertIn(f"{ITEMS[2]['id']} already claimed by {stray}", body)
        self.assertNotIn(f"| {ITEMS[2]['id']} | 3 |", body)
        self.assertEqual(len(wave.parse_item_ids(body)), 4)
        self.assertEqual(self.message_row(stray)["state"], "queued")
        print(f"\nstray={stray} dropped={ITEMS[2]['id']} remaining={len(wave.parse_item_ids(body))}")


if __name__ == "__main__":
    unittest.main()
