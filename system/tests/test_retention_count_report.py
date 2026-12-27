"""Before/after counts for a runtime retention run (Track 1 deliverable 5).

Run with:  python3 -m unittest system.tests.test_retention_count_report -v
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import db, retention  # noqa: E402
from agentsctl.config import Settings  # noqa: E402


class RetentionCountReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.settings = Settings(home=self.home, file_env={}, env={})
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def _old(self) -> str:
        return db.iso(db.utcnow() - timedelta(days=60))

    def _make_old_run(self) -> tuple[str, str]:
        old = self._old()
        message_id = "msg_retention_count"
        self.conn.execute(
            "INSERT INTO messages(id, root_id, sender, recipient, type, subject, body,"
            " state, created_at, updated_at, completed_at) "
            "VALUES (?, ?, 'main', 'ops', 'task', 'old', '', 'done', ?, ?, ?)",
            (message_id, message_id, old, old, old),
        )
        run_id = "run_retention_count"
        transcript = self.settings.transcripts_dir / f"{run_id}.jsonl"
        transcript.write_text("{}\n", encoding="utf-8")
        out_dir = self.settings.out_dir / run_id
        out_dir.mkdir(parents=True)
        (out_dir / "result.json").write_text("{}", encoding="utf-8")
        log_path = self.settings.logs_dir / f"{run_id}.log"
        log_path.write_text("log\n", encoding="utf-8")
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, status, transcript_path, workdir,"
            " log_path, started_at, ended_at) "
            "VALUES (?, ?, 'ops', 'completed', ?, ?, ?, ?, ?)",
            (run_id, message_id, str(transcript), str(self.home), str(log_path), old, old),
        )
        self.conn.execute(
            "INSERT INTO events(run_id, seq, ts, type, payload) VALUES (?, 1, ?, 'test', '{}')",
            (run_id, old),
        )
        return message_id, run_id

    def test_counts_before_and_after_prune(self) -> None:
        _, run_id = self._make_old_run()
        run_dir = self.settings.runtime_dir / "runs" / run_id
        run_dir.mkdir(parents=True)
        (run_dir / "events.jsonl").write_text("{}\n", encoding="utf-8")
        outbox_dir = self.home / "outbox" / "attachments" / "out_keep"
        outbox_dir.mkdir(parents=True)
        (outbox_dir / "file.txt").write_text("keep", encoding="utf-8")
        memory = self.home / "agents" / "ops" / "memory" / "facts.md"
        memory.parent.mkdir(parents=True)
        memory.write_text("durable fact\n", encoding="utf-8")
        live_db = self.settings.runtime_dir / "db" / "keep.txt"
        live_db.parent.mkdir(parents=True, exist_ok=True)
        live_db.write_text("keep", encoding="utf-8")

        before = retention.counts(self.conn, self.settings)
        self.assertEqual(before["runs"]["dirs"], 1)
        self.assertEqual(before["out"]["dirs"], 1)
        self.assertEqual(before["outbox_attachments"]["dirs"], 1)
        self.assertEqual(before["tables"]["messages"], 1)
        self.assertEqual(before["tables"]["runs"], 1)
        self.assertEqual(before["tables"]["events"], 1)

        report = retention.prune(
            self.conn, self.settings, days=30, events_days=7, transcripts_days=7
        )
        self.assertEqual(report["messages"], 1)
        self.assertEqual(report["runs"], 1)
        self.assertEqual(report["events_expired"], 1)

        after = retention.counts(self.conn, self.settings)
        self.assertEqual(after["runs"]["dirs"], before["runs"]["dirs"])
        self.assertEqual(after["out"]["dirs"], 0)
        self.assertEqual(after["outbox_attachments"], before["outbox_attachments"])
        self.assertEqual(after["tables"]["messages"], 0)
        self.assertEqual(after["tables"]["runs"], 0)
        self.assertEqual(after["tables"]["events"], 0)
        self.assertTrue(memory.exists())
        self.assertTrue(live_db.exists())
        self.assertTrue(outbox_dir.is_dir())

    def test_shipped_retention_never_remove_list_is_intact(self) -> None:
        config_path = Path(__file__).resolve().parents[1] / "config" / "org.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        retention_block = config["retention"]
        for name, expected in (
            ("events", (14, 209715200, 200)),
            ("traces", (14, 1073741824, 200)),
            ("worktrees", (7, 5368709120, 20)),
            ("logs", (14, 104857600, 100)),
        ):
            entry = retention_block[name]
            self.assertEqual(
                (
                    entry["max_age_days"],
                    entry["max_bytes"],
                    entry["keep_last_n"],
                ),
                expected,
            )
        self.assertEqual(
            retention_block["never_remove"],
            [
                "runtime/db",
                "runtime/mail",
                "runtime/artifacts",
                "runtime/backups",
                "runtime/web.json",
                "copilot.env",
                "agents/*/memory",
                ".git",
            ],
        )


if __name__ == "__main__":
    unittest.main()
