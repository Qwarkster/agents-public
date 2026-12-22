"""SI-212: ``disable-model-invocation`` hides a skill until explicitly invoked.

A SKILL.md with top-level ``disable-model-invocation: true`` is absent from the
prompt index and ignored by keyword/command/path trigger matching. An explicit
``/skill-name`` in the task body or a ``skill`` tool call still loads the body
once, and the trace records the load source. A skill without the flag keeps the
current index and trigger output byte-for-byte.

Offline: no network, no model call.

Run with:
    python3 -m unittest system.tests.test_skill_manual_invocation -v
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from system.agentsctl import db, prompts, runner, trace  # noqa: E402
from system.agentsctl.config import AgentConfig, Org, Settings  # noqa: E402

HEADING = "# Agent skills (index)"


def _start(call_id: str, name: str, *, tool: str = "skill") -> dict:
    return {
        "type": "tool.execution_start",
        "data": {
            "toolCallId": call_id,
            "toolName": tool,
            "arguments": {"skill": name},
        },
    }


def _complete(call_id: str, *, success: bool = True) -> dict:
    return {
        "type": "tool.execution_complete",
        "data": {"toolCallId": call_id, "success": success},
    }


class ManualSkillPromptTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="si-212-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.home = self.root / "home"
        self.home.mkdir()
        self.agent = AgentConfig(name="ops", role="Org infrastructure engineer")
        self.profile = self.home / "agents" / "ops"
        self.skills = self.profile / ".github" / "skills"
        self.message = {
            "id": "msg_si212",
            "root_id": "root_si212",
            "reply_to": None,
            "sender": "main@example.com",
            "type": "task",
            "priority": 1,
            "subject": "do the task",
            "body": "Do it.",
            "refs_json": "{}",
        }

    def build(self, message=None, history=None) -> tuple[str, dict]:
        meta: dict = {}
        prompt = prompts.build_prompt(
            agent=self.agent,
            project=None,
            message=message or self.message,
            org=Org(
                agents={self.agent.name: self.agent},
                projects={},
                schedules=[],
                defaults={},
                source=self.root / "org.json",
                prompt={},
            ),
            home=self.home,
            result_path=self.home / "runtime" / "out" / "run_si212" / "result.json",
            cwd=self.home,
            meta=meta,
            history=history,
        )
        return prompt, meta

    def write_skill(self, name: str, frontmatter: str, body: str | None = None) -> Path:
        path = self.skills / name / "SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"---\nname: {name}\ndescription: Use when {name} applies.\n"
            f"{frontmatter}---\n{body or name.upper() + ' BODY'}\n",
            encoding="utf-8",
        )
        return path

    def manual_skill(self, name: str = "fix-issue", *extra: str) -> Path:
        return self.write_skill(
            name,
            "disable-model-invocation: true\n" + "".join(extra),
            f"{name.upper().replace('-', '_')} BODY",
        )

    def test_manual_only_skill_is_absent_from_index_and_keyword_trigger(self) -> None:
        self.manual_skill(
            "fix-issue",
            "triggers:\n  keywords: [fix-issue]\n",
        )
        self.write_skill("normal", "")

        message = {
            **self.message,
            "subject": "fix-issue task",
            "body": "Please fix-issue this bug.",
        }
        prompt, meta = self.build(message)

        self.assertIn("- `normal` — Use when normal applies.", prompt)
        self.assertNotIn("- `fix-issue`", prompt)
        self.assertNotIn(prompts.SKILL_TRIGGER_HEADING, prompt)
        self.assertNotIn("FIX_ISSUE BODY", prompt)
        self.assertEqual(1, meta["skills_index_items"])
        self.assertEqual(0, meta["triggered_skill_items"])

    def test_explicit_slash_in_body_injects_body_once_with_explicit_source(self) -> None:
        self.manual_skill(
            "fix-issue",
            "triggers:\n  keywords: [fix-issue]\n",
        )
        message = {
            **self.message,
            "subject": "work the ticket",
            "body": "/fix-issue 123",
        }

        prompt, meta = self.build(message)

        self.assertEqual(1, prompt.count("FIX_ISSUE BODY"))
        self.assertIn("(trigger: explicit `/fix-issue`)", prompt)
        self.assertEqual(1, meta["triggered_skill_items"])
        self.assertEqual("fix-issue", meta["skill_triggers"][0]["skill"])
        self.assertEqual("explicit", meta["skill_triggers"][0]["trigger_kind"])
        self.assertEqual("explicit", meta["skill_triggers"][0]["source"])
        self.assertEqual(["fix-issue"], meta["triggered_skills"])

        # Replayed history already carrying the body suppresses a second copy.
        history = [
            {
                "type": "assistant.message",
                "data": {
                    "content": "## `fix-issue` (trigger: explicit `/fix-issue`)\n"
                    "FIX_ISSUE BODY"
                },
            }
        ]
        later, later_meta = self.build(message, history=history)
        self.assertEqual(1, later.count("FIX_ISSUE BODY"))
        self.assertEqual(0, later_meta["triggered_skill_items"])

    def test_manual_only_skill_path_trigger_does_not_auto_load(self) -> None:
        self.manual_skill(
            "edit-python",
            "paths:\n  - \"src/**/*.py\"\n",
        )
        tracker = prompts.SkillBodyLoads(
            self.profile, self.home, 4000, cwd=self.home
        )
        event = {
            "type": "tool.execution_start",
            "data": {
                "toolCallId": "c1",
                "toolName": "view",
                "arguments": {"path": "src/app.py"},
            },
        }

        self.assertEqual([], tracker.observe_trigger(event, {}))
        self.assertEqual(0, tracker.summary()["triggered_loads"])

    def test_skill_tool_still_loads_manual_only_body_once(self) -> None:
        self.manual_skill("fix-issue")
        tracker = prompts.SkillBodyLoads(self.profile, self.home, 4000)
        tracker.observe_start(_start("c1", "fix-issue"), {})
        outcome = tracker.observe_complete(_complete("c1"), {})

        self.assertIsNotNone(outcome)
        self.assertEqual("fix-issue", outcome["load"]["skill"])
        self.assertEqual("explicit", outcome["load"]["source"])
        summary = tracker.summary()
        self.assertEqual(1, summary["loads"])
        self.assertEqual(["fix-issue"], summary["skills"])

    def test_default_absent_flag_keeps_current_index_and_trigger_output(self) -> None:
        self.write_skill(
            "normal",
            "triggers:\n  keywords: [fix-issue]\n",
        )
        self.write_skill("quiet", "")
        message = {
            **self.message,
            "subject": "fix-issue task",
            "body": "Please fix-issue this bug.",
        }

        prompt, meta = self.build(message)

        self.assertIn("- `normal` — Use when normal applies.", prompt)
        self.assertIn("- `quiet` — Use when quiet applies.", prompt)
        self.assertEqual(1, prompt.count("NORMAL BODY"))
        self.assertEqual(1, meta["triggered_skill_items"])
        self.assertEqual("keyword", meta["skill_triggers"][0]["trigger_kind"])
        self.assertEqual("model", meta["skill_triggers"][0]["source"])

    def test_slash_on_unflagged_skill_keeps_current_output(self) -> None:
        self.write_skill("plain-slash", "")
        message = {
            **self.message,
            "subject": "work the ticket",
            "body": "/plain-slash 123",
        }

        prompt, meta = self.build(message)

        self.assertIn("- `plain-slash` — Use when plain-slash applies.", prompt)
        self.assertNotIn("PLAIN-SLASH BODY", prompt)
        self.assertEqual(0, meta["triggered_skill_items"])

    def test_flag_parser_accepts_block_scalar_and_default_false(self) -> None:
        manual = self.manual_skill("manual")
        normal = self.write_skill("normal", "")
        false = self.write_skill("explicit-false", "disable-model-invocation: false\n")

        self.assertTrue(prompts.skill_model_invocation_disabled(manual))
        self.assertFalse(prompts.skill_model_invocation_disabled(normal))
        self.assertFalse(prompts.skill_model_invocation_disabled(false))


class ManualSkillTraceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="si-212-trace-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.home = self.root / "home"
        self.home.mkdir()
        self.settings = Settings.load(self.home, env={})
        self.conn = db.connect(self.settings.db_path)
        self.addCleanup(self.conn.close)
        db.init_db(self.conn)
        self.agent = AgentConfig(name="ops", role="Org infrastructure engineer")
        self.skills = self.home / "agents" / "ops" / ".github" / "skills"
        now = db.iso()
        self.conn.execute(
            "INSERT INTO agents(name, role, updated_at) VALUES ('ops', 'Org infrastructure engineer', ?)",
            (now,),
        )
        self.conn.execute(
            "INSERT INTO messages(id, root_id, sender, recipient, type, subject, body, created_at, updated_at)"
            " VALUES ('msg_si212_run', 'root_si212_run', 'main', 'ops', 'task', 'work the ticket', "
            " '/fix-issue 123', ?, ?)",
            (now, now),
        )

    def write_skill(self, name: str) -> Path:
        path = self.skills / name / "SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"---\nname: {name}\ndescription: Use when {name} applies.\n"
            "disable-model-invocation: true\n"
            "triggers:\n  keywords: [fix-issue]\n---\n"
            f"{name.upper().replace('-', '_')} BODY\n",
            encoding="utf-8",
        )
        return path

    def run_script(self, events: list[dict], run_id: str) -> runner.ExecResult:
        message = {
            "id": "msg_si212_run",
            "root_id": "root_si212_run",
            "reply_to": None,
            "sender": "main",
            "type": "task",
            "priority": 1,
            "subject": "work the ticket",
            "body": "/fix-issue 123",
            "refs_json": "{}",
            "project": None,
        }
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, project, mode, status,"
            " transcript_path, started_at) VALUES (?, ?, 'ops', NULL, 'job',"
            " 'running', ?, ?)",
            (run_id, message["id"], str(self.home / "t.jsonl"), db.iso()),
        )
        script = (
            "import json\n"
            + "".join(f"print(json.dumps({event!r}), flush=True)\n" for event in events)
        )
        out_dir = self.home / "runtime" / "out" / run_id
        out_dir.mkdir(parents=True)
        return runner._execute_job(
            conn=self.conn,
            settings=self.settings,
            argv=[sys.executable, "-c", script],
            prompt="",
            cwd=self.home,
            env=dict(os.environ),
            log_path=self.home / f"{run_id}.log",
            transcript_path=self.home / "t.jsonl",
            usage_path=self.home / "u.json",
            run_id=run_id,
            message=message,
            timeout=60,
            on_start=None,
            result_path=out_dir / "result.json",
            agent=self.agent,
        )

    def trace_lines(self, run_id: str) -> list[dict]:
        path = trace.trace_path(self.settings.runtime_dir, run_id)
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def test_prompt_trigger_meta_records_explicit_source_in_trace(self) -> None:
        self.write_skill("fix-issue")
        message = {
            "id": "msg_si212_run",
            "root_id": "root_si212_run",
            "reply_to": None,
            "sender": "main",
            "type": "task",
            "priority": 1,
            "subject": "work the ticket",
            "body": "/fix-issue 123",
            "refs_json": "{}",
            "project": None,
        }
        meta: dict = {}
        prompts.build_prompt(
            agent=self.agent,
            project=None,
            message=message,
            org=Org(
                agents={self.agent.name: self.agent},
                projects={},
                schedules=[],
                defaults={},
                source=self.root / "org.json",
                prompt={},
            ),
            home=self.home,
            result_path=self.home / "runtime" / "out" / "run_si212_exp" / "result.json",
            cwd=self.home,
            meta=meta,
        )
        run_trace = trace.RunTrace(
            self.settings.runtime_dir, "run_si212_exp", "msg_si212_run"
        )
        for item in meta["skill_triggers"]:
            run_trace.record_skill_trigger(item)

        lines = self.trace_lines("run_si212_exp")
        triggered = [line for line in lines if line.get("step") == "skill.triggered"]
        self.assertEqual(1, len(triggered))
        self.assertEqual("fix-issue", triggered[0]["skill"])
        self.assertEqual("explicit", triggered[0]["trigger_kind"])
        self.assertEqual("explicit", triggered[0]["source"])
        self.assertEqual("/fix-issue", triggered[0]["trigger"])

    def test_skill_tool_trace_records_explicit_load_source(self) -> None:
        self.write_skill("fix-issue")

        self.run_script(
            [_start("c1", "fix-issue"), _complete("c1")],
            "run_si212_tool",
        )

        loaded = [
            line
            for line in self.trace_lines("run_si212_tool")
            if line.get("step") == "skill.loaded"
        ]
        self.assertEqual(1, len(loaded))
        self.assertEqual("fix-issue", loaded[0]["skill"])
        self.assertEqual("explicit", loaded[0]["source"])


if __name__ == "__main__":
    unittest.main()
