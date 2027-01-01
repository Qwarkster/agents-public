"""SI-173: per-turn aggregate tool-result cap with spill-backed slices.

A fixture turn with four 3 KB results keeps at most 8 KB and slices (not full
stubs) the later results with a resolving spill pointer and a ctx digest hint;
a single 5 KB result passes unchanged. Three 12 KB results under the shipped
24 KB cap keep useful slices of all three. ``context report`` shows
``turn_omitted_bytes``.

Run with:  python3 -m unittest system.tests.test_context_per_turn_budget -v
"""

from __future__ import annotations

import io
import json
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import cli, config, context_budget, metrics  # noqa: E402
from agentsctl.context_budget import ContextBudget  # noqa: E402


def _turn_start() -> dict:
    return {"type": "assistant.turn_start", "data": {}}


def _start(call_id: str, tool: str = "bash", command: str = "cat file") -> dict:
    return {
        "type": "tool.execution_start",
        "data": {
            "toolCallId": call_id,
            "toolName": tool,
            "arguments": {"command": command},
        },
    }


def _complete(call_id: str, content: str) -> dict:
    return {
        "type": "tool.execution_complete",
        "data": {"toolCallId": call_id, "result": {"content": content}},
    }


def _feed(budget: ContextBudget, events: list[dict]) -> list[dict | None]:
    names: dict[str, str] = {}
    digests: dict[str, str] = {}
    verbs: dict[str, str] = {}
    audits: list[dict | None] = []
    for event in events:
        context_budget.remember_tool(event, names, digests, verbs)
        audits.append(
            context_budget.truncate_tool_event(
                event, budget, names, digests, verbs
            )
        )
    return audits


def _spill_path(stub: str) -> Path:
    prefix = " at "
    start = stub.index(prefix) + len(prefix)
    end = stub.index(" (", start)
    return Path(stub[start:end])


class PerTurnBudgetTests(unittest.TestCase):
    def _budget(self, tmp: str) -> ContextBudget:
        return ContextBudget(
            0,
            per_tool_limit=20_000,
            per_turn_limit=8_000,
            spill_dir=tmp,
        )

    def test_four_three_kb_results_keep_at_most_eight_kb_and_slice_the_rest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            budget = self._budget(tmp)
            events = [_turn_start()]
            for index in range(1, 5):
                call_id = f"c{index}"
                events.append(_start(call_id))
                events.append(_complete(call_id, f"{index}:" + "x" * 2_998))
            audits = _feed(budget, events)
            results = [
                event
                for event in events
                if event.get("type") == "tool.execution_complete"
            ]
            kept = [
                event["data"]["result"]["content"] for event in results
            ]
            kept_total = sum(len(text.encode("utf-8")) for text in kept)
            self.assertLessEqual(kept_total, 8_000)

            # The first 3 KB result fits; later calls keep a useful head/tail
            # slice plus a marker naming the spill and the ctx digest command.
            self.assertEqual("1:" + "x" * 2_998, kept[0])
            for index in range(1, 4):
                text = kept[index]
                self.assertTrue(text.startswith(f"{index + 1}:"), text[:20])
                self.assertIn("[per-turn cap:", text)
                self.assertIn("agentsctl ctx digest", text)
                path = _spill_path(text)
                self.assertIn(str(path), text)
                self.assertTrue(path.is_file())
                self.assertEqual(
                    (f"{index + 1}:" + "x" * 2_998).encode("utf-8"),
                    path.read_bytes(),
                )

            omitted_audits = [audit for audit in audits if audit is not None]
            self.assertEqual(3, len(omitted_audits))
            self.assertGreater(budget.turn_omitted_bytes, 0)
            self.assertEqual(
                budget.turn_omitted_bytes, budget.stats()["turn_omitted_bytes"]
            )
            self.assertEqual(3, len(budget.spill_files))
            for path in budget.spill_files:
                self.assertTrue(Path(path).is_file())

    def test_three_12kb_results_keep_useful_slices_under_24kb_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            budget = ContextBudget(
                0,
                per_tool_limit=20_000,
                per_turn_limit=24_000,
                spill_dir=tmp,
            )
            events = [_turn_start()]
            payloads = []
            for index in range(1, 4):
                payload = f"{index}:" + "y" * 11_998
                payloads.append(payload.encode("utf-8"))
                events.append(_start(f"c{index}"))
                events.append(_complete(f"c{index}", payload))
            _feed(budget, events)
            kept = [
                event["data"]["result"]["content"]
                for event in events
                if event.get("type") == "tool.execution_complete"
            ]
            total = sum(len(text.encode("utf-8")) for text in kept)
            self.assertLessEqual(total, 24_000)
            # All three keep a useful slice: the first whole, the next two
            # head/tail slices that still start and end with their payload text.
            self.assertEqual(payloads[0].decode("utf-8"), kept[0])
            for index in (1, 2):
                text = kept[index]
                self.assertTrue(text.startswith(f"{index + 1}:"), text[:20])
                self.assertIn("[per-turn cap:", text)
                self.assertIn("agentsctl ctx digest", text)
                path = _spill_path(text)
                self.assertTrue(path.is_file())
                self.assertEqual(payloads[index], path.read_bytes())
            self.assertEqual(2, len(budget.spill_files))

    def test_single_five_kb_result_passes_untouched(self) -> None:
        text = "5" + "y" * 4_999
        with tempfile.TemporaryDirectory() as tmp:
            budget = self._budget(tmp)
            event = _complete("c1", text)
            audits = _feed(budget, [_turn_start(), _start("c1"), event])
            self.assertIsNone(audits[-1])
            self.assertEqual(text, event["data"]["result"]["content"])
            self.assertEqual(0, budget.turn_omitted_bytes)
            self.assertEqual(0, len(budget.spill_files))

    def test_a_new_turn_resets_the_aggregate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            budget = self._budget(tmp)
            first = _complete("c0", "x" * 5_000)
            second = _complete("c1", "a" * 5_000)
            third = _complete("c2", "b" * 5_000)
            _feed(
                budget,
                [
                    _turn_start(),
                    _start("c0"),
                    first,
                    _start("c1"),
                    second,
                    _turn_start(),
                    _start("c2"),
                    third,
                ],
            )
            # First turn keeps c0 (5 KB), then c1 (5 KB) is sliced by the
            # remaining turn budget; the new turn resets the counter so c2
            # (5 KB) is kept whole.
            self.assertEqual("x" * 5_000, first["data"]["result"]["content"])
            self.assertIn("[per-turn cap:", second["data"]["result"]["content"])
            self.assertIn("agentsctl ctx digest", second["data"]["result"]["content"])
            self.assertEqual("b" * 5_000, third["data"]["result"]["content"])
            self.assertGreater(budget.turn_omitted_bytes, 0)
            self.assertLess(budget.turn_omitted_bytes, 5_000)

    def test_assistant_message_is_the_fallback_turn_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            budget = self._budget(tmp)
            first = _complete("c1", "a" * 5_000)
            second = _complete("c2", "b" * 5_000)
            _feed(
                budget,
                [
                    _start("c1"),
                    first,
                    {"type": "assistant.message", "data": {"content": "turn 1"}},
                    _start("c2"),
                    second,
                ],
            )
            self.assertEqual("a" * 5_000, first["data"]["result"]["content"])
            self.assertEqual("b" * 5_000, second["data"]["result"]["content"])
            self.assertEqual(0, budget.turn_omitted_bytes)


class ContextReportTurnOmittedTests(unittest.TestCase):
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

    def test_report_shows_turn_omitted_bytes_in_table_and_json(self) -> None:
        conn = self._conn()
        conn.execute(
            "INSERT INTO runs (id, agent, status, started_at, tokens_json)"
            " VALUES ('run_a', 'ops', 'completed', '2026-12-16T00:00:00Z', ?)",
            (
                json.dumps(
                    {
                        "context": {
                            "truncations": 2,
                            "turn_omitted_bytes": 6_000,
                            "by_tool": {},
                            "by_verb": {},
                        }
                    }
                ),
            ),
        )
        data = metrics.context_report(conn, last=20)
        self.assertEqual(6_000, data["totals"]["turn_omitted_bytes"])
        self.assertEqual(6_000, data["runs"][0]["turn_omitted_bytes"])
        rendered = metrics.render_context_report(data)
        self.assertIn("turn_omitted_bytes=6000", rendered)
        with mock.patch(
            "agentsctl.cli._open", return_value=(None, None, conn, None)
        ):
            conn.execute("SELECT 1").fetchall()
            with mock.patch("sys.stdout", io.StringIO()) as out:
                code = cli.main(
                    ["context", "report", "--last", "20", "--format", "json"]
                )
        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(6_000, payload["totals"]["turn_omitted_bytes"])
        self.assertEqual(6_000, payload["runs"][0]["turn_omitted_bytes"])


class PerTurnConfigTests(unittest.TestCase):
    def _load(self, value):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "org.json"
            path.write_text(
                json.dumps(
                    {
                        "agents": {"main": {"role": "Lead"}},
                        "limits": {"context_max_bytes_per_turn": value},
                    }
                ),
                encoding="utf-8",
            )
            return config.Org.load(path).limits

    def test_shipped_config_parses_per_turn_limit(self) -> None:
        shipped = json.loads(
            (Path(__file__).resolve().parents[1] / "config" / "org.json").read_text(
                encoding="utf-8"
            )
        )["limits"]
        limits = self._load(shipped["context_max_bytes_per_turn"])
        self.assertEqual(limits["context_max_bytes_per_turn"], 24_000)

    def test_bad_per_turn_shapes_are_rejected(self) -> None:
        for bad in ("8000", -1, True, 1.5):
            with self.subTest(bad=bad):
                with self.assertRaises(config.ConfigError):
                    self._load(bad)

    def test_budget_for_reads_org_then_settings_and_zero_disables(self) -> None:
        settings = types.SimpleNamespace(
            context_max_bytes=512_000,
            context_max_bytes_per_tool=20_000,
            context_max_bytes_per_turn=8_000,
        )
        agent = types.SimpleNamespace(context_max_bytes_per_tool=None)
        self.assertEqual(
            context_budget.budget_for(settings, agent).per_turn_limit, 8_000
        )
        self.assertEqual(
            context_budget.budget_for(
                settings, agent, {"context_max_bytes_per_turn": 1_234}
            ).per_turn_limit,
            1_234,
        )
        self.assertEqual(
            context_budget.budget_for(
                settings, agent, {"context_max_bytes_per_turn": 0}
            ).per_turn_limit,
            0,
        )


if __name__ == "__main__":
    unittest.main()
