"""SI-150: skill adoption metrics and the repo-task no-read warning.

``agentsctl metrics --json`` reports a per-agent ``skills.agents`` block from the
prompt assembly counters: how many index items each agent was offered, how many
skill bodies it read in the window, and when the last body read happened. A repo
task that was offered an index but read no skill body emits one advisory
``session.warning``; a run with no skills dir reports no agent row and no warning.

Offline: no network, no model call.

Run with:
    python3 -m unittest system.tests.test_skill_adoption -v
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agentsctl import db, inbox, metrics, prompts, runner  # noqa: E402
from test_core import OrgTestCase  # noqa: E402

FIXED_NOW = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)


def _skill_text(name: str) -> str:
    return f"---\nname: {name}\ndescription: Use when {name} applies.\n---\n{name.upper()} BODY\n"


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE runs (id TEXT PRIMARY KEY, message_id TEXT, agent TEXT,"
        " project TEXT, status TEXT, started_at TEXT, ended_at TEXT,"
        " tokens_json TEXT, credits REAL, error TEXT)"
    )
    return conn


def _run(
    conn,
    run_id: str,
    *,
    prompt: dict | None,
    agent: str = "ops",
    minutes_ago: int = 60,
) -> None:
    started = FIXED_NOW - timedelta(minutes=minutes_ago)
    tokens: dict = {"inputTokens": 10, "outputTokens": 5}
    if prompt is not None:
        tokens["prompt"] = prompt
    conn.execute(
        "INSERT INTO runs (id, message_id, agent, project, status, started_at,"
        " ended_at, tokens_json, credits, error) VALUES (?, ?, ?, 'agents',"
        " 'completed', ?, ?, ?, 0, NULL)",
        (
            run_id,
            f"msg_{run_id}",
            agent,
            db.iso(started),
            db.iso(started),
            json.dumps(tokens),
        ),
    )


def _snapshot(conn: sqlite3.Connection) -> dict:
    with mock.patch.object(db, "utcnow", return_value=FIXED_NOW):
        return metrics.snapshot(conn, days=7)


class SkillAdoptionMetricsTests(unittest.TestCase):
    def test_reports_per_agent_index_items_body_reads_and_last_read(self) -> None:
        conn = _connect()
        self.addCleanup(conn.close)
        _run(
            conn,
            "run_ops_old_read",
            prompt={"skills_index_items": 1, "skill_loads": 2},
            agent="ops",
            minutes_ago=60,
        )
        _run(
            conn,
            "run_ops_zero",
            prompt={"skills_index_items": 1, "skill_loads": 0},
            agent="ops",
            minutes_ago=30,
        )
        _run(
            conn,
            "run_ops_latest_read",
            prompt={"skills_index_items": 2, "skill_loads": 1},
            agent="ops",
            minutes_ago=10,
        )
        _run(
            conn,
            "run_pm_zero",
            prompt={"skills_index_items": 2, "skill_loads": 0},
            agent="pm",
            minutes_ago=20,
        )
        _run(
            conn,
            "run_main_no_skills",
            prompt={"skills_index_items": 0, "skill_loads": 0},
            agent="main",
            minutes_ago=15,
        )
        _run(
            conn,
            "run_stale",
            prompt={"skills_index_items": 3, "skill_loads": 4},
            agent="researcher",
            minutes_ago=9 * 24 * 60,
        )

        data = _snapshot(conn)

        skills = data["skills"]
        rows = skills["agents"]
        self.assertEqual(["ops", "pm"], [row["agent"] for row in rows])
        by_agent = {row["agent"]: row for row in rows}
        self.assertEqual(
            {
                "agent": "ops",
                "skills_index_items": 2,
                "skill_body_reads": 3,
                "last_read": db.iso(FIXED_NOW - timedelta(minutes=10)),
            },
            by_agent["ops"],
        )
        self.assertEqual(
            {
                "agent": "pm",
                "skills_index_items": 2,
                "skill_body_reads": 0,
                "last_read": None,
            },
            by_agent["pm"],
        )
        self.assertEqual(json.loads(json.dumps(skills)), skills)
        table = metrics.render_table(data)
        self.assertIn("adoption: ops:index=2,reads=3", table)

    def test_run_with_no_skills_dir_reports_nothing(self) -> None:
        conn = _connect()
        self.addCleanup(conn.close)
        _run(
            conn,
            "run_no_skills",
            prompt={"skills_index_items": 0, "skill_loads": 0},
            agent="ops",
            minutes_ago=30,
        )
        _run(conn, "run_no_prompt", prompt=None, agent="pm", minutes_ago=20)

        data = _snapshot(conn)

        self.assertEqual([], data["skills"]["agents"])
        self.assertEqual(1, data["prompts"][0]["skills_index_items"] == 0)
        self.assertNotIn("adoption:", metrics.render_table(data))


class ProjectSkillDirectoryTests(unittest.TestCase):
    def test_project_skills_dir_is_indexed_and_resolved_by_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            profile = home / "agents" / "ops"
            project = home / "projects" / "demo"
            project_skill = project / ".github" / "skills" / "project-rule" / "SKILL.md"
            project_skill.parent.mkdir(parents=True)
            project_skill.write_text(_skill_text("project-rule"), encoding="utf-8")
            profile.mkdir(parents=True)

            block, items = prompts._skills_index_block(
                profile, home, 2000, cwd=project
            )
            target, reason = prompts.skill_body_resolution(
                profile, home, "project-rule", cwd=project
            )

        self.assertEqual(1, items)
        self.assertIn("- `project-rule`", block)
        self.assertIsNone(reason)
        self.assertEqual("project-rule", target[0])
        self.assertEqual(project_skill, target[1])


class SkillAdoptionWarningTests(OrgTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.skills = self.home / "agents" / "main" / ".github" / "skills"

    def write_skill(self, name: str, *, project: bool = False) -> Path:
        root = (
            self.home / ".github" / "skills"
            if project
            else self.skills
        )
        path = root / name / "SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_skill_text(name), encoding="utf-8")
        return path

    def init_repo(self) -> None:
        subprocess.run(
            ["git", "init", "-q"], cwd=self.home, check=True, capture_output=True
        )

    def run_with_skill_state(self, *, skill_loads: int) -> runner.RunOutcome:
        message_id = self.enqueue()
        inbox.claim(self.conn, "main", 600)
        message = self.message_row(message_id)

        def fake_execute(**kwargs):
            kwargs["usage_path"].write_text("{}", encoding="utf-8")
            kwargs["transcript_path"].write_text("", encoding="utf-8")
            kwargs["log_path"].write_text("", encoding="utf-8")
            kwargs["result_path"].write_text(
                json.dumps({"status": "done", "summary": "done"}),
                encoding="utf-8",
            )
            return runner.ExecResult(
                exit_code=0,
                last_text="",
                usage={},
                timed_out=False,
                error=None,
                skill={
                    "loads": skill_loads,
                    "bytes": 0,
                    "cap": 4000,
                    "warnings": 0,
                },
            )

        with (
            mock.patch.object(runner, "_execute_job", side_effect=fake_execute),
            mock.patch.object(runner, "_journal"),
            mock.patch.object(runner, "_persist_memories"),
            mock.patch.object(runner, "_enqueue_actions"),
            mock.patch.object(runner, "_queue_email"),
            mock.patch.object(runner, "preflight_cli_binary", return_value="/bin/true"),
        ):
            return runner.run_message(
                conn=self.conn,
                settings=self.settings,
                org=self.org,
                message=message,
                mailbox=self.mailbox,
            )

    def warnings(self, run_id: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT payload FROM events WHERE run_id = ? AND type = 'session.warning'"
            " ORDER BY seq",
            (run_id,),
        ).fetchall()
        return [json.loads(row["payload"])["data"] for row in rows]

    def test_repo_task_with_zero_body_reads_warns_once(self) -> None:
        self.write_skill("review-check")
        self.init_repo()

        outcome = self.run_with_skill_state(skill_loads=0)
        warnings = self.warnings(outcome.run_id)

        self.assertEqual(1, len(warnings))
        self.assertEqual(metrics.SKILL_ADOPTION_WARNING, warnings[0]["message"])
        self.assertEqual(0, warnings[0]["skill_adoption"]["skill_body_reads"])
        self.assertEqual(1, warnings[0]["skill_adoption"]["skills_index_items"])
        # A repeated emission for the same run is a no-op.
        self.assertIsNone(
            runner._emit_skill_adoption_warning(
                self.conn, outcome.run_id, agent=self.agent, index_items=1
            )
        )
        self.assertEqual(1, len(self.warnings(outcome.run_id)))

    def test_repo_task_with_body_read_is_not_warned(self) -> None:
        self.write_skill("review-check")
        self.init_repo()

        outcome = self.run_with_skill_state(skill_loads=1)

        self.assertEqual([], self.warnings(outcome.run_id))

    def test_repo_task_with_no_skills_dir_reports_nothing(self) -> None:
        self.init_repo()

        outcome = self.run_with_skill_state(skill_loads=0)

        self.assertEqual([], self.warnings(outcome.run_id))
        data = metrics.snapshot(self.conn, days=7)
        self.assertEqual([], data["skills"]["agents"])

    def test_project_skills_dir_warns_when_no_body_read(self) -> None:
        self.write_skill("project-check", project=True)
        self.init_repo()

        outcome = self.run_with_skill_state(skill_loads=0)

        warnings = self.warnings(outcome.run_id)
        self.assertEqual(1, len(warnings))
        self.assertEqual(1, warnings[0]["skill_adoption"]["skills_index_items"])

    def test_non_repo_task_with_zero_body_reads_is_not_warned(self) -> None:
        self.write_skill("review-check")

        outcome = self.run_with_skill_state(skill_loads=0)

        self.assertEqual([], self.warnings(outcome.run_id))


if __name__ == "__main__":
    unittest.main()
