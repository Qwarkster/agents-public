"""SI-172 + SI-186: bash read-verb pre-call guard and capped route.

When SI-171's per-verb cap is active a safe bash read (``sed -n``, ``grep``,
``tail``, ``head``, ``cat``) is routed to that cap: the guard returns a
``guard_routed`` decision (no ``tool.denied``) and the SI-171 budget returns
bounded head/tail with a resolving spill. Unsafe forms and a disabled cap keep
the existing ``deny_bash_read`` denial with the view_range/grep hint. The
``allow_bash_read`` escape is documented.

Run with:  python3 -m unittest system.tests.test_tool_pre_bash_guard -v
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SYSTEM = Path(__file__).resolve().parents[1]
ROOT = SYSTEM.parent
GUARD = ROOT / "system" / "hooks" / "guard-tool.py"
sys.path.insert(0, str(SYSTEM))

from agentsctl import context_budget, metrics  # noqa: E402


class BashReadGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.org_root = self.work / "org"
        self.org_root.mkdir()

    def _run(self, command: str, config: str | None = None) -> dict | None:
        event = {
            "event": "tool.pre",
            "tool": "shell",
            "agent": "ops",
            "arguments": {"command": command},
            "cwd": str(self.org_root),
        }
        env = dict(os.environ, AGENTS_ORG_ROOT=str(self.org_root))
        env.pop("AGENTS_EXPANSION_PROFILE", None)
        if config is not None:
            env["AGENTS_ORG_CONFIG"] = config
        proc = subprocess.run(
            [sys.executable, str(GUARD)],
            input=json.dumps(event),
            text=True,
            capture_output=True,
            env=env,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")
        return json.loads(proc.stdout) if proc.stdout.strip() else None

    def _config(self, payload: dict) -> str:
        path = self.work / f"org-{abs(hash(json.dumps(payload))) % 100000}.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return str(path)

    def _cap_off(self) -> str:
        return self._config(
            {"tool_guards": {"deny_bash_read": True, "read_cap_bytes": 0}}
        )

    def test_safe_sed_n_is_routed_with_capped_head_tail_and_spill(self) -> None:
        route = self._run("sed -n '1,400p' big")
        self.assertTrue(route)
        self.assertFalse(route.get("deny"))
        self.assertEqual(route["rule"], "guard_routed")
        self.assertTrue(route["routed"])
        self.assertEqual(route["verb"], "sed -n")
        self.assertEqual(route["cap"], 4_000)
        # The route relies on SI-171: the same verb label capped the result.
        lines = [f"line {i:04d} " + "x" * 30 for i in range(150)]
        text = "\n".join(lines) + "\n"
        self.assertGreater(len(text.encode("utf-8")), 6_000)
        names = {"c1": "shell"}
        verbs = {"c1": f"shell {route['verb']}"}
        with tempfile.TemporaryDirectory() as spill_dir:
            budget = context_budget.ContextBudget(
                0,
                per_tool_limit=20_000,
                spill_dir=spill_dir,
                verb_limits=context_budget.DEFAULT_VERB_LIMITS,
            )
            start = {
                "type": "tool.execution_start",
                "data": {"toolCallId": "c1", "toolName": "shell",
                         "arguments": {"command": "sed -n '1,400p' big"}},
            }
            context_budget.remember_tool(start, names, {}, verbs)
            complete = {
                "type": "tool.execution_complete",
                "data": {"toolCallId": "c1", "result": {"content": text}},
            }
            audit = context_budget.truncate_tool_event(
                complete, budget, names, {}, verbs
            )
            self.assertIsNotNone(audit)
            self.assertEqual(audit["data"]["verb_limit"], 4_000)
            kept = complete["data"]["result"]["content"]
            self.assertIn("[elided ", kept)
            spill = Path(kept.split(" bytes at ", 1)[1].split("]", 1)[0])
            self.assertTrue(spill.is_file())
            self.assertEqual(
                budget.stats()["by_verb"]["shell sed -n"]["truncations"], 1
            )

    def test_cap_off_restores_denial_with_view_range_hint(self) -> None:
        denial = self._run("sed -n '1,400p' big", self._cap_off())
        self.assertTrue(denial and denial.get("deny"))
        self.assertEqual(denial["rule"], "deny_bash_read")
        self.assertIn("view", denial["reason"])
        self.assertIn("view_range", denial["reason"])
        self.assertIn("4000", denial["reason"])

    def test_per_verb_limit_zero_restores_denial(self) -> None:
        cfg = self._config(
            {
                "tool_guards": {"deny_bash_read": True, "read_cap_bytes": 4000},
                "limits": {"context_max_bytes_by_verb": {"sed -n": 0}},
            }
        )
        denial = self._run("sed -n '1,400p' big", cfg)
        self.assertTrue(denial and denial.get("deny"))
        self.assertEqual(denial["rule"], "deny_bash_read")

    def test_deny_bash_read_off_turns_guard_off(self) -> None:
        cfg = self._config({"tool_guards": {"deny_bash_read": False}})
        self.assertIsNone(self._run("sed -n '1,400p' big", cfg))

    def test_sed_i_redirection_and_unparseable_keep_existing_guard(self) -> None:
        self.assertIsNone(self._run("sed -i 's/a/b/' file.py"))
        self.assertIsNone(self._run("sed -n '1,400p' big > out"))
        denial = self._run("sed -n '1,400p big")
        self.assertTrue(denial and denial.get("deny"))
        self.assertEqual(denial["rule"], "deny_bash_read")

    def test_copilot_env_escape_documented_in_reason(self) -> None:
        denial = self._run("cat copilot.env", self._cap_off())
        self.assertIn("allow_bash_read", denial["reason"])
        self.assertIn("AGENTS_ALLOW_BASH_READ", denial["reason"])

    def test_allow_bash_read_config_escape(self) -> None:
        cfg = self._config({"tool_guards": {"allow_bash_read": True}})
        self.assertIsNone(self._run("sed -n '1,400p' big", cfg))

    def test_guard_hits_is_counted(self) -> None:
        denial = self._run("grep -rn x file.py", self._cap_off())
        self.assertEqual(denial["rule"], "deny_bash_read")
        # ``guard_hits`` is the metrics bucket for tool.denied rule rows.
        conn = __import__("sqlite3").connect(":memory:")
        conn.row_factory = __import__("sqlite3").Row
        conn.execute(
            "CREATE TABLE runs (id TEXT PRIMARY KEY, message_id TEXT, agent TEXT,"
            " project TEXT, status TEXT, started_at TEXT, ended_at TEXT,"
            " tokens_json TEXT, credits REAL, error TEXT)"
        )
        conn.execute(
            "CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT,"
            " seq INTEGER, ts TEXT, type TEXT, agent_id TEXT, payload TEXT)"
        )
        conn.execute(
            "INSERT INTO runs (id, agent, status, started_at)"
            " VALUES ('r1', 'ops', 'completed', '2026-12-16T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO events (run_id, seq, ts, type, payload)"
            " VALUES ('r1', 1, '2026-12-16T00:00:01Z', 'tool.denied', ?)",
            (json.dumps({"rule": "deny_bash_read", "data": {"rule": "deny_bash_read"}}),),
        )
        self.assertGreaterEqual(
            metrics.denial_counts(conn, "2026-12-16T00:00:00Z")["by_rule"].get(
                "deny_bash_read", 0
            ),
            1,
        )

    def test_guard_routed_is_recorded_separately_from_denials(self) -> None:
        conn = __import__("sqlite3").connect(":memory:")
        conn.row_factory = __import__("sqlite3").Row
        conn.execute(
            "CREATE TABLE runs (id TEXT PRIMARY KEY, message_id TEXT, agent TEXT,"
            " project TEXT, status TEXT, started_at TEXT, ended_at TEXT,"
            " tokens_json TEXT, credits REAL, error TEXT)"
        )
        conn.execute(
            "CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT,"
            " seq INTEGER, ts TEXT, type TEXT, agent_id TEXT, payload TEXT)"
        )
        conn.execute(
            "INSERT INTO runs (id, agent, status, started_at)"
            " VALUES ('r1', 'ops', 'completed', '2026-12-17T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO events (run_id, seq, ts, type, payload)"
            " VALUES ('r1', 1, '2026-12-17T00:00:01Z', 'guard.routed', ?)",
            (json.dumps({"type": "guard.routed", "data": {"rule": "guard_routed"}}),),
        )
        routed = metrics.guard_routed_counts(conn, "2026-12-17T00:00:00Z")
        self.assertEqual(routed["total"], 1)
        self.assertEqual(routed["by_rule"].get("guard_routed"), 1)
        self.assertEqual(
            metrics.denial_counts(conn, "2026-12-17T00:00:00Z")["total"], 0
        )


if __name__ == "__main__":
    unittest.main()
