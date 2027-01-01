"""SI-119: run-level tool-result budget that evicts the oldest result first."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import context_budget, metrics  # noqa: E402
from agentsctl.context_budget import ContextBudget  # noqa: E402


def _short_tmp():
    """A temp dir with a short path, independent of the host's TMPDIR."""
    base = "/tmp" if os.path.isdir("/tmp") and os.access("/tmp", os.W_OK) else None
    return tempfile.TemporaryDirectory(dir=base, prefix="tb-")


def _event(call_id: str, content: str, tool: str = "bash") -> dict:
    return {
        "type": "tool.execution_complete",
        "data": {"toolCallId": call_id, "result": {"content": content}},
    }


def _start(call_id: str, tool: str = "bash") -> dict:
    return {"type": "tool.execution_start", "data": {"toolCallId": call_id, "toolName": tool}}


class RunBudgetEvictionTests(unittest.TestCase):
    def test_newest_result_is_kept_and_the_oldest_is_spilled(self) -> None:
        with _short_tmp() as tmp:
            budget = ContextBudget(600, spill_dir=tmp, evict_oldest=True)
            names: dict[str, str] = {}
            first = _event("c1", "a" * 400)
            second = _event("c2", "b" * 400)
            third = _event("c3", "c" * 400)
            survivors = []
            for index, event in enumerate((first, second, third)):
                names[f"c{index + 1}"] = "bash"
                audit = context_budget.truncate_tool_event(event, budget, names)
                survivors.append(audit)

            # The newest result is byte-identical; the older ones are stubs.
            self.assertEqual("c" * 400, third["data"]["result"]["content"])
            self.assertIn("[tool result evicted: 400 bytes at ", first["data"]["result"]["content"])
            self.assertIn("c1", first["data"]["result"]["content"])
            self.assertEqual(2, budget.evicted_calls)
            self.assertEqual(800, budget.evicted_bytes)
            self.assertLessEqual(budget.kept_bytes, 600)

            # Each eviction is attributed to the call that triggered it and
            # its spill path resolves to the evicted bytes, oldest first.
            self.assertEqual("c1", survivors[1]["data"]["evicted"][0]["callId"])
            triggering = survivors[2]
            self.assertIsNotNone(triggering)
            self.assertEqual(1, len(triggering["data"]["evicted"]))
            self.assertEqual("c2", triggering["data"]["evicted"][0]["callId"])
            first_spill = Path(survivors[1]["data"]["evicted"][0]["spill_path"])
            second_spill = Path(triggering["data"]["evicted"][0]["spill_path"])
            self.assertEqual(b"a" * 400, first_spill.read_bytes())
            self.assertEqual(b"b" * 400, second_spill.read_bytes())

    def test_an_oversized_newest_result_still_truncates_only_itself(self) -> None:
        with _short_tmp() as tmp:
            budget = ContextBudget(150, spill_dir=tmp, evict_oldest=True)
            names = {"c1": "bash", "c2": "bash"}
            first = _event("c1", "x" * 100)
            context_budget.truncate_tool_event(first, budget, names)
            second = _event("c2", "y" * 400)
            audit = context_budget.truncate_tool_event(second, budget, names)

            # The old result was evicted to make room, but one result larger
            # than the whole ceiling still has to be cut; only its own tail is
            # lost and the marker names the omitted bytes.
            self.assertEqual(1, budget.evicted_calls)
            self.assertIn("[tool result evicted: 100 bytes at ", first["data"]["result"]["content"])
            kept = second["data"]["result"]["content"]
            self.assertTrue(kept.startswith("y" * 60), kept[:80])
            self.assertIn("[elided ", kept)
            self.assertIsNotNone(audit)

    def test_evict_mode_is_off_by_default(self) -> None:
        budget = ContextBudget(10)
        self.assertFalse(budget.evict_oldest)
        first, _ = budget.feed("a" * 4)
        second, omitted = budget.feed("b" * 20)
        self.assertEqual("aaaa", first)
        self.assertEqual(14, omitted)
        self.assertEqual(0, budget.evicted_calls)

    def test_budget_for_reads_the_host_toggle(self) -> None:
        settings = types.SimpleNamespace(context_max_bytes=100, context_evict_oldest=True)
        self.assertTrue(context_budget.budget_for(settings, types.SimpleNamespace()).evict_oldest)
        off = types.SimpleNamespace(context_max_bytes=100, context_evict_oldest=False)
        self.assertFalse(context_budget.budget_for(off, types.SimpleNamespace()).evict_oldest)


class HistoryRunBudgetTests(unittest.TestCase):
    def _history(self, turns: int, payload: str) -> list[dict]:
        history: list[dict] = [{"type": "user.message", "data": {"content": "the ask"}}]
        for turn in range(turns):
            call_id = f"c{turn}"
            history.append(_start(call_id))
            history.append(_event(call_id, payload))
            history.append(
                {"type": "assistant.message", "data": {"content": f"turn {turn} reply"}}
            )
        return history

    def test_caps_total_bytes_and_evicts_the_oldest_first(self) -> None:
        payload = "z" * 1000
        history = self._history(6, payload)
        with tempfile.TemporaryDirectory() as tmp:
            bounded, stats = context_budget.budget_history(
                history, max_bytes=2500, spill_dir=tmp
            )

            self.assertEqual(6, stats["tool_results"])
            self.assertEqual(4, stats["evicted"])
            self.assertEqual(4000, stats["evicted_bytes"])
            self.assertLessEqual(stats["kept_bytes"], 2500)
            self.assertEqual(4, stats["spill_files"])
            self.assertEqual(0, stats["unresolved_spills"])

            # The two newest results survive verbatim and the conversation
            # structure (user/assistant text) is untouched: it still answers.
            self.assertEqual(payload, bounded[-2]["data"]["result"]["content"])
            self.assertEqual("the ask", bounded[0]["data"]["content"])
            self.assertEqual("turn 5 reply", bounded[-1]["data"]["content"])
            self.assertIn(
                "[tool result evicted: 1000 bytes at ",
                bounded[2]["data"]["result"]["content"],
            )
            # Eviction is oldest-first: c0 and c1 go before c2 and c3.
            for index in range(4):
                self.assertIn(
                    f"call c{index}",
                    bounded[3 * index + 2]["data"]["result"]["content"],
                )
            for item in stats["spills"]:
                path = Path(item["spill_path"])
                self.assertTrue(path.is_file())
                self.assertEqual(1000, len(path.read_bytes()))

            # The input fixture was not mutated.
            self.assertEqual(payload, history[2]["data"]["result"]["content"])

    def test_zero_limit_disables_the_cap(self) -> None:
        history = self._history(3, "q" * 100)
        bounded, stats = context_budget.budget_history(history, max_bytes=0)
        self.assertEqual(0, stats["evicted"])
        self.assertEqual([event["type"] for event in history], [event["type"] for event in bounded])

    def test_unwritable_spill_still_enforces_the_cap(self) -> None:
        history = self._history(3, "q" * 100)
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "not-a-dir"
            blocker.write_text("x", encoding="utf-8")
            bounded, stats = context_budget.budget_history(
                history, max_bytes=200, spill_dir=blocker
            )
            self.assertLessEqual(stats["kept_bytes"], 200)
            self.assertGreater(stats["evicted"], 0)
            self.assertEqual(stats["evicted"], stats["unresolved_spills"])
            self.assertIn("[tool result evicted:", bounded[2]["data"]["result"]["content"])


class ContextReportEvictionTests(unittest.TestCase):
    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE runs (id TEXT PRIMARY KEY, message_id TEXT, agent TEXT,"
            " project TEXT, status TEXT, started_at TEXT, ended_at TEXT,"
            " tokens_json TEXT, credits REAL, error TEXT)"
        )
        conn.execute(
            "CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT,"
            " seq INTEGER, ts TEXT, type TEXT, agent_id TEXT, payload TEXT)"
        )
        return conn

    def test_report_shows_evicted_bytes_and_resolves_every_spill(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            live_spill = Path(tmp) / "tool-1.log"
            live_spill.write_bytes(b"a" * 40)
            history_spill = Path(tmp) / "history-1.log"
            history_spill.write_bytes(b"b" * 60)
            conn = self._conn()
            conn.execute(
                "INSERT INTO runs (id, agent, status, started_at, tokens_json)"
                " VALUES ('run_a', 'ops', 'completed', '2026-12-11T00:00:00Z', ?)",
                (
                    json.dumps(
                        {
                            "context": {
                                "truncations": 1,
                                "seen_bytes": 100,
                                "kept_bytes": 40,
                                "evicted_calls": 1,
                                "evicted_bytes": 40,
                            },
                            "prompt": {
                                "history_evicted": 1,
                                "history_evicted_bytes": 60,
                                "history_spill_paths": [str(history_spill)],
                            },
                        }
                    ),
                ),
            )
            conn.execute(
                "INSERT INTO events (run_id, seq, ts, type, payload) VALUES"
                " ('run_a', 1, '2026-12-11T00:00:01Z', 'context.truncated', ?)",
                (
                    json.dumps(
                        {
                            "type": "context.truncated",
                            "data": {
                                "tool": "bash",
                                "bytes": 100,
                                "kept_this_call": 40,
                                "omitted_bytes": 0,
                                "evicted_bytes": 40,
                                "spill_paths": [str(live_spill)],
                            },
                        }
                    ),
                ),
            )

            data = metrics.context_report(conn, last=20)

            self.assertEqual(100, data["totals"]["evicted_bytes"])
            self.assertEqual(2, data["totals"]["evicted_calls"])
            self.assertEqual(2, data["totals"]["spill_paths"])
            self.assertEqual(0, data["totals"]["unresolved_spills"])
            rendered = metrics.render_context_report(data)
            self.assertIn("evicted=100 bytes in 2 result(s)", rendered)
            self.assertIn("unresolved=0", rendered)

    def test_report_counts_a_missing_spill_as_unresolved(self) -> None:
        conn = self._conn()
        conn.execute(
            "INSERT INTO runs (id, agent, status, started_at, tokens_json)"
            " VALUES ('run_a', 'ops', 'completed', '2026-12-11T00:00:00Z', ?)",
            (json.dumps({"context": {"evicted_bytes": 40, "evicted_calls": 1}}),),
        )
        conn.execute(
            "INSERT INTO events (run_id, seq, ts, type, payload) VALUES"
            " ('run_a', 1, '2026-12-11T00:00:01Z', 'context.truncated', ?)",
            (
                json.dumps(
                    {
                        "type": "context.truncated",
                        "data": {
                            "tool": "bash",
                            "spill_paths": ["/nonexistent/agents-spill/tool-1.log"],
                        },
                    }
                ),
            ),
        )
        data = metrics.context_report(conn, last=20)
        self.assertEqual(1, data["totals"]["unresolved_spills"])


if __name__ == "__main__":
    unittest.main()
