"""Deployment-target coalescing: one restart per open target, newest commit wins."""

import json
import unittest

from system.agentsctl import inbox
from system.agentsctl.models import Envelope
from system.tests.test_core import OrgTestCase

PM_BODY = (
    "accelerate merged a7a672d. Please fast-forward the home :8787 panel and "
    "restart it so /api/health reports a7a672d."
)
FRONTEND_BODY = (
    "Restart the home :8787 panel to a7a672d; the tabs scroll fix is on main. "
    "Confirm the served page contains box.classList.remove(\"empty\")."
)
# The Lantern Phase 1 approved-plan boilerplate: 'serve' inside llama-server,
# ':20' inside the timestamp, and the date prefix of the artifact id all looked
# like a deployment target before 2027-01-01.
LANTERN_BOILERPLATE = (
    "Deliver the Lantern Phase 1 slice. Approved plan: optional loopback "
    "llama-server in phase 3. Observe the window opening 2027-01-01T05:20:49Z "
    "and record art-20270101-b5baf0 as the artifact. Do not merge; open a "
    "reviewable PR with tests."
)


class TargetCoalesceTests(OrgTestCase):
    def send(
        self,
        sender: str,
        subject: str,
        body: str,
        message_type: str = "task",
        refs: dict | None = None,
    ) -> str:
        payload = {
            "to": "main",
            "from": sender,
            "type": message_type,
            "subject": subject,
            "body": body,
        }
        if refs is not None:
            payload["refs"] = refs
        return inbox.enqueue(
            self.conn,
            Envelope.from_dict(payload),
            self.mailbox,
            ["main"],
        )

    def states(self) -> list[str]:
        return [row["state"] for row in self.conn.execute("SELECT state FROM messages ORDER BY created_at")]

    def test_identical_target_collapses_to_one_queued_task(self) -> None:
        first = self.send("pm", "Restart home :8787 to a7a672d", PM_BODY)
        second = self.send("pm", "Restart home :8787 to a7a672d", FRONTEND_BODY)
        self.assertNotEqual(first, second)
        self.assertEqual(self.message_row(first)["state"], "queued")
        row = self.message_row(second)
        self.assertEqual(row["state"], "cancelled")
        self.assertIn(first, row["cancel_reason"])
        self.assertEqual(self.states().count("queued"), 1)

    def test_different_sender_same_target_keeps_both_queued(self) -> None:
        self.send("pm", "Restart home :8787 to a7a672d", PM_BODY)
        self.send("frontend", "Restart home :8787 to a7a672d", FRONTEND_BODY)
        self.assertEqual(self.states(), ["queued", "queued"])

    def test_different_site_is_not_coalesced(self) -> None:
        self.send("pm", "Restart home :8787 to a7a672d", PM_BODY)
        self.send("pm", "Restart office :8788 to a7a672d", PM_BODY.replace(":8787", ":8788"))
        self.assertEqual(self.states(), ["queued", "queued"])

    def test_newer_commit_supersedes_queued_task(self) -> None:
        old = self.send("pm", "Restart home :8787 to a7a672d", PM_BODY)
        new = self.send("pm", "Restart home :8787 to b8b7f3e", PM_BODY.replace("a7a672d", "b8b7f3e"))
        old_row = self.message_row(old)
        self.assertEqual(old_row["state"], "cancelled")
        self.assertIn("superseded", old_row["cancel_reason"])
        self.assertIn(new, old_row["cancel_reason"])
        self.assertEqual(self.message_row(new)["state"], "queued")

    def test_task_without_target_keeps_existing_behaviour(self) -> None:
        # Distinct bodies: an identical re-send is a W9 duplicate, not a target test.
        self.send("pm", "Review the plan", "Please review the merge plan for a7a672d.")
        self.send("pm", "Review the plan", "Please review the merge plan for a7a672d today.")
        self.assertEqual(self.states(), ["queued", "queued"])

    def test_reports_are_never_coalesced(self) -> None:
        self.send("pm", "Home :8787 serves a7a672d", PM_BODY, message_type="report")
        self.send(
            "frontend", "Home :8787 serves a7a672d", PM_BODY + " Confirmed.",
            message_type="report",
        )
        self.assertEqual(self.states(), ["queued", "queued"])

    def test_restart_target_parses_site_and_sha(self) -> None:
        self.assertEqual(
            inbox.restart_target("fast-forward office :8787 to a7a672d"),
            {"project": "", "site": "8787", "sha": "a7a672d"},
        )
        self.assertIsNone(inbox.restart_target("no deployment here"))
        self.assertIsNone(inbox.restart_target("restart the panel on :8787"))

    def test_boilerplate_is_not_a_restart_target(self) -> None:
        # 'serve' (llama-server), ':20' (timestamp) and '20270101' (artifact id)
        # must not add up to a deployment target.
        self.assertIsNone(inbox.restart_target(LANTERN_BOILERPLATE, "lantern"))
        self.assertIsNone(
            inbox.restart_target(f"Restart llama-server.\n\n{LANTERN_BOILERPLATE}", "lantern")
        )

    def test_four_digit_site_and_commit_sha_is_a_restart_target(self) -> None:
        self.assertEqual(
            inbox.restart_target("fast-forward the panel on :8787 to 614102c", "agents"),
            {"project": "agents", "site": "8787", "sha": "614102c"},
        )
        self.assertEqual(
            inbox.restart_target("deploy office port 18787 at a7a672d"),
            {"project": "", "site": "18787", "sha": "a7a672d"},
        )

    def test_gated_sibling_tasks_with_shared_boilerplate_stay_queued(self) -> None:
        first = self.send("main", "Lantern Phase 1A", LANTERN_BOILERPLATE)
        gated = [
            self.send(
                "main",
                f"Lantern Phase 1 chain link {index}",
                LANTERN_BOILERPLATE,
                refs={"depends_on": [f"msg:{first}"]},
            )
            for index in range(2, 5)
        ]
        self.assertEqual(self.message_row(first)["state"], "queued")
        for message_id in gated:
            row = self.message_row(message_id)
            self.assertEqual(row["state"], "queued")
            self.assertIsNone(row["cancel_reason"])
        self.assertEqual(self.states(), ["queued", "queued", "queued", "queued"])

    def test_ungated_task_is_not_coalesced_into_gated_peer(self) -> None:
        gated = self.send(
            "main",
            "Restart home :8787 to a7a672d",
            PM_BODY,
            refs={"depends_on": ["pr:Qwarkster/agents#1"]},
        )
        ungated = self.send("main", "Restart home :8787 to a7a672d now", PM_BODY)
        self.assertEqual(self.message_row(gated)["state"], "queued")
        self.assertEqual(self.message_row(ungated)["state"], "queued")
        self.assertEqual(self.states(), ["queued", "queued"])

    def test_chain_apply_link_is_not_coalesced(self) -> None:
        first = self.send("main", "Lantern Phase 1A", LANTERN_BOILERPLATE)
        link = self.send(
            "main",
            "Lantern Phase 1 chain apply link",
            LANTERN_BOILERPLATE,
            refs={"chain_apply": first},
        )
        self.assertEqual(self.message_row(first)["state"], "queued")
        self.assertEqual(self.message_row(link)["state"], "queued")


if __name__ == "__main__":
    unittest.main()


class WorkTargetCoalesceTests(OrgTestCase):
    """One open task per recipient+PR, whatever the subject wording or intent."""

    def send(
        self,
        sender: str,
        subject: str,
        body: str,
        message_type: str = "task",
        recipient: str = "frontend",
    ) -> str:
        return inbox.enqueue(
            self.conn,
            Envelope.from_dict(
                {"to": recipient, "from": sender, "type": message_type, "subject": subject, "body": body}
            ),
            self.mailbox,
            [recipient],
        )

    def test_same_branch_different_subjects_collapses(self) -> None:
        first = self.send(
            "pm",
            "Rebase PR #298 (project browser panel) - conflicts with main",
            "PR Qwarkster/agents#298 (agent/frontend/project-browser-panel) is CONFLICTING/DIRTY.",
        )
        second = self.send(
            "pm",
            "Resolve conflicts on agents#298 (Projects panel) so CI can run",
            "PR Qwarkster/agents#298 (agent/frontend/project-browser-panel) is blocked.",
        )
        self.assertEqual(self.message_row(first)["state"], "queued")
        row = self.message_row(second)
        self.assertEqual(row["state"], "cancelled")
        self.assertIn(first, row["cancel_reason"])
        self.assertIn("agents#298", row["cancel_reason"])

    def test_same_repo_pr_without_branch_collapses(self) -> None:
        first = self.send("pm", "Rebase PR #299 onto main", "agents#299 must be rebased.")
        second = self.send("pm", "PR #299 is conflicting: fix it", "Qwarkster/agents#299 is DIRTY.")
        self.assertEqual(self.message_row(first)["state"], "queued")
        self.assertEqual(self.message_row(second)["state"], "cancelled")

    def test_different_branch_is_not_coalesced(self) -> None:
        self.send("pm", "Rebase breakout PR #2", "branch agent/frontend/breakout-height-aware")
        self.send("pm", "Rebase snake PR #3", "branch agent/frontend/snake-height-aware")
        states = [r["state"] for r in self.conn.execute("SELECT state FROM messages")]
        self.assertEqual(states, ["queued", "queued"])

    def test_same_pr_different_intent_coalesces_with_note(self) -> None:
        first = self.send("pm", "Rebase agents#298 onto main", "agents#298 is CONFLICTING.")
        second = self.send("pm", "Add test evidence to agents#298", "agents#298 needs the test block.")
        self.assertEqual(self.message_row(first)["state"], "queued")
        row = self.message_row(second)
        self.assertEqual(row["state"], "cancelled")
        self.assertIn("coalesced into", row["cancel_reason"])
        pending = self.message_row(first)
        self.assertIn("needs the test block", pending["body"])
        self.assertEqual(1, json.loads(pending["refs_json"])["coalesced_count"])

    def test_same_pr_from_different_senders_stays_queued(self) -> None:
        first = self.send(
            "main",
            "Resolve conflicts on retro-weather#29 (mount check)",
            "retro-weather#29 must be merged, then notify the office peer and reply to main.",
        )
        second = self.send(
            "frontend",
            "Review/merge retro-weather PR #29",
            "example-org/retro-weather#29 is ready for review.",
        )
        self.assertEqual(self.message_row(first)["state"], "queued")
        self.assertEqual(self.message_row(second)["state"], "queued")
        self.assertEqual(json.loads(self.message_row(first)["refs_json"]).get("coalesced_count"), None)
        self.assertEqual(2, self.conn.execute(
            "SELECT count(*) FROM messages WHERE state = 'queued'"
        ).fetchone()[0])

    def test_same_pr_to_different_agent_is_not_coalesced(self) -> None:
        self.send("main", "Rebase agents#501", "agents#501 is DIRTY.")
        self.send("main", "Rebase agents#501", "agents#501 is DIRTY.", recipient="implementer")
        states = [r["state"] for r in self.conn.execute("SELECT state FROM messages")]
        self.assertEqual(states, ["queued", "queued"])

    def test_different_pr_to_same_agent_is_not_coalesced(self) -> None:
        self.send("main", "Rebase agents#506", "agents#506 is DIRTY.")
        self.send("main", "Add evidence to agents#507", "agents#507 is blocked.")
        states = [r["state"] for r in self.conn.execute("SELECT state FROM messages")]
        self.assertEqual(states, ["queued", "queued"])

    def test_unparsable_ref_falls_through(self) -> None:
        self.send("main", "Fix the failing test", "Something broke in CI.")
        self.send("main", "Fix the failing test", "Something broke in CI again.")
        states = [r["state"] for r in self.conn.execute("SELECT state FROM messages")]
        self.assertEqual(states, ["queued", "queued"])

    def test_primary_pr_ref_wins_over_secondary_mentions(self) -> None:
        self.send("main", "Add evidence to agents#507", "agents#507 also overlaps #506.")
        self.send("main", "Add evidence to agents#507", "agents#507 again.")
        self.send("main", "Rebase agents#506", "agents#506 is DIRTY.")
        states = {r["id"]: r["state"] for r in self.conn.execute("SELECT id, state FROM messages")}
        self.assertEqual(sorted(states.values()), ["cancelled", "queued", "queued"])

    def test_coalesce_counter_is_exact_and_notes_are_capped(self) -> None:
        first = self.send("main", "Rebase agents#501", "agents#501 round 0")
        for index in range(1, inbox.MAX_COALESCE_NOTES + 3):
            self.send("main", f"Rebase agents#501 round {index}", f"agents#501 round {index}")
        pending = self.message_row(first)
        refs = json.loads(pending["refs_json"])
        self.assertEqual(inbox.MAX_COALESCE_NOTES + 2, refs["coalesced_count"])
        self.assertEqual(inbox.MAX_COALESCE_NOTES, len(refs["coalesced"]))
        self.assertEqual(1, self.conn.execute(
            "SELECT count(*) FROM messages WHERE state = 'queued'"
        ).fetchone()[0])

    def test_finished_branch_task_does_not_block_new_work(self) -> None:
        first = self.send("pm", "Rebase PR #298", "branch agent/frontend/project-browser-panel")
        self.conn.execute("UPDATE messages SET state = 'done' WHERE id = ?", (first,))
        self.conn.commit()
        second = self.send("main", "Rebase PR #298 again", "branch agent/frontend/project-browser-panel")
        self.assertEqual(self.message_row(second)["state"], "queued")

    def test_bare_pr_number_alone_is_not_a_target(self) -> None:
        self.send("pm", "Rebase PR #2 onto main", "PR #2 must be rebased.")
        self.send("pm", "Rebase PR #2 again", "PR #2 is still conflicting.")
        states = [r["state"] for r in self.conn.execute("SELECT state FROM messages")]
        self.assertEqual(states, ["queued", "queued"])

    def test_elided_branch_placeholder_is_not_a_target(self) -> None:
        self.send(
            "main",
            "Fix inbox coalesce: skip elided branch placeholders",
            "Implement the parser fix in inbox.work_target (agent/ops/...).",
        )
        self.send(
            "main",
            "Add regression tests for elided branch coalescing",
            "Prove two distinct tasks naming agent/ops/... stay queued.",
        )
        states = [r["state"] for r in self.conn.execute("SELECT state FROM messages")]
        self.assertEqual(states, ["queued", "queued"])

    def test_elided_branch_after_branch_keyword_is_not_a_target(self) -> None:
        self.send("main", "Rebase the dispatch branch", "branch agent/ops/...")
        self.send("main", "Resolve the dispatch branch conflicts", "branch agent/ops/...")
        states = [r["state"] for r in self.conn.execute("SELECT state FROM messages")]
        self.assertEqual(states, ["queued", "queued"])

    def test_real_branch_token_still_coalesces(self) -> None:
        first = self.send(
            "main", "Fix the parser", "Deliver on agent/ops/coalesce-elided-branch."
        )
        second = self.send(
            "main", "Add the regression test", "Deliver on agent/ops/coalesce-elided-branch."
        )
        self.assertEqual(self.message_row(first)["state"], "queued")
        row = self.message_row(second)
        self.assertEqual(row["state"], "cancelled")
        self.assertIn(first, row["cancel_reason"])
