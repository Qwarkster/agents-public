"""SI-181: per-tool-class history compaction.

Read-only bash/view/grep results stub after one turn while edit/create/test
results keep the K-turn replay window. Saved bytes are reported per class in
``history_saved_bytes.by_class``.

Run with:
    python3 -m unittest system.tests.test_compact_per_tool_class -v
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import context_budget, db, metrics, prompts  # noqa: E402
from agentsctl.config import AgentConfig, Org, Settings  # noqa: E402

PAYLOAD = "tool output line\n" * 400
EDIT_PAYLOAD = "diff line\n" * 400


def history(
    turns: int = 11,
    *,
    read_turn: int = 2,
    edit_turn: int = 1,
    read_tool: str = "bash",
    read_args: dict | None = None,
    edit_tool: str = "edit",
) -> list[dict]:
    if read_args is None:
        read_args = {"command": "sed -n '1,200p' big.log"}
    events: list[dict] = [
        {"type": "user.message", "data": {"content": "first user message"}}
    ]
    for turn in range(turns):
        events.append(
            {"type": "assistant.message", "data": {"content": f"turn {turn} reply"}}
        )
        if turn == edit_turn:
            events.append(
                {
                    "type": "tool.execution_start",
                    "data": {
                        "toolCallId": "c_edit",
                        "toolName": edit_tool,
                        "arguments": {"path": "system/agentsctl/a.py"},
                    },
                }
            )
            events.append(
                {
                    "type": "tool.execution_complete",
                    "data": {
                        "toolCallId": "c_edit",
                        "result": {"content": EDIT_PAYLOAD},
                    },
                }
            )
        if turn == read_turn:
            events.append(
                {
                    "type": "tool.execution_start",
                    "data": {
                        "toolCallId": "c_read",
                        "toolName": read_tool,
                        "arguments": read_args,
                    },
                }
            )
            events.append(
                {
                    "type": "tool.execution_complete",
                    "data": {
                        "toolCallId": "c_read",
                        "result": {"content": PAYLOAD},
                    },
                }
            )
    return events


def content(events: list[dict], call_id: str) -> str:
    for event in events:
        if (
            event.get("type") == "tool.execution_complete"
            and event.get("data", {}).get("toolCallId") == call_id
        ):
            return event["data"]["result"]["content"]
    raise AssertionError(f"missing tool result {call_id}")


class CompactPerToolClassTests(unittest.TestCase):
    def test_read_bash_compacts_after_one_turn_edit_survives_k(self) -> None:
        original = history(turns=11)
        compacted, stats = context_budget.compact_history(original, keep_turns=10)

        read_result = content(compacted, "c_read")
        self.assertTrue(
            read_result.startswith("[tool result elided: bash call c_read,")
        )
        self.assertEqual(EDIT_PAYLOAD, content(compacted, "c_edit"))
        self.assertEqual(1, stats["compacted"])
        self.assertGreater(stats["saved_bytes"], 0)
        self.assertEqual(
            {"read": stats["saved_bytes"]}, stats["saved_bytes_by_class"]
        )
        self.assertEqual(
            stats["saved_bytes"], stats["history_saved_bytes"]["total"]
        )
        self.assertEqual(
            stats["saved_bytes_by_class"],
            stats["history_saved_bytes"]["by_class"],
        )
        # Input transcript is untouched.
        self.assertEqual(PAYLOAD, content(original, "c_read"))

    def test_edit_result_stubs_at_turn_11(self) -> None:
        at_ten, _ = context_budget.compact_history(history(turns=11), keep_turns=10)
        self.assertEqual(EDIT_PAYLOAD, content(at_ten, "c_edit"))

        at_eleven, stats = context_budget.compact_history(
            history(turns=12), keep_turns=10
        )
        self.assertTrue(
            content(at_eleven, "c_edit").startswith(
                "[tool result elided: edit call c_edit,"
            )
        )
        self.assertGreater(stats["saved_bytes_by_class"]["edit"], 0)
        self.assertGreater(stats["saved_bytes_by_class"]["read"], 0)
        self.assertEqual(2, stats["compacted"])
        # Stats by_class sums to saved_bytes and names both classes.
        self.assertEqual(
            stats["saved_bytes"], sum(stats["saved_bytes_by_class"].values())
        )
        self.assertEqual(
            {"read", "edit"}, set(stats["history_saved_bytes"]["by_class"])
        )

    def test_view_grep_compact_after_one_turn_create_test_keep_k(self) -> None:
        for tool_name in ("view", "grep"):
            compacted, stats = context_budget.compact_history(
                history(turns=11, read_tool=tool_name, edit_tool="create"),
                keep_turns=10,
            )
            self.assertTrue(
                content(compacted, "c_read").startswith(
                    f"[tool result elided: {tool_name} call c_read,"
                )
            )
            self.assertEqual(EDIT_PAYLOAD, content(compacted, "c_edit"))
            self.assertEqual(1, stats["compacted"])
            self.assertIn("read", stats["saved_bytes_by_class"])

        # A test command result is not read-only: it keeps the K-turn window.
        compacted, _ = context_budget.compact_history(
            history(
                turns=11,
                read_tool="bash",
                read_args={"command": "python3 -m unittest system.tests.test_core"},
                edit_tool="test",
            ),
            keep_turns=10,
        )
        self.assertEqual(PAYLOAD, content(compacted, "c_read"))
        self.assertEqual(EDIT_PAYLOAD, content(compacted, "c_edit"))

    def test_tool_classification_is_conservative(self) -> None:
        self.assertEqual(
            "read",
            context_budget.history_tool_class(
                "bash", {"command": "sed -n '1,40p' a.py"}
            ),
        )
        self.assertEqual(
            "read",
            context_budget.history_tool_class(
                "bash", {"command": "cat a.py | grep needle"}
            ),
        )
        self.assertEqual(
            "other",
            context_budget.history_tool_class(
                "bash", {"command": "sed -i 's/a/b/' a.py"}
            ),
        )
        self.assertEqual(
            "other",
            context_budget.history_tool_class(
                "bash", {"command": "cat a.py > b.py"}
            ),
        )
        self.assertEqual(
            "test",
            context_budget.history_tool_class("bash", {"command": "pytest -q"}),
        )
        self.assertEqual(
            "test",
            context_budget.history_tool_class(
                "bash", {"command": "python3 -m unittest system.tests.test_core"}
            ),
        )
        self.assertEqual("read", context_budget.history_tool_class("view", {}))
        self.assertEqual("read", context_budget.history_tool_class("grep", {}))
        self.assertEqual("edit", context_budget.history_tool_class("edit", {}))
        self.assertEqual("edit", context_budget.history_tool_class("create", {}))
        self.assertEqual("other", context_budget.history_tool_class("bash", None))

    def test_zero_turns_disables_every_class(self) -> None:
        events = history(turns=12)
        untouched, stats = context_budget.compact_history(events, keep_turns=0)
        self.assertEqual(events, untouched)
        self.assertEqual(0, stats["compacted"])
        self.assertEqual({}, stats["saved_bytes_by_class"])
        self.assertEqual(
            {"total": 0, "by_class": {}}, stats["history_saved_bytes"]
        )


class HistorySavedBytesReportingTests(unittest.TestCase):
    def test_prompt_meta_reports_history_saved_bytes_by_class(self) -> None:
        agent = AgentConfig(name="main", role="Chief of Staff")
        message = {
            "id": "msg_si181_prompt",
            "root_id": "msg_si181_prompt",
            "reply_to": None,
            "sender": "human",
            "type": "task",
            "priority": 1,
            "subject": "compact by class",
            "body": "body",
            "refs_json": "{}",
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            org = Org(
                agents={"main": agent},
                projects={},
                schedules=[],
                defaults={},
                source=root / "org.json",
                limits={"context_compact_after_turns": 10},
            )
            meta: dict = {}
            prompts.build_prompt(
                agent=agent,
                project=None,
                message=message,
                org=org,
                home=root,
                result_path=root / "runtime" / "out" / "run_x" / "result.json",
                cwd=root,
                meta=meta,
                history=history(turns=12),
            )
        by_class = meta["history_saved_bytes_by_class"]
        self.assertGreater(by_class["read"], 0)
        self.assertGreater(by_class["edit"], 0)
        self.assertEqual(meta["history_saved_bytes"], sum(by_class.values()))

    def test_context_report_and_metrics_expose_by_class(self) -> None:
        events = history(turns=12)
        compacted, stats = context_budget.compact_history(events, keep_turns=10)
        self.assertTrue(content(compacted, "c_read").startswith("[tool result elided"))
        prompt_meta = {
            "history_turns": stats["turns"],
            "history_compacted": stats["compacted"],
            "history_compacted_bytes": stats["compacted_bytes"],
            "history_saved_bytes": stats["saved_bytes"],
            "history_saved_bytes_by_class": stats["saved_bytes_by_class"],
        }
        with tempfile.TemporaryDirectory() as tmp:
            conn = db.connect(Path(tmp) / "org.db")
            db.init_db(conn)
            conn.execute(
                "INSERT INTO messages(id, root_id, sender, recipient, type,"
                " subject, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "msg_si181",
                    "msg_si181",
                    "human",
                    "ops",
                    "task",
                    "si-181",
                    "2026-12-17T00:00:00Z",
                    "2026-12-17T00:00:00Z",
                ),
            )
            conn.execute(
                "INSERT INTO runs(id, message_id, agent, status, started_at, tokens_json)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    "run_si181",
                    "msg_si181",
                    "ops",
                    "completed",
                    "2026-12-17T00:00:00Z",
                    json.dumps(
                        {"prompt": prompt_meta, "context": {"by_tool": {}}}
                    ),
                ),
            )
            conn.commit()
            report = metrics.context_report(conn, last=5)
            conn.close()
        totals = report["totals"]["history_saved_bytes"]
        self.assertEqual(stats["saved_bytes"], totals["total"])
        self.assertEqual(stats["saved_bytes_by_class"], totals["by_class"])
        rendered = metrics.render_context_report(report)
        self.assertIn("history_saved_bytes.by_class:", rendered)
        self.assertIn("read=", rendered)
        self.assertIn("edit=", rendered)


if __name__ == "__main__":
    unittest.main()
