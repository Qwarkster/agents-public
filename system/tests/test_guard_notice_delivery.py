"""Guard notices in job mode: trace-only warnings, and the prompt delivers.

A job-mode child gets its prompt on stdin and the runner closes the pipe, so a
mid-run ``session.warning`` for the turn budget or the loop guard never reaches
the model. These tests pin both halves of that contract:

* the trace marks each such warning ``delivery="trace_only"`` (the ACP path is
  the only one that can inject, and it marks rows ``steer``), so triage never
  reads "warned" as "told";
* the start-of-run prompt is the only notice a job-mode run receives, and it is
  written verbatim to the child's stdin (see also ``test_prompt_limits``).

Offline: a fake child records the prompt it received and writes the event
stream, so no model call is made.

Run with:
    python3 -m unittest system.tests.test_guard_notice_delivery -v
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import db, inbox, prompts, runner  # noqa: E402
from agentsctl.config import AgentConfig, Org, Settings  # noqa: E402
from agentsctl.models import Envelope  # noqa: E402


def _script(root: Path, name: str, events: list[dict], prompt_out: Path) -> Path:
    path = root / name
    path.write_text(
        "import json, sys, time\n"
        f"prompt_out = {str(prompt_out)!r}\n"
        "received = sys.stdin.read()\n"
        "open(prompt_out, 'w', encoding='utf-8').write(received)\n"
        f"events = {json.dumps(events)}\n"
        "for event in events:\n"
        "    print(json.dumps(event), flush=True)\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    return path


def _turn(turn_id: int) -> dict:
    return {"type": "assistant.turn_start", "data": {"turnId": str(turn_id)}}


def _repeat(command: str) -> dict:
    return {
        "type": "tool.execution_start",
        "data": {"toolName": "bash", "toolCallId": "c1", "arguments": {"command": command}},
    }


class JobGuardNoticeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        config = self.home / "system" / "config"
        config.mkdir(parents=True)
        (config / "org.json").write_text(
            json.dumps({"stop_policy": {"turn_budget": 4, "notice_in_prompt": True}}),
            encoding="utf-8",
        )
        self.settings = Settings(
            home=self.home, file_env={}, env={"AGENTS_MAX_REPEAT_CALLS": "2"}
        )
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        self.out_dir = self.home / "runtime" / "out" / "run_job"
        self.out_dir.mkdir(parents=True)
        self.result_path = self.out_dir / "result.json"
        self.agent = AgentConfig(name="ops", role="Org infrastructure engineer")
        mailbox = inbox.Mailbox(self.settings.mail_dir)
        message_id = inbox.enqueue(
            self.conn,
            Envelope.from_dict(
                {
                    "to": "ops",
                    "from": "main",
                    "type": "task",
                    "subject": "guard notices",
                    "body": "Run the task.",
                }
            ),
            mailbox,
            ["ops"],
        )
        self.message = {
            "id": message_id,
            "root_id": "root_job",
            "reply_to": None,
            "sender": "main@example.com",
            "type": "task",
            "priority": 1,
            "subject": "guard notices",
            "body": "Run the task.",
            "refs_json": "{}",
        }

    def _prompt(self) -> str:
        return prompts.build_prompt(
            agent=self.agent,
            project=None,
            message=self.message,
            org=Org(
                agents={self.agent.name: self.agent},
                projects={},
                schedules=[],
                defaults={},
                source=self.home / "system" / "config" / "org.json",
                prompt={},
            ),
            home=self.home,
            result_path=self.result_path,
            cwd=self.home,
            settings=self.settings,
        )

    def _run(self, events: list[dict], prompt: str = "hi") -> tuple[list[dict], str]:
        prompt_out = self.home / "received-prompt.txt"
        script = _script(self.home, "fake_copilot.py", events, prompt_out)
        log_path = self.home / "job.log"
        log_path.write_text("", encoding="utf-8")
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, project, mode, status, transcript_path, started_at)"
            " VALUES ('run_job', ?, 'ops', NULL, 'job', 'running', ?, ?)",
            (self.message["id"], str(self.home / "job.jsonl"), db.iso()),
        )
        runner._execute_job(
            conn=self.conn,
            settings=self.settings,
            argv=[sys.executable, str(script)],
            prompt=prompt,
            cwd=self.home,
            env={"PATH": "/usr/bin:/bin"},
            log_path=log_path,
            transcript_path=self.home / "job.jsonl",
            usage_path=self.home / "job-usage.json",
            run_id="run_job",
            message=self.message,
            timeout=30,
            on_start=None,
            result_path=self.result_path,
            agent=self.agent,
        )
        rows = self.conn.execute(
            "SELECT payload FROM events WHERE run_id = 'run_job'"
            " AND type = 'session.warning' ORDER BY seq"
        ).fetchall()
        warnings = []
        for row in rows:
            data = json.loads(row["payload"]).get("data")
            if isinstance(data, dict) and ("turn_budget" in data or "loop_guard" in data):
                warnings.append(data)
        return warnings, prompt_out.read_text(encoding="utf-8")

    def test_turn_budget_warning_is_trace_only_and_prompt_is_delivered(self) -> None:
        prompt = self._prompt()
        warnings, received = self._run([_turn(i) for i in range(1, 7)], prompt=prompt)

        # The only notice the run can see is the prompt, and it arrived intact.
        self.assertEqual(received, prompt)
        self.assertIn("# Limits", received)
        self.assertIn("at most 4 model turns", received)

        self.assertEqual([w["turn_budget"]["limit"] for w in warnings], [4, 4])
        for warning in warnings:
            self.assertEqual(warning["delivery"], "trace_only")
        result = json.loads(self.result_path.read_text(encoding="utf-8"))
        self.assertEqual(result["stop_cause"], "turn_budget")

    def test_loop_guard_warning_is_trace_only(self) -> None:
        warnings, _ = self._run([_repeat("grep -n x file") for _ in range(3)])

        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0]["delivery"], "trace_only")
        self.assertEqual(warnings[0]["loop_guard"]["action"], "warn")
        # The recorded warning must not claim a notice was delivered: nothing
        # reaches a job-mode child after its prompt, so triage has to read this
        # row as "warned", not "told".
        self.assertNotIn("notice sent", warnings[0]["loop_guard"]["message"])
        self.assertIn("hand off", warnings[0]["loop_guard"]["message"])
        result = json.loads(self.result_path.read_text(encoding="utf-8"))
        self.assertEqual(result["stop_cause"], "loop_guard")
        guard = json.loads((self.out_dir / "loop-guard.json").read_text(encoding="utf-8"))
        self.assertEqual(guard["action"], "handoff")

    def test_steer_rows_are_named_as_delivered(self) -> None:
        event = runner._notice_event(
            "loop_guard", "notice", {"action": "warn"}, delivery="steer"
        )
        self.assertEqual(event["type"], "session.warning")
        self.assertEqual(event["data"]["delivery"], "steer")
        self.assertEqual(event["data"]["loop_guard"], {"action": "warn"})


if __name__ == "__main__":
    unittest.main()
