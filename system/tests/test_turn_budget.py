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


def _tokens(*, input_tokens: int, output_tokens: int, cache_read: int = 0) -> dict:
    return {
        "inputTokens": input_tokens,
        "outputTokens": output_tokens,
        "cacheReadTokens": cache_read,
        "cacheWriteTokens": 0,
        "reasoningTokens": 0,
    }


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

    def _write_turn_budget(self, value: int) -> None:
        config = self.home / "system" / "config"
        config.mkdir(parents=True, exist_ok=True)
        (config / "org.json").write_text(
            json.dumps({"stop_policy": {"turn_budget": value}}), encoding="utf-8"
        )

    def test_for_run_reports_configured_turn_limit(self) -> None:
        self._write_turn_budget(120)
        telemetry = run_telemetry.for_run(
            self.conn,
            self.settings,
            {"id": "run_sub", "status": "running", "mode": "job"},
        )
        self.assertEqual(telemetry["turn_limit"], 120)

    def test_for_run_reports_zero_when_budget_disabled(self) -> None:
        self._write_turn_budget(0)
        telemetry = run_telemetry.for_run(
            self.conn,
            self.settings,
            {"id": "run_sub", "status": "running", "mode": "job"},
        )
        self.assertEqual(telemetry["turn_limit"], 0)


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



class TurnBudgetSeedTests(unittest.TestCase):
    """A seeded TurnBudget continues the cumulative count of a resumed task."""

    def test_seeded_count_continues_and_stops_at_limit(self) -> None:
        budget = stop_policy.TurnBudget(5, seed=3)
        self.assertEqual(budget.count, 3)
        self.assertEqual(budget.observe(_main_turn(3)), "warn")
        self.assertIn("4 of 5", budget.wrap_up_text())
        self.assertEqual(budget.observe(_main_turn(4)), "stop")
        self.assertEqual(budget.count, 5)
        self.assertEqual(budget.detail()["turns"], 5)

    def test_seeded_count_keeps_assistant_message_fallback(self) -> None:
        budget = stop_policy.TurnBudget(3, seed=2)
        self.assertEqual(
            budget.observe({"type": "assistant.message", "data": {"turnId": "0"}}),
            "stop",
        )

    def test_seeded_subagent_turns_are_reported_but_never_charge_the_limit(self) -> None:
        budget = stop_policy.TurnBudget(
            4,
            seed=2,
            seed_subagent_turns=1,
            seed_subagent_turns_by_agent={"agent-a": 1},
        )
        self.assertIsNone(budget.observe(_subagent_turn("agent-a", "call_a", 0)))
        self.assertIsNone(budget.observe(_subagent_turn("agent-b", "call_b", 0)))
        self.assertEqual(budget.count, 2)
        self.assertEqual(budget.observe(_main_turn(1)), "warn")
        self.assertEqual(budget.observe(_main_turn(2)), "stop")
        detail = budget.detail()
        self.assertEqual(detail["turns"], 4)
        self.assertEqual(detail["subagent_turns"], 3)
        self.assertEqual(
            detail["subagent_turns_by_agent"], {"agent-a": 2, "agent-b": 1}
        )


class ResumedTurnSeedBase(unittest.TestCase):
    """Fixture with a configured turn_budget=4 and one queued task message."""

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
        self.mailbox = inbox.Mailbox(self.settings.mail_dir)
        self.message_id = self.enqueue_message("resumed turns")

    def enqueue_message(self, subject: str) -> str:
        return inbox.enqueue(
            self.conn,
            Envelope.from_dict(
                {
                    "to": "ops",
                    "from": "main",
                    "type": "task",
                    "subject": subject,
                    "body": "run",
                }
            ),
            self.mailbox,
            ["ops"],
        )

    def add_run(
        self,
        run_id: str,
        status: str,
        *,
        message_id: str | None = None,
        stop_cause: str | None = None,
        tokens: dict | None = None,
        session_id: str | None = None,
        started_at: str | None = None,
        mode: str = "job",
    ) -> None:
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, project, mode, status,"
            " stop_cause, transcript_path, started_at, session_id, tokens_json)"
            " VALUES (?, ?, 'ops', NULL, ?, ?, ?, ?, ?, ?, ?)",
            (
                run_id,
                message_id or self.message_id,
                mode,
                status,
                stop_cause,
                str(self.home / f"{run_id}.jsonl"),
                started_at or db.iso(),
                session_id,
                json.dumps(tokens) if tokens is not None else None,
            ),
        )

    def write_usage(self, run_id: str, payload: dict) -> None:
        out_dir = self.settings.out_dir / run_id
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "usage.json").write_text(json.dumps(payload), encoding="utf-8")

    def add_event(self, run_id: str, seq: int, event: dict) -> None:
        self.conn.execute(
            "INSERT INTO events(run_id, seq, ts, type, agent_id, payload)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (
                run_id,
                seq,
                db.iso(),
                event["type"],
                stop_policy.event_agent_id(event),
                json.dumps(event),
            ),
        )

    def add_turns(
        self, run_id: str, main: int, *, subagent: int = 0, start_seq: int = 1
    ) -> int:
        seq = start_seq - 1
        for turn_id in range(main):
            seq += 1
            self.add_event(run_id, seq, _main_turn(turn_id))
        for turn_id in range(subagent):
            seq += 1
            self.add_event(
                run_id, seq, _subagent_turn("agent-a", "call_a", turn_id)
            )
        return seq


class PriorResumedTurnsTests(ResumedTurnSeedBase):
    """Durable seeding from prior restarted/paused runs of the same message."""

    def test_restarted_run_seeds_main_turns_and_keeps_subagents_apart(self) -> None:
        self.add_run("run_prev", "restarted", stop_cause="restart")
        self.add_turns("run_prev", 3, subagent=2)
        seed = stop_policy.prior_resumed_turns(
            self.conn, self.message_id, excluding_run_id="run_cur"
        )
        self.assertEqual(seed["turns"], 3)
        self.assertEqual(seed["subagent_turns"], 2)
        self.assertEqual(seed["subagent_turns_by_agent"], {"agent-a": 2})

    def test_paused_run_seeds_too(self) -> None:
        self.add_run("run_paused", "paused")
        self.add_turns("run_paused", 2)
        seed = stop_policy.prior_resumed_turns(self.conn, self.message_id)
        self.assertEqual(seed["turns"], 2)

    def test_assistant_message_fallback_counts_prior_run_without_turn_boundaries(self) -> None:
        self.add_run("run_msgs", "restarted", stop_cause="restart")
        for seq, turn_id in enumerate((0, 1), start=1):
            self.add_event(
                "run_msgs",
                seq,
                {"type": "assistant.message", "data": {"turnId": str(turn_id)}},
            )
        seed = stop_policy.prior_resumed_turns(self.conn, self.message_id)
        self.assertEqual(seed["turns"], 2)

    def test_no_restart_is_a_no_op(self) -> None:
        self.add_run("run_done", "completed")
        self.add_turns("run_done", 4)
        self.add_run("run_failed", "failed")
        self.add_turns("run_failed", 2)
        other = self.enqueue_message("another task")
        self.add_run("run_other", "restarted", message_id=other, stop_cause="restart")
        self.add_turns("run_other", 3)
        seed = stop_policy.prior_resumed_turns(
            self.conn, self.message_id, excluding_run_id="run_cur"
        )
        self.assertEqual(seed, {"turns": 0, "subagent_turns": 0, "subagent_turns_by_agent": {}})

    def test_current_run_id_is_excluded(self) -> None:
        self.add_run("run_cur", "restarted", stop_cause="restart")
        self.add_turns("run_cur", 3)
        seed = stop_policy.prior_resumed_turns(
            self.conn, self.message_id, excluding_run_id="run_cur"
        )
        self.assertEqual(seed["turns"], 0)


class ResumedTurnRunnerTests(ResumedTurnSeedBase):
    """The runner seeds the TurnBudget from prior restarted/paused runs."""

    def _run_script(self, run_id: str, turns: int) -> runner.ExecResult:
        out_dir = self.settings.out_dir / run_id
        out_dir.mkdir(parents=True)
        self.add_run(run_id, "running")
        script = self.home / f"{run_id}.py"
        script.write_text(
            "import json, time\n"
            f"for i in range({turns}):\n"
            "    print(json.dumps({'type': 'assistant.turn_start',"
            " 'data': {'turnId': str(i)}}), flush=True)\n"
            "time.sleep(30)\n",
            encoding="utf-8",
        )
        log = self.home / f"{run_id}.log"
        log.write_text("", encoding="utf-8")
        return runner._execute_job(
            conn=self.conn,
            settings=self.settings,
            argv=[sys.executable, str(script)],
            prompt="",
            cwd=self.home,
            env={"PATH": "/usr/bin:/bin"},
            log_path=log,
            transcript_path=self.home / f"{run_id}.jsonl",
            usage_path=self.home / f"{run_id}-usage.json",
            run_id=run_id,
            message={"id": self.message_id},
            timeout=10,
            on_start=None,
            result_path=out_dir / "result.json",
            kill_grace=0.3,
        )

    def _turn_budget_warnings(self, run_id: str) -> list[dict]:
        warnings = []
        for row in self.conn.execute(
            "SELECT payload FROM events WHERE run_id = ?"
            " AND type = 'session.warning' ORDER BY seq",
            (run_id,),
        ):
            data = json.loads(row["payload"]).get("data") or {}
            if "turn_budget" in data:
                warnings.append(data["turn_budget"])
        return warnings

    def test_turn_budget_for_run_seeds_from_prior_restarted_run(self) -> None:
        self.add_run("run_prev", "restarted", stop_cause="restart")
        self.add_turns("run_prev", 3, subagent=2)
        budget = runner._turn_budget_for_run(
            self.conn, self.settings, {"id": self.message_id}, "run_cur"
        )
        self.assertEqual(budget.limit, 4)
        self.assertEqual(budget.count, 3)
        self.assertEqual(budget.subagent_turns, 2)

    def test_turn_budget_for_run_no_restart_starts_at_zero(self) -> None:
        self.add_run("run_done", "completed")
        self.add_turns("run_done", 3)
        budget = runner._turn_budget_for_run(
            self.conn, self.settings, {"id": self.message_id}, "run_cur"
        )
        self.assertEqual(budget.count, 0)
        self.assertEqual(budget.subagent_turns, 0)

    def test_resumed_job_run_starts_at_prior_turn_count_and_stops(self) -> None:
        self.add_run("run_prev", "restarted", stop_cause="restart")
        self.add_turns("run_prev", 2, subagent=4)
        result = self._run_script("run_resumed", 6)
        self.assertEqual(result.stop_cause, "turn_budget")
        self.assertEqual(result.turns, 4)
        self.assertEqual(result.turn_budget["turns"], 4)
        self.assertEqual(result.turn_budget["limit"], 4)
        self.assertEqual(result.turn_budget["subagent_turns"], 4)
        # seed 2: the first emitted turn is count 3 (warn) and the second is 4 (stop)
        self.assertEqual(
            [item["turns"] for item in self._turn_budget_warnings("run_resumed")], [3]
        )
        audit = self.conn.execute(
            "SELECT detail_json FROM audit WHERE target = 'run_resumed'"
            " AND action = 'run.turn_budget'"
        ).fetchone()
        detail = json.loads(audit["detail_json"])
        self.assertEqual(detail["turns"], 4)
        self.assertEqual(detail["limit"], 4)

    def test_normal_job_run_keeps_fresh_budget(self) -> None:
        self.add_run("run_done", "completed")
        self.add_turns("run_done", 2)
        result = self._run_script("run_normal", 5)
        self.assertEqual(result.stop_cause, "turn_budget")
        self.assertEqual(result.turns, 4)
        self.assertEqual(
            [item["turns"] for item in self._turn_budget_warnings("run_normal")],
            [2, 3],
        )


class ResumedTurnTelemetryTests(ResumedTurnSeedBase):
    """Telemetry reports the cumulative resumed turn count, not a reset."""

    def test_live_telemetry_adds_prior_restarted_turns(self) -> None:
        self.add_run("run_prev", "restarted", stop_cause="restart")
        self.add_turns("run_prev", 3, subagent=2)
        self.add_run("run_cur", "running")
        self.add_event("run_cur", 1, _main_turn(0))
        telemetry = run_telemetry.for_run(
            self.conn,
            self.settings,
            {"id": "run_cur", "status": "running", "mode": "job"},
        )
        self.assertEqual(telemetry["turns"], 4)
        self.assertEqual(telemetry["turn_seed"], 3)
        self.assertEqual(telemetry["subagent_turns"], 2)
        self.assertEqual(telemetry["turn_limit"], 4)

    def test_no_restart_telemetry_is_unchanged(self) -> None:
        self.add_run("run_done", "completed")
        self.add_turns("run_done", 3)
        self.add_run("run_cur", "running")
        self.add_event("run_cur", 1, _main_turn(0))
        telemetry = run_telemetry.for_run(
            self.conn,
            self.settings,
            {"id": "run_cur", "status": "running", "mode": "job"},
        )
        self.assertEqual(telemetry["turns"], 1)
        self.assertEqual(telemetry["turn_seed"], 0)
        self.assertEqual(telemetry["subagent_turns"], 0)

    def test_non_live_telemetry_reports_the_resumed_seed(self) -> None:
        self.add_run("run_prev", "restarted", stop_cause="restart")
        self.add_turns("run_prev", 3, subagent=2)
        self.add_run("run_cur", "completed")
        self.add_event("run_cur", 1, _main_turn(0))
        telemetry = run_telemetry.for_run(
            self.conn,
            self.settings,
            {"id": "run_cur", "status": "completed", "mode": "job"},
        )
        self.assertEqual(telemetry["turns"], 4)
        self.assertEqual(telemetry["turn_seed"], 3)
        self.assertEqual(telemetry["subagent_turns"], 2)


class ResumedTokenTelemetryTests(ResumedTurnSeedBase):
    """Resumed token totals continue across prior runs, counted cache-once."""

    def test_resumed_run_seeds_tokens_from_prior_restarted_and_paused_runs(self) -> None:
        self.add_run(
            "run_prev1", "restarted", stop_cause="restart",
            started_at="2027-01-01T01:00:00Z",
            tokens=_tokens(input_tokens=100, output_tokens=10, cache_read=80),
        )
        self.add_run(
            "run_prev2", "paused",
            started_at="2027-01-01T02:00:00Z",
            tokens=_tokens(input_tokens=200, output_tokens=20, cache_read=160),
        )
        self.add_run(
            "run_cur", "completed",
            started_at="2027-01-01T03:00:00Z",
            tokens=_tokens(input_tokens=50, output_tokens=5, cache_read=40),
        )
        telemetry = run_telemetry.for_run(
            self.conn, self.settings,
            {"id": "run_cur", "status": "completed", "mode": "job"},
        )
        # 110 + 220 + 55; cacheReadTokens is inside inputTokens (counted once).
        self.assertEqual(telemetry["usage"]["running_total"], 385)
        unseeded = run_telemetry.for_run(
            self.conn, self.settings,
            {"id": "run_cur", "status": "completed", "mode": "job"},
            seed_tokens=False,
        )
        self.assertEqual(unseeded["usage"]["running_total"], 55)

    def test_no_restart_run_token_total_is_unchanged(self) -> None:
        self.add_run(
            "run_done", "completed",
            started_at="2027-01-01T01:00:00Z",
            tokens=_tokens(input_tokens=1000, output_tokens=100, cache_read=800),
        )
        self.add_run(
            "run_cur", "running",
            started_at="2027-01-01T02:00:00Z",
        )
        self.add_event("run_cur", 1, {
            "type": "assistant.message",
            "data": {"turnId": "0", "inputTokens": 100, "outputTokens": 10},
        })
        telemetry = run_telemetry.for_run(
            self.conn, self.settings,
            {"id": "run_cur", "status": "running", "mode": "job"},
        )
        self.assertEqual(telemetry["usage"]["running_total"], 110)
        self.assertEqual(telemetry["turn_seed"], 0)

    def test_chained_legacy_restart_snapshots_sum_without_double_counting(self) -> None:
        self.add_run(
            "run_r1", "restarted", stop_cause="restart", session_id="sess-a",
            started_at="2027-01-01T01:00:00Z",
            tokens=_tokens(input_tokens=100, output_tokens=10, cache_read=80),
        )
        self.write_usage("run_r1", {
            "sessionStartTime": "2027-01-01T01:00:01.000Z",
            "modelMetrics": {"m": {"usage": {
                "inputTokens": 100, "outputTokens": 10, "cacheReadTokens": 80,
            }}},
        })
        self.add_run(
            "run_r2", "restarted", stop_cause="restart", session_id="sess-a",
            started_at="2027-01-01T02:00:00Z",
            # Legacy suspend row stored the whole session cumulative total.
            tokens=_tokens(input_tokens=300, output_tokens=30, cache_read=240),
        )
        self.write_usage("run_r2", {
            "sessionStartTime": "2027-01-01T01:00:01.000Z",
            "modelMetrics": {"m": {"usage": {
                "inputTokens": 300, "outputTokens": 30, "cacheReadTokens": 240,
            }}},
        })
        self.add_run(
            "run_cur", "completed", session_id="sess-a",
            started_at="2027-01-01T03:00:00Z",
            tokens=_tokens(input_tokens=50, output_tokens=5, cache_read=40),
        )
        telemetry = run_telemetry.for_run(
            self.conn, self.settings,
            {"id": "run_cur", "status": "completed", "mode": "job"},
        )
        # run_r1 110 + run_r2 delta 220 + current 55 = 385, never 110+330+55.
        self.assertEqual(telemetry["usage"]["running_total"], 385)
        increments = []
        for rid, status in (
            ("run_r1", "restarted"),
            ("run_r2", "restarted"),
            ("run_cur", "completed"),
        ):
            hist = run_telemetry.for_run(
                self.conn, self.settings,
                {"id": rid, "status": status, "mode": "job"},
                seed_tokens=False,
            )
            increments.append(hist["usage"]["running_total"])
        # History sums the per-run increments to the same task total.
        self.assertEqual(increments, [110, 220, 55])
        self.assertEqual(sum(increments), 385)

    def test_live_resumed_event_fold_includes_prior_tokens(self) -> None:
        self.add_run(
            "run_prev", "restarted", stop_cause="restart",
            started_at="2027-01-01T01:00:00Z",
            tokens=_tokens(input_tokens=100, output_tokens=10, cache_read=80),
        )
        self.add_run(
            "run_cur", "running",
            started_at="2027-01-01T02:00:00Z",
        )
        self.add_event("run_cur", 1, {
            "type": "assistant.message",
            "data": {"turnId": "0", "inputTokens": 100, "outputTokens": 10},
        })
        telemetry = run_telemetry.for_run(
            self.conn, self.settings,
            {"id": "run_cur", "status": "running", "mode": "job"},
        )
        self.assertEqual(telemetry["usage"]["running_total"], 220)

    def test_live_resumed_cumulative_usage_file_is_not_double_counted(self) -> None:
        self.add_run(
            "run_prev", "restarted", stop_cause="restart", session_id="sess-b",
            started_at="2027-01-01T01:00:00Z",
            tokens=_tokens(input_tokens=100, output_tokens=10, cache_read=80),
        )
        self.add_run(
            "run_cur", "running", session_id="sess-b",
            started_at="2027-01-01T02:00:00Z",
        )
        self.write_usage("run_cur", {
            "sessionStartTime": "2027-01-01T01:00:01.000Z",
            "modelMetrics": {"m": {"usage": {
                "inputTokens": 180, "outputTokens": 20, "cacheReadTokens": 140,
            }}},
        })
        telemetry = run_telemetry.for_run(
            self.conn, self.settings,
            {"id": "run_cur", "status": "running", "mode": "job"},
        )
        self.assertEqual(telemetry["usage"]["running_total"], 200)

    def test_live_resumed_fresh_usage_file_adds_prior_tokens(self) -> None:
        self.add_run(
            "run_prev", "restarted", stop_cause="restart",
            started_at="2027-01-01T01:00:00Z",
            tokens=_tokens(input_tokens=100, output_tokens=10, cache_read=80),
        )
        self.add_run(
            "run_cur", "running",
            started_at="2027-01-01T02:00:00Z",
        )
        self.write_usage("run_cur", {
            "sessionStartTime": "2027-01-01T02:00:01.000Z",
            "modelMetrics": {"m": {"usage": {
                "inputTokens": 50, "outputTokens": 10, "cacheReadTokens": 40,
            }}},
        })
        telemetry = run_telemetry.for_run(
            self.conn, self.settings,
            {"id": "run_cur", "status": "running", "mode": "job"},
        )
        self.assertEqual(telemetry["usage"]["running_total"], 170)

    def test_suspend_token_helper_stores_per_run_delta_for_job_runs(self) -> None:
        self.add_run(
            "run_prev_susp", "completed", session_id="sess-d",
            started_at="2027-01-01T00:00:00Z",
        )
        self.write_usage("run_prev_susp", {
            "modelMetrics": {"m": {"usage": {
                "inputTokens": 80, "outputTokens": 5, "cacheReadTokens": 64,
            }}},
        })
        self.add_run(
            "run_susp", "running", session_id="sess-d",
            started_at="2027-01-01T01:00:00Z",
        )
        usage = {
            "sessionStartTime": "2027-01-01T00:00:01.000Z",
            "modelMetrics": {"m": {"usage": {
                "inputTokens": 100, "outputTokens": 10, "cacheReadTokens": 80,
            }}},
        }
        tokens = runner._summarise_usage(usage)
        delta = runner._finished_run_tokens(
            self.conn, self.settings, "run_susp", usage, tokens
        )
        self.assertEqual(delta["inputTokens"], 20)
        self.assertEqual(delta["outputTokens"], 5)
        self.assertEqual(delta["cacheReadTokens"], 16)

        self.add_run(
            "run_acp_susp", "running", session_id="sess-d", mode="acp",
            started_at="2027-01-01T01:00:00Z",
        )
        acp_tokens = runner._summarise_usage(usage)
        unchanged = runner._finished_run_tokens(
            self.conn, self.settings, "run_acp_susp", usage, acp_tokens
        )
        self.assertIs(unchanged, acp_tokens)

    def test_cache_read_is_counted_once_in_seeded_total(self) -> None:
        self.add_run(
            "run_prev", "restarted", stop_cause="restart",
            started_at="2027-01-01T01:00:00Z",
            tokens=_tokens(input_tokens=1000, output_tokens=100, cache_read=900),
        )
        self.add_run(
            "run_cur", "completed",
            started_at="2027-01-01T02:00:00Z",
            tokens=_tokens(input_tokens=500, output_tokens=50, cache_read=450),
        )
        telemetry = run_telemetry.for_run(
            self.conn, self.settings,
            {"id": "run_cur", "status": "completed", "mode": "job"},
        )
        self.assertEqual(telemetry["usage"]["running_total"], 1650)


if __name__ == "__main__":
    unittest.main()
