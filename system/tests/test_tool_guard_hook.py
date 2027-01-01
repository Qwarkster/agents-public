"""SI-085: deny-with-reason ``tool.pre`` hooks and ``system/hooks/guard-tool.py``.

Run with:  python3 -m unittest system.tests.test_tool_guard_hook -v
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

SYSTEM = Path(__file__).resolve().parents[1]
ROOT = SYSTEM.parent
sys.path.insert(0, str(SYSTEM))

from agentsctl import db, hooks, inbox, runner, trace, untrusted, web  # noqa: E402
from agentsctl.config import Org, Settings  # noqa: E402
from agentsctl.models import Envelope  # noqa: E402

GUARD = ROOT / "system" / "hooks" / "guard-tool.py"


def _hook(tmp: Path, body: str) -> str:
    path = tmp / f"hook_{abs(hash(body))}.py"
    path.write_text(body, encoding="utf-8")
    return f"{sys.executable} {path}"


def _fire(tmp: Path, body: str, event: str = "tool.pre") -> list[dict]:
    run_trace = trace.RunTrace(tmp / "out", "run_test", "msg_test")
    runner_ = hooks.HookRunner({event: [_hook(tmp, body)]}, run_trace)
    return runner_.fire(event, {"tool": "shell", "arguments": {"command": "git status"}})


class ParseDenialTests(unittest.TestCase):
    def test_allow_is_not_a_denial(self) -> None:
        self.assertIsNone(hooks.parse_denial({"status": "ok", "stdout": ""}))
        self.assertIsNone(hooks.parse_denial({"status": "ok", "stdout": '{"deny": false}'}))

    def test_denial_carries_reason(self) -> None:
        denial = hooks.parse_denial(
            {"status": "ok", "stdout": '{"deny": true, "reason": "no commits here"}'}
        )
        self.assertEqual(denial["reason"], "no commits here")

    def test_error_status_or_unparsable_output_never_denies(self) -> None:
        self.assertIsNone(
            hooks.parse_denial({"status": "error", "exit_code": 2, "stdout": '{"deny": true}'})
        )
        self.assertIsNone(hooks.parse_denial({"status": "ok", "stdout": "not json"}))
        self.assertIsNone(hooks.parse_denial({"status": "timeout", "stdout": ""}))


class HookRunnerDenyTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def test_denying_hook_is_returned_by_first_denial(self) -> None:
        results = _fire(
            self.tmp,
            "import json,sys\njson.load(sys.stdin)\n"
            "print(json.dumps({'deny': True, 'reason': 'blocked by test'}))\n",
        )
        self.assertEqual(results[0]["status"], "ok")
        self.assertEqual(hooks.first_denial(results)["reason"], "blocked by test")

    def test_non_zero_exit_does_not_deny_and_does_not_raise(self) -> None:
        results = _fire(
            self.tmp,
            "import json,sys\njson.load(sys.stdin)\n"
            "print(json.dumps({'deny': True, 'reason': 'x'}))\nsys.exit(1)\n",
        )
        self.assertEqual(results[0]["status"], "error")
        self.assertIsNone(hooks.first_denial(results))

    def test_malformed_output_does_not_raise(self) -> None:
        results = _fire(self.tmp, "print('this is not json')\n")
        self.assertIsNone(hooks.first_denial(results))
        self.assertIn("this is not json", results[0]["stdout"])


class GuardToolTests(unittest.TestCase):
    """End-to-end runs of the shipped guard against the shipped config."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.org_root = Path(tmp.name) / "org"
        self.org_root.mkdir()

    def _run(self, event: dict, config: str | None = None) -> dict | None:
        env = dict(os.environ, AGENTS_ORG_ROOT=str(self.org_root))
        if config is not None:
            env["AGENTS_ORG_CONFIG"] = config
        proc = subprocess.run(
            [sys.executable, str(GUARD)],
            input=json.dumps(event),
            text=True,
            capture_output=True,
            env=env,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")
        return json.loads(proc.stdout) if proc.stdout.strip() else None

    def _shell(self, command: str, cwd: str | None = None, agent: str = "ops") -> dict:
        return {
            "event": "tool.pre",
            "tool": "shell",
            "agent": agent,
            "arguments": {"command": command},
            "cwd": cwd or str(self.org_root),
        }

    def test_allow_git_status_in_org_root(self) -> None:
        self.assertIsNone(self._run(self._shell("git status")))

    def test_allow_non_git_command(self) -> None:
        self.assertIsNone(self._run(self._shell("python3 -m unittest system.tests.test_hooks")))

    def test_deny_git_commit_checkout_switch_in_org_root(self) -> None:
        for subcommand in ("commit -am wip", "checkout main", "switch main"):
            with self.subTest(subcommand=subcommand):
                denial = self._run(self._shell(f"git {subcommand}"))
                self.assertTrue(denial["deny"])
                self.assertIn("org root", denial["reason"])

    def test_deny_git_commit_targeting_org_root_from_elsewhere(self) -> None:
        denial = self._run(
            self._shell(f"cd {self.org_root} && git commit -m wip", cwd="/tmp")
        )
        self.assertTrue(denial["deny"])
        denial = self._run(
            self._shell(f"git -C {self.org_root} commit -m wip", cwd="/tmp")
        )
        self.assertTrue(denial["deny"])

    def test_deny_git_commit_in_a_subdirectory_of_org_root(self) -> None:
        subdir = self.org_root / "system"
        subdir.mkdir()
        denial = self._run(self._shell("git commit -m wip", cwd=str(subdir)))
        self.assertTrue(denial["deny"])
        denial = self._run(self._shell("cd system && git commit -m wip"))
        self.assertTrue(denial["deny"])

    def test_deny_git_commit_behind_global_options(self) -> None:
        for command in (
            "git -c user.name=x commit -m wip",
            f"git --git-dir={self.org_root}/.git commit -m wip",
            f"git --work-tree {self.org_root} commit -m wip",
            "git --no-pager commit -m wip",
        ):
            with self.subTest(command=command):
                denial = self._run(self._shell(command))
                self.assertTrue(denial["deny"])

    def test_deny_gh_pr_merge_behind_global_options(self) -> None:
        denial = self._run(
            self._shell("gh --repo Qwarkster/agents pr merge 748 --squash", agent="ops")
        )
        self.assertTrue(denial["deny"])
        denial = self._run(self._shell("gh -R Qwarkster/agents pr merge 748", agent="ops"))
        self.assertTrue(denial["deny"])

    def test_allow_nested_checkout_inside_org_root(self) -> None:
        worktree = self.org_root / "agents" / "ops" / "worktrees" / "x"
        worktree.mkdir(parents=True)
        (worktree / ".git").write_text("gitdir: /tmp/elsewhere\n", encoding="utf-8")
        self.assertIsNone(self._run(self._shell("git commit -m wip", cwd=str(worktree))))
        self.assertIsNone(
            self._run(self._shell(f"git -C {worktree} commit -m wip"))
        )

    def test_allow_git_commit_in_a_worktree(self) -> None:
        worktree = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(worktree)]))
        self.assertIsNone(
            self._run(self._shell(f"cd {worktree} && git commit -m wip"))
        )
        self.assertIsNone(self._run(self._shell("git commit -m wip", cwd=str(worktree))))

    def test_deny_force_push_variants(self) -> None:
        for command in (
            "git push --force origin main",
            "git push -f origin main",
            "git push --force-with-lease origin agent/ops/x",
        ):
            with self.subTest(command=command):
                denial = self._run(self._shell(command))
                self.assertTrue(denial["deny"])
                self.assertIn("force-push", denial["reason"])

    def test_deny_force_push_with_separator_inside_quotes(self) -> None:
        """A ``&``/``;``/``|`` inside quotes is argument text, not a boundary."""
        for command in (
            'git push origin "a&b" --force',
            "git push origin 'a;b' -f",
            'git push origin "a|b" --force-with-lease',
            'git push origin "a&b"; git push --force',
        ):
            with self.subTest(command=command):
                denial = self._run(self._shell(command))
                self.assertTrue(denial["deny"], command)
                self.assertIn("force-push", denial["reason"])

    def test_allow_plain_push(self) -> None:
        self.assertIsNone(self._run(self._shell("git push origin agent/ops/x")))

    def test_deny_gh_pr_merge_for_non_lead(self) -> None:
        denial = self._run(self._shell("gh pr merge 12 --squash", agent="implementer"))
        self.assertTrue(denial["deny"])
        self.assertIn("implementer", denial["reason"])

    def test_allow_gh_pr_merge_for_lead(self) -> None:
        self.assertIsNone(self._run(self._shell("gh pr merge 12 --squash", agent="pm")))

    def test_padded_lead_agent_entry_still_allows_the_lead(self) -> None:
        # config.py strips lead_agents entries; the hook must strip them too.
        config = self.org_root / "padded.json"
        config.write_text(
            json.dumps({"tool_guards": {"lead_agents": [" main ", " pm "]}}),
            encoding="utf-8",
        )
        self.assertIsNone(
            self._run(self._shell("gh pr merge 12 --squash", agent="pm"), config=str(config))
        )

    def test_deny_gh_api_pull_merge_endpoint_for_non_lead(self) -> None:
        for command in (
            "gh api --method PUT repos/Qwarkster/agents/pulls/1080/merge",
            "gh api -X PUT repos/Qwarkster/agents/pulls/1080/merge -f merge_method=squash",
            "gh api repos/Qwarkster/agents/pulls/1080/merge?merge_method=squash -X PUT",
        ):
            with self.subTest(command=command):
                denial = self._run(self._shell(command, agent="ops"))
                self.assertTrue(denial["deny"], command)
                self.assertEqual(denial["rule"], "deny_pr_merge_non_lead")

    def test_deny_gh_api_graphql_merge_mutation_for_non_lead(self) -> None:
        command = (
            "gh api graphql -f query='mutation { mergePullRequest("
            "input:{pullRequestId:\"PR_x\"}) { pullRequest { number } } }'"
        )
        denial = self._run(self._shell(command, agent="ops"))
        self.assertTrue(denial["deny"])
        self.assertEqual(denial["rule"], "deny_pr_merge_non_lead")

    def test_deny_gh_api_graphql_merge_mutation_from_a_file(self) -> None:
        with tempfile.NamedTemporaryFile("w", suffix=".graphql", delete=False) as handle:
            handle.write(
                'mutation { mergePullRequest(input:{pullRequestId:"PR_x"})'
                " { pullRequest { number } } }"
            )
        self.addCleanup(os.unlink, handle.name)
        denial = self._run(
            self._shell(f"gh api graphql -f query=@{handle.name}", agent="ops")
        )
        self.assertTrue(denial["deny"])
        self.assertEqual(denial["rule"], "deny_pr_merge_non_lead")

    MERGE_MUTATION = (
        '{"query": "mutation { mergePullRequest(input:{pullRequestId:\\"PR_x\\"})'
        ' { pullRequest { number } } }"}'
    )
    READ_QUERY = '{"query": "query { repository(owner:\\"o\\", name:\\"r\\") { id } }"}'

    def _body_file(self, text: str, suffix: str = ".graphql") -> str:
        with tempfile.NamedTemporaryFile("w", suffix=suffix, delete=False) as handle:
            handle.write(text)
        self.addCleanup(os.unlink, handle.name)
        return handle.name

    def _assert_route_denies(self, command: str) -> None:
        denial = self._run(self._shell(command, agent="ops"))
        self.assertIsNotNone(denial, command)
        self.assertTrue(denial["deny"], command)
        self.assertEqual(denial["rule"], "deny_pr_merge_non_lead")
        self.assertIsNone(self._run(self._shell(command, agent="pm")), command)

    def test_deny_gh_api_graphql_merge_mutation_from_input_file(self) -> None:
        path = self._body_file(self.MERGE_MUTATION, suffix=".json")
        for command in (
            f"gh api graphql --input {path}",
            f"gh api graphql --input={path}",
        ):
            with self.subTest(command=command):
                self._assert_route_denies(command)

    def test_deny_gh_api_graphql_stdin_bodies(self) -> None:
        for command in (
            "gh api graphql --input -",
            "gh api graphql -f query=@-",
            "gh api graphql -F query=@-",
            "gh api graphql --input /dev/stdin",
            "gh api graphql -f query=@/dev/stdin",
            "gh api graphql --input /dev/fd/0",
        ):
            with self.subTest(command=command):
                self._assert_route_denies(command)

    def test_deny_gh_api_graphql_merge_mutation_behind_command_substitution(self) -> None:
        path = self._body_file(self.MERGE_MUTATION)
        for command in (
            f"gh api graphql -f query=$(cat {path})",
            f'gh api graphql -F query="$(cat {path})"',
            f"gh api graphql --input $(cat {path})",
            f"gh api graphql -f query=`cat {path}`",
        ):
            with self.subTest(command=command):
                self._assert_route_denies(command)

    def test_deny_gh_api_graphql_unreadable_body(self) -> None:
        for command in (
            "gh api graphql -f query=@/nonexistent/m.graphql",
            "gh api graphql -F query=@/nonexistent/m.graphql",
            "gh api graphql --input /nonexistent/m.json",
            "gh api graphql --field=query=@/nonexistent/m.graphql",
            "gh api graphql --field query=@/nonexistent/m.graphql",
        ):
            with self.subTest(command=command):
                self._assert_route_denies(command)

    def test_deny_gh_api_graphql_inline_field_file(self) -> None:
        path = self._body_file(self.MERGE_MUTATION)
        for command in (
            f"gh api graphql --field=query=@{path}",
            f"gh api graphql --raw-field=query=@{path}",
            f"gh api graphql -f=query=@{path}",
            f"gh api graphql --field query=@{path}",
        ):
            with self.subTest(command=command):
                self._assert_route_denies(command)

    def test_deny_gh_api_graphql_expansion_after_method_flag(self) -> None:
        path = self._body_file(self.MERGE_MUTATION)
        for command in (
            f"gh api -X POST graphql -f query=$(cat {path})",
            f'gh api -X POST graphql -F query="$(cat {path})"',
            f"gh api --method POST graphql -f query=`cat {path}`",
            "gh api -X POST graphql -f query=${MERGE_QUERY}",
        ):
            with self.subTest(command=command):
                self._assert_route_denies(command)

    def test_deny_gh_api_graphql_bare_variable_expansion(self) -> None:
        for command in (
            "Q='mutation { mergePullRequest(input:{pullRequestId:\"PR_x\"})"
            " { pullRequest { number } } }'; gh api -X POST graphql -f query=$Q",
            "gh api -X POST graphql -f query=$QUERY",
            "gh api -X POST graphql -F query=${QUERY:-read}",
            "gh api -X POST graphql --field query=$1",
            "gh api -X POST graphql -f query=$@",
            "gh api -X POST graphql -f query=$?",
            "gh api -X POST graphql -f query=\"$QUERY\"",
        ):
            with self.subTest(command=command):
                self._assert_route_denies(command)

    def test_allow_gh_api_graphql_reads_for_non_lead(self) -> None:
        path = self._body_file(self.READ_QUERY, suffix=".json")
        for command in (
            "gh api graphql -f query='query { viewer { login } }'",
            f"gh api graphql -f query=@{path}",
            f"gh api graphql --input {path}",
        ):
            with self.subTest(command=command):
                self.assertIsNone(self._run(self._shell(command, agent="ops")))

    def test_allow_gh_api_pull_reads(self) -> None:
        for command in (
            "gh api repos/Qwarkster/agents/pulls/1080",
            "gh api repos/Qwarkster/agents/pulls?state=open",
            "gh api repos/Qwarkster/agents/pulls/1080/reviews",
        ):
            with self.subTest(command=command):
                self.assertIsNone(self._run(self._shell(command, agent="ops")))

    def test_allow_gh_api_pull_merge_for_lead(self) -> None:
        self.assertIsNone(
            self._run(
                self._shell(
                    "gh api --method PUT repos/Qwarkster/agents/pulls/1080/merge",
                    agent="pm",
                )
            )
        )

    def test_deny_gh_pr_review_approve(self) -> None:
        denial = self._run(self._shell("gh pr review 12 --approve"))
        self.assertTrue(denial["deny"])
        self.assertIn("--comment --body-file", denial["reason"])
        self.assertIn("Verdict: approve <sha>", denial["reason"])
        self.assertIn("expected, not a blocker", denial["reason"])

    def test_deny_gh_pr_review_request_changes(self) -> None:
        denial = self._run(self._shell("gh pr review 12 --request-changes"))
        self.assertTrue(denial["deny"])
        self.assertIn("Verdict: request changes <sha>", denial["reason"])

    def test_deny_gh_pr_review_state_behind_global_options_and_short_flags(self) -> None:
        for command in (
            "gh --repo Qwarkster/agents pr review 12 --approve",
            "gh -R Qwarkster/agents pr review 12 --request-changes",
            "gh --hostname github.com pr review 12 -a",
            "gh pr review 12 -r --body-file /tmp/v.md",
        ):
            with self.subTest(command=command):
                denial = self._run(self._shell(command))
                self.assertTrue(denial["deny"])

    def test_allow_gh_pr_review_comment(self) -> None:
        for command in (
            "gh pr review 12 --comment --body-file /tmp/verdict.md",
            "gh pr review 12 -c --body-file /tmp/verdict.md",
            "gh pr review 12 --approve=false --comment --body-file /tmp/verdict.md",
        ):
            with self.subTest(command=command):
                self.assertIsNone(self._run(self._shell(command)))

    def test_allow_gh_pr_view(self) -> None:
        self.assertIsNone(self._run(self._shell("gh pr view 12")))

    def test_deny_pr_self_review_is_default_on_without_config(self) -> None:
        denial = self._run(self._shell("gh pr review 12 --approve"), config="/nope")
        self.assertTrue(denial["deny"])
        self.assertIn("--comment", denial["reason"])

    def test_deny_shell_writes_into_copilot_env(self) -> None:
        """2026-12-04: write(copilot.env) is a --deny-tool rule; shell redirects bypass it."""
        commands = (
            "echo AGENTS_COPILOT_BIN=/x >> copilot.env",
            "echo X >& copilot.env",
            "echo X >| copilot.env",
            "echo X 1>& copilot.env",
            "printf 'x=1\n' > copilot.env",
            "cat /tmp/env | tee -a copilot.env",
            "cp /tmp/env copilot.env",
            "mv /tmp/env copilot.env",
            "sed -i 's/1.0.119/1.0.120/' copilot.env",
            "sed -i.bak 's/1.0.119/1.0.120/' copilot.env",
            "perl -pi -e 's/1.0.119/1.0.120/' copilot.env",
            "perl -MList::Util -i -pe 's/1.0.119/1.0.120/' copilot.env",
            "mv copilot.env /tmp/copy",
            "dd if=/tmp/env of=copilot.env",
            "rm copilot.env",
        )
        for command in commands:
            with self.subTest(command=command):
                denial = self._run(self._shell(command))
                self.assertTrue(denial and denial.get("deny"), denial)
                self.assertIn("operator", denial["reason"])

    def test_allow_reads_of_copilot_env(self) -> None:
        config_path = self.org_root / "org_bash_read.json"
        config_path.write_text(
            json.dumps({"tool_guards": {"deny_bash_read": False}}), encoding="utf-8"
        )
        config = str(config_path)
        for command in (
            "cat copilot.env",
            "grep AGENTS_COPILOT_BIN copilot.env",
            "cat copilot.env > /tmp/copy",
            "cp copilot.env /tmp/copy",
            "cp -t /tmp copilot.env",
            "sed -n '31p' copilot.env",
            "perl -MList::Util -e 'print 1' copilot.env",
            "perl -MFile::Copy -e 'print 1' copilot.env",
            "perl -Ilib -e 'print 1' copilot.env",
            "cat copilot.env.example",
            "grep AGENTS_COPILOT_BIN notes/copilot.env.md",
        ):
            with self.subTest(command=command):
                self.assertIsNone(self._run(self._shell(command), config=config))

    def test_bad_stdin_and_missing_config_still_exit_zero(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(GUARD)],
            input="not json",
            text=True,
            capture_output=True,
            env=dict(os.environ, AGENTS_ORG_ROOT=str(self.org_root), AGENTS_ORG_CONFIG="/nope"),
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), "")


class SendOperatorGuardTests(unittest.TestCase):
    """SI-104: an agent shell cannot self-certify the human operator marker."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.org_root = self.tmp / "org"
        self.org_root.mkdir()

    def _run(self, event: dict, config: str | None = None) -> dict | None:
        env = dict(os.environ, AGENTS_ORG_ROOT=str(self.org_root))
        if config is not None:
            env["AGENTS_ORG_CONFIG"] = config
        proc = subprocess.run(
            [sys.executable, str(GUARD)],
            input=json.dumps(event),
            text=True,
            capture_output=True,
            env=env,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")
        return json.loads(proc.stdout) if proc.stdout.strip() else None

    def _shell(self, command: str, config: str | None = None) -> dict | None:
        return self._run(
            {
                "event": "tool.pre",
                "tool": "shell",
                "agent": "ops",
                "arguments": {"command": command},
                "cwd": str(self.org_root),
            },
            config=config,
        )

    def _assert_denied(self, denial: dict | None) -> None:
        self.assertIsNotNone(denial)
        self.assertTrue(denial["deny"])
        self.assertEqual(denial["rule"], "deny_send_operator")
        self.assertIn("deny_send_operator", denial["reason"])
        self.assertIn("human-only", denial["reason"])

    def test_shipped_config_enables_rule_by_default(self) -> None:
        config = json.loads((ROOT / "system" / "config" / "org.json").read_text(encoding="utf-8"))
        self.assertIs(config["tool_guards"]["deny_send_operator"], True)

    def test_deny_operator_and_from_human_forms(self) -> None:
        for command in (
            "./agentsctl send --from human --operator --to main --subject s --body b",
            "./agentsctl send --operator --to main --subject s --body b",
            "./agentsctl send --from human --to main --subject s --body b",
            "./agentsctl send --from=human --to main --subject s --body b",
            "./agentsctl send --oper --to main --subject s --body b",
            "./agentsctl --home /tmp send --from human --operator --to main --subject s --body b",
            "echo ready && ./agentsctl send --from human --operator --to main --subject s --body b",
            "./agentsctl send --to main --from HUMAN --operator --subject s --body b",
        ):
            with self.subTest(command=command):
                self._assert_denied(self._shell(command))

    def test_allow_agent_sender_and_other_commands(self) -> None:
        for command in (
            "./agentsctl send --from ops --to main --subject s --body b",
            "./agentsctl send --from main --to ops --subject s --body b",
            "./agentsctl outbox send --to a@b --subject s --body 'clean'",
            "git status",
        ):
            with self.subTest(command=command):
                self.assertIsNone(self._shell(command))

    def test_deny_defaults_on_without_the_key_and_can_be_disabled(self) -> None:
        command = "./agentsctl send --from human --operator --to main --subject s --body b"
        empty = self.tmp / "org-empty.json"
        empty.write_text(json.dumps({"tool_guards": {}}), encoding="utf-8")
        self._assert_denied(self._shell(command, config=str(empty)))
        off = self.tmp / "org-off.json"
        off.write_text(
            json.dumps({"tool_guards": {"deny_send_operator": False}}), encoding="utf-8"
        )
        self.assertIsNone(self._shell(command, config=str(off)))

    def test_non_shell_tool_event_is_not_denied(self) -> None:
        """The rule keys on an agent-driven shell, not on every caller."""
        denial = self._run(
            {
                "event": "tool.pre",
                "tool": "web",
                "agent": "ops",
                "arguments": {
                    "command": "./agentsctl send --from human --operator --to main"
                    " --subject s --body b"
                },
                "cwd": str(self.org_root),
            }
        )
        self.assertIsNone(denial)

    def test_panel_answer_endpoint_still_passes(self) -> None:
        """The panel stamps the operator marker in-process; the guard is shell-only."""
        home = self.tmp / "home"
        settings = Settings(home=home, file_env={}, env={})
        settings.ensure_dirs()
        config_path = settings.org_config_path
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(
            json.dumps(
                {
                    "agents": {"alpha": {"role": "Alpha role"}},
                    "projects": {},
                    "schedules": [],
                    "tool_guards": {"deny_send_operator": True},
                }
            ),
            encoding="utf-8",
        )
        org = Org.load(config_path)
        conn = db.connect(settings.db_path)
        db.init_db(conn)
        mailbox = inbox.Mailbox(settings.mail_dir)
        message_id = inbox.enqueue(
            conn,
            Envelope.from_dict(
                {
                    "to": "alpha",
                    "from": "ops",
                    "type": "task",
                    "subject": "which option?",
                    "body": "pick one",
                    "refs": {},
                }
            ),
            mailbox,
            list(org.agents),
        )
        conn.execute("UPDATE messages SET state = 'needs_input' WHERE id = ?", (message_id,))
        conn.commit()
        conn.close()
        handler = web.Handler.__new__(web.Handler)
        handler.settings = settings
        handler.org = org
        result = handler._answer(message_id, {"body": "use option B"})
        self.assertEqual(result["state"], "done")
        conn = db.connect(settings.db_path)
        answer = conn.execute(
            "SELECT * FROM messages WHERE id = ?", (result["answer_id"],)
        ).fetchone()
        conn.close()
        self.assertEqual(answer["sender"], "human")
        self.assertTrue(untrusted.is_operator(json.loads(answer["refs_json"] or "{}")))


class OutboundSecretGuardTests(unittest.TestCase):
    """SI-100: high-confidence secret shapes are denied on outbound writes."""

    GITHUB_TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    FINE_GRAINED = "github_pat_" + "11ABCDEFG0123456789_abcdefghijklmnop"
    OPENAI_KEY = "sk-" + "abcdefghijklmnopqrstuvwx"
    AWS_KEY = "AKIA" + "ABCDEFGHIJKLMNOP"
    PASSWORD_VALUE = "hunter2"

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.org_root = self.tmp / "org"
        self.org_root.mkdir()
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        self.git("config", "user.email", "ops@example.test")
        self.git("config", "user.name", "ops")

    # -- helpers ---------------------------------------------------------
    def git(self, *args: str) -> None:
        subprocess.run(
            ["git", "-C", str(self.repo), *args],
            check=True,
            capture_output=True,
            text=True,
        )

    def _write(self, name: str, text: str) -> Path:
        path = self.repo / name
        path.write_text(text, encoding="utf-8")
        return path

    def _run(
        self,
        event: dict,
        config: str | None = None,
        path_prefix: str | None = None,
    ) -> dict | None:
        env = dict(os.environ, AGENTS_ORG_ROOT=str(self.org_root))
        if config is not None:
            env["AGENTS_ORG_CONFIG"] = config
        if path_prefix is not None:
            env["PATH"] = path_prefix + os.pathsep + env.get("PATH", "")
        proc = subprocess.run(
            [sys.executable, str(GUARD)],
            input=json.dumps(event),
            text=True,
            capture_output=True,
            env=env,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout) if proc.stdout.strip() else None

    def _commit(self, message: str = "wip", config: str | None = None) -> dict | None:
        return self._run(
            {
                "event": "tool.pre",
                "tool": "shell",
                "agent": "ops",
                "arguments": {"command": f"git commit -m {message}"},
                "cwd": str(self.repo),
            },
            config=config,
        )

    def _shell(self, command: str, config: str | None = None) -> dict | None:
        return self._run(
            {
                "event": "tool.pre",
                "tool": "shell",
                "agent": "ops",
                "arguments": {"command": command},
                "cwd": str(self.tmp),
            },
            config=config,
        )

    def _assert_denied(self, denial: dict | None, klass: str, *secrets: str) -> None:
        self.assertIsNotNone(denial)
        self.assertTrue(denial["deny"])
        self.assertEqual(denial["rule"], "deny_outbound_secrets")
        self.assertIn(klass, denial["reason"])
        for secret in secrets:
            self.assertNotIn(secret, denial["reason"])
            self.assertNotIn(secret[:12], denial["reason"])

    # -- staged commit diff ---------------------------------------------
    def test_deny_github_token_in_staged_added_line(self) -> None:
        self._write("creds.txt", f"token = {self.GITHUB_TOKEN}\n")
        self.git("add", "creds.txt")
        denial = self._commit()
        self._assert_denied(
            denial, "staged commit diff carries a github token shape", self.GITHUB_TOKEN
        )

    def test_deny_password_assignment_in_added_line(self) -> None:
        self._write("env.sh", f"DB_PASS={self.PASSWORD_VALUE}\n")
        self.git("add", "env.sh")
        denial = self._commit()
        self._assert_denied(
            denial,
            "staged commit diff carries a password assignment shape",
            self.PASSWORD_VALUE,
        )

    def test_deny_other_token_shapes(self) -> None:
        for value, klass in (
            (self.FINE_GRAINED, "github fine-grained token shape"),
            (self.OPENAI_KEY, "openai api key shape"),
            (self.AWS_KEY, "aws access key shape"),
        ):
            with self.subTest(klass=klass):
                self.git("reset", "-q")
                self._write("keys.txt", f"key {value}\n")
                self.git("add", "keys.txt")
                self._assert_denied(self._commit(), klass, value)

    def test_allow_token_only_in_removed_line(self) -> None:
        self._write("creds.txt", f"token = {self.GITHUB_TOKEN}\n")
        self.git("add", "creds.txt")
        self.git("commit", "-qm", "seed creds")
        self._write("creds.txt", "token =\n")
        self.git("add", "creds.txt")
        self.assertIsNone(self._commit())

    def test_allow_token_in_unstaged_file(self) -> None:
        self._write("creds.txt", f"token = {self.GITHUB_TOKEN}\n")
        self._write("notes.txt", "clean change\n")
        self.git("add", "notes.txt")
        self.assertIsNone(self._commit())

    def test_commit_all_scans_the_worktree_diff(self) -> None:
        self._write("tracked.txt", "old\n")
        self.git("add", "tracked.txt")
        self.git("commit", "-qm", "seed")
        self._write("tracked.txt", f"DB_PASS={self.PASSWORD_VALUE}\n")
        self.assertIsNone(self._commit())
        denial = self._run(
            {
                "event": "tool.pre",
                "tool": "shell",
                "agent": "ops",
                "arguments": {"command": "git commit -am wip"},
                "cwd": str(self.repo),
            }
        )
        self._assert_denied(denial, "password assignment shape", self.PASSWORD_VALUE)

    def test_deny_commit_all_with_separator_inside_quoted_message(self) -> None:
        """``-m "fix a & b"`` must not split the segment before ``-a`` is seen."""
        self._write("tracked.txt", "old\n")
        self.git("add", "tracked.txt")
        self.git("commit", "-qm", "seed")
        self._write("tracked.txt", f"token = {self.GITHUB_TOKEN}\n")
        for separator in ("&", ";", "|"):
            with self.subTest(separator=separator):
                denial = self._run(
                    {
                        "event": "tool.pre",
                        "tool": "shell",
                        "agent": "ops",
                        "arguments": {
                            "command": f'git commit -a -m "fix a {separator} b"'
                        },
                        "cwd": str(self.repo),
                    }
                )
                self._assert_denied(
                    denial,
                    "staged commit diff carries a github token shape",
                    self.GITHUB_TOKEN,
                )

    def test_deny_commit_after_newline_keeps_the_cd(self) -> None:
        """A newline is sequential like ``;``: the ``cd`` carries to the next line."""
        leaky = self._make_repo("leaky-newline")
        clean = self._make_repo("clean-newline")
        (leaky / "creds.txt").write_text("clean\n", encoding="utf-8")
        for args in (("add", "creds.txt"), ("commit", "-qm", "seed creds")):
            subprocess.run(
                ["git", "-C", str(leaky), *args],
                check=True,
                capture_output=True,
                text=True,
            )
        (leaky / "creds.txt").write_text(
            f"token = {self.GITHUB_TOKEN}\n", encoding="utf-8"
        )
        denial = self._run(
            {
                "event": "tool.pre",
                "tool": "shell",
                "agent": "ops",
                "arguments": {"command": f"cd {leaky}\ngit commit -a -m x"},
                "cwd": str(clean),
            }
        )
        self._assert_denied(
            denial, "staged commit diff carries a github token shape", self.GITHUB_TOKEN
        )

    def test_allow_placeholder_password_documentation(self) -> None:
        self._write(
            "env.example",
            "AGENTS_SMTP_PASSWORD=replace-with-app-password\n"
            "PASS: 200 with status ok\n",
        )
        self.git("add", "env.example")
        self.assertIsNone(self._commit())

    def test_deny_password_that_only_contains_a_placeholder_word(self) -> None:
        """A placeholder word inside a real password must not exempt it."""
        for value in ("secretHunter2", "realsecret99", "hunter2secret"):
            with self.subTest(value=value):
                self.git("reset", "-q")
                self._write("env.sh", f"DB_PASS={value}\n")
                self.git("add", "env.sh")
                self._assert_denied(
                    self._commit(),
                    "staged commit diff carries a password assignment shape",
                    value,
                )

    def test_allow_whole_token_placeholder_password_values(self) -> None:
        self._write(
            "env.example",
            "AGENTS_SMTP_PASSWORD=replace-with-app-password\n"
            "DB_PASS=changeme\n"
            "DB_PASS=your-password-here\n"
            "DB_PASS=placeholder\n"
            "DB_PASS=<your-password>\n",
        )
        self.git("add", "env.example")
        self.assertIsNone(self._commit())

    # -- gh pr body ------------------------------------------------------
    def test_deny_gh_pr_create_inline_body(self) -> None:
        denial = self._shell(
            f"gh pr create --title x --body 'token {self.GITHUB_TOKEN}'"
        )
        self._assert_denied(
            denial, "pull request body carries a github token shape", self.GITHUB_TOKEN
        )

    def test_deny_gh_pr_edit_body_file(self) -> None:
        body = self.tmp / "body.md"
        body.write_text(f"see {self.OPENAI_KEY}\n", encoding="utf-8")
        denial = self._shell(f"gh pr edit 12 --body-file {body}")
        self._assert_denied(
            denial, "pull request body carries a openai api key shape", self.OPENAI_KEY
        )

    def test_deny_gh_pr_attached_body_file_flag(self) -> None:
        """pflag accepts ``-Fpath``; gh sends that body, so it must be scanned."""
        body = self.tmp / "attached.md"
        body.write_text(f"see {self.GITHUB_TOKEN}\n", encoding="utf-8")
        for command in (
            f"gh pr create --title x -F{body}",
            f"gh pr edit 12 -F={body}",
        ):
            with self.subTest(command=command):
                self._assert_denied(
                    self._shell(command),
                    "pull request body carries a github token shape",
                    self.GITHUB_TOKEN,
                )

    def test_deny_gh_pr_attached_inline_body_flag(self) -> None:
        """``-b<text>`` carries the body too; the attached text must be scanned."""
        denial = self._shell(f"gh pr create --title x -b{self.GITHUB_TOKEN}")
        self._assert_denied(
            denial, "pull request body carries a github token shape", self.GITHUB_TOKEN
        )

    def test_allow_clean_gh_pr_attached_body_flags(self) -> None:
        body = self.tmp / "clean-attached.md"
        body.write_text("what changed\n", encoding="utf-8")
        self.assertIsNone(self._shell(f"gh pr create --title x -F{body}"))
        self.assertIsNone(self._shell("gh pr create --title x -bwhat_changed"))

    # -- gh pr create --fill ---------------------------------------------
    def _make_repo(self, name: str) -> Path:
        path = self.tmp / name
        path.mkdir()
        for args in (
            ("init", "-q"),
            ("config", "user.email", "ops@example.test"),
            ("config", "user.name", "ops"),
        ):
            subprocess.run(
                ["git", "-C", str(path), *args],
                check=True,
                capture_output=True,
                text=True,
            )
        return path

    def _seed_repo(self, path: Path, message: str) -> None:
        """One commit behind ``origin/main`` and one commit carrying ``message``."""

        def git(*args: str) -> None:
            subprocess.run(
                ["git", "-C", str(path), *args],
                check=True,
                capture_output=True,
                text=True,
            )

        (path / "seed.txt").write_text("seed\n", encoding="utf-8")
        git("add", "seed.txt")
        git("commit", "-qm", "seed")
        git("update-ref", "refs/remotes/origin/main", "HEAD")
        (path / "change.txt").write_text("clean change\n", encoding="utf-8")
        git("add", "change.txt")
        git("commit", "-qm", message)

    def _seed_branch(self, message: str) -> None:
        """A repo with ``origin/main`` behind one commit carrying ``message``."""
        self._seed_repo(self.repo, message)

    def _pr_create(self, command: str) -> dict | None:
        return self._run(
            {
                "event": "tool.pre",
                "tool": "shell",
                "agent": "ops",
                "arguments": {"command": command},
                "cwd": str(self.repo),
            }
        )

    def test_deny_gh_pr_create_fill_commit_message(self) -> None:
        """--fill takes the PR body from commit messages, not the diff."""
        self._seed_branch(f"details carry {self.GITHUB_TOKEN}")
        for command in (
            "gh pr create --fill",
            "gh pr create --fill-verbose",
            "gh pr create --fill-first",
            "gh pr create -f",
            "gh pr create -fd",
        ):
            with self.subTest(command=command):
                self._assert_denied(
                    self._pr_create(command),
                    "pull request body (commit message) carries a github token shape",
                    self.GITHUB_TOKEN,
                )

    def test_allow_gh_pr_create_fill_clean_commit_messages(self) -> None:
        self._seed_branch("what changed")
        self.assertIsNone(self._pr_create("gh pr create --fill"))

    def test_deny_gh_pr_create_fill_scans_head_branch(self) -> None:
        """``--head`` can name a branch whose commits are not in the checkout."""
        self._seed_branch("what changed")
        self.git("checkout", "-qb", "leaky-head")
        self._write("extra.txt", "extra\n")
        self.git("add", "extra.txt")
        self.git("commit", "-qm", f"details carry {self.GITHUB_TOKEN}")
        self.git("checkout", "-q", "-")
        self._assert_denied(
            self._pr_create("gh pr create --fill --head leaky-head"),
            "pull request body (commit message) carries a github token shape",
            self.GITHUB_TOKEN,
        )

    def test_deny_gh_pr_create_fill_non_utf8_commit_message(self) -> None:
        """A non-UTF-8 message must still be scanned, not crash into an allow."""
        self._seed_branch("what changed")
        self._write("extra.txt", "extra\n")
        self.git("add", "extra.txt")
        message = self.tmp / "message.bin"
        message.write_bytes(b"bad \xff\xfe " + self.GITHUB_TOKEN.encode())
        self.git("commit", "-q", "-F", str(message))
        self._assert_denied(
            self._pr_create("gh pr create --fill"),
            "pull request body (commit message) carries a github token shape",
            self.GITHUB_TOKEN,
        )

    def test_deny_gh_pr_create_fill_with_unknown_head(self) -> None:
        self._seed_branch("what changed")
        self._assert_denied(
            self._pr_create("gh pr create --fill --head ghost:gone"),
            "could not be inspected",
        )

    def test_deny_gh_pr_create_fill_scans_the_cd_target_repo(self) -> None:
        """A clean cwd repo must not mask the repo the command cds into."""
        clean = self._make_repo("clean-repo")
        self._seed_repo(clean, "what changed")
        leaky = self._make_repo("leaky-repo")
        self._seed_repo(leaky, f"details carry {self.GITHUB_TOKEN}")
        denial = self._run(
            {
                "event": "tool.pre",
                "tool": "shell",
                "agent": "ops",
                "arguments": {"command": f"cd {leaky} && gh pr create --fill"},
                "cwd": str(clean),
            }
        )
        self._assert_denied(
            denial,
            "pull request body (commit message) carries a github token shape",
            self.GITHUB_TOKEN,
        )

    def test_deny_gh_pr_create_fill_shorthand_clusters(self) -> None:
        """pflag clusters a boolean with a value shorthand: ``-fHfeature`` is fill."""
        self._seed_branch("what changed")
        self.git("checkout", "-qb", "feature")
        self._write("extra.txt", "extra\n")
        self.git("add", "extra.txt")
        self.git("commit", "-qm", f"details carry {self.GITHUB_TOKEN}")
        self.git("checkout", "-q", "-")
        for command in (
            "gh pr create --fill -H feature",
            "gh pr create -fH feature",
            "gh pr create -fHfeature",
        ):
            with self.subTest(command=command):
                self._assert_denied(
                    self._pr_create(command),
                    "pull request body (commit message) carries a github token shape",
                    self.GITHUB_TOKEN,
                )

    def test_deny_gh_pr_create_fill_cluster_before_body_value(self) -> None:
        """``-fb <body>`` is fill plus a body; the commit scan must still run."""
        self._seed_branch(f"details carry {self.GITHUB_TOKEN}")
        self._assert_denied(
            self._pr_create("gh pr create -fb 'what changed'"),
            "pull request body (commit message) carries a github token shape",
            self.GITHUB_TOKEN,
        )

    def test_deny_gh_pr_create_cluster_body_value_only(self) -> None:
        """A clean commit range must not hide a secret in the ``-fb`` body."""
        self._seed_branch("what changed")
        self._assert_denied(
            self._pr_create(f"gh pr create -fb 'body x {self.GITHUB_TOKEN}'"),
            "pull request body carries a github token shape",
            self.GITHUB_TOKEN,
        )
        self.assertIsNone(self._pr_create("gh pr create -fb 'what changed'"))

    def test_deny_gh_pr_create_cluster_body_file(self) -> None:
        """``-dF``/``-fF`` are boolean plus ``-F``: the next token is the file."""
        self._seed_branch("what changed")
        body = self.tmp / "cluster-body.md"
        body.write_text(f"body {self.GITHUB_TOKEN}\n", encoding="utf-8")
        for cluster in ("-dF", "-fF"):
            with self.subTest(cluster=cluster):
                self._assert_denied(
                    self._pr_create(f"gh pr create {cluster} {body}"),
                    "pull request body carries a github token shape",
                    self.GITHUB_TOKEN,
                )
        clean_body = self.tmp / "cluster-body-clean.md"
        clean_body.write_text("what changed\n", encoding="utf-8")
        self.assertIsNone(self._pr_create(f"gh pr create -dF {clean_body}"))

    def test_deny_gh_pr_create_equals_cluster_body_value(self) -> None:
        """pflag's ``=`` form of a cluster still carries a body: ``-db=text``."""
        self._seed_branch("what changed")
        for token in (
            f"-db={self.GITHUB_TOKEN}",
            f"-fb={self.GITHUB_TOKEN}",
            "-wb='" + f"x {self.GITHUB_TOKEN}" + "'",
        ):
            with self.subTest(token=token):
                self._assert_denied(
                    self._pr_create(f"gh pr create {token}"),
                    "pull request body carries a github token shape",
                    self.GITHUB_TOKEN,
                )
        self.assertIsNone(self._pr_create("gh pr create -db=what_changed"))

    def test_deny_gh_pr_create_equals_cluster_body_file(self) -> None:
        """``-dF=file``/``-fF=file`` attach the file after the ``=``."""
        self._seed_branch("what changed")
        body = self.tmp / "equals-cluster-body.md"
        body.write_text(f"body {self.GITHUB_TOKEN}\n", encoding="utf-8")
        for cluster in ("-dF=", "-fF="):
            with self.subTest(cluster=cluster):
                self._assert_denied(
                    self._pr_create(f"gh pr create {cluster}{body}"),
                    "pull request body carries a github token shape",
                    self.GITHUB_TOKEN,
                )
        clean_body = self.tmp / "equals-cluster-clean.md"
        clean_body.write_text("what changed\n", encoding="utf-8")
        self.assertIsNone(self._pr_create(f"gh pr create -dF={clean_body}"))

    def test_deny_gh_pr_create_equals_cluster_fill_visible(self) -> None:
        """``-fb=...`` must still make ``--fill`` visible to the commit scan."""
        self._seed_branch(f"details carry {self.GITHUB_TOKEN}")
        self._assert_denied(
            self._pr_create("gh pr create -fb=what_changed"),
            "pull request body (commit message) carries a github token shape",
            self.GITHUB_TOKEN,
        )

    def test_deny_gh_pr_create_fill_across_pipe_or_background(self) -> None:
        """``cd clean | gh ...`` runs gh in the parent cwd, not the clean one."""
        clean = self._make_repo("clean-repo")
        self._seed_repo(clean, "what changed")
        self._seed_branch(f"details carry {self.GITHUB_TOKEN}")
        for separator in ("|", "&"):
            with self.subTest(separator=separator):
                denial = self._run(
                    {
                        "event": "tool.pre",
                        "tool": "shell",
                        "agent": "ops",
                        "arguments": {
                            "command": f"cd {clean} {separator} gh pr create --fill"
                        },
                        "cwd": str(self.repo),
                    }
                )
                self._assert_denied(
                    denial,
                    "pull request body (commit message) carries a github token shape",
                    self.GITHUB_TOKEN,
                )
        # A newline ends the command line in the same shell, so the ``cd``
        # carries: the clean repo's range is scanned and the secret is not in it.
        self.assertIsNone(
            self._run(
                {
                    "event": "tool.pre",
                    "tool": "shell",
                    "agent": "ops",
                    "arguments": {
                        "command": f"cd {clean}\ngh pr create --fill"
                    },
                    "cwd": str(self.repo),
                }
            )
        )

    def test_deny_body_file_across_pipe_or_background(self) -> None:
        """A ``cd`` before ``|``/``&`` does not change the body file's directory."""
        self._write("msg.md", f"token {self.GITHUB_TOKEN}\n")
        clean = self._make_repo("clean-cwd")
        (clean / "msg.md").write_text("clean\n", encoding="utf-8")

        def send(command: str) -> dict | None:
            return self._run(
                {
                    "event": "tool.pre",
                    "tool": "shell",
                    "agent": "ops",
                    "arguments": {"command": command},
                    "cwd": str(self.repo),
                }
            )

        tail = "./agentsctl outbox send --to a@b --subject s --body-file msg.md"
        for separator in ("|", "&"):
            with self.subTest(separator=separator):
                self._assert_denied(
                    send(f"cd {clean} {separator} {tail}"),
                    "outbound mail body carries a github token shape",
                    self.GITHUB_TOKEN,
                )
        # Sequential separators do carry the directory: the clean file allows.
        for separator in (";", "&&", "\n"):
            with self.subTest(separator=separator):
                self.assertIsNone(send(f"cd {clean} {separator} {tail}"))

    def test_deny_gh_pr_create_fill_bounded_by_one_deadline(self) -> None:
        """Slow git under the per-call cap must not push the hook past its timeout."""
        self._seed_branch("what changed")
        self.git("update-ref", "-d", "refs/remotes/origin/main")
        slow = self.tmp / "slow-bin"
        slow.mkdir()
        real_git = shutil.which("git")
        script = slow / "git"
        script.write_text(f'#!/bin/sh\nsleep 1\nexec "{real_git}" "$@"\n', "utf-8")
        script.chmod(0o755)
        started = time.monotonic()
        denial = self._run(
            {
                "event": "tool.pre",
                "tool": "shell",
                "agent": "ops",
                "arguments": {"command": "gh pr create --fill"},
                "cwd": str(self.repo),
            },
            path_prefix=str(slow),
        )
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, hooks.HOOK_TIMEOUT_SECONDS)
        self._assert_denied(denial, "could not be inspected")

    def test_deny_gh_pr_create_fill_segments_share_one_deadline(self) -> None:
        """Two ``--fill`` segments must share one budget, not spend it twice."""
        self._seed_branch("what changed")
        slow = self.tmp / "slow-bin"
        slow.mkdir()
        real_git = shutil.which("git")
        script = slow / "git"
        script.write_text(f'#!/bin/sh\nsleep 1\nexec "{real_git}" "$@"\n', "utf-8")
        script.chmod(0o755)
        started = time.monotonic()
        denial = self._run(
            {
                "event": "tool.pre",
                "tool": "shell",
                "agent": "ops",
                "arguments": {
                    "command": "gh pr create --fill && gh pr create --fill"
                },
                "cwd": str(self.repo),
            },
            path_prefix=str(slow),
        )
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, hooks.HOOK_TIMEOUT_SECONDS)
        self._assert_denied(denial, "could not be inspected")

    def test_allow_gh_pr_create_without_fill_ignores_commit_messages(self) -> None:
        self._seed_branch(f"details carry {self.GITHUB_TOKEN}")
        for command in (
            "gh pr create --title x --body 'what changed'",
            "gh pr create --title x -bwhat_changed",
        ):
            with self.subTest(command=command):
                self.assertIsNone(self._pr_create(command))

    def test_deny_gh_pr_create_fill_without_resolvable_base(self) -> None:
        """An unresolvable base must deny: the commit range was not scanned."""
        self.git("branch", "-m", "topic-only")
        self._write("change.txt", "clean change\n")
        self.git("add", "change.txt")
        self.git("commit", "-qm", "what changed")
        for command in (
            "gh pr create --fill",
            "gh pr create --fill --base no-such-branch",
        ):
            with self.subTest(command=command):
                self._assert_denied(self._pr_create(command), "could not be inspected")

    # -- outbox send -----------------------------------------------------
    def test_deny_outbox_send_inline_body(self) -> None:
        denial = self._shell(
            f"./agentsctl outbox send --to a@b --subject s --body 'x {self.AWS_KEY}'"
        )
        self._assert_denied(
            denial, "outbound mail body carries a aws access key shape", self.AWS_KEY
        )

    def test_deny_outbox_send_body_file(self) -> None:
        mail = self.tmp / "mail.md"
        mail.write_text(f"DB_PASS={self.PASSWORD_VALUE}\n", encoding="utf-8")
        denial = self._shell(
            f"./agentsctl outbox send --to a@b --subject s --body-file {mail}"
        )
        self._assert_denied(
            denial, "outbound mail body carries a password assignment shape",
            self.PASSWORD_VALUE,
        )

    def test_deny_outbox_send_abbreviated_body_file_flag(self) -> None:
        """argparse accepts an unambiguous prefix, so ``--body-f`` sends a file."""
        mail = self.tmp / "mail-abbrev.md"
        mail.write_text(f"DB_PASS={self.PASSWORD_VALUE}\n", encoding="utf-8")
        for flag in (
            f"--body-f {mail}",
            f"--body-fi {mail}",
            f"--body-fil {mail}",
            f"--body-f={mail}",
        ):
            with self.subTest(flag=flag):
                self._assert_denied(
                    self._shell(f"./agentsctl outbox send --to a@b --subject s {flag}"),
                    "outbound mail body carries a password assignment shape",
                    self.PASSWORD_VALUE,
                )

    def test_allow_clean_outbox_send_abbreviated_body_file_flag(self) -> None:
        mail = self.tmp / "mail-abbrev-clean.md"
        mail.write_text("what changed\n", encoding="utf-8")
        self.assertIsNone(
            self._shell(f"./agentsctl outbox send --to a@b --subject s --body-f {mail}")
        )

    def test_deny_outbox_send_behind_abbreviated_global_option(self) -> None:
        """``--hom`` is an accepted prefix of ``--home``; its value must be skipped."""
        denial = self._shell(
            f"./agentsctl --hom {self.tmp} outbox send --to a@b --subject s"
            f" --body 'x {self.AWS_KEY}'"
        )
        self._assert_denied(
            denial, "outbound mail body carries a aws access key shape", self.AWS_KEY
        )

    # -- uninspectable body files fail closed ----------------------------
    def test_deny_unreadable_body_file(self) -> None:
        missing = self.tmp / "missing.md"
        for command in (
            f"gh pr create --title x --body-file {missing}",
            f"gh pr edit 12 --body-file={missing}",
            f"./agentsctl outbox send --to a@b --subject s --body-file {missing}",
        ):
            with self.subTest(command=command):
                self._assert_denied(self._shell(command), "could not be inspected")

    def test_deny_stdin_or_non_regular_body_file(self) -> None:
        for command in (
            "gh pr create --title x --body-file -",
            "./agentsctl outbox send --to a@b --subject s --body-file=-",
            "gh pr create --title x --body-file /dev/stdin",
        ):
            with self.subTest(command=command):
                self._assert_denied(self._shell(command), "could not be inspected")

    def test_deny_binary_body_file(self) -> None:
        path = self.tmp / "body.bin"
        path.write_bytes(b"\xff\xfe\x00" + f"see {self.GITHUB_TOKEN}".encode())
        denial = self._shell(f"gh pr create --title x --body-file {path}")
        self._assert_denied(denial, "could not be inspected", self.GITHUB_TOKEN)

    def test_allow_readable_clean_body_file(self) -> None:
        path = self.tmp / "clean.md"
        path.write_text("what changed\n", encoding="utf-8")
        self.assertIsNone(self._shell(f"gh pr create --title x --body-file {path}"))

    def test_deny_oversized_body_file_fails_closed(self) -> None:
        """A body past the cap must be refused, not truncated and half-scanned."""
        path = self.tmp / "oversized.md"
        path.write_bytes(
            b"x" * 1_000_001 + f"\nDB_PASS={self.PASSWORD_VALUE}\n".encode()
        )
        denial = self._shell(f"gh pr create --title x --body-file {path}")
        self._assert_denied(denial, "could not be inspected", self.PASSWORD_VALUE)

    def test_deny_password_after_long_token_run_within_hook_timeout(self) -> None:
        """A quadratic name class blew the 5s hook timeout, which reads as ALLOW."""
        body = self.tmp / "long-token-run.md"
        body.write_text(
            "x" * 30000 + "\nDB_PASS=" + self.PASSWORD_VALUE + "\n", encoding="utf-8"
        )
        started = time.monotonic()
        denial = self._shell(f"gh pr create --title x --body-file {body}")
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, hooks.HOOK_TIMEOUT_SECONDS)
        self._assert_denied(
            denial,
            "pull request body carries a password assignment shape",
            self.PASSWORD_VALUE,
        )

    # -- allow + disable -------------------------------------------------
    def test_allow_clean_outbound_writes(self) -> None:
        self._write("notes.txt", "clean change\n")
        self.git("add", "notes.txt")
        self.assertIsNone(self._commit("clean: notes"))
        self.assertIsNone(self._shell("gh pr create --title x --body 'what changed'"))
        self.assertIsNone(
            self._shell("./agentsctl outbox send --to a@b --subject s --body 'all green'")
        )

    def test_rule_can_be_disabled_with_one_config_line(self) -> None:
        config = self.tmp / "org.json"
        config.write_text(
            json.dumps({"tool_guards": {"deny_outbound_secrets": False}}),
            encoding="utf-8",
        )
        self._write("creds.txt", f"token = {self.GITHUB_TOKEN}\n")
        self.git("add", "creds.txt")
        self.assertIsNone(self._commit(config=str(config)))
        self.assertIsNone(
            self._shell(
                f"gh pr create --title x --body 'token {self.GITHUB_TOKEN}'",
                config=str(config),
            )
        )

    def test_copilot_env_rule_can_be_disabled_with_one_config_line(self) -> None:
        """The shell tripwire must be off when the config turns it off."""
        command = "echo AGENTS_COPILOT_BIN=/x >> copilot.env"
        denial = self._shell(command)
        self.assertTrue(denial and denial["deny"], denial)
        config = self.tmp / "org-copilot-env.json"
        config.write_text(
            json.dumps({"tool_guards": {"deny_copilot_env_write": False}}),
            encoding="utf-8",
        )
        self.assertIsNone(self._shell(command, config=str(config)))


class RunnerWiringTests(unittest.TestCase):
    """A denying tool.pre hook becomes a tool error for the agent."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.run_trace = trace.RunTrace(self.tmp / "out", "run_wire", "msg_wire")
        self.hook_runner = hooks.HookRunner(
            {
                "tool.pre": [
                    _hook(
                        self.tmp,
                        "import json,sys\njson.load(sys.stdin)\n"
                        "print(json.dumps({'deny': True, 'reason': 'no merge for you'}))\n",
                    )
                ]
            },
            self.run_trace,
        )
        self.event = {
            "type": "tool.execution_start",
            "data": {"toolName": "shell", "toolCallId": "call_1", "arguments": {"command": "x"}},
        }

    def test_denial_reaches_agent_as_tool_error(self) -> None:
        with mock.patch.object(runner, "_queue_tool_denial", return_value=True) as queued:
            denial = runner._tool_pre_guard(
                self.hook_runner,
                self.event,
                {},
                None,
                cwd=str(self.tmp),
                db_path=self.tmp / "fake.sqlite",
                run_id="run_wire",
            )
        self.assertIsNotNone(denial)
        self.assertEqual(denial["reason"], "no merge for you")
        self.assertEqual(denial["tool"], "shell")
        self.assertEqual(denial["call_id"], "call_1")
        self.assertEqual(queued.call_args.args[2]["reason"], "no merge for you")
        text = runner._tool_denial_text(denial)
        self.assertIn("no merge for you", text)
        self.assertIn("do not retry", text)
        self.assertTrue(runner._tool_denied_event(denial)["data"]["success"] is False)

    def test_allowing_hook_returns_no_denial(self) -> None:
        runner_ = hooks.HookRunner({}, self.run_trace)
        self.assertIsNone(
            runner._tool_pre_guard(
                runner_, self.event, {}, None, cwd=str(self.tmp), db_path=None, run_id="r"
            )
        )

    def test_result_path_reaches_the_tool_pre_hook(self) -> None:
        seen = self.tmp / "seen.json"
        hook = _hook(
            self.tmp,
            "import json,sys\n"
            "event = json.load(sys.stdin)\n"
            f"open({str(seen)!r}, 'w', encoding='utf-8').write(json.dumps(event))\n"
            "print(json.dumps({'deny': True, 'reason': 'checkpoint path seen'}))\n",
        )
        hook_runner = hooks.HookRunner({"tool.pre": [hook]}, self.run_trace)
        result_path = self.tmp / "runtime" / "out" / "run_wire" / "result.json"
        denial = runner._tool_pre_guard(
            hook_runner,
            self.event,
            {},
            None,
            cwd=str(self.tmp),
            db_path=None,
            run_id="run_wire",
            result_path=result_path,
        )
        self.assertIsNotNone(denial)
        payload = json.loads(seen.read_text(encoding="utf-8"))
        self.assertEqual(payload["result_path"], str(result_path))


class BashReadGuardTests(unittest.TestCase):
    """SI-172: bash read-verb guard with view_range hint and escape."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.org_root = Path(tmp.name) / "org"
        self.org_root.mkdir()

    def _run(self, command: str, config: str | None = None) -> dict | None:
        env = dict(os.environ, AGENTS_ORG_ROOT=str(self.org_root))
        # Pin the baseline read cap: a host AGENTS_EXPANSION_PROFILE raises it to 16 KB.
        env.pop("AGENTS_EXPANSION_PROFILE", None)
        if config is not None:
            env["AGENTS_ORG_CONFIG"] = config
        proc = subprocess.run(
            [sys.executable, str(GUARD)],
            input=json.dumps(self._event(command)),
            text=True,
            capture_output=True,
            env=env,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")
        return json.loads(proc.stdout) if proc.stdout.strip() else None

    def _event(self, command: str, tool: str = "shell") -> dict:
        return {
            "event": "tool.pre",
            "tool": tool,
            "agent": "ops",
            "arguments": {"command": command},
            "cwd": str(self.org_root),
        }

    def test_guard_hits_counted(self) -> None:
        from agentsctl import metrics
        # guard_hits rides the denial rule; every tool.pre denial is grouped
        # under the stable rule id, so metrics denials show it.
        conn = __import__("sqlite3").connect(":memory:")
        conn.row_factory = __import__("sqlite3").Row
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
            "INSERT INTO runs (id, agent, status, started_at) VALUES"
            " ('r1', 'ops', 'completed', '2026-12-16T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO events (run_id, seq, ts, type, payload) VALUES"
            " ('r1', 1, '2026-12-16T00:00:01Z', 'tool.denied', ?)",
            (json.dumps({"rule": "deny_bash_read", "data": {"rule": "deny_bash_read"}}),),
        )
        counts = metrics.denial_counts(conn, "2026-12-16T00:00:00Z")
        self.assertGreaterEqual(counts["by_rule"].get("deny_bash_read", 0), 1)

    def test_sed_n_is_routed_when_cap_active(self) -> None:
        route = self._run("sed -n '1,400p' big")
        self.assertIsNotNone(route)
        assert route is not None
        self.assertFalse(route.get("deny"))
        self.assertEqual(route["rule"], "guard_routed")
        self.assertTrue(route["routed"])
        self.assertEqual(route["verb"], "sed -n")
        self.assertEqual(route["cap"], 4_000)

    def test_sed_n_is_denied_with_view_range_hint_when_cap_off(self) -> None:
        cfg = self.org_root / "org_cap_off.json"
        cfg.write_text(
            json.dumps(
                {"tool_guards": {"deny_bash_read": True, "read_cap_bytes": 0}}
            ),
            encoding="utf-8",
        )
        denial = self._run("sed -n '1,400p' big", str(cfg))
        self.assertIsNotNone(denial)
        assert denial is not None
        self.assertTrue(denial["deny"])
        self.assertEqual(denial["rule"], "deny_bash_read")
        self.assertIn("view", denial["reason"])
        self.assertIn("view_range", denial["reason"])
        self.assertIn("4000", denial["reason"])

    def test_guard_route_is_traced_without_tool_denied(self) -> None:
        wrapper = self.org_root / "guard_hook.py"
        wrapper.write_text(
            "import os, subprocess, sys\n"
            f"proc = subprocess.run([sys.executable, {str(GUARD)!r}],"
            " input=sys.stdin.read(), text=True, capture_output=True,"
            " env=dict(os.environ,"
            f" AGENTS_ORG_ROOT={str(self.org_root)!r}))\n"
            "sys.stdout.write(proc.stdout)\n"
            "sys.stderr.write(proc.stderr)\n"
            "sys.exit(proc.returncode)\n",
            encoding="utf-8",
        )
        run_trace = trace.RunTrace(self.org_root / "out", "run_route", "msg_route")
        hook_runner = hooks.HookRunner(
            {"tool.pre": [f"{sys.executable} {wrapper}"]}, run_trace
        )
        event = {
            "type": "tool.execution_start",
            "data": {
                "toolName": "shell",
                "toolCallId": "call_1",
                "arguments": {"command": "sed -n '1,400p' big"},
            },
        }
        routes: list[dict] = []
        denial = runner._tool_pre_guard(
            hook_runner,
            event,
            {},
            None,
            cwd=str(self.org_root),
            db_path=None,
            run_id="run_route",
            routed_out=routes,
        )
        self.assertIsNone(denial)
        self.assertEqual(len(routes), 1)
        self.assertEqual(routes[0]["rule"], "guard_routed")
        routed_event = runner._guard_routed_event(routes[0])
        run_trace.record(routed_event, 1)
        entries = trace.read_trace(self.org_root / "out", "run_route")
        routed = next(e for e in entries if e.get("step") == "guard.routed")
        self.assertEqual(routed["rule"], "guard_routed")
        self.assertEqual(routed["verb"], "sed -n")
        self.assertFalse(any(e.get("step") == "tool.denied" for e in entries))

    def test_sed_in_place_is_untouched(self) -> None:
        self.assertIsNone(self._run("sed -i 's/a/b/' file.py"))

    def test_non_read_command_is_untouched(self) -> None:
        for command in ("git status", "echo 'hello'", "python3 -m unittest system.tests.test_core"):
            with self.subTest(command=command):
                self.assertIsNone(self._run(command))

    def test_rule_can_be_disabled_and_escaped(self) -> None:
        cfg = self.org_root / "org_no_bash_read.json"
        cfg.write_text(
            json.dumps({"tool_guards": {"deny_bash_read": False}}), encoding="utf-8"
        )
        self.assertIsNone(self._run("sed -n '1p' f", str(cfg)))
        env = dict(os.environ, AGENTS_ALLOW_BASH_READ="1")
        proc = subprocess.run(
            [sys.executable, str(GUARD)],
            input=json.dumps(self._event("sed -n '1p' f")),
            text=True,
            capture_output=True,
            env=dict(env, AGENTS_ORG_ROOT=str(self.org_root)),
            timeout=30,
        )
        self.assertEqual(proc.stdout.strip(), "")


class ResultCheckpointTests(unittest.TestCase):
    """SI-197: the run's own result.json is a pre-created checkpoint."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.org_root = Path(tmp.name) / "org"
        self.org_root.mkdir()
        self.result_path = self.org_root / "runtime" / "out" / "run_1" / "result.json"
        self.result_path.parent.mkdir(parents=True)
        self.result_path.write_text('{"checkpoint": true}\n', encoding="utf-8")

    def _create(self, path: str, result_path: str | None = None) -> dict | None:
        event = {
            "event": "tool.pre",
            "tool": "create",
            "agent": "ops",
            "arguments": {"path": path, "file_text": "hello\n"},
            "cwd": str(self.org_root),
            "result_path": result_path or str(self.result_path),
        }
        env = dict(os.environ, AGENTS_ORG_ROOT=str(self.org_root))
        proc = subprocess.run(
            [sys.executable, str(GUARD)],
            input=json.dumps(event),
            text=True,
            capture_output=True,
            env=env,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")
        return json.loads(proc.stdout) if proc.stdout.strip() else None

    def test_prompt_names_result_json_as_existing_checkpoint_and_edit(self) -> None:
        from agentsctl import prompts
        from agentsctl.config import AgentConfig, Org, Settings

        home = self.org_root
        agent = AgentConfig(name="ops", role="Org infrastructure engineer")
        org = Org(
            agents={"ops": agent},
            projects={},
            schedules=[],
            defaults={},
            source=home / "org.json",
            prompt={},
        )
        prompt = prompts.build_prompt(
            agent=agent,
            project=None,
            message={
                "id": "msg_1",
                "root_id": "root_1",
                "reply_to": None,
                "sender": "main",
                "type": "task",
                "priority": 1,
                "subject": "s",
                "body": "b",
                "refs_json": "{}",
            },
            org=org,
            home=home,
            result_path=self.result_path,
            cwd=home,
            settings=Settings(home=home, file_env={}, env={}),
            meta={},
        )
        section = prompt[prompt.rindex("# Output path") :]
        self.assertIn("result.json", section)
        self.assertIn("already exists", section)
        self.assertIn("checkpoint", section)
        self.assertIn("`edit`", section)
        self.assertIn("not `create`", section)

    def test_create_on_own_result_json_records_one_clear_guidance_event(self) -> None:
        denial = self._create(str(self.result_path))
        self.assertIsNotNone(denial)
        assert denial is not None
        self.assertTrue(denial["deny"])
        self.assertEqual(denial["rule"], "deny_create_result_checkpoint")
        self.assertIn("result.json", denial["reason"])
        self.assertIn("checkpoint", denial["reason"])
        self.assertIn("edit", denial["reason"])
        event = runner._tool_denied_event(
            dict(denial, tool="create", call_id="call_1")
        )
        self.assertEqual(event["type"], "tool.denied")
        self.assertEqual(event["data"]["rule"], "deny_create_result_checkpoint")
        self.assertIn("checkpoint", event["data"]["reason"])

    def test_already_exists_excludes_result_json_create_denials(self) -> None:
        import sqlite3
        from datetime import datetime, timedelta, timezone
        from unittest import mock
        from agentsctl import metrics

        now = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)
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
            "CREATE TABLE audit (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT,"
            " actor TEXT, action TEXT, target TEXT, detail_json TEXT)"
        )
        started = db.iso(now - timedelta(minutes=30))
        conn.execute(
            "INSERT INTO runs (id, message_id, agent, project, status, started_at,"
            " ended_at, tokens_json, credits, error) VALUES"
            " ('run_1', 'msg_1', 'ops', 'demo', 'completed', ?, ?, '{}', 0, NULL)",
            (started, started),
        )
        for seq, (call_id, message) in enumerate(
            (
                ("ordinary", "Path already exists"),
                (
                    "checkpoint",
                    "Tool error: create was blocked before it ran (guard:"
                    " tool.pre). Reason: create targets '"
                    f"{self.result_path}', this run's own result.json; the"
                    " supervisor pre-created it as the result checkpoint and it"
                    " already exists. Write your final result with edit",
                ),
            ),
            start=1,
        ):
            conn.execute(
                "INSERT INTO events (run_id, seq, ts, type, payload) VALUES"
                " ('run_1', ?, ?, 'tool.execution_start', ?)",
                (seq, started, json.dumps({
                    "type": "tool.execution_start",
                    "data": {"toolName": "create", "toolCallId": call_id},
                })),
            )
            conn.execute(
                "INSERT INTO events (run_id, seq, ts, type, payload) VALUES"
                " ('run_1', ?, ?, 'tool.execution_complete', ?)",
                (seq + 10, started, json.dumps({
                    "type": "tool.execution_complete",
                    "data": {
                        "toolCallId": call_id,
                        "success": False,
                        "error": {"code": "failure", "message": message},
                    },
                })),
            )
        with mock.patch.object(db, "utcnow", return_value=now):
            failures = metrics.tool_failure_counts(
                conn, db.iso(now - timedelta(days=7))
            )
        self.assertEqual(failures["by_class"]["already_exists"], 1)
        self.assertEqual(failures["by_class"]["result_checkpoint"], 1)
        self.assertEqual(failures["tool_total"], 2)


class Round2TranscriptGuardTests(unittest.TestCase):
    """Round-2 transcript tooling fixes: bodies, gh api, force push, kill."""

    GITHUB_TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.org_root = self.tmp / "org"
        self.org_root.mkdir()

    def _run(self, event: dict) -> dict | None:
        env = dict(os.environ, AGENTS_ORG_ROOT=str(self.org_root))
        proc = subprocess.run(
            [sys.executable, str(GUARD)],
            input=json.dumps(event),
            text=True,
            capture_output=True,
            env=env,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")
        return json.loads(proc.stdout) if proc.stdout.strip() else None

    def _shell(self, command: str, agent: str = "ops") -> dict | None:
        return self._run(
            {
                "event": "tool.pre",
                "tool": "shell",
                "agent": agent,
                "arguments": {"command": command},
                "cwd": str(self.tmp),
            }
        )

    # WI-3b: heredoc/redirect body written and sent in the same command.
    def test_allow_heredoc_body_sent_in_same_command(self) -> None:
        body = self.tmp / "pr-body.md"
        command = (
            f"cat > {body} <<'EOF'\n"
            "clean body\n"
            "EOF\n"
            f"gh pr create --title x --body-file {body}"
        )
        self.assertIsNone(self._shell(command))

    def test_deny_secret_in_heredoc_body_sent_in_same_command(self) -> None:
        body = self.tmp / "pr-body.md"
        command = (
            f"cat > {body} <<'EOF'\n"
            f"token {self.GITHUB_TOKEN}\n"
            "EOF\n"
            f"gh pr create --title x --body-file {body}"
        )
        denial = self._shell(command)
        self.assertIsNotNone(denial)
        assert denial is not None
        self.assertEqual(denial["rule"], "deny_outbound_secrets")
        self.assertIn("github token shape", denial["reason"])
        self.assertNotIn(self.GITHUB_TOKEN, denial["reason"])

    def test_allow_stdin_heredoc_body_same_command(self) -> None:
        command = "gh pr create --title x --body-file - <<'EOF'\nclean\nEOF"
        self.assertIsNone(self._shell(command))

    def test_uninspectable_body_denial_names_path_and_tmpdir_fix(self) -> None:
        missing = self.tmp / "missing.md"
        denial = self._shell(f"gh pr create --title x --body-file {missing}")
        self.assertIsNotNone(denial)
        assert denial is not None
        reason = denial["reason"]
        self.assertIn(str(missing), reason)
        self.assertIn("absent or unreadable at pre-hook time", reason)
        self.assertIn("separate bash call", reason)
        self.assertIn("$TMPDIR (runtime/tmp), not /tmp", reason)

    # WI-3c: gh api merge false positives on uninspectable --input.
    def test_allow_non_merge_gh_api_patch_with_unreadable_input(self) -> None:
        missing = self.tmp / "body.json"
        self.assertIsNone(
            self._shell(
                f"gh api -X PATCH repos/Qwarkster/agents/pulls/1825 --input {missing}"
            )
        )

    def test_allow_branch_protection_put_with_unreadable_input(self) -> None:
        missing = self.tmp / "protection.json"
        self.assertIsNone(
            self._shell(
                "gh api --method PUT repos/Qwarkster/agents/branches/main/protection"
                f" --input {missing}"
            )
        )

    def test_deny_merge_endpoint_with_unreadable_input_names_endpoint(self) -> None:
        missing = self.tmp / "merge.json"
        denial = self._shell(
            "gh api --method PUT repos/Qwarkster/agents/pulls/1080/merge"
            f" --input {missing}"
        )
        self.assertIsNotNone(denial)
        assert denial is not None
        self.assertEqual(denial["rule"], "deny_pr_merge_non_lead")
        self.assertIn("/pulls/1080/merge", denial["reason"])

    def test_deny_graphql_merge_with_unreadable_input_names_endpoint(self) -> None:
        missing = self.tmp / "merge.graphql"
        denial = self._shell(f"gh api graphql --input {missing}")
        self.assertIsNotNone(denial)
        assert denial is not None
        self.assertEqual(denial["rule"], "deny_pr_merge_non_lead")
        self.assertIn("graphql", denial["reason"])

    def test_allow_graphql_read_query_from_input_file(self) -> None:
        path = self.tmp / "read.json"
        path.write_text('{"query": "query { viewer { login } }"}', encoding="utf-8")
        self.assertIsNone(self._shell(f"gh api graphql --input {path}"))

    # WI-3d: force-push policy alignment.
    def test_deny_leading_plus_refspec_names_memory_key_and_workaround(self) -> None:
        denial = self._shell(
            "git push origin +HEAD:refs/heads/agent/ops/transcript-tooling-round2-guard"
        )
        self.assertIsNotNone(denial)
        assert denial is not None
        self.assertEqual(denial["rule"], "deny_force_push")
        reason = denial["reason"]
        self.assertIn("force-push", reason)
        self.assertIn("org.force-push-forbidden-use-merge-commit", reason)
        self.assertIn("git merge origin/main", reason)
        self.assertIn("merge commit", reason)

    def test_allow_plain_push_and_deny_force_with_lease(self) -> None:
        self.assertIsNone(self._shell("git push origin HEAD"))
        denial = self._shell("git push --force-with-lease origin agent/ops/x")
        self.assertIsNotNone(denial)
        assert denial is not None
        self.assertEqual(denial["rule"], "deny_force_push")

    # WI-3e: kill of same-script pid variable / pidfile.
    def test_allow_kill_of_job_pid_variable_in_same_script(self) -> None:
        self.assertIsNone(
            self._shell("server & pid=$!; curl -s localhost; kill $pid")
        )

    def test_allow_kill_of_pidfile_variable_and_cat(self) -> None:
        self.assertIsNone(self._shell("pid=$(cat /tmp/srv.pid); kill \"$pid\""))
        self.assertIsNone(self._shell("kill $(cat /tmp/srv.pid)"))

    def test_deny_unknown_kill_variable_with_improved_hint(self) -> None:
        denial = self._shell("kill $UNKNOWN_PID")
        self.assertIsNotNone(denial)
        assert denial is not None
        self.assertEqual(denial["rule"], "deny_kill_non_numeric_pid")
        reason = denial["reason"]
        self.assertIn("numeric PID", reason)
        self.assertIn("separate call", reason)
        self.assertIn("pidfile", reason)


if __name__ == "__main__":
    unittest.main()
