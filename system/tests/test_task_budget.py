"""SI-168 per-task token budget: root-``root_id`` countdown and stop.

Run with:
    python3 -m unittest system.tests.test_task_budget -v
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

for _ambient in [key for key in os.environ if key.startswith("AGENTS_")]:
    del os.environ[_ambient]

from agentsctl import db, prompts, runner, stop_policy, task_budget  # noqa: E402
from agentsctl.config import AgentConfig, Org, Settings  # noqa: E402


def _usage(input_tokens: int, output_tokens: int = 0) -> str:
    return json.dumps({"inputTokens": input_tokens, "outputTokens": output_tokens})


class TaskBudgetFixture(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        config = self.home / "system" / "config"
        config.mkdir(parents=True)
        self.org_path = config / "org.json"
        self.agent = AgentConfig(name="ops", role="Org infrastructure engineer")
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)

    def write_limits(self, payload: dict) -> None:
        self.org_path.write_text(json.dumps(payload), encoding="utf-8")

    def org(self, limits: dict | None = None) -> Org:
        return Org(
            agents={self.agent.name: self.agent},
            projects={},
            schedules=[],
            defaults={},
            source=self.org_path,
            prompt={},
            limits=limits or {},
        )

    def message(self, message_id: str, root_id: str) -> dict:
        self.conn.execute(
            "INSERT OR IGNORE INTO messages(id, root_id, sender, recipient, type,"
            " priority, state, subject, body, refs_json, created_at, updated_at)"
            " VALUES (?, ?, 'main', 'ops', 'task', 1, 'done', 'task', 'do it',"
            " '{}', ?, ?)",
            (message_id, root_id, db.iso(), db.iso()),
        )
        return {
            "id": message_id,
            "root_id": root_id,
            "reply_to": None,
            "sender": "main@example.com",
            "type": "task",
            "priority": 1,
            "subject": "task",
            "body": "do it",
            "refs_json": "{}",
        }

    def run_row(self, run_id: str, message_id: str, tokens_json: str) -> None:
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, mode, status, tokens_json,"
            " started_at) VALUES (?, ?, 'ops', 'job', 'completed', ?, ?)",
            (run_id, message_id, tokens_json, db.iso()),
        )

    def build(self, message: dict, *, limits: dict | None = None,
              settings: Settings | None = None, meta: dict | None = None) -> str:
        return prompts.build_prompt(
            agent=self.agent,
            project=None,
            message=message,
            org=self.org(limits),
            home=self.home,
            result_path=self.home / "runtime" / "out" / "run_x" / "result.json",
            cwd=self.home,
            conn=self.conn,
            settings=settings or self.settings,
            meta=meta,
        )


class TaskBudgetPromptTests(TaskBudgetFixture):
    def fixture_root(self) -> tuple[dict, dict]:
        root = "root_task"
        parent = self.message("msg_parent", root)
        self.message("msg_child", root)
        # Two prior runs in the root; the second is a child run on the same root.
        self.run_row("run_1", "msg_parent", _usage(4000, 1000))
        self.run_row("run_2", "msg_child", _usage(2500, 500))
        current = self.message("msg_current", root)
        return parent, current

    def test_two_prior_runs_with_limit_20000_show_one_countdown_line(self) -> None:
        self.write_limits({"limits": {"task_budget_tokens": 20000}})
        _parent, current = self.fixture_root()
        meta: dict = {}
        prompt = self.build(current, meta=meta)

        self.assertEqual(1, prompt.count("Task budget remaining:"))
        # 5000 + 3000 spent -> 12000 remaining.
        self.assertIn("Task budget remaining: 12000 tokens", prompt)
        self.assertEqual(meta["task_budget_tokens"], 20000)
        self.assertEqual(meta["task_budget_spent"], 8000)
        self.assertEqual(meta["task_budget_remaining"], 12000)
        self.assertGreater(meta["task_budget_bytes"], 0)

    def test_child_runs_share_the_root_total(self) -> None:
        _parent, current = self.fixture_root()
        self.assertEqual(8000, task_budget.root_tokens(self.conn, "root_task"))
        other = self.message("msg_other_root", "root_other")
        self.run_row("run_other", "msg_other_root", _usage(9000))
        self.assertEqual(8000, task_budget.root_tokens(self.conn, "root_task"))
        self.assertEqual(9000, task_budget.root_tokens(self.conn, "root_other"))

        self.write_limits({"limits": {"task_budget_tokens": 20000}})
        meta: dict = {}
        prompt = self.build(current, meta=meta)
        self.assertIn("Task budget remaining: 12000 tokens", prompt)
        self.assertEqual(meta["task_budget_spent"], 8000)

        # A child message with the same root sees the same remaining total.
        child = self.message("msg_child_two", "root_task")
        child_prompt = self.build(child)
        self.assertIn("Task budget remaining: 12000 tokens", child_prompt)
        self.assertNotIn("Task budget remaining: 0 tokens", child_prompt)
        self.assertNotEqual(other["root_id"], "root_task")

    def test_zero_or_unset_adds_no_bytes(self) -> None:
        _parent, current = self.fixture_root()
        self.write_limits({})
        baseline = self.build(current)
        self.assertNotIn("Task budget remaining:", baseline)

        self.write_limits({"limits": {"task_budget_tokens": 0}})
        meta: dict = {}
        zero = self.build(current, meta=meta)
        self.assertEqual(baseline, zero)
        self.assertNotIn("task_budget_tokens", meta)
        self.assertNotIn("task_budget_bytes", meta)
        self.assertEqual(0, task_budget.limit_for(self.settings, self.org()))

    def test_cached_prefix_is_unchanged(self) -> None:
        _parent, current = self.fixture_root()
        self.write_limits({})
        baseline = self.build(current)
        self.write_limits({"limits": {"task_budget_tokens": 20000}})
        budgeted = self.build(current)

        base_head, sep_a, base_tail = baseline.partition(prompts.CACHE_BREAKPOINT)
        new_head, sep_b, new_tail = budgeted.partition(prompts.CACHE_BREAKPOINT)
        self.assertTrue(sep_a and sep_b)
        self.assertEqual(base_head, new_head)
        self.assertNotIn("Task budget remaining:", new_head)
        self.assertIn("Task budget remaining:", new_tail)
        self.assertNotIn("Task budget remaining:", base_tail)
        # The countdown is the only byte difference.
        self.assertEqual(
            len(budgeted.encode()) - len(baseline.encode()),
            len("\nTask budget remaining: 12000 tokens\n".encode()),
        )

    def test_limit_from_env_and_org_loader(self) -> None:
        self.write_limits({"limits": {"task_budget_tokens": 12345}})
        self.assertEqual(12345, task_budget.limit_for(self.settings))
        self.write_limits({})
        os.environ["AGENTS_TASK_BUDGET_TOKENS"] = "777"
        try:
            self.assertEqual(777, task_budget.limit_for(self.settings))
        finally:
            del os.environ["AGENTS_TASK_BUDGET_TOKENS"]
        # The org loader accepts the non-negative integer key.
        self.write_limits(
            {"agents": {"ops": {"role": "Org infrastructure engineer"}},
             "limits": {"task_budget_tokens": 500}}
        )
        org = Org.load(self.org_path)
        self.assertEqual(500, org.limits["task_budget_tokens"])


class TaskBudgetGuardTests(TaskBudgetFixture):
    def test_over_budget_stops_at_a_tool_boundary(self) -> None:
        guard = task_budget.TaskBudget(100, spent=100)
        self.assertIsNone(guard.observe({"type": "assistant.message"}))
        self.assertIsNone(guard.observe({"type": "tool.execution_complete"}))
        self.assertEqual("stop", guard.observe({"type": "tool.execution_start"}))
        self.assertEqual(
            {"limit": 100, "spent": 100, "remaining": 0}, guard.detail()
        )

    def test_under_budget_continues_and_live_tokens_count(self) -> None:
        guard = task_budget.TaskBudget(100, spent=40)
        self.assertIsNone(
            guard.observe({"type": "tool.execution_start"}, extra_tokens=59)
        )
        self.assertEqual(
            "stop", guard.observe({"type": "tool.execution_start"}, extra_tokens=60)
        )

    def test_disabled_guard_never_stops(self) -> None:
        guard = task_budget.TaskBudget(0, spent=1000)
        self.assertFalse(guard.enabled)
        self.assertIsNone(guard.observe({"type": "tool.execution_start"}))

    def test_runner_stops_over_budget_at_tool_boundary_and_records_task_budget(self) -> None:
        message = self.message("msg_run", "root_run")
        self.run_row("run_prior", "msg_run", _usage(1000))
        out_dir = self.home / "runtime" / "out" / "run_job"
        out_dir.mkdir(parents=True)
        result_path = out_dir / "result.json"
        script = self.home / "fake_copilot.py"
        script.write_text(
            "import json, sys, time\n"
            f"result_path = {str(result_path)!r}\n"
            "sys.stdin.read()\n"
            "print(json.dumps({'type': 'assistant.message',"
            " 'data': {'content': 'working'}}), flush=True)\n"
            "print(json.dumps({'type': 'tool.execution_start', 'data':"
            " {'toolCallId': 'c1', 'toolName': 'bash',"
            " 'arguments': {'command': 'ls'}}}), flush=True)\n"
            "time.sleep(30)\n",
            encoding="utf-8",
        )
        log_path = self.home / "job.log"
        log_path.write_text("", encoding="utf-8")
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, mode, status, transcript_path,"
            " started_at) VALUES ('run_job', ?, 'ops', 'job', 'running', ?, ?)",
            (message["id"], str(self.home / "job.jsonl"), db.iso()),
        )
        guard = task_budget.TaskBudget(1000, task_budget.root_tokens(self.conn, "root_run"))
        execution = runner._execute_job(
            conn=self.conn,
            settings=self.settings,
            argv=[sys.executable, str(script)],
            prompt="hi",
            cwd=self.home,
            env={"PATH": "/usr/bin:/bin"},
            log_path=log_path,
            transcript_path=self.home / "job.jsonl",
            usage_path=self.home / "job-usage.json",
            run_id="run_job",
            message=message,
            timeout=30,
            on_start=None,
            result_path=result_path,
            agent=self.agent,
            task_budget_guard=guard,
        )
        self.assertEqual(stop_policy.TASK_BUDGET, execution.stop_cause)
        self.assertIn("task budget reached", execution.error or "")
        self.assertEqual(1000, execution.task_budget["limit"])
        self.assertEqual(1000, execution.task_budget["spent"])
        result = json.loads(result_path.read_text(encoding="utf-8"))
        self.assertEqual("task_budget", result["cause"])
        self.assertEqual("task_budget", result["stop_cause"])
        self.assertEqual(result["task_budget"]["remaining"], 0)
        self.assertEqual(
            "task_budget",
            stop_policy.classify_exit(1, task_budget=True),
        )
        self.assertIn("task_budget", stop_policy.STOP_CAUSES)

    def test_task_budget_records_classified_error(self) -> None:
        from agentsctl import metrics

        self.assertEqual(
            "task_budget",
            metrics.classify_error("task budget reached (100 tokens, limit 100)"),
        )


if __name__ == "__main__":
    unittest.main()
