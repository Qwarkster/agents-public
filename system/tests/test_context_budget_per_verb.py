"""SI-171: per-verb bash output budget ahead of the 20 KB per-call cap.

A bash ``sed -n`` result over the configured 4 KB verb cap keeps 4 KB of
head/tail and spills the elided middle; ``view``/``edit`` results and small
``sed`` results are untouched. ``context report`` in both table and JSON form
names the verb and the limit that applied.

Run with:  python3 -m unittest system.tests.test_context_budget_per_verb -v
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


def _start(call_id: str, tool: str, arguments: dict) -> dict:
    return {
        "type": "tool.execution_start",
        "data": {"toolCallId": call_id, "toolName": tool, "arguments": arguments},
    }


def _complete(call_id: str, content: str) -> dict:
    return {
        "type": "tool.execution_complete",
        "data": {"toolCallId": call_id, "result": {"content": content}},
    }


def _feed(budget: ContextBudget, events: list[dict]) -> tuple[dict | None, dict]:
    names: dict[str, str] = {}
    digests: dict[str, str] = {}
    verbs: dict[str, str] = {}
    audit = None
    for event in events:
        context_budget.remember_tool(event, names, digests, verbs)
        audit = context_budget.truncate_tool_event(
            event, budget, names, digests, verbs
        )
    return audit, events[-1]


class PerVerbBudgetTests(unittest.TestCase):
    def _budget(self, tmp: str, **kwargs) -> ContextBudget:
        return ContextBudget(
            0,
            per_tool_limit=20_000,
            spill_dir=tmp,
            verb_limits=context_budget.DEFAULT_VERB_LIMITS,
            **kwargs,
        )

    def test_six_kb_sed_n_keeps_four_kb_and_a_resolving_spill(self) -> None:
        lines = [f"line {i:04d} " + "x" * 30 for i in range(150)]
        text = "\n".join(lines) + "\n"
        encoded = text.encode("utf-8")
        self.assertGreater(len(encoded), 6_000)
        with tempfile.TemporaryDirectory() as tmp:
            budget = self._budget(tmp)
            audit, event = _feed(
                budget,
                [
                    _start("c1", "bash", {"command": "sed -n '1,400p' big"}),
                    _complete("c1", text),
                ],
            )
            self.assertIsNotNone(audit)
            self.assertEqual(audit["data"]["verb"], "bash sed -n")
            self.assertEqual(audit["data"]["verb_limit"], 4_000)
            kept = event["data"]["result"]["content"]
            self.assertIn("[elided ", kept)
            body = kept.split("[elided ", 1)[1]
            omitted_s, body = body.split(" bytes at ", 1)
            path_s, body = body.split("]", 1)
            details = body.split(")", 1)[0].strip()[1:]
            kept_part, bytes_part, _lines_part = details.split("; ")
            kept_bytes = int(kept_part.split()[1].split("/")[0])
            first_byte, last_byte = (
                int(value) for value in bytes_part.split()[1].split("-")
            )
            self.assertEqual(kept_bytes, 4_000)
            spill = Path(path_s)
            self.assertTrue(spill.is_file())
            data = spill.read_bytes()
            self.assertEqual(int(omitted_s), len(data))
            self.assertEqual(data, encoded[first_byte:last_byte])
            kept_bytes_raw = kept.encode("utf-8")
            self.assertTrue(kept_bytes_raw.startswith(encoded[:first_byte]))
            self.assertTrue(kept_bytes_raw.endswith(encoded[last_byte:]))
            self.assertEqual(budget.truncations, 1)
            self.assertEqual(budget.stats()["by_verb"]["bash sed -n"]["truncations"], 1)

    def test_view_and_edit_results_are_unchanged(self) -> None:
        text = "line of content\n" * 400
        self.assertGreater(len(text.encode("utf-8")), 4_000)
        with tempfile.TemporaryDirectory() as tmp:
            budget = self._budget(tmp)
            for call_id, tool, args in (
                ("c1", "view", {"path": "big.py"}),
                ("c2", "edit", {"path": "big.py", "old_str": "a", "new_str": "b"}),
            ):
                event = _complete(call_id, text)
                audit = context_budget.truncate_tool_event(
                    event,
                    budget,
                    {call_id: tool},
                    {call_id: "sha256:aa"},
                    {call_id: tool},
                )
                self.assertIsNone(audit)
                self.assertEqual(event["data"]["result"]["content"], text)
            self.assertEqual(budget.truncations, 0)

    def test_three_kb_sed_result_is_untouched(self) -> None:
        text = ("small line\n" * 300)[:3_000]
        self.assertEqual(len(text.encode("utf-8")), 3_000)
        with tempfile.TemporaryDirectory() as tmp:
            budget = self._budget(tmp)
            audit, event = _feed(
                budget,
                [
                    _start("c1", "bash", {"command": "sed -n '1,40p' small"}),
                    _complete("c1", text),
                ],
            )
            self.assertIsNone(audit)
            self.assertEqual(event["data"]["result"]["content"], text)
            self.assertEqual(budget.stats()["by_verb"]["bash sed -n"]["truncations"], 0)

    def test_org_json_config_overrides_one_verb_and_can_disable_it(self) -> None:
        settings = types.SimpleNamespace(
            context_max_bytes=512_000,
            context_max_bytes_per_tool=20_000,
        )
        agent = types.SimpleNamespace(
            context_max_bytes_per_tool=None,
            context_max_bytes_by_verb=None,
        )
        with mock.patch.dict("os.environ", {"AGENTS_EXPANSION_PROFILE": ""}):
            configured = context_budget.budget_for(
                settings,
                agent,
                {
                    "context_max_bytes_per_tool": 20_000,
                    "context_max_bytes_by_verb": {"sed -n": 2_000, "grep": 0},
                },
            )
        self.assertEqual(configured.verb_limit_for("bash sed -n"), 2_000)
        self.assertEqual(configured.verb_limit_for("bash grep"), 0)
        self.assertEqual(configured.verb_limit_for("bash tail"), 4_000)

    def test_configured_cap_applies_ahead_of_the_per_call_cap(self) -> None:
        text = "a" * 6_000
        with tempfile.TemporaryDirectory() as tmp:
            budget = self._budget(tmp)
            kept, omitted = budget.feed(
                text, tool="bash", verb="bash sed -n", call_id="c1"
            )
            self.assertGreater(omitted, 0)
            self.assertIn("kept 4000/6000 bytes", kept)
            self.assertEqual(budget.truncations, 1)


def _db() -> sqlite3.Connection:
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


class PerVerbReportTests(unittest.TestCase):
    def test_context_report_names_verb_and_limit_in_table_and_json(self) -> None:
        conn = _db()
        conn.execute(
            "INSERT INTO runs (id, agent, status, started_at, tokens_json)"
            " VALUES ('run_a', 'ops', 'completed', '2026-12-16T00:00:00Z', ?)",
            (json.dumps({"context": {"truncations": 1}}),),
        )
        conn.execute(
            "INSERT INTO events (run_id, seq, ts, type, payload) VALUES"
            " ('run_a', 1, '2026-12-16T00:00:01Z', 'context.truncated', ?)",
            (
                json.dumps(
                    {
                        "type": "context.truncated",
                        "data": {
                            "tool": "bash",
                            "verb": "bash sed -n",
                            "verb_limit": 4_000,
                            "bytes": 6_000,
                            "kept_this_call": 4_100,
                            "omitted_bytes": 2_000,
                        },
                    }
                ),
            ),
        )
        data = metrics.context_report(conn, last=20)
        event = data["runs"][0]["events"][0]
        self.assertEqual(event["verb"], "bash sed -n")
        self.assertEqual(event["verb_limit"], 4_000)
        rendered = metrics.render_context_report(data)
        self.assertIn("bash sed -n", rendered)
        self.assertIn("limit=4000", rendered)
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
        event = payload["runs"][0]["events"][0]
        self.assertEqual(event["verb"], "bash sed -n")
        self.assertEqual(event["verb_limit"], 4_000)


class PerVerbConfigTests(unittest.TestCase):
    def _load(self, by_verb):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "org.json"
            path.write_text(
                json.dumps(
                    {
                        "agents": {"main": {"role": "Lead"}},
                        "limits": {"context_max_bytes_by_verb": by_verb},
                    }
                ),
                encoding="utf-8",
            )
            return config.Org.load(path).limits

    def test_shipped_config_parses_per_verb_limits(self) -> None:
        shipped = json.loads(
            (Path(__file__).resolve().parents[1] / "config" / "org.json").read_text(
                encoding="utf-8"
            )
        )["limits"]["context_max_bytes_by_verb"]
        limits = self._load(shipped)
        self.assertEqual(limits["context_max_bytes_by_verb"]["sed -n"], 4_000)
        self.assertEqual(limits["context_max_bytes_by_verb"]["grep"], 4_000)

    def test_bad_per_verb_shapes_are_rejected(self) -> None:
        for bad in ("4000", {"": 4000}, {"sed -n": -1}, {"sed -n": True}):
            with self.subTest(bad=bad):
                with self.assertRaises(config.ConfigError):
                    self._load(bad)


if __name__ == "__main__":
    unittest.main()
