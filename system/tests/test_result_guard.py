"""Tests for the result.json shape guard (SI-017).

Run with:  python3 -m unittest system.tests.test_result_guard -v
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agentsctl import db, inbox, result_guard, runner  # noqa: E402
from agentsctl.config import AgentConfig, Org, ProjectConfig, Settings  # noqa: E402
from agentsctl.models import AgentResult, Envelope  # noqa: E402
from test_core import OrgTestCase  # noqa: E402


def valid_result(**overrides) -> dict:
    payload = {
        "status": "done",
        "summary": "shipped the thing",
        "artifacts": [{"type": "pr", "url": "https://example.test/pr/1", "description": "PR"}],
        "questions": [],
        "next_actions": [{"to": "pm", "type": "report", "subject": "s", "body": "b"}],
        "memories": [{"key": "k", "value": "v", "scope": "agent"}],
    }
    payload.update(overrides)
    return payload


class ValidateResultTests(unittest.TestCase):
    def test_valid_result_has_no_errors(self) -> None:
        self.assertEqual(result_guard.validate_result(valid_result()), [])

    def test_handoff_status_is_accepted(self) -> None:
        self.assertEqual(result_guard.validate_result(valid_result(status="handoff")), [])

    def test_missing_or_empty_summary_is_an_error(self) -> None:
        for summary in (None, "", "   "):
            errors = result_guard.validate_result(valid_result(summary=summary))
            self.assertEqual(errors, ["summary must be a non-empty string"])

    def test_bad_status_is_an_error(self) -> None:
        errors = result_guard.validate_result(valid_result(status="shipped"))
        self.assertEqual(len(errors), 1)
        self.assertIn("status must be one of", errors[0])

    def test_missing_list_fields_default_cleanly(self) -> None:
        data = valid_result()
        for field in result_guard.LIST_FIELDS:
            data.pop(field)
        self.assertEqual(result_guard.validate_result(data), [])

    def test_null_list_fields_default_cleanly(self) -> None:
        data = valid_result()
        for field in result_guard.LIST_FIELDS:
            data[field] = None
        self.assertEqual(result_guard.validate_result(data), [])

    def test_wrong_types_are_warn_only(self) -> None:
        data = valid_result(artifacts="nope", memories=["oops"], questions=[1])
        # 2026-12-04: a malformed optional field no longer rejects the run.
        self.assertEqual(result_guard.validate_result(data), [])
        warnings = result_guard.shape_warnings(data)
        self.assertIn("artifacts must be a list of objects (dropped)", warnings)
        self.assertIn("memories[0] must be an object (dropped)", warnings)
        self.assertIn("questions[0] must be a string (dropped)", warnings)

    def test_status_and_oversize_memories_warn_and_drop(self) -> None:
        data = valid_result(
            memories=[
                {"key": "standup.2026-12-23", "value": "all healthy", "scope": "agent"},
                {"key": "k", "value": "x" * 5000, "scope": "agent"},
                {"key": "decision.keep", "value": "durable", "scope": "shared"},
            ]
        )
        self.assertEqual(result_guard.validate_result(data), [])
        warnings = result_guard.shape_warnings(data)
        self.assertTrue(any("run-status" in warning for warning in warnings), warnings)
        self.assertTrue(any("capped at" in warning for warning in warnings), warnings)

    def test_next_actions_need_to_and_type_warns_not_fails(self) -> None:
        data = valid_result(
            next_actions=[{"subject": "s"}, {"to": "pm", "type": ""}]
        )
        self.assertEqual(result_guard.validate_result(data), [])
        warnings = result_guard.shape_warnings(data)
        self.assertIn("next_actions[0].to must be a non-empty string (dropped)", warnings)
        self.assertIn("next_actions[0].type must be a non-empty string (dropped)", warnings)
        self.assertIn("next_actions[1].type must be a non-empty string (dropped)", warnings)

    def test_chain_keys_are_optional_and_allowed(self) -> None:
        data = valid_result(
            next_actions=[
                {
                    "to": "pm",
                    "type": "task",
                    "subject": "s",
                    "body": "b",
                    "depends_on": ["msg_abc12345"],
                    "depends_on_previous": True,
                    "gate_deadline": "auto:+48h",
                }
            ]
        )
        self.assertEqual(result_guard.validate_result(data), [])
        self.assertEqual(result_guard.shape_warnings(data), [])

    def test_wrongly_shaped_chain_keys_warn(self) -> None:
        data = valid_result(
            next_actions=[
                {
                    "to": "pm",
                    "type": "task",
                    "subject": "s",
                    "body": "b",
                    "depends_on": {"bad": True},
                    "depends_on_previous": "yes",
                    "gate_deadline": 48,
                }
            ]
        )
        self.assertEqual(result_guard.validate_result(data), [])
        warnings = result_guard.shape_warnings(data)
        self.assertIn(
            "next_actions[0].depends_on must be a list of precondition strings (action dropped)",
            warnings,
        )
        self.assertIn(
            "next_actions[0].depends_on_previous must be true or false (action dropped)",
            warnings,
        )
        self.assertIn(
            "next_actions[0].gate_deadline must be an ISO UTC string "
            "or auto:+<n><h|d|m> (action dropped)",
            warnings,
        )

    def test_typed_inputs_round_trip_and_absent_is_unchanged(self) -> None:
        data = valid_result(
            next_actions=[
                {
                    "to": "pm",
                    "type": "task",
                    "subject": "s",
                    "body": "b",
                    "inputs": {"reason": "dup", "priority": "high", "n": 2, "ok": True},
                }
            ]
        )
        self.assertEqual(result_guard.validate_result(data), [])
        self.assertEqual(result_guard.shape_warnings(data), [])
        result = AgentResult.from_dict(data)
        self.assertEqual(
            result.next_actions[0]["inputs"],
            {"reason": "dup", "priority": "high", "n": 2, "ok": True},
        )
        # Absent inputs keep the action dict free of an inputs key.
        plain = AgentResult.from_dict(valid_result())
        self.assertNotIn("inputs", plain.next_actions[0])

    def test_invalid_or_oversized_inputs_warn_and_drop_the_action(self) -> None:
        data = valid_result(
            next_actions=[
                {"to": "pm", "type": "task", "subject": "a", "body": "b", "inputs": "bad"},
                {"to": "pm", "type": "task", "subject": "c", "body": "b", "inputs": {"k": {"x": 1}}},
                {"to": "pm", "type": "task", "subject": "d", "body": "b", "inputs": {f"k{i}": i for i in range(13)}},
                {"to": "pm", "type": "task", "subject": "e", "body": "b", "inputs": {"k": "x" * 2048}},
            ]
        )
        self.assertEqual(result_guard.validate_result(data), [])
        warnings = result_guard.shape_warnings(data)
        self.assertTrue(any("inputs must be an object" in w for w in warnings), warnings)
        self.assertTrue(any("must be a scalar" in w for w in warnings), warnings)
        self.assertTrue(any("at most 12 allowed" in w for w in warnings), warnings)
        self.assertTrue(any("at most 2048 bytes allowed" in w for w in warnings), warnings)
        self.assertTrue(all("(action dropped)" in w for w in warnings), warnings)

    def test_non_object_payload_is_an_error(self) -> None:
        self.assertEqual(
            result_guard.validate_result([]), ["result must be a JSON object"]
        )

    def test_recommendation_round_trips_and_absent_keeps_old_shape(self) -> None:
        data = valid_result(
            status="needs_input",
            questions=["Approve the plan?"],
            recommendation="  Approve as proposed.  ",
        )
        self.assertEqual(result_guard.validate_result(data), [])
        self.assertEqual(result_guard.shape_warnings(data), [])
        result = AgentResult.from_dict(data)
        self.assertEqual(result.recommendation, "Approve as proposed.")
        self.assertEqual(result.to_dict()["recommendation"], "Approve as proposed.")
        # Absent recommendation adds no key, so an existing result stays byte-identical.
        plain = AgentResult.from_dict(valid_result())
        self.assertIsNone(plain.recommendation)
        self.assertNotIn("recommendation", plain.to_dict())
        # Oversize values are capped like summary.
        capped = AgentResult.from_dict(valid_result(recommendation="x" * 9000))
        self.assertEqual(len(capped.recommendation or ""), 8000)

    def test_non_string_recommendation_warns_and_is_coerced(self) -> None:
        data = valid_result(recommendation=["approve"])
        self.assertEqual(result_guard.validate_result(data), [])
        self.assertIn(
            "recommendation must be a string (coerced)",
            result_guard.shape_warnings(data),
        )
        result = AgentResult.from_dict(data)
        self.assertEqual(result.recommendation, '["approve"]')

    def test_repair_prompt_lists_errors_and_path(self) -> None:
        prompt = result_guard.repair_prompt(
            ["summary must be a non-empty string"],
            result_path="/tmp/out/result.json",
            agent="ops",
        )
        self.assertIn("summary must be a non-empty string", prompt)
        self.assertIn("/tmp/out/result.json", prompt)
        self.assertIn("Do not start new work", prompt)
        self.assertIn('optional "recommendation"', prompt)


class LintArtifactsTests(unittest.TestCase):
    """SI-087: warn-only artifact existence lint; never an error."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.outside = tempfile.TemporaryDirectory()
        self.addCleanup(self.outside.cleanup)

    def _artifact(self, url: str, kind: str = "file") -> dict:
        return {"type": kind, "url": url, "description": "d"}

    def test_missing_local_file_is_a_warn_only_reason(self) -> None:
        data = valid_result(artifacts=[self._artifact(str(self.root / "notes" / "x.md"))])
        reasons = result_guard.lint_artifacts(data, roots=[self.root], base=self.root)
        self.assertEqual(
            reasons, [f"result_lint: {self.root / 'notes' / 'x.md'} does not resolve"]
        )
        # The lint is not a shape error: validation still accepts the result.
        self.assertEqual(result_guard.validate_result(data), [])
        self.assertEqual(data["status"], "done")

    def test_existing_path_outside_roots_is_a_warn_only_reason(self) -> None:
        outside = Path(self.outside.name) / "x.md"
        outside.write_text("hi", encoding="utf-8")
        data = valid_result(artifacts=[self._artifact(str(outside))])
        reasons = result_guard.lint_artifacts(data, roots=[self.root], base=self.root)
        self.assertEqual(
            reasons, [f"result_lint: {outside} is outside the sandbox roots"]
        )
        self.assertEqual(result_guard.validate_result(data), [])

    def test_existing_path_inside_roots_has_no_reason(self) -> None:
        notes = self.root / "notes"
        notes.mkdir()
        (notes / "x.md").write_text("hi", encoding="utf-8")
        data = valid_result(artifacts=[self._artifact("notes/x.md")])
        self.assertEqual(
            result_guard.lint_artifacts(data, roots=[self.root], base=self.root), []
        )

    def test_relative_path_resolves_against_another_root(self) -> None:
        home = self.root / "home"
        workdir = self.root / "project"
        journal = home / "agents" / "ops" / "memory" / "journal" / "2026-12-20.md"
        journal.parent.mkdir(parents=True)
        journal.write_text("hi", encoding="utf-8")
        workdir.mkdir()
        data = valid_result(
            artifacts=[self._artifact("agents/ops/memory/journal/2026-12-20.md")]
        )
        self.assertEqual(
            result_guard.lint_artifacts(
                data, roots=[workdir, home], base=workdir
            ),
            [],
        )

    def test_line_suffix_is_stripped_before_the_path_check(self) -> None:
        notes = self.root / "notes"
        notes.mkdir()
        (notes / "x.md").write_text("hi", encoding="utf-8")
        for citation in ("notes/x.md:10", "notes/x.md:10-12"):
            data = valid_result(artifacts=[self._artifact(citation)])
            self.assertEqual(
                result_guard.lint_artifacts(
                    data, roots=[self.root], base=self.root
                ),
                [],
            )

    def test_missing_path_with_line_suffix_still_warns(self) -> None:
        data = valid_result(artifacts=[self._artifact("notes/missing.md:12")])
        self.assertEqual(
            result_guard.lint_artifacts(data, roots=[self.root], base=self.root),
            ["result_lint: notes/missing.md does not resolve"],
        )

    def test_relative_path_outside_every_root_is_a_warn_only_reason(self) -> None:
        outside = Path(self.outside.name) / "x.md"
        outside.write_text("hi", encoding="utf-8")
        relative = os.path.relpath(outside, self.root)
        data = valid_result(artifacts=[self._artifact(relative)])
        self.assertEqual(
            result_guard.lint_artifacts(data, roots=[self.root], base=self.root),
            [f"result_lint: {relative} is outside the sandbox roots"],
        )
        self.assertEqual(result_guard.validate_result(data), [])

    def test_remote_and_absent_artifacts_are_ignored(self) -> None:
        self.assertEqual(
            result_guard.lint_artifacts(valid_result(), roots=[self.root], base=self.root),
            [],
        )
        data = valid_result()
        for field in result_guard.LIST_FIELDS:
            data.pop(field)
        self.assertEqual(
            result_guard.lint_artifacts(data, roots=[self.root], base=self.root), []
        )


class ResultGuardRunTests(OrgTestCase):
    """End-to-end: acceptance guard, one repair attempt, recorded rejection."""

    def _run(self, attempts):
        message_id = self.enqueue()
        inbox.claim(self.conn, "main", 600)
        message = self.message_row(message_id)
        prompts: list[str] = []

        def fake_execute(**kwargs):
            prompts.append(kwargs["prompt"])
            payload = attempts[min(len(prompts) - 1, len(attempts) - 1)]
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

    def test_valid_result_is_accepted_without_repair(self) -> None:
        outcome, run, audits, prompts, _ = self._run([valid_result()])
        self.assertEqual(outcome.status, "done")
        self.assertEqual(len(prompts), 1)
        self.assertEqual(run["status"], "completed")
        self.assertNotIn("run.result_guard", audits)
        self.assertNotIn("run.result_rejected", audits)
        self.assertEqual(json.loads(run["result_json"])["summary"], "shipped the thing")

    def test_missing_file_artifact_lints_without_failing_or_repairing(self) -> None:
        missing = "/workspace/notes/x.md"
        payload = valid_result(artifacts=[{"type": "file", "url": missing}])
        outcome, run, audits, prompts, row = self._run([payload])
        self.assertEqual(outcome.status, "done")
        self.assertEqual(len(prompts), 1)  # the lint must not trigger a repair turn
        self.assertIn("run.result_lint", audits)
        self.assertNotIn("run.result_guard", audits)
        self.assertEqual(run["status"], "completed")
        stored = json.loads(run["result_json"])
        self.assertEqual(stored["status"], "done")
        self.assertIn(f"result_lint: {missing} does not resolve", stored["summary"])
        self.assertIn(f"result_lint: {missing} does not resolve", outcome.result.summary)
        lint_row = self.conn.execute(
            "SELECT detail_json FROM audit WHERE target = ? AND action = 'run.result_lint'",
            (outcome.run_id,),
        ).fetchone()
        self.assertIn(missing, lint_row["detail_json"])
        self.assertEqual(row["state"], "done")

    def test_artifact_outside_sandbox_roots_lints(self) -> None:
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        path = Path(outside.name) / "x.md"
        path.write_text("hi", encoding="utf-8")
        payload = valid_result(artifacts=[{"type": "file", "url": str(path)}])
        outcome, run, audits, prompts, _ = self._run([payload])
        self.assertEqual(outcome.status, "done")
        self.assertEqual(len(prompts), 1)
        self.assertIn("run.result_lint", audits)
        self.assertIn(
            f"result_lint: {path} is outside the sandbox roots",
            json.loads(run["result_json"])["summary"],
        )

    def test_existing_file_artifact_is_clean(self) -> None:
        notes = self.home / "notes"
        notes.mkdir()
        (notes / "x.md").write_text("hi", encoding="utf-8")
        payload = valid_result(artifacts=[{"type": "file", "url": str(notes / "x.md")}])
        outcome, run, audits, prompts, _ = self._run([payload])
        self.assertEqual(outcome.status, "done")
        self.assertEqual(len(prompts), 1)
        self.assertNotIn("run.result_lint", audits)
        self.assertEqual(json.loads(run["result_json"])["summary"], "shipped the thing")

    def test_result_without_artifacts_is_byte_identical(self) -> None:
        payload = valid_result()
        payload.pop("artifacts")
        outcome, run, audits, prompts, _ = self._run([payload])
        self.assertEqual(outcome.status, "done")
        self.assertEqual(len(prompts), 1)
        self.assertNotIn("run.result_lint", audits)
        self.assertEqual(json.loads(run["result_json"])["summary"], "shipped the thing")

    def test_valid_handoff_with_remote_artifact_has_no_reason(self) -> None:
        # AgentResult normalises handoff to done outside this guard (models.py
        # RESULT_STATUSES); the lint must not touch that or the enqueued work.
        payload = valid_result(
            status="handoff",
            next_actions=[{"to": "main", "type": "task", "subject": "s", "body": "b"}],
        )
        outcome, run, audits, prompts, _ = self._run([payload])
        self.assertEqual(len(prompts), 1)
        self.assertNotIn("run.result_lint", audits)
        self.assertNotIn("run.result_guard", audits)
        self.assertEqual(json.loads(run["result_json"])["status"], outcome.status)
        self.assertEqual(outcome.status, "done")

    def test_invalid_result_is_repaired_once(self) -> None:
        bad = valid_result(summary="")
        outcome, run, audits, prompts, _ = self._run([bad, valid_result(summary="fixed")])
        self.assertEqual(outcome.status, "done")
        self.assertEqual(len(prompts), 2)
        self.assertIn("summary must be a non-empty string", prompts[1])
        self.assertIn("run.result_guard", audits)
        self.assertNotIn("run.result_rejected", audits)
        self.assertEqual(json.loads(run["result_json"])["summary"], "fixed")

    def test_rejection_after_repair_fails_the_run_with_reason(self) -> None:
        bad = valid_result(status="shipped")
        outcome, run, audits, prompts, row = self._run([bad])
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(len(prompts), 2)
        self.assertIn("run.result_guard", audits)
        self.assertIn("run.result_rejected", audits)
        self.assertEqual(run["status"], "failed")
        self.assertIn("result.json rejected after 1 repair attempt", run["error"])
        self.assertIn("status must be one of", run["error"])
        self.assertEqual(outcome.result.status, "failed")
        self.assertIn("result.json rejected", outcome.result.summary)
        self.assertIn(row["state"], {"queued", "dead"})

    def test_malformed_optional_field_keeps_the_run(self) -> None:
        # 2026-12-04: one mis-shaped artifacts entry is a lint, not a lost run.
        bad = valid_result(artifacts="not-a-list")
        outcome, run, audits, prompts, _ = self._run([bad])
        self.assertEqual(outcome.status, "done")
        self.assertEqual(len(prompts), 1)
        self.assertNotIn("run.result_rejected", audits)
        self.assertIn("run.result_lint", audits)
        self.assertIn(
            "result_lint: artifacts must be a list of objects (dropped)",
            json.loads(run["result_json"])["summary"],
        )

    def test_unparseable_result_json_is_repaired(self) -> None:
        message_id = self.enqueue()
        inbox.claim(self.conn, "main", 600)
        message = self.message_row(message_id)
        calls = {"n": 0}

        def fake_execute(**kwargs):
            calls["n"] += 1
            kwargs["usage_path"].write_text("{}", encoding="utf-8")
            kwargs["transcript_path"].write_text("", encoding="utf-8")
            kwargs["log_path"].write_text("", encoding="utf-8")
            text = "{not json" if calls["n"] == 1 else json.dumps(valid_result())
            kwargs["result_path"].write_text(text, encoding="utf-8")
            return runner.ExecResult(
                exit_code=0, last_text="", usage={}, timed_out=False, error=None
            )

        with mock.patch.object(runner, "_execute_job", side_effect=fake_execute), mock.patch.object(
            runner, "_journal"
        ), mock.patch.object(runner, "_persist_memories"), mock.patch.object(
            runner, "_enqueue_actions"
        ), mock.patch.object(
            runner, "_queue_email"
        ):
            outcome = runner.run_message(
                conn=self.conn,
                settings=self.settings,
                org=self.org,
                message=message,
                mailbox=self.mailbox,
            )
        self.assertEqual(calls["n"], 2)
        self.assertEqual(outcome.status, "done")


class ResultCheckpointTests(OrgTestCase):
    """SI-070: a killed run still leaves a parseable result.json."""

    def setUp(self) -> None:
        super().setUp()
        self.addCleanup(runner._CHECKPOINTS.clear)

    def _temp_result(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return Path(tmp.name) / "result.json"

    def test_checkpoint_is_a_valid_result_with_a_cause(self) -> None:
        path = self._temp_result()
        self.assertTrue(
            runner._checkpoint_result(
                path, cause="incomplete_run", summary="still working on it"
            )
        )
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["status"], "failed")
        self.assertEqual(data["cause"], "incomplete_run")
        self.assertEqual(data["summary"], "still working on it")
        self.assertTrue(runner.result_is_checkpoint(data))
        self.assertEqual(result_guard.validate_result(data), [])

    def test_checkpoint_summary_is_capped(self) -> None:
        path = self._temp_result()
        runner._checkpoint_result(path, cause="incomplete_run", summary="x" * 5000)
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertLessEqual(len(data["summary"]), runner.CHECKPOINT_SUMMARY_CAP)

    def test_checkpoint_never_clobbers_an_agent_result(self) -> None:
        path = self._temp_result()
        path.write_text(json.dumps(valid_result(status="handoff")), encoding="utf-8")
        self.assertFalse(
            runner._checkpoint_result(path, cause="incomplete_run", summary="mid")
        )
        self.assertEqual(
            json.loads(path.read_text(encoding="utf-8"))["status"], "handoff"
        )

    def test_checkpoint_summary_keeps_the_tail(self) -> None:
        path = self._temp_result()
        runner._checkpoint_result(path, cause="incomplete_run", summary="a" * 4000 + "LAST WORDS")
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertTrue(data["summary"].endswith("LAST WORDS"))
        self.assertTrue(data["summary"].startswith("\u2026"))

    def test_checkpoint_summary_is_the_current_assistant_message(self) -> None:
        text = runner._AssistantText()
        text.delta("opening words of the run")
        # A completed tool call ends that assistant message.
        text.boundary()
        text.delta("later message ")
        text.delta("that matters")
        path = self._temp_result()
        runner._checkpoint_result(path, cause="incomplete_run", summary=text.summary())
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["summary"], "later message that matters")
        self.assertEqual(text.whole(), "opening words of the runlater message that matters")

    def test_stop_loss_outcome_is_what_result_json_persists(self) -> None:
        def fake_execute(**kwargs):
            kwargs["result_path"].write_text(
                json.dumps(valid_result(status="done", summary="finished the work")),
                encoding="utf-8",
            )
            kwargs["usage_path"].write_text("{}", encoding="utf-8")
            kwargs["transcript_path"].write_text("", encoding="utf-8")
            kwargs["log_path"].write_text("", encoding="utf-8")
            return runner.ExecResult(
                exit_code=0, last_text="finished the work", usage={}, timed_out=False, error=None
            )

        def fake_stop_loss(settings, run_id, tokens, result, error):
            result.status = "failed"
            result.summary = f"{result.summary}; stop-loss: budget exceeded"
            return (error or "stop-loss: budget exceeded"), True

        message = self._run_with(fake_execute, patch_bookkeeping=True)
        with mock.patch.object(runner, "_apply_stop_loss", side_effect=fake_stop_loss):
            outcome = runner.run_message(
                conn=self.conn,
                settings=self.settings,
                org=self.org,
                message=message,
                mailbox=self.mailbox,
            )
        data = json.loads(
            (self.settings.out_dir / outcome.run_id / "result.json").read_text(encoding="utf-8")
        )
        self.assertEqual(data["status"], "failed")
        self.assertEqual(data["summary"], "finished the work; stop-loss: budget exceeded")
        row = self.conn.execute(
            "SELECT status, result_json FROM runs WHERE id = ?", (outcome.run_id,)
        ).fetchone()
        self.assertEqual(row["status"], "failed")
        stored = json.loads(row["result_json"])
        self.assertEqual(stored["status"], data["status"])
        self.assertEqual(stored["summary"], data["summary"])

    def _run_with(self, fake_execute, patch_bookkeeping: bool):
        message_id = self.enqueue()
        inbox.claim(self.conn, "main", 600)
        message = self.message_row(message_id)
        patches = [mock.patch.object(runner, "_execute_job", side_effect=fake_execute)]
        if patch_bookkeeping:
            patches += [
                mock.patch.object(runner, "_journal"),
                mock.patch.object(runner, "_persist_memories"),
                mock.patch.object(runner, "_enqueue_actions"),
                mock.patch.object(runner, "_queue_email"),
            ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        return message

    def test_killed_mid_tool_leaves_a_parseable_checkpoint(self) -> None:
        def fake_execute(**kwargs):
            # Simulate the tool.post checkpoint, then the process dying.
            runner._checkpoint_result(
                kwargs["result_path"], cause="incomplete_run", summary="half a result"
            )
            raise KeyboardInterrupt

        message = self._run_with(fake_execute, patch_bookkeeping=False)
        with self.assertRaises(KeyboardInterrupt):
            runner.run_message(
                conn=self.conn,
                settings=self.settings,
                org=self.org,
                message=message,
                mailbox=self.mailbox,
            )
        run_dir = max(self.settings.out_dir.glob("run_*"), key=lambda p: p.stat().st_mtime)
        data = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
        self.assertTrue(data["status"])
        self.assertEqual(data["cause"], "incomplete_run")
        self.assertEqual(data["summary"], "half a result")
        self.assertEqual(result_guard.validate_result(data), [])

    def test_stop_signal_checkpoints_in_flight_runs(self) -> None:
        path = self._temp_result()
        runner._register_checkpoint("run_stop_test", path)
        runner._note_checkpoint_text("run_stop_test", "last words before SIGTERM")
        self.assertEqual(runner.checkpoint_active_runs("stop_signal_15"), 1)
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["cause"], "stop_signal_15")
        self.assertEqual(data["summary"], "last words before SIGTERM")
        self.assertEqual(result_guard.validate_result(data), [])

    def test_normal_exit_overwrites_the_checkpoint(self) -> None:
        def fake_execute(**kwargs):
            runner._checkpoint_result(
                kwargs["result_path"], cause="incomplete_run", summary="mid-run"
            )
            kwargs["usage_path"].write_text("{}", encoding="utf-8")
            kwargs["transcript_path"].write_text("", encoding="utf-8")
            kwargs["log_path"].write_text("", encoding="utf-8")
            return runner.ExecResult(
                exit_code=0, last_text="finished the work", usage={}, timed_out=False, error=None
            )

        message = self._run_with(fake_execute, patch_bookkeeping=True)
        outcome = runner.run_message(
            conn=self.conn,
            settings=self.settings,
            org=self.org,
            message=message,
            mailbox=self.mailbox,
        )
        self.assertEqual(outcome.status, "done")
        data = json.loads((self.settings.out_dir / outcome.run_id / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(data["status"], "done")
        self.assertFalse(runner.result_is_checkpoint(data))
        self.assertNotIn("cause", data)
        self.assertEqual(result_guard.validate_result(data), [])


    def test_mid_turn_preamble_recovery_is_failed(self) -> None:
        """A recovered message cut off before its tool call is not a done."""
        events = [
            {"type": "assistant.turn_start", "data": {"turnId": "12"}},
            {
                "type": "tool.execution_start",
                "data": {"toolCallId": "call_dead", "toolName": "bash", "arguments": {}},
            },
        ]

        def fake_execute(**kwargs):
            kwargs["transcript_path"].write_text(
                "".join(json.dumps(event) + "\n" for event in events), encoding="utf-8"
            )
            kwargs["usage_path"].write_text("{}", encoding="utf-8")
            kwargs["log_path"].write_text("", encoding="utf-8")
            return runner.ExecResult(
                exit_code=0,
                last_text="Test lane dispatched... Meanwhile, let me review the diff myself.",
                usage={}, timed_out=False, error=None,
            )

        message = self._run_with(fake_execute, patch_bookkeeping=True)
        outcome = runner.run_message(
            conn=self.conn,
            settings=self.settings,
            org=self.org,
            message=message,
            mailbox=self.mailbox,
        )
        self.assertEqual(outcome.status, "failed")
        data = json.loads(
            (self.settings.out_dir / outcome.run_id / "result.json").read_text(encoding="utf-8")
        )
        self.assertEqual(data["status"], "failed")
        self.assertIn("truncated-turn", data["summary"])
        self.assertIn("mid-turn preamble", data["summary"])


    def test_completed_recovery_still_succeeds(self) -> None:
        """A recovered run whose transcript finished a turn stays done."""
        events = [
            {"type": "assistant.turn_start", "data": {"turnId": "1"}},
            {
                "type": "tool.execution_start",
                "data": {"toolCallId": "call_1", "toolName": "bash", "arguments": {}},
            },
            {"type": "tool.execution_complete", "data": {"toolCallId": "call_1", "success": True}},
            {"type": "assistant.turn_end", "data": {"turnId": "1"}},
        ]

        def fake_execute(**kwargs):
            kwargs["transcript_path"].write_text(
                "".join(json.dumps(event) + "\n" for event in events), encoding="utf-8"
            )
            kwargs["usage_path"].write_text("{}", encoding="utf-8")
            kwargs["log_path"].write_text("", encoding="utf-8")
            return runner.ExecResult(
                exit_code=0,
                last_text="Delivered the fix; no result.json was written.",
                usage={}, timed_out=False, error=None,
            )

        message = self._run_with(fake_execute, patch_bookkeeping=True)
        outcome = runner.run_message(
            conn=self.conn,
            settings=self.settings,
            org=self.org,
            message=message,
            mailbox=self.mailbox,
        )
        self.assertEqual(outcome.status, "done")
        data = json.loads(
            (self.settings.out_dir / outcome.run_id / "result.json").read_text(encoding="utf-8")
        )
        self.assertEqual(data["status"], "done")
        self.assertIn("Delivered the fix", data["summary"])

    def test_failed_run_keeps_last_activity_when_summary_is_generic(self) -> None:
        """A failed run with an empty final message still names its last turn/tool."""
        events = [
            {"type": "assistant.turn_start", "data": {"turnId": "14"},
             "timestamp": "2026-12-18T00:10:00.000Z"},
            {"type": "tool.execution_start", "data": {"toolName": "bash"},
             "timestamp": "2026-12-18T00:10:01.000Z"},
        ]

        def fake_execute(**kwargs):
            kwargs["transcript_path"].write_text(
                "".join(json.dumps(event) + "\n" for event in events), encoding="utf-8"
            )
            kwargs["usage_path"].write_text("{}", encoding="utf-8")
            kwargs["log_path"].write_text("", encoding="utf-8")
            return runner.ExecResult(
                exit_code=1, last_text="", usage={}, timed_out=False, error=None
            )

        message = self._run_with(fake_execute, patch_bookkeeping=True)
        outcome = runner.run_message(
            conn=self.conn,
            settings=self.settings,
            org=self.org,
            message=message,
            mailbox=self.mailbox,
        )
        self.assertEqual(outcome.status, "failed")
        data = json.loads(
            (self.settings.out_dir / outcome.run_id / "result.json").read_text(encoding="utf-8")
        )
        self.assertEqual(data["last_activity"]["turn"], "14")
        self.assertEqual(data["last_activity"]["tool"], "bash")
        self.assertTrue(data["last_activity"]["tool_in_flight"])
        self.assertIn("last activity: turn 14; tool bash (in flight)", data["summary"])
        row = self.conn.execute(
            "SELECT result_json FROM runs WHERE id = ?", (outcome.run_id,)
        ).fetchone()
        self.assertEqual(
            json.loads(row["result_json"])["last_activity"], data["last_activity"]
        )


class MissingResultClassificationTests(unittest.TestCase):
    """An empty default-done is an incomplete_run, not a D3 shape defect."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.out_dir = Path(self._tmp.name)

    def test_empty_done_becomes_failed_missing_result(self) -> None:
        result = AgentResult(status="done", summary="")
        changed = runner._classify_missing_result(
            result, mock.Mock(execute=mock.Mock(side_effect=RuntimeError("no db"))),
            "msg_1", "run_new", self.out_dir,
        )
        self.assertTrue(changed)
        self.assertEqual(result.status, "failed")
        self.assertIn("missing-result", result.summary)

    def test_done_with_summary_is_untouched(self) -> None:
        result = AgentResult(status="done", summary="opened PR #1")
        changed = runner._classify_missing_result(
            result, mock.Mock(), "msg_1", "run_new", self.out_dir,
        )
        self.assertFalse(changed)
        self.assertEqual(result.status, "done")

    def test_recovered_mid_turn_preamble_becomes_failed(self) -> None:
        result = AgentResult(
            status="done",
            summary="Test lane dispatched... Meanwhile, let me review the diff content myself.",
        )
        changed = runner._classify_missing_result(
            result, mock.Mock(), "msg_1", "run_new", self.out_dir,
            truncation="assistant.turn_start with no assistant.turn_end (1)",
        )
        self.assertTrue(changed)
        self.assertEqual(result.status, "failed")
        self.assertIn("truncated-turn", result.summary)
        self.assertIn("mid-turn preamble", result.summary)
        self.assertIn("Test lane dispatched", result.summary)

    def test_done_with_artifact_or_handoff_is_untouched(self) -> None:
        for result in (
            AgentResult(status="done", summary="", artifacts=[{"type": "pr", "url": "u"}]),
            AgentResult(status="done", summary="", next_actions=[{"to": "pm", "subject": "s", "body": "b"}]),
        ):
            self.assertFalse(
                runner._classify_missing_result(result, mock.Mock(), "msg_1", "run_new", self.out_dir)
            )
            self.assertEqual(result.status, "done")

    def test_sibling_result_is_cited(self) -> None:
        sibling = self.out_dir / "run_old"
        sibling.mkdir()
        (sibling / "result.json").write_text(
            json.dumps({"status": "done", "summary": "the real result"}), encoding="utf-8"
        )
        conn = mock.Mock()
        conn.execute.return_value.fetchall.return_value = [("run_old",)]
        result = AgentResult(status="done", summary="")
        # Production passes the per-run directory, not the out root.
        run_dir = self.out_dir / "run_new"
        self.assertTrue(
            runner._classify_missing_result(result, conn, "msg_1", "run_new", run_dir)
        )
        self.assertIn(str(sibling / "result.json"), result.summary)
        self.assertNotIn(str(run_dir / "run_old" / "result.json"), result.summary)


DEPLOY_TARGETS = [{"slug": "upstream-app", "repo": "example-org/UpstreamApp", "branch": "nextdev"}]
DEPLOY_SHA = "6bf5c24dd3336468b1f33378e8538a277fced706"


def deploy_result(**overrides) -> dict:
    payload = valid_result(
        summary="merged UpstreamApp #144 into nextdev",
        artifacts=[
            {
                "type": "pr",
                "url": "https://github.com/example-org/UpstreamApp/pull/144",
                "description": "merged",
            }
        ],
    )
    payload.update(overrides)
    return payload


def merged_fact(**overrides) -> dict:
    fact = {
        "repo": "example-org/UpstreamApp",
        "number": 144,
        "state": "MERGED",
        "base": "nextdev",
        "sha": DEPLOY_SHA,
    }
    fact.update(overrides)
    return fact


class DeployAskLintTests(unittest.TestCase):
    """Pure closure check: a done merge into a deploy branch needs an ask."""

    def test_done_merge_without_ask_lints(self) -> None:
        self.assertEqual(
            result_guard.lint_deploy_ask(
                deploy_result(), deploy_targets=DEPLOY_TARGETS, pr_facts=[merged_fact()]
            ),
            ["result_lint: deploy ask missing for upstream-app 6bf5c24dd333"],
        )

    def test_question_naming_sha_passes(self) -> None:
        payload = deploy_result(questions=["Approve deploying 6bf5c24dd333?"])
        self.assertEqual(
            result_guard.lint_deploy_ask(
                payload, deploy_targets=DEPLOY_TARGETS, pr_facts=[merged_fact()]
            ),
            [],
        )

    def test_standing_approval_target_passes(self) -> None:
        targets = [dict(DEPLOY_TARGETS[0], standing_approval=True)]
        self.assertEqual(
            result_guard.lint_deploy_ask(
                deploy_result(), deploy_targets=targets, pr_facts=[merged_fact()]
            ),
            [],
        )

    def test_human_approval_naming_sha_passes(self) -> None:
        payload = deploy_result(summary=f"merged {DEPLOY_SHA[:12]}; msg_1796408243725767167 approved")
        self.assertEqual(
            result_guard.lint_deploy_ask(
                payload,
                deploy_targets=DEPLOY_TARGETS,
                pr_facts=[merged_fact()],
                human_ids={"msg_1796408243725767167"},
            ),
            [],
        )

    def test_approval_from_non_human_does_not_pass(self) -> None:
        payload = deploy_result(summary=f"merged {DEPLOY_SHA[:12]}; msg_1796408243725767167 approved")
        self.assertEqual(
            len(
                result_guard.lint_deploy_ask(
                    payload, deploy_targets=DEPLOY_TARGETS, pr_facts=[merged_fact()]
                )
            ),
            1,
        )

    def test_merge_to_other_branch_is_ignored(self) -> None:
        self.assertEqual(
            result_guard.lint_deploy_ask(
                deploy_result(),
                deploy_targets=DEPLOY_TARGETS,
                pr_facts=[merged_fact(base="main")],
            ),
            [],
        )

    def test_non_done_status_is_ignored(self) -> None:
        payload = deploy_result(status="needs_input", questions=["unrelated"])
        self.assertEqual(
            result_guard.lint_deploy_ask(
                payload, deploy_targets=DEPLOY_TARGETS, pr_facts=[merged_fact()]
            ),
            [],
        )


class DeployAskRunTests(OrgTestCase):
    """End-to-end: the deploy miss turns the tick into the ask it owed."""

    def setUp(self) -> None:
        super().setUp()
        self.org = Org(
            agents={"main": self.agent},
            projects={
                "upstream-app": ProjectConfig(
                    slug="upstream-app",
                    repo="example-org/UpstreamApp",
                    path=str(self.home),
                    lead="main",
                    deploy_branch="nextdev",
                )
            },
            schedules=[],
            defaults={},
            source=self.home / "system" / "config" / "org.json",
        )

    def _run(self, payload, fact=None):
        message_id = self.enqueue(project="upstream-app")
        inbox.claim(self.conn, "main", 600)
        message = self.message_row(message_id)

        def fake_execute(**kwargs):
            kwargs["usage_path"].write_text("{}", encoding="utf-8")
            kwargs["transcript_path"].write_text("", encoding="utf-8")
            kwargs["log_path"].write_text("", encoding="utf-8")
            kwargs["result_path"].write_text(json.dumps(payload), encoding="utf-8")
            return runner.ExecResult(
                exit_code=0, last_text="", usage={}, timed_out=False, error=None
            )

        with mock.patch.object(runner, "_execute_job", side_effect=fake_execute), \
                mock.patch.object(runner, "_journal"), \
                mock.patch.object(runner, "_persist_memories"), \
                mock.patch.object(runner, "_enqueue_actions"), \
                mock.patch.object(runner, "_queue_email"), \
                mock.patch.object(
                    runner, "_gh_pr_deploy_fact", return_value=fact or merged_fact()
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
        return outcome, run, audits, self.message_row(message_id)

    def test_done_merge_without_ask_cannot_close_clean(self) -> None:
        outcome, run, audits, row = self._run(deploy_result())
        self.assertEqual(outcome.status, "needs_input")
        self.assertIn("run.result_lint", audits)
        stored = json.loads(run["result_json"])
        self.assertEqual(stored["status"], "needs_input")
        self.assertIn("result_lint: deploy ask missing for upstream-app 6bf5c24dd333", stored["summary"])
        self.assertTrue(any(DEPLOY_SHA in q for q in stored["questions"]))
        self.assertEqual(row["state"], "needs_input")

    def test_done_merge_with_question_passes(self) -> None:
        outcome, run, audits, row = self._run(
            deploy_result(questions=["Approve deploying 6bf5c24dd333 to nextdev?"])
        )
        self.assertEqual(outcome.status, "done")
        self.assertNotIn("run.result_lint", audits)
        self.assertEqual(json.loads(run["result_json"])["summary"], "merged UpstreamApp #144 into nextdev")

    def test_done_merge_with_human_approval_passes(self) -> None:
        approval = self.enqueue(subject="deploy approved", body="ok")
        outcome, run, audits, _ = self._run(
            deploy_result(summary=f"merged; human {approval} approved {DEPLOY_SHA[:12]}")
        )
        self.assertEqual(outcome.status, "done")
        self.assertNotIn("run.result_lint", audits)

    def test_done_merge_under_standing_approval_passes(self) -> None:
        self.org.projects["upstream-app-home"] = ProjectConfig(
            slug="upstream-app-home",
            repo="example-org/UpstreamApp",
            lead="main",
            deploy_branch="nextdev",
            deploy_standing_approval=True,
        )
        outcome, run, audits, row = self._run(deploy_result())
        self.assertEqual(outcome.status, "done")
        self.assertNotIn("run.result_lint", audits)
        self.assertEqual(
            json.loads(run["result_json"])["summary"],
            "merged UpstreamApp #144 into nextdev",
        )
        self.assertEqual(row["state"], "done")


REPAIR_LAUNCHER = """#!{python}
import json
import os
import sys
from pathlib import Path

if "--version" in sys.argv:
    print("GitHub Copilot CLI 1.0.129.")
    raise SystemExit(0)
prompt = sys.stdin.read()
calls_file = Path.cwd() / "gate-calls.txt"
with calls_file.open("a", encoding="utf-8") as handle:
    handle.write("call\\n")
attempt = len(calls_file.read_text(encoding="utf-8").splitlines())
result_path = (
    Path.cwd() / "runtime" / "out" / os.environ["AGENTS_RUN_ID"] / "result.json"
)
result_path.parent.mkdir(parents=True, exist_ok=True)


def emit(payload):
    print(json.dumps(payload), flush=True)


emit({{"type": "session.start", "data": {{"sessionId": "sess-gate"}}}})
emit({{"type": "user.message", "data": {{"content": prompt[:4000]}}}})
if attempt == 1:
    emit({{"type": "assistant.message", "data": {{"content": "primary attempt"}}}})
    result_path.write_text(
        json.dumps({{"status": "done", "summary": ""}}), encoding="utf-8"
    )
    emit({{
        "type": "result",
        "timestamp": "2026-12-28T00:00:01Z",
        "exitCode": 0,
        "usage": {{}},
    }})
else:
    emit({{"type": "assistant.message", "data": {{"content": "repair attempt"}}}})
    result_path.write_text(
        json.dumps({{
            "status": "done",
            "summary": "repaired summary",
            "artifacts": [],
            "questions": [],
            "next_actions": [],
            "memories": [],
        }}),
        encoding="utf-8",
    )
    emit({{
        "type": "result",
        "timestamp": "2026-12-28T00:00:02Z",
        "exitCode": 0,
        "usage": {{}},
    }})
"""


class ResultEventGateTests(unittest.TestCase):
    """A shape-check repair must not stream done/exit before validation."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        self.launcher = self.home / "bin" / "copilot"
        self.launcher.parent.mkdir(parents=True)
        self.launcher.write_text(
            REPAIR_LAUNCHER.format(python=sys.executable), encoding="utf-8"
        )
        self.launcher.chmod(0o755)
        self.settings = Settings(
            home=self.home,
            file_env={},
            env={"AGENTS_COPILOT_BIN": str(self.launcher)},
        )
        self.settings.ensure_dirs()
        self.conn = db.connect(self.settings.db_path)
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        self.mailbox = inbox.Mailbox(self.settings.mail_dir)
        self.agent = AgentConfig(name="main", role="Chief of Staff")
        self.org = Org(
            agents={"main": self.agent},
            projects={},
            schedules=[],
            defaults={},
            source=self.home / "system" / "config" / "org.json",
        )

    def test_no_result_event_before_shape_check_and_single_terminal_result(self) -> None:
        message_id = inbox.enqueue(
            self.conn,
            Envelope.from_dict(
                {
                    "to": "main",
                    "from": "human",
                    "type": "task",
                    "subject": "mis-shaped result",
                    "body": "write a result.json",
                }
            ),
            self.mailbox,
            ["main"],
        )
        inbox.claim(self.conn, "main", self.settings.lease_seconds)
        message = self.conn.execute(
            "SELECT * FROM messages WHERE id = ?", (message_id,)
        ).fetchone()
        with mock.patch.object(runner, "_journal"), mock.patch.object(
            runner, "_persist_memories"
        ), mock.patch.object(runner, "_enqueue_actions"), mock.patch.object(
            runner, "_queue_email"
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
        events = [
            {
                "seq": row["seq"],
                "type": row["type"],
                "payload": json.loads(row["payload"]),
            }
            for row in self.conn.execute(
                "SELECT seq, type, payload FROM events WHERE run_id = ? ORDER BY seq",
                (outcome.run_id,),
            ).fetchall()
        ]
        audits = [
            row["action"]
            for row in self.conn.execute(
                "SELECT action FROM audit WHERE target = ? ORDER BY id",
                (outcome.run_id,),
            )
        ]

        # One primary attempt plus exactly one repair attempt.
        calls = (self.home / "gate-calls.txt").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(calls), 2)

        # Recovery still produces the same validated result as before.
        self.assertEqual(outcome.status, "done")
        self.assertEqual(run["status"], "completed")
        self.assertTrue(
            json.loads(run["result_json"])["summary"].startswith("repaired summary")
        )
        self.assertIn("run.result_guard", audits)
        self.assertNotIn("run.result_rejected", audits)

        # The only terminal result event is released after validation/repair.
        results = [
            index for index, event in enumerate(events) if event["type"] == "result"
        ]
        self.assertEqual(len(results), 1, [event["type"] for event in events])
        result_index = results[0]
        self.assertEqual(result_index, len(events) - 1)
        self.assertFalse(events[result_index]["payload"].get("synthetic", False))

        # Validating/repairing are non-terminal indicators; the repair prompt
        # and its tools all precede the single terminal result.
        types = [event["type"] for event in events]
        self.assertIn("run.validating", types)
        self.assertIn("run.repairing", types)
        validating = types.index("run.validating")
        repairing = types.index("run.repairing")
        prompt_index = next(
            index
            for index, event in enumerate(events)
            if event["type"] == "user.message"
            and "failed the supervisor's shape check"
            in (event["payload"].get("data") or {}).get("content", "")
        )
        self.assertLess(validating, repairing)
        self.assertLess(repairing, prompt_index)
        self.assertLess(prompt_index, result_index)
        self.assertEqual(events[result_index]["payload"]["exitCode"], 0)


if __name__ == "__main__":
    unittest.main()
