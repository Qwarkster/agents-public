"""Tests for the SI-129 gate-date backlog doctor."""

from __future__ import annotations

import unittest
from pathlib import Path

from agentsctl import backlog

REPO_ROOT = Path(__file__).resolve().parents[2]
LIVE_BACKLOG = REPO_ROOT / "org" / "SELF-IMPROVEMENT.md"

HEADER = "## Backlog\n\n| ID | Area | Item | Size | Status | Notes |\n|---|---|---|---|---|---|\n"

GATES = HEADER + (
    "| SI-201 | tooling | past gate | S | gated 2026-12-01 | Not before 2026-12-01; docs/behaviour-contract.md §6 |\n"
    "| SI-202 | tooling | future gate | S | gated 2027-01-01 | Not before 2027-01-01; docs/behaviour-contract.md §6 |\n"
    "| SI-203 | tooling | undated gate | S | gated | waiting on a human answer; docs/behaviour-contract.md §6 |\n"
    "| SI-204 | tooling | invalid gate date | S | gated 2026-13-99 | bad date; docs/behaviour-contract.md §6 |\n"
    "| SI-205 | tooling | blocked row | S | blocked | PR #99 merged 2026-11-20; docs/behaviour-contract.md §6 |\n"
    "| SI-206 | tooling | gate today | S | gated 2026-12-12 | Not before 2026-12-12; docs/behaviour-contract.md §6 |\n"
)

EVIDENCE = HEADER + (
    "| SI-301 | tooling | pending merged claim | S | pending | PR #935 (branch agent/x, "
    "head abc1234) squash-merged to main as 1c14d62 |\n"
    "| SI-302 | tooling | ready merged claim | S | ready | PR #44 already landed |\n"
    "| SI-303 | tooling | unmerged PR | S | pending | #15 under review |\n"
    "| SI-304 | tooling | unrelated merged PR | S | pending | wave gating (pm sprint-2, PR #228) |\n"
    "| SI-305 | tooling | unmerged unrelated PR | S | ready | wave gating (PR #229) |\n"
    "| SI-306 | tooling | in progress still open | S | in_progress | PR #15 open |\n"
)


def _resolve_evidence(number: int):
    return {935: "MERGED", 44: "MERGED", 15: "OPEN", 228: "MERGED", 229: "OPEN"}.get(number)


class GateDateTests(unittest.TestCase):
    def test_gate_date_parsing(self) -> None:
        self.assertEqual(backlog.gate_date("gated 2026-12-01").isoformat(), "2026-12-01")
        self.assertEqual(backlog.gate_date("Gated: 2026-12-07").isoformat(), "2026-12-07")
        self.assertIsNone(backlog.gate_date("gated"))
        self.assertIsNone(backlog.gate_date("gated soon"))
        self.assertIsNone(backlog.gate_date("gated 2026-13-99"))
        self.assertIsNone(backlog.gate_date("ready"))

    def test_past_gates_are_reported_future_and_today_are_silent(self) -> None:
        report = backlog.doctor(
            backlog.parse(GATES), lambda _number: None, today="2026-12-12"
        )
        self.assertEqual(
            [(row["id"], row["kind"]) for row in report["findings"]],
            [
                ("SI-201", "gated_date_passed"),
                ("SI-203", "gated_undated"),
                ("SI-204", "gated_undated"),
            ],
        )
        self.assertEqual(report["unchecked"], [])

    def test_undated_gate_is_reported_as_unevaluable(self) -> None:
        report = backlog.doctor(
            backlog.parse(GATES), lambda _number: None, today="2026-12-12"
        )
        undated = next(row for row in report["findings"] if row["id"] == "SI-203")
        self.assertIsNone(undated["gate"])
        self.assertIn("can no longer be evaluated", undated["message"])

    def test_gate_reports_do_not_change_other_rows(self) -> None:
        report = backlog.doctor(
            backlog.parse(GATES), lambda _number: None, today="2026-12-12"
        )
        self.assertNotIn("SI-202", [row["id"] for row in report["findings"]])
        self.assertNotIn("SI-205", [row["id"] for row in report["findings"]])
        self.assertNotIn("SI-206", [row["id"] for row in report["findings"]])

    def test_live_stale_gates_si_003_and_si_104_are_surfaced(self) -> None:
        items = backlog.parse(LIVE_BACKLOG.read_text(encoding="utf-8"))
        by_id = {item["id"]: item for item in items}
        for item_id in ("SI-003", "SI-104"):
            item = by_id.get(item_id)
            if item is None or item["state"] != "gated":
                self.skipTest(f"{item_id} is no longer a gated row")
        report = backlog.doctor(items, lambda _number: None, today="2026-12-12")
        flagged = {row["id"] for row in report["findings"] if row["kind"] == "gated_date_passed"}
        self.assertIn("SI-003", flagged)
        self.assertIn("SI-104", flagged)


if __name__ == "__main__":
    unittest.main()
