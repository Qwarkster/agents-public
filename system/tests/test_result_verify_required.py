"""SI-127: a repo-work ``done`` result must carry a runnable verify command.

Run with:  python3 -m unittest system.tests.test_result_verify_required -v
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import io
import json
import subprocess
import tempfile
import threading
import time
import sys
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agentsctl import acceptance, cli, db, inbox, metrics, result_guard, runner, verify_nudge, worktree as worktree_store  # noqa: E402
from agentsctl.config import Org, ProjectConfig  # noqa: E402
from agentsctl.models import Envelope  # noqa: E402
from test_core import OrgTestCase  # noqa: E402

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "done-result-verify.json"


def done_result(**overrides) -> dict:
    payload = {
        "status": "done",
        "summary": "shipped the thing",
        "artifacts": [],
        "questions": [],
        "next_actions": [],
        "memories": [],
    }
    payload.update(overrides)
    return payload


class VerifyPolicyTests(unittest.TestCase):
    def _org(self, policy) -> Org:
        tmp = self._tmp = Path(self._tmpdir().name)
        path = tmp / "system" / "config" / "org.json"
        path.parent.mkdir(parents=True)
        data = {"agents": {"main": {"role": "x"}}, "projects": {}, "schedules": []}
        if policy is not None:
            data["policies"] = {"result_verify": policy}
        path.write_text(json.dumps(data), encoding="utf-8")
        return Org.load(path)

    def _tmpdir(self):
        import tempfile

        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        return holder

    def test_default_is_advisory(self) -> None:
        policy = result_guard.verify_policy(self._org(None))
        self.assertTrue(policy["enabled"])
        self.assertEqual(policy["mode"], "advisory")

    def test_explicit_enforce(self) -> None:
        policy = result_guard.verify_policy(self._org({"mode": "enforce"}))
        self.assertEqual(policy["mode"], "enforce")

    def test_enforce_after_flips_on_the_date(self) -> None:
        org = self._org({"enforce_after": "2026-12-19"})
        self.assertEqual(
            result_guard.verify_policy(org, today=date(2026, 12, 12))["mode"], "advisory"
        )
        self.assertEqual(
            result_guard.verify_policy(org, today=date(2026, 12, 19))["mode"], "enforce"
        )

    def test_disabled_turns_the_requirement_off(self) -> None:
        policy = result_guard.verify_policy(self._org({"enabled": False}))
        self.assertFalse(policy["enabled"])

    def test_verify_command_accepts_string_and_object(self) -> None:
        self.assertEqual(result_guard.verify_command({"verify": "pytest -q"}), "pytest -q")
        self.assertEqual(
            result_guard.verify_command({"verify": {"command": "make test"}}), "make test"
        )
        self.assertIsNone(result_guard.verify_command({"verify": "  "}))
        self.assertIsNone(result_guard.verify_command({}))


class VerifyRequiredTests(unittest.TestCase):
    def test_repo_done_without_verify_is_an_error_only_when_enforced(self) -> None:
        self.assertEqual(
            result_guard.verify_required_errors(
                done_result(), repo_work=True, enforce=True
            ),
            [result_guard.VERIFY_ERROR],
        )
        self.assertEqual(
            result_guard.verify_required_errors(
                done_result(), repo_work=True, enforce=False
            ),
            [],
        )
        self.assertEqual(
            result_guard.verify_required_errors(
                done_result(), repo_work=False, enforce=True
            ),
            [],
        )

    def test_non_done_status_and_supplied_verify_are_untouched(self) -> None:
        self.assertEqual(
            result_guard.verify_required_errors(
                done_result(status="needs_input"), repo_work=True, enforce=True
            ),
            [],
        )
        self.assertEqual(
            result_guard.verify_required_errors(
                done_result(verify="pytest -q"), repo_work=True, enforce=True
            ),
            [],
        )

    def test_advisory_is_warn_only(self) -> None:
        policy = {"enabled": True, "mode": "advisory"}
        self.assertEqual(
            result_guard.verify_advisories(done_result(), repo_work=True, policy=policy),
            [result_guard.VERIFY_ADVISORY],
        )
        self.assertEqual(
            result_guard.verify_advisories(
                done_result(), repo_work=True, policy={"enabled": True, "mode": "enforce"}
            ),
            [],
        )
        self.assertEqual(
            result_guard.verify_advisories(
                done_result(), repo_work=False, policy=policy
            ),
            [],
        )

    def test_fixture_done_result_passes_enforced_repo_work(self) -> None:
        data = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.assertEqual(
            result_guard.verify_required_errors(
                data, repo_work=True, enforce=True
            ),
            [],
        )
        self.assertEqual(
            result_guard.verify_command(data), 'python3 -c "import sys; sys.exit(0)"'
        )
        # In advisory mode a result without the key is recorded, not rejected.
        without = dict(data)
        without.pop("verify")
        self.assertEqual(
            result_guard.verify_advisories(
                without, repo_work=True, policy={"enabled": True, "mode": "advisory"}
            ),
            [result_guard.VERIFY_ADVISORY],
        )


class VerifyShellTests(unittest.TestCase):
    @unittest.skipUnless(acceptance.shell_path(), "bash is not installed")
    def test_process_substitution_runs_under_bash(self) -> None:
        outcome = acceptance.run("diff <(printf 'a\\n') <(printf 'a\\n')", Path.cwd())
        self.assertEqual(outcome["exit_code"], 0, outcome["output_tail"])


class _RunHarness(OrgTestCase):
    def setUp(self) -> None:
        super().setUp()
        self._init_repo()

    def _init_repo(self) -> None:
        subprocess.run(
            ["git", "init", "-q"], cwd=self.home, check=True, capture_output=True
        )

    def _write_org(self, policy) -> None:
        path = self.home / "system" / "config" / "org.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {"agents": {"main": {"role": "x"}}, "projects": {}, "schedules": []}
        if policy is not None:
            data["policies"] = {"result_verify": policy}
        path.write_text(json.dumps(data), encoding="utf-8")

    def _run(
        self,
        attempts,
        *,
        overrides=None,
        worktree=None,
        on_execute=None,
        message_id=None,
        claim_seconds=600,
    ):
        if message_id is None:
            message_id = self.enqueue(**(overrides or {}))
            if worktree is not None:
                self.conn.execute(
                    "UPDATE messages SET worktree = ? WHERE id = ?",
                    (str(worktree), message_id),
                )
                self.conn.commit()
        inbox.claim(self.conn, "main", claim_seconds)
        message = self.message_row(message_id)
        prompts: list[str] = []

        def fake_execute(**kwargs):
            prompts.append(kwargs["prompt"])
            payload = attempts[min(len(prompts) - 1, len(attempts) - 1)]
            if on_execute is not None:
                on_execute(kwargs, len(prompts))
            kwargs["usage_path"].write_text("{}", encoding="utf-8")
            kwargs["transcript_path"].write_text("", encoding="utf-8")
            kwargs["log_path"].write_text("", encoding="utf-8")
            kwargs["result_path"].write_text(json.dumps(payload), encoding="utf-8")
            return runner.ExecResult(
                exit_code=0, last_text="", usage={}, timed_out=False, error=None
            )

        with mock.patch.object(runner, "_execute_job", side_effect=fake_execute), mock.patch.object(
            runner, "_journal"
        ), mock.patch.object(runner, "_persist_memories"), mock.patch.object(
            runner, "_enqueue_actions"
        ), mock.patch.object(
            runner, "_queue_email"
        ), mock.patch.object(
            runner, "preflight_cli_binary", return_value="/bin/true"
        ):
            outcome = runner.run_message(
                conn=self.conn,
                settings=self.settings,
                org=self.org,
                message=message,
                mailbox=self.mailbox,
            )
        run = self.conn.execute(
            "SELECT * FROM runs WHERE id = ?", (outcome.run_id,)
        ).fetchone()
        audits = [
            row["action"]
            for row in self.conn.execute(
                "SELECT action FROM audit WHERE target = ? ORDER BY id", (outcome.run_id,)
            )
        ]
        return outcome, run, audits, prompts, self.message_row(message_id)


class RepoWorkVerifyTests(_RunHarness):
    def test_missing_verify_is_rejected_once_with_a_repair_prompt(self) -> None:
        self._write_org({"mode": "enforce"})
        outcome, run, audits, prompts, _ = self._run(
            [done_result(), done_result()]
        )
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(len(prompts), 2)
        self.assertIn(result_guard.VERIFY_ERROR, prompts[1])
        self.assertIn("run.result_guard", audits)
        self.assertIn("run.result_rejected", audits)
        self.assertIn("result.json rejected after 1 repair attempt", run["error"])

    def test_repair_adds_verify_and_the_command_runs_in_the_worktree(self) -> None:
        self._write_org({"mode": "enforce"})
        command = (
            "python3 -c \"import pathlib; "
            "pathlib.Path('verify-ran').write_text('ok')\""
        )
        outcome, run, audits, prompts, _ = self._run(
            [done_result(), done_result(verify=command)]
        )
        self.assertEqual(outcome.status, "done")
        self.assertEqual(len(prompts), 2)
        self.assertIn("run.verify", audits)
        self.assertTrue((self.home / "verify-ran").is_file())
        stored = json.loads(run["result_json"])
        self.assertEqual(stored["verify"], command)
        self.assertEqual(stored["verify_result"]["exit_code"], 0)

    def test_nonzero_verify_exit_is_recorded_and_fails_the_done(self) -> None:
        self._write_org({"mode": "enforce"})
        command = 'python3 -c "import sys; sys.exit(3)"'
        outcome, run, audits, _prompts, _ = self._run(
            [done_result(verify=command)]
        )
        self.assertEqual(outcome.status, "failed")
        self.assertIn("run.verify", audits)
        stored = json.loads(run["result_json"])
        self.assertEqual(stored["verify_result"]["exit_code"], 3)
        self.assertIn("verify command failed (exit 3)", stored["summary"])
        row = self.conn.execute(
            "SELECT detail_json FROM audit WHERE target = ? AND action = 'run.verify'",
            (outcome.run_id,),
        ).fetchone()
        detail = json.loads(row["detail_json"])
        self.assertEqual(detail["exit_code"], 3)

    def test_failed_verify_gets_one_feedback_turn_and_reruns_fixed_command(self) -> None:
        self._write_org({"mode": "enforce"})
        bad_command = (
            "python3 -c \"import pathlib, sys; "
            "pathlib.Path('verify-order').open('a').write('bad\\n'); "
            "print('BAD OUTPUT'); sys.exit(1)\""
        )
        fixed_command = (
            "python3 -c \"import pathlib; "
            "pathlib.Path('verify-order').open('a').write('good\\n')\""
        )
        outcome, run, audits, prompts, _ = self._run(
            [done_result(verify=bad_command), done_result(verify=fixed_command)]
        )
        self.assertEqual(outcome.status, "done")
        self.assertEqual(len(prompts), 2)
        feedback_prompt = prompts[1]
        self.assertIn("verify command for this run failed", feedback_prompt)
        self.assertIn(bad_command, feedback_prompt)
        self.assertIn("exit code: 1", feedback_prompt)
        self.assertIn("BAD OUTPUT", feedback_prompt)
        self.assertIn("sanitized environment", feedback_prompt)
        self.assertIn("AGENTS_CONCISE", feedback_prompt)
        self.assertIn("--json", feedback_prompt)
        self.assertEqual(
            (self.home / "verify-order").read_text(encoding="utf-8"),
            "bad\ngood\n",
        )
        stored = json.loads(run["result_json"])
        self.assertEqual(stored["verify"], fixed_command)
        self.assertEqual(
            stored["verify_result"],
            {
                "command": fixed_command,
                "exit_code": 0,
                "attempts": 2,
                "first_exit_code": 1,
                "duration_ms": stored["verify_result"]["duration_ms"],
                "timed_out": False,
            },
        )
        self.assertNotIn("verify command failed", stored["summary"])
        rows = self.conn.execute(
            "SELECT detail_json FROM audit WHERE target = ? AND action = 'run.verify'"
            " ORDER BY id",
            (outcome.run_id,),
        ).fetchall()
        self.assertEqual(len(rows), 2)
        first = json.loads(rows[0]["detail_json"])
        second = json.loads(rows[1]["detail_json"])
        self.assertEqual((first["attempts"], first["exit_code"]), (1, 1))
        self.assertNotIn("first_exit_code", first)
        self.assertEqual(
            (second["attempts"], second["first_exit_code"], second["exit_code"]),
            (2, 1, 0),
        )
        self.assertEqual(second["command"], fixed_command)

    def test_second_verify_failure_keeps_the_run_failed(self) -> None:
        self._write_org({"mode": "enforce"})
        first_command = (
            "python3 -c \"import pathlib, sys; "
            "pathlib.Path('verify-order').open('a').write('first\\n'); "
            "print('FIRST OUTPUT'); sys.exit(1)\""
        )
        second_command = (
            "python3 -c \"import pathlib, sys; "
            "pathlib.Path('verify-order').open('a').write('second\\n'); "
            "print('SECOND OUTPUT'); sys.exit(2)\""
        )
        outcome, run, audits, prompts, _ = self._run(
            [done_result(verify=first_command), done_result(verify=second_command)]
        )
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(len(prompts), 2)
        self.assertIn("FIRST OUTPUT", prompts[1])
        self.assertEqual(
            (self.home / "verify-order").read_text(encoding="utf-8"),
            "first\nsecond\n",
        )
        stored = json.loads(run["result_json"])
        self.assertEqual(stored["status"], "failed")
        self.assertEqual(stored["verify_result"]["attempts"], 2)
        self.assertEqual(stored["verify_result"]["first_exit_code"], 1)
        self.assertEqual(stored["verify_result"]["exit_code"], 2)
        self.assertEqual(stored["verify_result"]["command"], second_command)
        self.assertIn(
            f"verify command failed (exit 2): {second_command}", stored["summary"]
        )
        rows = self.conn.execute(
            "SELECT detail_json FROM audit WHERE target = ? AND action = 'run.verify'"
            " ORDER BY id",
            (outcome.run_id,),
        ).fetchall()
        self.assertEqual(len(rows), 2)
        second = json.loads(rows[1]["detail_json"])
        self.assertEqual(second["attempts"], 2)
        self.assertEqual(second["first_exit_code"], 1)
        self.assertEqual(second["exit_code"], 2)

    @unittest.skipUnless(acceptance.shell_path(), "bash is not installed")
    def test_verify_longer_than_lease_ends_done_not_reaped(self) -> None:
        self._write_org({"mode": "enforce"})
        self.settings.env["AGENTS_LEASE_SECONDS"] = "2"
        self.settings.env["AGENTS_HEARTBEAT_SECONDS"] = "1"
        command = "python3 -c \"import time; time.sleep(4)\""
        reaped: list[dict] = []

        def tick_during_verify() -> None:
            time.sleep(3.2)
            reaper_conn = runner.db.connect(self.settings.db_path)
            try:
                reaped.extend(
                    inbox.reap_expired(
                        reaper_conn, now=None, lease_seconds=2
                    )
                )
            finally:
                reaper_conn.close()

        ticker = threading.Thread(target=tick_during_verify, daemon=True)
        ticker.start()
        outcome, run, audits, _prompts, row = self._run(
            [done_result(verify=command)], claim_seconds=2
        )
        ticker.join(timeout=5)
        self.assertEqual(reaped, [])
        self.assertEqual(outcome.status, "done")
        self.assertEqual(outcome.message_state, "done")
        self.assertEqual(row["state"], "done")
        self.assertEqual(row["attempts"], 1)
        self.assertIn("run.verify", audits)

    def test_passing_verify_skips_feedback_and_keeps_attempts_one(self) -> None:
        self._write_org({"mode": "enforce"})
        command = "python3 -c \"import pathlib; pathlib.Path('verify-ran').write_text('ok')\""
        outcome, run, audits, prompts, _ = self._run([done_result(verify=command)])
        self.assertEqual(outcome.status, "done")
        self.assertEqual(len(prompts), 1)
        self.assertNotIn("sanitized environment", prompts[0])
        stored = json.loads(run["result_json"])
        self.assertEqual(stored["verify_result"]["attempts"], 1)
        self.assertEqual(stored["verify_result"]["exit_code"], 0)
        self.assertNotIn("first_exit_code", stored["verify_result"])
        rows = self.conn.execute(
            "SELECT detail_json FROM audit WHERE target = ? AND action = 'run.verify'",
            (outcome.run_id,),
        ).fetchall()
        self.assertEqual(len(rows), 1)

    def test_disabled_verify_policy_skips_feedback(self) -> None:
        self._write_org({"enabled": False, "mode": "enforce"})
        command = 'python3 -c "import sys; sys.exit(1)"'
        outcome, run, audits, prompts, _ = self._run([done_result(verify=command)])
        self.assertEqual(outcome.status, "done")
        self.assertEqual(len(prompts), 1)
        self.assertNotIn("run.verify", audits)
        self.assertNotIn("verify_result", json.loads(run["result_json"]))

    @unittest.skipUnless(acceptance.shell_path(), "bash is not installed")
    def test_process_substitution_verify_is_a_done(self) -> None:
        # SI-127 regression: /bin/sh (dash) rejects <(...) with exit 2.
        self._write_org({"mode": "enforce"})
        command = "diff <(printf 'a\\n') <(printf 'a\\n')"
        with mock.patch.object(runner, "preflight_cli_binary", return_value="/bin/true"):
            outcome, run, audits, prompts, _ = self._run(
                [done_result(verify=command)]
            )
        self.assertEqual(outcome.status, "done")
        self.assertEqual(len(prompts), 1)
        self.assertIn("run.verify", audits)
        stored = json.loads(run["result_json"])
        self.assertEqual(stored["verify_result"]["exit_code"], 0)

    def test_advisory_records_missing_verify_without_rejecting(self) -> None:
        self._write_org({"mode": "advisory"})
        outcome, run, audits, prompts, _ = self._run([done_result()])
        self.assertEqual(outcome.status, "done")
        self.assertEqual(len(prompts), 1)
        self.assertIn("run.result_lint", audits)
        self.assertNotIn("run.result_rejected", audits)
        self.assertIn(
            result_guard.VERIFY_ADVISORY, json.loads(run["result_json"])["summary"]
        )


class UntaggedVerifyCwdTests(_RunHarness):
    def _with_project(self, slug="upstream-app", repo="example-org/UpstreamApp", path=None):
        self.org = dataclasses.replace(
            self.org,
            projects={slug: ProjectConfig(slug=slug, repo=repo, path=path)},
        )

    def test_untagged_explicit_verify_cwd_runs_there(self) -> None:
        self._write_org({"mode": "enforce"})
        checkout = self.home / "checkout"
        checkout.mkdir()
        command = (
            "python3 -c \"import pathlib; "
            "pathlib.Path('verify-ran').write_text('ok')\""
        )
        outcome, run, audits, prompts, _ = self._run(
            [done_result(verify={"command": command, "cwd": str(checkout)})]
        )
        self.assertEqual(outcome.status, "done")
        self.assertIn("run.verify", audits)
        self.assertTrue((checkout / "verify-ran").is_file())
        self.assertFalse((self.home / "verify-ran").exists())

    def test_untagged_message_worktree_record_is_used_for_verify(self) -> None:
        self._write_org({"mode": "enforce"})
        declared = self.home / "declared-worktree"
        declared.mkdir()
        command = (
            "python3 -c \"import pathlib; "
            "pathlib.Path('verify-ran').write_text('ok')\""
        )
        outcome, run, audits, prompts, _ = self._run(
            [done_result(verify=command)], worktree=declared
        )
        self.assertEqual(outcome.status, "done")
        self.assertTrue((declared / "verify-ran").is_file())
        self.assertFalse((self.home / "verify-ran").exists())

    def test_tagged_project_repo_without_checkout_fails_before_agent(self) -> None:
        self._write_org({"mode": "enforce"})
        self._with_project(path=str(self.home / "missing-checkout"))
        outcome, run, audits, prompts, _ = self._run(
            [done_result(verify="true")],
            overrides={
                "body": "Fix example-org/UpstreamApp#212 in UpstreamApp",
                "project": "upstream-app",
            },
        )
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(prompts, [])
        self.assertIn("has no checkout or worktree", run["error"])

    def test_dispatch_guard_tags_unambiguous_project_repo(self) -> None:
        self._write_org(None)
        self._with_project()
        message_id = inbox.enqueue(
            self.conn,
            Envelope.from_dict(
                {
                    "to": "main",
                    "from": "human",
                    "type": "task",
                    "subject": "Fix P1 in UpstreamApp",
                    "body": "Work in example-org/UpstreamApp on #212",
                }
            ),
            self.mailbox,
            ["main"],
            org=self.org,
        )
        row = self.message_row(message_id)
        self.assertEqual(row["project"], "upstream-app")

    def test_dispatch_guard_leaves_unrelated_task_untagged(self) -> None:
        self._write_org(None)
        self._with_project()
        message_id = inbox.enqueue(
            self.conn,
            Envelope.from_dict(
                {
                    "to": "main",
                    "from": "human",
                    "type": "task",
                    "subject": "Review the backlog",
                    "body": "No repository named",
                }
            ),
            self.mailbox,
            ["main"],
            org=self.org,
        )
        self.assertIsNone(self.message_row(message_id)["project"])


class PrivateWorktreeVerifyTests(_RunHarness):
    def _private(self, task: str, agent: str = "main") -> Path:
        path = self.home / "agents" / agent / "worktrees" / task
        (path / "system" / "tests").mkdir(parents=True)
        (path / "system" / "tests" / "test_new_file.py").write_text("")
        return path

    def test_recorded_private_worktree_runs_cwd_less_verify(self) -> None:
        self._write_org({"mode": "enforce"})
        task = "si-181-compact-per-tool-class"
        private = self._private(task)
        command = (
            "test -f system/tests/test_new_file.py && "\
            "python3 -c \"import pathlib; "\
            "pathlib.Path('verify-ran').write_text('ok')\""
        )

        def record(_kwargs, attempt):
            if attempt == 1:
                self.assertIsNotNone(
                    worktree_store.record_active_run(
                        self.conn, "main", private, f"agent/main/{task}"
                    )
                )

        outcome, run, audits, _prompts, _message = self._run(
            [done_result(verify=command)], on_execute=record
        )
        self.assertEqual(outcome.status, "done")
        self.assertIn("run.verify", audits)
        self.assertTrue((private / "verify-ran").is_file())
        self.assertFalse((self.home / "verify-ran").exists())
        stored = json.loads(run["result_json"])
        self.assertEqual(stored["verify_result"]["exit_code"], 0)

    def test_retried_message_keeps_the_recorded_private_worktree(self) -> None:
        self._write_org({"mode": "enforce"})
        task = "si-174-path-budget"
        private = self._private(task)
        command = (
            "test -f system/tests/test_new_file.py && "\
            "python3 -c \"import pathlib; "\
            "pathlib.Path('verify-ran').write_text('ok')\""
        )

        def record_once(_kwargs, attempt):
            if attempt == 1:
                worktree_store.record_active_run(
                    self.conn, "main", private, f"agent/main/{task}"
                )

        first, _run, _audits, prompts, message = self._run(
            [done_result(status="failed", summary="first attempt")],
            on_execute=record_once,
        )
        self.assertEqual(first.status, "failed")
        self.assertEqual(len(prompts), 1)
        message_id = message["id"]
        self.assertEqual(message["state"], "queued")
        stored_refs = json.loads(message["refs_json"])
        self.assertEqual(stored_refs["private_worktree"], str(private.resolve()))
        self.conn.execute(
            "UPDATE messages SET not_before = NULL WHERE id = ?", (message_id,)
        )

        second, _run, audits, prompts, _message = self._run(
            [done_result(verify=command)], message_id=message_id
        )
        self.assertEqual(second.status, "done")
        self.assertEqual(len(prompts), 1)
        self.assertIn("run.verify", audits)
        self.assertTrue((private / "verify-ran").is_file())
        self.assertFalse((self.home / "verify-ran").exists())

    def test_verify_command_naming_the_worktree_keeps_the_run_cwd(self) -> None:
        self._write_org({"mode": "enforce"})
        task = "si-180-file-identity"
        private = self._private(task)
        command = (
            f"cd agents/main/worktrees/{task} && "\
            "test -f system/tests/test_new_file.py && "\
            "python3 -c \"import pathlib; "\
            "pathlib.Path('verify-ran').write_text('ok')\""
        )

        def record(_kwargs, _attempt):
            worktree_store.record_active_run(
                self.conn, "main", private, f"agent/main/{task}"
            )

        outcome, _run, audits, _prompts, _message = self._run(
            [done_result(verify=command)], on_execute=record
        )
        self.assertEqual(outcome.status, "done")
        self.assertIn("run.verify", audits)
        self.assertTrue((private / "verify-ran").is_file())
        self.assertFalse((self.home / "verify-ran").exists())


class PrivateWorktreeCliRecordTests(OrgTestCase):
    def test_worktree_private_records_path_on_active_run_message(self) -> None:
        subprocess.run(["git", "init", "-q"], cwd=self.home, check=True, capture_output=True)
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@localhost",
             "commit", "--allow-empty", "-qm", "init"],
            cwd=self.home, check=True, capture_output=True,
        )
        config = self.home / "system" / "config" / "org.json"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({"agents": {"main": {"role": "x"}}, "projects": {}, "schedules": []}))
        message_id = self.enqueue()
        inbox.claim(self.conn, "main", 600)
        self.conn.execute(
            "INSERT INTO runs(id, message_id, agent, status, started_at)"
            " VALUES ('run_active', ?, 'main', 'running', '2026-12-17T00:00:00Z')",
            (message_id,),
        )
        args = argparse.Namespace(
            home=str(self.home), worktree_command="private", task="si-181-task",
            agent="main", base="HEAD",
        )
        self.assertEqual(cli.cmd_worktree(args), 0)
        message = self.message_row(message_id)
        refs = json.loads(message["refs_json"])
        self.assertEqual(
            refs["private_worktree"],
            str((self.home / "agents" / "main" / "worktrees" / "si-181-task").resolve()),
        )
        self.assertEqual(refs["private_worktree_branch"], "agent/main/si-181-task")


class VerifyFailureFeedbackEdgeTests(_RunHarness):
    def test_second_verify_failure_keeps_failed_after_other_result_status(self) -> None:
        self._write_org({"mode": "enforce"})
        first = 'python3 -c "import sys; sys.exit(1)"'
        second = 'python3 -c "import sys; sys.exit(2)"'
        outcome, run, audits, prompts, _ = self._run(
            [
                done_result(verify=first),
                done_result(
                    status="needs_input",
                    summary="blocked on input",
                    questions=["which branch?"],
                    verify=second,
                ),
            ]
        )
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(len(prompts), 2)
        stored = json.loads(run["result_json"])
        self.assertEqual(stored["status"], "failed")
        self.assertEqual(stored["verify_result"]["attempts"], 2)
        self.assertEqual(stored["verify_result"]["first_exit_code"], 1)
        self.assertEqual(stored["verify_result"]["exit_code"], 2)
        self.assertIn(f"verify command failed (exit 2): {second}", stored["summary"])
        rows = self.conn.execute(
            "SELECT detail_json FROM audit WHERE target = ? AND action = 'run.verify'"
            " ORDER BY id",
            (outcome.run_id,),
        ).fetchall()
        self.assertEqual(len(rows), 2)
        latest = json.loads(rows[1]["detail_json"])
        self.assertEqual(
            (latest["attempts"], latest["first_exit_code"], latest["exit_code"]),
            (2, 1, 2),
        )


class VerifyFailureMetricsTests(OrgTestCase):
    def _record(
        self,
        run_id: str,
        *,
        attempts=1,
        exit_code=1,
        minutes_ago=5,
        agent="ops",
        command="pytest -q",
    ) -> None:
        detail = {
            "command": command,
            "exit_code": exit_code,
            "attempts": attempts,
            "duration_ms": 10,
            "timed_out": False,
            "cwd": "/tmp",
        }
        if attempts == 2:
            detail["first_exit_code"] = 1
        self.conn.execute(
            "INSERT INTO audit(ts, actor, action, target, detail_json)"
            " VALUES (?, ?, 'run.verify', ?, ?)",
            (
                db.iso(db.utcnow() - timedelta(minutes=minutes_ago)),
                agent,
                run_id,
                json.dumps(detail),
            ),
        )
        self.conn.commit()

    def test_lists_run_ids_whose_verify_failed_with_one_attempt(self) -> None:
        self._record("run_once", attempts=1, exit_code=1)
        self._record("run_retried", attempts=1, exit_code=1, minutes_ago=20)
        self._record("run_retried", attempts=2, exit_code=1, minutes_ago=19)
        self._record("run_pass", attempts=1, exit_code=0)
        self._record("run_old", attempts=1, exit_code=1, minutes_ago=9 * 24 * 60)
        data = metrics.verify_failure_report(self.conn, days=7)
        self.assertEqual(data["run_ids"], ["run_once"])
        self.assertEqual(data["attempts_1_runs"], 1)
        self.assertEqual(data["by_attempts"], {"1": 1, "2": 1})
        table = metrics.render_verify_failures(data)
        self.assertIn("run_once", table)
        self.assertNotIn("run_retried", table)
        self.assertNotIn("run_pass", table)
        self.assertNotIn("run_old", table)

        args = argparse.Namespace(home=str(self.home), days=7, format="json")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.cmd_metrics_verify(args), 0)
        self.assertEqual(json.loads(out.getvalue())["run_ids"], ["run_once"])

        args = argparse.Namespace(home=str(self.home), days=7, format="table")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.cmd_metrics_verify(args), 0)
        self.assertIn("run_once", out.getvalue())


class NonRepoWorkVerifyTests(_RunHarness):
    def _init_repo(self) -> None:
        # Deliberately not a git repo: non-repo work must stay unchanged.
        return

    def test_non_repo_done_without_verify_is_unchanged(self) -> None:
        self._write_org({"mode": "enforce"})
        outcome, run, audits, prompts, _ = self._run([done_result()])
        self.assertEqual(outcome.status, "done")
        self.assertEqual(len(prompts), 1)
        self.assertNotIn("run.result_guard", audits)
        self.assertNotIn("run.result_lint", audits)
        self.assertNotIn("run.verify", audits)
        self.assertNotIn("verify", json.loads(run["result_json"]))


class VerifyNudgeTests(unittest.TestCase):
    def setUp(self) -> None:
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name)
        self.result_path = self.root / "result.json"

    def _write(self, payload: dict) -> None:
        self.result_path.write_text(json.dumps(payload), encoding="utf-8")

    @staticmethod
    def _complete() -> dict:
        return {"type": "tool.execution_complete", "data": {"success": True}}

    def test_missing_verify_for_done_helper(self) -> None:
        self.assertTrue(result_guard.missing_verify_for_done(done_result()))
        self.assertFalse(
            result_guard.missing_verify_for_done(done_result(verify="true"))
        )
        self.assertFalse(
            result_guard.missing_verify_for_done(done_result(status="needs_input"))
        )
        self.assertFalse(result_guard.missing_verify_for_done(None))

    def test_emits_once_for_done_without_verify(self) -> None:
        self._write(done_result())
        nudge = verify_nudge.VerifyNudge(self.result_path)
        self.assertEqual(nudge.observe_complete(self._complete()), verify_nudge.NUDGE)
        self.assertEqual(nudge.hints, 1)
        self.assertIsNone(nudge.observe_complete(self._complete()))

    def test_ignores_checkpoint_non_done_and_verified(self) -> None:
        nudge = verify_nudge.VerifyNudge(self.result_path)
        self._write({"checkpoint": True, "status": "done", "summary": "x"})
        self.assertIsNone(nudge.observe_complete(self._complete()))
        for payload in (done_result(status="needs_input"), done_result(verify="true")):
            with self.subTest(payload=payload["status"]):
                nudge = verify_nudge.VerifyNudge(self.result_path)
                self._write(payload)
                self.assertIsNone(nudge.observe_complete(self._complete()))

    def test_waits_for_changed_result_file(self) -> None:
        self._write({"checkpoint": True, "summary": "in progress"})
        nudge = verify_nudge.VerifyNudge(self.result_path)
        self.assertIsNone(nudge.observe_complete(self._complete()))
        self._write(done_result())
        self.assertEqual(nudge.observe_complete(self._complete()), verify_nudge.NUDGE)

    def test_disabled_nudge_never_hints(self) -> None:
        self._write(done_result())
        nudge = verify_nudge.VerifyNudge(self.result_path, enabled=False)
        self.assertIsNone(nudge.observe_complete(self._complete()))

    def test_event_is_queued_as_steer_notice(self) -> None:
        self._write(done_result())
        notice_dir = self.root / "notices"
        notice_dir.mkdir()
        nudge = verify_nudge.VerifyNudge(self.result_path)
        event = runner._verify_nudge_event(
            nudge,
            self._complete(),
            db_path=None,
            run_id="run_x",
            delivery="steer",
            notice_dir=notice_dir,
        )
        self.assertEqual(event["type"], "session.warning")
        self.assertEqual(event["data"]["delivery"], "steer")
        self.assertEqual(event["data"]["verify_nudge"], {"hints": 1})
        notices = [
            json.loads(path.read_text(encoding="utf-8"))
            for path in notice_dir.glob("*.json")
        ]
        self.assertEqual([item["actor"] for item in notices], ["verify_nudge"])
        self.assertIn("verify", notices[0]["text"])

    def test_enabled_only_for_enforced_repo_work(self) -> None:
        repo = self.root / "repo"
        repo.mkdir()
        subprocess.run(
            ["git", "init", "-q"], cwd=repo, check=True, capture_output=True
        )
        (repo / ".gitkeep").write_text("", encoding="utf-8")
        plain = self.root / "plain"
        plain.mkdir()

        def org(policy) -> Org:
            path = self.root / "system" / "config" / "org.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            data = {"agents": {"main": {"role": "x"}}, "projects": {}, "schedules": []}
            if policy is not None:
                data["policies"] = {"result_verify": policy}
            path.write_text(json.dumps(data), encoding="utf-8")
            return Org.load(path)

        message = {"worktree": None}
        self.assertTrue(
            runner._verify_nudge_enabled(org({"mode": "enforce"}), message, repo)
        )
        self.assertFalse(
            runner._verify_nudge_enabled(org({"mode": "advisory"}), message, repo)
        )
        self.assertFalse(
            runner._verify_nudge_enabled(org({"mode": "enforce"}), message, plain)
        )
        self.assertFalse(
            runner._verify_nudge_enabled(
                org({"mode": "enforce"}), message, plain / "missing"
            )
        )


if __name__ == "__main__":
    unittest.main()
