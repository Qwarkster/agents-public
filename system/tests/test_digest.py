"""SI-045: `agentsctl digest` is one bounded, zero-model cross-queue brief.

Run with:  python3 -m unittest system.tests.test_digest -v
"""

from __future__ import annotations

import argparse
import io
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import backlog, cli  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_core import OrgTestCase  # noqa: E402

BACKLOG_SAMPLE = """# Self-improvement loop

## Backlog

| ID | Area | Item | Size | Status | Notes |
|---|---|---|---|---|---|
| SI-001 | tooling | guard flag | S | done 2026-11-17 | PR |
| SI-002 | ui | panel | M | ready | web.py |
| SI-003 | performance | cap spend | S | blocked: needs runner numbers | follow-up |
| SI-004 | tooling | digest | S | in_progress | SI-045 |

## Completion email
"""


class DigestTests(OrgTestCase):
    def setUp(self) -> None:
        super().setUp()
        self._org()
        self.backlog_path = self.home / "org" / "SELF-IMPROVEMENT.md"
        self.backlog_path.parent.mkdir(parents=True, exist_ok=True)
        self.backlog_path.write_text(BACKLOG_SAMPLE, encoding="utf-8")

    def _org(self) -> None:
        config_dir = self.home / "system" / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "org.json").write_text(
            json.dumps({"agents": {"main": {}}, "projects": {}, "schedules": []}),
            encoding="utf-8",
        )

    def _args(self, **overrides) -> argparse.Namespace:
        payload = {
            "home": str(self.home),
            "agent": "main",
            "json": False,
            "max_bytes": cli.DIGEST_DEFAULT_BYTES,
            "no_prs": True,
            "file": str(self.backlog_path),
        }
        payload.update(overrides)
        return argparse.Namespace(**payload)

    def _run(self, **overrides) -> tuple[int, str]:
        with mock.patch("sys.stdout", new=io.StringIO()) as out:
            code = cli.cmd_digest(self._args(**overrides))
        return code, out.getvalue()

    def _row_counts(self) -> tuple[int, int]:
        messages = self.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        runs = self.conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
        return int(messages), int(runs)

    def test_text_exits_zero_with_four_sections_and_no_writes(self) -> None:
        self.enqueue()
        before = self._row_counts()
        code, text = self._run()
        self.assertEqual(code, 0)
        for heading in ("1) inbox", "2) open PRs", "3) schedules", "4) blocked backlog"):
            self.assertIn(heading, text)
        self.assertIn("queued=1", text)
        self.assertIn("blocked=1", text)
        self.assertEqual(self._row_counts(), before)

    def test_json_counts_match_status_and_backlog_list(self) -> None:
        self.enqueue()
        queued = self.enqueue(subject="needs a decision")
        waiting = self.enqueue(subject="parked outside the window")
        dismissed = self.enqueue(subject="already handled")
        self.conn.execute("UPDATE messages SET state = 'needs_input' WHERE id = ?", (queued,))
        self.conn.execute("UPDATE messages SET state = 'waiting' WHERE id = ?", (waiting,))
        self.conn.execute("UPDATE messages SET state = 'dismissed' WHERE id = ?", (dismissed,))
        self.conn.commit()

        code, text = self._run(json=True)
        self.assertEqual(code, 0)
        payload = json.loads(text)

        with mock.patch("sys.stdout", new=io.StringIO()) as out:
            self.assertEqual(cli.cmd_status(argparse.Namespace(home=str(self.home), json=True)), 0)
        status = json.loads(out.getvalue())
        self.assertEqual(payload["counts"]["org"], status["message_counts"])

        with mock.patch("sys.stdout", new=io.StringIO()) as out:
            self.assertEqual(
                cli.cmd_backlog(
                    argparse.Namespace(
                        home=str(self.home), file=str(self.backlog_path), status=None, format="json"
                    )
                ),
                0,
            )
        listing = json.loads(out.getvalue())
        self.assertEqual(payload["backlog"]["counts"], listing["counts"])
        self.assertEqual(payload["backlog"]["blocked"], listing["counts"]["blocked"])
        status_agent = status["agent_message_counts"]["main"]
        self.assertEqual(payload["inbox"]["counts"], status_agent)
        self.assertEqual(payload["inbox"]["counts"].get("dismissed"), 1)
        self.assertEqual(payload["inbox"]["counts"].get("waiting"), 1)

    def test_counts_move_with_the_queue_so_a_brief_cannot_go_stale(self) -> None:
        code, text = self._run(json=True)
        self.assertEqual(code, 0)
        before = json.loads(text)["inbox"]["queued"]
        self.enqueue(subject="fresh arrival")
        _, text = self._run(json=True)
        self.assertEqual(json.loads(text)["inbox"]["queued"], before + 1)

    def test_text_output_is_bounded_with_truncation_marker(self) -> None:
        for index in range(20):
            self.enqueue(subject=f"queued item with a long subject {index}")
        code, text = self._run(max_bytes=700)
        self.assertEqual(code, 0)
        self.assertLessEqual(len(text.encode("utf-8")), 700)
        self.assertIn("digest truncated:", text)

    def test_json_output_is_bounded_and_still_parses(self) -> None:
        for index in range(20):
            self.enqueue(subject=f"queued item with a long subject {index}")
        code, text = self._run(json=True, max_bytes=900)
        self.assertEqual(code, 0)
        payload = json.loads(text)
        self.assertTrue(payload["truncated"])
        self.assertIn("truncation_marker", payload)
        self.assertLessEqual(len(text.encode("utf-8")), 900)
        # Counts survive truncation; only list items are dropped.
        self.assertEqual(payload["counts"]["inbox"].get("queued"), 20)

    def test_unknown_agent_is_a_config_error(self) -> None:
        with self.assertRaises(cli.ConfigError):
            self._run(agent="nobody")

    def test_help_marks_show_as_the_source_for_one_item(self) -> None:
        parser = cli.build_parser()
        digest = next(
            action
            for action in parser._subparsers._group_actions[0].choices.values()
            if action.prog.endswith("digest")
        )
        help_text = digest.format_help()
        self.assertIn("show <msg>", help_text)
        self.assertIn("Read-only", help_text)
        self.assertIn("--max-bytes", help_text)

    def test_backlog_parse_is_the_same_source_as_backlog_list(self) -> None:
        items = backlog.parse(self.backlog_path.read_text(encoding="utf-8"))
        code, text = self._run(json=True)
        self.assertEqual(code, 0)
        payload = json.loads(text)
        self.assertEqual(payload["backlog"]["counts"], backlog.counts(items))
        self.assertEqual(payload["backlog"]["next_ready"]["id"], backlog.next_ready(items)["id"])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
