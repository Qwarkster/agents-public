"""SI-147: failed skill body loads emit ``session.skill_load_fail``.

A skill tool call or ``SKILL.md`` read that fails to resolve, stat or complete is
counted once in the run's ``SkillBodyLoads`` summary and recorded as a
``session.skill_load_fail`` event with the skill name and reason. ``agentsctl
metrics`` counts those events and joins them to ``session.skills_loaded`` in the
top-level ``skills`` block. A run with no failed load reports none.

Offline: no network, no model call.

Run with:
    python3 -m unittest system.tests.test_skill_load_failures -v
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import db, metrics, prompts, runner  # noqa: E402
from agentsctl.config import AgentConfig, Org, Settings  # noqa: E402

FIXED_NOW = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)


def _skill_text(name: str) -> str:
    return (
        f"---\nname: {name}\ndescription: Use when {name} applies.\n---\n"
        f"{name.upper()} BODY\n"
    )


def _start(call_id: str, name: str, *, tool: str = "skill", **extra) -> dict:
    args = {"skill": name} if tool == "skill" else {"path": name}
    return {
        "type": "tool.execution_start",
        "data": {
            "toolCallId": call_id,
            "toolName": tool,
            "arguments": args,
            **extra,
        },
    }


def _complete(
    call_id: str,
    *,
    success: bool = True,
    error: dict | None = None,
) -> dict:
    data: dict = {"toolCallId": call_id, "success": success}
    if error is not None:
        data["error"] = error
    return {"type": "tool.execution_complete", "data": data}


class SkillLoadFailureUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="si-147-unit-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.home = self.root / "home"
        self.profile = self.home / "agents" / "ops"
        self.skills = self.profile / ".github" / "skills"

    def write_skill(self, name: str) -> Path:
        path = self.skills / name / "SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_skill_text(name), encoding="utf-8")
        return path

    def tracker(self) -> prompts.SkillBodyLoads:
        return prompts.SkillBodyLoads(self.profile, self.home, 4000)

    def load(self, tracker, name: str, call_id: str = "c1", *, success: bool = True,
             error: dict | None = None):
        tracker.observe_start(_start(call_id, name), {})
        return tracker.observe_complete(
            _complete(call_id, success=success, error=error), {}
        )

    def test_failed_completion_is_counted_once_with_name_and_reason(self) -> None:
        self.write_skill("small")
        tracker = self.tracker()

        first = self.load(
            tracker,
            "small",
            "c1",
            success=False,
            error={"message": "skill tool failed"},
        )
        duplicate = tracker.observe_complete(
            _complete("c1", success=False, error={"message": "skill tool failed"}),
            {},
        )

        self.assertIsNone(first)
        self.assertIsNone(duplicate)
        drained = tracker.drain_failures()
        self.assertEqual(1, len(drained))
        self.assertEqual(
            {"skill": "small", "reason": "tool_failed",
             "detail": "skill tool failed", "call_id": "c1"},
            drained[0],
        )
        self.assertEqual([], tracker.drain_failures())
        summary = tracker.summary()
        self.assertEqual(1, summary["failures"])
        self.assertEqual(1, len(summary["failed"]))
        self.assertEqual("small", summary["failed"][0]["skill"])
        self.assertEqual("tool_failed", summary["failed"][0]["reason"])
        self.assertEqual(0, summary["loads"])
        self.assertEqual(0, summary["bytes"])

    def test_missing_skill_fails_with_not_found_and_missing_name(self) -> None:
        tracker = self.tracker()

        missing = self.load(tracker, "does-not-exist", "c1")
        blank = self.load(tracker, "", "c2")

        self.assertIsNone(missing)
        self.assertIsNone(blank)
        failures = tracker.drain_failures()
        self.assertEqual(2, len(failures))
        self.assertEqual("does-not-exist", failures[0]["skill"])
        self.assertEqual("not_found", failures[0]["reason"])
        self.assertEqual("(unknown)", failures[1]["skill"])
        self.assertEqual("missing_name", failures[1]["reason"])
        self.assertEqual(2, tracker.summary()["failures"])
        self.assertEqual(0, tracker.loads)

    def test_unreadable_body_after_start_reports_unreadable(self) -> None:
        path = self.write_skill("vanished")
        tracker = self.tracker()
        tracker.observe_start(_start("c1", "vanished"), {})
        path.unlink()

        outcome = tracker.observe_complete(_complete("c1"), {})

        self.assertIsNone(outcome)
        failures = tracker.drain_failures()
        self.assertEqual(1, len(failures))
        self.assertEqual("vanished", failures[0]["skill"])
        self.assertEqual("unreadable", failures[0]["reason"])
        self.assertEqual(1, tracker.summary()["failures"])
        self.assertEqual(0, tracker.loads)

    def test_successful_load_has_no_failure(self) -> None:
        self.write_skill("small")
        tracker = self.tracker()

        outcome = self.load(tracker, "small", "c1")

        self.assertIsNotNone(outcome["load"])
        self.assertEqual([], tracker.drain_failures())
        self.assertEqual(1, tracker.loads)
        summary = tracker.summary()
        self.assertEqual(0, summary["failures"])
        self.assertEqual([], summary["failed"])


class SkillLoadFailureRunTests(unittest.TestCase):
    """The job runner records session.skill_load_fail with name and reason."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="si-147-run-"))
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
            " VALUES ('msg_si147', 'root_si147', 'pm', 'ops', 'task', 'do the task', ?, ?)",
            (now, now),
        )

    def write_skill(self, name: str) -> Path:
        path = self.skills / name / "SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_skill_text(name), encoding="utf-8")
        return path

    def run_events(self, script_events: list[dict], run_id: str) -> runner.ExecResult:
        message = {"id": "msg_si147", "root_id": "root_si147", "project": None}
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, project, mode, status,"
            " transcript_path, started_at) VALUES (?, ?, 'ops', NULL, 'job',"
            " 'running', ?, ?)",
            (run_id, message["id"], str(self.home / "t.jsonl"), db.iso()),
        )
        script = (
            "import json\n"
            + "".join(
                f"print(json.dumps({event!r}), flush=True)\n"
                for event in script_events
            )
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

    def fail_events(self, run_id: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT payload FROM events WHERE run_id = ? AND type = 'session.skill_load_fail'"
            " ORDER BY seq",
            (run_id,),
        ).fetchall()
        return [json.loads(row["payload"])["data"] for row in rows]

    def test_failed_loads_emit_once_with_name_and_reason_and_metrics_join(self) -> None:
        self.write_skill("small")
        script_events = [
            {
                "type": "session.skills_loaded",
                "data": {"skills": [{"name": "small"}]},
            },
            _start("c1", "small"),
            _complete("c1", success=False, error={"message": "boom"}),
            # A duplicated completion must not count the failure twice.
            _complete("c1", success=False, error={"message": "boom"}),
            _start("c2", "does-not-exist"),
            _complete("c2", success=True),
            _start("c3", "small"),
            _complete("c3", success=True),
        ]

        execution = self.run_events(script_events, "run_si147_fail")
        failures = self.fail_events("run_si147_fail")

        self.assertEqual(2, execution.skill["failures"])
        self.assertEqual(2, len(failures))
        by_skill = {item["skill"]: item for item in failures}
        self.assertEqual("tool_failed", by_skill["small"]["reason"])
        self.assertIn("boom", by_skill["small"]["message"])
        self.assertEqual("not_found", by_skill["does-not-exist"]["reason"])
        self.assertIn("does-not-exist", by_skill["does-not-exist"]["message"])

        with mock.patch.object(db, "utcnow", return_value=datetime.now(timezone.utc)):
            data = metrics.snapshot(self.conn, days=7)
        skills = data["skills"]
        self.assertEqual(1, skills["loaded"])
        self.assertEqual(2, skills["failed"])
        self.assertEqual(
            {"small": 1, "does-not-exist": 1}, skills["failed_by_skill"]
        )
        self.assertEqual(
            {"tool_failed": 1, "not_found": 1}, skills["failed_by_reason"]
        )
        joined = {row["skill"]: row for row in skills["by_skill"]}
        self.assertEqual(
            {"skill": "small", "loaded": 1, "failed": 1}, joined["small"]
        )
        self.assertEqual(
            {"skill": "does-not-exist", "loaded": 0, "failed": 1},
            joined["does-not-exist"],
        )
        table = metrics.render_table(data)
        self.assertIn("skills: loaded=1  failed=2", table)
        self.assertIn("by skill: does-not-exist=1  small=1", table)
        self.assertIn("by reason: not_found=1  tool_failed=1", table)

    def test_run_with_no_failure_reports_none(self) -> None:
        self.write_skill("small")
        script_events = [
            {
                "type": "session.skills_loaded",
                "data": {"skills": [{"name": "small"}]},
            },
            _start("c1", "small"),
            _complete("c1", success=True),
        ]

        execution = self.run_events(script_events, "run_si147_ok")

        self.assertEqual(0, execution.skill["failures"])
        self.assertEqual([], self.fail_events("run_si147_ok"))
        with mock.patch.object(db, "utcnow", return_value=datetime.now(timezone.utc)):
            data = metrics.snapshot(self.conn, days=7)
        self.assertEqual(1, data["skills"]["loaded"])
        self.assertEqual(0, data["skills"]["failed"])
        self.assertEqual({}, data["skills"]["failed_by_skill"])
        self.assertIn(
            "skills: loaded=1  failed=0  (none)",
            metrics.render_table(data),
        )


def _triggered_skill(name: str, triggers: str, body: str) -> str:
    return (
        f"---\nname: {name}\ndescription: Use when {name} applies.\n"
        f"{triggers}---\n{body}\n"
    )


class SkillTriggerPromptTests(unittest.TestCase):
    """SI-189: keyword triggers inject a body once, capped by skill_bytes."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="si-189-prompt-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.home = self.root / "home"
        self.home.mkdir()
        self.agent = AgentConfig(name="ops", role="Org infrastructure engineer")
        self.profile = self.home / "agents" / "ops"
        self.shared = self.home / "shared" / "skills" / "programming"
        self.message = {
            "id": "msg_si189",
            "root_id": "root_si189",
            "reply_to": None,
            "sender": "main@example.com",
            "type": "task",
            "priority": 1,
            "subject": "deploy rollback task",
            "body": "Please fix the deploy rollback path.",
            "refs_json": "{}",
        }

    def write_shared(self, name: str, text: str) -> Path:
        path = self.shared / name / "SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def build(self, message=None, history=None, prompt_cfg=None) -> tuple[str, dict]:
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
                prompt={} if prompt_cfg is None else prompt_cfg,
            ),
            home=self.home,
            result_path=self.home / "runtime" / "out" / "run_x" / "result.json",
            cwd=self.home,
            meta=meta,
            history=history,
        )
        return prompt, meta

    def test_keyword_trigger_loads_body_once_and_trace_names_trigger(self) -> None:
        self.write_shared(
            "deploy-rollback",
            _triggered_skill(
                "deploy-rollback",
                "triggers:\n  keywords: [rollback, deploy]\n",
                "ROLLBACK BODY STEP",
            ),
        )

        prompt, meta = self.build()

        self.assertEqual(1, prompt.count("ROLLBACK BODY STEP"))
        self.assertEqual(1, meta["triggered_skill_items"])
        self.assertEqual("deploy-rollback", meta["skill_triggers"][0]["skill"])
        self.assertEqual("rollback", meta["skill_triggers"][0]["trigger"])
        self.assertEqual("keyword", meta["skill_triggers"][0]["trigger_kind"])
        # A later turn that already carries the injected block does not repeat.
        history = [
            {
                "type": "assistant.message",
                "data": {
                    "content": "## `deploy-rollback` (trigger: keyword `rollback`)\n"
                    "ROLLBACK BODY STEP"
                },
            }
        ]
        later, later_meta = self.build(history=history)
        self.assertNotIn("# Triggered skills", later)
        self.assertEqual(1, later.count("ROLLBACK BODY STEP"))
        self.assertEqual(0, later_meta["triggered_skill_items"])

    def test_body_respects_skill_bytes_cap(self) -> None:
        self.write_shared(
            "capped",
            _triggered_skill(
                "capped",
                "triggers:\n  keywords: [rollback]\n",
                "X" * 500,
            ),
        )

        prompt, meta = self.build(prompt_cfg={"skill_bytes": 120})

        self.assertLessEqual(meta["triggered_skill_bytes"], 120)
        self.assertLessEqual(len(meta["skill_triggers"][0]['trigger']), 120)
        self.assertNotIn("X" * 200, prompt)
        self.assertIn("X", prompt)

    def test_skill_without_triggers_adds_no_bytes(self) -> None:
        baseline, _ = self.build()
        self.write_shared(
            "plain",
            _triggered_skill("plain", "", "PLAIN BODY"),
        )

        prompt, meta = self.build()

        self.assertEqual(len(baseline), len(prompt))
        self.assertEqual(baseline, prompt)
        self.assertEqual(0, meta["triggered_skill_items"])
        self.assertNotIn("PLAIN BODY", prompt)

    def test_paths_glob_loads_once_on_matching_read_and_ignores_unrelated(self) -> None:
        path = self.write_shared(
            "edit-python",
            _triggered_skill(
                "edit-python",
                "paths:\n  - \"src/**/*.py\"\n",
                "PYTHON EDIT BODY",
            ),
        )
        tracker = prompts.SkillBodyLoads(
            self.profile, self.home, 4000, cwd=self.home
        )
        start = {
            "type": "tool.execution_start",
            "data": {
                "toolCallId": "c1",
                "toolName": "view",
                "arguments": {"path": "src/app.py"},
            },
        }
        unrelated = {
            "type": "tool.execution_start",
            "data": {
                "toolCallId": "c2",
                "toolName": "view",
                "arguments": {"path": "docs/readme.md"},
            },
        }

        self.assertEqual([], tracker.observe_trigger(unrelated, {}))
        first = tracker.observe_trigger(start, {})
        again = tracker.observe_trigger(
            {**start, "data": {**start["data"], "toolCallId": "c3"}}, {}
        )

        self.assertEqual(1, len(first))
        self.assertEqual("edit-python", first[0]["skill"])
        self.assertEqual("src/**/*.py", first[0]["trigger"])
        self.assertEqual("paths", first[0]["trigger_kind"])
        self.assertIn("PYTHON EDIT BODY", first[0]["text"])
        self.assertEqual([], again)
        self.assertEqual(1, tracker.summary()["triggered_loads"])
        self.assertEqual(len(path.read_text(encoding="utf-8")), tracker.bytes)


class SkillTriggerRunTests(unittest.TestCase):
    """SI-189: a matching edit/read trace line names the matched path glob."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="si-189-run-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.home = self.root / "home"
        self.home.mkdir()
        self.settings = Settings.load(self.home, env={})
        self.conn = db.connect(self.settings.db_path)
        self.addCleanup(self.conn.close)
        db.init_db(self.conn)
        self.agent = AgentConfig(name="ops", role="Org infrastructure engineer")
        now = db.iso()
        self.conn.execute(
            "INSERT INTO agents(name, role, updated_at) VALUES ('ops', 'Org infrastructure engineer', ?)",
            (now,),
        )
        self.conn.execute(
            "INSERT INTO messages(id, root_id, sender, recipient, type, subject, created_at, updated_at)"
            " VALUES ('msg_si189', 'root_si189', 'main', 'ops', 'task', 'do the task', ?, ?)",
            (now, now),
        )

    def test_path_trigger_records_matched_trigger_once(self) -> None:
        path = self.home / "shared" / "skills" / "programming" / "edit-python" / "SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            _triggered_skill(
                "edit-python", "paths:\n  - \"src/**/*.py\"\n", "PYTHON EDIT BODY"
            ),
            encoding="utf-8",
        )
        events = [
            {
                "type": "tool.execution_start",
                "data": {
                    "toolCallId": "c1",
                    "toolName": "edit",
                    "arguments": {"path": "src/app.py"},
                },
            },
            {
                "type": "tool.execution_complete",
                "data": {"toolCallId": "c1", "success": True},
            },
            {
                "type": "tool.execution_start",
                "data": {
                    "toolCallId": "c2",
                    "toolName": "view",
                    "arguments": {"path": "src/app.py"},
                },
            },
            {
                "type": "tool.execution_complete",
                "data": {"toolCallId": "c2", "success": True},
            },
        ]
        message = {"id": "msg_si189", "root_id": "root_si189", "project": None}
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, project, mode, status,"
            " transcript_path, started_at) VALUES ('run_si189', ?, 'ops', NULL,"
            " 'job', 'running', ?, ?)",
            (message["id"], str(self.home / "t.jsonl"), db.iso()),
        )
        script = (
            "import json\n"
            + "".join(f"print(json.dumps({event!r}), flush=True)\n" for event in events)
        )
        out_dir = self.home / "runtime" / "out" / "run_si189"
        out_dir.mkdir(parents=True)
        execution = runner._execute_job(
            conn=self.conn,
            settings=self.settings,
            argv=[sys.executable, "-c", script],
            prompt="",
            cwd=self.home,
            env=dict(os.environ),
            log_path=self.home / "run_si189.log",
            transcript_path=self.home / "t.jsonl",
            usage_path=self.home / "u.json",
            run_id="run_si189",
            message=message,
            timeout=60,
            on_start=None,
            result_path=out_dir / "result.json",
            agent=self.agent,
        )
        trace_path = (
            self.settings.runtime_dir / "runs" / "run_si189" / "events.jsonl"
        )
        lines = [
            json.loads(line)
            for line in trace_path.read_text(encoding="utf-8").splitlines()
        ]
        triggered = [line for line in lines if line.get("step") == "skill.triggered"]
        self.assertEqual(1, len(triggered))
        self.assertEqual("edit-python", triggered[0]["skill"])
        self.assertEqual("src/**/*.py", triggered[0]["trigger"])
        self.assertEqual("paths", triggered[0]["trigger_kind"])
        self.assertEqual("src/app.py", triggered[0]["matched"])
        self.assertEqual(1, execution.skill["triggered_loads"])


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE runs (id TEXT PRIMARY KEY, message_id TEXT, agent TEXT,"
        " project TEXT, status TEXT, started_at TEXT, ended_at TEXT,"
        " tokens_json TEXT, credits REAL, error TEXT)"
    )
    conn.execute(
        "CREATE TABLE events (run_id TEXT, seq INTEGER, ts TEXT, type TEXT,"
        " agent_id TEXT, payload TEXT)"
    )
    return conn


def _run(conn, run_id: str, *, minutes_ago: int = 60) -> None:
    started = FIXED_NOW - timedelta(minutes=minutes_ago)
    conn.execute(
        "INSERT INTO runs (id, message_id, agent, project, status, started_at,"
        " ended_at, tokens_json, credits, error) VALUES (?, ?, 'main', 'demo',"
        " 'completed', ?, ?, '{}', 0, NULL)",
        (run_id, f"msg_{run_id}", db.iso(started), db.iso(started)),
    )


def _event(conn, run_id: str, seq: int, event_type: str, data: dict, *, minutes_ago: int = 60) -> None:
    ts = db.iso(FIXED_NOW - timedelta(minutes=minutes_ago))
    payload = json.dumps({"type": event_type, "data": data})
    conn.execute(
        "INSERT INTO events (run_id, seq, ts, type, agent_id, payload) VALUES (?, ?, ?, ?, NULL, ?)",
        (run_id, seq, ts, event_type, payload),
    )


class SkillLoadFailureMetricsTests(unittest.TestCase):
    def _snapshot(self, conn) -> dict:
        with mock.patch.object(db, "utcnow", return_value=FIXED_NOW):
            return metrics.snapshot(conn, days=7)

    def test_counts_once_and_joins_to_skills_loaded(self) -> None:
        conn = _connect()
        _run(conn, "r1")
        _event(
            conn, "r1", 1, "session.skills_loaded",
            {"skills": [{"name": "small"}, {"name": "big"}]},
        )
        # Same call id twice: one failed load counted once.
        _event(
            conn, "r1", 2, "session.skill_load_fail",
            {"skill": "small", "reason": "tool_failed", "call_id": "c1"},
        )
        _event(
            conn, "r1", 3, "session.skill_load_fail",
            {"skill": "small", "reason": "tool_failed", "call_id": "c1"},
        )
        # A distinct failed call with another reason and skill.
        _event(
            conn, "r1", 4, "session.skill_load_fail",
            {"skill": "missing", "reason": "not_found", "call_id": "c2"},
        )
        # Outside the 7d window.
        _run(conn, "r2", minutes_ago=9 * 24 * 60)
        _event(
            conn, "r2", 1, "session.skill_load_fail",
            {"skill": "old", "reason": "not_found", "call_id": "c3"},
            minutes_ago=9 * 24 * 60,
        )

        skills = self._snapshot(conn)["skills"]

        self.assertEqual(1, skills["loaded"])
        self.assertEqual(2, skills["failed"])
        self.assertEqual({"small": 1, "missing": 1}, skills["failed_by_skill"])
        self.assertEqual(
            {"tool_failed": 1, "not_found": 1}, skills["failed_by_reason"]
        )
        joined = {row["skill"]: row for row in skills["by_skill"]}
        self.assertEqual({"skill": "small", "loaded": 1, "failed": 1}, joined["small"])
        self.assertEqual({"skill": "big", "loaded": 1, "failed": 0}, joined["big"])
        self.assertEqual({"skill": "missing", "loaded": 0, "failed": 1}, joined["missing"])
        self.assertNotIn("old", joined)

    def test_no_failed_load_reports_none(self) -> None:
        conn = _connect()
        _run(conn, "r1")
        _event(
            conn, "r1", 1, "session.skills_loaded",
            {"skills": [{"name": "small"}]},
        )

        data = self._snapshot(conn)

        self.assertEqual(1, data["skills"]["loaded"])
        self.assertEqual(0, data["skills"]["failed"])
        self.assertEqual({}, data["skills"]["failed_by_skill"])
        self.assertEqual({}, data["skills"]["failed_by_reason"])
        self.assertIn(
            "skills: loaded=1  failed=0  (none)",
            metrics.render_table(data),
        )

    def test_missing_events_table_reports_zero_and_none(self) -> None:
        conn = _connect()
        conn.execute("DROP TABLE events")
        _run(conn, "r1")

        data = self._snapshot(conn)

        self.assertEqual(0, data["skills"]["loaded"])
        self.assertEqual(0, data["skills"]["failed"])
        self.assertIn("skills: loaded=0  failed=0  (none)", metrics.render_table(data))
        self.assertIn("agents_skill_load_failures_total 0", metrics.render_prometheus(data))


if __name__ == "__main__":
    unittest.main()
