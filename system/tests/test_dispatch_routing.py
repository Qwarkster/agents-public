"""P5: machine-checkable owner routing, warn-only for this release.

`system/config/routing.json` maps a recipient to the task categories it owns,
derived from `org/ROLES.md` rules 1-16. A `next_actions` entry whose detected
category the recipient may not execute is recorded with `reason=routing` in the
run summary and audit log, but still dispatched. Unknown recipients keep failing
with `action.unknown_agent` (no regression).

Run with:  python3 -m unittest system.tests.test_dispatch_routing -v
"""

from __future__ import annotations

import dataclasses
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agentsctl import dispatch_routing, runner  # noqa: E402
from agentsctl.config import AgentConfig, Org  # noqa: E402
from agentsctl.models import AgentResult  # noqa: E402
from test_core import OrgTestCase  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
ORG_CONFIG = ROOT / "system" / "config" / "org.json"


class CategoryTests(unittest.TestCase):
    def test_type_wins_for_unambiguous_kinds(self) -> None:
        self.assertEqual(dispatch_routing.category_for({"type": "review_request"}), "review")
        self.assertEqual(dispatch_routing.category_for({"type": "report"}), "report")

    def test_subject_keywords(self) -> None:
        cases = {
            "Implement the harness loop guard": "implement",
            "Fix the scheduler crash": "implement",
            "Review PR #991 before merge": "review",
            "Research provider rate limits": "research",
            "Triage the ambiguous inbox request": "triage",
            "Run the suite on this branch": "test",
            "Deploy the new release": "deploy",
            "Staffing and capacity review": "roles",
            "Standup report": "report",
        }
        for subject, expected in cases.items():
            self.assertEqual(
                dispatch_routing.category_for({"type": "task", "subject": subject}),
                expected,
                subject,
            )

    def test_unknown_intent_is_other(self) -> None:
        self.assertEqual(dispatch_routing.category_for({"type": "task", "subject": "ping"}), "other")

    def test_review_pass_uses_recipient_owned_category(self) -> None:
        researcher = {
            "type": "task",
            "subject": "Self-improvement review pass 2026-12-20: cited feature-gap findings doc",
        }
        ops = {
            "type": "task",
            "subject": "Convert 5 accepted review-pass rows to backlog SI-207..SI-211",
        }
        self.assertEqual(
            dispatch_routing.category_for(researcher, allowed={"research", "report", "other"}),
            "research",
        )
        self.assertEqual(
            dispatch_routing.category_for(ops, allowed={"implement", "report", "other"}),
            "implement",
        )
        self.assertNotEqual(dispatch_routing.category_for(researcher), "review")
        self.assertNotEqual(dispatch_routing.category_for(ops), "review")

    def test_docs_only_merge_is_review_not_implement(self) -> None:
        action = {
            "type": "task",
            "subject": "Merge docs-only PR #1464: close SI-200 row",
            "body": "PR #1464 (branch agent/ops/si-200-row-close) changes only org/SELF-IMPROVEMENT.md.",
        }
        self.assertEqual(dispatch_routing.category_for(action), "review")

    def test_explicit_category_wins_and_invalid_is_ignored(self) -> None:
        self.assertEqual(
            dispatch_routing.category_for(
                {"type": "task", "subject": "Implement x", "category": "report"}
            ),
            "report",
        )
        self.assertEqual(
            dispatch_routing.category_for(
                {"type": "task", "subject": "Implement x", "category": "not-a-category"}
            ),
            "implement",
        )


class TableTests(unittest.TestCase):
    def test_table_loads_and_missing_file_is_none(self) -> None:
        table = dispatch_routing.load_table(ORG_CONFIG)
        self.assertIsNotNone(table)
        self.assertFalse(table["recipients"]["main"]["execute"])
        self.assertIsNone(dispatch_routing.load_table(Path("/nonexistent/org.json")))

    def test_violation_for_main_execute(self) -> None:
        table = dispatch_routing.load_table(ORG_CONFIG)
        self.assertIsNotNone(
            dispatch_routing.violation(
                table, "main", {"type": "task", "subject": "Implement the parser"}
            )
        )
        self.assertIsNone(
            dispatch_routing.violation(
                table, "implementer", {"type": "task", "subject": "Implement the parser"}
            )
        )
        # An unknown recipient is not this table's business.
        self.assertIsNone(
            dispatch_routing.violation(table, "nobody", {"type": "task", "subject": "Implement x"})
        )

    def test_no_entry_allows_an_execution_category_while_forbidding_execution(self) -> None:
        table = dispatch_routing.load_table(ORG_CONFIG)
        self.assertIsNotNone(table)
        for name, entry in table["recipients"].items():
            if entry.get("execute") is False:
                overlap = set(entry.get("allowed") or []) & dispatch_routing.EXECUTION_CATEGORIES
                self.assertFalse(
                    overlap, f"{name} allows {sorted(overlap)} while execute is false"
                )

    def test_catalog_boundaries(self) -> None:
        table = dispatch_routing.load_table(ORG_CONFIG)
        self.assertIsNotNone(table)
        # Rule 3: review is the reviewer's; main only dispatches (rule 15).
        self.assertTrue(
            dispatch_routing.violation(table, "main", {"type": "review_request"})
        )
        self.assertIsNone(
            dispatch_routing.violation(table, "reviewer", {"type": "review_request"})
        )
        # Rule 12: reviewer runs the independent test lane.
        self.assertIsNone(
            dispatch_routing.violation(
                table, "reviewer", {"type": "task", "subject": "Run the suite on branch x"}
            )
        )
        # Rule 11 and the deploy workflow: pm owns the deploy decision and queues ops.
        self.assertIsNone(
            dispatch_routing.violation(
                table, "pm", {"type": "task", "subject": "Deploy site home after the merge"}
            )
        )

    def test_recipient_owned_review_pass_and_docs_merge_do_not_warn(self) -> None:
        table = dispatch_routing.load_table(ORG_CONFIG)
        self.assertIsNotNone(table)
        self.assertIsNone(
            dispatch_routing.violation(
                table,
                "researcher",
                {
                    "type": "task",
                    "subject": "Self-improvement review pass 2026-12-20: cited feature-gap findings doc",
                },
            )
        )
        self.assertIsNone(
            dispatch_routing.violation(
                table,
                "ops",
                {
                    "type": "task",
                    "subject": "Convert 5 accepted review-pass rows to backlog SI-207..SI-211",
                },
            )
        )
        self.assertIsNone(
            dispatch_routing.violation(
                table,
                "pm",
                {
                    "type": "task",
                    "subject": "Merge docs-only PR #1464: close SI-200 row",
                    "body": "PR #1464 (branch agent/ops/si-200-row-close) is docs-only.",
                },
            )
        )
        # An explicit category still overrides a keyword misclassification.
        self.assertIsNone(
            dispatch_routing.violation(
                table,
                "main",
                {
                    "type": "task",
                    "subject": "SI-197 PR #1455 open: fill row, mark done",
                    "category": "report",
                },
            )
        )
        # A non-owner still warns: implementer must not be dispatched a merge.
        self.assertIsNotNone(
            dispatch_routing.violation(
                table,
                "implementer",
                {"type": "task", "subject": "Merge docs-only PR #1464: close SI-200 row"},
            )
        )


class EnqueueWarnOnlyTests(OrgTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.org = dataclasses.replace(
            self.org,
            agents={
                "main": self.agent,
                "ops": AgentConfig(name="ops", role="Org infrastructure engineer"),
                "implementer": AgentConfig(name="implementer", role="Software engineer"),
            },
            source=ORG_CONFIG,
        )

    def _enqueue(self, to: str, subject: str):
        message_id = self.enqueue(type="task", subject="delegate it", project="agents")
        result = AgentResult.from_dict(
            {
                "status": "done",
                "summary": "delegating",
                "next_actions": [{"to": to, "type": "task", "subject": subject, "body": "do it"}],
            }
        )
        warnings: list[dict] = []
        failures: list[dict] = []
        created = runner._enqueue_actions(
            self.conn,
            self.org,
            AgentConfig(name="ops"),
            self.message_row(message_id),
            result,
            self.mailbox,
            run_id="run_routing",
            failures=failures,
            warnings=warnings,
        )
        return created, warnings, failures

    def test_main_asked_to_implement_is_warned_but_dispatched(self) -> None:
        created, warnings, failures = self._enqueue("main", "Implement the harness loop guard")
        self.assertEqual(len(created), 1)
        self.assertEqual(failures, [])
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0]["category"], "implement")
        self.assertIn("may not execute", warnings[0]["detail"])
        rows = self.conn.execute(
            "SELECT * FROM audit WHERE action = 'action.routing_warn'"
        ).fetchall()
        self.assertEqual(len(rows), 1)
        detail = json.loads(rows[0]["detail_json"])
        self.assertEqual(detail["reason"], "routing")
        self.assertEqual(detail["category"], "implement")

    def test_implementer_is_accepted_without_a_warning(self) -> None:
        created, warnings, failures = self._enqueue("implementer", "Implement the parser fix")
        self.assertEqual(len(created), 1)
        self.assertEqual(warnings, [])
        self.assertEqual(failures, [])

    def test_unknown_recipient_still_fails_as_action_unknown_agent(self) -> None:
        created, warnings, failures = self._enqueue("nobody", "Implement the parser fix")
        self.assertEqual(created, [])
        self.assertEqual(warnings, [])
        self.assertEqual(failures[0]["error"], "unknown agent")
        rows = self.conn.execute(
            "SELECT * FROM audit WHERE action = 'action.unknown_agent'"
        ).fetchall()
        self.assertEqual(len(rows), 1)

    def test_explicit_category_reaches_enqueue_without_warning(self) -> None:
        message_id = self.enqueue(type="task", subject="delegate it", project="agents")
        result = AgentResult.from_dict(
            {
                "status": "done",
                "summary": "delegating",
                "next_actions": [
                    {
                        "to": "main",
                        "type": "task",
                        "subject": "Implement the harness loop guard",
                        "body": "do it",
                        "category": "report",
                    }
                ],
            }
        )
        self.assertEqual(result.next_actions[0]["category"], "report")
        warnings: list[dict] = []
        failures: list[dict] = []
        created = runner._enqueue_actions(
            self.conn,
            self.org,
            AgentConfig(name="ops"),
            self.message_row(message_id),
            result,
            self.mailbox,
            run_id="run_routing",
            failures=failures,
            warnings=warnings,
        )
        self.assertEqual(len(created), 1)
        self.assertEqual(warnings, [])
        self.assertEqual(failures, [])

    def test_changed_review_pass_enqueue_emits_no_routing_warn(self) -> None:
        created, warnings, failures = self._enqueue(
            "ops", "Convert 5 accepted review-pass rows to backlog SI-207..SI-211"
        )
        self.assertEqual(len(created), 1)
        self.assertEqual(warnings, [])
        self.assertEqual(failures, [])
        rows = self.conn.execute(
            "SELECT * FROM audit WHERE action = 'action.routing_warn'"
        ).fetchall()
        self.assertEqual(rows, [])

    def test_summary_note_names_the_reason(self) -> None:
        note = runner._note_routing_warnings(
            "delegated", [{"to": "main", "subject": "Implement x", "detail": "main may not execute implement work"}]
        )
        self.assertIn("ROUTING WARNINGS", note)
        self.assertIn("reason=routing", note)


if __name__ == "__main__":
    unittest.main()
