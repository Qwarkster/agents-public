"""SI-145: memory injection attribution (key plus bytes in trace and metrics).

A run's trace lists every injected memory key with its bytes; the per-key bytes
sum to the run's ``memory`` prompt segment, with a framing entry for headings,
separators and open loops. The metrics snapshot aggregates the top-10 keys by
injected bytes over the window.

Run with:
    python3 -m unittest system.tests.test_memory_injection_bytes -v
"""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

SYSTEM = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SYSTEM))

from agentsctl import db, memory, metrics, prompts, trace  # noqa: E402
from agentsctl.config import AgentConfig, Org, Settings  # noqa: E402

FIXED_NOW = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)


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
    minutes_ago: int = 60,
) -> None:
    started = FIXED_NOW - timedelta(minutes=minutes_ago)
    tokens: dict = {"inputTokens": 10, "outputTokens": 5}
    if prompt is not None:
        tokens["prompt"] = prompt
    conn.execute(
        "INSERT INTO runs (id, message_id, agent, project, status, started_at,"
        " ended_at, tokens_json, credits, error) VALUES (?, ?, 'ops', 'agents',"
        " 'completed', ?, ?, ?, 0, NULL)",
        (
            run_id,
            f"msg_{run_id}",
            db.iso(started),
            db.iso(started),
            json.dumps(tokens),
        ),
    )


def _snapshot(conn: sqlite3.Connection) -> dict:
    with mock.patch.object(db, "utcnow", return_value=FIXED_NOW):
        return metrics.snapshot(conn, days=7)


class MemoryInjectionBytesTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.agent = AgentConfig(name="generalist", role="Generalist")
        self.org = Org(
            agents={"generalist": self.agent},
            projects={},
            schedules=[],
            defaults={},
            source=self.home / "system" / "config" / "org.json",
        )
        self.message = {
            "id": "msg_si145",
            "root_id": "root_si145",
            "reply_to": None,
            "sender": "main",
            "type": "task",
            "priority": 1,
            "subject": "deploy the api",
            "body": "deploy notes",
            "refs_json": "{}",
        }

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def add_facts(self, count: int, *, chars: int = 400) -> None:
        filler = ("step " * (chars // 5)).strip()
        for index in range(count):
            memory.upsert(
                self.conn,
                scope="shared",
                owner="shared",
                key=f"deploy.{index:03d}",
                value=f"deploy pipeline {index} {filler}",
                confidence=0.9,
            )

    def build(self) -> tuple[str, dict, dict]:
        meta: dict = {}
        prompt = prompts.build_prompt(
            agent=self.agent,
            project=None,
            message=self.message,
            org=self.org,
            home=self.home,
            result_path=self.home / "runtime" / "out" / "run_x" / "result.json",
            cwd=self.home,
            conn=self.conn,
            meta=meta,
        )
        segments = metrics.prompt_segments(prompt, meta=meta)
        return prompt, meta, segments

    def test_trace_lists_key_and_bytes_and_sums_to_memory_segment(self) -> None:
        self.add_facts(6, chars=300)

        _prompt, meta, segments = self.build()

        keys = {entry["key"] for entry in meta["memory_keys"]}
        self.assertIn("deploy.000", keys)
        self.assertTrue(any(key.startswith("deploy.") for key in keys if key != "deploy.000"))
        self.assertEqual(
            sum(int(entry["bytes"]) for entry in meta["memory_keys"]),
            segments["memory"]["bytes"],
        )
        self.assertIn("(memory framing)", keys)

        run_trace = trace.RunTrace(self.home / "runtime", "run_si145", "msg_si145")
        run_trace.record_prompt(meta)
        lines = trace.trace_path(self.home / "runtime", "run_si145").read_text(
            encoding="utf-8"
        ).splitlines()
        event = next(
            json.loads(line) for line in lines if "prompt.assembled" in line
        )
        self.assertTrue(
            any(item["key"] == "deploy.000" and item["bytes"] > 0 for item in event["memory_keys"])
        )
        self.assertEqual(
            sum(int(item["bytes"]) for item in event["memory_keys"]),
            segments["memory"]["bytes"],
        )

    def test_fallback_facts_are_attributed_and_sum_to_the_segment(self) -> None:
        facts_path = self.home / "agents" / "generalist" / "memory" / "facts.md"
        facts_path.parent.mkdir(parents=True, exist_ok=True)
        facts_path.write_text("- untitled fact from the mirror\n", encoding="utf-8")
        meta: dict = {}
        prompt = prompts.build_prompt(
            agent=self.agent,
            project=None,
            message=self.message,
            org=self.org,
            home=self.home,
            result_path=self.home / "runtime" / "out" / "run_x" / "result.json",
            cwd=self.home,
            meta=meta,
        )
        segments = metrics.prompt_segments(prompt, meta=meta)
        self.assertEqual(meta["memory.fallback"], "full")
        self.assertTrue(
            any(entry["key"] == "(no key)" and entry["bytes"] > 0 for entry in meta["memory_keys"])
        )
        self.assertEqual(
            sum(int(entry["bytes"]) for entry in meta["memory_keys"]),
            segments["memory"]["bytes"],
        )

    def test_metrics_reports_top_ten_keys_by_injected_bytes(self) -> None:
        conn = _connect()
        self.addCleanup(conn.close)
        for run_index in range(3):
            entries = [
                {
                    "scope": "shared",
                    "key": f"key.{index:02d}",
                    "bytes": 100 + index * 10,
                }
                for index in range(12)
            ]
            entries.append(
                {
                    "scope": "prompt",
                    "key": "(memory framing)",
                    "kind": "framing",
                    "bytes": 999,
                }
            )
            _run(
                conn,
                f"run_{run_index}",
                prompt={"bytes": 5000, "memory_keys": entries},
                minutes_ago=30 - run_index,
            )

        data = _snapshot(conn)

        self.assertEqual(len(data["memory_keys"]), 10)
        self.assertEqual(data["memory_keys"][0]["key"], "key.11")
        self.assertEqual(data["memory_keys"][0]["bytes"], 3 * 210)
        self.assertEqual(data["memory_keys"][0]["runs"], 3)
        self.assertNotIn(
            "(memory framing)", [item["key"] for item in data["memory_keys"]]
        )
        self.assertEqual(data["context"]["memory_framing_bytes"], 3 * 999)
        self.assertEqual(
            data["context"]["memory_key_bytes"],
            3 * sum(100 + index * 10 for index in range(12)),
        )
        self.assertIn("memory keys (top 10 by injected bytes):", metrics.render_table(data))
        self.assertIn("key.11", metrics.render_table(data))


if __name__ == "__main__":
    unittest.main()
