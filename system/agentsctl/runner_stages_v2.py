"""Runner stages v2: named, individually testable run lifecycle decisions.

Track 3 phase 4 lifts the stacked decision branches from
:mod:`agentsctl.runner` into six named stages behind the default-off
``AGENTS_RUNNER_STAGES_V2`` router flag:

* ``claim_enqueue`` - the terminal message state and the apply action
  (docs/behaviour-contract.md section 1).
* ``turn_execution`` - job/acp/codex runner selection and the missing-session
  fresh retry.
* ``result_validation`` - fatal shape, opt-in schema and required-verify checks
  (contract section 2).
* ``result_classification`` - failed/timed-out/exit outcome and stop cause
  (contract section 2).
* ``verify_retry_fail`` - verify gate/status and the session reset retry plan
  (contract sections 1 and 2).
* ``question_answer_resume`` - needs_input notification selection and the human
  answer resume/fresh plan (contract section 1).

Every stage function is pure: it takes primitives and returns frozen dataclasses,
touches no database, file, process or network and never reads configuration.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from . import inbox, result_guard, stop_policy
from .models import AgentResult, ValidationError

# ---------------------------------------------------------------------------
# 1. claim/enqueue
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ClaimEnqueuePlan:
    message_state: str
    finished_elsewhere: bool
    apply: str
    error: str | None


def claim_enqueue(
    *,
    result_status: str,
    message_type: str,
    current_state: str | None,
    error: str | None,
    has_answer: bool = False,
) -> ClaimEnqueuePlan:
    """Decide the message's final state and how the runner applies it."""
    state = "done"
    if result_status in {"needs_input", "blocked"}:
        state = "needs_input"
    elif result_status == "failed":
        state = "failed"
    elif has_answer or message_type == "question":
        # A dedicated answer parks in its own pending state so the panel's
        # Answer tab is separate from report reviews (user_review).
        state = "user_answer"
    elif message_type == "report":
        state = "user_review"
    finished_elsewhere = False
    if current_state == "cancelled":
        state = "cancelled"
        error = error or "cancelled by operator"
    elif current_state == "waiting":
        state = "waiting"
    elif current_state is not None and current_state not in ("claimed", "running"):
        state = current_state
        finished_elsewhere = current_state in inbox.TERMINAL_STATES
    if state in ("waiting", "queued", "claimed", "running") or finished_elsewhere:
        action = "pass"
    elif state == "failed":
        action = "fail"
    else:
        action = "set_state"
    return ClaimEnqueuePlan(
        message_state=state,
        finished_elsewhere=finished_elsewhere,
        apply=action,
        error=error,
    )


@dataclass(frozen=True)
class TurnExecution:
    mode: str
    fresh_after_missing_session: bool = False


def select_turn_runner(
    *, requested_runner: str | None, agent_runner: str, codex_pilot: bool
) -> TurnExecution:
    """Pick the turn execution mode: refs runner, lane runner then codex pilot."""
    mode = requested_runner if requested_runner in {"job", "acp"} else agent_runner
    if codex_pilot:
        mode = "codex"
    return TurnExecution(mode=mode)


def fresh_after_missing_session(*, resume: bool, missing_session: bool) -> bool:
    """Whether a missing stored session falls back to a fresh job turn."""
    return bool(resume and missing_session)


# ---------------------------------------------------------------------------
# 3. result validation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ResultValidation:
    result: AgentResult | None
    errors: tuple[str, ...]


def validate_result(
    text: str,
    *,
    result_schema: dict | None = None,
    repo_work: bool = False,
    verify_enforced: bool = False,
    message_type: str | None = None,
) -> ResultValidation:
    """Parse and validate result.json: shape, schema, verify, answer requirement."""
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


# ---------------------------------------------------------------------------
# 4. result classification
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OutcomeClassification:
    status: str
    error: str | None
    summary: str
    missing_result: bool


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
) -> OutcomeClassification:
    """Apply timeout, execution error and exit-code failures to a result."""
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
    """Classify the run stop cause under contract section 2."""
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


# ---------------------------------------------------------------------------
# 5. verify/retry/fail
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RetryPlan:
    sigterm_resume: bool
    reset_session: bool
    reset_reason: str | None
    rule: str | None
    thinking_recovery: bool
    session_in_use_recovery: bool
    has_detail: bool
    error: str | None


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
) -> RetryPlan:
    """Decide SIGTERM requeue-resume and one bounded fresh-session retry."""
    error_text = f"{error or ''} {summary}"
    sigterm_candidate = bool(
        message_state == "failed"
        and not finished_elsewhere
        and stop_cause == stop_policy.EXTERNAL_SIGTERM
        and sigterm_resume_enabled
    )
    sigterm_resume = False
    reason: str | None = None
    rule: str | None = None
    thinking_recovery = False
    session_in_use_recovery = False
    has_detail = False
    if (
        "repeated tool call loop" in error_text
        or "repeated similar tool call loop" in error_text
        or "tool call loop without progress" in error_text
        or "tool call cap reached" in error_text
    ):
        reason = "runaway tool loop or tool cap; starting fresh"
        rule = "runaway_tool_loop"
    elif "event cap exceeded" in error_text:
        reason = "event cap exceeded; starting fresh"
        rule = "event_cap"
    elif last_attempt_thinking_400:
        reason = thinking_cause
        rule = "thinking_400"
        thinking_recovery = True
        has_detail = True
    elif resume and session_in_use_attempts < 1 and last_attempt_session_in_use:
        reason = session_in_use_cause
        rule = "session_in_use"
        session_in_use_recovery = True
        has_detail = True
    elif timed_out and resume:
        reason = "timed out while resuming; starting fresh"
        rule = "timeout_resume"
    elif resume and is_replay_error:
        reason = "provider session replay/disposal; starting fresh"
        rule = "replay_error"
    elif sigterm_candidate:
        sigterm_resume = True
        rule = "sigterm_resume"
    elif stop_cause == stop_policy.EXTERNAL_SIGTERM and resume:
        reason = "SIGTERM requeue-resume disabled; starting fresh"
        rule = "sigterm_disabled"
    elif resume and exit_code == -15:
        reason = "run terminated while resuming; starting fresh"
        rule = "resume_exit"
    reset_session = bool(message_state == "failed" and reason and not finished_elsewhere)
    error_out = error
    if reset_session:
        if has_detail:
            error_out = f"{reason}; cleared session; retrying fresh"
        else:
            error_out = (error or "run failed") + " | cleared session; retrying fresh"
    return RetryPlan(
        sigterm_resume=sigterm_resume,
        reset_session=reset_session,
        reset_reason=reason,
        rule=rule,
        thinking_recovery=thinking_recovery,
        session_in_use_recovery=session_in_use_recovery,
        has_detail=has_detail,
        error=error_out,
    )


def verify_gate(
    *, status: str, repo_work: bool, verify_enforced: bool, verify: str | None
) -> bool:
    """True when a done repo-work result lacks a required verify command."""
    return bool(status == "done" and repo_work and verify_enforced and not verify)


def verify_outcome_status(*, status: str, exit_code: int | None) -> str:
    """A failing verify ends the run failed unless it already is failed."""
    if exit_code not in (0, None) and status != "failed":
        return "failed"
    return status


def verify_failure_reason(*, exit_code: int | None, command: str) -> str:
    return f"verify command failed (exit {exit_code}): {command}"


# ---------------------------------------------------------------------------
# 6. question/answer resume
# ---------------------------------------------------------------------------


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
    """Pick the outbound email event for a finished run ('' means none)."""
    if result_status in {"needs_input", "blocked"} and has_questions:
        return "" if question_asked else "needs_input"
    if result_status in {"needs_input", "blocked"}:
        return "" if review_notified else "user_review"
    if message_state == "user_answer":
        return "" if answer_notified else "user_answer"
    if message_state == "user_review":
        return "" if review_notified else "user_review"
    if message_state == "dead":
        return "failed"
    if message_type in {"report", "escalation"}:
        return "escalation" if message_type == "escalation" else "report"
    if message_state == "done" and external_sender:
        return "done"
    return ""


@dataclass(frozen=True)
class AnswerSessionPlan:
    resumable: bool
    path: str
    session: str | None
    fallback: str | None


def answer_session_plan(
    *, session_id: str | None, native_available: bool
) -> AnswerSessionPlan:
    """Resume a live stored session, else requeue a fresh run with a reason."""
    if native_available:
        return AnswerSessionPlan(True, "resume", session_id, None)
    if session_id:
        fallback = f"native session {session_id} no longer exists"
    else:
        fallback = "the run recorded no session id"
    return AnswerSessionPlan(False, "fresh", None, fallback)
