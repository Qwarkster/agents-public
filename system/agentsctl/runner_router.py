"""Default-off router flag for the runner stages v2 switch (Track 3 phase 4).

``AGENTS_RUNNER_STAGES_V2`` selects which implementation answers the six named
runner stage decisions:

* unset/``off`` (default): the extracted legacy stage functions in
  :mod:`agentsctl.runner_stages_legacy` decide; the v2 stages are not called.
* ``shadow``: both decide, the legacy decision is returned unchanged, and one
  keys-and-hashes-only comparison line is appended to
  ``runtime/usage/shadow/runner_stages_v2.jsonl`` (stage name, legacy and v2
  decision digests, matched bool, exception class - never result text, summary,
  questions or message bodies), so a host-day shadow can compare without
  flipping behaviour.
* ``on``: the pure stages in :mod:`agentsctl.runner_stages_v2` decide; a v2
  exception falls back to the legacy decision and appends one bounded
  ``router_fallback`` line to ``runtime/usage/shadow/router_fallback.jsonl``.

The router is the only place the flag is read; no ``org.json`` key is added and
the legacy stages stay in the tree until a later retire PR.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
from pathlib import Path

from . import runner_stages_legacy as legacy
from . import runner_stages_v2 as v2
from . import shadow

ENV_FLAG = "AGENTS_RUNNER_STAGES_V2"
MODE_OFF = "off"
MODE_SHADOW = "shadow"
MODE_ON = "on"
STAGE = shadow.STAGE_RUNNER_STAGES_V2
STAGES = (
    "claim_enqueue",
    "turn_execution",
    "result_validation",
    "result_classification",
    "verify_retry_fail",
    "question_answer_resume",
)
_OFF_VALUES = frozenset({"", "off", "false", "0", "no"})
_SHADOW_VALUES = frozenset({"shadow", "audit", "warn", "warning"})
_ON_VALUES = frozenset({"on", "true", "1", "yes", "enforce"})


def flag_mode(env: dict | None = None) -> str:
    """Normalized router mode; unknown or unset values default to off."""
    source = os.environ if env is None else env
    raw = str(source.get(ENV_FLAG) or "").strip().lower()
    if raw in _OFF_VALUES:
        return MODE_OFF
    if raw in _SHADOW_VALUES:
        return MODE_SHADOW
    if raw in _ON_VALUES:
        return MODE_ON
    return MODE_OFF


def _stable(value) -> str:
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        value = dataclasses.asdict(value)
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)


def _digest(value) -> str:
    return hashlib.sha256(_stable(value).encode("utf-8")).hexdigest()


def shadow_record(
    *,
    step: str,
    legacy_value=None,
    candidate=None,
    error: str = "",
    op: str = "",
) -> dict:
    """Build one keys-and-hashes-only comparison row for the shadow log."""
    record = {
        "step": str(step or ""),
        "legacy_sha256": _digest(legacy_value),
        "candidate_sha256": "" if candidate is None else _digest(candidate),
        "matched": not error and legacy_value == candidate,
    }
    if op:
        record["op"] = str(op)
    if error:
        record["error"] = error
    return record


def decide(
    step: str,
    legacy_call,
    candidate_call,
    *,
    home: Path | str | None = None,
    agent: str = "",
    run_id: str = "",
    env: dict | None = None,
    op: str = "",
):
    """Route one named stage decision according to the default-off flag."""
    mode = flag_mode(env)
    if mode == MODE_OFF:
        return legacy_call()
    error = ""
    candidate = None
    try:
        candidate = candidate_call()
    except Exception as exc:  # shadow never changes the delivered decision
        error = type(exc).__name__
    if mode == MODE_ON:
        if not error:
            return candidate
        shadow.record_router_fallback(
            home,
            router="runner",
            shadow_stage=STAGE,
            error=error,
            agent=agent,
            run_id=run_id,
            op=op,
        )
        return legacy_call()
    legacy_value = legacy_call()
    record = shadow_record(
        step=step,
        legacy_value=legacy_value,
        candidate=candidate,
        error=error,
        op=op,
    )
    record["agent"] = str(agent or "")
    record["run_id"] = str(run_id or "")
    if home is not None:
        shadow.write_record(Path(home), STAGE, record)
    return legacy_value


# ---------------------------------------------------------------------------
# Per-stage convenience wrappers: runner calls these; the flag lives here.
# ---------------------------------------------------------------------------


def claim_enqueue(
    *, home=None, agent: str = "", run_id: str = "", env: dict | None = None, **kwargs
):
    return decide(
        "claim_enqueue",
        lambda: legacy.claim_enqueue(**kwargs),
        lambda: v2.claim_enqueue(**kwargs),
        home=home,
        agent=agent,
        run_id=run_id,
        env=env,
    )


def select_turn_runner(
    *, home=None, agent: str = "", run_id: str = "", env: dict | None = None, **kwargs
):
    return decide(
        "turn_execution",
        lambda: legacy.select_turn_runner(**kwargs),
        lambda: v2.select_turn_runner(**kwargs),
        home=home,
        agent=agent,
        run_id=run_id,
        env=env,
        op="select_mode",
    )


def fresh_after_missing_session(
    *, home=None, agent: str = "", run_id: str = "", env: dict | None = None, **kwargs
) -> bool:
    return decide(
        "turn_execution",
        lambda: legacy.fresh_after_missing_session(**kwargs),
        lambda: v2.fresh_after_missing_session(**kwargs),
        home=home,
        agent=agent,
        run_id=run_id,
        env=env,
        op="fresh_after_missing_session",
    )


def validate_result(
    text,
    *,
    home=None,
    agent: str = "",
    run_id: str = "",
    env: dict | None = None,
    **kwargs,
):
    return decide(
        "result_validation",
        lambda: legacy.validate_result(text, **kwargs),
        lambda: v2.validate_result(text, **kwargs),
        home=home,
        agent=agent,
        run_id=run_id,
        env=env,
    )


def classify_outcome(
    *, home=None, agent: str = "", run_id: str = "", env: dict | None = None, **kwargs
):
    return decide(
        "result_classification",
        lambda: legacy.classify_outcome(**kwargs),
        lambda: v2.classify_outcome(**kwargs),
        home=home,
        agent=agent,
        run_id=run_id,
        env=env,
        op="outcome",
    )


def classify_stop(
    *, home=None, agent: str = "", run_id: str = "", env: dict | None = None, **kwargs
):
    return decide(
        "result_classification",
        lambda: legacy.classify_stop(**kwargs),
        lambda: v2.classify_stop(**kwargs),
        home=home,
        agent=agent,
        run_id=run_id,
        env=env,
        op="stop",
    )


def plan_retry(
    *, home=None, agent: str = "", run_id: str = "", env: dict | None = None, **kwargs
):
    return decide(
        "verify_retry_fail",
        lambda: legacy.plan_retry(**kwargs),
        lambda: v2.plan_retry(**kwargs),
        home=home,
        agent=agent,
        run_id=run_id,
        env=env,
        op="retry_plan",
    )


def verify_gate(
    *, home=None, agent: str = "", run_id: str = "", env: dict | None = None, **kwargs
) -> bool:
    return decide(
        "verify_retry_fail",
        lambda: legacy.verify_gate(**kwargs),
        lambda: v2.verify_gate(**kwargs),
        home=home,
        agent=agent,
        run_id=run_id,
        env=env,
        op="verify_gate",
    )


def verify_outcome_status(
    *, home=None, agent: str = "", run_id: str = "", env: dict | None = None, **kwargs
) -> str:
    return decide(
        "verify_retry_fail",
        lambda: legacy.verify_outcome_status(**kwargs),
        lambda: v2.verify_outcome_status(**kwargs),
        home=home,
        agent=agent,
        run_id=run_id,
        env=env,
        op="verify_status",
    )


def verify_failure_reason(
    *, home=None, agent: str = "", run_id: str = "", env: dict | None = None, **kwargs
) -> str:
    return decide(
        "verify_retry_fail",
        lambda: legacy.verify_failure_reason(**kwargs),
        lambda: v2.verify_failure_reason(**kwargs),
        home=home,
        agent=agent,
        run_id=run_id,
        env=env,
        op="verify_reason",
    )


def question_event(
    *, home=None, agent: str = "", run_id: str = "", env: dict | None = None, **kwargs
) -> str:
    return decide(
        "question_answer_resume",
        lambda: legacy.question_event(**kwargs),
        lambda: v2.question_event(**kwargs),
        home=home,
        agent=agent,
        run_id=run_id,
        env=env,
        op="question_event",
    )


def answer_session_plan(
    *, home=None, agent: str = "", run_id: str = "", env: dict | None = None, **kwargs
):
    return decide(
        "question_answer_resume",
        lambda: legacy.answer_session_plan(**kwargs),
        lambda: v2.answer_session_plan(**kwargs),
        home=home,
        agent=agent,
        run_id=run_id,
        env=env,
        op="answer_session",
    )
