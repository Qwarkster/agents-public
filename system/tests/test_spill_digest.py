"""SI-183: spill digest fields and a ready ctx digest slice command.

Run with:  python3 -m unittest system.tests.test_spill_digest -v
"""

from __future__ import annotations

import json
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import context_budget, db, runner, trace as trace_store  # noqa: E402
from agentsctl.config import Settings  # noqa: E402
from agentsctl.context_budget import ContextBudget  # noqa: E402
from agentsctl.models import AgentResult  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]


def _digest_line(kept: str) -> str:
    start = kept.index("\n[spill digest:")
    end = kept.index("]\n", start) + 2
    return kept[start:end]


def _field(digest_line: str, name: str) -> str:
    body = digest_line.strip("\n")
    body = body.removeprefix("[spill digest: ").removesuffix("]")
    match = re.search(
        rf"(?:^|; ){re.escape(name)}=(\"(?:\\.|[^\"\\])*\"|[^;]+)", body
    )
    if match is None:
        raise AssertionError(f"missing {name} in {digest_line!r}")
    value = match.group(1)
    if value.startswith('"'):
        return json.loads(value)
    return value


def _large_text(lines: int = 120) -> str:
    return "\n".join(f"line {index:03d} " + "x" * 44 for index in range(lines)) + "\n"


class SpillDigestTests(unittest.TestCase):
    def test_marker_carries_digest_fields_and_ready_slice_command(self) -> None:
        text = _large_text()
        encoded = text.encode("utf-8")
        self.assertGreater(len(encoded), 5_000)
        with tempfile.TemporaryDirectory() as tmp:
            budget = ContextBudget(0, per_tool_limit=1000, spill_dir=tmp)
            kept, omitted = budget.feed(text, tool="bash")

            self.assertGreater(omitted, 0)
            body = kept.split("[elided ", 1)[1]
            after_at = body.split(" bytes at ", 1)[1]
            spill_path = Path(after_at[: after_at.index("]")])
            self.assertTrue(spill_path.is_file())
            spill_bytes = spill_path.read_bytes()
            self.assertEqual(len(spill_bytes), omitted)
            self.assertEqual(spill_bytes, encoded[budget_kept_span(kept)])

            digest = _digest_line(kept)
            spill_lines = spill_bytes.decode("utf-8").splitlines()
            self.assertGreater(len(spill_lines), context_budget.SPILL_DIGEST_SLICE_LINES)
            self.assertEqual(_field(digest, "type"), "text")
            self.assertEqual(_field(digest, "lines"), str(len(spill_lines)))
            self.assertEqual(_field(digest, "first"), spill_lines[0].strip())
            self.assertEqual(_field(digest, "last"), spill_lines[-1].strip())
            self.assertEqual(_field(digest, "view_range"), "[1, 20]")
            self.assertEqual(_field(digest, "spill_index"), "1/1")

            command = _field(digest, "command")
            self.assertIn(str(spill_path), command)
            self.assertIn("--view-range 1-20", command)
            result = subprocess.run(
                command,
                shell=True,
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(0, result.returncode, result.stderr)
            expected = b"".join(spill_bytes.splitlines(keepends=True)[:20]).decode(
                "utf-8"
            )
            self.assertEqual(expected, result.stdout)
            self.assertNotIn(spill_lines[20], result.stdout)

            digest_bytes = len(digest.encode("utf-8"))
            self.assertEqual(digest_bytes, budget.spill_digest_bytes)
            self.assertEqual(digest_bytes, budget.stats()["spill_digest_bytes"])

            second = budget.feed(
                text.replace("line 000", "line 000!"),
                tool="bash",
            )[0]
            second_digest = _digest_line(second)
            self.assertEqual(_field(second_digest, "spill_index"), "2/2")

    def test_json_result_type_is_named_in_digest(self) -> None:
        payload = {"items": [f"record {index:03d} " + "y" * 30 for index in range(120)]}
        text = json.dumps(payload, indent=2) + "\n"
        self.assertGreater(len(text.encode("utf-8")), 4_000)
        with tempfile.TemporaryDirectory() as tmp:
            budget = ContextBudget(0, per_tool_limit=800, spill_dir=tmp)
            kept, omitted = budget.feed(text, tool="bash")
            self.assertGreater(omitted, 0)
            digest = _digest_line(kept)
            self.assertEqual(_field(digest, "type"), "json")

    def test_small_result_is_unchanged_and_writes_no_digest(self) -> None:
        text = "small output\nsecond line\n"
        with tempfile.TemporaryDirectory() as tmp:
            budget = ContextBudget(0, per_tool_limit=1000, spill_dir=tmp)
            kept, omitted = budget.feed(text, tool="bash")
            self.assertEqual(text, kept)
            self.assertEqual(0, omitted)
            self.assertNotIn("[spill digest:", kept)
            self.assertEqual(0, budget.spill_digest_bytes)
            self.assertEqual([], budget.spill_files)

    def test_audit_and_context_report_record_spill_digest_bytes(self) -> None:
        text = _large_text()
        with tempfile.TemporaryDirectory() as tmp:
            budget = ContextBudget(0, per_tool_limit=1000, spill_dir=tmp)
            event = {
                "type": "tool.execution_complete",
                "data": {
                    "toolCallId": "c1",
                    "result": {"content": text},
                },
            }
            audit = context_budget.truncate_tool_event(
                event, budget, {"c1": "bash"}
            )
            self.assertIsNotNone(audit)
            self.assertEqual(
                budget.spill_digest_bytes,
                audit["data"]["spill_digest_bytes"],
            )
            self.assertGreater(audit["data"]["spill_digest_bytes"], 0)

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
            conn.execute(
                "INSERT INTO runs (id, agent, status, started_at, tokens_json)"
                " VALUES ('run_a', 'ops', 'completed', '2026-12-17T00:00:00Z', ?)",
                (
                    json.dumps(
                        {
                            "context": {
                                "truncations": 1,
                                "spill_paths": budget.spill_files,
                                "spill_digest_bytes": budget.spill_digest_bytes,
                            }
                        }
                    ),
                ),
            )
            conn.execute(
                "INSERT INTO events (run_id, seq, ts, type, payload) VALUES"
                " ('run_a', 1, '2026-12-17T00:00:01Z', 'context.truncated', ?)",
                (json.dumps({"type": "context.truncated", "data": audit["data"]}),),
            )
            from agentsctl import metrics

            report = metrics.context_report(conn, last=10)
            self.assertEqual(
                budget.spill_digest_bytes,
                report["totals"]["spill_digest_bytes"],
            )
            self.assertEqual(
                budget.spill_digest_bytes,
                report["runs"][0]["spill_digest_bytes"],
            )
            self.assertIn(
                f"spill_digest_bytes={budget.spill_digest_bytes}",
                metrics.render_context_report(report),
            )
            conn.close()


class SpillDigestRetentionTests(unittest.TestCase):
    def test_unreferenced_digest_spill_is_deleted_and_referenced_one_kept(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            settings = Settings(home=home, file_env={}, env={})
            settings.ensure_dirs()
            conn = db.connect(settings.db_path)
            db.init_db(conn)
            run_id = "run_spill_digest"
            now = db.iso()
            conn.execute(
                "INSERT INTO messages (id, root_id, sender, recipient, type, subject,"
                " body, state, created_at, updated_at) VALUES ('msg_1', 'msg_1',"
                " 'main', 'ops', 'task', 'work', '', 'done', ?, ?)",
                (now, now),
            )
            conn.execute(
                "INSERT INTO runs (id, message_id, agent, status, started_at, ended_at,"
                " tokens_json) VALUES (?, 'msg_1', 'ops', 'completed', ?, ?, ?)",
                (run_id, now, now, json.dumps({"context": {"truncations": 1}})),
            )
            conn.commit()
            run_dir = trace_store.runs_dir(settings.runtime_dir) / run_id
            run_dir.mkdir(parents=True, exist_ok=True)
            budget = ContextBudget(0, per_tool_limit=1000, spill_dir=run_dir)
            kept, _ = budget.feed(_large_text(), tool="bash")
            self.assertIn("[spill digest:", kept)
            spill = Path(budget.spill_files[0])
            self.assertTrue(spill.is_file())

            report = runner.reclaim_spills(
                conn, settings, run_id, result=AgentResult(summary="done")
            )
            self.assertFalse(spill.exists())
            self.assertGreater(report["reclaimed_bytes"], 0)

            # Recreate the spill and cite it from the result: retention keeps it.
            rebuilt, _ = ContextBudget(
                0, per_tool_limit=1000, spill_dir=run_dir
            ).feed(_large_text(), tool="bash")
            self.assertIn("[spill digest:", rebuilt)
            referenced = Path(run_dir / "tool-1.log")
            self.assertTrue(referenced.is_file())
            kept_report = runner.reclaim_spills(
                conn,
                settings,
                run_id,
                result=AgentResult(
                    summary="done",
                    artifacts=[{"type": "file", "url": str(referenced)}],
                ),
            )
            self.assertTrue(referenced.is_file())
            self.assertIn(str(referenced), kept_report["kept"])
            conn.close()


def budget_kept_span(kept: str) -> slice:
    """The byte slice of the original result that the spill holds (SI-058)."""
    match = re.search(r"bytes (\d+)-(\d+); lines", kept)
    if match is None:
        raise AssertionError(f"missing byte range in {kept!r}")
    return slice(int(match.group(1)), int(match.group(2)))


if __name__ == "__main__":
    unittest.main()
