"""Runner stages legacy: the differential baseline for runner stages v2.

This module holds the decision branches previously stacked inline in
:mod:`agentsctl.runner`, moved to named stage functions without changing their
order or semantics. The default-off ``AGENTS_RUNNER_STAGES_V2`` router returns
these decisions unchanged; shadow mode compares them with the independent
:mod:`agentsctl.runner_stages_v2` stages. The legacy code is retired only after
the flag has been on for a week (Track 4).
"""

from __future__ import annotations

import json

from . import inbox, result_guard, stop_policy
from .models import AgentResult, ValidationError
from .runner_stages_v2 import (
    AnswerSessionPlan,
    ClaimEnqueuePlan,
    OutcomeClassification,
    ResultValidation,
    RetryPlan,
    TurnExecution,
)


def claim_enqueue(
    *,
    result_status: str,
    message_type: str,
    current_state: str | None,
    error: str | None,
    has_answer: bool = False,
):
    message_state = "done"
    if result_status in {"needs_input", "blocked"}:
        message_state = "needs_input"
    elif result_status == "failed":
        message_state = "failed"
    elif has_answer or message_type == "question":
        message_state = "user_answer"
    elif message_type == "report":
        message_state = "user_review"
    finished_elsewhere = False
    if current_state == "cancelled":
        message_state = "cancelled"
        error = error or "cancelled by operator"
    elif current_state == "waiting":
        message_state = "waiting"
    elif current_state is not None and current_state not in ("claimed", "running"):
        message_state = current_state
        finished_elsewhere = current_state in inbox.TERMINAL_STATES
    if message_state in ("waiting", "queued", "claimed", "running"):
        action = "pass"
    elif finished_elsewhere:
        action = "pass"
    elif message_state == "failed":
        action = "fail"
    else:
        action = "set_state"
    return ClaimEnqueuePlan(
        message_state=message_state,
        finished_elsewhere=finished_elsewhere,
        apply=action,
        error=error,
    )


def select_turn_runner(
    *, requested_runner: str | None, agent_runner: str, codex_pilot: bool
):
    mode = requested_runner if requested_runner in {"job", "acp"} else agent_runner
    if codex_pilot:
        mode = "codex"
    return TurnExecution(mode=mode)


def fresh_after_missing_session(*, resume: bool, missing_session: bool) -> bool:
    return bool(resume and missing_session)


def validate_result(
    text: str,
    *,
    result_schema: dict | None = None,
    repo_work: bool = False,
    verify_enforced: bool = False,
    message_type: str | None = None,
):
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        return ResultValidation(None, (f"cannot parse result.json: {exc}",))
    errors = result_guard.validate_result(data)
    if errors:
        return ResultValidation(None, tuple(errors))
    errors = result_guard.schema_errors(data, result_schema or {})
    if errors:
        return ResultValidation(None, tuple(errors))
    errors = result_guard.verify_required_errors(
        data, repo_work=repo_work, enforce=verify_enforced
    )
    if errors:
        return ResultValidation(None, tuple(errors))
    errors = result_guard.answer_required_errors(data, message_type=message_type)
    if errors:
        return ResultValidation(None, tuple(errors))
    try:
        return ResultValidation(AgentResult.from_dict(data), ())
    except ValidationError as exc:
        return ResultValidation(None, (str(exc),))


def classify_outcome(
    *,
    status: str,
    summary: str,
    error: str | None,
    timed_out: bool,
    execution_error: str | None,
    exit_code: int | None,
    timeout: int,
    error_tail: str,
    missing_result: bool,
):
    if timed_out:
        status = "failed"
        error = error or f"timed out after {timeout}s"
        summary = summary or error
    elif execution_error:
        status = "failed"
        error = execution_error
        summary = summary or error
    elif exit_code not in (0, None):
        status = "failed"
        error = f"copilot exited with code {exit_code}" + (
            f": {error_tail}" if error_tail else ""
        )
        summary = summary or error
    return OutcomeClassification(status, error, summary, missing_result)


def classify_stop(
    *,
    status: str,
    execution_stop_cause: str | None,
    exit_code: int | None,
    timed_out: bool,
    log_tail: str,
    missing_result: bool,
) -> str | None:
    stop_cause = execution_stop_cause if status == "failed" else None
    if execution_stop_cause in (stop_policy.TURN_BUDGET, stop_policy.TASK_BUDGET):
        stop_cause = execution_stop_cause
    if stop_cause is None and status == "failed":
        stop_cause = stop_policy.classify_exit(
            exit_code, timed_out=timed_out, log_text=log_tail
        )
    if missing_result:
        stop_cause = None
    return stop_cause


def plan_retry(
    *,
    message_state: str,
    finished_elsewhere: bool,
    stop_cause: str | None,
    sigterm_resume_enabled: bool,
    error: str | None,
    summary: str,
    last_attempt_thinking_400: bool,
    resume: bool,
    session_in_use_attempts: int,
    last_attempt_session_in_use: bool,
    timed_out: bool,
    is_replay_error: bool,
    exit_code: int | None,
    thinking_cause: str,
    session_in_use_cause: str,
):
    error_text = f"{error or ''} {summary}"
    sigterm_candidate = bool(
        message_state == "failed"
        and not finished_elsewhere
        and stop_cause == stop_policy.EXTERNAL_SIGTERM
        and sigterm_resume_enabled
    )
    sigterm_resume = False
    reset_reason = None
    rule = None
    thinking_recovery = False
    session_in_use_recovery = False
    has_detail = False
    if (
        "repeated tool call loop" in error_text
        or "repeated similar tool call loop" in error_text
        or "tool call loop without progress" in error_text
        or "tool call cap reached" in error_text
    ):
        reset_reason = "runaway tool loop or tool cap; starting fresh"
        rule = "runaway_tool_loop"
    elif "event cap exceeded" in error_text:
        reset_reason = "event cap exceeded; starting fresh"
        rule = "event_cap"
    elif last_attempt_thinking_400:
        reset_reason = thinking_cause
        rule = "thinking_400"
        thinking_recovery = True
        has_detail = True
    elif resume and session_in_use_attempts < 1 and last_attempt_session_in_use:
        reset_reason = session_in_use_cause
        rule = "session_in_use"
        session_in_use_recovery = True
        has_detail = True
    elif timed_out and resume:
        reset_reason = "timed out while resuming; starting fresh"
        rule = "timeout_resume"
    elif resume and is_replay_error:
        reset_reason = "provider rejected session replay; starting fresh"
        rule = "replay_error"
    elif sigterm_candidate:
        sigterm_resume = True
        rule = "sigterm_resume"
    elif stop_cause == stop_policy.EXTERNAL_SIGTERM and resume:
        reset_reason = "SIGTERM requeue-resume disabled; starting fresh"
        rule = "sigterm_disabled"
    elif resume and exit_code == -15:
        reset_reason = "run terminated while resuming; starting fresh"
        rule = "resume_exit"
    reset_session = bool(message_state == "failed" and reset_reason and not finished_elsewhere)
    error_out = error
    if reset_session:
        if has_detail:
            error_out = f"{reset_reason}; cleared session; retrying fresh"
        else:
            error_out = (error or "run failed") + " | cleared session; retrying fresh"
    return RetryPlan(
        sigterm_resume=sigterm_resume,
        reset_session=reset_session,
        reset_reason=reset_reason,
        rule=rule,
        thinking_recovery=thinking_recovery,
        session_in_use_recovery=session_in_use_recovery,
        has_detail=has_detail,
        error=error_out,
    )


def verify_gate(
    *, status: str, repo_work: bool, verify_enforced: bool, verify: str | None
) -> bool:
    return bool(status == "done" and repo_work and verify_enforced and not verify)


def verify_outcome_status(*, status: str, exit_code: int | None) -> str:
    if exit_code not in (0, None) and status != "failed":
        return "failed"
    return status


def verify_failure_reason(*, exit_code: int | None, command: str) -> str:
    return f"verify command failed (exit {exit_code}): {command}"


def question_event(
    *,
    result_status: str,
    has_questions: bool,
    message_state: str,
    message_type: str,
    external_sender: bool,
    question_asked: bool,
    review_notified: bool,
    answer_notified: bool = False,
) -> str:
    if result_status in {"needs_input", "blocked"} and has_questions:
        if question_asked:
            return ""
        return "needs_input"
    if result_status in {"needs_input", "blocked"}:
        if review_notified:
            return ""
        return "user_review"
    if message_state == "user_answer":
        if answer_notified:
            return ""
        return "user_answer"
    if message_state == "user_review":
        if review_notified:
            return ""
        return "user_review"
    if message_state == "dead":
        return "failed"
    if message_type in {"report", "escalation"}:
        return "escalation" if message_type == "escalation" else "report"
    if message_state == "done" and external_sender:
        return "done"
    return ""


def answer_session_plan(*, session_id: str | None, native_available: bool):
    resumed = bool(native_available)
    if resumed:
        fallback = None
    elif session_id:
        fallback = f"native session {session_id} no longer exists"
    else:
        fallback = "the run recorded no session id"
    return AnswerSessionPlan(
        resumable=resumed,
        path="resume" if resumed else "fresh",
        session=session_id if resumed else None,
        fallback=fallback,
    )
