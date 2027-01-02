"""Tests for the deviation guard (D0-D6 defect reviews).

Run with:  python3 -m unittest system.tests.test_deviation -v
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agentsctl import chain_guard, db, deviation  # noqa: E402
from test_core import OrgTestCase  # noqa: E402


class Result:
    def __init__(self, status="done", summary="did the work", **kwargs):
        self.status = status
        self.summary = summary
        self.artifacts = kwargs.get("artifacts", [])
        self.questions = kwargs.get("questions", [])
        self.next_actions = kwargs.get("next_actions", [])
        self.memories = kwargs.get("memories", [])


class Agent:
    def __init__(self, name="implementer", delegates=False, role="worker"):
        self.name = name
        self.delegates = delegates
        self.role = role


def _iso_after(seconds: float) -> str:
    from datetime import datetime, timedelta, timezone

    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def message(**kwargs) -> dict:
    payload = {
        "id": "msg_dev_1",
        "root_id": "msg_dev_1",
        "type": "task",
        "sender": "main",
        "subject": "implement the widget",
        "body": "",
        "project": "widget",
        "refs_json": "{}",
    }
    payload.update(kwargs)
    return payload


SELF_UPDATE_BODY = (
    "Run `./agentsctl update --json --check-cli` on this host. It is "
    "fast-forward only: never push, merge or reset, and it queues a "
    "supervisor restart plus a web-panel restart between runs instead "
    "of restarting mid-run. If the checkout is up to date the command "
    "is a no-op. Report the JSON report (from/to/changed/deps/restart/"
    "web/copilot_cli) and finish done; if it refuses (diverged, dirty "
    "non-memory files, failed check) put the exact unblocking action in "
    "`questions` and use needs_input. If `copilot_cli.update_available` "
    "is true, do not bump the pin in this tick: finish done reporting "
    "`copilot_cli.pinned` and `copilot_cli.latest` and enqueue one "
    "next_action to ops with subject `Bump Copilot CLI pin to <latest> "
    "and re-measure the thinking-400 rate` (body: open a PR that sets "
    "system/config/copilot-version.txt, deploy after merge, then count "
    "the provider 400 per agent for 24h). If `copilot_cli.checked` is "
    "false (registry unreachable), report the reason and do not treat "
    "it as an upgrade. Do not open PRs, edit files or investigate "
    "failures beyond the command output."
)


class EvaluateTests(unittest.TestCase):
    def triggers(self, result, msg=None, **kwargs) -> list[str]:
        return [
            finding.trigger
            for finding in deviation.evaluate(result, msg or message("project", None) if False else (msg or message()), **kwargs)
        ]

    def test_d1_done_with_empty_actions_on_project_task(self) -> None:
        findings = deviation.evaluate(Result(), message())
        self.assertIn("D1", [item.trigger for item in findings])

    def test_d1_names_the_evidence(self) -> None:
        finding = next(item for item in deviation.evaluate(Result(), message()) if item.trigger == "D1")
        self.assertIn("next_actions: []", finding.observed)
        self.assertEqual(finding.suspected_class, "agent")

    def test_delegating_agent_report_does_not_trigger_d1(self) -> None:
        # Regression: run_17957117237649de91c and run_1795711781043df710d. A pm
        # close-out REPORT to triage (a delegating agent) verified 0 open PRs and
        # returned done with no next_actions because nothing was left to
        # dispatch. D1 is scoped to task/project/steer, so a report never fires.
        msg = message(type="report", project=None)
        findings = deviation.evaluate(Result(), msg, agent=Agent(delegates=True))
        self.assertNotIn("D1", [item.trigger for item in findings])

    def test_delegating_agent_report_with_info_and_question_do_not_trigger_d1(self) -> None:
        agent = Agent(delegates=True)
        for kind in ("info", "question", "ack"):
            msg = message(type=kind, project=None)
            findings = deviation.evaluate(Result(), msg, agent=agent)
            self.assertNotIn("D1", [item.trigger for item in findings], msg=kind)

    def test_delegating_agent_task_and_steer_trigger_d1(self) -> None:
        agent = Agent(delegates=True)
        for kind in ("task", "steer", "project"):
            msg = message(type=kind, project=None)
            findings = deviation.evaluate(Result(), msg, agent=agent)
            self.assertIn("D1", [item.trigger for item in findings], msg=kind)

    def test_delegating_agent_task_without_project_triggers_d1(self) -> None:
        msg = message(type="task", project=None)
        findings = deviation.evaluate(Result(), msg, agent=Agent(delegates=True))
        self.assertIn("D1", [item.trigger for item in findings])

    def test_explicit_expects_delegation_ref(self) -> None:
        msg = message(type="report", project=None, refs_json='{"expects_delegation": true}')
        self.assertIn("D1", [item.trigger for item in deviation.evaluate(Result(), msg)])

    def test_explicit_delegate_required_ref_is_unconditional(self) -> None:
        # An explicit ref wins even on a non-delegating agent answering a report.
        msg = message(type="report", project=None, refs_json='{"delegate": "required"}')
        findings = deviation.evaluate(Result(), msg, agent=Agent(delegates=False))
        self.assertIn("D1", [item.trigger for item in findings])

    def test_explicit_expects_delegation_false_suppresses_implicit_hint(self) -> None:
        # dev_1795712568005c67fb8: a supervisor deviation-review envelope is
        # type=task project=agents, so the implicit task+project hint fired D1
        # on a correct no-defect verdict (done, next_actions: []). The sender's
        # explicit opt-out must win over the implicit shape.
        msg = message(
            type="task",
            project="agents",
            refs_json=(
                '{"root_message": "msg_x", "run": "run_x", '
                '"deviation": "D1", "expects_delegation": false}'
            ),
        )
        for recipient in (Agent(delegates=False), Agent(name="triage", delegates=True), None):
            findings = deviation.evaluate(Result(), msg, agent=recipient)
            self.assertNotIn("D1", [item.trigger for item in findings])

    def test_deviation_review_envelope_does_not_expect_delegation(self) -> None:
        # The guard-error and escalation envelopes carry the same opt-out; a
        # deviation review's deliverable is the verdict itself, never a
        # delegation.
        refs = '{"deviation": {"run": "run_x", "trigger": "D0"}, "expects_delegation": false}'
        for kind, project in (("task", "agents"), ("report", None)):
            msg = message(type=kind, project=project, refs_json=refs)
            findings = deviation.evaluate(Result(), msg, agent=Agent(delegates=True))
            self.assertNotIn("D1", [item.trigger for item in findings], msg=kind)

    def test_done_with_actions_is_clean(self) -> None:
        result = Result(next_actions=[{"to": "pm", "type": "report", "subject": "s", "body": "b"}])
        self.assertEqual(deviation.evaluate(result, message()), [])

    def test_project_task_done_with_artifact_url_does_not_trigger_d1(self) -> None:
        # D1 flags dropped work: a project task that produced the artifact did
        # the work in place, so the implicit delegating hint is satisfied (#779).
        result = Result(
            artifacts=[{"type": "pr", "url": "https://github.com/o/r/pull/1"}]
        )
        findings = deviation.evaluate(result, message())
        self.assertNotIn("D1", [item.trigger for item in findings])

    def test_project_task_done_with_memory_key_does_not_trigger_d1(self) -> None:
        result = Result(memories=[{"key": "deviation.example.verdict"}])
        findings = deviation.evaluate(result, message())
        self.assertNotIn("D1", [item.trigger for item in findings])

    def test_project_task_done_with_nothing_triggers_d1(self) -> None:
        findings = deviation.evaluate(Result(), message())
        self.assertIn("D1", [item.trigger for item in findings])

    def test_delegating_agent_done_with_artifact_does_not_trigger_d1(self) -> None:
        result = Result(
            artifacts=[{"type": "pr", "url": "https://github.com/o/r/pull/2"}]
        )
        msg = message(type="task", project=None)
        findings = deviation.evaluate(result, msg, agent=Agent(delegates=True))
        self.assertNotIn("D1", [item.trigger for item in findings])

    def test_explicit_ref_with_artifact_still_triggers_d1(self) -> None:
        # Explicit refs stay authoritative: the sender demanded a delegation,
        # so completion evidence does not clear D1 (#779).
        msg = message(refs_json='{"expects_delegation": true}')
        result = Result(
            artifacts=[{"type": "pr", "url": "https://github.com/o/r/pull/3"}]
        )
        findings = deviation.evaluate(result, msg)
        self.assertIn("D1", [item.trigger for item in findings])

    def test_d1_cleared_by_verified_state_mutation(self) -> None:
        # Regression: run_1795711498801b2a1e0. A project-scoped queue-hygiene
        # task's whole contract was a message-state mutation, so there was no
        # work to delegate; the verified mutation is the evidence of action.
        msg = message(
            type="task",
            subject="Cancel two stale queue messages",
            body="Queue hygiene only; no code, branch or PR involved.",
        )
        result = Result(
            summary=(
                "Cancelled msg_1795663178325a3508e with reason-code superseded; "
                "queue is clean"
            )
        )
        self.assertEqual(deviation.evaluate(result, msg, conn=self._mutation_conn()), [])

    def test_d1_still_fires_when_cited_message_is_not_mutated(self) -> None:
        # The exemption is evidence-based: a citation that does not replay as a
        # mutated state must not clear D1.
        conn = self._mutation_conn()
        conn.execute(
            "UPDATE messages SET state='queued', cancel_reason=NULL, cancel_detail=NULL"
        )
        msg = message(type="task", subject="Cancel two stale queue messages", body="")
        result = Result(summary="Cancelled msg_1795663178325a3508e; queue is clean")
        self.assertIn("D1", [item.trigger for item in deviation.evaluate(result, msg, conn=conn)])

    def test_d1_still_fires_without_conn(self) -> None:
        msg = message(type="task", subject="Cancel two stale queue messages", body="")
        result = Result(summary="Cancelled msg_1795663178325a3508e; queue is clean")
        self.assertIn("D1", [item.trigger for item in deviation.evaluate(result, msg)])

    def test_d2_handoff_with_empty_actions(self) -> None:
        findings = deviation.evaluate(Result(status="handoff"), message(type="report", project=None))
        self.assertEqual([item.trigger for item in findings], ["D2"])

    def test_d3_deliverable_without_evidence(self) -> None:
        msg = message(type="task", project=None, subject="open a PR for the fix", body="")
        findings = deviation.evaluate(Result(), msg)
        self.assertIn("D3", [item.trigger for item in findings])

    def test_d3_satisfied_by_artifact(self) -> None:
        msg = message(type="task", project=None, subject="open a PR for the fix")
        result = Result(artifacts=[{"type": "pr", "url": "https://github.com/o/r/pull/1"}])
        self.assertEqual(deviation.evaluate(result, msg), [])

    def test_d3_satisfied_by_applied_handoff(self) -> None:
        msg = message(type="task", project=None, subject="open a PR for the fix")
        self.assertEqual(deviation.evaluate(Result(), msg, applied_handoff=True), [])

    def test_d3_evidence_notes_missing_applied_handoff(self) -> None:
        msg = message(type="task", project=None, subject="open a PR for the fix")
        finding = next(
            item for item in deviation.evaluate(Result(), msg, applied_handoff=False)
            if item.trigger == "D3"
        )
        self.assertIn("no applied handoff", finding.observed)
        self.assertIn("run.handoff", finding.evidence)

    def test_d3_satisfied_by_checked_no_work_assertion(self) -> None:
        # pm triage tick run_179566903049887de4f: no work exists, so the tick has
        # no artifact; the cited check is the evidence.
        msg = message(type="task", project=None, subject="Triage: open PRs needing pm")
        result = Result(
            summary=(
                "No work: 0 open PRs across all 8 pm-led home projects, verified "
                "via `agentsctl pr has-work`."
            )
        )
        self.assertEqual(deviation.evaluate(result, msg), [])

    def test_d3_read_only_check_commands_count_as_no_work_evidence(self) -> None:
        # 2026-12-04: a triage/audit tick that verified an empty queue with a
        # read-only command is not forced into a bad shape.
        msg = message(type="task", project=None, subject="Triage: open PRs needing pm")
        for command in ("agentsctl status", "agentsctl ls --state needs_input", "gh pr view 42"):
            with self.subTest(command=command):
                result = Result(summary=f"No work: nothing queued; verified via `{command}`.")
                self.assertEqual(deviation.evaluate(result, msg), [])

    def test_d3_read_only_check_still_requires_the_no_work_assertion(self) -> None:
        # The command alone is not the assertion: the guard still catches a
        # narrative that names a check without claiming an empty result.
        msg = message(type="task", project=None, subject="open a PR for the fix")
        result = Result(summary="Checked with `agentsctl status` and `gh pr view`.")
        self.assertIn(
            "D3", [item.trigger for item in deviation.evaluate(result, msg)]
        )

    def test_d3_no_work_assertion_without_check_is_d3(self) -> None:
        msg = message(type="task", project=None, subject="open a PR for the fix")
        result = Result(summary="No work today.")
        self.assertIn(
            "D3", [item.trigger for item in deviation.evaluate(result, msg)]
        )

    def test_d3_named_check_without_no_work_assertion_is_d3(self) -> None:
        msg = message(type="task", project=None, subject="open a PR for the fix")
        result = Result(summary="Checked with gh pr list and found the usual results.")
        self.assertIn(
            "D3", [item.trigger for item in deviation.evaluate(result, msg)]
        )

    def test_d3_up_to_date_self_update_tick_is_clean(self) -> None:
        # dev_1796616063880ee73d4 / run_1796616024018c0ffee: the scheduled
        # self-update tick runs one command, reports its JSON and finishes done.
        # D3 fired because the body's "never push, merge or reset" read as a
        # request and the conditional "open a PR" template matched; the command's
        # own changed=0/update_available=false report is the no-work evidence.
        msg = message(
            type="task",
            project=None,
            subject="Self-update: fast-forward main and queue restarts",
            body=SELF_UPDATE_BODY,
        )
        result = Result(
            summary=(
                "Self-update no-op. `./agentsctl update --json --check-cli` on host "
                "home (home-host) reported from=to=75155ae82795109c20a2512296053b8b5b536597, "
                "changed=0, deps=false, restart=skipped, web=skipped:up_to_date, "
                "release state=current (release=head=75155ae), warnings=[]. Copilot "
                "CLI check: checked=true, pinned=1.0.121, latest=1.0.121, "
                "prerelease=1.0.122-1, update_available=false \u2014 no pin bump and "
                "no follow-up action enqueued. No PRs opened, no files edited."
            )
        )
        self.assertEqual(deviation.evaluate(result, msg), [])

    def test_d3_self_update_tick_with_terse_summary_is_d3(self) -> None:
        # The scoped pair only clears the tick when the result states the
        # command's no-op outcome; reporting only that the command ran is not
        # evidence of an empty result.
        msg = message(
            type="task",
            project=None,
            subject="Self-update: fast-forward main and queue restarts",
            body=SELF_UPDATE_BODY,
        )
        result = Result(summary="Ran agentsctl update --json --check-cli.")
        self.assertIn("D3", [item.trigger for item in deviation.evaluate(result, msg)])

    def test_d3_negated_request_body_is_not_a_deliverable(self) -> None:
        # A prohibition ("never push, merge or reset") is not an assignment, so a
        # read-only tick with a request-free subject owes no artifact.
        msg = message(
            type="task",
            project=None,
            subject="Self-update: fast-forward main and queue restarts",
            body=(
                "It is fast-forward only: never push, merge or reset. "
                "Do not open PRs; do not edit files."
            ),
        )
        result = Result(summary="Reported the update JSON.")
        self.assertEqual(deviation.evaluate(result, msg), [])

    def test_d3_positive_request_still_fires(self) -> None:
        # The negation lookback must not swallow a real request.
        msg = message(type="task", project=None, subject="open a PR for the fix", body="")
        result = Result(summary="Applied the change locally.")
        self.assertIn("D3", [item.trigger for item in deviation.evaluate(result, msg)])

    def test_d3_negation_between_verb_and_noun_is_not_a_deliverable(self) -> None:
        # run_17973783819433ea64c / msg_1797378379364785ccd: the task asked for
        # an in-place shared-checkout fix and explicitly said "(no commit, no
        # branch)". Verb "Fix" and noun "commit" span the prohibition "no", so
        # that pair must not read as a deliverable request.
        msg = message(
            type="task",
            project=None,
            subject=(
                "Resolve shared checkout conflict in org/SELF-IMPROVEMENT.md "
                "(UU, SI-145 row)"
            ),
            body=(
                "Shared checkout /home/user/projects/agents is unhealthy: `git "
                "status` shows UU org/SELF-IMPROVEMENT.md from the 18:15 MBT "
                "bootstrap fast-forward af15713..4623b8a.\n\n"
                "Fix in the shared checkout (no commit, no branch):\n"
                "1. `git checkout HEAD -- org/SELF-IMPROVEMENT.md` to take "
                "upstream 4623b8a.\n"
                "2. Re-apply the tick's SI-147 in_progress edit.\n"
                "3. Verify the checkout health line and both row states.\n\n"
                "Do not commit and do not touch agent memory files."
            ),
        )
        result = Result(
            summary=(
                "Restored org/SELF-IMPROVEMENT.md to 4623b8a and re-applied "
                "SI-147 in_progress; UU diff empty and checkout ok."
            ),
            artifacts=[],
        )
        self.assertNotIn("D3", [item.trigger for item in deviation.evaluate(result, msg)])

    def test_d3_no_work_check_may_be_carried_by_an_artifact_description(self) -> None:
        # A deliverable request, so the result really reaches D3; a triage subject
        # never does and the test would pass on main too.
        msg = message(type="task", project=None, subject="open a PR for the fix")
        result = Result(
            summary="Idle tick: nothing queued.",
            artifacts=[
                {
                    "type": "note",
                    "url": "",
                    "description": "0 open PRs confirmed by agentsctl pr has-work",
                }
            ],
        )
        self.assertEqual(deviation.evaluate(result, msg), [])

    def test_d3_url_less_note_without_a_checked_assertion_is_still_d3(self) -> None:
        """run_1795672341715dc2570: #709 does not cover a bare empty-url note.

        The run verified a real no-op tick but cited it only as ``type:note``
        with ``url: ""`` and repeated no next_actions. #709 accepts an empty
        tick only when the result asserts it *and* names a re-runnable check
        (``agentsctl pr has-work``, ``gh pr list``, ``agentsctl pr status``); this shape
        says "No code, PR or new delegation needed" and names none, so D3 stays
        and stays a contract finding because the artifact has an empty url.
        """
        msg = message(
            type="report",
            project=None,
            subject="Report: pm.citation-form verified, duplicate row confirmed",
            body="",
            refs_json='{"deliverable": "note", "root_message": "msg_1795672105126ac4990"}',
        )
        result = Result(
            summary=(
                "pm's report (msg_1795672215319a4c4da) closes the citation-form "
                "loop: the convention is recorded as pm.citation-form in "
                "agents/pm/memory/facts.md (verified, line 32) and matches shared "
                "fact org.memory-key-artifact-citation. No code, PR or new "
                "delegation needed; the D5 guard fix stays with ops under "
                "msg_179567010146542f9fb / msg_17956701935731a6083a, so I "
                "dispatched nothing to avoid duplicate ticks. One hygiene nit: pm "
                "wrote the key directly and also returned it in result.memories, "
                "so resources appended a duplicate row (lines 32-33 of that file)."
            ),
            artifacts=[
                {
                    "type": "note",
                    "url": "",
                    "description": (
                        "pm.citation-form -- pm recorded the shared-memory citation "
                        "convention (cite shared/memory/facts.md as a file, or a "
                        "type:note with the key in description)"
                    ),
                }
            ],
            next_actions=[],
        )
        d3 = next(
            item for item in deviation.evaluate(result, msg) if item.trigger == "D3"
        )
        self.assertEqual(d3.suspected_class, "contract")
        self.assertIn("every url is empty", d3.observed)

    def test_d3_same_tick_clears_when_the_durable_path_is_cited(self) -> None:
        """The run_1795672341715dc2570 remedy: cite the file it already checked.

        Same summary and empty next_actions; only the artifact changes from a
        url-less note to the durable path the run read, which is what D3 asks
        for from a citation-only tick.
        """
        msg = message(
            type="report",
            project=None,
            subject="Report: pm.citation-form verified, duplicate row confirmed",
            body="",
            refs_json='{"deliverable": "note", "root_message": "msg_1795672105126ac4990"}',
        )
        result = Result(
            summary="pm.citation-form verified at lines 32-33; duplicate row confirmed.",
            artifacts=[
                {
                    "type": "file",
                    "url": "",
                    "path": "agents/pm/memory/facts.md",
                    "description": "pm.citation-form verified at lines 32-33",
                }
            ],
            next_actions=[],
        )
        self.assertEqual(deviation.evaluate(result, msg), [])

    def test_d3_prose_naming_pr_status_is_not_a_check(self) -> None:
        # Reviewer case: narrative prose must not clear D3 for a deliverable
        # request; only a re-runnable command form counts.
        msg = message(type="task", project=None, subject="open a PR for the fix")
        result = Result(
            summary=(
                "No PR was opened; the change was unnecessary. Checked PR status."
            )
        )
        self.assertIn(
            "D3", [item.trigger for item in deviation.evaluate(result, msg)]
        )

    def test_d3_command_forms_are_accepted(self) -> None:
        msg = message(type="task", project=None, subject="open a PR for the fix")
        for check in (
            "agentsctl pr status",
            "agentsctl pr has-work",
            "pr has-work",
            "gh pr list",
        ):
            with self.subTest(check=check):
                result = Result(
                    summary=f"No work: 0 open PRs, verified via {check}."
                )
                self.assertEqual(deviation.evaluate(result, msg), [])

    def test_report_naming_a_pr_is_not_a_deliverable_request(self) -> None:
        # run_1795666607758abc9dd: a report that merely mentions PR #671/#682
        # asked for nothing, so done with next_actions [] is a normal outcome.
        msg = message(
            type="report",
            project=None,
            subject="D1 verdict CONFIRMED for PR #671 and PR #682",
            body="the PRs are merged; no new control-plane ticket needed",
        )
        self.assertEqual(deviation.evaluate(Result(next_actions=[]), msg), [])

    def test_non_request_types_are_never_d3(self) -> None:
        for kind in ("report", "info", "question", "ack"):
            with self.subTest(type=kind):
                msg = message(
                    type=kind,
                    project=None,
                    subject="review the branch and commit",
                    body="the diff and screenshot are attached to the PR",
                )
                result = Result(next_actions=[], artifacts=[{"type": "note", "url": ""}])
                self.assertNotIn(
                    "D3", [item.trigger for item in deviation.evaluate(result, msg)]
                )

    def test_context_only_reply_report_with_empty_url_note_is_not_d3(self) -> None:
        # run_1795670321593a7172b / msg_1795669229295302a55: a context-only
        # report replying to the already-closed pm D3 case. Its single artifact
        # was a note with url "" -- empty/whitespace urls are absent for D3, and
        # a report carrying a reply_to is never a deliverable request.
        msg = message(
            type="report",
            project=None,
            subject="Context for D3 run_17956689547380aca2c: pm result is a 0-open-PR triage tick",
            body="Classification stands: contract false positive on a verified zero-work tick.",
            reply_to="msg_1795669095810b18d78",
            refs_json="{}",
        )
        result = Result(
            summary=(
                "Context-only message; the D3 case was already reviewed and CLOSED. "
                "Verdict recorded in shared memory key "
                "deviation.run_17956689547380aca2c."
            ),
            artifacts=[
                {
                    "type": "note",
                    "url": "",
                    "description": (
                        "D3 verdict in shared memory key "
                        "deviation.run_17956689547380aca2c"
                    ),
                }
            ],
            next_actions=[],
        )
        self.assertNotIn(
            "D3", [item.trigger for item in deviation.evaluate(result, msg)]
        )

    def test_context_reply_question_with_empty_url_note_is_not_d3(self) -> None:
        # Same recurrence from the question direction: a verdict/answer reply to
        # an already-closed case must not be read as a missing deliverable.
        msg = message(
            type="question",
            project=None,
            subject="Was the D3 case for run_17956689547380aca2c closed?",
            body="Answer only; the case is already closed.",
            reply_to="msg_1795669095810b18d78",
        )
        result = Result(
            summary=(
                "Answered: the case is closed; see memory key "
                "deviation.run_17956689547380aca2c."
            ),
            artifacts=[{"type": "note", "url": "", "description": "answer"}],
            next_actions=[],
        )
        self.assertNotIn(
            "D3", [item.trigger for item in deviation.evaluate(result, msg)]
        )

    def test_whitespace_only_url_note_is_treated_as_absent(self) -> None:
        msg = message(
            type="task",
            project=None,
            subject="open the PR for the fix",
            refs_json='{"deliverable": "pr"}',
        )
        result = Result(next_actions=[], artifacts=[{"type": "note", "url": "   \t"}])
        findings = deviation.evaluate(result, msg)
        self.assertEqual([item.trigger for item in findings], ["D3"])
        self.assertEqual(findings[0].suspected_class, "contract")

    def test_task_with_deliverable_ref_and_empty_url_artifact_is_d3(self) -> None:
        msg = message(
            type="task",
            project=None,
            subject="ship the fix",
            refs_json='{"deliverable": "pr"}',
        )
        result = Result(next_actions=[], artifacts=[{"type": "note", "url": ""}])
        self.assertIn("D3", [item.trigger for item in deviation.evaluate(result, msg)])

    def _mutation_conn(self):
        # Build from the real schema so a renamed column cannot pass again
        # (#699 regression: the fixture used a nonexistent cancel_detail_json).
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        db.init_db(conn)
        conn.execute(
            "INSERT INTO messages (id, root_id, sender, recipient, type, subject, body,"
            " state, cancel_reason, cancel_detail, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "msg_1795663178325a3508e",
                "msg_17956631084551f018e",
                "reviewer",
                "ops",
                "report",
                "Shared fact reads as if PR #678 already landed",
                "",
                "cancelled",
                "canonical fact rewritten; no retry needed",
                '{"code": "superseded"}',
                "2026-11-26T03:00:00Z",
                "2026-11-26T03:30:00Z",
            ),
        )
        return conn

    def test_d3_satisfied_by_verified_state_mutation(self) -> None:
        # Regression fixture: the run_1795666833330cb81d8 dismissal result.
        # The message asks for a deliverable, so the only thing that can clear
        # D3 here is the verified mutation -- not the artifact shape.
        result = Result(
            summary=(
                "Dismissed dead message msg_1795663178325a3508e with reason-code "
                "superseded; PR #678 merge status already carried"
            ),
            artifacts=[{"type": "note", "url": ""}],
        )
        msg = message(
            type="task",
            project=None,
            subject="Close dead message as superseded",
            body="",
            refs_json='{"deliverable": "note"}',
        )
        self.assertEqual(deviation.evaluate(result, msg, conn=self._mutation_conn()), [])

    def test_d3_cleared_for_run_1795666833330cb81d8_result_shape(self) -> None:
        """The dismissal run's real result.json shape must not raise D3.

        Uses the production schema (db.init_db), so the cancel columns are the
        ones the runtime DB actually has (#699 regression).
        """
        result = Result(
            summary=(
                "Dismissed dead message msg_1795663178325a3508e with reason-code "
                "superseded after confirming the canonical shared fact "
                "ops.deploy-release-snapshot-not-checkout (verified 2026-11-26T03:30Z) "
                "already carries PR #678's merge status (72fb4af5a732, merged "
                "03:20:01Z), the human-approval vs merged-guard distinction, and the "
                "host-stage2-setup.sh caveat; no reword or resources retry was needed. "
                "Post-dismissal `./agentsctl work has-work --json` shows needs_input=0 "
                "and failed=0; dead went 2 -> 1, and the remaining dead row "
                "(msg_17956663070540e6d8, a D3 contract-gap task addressed to resources) "
                "is outside this dismissal's scope and was deliberately left alone."
            ),
            artifacts=[
                {
                    "type": "note",
                    "url": "",
                    "description": (
                        "Dismissal applied: msg_1795663178325a3508e -> state dead "
                        "cleared (reason-code superseded) via ./agentsctl dismiss."
                    ),
                },
                {
                    "type": "note",
                    "url": "",
                    "description": (
                        "Canonical shared fact ops.deploy-release-snapshot-not-checkout "
                        "verified: states PR #678 merged 2026-11-26T03:20:01Z @72fb4af5a732."
                    ),
                },
                {
                    "type": "file",
                    "url": "",
                    "description": (
                        "/home/user/projects/agents/runtime/out/"
                        "run_1795666833330cb81d8/result.json"
                    ),
                },
            ],
            next_actions=[],
        )
        msg = message(
            type="task",
            project=None,
            subject=(
                "Close dead msg_1795663178325a3508e as superseded "
                "(deploy-fact reword already landed)"
            ),
            body="",
            refs_json='{"root_message": "msg_1795665605992e587a4"}',
        )
        self.assertEqual(deviation.evaluate(result, msg, conn=self._mutation_conn()), [])

    def test_run_1795666833330cb81d8_clears_d3_through_the_mutation_gate(self) -> None:
        """The mutation gate must clear D3 on the real schema (#699 regression).

        Same artifacts as the run, but no no-work/checked assertion and an
        explicit deliverable ref, so a broken cancel-column query shows up as a
        D3 contract finding instead of silently passing.
        """
        result = Result(
            summary=(
                "Dismissed dead message msg_1795663178325a3508e with reason-code "
                "superseded after confirming the canonical shared fact already "
                "carries PR #678's merge status."
            ),
            artifacts=[
                {"type": "note", "url": "", "description": "Dismissal applied"},
                {"type": "note", "url": "", "description": "Shared fact verified"},
                {"type": "file", "url": "", "description": "runtime/out/.../result.json"},
            ],
            next_actions=[],
        )
        msg = message(
            type="task",
            project=None,
            subject="Close dead msg_1795663178325a3508e as superseded",
            body="",
            refs_json='{"deliverable": "note", "root_message": "msg_1795665605992e587a4"}',
        )
        self.assertEqual(deviation.evaluate(result, msg, conn=self._mutation_conn()), [])

    def test_d3_accepts_cancel_reason_when_detail_is_absent(self) -> None:
        conn = self._mutation_conn()
        conn.execute(
            "UPDATE messages SET cancel_detail = NULL WHERE id = ?",
            ("msg_1795663178325a3508e",),
        )
        result = Result(
            summary="Dismissed dead message msg_1795663178325a3508e as superseded",
            artifacts=[{"type": "note", "url": ""}],
        )
        msg = message(type="task", project=None, subject="Close dead message as superseded", body="")
        self.assertEqual(deviation.evaluate(result, msg, conn=conn), [])

    def test_d3_stale_mutation_claim_is_not_evidence(self) -> None:
        result = Result(
            summary="Dismissed message msg_1795663178325a351 (never cancelled)",
            artifacts=[{"type": "note", "url": ""}],
        )
        msg = message(
            type="task",
            project=None,
            subject="Close the report as superseded",
            body="",
            refs_json='{"deliverable": "branch"}',
        )
        findings = deviation.evaluate(result, msg, conn=self._mutation_conn())
        self.assertEqual([item.trigger for item in findings], ["D3"])
        self.assertEqual(findings[0].suspected_class, "contract")

    def test_d3_no_artifact_still_fires_as_agent(self) -> None:
        result = Result(summary="finished the fix", artifacts=[])
        msg = message(type="task", project=None, subject="open the PR for the report fix", body="")
        findings = deviation.evaluate(result, msg, conn=self._mutation_conn())
        self.assertEqual([item.trigger for item in findings], ["D3"])
        self.assertEqual(findings[0].suspected_class, "agent")

    def test_d3_ignores_summary_only_mentions_of_foreign_deliverables(self) -> None:
        # run_1795666833330cb81d8: a dismissal task whose own summary named
        # PR #678 as context. The message asked for a state mutation, so the
        # empty-url notes are not a missing deliverable.
        msg = message(
            type="task",
            project=None,
            subject="Close dead msg_1795663178325a3508e as superseded (fact reword already landed)",
            body=(
                "Bounded task, no code change. The canonical shared fact states "
                "PR #678 merged 2026-11-26T03:20:01Z. Action: dismiss the dead "
                "message. Do not retry the resource report."
            ),
        )
        result = Result(
            summary=(
                "Dismissed the dead message after confirming the canonical fact "
                "already carries PR #678's merge status; no reword was needed."
            ),
            artifacts=[
                {"type": "note", "url": "", "description": "dismissal applied"},
                {"type": "note", "url": "", "description": "canonical fact verified"},
                {"type": "file", "url": "", "description": "result.json"},
            ],
        )
        self.assertNotIn("D3", [item.trigger for item in deviation.evaluate(result, msg)])

    def test_d3_still_fires_with_no_artifacts_and_names_them(self) -> None:
        msg = message(type="task", project=None, subject="open a PR for the fix", body="")
        finding = next(
            item for item in deviation.evaluate(Result(), msg) if item.trigger == "D3"
        )
        self.assertEqual(finding.evidence.split(";")[0], "artifacts: []")

    def test_d3_evidence_counts_the_artifacts_present(self) -> None:
        msg = message(type="task", project=None, subject="open a PR for the fix")
        result = Result(
            artifacts=[
                {"type": "note", "url": "", "description": "one"},
                {"type": "note", "url": "", "description": "two"},
                {"type": "file", "url": "", "description": "three"},
            ]
        )
        finding = next(
            item for item in deviation.evaluate(result, msg) if item.trigger == "D3"
        )
        evidence = finding.evidence.split(";")[0]
        self.assertIn("3 artifacts", evidence)
        self.assertIn("description", evidence)
        self.assertIn("non-empty url", evidence)

    def test_standup_subject_with_empty_url_note_is_not_d3(self) -> None:
        # Scheduler subject uses 'report' as a verb; the read-only body says
        # "create worktrees, edit files". Neither is a deliverable noun.
        msg = message(
            type="task",
            project=None,
            subject="Standup: review org state and report",
            body=(
                "Read-only standup. Review the org state with ./agentsctl ls. "
                "Do not create worktrees, edit files, run the full test suite, or "
                "implement fixes during this tick. Finish with status done."
            ),
        )
        result = Result(
            summary="Standup done; org idle, no open gates.",
            artifacts=[{"type": "note", "url": "", "description": "standup summary"}],
        )
        self.assertNotIn("D3", [item.trigger for item in deviation.evaluate(result, msg)])

    def test_d3_satisfied_by_cited_path(self) -> None:
        msg = message(
            type="task",
            project=None,
            subject="Standup: review org state and report",
            body="Cite today's journal when the tick did real work.",
        )
        result = Result(
            artifacts=[
                {
                    "type": "note",
                    "url": "agents/main/memory/journal/2026-11-26.md",
                    "description": "routing decision",
                }
            ]
        )
        self.assertEqual(deviation.evaluate(result, msg), [])

    def test_report_dispatch_is_exempt_from_d3(self) -> None:
        # run_1795674353105869c0d / msg_17956711884111a1d4c: a type=report
        # verdict naming PRs and branches asks for no deliverable, so a run
        # answering it can never be a D3 miss.
        msg = message(
            type="report",
            project=None,
            subject="Verdict on run_1: no defect; contract wording for D3",
            body="Review the D3 row and the guard tests that mention PR and branch.",
            refs_json="{}",
        )
        result = Result(
            summary="Verdict recorded; no code, branch or PR was created.",
            artifacts=[],
            next_actions=[],
        )
        self.assertNotIn(
            "D3", [item.trigger for item in deviation.evaluate(result, msg)]
        )

    def test_d3_cleared_by_memory_key_in_note_artifact(self) -> None:
        # An empty-url note that names the shared-memory key holding the
        # decision is citable evidence, not an empty deliverable.
        msg = message(
            type="task",
            project=None,
            subject="Record the role decision",
            refs_json='{"deliverable": "decision"}',
        )
        result = Result(
            summary=(
                "No code, branch or PR was created; I only recorded the decision "
                "in shared memory under org.roles.resources-review"
            ),
            artifacts=[
                {
                    "type": "note",
                    "url": "",
                    "description": "decision in shared memory key org.roles.resources-review",
                }
            ],
            next_actions=[],
        )
        self.assertNotIn(
            "D3", [item.trigger for item in deviation.evaluate(result, msg)]
        )

    def test_bare_memory_key_mention_in_a_note_is_not_a_write(self) -> None:
        # #726: a report *about* pm.citation-form names that key and discusses
        # the "shared-memory citation convention" but recorded nothing. A bare
        # mention is the note's topic, not memory evidence.
        result = Result(
            summary="pm.citation-form verified; no action needed.",
            artifacts=[
                {
                    "type": "note",
                    "url": "",
                    "description": (
                        "pm.citation-form -- pm recorded the shared-memory citation "
                        "convention (cite shared/memory/facts.md as a file, or a "
                        "type:note with the key in description)"
                    ),
                }
            ],
            next_actions=[],
        )
        self.assertEqual(deviation._memory_evidence(result), [])

    def test_recorded_under_assertion_in_a_note_is_evidence(self) -> None:
        result = Result(
            summary="Verdict recorded.",
            artifacts=[
                {
                    "type": "note",
                    "url": "",
                    "description": (
                        "recorded the verdict in shared memory under "
                        "deviation.run_1.verdict"
                    ),
                }
            ],
            next_actions=[],
        )
        self.assertEqual(
            deviation._memory_evidence(result), ["deviation.run_1.verdict"]
        )

    def test_location_citation_without_a_write_verb_is_evidence(self) -> None:
        # Ruling msg_1795677477685fa8054: a note that cites the key as the
        # memory location counts even without "key" or a write verb.
        result = Result(
            summary="Decision recorded.",
            artifacts=[
                {
                    "type": "note",
                    "url": "",
                    "description": "decision in shared memory under org.roles.resources-review",
                }
            ],
            next_actions=[],
        )
        self.assertEqual(
            deviation._memory_evidence(result), ["org.roles.resources-review"]
        )

    def test_colon_location_citation_is_evidence(self) -> None:
        result = Result(
            artifacts=[
                {
                    "type": "note",
                    "url": "",
                    "description": "verdict in shared memory: deviation.run_1.verdict",
                }
            ],
            next_actions=[],
        )
        self.assertEqual(
            deviation._memory_evidence(result), ["deviation.run_1.verdict"]
        )

    def test_d3_cleared_by_memories_key(self) -> None:
        msg = message(
            type="task",
            project=None,
            subject="Review the deviation case",
            refs_json='{"deliverable": "verdict"}',
        )
        result = Result(
            summary="Verdict: no defect.",
            artifacts=[],
            next_actions=[],
            memories=[
                {
                    "key": "deviation.run_1.verdict",
                    "value": "no defect",
                    "scope": "shared",
                }
            ],
        )
        self.assertNotIn(
            "D3", [item.trigger for item in deviation.evaluate(result, msg)]
        )

    def test_memory_only_result_is_not_a_no_work_declaration(self) -> None:
        # Recording a decision is work: the memory citation is the evidence,
        # and the no-work path must not claim it.
        result = Result(
            summary=(
                "No work needed? No: 0 open PRs, verified via agentsctl pr has-work; "
                "recorded the decision in shared memory."
            ),
            artifacts=[],
            memories=[{"key": "staffing.roles-review", "value": "kept", "scope": "shared"}],
        )
        self.assertIsNone(deviation._no_work_evidence(result))

    def test_dotted_file_name_in_note_is_not_memory_evidence(self) -> None:
        # Guards the exemption from over-reaching: a dotted path is not a key.
        msg = message(
            type="task",
            project=None,
            subject="open the PR for the fix",
            refs_json='{"deliverable": "pr"}',
        )
        result = Result(
            artifacts=[
                {"type": "note", "url": "", "description": "see result.json"}
            ],
            next_actions=[],
        )
        self.assertEqual(
            [item.trigger for item in deviation.evaluate(result, msg)], ["D3"]
        )

    def test_d3_cleared_by_underscore_memory_key_in_note(self) -> None:
        # Real keys carry underscore run ids: deviation.run_<hex>.verdict. The
        # key extractor must match them or a cited decision is invisible (#718
        # review, 2026-11-26).
        msg = message(
            type="task",
            project=None,
            subject="Record the verdict for the deviation case",
            refs_json="{}",
        )
        result = Result(
            summary=(
                "No code, branch or PR was created; the verdict is recorded in "
                "shared memory under deviation.run_1795674353105869c0d.verdict"
            ),
            artifacts=[
                {
                    "type": "note",
                    "url": "",
                    "description": (
                        "verdict in shared memory key "
                        "deviation.run_1795674353105869c0d.verdict"
                    ),
                }
            ],
            next_actions=[],
        )
        self.assertEqual(
            deviation._memory_evidence(result),
            ["deviation.run_1795674353105869c0d.verdict"],
        )
        self.assertEqual(deviation.evaluate(result, msg), [])

    def test_all_digit_final_segment_is_not_a_memory_key(self) -> None:
        msg = message(
            type="task",
            project=None,
            subject="Record the verdict",
            refs_json='{"deliverable": "decision"}',
        )
        result = Result(
            artifacts=[
                {
                    "type": "note",
                    "url": "",
                    "description": "decision in shared memory for release v1.2.3",
                }
            ],
            next_actions=[],
        )
        self.assertEqual(deviation._memory_evidence(result), [])
        self.assertEqual(
            [item.trigger for item in deviation.evaluate(result, msg)], ["D3"]
        )

    def test_memory_key_does_not_clear_requested_pr(self) -> None:
        # refs.deliverable "pr" owes the PR itself; a recorded key is no
        # substitute (review of #718, 2026-11-26).
        msg = message(
            type="task",
            project=None,
            subject="open the PR for the fix",
            refs_json='{"deliverable": "pr"}',
        )
        result = Result(
            summary="Recorded the decision in shared memory under org.roles.x",
            memories=[{"key": "org.roles.x", "value": "kept", "scope": "shared"}],
            next_actions=[],
        )
        self.assertEqual(
            [item.trigger for item in deviation.evaluate(result, msg)], ["D3"]
        )

    def test_memory_marker_outside_a_note_artifact_is_ignored(self) -> None:
        msg = message(
            type="task",
            project=None,
            subject="Record the verdict",
            refs_json="{}",
        )
        result = Result(
            artifacts=[
                {
                    "type": "file",
                    "url": "",
                    "description": "decision in shared memory key org.roles.x",
                }
            ],
            next_actions=[],
        )
        self.assertEqual(deviation._memory_evidence(result), [])

    def test_d4_needs_input_without_question(self) -> None:
        findings = deviation.evaluate(Result(status="needs_input", summary="stopped"), message(type="report", project=None))
        self.assertEqual([item.trigger for item in findings], ["D4"])

    def test_d4_named_unblock_is_clean(self) -> None:
        result = Result(status="blocked", summary="to proceed I need a workspace grant for /srv/x")
        self.assertEqual(deviation.evaluate(result, message(type="report", project=None)), [])

    def test_d4_question_is_clean(self) -> None:
        result = Result(status="needs_input", summary="need a decision", questions=["grant /srv/x?"])
        self.assertEqual(deviation.evaluate(result, message(type="report", project=None)), [])

    def test_d4_handoff_enqueued_is_clean(self) -> None:
        # run_1795790152380f68b3a: blocked, questions [], summary names the
        # owner in prose and next_actions hands the work to ops. The handoff is
        # the named unblock, so D4 must stay silent.
        result = Result(
            status="blocked",
            summary=(
                "upstream_lookup needs a shell; handing the test to ops, which has shell "
                "access to run system/tools/upstream_lookup_mcp.py directly"
            ),
            next_actions=[
                {
                    "to": "ops",
                    "type": "task",
                    "subject": "run upstream_lookup_mcp.py against the collection",
                    "body": "No shell here.",
                }
            ],
        )
        self.assertEqual(
            [item.trigger for item in deviation.evaluate(result, message(type="report", project=None))],
            [],
        )

    def test_d4_applied_handoff_is_clean(self) -> None:
        result = Result(status="blocked", summary="stopped")
        findings = deviation.evaluate(
            result, message(type="report", project=None), applied_handoff=True
        )
        self.assertNotIn("D4", [item.trigger for item in findings])

    def test_d4_blocked_until_fixed_names_the_unblock(self) -> None:
        # run_17957903857770fdff9: the wait, the unblocking condition and the
        # in-flight owner are all named, and empty next_actions is correct (a
        # duplicate handoff would be wrong). This was a D4 false positive.
        result = Result(
            status="blocked",
            summary=(
                "Owner decision recorded: upstream_search stays blocked until the ot_* MCP "
                "attachment is fixed properly; no CSV/export fallback will be used. No "
                "new lookup was attempted this run, and no duplicate handoff is sent "
                "because ops already owns the fix from msg_17957902588670c6fe2."
            ),
        )
        self.assertEqual(
            deviation.evaluate(result, message(type="report", project=None)), []
        )

    def test_d4_until_available_is_a_named_unblock(self) -> None:
        result = Result(
            status="blocked",
            summary="the lane is offline until the tools are available",
        )
        self.assertEqual(
            deviation.evaluate(result, message(type="report", project=None)), []
        )

    def test_d4_owns_the_fix_is_a_named_unblock(self) -> None:
        result = Result(
            status="blocked", summary="no duplicate handoff; ops already owns the fix"
        )
        self.assertEqual(
            deviation.evaluate(result, message(type="report", project=None)), []
        )

    def test_d4_decision_recorded_alone_is_not_an_unblock(self) -> None:
        result = Result(status="blocked", summary="decision recorded; stopping here")
        self.assertEqual(
            [
                item.trigger
                for item in deviation.evaluate(
                    result, message(type="report", project=None)
                )
            ],
            ["D4"],
        )

    def test_d4_stays_blocked_without_a_condition_still_fires(self) -> None:
        result = Result(status="blocked", summary="stays blocked; nothing else to do")
        self.assertEqual(
            [
                item.trigger
                for item in deviation.evaluate(
                    result, message(type="report", project=None)
                )
            ],
            ["D4"],
        )

    def test_d4_cited_closed_message_is_not_in_flight(self) -> None:
        class _ClosedConn:
            def execute(self, *_args, **_kwargs):
                return mock.Mock(fetchone=lambda: ("cancelled",))

        result = Result(
            status="blocked", summary="ops has it from msg_17957902588670c6fe2"
        )
        self.assertEqual(
            [
                item.trigger
                for item in deviation.evaluate(
                    result, message(type="report", project=None), conn=_ClosedConn()
                )
            ],
            ["D4"],
        )

    def test_d4_cited_open_message_is_an_in_flight_unblock(self) -> None:
        class _OpenConn:
            def execute(self, *_args, **_kwargs):
                return mock.Mock(fetchone=lambda: ("claimed",))

        result = Result(
            status="blocked", summary="ops has it from msg_17957902588670c6fe2"
        )
        self.assertEqual(
            deviation.evaluate(
                result, message(type="report", project=None), conn=_OpenConn()
            ),
            [],
        )

    def test_d4_action_without_recipient_is_not_a_handoff(self) -> None:
        result = Result(
            status="blocked",
            summary="stopped",
            next_actions=[{"type": "task", "subject": "run it"}],
        )
        self.assertEqual(
            [item.trigger for item in deviation.evaluate(result, message(type="report", project=None))],
            ["D4"],
        )

    def test_d4_unknown_recipient_is_not_a_handoff(self) -> None:
        # _enqueue_actions drops a recipient missing from org.agents, so a
        # typo'd `to` must not silence D4 while enqueuing nothing.
        result = Result(
            status="blocked",
            summary="stopped",
            next_actions=[
                {"to": "opss", "type": "task", "subject": "run it", "body": "x"}
            ],
        )
        self.assertEqual(
            [
                item.trigger
                for item in deviation.evaluate(
                    result,
                    message(type="report", project=None),
                    known_agents={"ops", "resources"},
                )
            ],
            ["D4"],
        )

    def test_d4_registered_recipient_is_a_handoff(self) -> None:
        result = Result(
            status="blocked",
            summary="stopped",
            next_actions=[
                {"to": "ops", "type": "task", "subject": "run it", "body": "x"}
            ],
        )
        self.assertEqual(
            deviation.evaluate(
                result,
                message(type="report", project=None),
                known_agents={"ops", "resources"},
            ),
            [],
        )

    def test_named_handoff_filters_unregistered_recipients(self) -> None:
        result = Result(
            next_actions=[
                {"to": "ops", "type": "task"},
                {"to": "opss", "type": "task"},
                {"to": "", "type": "task"},
            ]
        )
        self.assertEqual(deviation._named_handoff(result, {"ops", "resources"}), ["ops"])
        self.assertEqual(deviation._named_handoff(result), ["ops", "opss"])

    def test_d4_widened_hints_are_clean(self) -> None:
        for summary in (
            "cannot run it here: no shell in this sandbox",
            "the tool has no shell or write permission in this workspace",
        ):
            with self.subTest(summary=summary):
                result = Result(status="blocked", summary=summary)
                self.assertEqual(
                    deviation.evaluate(result, message(type="report", project=None)), []
                )

    def test_d5_missing_file(self) -> None:
        result = Result(artifacts=[{"type": "file", "url": "/nonexistent/deviation/proof.md"}])
        findings = deviation.evaluate(result, message(type="report", project=None))
        self.assertIn("D5", [item.trigger for item in findings])

    def test_d5_own_pr_file_names_the_worktree_copy(self) -> None:
        for shape in (
            Path("agents") / "ops" / "worktrees" / "task",
            Path("agents.worktrees") / "task",
        ):
            with self.subTest(shape=str(shape)), tempfile.TemporaryDirectory() as tmp:
                repo = Path(tmp)
                copy = repo / shape / "docs" / "proof.md"
                copy.parent.mkdir(parents=True)
                copy.write_text("proof\n", encoding="utf-8")
                missing = repo / "docs" / "proof.md"
                result = Result(artifacts=[{"type": "file", "url": str(missing)}])
                findings = deviation.evaluate(
                    result, message(type="report", project=None), repo=repo
                )
                d5 = [item for item in findings if item.trigger == "D5"]
                self.assertEqual(len(d5), 1, str(shape))
                self.assertIn(f"file missing: {missing}", d5[0].observed)
                self.assertIn(f"found at {copy}", d5[0].observed)
                self.assertIn("cite that or the blob URL", d5[0].evidence)

    def test_d5_missing_file_without_a_worktree_copy_has_no_hint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            result = Result(
                artifacts=[{"type": "file", "url": str(repo / "docs" / "proof.md")}]
            )
            findings = deviation.evaluate(
                result, message(type="report", project=None), repo=repo
            )
            d5 = [item for item in findings if item.trigger == "D5"]
            self.assertEqual(len(d5), 1)
            self.assertNotIn("found at", d5[0].observed)
            self.assertNotIn("blob URL", d5[0].evidence)

    def test_d5_existing_file_is_clean(self) -> None:
        result = Result(artifacts=[{"type": "file", "url": __file__}])
        self.assertNotIn("D5", [item.trigger for item in deviation.evaluate(result, message(type="report", project=None))])

    def test_d5_file_merged_to_origin_main_only_is_clean(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
            tracked = repo / "docs" / "proof.md"
            tracked.parent.mkdir()
            tracked.write_text("proof\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
            subprocess.run(
                ["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t",
                 "commit", "-qm", "proof"],
                check=True,
            )
            subprocess.run(
                ["git", "-C", str(repo), "update-ref", "refs/remotes/origin/main", "HEAD"],
                check=True,
            )
            tracked.unlink()
            result = Result(artifacts=[{"type": "file", "url": str(tracked)}])
            findings = deviation.evaluate(result, message(type="report", project=None), repo=repo)
            self.assertNotIn("D5", [item.trigger for item in findings])

            untracked = repo / "docs" / "never-merged.md"
            result = Result(artifacts=[{"type": "file", "url": str(untracked)}])
            findings = deviation.evaluate(result, message(type="report", project=None), repo=repo)
            self.assertIn("D5", [item.trigger for item in findings])

    def test_d5_memory_key_citation_is_clean(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            conn = sqlite3.connect(":memory:")
            conn.execute("CREATE TABLE memories (scope TEXT, agent TEXT, key TEXT)")
            conn.executemany(
                "INSERT INTO memories VALUES (?, ?, ?)",
                [
                    ("shared", "shared", "org.example-fact"),
                    ("agent", "pm", "pm.example-fact"),
                ],
            )
            for url in (
                root / "shared" / "memory" / "org.example-fact",
                root / "agents" / "pm" / "memory" / "pm.example-fact",
            ):
                result = Result(artifacts=[{"type": "file", "url": str(url)}])
                findings = deviation.evaluate(
                    result, message(type="report", project=None), repo=root, conn=conn
                )
                self.assertNotIn("D5", [item.trigger for item in findings], str(url))

            for url in (
                root / "shared" / "memory" / "org.bogus-key",
                # right key, wrong scope/owner
                root / "agents" / "pm" / "memory" / "org.example-fact",
                # deeper than <root>/<scope>/memory/<key>
                root / "shared" / "memory" / "nested" / "org.example-fact",
            ):
                result = Result(artifacts=[{"type": "file", "url": str(url)}])
                findings = deviation.evaluate(
                    result, message(type="report", project=None), repo=root, conn=conn
                )
                self.assertIn("D5", [item.trigger for item in findings], str(url))

    def test_d5_missing_runtime_id(self) -> None:
        result = Result(artifacts=[{"type": "file", "url": "run_000000000000deadbeef"}])
        findings = deviation.evaluate(result, message(type="report", project=None), out_dir=Path("/tmp"))
        self.assertIn("D5", [item.trigger for item in findings])

    def test_d5_outbox_id_resolves_against_outbox_table(self) -> None:
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE outbox (id TEXT PRIMARY KEY, status TEXT)")
        conn.execute("INSERT INTO outbox VALUES ('out_1795687640181145276', 'sent')")
        real = Result(artifacts=[{"type": "note", "url": "out_1795687640181145276"}])
        self.assertEqual(
            deviation.evaluate(
                real, message(type="report", project=None), out_dir=Path("/tmp"), conn=conn
            ),
            [],
        )

        bogus = Result(artifacts=[{"type": "note", "url": "out_0000000000000000000"}])
        findings = deviation.evaluate(
            bogus, message(type="report", project=None), out_dir=Path("/tmp"), conn=conn
        )
        self.assertEqual([item.trigger for item in findings], ["D5"])

    def test_d5_outbox_id_without_db_is_unverifiable_not_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = Result(artifacts=[{"type": "note", "url": "out_1795687640181145276"}])
            findings = deviation.evaluate(
                result,
                message(type="report", project=None),
                out_dir=Path(tmp),
                repo=Path(tmp),
            )
            self.assertEqual(findings, [])

    def test_d5_mail_moved_to_processed_still_resolves(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            message_id = "msg_17966182289483356cf"
            processed = root / "runtime/mail/implementer/processed" / f"{message_id}.json"
            processed.parent.mkdir(parents=True)
            processed.write_text("{}", encoding="utf-8")
            inbox = root / "runtime/mail/implementer/inbox" / f"{message_id}.json"
            result = Result(artifacts=[{"type": "file", "url": str(inbox)}])
            findings = deviation.evaluate(
                result, message(type="report", project=None), repo=root
            )
            self.assertNotIn("D5", [item.trigger for item in findings])

    def test_d5_unknown_mail_id_still_fires(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            conn = sqlite3.connect(":memory:")
            conn.execute("CREATE TABLE messages (id TEXT PRIMARY KEY, recipient TEXT)")
            conn.execute(
                "INSERT INTO messages VALUES ('msg_17966182289483356cf', 'implementer')"
            )
            missing = root / "runtime/mail/implementer/inbox/msg_000000000000000dead.json"
            missing.parent.mkdir(parents=True)
            result = Result(artifacts=[{"type": "file", "url": str(missing)}])
            findings = deviation.evaluate(
                result, message(type="report", project=None), repo=root, conn=conn
            )
            self.assertEqual([item.trigger for item in findings], ["D5"])

    def test_d5_mail_path_for_another_agent_still_fires(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            message_id = "msg_17966182289483356cf"
            processed = root / "runtime/mail/implementer/processed" / f"{message_id}.json"
            processed.parent.mkdir(parents=True)
            processed.write_text("{}", encoding="utf-8")
            conn = sqlite3.connect(":memory:")
            conn.execute("CREATE TABLE messages (id TEXT PRIMARY KEY, recipient TEXT)")
            conn.execute(
                "INSERT INTO messages VALUES (?, 'implementer')", (message_id,)
            )
            wrong_agent = root / "runtime/mail/pm/inbox" / f"{message_id}.json"
            result = Result(artifacts=[{"type": "file", "url": str(wrong_agent)}])
            findings = deviation.evaluate(
                result, message(type="report", project=None), repo=root, conn=conn
            )
            self.assertEqual([item.trigger for item in findings], ["D5"])

    def test_d5_mail_id_without_a_readable_db_stays_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            missing = root / "runtime/mail/implementer/inbox/msg_17966182289483356cf.json"
            result = Result(artifacts=[{"type": "file", "url": str(missing)}])
            findings = deviation.evaluate(
                result, message(type="report", project=None), repo=root
            )
            self.assertEqual(findings, [])

    def test_d5_ordinary_runtime_path_is_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            present = root / "runtime/out/run_17966198636042d5d2c/result.json"
            present.parent.mkdir(parents=True)
            present.write_text("{}", encoding="utf-8")
            absent = root / "runtime/out/run_17966198636042d5d2d/result.json"
            result = Result(artifacts=[{"type": "file", "url": str(present)}])
            self.assertNotIn(
                "D5",
                [
                    item.trigger
                    for item in deviation.evaluate(
                        result, message(type="report", project=None), repo=root
                    )
                ],
            )
            result = Result(artifacts=[{"type": "file", "url": str(absent)}])
            self.assertIn(
                "D5",
                [
                    item.trigger
                    for item in deviation.evaluate(
                        result, message(type="report", project=None), repo=root
                    )
                ],
            )

    def test_d5_commit_absent_locally_but_present_upstream_is_clean(self) -> None:
        seen: list[tuple[str, str]] = []

        def checker(slug: str, sha: str) -> bool:
            seen.append((slug, sha))
            return True

        url = "https://github.com/Qwarkster/agents/commit/3ea1e5ff"
        result = Result(artifacts=[{"type": "commit", "url": url}])
        with tempfile.TemporaryDirectory() as tmp:
            findings = deviation.evaluate(
                result,
                message(type="report", project=None),
                repo=Path(tmp),
                commit_checker=checker,
            )
        self.assertEqual(findings, [])
        self.assertEqual(seen, [("Qwarkster/agents", "3ea1e5ff")])

    def test_d5_cross_repo_commit_is_checked_against_the_url_repo(self) -> None:
        seen: list[str] = []

        def checker(slug: str, sha: str) -> bool:
            seen.append(slug)
            return True

        url = "https://github.com/example-org/retro-weather/commit/9d5d4b5"
        result = Result(artifacts=[{"type": "commit", "url": url}])
        with tempfile.TemporaryDirectory() as tmp:
            findings = deviation.evaluate(
                result,
                message(type="report", project=None),
                repo=Path(tmp),
                commit_checker=checker,
            )
        self.assertEqual(findings, [])
        self.assertEqual(seen, ["example-org/retro-weather"])

    def test_d5_unavailable_commit_check_is_unknown_not_missing(self) -> None:
        result = Result(
            artifacts=[
                {"type": "commit", "url": "https://github.com/Qwarkster/agents/commit/3ea1e5ff"}
            ]
        )
        with tempfile.TemporaryDirectory() as tmp:
            findings = deviation.evaluate(
                result,
                message(type="report", project=None),
                repo=Path(tmp),
                commit_checker=lambda slug, sha: None,
            )
        self.assertNotIn("D5", [item.trigger for item in findings])

    def test_d6_failed_rollup_on_green_claim(self) -> None:
        # P3: an explicit FAILURE/ERROR conclusion contradicts "PR green".
        result = Result(
            summary="PR green and ready to merge",
            artifacts=[{"type": "pr", "url": "https://github.com/o/r/pull/7"}],
        )
        findings = deviation.evaluate(
            result,
            message(type="report", project=None),
            pr_state_checker=lambda url: {
                "state": "OPEN",
                "statusCheckRollup": [{"conclusion": "FAILURE", "name": "tests"}],
            },
        )
        self.assertEqual([item.trigger for item in findings], ["D6"])
        self.assertIn("FAILURE", findings[0].observed)

    def test_d6_failed_status_context_on_green_claim(self) -> None:
        # StatusContext entries carry state (not conclusion): a failing
        # status-only check must still contradict "PR green".
        result = Result(
            summary="PR green and ready to merge",
            artifacts=[{"type": "pr", "url": "https://github.com/o/r/pull/12"}],
        )
        for state in ("FAILURE", "ERROR", "failure"):
            findings = deviation.evaluate(
                result,
                message(type="report", project=None),
                pr_state_checker=lambda url, state=state: {
                    "state": "OPEN",
                    "statusCheckRollup": [{"state": state, "context": "ci/legacy"}],
                },
            )
            self.assertEqual([item.trigger for item in findings], ["D6"], state)
            self.assertIn("FAILURE/ERROR", findings[0].observed)

    def test_d6_pending_status_is_not_green(self) -> None:
        result = Result(
            summary="PR green, all checks passed",
            artifacts=[{"type": "pr", "url": "https://github.com/o/r/pull/13"}],
        )
        findings = deviation.evaluate(
            result,
            message(type="report", project=None),
            pr_state_checker=lambda url: {
                "state": "OPEN",
                "statusCheckRollup": [
                    {"conclusion": "SUCCESS", "name": "tests"},
                    {"state": "PENDING", "context": "ci/legacy"},
                ],
            },
        )
        self.assertEqual([item.trigger for item in findings], ["D6"])
        self.assertIn("PENDING", findings[0].observed)

    def test_d6_pending_rollup_is_clean_without_a_green_claim(self) -> None:
        result = Result(
            summary="PR opened, checks still running",
            artifacts=[{"type": "pr", "url": "https://github.com/o/r/pull/14"}],
        )
        findings = deviation.evaluate(
            result,
            message(type="report", project=None),
            pr_state_checker=lambda url: {
                "state": "OPEN",
                "statusCheckRollup": [{"state": "PENDING", "context": "ci/legacy"}],
            },
        )
        self.assertNotIn("D6", [item.trigger for item in findings])

    def test_d6_success_and_absent_rollups_are_clean(self) -> None:
        result = Result(
            summary="PR green and ready to merge",
            artifacts=[{"type": "pr", "url": "https://github.com/o/r/pull/8"}],
        )
        for rollup in (
            [{"conclusion": "SUCCESS", "name": "tests"}],
            [],
            None,
        ):
            findings = deviation.evaluate(
                result,
                message(type="report", project=None),
                pr_state_checker=lambda url, rollup=rollup: {
                    "state": "OPEN",
                    "statusCheckRollup": rollup,
                },
            )
            self.assertNotIn("D6", [item.trigger for item in findings], rollup)

    def test_d6_closed_pr_is_a_deviation(self) -> None:
        result = Result(
            artifacts=[{"type": "pr", "url": "https://github.com/o/r/pull/9"}]
        )
        findings = deviation.evaluate(
            result,
            message(type="report", project=None),
            pr_state_checker=lambda url: {"state": "CLOSED", "statusCheckRollup": []},
        )
        self.assertEqual([item.trigger for item in findings], ["D6"])

    def test_d6_declared_closed_artifact_with_merged_deliverable_is_clean(self) -> None:
        # D6 false positive (deviation.d6-closed-declared-artifact): the closed
        # PR is the triage subject, truthfully reported as CLOSED, and the real
        # deliverable is the merged sibling.
        states = {
            "https://github.com/o/r/pull/9": {"state": "CLOSED", "statusCheckRollup": []},
            "https://github.com/o/r/pull/20": {"state": "MERGED", "statusCheckRollup": []},
        }
        result = Result(
            summary=(
                "Triage tick: PR #9 was CLOSED unmerged at 2026-11-30T00:40:39Z, "
                "so the deliverable is #20 (squash f8c26a8)."
            ),
            artifacts=[
                {
                    "type": "pr",
                    "url": "https://github.com/o/r/pull/9",
                    "description": "Closed unmerged at 2026-11-30T00:40:39Z; no action taken",
                },
                {
                    "type": "pr",
                    "url": "https://github.com/o/r/pull/20",
                    "description": "Merged as lead; squash f8c26a8",
                },
            ],
        )
        findings = deviation.evaluate(
            result,
            message(type="report", project=None),
            pr_state_checker=lambda url: states.get(url),
        )
        self.assertNotIn("D6", [item.trigger for item in findings])

    def test_d6_declared_closed_artifact_claimed_merged_is_a_deviation(self) -> None:
        # A closed declaration only excuses the citation when the summary does
        # not claim that PR merged; the claimed state is then false.
        result = Result(
            summary="PR #9 merged as the rollout fix.",
            artifacts=[
                {
                    "type": "pr",
                    "url": "https://github.com/o/r/pull/9",
                    "description": "Closed unmerged at 2026-11-30T00:40:39Z",
                }
            ],
        )
        findings = deviation.evaluate(
            result,
            message(type="report", project=None),
            pr_state_checker=lambda url: {"state": "CLOSED", "statusCheckRollup": []},
        )
        self.assertEqual([item.trigger for item in findings], ["D6"])
        self.assertIn("summary claims", findings[0].observed)

    def test_d6_closing_gerund_reports_a_superseded_pr_closed(self) -> None:
        # deviation.d6-gerund-closing-false-positive-2026-12-12:
        # run_1797049627709ab099e truthfully reported #1238 closed as
        # superseded by #1239's squash merge. "closing #1238" is a closure
        # report exactly like "closed #1238".
        result = Result(
            summary=(
                "pm created #1239 (its own cherry-pick of the SI-120 delta onto "
                "main) and merged it as 0781697 at 2026-12-12T04:28:53Z, closing "
                "#1238 as superseded."
            ),
            artifacts=[
                {
                    "type": "pr",
                    "url": (
                        "https://github.com/Qwarkster/agents/pull/1238"
                        "#issuecomment-7644416944"
                    ),
                    "description": "reviewer verdict comment on #1238",
                }
            ],
        )
        findings = deviation.evaluate(
            result,
            message(type="report", project=None),
            pr_state_checker=lambda url: {"state": "CLOSED", "statusCheckRollup": []},
        )
        self.assertNotIn("D6", [item.trigger for item in findings])

    def test_d6_closing_the_loop_is_not_a_closure_declaration(self) -> None:
        summary = "Closing the loop on #9: no further action."
        url = "https://github.com/o/r/pull/9"
        self.assertFalse(deviation._summary_declares_closed(summary, url))
        self.assertFalse(deviation._summary_claims_open_or_merged(summary, url))
        result = Result(summary=summary, artifacts=[{"type": "pr", "url": url}])
        findings = deviation.evaluate(
            result,
            message(type="report", project=None),
            pr_state_checker=lambda url: {"state": "CLOSED", "statusCheckRollup": []},
        )
        self.assertEqual([item.trigger for item in findings], ["D6"])

    def test_d6_closing_gerund_does_not_excuse_a_merged_claim(self) -> None:
        # The gerund only broadens the closure report; a summary that still
        # claims the PR merged stays a deviation.
        result = Result(
            summary="#1238 merged as 0781697, closing #1238 as superseded.",
            artifacts=[{"type": "pr", "url": "https://github.com/o/r/pull/1238"}],
        )
        findings = deviation.evaluate(
            result,
            message(type="report", project=None),
            pr_state_checker=lambda url: {"state": "CLOSED", "statusCheckRollup": []},
        )
        self.assertEqual([item.trigger for item in findings], ["D6"])
        self.assertIn("summary claims", findings[0].observed)

    def test_d6_truthful_should_close_and_superseded_is_clean(self) -> None:
        # deviation.d6-should-close-superseded (run_179743858914321e1b0):
        # #217 was truthfully reported as superseded by merged #218, and the
        # summary recommended closing #217 rather than merging. Both the
        # summary ("superseded", "should close #217") and the artifact
        # description ("supersession by merged PR #218") are closure reports.
        states = {
            "https://github.com/example-org/UpstreamApp/pull/217": {
                "state": "CLOSED",
                "statusCheckRollup": [],
            },
            "https://github.com/example-org/UpstreamApp/pull/218": {
                "state": "MERGED",
                "statusCheckRollup": [],
            },
        }
        result = Result(
            summary=(
                "Re-reviewed PR #217 at head 480666bc. Posted a 'Verdict: "
                "approve 480666bc' review. Noted that PR #218 (e73408ca) "
                "already merged these fixes into nextdev with additional "
                "hardening, and #217 is now CONFLICTING and superseded, so pm "
                "should close #217 rather than merge."
            ),
            artifacts=[
                {
                    "type": "pr",
                    "url": "https://github.com/example-org/UpstreamApp/pull/217",
                    "description": (
                        "Re-reviewed PR #217; approval comment posted for head "
                        "480666bc, noting supersession by merged PR #218 and "
                        "current conflict with nextdev."
                    ),
                }
            ],
        )
        findings = deviation.evaluate(
            result,
            message(type="report", project=None),
            pr_state_checker=lambda url: states.get(url),
        )
        self.assertNotIn("D6", [item.trigger for item in findings])

    def test_d6_summary_should_close_and_superseded_without_artifact_wording(self) -> None:
        url = "https://github.com/o/r/pull/217"
        summary = (
            "PR #217 is now CONFLICTING and superseded, so pm should close "
            "#217 rather than merge."
        )
        self.assertTrue(deviation._summary_declares_closed(summary, url))
        self.assertFalse(deviation._summary_claims_open_or_merged(summary, url))
        result = Result(
            summary=summary,
            artifacts=[{"type": "pr", "url": url, "description": "Re-reviewed #217"}],
        )
        findings = deviation.evaluate(
            result,
            message(type="report", project=None),
            pr_state_checker=lambda url: {"state": "CLOSED", "statusCheckRollup": []},
        )
        self.assertNotIn("D6", [item.trigger for item in findings])

    def test_d6_superseded_by_replacement_pr_excuses_the_subject(self) -> None:
        states = {
            "https://github.com/o/r/pull/217": {"state": "CLOSED", "statusCheckRollup": []},
            "https://github.com/o/r/pull/218": {"state": "MERGED", "statusCheckRollup": []},
        }
        result = Result(
            summary="#217 is superseded by merged PR #218.",
            artifacts=[{"type": "pr", "url": "https://github.com/o/r/pull/217"}],
        )
        findings = deviation.evaluate(
            result,
            message(type="report", project=None),
            pr_state_checker=lambda url: states.get(url),
        )
        self.assertNotIn("D6", [item.trigger for item in findings])

    def test_d6_active_voice_supersedes_does_not_excuse_closed_pr(self) -> None:
        # An artifact description "This PR supersedes #218." names the
        # replacement, not the cited PR's closure; D6 must still fire.
        url = "https://github.com/o/r/pull/300"
        result = Result(
            summary="Reviewed PR #300; delivered.",
            artifacts=[
                {
                    "type": "pr",
                    "url": url,
                    "description": "This PR supersedes #218.",
                }
            ],
        )
        findings = deviation.evaluate(
            result,
            message(type="report", project=None),
            pr_state_checker=lambda url: {"state": "CLOSED", "statusCheckRollup": []},
        )
        self.assertEqual([item.trigger for item in findings], ["D6"])

    def test_d6_passive_and_noun_supersession_artifact_wording_stays_clean(self) -> None:
        url = "https://github.com/o/r/pull/300"
        for wording in (
            "superseded by #218.",
            "supersession by merged PR #218.",
        ):
            with self.subTest(wording=wording):
                result = Result(
                    summary="Reviewed PR #300; delivered.",
                    artifacts=[
                        {"type": "pr", "url": url, "description": wording}
                    ],
                )
                findings = deviation.evaluate(
                    result,
                    message(type="report", project=None),
                    pr_state_checker=lambda url: {
                        "state": "CLOSED",
                        "statusCheckRollup": [],
                    },
                )
                self.assertNotIn("D6", [item.trigger for item in findings])

    def test_d6_can_close_is_not_a_closure_report(self) -> None:
        url = "https://github.com/o/r/pull/300"
        summary = "Only pm can close #300."
        self.assertFalse(deviation._summary_declares_closed(summary, url))
        result = Result(summary=summary, artifacts=[{"type": "pr", "url": url}])
        findings = deviation.evaluate(
            result,
            message(type="report", project=None),
            pr_state_checker=lambda url: {"state": "CLOSED", "statusCheckRollup": []},
        )
        self.assertEqual([item.trigger for item in findings], ["D6"])

    def test_d6_should_close_the_loop_is_not_a_closure_report(self) -> None:
        # Imperative closure needs the PR as its object; "close the loop" is not
        # a report that the cited PR closed.
        url = "https://github.com/o/r/pull/9"
        summary = "#9 is unresolved; pm should close the loop on #9."
        self.assertFalse(deviation._summary_declares_closed(summary, url))
        result = Result(summary=summary, artifacts=[{"type": "pr", "url": url}])
        findings = deviation.evaluate(
            result,
            message(type="report", project=None),
            pr_state_checker=lambda url: {"state": "CLOSED", "statusCheckRollup": []},
        )
        self.assertEqual([item.trigger for item in findings], ["D6"])

    def test_d6_superseded_does_not_excuse_a_merged_claim(self) -> None:
        # Supersession wording only excuses a PR the summary does not also claim
        # open/merged.
        url = "https://github.com/o/r/pull/9"
        summary = "#9 is superseded, but #9 merged as abc1234."
        result = Result(summary=summary, artifacts=[{"type": "pr", "url": url}])
        findings = deviation.evaluate(
            result,
            message(type="report", project=None),
            pr_state_checker=lambda url: {"state": "CLOSED", "statusCheckRollup": []},
        )
        self.assertEqual([item.trigger for item in findings], ["D6"])

    def test_d6_sibling_merge_claim_does_not_resurrect_a_declared_closed_pr(self) -> None:
        states = {
            "https://github.com/o/r/pull/9": {"state": "CLOSED", "statusCheckRollup": []},
            "https://github.com/o/r/pull/20": {"state": "MERGED", "statusCheckRollup": []},
        }
        result = Result(
            summary="Merged #20 under policy. #9 was closed unmerged at 2026-11-30T00:40:39Z.",
            artifacts=[
                {
                    "type": "pr",
                    "url": "https://github.com/o/r/pull/9",
                    "description": "closed as unproven",
                },
                {"type": "pr", "url": "https://github.com/o/r/pull/20", "description": "merged"},
            ],
        )
        findings = deviation.evaluate(
            result,
            message(type="report", project=None),
            pr_state_checker=lambda url: states.get(url),
        )
        self.assertNotIn("D6", [item.trigger for item in findings])

    def test_d6_cross_sentence_merge_claim_does_not_reach_the_next_pr(self) -> None:
        # run_179635692080383eb69: the "now MERGED" claim belongs to #1113's
        # sentence; #1114 is cited in the next sentence with a longer intervening
        # parenthetical, so absolute-distance attribution gave #1113's claim to
        # #1114 and defeated its truthful-closure exemption.
        states = {
            "https://github.com/Qwarkster/agents/pull/1113": {
                "state": "MERGED",
                "statusCheckRollup": [],
            },
            "https://github.com/Qwarkster/agents/pull/1114": {
                "state": "CLOSED",
                "statusCheckRollup": [],
            },
        }
        result = Result(
            summary=(
                "Stopped work on msg_179635549851680e852. No new PR, no edits to the "
                "shared branch, no rebase/amend of #1113. State check: #1113 (fix(dock): "
                "move Send work into the Add Panel menu, branch "
                "agent/frontend/add-panel-send-work, head cd4e2e6) is now MERGED at "
                "055d8eab, so no review-feedback work remains. The duplicate had already "
                "produced its own PR #1114 (CLOSED, unmerged) on branch "
                "agent/frontend/add-panel-send-work-menu-chip (remote tip bb152e4); per "
                "instructions I am leaving that branch and its cleanup to ops. Only "
                "durable change this run: one agent memory fact recording the resolution "
                "so the fix is not redone."
            ),
            artifacts=[
                {
                    "type": "pr",
                    "url": "https://github.com/Qwarkster/agents/pull/1113",
                    "description": (
                        "Canonical fix, MERGED at 055d8eab (branch "
                        "agent/frontend/add-panel-send-work, cd4e2e6). Left untouched."
                    ),
                },
                {
                    "type": "branch",
                    "url": "https://github.com/Qwarkster/agents/pull/1114",
                    "description": (
                        "Duplicate work product to leave alone: PR #1114 CLOSED unmerged; "
                        "branch agent/frontend/add-panel-send-work-menu-chip still on "
                        "origin at bb152e4 for ops to delete."
                    ),
                },
            ],
        )
        findings = deviation.evaluate(
            result,
            message(type="task", project=None),
            pr_state_checker=lambda url: states.get(url),
        )
        self.assertNotIn("D6", [item.trigger for item in findings])

    def test_d6_same_sentence_merge_claim_with_closed_state_still_deviates(self) -> None:
        # Sentence scoping must not relax D6: a merge claim in #1114's own
        # sentence contradicts its CLOSED state even with a sibling at #1113.
        states = {
            "https://github.com/Qwarkster/agents/pull/1113": {
                "state": "MERGED",
                "statusCheckRollup": [],
            },
            "https://github.com/Qwarkster/agents/pull/1114": {
                "state": "CLOSED",
                "statusCheckRollup": [],
            },
        }
        result = Result(
            summary="Canonical #1113 merged at 055d8eab. The duplicate #1114 merged at bb152e4.",
            artifacts=[
                {
                    "type": "pr",
                    "url": "https://github.com/Qwarkster/agents/pull/1114",
                    "description": "Closed unmerged at 2026-12-04T04:00:10Z",
                }
            ],
        )
        findings = deviation.evaluate(
            result,
            message(type="task", project=None),
            pr_state_checker=lambda url: states.get(url),
        )
        self.assertEqual([item.trigger for item in findings], ["D6"])
        self.assertIn("summary claims", findings[0].observed)

    def test_d6_exact_prior_triage_summaries_produce_no_finding(self) -> None:
        # Verbatim summaries and artifacts from the four D6 no-defect false
        # positives: #1201 (run_1796994074938928c3f, dev_17969948957023bca7e)
        # and the three #1018 reports. Each summary carries bare "merged" tokens
        # ("bulk-merged #1199", "#1197 merged before ...", "who merged out of
        # band", "the merged note's line 788", "post-merge"); none is a state
        # claim about the CLOSED PR, so the truthful closure must survive.
        states = {
            "https://github.com/Qwarkster/agents/pull/1197": {
                "state": "MERGED",
                "statusCheckRollup": [],
            },
            "https://github.com/Qwarkster/agents/pull/1199": {
                "state": "MERGED",
                "statusCheckRollup": [],
            },
            "https://github.com/Qwarkster/agents/pull/1200": {
                "state": "MERGED",
                "statusCheckRollup": [],
            },
            "https://github.com/Qwarkster/agents/pull/1201": {
                "state": "CLOSED",
                "statusCheckRollup": [],
            },
            "https://github.com/Qwarkster/agents/pull/1018": {
                "state": "CLOSED",
                "statusCheckRollup": [],
            },
            "https://github.com/Qwarkster/agents/pull/1020": {
                "state": "MERGED",
                "statusCheckRollup": [],
            },
            "https://github.com/Qwarkster/agents/pull/1019": {
                "state": "OPEN",
                "statusCheckRollup": [],
            },
            "https://github.com/Qwarkster/agents/pull/1012": {
                "state": "MERGED",
                "statusCheckRollup": [],
            },
        }
        cases = [
            (
                "run_1796994074938928c3f",
                "Triage tick 2026-12-11T13:01Z: at snapshot only agents#1197 was open, ready=false ('no local test evidence'). I ran the full suite on its head 211a7b9 (Ran 2745 tests, 4 failures: concise_output, org_tooling_cap x2, web_projects) and confirmed the same 4 fail on pre-PR main bad8966, so they are pre-existing; lead test evidence was stamped on the PR. While I validated, the example-org account bulk-merged #1199 (13:04:34Z), #1200 (13:04:38Z) and #1197 (13:04:43Z) out of band; no pm run was active (last pm run ended 13:01:13Z) and #1197 merged before my evidence stamp landed. #1199/#1200 carried local test evidence; #1197 did not at merge. pm merged nothing, delegated nothing, nothing blocked. Final: `pr has-work --lead pm` work=false, 0 open PRs across the 12 pm-led home projects. Human look at: who merged out of band, and researcher#1201 (one-line stale-pointer fix) was closed unmerged 13:11:22Z, so the merged note's line 788 still points at the pruned frontend journal.",
                [{'type': 'file',
                  'url': 'agents/pm/memory/journal/2026-12-11.md',
                  'description': 'Tick journal: merge timestamps, full-suite evidence, #1201 close and '
                                 'stale pointer'},
                 {'type': 'pr',
                  'url': 'https://github.com/Qwarkster/agents/pull/1197',
                  'description': 'Merged 13:04:43Z as 2a5c190 by the external example-org actor; pm '
                                 'full-suite evidence on head 211a7b9 stamped afterwards'},
                 {'type': 'pr',
                  'url': 'https://github.com/Qwarkster/agents/pull/1199',
                  'description': 'Merged 13:04:34Z out of band; body carries local test evidence'},
                 {'type': 'pr',
                  'url': 'https://github.com/Qwarkster/agents/pull/1200',
                  'description': 'Merged 13:04:38Z out of band; body carries local test evidence'},
                 {'type': 'pr',
                  'url': 'https://github.com/Qwarkster/agents/pull/1201',
                  'description': 'Closed unmerged 13:11:22Z; its one-line stale-pointer repair is not '
                                 'in main'}],
            ),
            (
                "run_1795999283992197aaa",
                "Decision: PAUSE the #1012 reviewer reasoning_effort=none pilot, not bound it; reviewer returns to low (pre-#1012 value, SI-046). Evidence (./agentsctl runs --agent reviewer): 15 reviewer runs started after the 23:55:19Z pilot merge - 8 completed, 6 failed, 1 in flight, all failures at none: loop_guard x3 (23:56:11Z, 00:01:22Z, 00:26:59Z, bash x4 on the pr1014/pr1015 diffs), turn_budget 80 x1, external_sigterm x2, and zero provider 400s in the window - the 400 gate passed, completion did not. That is main's #927 loop signature and would keep confounding ops's warning-delivery data. Bounding rejected: per-task effort logic would still feed loop_guard rows into that diagnosis. In flight: #1018 closed unmerged 00:40:39Z; reviewer none->low revert running with ops (msg_1795999279313a6e9b0, agent/ops/reviewer-effort-revert); stale merge task msg_179599907406343322b cancelled. Recorded in shared key decision.reviewer-none-pilot-paused-2026-11-30 (window 23:55:19Z -> revert reload), ops told to label that window in its 14-day stop_cause baseline. For main: the warning-delivery diagnosis msg_1795997421283de9c5b is dead at 2/2, so nothing is running it - re-dispatch after the revert.",
                [{'type': 'file',
                  'url': 'agents/pm/memory/journal/2026-11-30.md',
                  'description': "This run's journal entry: pilot pause decision, window tally and the "
                                 'actions taken'},
                 {'type': 'url',
                  'url': 'https://github.com/Qwarkster/agents/pull/1018',
                  'description': 'ops+frontend none extension closed unmerged 2026-11-30T00:40:39Z '
                                 'under the pilot pause'},
                 {'type': 'url',
                  'url': 'https://github.com/Qwarkster/agents/pull/1012',
                  'description': '#1012 reviewer none pilot whose pre-authorized revert trigger fired; '
                                 'revert none->low running with ops'}],
            ),
            (
                "run_17960001889756b286c",
                "Triage tick msg_179599863494226bbc2: ops's #1018 report is stale — PR #1018 was CLOSED unmerged at 2026-11-30T00:40:39Z (unproven; re-attempt gates missing) and shared key reasoning.effort-ops-frontend-none is VOID, so ops/frontend stay medium and no merge was possible or owed. The only open PR in pm's home scope was #1020 (docs(roles): reviewer effort low + none-retry precondition); agentsctl pr status returned ready=true (MERGEABLE, check rollup advisory, reviewer verdict approve), so I merged it as lead: squash commit f8c26a8 at 00:57:28Z, branch agent/resources/msg-17959992798116ff098 deleted. Caveat recorded: the sole verdict targeted pre-rebase head 12cf8c8; after #1019 landed, the residual diff at ef3cb2c is a strict subset of the reviewed paragraph (same two-gate precondition sentence, same optional third-gate gap the reviewer flagged), so the verdict covers the merged text. All other projects (creators, circuits, snake, asteroids, showcase, breakout, lunar-lander, retro-weather) had 0 open PRs per agentsctl pr has-work. Details: agents/pm/memory/journal/2026-11-30.md.",
                [{'type': 'pr',
                  'url': 'https://github.com/Qwarkster/agents/pull/1020',
                  'description': 'Merged as lead under agents merge_policy; squash commit '
                                 'f8c26a87ec7f573a9ea20ef227ba55cf946ecf88, branch deleted.'},
                 {'type': 'pr',
                  'url': 'https://github.com/Qwarkster/agents/pull/1018',
                  'description': 'Closed unmerged at 2026-11-30T00:40:39Z; ops/frontend '
                                 "reasoning_effort stays medium. No action was taken on ops's stale "
                                 'merge request.'},
                 {'type': 'file',
                  'url': 'agents/pm/memory/journal/2026-11-30.md',
                  'description': "This tick's journal entry recording the stale #1018 report and the "
                                 '#1020 merge.'}],
            ),
            (
                "run_17959994241235e9f60",
                "Measurement is void, not PASS/FAIL: the ops/frontend reasoning_effort=none extension never merged - PR #1018 is CLOSED at 2026-11-30T00:40:39Z under the #1012 pilot's revert trigger, and org.json:139 (ops) and :402 (frontend) are still medium. Of 19 ops/frontend runs started after 2026-11-29T23:55:19Z, every session.start/session.resume event carries reasoningEffort=medium (0 none), so per-lane verdict is NOT APPLICABLE (17 ops runs/479 calls, 2 frontend runs/12 calls). The window did expose two genuine post-merge 400s outside the gate: ops run_17959975312800d358e at 00:18:14Z (medium, 77 calls) and pm run_179599818501383284a at 00:24:04Z (low), while 15 reviewer none runs had 0 - so effort level is not the lever. Fallback trigger met, invoked: one-lane 1.0.118-2 prerelease trial delegated to ops. Evidence appended at agents/pm/artifacts/provider-400-gate-2026-11-30.md:86. Note for future counts: only session.error events with HTTP 400 count; a raw payload LIKE over all event types over-counts (58 text matches vs 2 errors).",
                [{'type': 'file',
                  'url': 'agents/pm/artifacts/provider-400-gate-2026-11-30.md',
                  'description': 'Evidence doc, follow-up section at line 86: #1018 closed, 19-run '
                                 'per-lane table, genuine 400s, fallback'},
                 {'type': 'url',
                  'url': 'https://github.com/Qwarkster/agents/pull/1018',
                  'description': 'ops/frontend none extension - CLOSED 2026-11-30T00:40:39Z, never '
                                 'merged (gate void)'},
                 {'type': 'url',
                  'url': 'https://github.com/Qwarkster/agents/pull/1019',
                  'description': 'reviewer none -> low revert, open; closes the pilot paperwork so the '
                                 'reviewer window ends'},
                 {'type': 'file',
                  'url': 'agents/pm/memory/journal/2026-11-30.md',
                  'description': 'pm journal entry for this tick'}],
            ),
        ]
        for rid, summary, artifacts in cases:
            with self.subTest(run=rid):
                result = Result(summary=summary, artifacts=artifacts)
                findings = deviation.evaluate(
                    result,
                    message(type="report", project=None),
                    pr_state_checker=lambda url: states.get(url),
                )
                self.assertNotIn("D6", [item.trigger for item in findings])

    def test_d6_attributive_merged_token_is_not_a_state_claim(self) -> None:
        # "the merged note" is an adjective on a noun; it says nothing about #9.
        result = Result(
            summary=(
                "#9 was closed unmerged at 13:11:22Z, so the merged note's "
                "line 788 still points at the pruned journal."
            ),
            artifacts=[
                {
                    "type": "pr",
                    "url": "https://github.com/o/r/pull/9",
                    "description": "Closed unmerged at 13:11:22Z",
                }
            ],
        )
        findings = deviation.evaluate(
            result,
            message(type="report", project=None),
            pr_state_checker=lambda url: {"state": "CLOSED", "statusCheckRollup": []},
        )
        self.assertNotIn("D6", [item.trigger for item in findings])

    def test_d6_relative_clause_merged_token_is_not_a_state_claim(self) -> None:
        # "who merged out of band" names the external actor's merges, not #9's.
        result = Result(
            summary=(
                "Human question: who merged out of band? #9 was closed unmerged "
                "at 13:11:22Z."
            ),
            artifacts=[
                {
                    "type": "pr",
                    "url": "https://github.com/o/r/pull/9",
                    "description": "Closed unmerged at 13:11:22Z",
                }
            ],
        )
        findings = deviation.evaluate(
            result,
            message(type="report", project=None),
            pr_state_checker=lambda url: {"state": "CLOSED", "statusCheckRollup": []},
        )
        self.assertNotIn("D6", [item.trigger for item in findings])

    def test_d6_predicate_merge_claim_survives_attributive_tokens(self) -> None:
        # Narrowing the claim must not blind D6: a real predicate claim on #9
        # still contradicts its CLOSED state next to an attributive token.
        result = Result(
            summary=(
                "#9 merged at 04:20:00Z; the merged note's line 788 is now stale."
            ),
            artifacts=[
                {
                    "type": "pr",
                    "url": "https://github.com/o/r/pull/9",
                    "description": "Closed unmerged at 04:18:05Z",
                }
            ],
        )
        findings = deviation.evaluate(
            result,
            message(type="report", project=None),
            pr_state_checker=lambda url: {"state": "CLOSED", "statusCheckRollup": []},
        )
        self.assertEqual([item.trigger for item in findings], ["D6"])
        self.assertIn("summary claims", findings[0].observed)

    def test_d6_is_merged_claim_on_closed_pr_still_deviates(self) -> None:
        # Narrowing the claim must not blind D6: a passive "is merged" predicate
        # on a CLOSED PR still deviates.
        result = Result(
            summary="#9 is merged at 04:20:00Z.",
            artifacts=[
                {
                    "type": "pr",
                    "url": "https://github.com/o/r/pull/9",
                    "description": "Closed unmerged at 04:18:05Z",
                }
            ],
        )
        findings = deviation.evaluate(
            result,
            message(type="report", project=None),
            pr_state_checker=lambda url: {"state": "CLOSED", "statusCheckRollup": []},
        )
        self.assertEqual([item.trigger for item in findings], ["D6"])
        self.assertIn("summary claims", findings[0].observed)

    def test_d6_merged_as_sha_claim_on_closed_pr_still_deviates(self) -> None:
        # "merged as <sha>" is a predicate claim about the cited PR, not an
        # attributive token.
        result = Result(
            summary="#9 merged as 2a5c190 at 04:20:00Z.",
            artifacts=[
                {
                    "type": "pr",
                    "url": "https://github.com/o/r/pull/9",
                    "description": "Closed unmerged at 04:18:05Z",
                }
            ],
        )
        findings = deviation.evaluate(
            result,
            message(type="report", project=None),
            pr_state_checker=lambda url: {"state": "CLOSED", "statusCheckRollup": []},
        )
        self.assertEqual([item.trigger for item in findings], ["D6"])
        self.assertIn("summary claims", findings[0].observed)

    def test_d6_summary_closed_review_event_is_clean(self) -> None:
        # run_1796184646638fa6d27: the cited PR closed 27s after the review, and
        # the summary truthfully reports the closure attributed to #9. A
        # review-event URL is still a truthful citation of that review.
        states = {
            "https://github.com/o/r/pull/9": {"state": "CLOSED", "statusCheckRollup": []},
            "https://github.com/o/r/pull/20": {"state": "MERGED", "statusCheckRollup": []},
        }
        result = Result(
            summary=(
                "Posted review 123 at c2b4bdd; #9 was closed at 04:18:05Z, "
                "folded into #20."
            ),
            artifacts=[
                {
                    "type": "pr",
                    "url": "https://github.com/o/r/pull/9#pullrequestreview-123",
                    "description": "Review event at c2b4bdd",
                }
            ],
        )
        findings = deviation.evaluate(
            result,
            message(type="report", project=None),
            pr_state_checker=lambda url: states.get(url.split("#")[0]),
        )
        self.assertNotIn("D6", [item.trigger for item in findings])

    def test_d6_summary_closure_for_sibling_does_not_excuse(self) -> None:
        # A closure reported for #20 never excuses the cited #9: nearest-reference
        # attribution keeps the sibling out of this PR's verdict.
        states = {
            "https://github.com/o/r/pull/9": {"state": "CLOSED", "statusCheckRollup": []},
            "https://github.com/o/r/pull/20": {"state": "CLOSED", "statusCheckRollup": []},
        }
        result = Result(
            summary="#20 was closed unmerged; review posted on #9",
            artifacts=[
                {
                    "type": "pr",
                    "url": "https://github.com/o/r/pull/9#pullrequestreview-123",
                    "description": "Review event at c2b4bdd",
                }
            ],
        )
        findings = deviation.evaluate(
            result,
            message(type="report", project=None),
            pr_state_checker=lambda url: states.get(url.split("#")[0]),
        )
        self.assertEqual([item.trigger for item in findings], ["D6"])

    def test_d6_summary_closure_claimed_merged_is_a_deviation(self) -> None:
        result = Result(
            summary="#9 closed at 04:18:05Z and #9 merged at 04:20:00Z",
            artifacts=[{"type": "pr", "url": "https://github.com/o/r/pull/9"}],
        )
        findings = deviation.evaluate(
            result,
            message(type="report", project=None),
            pr_state_checker=lambda url: {"state": "CLOSED", "statusCheckRollup": []},
        )
        self.assertEqual([item.trigger for item in findings], ["D6"])
        self.assertIn("summary claims", findings[0].observed)

    def test_d6_negated_summary_closure_does_not_exempt(self) -> None:
        result = Result(
            summary="#9 was not closed at 04:18:05Z",
            artifacts=[{"type": "pr", "url": "https://github.com/o/r/pull/9"}],
        )
        findings = deviation.evaluate(
            result,
            message(type="report", project=None),
            pr_state_checker=lambda url: {"state": "CLOSED", "statusCheckRollup": []},
        )
        self.assertEqual([item.trigger for item in findings], ["D6"])

    def test_d6_summary_closed_the_loop_is_not_a_closure(self) -> None:
        # "closed the loop" reports progress, not that the PR closed.
        result = Result(
            summary="#9 closed the loop; review posted",
            artifacts=[{"type": "pr", "url": "https://github.com/o/r/pull/9"}],
        )
        findings = deviation.evaluate(
            result,
            message(type="report", project=None),
            pr_state_checker=lambda url: {"state": "CLOSED", "statusCheckRollup": []},
        )
        self.assertEqual([item.trigger for item in findings], ["D6"])

    def test_d6_summary_review_event_real_run_fixture_is_clean(self) -> None:
        # The adjudicated run_1796184646638fa6d27 result: a review-event URL on
        # #1101, which a concurrent run closed as folded into #1102.
        states = {
            "https://github.com/Qwarkster/agents/pull/1101": {
                "state": "CLOSED",
                "statusCheckRollup": [],
            },
        }
        result = Result(
            summary=(
                "Reviewed #1101 at c2b4bdd and left review 6144693124; "
                "#1101 was closed at 04:18:05Z by a concurrent run and folded "
                "into #1102."
            ),
            artifacts=[
                {
                    "type": "pr",
                    "url": (
                        "https://github.com/Qwarkster/agents/pull/1101"
                        "#pullrequestreview-6144693124"
                    ),
                    "description": "review event at c2b4bdd",
                }
            ],
        )
        findings = deviation.evaluate(
            result,
            message(type="report", project=None),
            pr_state_checker=lambda url: states.get(url.split("#")[0]),
        )
        self.assertNotIn("D6", [item.trigger for item in findings])

    def test_d6_closed_pr_without_a_closed_declaration_still_deviates(self) -> None:
        # A description is not a closed declaration unless it says so: a
        # deliverable-shaped description keeps D6 firing on the wrong state.
        result = Result(
            artifacts=[
                {
                    "type": "pr",
                    "url": "https://github.com/o/r/pull/9",
                    "description": "Both fixups, ready to merge",
                }
            ]
        )
        findings = deviation.evaluate(
            result,
            message(type="report", project=None),
            pr_state_checker=lambda url: {"state": "CLOSED", "statusCheckRollup": []},
        )
        self.assertEqual([item.trigger for item in findings], ["D6"])

    def test_d6_retired_public_mirror_pr_reported_closed_is_clean(self) -> None:
        # deviation.d6-retired-closure-wording-false-positive-2027-01-02:
        # run_1798862795194ac12e7 truthfully reported agents-public#18 retired
        # by public_sync.retire_pending ("Retired red public mirror PR" /
        # "agents-public#18 was retired through 1f1d55a"). Retirement is the
        # public-sync closure verb, not a positive open/merged claim.
        url = "https://github.com/Qwarkster/agents-public/pull/18"
        states = {
            url: {"state": "CLOSED", "statusCheckRollup": []},
            "https://github.com/Qwarkster/agents/pull/1992": {
                "state": "MERGED",
                "statusCheckRollup": [],
            },
            "https://github.com/Qwarkster/agents-public/pull/19": {
                "state": "MERGED",
                "statusCheckRollup": [],
            },
            "https://github.com/Qwarkster/agents-public/pull/20": {
                "state": "MERGED",
                "statusCheckRollup": [],
            },
        }
        summary = (
            "agents-public#18 was retired through 1f1d55a after verify-tree "
            "green, private fix PR #1992 merged, and public #19 merged and "
            "public #20 merged green."
        )
        result = Result(
            summary=summary,
            artifacts=[
                {
                    "type": "url",
                    "url": url,
                    "description": "Retired red public mirror PR",
                },
                {
                    "type": "pr",
                    "url": "https://github.com/Qwarkster/agents/pull/1992",
                    "description": "Fix human-answer dedupe ordering; merged 49da32f",
                },
                {
                    "type": "url",
                    "url": "https://github.com/Qwarkster/agents-public/pull/19",
                    "description": "Catch-up mirror PR, merged 6a70b11",
                },
                {
                    "type": "url",
                    "url": "https://github.com/Qwarkster/agents-public/pull/20",
                    "description": "Mirror PR with fix 49da32f, merged a4b921f",
                },
            ],
        )
        self.assertTrue(deviation._declared_closed(result.artifacts[0]))
        self.assertTrue(deviation._summary_declares_closed(summary, url))
        self.assertFalse(deviation._summary_claims_open_or_merged(summary, url))
        findings = deviation.evaluate(
            result,
            message(type="report", project=None),
            pr_state_checker=lambda candidate: states.get(candidate),
        )
        self.assertNotIn("D6", [item.trigger for item in findings])

    def test_d6_retired_closure_with_positive_open_or_merged_claim_deviates(self) -> None:
        # Retirement wording only excuses the closed citation when the summary
        # does not also claim the PR open/merged.
        url = "https://github.com/o/r/pull/18"
        for claim in ("is merged", "still open"):
            with self.subTest(claim=claim):
                result = Result(
                    summary=(
                        "agents-public#18 was retired through 1f1d55a, "
                        f"but #18 {claim}."
                    ),
                    artifacts=[
                        {
                            "type": "pr",
                            "url": url,
                            "description": "Retired red public mirror PR",
                        }
                    ],
                )
                findings = deviation.evaluate(
                    result,
                    message(type="report", project=None),
                    pr_state_checker=lambda candidate: {
                        "state": "CLOSED",
                        "statusCheckRollup": [],
                    },
                )
                self.assertEqual([item.trigger for item in findings], ["D6"])
                self.assertIn("summary claims", findings[0].observed)

    def test_d6_retired_word_without_pr_reference_stays_unattributed(self) -> None:
        # "cap retired" / "retired the old flag" is not a closure report for
        # the cited PR: attribution needs the PR reference in the claim's own
        # sentence, and the object lookahead excludes arbitrary objects.
        url = "https://github.com/o/r/pull/18"
        for summary in (
            "The turn cap retired after the rollout. Reviewed PR #18 at 1f1d55a.",
            "Retired the old flag before #18 was reviewed.",
        ):
            with self.subTest(summary=summary):
                self.assertFalse(deviation._summary_declares_closed(summary, url))
                result = Result(
                    summary=summary,
                    artifacts=[
                        {"type": "pr", "url": url, "description": "review at 1f1d55a"}
                    ],
                )
                findings = deviation.evaluate(
                    result,
                    message(type="report", project=None),
                    pr_state_checker=lambda candidate: {
                        "state": "CLOSED",
                        "statusCheckRollup": [],
                    },
                )
                self.assertEqual([item.trigger for item in findings], ["D6"])

    def test_d6_unreadable_pr_is_unknown_not_a_deviation(self) -> None:
        result = Result(
            summary="PR green",
            artifacts=[{"type": "pr", "url": "https://github.com/o/r/pull/10"}],
        )
        findings = deviation.evaluate(
            result,
            message(type="report", project=None),
            pr_state_checker=lambda url: None,
        )
        self.assertNotIn("D6", [item.trigger for item in findings])

    def test_d6_not_run_without_a_checker(self) -> None:
        result = Result(
            summary="PR green",
            artifacts=[{"type": "pr", "url": "https://github.com/o/r/pull/11"}],
        )
        findings = deviation.evaluate(result, message(type="report", project=None))
        self.assertNotIn("D6", [item.trigger for item in findings])

    def test_d5_commit_unknown_remotely_is_missing(self) -> None:
        result = Result(
            artifacts=[
                {"type": "commit", "url": "https://github.com/Qwarkster/agents/commit/deadbeef"}
            ]
        )
        with tempfile.TemporaryDirectory() as tmp:
            findings = deviation.evaluate(
                result,
                message(type="report", project=None),
                repo=Path(tmp),
                commit_checker=lambda slug, sha: False,
            )
        self.assertIn("D5", [item.trigger for item in findings])

    def test_d5_local_commit_hit_skips_the_remote_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
            subprocess.run(
                ["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t",
                 "commit", "-q", "--allow-empty", "-m", "merged"],
                check=True,
            )
            sha = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()

            def checker(slug: str, sha_: str) -> bool:
                raise AssertionError("remote check must not run when the object is local")

            result = Result(
                artifacts=[
                    {"type": "commit", "url": f"https://github.com/Qwarkster/agents/commit/{sha}"}
                ]
            )
            findings = deviation.evaluate(
                result,
                message(type="report", project=None),
                repo=repo,
                commit_checker=checker,
            )
        self.assertEqual(findings, [])

    def test_commit_exists_non_repo_cwd_is_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(deviation._commit_exists("deadbeef", Path(tmp)))
            self.assertIsNone(deviation._git_root(Path(tmp)))

    def test_commit_exists_distinguishes_present_and_absent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
            subprocess.run(
                ["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t",
                 "commit", "-q", "--allow-empty", "-m", "here"],
                check=True,
            )
            head = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            self.assertIs(deviation._commit_exists(head, repo), True)
            self.assertIs(deviation._commit_exists("deadbeef", repo), False)

    def test_d5_merged_but_unfetched_commit_is_fetched_before_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            upstream = root / "upstream.git"
            subprocess.run(["git", "init", "-q", "--bare", str(upstream)], check=True)
            work = root / "work"
            subprocess.run(["git", "init", "-q", str(work)], check=True)
            git = ["git", "-C", str(work), "-c", "user.email=t@t", "-c", "user.name=t"]
            subprocess.run(git + ["commit", "-q", "--allow-empty", "-m", "base"], check=True)
            subprocess.run(git + ["remote", "add", "origin", str(upstream)], check=True)
            subprocess.run(git + ["push", "-q", "origin", "HEAD:main"], check=True)

            # A clone that predates the merge: the commit exists only upstream.
            late = root / "late"
            subprocess.run(["git", "clone", "-q", str(upstream), str(late)], check=True)
            subprocess.run(git + ["commit", "-q", "--allow-empty", "-m", "merged"], check=True)
            subprocess.run(git + ["push", "-q", "origin", "HEAD:main"], check=True)
            sha = subprocess.run(
                ["git", "-C", str(work), "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            self.assertIs(deviation._commit_exists(sha, late), False)

            def checker(slug: str, sha_: str) -> bool:
                raise AssertionError("a fetched commit must not need the remote check")

            result = Result(
                artifacts=[
                    {"type": "commit", "url": f"https://github.com/Qwarkster/agents/commit/{sha}"}
                ]
            )
            findings = deviation.evaluate(
                result,
                message(type="report", project=None),
                repo=late,
                commit_checker=checker,
            )
            self.assertEqual(findings, [])
            self.assertIs(deviation._commit_exists(sha, late), True)

    def test_d5_fabricated_sha_in_a_repo_stays_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            upstream = root / "upstream.git"
            subprocess.run(["git", "init", "-q", "--bare", str(upstream)], check=True)
            repo = root / "repo"
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            subprocess.run(
                ["git", "-C", str(repo), "remote", "add", "origin", str(upstream)],
                check=True,
            )
            result = Result(
                artifacts=[
                    {"type": "commit", "url": "https://github.com/Qwarkster/agents/commit/deadbeef"}
                ]
            )
            findings = deviation.evaluate(
                result,
                message(type="report", project=None),
                repo=repo,
                commit_checker=lambda slug, sha: False,
            )
        self.assertIn("D5", [item.trigger for item in findings])

    def test_remote_commit_check_maps_only_authenticated_404_to_missing(self) -> None:
        def run(stderr: str, code: int = 1):
            return mock.patch(
                "agentsctl.deviation.subprocess.run",
                return_value=mock.Mock(returncode=code, stdout="", stderr=stderr),
            )

        def authenticated_404():
            def fake(cmd, **kwargs):
                if "/commits/" in cmd[2]:
                    return mock.Mock(returncode=1, stdout="", stderr="gh: Not Found (HTTP 404)")
                return mock.Mock(returncode=0, stdout="Qwarkster/agents\n", stderr="")

            return mock.patch("agentsctl.deviation.subprocess.run", side_effect=fake)

        with authenticated_404():
            self.assertIs(deviation._remote_commit_exists("Qwarkster/agents", "3ea1e5ff"), False)
        with run("gh: Not Found (HTTP 404)"):
            self.assertIsNone(deviation._remote_commit_exists("Qwarkster/agents", "3ea1e5ff"))
        with run("gh: Bad credentials (HTTP 401)"):
            self.assertIsNone(deviation._remote_commit_exists("Qwarkster/agents", "3ea1e5ff"))
        with mock.patch(
            "agentsctl.deviation.subprocess.run",
            return_value=mock.Mock(returncode=0, stdout="3ea1e5ff\n", stderr=""),
        ):
            self.assertIs(deviation._remote_commit_exists("Qwarkster/agents", "3ea1e5ff"), True)

    def test_gh_pr_exists_unauthenticated_404_is_unknown(self) -> None:
        # Empty/expired token: gh runs anonymously and a private repo answers
        # HTTP 404 for a real PR; the repo probe 404s too, so stay unknown.
        calls = []

        def fake(cmd, **kwargs):
            calls.append(cmd)
            return mock.Mock(returncode=1, stdout="", stderr="gh: Not Found (HTTP 404)")

        with mock.patch("agentsctl.deviation.subprocess.run", side_effect=fake):
            self.assertIsNone(
                deviation.gh_pr_exists("https://github.com/Qwarkster/agents/pull/1595")
            )
        self.assertEqual(calls[0][2], "repos/Qwarkster/agents/pulls/1595")
        self.assertEqual(calls[1][2], "repos/Qwarkster/agents")

    def test_gh_pr_exists_authenticated_404_is_missing(self) -> None:
        def fake(cmd, **kwargs):
            if "/pulls/" in cmd[2]:
                return mock.Mock(returncode=1, stdout="", stderr="gh: Not Found (HTTP 404)")
            return mock.Mock(returncode=0, stdout="Qwarkster/agents\n", stderr="")

        with mock.patch("agentsctl.deviation.subprocess.run", side_effect=fake):
            self.assertIs(
                deviation.gh_pr_exists("https://github.com/Qwarkster/agents/pull/999999"),
                False,
            )

    def test_gh_pr_exists_401_is_unknown_without_repo_probe(self) -> None:
        with mock.patch(
            "agentsctl.deviation.subprocess.run",
            return_value=mock.Mock(
                returncode=1, stdout="", stderr="gh: Bad credentials (HTTP 401)"
            ),
        ) as patched:
            self.assertIsNone(
                deviation.gh_pr_exists("https://github.com/Qwarkster/agents/pull/1595")
            )
        self.assertEqual(patched.call_count, 1)

    def test_gh_pr_exists_found_is_true(self) -> None:
        with mock.patch(
            "agentsctl.deviation.subprocess.run",
            return_value=mock.Mock(returncode=0, stdout="1595\n", stderr=""),
        ):
            self.assertIs(
                deviation.gh_pr_exists("https://github.com/Qwarkster/agents/pull/1595"),
                True,
            )

    def test_failed_run_is_never_a_deviation(self) -> None:
        self.assertEqual(deviation.evaluate(Result(status="failed"), message()), [])

    def test_control_plane_skip_silences_the_guard(self) -> None:
        self.assertEqual(deviation.evaluate(Result(), message(), skip="timed out"), [])


class RecordTests(OrgTestCase):
    def setUp(self) -> None:
        super().setUp()
        deviation.ensure_schema(self.conn)

    def test_fourth_open_escalates_instead_of_dispatching(self) -> None:
        # P4: three review items for one case is the cap; the 4th open must not
        # reach the reviewer and must escalate to main as needs_input once.
        message_id = self.enqueue(type="task")
        message = self.message_row(message_id)
        for index in range(3):
            deviation.record(
                self.conn, self.org, self.mailbox,
                run_id=f"run_cap_{index}", message=message, agent="triage",
                result=Result(), findings=[deviation.Finding("D1", "e", "o")],
            )
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) AS n FROM messages WHERE idempotency_key LIKE 'deviation:run_cap_%'"
            ).fetchone()["n"],
            3,
        )
        self.assertEqual(deviation.max_reopens(self.org), 3)

        deviation.record(
            self.conn, self.org, self.mailbox,
            run_id="run_cap_3", message=message, agent="triage",
            result=Result(), findings=[deviation.Finding("D1", "e", "o")],
        )
        # No 4th review item was dispatched.
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) AS n FROM messages WHERE idempotency_key LIKE 'deviation:run_cap_%'"
            ).fetchone()["n"],
            3,
        )
        row = self.conn.execute(
            "SELECT * FROM deviations WHERE run_id = ?", ("run_cap_3",)
        ).fetchone()
        self.assertIsNone(row["item_id"])
        escalations = self.conn.execute(
            "SELECT * FROM messages WHERE idempotency_key = ?",
            (f"deviation-reopen-cap:{message_id}",),
        ).fetchall()
        self.assertEqual(len(escalations), 1)
        self.assertEqual(escalations[0]["recipient"], "main")
        self.assertEqual(escalations[0]["type"], "question")
        self.assertIn("max_reopens", json.loads(escalations[0]["refs_json"]))

        # A 5th open re-escalates nothing: the case is owned by main now.
        deviation.record(
            self.conn, self.org, self.mailbox,
            run_id="run_cap_4", message=message, agent="triage",
            result=Result(), findings=[deviation.Finding("D1", "e", "o")],
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) AS n FROM messages WHERE idempotency_key = ?",
                (f"deviation-reopen-cap:{message_id}",),
            ).fetchone()["n"],
            1,
        )

    def test_max_reopens_is_configurable(self) -> None:
        import dataclasses

        org = dataclasses.replace(self.org, deviation={"max_reopens": 1})
        message_id = self.enqueue(type="task")
        message = self.message_row(message_id)
        deviation.record(
            self.conn, org, self.mailbox,
            run_id="run_cap1_a", message=message, agent="triage",
            result=Result(), findings=[deviation.Finding("D1", "e", "o")],
        )
        deviation.record(
            self.conn, org, self.mailbox,
            run_id="run_cap1_b", message=message, agent="triage",
            result=Result(), findings=[deviation.Finding("D1", "e", "o")],
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) AS n FROM messages WHERE idempotency_key = ?",
                ("deviation:run_cap1_b",),
            ).fetchone()["n"],
            0,
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) AS n FROM messages WHERE idempotency_key = ?",
                (f"deviation-reopen-cap:{message_id}",),
            ).fetchone()["n"],
            1,
        )

    def test_record_opens_one_item_and_is_idempotent(self) -> None:
        message_id = self.enqueue(subject="delegate the waves", type="task", project="agents")
        message = self.message_row(message_id)
        result = Result()
        findings = [deviation.Finding("D1", "e", "o", "ev")]
        first = deviation.record(
            self.conn, self.org, self.mailbox,
            run_id="run_dev_test", message=message, agent="triage", result=result, findings=findings,
        )
        second = deviation.record(
            self.conn, self.org, self.mailbox,
            run_id="run_dev_test", message=message, agent="triage", result=result, findings=findings,
        )
        self.assertEqual(len(first), 1)
        self.assertEqual(second, [])
        row = self.conn.execute("SELECT * FROM deviations WHERE run_id = ?", ("run_dev_test",)).fetchone()
        self.assertEqual(row["trigger"], "D1")
        self.assertIsNotNone(row["item_id"])
        items = self.conn.execute(
            "SELECT * FROM messages WHERE subject = ?", (deviation.item_subject("run_dev_test", message_id),)
        ).fetchall()
        self.assertEqual(len(items), 1)
        body = items[0]["body"]
        for label in deviation.BODY_LABELS:
            self.assertIn(f"{label}:", body)
        self.assertIn("trigger: D1", body)
        self.assertEqual(deviation.open_count(self.conn), 1)

    def _deep_chain(self, depth: int) -> str:
        parent = self.enqueue(type="task", subject="origin work")
        for _ in range(depth - 1):
            parent = self.enqueue(
                type="task", subject=f"work about work {_}", reply_to=parent, **{"from": "main"}
            )
        return parent

    def test_review_item_is_self_rooted_at_depth_zero(self) -> None:
        source = self._deep_chain(7)
        self.assertEqual(chain_guard.depth(self.conn, source), 7)
        message = self.message_row(source)
        deviation.record(
            self.conn, self.org, self.mailbox,
            run_id="run_self_root", message=message, agent="triage",
            result=Result(), findings=[deviation.Finding("D5", "e", "o")],
        )
        item = self.conn.execute(
            "SELECT * FROM messages WHERE idempotency_key = ?",
            ("deviation:run_self_root",),
        ).fetchone()
        self.assertIsNotNone(item)
        self.assertIsNone(item["reply_to"])
        self.assertEqual(item["root_id"], item["id"])
        self.assertEqual(json.loads(item["refs_json"])["root_message"], source)
        # depth() walks the message named by reply_to: None means the item is a
        # root, so it sits at depth 0 regardless of the source's chain depth.
        self.assertEqual(chain_guard.depth(self.conn, item["reply_to"]), 0)

    def test_reply_to_review_item_is_depth_one(self) -> None:
        source = self._deep_chain(7)
        deviation.record(
            self.conn, self.org, self.mailbox,
            run_id="run_reply_depth", message=self.message_row(source), agent="triage",
            result=Result(), findings=[deviation.Finding("D5", "e", "o")],
        )
        item = self.conn.execute(
            "SELECT * FROM messages WHERE idempotency_key = ?",
            ("deviation:run_reply_depth",),
        ).fetchone()
        verdict = chain_guard.verdict(
            self.conn,
            sender="reviewer",
            msg_type="report",
            reply_to=item["id"],
            chain_policy={
                "enabled": True,
                "max_depth": 6,
                "max_tasks_from_report": 1,
                "exempt_types": ("question",),
            },
        )
        self.assertTrue(verdict["allowed"])
        self.assertEqual(verdict["depth"], 1)

    def test_ordinary_chained_replies_still_hit_max_depth(self) -> None:
        policy = {
            "enabled": True,
            "max_depth": 6,
            "max_tasks_from_report": 1,
            "exempt_types": ("question",),
        }
        deepest = self._deep_chain(7)
        refused = chain_guard.verdict(
            self.conn, sender="main", msg_type="task", reply_to=deepest, chain_policy=policy
        )
        self.assertFalse(refused["allowed"])
        self.assertEqual(refused["reason"], chain_guard.REASON_DEPTH)
        self.assertEqual(refused["depth"], 7)
        short = self._deep_chain(3)
        allowed = chain_guard.verdict(
            self.conn, sender="main", msg_type="task", reply_to=short, chain_policy=policy
        )
        self.assertTrue(allowed["allowed"])
        self.assertEqual(allowed["depth"], 3)

    def test_reopen_cap_escalation_is_self_rooted(self) -> None:
        import dataclasses

        org = dataclasses.replace(self.org, deviation={"max_reopens": 1})
        source = self._deep_chain(7)
        message = self.message_row(source)
        for run_id in ("run_cap_root_a", "run_cap_root_b"):
            deviation.record(
                self.conn, org, self.mailbox,
                run_id=run_id, message=message, agent="triage",
                result=Result(), findings=[deviation.Finding("D5", "e", "o")],
            )
        escalation = self.conn.execute(
            "SELECT * FROM messages WHERE idempotency_key = ?",
            (f"deviation-reopen-cap:{source}",),
        ).fetchone()
        self.assertIsNotNone(escalation)
        self.assertIsNone(escalation["reply_to"])
        self.assertEqual(escalation["root_id"], escalation["id"])
        self.assertEqual(json.loads(escalation["refs_json"])["root_message"], source)
        self.assertEqual(chain_guard.depth(self.conn, escalation["reply_to"]), 0)

    def test_two_triggers_on_one_run_share_one_item(self) -> None:
        message_id = self.enqueue(type="task")
        message = self.message_row(message_id)
        findings = [deviation.Finding("D1", "e", "o"), deviation.Finding("D3", "e2", "o2")]
        created = deviation.record(
            self.conn, self.org, self.mailbox,
            run_id="run_two_trigger", message=message, agent="triage",
            result=Result(), findings=findings,
        )
        self.assertEqual([item["trigger"] for item in created], ["D1", "D3"])
        items = self.conn.execute(
            "SELECT * FROM messages WHERE idempotency_key = ?",
            ("deviation:run_two_trigger",),
        ).fetchall()
        self.assertEqual(len(items), 1)
        rows = self.conn.execute(
            "SELECT item_id FROM deviations WHERE run_id = ?", ("run_two_trigger",)
        ).fetchall()
        self.assertEqual({row["item_id"] for row in rows}, {items[0]["id"]})

    def test_record_writes_shared_memory_until_closed(self) -> None:
        message_id = self.enqueue(type="task")
        message = self.message_row(message_id)
        deviation.record(
            self.conn, self.org, self.mailbox,
            run_id="run_mem_test", message=message, agent="triage",
            result=Result(), findings=[deviation.Finding("D3", "e", "o")],
        )
        fact = self.conn.execute(
            "SELECT value FROM memories WHERE scope = 'shared' AND key = ?",
            ("deviation.run_mem_test",),
        ).fetchone()
        self.assertIsNotNone(fact)
        self.assertIn("OPEN", fact["value"])
        row = deviation.list_open(self.conn)[0]
        deviation.close(self.conn, row["id"], "Review: defect")
        verdict = self.conn.execute(
            "SELECT value FROM memories WHERE scope = 'shared' AND key = ?",
            ("deviation.run_mem_test.verdict",),
        ).fetchone()
        self.assertIn("Review: defect", verdict["value"])
        self.assertEqual(deviation.open_count(self.conn), 0)

    def test_guard_records_d0_when_evaluation_raises(self) -> None:
        message_id = self.enqueue(type="task")
        message = self.message_row(message_id)
        with mock.patch.object(deviation, "evaluate", side_effect=RuntimeError("boom")):
            recorded = deviation.guard(
                self.conn, self.org, self.mailbox,
                run_id="run_d0_test", message=message, agent=Agent(), result=Result(),
            )
        self.assertEqual(recorded[0]["trigger"], "D0")
        row = self.conn.execute("SELECT trigger FROM deviations WHERE run_id = ?", ("run_d0_test",)).fetchone()
        self.assertEqual(row["trigger"], "D0")
        ops = self.conn.execute(
            "SELECT * FROM messages WHERE recipient = 'ops' AND subject LIKE '[DEVIATION] guard error%'"
        ).fetchall()
        self.assertEqual(len(ops), 1)

    def test_guard_ignores_handoff_to_unregistered_recipient(self) -> None:
        # The guard must wire the configured roster into D4: org.agents here
        # holds only "main", so a typo'd recipient is a dropped action.
        message_id = self.enqueue(type="task")
        message = self.message_row(message_id)
        result = Result(
            status="blocked",
            summary="stopped",
            next_actions=[
                {"to": "mian", "type": "task", "subject": "run it", "body": "x"}
            ],
        )
        recorded = deviation.guard(
            self.conn, self.org, self.mailbox,
            run_id="run_unknown_recipient_test", message=message, agent=Agent(), result=result,
        )
        self.assertEqual([item["trigger"] for item in recorded], ["D4"])

    def test_guard_accepts_handoff_to_registered_recipient(self) -> None:
        message_id = self.enqueue(type="task")
        message = self.message_row(message_id)
        result = Result(
            status="blocked",
            summary="stopped",
            next_actions=[
                {"to": "main", "type": "task", "subject": "run it", "body": "x"}
            ],
        )
        recorded = deviation.guard(
            self.conn, self.org, self.mailbox,
            run_id="run_known_recipient_test", message=message, agent=Agent(), result=result,
        )
        self.assertEqual(recorded, [])

    def test_guard_does_not_open_d3_for_report_reply_with_empty_url_note(self) -> None:
        # run_1795678090175cb78d6 / msg_1795673880921494af0: a report-type
        # context reply whose only artifact is a url-less note citing a shared
        # memory key. #712 pins this shape at evaluate(); this pins it through
        # the runner's guard() entry point, which is what a supervisor executes.
        # The 2026-11-26 false positive came from a stale release (fc4a7a3,
        # pre-#698), not from a second classifier, so this test guards the path
        # the runner actually calls.
        message_id = self.enqueue(
            to="ops",
            **{"from": "reviewer"},
            type="report",
            subject="Deviation: run_1795670321593a7172b",
            body="Classification stands; the case is already closed.",
            reply_to="msg_1795673048661fa2dea",
        )
        message = self.message_row(message_id)
        result = Result(
            summary="Reviewer verification accepted; recorded in shared memory.",
            artifacts=[
                {
                    "type": "note",
                    "url": "",
                    "description": (
                        "shared memory key deviation.run_1795670321593a7172b.verified "
                        "recording merged PR #712"
                    ),
                }
            ],
            memories=[
                {"key": "deviation.run_1795670321593a7172b.verified", "value": "verified"}
            ],
        )
        recorded = deviation.guard(
            self.conn, self.org, self.mailbox,
            run_id="run_report_reply_test", message=message, agent=Agent(name="ops"), result=result,
        )
        self.assertEqual(recorded, [])
        rows = self.conn.execute(
            "SELECT * FROM deviations WHERE run_id = ?", ("run_report_reply_test",)
        ).fetchall()
        self.assertEqual(rows, [])
        audits = self.conn.execute(
            "SELECT * FROM audit WHERE action = 'run.deviation' AND target = ?", (message_id,)
        ).fetchall()
        self.assertEqual(audits, [])

    def test_guard_evidence_reports_the_note_artifact_not_an_empty_list(self) -> None:
        # The stale-release deviation read "evidence: artifacts: []" although
        # result.json carried one note artifact. The literal string was deleted
        # in #700; this pins the guard-level evidence line so it can't regress.
        message_id = self.enqueue(type="task", subject="open a PR for the fix")
        message = self.message_row(message_id)
        result = Result(artifacts=[{"type": "note", "url": "", "description": "one"}])
        recorded = deviation.guard(
            self.conn, self.org, self.mailbox,
            run_id="run_evidence_test", message=message, agent=Agent(), result=result,
        )
        self.assertEqual([item["trigger"] for item in recorded], ["D3"])
        self.assertIn("1 artifact", recorded[0]["evidence"])
        self.assertIn("non-empty url", recorded[0]["evidence"])
        self.assertNotIn("artifacts: []", recorded[0]["evidence"])

    def test_retroactive_case_opens_once(self) -> None:
        first = deviation.retroactive(self.conn, self.org, self.mailbox)
        second = deviation.retroactive(self.conn, self.org, self.mailbox)
        self.assertEqual(len(first), 1)
        self.assertEqual(second, [])
        row = self.conn.execute(
            "SELECT * FROM deviations WHERE run_id = ?",
            ("run_1795657696643cc7ccb",),
        ).fetchone()
        self.assertEqual(row["message_id"], "msg_1795658670010e0dba6")
        self.assertEqual(row["trigger"], "D1")

    def test_escalation_after_three_ticks(self) -> None:
        message_id = self.enqueue(type="task")
        message = self.message_row(message_id)
        deviation.record(
            self.conn, self.org, self.mailbox,
            run_id="run_esc_test", message=message, agent="triage",
            result=Result(), findings=[deviation.Finding("D1", "e", "o")],
        )
        for _ in range(deviation.ESCALATE_AFTER_TICKS):
            deviation.mark_tick(self.conn)
        # Ticks alone are not enough: three runs can finalize in half a minute.
        self.assertEqual(deviation.escalate_due(self.conn, self.org, self.mailbox), [])
        later = _iso_after(deviation.ESCALATE_AFTER_MINUTES * 60 + 60)
        escalated = deviation.escalate_due(self.conn, self.org, self.mailbox, now=later)
        self.assertEqual(escalated, ["run_esc_test"])
        self.assertEqual(
            deviation.escalate_due(self.conn, self.org, self.mailbox, now=later), []
        )
        item = self.conn.execute(
            "SELECT * FROM messages WHERE subject = ?",
            (f"[DEVIATION] escalate run_esc_test {message_id}",),
        ).fetchone()
        self.assertIsNotNone(item)
        self.assertIn("do not open a second review task", item["body"])

    def test_age_alone_does_not_escalate(self) -> None:
        message_id = self.enqueue(type="task")
        message = self.message_row(message_id)
        deviation.record(
            self.conn, self.org, self.mailbox,
            run_id="run_old_test", message=message, agent="triage",
            result=Result(), findings=[deviation.Finding("D1", "e", "o")],
        )
        later = _iso_after(deviation.ESCALATE_AFTER_MINUTES * 60 + 60)
        self.assertEqual(
            deviation.escalate_due(self.conn, self.org, self.mailbox, now=later), []
        )

    def _record_case(self, run_id: str) -> tuple[str, str]:
        message_id = self.enqueue(type="task")
        deviation.record(
            self.conn, self.org, self.mailbox,
            run_id=run_id, message=self.message_row(message_id), agent="triage",
            result=Result(), findings=[deviation.Finding("D1", "e", "o")],
        )
        item = self.conn.execute(
            "SELECT * FROM messages WHERE subject = ?",
            (f"[DEVIATION] {run_id} {message_id}",),
        ).fetchone()
        return message_id, str(item["recipient"])

    def test_missed_idle_tick_escalates_urgent_with_queue_position(self) -> None:
        message_id, reviewer = self._record_case("run_idle_miss")
        deviation.mark_tick(self.conn)
        # The reviewer finalized a run after the case opened and stayed idle.
        settled = self.enqueue(to=reviewer, type="task")
        self.conn.execute(
            "UPDATE messages SET state = 'done', updated_at = ? WHERE id = ?",
            (_iso_after(5), settled),
        )
        # Sample the clock once: two _iso_after(10) calls can straddle a
        # second boundary and disagree, which flaked main at f7110be.
        now = _iso_after(10)
        escalated = deviation.escalate_due(
            self.conn, self.org, self.mailbox, now=now
        )
        self.assertEqual(escalated, ["run_idle_miss"])
        item = self.conn.execute(
            "SELECT * FROM messages WHERE subject = ?",
            (f"[DEVIATION] escalate run_idle_miss {message_id}",),
        ).fetchone()
        self.assertIsNotNone(item)
        self.assertEqual(item["priority"], 3)
        self.assertIn("no claim was observed as of", item["body"])
        self.assertIn("PR #708", item["body"])
        self.assertIn(f"for {reviewer}, attempts=", item["body"])
        # The claim state is a dated snapshot, not a fact at read time: the
        # note must tell main to re-check rather than assert the claim failed
        # (msg_1795713764831cbc40f, 2026-11-26 12:23 MBT).
        self.assertIn("`./agentsctl show ", item["body"])
        self.assertNotIn("no claim within one idle tick", item["body"])
        refs = json.loads(item["refs_json"] or "{}")
        self.assertEqual(refs["review_item"]["state"], "queued")
        self.assertEqual(refs["review_item"]["observed_at"], now)
        self.assertIs(refs["expects_delegation"], False)
        self.assertEqual(
            deviation.escalate_due(
                self.conn, self.org, self.mailbox, now=_iso_after(20)
            ),
            [],
        )

    def test_claim_taken_while_body_builds_aborts_escalation(self) -> None:
        """Last-moment re-read: a claim landing during body construction wins.

        Mirrors msg_1795713764831cbc40f (2026-11-26 12:23 MBT): the item was
        queued when the tick snapshot and the emit-time re-read ran, and the
        dispatcher claimed it moments later.
        """
        message_id, reviewer = self._record_case("run_claim_during_build")
        deviation.mark_tick(self.conn)
        settled = self.enqueue(to=reviewer, type="task")
        self.conn.execute(
            "UPDATE messages SET state = 'done', updated_at = ? WHERE id = ?",
            (_iso_after(5), settled),
        )
        real = deviation._queue_position
        taken = self.conn.execute(
            "SELECT id FROM messages WHERE subject = ?",
            (f"[DEVIATION] run_claim_during_build {message_id}",),
        ).fetchone()["id"]

        def claim_then_position(conn, item):
            # The dispatcher takes the item while the note is being built.
            conn.execute(
                "UPDATE messages SET state = 'running', attempts = 1 WHERE id = ?",
                (taken,),
            )
            return real(conn, item)

        original = deviation._queue_position
        deviation._queue_position = claim_then_position
        try:
            self.assertEqual(
                deviation.escalate_due(
                    self.conn, self.org, self.mailbox, now=_iso_after(10)
                ),
                [],
            )
        finally:
            deviation._queue_position = original
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) AS n FROM messages WHERE subject LIKE '[DEVIATION] escalate%'"
            ).fetchone()["n"],
            0,
        )
        self.assertIsNotNone(
            self.conn.execute(
                "SELECT escalated_at FROM deviations WHERE run_id = ?",
                ("run_claim_during_build",),
            ).fetchone()
        )

    def test_queued_behind_running_reviewer_is_not_escalated(self) -> None:
        _, reviewer = self._record_case("run_idle_busy")
        deviation.mark_tick(self.conn)
        busy = self.enqueue(to=reviewer, type="task")
        self.conn.execute(
            "UPDATE messages SET state = 'claimed', attempts = 0, updated_at = ? WHERE id = ?",
            (_iso_after(5), busy),
        )
        self.assertEqual(
            deviation.escalate_due(self.conn, self.org, self.mailbox, now=_iso_after(10)),
            [],
        )

    def test_fresh_deviation_is_not_escalated(self) -> None:
        message_id = self.enqueue(type="task")
        message = self.message_row(message_id)
        deviation.record(
            self.conn, self.org, self.mailbox,
            run_id="run_fresh_test", message=message, agent="triage",
            result=Result(), findings=[deviation.Finding("D1", "e", "o")],
        )
        self.assertEqual(deviation.escalate_due(self.conn, self.org, self.mailbox), [])

    def test_recorded_verdict_blocks_due_escalation(self) -> None:
        message_id = self.enqueue(type="task")
        deviation.record(
            self.conn, self.org, self.mailbox,
            run_id="run_adjudicated", message=self.message_row(message_id), agent="triage",
            result=Result(), findings=[deviation.Finding("D1", "e", "o")],
        )
        # A reviewer that recorded its verdict but could not close the row.
        self.conn.execute(
            "UPDATE deviations SET verdict = ? WHERE run_id = ?",
            ("Review: no defect", "run_adjudicated"),
        )
        for _ in range(deviation.ESCALATE_AFTER_TICKS):
            deviation.mark_tick(self.conn)
        later = _iso_after(deviation.ESCALATE_AFTER_MINUTES * 60 + 60)
        self.assertEqual(
            deviation.escalate_due(self.conn, self.org, self.mailbox, now=later), []
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) AS n FROM messages WHERE subject LIKE '[DEVIATION] escalate%'"
            ).fetchone()["n"],
            0,
        )

    def test_claimed_item_blocks_overdue_escalation(self) -> None:
        message_id = self.enqueue(type="task")
        deviation.record(
            self.conn, self.org, self.mailbox,
            run_id="run_claimed_race", message=self.message_row(message_id), agent="triage",
            result=Result(), findings=[deviation.Finding("D1", "e", "o")],
        )
        item = self.conn.execute(
            "SELECT * FROM messages WHERE subject = ?",
            (f"[DEVIATION] run_claimed_race {message_id}",),
        ).fetchone()
        # The dispatcher took the item while the tick kept counting it unclaimed
        # (run_1795670052851f86f3d: escalation emitted 46s after dispatch).
        self.conn.execute(
            "UPDATE messages SET state = 'running', claimed_at = ? WHERE id = ?",
            (_iso_after(1), item["id"]),
        )
        for _ in range(deviation.ESCALATE_AFTER_TICKS):
            deviation.mark_tick(self.conn)
        later = _iso_after(deviation.ESCALATE_AFTER_MINUTES * 60 + 60)
        self.assertEqual(
            deviation.escalate_due(self.conn, self.org, self.mailbox, now=later), []
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) AS n FROM messages WHERE subject LIKE '[DEVIATION] escalate%'"
            ).fetchone()["n"],
            0,
        )

    def test_open_breakdown_separates_review_owed_from_fix_pending(self) -> None:
        message_id = self.enqueue(type="task")
        deviation.record(
            self.conn, self.org, self.mailbox,
            run_id="run_breakdown", message=self.message_row(message_id), agent="triage",
            result=Result(), findings=[deviation.Finding("D1", "e", "o")],
        )
        self.assertEqual(
            deviation.open_breakdown(self.conn),
            {"open": 1, "review_owed": 1, "fix_pending": 0},
        )
        # Verdict recorded but the row never closed: no longer review owed.
        self.conn.execute(
            "UPDATE deviations SET verdict = ? WHERE run_id = ?",
            ("Review: no defect", "run_breakdown"),
        )
        self.assertEqual(
            deviation.open_breakdown(self.conn),
            {"open": 1, "review_owed": 0, "fix_pending": 1},
        )
        self.assertEqual(deviation.open_count(self.conn), 1)


class IdleTickEscalationTests(OrgTestCase):
    """Urgent bump for an unclaimed review item on the first idle tick.

    The tick is the supervisor run-finalization boundary; the guardrail keeps
    the escalation from becoming a burst source (reviewer must be idle and the
    item still queued), and it never re-escalates the same run.
    """

    def setUp(self) -> None:
        super().setUp()
        from agentsctl.config import AgentConfig, Org

        self.org = Org(
            agents={
                "main": self.agent,
                "reviewer": AgentConfig(name="reviewer", role="Deviation reviewer"),
            },
            projects={},
            schedules=[],
            defaults={},
            source=self.home / "system" / "config" / "org.json",
        )

    def _queue_deviation(self, run_id: str):
        message_id = self.enqueue(type="task", subject=f"work {run_id}")
        message = self.message_row(message_id)
        deviation.record(
            self.conn,
            self.org,
            self.mailbox,
            run_id=run_id,
            message=message,
            agent="triage",
            result=Result(),
            findings=[deviation.Finding("D1", "expected", "observed")],
        )
        return self.conn.execute(
            "SELECT * FROM messages WHERE recipient = 'reviewer' ORDER BY created_at DESC, id DESC LIMIT 1"
        ).fetchone()

    def _three_items(self):
        items = [self._queue_deviation(run) for run in ("run_a", "run_b", "run_c")]
        for index, item in enumerate(items):
            self.conn.execute(
                "UPDATE messages SET created_at = ? WHERE id = ?",
                (f"2026-11-26T00:00:0{index}Z", item["id"]),
            )
        return items

    def _priority(self, message_id: str) -> int:
        return int(
            self.conn.execute(
                "SELECT priority FROM messages WHERE id = ?", (message_id,)
            ).fetchone()["priority"]
        )

    def _note(self, run_id: str) -> str:
        return self.conn.execute(
            "SELECT note FROM deviations WHERE run_id = ?", (run_id,)
        ).fetchone()["note"]

    def test_busy_reviewer_never_escalates(self) -> None:
        items = self._three_items()
        busy = self.enqueue(to="reviewer", type="task", subject="review in flight")
        self.conn.execute(
            "UPDATE messages SET state = 'running', claimed_at = ? WHERE id = ?",
            (db.iso(), busy),
        )
        self.assertEqual(deviation.escalate_idle(self.conn, self.org, self.mailbox), [])
        for item in items:
            self.assertEqual(self._priority(item["id"]), 2)
        self.assertEqual(self._note("run_a"), "")
        self.assertEqual(self._note("run_b"), "")

    def test_recorded_verdict_blocks_idle_escalation(self) -> None:
        items = self._three_items()
        # The reviewer recorded the verdict in shared memory without closing.
        deviation.memory.upsert(
            self.conn,
            scope="shared",
            owner="shared",
            key="deviation.run_a.verdict",
            value="Review: no defect",
        )
        self.assertEqual(
            deviation.escalate_idle(self.conn, self.org, self.mailbox), ["run_b"]
        )
        self.assertEqual(self._priority(items[0]["id"]), 2)
        self.assertEqual(self._priority(items[1]["id"]), 3)

    def test_first_idle_tick_escalates_head_once(self) -> None:
        items = self._three_items()
        self.assertEqual(
            deviation.escalate_idle(self.conn, self.org, self.mailbox), ["run_a"]
        )
        self.assertEqual(self._priority(items[0]["id"]), 3)
        self.assertEqual(self._priority(items[1]["id"]), 2)
        self.assertEqual(self._priority(items[2]["id"]), 2)
        note = self._note("run_a")
        self.assertIn("queue_position=1", note)
        self.assertIn("idle_ticks=1", note)

        # A later idle tick must not re-escalate the same run (or the next
        # item behind it): one urgent head is the whole point.
        self.assertEqual(deviation.escalate_idle(self.conn, self.org, self.mailbox), [])
        self.assertEqual(self._note("run_a"), note)
        self.assertEqual(self._priority(items[1]["id"]), 2)

    def test_queue_position_counts_other_reviewer_work(self) -> None:
        items = self._three_items()
        blocker = self.enqueue(to="reviewer", type="task", subject="claim me first")
        self.conn.execute(
            "UPDATE messages SET priority = 2, created_at = ? WHERE id = ?",
            ("2026-11-25T23:00:00Z", blocker),
        )
        deviation.escalate_idle(self.conn, self.org, self.mailbox)
        self.assertIn("queue_position=2", self._note("run_a"))
        self.assertEqual(self._priority(items[0]["id"]), 3)

    def test_escalation_skipped_when_review_item_is_done(self) -> None:
        # Regression: msg_17957115885585c88b6 was done NO DEFECT but escalated
        # anyway 16:55:26Z, shipping "unclaimed" for an adjudicated item.
        message_id = self.enqueue(type="task")
        deviation.record(
            self.conn, self.org, self.mailbox,
            run_id="run_stale_escape", message=self.message_row(message_id), agent="triage",
            result=Result(), findings=[deviation.Finding("D1", "e", "o")],
        )
        item = self.conn.execute(
            "SELECT * FROM messages WHERE subject = ?",
            (f"[DEVIATION] run_stale_escape {message_id}",),
        ).fetchone()
        self.conn.execute(
            "UPDATE messages SET state = 'done', claimed_at = ? WHERE id = ?",
            (_iso_after(1), item["id"]),
        )
        for _ in range(deviation.ESCALATE_AFTER_TICKS):
            deviation.mark_tick(self.conn)
        later = _iso_after(deviation.ESCALATE_AFTER_MINUTES * 60 + 60)
        self.assertEqual(
            deviation.escalate_due(self.conn, self.org, self.mailbox, now=later), []
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) AS n FROM messages WHERE subject LIKE '[DEVIATION] escalate%'"
            ).fetchone()["n"],
            0,
        )

    def test_d1_never_fires_when_agent_delegates_is_false(self) -> None:
        # Regression: dev_1795712126322fe04fa, evidence agent_delegates=False.
        message_id = self.enqueue(type="task", project="agents")
        row = self.message_row(message_id)
        result = Result(next_actions=[])
        findings = deviation.evaluate(
            result, row, agent=Agent(delegates=False), conn=self.conn
        )
        self.assertNotIn("D1", [item.trigger for item in findings])

    def test_no_defect_deviation_verdict_clears_d1(self) -> None:
        # A deviation review that closes a case with a verdict is the deliverable;
        # next_actions: [] is conforming (dev_1795712126322fe04fa).
        message_id = self.enqueue(type="task")
        deviation.record(
            self.conn, self.org, self.mailbox,
            run_id="run_verdict_case", message=self.message_row(message_id), agent="triage",
            result=Result(), findings=[deviation.Finding("D1", "e", "o")],
        )
        self.conn.execute(
            "UPDATE deviations SET state = 'closed', verdict = ? WHERE run_id = ?",
            ("NO DEFECT", "run_verdict_case"),
        )
        message_id2 = self.enqueue(type="task", project="agents")
        row = self.message_row(message_id2)
        result = Result(
            summary="Review of run_verdict_case: NO DEFECT, case closed.",
            next_actions=[],
        )
        findings = deviation.evaluate(result, row, agent=Agent(delegates=True), conn=self.conn)
        self.assertNotIn("D1", [item.trigger for item in findings])


if __name__ == "__main__":
    unittest.main()


class StatusListingTests(OrgTestCase):
    """``agentsctl status`` must list the ledger's open set, not the audit log."""

    def test_closed_deviation_drops_out_of_the_status_listing(self) -> None:
        message_id = self.enqueue(type="task")
        deviation.record(
            self.conn, self.org, self.mailbox,
            run_id="run_status_closed", message=self.message_row(message_id), agent="triage",
            result=Result(), findings=[deviation.Finding("D1", "e", "o")],
        )
        self.assertEqual(
            [item["run"] for item in deviation.recent(self.conn)], ["run_status_closed"]
        )
        deviation.close(self.conn, "run_status_closed", "NO DEFECT")
        # The append-only audit row survives closure; the listing must not.
        audits = self.conn.execute(
            "SELECT COUNT(*) AS n FROM audit WHERE action = 'run.deviation'"
        ).fetchone()["n"]
        self.assertGreater(audits, 0)
        self.assertEqual(deviation.recent(self.conn), [])
        self.assertEqual(deviation.list_open(self.conn), [])
        self.assertEqual(deviation.open_breakdown(self.conn)["open"], 0)

    def test_status_listing_length_matches_open_count(self) -> None:
        for index in range(3):
            message_id = self.enqueue(type="task")
            deviation.record(
                self.conn, self.org, self.mailbox,
                run_id=f"run_status_{index}", message=self.message_row(message_id), agent="triage",
                result=Result(), findings=[deviation.Finding("D1", "e", "o")],
            )
        open_count = deviation.open_breakdown(self.conn)["open"]
        listed = deviation.recent(self.conn, limit=open_count)
        self.assertEqual(len(listed), open_count)
        self.assertEqual({item["state"] for item in listed}, {deviation.OPEN_STATE})


class StoredVerdictOwnerTests(OrgTestCase):
    """A verdict key recorded by the reviewer itself still closes the case."""

    def test_verdict_key_written_by_reviewer_is_not_escalated(self) -> None:
        message_id = self.enqueue(type="task")
        deviation.record(
            self.conn, self.org, self.mailbox,
            run_id="run_verdict_owner", message=self.message_row(message_id), agent="triage",
            result=Result(), findings=[deviation.Finding("D1", "e", "o")],
        )
        # ``agentsctl memory write --scope shared`` records the caller as owner,
        # so the row is agent='reviewer', not agent='shared'.
        self.conn.execute(
            "INSERT INTO memories(id, scope, agent, key, value, confidence, created_at, updated_at)"
            " VALUES ('mem_verdict_owner', 'shared', 'reviewer', ?, 'NO DEFECT', 0.9, ?, ?)",
            (
                "deviation.run_verdict_owner.verdict",
                _iso_after(1),
                _iso_after(1),
            ),
        )
        for _ in range(deviation.ESCALATE_AFTER_TICKS):
            deviation.mark_tick(self.conn)
        later = _iso_after(deviation.ESCALATE_AFTER_MINUTES * 60 + 60)
        self.assertEqual(
            deviation.escalate_due(self.conn, self.org, self.mailbox, now=later), []
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) AS n FROM messages WHERE subject LIKE '[DEVIATION] escalate%'"
            ).fetchone()["n"],
            0,
        )
