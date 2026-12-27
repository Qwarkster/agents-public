"""Tests for the SI-130 merged-evidence doctor for pending and ready rows."""

from __future__ import annotations

import unittest
from pathlib import Path

from agentsctl import backlog

REPO_ROOT = Path(__file__).resolve().parents[2]
LIVE_BACKLOG = REPO_ROOT / "org" / "SELF-IMPROVEMENT.md"

HEADER = "## Backlog\n\n| ID | Area | Item | Size | Status | Notes |\n|---|---|---|---|---|---|\n"

EVIDENCE = HEADER + (
    "| SI-301 | tooling | pending merged claim | S | pending | PR #935 (branch agent/x, "
    "head abc1234) squash-merged to main as 1c14d62; docs/behaviour-contract.md §6 |\n"
    "| SI-302 | tooling | ready merged claim | S | ready | PR #44 already landed; docs/behaviour-contract.md §6 |\n"
    "| SI-303 | tooling | unmerged PR | S | pending | #15 under review; docs/behaviour-contract.md §6 |\n"
    "| SI-304 | tooling | unrelated merged PR | S | pending | wave gating (pm sprint-2, PR #228); docs/behaviour-contract.md §6 |\n"
    "| SI-305 | tooling | unmerged unrelated PR | S | ready | wave gating (PR #229); docs/behaviour-contract.md §6 |\n"
    "| SI-306 | tooling | in progress still open | S | in_progress | PR #15 open; docs/behaviour-contract.md §6 |\n"
)


def _resolve_evidence(number: int):
    return {935: "MERGED", 44: "MERGED", 15: "OPEN", 228: "MERGED", 229: "OPEN"}.get(number)


class MergedEvidenceTests(unittest.TestCase):
    def test_squash_merged_claim_is_recognised(self) -> None:
        notes = (
            "PR #935 (branch agent/ops/si-035-ctx-isolation, head 2dad3eb) "
            "squash-merged to main as 1c14d62"
        )
        self.assertEqual(backlog.merged_claim_refs(notes), [935])

    def test_pending_and_ready_claims_are_flagged(self) -> None:
        report = backlog.doctor(backlog.parse(EVIDENCE), _resolve_evidence)
        self.assertEqual(
            [(row["id"], row["kind"], row["pr"]) for row in report["findings"]],
            [
                ("SI-301", "pending_merged_evidence", 935),
                ("SI-302", "ready_superseded", 44),
            ],
        )

    def test_unmerged_or_unrelated_pr_is_silent(self) -> None:
        flagged = {
            row["id"] for row in backlog.doctor(backlog.parse(EVIDENCE), _resolve_evidence)["findings"]
        }
        self.assertNotIn("SI-303", flagged)
        self.assertNotIn("SI-304", flagged)
        self.assertNotIn("SI-305", flagged)
        self.assertNotIn("SI-306", flagged)

    def test_unreadable_state_is_unchecked_not_a_finding(self) -> None:
        report = backlog.doctor(backlog.parse(EVIDENCE), lambda _number: None)
        self.assertEqual(report["findings"], [])
        self.assertIn({"id": "SI-301", "state": "pending", "pr": 935}, report["unchecked"])

    def test_live_si_035_is_flagged_for_merged_935(self) -> None:
        items = backlog.parse(LIVE_BACKLOG.read_text(encoding="utf-8"))
        by_id = {item["id"]: item for item in items}
        item = by_id.get("SI-035")
        if item is None or item["state"] not in ("pending", "ready"):
            self.skipTest("SI-035 is no longer a pending/ready row")
        report = backlog.doctor(
            items, lambda number: "MERGED" if number == 935 else "OPEN"
        )
        self.assertIn("SI-035", [row["id"] for row in report["findings"]])


if __name__ == "__main__":
    unittest.main()
