"""SI-037: replay of a message's stored conversation into a fresh session."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import db, replay  # noqa: E402


class ReplayHistoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = db.connect(":memory:")
        db.init_db(self.conn)
        self.message_id = "msg_si037"
        self.conn.execute(
            "INSERT INTO messages(id, root_id, sender, recipient, type, subject, created_at, updated_at)"
            " VALUES (?, ?, 'main', 'ops', 'task', 'subj', '2026-12-10T00:00:00Z', '2026-12-10T00:00:00Z')",
            (self.message_id, self.message_id),
        )

    def tearDown(self) -> None:
        self.conn.close()

    def _run(self, run_id: str, events: list[dict], *, started: str = "2026-12-10T00:00:00Z") -> None:
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, started_at) VALUES (?, ?, 'ops', ?)",
            (run_id, self.message_id, started),
        )
        for seq, event in enumerate(events, start=1):
            self.conn.execute(
                "INSERT INTO events(run_id, seq, ts, type, payload) VALUES (?, ?, ?, ?, ?)",
                (run_id, seq, started, event["type"], json.dumps(event)),
            )
        self.conn.commit()

    def test_first_attempt_has_nothing_to_replay(self) -> None:
        self.assertEqual([], replay.history_for(self.conn, self.message_id))

    def test_only_conversational_events_from_prior_runs_are_replayed(self) -> None:
        self._run(
            "run_1",
            [
                {"type": "user.message", "data": {"content": "do the thing"}},
                {"type": "assistant.turn_start", "data": {}},
                {"type": "assistant.message", "data": {"content": "on it"}},
                {"type": "tool.execution_start", "data": {"toolName": "bash"}},
                {"type": "tool.execution_complete", "data": {"result": {"content": "ok"}}},
            ],
        )
        self._run("run_current", [{"type": "assistant.message", "data": {"content": "new"}}])

        events = replay.history_for(self.conn, self.message_id, exclude_run_id="run_current")

        self.assertEqual(
            ["user.message", "assistant.message", "tool.execution_start", "tool.execution_complete"],
            [event["type"] for event in events],
        )

    def test_bad_payloads_are_skipped(self) -> None:
        self._run("run_1", [{"type": "assistant.message", "data": {"content": "kept"}}])
        self.conn.execute(
            "INSERT INTO events(run_id, seq, ts, type, payload) VALUES ('run_1', 2, ?, 'user.message', ?)",
            ("2026-12-10T00:00:00Z", "not json"),
        )
        self.conn.commit()

        events = replay.history_for(self.conn, self.message_id)

        self.assertEqual([{"type": "assistant.message", "data": {"content": "kept"}}], events)

    def test_cap_keeps_the_tail_and_pins_the_first_user_message(self) -> None:
        events = [{"type": "user.message", "data": {"content": "the first ask"}}]
        for turn in range(30):
            events.append({"type": "assistant.message", "data": {"content": f"turn {turn}"}})
        self._run("run_1", events)

        replayed = replay.history_for(self.conn, self.message_id, max_events=5)

        self.assertEqual(5, len(replayed))
        self.assertEqual("the first ask", replayed[0]["data"]["content"])
        self.assertEqual("turn 29", replayed[-1]["data"]["content"])


if __name__ == "__main__":
    unittest.main()
