"""SI-146: a run records the skill body bytes it loads and warns over the cap.

The prompt index is capped at 2000 B (``prompt.skills_bytes``), while the skill
body the CLI injects on invocation was unbounded and unmetered. A run now records
each loaded body's bytes (``skill_bytes``, default cap 4000 B) and emits one
advisory ``session.warning`` when a body is over the cap; the load itself is
never blocked or changed.

Offline: no network, no model call.

Run with:
    python3 -m unittest system.tests.test_skill_body_load_budget -v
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

from agentsctl import db, prompts, runner, trace  # noqa: E402
from agentsctl.config import AgentConfig, Org, Settings  # noqa: E402


def _skill_text(name: str, size: int) -> str:
    head = f"---\ndescription: Use when {name} applies.\n---\n"
    return head + "B" * (size - len(head))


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


class SkillBodyLoadsUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="si-146-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.home = self.root / "home"
        self.agent = AgentConfig(name="ops", role="Org infrastructure engineer")
        self.profile = self.home / "agents" / "ops"
        self.skills = self.profile / ".github" / "skills"

    def write_skill(self, name: str, size: int) -> Path:
        path = self.skills / name / "SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_skill_text(name, size), encoding="utf-8")
        return path

    def tracker(self, cap: int = 4000) -> prompts.SkillBodyLoads:
        return prompts.SkillBodyLoads(self.profile, self.home, cap)

    def load(self, tracker: prompts.SkillBodyLoads, name: str, call_id: str = "c1"):
        tracker.observe_start(_start(call_id, name), {})
        return tracker.observe_complete(_complete(call_id), {})

    def test_418_byte_body_records_418_without_a_warning(self) -> None:
        self.write_skill("small", 418)
        tracker = self.tracker()

        outcome = self.load(tracker, "small")

        self.assertIsNotNone(outcome)
        self.assertEqual(418, tracker.bytes)
        self.assertEqual(418, outcome["load"]["bytes"])
        self.assertFalse(outcome["load"]["over_cap"])
        self.assertIsNone(outcome["warning"])
        self.assertEqual(0, tracker.warnings)
        self.assertEqual(418, tracker.summary()["bytes"])

    def test_5000_byte_body_records_5000_and_warns_once(self) -> None:
        self.write_skill("big", 5000)
        tracker = self.tracker()

        first = self.load(tracker, "big", "c1")
        again = self.load(tracker, "big", "c2")

        self.assertIsNotNone(first["warning"])
        self.assertEqual("big", first["warning"]["skill"])
        self.assertEqual(5000, first["warning"]["bytes"])
        self.assertEqual(4000, first["warning"]["cap"])
        self.assertTrue(first["load"]["over_cap"])
        # One warning per skill per run, even if the body is loaded again.
        self.assertIsNone(again["warning"])
        self.assertEqual(5000, again["load"]["bytes"])
        self.assertEqual(10000, tracker.bytes)
        self.assertEqual(1, tracker.warnings)

    def test_no_body_loaded_records_zero(self) -> None:
        tracker = self.tracker()

        summary = tracker.summary()

        self.assertEqual(0, summary["bytes"])
        self.assertEqual(0, summary["loads"])
        self.assertEqual(0, summary["warnings"])

    def test_failed_load_is_not_counted_and_view_of_skill_md_is_metered(self) -> None:
        self.write_skill("small", 418)
        tracker = self.tracker()

        tracker.observe_start(_start("c1", "small"), {})
        self.assertIsNone(tracker.observe_complete(_complete("c1", success=False), {}))
        self.assertEqual(0, tracker.bytes)

        # An explicit view of a SKILL.md path loads the same body.
        event = {
            "type": "tool.execution_start",
            "data": {
                "toolCallId": "c2",
                "toolName": "view",
                "arguments": {
                    "path": str(self.skills / "small" / "SKILL.md")
                },
            },
        }
        tracker.observe_start(event, {})
        outcome = tracker.observe_complete(_complete("c2"), {})
        self.assertEqual(418, outcome["load"]["bytes"])

    def test_cap_zero_disables_the_warning_and_cap_is_honoured(self) -> None:
        self.write_skill("big", 5000)
        tracker = self.tracker(cap=0)
        self.assertIsNone(self.load(tracker, "big")["warning"])
        self.assertEqual(5000, tracker.bytes)

        self.assertEqual(4000, prompts._skill_body_limit(None))
        org = Org(
            agents={"ops": self.agent},
            projects={},
            schedules=[],
            defaults={},
            source=self.root / "org.json",
            prompt={"skill_bytes": 5000},
        )
        self.assertEqual(5000, prompts._skill_body_limit(org))


class SkillBodyLoadRunTests(unittest.TestCase):
    """The job runner records the loaded body bytes and its trace line."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="si-146-run-"))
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
            "INSERT INTO messages(id, root_id, sender, recipient, type, subject, created_at, updated_at)"
            " VALUES ('msg_si146', 'root_si146', 'pm', 'ops', 'task', 'do the task', ?, ?)",
            (now, now),
        )

    def write_skill(self, name: str, size: int) -> Path:
        path = self.skills / name / "SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_skill_text(name, size), encoding="utf-8")
        return path

    def run_with_body(self, name: str, run_id: str) -> runner.ExecResult:
        message = {"id": "msg_si146", "root_id": "root_si146", "project": None}
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, project, mode, status,"
            " transcript_path, started_at) VALUES (?, ?, 'ops', NULL, 'job',"
            " 'running', ?, ?)",
            (run_id, message["id"], str(self.home / "t.jsonl"), db.iso()),
        )
        script = (
            "import json\n"
            "print(json.dumps({'type': 'tool.execution_start', 'data': {"
            "'toolCallId': 'c1', 'toolName': 'skill',"
            " 'arguments': {'skill': '" + name + "'}}}), flush=True)\n"
            "print(json.dumps({'type': 'tool.execution_complete', 'data': {"
            "'toolCallId': 'c1', 'success': True}}), flush=True)\n"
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
            transcript_path=self.home / f"{run_id}.jsonl",
            usage_path=self.home / f"{run_id}-usage.json",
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

    def test_418_byte_run_records_418_and_does_not_warn(self) -> None:
        self.write_skill("small", 418)

        execution = self.run_with_body("small", "run_si146_small")

        self.assertEqual(418, execution.skill["bytes"])
        self.assertEqual(0, execution.skill["warnings"])
        loaded = [line for line in self.trace_lines("run_si146_small") if line.get("step") == "skill.loaded"]
        self.assertEqual(1, len(loaded))
        self.assertEqual(418, loaded[0]["bytes"])
        self.assertFalse(loaded[0]["over_cap"])
        warnings = self.conn.execute(
            "SELECT payload FROM events WHERE run_id = ? AND type = 'session.warning'",
            ("run_si146_small",),
        ).fetchall()
        self.assertEqual([], warnings)

    def test_5000_byte_run_records_5000_and_warns_once(self) -> None:
        self.write_skill("big", 5000)

        execution = self.run_with_body("big", "run_si146_big")

        self.assertEqual(5000, execution.skill["bytes"])
        self.assertEqual(1, execution.skill["warnings"])
        loaded = [line for line in self.trace_lines("run_si146_big") if line.get("step") == "skill.loaded"]
        self.assertEqual(1, len(loaded))
        self.assertTrue(loaded[0]["over_cap"])
        self.assertEqual("warn", loaded[0]["status"])
        warnings = self.conn.execute(
            "SELECT payload FROM events WHERE run_id = ? AND type = 'session.warning'",
            ("run_si146_big",),
        ).fetchall()
        self.assertEqual(1, len(warnings))
        payload = json.loads(warnings[0]["payload"])
        self.assertEqual(5000, payload["data"]["skill_body"]["bytes"])
        self.assertEqual(4000, payload["data"]["skill_body"]["cap"])

    def test_run_with_no_skill_load_records_zero(self) -> None:
        script = "print('done', flush=True)\n"
        message = {"id": "msg_si146", "root_id": "root_si146", "project": None}
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, project, mode, status,"
            " transcript_path, started_at) VALUES ('run_si146_none', ?, 'ops',"
            " NULL, 'job', 'running', ?, ?)",
            (message["id"], str(self.home / "none.jsonl"), db.iso()),
        )
        out_dir = self.home / "runtime" / "out" / "run_si146_none"
        out_dir.mkdir(parents=True)

        execution = runner._execute_job(
            conn=self.conn,
            settings=self.settings,
            argv=[sys.executable, "-c", script],
            prompt="",
            cwd=self.home,
            env=dict(os.environ),
            log_path=self.home / "none.log",
            transcript_path=self.home / "none.jsonl",
            usage_path=self.home / "none-usage.json",
            run_id="run_si146_none",
            message=message,
            timeout=60,
            on_start=None,
            result_path=out_dir / "result.json",
            agent=self.agent,
        )

        self.assertEqual(0, execution.skill["bytes"])
        self.assertEqual(0, execution.skill["warnings"])


if __name__ == "__main__":
    unittest.main()
