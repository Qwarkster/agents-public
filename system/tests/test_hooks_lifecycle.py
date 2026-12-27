"""Lifecycle hooks wired in P7: ``message.start`` and ``tool.fail``.

Both hooks are local-only, timeout-bounded subprocesses that append one JSONL
row per event. They exit 0 on every failure so a hook can never break a run.

Run with:  python3 -m unittest system.tests.test_hooks_lifecycle -v
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from unittest import mock  # noqa: E402

from agentsctl import db, inbox, runner, trace  # noqa: E402
from agentsctl.config import AgentConfig, Org, Settings  # noqa: E402
from agentsctl.models import Envelope  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
RUN_START = ROOT / "system" / "hooks" / "run-start.py"
TOOL_FAIL = ROOT / "system" / "hooks" / "tool-fail.py"


def _run_hook(script: Path, payload: dict, home: Path, out: Path) -> subprocess.CompletedProcess:
    env = dict(os.environ, AGENTS_HOME=str(home), AGENTS_HOOK_DIR=str(out), PYTHONPATH="")
    return subprocess.run(
        [sys.executable, str(script)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )


def _rows(out: Path) -> list[dict]:
    rows: list[dict] = []
    for path in sorted(out.glob("*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            rows.append(json.loads(line))
    return rows


class RunStartHookTests(unittest.TestCase):
    def test_writes_one_row_with_budget_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home, out = Path(tmp) / "home", Path(tmp) / "out"
            config = home / "system" / "config"
            config.mkdir(parents=True)
            (config / "org.json").write_text(
                json.dumps(
                    {
                        "schedules": [
                            {
                                "id": "sched_tick",
                                "guard": "./agentsctl metrics budget --schedule sched_tick "
                                "--max-tokens 1000 --days 7",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            (home / "runtime" / "db").mkdir(parents=True)
            conn = db.connect(home / "runtime" / "db" / "agents.sqlite")
            db.init_db(conn)
            conn.execute(
                "INSERT INTO schedules(id, agent, spec_json, enabled, updated_at)"
                " VALUES ('sched_tick', 'main', '{}', 1, '2026-11-29T00:00:00Z')"
            )
            conn.commit()
            conn.close()

            proc = _run_hook(
                RUN_START,
                {
                    "agent": "main",
                    "project": "agents",
                    "mode": "acp",
                    "run_id": "run_x",
                    "message_id": "msg_x",
                    "root_id": "msg_x",
                    "schedule_id": "sched_tick",
                    "credit_cap": 700,
                    "lease_seconds": 5400,
                },
                home,
                out,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            rows = _rows(out)
            self.assertEqual(len(rows), 1)
            row = rows[0]
            self.assertEqual(row["event"], "run.start")
            self.assertEqual(row["agent"], "main")
            self.assertEqual(row["credit_cap"], 700)
            self.assertEqual(row["lease_seconds"], 5400)
            self.assertEqual(row["run_id"], "run_x")
            self.assertEqual(row["schedule_headroom"]["schedule"], "sched_tick")
            self.assertEqual(row["schedule_headroom"]["cap"], 1000)
            self.assertEqual(row["schedule_headroom"]["remaining"], 1000)
            self.assertIn("headroom=", proc.stdout)

    def test_schedule_store_headroom(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home, out = Path(tmp) / "home", Path(tmp) / "out"
            config = home / "system" / "config"
            config.mkdir(parents=True)
            (config / "org.json").write_text(
                json.dumps({"schedules": []}), encoding="utf-8"
            )
            (config / "schedules.json").write_text(
                json.dumps(
                    [
                        {
                            "id": "sched_tick",
                            "guard": "./agentsctl metrics budget --schedule sched_tick "
                            "--max-tokens 1000 --days 7",
                        }
                    ]
                ),
                encoding="utf-8",
            )
            (home / "runtime" / "db").mkdir(parents=True)
            conn = db.connect(home / "runtime" / "db" / "agents.sqlite")
            db.init_db(conn)
            conn.execute(
                "INSERT INTO schedules(id, agent, spec_json, enabled, updated_at)"
                " VALUES ('sched_tick', 'main', '{}', 1, '2026-11-29T00:00:00Z')"
            )
            conn.commit()
            conn.close()
            proc = _run_hook(
                RUN_START,
                {"agent": "main", "run_id": "run_s", "schedule_id": "sched_tick"},
                home,
                out,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            row = _rows(out)[0]
            self.assertEqual(row["schedule_headroom"]["schedule"], "sched_tick")
            self.assertEqual(row["schedule_headroom"]["cap"], 1000)
            self.assertEqual(row["schedule_headroom"]["remaining"], 1000)

    def test_unscheduled_run_records_no_headroom(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home, out = Path(tmp) / "home", Path(tmp) / "out"
            home.mkdir()
            proc = _run_hook(RUN_START, {"agent": "ops", "run_id": "run_y"}, home, out)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            row = _rows(out)[0]
            self.assertIsNone(row["schedule_headroom"])

    def test_bad_stdin_never_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, AGENTS_HOOK_DIR=str(Path(tmp) / "out"))
            proc = subprocess.run(
                [sys.executable, str(RUN_START)],
                input="not json",
                capture_output=True,
                text=True,
                timeout=60,
                env=env,
            )
            self.assertEqual(proc.returncode, 0)


class ToolFailHookTests(unittest.TestCase):
    def test_writes_the_classified_row(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out"
            proc = _run_hook(
                TOOL_FAIL,
                {
                    "agent": "implementer",
                    "run_id": "run_z",
                    "message_id": "msg_z",
                    "tool": "bash",
                    "call_id": "call_1",
                    "error_class": "exit_code",
                    "attempt": 2,
                    "error_digest": "abc123",
                    "error_bytes": 42,
                },
                Path(tmp),
                out,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            rows = _rows(out)
            self.assertEqual(len(rows), 1)
            row = rows[0]
            self.assertEqual(row["event"], "tool.fail")
            self.assertEqual(row["error_class"], "exit_code")
            self.assertEqual(row["attempt"], 2)
            self.assertEqual(row["tool"], "bash")
            self.assertNotIn("error_message", row)
            self.assertIn("class=exit_code", proc.stdout)

    def test_default_dir_follows_agents_home(self) -> None:
        # Both hooks resolve their runtime dir the same way: AGENTS_HOME wins
        # over the code checkout, so an override never splits their rows.
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            env = dict(os.environ, AGENTS_HOME=str(home), PYTHONPATH="")
            env.pop("AGENTS_HOOK_DIR", None)
            for script, payload in (
                (RUN_START, {"agent": "ops", "run_id": "run_home"}),
                (TOOL_FAIL, {"agent": "ops", "run_id": "run_home", "tool": "bash"}),
            ):
                proc = subprocess.run(
                    [sys.executable, str(script)],
                    input=json.dumps(payload),
                    capture_output=True,
                    text=True,
                    timeout=60,
                    env=env,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
            rows = _rows(home / "runtime" / "hooks")
            self.assertEqual([row["event"] for row in rows], ["run.start", "tool.fail"])

    def test_bad_stdin_never_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, AGENTS_HOOK_DIR=str(Path(tmp) / "out"))
            proc = subprocess.run(
                [sys.executable, str(TOOL_FAIL)],
                input="{",
                capture_output=True,
                text=True,
                timeout=60,
                env=env,
            )
            self.assertEqual(proc.returncode, 0)


class WiringTests(unittest.TestCase):
    """Both events are wired in org.json and the runner fires them."""

    def test_org_config_wires_the_new_hooks(self) -> None:
        data = json.loads((ROOT / "system" / "config" / "org.json").read_text(encoding="utf-8"))
        hooks = data["hooks"]
        self.assertIn("python3 system/hooks/run-start.py", hooks["message.start"])
        self.assertIn("python3 system/hooks/tool-fail.py", hooks["tool.fail"])

    def test_runner_payloads_carry_run_context(self) -> None:
        source = (ROOT / "system" / "agentsctl" / "runner.py").read_text(encoding="utf-8")
        self.assertIn('"credit_cap": _credit_limit(agent, project, settings)', source)
        self.assertIn('"lease_seconds": settings.lease_seconds', source)
        # tool.fail rows must be attributable to a run and message.
        self.assertEqual(source.count('"run_id": run_id, "message_id": message["id"]'), 3)


def _compact_history_events(turns: int = 20) -> list[dict]:
    payload = "tool output line\n" * 400
    events: list[dict] = [
        {"type": "user.message", "data": {"content": "first user message"}}
    ]
    for turn in range(turns):
        events.append(
            {"type": "assistant.message", "data": {"content": f"turn {turn} reply"}}
        )
        events.append(
            {
                "type": "tool.execution_start",
                "data": {"toolCallId": f"c{turn}", "toolName": "bash"},
            }
        )
        events.append(
            {
                "type": "tool.execution_complete",
                "data": {"toolCallId": f"c{turn}", "result": {"content": payload}},
            }
        )
    return events


class CompactPostLifecycleTests(unittest.TestCase):
    """SI-219: compact.post runs after replay compaction and audits counters."""

    def test_compact_post_runs_after_compaction_and_lands_in_trace_and_audit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            settings = Settings(home=home, file_env={}, env={})
            settings.ensure_dirs()
            conn = db.connect(settings.db_path)
            db.init_db(conn)
            self.addCleanup(conn.close)
            mailbox = inbox.Mailbox(settings.mail_dir)
            agent = AgentConfig(name="main", role="Chief of Staff")
            capture = home / "compact.post.jsonl"
            script = home / "compact_post.py"
            script.write_text(
                "import sys\n"
                "data = sys.stdin.read()\n"
                f"open({str(capture)!r}, 'a', encoding='utf-8').write(data + '\\n')\n"
                "print('# Prior turns (compacted)\\n- hook override must be ignored')\n",
                encoding="utf-8",
            )
            org = Org(
                agents={"main": agent},
                projects={},
                schedules=[],
                defaults={},
                source=home / "org.json",
                hooks={"compact.post": [f"{sys.executable} {script}"]},
            )
            message_id = inbox.enqueue(
                conn,
                Envelope.from_dict(
                    {"to": "main", "from": "human", "type": "task", "subject": "s", "body": "b"}
                ),
                mailbox,
                ["main"],
            )
            inbox.claim(conn, "main", 600)
            prior_run = "run_si219_prior"
            conn.execute(
                "INSERT INTO runs(id, message_id, agent, started_at) VALUES (?, ?, 'main', ?)",
                (prior_run, message_id, "2026-12-10T00:00:00Z"),
            )
            for seq, event in enumerate(_compact_history_events(), start=1):
                conn.execute(
                    "INSERT INTO events(run_id, seq, ts, type, payload) VALUES (?, ?, ?, ?, ?)",
                    (
                        prior_run,
                        seq,
                        "2026-12-10T00:00:00Z",
                        event["type"],
                        json.dumps(event),
                    ),
                )
            conn.commit()
            message = conn.execute(
                "SELECT * FROM messages WHERE id = ?", (message_id,)
            ).fetchone()
            prompts: list[str] = []

            def fake_execute(**kwargs):
                prompts.append(kwargs["prompt"])
                kwargs["usage_path"].write_text("{}", encoding="utf-8")
                kwargs["transcript_path"].write_text("", encoding="utf-8")
                kwargs["log_path"].write_text("", encoding="utf-8")
                kwargs["result_path"].write_text(
                    json.dumps(
                        {"status": "done", "summary": "ok", "artifacts": [], "questions": [], "next_actions": [], "memories": []}
                    ),
                    encoding="utf-8",
                )
                return runner.ExecResult(
                    exit_code=0, last_text="", usage={}, timed_out=False, error=None
                )

            with mock.patch.object(
                runner, "preflight_cli_binary", return_value="/bin/true"
            ), mock.patch.object(
                runner, "_execute_job", side_effect=fake_execute
            ), mock.patch.object(runner, "_journal"), mock.patch.object(
                runner, "_persist_memories"
            ), mock.patch.object(runner, "_enqueue_actions"), mock.patch.object(
                runner, "_queue_email"
            ):
                outcome = runner.run_message(
                    conn=conn, settings=settings, org=org, message=message, mailbox=mailbox
                )

            self.assertEqual(outcome.status, "done")
            self.assertEqual(len(prompts), 1)
            self.assertIn("# Prior turns (compacted)", prompts[0])
            self.assertIn("[tool result elided: bash call c0,", prompts[0])
            self.assertNotIn("hook override must be ignored", prompts[0])

            payloads = [
                json.loads(line)
                for line in capture.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(1, len(payloads))
            payload = payloads[0]
            self.assertEqual("compact.post", payload["event"])
            self.assertEqual("main", payload["agent"])
            self.assertEqual(message_id, payload["message_id"])
            self.assertEqual(20, payload["turns"])
            self.assertEqual(10, payload["keep_turns"])
            self.assertEqual(10, payload["turns_compacted"])
            self.assertGreater(payload["before_bytes"], payload["after_bytes"])

            audit = conn.execute(
                "SELECT action, detail_json FROM audit WHERE target = ?"
                " AND action = 'hook.compact.post'",
                (outcome.run_id,),
            ).fetchone()
            self.assertIsNotNone(audit)
            detail = json.loads(audit["detail_json"])
            self.assertEqual(payload["before_bytes"], detail["before_bytes"])
            self.assertEqual(payload["after_bytes"], detail["after_bytes"])
            self.assertEqual(20, detail["turns"])
            self.assertEqual(10, detail["keep_turns"])
            self.assertEqual(10, detail["turns_compacted"])

            entries = trace.read_trace(settings.runtime_dir, outcome.run_id)
            hook_entries = [
                e for e in entries if e.get("step") == "hook.compact.post"
            ]
            self.assertEqual(1, len(hook_entries))
            entry = hook_entries[0]
            self.assertEqual("ok", entry["status"])
            self.assertEqual(payload["before_bytes"], entry["before_bytes"])
            self.assertEqual(payload["after_bytes"], entry["after_bytes"])
            self.assertEqual(20, entry["turns"])
            self.assertEqual(10, entry["keep_turns"])
            self.assertEqual(10, entry["turns_compacted"])


class RunStartBlockTests(unittest.TestCase):
    """SI-218: an exit-0 ``message.start`` block cancels before spawn."""

    def test_block_decision_cancels_with_reason_and_audit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            settings = Settings(home=home, file_env={}, env={})
            settings.ensure_dirs()
            conn = db.connect(settings.db_path)
            db.init_db(conn)
            self.addCleanup(conn.close)
            mailbox = inbox.Mailbox(settings.mail_dir)
            script = home / "block.py"
            script.write_text(
                "import json, sys\n"
                "sys.stdin.read()\n"
                "print(json.dumps({'decision': 'block', 'reason': 'malformed task'}))\n",
                encoding="utf-8",
            )
            org = Org(
                agents={"main": AgentConfig(name="main", role="Chief of Staff")},
                projects={},
                schedules=[],
                defaults={},
                source=home / "org.json",
                hooks={"message.start": [f"{sys.executable} {script}"]},
            )
            message_id = inbox.enqueue(
                conn,
                Envelope.from_dict(
                    {"to": "main", "from": "human", "type": "task", "subject": "s", "body": "b"}
                ),
                mailbox,
                ["main"],
            )
            inbox.claim(conn, "main", 600)
            message = conn.execute(
                "SELECT * FROM messages WHERE id = ?", (message_id,)
            ).fetchone()
            spawned: list[str] = []

            def fake_execute(**kwargs):
                spawned.append(kwargs["prompt"])
                raise AssertionError("blocked run must not spawn")

            with mock.patch.object(
                runner, "preflight_cli_binary", return_value="/bin/true"
            ), mock.patch.object(
                runner, "_execute_job", side_effect=fake_execute
            ), mock.patch.object(runner, "_journal"), mock.patch.object(
                runner, "_persist_memories"
            ), mock.patch.object(runner, "_enqueue_actions"), mock.patch.object(
                runner, "_queue_email"
            ):
                outcome = runner.run_message(
                    conn=conn, settings=settings, org=org, message=message, mailbox=mailbox
                )
            self.assertEqual(outcome.message_state, "cancelled")
            self.assertEqual(spawned, [])
            row = conn.execute(
                "SELECT state, cancel_reason FROM messages WHERE id = ?", (message_id,)
            ).fetchone()
            self.assertEqual(row["state"], "cancelled")
            self.assertEqual(row["cancel_reason"], "malformed task")
            audit = conn.execute(
                "SELECT detail_json FROM audit WHERE action = 'run.message_start_blocked'"
            ).fetchone()
            self.assertIsNotNone(audit)
            self.assertIn("malformed task", audit["detail_json"])
            entries = trace.read_trace(settings.runtime_dir, outcome.run_id)
            self.assertEqual(
                [e for e in entries if e.get("step") == "prompt.assembled"], []
            )


if __name__ == "__main__":
    unittest.main()
