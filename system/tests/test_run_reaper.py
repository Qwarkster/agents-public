"""run reaper: close runs whose message is already terminal.

Run with:  python3 -m unittest system.tests.test_run_reaper -v
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

for _ambient in [key for key in os.environ if key.startswith("AGENTS_")]:
    del os.environ[_ambient]

from agentsctl import db, inbox, runner  # noqa: E402
from agentsctl.config import Settings  # noqa: E402


class RunReaperTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.now = db.iso()

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def add_message(self, message_id: str, state: str = "running") -> None:
        self.conn.execute(
            """
            INSERT INTO messages(id, root_id, sender, recipient, type, state, subject, created_at, updated_at)
            VALUES (?, ?, 'main', 'ops', 'task', ?, 'subject', ?, ?)
            """,
            (message_id, message_id, state, self.now, self.now),
        )

    def add_run(
        self,
        run_id: str,
        message_id: str,
        *,
        status: str = "running",
        heartbeat_at: str | None = None,
        started_at: str | None = None,
        pid: int | None = None,
        pid_start: str | None = None,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO runs(id, message_id, agent, status, started_at, heartbeat_at, pid, pid_start)
            VALUES (?, ?, 'ops', ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                message_id,
                status,
                started_at or self.now,
                heartbeat_at or self.now,
                pid,
                pid_start,
            ),
        )

    def run_row(self, run_id: str):
        return self.conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()

    def test_reaps_running_run_whose_message_is_terminal_despite_fresh_heartbeat(self) -> None:
        self.add_message("msg-done", "done")
        self.add_run("run-done", "msg-done")
        self.assertEqual(runner.reap_stale_runs(self.conn, self.settings), 1)
        row = self.run_row("run-done")
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["error"], "abandoned: message already done")
        self.assertIsNotNone(row["ended_at"])

    def test_second_tick_is_a_noop(self) -> None:
        self.add_message("msg-dead", "dead")
        self.add_run("run-dead", "msg-dead")
        self.assertEqual(runner.reap_stale_runs(self.conn, self.settings), 1)
        self.assertEqual(runner.reap_stale_runs(self.conn, self.settings), 0)

    def test_leaves_live_run_alone(self) -> None:
        self.add_message("msg-live", "running")
        self.add_run("run-live", "msg-live")
        self.assertEqual(runner.reap_stale_runs(self.conn, self.settings), 0)
        self.assertEqual(self.run_row("run-live")["status"], "running")

    def add_stale_run(self, run_id: str = "run-stale", *, pid=4321, pid_start="100") -> None:
        message_id = f"msg-{run_id}"
        self.add_message(message_id, "running")
        old = db.iso(db.utcnow() - timedelta(hours=1))
        self.add_run(run_id, message_id, heartbeat_at=old, pid=pid, pid_start=pid_start)

    def audit_actions(self, run_id: str) -> list[str]:
        return [
            row["action"]
            for row in self.conn.execute(
                "SELECT action FROM audit WHERE target = ? ORDER BY id", (run_id,)
            )
        ]

    def test_stale_once_then_recovered_is_not_reaped(self) -> None:
        self.add_stale_run()
        self.assertEqual(runner.reap_stale_runs(self.conn, self.settings, probe=lambda p, s: {"result": "dead"}), 0)
        self.assertEqual(self.run_row("run-stale")["status"], "running")
        self.assertEqual(self.run_row("run-stale")["stale_observations"], 1)
        fresh = db.iso(db.utcnow())
        self.conn.execute("UPDATE runs SET heartbeat_at = ? WHERE id = 'run-stale'", (fresh,))
        self.assertEqual(runner.reap_stale_runs(self.conn, self.settings, probe=lambda p, s: {"result": "dead"}), 0)
        self.assertEqual(self.run_row("run-stale")["status"], "running")
        self.assertEqual(self.run_row("run-stale")["stale_observations"], 0)
        self.assertEqual(self.run_row("run-stale")["stale_since"], None)

    def test_stale_twice_but_pid_alive_is_not_reaped(self) -> None:
        self.add_stale_run()
        alive = lambda p, s: {"result": "alive"}
        self.assertEqual(runner.reap_stale_runs(self.conn, self.settings, probe=alive), 0)
        self.assertEqual(runner.reap_stale_runs(self.conn, self.settings, probe=alive), 0)
        self.assertEqual(self.run_row("run-stale")["status"], "running")
        self.assertIn("run.worker_stale_observed", self.audit_actions("run-stale"))
        self.assertNotIn("run.reaped_worker_lost", self.audit_actions("run-stale"))

    def test_stale_twice_and_pid_dead_is_reaped_on_second_tick(self) -> None:
        self.add_stale_run()
        dead = lambda p, s: {"result": "dead", "reason": "process gone"}
        self.assertEqual(runner.reap_stale_runs(self.conn, self.settings, probe=dead), 0)
        self.assertEqual(runner.reap_stale_runs(self.conn, self.settings, probe=dead), 1)
        row = self.run_row("run-stale")
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["error"], "stale: worker lost")
        self.assertEqual(row["stale_observations"], 0)
        audit = self.conn.execute(
            "SELECT detail_json FROM audit WHERE action = 'run.reaped_worker_lost' AND target = 'run-stale'"
        ).fetchone()
        self.assertIsNotNone(audit)
        evidence = json.loads(audit["detail_json"])
        self.assertEqual(evidence["observations"], 2)
        self.assertEqual(evidence["pid"], 4321)
        self.assertEqual(evidence["probe"], "dead")

    def test_unknown_probe_reaps_after_deferral_cap(self) -> None:
        self.add_stale_run(pid=None)
        start = db.utcnow()
        unknown = lambda p, s: {"result": "unknown", "reason": "no pid recorded"}
        self.assertEqual(runner.reap_stale_runs(self.conn, self.settings, probe=unknown, now=start), 0)
        # Two heartbeat intervals (15s default) later the cap has elapsed.
        later = start + timedelta(seconds=self.settings.heartbeat_seconds * 2)
        self.assertEqual(runner.reap_stale_runs(self.conn, self.settings, probe=unknown, now=later), 1)
        self.assertEqual(self.run_row("run-stale")["status"], "failed")

    def test_pid_reuse_is_rejected(self) -> None:
        pid = os.getpid()
        actual = runner._process_start_ticks(pid)
        self.assertIsNotNone(actual)
        self.assertEqual(runner.probe_worker(pid, actual)["result"], "alive")
        reused = runner.probe_worker(pid, str(int(actual) + 1))
        self.assertEqual(reused["result"], "dead")
        self.assertIn("pid reused", reused["reason"])

    def test_heartbeat_stops_for_terminal_message(self) -> None:
        self.add_message("msg-cancelled", "cancelled")
        self.add_run("run-cancelled", "msg-cancelled")
        self.assertTrue(runner._heartbeat_stopped(self.conn, "run-cancelled"))

    def test_heartbeat_stops_for_closed_run(self) -> None:
        self.add_message("msg-closed", "running")
        self.add_run("run-closed", "msg-closed", status="failed")
        self.assertTrue(runner._heartbeat_stopped(self.conn, "run-closed"))

    def test_heartbeat_continues_for_live_run(self) -> None:
        self.add_message("msg-alive", "running")
        self.add_run("run-alive", "msg-alive")
        self.assertFalse(runner._heartbeat_stopped(self.conn, "run-alive"))

    def test_pre_boot_reaps_only_older_runs(self) -> None:
        boot = db.iso(db.utcnow())
        self.add_message("msg-old", "running")
        self.add_message("msg-new", "running")
        self.add_run(
            "run-old",
            "msg-old",
            started_at=db.iso(db.utcnow() - timedelta(minutes=5)),
        )
        self.add_run("run-new", "msg-new", started_at=db.iso(db.utcnow() + timedelta(seconds=1)))
        self.assertEqual(runner.reap_pre_boot_runs(self.conn, boot), 1)
        self.assertEqual(self.run_row("run-old")["status"], "failed")
        self.assertEqual(self.run_row("run-new")["status"], "running")

    def test_pre_boot_reaps_restart_intent_run_as_restarted(self) -> None:
        boot = db.iso(db.utcnow())
        self.add_message("msg-restart", "running")
        self.add_run(
            "run-restart",
            "msg-restart",
            started_at=db.iso(db.utcnow() - timedelta(minutes=5)),
        )
        self.conn.execute(
            "INSERT INTO restart_resumes(message_id, state, kind, created_at, updated_at)"
            " VALUES ('msg-restart', 'requeued', 'restart', ?, ?)",
            (self.now, self.now),
        )
        self.conn.commit()
        self.assertEqual(runner.reap_pre_boot_runs(self.conn, boot), 1)
        row = self.run_row("run-restart")
        self.assertEqual(row["status"], "restarted")
        self.assertEqual(row["stop_cause"], "restart")

    def test_terminal_states_match_inbox(self) -> None:
        for state in inbox.TERMINAL_STATES:
            with self.subTest(state=state):
                self.add_message(f"msg-{state}", state)
                self.add_run(f"run-{state}", f"msg-{state}")
        self.assertEqual(runner.reap_stale_runs(self.conn, self.settings), len(inbox.TERMINAL_STATES))
        for state in inbox.TERMINAL_STATES:
            self.assertEqual(
                self.run_row(f"run-{state}")["error"], f"abandoned: message already {state}"
            )


if __name__ == "__main__":
    unittest.main()
