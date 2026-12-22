"""SI-144: finish-time spill retention and reclaimed-byte reporting.

Run with:  python3 -m unittest system.tests.test_spill_retention -v
"""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agentsctl import db, inbox, metrics, runner, trace as trace_store  # noqa: E402
from agentsctl.config import Settings  # noqa: E402
from agentsctl.models import AgentResult  # noqa: E402
from test_core import OrgTestCase  # noqa: E402


class SpillReclaimTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.run_id = "run_spill_1"
        now = db.iso()
        self.conn.execute(
            "INSERT INTO messages (id, root_id, sender, recipient, type, subject,"
            " body, state, created_at, updated_at) VALUES ('msg_1', 'msg_1',"
            " 'main', 'ops', 'task', 'work', '', 'done', ?, ?)",
            (now, now),
        )
        self.conn.execute(
            "INSERT INTO runs (id, message_id, agent, status, started_at, ended_at,"
            " tokens_json) VALUES (?, 'msg_1', 'ops', 'completed', ?, ?, ?)",
            (self.run_id, now, now, json.dumps({"context": {"truncations": 2}})),
        )
        self.conn.commit()
        self.run_dir = trace_store.runs_dir(self.settings.runtime_dir) / self.run_id
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.tool_spill = self.run_dir / "tool-1.log"
        self.history_spill = self.run_dir / "history-1.log"
        self.tool_spill.write_bytes(b"a" * 40)
        self.history_spill.write_bytes(b"b" * 60)
        self.trace = self.run_dir / "events.jsonl"
        self.trace.write_text("{}\n", encoding="utf-8")
        self.stray = self.run_dir / "notes.txt"
        self.stray.write_text("keep", encoding="utf-8")

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def test_unreferenced_spills_are_deleted_at_run_end(self) -> None:
        report = runner.reclaim_spills(
            self.conn, self.settings, self.run_id, result=AgentResult(summary="done")
        )

        self.assertFalse(self.tool_spill.exists())
        self.assertFalse(self.history_spill.exists())
        self.assertTrue(self.trace.is_file())
        self.assertTrue(self.stray.is_file())
        self.assertEqual(100, report["reclaimed_bytes"])
        self.assertEqual(
            [str(self.history_spill), str(self.tool_spill)], report["deleted"]
        )
        tokens = json.loads(
            self.conn.execute(
                "SELECT tokens_json FROM runs WHERE id = ?", (self.run_id,)
            ).fetchone()[0]
        )
        self.assertEqual(100, tokens["context"]["spills_reclaimed_bytes"])
        self.assertEqual(
            [str(self.history_spill), str(self.tool_spill)],
            tokens["context"]["spills_reclaimed_paths"],
        )
        audit = self.conn.execute(
            "SELECT detail_json FROM audit WHERE action = 'context.spills_reclaimed'"
            " AND target = ?",
            (self.run_id,),
        ).fetchone()
        self.assertIsNotNone(audit)
        self.assertEqual(100, json.loads(audit[0])["bytes"])

    def test_artifact_citing_a_spill_file_keeps_it(self) -> None:
        result = AgentResult(
            summary="done",
            artifacts=[{"type": "file", "url": str(self.tool_spill)}],
        )
        report = runner.reclaim_spills(
            self.conn, self.settings, self.run_id, result=result
        )

        self.assertTrue(self.tool_spill.is_file())
        self.assertFalse(self.history_spill.exists())
        self.assertEqual([str(self.tool_spill)], report["kept"])
        self.assertEqual(60, report["reclaimed_bytes"])
        self.assertEqual([str(self.history_spill)], report["deleted"])

    def test_artifact_citing_the_run_directory_keeps_every_spill(self) -> None:
        result = AgentResult(
            summary="done",
            artifacts=[{"type": "file", "url": str(self.run_dir)}],
        )
        report = runner.reclaim_spills(
            self.conn, self.settings, self.run_id, result=result
        )

        self.assertTrue(self.tool_spill.is_file())
        self.assertTrue(self.history_spill.is_file())
        self.assertEqual(0, report["reclaimed_bytes"])

    def test_summary_or_outbox_citing_a_spill_keeps_it(self) -> None:
        report = runner.reclaim_spills(
            self.conn,
            self.settings,
            self.run_id,
            result=AgentResult(summary=f"full output at {self.tool_spill}"),
        )
        self.assertTrue(self.tool_spill.is_file())
        self.assertFalse(self.history_spill.exists())
        self.assertEqual(60, report["reclaimed_bytes"])

        # A queued message citing the second spill protects it too.
        self.history_spill.write_bytes(b"b" * 60)
        now = db.iso()
        self.conn.execute(
            "INSERT INTO outbox (id, agent, sender, recipients, subject, body,"
            " message_id, created_at) VALUES ('out_1', 'ops', 'ops', 'h',"
            " 'report', ?, 'msg_1', ?)",
            (f"see {self.history_spill}", now),
        )
        self.conn.commit()
        report = runner.reclaim_spills(
            self.conn, self.settings, self.run_id, result=AgentResult(summary="done")
        )
        self.assertTrue(self.history_spill.is_file())
        self.assertFalse(self.tool_spill.exists())
        self.assertEqual([str(self.history_spill)], report["kept"])
        self.assertEqual(40, report["reclaimed_bytes"])


class ContextReportReclaimTests(unittest.TestCase):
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

    def test_report_shows_reclaimed_bytes_without_unresolved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            live_spill = Path(tmp) / "tool-1.log"
            live_spill.write_bytes(b"a" * 40)
            reclaimed = str(Path(tmp) / "tool-2.log")
            conn = self._conn()
            conn.execute(
                "INSERT INTO runs (id, agent, status, started_at, tokens_json)"
                " VALUES ('run_a', 'ops', 'completed', '2026-12-15T00:00:00Z', ?)",
                (
                    json.dumps(
                        {
                            "context": {
                                "truncations": 2,
                                "evicted_bytes": 100,
                                "evicted_calls": 2,
                                "spills_reclaimed_bytes": 60,
                                "spills_reclaimed_paths": [reclaimed],
                            }
                        }
                    ),
                ),
            )
            conn.execute(
                "INSERT INTO events (run_id, seq, ts, type, payload) VALUES"
                " ('run_a', 1, '2026-12-15T00:00:01Z', 'context.truncated', ?)",
                (
                    json.dumps(
                        {
                            "type": "context.truncated",
                            "data": {
                                "tool": "bash",
                                "bytes": 100,
                                "spill_paths": [str(live_spill), reclaimed],
                            },
                        }
                    ),
                ),
            )

            data = metrics.context_report(conn, last=20)

            self.assertEqual(2, data["totals"]["spill_paths"])
            self.assertEqual(0, data["totals"]["unresolved_spills"])
            self.assertEqual(60, data["totals"]["spills_reclaimed_bytes"])
            rendered = metrics.render_context_report(data)
            self.assertIn("spills_reclaimed_bytes=60", rendered)
            self.assertIn("spills=2 unresolved=0", rendered)

    def test_missing_unreclaimed_spill_still_counts_unresolved(self) -> None:
        conn = self._conn()
        conn.execute(
            "INSERT INTO runs (id, agent, status, started_at, tokens_json)"
            " VALUES ('run_b', 'ops', 'completed', '2026-12-15T00:00:00Z', '{}')"
        )
        conn.execute(
            "INSERT INTO events (run_id, seq, ts, type, payload) VALUES"
            " ('run_b', 1, '2026-12-15T00:00:01Z', 'context.truncated', ?)",
            (
                json.dumps(
                    {
                        "type": "context.truncated",
                        "data": {"spill_paths": ["/nonexistent/spill/tool-1.log"]},
                    }
                ),
            ),
        )
        data = metrics.context_report(conn, last=20)
        self.assertEqual(1, data["totals"]["unresolved_spills"])
        self.assertEqual(0, data["totals"]["spills_reclaimed_bytes"])


class SpillRetentionRunTests(OrgTestCase):
    """End to end: run_message reclaims spills after the result is written."""

    def _run(self, payload_factory):
        message_id = self.enqueue()
        inbox.claim(self.conn, "main", 600)
        message = self.message_row(message_id)

        def fake_execute(**kwargs):
            run_id = kwargs["run_id"]
            kwargs["usage_path"].write_text("{}", encoding="utf-8")
            kwargs["transcript_path"].write_text("", encoding="utf-8")
            kwargs["log_path"].write_text("", encoding="utf-8")
            kwargs["result_path"].write_text(
                json.dumps(payload_factory(run_id)), encoding="utf-8"
            )
            return runner.ExecResult(
                exit_code=0, last_text="", usage={}, timed_out=False, error=None
            )

        with mock.patch.object(runner, "_execute_job", side_effect=fake_execute), \
                mock.patch.object(runner, "preflight_cli_binary", return_value="copilot"), \
                mock.patch.object(runner, "_journal"), \
                mock.patch.object(runner, "_persist_memories"), \
                mock.patch.object(runner, "_queue_email"):
            return runner.run_message(
                conn=self.conn,
                settings=self.settings,
                org=self.org,
                message=message,
                mailbox=self.mailbox,
            )

    def _context_event(self, run_id: str, paths: list[str]) -> None:
        self.conn.execute(
            "INSERT INTO events (run_id, seq, ts, type, payload) VALUES"
            " (?, 1, ?, 'context.truncated', ?)",
            (
                run_id,
                db.iso(),
                json.dumps(
                    {
                        "type": "context.truncated",
                        "data": {"tool": "bash", "bytes": 100, "spill_paths": paths},
                    }
                ),
            ),
        )
        self.conn.commit()

    def test_finished_run_spills_are_gone_and_reported_reclaimed(self) -> None:
        created: dict[str, Path] = {}

        def payload_factory(run_id: str) -> dict:
            directory = trace_store.runs_dir(self.settings.runtime_dir) / run_id
            directory.mkdir(parents=True, exist_ok=True)
            for name, size in (("tool-1.log", 40), ("tool-2.log", 60)):
                path = directory / name
                path.write_bytes(b"x" * size)
                created[name] = path
            return {"status": "done", "summary": "finished", "artifacts": []}

        outcome = self._run(payload_factory)
        self.assertEqual("done", outcome.status, outcome.error)
        self.assertFalse(created["tool-1.log"].exists())
        self.assertFalse(created["tool-2.log"].exists())
        self._context_event(
            outcome.run_id,
            [str(created["tool-1.log"]), str(created["tool-2.log"])],
        )

        data = metrics.context_report(self.conn, last=20)
        self.assertEqual(100, data["totals"]["spills_reclaimed_bytes"])
        self.assertEqual(2, data["totals"]["spill_paths"])
        self.assertEqual(0, data["totals"]["unresolved_spills"])
        self.assertIn("spills_reclaimed_bytes=100", metrics.render_context_report(data))

    def test_referenced_spill_survives_run_end(self) -> None:
        created: dict[str, Path] = {}

        def payload_factory(run_id: str) -> dict:
            directory = trace_store.runs_dir(self.settings.runtime_dir) / run_id
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / "tool-1.log"
            path.write_bytes(b"x" * 40)
            created["tool-1.log"] = path
            return {
                "status": "done",
                "summary": "finished",
                "artifacts": [{"type": "file", "url": str(path)}],
            }

        outcome = self._run(payload_factory)
        self.assertEqual("done", outcome.status)
        self.assertTrue(created["tool-1.log"].is_file())
        tokens = json.loads(
            self.conn.execute(
                "SELECT tokens_json FROM runs WHERE id = ?", (outcome.run_id,)
            ).fetchone()[0]
        )
        self.assertNotIn("spills_reclaimed_bytes", tokens.get("context") or {})


if __name__ == "__main__":
    unittest.main()
