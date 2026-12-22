"""SI-151: ``metadata.superseded_by`` hides a skill and warns on load.

A skill marked with the skills spec's ``metadata`` map successor is absent from
the prompt index, and an explicit load emits one advisory ``session.warning``
naming the successor. A skill without the field is indexed and loads unchanged.

Offline: no network, no model call.

Run with:
    python3 -m unittest system.tests.test_skill_deprecation -v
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


class SkillDeprecationIndexTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="si-151-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.home = self.root / "home"
        self.home.mkdir()
        self.agent = AgentConfig(name="ops", role="Org infrastructure engineer")
        self.skills = self.home / "agents" / "ops" / ".github" / "skills"

    def build(self) -> tuple[str, dict]:
        meta: dict = {}
        prompt = prompts.build_prompt(
            agent=self.agent,
            project=None,
            message={
                "id": "msg_si151",
                "root_id": "root_si151",
                "reply_to": None,
                "sender": "main@example.com",
                "type": "task",
                "priority": 1,
                "subject": "do the task",
                "body": "Do it.",
                "refs_json": "{}",
            },
            org=Org(
                agents={self.agent.name: self.agent},
                projects={},
                schedules=[],
                defaults={},
                source=self.root / "org.json",
                prompt={},
            ),
            home=self.home,
            result_path=self.home / "runtime" / "out" / "run_si151" / "result.json",
            cwd=self.home,
            meta=meta,
        )
        return prompt, meta

    def write_skill(self, name: str, frontmatter: str) -> Path:
        path = self.skills / name / "SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"---\n{frontmatter}---\n{name.upper()} BODY\n",
            encoding="utf-8",
        )
        return path

    def test_superseded_skill_is_absent_from_the_index(self) -> None:
        self.write_skill(
            "old-skill",
            "name: old-skill\ndescription: Use when retiring old-skill.\n"
            "metadata:\n  superseded_by: new-skill\n",
        )
        self.write_skill(
            "current",
            "name: current\ndescription: Use when current applies.\n",
        )

        prompt, meta = self.build()

        self.assertIn(HEADING, prompt)
        self.assertNotIn("- `old-skill`", prompt)
        self.assertNotIn("new-skill", prompt)
        self.assertNotIn("OLD-SKILL BODY", prompt)
        self.assertIn("- `current` — Use when current applies.", prompt)
        self.assertNotIn("CURRENT BODY", prompt)
        self.assertEqual(1, meta["skills_index_items"])

    def test_inline_metadata_mapping_also_hides_and_other_metadata_keeps_skill(self) -> None:
        self.write_skill(
            "flow-old",
            "name: flow-old\ndescription: Use when flow-old applies.\n"
            "metadata: {superseded_by: 'flow-new'}\n",
        )
        self.write_skill(
            "annotated",
            "name: annotated\ndescription: Use when annotated applies.\n"
            "metadata:\n  owner: ops\n",
        )

        prompt, meta = self.build()

        self.assertNotIn("- `flow-old`", prompt)
        self.assertIn("- `annotated` — Use when annotated applies.", prompt)
        self.assertEqual(1, meta["skills_index_items"])

    def test_only_deprecated_skills_yields_no_index_heading(self) -> None:
        self.write_skill(
            "old-only",
            "name: old-only\ndescription: Use when old-only applies.\n"
            "metadata:\n  superseded_by: new-only\n",
        )

        prompt, meta = self.build()

        self.assertNotIn(HEADING, prompt)
        self.assertEqual(0, meta["skills_index_items"])
        self.assertEqual(0, meta["skills_index_bytes"])

    def test_superseded_by_parses_both_forms(self) -> None:
        block = self.write_skill(
            "block",
            "name: block\ndescription: d.\nmetadata:\n  superseded_by: \"next\"\n",
        )
        flow = self.write_skill(
            "flow",
            "name: flow\ndescription: d.\nmetadata: {owner: ops, superseded_by: next}\n",
        )
        plain = self.write_skill("plain", "name: plain\ndescription: d.\n")

        self.assertEqual("next", prompts.skill_superseded_by(block))
        self.assertEqual("next", prompts.skill_superseded_by(flow))
        self.assertIsNone(prompts.skill_superseded_by(plain))


class SkillDeprecationLoadTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="si-151-unit-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.home = self.root / "home"
        self.profile = self.home / "agents" / "ops"
        self.skills = self.profile / ".github" / "skills"

    def write_skill(self, name: str, superseded_by: str | None = None) -> Path:
        path = self.skills / name / "SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        metadata = (
            f"metadata:\n  superseded_by: {superseded_by}\n"
            if superseded_by
            else ""
        )
        path.write_text(
            f"---\nname: {name}\ndescription: Use when {name} applies.\n"
            f"{metadata}---\n{name.upper()} BODY\n",
            encoding="utf-8",
        )
        return path

    def load(self, tracker: prompts.SkillBodyLoads, name: str, call_id: str):
        tracker.observe_start(_start(call_id, name), {})
        return tracker.observe_complete(_complete(call_id), {})

    def test_deprecated_load_warns_once_naming_successor(self) -> None:
        self.write_skill("old-skill", "new-skill")
        tracker = prompts.SkillBodyLoads(self.profile, self.home, 4000)

        first = self.load(tracker, "old-skill", "c1")
        again = self.load(tracker, "old-skill", "c2")

        self.assertEqual(
            {"skill": "old-skill", "superseded_by": "new-skill"},
            first["deprecation"],
        )
        self.assertIn(
            "new-skill", prompts.skill_deprecation_warning_text(first["deprecation"])
        )
        self.assertTrue(first["load"]["deprecated"])
        self.assertEqual("new-skill", first["load"]["superseded_by"])
        self.assertIsNone(again["deprecation"])
        self.assertEqual(1, tracker.deprecated_warnings)
        self.assertEqual(1, tracker.warnings)
        self.assertEqual(["old-skill"], tracker.summary()["deprecated"])
        self.assertEqual(2, tracker.loads)

    def test_skill_without_metadata_loads_without_warning(self) -> None:
        self.write_skill("current")
        tracker = prompts.SkillBodyLoads(self.profile, self.home, 4000)

        outcome = self.load(tracker, "current", "c1")

        self.assertIsNone(outcome["deprecation"])
        self.assertIsNone(outcome["warning"])
        self.assertFalse(outcome["load"].get("deprecated", False))
        self.assertEqual(0, tracker.warnings)


class SkillDeprecationRunTests(unittest.TestCase):
    """A run's trace and events carry the advisory once for a deprecated load."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="si-151-run-"))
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
            " VALUES ('msg_si151_run', 'root_si151_run', 'pm', 'ops', 'task', 'do the task', ?, ?)",
            (now, now),
        )

    def write_skill(self, name: str, successor: str) -> Path:
        path = self.skills / name / "SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"---\nname: {name}\ndescription: Use when {name} applies.\n"
            f"metadata:\n  superseded_by: {successor}\n---\n{name.upper()} BODY\n",
            encoding="utf-8",
        )
        return path

    def run_deprecated_twice(self, name: str, run_id: str) -> runner.ExecResult:
        self.write_skill(name, "new-skill")
        message = {"id": "msg_si151_run", "root_id": "root_si151_run", "project": None}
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
            "print(json.dumps({'type': 'tool.execution_start', 'data': {"
            "'toolCallId': 'c2', 'toolName': 'skill',"
            " 'arguments': {'skill': '" + name + "'}}}), flush=True)\n"
            "print(json.dumps({'type': 'tool.execution_complete', 'data': {"
            "'toolCallId': 'c2', 'success': True}}), flush=True)\n"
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

    def test_run_warns_once_naming_successor_and_records_trace(self) -> None:
        execution = self.run_deprecated_twice("old-skill", "run_si151_old")

        self.assertEqual(1, execution.skill["deprecation_warnings"])
        self.assertEqual(1, execution.skill["warnings"])
        loaded = [
            line for line in self.trace_lines("run_si151_old") if line.get("step") == "skill.loaded"
        ]
        self.assertEqual(2, len(loaded))
        self.assertTrue(all(line.get("deprecated") for line in loaded))
        self.assertEqual("new-skill", loaded[0]["superseded_by"])
        warnings = self.conn.execute(
            "SELECT payload FROM events WHERE run_id = ? AND type = 'session.warning'",
            ("run_si151_old",),
        ).fetchall()
        self.assertEqual(1, len(warnings))
        payload = json.loads(warnings[0]["payload"])
        self.assertEqual(
            {"skill": "old-skill", "superseded_by": "new-skill"},
            payload["data"]["skill_deprecation"],
        )
        self.assertIn("new-skill", payload["data"]["message"])
        self.assertIn("deprecated", payload["data"]["message"])


if __name__ == "__main__":
    unittest.main()
