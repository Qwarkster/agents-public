"""SI-088 model-turn budget: warn at N-2, stop at N with a written result.

Run with:  python3 -m unittest system.tests.test_turn_budget -v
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

from agentsctl import db, inbox, run_telemetry, runner, stop_policy  # noqa: E402
from agentsctl.config import Settings  # noqa: E402
from agentsctl.models import Envelope  # noqa: E402


def _turn(kind: str = "assistant.turn_start") -> dict:
    return {"type": kind}


class TurnBudgetTests(unittest.TestCase):
    def test_disabled_budget_counts_nothing(self) -> None:
        budget = stop_policy.TurnBudget(0)
        self.assertFalse(budget.enabled)
        for _ in range(50):
            self.assertIsNone(budget.observe(_turn()))
        self.assertEqual(budget.count, 0)

    def test_warn_at_n_minus_two_and_stop_at_n(self) -> None:
        budget = stop_policy.TurnBudget(5)
        actions = [budget.observe(_turn()) for _ in range(6)]
        self.assertEqual(actions, [None, None, "warn", "warn", "stop", "stop"])
        self.assertEqual(budget.count, 6)

    def test_tiny_budgets_still_stop(self) -> None:
        for limit in (1, 2):
            budget = stop_policy.TurnBudget(limit)
            actions = [budget.observe(_turn()) for _ in range(limit)]
            self.assertEqual(actions[-1], "stop")

    def test_falls_back_to_assistant_message_without_turn_start(self) -> None:
        budget = stop_policy.TurnBudget(3)
        self.assertIsNone(budget.observe({"type": "tool.execution_complete"}))
        self.assertEqual(budget.observe(_turn("assistant.message")), "warn")
        self.assertEqual(budget.observe(_turn("assistant.message")), "warn")
        self.assertEqual(budget.observe(_turn("assistant.message")), "stop")

    def test_turn_start_wins_over_message(self) -> None:
        budget = stop_policy.TurnBudget(10)
        budget.observe(_turn())
        budget.observe(_turn("assistant.message"))
        self.assertEqual(budget.count, 1)

    def test_wrap_up_text_names_budget(self) -> None:
        budget = stop_policy.TurnBudget(7)
        budget.observe(_turn())
        text = budget.wrap_up_text()
        self.assertIn("1 of 7", text)
        self.assertIn("result.json", text)


class TurnBudgetConfigTests(unittest.TestCase):
    def _settings(self, payload: dict) -> Settings:
        home = Path(tempfile.mkdtemp())
        config = home / "system" / "config"
        config.mkdir(parents=True)
        (config / "org.json").write_text(json.dumps(payload), encoding="utf-8")
        return Settings(home=home, env={})

    def test_unset_is_disabled(self) -> None:
        self.assertEqual(stop_policy.turn_budget_for(self._settings({})), 0)

    def test_zero_is_disabled(self) -> None:
        settings = self._settings({"stop_policy": {"turn_budget": 0}})
        self.assertEqual(stop_policy.turn_budget_for(settings), 0)

    def test_positive_value_is_read(self) -> None:
        settings = self._settings({"stop_policy": {"turn_budget": 12}})
        self.assertEqual(stop_policy.turn_budget_for(settings), 12)

    def test_env_override(self) -> None:
        home = Path(tempfile.mkdtemp())
        os.environ["AGENTS_TURN_BUDGET"] = "9"
        try:
            self.assertEqual(stop_policy.turn_budget_for(Settings(home=home, env={})), 9)
        finally:
            del os.environ["AGENTS_TURN_BUDGET"]


class InBandNoticeConfigTests(unittest.TestCase):
    def _settings(self, payload: dict) -> Settings:
        home = Path(tempfile.mkdtemp())
        config = home / "system" / "config"
        config.mkdir(parents=True)
        (config / "org.json").write_text(json.dumps(payload), encoding="utf-8")
        return Settings(home=home, env={})

    def test_unset_is_off(self) -> None:
        self.assertFalse(stop_policy.in_band_notices(self._settings({})))

    def test_org_flag_enables(self) -> None:
        settings = self._settings({"stop_policy": {"in_band_notices": True}})
        self.assertTrue(stop_policy.in_band_notices(settings))

    def test_false_and_typos_stay_off(self) -> None:
        for value in (False, "0", "yes-please"):
            settings = self._settings({"stop_policy": {"in_band_notices": value}})
            self.assertFalse(stop_policy.in_band_notices(settings), value)

    def test_env_override(self) -> None:
        home = Path(tempfile.mkdtemp())
        os.environ["AGENTS_STOP_IN_BAND_NOTICES"] = "1"
        try:
            self.assertTrue(
                stop_policy.in_band_notices(Settings(home=home, env={}))
            )
        finally:
            del os.environ["AGENTS_STOP_IN_BAND_NOTICES"]


class ClassifyTurnBudgetTests(unittest.TestCase):
    def test_turn_budget_is_a_stop_cause(self) -> None:
        self.assertIn(stop_policy.TURN_BUDGET, stop_policy.STOP_CAUSES)
        self.assertEqual(
            stop_policy.classify_exit(1, turn_budget=True), stop_policy.TURN_BUDGET
        )
        self.assertEqual(
            stop_policy.classify_exit(137, turn_budget=True), stop_policy.TURN_BUDGET
        )
        self.assertIsNone(stop_policy.classify_exit(0))


def _main_turn(turn_id) -> dict:
    return {"type": "assistant.turn_start", "data": {"turnId": str(turn_id)}}


def _subagent_turn(agent_id: str, parent_call: str, turn_id) -> dict:
    return {
        "type": "assistant.turn_start",
        "agentId": agent_id,
        "data": {"turnId": str(turn_id), "parentToolCallId": parent_call},
    }


def _subagent_started(agent_id: str, call_id: str, name: str = "worker-a") -> dict:
    return {
        "type": "subagent.started",
        "agentId": agent_id,
        "data": {
            "toolCallId": call_id,
            "agentName": "general-purpose",
            "agentDisplayName": name,
        },
    }


class TurnBudgetSubagentTests(unittest.TestCase):
    """Subagent turns never charge the parent's limit and are counted apart."""

    def test_interleaved_subagent_turns_do_not_consume_parent_budget(self) -> None:
        budget = stop_policy.TurnBudget(5)
        events = [
            _main_turn(0),
            _subagent_started("agent-a", "call_a"),
            _subagent_turn("agent-a", "call_a", 0),
            _subagent_turn("agent-a", "call_a", 1),
            _main_turn(1),
            _subagent_started("agent-b", "call_b", "worker-b"),
            _subagent_turn("agent-b", "call_b", 0),
            _main_turn(2),
            _main_turn(3),
            _main_turn(4),
        ]
        actions = [budget.observe(event) for event in events]
        self.assertEqual([action for action in actions if action], ["warn", "warn", "stop"])
        self.assertEqual(budget.count, 5)
        self.assertEqual(budget.subagent_turns, 3)
        self.assertEqual(budget.subagent_turns_by_agent, {"agent-a": 2, "agent-b": 1})
        # The 60-main + 59-subagent shape that died at the 120 limit in
        # run_17982901559939f0386 must stop at 60 main turns only.
        long_budget = stop_policy.TurnBudget(120)
        for index in range(60):
            self.assertIsNone(long_budget.observe(_main_turn(index)))
        for index in range(59):
            agent = f"worker-{index % 4}"
            self.assertIsNone(
                long_budget.observe(_subagent_turn(agent, f"call_{index % 4}", index))
            )
        self.assertEqual(long_budget.count, 60)
        self.assertEqual(long_budget.subagent_turns, 59)
        self.assertEqual(long_budget.observe(_main_turn(60)), None)

    def test_parent_tool_call_marker_alone_marks_subagent_turn(self) -> None:
        budget = stop_policy.TurnBudget(2)
        budget.observe(_main_turn(0))
        event = {
            "type": "assistant.turn_start",
            "data": {"turnId": "0", "parentToolCallId": "call_child"},
        }
        self.assertIsNone(budget.observe(event))
        self.assertEqual(budget.count, 1)
        self.assertEqual(budget.subagent_turns, 1)

    def test_data_agent_id_marks_subagent_turn(self) -> None:
        budget = stop_policy.TurnBudget(2)
        budget.observe(_main_turn(0))
        self.assertIsNone(
            budget.observe(
                {
                    "type": "assistant.turn_start",
                    "data": {"turnId": "0", "agentId": "agent-data"},
                }
            )
        )
        self.assertEqual(budget.count, 1)
        self.assertEqual(budget.subagent_turns_by_agent, {"agent-data": 1})

    def test_subagent_turn_start_does_not_suppress_main_message_fallback(self) -> None:
        budget = stop_policy.TurnBudget(2)
        self.assertIsNone(budget.observe(_subagent_turn("agent-a", "call_a", 0)))
        self.assertEqual(budget.count, 0)
        self.assertEqual(
            budget.observe({"type": "assistant.message", "data": {"turnId": "0"}}),
            "warn",
        )
        self.assertEqual(budget.count, 1)

    def test_closure_events_name_only_open_subagents_turns_and_tools(self) -> None:
        budget = stop_policy.TurnBudget(3)
        budget.observe(_main_turn(0))
        budget.observe(
            {
                "type": "tool.execution_start",
                "data": {"toolCallId": "tool_main", "toolName": "view"},
            }
        )
        budget.observe(_subagent_started("agent-a", "call_a"))
        budget.observe(_subagent_turn("agent-a", "call_a", 0))
        budget.observe(
            {
                "type": "tool.execution_start",
                "agentId": "agent-a",
                "data": {"toolCallId": "tool_a", "toolName": "bash"},
            }
        )
        budget.observe(_subagent_started("agent-b", "call_b", "worker-b"))
        budget.observe(
            {
                "type": "subagent.completed",
                "agentId": "agent-b",
                "data": {"toolCallId": "call_b"},
            }
        )
        budget.observe(
            {
                "type": "tool.execution_complete",
                "agentId": "agent-a",
                "data": {"toolCallId": "tool_a"},
            }
        )
        budget.observe(
            {
                "type": "assistant.turn_end",
                "agentId": "agent-a",
                "data": {"turnId": "0", "parentToolCallId": "call_a"},
            }
        )
        events = budget.closure_events(stop_policy.TURN_BUDGET)
        self.assertEqual(budget.closure_events(stop_policy.TURN_BUDGET), [])
        self.assertEqual(
            [event["type"] for event in events],
            ["tool.execution_complete", "assistant.turn_end", "subagent.completed"],
        )
        tool_event, turn_event, subagent_event = events
        self.assertEqual(tool_event["data"]["toolCallId"], "tool_main")
        self.assertFalse(tool_event["data"]["success"])
        self.assertTrue(tool_event["data"]["cancelled"])
        self.assertNotIn("agentId", tool_event)
        self.assertTrue(turn_event["data"]["cancelled"])
        self.assertEqual(turn_event["data"]["turnId"], "0")
        self.assertNotIn("agentId", turn_event)
        self.assertEqual(subagent_event["agentId"], "agent-a")
        self.assertEqual(subagent_event["data"]["toolCallId"], "call_a")
        self.assertTrue(subagent_event["data"]["cancelled"])


class TurnBudgetTelemetryTests(unittest.TestCase):
    """run_telemetry stays consistent with the budget's main-only counter."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        self.message_id = inbox.enqueue(
            self.conn,
            Envelope.from_dict(
                {
                    "to": "ops",
                    "from": "main",
                    "type": "task",
                    "subject": "telemetry",
                    "body": "run",
                }
            ),
            inbox.Mailbox(self.settings.mail_dir),
            ["ops"],
        )
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, project, mode, status, transcript_path, started_at)"
            " VALUES ('run_sub', ?, 'ops', NULL, 'job', 'running', ?, ?)",
            (self.message_id, str(self.home / "t.jsonl"), db.iso()),
        )

    def _insert(self, seq: int, event: dict, ts: str = "2026-12-26T13:00:00Z") -> None:
        event.setdefault("timestamp", ts)
        self.conn.execute(
            "INSERT INTO events(run_id, seq, ts, type, agent_id, payload)"
            " VALUES ('run_sub', ?, ?, ?, ?, ?)",
            (
                seq,
                ts,
                event["type"],
                stop_policy.event_agent_id(event),
                json.dumps(event),
            ),
        )

    def _seed_interleaved(self) -> None:
        for seq, event in enumerate(
            [
                _main_turn(0),
                _subagent_started("agent-a", "call_a"),
                _subagent_turn("agent-a", "call_a", 0),
                _subagent_turn("agent-a", "call_a", 1),
                _main_turn(1),
                _subagent_turn("agent-a", "call_a", 2),
                _main_turn(2),
            ],
            start=1,
        ):
            self._insert(seq, event)

    def test_live_event_fold_reports_main_turns_and_subagent_turns(self) -> None:
        self._seed_interleaved()
        state = run_telemetry._event_state(self.conn, "run_sub")
        self.assertEqual(state["turn_starts"], 3)
        self.assertEqual(state["subagent_turn_starts"], 3)
        self.assertEqual(state["turn_id"], "2")
        turn_starts, subagent_turns, turn_id = run_telemetry._turn_state_full(
            self.conn, "run_sub"
        )
        self.assertEqual((turn_starts, subagent_turns, turn_id), (3, 3, "2"))
        telemetry = run_telemetry.for_run(
            self.conn,
            self.settings,
            {"id": "run_sub", "status": "running", "mode": "job"},
        )
        self.assertEqual(telemetry["turns"], 3)
        self.assertEqual(telemetry["subagent_turns"], 3)
        self.assertEqual(telemetry["turn_id"], "2")
        self.assertEqual(telemetry["timing"]["turn_count"], 3)
        self.assertEqual([turn["turn_id"] for turn in telemetry["timing"]["turns"]],
                         ["0", "1", "2"])

    def test_usage_file_path_uses_the_same_main_only_turn_state(self) -> None:
        self._seed_interleaved()
        out_dir = self.settings.out_dir / "run_sub"
        out_dir.mkdir(parents=True)
        (out_dir / "usage.json").write_text(
            json.dumps(
                {
                    "lastCallInputTokens": 10,
                    "lastCallOutputTokens": 2,
                    "modelMetrics": {
                        "m": {
                            "requests": {"count": 1},
                            "usage": {"inputTokens": 10, "outputTokens": 2},
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        telemetry = run_telemetry.for_run(
            self.conn,
            self.settings,
            {"id": "run_sub", "status": "running", "mode": "job"},
        )
        self.assertEqual(telemetry["turns"], 3)
        self.assertEqual(telemetry["subagent_turns"], 3)
        self.assertEqual(telemetry["turn_id"], "2")


class TurnBudgetJobStopTests(unittest.TestCase):
    """A turn_budget stop closes active subagents and in-flight tools."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        config = self.home / "system" / "config"
        config.mkdir(parents=True)
        (config / "org.json").write_text(
            json.dumps({"stop_policy": {"turn_budget": 4}}), encoding="utf-8"
        )
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        self.message_id = inbox.enqueue(
            self.conn,
            Envelope.from_dict(
                {
                    "to": "ops",
                    "from": "main",
                    "type": "task",
                    "subject": "turn budget with subagents",
                    "body": "run",
                }
            ),
            inbox.Mailbox(self.settings.mail_dir),
            ["ops"],
        )

    def test_stop_ignores_subagent_turns_and_closes_open_work(self) -> None:
        events = [
            _main_turn(0),
            {"type": "assistant.turn_end", "data": {"turnId": "0"}},
            {
                "type": "tool.execution_start",
                "data": {"toolCallId": "tool_main", "toolName": "view"},
            },
            _subagent_started("agent-a", "call_a"),
            _subagent_started("agent-b", "call_b", "worker-b"),
            {
                "type": "subagent.completed",
                "agentId": "agent-b",
                "data": {"toolCallId": "call_b"},
            },
            _subagent_turn("agent-a", "call_a", 0),
            {
                "type": "assistant.turn_end",
                "agentId": "agent-a",
                "data": {"turnId": "0", "parentToolCallId": "call_a"},
            },
            {
                "type": "tool.execution_start",
                "agentId": "agent-a",
                "data": {"toolCallId": "tool_a", "toolName": "bash"},
            },
            _subagent_turn("agent-a", "call_a", 1),
            _main_turn(1),
            {"type": "assistant.turn_end", "data": {"turnId": "1"}},
            _main_turn(2),
            {"type": "assistant.turn_end", "data": {"turnId": "2"}},
            _main_turn(3),
        ]
        script = self.home / "events.py"
        script.write_text(
            "import json, time\n"
            f"events = {json.dumps(events)}\n"
            "for event in events:\n"
            "    print(json.dumps(event), flush=True)\n"
            "time.sleep(30)\n",
            encoding="utf-8",
        )
        out_dir = self.settings.out_dir / "run_stop"
        out_dir.mkdir(parents=True)
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, project, mode, status, transcript_path, started_at)"
            " VALUES ('run_stop', ?, 'ops', NULL, 'job', 'running', ?, ?)",
            (self.message_id, str(self.home / "stop.jsonl"), db.iso()),
        )
        log = self.home / "job.log"
        log.write_text("", encoding="utf-8")
        result = runner._execute_job(
            conn=self.conn,
            settings=self.settings,
            argv=[sys.executable, str(script)],
            prompt="",
            cwd=self.home,
            env={"PATH": "/usr/bin:/bin"},
            log_path=log,
            transcript_path=self.home / "stop.jsonl",
            usage_path=self.home / "usage.json",
            run_id="run_stop",
            message={"id": self.message_id},
            timeout=10,
            on_start=None,
            result_path=out_dir / "result.json",
            kill_grace=0.3,
        )
        self.assertEqual(result.stop_cause, "turn_budget")
        self.assertEqual(result.turns, 4)
        self.assertEqual(result.turn_budget["turns"], 4)
        self.assertEqual(result.turn_budget["subagent_turns"], 2)
        self.assertEqual(
            result.turn_budget["subagent_turns_by_agent"], {"agent-a": 2}
        )
        audit = self.conn.execute(
            "SELECT detail_json FROM audit WHERE target = 'run_stop'"
            " AND action = 'run.turn_budget'"
        ).fetchone()
        detail = json.loads(audit["detail_json"])
        self.assertEqual(detail["turns"], 4)
        self.assertEqual(detail["limit"], 4)
        self.assertEqual(detail["subagent_turns"], 2)

        rows = self.conn.execute(
            "SELECT type, payload FROM events WHERE run_id = 'run_stop'"
            " AND type IN ('subagent.completed', 'tool.execution_complete', 'assistant.turn_end')"
            " AND json_extract(payload, '$.data.cancelled') = 1"
        ).fetchall()
        by_type: dict[str, list[dict]] = {}
        for row in rows:
            by_type.setdefault(row["type"], []).append(json.loads(row["payload"]))
        self.assertEqual(len(by_type.get("subagent.completed", [])), 1)
        sub_closed = by_type["subagent.completed"][0]
        self.assertEqual(sub_closed["agentId"], "agent-a")
        self.assertEqual(sub_closed["data"]["toolCallId"], "call_a")
        self.assertTrue(sub_closed["data"]["cancelled"])
        self.assertEqual(sub_closed["data"]["stop_cause"], "turn_budget")
        self.assertEqual(
            sorted(
                event["data"]["toolCallId"]
                for event in by_type.get("tool.execution_complete", [])
            ),
            ["tool_a", "tool_main"],
        )
        for event in by_type["tool.execution_complete"]:
            self.assertFalse(event["data"]["success"])
            self.assertTrue(event["data"]["cancelled"])
        open_turns = [
            (event.get("agentId"), event["data"].get("turnId"))
            for event in by_type.get("assistant.turn_end", [])
        ]
        self.assertEqual(sorted(open_turns, key=str), sorted(
            [(None, "3"), ("agent-a", "1")], key=str
        ))
        self.assertIsNone(runner.transcript_truncation(self.home / "stop.jsonl"))


if __name__ == "__main__":
    unittest.main()
