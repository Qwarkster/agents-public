"""SI-071 graceful-stop ladder and stop_cause classification tests.

Run with:  python3 -m unittest discover -s system/tests -v
Targeted:  python3 -m unittest system.tests.test_stop_policy -v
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
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Tests build throwaway homes. Drop ambient AGENTS_* overrides so a fixture
# never writes over the running org's config.
for _ambient in [key for key in os.environ if key.startswith("AGENTS_")]:
    del os.environ[_ambient]

from agentsctl import cli, db, runner, stop_policy, supervisor  # noqa: E402
from agentsctl.config import Settings  # noqa: E402


class ClassifyExitTests(unittest.TestCase):
    def test_each_stop_cause(self) -> None:
        self.assertEqual(
            stop_policy.classify_exit(None, timed_out=True), stop_policy.SUPERVISOR_TIMEOUT
        )
        self.assertEqual(
            stop_policy.classify_exit(143, loop_guard=True), stop_policy.LOOP_GUARD
        )
        self.assertEqual(stop_policy.classify_exit(143), stop_policy.EXTERNAL_SIGTERM)
        self.assertEqual(stop_policy.classify_exit(-15), stop_policy.EXTERNAL_SIGTERM)
        self.assertEqual(stop_policy.classify_exit(137), stop_policy.EXTERNAL_SIGKILL)
        self.assertEqual(stop_policy.classify_exit(-9), stop_policy.EXTERNAL_SIGKILL)
        self.assertEqual(
            stop_policy.classify_exit(137, log_text="Out of memory: Killed process 42"),
            stop_policy.OOM,
        )

    def test_every_signal_is_classified(self) -> None:
        for signum in (1, 2, 6, 9, 11, 15):
            for code in (128 + signum, -signum):
                with self.subTest(signum=signum, code=code):
                    self.assertIn(stop_policy.classify_exit(code), stop_policy.STOP_CAUSES)

    def test_plain_non_zero_exit_has_no_stop_cause(self) -> None:
        self.assertIsNone(stop_policy.classify_exit(1))
        self.assertIsNone(stop_policy.classify_exit(128))
        self.assertIsNone(stop_policy.classify_exit(0))

    def test_explicit_cause_beats_raw_code(self) -> None:
        self.assertEqual(
            stop_policy.classify_exit(137, timed_out=True), stop_policy.SUPERVISOR_TIMEOUT
        )


class ConfigTests(unittest.TestCase):
    def _settings(self, home: Path, **file_env) -> Settings:
        settings = Settings(home=home, file_env=file_env, env={})
        settings.ensure_dirs()
        return settings

    def test_grace_is_configurable_and_shorter_than_lease(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            settings = self._settings(home, AGENTS_LEASE_SECONDS="60")
            settings.org_config_path.parent.mkdir(parents=True, exist_ok=True)
            settings.org_config_path.write_text(
                json.dumps({"stop_policy": {"grace_seconds": 600}}), encoding="utf-8"
            )
            config = stop_policy.config_for(settings)
            self.assertEqual(config.lease_seconds, 60)
            self.assertEqual(config.grace_seconds, 59)
            self.assertLess(config.grace_seconds, config.lease_seconds)

    def test_default_grace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = stop_policy.config_for(self._settings(Path(tmp)))
            self.assertEqual(config.grace_seconds, stop_policy.DEFAULT_GRACE_SECONDS)
            self.assertLess(config.grace_seconds, config.lease_seconds)

    def test_environment_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = self._settings(Path(tmp))
            os.environ["AGENTS_STOP_GRACE_SECONDS"] = "7"
            try:
                self.assertEqual(stop_policy.config_for(settings).grace_seconds, 7)
            finally:
                del os.environ["AGENTS_STOP_GRACE_SECONDS"]


class TurnBudgetWrapUpTextTests(unittest.TestCase):
    @staticmethod
    def _turn() -> dict:
        return {"type": "assistant.turn_start", "data": {"turnId": "1"}}

    def test_seed_zero_keeps_unseeded_wording(self) -> None:
        budget = stop_policy.TurnBudget(120)
        budget.observe(self._turn())
        text = budget.wrap_up_text()
        self.assertIn("this run has used 1 of 120 model turns.", text)
        self.assertIn("write result.json (status, summary, artifacts, next_actions)", text)
        self.assertNotIn("carried over", text)
        self.assertNotIn("this attempt", text)
        self.assertEqual(budget.warn_at, 118)

    def test_seed_positive_discloses_carried_over_split(self) -> None:
        budget = stop_policy.TurnBudget(120, seed=52)
        for _ in range(66):
            budget.observe(self._turn())
        text = budget.wrap_up_text()
        self.assertIn(
            "this run has used 118 of 120 model turns "
            "(52 carried over from a prior interrupted attempt; 66 this attempt)",
            text,
        )
        self.assertIn("./agentsctl finish", text)
        self.assertIn("BEFORE finishing the current step", text)
        self.assertEqual(budget.warn_at, 118)

    def test_seed_positive_with_no_new_turns_still_names_split(self) -> None:
        budget = stop_policy.TurnBudget(120, seed=48)
        text = budget.wrap_up_text()
        self.assertIn(
            "48 of 120 model turns (48 carried over from a prior interrupted attempt; "
            "0 this attempt)",
            text,
        )


class FakeProc:
    def __init__(self, pid: int, *, dies_on=15, ignore=()):
        self.pid = pid
        self.dies_on = dies_on
        self.ignore = set(ignore)
        self.alive = True
        self.signals: list[int] = []

    def signal(self, pid: int, sig: int) -> None:
        self.signals.append(sig)
        if sig not in self.ignore and sig == self.dies_on:
            self.alive = False

    def poll(self):
        return None if self.alive else -self.dies_on


class GracefulStopTests(unittest.TestCase):
    def test_one_sigterm_then_grace_then_sigkill(self) -> None:
        polite = FakeProc(101)
        stubborn = FakeProc(102, dies_on=9, ignore={15})
        procs = {101: polite, 102: stubborn}
        now = [0.0]
        result = stop_policy.graceful_stop(
            [polite, stubborn],
            5,
            signal_fn=lambda pid, sig: procs[pid].signal(pid, sig),
            sleep=lambda seconds: now.__setitem__(0, now[0] + seconds),
            clock=lambda: now[0],
        )
        self.assertEqual(polite.signals.count(15), 1)
        self.assertEqual(stubborn.signals.count(15), 1)
        self.assertEqual(stubborn.signals.count(9), 1)
        self.assertNotIn(9, polite.signals)
        self.assertEqual(result[101], stop_policy.EXTERNAL_SIGTERM)
        self.assertEqual(result[102], stop_policy.EXTERNAL_SIGKILL)
        self.assertLessEqual(now[0], 5)

    def test_grace_bounded_by_window(self) -> None:
        stubborn = FakeProc(201, dies_on=9, ignore={15})
        now = [0.0]
        stop_policy.graceful_stop(
            [stubborn],
            3,
            signal_fn=stubborn.signal,
            sleep=lambda seconds: now.__setitem__(0, now[0] + seconds),
            clock=lambda: now[0],
        )
        self.assertLessEqual(now[0], 3)
        self.assertEqual(stubborn.signals, [15, 9])


    def test_group_alive_is_killed_and_waited_after_grace(self) -> None:
        clock = [0.0]

        class GroupProc:
            pid = 301

            def __init__(self):
                self.signals: list[int] = []
                self.killed_at: float | None = None

            def poll(self):
                return -15 if 15 in self.signals else None

            def signal(self, sig: int) -> None:
                self.signals.append(sig)
                if sig == 9:
                    self.killed_at = clock[0]

            def alive(self) -> bool:
                if self.poll() is None:
                    return True
                return self.killed_at is None or clock[0] < self.killed_at + 2.0

        proc = GroupProc()
        result = stop_policy.graceful_stop(
            [proc],
            3,
            signal_fn=lambda pid, sig: proc.signal(sig),
            sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds),
            clock=lambda: clock[0],
            alive_fn=lambda p: p.alive(),
            kill_wait_seconds=5,
        )
        self.assertEqual(proc.signals, [15, 9])
        self.assertEqual(result[301], stop_policy.EXTERNAL_SIGKILL)
        self.assertGreaterEqual(clock[0], 5.0)
        self.assertLessEqual(clock[0], 8.0)


class RunsFailedSplitTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.settings.org_config_path.parent.mkdir(parents=True, exist_ok=True)
        self.settings.org_config_path.write_text(
            json.dumps({"agents": {"ops": {"role": "Ops"}}}), encoding="utf-8"
        )
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def add_failed_run(self, run_id: str, stop_cause: str | None) -> None:
        message_id = f"msg_{run_id}"
        now = "2026-11-19T09:59:00Z"
        self.conn.execute(
            "INSERT INTO messages(id, root_id, sender, recipient, type, subject, created_at, updated_at)"
            " VALUES (?, ?, 'test', 'ops', 'task', 'subject', ?, ?)",
            (message_id, message_id, now, now),
        )
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, status, exit_code, stop_cause, started_at, ended_at)"
            " VALUES (?, ?, 'ops', 'failed', 1, ?, ?, ?)",
            (run_id, message_id, stop_cause, now, now),
        )
        self.conn.commit()

    def test_split_shows_every_enum_value(self) -> None:
        for index, cause in enumerate(stop_policy.STOP_CAUSES):
            self.add_failed_run(f"run_{index}", cause)
        buffer = io.StringIO()
        args = argparse.Namespace(home=str(self.home), failed=True, agent=None, limit=20, json=False)
        with contextlib.redirect_stdout(buffer):
            self.assertEqual(cli.cmd_runs(args), 0)
        output = buffer.getvalue()
        self.assertIn("stop_cause", output)
        for cause in stop_policy.STOP_CAUSES:
            self.assertIn(f"{cause}=1", output)


class FinalizeStoppedRunsTests(unittest.TestCase):
    def test_run_and_message_do_not_stay_running(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(home=Path(tmp), file_env={}, env={})
            settings.ensure_dirs()
            conn = db.connect(settings.db_path)
            db.init_db(conn)
            now = db.iso()
            conn.execute(
                "INSERT INTO messages(id, root_id, sender, recipient, type, subject, state,"
                " created_at, updated_at) VALUES ('msg_x', 'msg_x', 'test', 'ops', 'task',"
                " 'subject', 'running', ?, ?)",
                (now, now),
            )
            conn.execute(
                "INSERT INTO runs(id, message_id, agent, status, pid, started_at)"
                " VALUES ('run_x', 'msg_x', 'ops', 'running', 4242, ?)",
                (now,),
            )
            conn.commit()
            closed = supervisor.finalize_stopped_runs(
                settings, {4242: stop_policy.EXTERNAL_SIGKILL}
            )
            self.assertEqual(closed, 1)
            run = conn.execute("SELECT status, stop_cause FROM runs WHERE id = 'run_x'").fetchone()
            self.assertEqual(run["status"], "failed")
            self.assertEqual(run["stop_cause"], stop_policy.EXTERNAL_SIGKILL)
            message = conn.execute("SELECT state FROM messages WHERE id = 'msg_x'").fetchone()
            self.assertNotIn(message["state"], {"running", "claimed"})
            data = json.loads((settings.out_dir / "run_x" / "result.json").read_text())
            self.assertEqual(data["status"], "failed")
            self.assertEqual(data["stop_cause"], stop_policy.EXTERNAL_SIGKILL)
            conn.close()

    def test_restart_finalizes_as_restarted_with_restart_checkpoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(home=Path(tmp), file_env={}, env={})
            settings.ensure_dirs()
            conn = db.connect(settings.db_path)
            db.init_db(conn)
            now = db.iso()
            conn.execute(
                "INSERT INTO messages(id, root_id, sender, recipient, type, subject, state,"
                " created_at, updated_at) VALUES ('msg_r', 'msg_r', 'test', 'ops', 'task',"
                " 'subject', 'running', ?, ?)",
                (now, now),
            )
            conn.execute(
                "INSERT INTO runs(id, message_id, agent, status, pid, started_at)"
                " VALUES ('run_r', 'msg_r', 'ops', 'running', 4243, ?)",
                (now,),
            )
            conn.commit()
            closed = supervisor.finalize_stopped_runs(
                settings, {4243: stop_policy.EXTERNAL_SIGTERM}, restart=True
            )
            self.assertEqual(closed, 1)
            run = conn.execute("SELECT status, stop_cause FROM runs WHERE id = 'run_r'").fetchone()
            self.assertEqual(run["status"], "restarted")
            self.assertEqual(run["stop_cause"], stop_policy.RESTART)
            message = conn.execute(
                "SELECT state, attempts FROM messages WHERE id = 'msg_r'"
            ).fetchone()
            self.assertEqual(message["state"], "queued")
            self.assertEqual(message["attempts"], 0)
            data = json.loads((settings.out_dir / "run_r" / "result.json").read_text())
            self.assertEqual(data["status"], "restarted")
            self.assertEqual(data["stop_cause"], stop_policy.RESTART)
            self.assertTrue(data["checkpoint"])
            conn.close()


if __name__ == "__main__":
    unittest.main()
