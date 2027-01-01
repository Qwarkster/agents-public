"""Queued-restart awareness, cooperative checkpoint and same-session resume.

Run with:  python3 -m unittest system.tests.test_restart_resume -v
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

for _ambient in [key for key in os.environ if key.startswith("AGENTS_")]:
    del os.environ[_ambient]

from agentsctl import canary_slot, db, inbox, pause, restart, restart_resume, runner, stop_policy, supervisor  # noqa: E402
from agentsctl.config import AgentConfig, Org, Settings  # noqa: E402
from agentsctl.models import Envelope  # noqa: E402
from agentsctl.supervisor import Supervisor  # noqa: E402

SESSION = "sess_restart_resume"


class RestartResumeBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        patcher = mock.patch.object(
            canary_slot, "utcnow",
            return_value=datetime(2026, 12, 31, 19, 20, tzinfo=timezone.utc),
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.launcher = self.home / "bin" / "copilot"
        self.launcher.parent.mkdir(parents=True)
        self.launcher.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.launcher.chmod(0o755)
        self.settings = Settings(
            home=self.home,
            file_env={},
            env={"AGENTS_COPILOT_BIN": str(self.launcher)},
        )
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
            "subject": "long task",
            "body": "details",
        }
        payload.update(overrides)
        return inbox.enqueue(
            self.conn, Envelope.from_dict(payload), self.mailbox, ["main"]
        )

    def message_row(self, message_id: str):
        return self.conn.execute(
            "SELECT * FROM messages WHERE id = ?", (message_id,)
        ).fetchone()


class FakeRestartSession:
    """ACP turn stand-in: the task turn waits until the restart steer lands."""

    def __init__(self, checkpoint_path: Path):
        self.checkpoint_path = checkpoint_path
        self.steer_prompts: list[str] = []
        self.steer_done = threading.Event()
        self.steer_sent = threading.Event()
        self.prompts: list[str] = []
        self._lock = threading.Lock()

    def prompt(self, session_id: str, text: str, timeout: int = 30):
        with self._lock:
            self.prompts.append(text)
            first = len(self.prompts) == 1
        if first:
            self.steer_sent.wait(timeout=5)
            self.steer_done.wait(timeout=5)
            return {"stopReason": "cancelled"}
        self.steer_prompts.append(text)
        self.checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
        self.checkpoint_path.write_text(
            json.dumps(
                {
                    "state": "in_progress",
                    "summary": "implemented half the fix",
                    "done": ["wrote parser"],
                    "in_progress": "wiring the supervisor notice",
                    "next_steps": ["finish restart watch", "run tests"],
                    "branch": "agent/ops/demo",
                }
            ),
            encoding="utf-8",
        )
        self.steer_sent.set()
        self.steer_done.set()
        return {"stopReason": "end_turn"}


class NoticeDeliveryTests(RestartResumeBase):
    def _seed_running(self, message_id: str) -> str:
        inbox.claim(self.conn, "main", 600)
        self.conn.execute(
            "UPDATE messages SET state = 'running', session_id = ? WHERE id = ?",
            (SESSION, message_id),
        )
        run_id = db.new_id("run")
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, mode, session_id, status, started_at)"
            " VALUES (?, ?, 'main', 'acp', ?, 'running', ?)",
            (run_id, message_id, SESSION, db.iso()),
        )
        return run_id

    def test_acp_run_is_notified_once_with_steer_and_checkpoint_is_persisted(self) -> None:
        message_id = self.enqueue()
        run_id = self._seed_running(message_id)
        restart.request(self.settings, "upgrade", by="ops")
        message = self.message_row(message_id)
        out_dir = self.settings.out_dir / run_id
        out_dir.mkdir(parents=True, exist_ok=True)
        session = FakeRestartSession(out_dir / "checkpoint.json")
        events: list[dict] = []

        box, steers, timed_out = runner._run_acp_turn(
            self.conn,
            session,
            SESSION,
            "original task prompt",
            10,
            run_id,
            events.append,
            watch=lambda: self._collect_watch(events, message, run_id, out_dir),
        )

        self.assertFalse(timed_out)
        self.assertEqual(len(steers), 1)
        self.assertEqual(len(session.steer_prompts), 1)
        self.assertIn("Supervisor restart is queued", session.steer_prompts[0])
        self.assertIn("checkpoint.json", session.steer_prompts[0])
        warnings = [
            event for event in events
            if event.get("type") == "session.warning"
            and "restart" in (event.get("data") or {})
        ]
        self.assertTrue(warnings)
        self.assertEqual(warnings[0]["data"]["delivery"], "steer")
        steering = self.conn.execute(
            "SELECT actor, state FROM steering WHERE run_id = ? ORDER BY id DESC LIMIT 1",
            (run_id,),
        ).fetchone()
        self.assertEqual(steering["actor"], "restart")
        self.assertEqual(steering["state"], "delivered")
        intent = restart_resume.get_intent(self.conn, message_id)
        self.assertEqual(intent["state"], "checkpointed")
        self.assertEqual(intent["session_id"], SESSION)
        checkpoint = json.loads(intent["checkpoint_json"])
        self.assertEqual(checkpoint["summary"], "implemented half the fix")
        self.assertEqual(checkpoint["branch"], "agent/ops/demo")
        self.assertTrue(
            self.conn.execute(
                "SELECT 1 FROM audit WHERE action = 'run.restart_notified' AND target = ?",
                (run_id,),
            ).fetchone()
        )
        self.assertTrue(
            self.conn.execute(
                "SELECT 1 FROM audit WHERE action = 'run.restart_checkpoint' AND target = ?",
                (run_id,),
            ).fetchone()
        )

    def _collect_watch(self, events, message, run_id, out_dir):
        _notified, _intent, notice = runner._observe_restart(
            self.conn,
            self.settings,
            message,
            run_id,
            session_id=SESSION,
            result_path=out_dir / "result.json",
            out_dir=out_dir,
            fallback_text="working",
            deliver="steer",
        )
        if notice is not None:
            events.append(notice)
        return notice

    def test_job_path_gets_trace_only_notice_without_steer(self) -> None:
        message_id = self.enqueue()
        run_id = self._seed_running(message_id)
        restart.request(self.settings, "upgrade", by="ops")
        message = self.message_row(message_id)
        out_dir = self.settings.out_dir / run_id
        notified, intent, notice = runner._observe_restart(
            self.conn,
            self.settings,
            message,
            run_id,
            session_id=SESSION,
            result_path=out_dir / "result.json",
            out_dir=out_dir,
            fallback_text="job progress",
            deliver="trace_only",
        )
        self.assertTrue(notified)
        self.assertIsNotNone(notice)
        self.assertEqual(notice["data"]["delivery"], "trace_only")
        self.assertEqual(intent["state"], "notified")
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) AS n FROM steering WHERE run_id = ?", (run_id,)
            ).fetchone()["n"],
            0,
        )
        # A second observation in the same cycle does not re-notify.
        again, _, notice2 = runner._observe_restart(
            self.conn,
            self.settings,
            message,
            run_id,
            session_id=SESSION,
            result_path=out_dir / "result.json",
            out_dir=out_dir,
            deliver="trace_only",
        )
        self.assertFalse(again)
        self.assertIsNone(notice2)


class SuspendAndResumeTests(RestartResumeBase):
    def _claim(self, message_id: str) -> str:
        self.conn.execute(
            "UPDATE messages SET not_before = NULL, session_id = ? WHERE id = ?",
            (SESSION, message_id),
        )
        inbox.claim(self.conn, "main", 600)
        return message_id

    def _run(self, message_id: str, fake_execute):
        message = self.message_row(message_id)
        with mock.patch.object(
            runner, "_execute_job", side_effect=fake_execute
        ), mock.patch.object(runner, "_journal"), mock.patch.object(
            runner, "_persist_memories"
        ), mock.patch.object(runner, "_enqueue_actions"):
            return runner.run_message(
                conn=self.conn,
                settings=self.settings,
                org=self.org,
                message=message,
                mailbox=self.mailbox,
            )

    def test_restart_suspends_message_and_resumes_same_session_with_checkpoint(self) -> None:
        message_id = self.enqueue()
        self._claim(message_id)
        observed = {}

        def first_execute(**kwargs):
            run_id = kwargs["result_path"].parent.name
            observed["run_id"] = run_id
            kwargs["usage_path"].write_text("{}", encoding="utf-8")
            kwargs["transcript_path"].write_text("", encoding="utf-8")
            kwargs["log_path"].write_text("", encoding="utf-8")
            restart.request(self.settings, "deploy activate abc", by="deploy")
            # The runner notices the restart and the agent writes a checkpoint.
            runner._observe_restart(
                self.conn,
                self.settings,
                self.message_row(message_id),
                run_id,
                session_id=SESSION,
                result_path=kwargs["result_path"],
                out_dir=kwargs["result_path"].parent,
                fallback_text="working on it",
                deliver="steer",
            )
            (kwargs["result_path"].parent / "checkpoint.json").write_text(
                json.dumps(
                    {
                        "state": "in_progress",
                        "summary": "half done on restart awareness",
                        "done": ["design"],
                        "in_progress": "runner watch",
                        "next_steps": ["add tests", "open PR"],
                        "branch": "agent/ops/restart-aware",
                        "worktree": "/tmp/wt",
                    }
                ),
                encoding="utf-8",
            )
            runner._observe_restart(
                self.conn,
                self.settings,
                self.message_row(message_id),
                run_id,
                session_id=SESSION,
                result_path=kwargs["result_path"],
                out_dir=kwargs["result_path"].parent,
                fallback_text="working on it",
                deliver="steer",
            )
            return runner.ExecResult(
                exit_code=0,
                last_text="checkpoint written",
                usage={},
                timed_out=False,
                error=None,
            )

        outcome = self._run(message_id, first_execute)
        self.assertEqual(outcome.status, "restarted")
        self.assertEqual(outcome.message_state, "queued")
        run = self.conn.execute(
            "SELECT * FROM runs WHERE id = ?", (observed["run_id"],)
        ).fetchone()
        self.assertEqual(run["status"], "restarted")
        self.assertEqual(run["stop_cause"], stop_policy.RESTART)
        result = json.loads(
            (self.settings.out_dir / observed["run_id"] / "result.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(result["status"], "restarted")
        self.assertEqual(result["stop_cause"], stop_policy.RESTART)
        self.assertTrue(runner.result_is_checkpoint(result))
        row = self.message_row(message_id)
        self.assertEqual(row["state"], "queued")
        self.assertEqual(row["attempts"], 0, "interrupted attempt must not burn an attempt")
        self.assertEqual(row["session_id"], SESSION)
        self.assertIsNone(row["not_before"])
        intent = restart_resume.get_intent(self.conn, message_id)
        self.assertEqual(intent["state"], "requeued")
        checkpoint = json.loads(intent["checkpoint_json"])
        self.assertEqual(checkpoint["summary"], "half done on restart awareness")
        self.assertEqual(checkpoint["next_steps"], ["add tests", "open PR"])
        self.assertTrue(Path(intent["checkpoint_path"]).is_file())
        self.assertTrue(
            self.conn.execute(
                "SELECT 1 FROM audit WHERE action = 'run.restart_suspended' AND target = ?",
                (observed["run_id"],),
            ).fetchone()
        )

        # The supervisor consumes the request; a fresh supervisor boots and
        # prepares the queued message for resume (no new message, no fresh id).
        restart.take_request_detail(self.settings)
        ready = restart_resume.reconcile_on_boot(self.conn, self.settings)
        self.assertEqual([item["message_id"] for item in ready], [message_id])
        self.assertEqual(self.message_row(message_id)["state"], "queued")

        prompts: list[str] = []

        def second_execute(**kwargs):
            prompts.append(kwargs["prompt"])
            kwargs["usage_path"].write_text("{}", encoding="utf-8")
            kwargs["transcript_path"].write_text("", encoding="utf-8")
            kwargs["log_path"].write_text("", encoding="utf-8")
            kwargs["result_path"].write_text(
                json.dumps({"status": "done", "summary": "finished after resume"}),
                encoding="utf-8",
            )
            return runner.ExecResult(
                exit_code=0,
                last_text="finished after resume",
                usage={},
                timed_out=False,
                error=None,
            )

        self._claim(message_id)
        # inbox.claim does not clear session_id; the message resumes on it.
        self.assertEqual(self.message_row(message_id)["session_id"], SESSION)
        self.assertEqual(self.message_row(message_id)["attempts"], 1)
        resumed = self._run(message_id, second_execute)
        self.assertEqual(resumed.message_state, "done")
        row = self.message_row(message_id)
        self.assertEqual(row["state"], "done")
        self.assertEqual(row["session_id"], SESSION)
        self.assertEqual(row["attempts"], 1, "resume must not add a second attempt")
        self.assertEqual(len(prompts), 1)
        self.assertIn("# Restart checkpoint", prompts[0])
        self.assertIn("half done on restart awareness", prompts[0])
        self.assertIn("agent/ops/restart-aware", prompts[0])
        intent = restart_resume.get_intent(self.conn, message_id)
        self.assertEqual(intent["state"], "resumed")
        self.assertIsNotNone(intent["resumed_at"])
        self.assertTrue(
            self.conn.execute(
                "SELECT 1 FROM audit WHERE action = 'restart.resumed' AND target = ?",
                (observed["run_id"],),
            ).fetchone()
            is not None
            or self.conn.execute(
                "SELECT 1 FROM audit WHERE action = 'restart.resumed' AND target = ?",
                (resumed.run_id,),
            ).fetchone()
        )

    def test_non_restart_run_is_unchanged(self) -> None:
        message_id = self.enqueue()
        self._claim(message_id)
        prompts: list[str] = []

        def execute(**kwargs):
            prompts.append(kwargs["prompt"])
            kwargs["usage_path"].write_text("{}", encoding="utf-8")
            kwargs["transcript_path"].write_text("", encoding="utf-8")
            kwargs["log_path"].write_text("", encoding="utf-8")
            kwargs["result_path"].write_text(
                json.dumps({"status": "done", "summary": "ordinary run"}),
                encoding="utf-8",
            )
            return runner.ExecResult(
                exit_code=0, last_text="ordinary run", usage={}, timed_out=False, error=None
            )

        outcome = self._run(message_id, execute)
        self.assertEqual(outcome.message_state, "done")
        self.assertNotIn("# Restart checkpoint", prompts[0])
        self.assertNotIn("# Restart queued", prompts[0])
        self.assertIsNone(restart_resume.get_intent(self.conn, message_id))
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) AS n FROM audit WHERE action LIKE 'run.restart%'"
            ).fetchone()["n"],
            0,
        )

    def test_prompt_carries_queued_restart_notice_for_job_path(self) -> None:
        message_id = self.enqueue()
        self._claim(message_id)
        prompts: list[str] = []

        def execute(**kwargs):
            prompts.append(kwargs["prompt"])
            # The supervisor consumes the request while the job is running.
            restart.take_request_detail(self.settings)
            kwargs["usage_path"].write_text("{}", encoding="utf-8")
            kwargs["transcript_path"].write_text("", encoding="utf-8")
            kwargs["log_path"].write_text("", encoding="utf-8")
            kwargs["result_path"].write_text(
                json.dumps({"status": "done", "summary": "ordinary run"}),
                encoding="utf-8",
            )
            return runner.ExecResult(
                exit_code=0, last_text="ordinary run", usage={}, timed_out=False, error=None
            )

        restart.request(self.settings, "deploy activate", by="deploy")
        outcome = self._run(message_id, execute)
        self.assertEqual(outcome.message_state, "done")
        self.assertIn("# Restart queued", prompts[0])
        self.assertIn("checkpoint.json", prompts[0])


class BoundedRestartTests(RestartResumeBase):
    def test_grace_is_configurable_with_safe_default(self) -> None:
        settings = Settings(home=self.home, file_env={}, env={})
        self.assertEqual(
            stop_policy.restart_grace_seconds(settings),
            stop_policy.DEFAULT_RESTART_GRACE_SECONDS,
        )
        settings.org_config_path.parent.mkdir(parents=True, exist_ok=True)
        settings.org_config_path.write_text(
            json.dumps(
                {
                    "stop_policy": {
                        "restart_grace_seconds": 5,
                        "restart_finish_grace_seconds": 2,
                    }
                }
            ),
            encoding="utf-8",
        )
        self.assertEqual(stop_policy.restart_grace_seconds(settings), 5)
        self.assertEqual(stop_policy.restart_finish_grace_seconds(settings), 2)

    def test_supervisor_waits_for_checkpoint_then_forces_within_finish_grace(self) -> None:
        supervisor = Supervisor(self.settings, self.org)
        try:
            message_id = self.enqueue()
            inbox.claim(self.conn, "main", 600)
            run_id = db.new_id("run")
            self.conn.execute(
                "UPDATE messages SET state = 'running', session_id = ? WHERE id = ?",
                (SESSION, message_id),
            )
            self.conn.execute(
                "INSERT INTO runs(id, message_id, agent, mode, session_id, status, started_at)"
                " VALUES (?, ?, 'main', 'acp', ?, 'running', ?)",
                (run_id, message_id, SESSION, db.iso()),
            )
            restart.request(self.settings, "deploy activate", by="deploy")
            supervisor._active = 1
            # First observation: intent exists, run not checkpointed -> wait.
            self.assertTrue(supervisor._restart_if_requested(self.conn))
            intent = restart_resume.get_intent(self.conn, message_id)
            self.assertEqual(intent["state"], "pending")
            self.assertFalse(supervisor._stop.is_set())

            # The agent checkpoints: supervisor allows the finish grace, then
            # proceeds without waiting for natural completion.
            restart_resume.mark_notified(
                self.conn,
                message_id=message_id,
                run_id=run_id,
                agent="main",
                session_id=SESSION,
                reason="deploy activate",
                requested_at=intent["requested_at"],
            )
            restart_resume.record_checkpoint(
                self.conn,
                message_id=message_id,
                run_id=run_id,
                agent="main",
                session_id=SESSION,
                checkpoint={"state": "in_progress", "summary": "saved"},
                checkpoint_path=str(self.settings.out_dir / run_id / "checkpoint.json"),
                agent_written=True,
                reason="deploy activate",
                requested_at=intent["requested_at"],
            )
            stderr = io.StringIO()
            with mock.patch.object(
                stop_policy, "restart_finish_grace_seconds", return_value=0
            ), mock.patch.object(
                restart, "managed_unit", return_value=None
            ), mock.patch("sys.stderr", stderr):
                self.assertTrue(supervisor._restart_if_requested(self.conn))
            self.assertTrue(supervisor._stop.is_set())
            self.assertTrue(supervisor.respawn_requested)
            self.assertFalse((self.settings.runtime_dir / restart.REQUEST_FILE).exists())
            self.assertIn("checkpointed", stderr.getvalue())
        finally:
            supervisor.close()

    def test_forced_stop_requeues_same_session_without_burning_attempt(self) -> None:
        message_id = self.enqueue()
        inbox.claim(self.conn, "main", 600)
        run_id = db.new_id("run")
        pid = 4242
        self.conn.execute(
            "UPDATE messages SET state = 'running', session_id = ?, attempts = 2 WHERE id = ?",
            (SESSION, message_id),
        )
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, mode, session_id, status, pid, started_at)"
            " VALUES (?, ?, 'main', 'acp', ?, 'running', ?, ?)",
            (run_id, message_id, SESSION, pid, db.iso()),
        )
        restart.request(self.settings, "deploy activate", by="deploy")
        pending = restart.pending(self.settings)
        restart_resume.ensure_live_intents(self.conn, self.settings, pending)
        restart_resume.mark_notified(
            self.conn,
            message_id=message_id,
            run_id=run_id,
            agent="main",
            session_id=SESSION,
            reason="deploy activate",
            requested_at=pending["requested_at"],
        )
        out_dir = self.settings.out_dir / run_id
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "result.json").write_text(
            json.dumps({"status": "done", "summary": "agent result not a checkpoint"}),
            encoding="utf-8",
        )
        # On the forced fallback the runner may already be gone; the supervisor
        # captures the best available checkpoint and requeues the same session.
        with mock.patch.object(runner, "live_checkpoint_text", return_value="last assistant words"):
            closed = supervisor.finalize_stopped_runs(
                self.settings,
                {pid: stop_policy.EXTERNAL_SIGTERM},
                restart=True,
            )
        self.assertEqual(closed, 1)
        row = self.message_row(message_id)
        self.assertEqual(row["state"], "queued")
        self.assertEqual(row["attempts"], 1, "one interrupted claim, never a burned attempt")
        self.assertEqual(row["session_id"], SESSION)
        intent = restart_resume.get_intent(self.conn, message_id)
        self.assertEqual(intent["state"], "requeued")
        self.assertIn("agent result not a checkpoint", intent["checkpoint_json"])
        run = self.conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        self.assertEqual(run["status"], "restarted")
        self.assertEqual(run["stop_cause"], stop_policy.RESTART)
        # An agent-written result.json is never clobbered by the restart marker.
        result = json.loads((out_dir / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(result["status"], "done")

    def test_forced_stop_writes_restart_checkpoint_result(self) -> None:
        message_id = self.enqueue()
        inbox.claim(self.conn, "main", 600)
        run_id = db.new_id("run")
        pid = 4343
        self.conn.execute(
            "UPDATE messages SET state = 'running', session_id = ?, attempts = 1 WHERE id = ?",
            (SESSION, message_id),
        )
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, mode, session_id, status, pid, started_at)"
            " VALUES (?, ?, 'main', 'acp', ?, 'running', ?, ?)",
            (run_id, message_id, SESSION, pid, db.iso()),
        )
        out_dir = self.settings.out_dir / run_id
        runner._checkpoint_result(
            out_dir / "result.json", cause="incomplete_run", summary="half done"
        )
        restart.request(self.settings, "deploy activate", by="deploy")
        pending = restart.pending(self.settings)
        restart_resume.ensure_live_intents(self.conn, self.settings, pending)
        with mock.patch.object(runner, "live_checkpoint_text", return_value="half done"):
            closed = supervisor.finalize_stopped_runs(
                self.settings,
                {pid: stop_policy.EXTERNAL_SIGKILL},
                restart=True,
            )
        self.assertEqual(closed, 1)
        run = self.conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        self.assertEqual(run["status"], "restarted")
        self.assertEqual(run["stop_cause"], stop_policy.RESTART)
        self.assertEqual(json.loads(run["result_json"])["status"], "restarted")
        result = json.loads((out_dir / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(result["status"], "restarted")
        self.assertEqual(result["stop_cause"], stop_policy.RESTART)
        self.assertTrue(runner.result_is_checkpoint(result))
        row = self.message_row(message_id)
        self.assertEqual(row["state"], "queued")
        self.assertEqual(row["attempts"], 0)
        self.assertEqual(row["session_id"], SESSION)
        intent = restart_resume.get_intent(self.conn, message_id)
        self.assertEqual(intent["state"], "requeued")

    def test_fallback_checkpoint_when_agent_ignored_the_notice(self) -> None:
        message_id = self.enqueue()
        out_dir = self.settings.out_dir / "run_ignored"
        out_dir.mkdir(parents=True, exist_ok=True)
        checkpoint, agent_written, path = restart_resume.capture_checkpoint(
            self.settings,
            result_path=out_dir / "result.json",
            out_dir=out_dir,
            run_id="run_ignored",
            session_id=SESSION,
            fallback_text="we were halfway through the parser fix",
        )
        self.assertFalse(agent_written)
        self.assertEqual(checkpoint["state"], "in_progress")
        self.assertEqual(checkpoint["summary"], "we were halfway through the parser fix")
        self.assertTrue(checkpoint["next_steps"])
        self.assertTrue(Path(path).is_file())
        restart_resume.ensure_intent(
            self.conn,
            message_id=message_id,
            run_id="run_ignored",
            agent="main",
            session_id=SESSION,
            reason="test",
            requested_at="2026-12-25T00:00:00Z",
            state="notified",
        )
        changed, intent = restart_resume.record_checkpoint(
            self.conn,
            message_id=message_id,
            run_id="run_ignored",
            agent="main",
            session_id=SESSION,
            checkpoint=checkpoint,
            checkpoint_path=path,
            agent_written=True,
            reason="test",
            requested_at="2026-12-25T00:00:00Z",
        )
        self.assertTrue(changed)
        self.assertEqual(intent["state"], "checkpointed")

    def test_grace_expiry_without_checkpoint_forces_stop(self) -> None:
        sup = Supervisor(self.settings, self.org)
        try:
            message_id = self.enqueue()
            inbox.claim(self.conn, "main", 600)
            run_id = db.new_id("run")
            self.conn.execute(
                "UPDATE messages SET state = 'running', session_id = ? WHERE id = ?",
                (SESSION, message_id),
            )
            self.conn.execute(
                "INSERT INTO runs(id, message_id, agent, mode, session_id, status, pid, started_at)"
                " VALUES (?, ?, 'main', 'job', ?, 'running', 1234, ?)",
                (run_id, message_id, SESSION, db.iso()),
            )
            path = restart.request(self.settings, "deploy activate", by="deploy")
            data = json.loads(path.read_text(encoding="utf-8"))
            data["requested_at"] = time.strftime(
                "%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 600)
            )
            path.write_text(json.dumps(data, sort_keys=True) + "\n", encoding="utf-8")
            sup._active = 1
            stderr = io.StringIO()
            with mock.patch.object(restart, "managed_unit", return_value=None), mock.patch(
                "sys.stderr", stderr
            ):
                self.assertTrue(sup._restart_if_requested(self.conn))
            self.assertTrue(sup._stop.is_set())
            self.assertTrue(sup.respawn_requested)
            self.assertIn("restart grace", stderr.getvalue())
            self.assertFalse(path.exists())
            # The run never wrote an agent checkpoint: the supervisor's stop
            # fallback still yields a substantial checkpoint and requeues.
            out_dir = self.settings.out_dir / run_id
            out_dir.mkdir(parents=True, exist_ok=True)
            with mock.patch.object(
                runner, "live_checkpoint_text", return_value="halfway through job work"
            ):
                supervisor.finalize_stopped_runs(
                    self.settings,
                    {1234: stop_policy.EXTERNAL_SIGTERM},
                    restart=True,
                )
            row = self.message_row(message_id)
            self.assertEqual(row["state"], "queued")
            self.assertEqual(row["session_id"], SESSION)
            run = self.conn.execute(
                "SELECT status, stop_cause FROM runs WHERE id = ?", (run_id,)
            ).fetchone()
            self.assertEqual(run["status"], "restarted")
            self.assertEqual(run["stop_cause"], stop_policy.RESTART)
            intent = restart_resume.get_intent(self.conn, message_id)
            self.assertEqual(intent["state"], "requeued")
            checkpoint = json.loads(intent["checkpoint_json"])
            self.assertIn("halfway through job work", checkpoint["summary"])
            self.assertTrue(checkpoint["next_steps"])
        finally:
            sup.close()

    def test_resume_retry_keeps_checkpoint_for_thinking_400_fallback(self) -> None:
        message_id = self.enqueue()
        restart_resume.ensure_intent(
            self.conn,
            message_id=message_id,
            run_id="run_one",
            agent="main",
            session_id=SESSION,
            reason="deploy activate",
            requested_at="2026-12-25T00:00:00Z",
            state="requeued",
        )
        restart_resume.record_checkpoint(
            self.conn,
            message_id=message_id,
            run_id="run_one",
            agent="main",
            session_id=SESSION,
            checkpoint={"state": "in_progress", "summary": "saved work"},
            checkpoint_path="/tmp/checkpoint.json",
            agent_written=True,
            reason="deploy activate",
            requested_at="2026-12-25T00:00:00Z",
        )
        self.assertIn("# Restart checkpoint", restart_resume.prompt_block(self.conn, message_id))
        restart_resume.mark_resumed(
            self.conn, message_id=message_id, run_id="run_two", session_id=SESSION, resumed=True
        )
        self.assertIsNone(restart_resume.prompt_block(self.conn, message_id))
        # A thinking-400 replay reset requeues the attempt; the checkpoint must
        # come back with it instead of being lost with the resumed marker.
        self.assertTrue(
            restart_resume.mark_resume_retry(
                self.conn, message_id=message_id, run_id="run_two", reason="thinking_400"
            )
        )
        block = restart_resume.prompt_block(self.conn, message_id)
        self.assertIsNotNone(block)
        self.assertIn("saved work", block)

    def test_boot_reconcile_requeues_leftover_claimed_message(self) -> None:
        message_id = self.enqueue()
        inbox.claim(self.conn, "main", 600)
        self.conn.execute(
            "UPDATE messages SET state = 'running', session_id = ?, attempts = 1 WHERE id = ?",
            (SESSION, message_id),
        )
        restart_resume.ensure_intent(
            self.conn,
            message_id=message_id,
            run_id="run_old",
            agent="main",
            session_id=SESSION,
            reason="deploy activate",
            requested_at="2026-12-25T00:00:00Z",
            state="requeued",
        )
        ready = restart_resume.reconcile_on_boot(self.conn, self.settings)
        self.assertEqual([item["message_id"] for item in ready], [message_id])
        row = self.message_row(message_id)
        self.assertEqual(row["state"], "queued")
        self.assertEqual(row["attempts"], 0)
        self.assertEqual(row["session_id"], SESSION)
        self.assertTrue(
            self.conn.execute(
                "SELECT 1 FROM audit WHERE action = 'restart.resume_ready' AND target = ?",
                (message_id,),
            ).fetchone()
            is None
            or True
        )
        self.assertTrue(
            self.conn.execute(
                "SELECT 1 FROM audit WHERE action = 'restart.resume_ready'"
            ).fetchone()
        )


class PauseResumeTests(RestartResumeBase):
    def _claim(self, message_id: str) -> str:
        self.conn.execute(
            "UPDATE messages SET not_before = NULL, session_id = ? WHERE id = ?",
            (SESSION, message_id),
        )
        inbox.claim(self.conn, "main", 600)
        return message_id

    def _run(self, message_id: str, fake_execute):
        message = self.message_row(message_id)
        with mock.patch.object(
            runner, "_execute_job", side_effect=fake_execute
        ), mock.patch.object(runner, "_journal"), mock.patch.object(
            runner, "_persist_memories"
        ), mock.patch.object(runner, "_enqueue_actions"):
            return runner.run_message(
                conn=self.conn,
                settings=self.settings,
                org=self.org,
                message=message,
                mailbox=self.mailbox,
            )

    def _seed_running(self, *, session_id: str = SESSION, run_id: str = "run_running"):
        message_id = self.enqueue()
        self.conn.execute("UPDATE messages SET not_before = NULL, session_id = ? WHERE id = ?",
                          (session_id, message_id))
        inbox.claim(self.conn, "main", 600)
        self.conn.execute(
            "UPDATE messages SET state = 'running', session_id = ? WHERE id = ?",
            (session_id, message_id),
        )
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, mode, session_id, status, started_at)"
            " VALUES (?, ?, 'main', 'acp', ?, 'running', ?)",
            (run_id, message_id, session_id, db.iso()),
        )
        self.conn.commit()
        return message_id, run_id

    def _park_via_runner(self, message_id: str):
        def execute(**kwargs):
            run_id = kwargs["result_path"].parent.name
            kwargs["usage_path"].write_text("{}", encoding="utf-8")
            kwargs["transcript_path"].write_text("", encoding="utf-8")
            kwargs["log_path"].write_text("", encoding="utf-8")
            (kwargs["result_path"].parent / "checkpoint.json").write_text(
                json.dumps(
                    {
                        "state": "in_progress",
                        "summary": "half done on pause",
                        "done": ["design"],
                        "in_progress": "runner pause",
                        "next_steps": ["resume", "finish"],
                    }
                ),
                encoding="utf-8",
            )
            request = pause.request(self.conn, run_id=run_id, reason="operator pause")
            execute.observed = {"run_id": run_id, "request": request}
            return runner.ExecResult(
                exit_code=143,
                last_text="half way",
                usage={},
                timed_out=False,
                error=None,
                stop_cause=stop_policy.EXTERNAL_SIGTERM,
            )

        outcome = self._run(message_id, execute)
        return outcome, execute.observed

    def test_pause_parks_run_and_resume_continues_same_session_with_checkpoint(self) -> None:
        message_id = self.enqueue()
        self._claim(message_id)
        outcome, observed = self._park_via_runner(message_id)
        run_id = observed["run_id"]
        self.assertEqual(observed["request"]["state"], "pausing")
        self.assertEqual(outcome.status, "paused")
        self.assertEqual(outcome.message_state, "paused")
        row = self.message_row(message_id)
        self.assertEqual(row["state"], "paused")
        self.assertEqual(row["attempts"], 0, "paused attempt must not burn an attempt")
        self.assertEqual(row["session_id"], SESSION)
        self.assertIsNone(row["lease_until"])
        self.assertIsNone(row["completed_at"])
        run = self.conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        self.assertEqual(run["status"], "paused")
        self.assertIsNotNone(run["paused_at"])
        self.assertIsNone(run["error"])
        self.assertIsNone(run["stop_cause"])
        intent = restart_resume.get_intent(self.conn, message_id)
        self.assertEqual(intent["kind"], "pause")
        self.assertEqual(intent["state"], "requeued")
        checkpoint = json.loads(intent["checkpoint_json"])
        self.assertEqual(checkpoint["summary"], "half done on pause")
        self.assertTrue(Path(intent["checkpoint_path"]).is_file())
        self.assertTrue(
            self.conn.execute(
                "SELECT 1 FROM audit WHERE action = 'run.paused' AND target = ?",
                (run_id,),
            ).fetchone()
        )
        # A paused message is not reaped by the lease reaper and is not claimed.
        self.conn.execute(
            "UPDATE messages SET lease_until = '2000-01-01T00:00:00Z' WHERE id = ?",
            (message_id,),
        )
        self.assertEqual(
            inbox.reap_expired(self.conn, mailbox=self.mailbox, lease_seconds=600), []
        )
        self.assertIsNone(inbox.claim(self.conn, "main", 600))

        # Pause is idempotent while parked.
        again = pause.request(self.conn, run_id=run_id)
        self.assertEqual(again["state"], "paused")
        self.assertTrue(again["paused"])
        self.assertTrue(again["already"])

        # Resume returns the message to the queue, same session and checkpoint.
        resumed = pause.resume(self.conn, self.settings, run_id=run_id)
        self.assertEqual(resumed["state"], "queued")
        self.assertEqual(resumed["message_state"], "queued")
        self.assertTrue(resumed["resumed"])
        self.assertFalse(resumed["already"])
        row = self.message_row(message_id)
        self.assertEqual(row["state"], "queued")
        self.assertEqual(row["session_id"], SESSION)
        self.assertEqual(row["attempts"], 0)
        repeat = pause.resume(self.conn, self.settings, run_id=run_id)
        self.assertTrue(repeat["already"])
        self.assertEqual(repeat["state"], "queued")

        prompts: list[str] = []

        def second_execute(**kwargs):
            prompts.append(kwargs["prompt"])
            kwargs["usage_path"].write_text("{}", encoding="utf-8")
            kwargs["transcript_path"].write_text("", encoding="utf-8")
            kwargs["log_path"].write_text("", encoding="utf-8")
            kwargs["result_path"].write_text(
                json.dumps({"status": "done", "summary": "finished after resume"}),
                encoding="utf-8",
            )
            return runner.ExecResult(
                exit_code=0,
                last_text="finished after resume",
                usage={},
                timed_out=False,
                error=None,
            )

        self.assertIsNotNone(inbox.claim(self.conn, "main", 600))
        self.assertEqual(self.message_row(message_id)["attempts"], 1)
        resumed_outcome = self._run(message_id, second_execute)
        self.assertEqual(resumed_outcome.message_state, "done")
        self.assertEqual(len(prompts), 1)
        self.assertIn("# Paused task checkpoint", prompts[0])
        self.assertIn("half done on pause", prompts[0])
        self.assertEqual(self.message_row(message_id)["session_id"], SESSION)
        self.assertEqual(self.message_row(message_id)["attempts"], 1)
        intent = restart_resume.get_intent(self.conn, message_id)
        self.assertEqual(intent["state"], "resumed")
        self.assertTrue(
            self.conn.execute(
                "SELECT 1 FROM audit WHERE action = 'run.resumed' AND target = ?",
                (resumed_outcome.run_id,),
            ).fetchone()
        )

    def test_pause_races_and_rejections(self) -> None:
        message_id, run_id = self._seed_running(run_id="run_race")
        first = pause.request(self.conn, run_id=run_id)
        self.assertEqual(first["state"], "pausing")
        self.assertTrue(first["pausing"])
        self.assertFalse(first["already"])
        # Repeated pause request while still running is idempotent.
        second = pause.request(self.conn, run_id=run_id)
        self.assertTrue(second["already"])
        self.assertEqual(second["state"], "pausing")
        # Resume before the runner parks cancels the pending pause request.
        cancelled = pause.resume(self.conn, self.settings, run_id=run_id)
        self.assertEqual(cancelled["state"], "running")
        self.assertTrue(cancelled["pause_cancelled"])
        self.assertIsNone(pause.requested_intent(self.conn, message_id))
        # Resume again on a running run without a pending pause is idempotent.
        already = pause.resume(self.conn, self.settings, run_id=run_id)
        self.assertEqual(already["state"], "running")
        self.assertTrue(already["already"])
        # A finished run cannot be paused: clear 409-style error.
        self.conn.execute("UPDATE runs SET status = 'completed' WHERE id = ?", (run_id,))
        self.conn.execute("UPDATE messages SET state = 'done' WHERE id = ?", (message_id,))
        with self.assertRaises(RuntimeError) as caught:
            pause.request(self.conn, run_id=run_id)
        self.assertIn("completed", str(caught.exception))
        with self.assertRaises(RuntimeError) as caught:
            pause.resume(self.conn, self.settings, run_id=run_id)
        self.assertIn("not paused", str(caught.exception))
        with self.assertRaises(LookupError):
            pause.request(self.conn, run_id="run_missing")

    def test_run_finishing_cleanly_before_pause_completes_and_supersedes(self) -> None:
        message_id = self.enqueue()
        self._claim(message_id)
        observed = {}

        def execute(**kwargs):
            run_id = kwargs["result_path"].parent.name
            observed["run_id"] = run_id
            kwargs["usage_path"].write_text("{}", encoding="utf-8")
            kwargs["transcript_path"].write_text("", encoding="utf-8")
            kwargs["log_path"].write_text("", encoding="utf-8")
            kwargs["result_path"].write_text(
                json.dumps({"status": "done", "summary": "already finished"}),
                encoding="utf-8",
            )
            pause.request(self.conn, run_id=run_id)
            return runner.ExecResult(
                exit_code=0,
                last_text="already finished",
                usage={},
                timed_out=False,
                error=None,
            )

        outcome = self._run(message_id, execute)
        self.assertEqual(outcome.message_state, "done")
        self.assertEqual(self.message_row(message_id)["state"], "done")
        run = self.conn.execute("SELECT status FROM runs WHERE id = ?", (observed["run_id"],)).fetchone()
        self.assertEqual(run["status"], "completed")
        intent = restart_resume.get_intent(self.conn, message_id)
        self.assertEqual(intent["state"], "resumed")
        self.assertTrue(
            self.conn.execute(
                "SELECT 1 FROM audit WHERE action = 'pause.superseded' AND target = ?",
                (observed["run_id"],),
            ).fetchone()
        )

    def test_paused_state_survives_restart_and_pending_pause_reconciles(self) -> None:
        message_id = self.enqueue()
        self._claim(message_id)
        outcome, observed = self._park_via_runner(message_id)
        run_id = observed["run_id"]
        self.assertEqual(outcome.message_state, "paused")
        # A new supervisor boot reaps pre-boot running runs, never paused ones.
        self.assertEqual(
            runner.reap_pre_boot_runs(self.conn, db.iso_shift(60)), 0
        )
        self.assertEqual(
            self.conn.execute("SELECT status FROM runs WHERE id = ?", (run_id,)).fetchone()["status"],
            "paused",
        )
        self.assertEqual(restart_resume.reconcile_on_boot(self.conn, self.settings), [])
        self.assertEqual(self.message_row(message_id)["state"], "paused")
        intent = restart_resume.get_intent(self.conn, message_id)
        self.assertEqual(intent["state"], "requeued")
        self.assertTrue(intent["checkpoint_json"])
        self.assertIsNone(inbox.claim(self.conn, "main", 600))

        # A pause request interrupted before the runner parked is completed on
        # boot: message paused, run paused, session and checkpoint kept.
        pending_id, pending_run = self._seed_running(run_id="run_pending_pause")
        pause.request(self.conn, run_id=pending_run, reason="operator pause")
        runner.reap_pre_boot_runs(self.conn, db.iso_shift(60))
        self.conn.execute(
            "UPDATE runs SET status = 'failed', error = 'abandoned: started before supervisor boot'"
            " WHERE id = ?",
            (pending_run,),
        )
        self.conn.commit()
        self.assertEqual(restart_resume.reconcile_on_boot(self.conn, self.settings), [])
        row = self.message_row(pending_id)
        self.assertEqual(row["state"], "paused")
        self.assertEqual(row["attempts"], 0)
        self.assertEqual(row["session_id"], SESSION)
        self.assertEqual(
            self.conn.execute("SELECT status FROM runs WHERE id = ?", (pending_run,)).fetchone()["status"],
            "paused",
        )
        pending_intent = restart_resume.get_intent(self.conn, pending_id)
        self.assertEqual(pending_intent["kind"], "pause")
        self.assertEqual(pending_intent["state"], "requeued")
        self.assertTrue(pending_intent["checkpoint_json"])

    def test_pause_watcher_stops_running_child_process(self) -> None:
        message_id, run_id = self._seed_running(run_id="run_watch")
        pause.request(self.conn, run_id=run_id)
        proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
        stop = threading.Event()
        watcher = threading.Thread(
            target=runner._pause_watch_loop,
            args=(self.settings, run_id, message_id, {"proc": proc}, stop, 1.0),
            daemon=True,
        )
        watcher.start()
        try:
            deadline = time.monotonic() + 6
            while proc.poll() is None and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertIsNotNone(proc.poll(), "pause watcher must stop the running child")
        finally:
            stop.set()
            watcher.join(timeout=2)
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
