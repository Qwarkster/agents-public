"""Tests for runner stages v2: one class per named stage plus the router."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from system.agentsctl import runner_router, runner_stages_legacy as legacy
from system.agentsctl import runner_stages_v2 as v2
from system.agentsctl import shadow


def _valid_result(**overrides) -> dict:
    payload = {
        "status": "done",
        "summary": "shipped the thing",
        "artifacts": [{"type": "pr", "url": "https://example.test/pr/1", "description": "PR"}],
        "questions": [],
        "next_actions": [],
        "memories": [],
    }
    payload.update(overrides)
    return payload


class ClaimEnqueueStageTests(unittest.TestCase):
    def test_claim_enqueue_to_terminal_state(self) -> None:
        cases = [
            ({"result_status": "done", "message_type": "task", "current_state": "running", "error": None}, "done", "set_state", False, None),
            ({"result_status": "done", "message_type": "report", "current_state": "running", "error": None}, "user_review", "set_state", False, None),
            ({"result_status": "done", "message_type": "question", "current_state": "running", "error": None}, "user_answer", "set_state", False, None),
            ({"result_status": "done", "message_type": "task", "current_state": "running", "error": None, "has_answer": True}, "user_answer", "set_state", False, None),
            ({"result_status": "done", "message_type": "task", "current_state": "running", "error": None, "has_answer": False}, "done", "set_state", False, None),
            ({"result_status": "needs_input", "message_type": "task", "current_state": "running", "error": None}, "needs_input", "set_state", False, None),
            ({"result_status": "blocked", "message_type": "task", "current_state": "running", "error": None}, "needs_input", "set_state", False, None),
            ({"result_status": "failed", "message_type": "task", "current_state": "running", "error": "boom"}, "failed", "fail", False, "boom"),
            ({"result_status": "done", "message_type": "task", "current_state": "cancelled", "error": None}, "cancelled", "set_state", False, "cancelled by operator"),
            ({"result_status": "done", "message_type": "task", "current_state": "waiting", "error": None}, "waiting", "pass", False, None),
            ({"result_status": "done", "message_type": "task", "current_state": "done", "error": None}, "done", "pass", True, None),
            ({"result_status": "done", "message_type": "task", "current_state": "dead", "error": None}, "dead", "pass", True, None),
            ({"result_status": "done", "message_type": "task", "current_state": None, "error": None}, "done", "set_state", False, None),
        ]
        for kwargs, state, action, elsewhere, error in cases:
            with self.subTest(kwargs=kwargs):
                plan = v2.claim_enqueue(**kwargs)
                self.assertEqual(plan.message_state, state)
                self.assertEqual(plan.apply, action)
                self.assertEqual(plan.finished_elsewhere, elsewhere)
                self.assertEqual(plan.error, error)
                self.assertEqual(plan, legacy.claim_enqueue(**kwargs))


class TurnExecutionStageTests(unittest.TestCase):
    def test_turn_execution_mode_and_missing_session(self) -> None:
        self.assertEqual(
            v2.select_turn_runner(
                requested_runner="job", agent_runner="acp", codex_pilot=False
            ).mode,
            "job",
        )
        self.assertEqual(
            v2.select_turn_runner(
                requested_runner="acp", agent_runner="job", codex_pilot=False
            ).mode,
            "acp",
        )
        self.assertEqual(
            v2.select_turn_runner(
                requested_runner="weird", agent_runner="job", codex_pilot=False
            ).mode,
            "job",
        )
        self.assertEqual(
            v2.select_turn_runner(
                requested_runner="job", agent_runner="job", codex_pilot=True
            ).mode,
            "codex",
        )
        self.assertTrue(
            v2.fresh_after_missing_session(resume=True, missing_session=True)
        )
        self.assertFalse(
            v2.fresh_after_missing_session(resume=False, missing_session=True)
        )
        self.assertFalse(
            v2.fresh_after_missing_session(resume=True, missing_session=False)
        )
        for requested, agent_runner, pilot in (
            ("job", "acp", False),
            ("acp", "job", False),
            ("bad", "acp", False),
            ("job", "job", True),
        ):
            self.assertEqual(
                v2.select_turn_runner(
                    requested_runner=requested,
                    agent_runner=agent_runner,
                    codex_pilot=pilot,
                ),
                legacy.select_turn_runner(
                    requested_runner=requested,
                    agent_runner=agent_runner,
                    codex_pilot=pilot,
                ),
            )


class ResultValidationStageTests(unittest.TestCase):
    def test_result_validation_checks_shape_schema_and_verify(self) -> None:
        valid = json.dumps(_valid_result())
        ok = v2.validate_result(valid)
        self.assertEqual(ok.errors, ())
        self.assertEqual(ok.result.status, "done")

        bad = v2.validate_result(json.dumps({"status": "done"}))
        self.assertIsNone(bad.result)
        self.assertTrue(bad.errors)

        schema = {"findings": "array"}
        missing = v2.validate_result(valid, result_schema=schema)
        self.assertIsNone(missing.result)
        self.assertTrue(missing.errors)

        no_verify = v2.validate_result(valid, repo_work=True, verify_enforced=True)
        self.assertIsNone(no_verify.result)
        self.assertTrue(no_verify.errors)

        parse = v2.validate_result("{not json")
        self.assertIsNone(parse.result)
        self.assertIn("cannot parse result.json", parse.errors[0])

        missing_answer = v2.validate_result(valid, message_type="question")
        self.assertIsNone(missing_answer.result)
        self.assertIn("answer is required", missing_answer.errors[0])
        answered = json.dumps({**_valid_result(), "answer": {"body": "42"}})
        ok_answer = v2.validate_result(answered, message_type="question")
        self.assertEqual(ok_answer.errors, ())
        self.assertEqual(ok_answer.result.answer["body"], "42")
        # An answer on a non-question result is accepted (implied question).
        self.assertEqual(v2.validate_result(answered).errors, ())

        for kwargs in (
            {},
            {"result_schema": schema},
            {"repo_work": True, "verify_enforced": True},
            {"message_type": "question"},
        ):
            self.assertEqual(
                v2.validate_result(valid, **kwargs),
                legacy.validate_result(valid, **kwargs),
            )
        self.assertEqual(
            v2.validate_result(answered, message_type="question"),
            legacy.validate_result(answered, message_type="question"),
        )


class ResultClassificationStageTests(unittest.TestCase):
    def test_result_classification_outcome_and_stop_cause(self) -> None:
        base = dict(
            status="done",
            summary="ok",
            error=None,
            timed_out=False,
            execution_error=None,
            exit_code=0,
            timeout=10,
            error_tail="",
            missing_result=False,
        )
        self.assertEqual(v2.classify_outcome(**base).status, "done")

        timed = v2.classify_outcome(**{**base, "timed_out": True})
        self.assertEqual(timed.status, "failed")
        self.assertIn("timed out after 10s", timed.error)

        errored = v2.classify_outcome(
            **{**base, "execution_error": "loop cap reached"}
        )
        self.assertEqual(errored.status, "failed")
        self.assertEqual(errored.error, "loop cap reached")

        exited = v2.classify_outcome(**{**base, "exit_code": 1, "error_tail": "boom"})
        self.assertEqual(exited.status, "failed")
        self.assertIn("copilot exited with code 1: boom", exited.error)

        stop_base = dict(
            status="failed",
            execution_stop_cause=None,
            exit_code=137,
            timed_out=False,
            log_tail="killed",
            missing_result=False,
        )
        self.assertIsNotNone(v2.classify_stop(**stop_base))
        self.assertEqual(
            v2.classify_stop(**{**stop_base, "execution_stop_cause": "turn_budget"}),
            "turn_budget",
        )
        self.assertIsNone(v2.classify_stop(**{**stop_base, "missing_result": True}))

        for kwargs in (base, {**base, "timed_out": True}, {**base, "exit_code": 2, "error_tail": "x"}):
            self.assertEqual(
                v2.classify_outcome(**kwargs), legacy.classify_outcome(**kwargs)
            )
        for extra in ({}, {"missing_result": True}, {"execution_stop_cause": "task_budget"}):
            kwargs = {**stop_base, **extra}
            self.assertEqual(
                v2.classify_stop(**kwargs), legacy.classify_stop(**kwargs)
            )


class VerifyRetryFailStageTests(unittest.TestCase):
    def _retry(self, **overrides):
        payload = dict(
            message_state="failed",
            finished_elsewhere=False,
            stop_cause=None,
            sigterm_resume_enabled=True,
            error=None,
            summary="",
            last_attempt_thinking_400=False,
            resume=False,
            session_in_use_attempts=0,
            last_attempt_session_in_use=False,
            timed_out=False,
            is_replay_error=False,
            exit_code=1,
            thinking_cause="provider 400: thinking blocks were not passed back",
            session_in_use_cause="session already in use; starting fresh",
        )
        payload.update(overrides)
        return payload

    def test_verify_retry_fail_plan_and_verify_gate(self) -> None:
        sigterm = v2.plan_retry(
            **self._retry(stop_cause="external_sigterm", resume=True)
        )
        self.assertTrue(sigterm.sigterm_resume)
        self.assertFalse(sigterm.reset_session)

        loop = v2.plan_retry(**self._retry(error="repeated tool call loop"))
        self.assertTrue(loop.reset_session)
        self.assertEqual(loop.rule, "runaway_tool_loop")
        self.assertIn("cleared session", loop.error)

        thinking = v2.plan_retry(**self._retry(last_attempt_thinking_400=True))
        self.assertTrue(thinking.thinking_recovery)
        self.assertEqual(thinking.rule, "thinking_400")
        self.assertTrue(thinking.has_detail)

        in_use = v2.plan_retry(
            **self._retry(
                resume=True, last_attempt_session_in_use=True, error="in use"
            )
        )
        self.assertTrue(in_use.session_in_use_recovery)
        self.assertEqual(in_use.rule, "session_in_use")

        timeout = v2.plan_retry(**self._retry(resume=True, timed_out=True))
        self.assertEqual(timeout.rule, "timeout_resume")
        replay = v2.plan_retry(**self._retry(resume=True, is_replay_error=True))
        self.assertEqual(replay.rule, "replay_error")
        disabled = v2.plan_retry(
            **self._retry(
                stop_cause="external_sigterm",
                sigterm_resume_enabled=False,
                resume=True,
            )
        )
        self.assertEqual(disabled.rule, "sigterm_disabled")
        killed = v2.plan_retry(**self._retry(resume=True, exit_code=-15))
        self.assertEqual(killed.rule, "resume_exit")
        none = v2.plan_retry(**self._retry(exit_code=0))
        self.assertFalse(none.reset_session)
        self.assertIsNone(none.rule)

        self.assertTrue(
            v2.verify_gate(
                status="done", repo_work=True, verify_enforced=True, verify=None
            )
        )
        self.assertFalse(
            v2.verify_gate(
                status="done", repo_work=True, verify_enforced=True, verify="true"
            )
        )
        self.assertEqual(v2.verify_outcome_status(status="done", exit_code=1), "failed")
        self.assertEqual(v2.verify_outcome_status(status="failed", exit_code=1), "failed")
        self.assertEqual(v2.verify_outcome_status(status="done", exit_code=0), "done")
        self.assertIn(
            "verify command failed (exit 2): make test",
            v2.verify_failure_reason(exit_code=2, command="make test"),
        )

        for payload in (
            self._retry(error="repeated tool call loop"),
            self._retry(last_attempt_thinking_400=True),
            self._retry(resume=True, timed_out=True),
            self._retry(stop_cause="external_sigterm", resume=True),
            self._retry(),
        ):
            self.assertEqual(
                v2.plan_retry(**payload), legacy.plan_retry(**payload)
            )


class QuestionAnswerResumeStageTests(unittest.TestCase):
    def _event(self, **overrides):
        payload = dict(
            result_status="done",
            has_questions=False,
            message_state="done",
            message_type="task",
            external_sender=False,
            question_asked=False,
            review_notified=False,
        )
        payload.update(overrides)
        return payload

    def test_question_answer_resume_event_and_answer_plan(self) -> None:
        self.assertEqual(
            v2.question_event(**self._event(result_status="needs_input", has_questions=True)),
            "needs_input",
        )
        self.assertEqual(
            v2.question_event(
                **self._event(
                    result_status="needs_input",
                    has_questions=True,
                    question_asked=True,
                )
            ),
            "",
        )
        self.assertEqual(
            v2.question_event(**self._event(result_status="blocked", has_questions=False)),
            "user_review",
        )
        self.assertEqual(
            v2.question_event(
                **self._event(result_status="blocked", review_notified=True)
            ),
            "",
        )
        self.assertEqual(
            v2.question_event(**self._event(message_state="user_review")),
            "user_review",
        )
        self.assertEqual(
            v2.question_event(**self._event(message_state="user_answer")),
            "user_answer",
        )
        self.assertEqual(
            v2.question_event(
                **self._event(message_state="user_answer", answer_notified=True)
            ),
            "",
        )
        self.assertEqual(
            v2.question_event(**self._event(message_state="dead")), "failed"
        )
        self.assertEqual(
            v2.question_event(**self._event(message_type="report")), "report"
        )
        self.assertEqual(
            v2.question_event(**self._event(message_type="escalation")),
            "escalation",
        )
        self.assertEqual(
            v2.question_event(**self._event(external_sender=True)), "done"
        )
        self.assertEqual(v2.question_event(**self._event()), "")

        resume = v2.answer_session_plan(session_id="s1", native_available=True)
        self.assertTrue(resume.resumable)
        self.assertEqual(resume.path, "resume")
        self.assertEqual(resume.session, "s1")
        self.assertIsNone(resume.fallback)
        fresh = v2.answer_session_plan(session_id="s1", native_available=False)
        self.assertFalse(fresh.resumable)
        self.assertEqual(fresh.path, "fresh")
        self.assertIn("no longer exists", fresh.fallback)
        no_session = v2.answer_session_plan(session_id=None, native_available=False)
        self.assertIn("no session id", no_session.fallback)

        for payload in (
            self._event(result_status="needs_input", has_questions=True),
            self._event(result_status="needs_input", has_questions=True, question_asked=True),
            self._event(result_status="needs_input", has_questions=False),
            self._event(message_state="user_review"),
            self._event(message_state="user_answer"),
            self._event(message_state="user_answer", answer_notified=True),
            self._event(message_state="dead"),
            self._event(message_type="escalation"),
            self._event(external_sender=True),
            self._event(),
        ):
            self.assertEqual(
                v2.question_event(**payload), legacy.question_event(**payload)
            )
        for kwargs in (
            {"session_id": "s1", "native_available": True},
            {"session_id": "s1", "native_available": False},
            {"session_id": None, "native_available": False},
        ):
            self.assertEqual(
                v2.answer_session_plan(**kwargs), legacy.answer_session_plan(**kwargs)
            )


class RunnerRouterTests(unittest.TestCase):
    def test_default_off_returns_legacy_without_calling_v2(self) -> None:
        with mock.patch.dict("os.environ", {}, clear=True):
            self.assertEqual(runner_router.flag_mode(), "off")
        self.assertEqual(runner_router.flag_mode({}), "off")
        self.assertEqual(runner_router.flag_mode({"AGENTS_RUNNER_STAGES_V2": "bogus"}), "off")
        candidate_called = []
        result = runner_router.decide(
            "claim_enqueue",
            lambda: "legacy",
            lambda: candidate_called.append(True) or "v2",
            env={},
        )
        self.assertEqual(result, "legacy")
        self.assertEqual(candidate_called, [])

    def test_shadow_logs_hashes_only_and_returns_legacy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            result = runner_router.decide(
                "result_validation",
                lambda: {"status": "done", "summary": "secret summary"},
                lambda: {"status": "done", "summary": "secret summary"},
                home=home,
                agent="ops",
                run_id="run_x",
                env={"AGENTS_RUNNER_STAGES_V2": "shadow"},
            )
            self.assertEqual(result["summary"], "secret summary")
            records = shadow.read_records(home, shadow.STAGE_RUNNER_STAGES_V2)
            self.assertEqual(len(records), 1)
            record = records[0]
            self.assertEqual(record["stage"], shadow.STAGE_RUNNER_STAGES_V2)
            self.assertEqual(record["step"], "result_validation")
            self.assertTrue(record["matched"])
            self.assertEqual(len(record["legacy_sha256"]), 64)
            self.assertEqual(record["legacy_sha256"], record["candidate_sha256"])
            text = json.dumps(record)
            self.assertNotIn("secret summary", text)
            self.assertIn(shadow.STAGE_RUNNER_STAGES_V2, shadow.KNOWN_STAGES)

    def test_shadow_records_mismatch_and_exception_as_unmatched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            result = runner_router.decide(
                "verify_retry_fail",
                lambda: "legacy",
                lambda: "different",
                home=home,
                env={"AGENTS_RUNNER_STAGES_V2": "shadow"},
            )
            self.assertEqual(result, "legacy")
            records = shadow.read_records(home, shadow.STAGE_RUNNER_STAGES_V2)
            self.assertFalse(records[0]["matched"])

            def boom():
                raise RuntimeError("boom")

            result = runner_router.decide(
                "verify_retry_fail",
                lambda: "legacy",
                boom,
                home=home,
                env={"AGENTS_RUNNER_STAGES_V2": "shadow"},
            )
            self.assertEqual(result, "legacy")
            records = shadow.read_records(home, shadow.STAGE_RUNNER_STAGES_V2)
            self.assertEqual(records[-1]["error"], "RuntimeError")
            self.assertFalse(records[-1]["matched"])

    def test_on_fallback_records_bounded_signal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            self.assertEqual(
                runner_router.decide(
                    "claim_enqueue",
                    lambda: "legacy",
                    lambda: "v2",
                    home=home,
                    agent="ops",
                    run_id="run_on",
                    op="claim",
                    env={"AGENTS_RUNNER_STAGES_V2": "on"},
                ),
                "v2",
            )
            self.assertEqual(
                shadow.read_records(home, shadow.STAGE_ROUTER_FALLBACK), []
            )

            def boom():
                raise RuntimeError("boom")

            self.assertEqual(
                runner_router.decide(
                    "claim_enqueue",
                    lambda: "legacy",
                    boom,
                    home=home,
                    agent="ops",
                    run_id="run_on",
                    op="claim",
                    env={"AGENTS_RUNNER_STAGES_V2": "on"},
                ),
                "legacy",
            )
            records = shadow.read_records(home, shadow.STAGE_ROUTER_FALLBACK)
            self.assertEqual(len(records), 1)
            record = records[0]
            self.assertEqual(record["event"], "on_fallback")
            self.assertEqual(record["router"], "runner")
            self.assertEqual(record["shadow_stage"], shadow.STAGE_RUNNER_STAGES_V2)
            self.assertEqual(record["error"], "RuntimeError")
            self.assertEqual(record["agent"], "ops")
            self.assertEqual(record["run_id"], "run_on")
            self.assertEqual(record["op"], "claim")
            self.assertIn(shadow.STAGE_ROUTER_FALLBACK, shadow.KNOWN_STAGES)

    def test_on_returns_candidate_and_falls_back_on_error(self) -> None:
        self.assertEqual(
            runner_router.decide(
                "claim_enqueue",
                lambda: "legacy",
                lambda: "v2",
                env={"AGENTS_RUNNER_STAGES_V2": "on"},
            ),
            "v2",
        )

        def boom():
            raise RuntimeError("boom")

        self.assertEqual(
            runner_router.decide(
                "claim_enqueue",
                lambda: "legacy",
                boom,
                env={"AGENTS_RUNNER_STAGES_V2": "on"},
            ),
            "legacy",
        )


if __name__ == "__main__":
    unittest.main()
