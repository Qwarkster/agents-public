"""Requested reports and plain/host tasks must not be steered into the PR flow.

Human directive (msg_1796603607712e5886b, 2026-12-06): a requested report is
produced BY the agents system, not a change TO it. PR #1155 came from a
``type: task`` request whose subject was "Research + sign-off plan: ...", so a
message type alone cannot decide the landing path. ``prompts.classify_request``
keeps the repo/worktree/PR guidance for real repository work and withholds it
for report-shaped requests, which get the artifact/outbox/journal path instead.

Human directive (msg_179678993525693af9b, 2026-12-08): not every task is a PR.
Plain tasks and terminal/host work (service restart, logs, disk, process
checks) are standalone: they land through the journal/outbox/artifact/result
and must never see worktree or PR instructions either.

The conditional block lives in the volatile tail so the cacheable prefix stays
message-independent (SI-052).

Offline: no network, no model call.

Run with:
    python3 -m unittest system.tests.test_prompt_repo_work -v
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentsctl import prompts  # noqa: E402
from agentsctl.config import AgentConfig, Org, Settings  # noqa: E402

NO_PR_RULE = (
    "Repository work is a change the request asks for in a repo. A request to "
    "produce information - a report, brief, analysis, answer, PDF or artifact - "
    "is not repository work: deliver it through ./agentsctl artifact add/deliver, "
    "./agentsctl outbox send, the run journal, or result.artifacts. Never create "
    "a private worktree, commit, branch or PR for it. docs/reports/ in the agents "
    "repo holds only reports documenting changes to the agents system itself."
)
# Human directive of 2026-12-08: not every task is a PR. Plain and
# terminal/host-only requests get a neutral block that neither creates a
# worktree nor asks for a pull request.
STANDALONE_MARKER = "# Repository work (standalone)"
REPO_MARKER = "# Repository work\n\nThis request is repository work"
WORKTREE_INSTRUCTION = "./agentsctl worktree private --agent ops --task"
PR_INSTRUCTION = "open a pull request with `gh`"


class PromptRepoWorkTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="prompt-repo-work-"))
        self.home = self.root / "home"
        self.home.mkdir()
        self.agent = AgentConfig(name="ops", role="Org infrastructure engineer")
        self.settings = Settings(home=self.home, env={})

    def message(self, **overrides) -> dict:
        payload = {
            "id": "msg_repo_work",
            "root_id": "root_repo_work",
            "reply_to": None,
            "sender": "main@example.com",
            "type": "task",
            "priority": 1,
            "subject": "do a thing",
            "body": "details",
            "refs_json": "{}",
        }
        payload.update(overrides)
        return payload

    def build(self, message: dict, meta: dict | None = None) -> str:
        return prompts.build_prompt(
            agent=self.agent,
            project=None,
            message=message,
            org=Org(
                agents={self.agent.name: self.agent},
                projects={},
                schedules=[],
                defaults={},
                source=self.home / "system" / "config" / "org.json",
                prompt={},
            ),
            home=self.home,
            result_path=self.home / "runtime" / "out" / "run_x" / "result.json",
            cwd=self.home,
            settings=self.settings,
            meta=meta,
        )

    def test_report_type_gets_no_pr_rule_and_no_worktree_instruction(self) -> None:
        prompt = self.build(
            self.message(
                type="report",
                subject="Weekly report",
                body="Summarise the week. Commit nothing.",
            )
        )

        self.assertIn(NO_PR_RULE, prompt)
        self.assertNotIn(WORKTREE_INSTRUCTION, prompt)
        self.assertNotIn(PR_INSTRUCTION, prompt)
        self.assertIn("# Repository work (not applicable)", prompt)
        # The no-PR path still cites a durable deliverable.
        self.assertIn("result.artifacts", prompt)
        self.assertIn("outbox message id", prompt)
        self.assertIn("agents/<agent>/memory/journal/YYYY-MM-DD.md", prompt)

    def test_task_shaped_research_request_is_treated_as_produced(self) -> None:
        # The pre-fix case: type: task, so only the classifier can catch it.
        message = self.message(
            subject=(
                "Research + sign-off plan: Minecraft multilevel labyrinth world "
                "generator"
            ),
            body=(
                "Research the options and produce a report with a PDF artifact. "
                "Land the findings for the requester."
            ),
        )
        self.assertEqual(prompts.REQUEST_PRODUCED, prompts.classify_request(message))

        prompt = self.build(message)
        self.assertIn(NO_PR_RULE, prompt)
        self.assertNotIn(WORKTREE_INSTRUCTION, prompt)
        self.assertNotIn(PR_INSTRUCTION, prompt)

    def test_repo_change_task_keeps_worktree_and_pr_guidance(self) -> None:
        message = self.message(
            subject="Fix the checkout guard regression",
            body="Implement the fix, add a test, run the scoped suite.",
        )
        self.assertEqual(prompts.REQUEST_REPO, prompts.classify_request(message))

        prompt = self.build(message)
        self.assertIn(WORKTREE_INSTRUCTION, prompt)
        self.assertIn(PR_INSTRUCTION, prompt)
        self.assertIn("Run the narrowest relevant tests", prompt)
        self.assertNotIn(NO_PR_RULE, prompt)

    def test_repo_verb_outranks_an_incidental_report_word(self) -> None:
        message = self.message(
            subject="Fix the report generator", body="Patch the exporter and add a test."
        )
        self.assertEqual(prompts.REQUEST_REPO, prompts.classify_request(message))
        prompt = self.build(message)
        self.assertIn(WORKTREE_INSTRUCTION, prompt)
        self.assertNotIn(NO_PR_RULE, prompt)

    def test_repo_artifact_change_keeps_repo_guidance(self) -> None:
        # A "report" noun naming a repo artifact must not turn a code request
        # into a request for a document (regression test for #1158's matcher).
        for subject in (
            "Add a report page to the panel",
            "Update the status report page",
            "Add the queue report endpoint",
        ):
            with self.subTest(subject=subject):
                message = self.message(subject=subject, body="Wire it into the panel.")
                self.assertEqual(
                    prompts.REQUEST_REPO, prompts.classify_request(message)
                )
                prompt = self.build(message)
                self.assertIn(WORKTREE_INSTRUCTION, prompt)
                self.assertIn(PR_INSTRUCTION, prompt)
                self.assertNotIn(NO_PR_RULE, prompt)

    def test_report_topics_without_a_repo_artifact_stay_produced(self) -> None:
        for subject in (
            "Explain the report page",
            "Update the report on the API",
            "Create a weekly report",
        ):
            with self.subTest(subject=subject):
                message = self.message(subject=subject, body="Send it back to me.")
                self.assertEqual(
                    prompts.REQUEST_PRODUCED, prompts.classify_request(message)
                )
                prompt = self.build(message)
                self.assertIn(NO_PR_RULE, prompt)
                self.assertNotIn(WORKTREE_INSTRUCTION, prompt)

    def test_information_message_types_are_produced(self) -> None:
        for kind in ("report", "answer", "question", "artifact"):
            with self.subTest(type=kind):
                message = self.message(type=kind, subject="status", body="Hello.")
                self.assertEqual(prompts.REQUEST_PRODUCED, prompts.classify_request(message))

    def test_plain_task_is_standalone_without_repo_instructions(self) -> None:
        message = self.message(subject="hello", body="the body text")
        self.assertEqual(
            prompts.REQUEST_STANDALONE, prompts.classify_request(message)
        )
        prompt = self.build(message)
        self.assertIn(STANDALONE_MARKER, prompt)
        self.assertNotIn(REPO_MARKER, prompt)
        self.assertNotIn(WORKTREE_INSTRUCTION, prompt)
        self.assertNotIn(PR_INSTRUCTION, prompt)
        self.assertNotIn(NO_PR_RULE, prompt)

    def test_host_and_terminal_tasks_are_standalone(self) -> None:
        for subject in (
            "Restart agentsctl.service",
            "Restart the agentsctl service unit",
            "Check disk usage on the host",
            "Tail the logs for the supervisor",
            "systemctl status agentsctl",
            "ps aux | grep agentsctl",
        ):
            with self.subTest(subject=subject):
                message = self.message(subject=subject, body="Do it on the host.")
                self.assertEqual(
                    prompts.REQUEST_STANDALONE, prompts.classify_request(message)
                )
                prompt = self.build(message)
                self.assertIn(STANDALONE_MARKER, prompt)
                self.assertNotIn(WORKTREE_INSTRUCTION, prompt)
                self.assertNotIn(PR_INSTRUCTION, prompt)

    def test_infra_change_without_a_host_action_stays_repo(self) -> None:
        # "systemd"/"service unit" are still repo work when the request is not
        # a terminal action on the host.
        message = self.message(
            subject="Add a systemd service unit for the scheduler",
            body="Wire it into the deploy config.",
        )
        self.assertEqual(prompts.REQUEST_REPO, prompts.classify_request(message))
        prompt = self.build(message)
        self.assertIn(WORKTREE_INSTRUCTION, prompt)
        self.assertIn(PR_INSTRUCTION, prompt)

    def test_conditional_block_stays_below_the_cache_breakpoint(self) -> None:
        report_prompt = self.build(self.message(type="report", subject="Weekly report"))
        repo_prompt = self.build(
            self.message(subject="Fix the guard", body="Implement the fix.")
        )
        standalone_prompt = self.build(self.message(subject="hello", body="details"))

        head, sep, tail = report_prompt.partition(prompts.CACHE_BREAKPOINT)
        self.assertTrue(sep)
        self.assertNotIn("# Repository work (not applicable)", head)
        self.assertNotIn(REPO_MARKER, head)
        self.assertNotIn(STANDALONE_MARKER, head)
        self.assertIn("# Repository work (not applicable)", tail)

        # Message-dependent guidance must never disturb the cacheable prefix.
        self.assertEqual(
            report_prompt.split(prompts.CACHE_BREAKPOINT)[0],
            repo_prompt.split(prompts.CACHE_BREAKPOINT)[0],
        )
        self.assertEqual(
            repo_prompt.split(prompts.CACHE_BREAKPOINT)[0],
            standalone_prompt.split(prompts.CACHE_BREAKPOINT)[0],
        )

    def test_meta_records_the_request_kind(self) -> None:
        meta: dict = {}
        self.build(self.message(type="report", subject="Weekly report"), meta=meta)
        self.assertEqual(prompts.REQUEST_PRODUCED, meta["request_kind"])
        self.assertGreater(meta["repo_work_block_bytes"], 0)

        standalone_meta: dict = {}
        self.build(self.message(subject="hello", body="details"), meta=standalone_meta)
        self.assertEqual(prompts.REQUEST_STANDALONE, standalone_meta["request_kind"])
        self.assertGreater(standalone_meta["repo_work_block_bytes"], 0)

    def test_every_request_kind_states_the_done_verify_requirement(self) -> None:
        prompts_by_kind = {
            "produced": self.build(
                self.message(type="report", subject="Weekly report")
            ),
            "standalone": self.build(self.message(subject="hello", body="details")),
            "repo": self.build(
                self.message(subject="Fix the guard", body="Implement the fix.")
            ),
        }
        for kind, prompt in prompts_by_kind.items():
            with self.subTest(kind=kind):
                self.assertIn("REQUIRED on every `done` result", prompt)
                self.assertIn("including the org root checkout", prompt)
                self.assertNotIn("Non-repo work does not need it", prompt)
                self.assertIn(
                    "any run inside a git checkout (including\nthe org root) counts as repo work",
                    prompt,
                )
                self.assertIn(prompts.OUTPUT_PATH_FINISH_NOTE, prompt)


if __name__ == "__main__":
    unittest.main()


if __name__ == "__main__":
    unittest.main()
