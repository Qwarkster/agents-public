"""P6: fan-in / join — exactly one roll-up when a parent's children finish.

`refs.join: "required"` on the child or its parent is the barrier: when the last
child reaches a terminal state the supervisor enqueues one `report` to the
parent's recipient. `agentsctl work join --parent <id> --json` returns the same
view read-only.

Run with:  python3 -m unittest system.tests.test_join -v
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agentsctl import inbox, join  # noqa: E402
from agentsctl.models import Envelope  # noqa: E402
from test_core import OrgTestCase  # noqa: E402


class JoinTests(OrgTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.parent_id = self.enqueue(type="task", subject="decomposed request")
        # refs are passed through the envelope; rewrite the row for the test.
        self.conn.execute(
            "UPDATE messages SET refs_json = ? WHERE id = ?",
            (json.dumps({"join": "required"}), self.parent_id),
        )
        self.children = [
            self._child(index) for index in range(3)
        ]

    def _child(self, index: int) -> str:
        return self.enqueue(
            type="task",
            subject=f"child {index}",
            parent_id=self.parent_id,
            idempotency_key=f"child-{index}",
        )

    def _finish(self, message_id: str, state: str = "done") -> None:
        self.conn.execute(
            "UPDATE messages SET state = ? WHERE id = ?", (state, message_id)
        )
        row = self.message_row(message_id)
        result = {"status": state, "summary": "child done",
                  "artifacts": [{"type": "pr", "url": f"https://github.com/o/r/pull/{message_id[-1]}"}]}
        self.conn.execute(
            "INSERT OR REPLACE INTO runs(id, message_id, agent, project, mode, status,"
            " result_json, started_at, heartbeat_at) VALUES (?, ?, 'implementer', 'agents',"
            " 'acp', ?, ?, '2026-11-29T00:00:00Z', '2026-11-29T00:00:00Z')",
            (f"run_{message_id}", message_id, "completed", json.dumps(result)),
        )
        join.maybe_rollup(self.conn, self.org, self.mailbox, row)

    def _rollups(self) -> list:
        return self.conn.execute(
            "SELECT * FROM messages WHERE idempotency_key = ?", (f"join:{self.parent_id}",)
        ).fetchall()

    def test_no_rollup_before_the_last_child(self) -> None:
        self._finish(self.children[0])
        self.assertEqual(self._rollups(), [])
        self._finish(self.children[1])
        self.assertEqual(self._rollups(), [])

    def test_one_rollup_on_the_third_terminal_state(self) -> None:
        for child in self.children:
            self._finish(child)
        rows = self._rollups()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["recipient"], "main")
        self.assertEqual(row["type"], "report")
        self.assertIn("states: done=3", row["body"])
        for child in self.children:
            self.assertIn(child, row["body"])
        self.assertIn("https://github.com/o/r/pull/", row["body"])

    def test_terminal_needs_input_also_completes_the_group(self) -> None:
        self._finish(self.children[0])
        self._finish(self.children[1], state="needs_input")
        self._finish(self.children[2], state="failed")
        self.assertEqual(len(self._rollups()), 1)

    def test_second_finish_never_duplicates(self) -> None:
        for child in self.children:
            self._finish(child)
        self._finish(self.children[0])  # e.g. a re-finalization
        self.assertEqual(len(self._rollups()), 1)
        # An explicit rollup call is idempotent too.
        self.assertEqual(
            join.rollup(self.conn, self.org, self.mailbox, self.parent_id),
            self._rollups()[0]["id"],
        )

    def test_join_optional_never_rolls_up(self) -> None:
        self.conn.execute(
            "UPDATE messages SET refs_json = ? WHERE id = ?",
            (json.dumps({"join": "optional"}), self.parent_id),
        )
        for child in self.children:
            self._finish(child)
        self.assertEqual(self._rollups(), [])

    def test_child_declared_join_is_honoured(self) -> None:
        self.conn.execute(
            "UPDATE messages SET refs_json = '{}' WHERE id = ?", (self.parent_id,)
        )
        for child in self.children:
            self.conn.execute(
                "UPDATE messages SET refs_json = ? WHERE id = ?",
                (json.dumps({"join": "required"}), child),
            )
        for child in self.children:
            self._finish(child)
        self.assertEqual(len(self._rollups()), 1)

    def test_marker_on_a_non_last_child_rolls_up(self) -> None:
        # Only child 0 (not the last to finish) declares the marker; the parent
        # declares nothing. rollup() must aggregate all children, not just the
        # finalizing child.
        self.conn.execute(
            "UPDATE messages SET refs_json = '{}' WHERE id = ?", (self.parent_id,)
        )
        self.conn.execute(
            "UPDATE messages SET refs_json = ? WHERE id = ?",
            (json.dumps({"join": "required"}), self.children[0]),
        )
        for child in self.children:
            self._finish(child)
        rows = self._rollups()
        self.assertEqual(len(rows), 1)
        info = join.status(self.conn, self.parent_id)
        self.assertEqual(info["join"], "required")
        self.assertTrue(info["complete"])
        self.assertEqual(info["rollup"], rows[0]["id"])

    def test_sweep_rolls_up_cancelled_and_dead_children(self) -> None:
        # Cancel/reap bypass the runner hook: no message finalizes the group, so
        # only the supervisor sweep can see it is complete.
        inbox.set_state(self.conn, self.children[0], "cancelled", reason="superseded")
        inbox.set_state(self.conn, self.children[1], "done")
        inbox.set_state(self.conn, self.children[2], "dead", error="reaped")
        self.assertEqual(self._rollups(), [])
        created = join.sweep(self.conn, self.org, self.mailbox)
        rows = self._rollups()
        self.assertEqual(len(rows), 1)
        self.assertEqual(created, [rows[0]["id"]])
        self.assertIn("cancelled=1", rows[0]["body"])
        self.assertIn("dead=1", rows[0]["body"])
        # A second sweep finds nothing new and never duplicates the report.
        self.assertEqual(join.sweep(self.conn, self.org, self.mailbox), [])
        self.assertEqual(len(self._rollups()), 1)

    def test_sweep_ignores_incomplete_and_optional_groups(self) -> None:
        inbox.set_state(self.conn, self.children[0], "cancelled")
        self.assertEqual(join.sweep(self.conn, self.org, self.mailbox), [])
        self.assertEqual(self._rollups(), [])
        self.conn.execute(
            "UPDATE messages SET refs_json = ? WHERE id = ?",
            (json.dumps({"join": "optional"}), self.parent_id),
        )
        for child in self.children:
            inbox.set_state(self.conn, child, "done")
        self.assertEqual(join.sweep(self.conn, self.org, self.mailbox), [])
        self.assertEqual(self._rollups(), [])

    def test_status_matches_the_rollup(self) -> None:
        for child in self.children:
            self._finish(child)
        info = join.status(self.conn, self.parent_id)
        self.assertEqual(info["join"], "required")
        self.assertTrue(info["complete"])
        self.assertEqual(len(info["children"]), 3)
        self.assertEqual(info["rollup"], self._rollups()[0]["id"])
        self.assertEqual(join.status(self.conn, "msg_unknown"), None)


if __name__ == "__main__":
    unittest.main()
