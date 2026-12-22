"""SI-048 cross-run repetition miner: fixture corpus and CLI contract tests.

Run with:  python3 -m unittest system.tests.test_tools_repeats -v
"""

from __future__ import annotations

import contextlib
import io
import json
import re
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import cli, repeats  # noqa: E402

STAMP = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _capture(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main(argv)
    return code, out.getvalue(), err.getvalue()


def _write_run(root: Path, run_id: str, steps: list[tuple[str, str]]) -> None:
    path = root / "runs" / run_id / "events.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        {"ts": STAMP, "run_id": run_id, "step": "run.model", "status": "recorded"},
    ]
    for index, (tool, args) in enumerate(steps):
        lines.append(
            {
                "ts": STAMP,
                "run_id": run_id,
                "seq": index,
                "step": "tool.start",
                "tool": tool,
                "call_id": f"call_{run_id}_{index}",
                "args": json.dumps(args),
                "status": "started",
            }
        )
    path.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")


def _agent_db(runtime: Path, mapping: dict[str, str]) -> None:
    db = runtime / "db" / "agents.sqlite"
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db)
    try:
        conn.execute("CREATE TABLE runs (id TEXT PRIMARY KEY, agent TEXT)")
        conn.executemany("INSERT INTO runs (id, agent) VALUES (?, ?)", mapping.items())
        conn.commit()
    finally:
        conn.close()


class RepetitionMinerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.runtime = Path(self._tmp.name) / "runtime"
        self.habit_ids = [f"run_1795355{index:011d}" for index in range(12)]
        steps = [
            ("bash", {"command": "git --no-pager status --short", "description": "state"}),
            ("bash", {"command": "grep -rn 'needle' runtime/runs/run_x/events.jsonl"}),
            ("view", {"path": "/home/user/projects/agents/system/agentsctl/tools.py"}),
        ]
        agents = {}
        for index, run_id in enumerate(self.habit_ids):
            # Volatile ids/paths differ per run; the shape must still cluster.
            varied = [
                (steps[0][0], steps[0][1]),
                ("bash", {"command": f"grep -rn 'needle' runtime/runs/{run_id}/events.jsonl"}),
                ("view", {"path": f"/home/user/projects/agents/scratch/{index}/tools.py"}),
            ]
            _write_run(self.runtime, run_id, varied)
            agents[run_id] = "ops"
        for index in range(3):
            run_id = f"run_1795356{index:011d}"
            _write_run(
                self.runtime,
                run_id,
                [
                    ("bash", {"command": "gh pr view 337 --json state"}),
                    ("bash", {"command": "sed -n '1,40p' system/agentsctl/cli.py"}),
                ],
            )
            agents[run_id] = "implementer"
        _agent_db(self.runtime, agents)

    def test_known_sequence_clusters_with_run_citations(self) -> None:
        payload = repeats.mine(self.runtime, days=7, min_runs=10, top=10)
        self.assertEqual(payload["corpus"]["runs"], 15)
        self.assertFalse(payload["corpus"]["empty"])
        target = ["bash:git --no-pager", "bash:grep -rn", "view:<path>.py"]
        match = [cluster for cluster in payload["clusters"] if cluster["shape"] == target]
        self.assertTrue(match, [cluster["shape"] for cluster in payload["clusters"]])
        cluster = match[0]
        self.assertEqual(cluster["agent"], "ops")
        self.assertEqual(cluster["runs"], 12)
        self.assertEqual(sorted(cluster["run_ids"]), sorted(self.habit_ids))
        self.assertGreaterEqual(cluster["score"], cluster["runs"])
        recipe = cluster["recipe"]
        self.assertRegex(recipe["id"], r"^[a-z0-9][a-z0-9-]*$")
        self.assertEqual(recipe["id"], recipe["recipe_key"])
        self.assertEqual(recipe["status"], "proposed-only")
        for run_id in self.habit_ids:
            self.assertIn(run_id, recipe["run_ids"])
        self.assertTrue(recipe["source"].startswith("agentsctl tools repeats"))
        self.assertTrue(all(item["runs"] >= 10 for item in payload["clusters"]))

    def test_cli_json_and_table_views(self) -> None:
        code, out, err = _capture(
            ["tools", "repeats", "--runtime", str(self.runtime), "--json"]
        )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["version"], repeats.REPEATS_VERSION)
        self.assertTrue(payload["clusters"])
        code, out, err = _capture(["tools", "repeats", "--runtime", str(self.runtime)])
        self.assertEqual(code, 0, err)
        self.assertIn("clusters with >= 10 runs", out)
        self.assertIn("bash:git --no-pager -> bash:grep -rn", out)
        self.assertIn("recipe:", out)

    def test_empty_corpus_exits_clean(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            code, out, err = _capture(["tools", "repeats", "--runtime", tmp, "--json"])
            self.assertEqual(code, 0, err)
            payload = json.loads(out)
            self.assertTrue(payload["corpus"]["empty"])
            self.assertEqual(payload["clusters"], [])
            code, out, err = _capture(["tools", "repeats", "--runtime", tmp])
            self.assertEqual(code, 0, err)
            self.assertIn("nothing to mine", out)

    def test_normalization_keeps_volatile_values_out_of_the_key(self) -> None:
        self.assertEqual(
            repeats.normalize("psql postgres://u:p@h/db run_1795355015892288d2a"),
            "psql postgres://u:p@h/db <id>",
        )
        self.assertEqual(
            repeats.shape_token("bash", json.dumps({"command": "cd /a && git log -3"})),
            "bash:git log",
        )
        self.assertEqual(
            repeats.shape_token("grep", json.dumps({"pattern": "def foo"})), "grep:def foo"
        )
        self.assertRegex(
            repeats.normalize("2026-11-22T13:43:42.448Z sha256:6961e859c30ef83b 123456"),
            r"<ts> sha256:<hex> <n>$",
        )


if __name__ == "__main__":
    unittest.main()
