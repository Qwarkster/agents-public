"""Keep running tasks alive across a queued supervisor restart.

A queued ``runtime/restart.request`` pauses dispatch (``supervisor``), notifies
in-flight runs, and waits a bounded grace for them to write a checkpoint and end
their turn cleanly. The same message, session id and saved checkpoint then carry
across the restart: the message returns to ``queued`` without burning an
attempt, and the new supervisor resumes it in the same native session with the
checkpoint injected into the prompt.

The resume intent lives in the ``restart_resumes`` table so both the runner
thread and the supervisor's stop path agree on one state machine::

    pending -> notified -> checkpointed -> requeued -> resumed

``pending`` is created by the supervisor for a live run as soon as it observes
the request; ``notified``/``checkpointed`` are recorded by the runner when the
model is told about the restart and a checkpoint exists; ``requeued`` is set
atomically with the message state transition; ``resumed`` is set when the new
supervisor starts the message again.
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

from . import db, restart, stop_policy

CHECKPOINT_FILENAME = "checkpoint.json"
CHECKPOINT_JSON_CAP = 6000
CHECKPOINT_PROMPT_CAP = 8000
ACTIVE_STATES = ("pending", "notified", "checkpointed", "requeued")
TERMINAL_MESSAGE_STATES = ("done", "user_review", "user_answer", "needs_input", "failed", "dead", "cancelled")
#: Keys copied into a normalized checkpoint from an agent-written file/result.
_CHECKPOINT_KEYS = (
    "state",
    "status",
    "summary",
    "done",
    "in_progress",
    "next_steps",
    "artifacts",
    "branch",
    "worktree",
    "pr",
    "wip",
    "files",
    "notes",
    "questions",
    "next_actions",
    "verify",
)
_META_KEYS = ("source", "path", "captured_at", "run_id", "session_id")


def _now() -> str:
    return db.iso()


def _row(row) -> dict | None:
    if row is None:
        return None
    return db.row_to_dict(row)


def get_intent(conn, message_id: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM restart_resumes WHERE message_id = ?", (message_id,)
    ).fetchone()
    return _row(row)


def is_active(intent: dict | None) -> bool:
    return bool(intent) and intent.get("state") in ACTIVE_STATES


def ensure_intent(
    conn,
    *,
    message_id: str,
    run_id: str | None = None,
    agent: str | None = None,
    session_id: str | None = None,
    reason: str = "",
    requested_at: str | None = None,
    state: str = "pending",
) -> tuple[bool, dict | None]:
    """Create/refresh the resume intent for one restart cycle.

    Returns ``(new_cycle, intent)``. A different ``requested_at`` means a new
    restart request: the previous cycle's checkpoint and state are reset so a
    second restart does not resume from a stale checkpoint.
    """
    existing = get_intent(conn, message_id)
    now = _now()
    same_cycle = existing is not None and (
        not requested_at
        or not existing.get("requested_at")
        or existing.get("requested_at") == requested_at
    )
    if same_cycle:
        conn.execute(
            "UPDATE restart_resumes SET"
            " run_id = COALESCE(?, run_id), agent = COALESCE(?, agent),"
            " session_id = COALESCE(?, session_id), updated_at = ?"
            " WHERE message_id = ?",
            (run_id, agent, session_id, now, message_id),
        )
        return False, get_intent(conn, message_id)
    if existing is None:
        try:
            conn.execute(
                "INSERT INTO restart_resumes(message_id, run_id, agent, session_id,"
                " checkpoint_path, checkpoint_json, state, reason, requested_at,"
                " created_at, updated_at, kind)"
                " VALUES (?, ?, ?, ?, NULL, NULL, ?, ?, ?, ?, ?, 'restart')",
                (
                    message_id,
                    run_id,
                    agent,
                    session_id,
                    state,
                    reason,
                    requested_at,
                    now,
                    now,
                ),
            )
            return True, get_intent(conn, message_id)
        except sqlite3.IntegrityError:
            # The supervisor's ensure_live_intents and the run's restart watch
            # can observe the same cycle at once; the loser created nothing,
            # so refresh that row instead of surfacing an uncaught UNIQUE error.
            existing = get_intent(conn, message_id)
            if existing is not None and (
                not requested_at
                or not existing.get("requested_at")
                or existing.get("requested_at") == requested_at
            ):
                conn.execute(
                    "UPDATE restart_resumes SET"
                    " run_id = COALESCE(?, run_id), agent = COALESCE(?, agent),"
                    " session_id = COALESCE(?, session_id), updated_at = ?"
                    " WHERE message_id = ?",
                    (run_id, agent, session_id, now, message_id),
                )
                return False, get_intent(conn, message_id)
    conn.execute(
        "UPDATE restart_resumes SET run_id = ?, agent = ?, session_id = ?,"
        " checkpoint_path = NULL, checkpoint_json = NULL, state = ?, reason = ?,"
        " requested_at = ?, updated_at = ?, resumed_at = NULL, kind = 'restart'"
        " WHERE message_id = ?",
        (run_id, agent, session_id, state, reason, requested_at, now, message_id),
    )
    return True, get_intent(conn, message_id)


def mark_notified(
    conn,
    *,
    message_id: str,
    run_id: str | None,
    agent: str | None,
    session_id: str | None,
    reason: str,
    requested_at: str | None,
) -> tuple[bool, dict | None]:
    """Record that the model is being told about the queued restart.

    Returns ``(first_notice, intent)``: True only the first time this cycle so
    the runner queues exactly one steer/notice per run.
    """
    existing = get_intent(conn, message_id)
    new_cycle = (
        existing is None
        or (requested_at and existing.get("requested_at") != requested_at)
    )
    if new_cycle:
        _, intent = ensure_intent(
            conn,
            message_id=message_id,
            run_id=run_id,
            agent=agent,
            session_id=session_id,
            reason=reason,
            requested_at=requested_at,
            state="notified",
        )
        if intent is not None and intent.get("state") == "pending":
            # ensure_intent lost an insert race to a same-cycle row; still
            # advance it so the next tick does not notify the run a second time.
            conn.execute(
                "UPDATE restart_resumes SET state = 'notified', updated_at = ?"
                " WHERE message_id = ? AND state = 'pending'",
                (_now(), message_id),
            )
            intent = get_intent(conn, message_id)
        return True, intent
    now = _now()
    conn.execute(
        "UPDATE restart_resumes SET"
        " run_id = COALESCE(?, run_id), agent = COALESCE(?, agent),"
        " session_id = COALESCE(?, session_id), updated_at = ?"
        " WHERE message_id = ?",
        (run_id, agent, session_id, now, message_id),
    )
    if existing.get("state") == "pending":
        conn.execute(
            "UPDATE restart_resumes SET state = 'notified', updated_at = ? WHERE message_id = ?",
            (now, message_id),
        )
        return True, get_intent(conn, message_id)
    return False, get_intent(conn, message_id)


def _stringify(value) -> str:
    if isinstance(value, str):
        return value.strip()
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return str(value)


def _compact(checkpoint: dict) -> dict:
    data = dict(checkpoint)
    for key in data:
        if key not in ("artifacts", "done", "in_progress", "next_steps", "files", "notes"):
            continue
        value = data[key]
        if isinstance(value, list) and len(value) > 20:
            data[key] = value[:20]
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True)
    if len(raw) <= CHECKPOINT_JSON_CAP:
        return data
    for key in ("summary", "in_progress", "notes"):
        if isinstance(data.get(key), str) and data[key]:
            data[key] = data[key][:1500]
    while len(json.dumps(data, ensure_ascii=False, sort_keys=True)) > CHECKPOINT_JSON_CAP:
        lists = [
            key
            for key, value in data.items()
            if isinstance(value, list) and value and key not in ("state",)
        ]
        if not lists:
            break
        for key in lists:
            if len(data[key]) > 1:
                data[key] = data[key][: max(1, len(data[key]) // 2)]
            elif isinstance(data[key][0], str) and len(data[key][0]) > 200:
                data[key] = [data[key][0][:200]]
        if all(
            not isinstance(value, list) or len(value) <= 1 for value in data.values()
        ):
            break
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True)
    if len(raw) <= CHECKPOINT_JSON_CAP:
        return data
    state = str(data.get("state") or "in_progress")
    summary = _stringify(data.get("summary") or "")
    return {
        "state": state,
        "summary": summary[: CHECKPOINT_JSON_CAP - 200],
        "truncated": True,
        "source": data.get("source"),
        "path": data.get("path"),
    }


def _normalize(
    data: dict,
    *,
    source: str,
    path: str | None,
    run_id: str | None,
    session_id: str | None,
    fallback_text: str = "",
) -> dict:
    state = str(data.get("state") or "").strip().lower()
    if state in ("done", "complete", "completed", "finished"):
        state = "done"
    elif state in ("handoff", ""):
        status = str(data.get("status") or "").strip().lower()
        state = "done" if status == "done" else "in_progress"
    elif state not in ("in_progress",):
        state = "in_progress"
    out: dict = {"state": state}
    summary = data.get("summary") or data.get("progress") or ""
    if not str(summary).strip() and fallback_text:
        summary = fallback_text
    if str(summary).strip():
        out["summary"] = str(summary).strip()
    for key in _CHECKPOINT_KEYS:
        if key in ("state", "status", "summary"):
            continue
        value = data.get(key)
        if value not in (None, "", [], {}):
            out[key] = value
    if "next_actions" in out and "next_steps" not in out:
        out["next_steps"] = [
            action.get("subject") or action.get("body") or str(action)
            if isinstance(action, dict)
            else str(action)
            for action in (out.get("next_actions") or [])
        ]
    for key, value in data.items():
        if key in out or key in _CHECKPOINT_KEYS or key in _META_KEYS:
            continue
        if value not in (None, "", [], {}):
            out[key] = value
    out["source"] = source
    if path:
        out["path"] = path
    out["run_id"] = run_id
    out["session_id"] = session_id
    out["captured_at"] = _now()
    return _compact(out)


def _substantial(data: object) -> bool:
    if not isinstance(data, dict):
        return False
    for key in ("summary", "done", "in_progress", "next_steps", "artifacts", "progress", "notes"):
        if data.get(key) not in (None, "", [], {}):
            return True
    return bool(data.get("questions") or data.get("next_actions"))


def _read_json(path: Path) -> dict | None:
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return loaded if isinstance(loaded, dict) else None


def _is_supervisor_checkpoint(data: dict) -> bool:
    return data.get("checkpoint") is True


def checkpoint_path_for(out_dir: Path | str) -> Path:
    return Path(out_dir) / CHECKPOINT_FILENAME


def detect_agent_checkpoint(
    result_path: Path | str,
    out_dir: Path | str,
    *,
    run_id: str,
    session_id: str | None,
    fallback_text: str = "",
) -> tuple[dict, str] | None:
    """The agent's own checkpoint (dedicated file, then result.json), or None."""
    out_dir = Path(out_dir)
    result_path = Path(result_path)
    ded_path = checkpoint_path_for(out_dir)
    ded = _read_json(ded_path)
    if ded is not None and ded.get("source") != "supervisor":
        if _substantial(ded) or str(ded.get("state") or "").strip():
            checkpoint = _normalize(
                ded,
                source=str(ded.get("source") or "agent"),
                path=str(ded_path),
                run_id=run_id,
                session_id=session_id,
                fallback_text=fallback_text,
            )
            return checkpoint, str(ded_path)
    result = _read_json(result_path)
    if result is not None and not _is_supervisor_checkpoint(result) and _substantial(result):
        checkpoint = _normalize(
            result,
            source="result_json",
            path=str(result_path),
            run_id=run_id,
            session_id=session_id,
            fallback_text=fallback_text,
        )
        return checkpoint, str(result_path)
    return None


def capture_checkpoint(
    settings,
    *,
    result_path: Path | str,
    out_dir: Path | str,
    run_id: str,
    session_id: str | None,
    fallback_text: str = "",
) -> tuple[dict, bool, str]:
    """Return ``(checkpoint, agent_written, path)`` for one interrupted run.

    Prefer the agent's dedicated ``checkpoint.json``, then an agent-written
    ``result.json``. When neither exists a supervisor checkpoint is written so
    the resume always has a named, substantial state to inject.
    """
    out_dir = Path(out_dir)
    result_path = Path(result_path)
    ded_path = checkpoint_path_for(out_dir)
    fallback_text = (fallback_text or "").strip()

    detected = detect_agent_checkpoint(
        result_path,
        out_dir,
        run_id=run_id,
        session_id=session_id,
        fallback_text=fallback_text,
    )
    if detected is not None:
        return detected[0], True, detected[1]

    result = _read_json(result_path)
    if result is not None and _is_supervisor_checkpoint(result):
        if not fallback_text and result.get("summary_source") == "assistant":
            fallback_text = str(result.get("summary") or "").strip()

    ded = _read_json(ded_path)
    if ded is not None and _substantial(ded):
        merged = dict(ded)
        if not str(merged.get("summary") or "").strip() and fallback_text:
            merged["summary"] = fallback_text
        if _substantial(merged):
            checkpoint = _normalize(
                merged,
                source=str(ded.get("source") or "agent"),
                path=str(ded_path),
                run_id=run_id,
                session_id=session_id,
                fallback_text=fallback_text,
            )
            return checkpoint, ded.get("source") != "supervisor", str(ded_path)

    summary = fallback_text or "run interrupted by a queued supervisor restart; resume and continue from the transcript"
    fallback = {
        "state": "in_progress",
        "summary": summary[:4000],
        "done": [],
        "in_progress": "run interrupted by a queued supervisor restart",
        "next_steps": [
            "Resume the task from this checkpoint in the same session and continue where it stopped."
        ],
        "source": "supervisor",
        "path": str(ded_path),
        "run_id": run_id,
        "session_id": session_id,
        "captured_at": _now(),
    }
    fallback = _compact(fallback)
    try:
        existing = _read_json(ded_path)
        if (
            existing is None
            or existing.get("source") != "supervisor"
            or existing.get("summary") != fallback.get("summary")
        ):
            _write_json_atomic(ded_path, fallback)
    except OSError:
        pass
    return fallback, False, str(ded_path)


def _write_json_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def record_checkpoint(
    conn,
    *,
    message_id: str,
    run_id: str | None,
    agent: str | None,
    session_id: str | None,
    checkpoint: dict,
    checkpoint_path: str | None,
    agent_written: bool,
    reason: str = "",
    requested_at: str | None = None,
) -> tuple[bool, dict | None]:
    """Persist a checkpoint on the intent; return ``(changed, intent)``.

    Only an agent-written checkpoint advances the state to ``checkpointed``
    (the signal the supervisor waits on before restarting). A supervisor
    fallback is stored as the checkpoint reference without claiming the run
    reached a safe point.
    """
    existing = get_intent(conn, message_id)
    if existing is None:
        ensure_intent(
            conn,
            message_id=message_id,
            run_id=run_id,
            agent=agent,
            session_id=session_id,
            reason=reason,
            requested_at=requested_at,
            state="pending",
        )
        existing = get_intent(conn, message_id)
    state = existing.get("state") if existing else "pending"
    if state not in ACTIVE_STATES:
        # A checkpoint observed after the message was resumed/terminal belongs
        # to the old run; keep the resume marker intact.
        return False, existing
    new_state = state
    if agent_written and state in ("pending", "notified", "checkpointed"):
        new_state = "checkpointed"

    def _without_capture(data) -> dict | None:
        if not isinstance(data, dict):
            return None
        return {key: value for key, value in data.items() if key != "captured_at"}

    previous = None
    if existing is not None and existing.get("checkpoint_json"):
        try:
            previous = json.loads(existing["checkpoint_json"])
        except (TypeError, ValueError):
            previous = None
    same_content = (
        previous is not None
        and _without_capture(previous) == _without_capture(checkpoint)
        and existing.get("checkpoint_path") == checkpoint_path
    )
    serialized = (
        existing.get("checkpoint_json")
        if same_content
        else json.dumps(checkpoint, ensure_ascii=False, sort_keys=True)
    )
    changed = (
        existing is None
        or not same_content
        or existing.get("checkpoint_path") != checkpoint_path
        or existing.get("state") != new_state
    )
    if not changed:
        return False, existing
    now = _now()
    conn.execute(
        "UPDATE restart_resumes SET"
        " run_id = COALESCE(?, run_id), agent = COALESCE(?, agent),"
        " session_id = COALESCE(?, session_id), checkpoint_path = ?,"
        " checkpoint_json = ?, state = ?, updated_at = ?"
        " WHERE message_id = ?",
        (
            run_id,
            agent,
            session_id,
            checkpoint_path,
            serialized,
            new_state,
            now,
            message_id,
        ),
    )
    return changed, get_intent(conn, message_id)


def should_suspend(conn, settings, message_id: str) -> dict | None:
    """Whether a finishing run must park for the queued restart instead of
    completing or failing.

    True when this message already has an intent for the current restart cycle
    (any state except ``resumed``) or a restart request is pending right now.
    """
    intent = get_intent(conn, message_id)
    if intent is not None and intent.get("kind") == "pause":
        # A pause intent is handled by the pause park path, never as a restart
        # suspend (which would requeue the message for automatic dispatch).
        if restart.pending(settings) is None:
            return None
        return {"state": "pending", "requested_at": None, "reason": ""}
    if is_active(intent):
        return intent
    if restart.pending(settings) is not None:
        return intent or {"state": "pending", "requested_at": None, "reason": ""}
    return None


def requeue_for_restart(
    conn,
    *,
    message_id: str,
    session_id: str | None = None,
    reason: str = "",
    checkpoint_path: str | None = None,
    run_id: str | None = None,
    agent: str | None = None,
    requested_at: str | None = None,
    actor: str = "supervisor",
) -> bool:
    """Put an interrupted message back in the queue without burning an attempt.

    Idempotent: only a message still ``claimed``/``running`` is requeued, so
    the runner thread and the supervisor's stop path can race safely.
    """
    row = conn.execute(
        "SELECT id, state, attempts, session_id FROM messages WHERE id = ?",
        (message_id,),
    ).fetchone()
    if row is None or row["state"] not in ("claimed", "running"):
        return False
    attempts_before = int(row["attempts"] or 0)
    attempts_after = max(0, attempts_before - 1)
    now = _now()
    updated = conn.execute(
        "UPDATE messages SET state = 'queued', attempts = ?, lease_until = NULL,"
        " claimed_at = NULL, last_error = NULL, not_before = NULL,"
        " completed_at = NULL, session_id = COALESCE(session_id, ?), updated_at = ?"
        " WHERE id = ? AND state IN ('claimed', 'running')",
        (attempts_after, session_id, now, message_id),
    )
    if not updated.rowcount:
        return False
    ensure_intent(
        conn,
        message_id=message_id,
        run_id=run_id,
        agent=agent,
        session_id=session_id or row["session_id"],
        reason=reason,
        requested_at=requested_at,
        state="requeued",
    )
    intent = get_intent(conn, message_id)
    if intent is not None and intent.get("state") != "resumed":
        conn.execute(
            "UPDATE restart_resumes SET state = 'requeued',"
            " checkpoint_path = COALESCE(?, checkpoint_path), updated_at = ?"
            " WHERE message_id = ?",
            (checkpoint_path, now, message_id),
        )
    detail = {
        "restart_resume": True,
        "session_id": session_id or row["session_id"],
        "attempts_before": attempts_before,
        "attempts_after": attempts_after,
        "checkpoint_path": checkpoint_path,
        "run_id": run_id,
    }
    db.audit(conn, actor, "message.queued", message_id, {})

    db.audit(conn, actor, "message.restart_requeued", message_id, detail)
    return True


def ensure_live_intents(conn, settings, pending: dict | None) -> int:
    """Create pending intents for every live run while a restart is queued."""
    if not isinstance(pending, dict):
        return 0
    requested_at = pending.get("requested_at")
    reason = pending.get("reason") or ""
    rows = conn.execute(
        "SELECT r.id AS run_id, r.message_id, r.agent AS run_agent,"
        " r.session_id AS run_session, m.session_id AS msg_session,"
        " m.recipient AS recipient"
        " FROM runs r JOIN messages m ON m.id = r.message_id"
        " WHERE r.status = 'running' AND m.state IN ('claimed', 'running')"
    ).fetchall()
    created = 0
    for row in rows:
        new_cycle, _ = ensure_intent(
            conn,
            message_id=row["message_id"],
            run_id=row["run_id"],
            agent=row["run_agent"] or row["recipient"],
            session_id=row["msg_session"] or row["run_session"],
            reason=reason,
            requested_at=requested_at,
            state="pending",
        )
        if new_cycle:
            created += 1
    return created


def all_checkpointed(conn, requested_at: str | None = None) -> tuple[bool, int]:
    """Whether every live run of this restart cycle reached its checkpoint.

    Returns ``(all_ready, live_count)``. ``live_count == 0`` is trivially ready.
    """
    rows = conn.execute(
        "SELECT r.message_id AS message_id FROM runs r"
        " JOIN messages m ON m.id = r.message_id"
        " WHERE r.status = 'running' AND m.state IN ('claimed', 'running')"
    ).fetchall()
    if not rows:
        return True, 0
    for row in rows:
        intent = conn.execute(
            "SELECT state, requested_at FROM restart_resumes WHERE message_id = ?",
            (row["message_id"],),
        ).fetchone()
        if intent is None:
            return False, len(rows)
        if requested_at and intent["requested_at"] and intent["requested_at"] != requested_at:
            return False, len(rows)
        if intent["state"] != "checkpointed":
            return False, len(rows)
    return True, len(rows)


def resume_turn_position(
    conn,
    message_id: str,
    *,
    run_id: str | None = None,
    settings=None,
) -> dict | None:
    """Turn position of a resumed run: turns spent, limit and remainder.

    Uses the same durable calculation that seeds the run's ``TurnBudget``
    (:func:`stop_policy.prior_resumed_turns` and
    :func:`stop_policy.turn_budget_for`), so the prompt never disagrees with
    the counter that will stop the run. ``None`` when the budget is unset
    (limit <= 0) or there is no prior restarted/paused run (seed 0), which
    keeps the resume prompt unchanged for ordinary runs.
    """
    if settings is None or not message_id:
        return None
    try:
        limit = int(stop_policy.turn_budget_for(settings) or 0)
    except Exception:
        return None
    if limit <= 0:
        return None
    seed = stop_policy.prior_resumed_turns(
        conn, message_id, excluding_run_id=run_id
    )
    try:
        spent = int(seed.get("turns") or 0)
    except Exception:
        spent = 0
    if spent <= 0:
        return None
    return {
        "spent": spent,
        "limit": limit,
        "remaining": max(0, limit - spent),
    }


def turn_position_note(position: dict | None, *, pause: bool = False) -> str:
    """Agent-facing sentence stating the resume turn position."""
    if not position:
        return ""
    try:
        spent = int(position.get("spent") or 0)
        limit = int(position.get("limit") or 0)
        remaining = int(position.get("remaining") or 0)
    except (TypeError, ValueError):
        return ""
    if spent <= 0 or limit <= 0:
        return ""
    origin = "an operator pause" if pause else "a supervisor restart"
    return (
        f"You are resuming this task after {origin} at turn {spent} of {limit} "
        f"({spent} turns already spent across prior runs of this task); "
        f"{remaining} turns remain in the budget before wrap-up. Budget the "
        "remaining turns and do not repeat completed work or assume a fresh "
        "turn budget."
    )


def prompt_block(
    conn,
    message_id: str,
    *,
    settings=None,
    run_id: str | None = None,
    position: dict | None = None,
) -> str | None:
    """Checkpoint injection for the resumed run (empty for ordinary runs)."""
    intent = get_intent(conn, message_id)
    if intent is None or intent.get("state") != "requeued":
        return None
    checkpoint = db.loads(intent.get("checkpoint_json"), {}) or {}
    if not isinstance(checkpoint, dict) or not checkpoint:
        return None
    body = json.dumps(checkpoint, indent=2, sort_keys=True, ensure_ascii=False)
    if len(body) > CHECKPOINT_PROMPT_CAP:
        body = body[:CHECKPOINT_PROMPT_CAP] + "\n... (truncated)"
    session = intent.get("session_id") or checkpoint.get("session_id") or ""
    origin = intent.get("reason") or "supervisor restart"
    resumed_note = (
        f" The same native session ({session}) is resumed." if session else ""
    )
    if position is None and settings is not None:
        position = resume_turn_position(
            conn, message_id, run_id=run_id, settings=settings
        )
    if intent.get("kind") == "pause":
        position_note = turn_position_note(position, pause=True)
        position_sentence = f" {position_note}" if position_note else ""
        return (
            "\n# Paused task checkpoint\n\n"
            "This task was paused by the operator and resumes in the same session "
            "from the saved checkpoint below "
            f"(reason: {origin}).{resumed_note}{position_sentence} Continue from "
            "this saved state instead of starting over; do not repeat completed "
            "work. Write result.json when the task is finished.\n\n"
            "```json\n"
            f"{body}\n"
            "```\n"
        )
    position_note = turn_position_note(position)
    position_sentence = f" {position_note}" if position_note else ""
    return (
        "\n# Restart checkpoint\n\n"
        "This task was interrupted by a queued supervisor restart and resumes "
        f"automatically in the same session from the saved checkpoint below "
        f"(reason: {origin}).{resumed_note}{position_sentence} Continue from "
        "this saved state instead of starting over; do not repeat completed "
        "work. Write result.json when the task is finished.\n\n"
        "```json\n"
        f"{body}\n"
        "```\n"
    )


def pending_prompt_notice(
    reason: str,
    checkpoint_path: Path | str,
    *,
    turn_position: dict | None = None,
) -> str:
    """Prompt-time notice for runs that start while a restart is queued."""
    position_line = ""
    if turn_position:
        try:
            spent = int(turn_position.get("spent") or 0)
            limit = int(turn_position.get("limit") or 0)
            remaining = int(turn_position.get("remaining") or 0)
        except (TypeError, ValueError):
            spent = limit = remaining = 0
        if spent > 0 and limit > 0:
            position_line = (
                f" You are at turn {spent} of {limit} ({remaining} turns remain "
                "in the task's turn budget); budget the remaining turns and do "
                "not assume a fresh turn budget."
            )
    return (
        "\n# Restart queued\n\n"
        f"A supervisor restart is queued ({reason or 'no reason given'}). Your "
        f"first action is to write the checkpoint JSON now to {checkpoint_path} "
        'with state ("in_progress" or "done"), summary, done, in_progress, '
        f"next_steps, artifacts, and branch/worktree/PR paths.{position_line} "
        "Then stop: end your turn immediately after the checkpoint write. After "
        "the checkpoint is written, make no further tool calls, edits, tests, "
        "git operations or new steps - not even quick ones; everything else "
        "happens after the restart resumes in this same session. If a tool call "
        "or edit is already in progress, finish only that single one and begin "
        "nothing else. Do not write result.json unless the task is actually "
        'done; if state is "done", write result.json then end the turn. The '
        "restart happens the moment this turn ends; there is no extra turn to "
        "spend on small work. This task resumes automatically in the same "
        "session after the restart.\n"
    )


def notice_text(reason: str, checkpoint_path: Path | str) -> str:
    """Mid-run notice (ACP steer / trace warning) describing the restart."""
    return (
        f"Supervisor restart is queued ({reason or 'no reason given'}). Your "
        f"first action is to write the checkpoint JSON now to {checkpoint_path} "
        'with state ("in_progress" or "done"), summary, done, in_progress, '
        "next_steps, artifacts, and branch/worktree/PR paths. Then stop: end "
        "your turn immediately after the checkpoint write. After the checkpoint "
        "is written, make no further tool calls, edits, tests, git operations or "
        "new steps - not even quick ones; everything else happens after the "
        "restart resumes in this same session. If a tool call or edit is already "
        "in progress, finish only that single one and begin nothing else. Do not "
        "write result.json unless the task is actually done; if state is "
        '"done", write result.json then end the turn. The restart happens the '
        "moment this turn ends; there is no extra turn to spend on small work. "
        "This task resumes automatically in this same session after the restart."
    )


def mark_resumed(
    conn,
    *,
    message_id: str,
    run_id: str | None,
    session_id: str | None = None,
    resumed: bool | None = None,
) -> dict | None:
    """Mark a requeued intent as resumed when the new run starts."""
    intent = get_intent(conn, message_id)
    if intent is None or intent.get("state") not in ACTIVE_STATES:
        return intent
    now = _now()
    conn.execute(
        "UPDATE restart_resumes SET state = 'resumed', resumed_at = ?,"
        " run_id = COALESCE(?, run_id), session_id = COALESCE(?, session_id),"
        " updated_at = ? WHERE message_id = ?",
        (now, run_id, session_id, now, message_id),
    )
    detail = {
        "message_id": message_id,
        "run_id": run_id,
        "session_id": session_id or intent.get("session_id"),
        "checkpoint_path": intent.get("checkpoint_path"),
        "resumed": bool(resumed) if resumed is not None else True,
        "reason": intent.get("reason"),
        "kind": intent.get("kind") or "restart",
    }
    action = "run.resumed" if intent.get("kind") == "pause" else "restart.resumed"
    db.audit(conn, "supervisor", action, run_id or message_id, detail)
    return get_intent(conn, message_id)


def mark_resume_retry(conn, *, message_id: str, run_id: str | None, reason: str = "") -> bool:
    """Keep the checkpoint injected when a resumed attempt fails and retries.

    A thinking-400 replay reset, a missing session fallback or any other normal
    requeue after the resumed attempt must keep the saved context in the next
    prompt instead of dropping it with the resumed marker.
    """
    intent = get_intent(conn, message_id)
    if intent is None or intent.get("state") != "resumed" or not intent.get("checkpoint_json"):
        return False
    conn.execute(
        "UPDATE restart_resumes SET state = 'requeued', updated_at = ? WHERE message_id = ?",
        (_now(), message_id),
    )
    db.audit(
        conn,
        "supervisor",
        "restart.resume_retry",
        run_id or message_id,
        {"message_id": message_id, "reason": reason, "session_id": intent.get("session_id")},
    )
    return True


def reconcile_on_boot(conn, settings, mailbox=None) -> list[dict]:
    """Auto-resume intents left by a restart before dispatch starts.

    A message already ``queued`` needs nothing beyond keeping its intent; one
    left ``claimed``/``running`` by the old supervisor is requeued now instead
    of waiting for its lease. Terminal messages drop their intent.
    """
    rows = conn.execute(
        "SELECT * FROM restart_resumes WHERE state IN ('pending', 'notified',"
        " 'checkpointed', 'requeued') ORDER BY created_at"
    ).fetchall()
    ready: list[dict] = []
    for intent in rows:
        message = conn.execute(
            "SELECT * FROM messages WHERE id = ?", (intent["message_id"],)
        ).fetchone()
        if message is None:
            conn.execute(
                "DELETE FROM restart_resumes WHERE message_id = ?",
                (intent["message_id"],),
            )
            continue
        if message["state"] in TERMINAL_MESSAGE_STATES:
            conn.execute(
                "UPDATE restart_resumes SET state = 'resumed', updated_at = ?"
                " WHERE message_id = ?",
                (_now(), intent["message_id"]),
            )
            continue
        if intent["kind"] == "pause":
            from . import pause as pause_mod

            if pause_mod.reconcile_on_boot(conn, settings, dict(intent)):
                continue
        if message["state"] in ("claimed", "running"):
            requeue_for_restart(
                conn,
                message_id=intent["message_id"],
                session_id=intent["session_id"],
                reason=intent["reason"] or "",
                checkpoint_path=intent["checkpoint_path"],
                run_id=intent["run_id"],
                agent=intent["agent"],
                requested_at=intent["requested_at"],
            )
            message = conn.execute(
                "SELECT * FROM messages WHERE id = ?", (intent["message_id"],)
            ).fetchone()
        if message["session_id"] is None and intent["session_id"]:
            conn.execute(
                "UPDATE messages SET session_id = ?, updated_at = ? WHERE id = ?",
                (intent["session_id"], _now(), intent["message_id"]),
            )
        if not intent["checkpoint_json"] and intent["run_id"]:
            # The previous supervisor may have died before persisting the
            # checkpoint; recover it from the run's files so the resumed prompt
            # still carries the saved context.
            out_dir = settings.out_dir / intent["run_id"]
            checkpoint, _agent_written, checkpoint_path = capture_checkpoint(
                settings,
                result_path=out_dir / "result.json",
                out_dir=out_dir,
                run_id=intent["run_id"],
                session_id=intent["session_id"],
                fallback_text="",
            )
            record_checkpoint(
                conn,
                message_id=intent["message_id"],
                run_id=intent["run_id"],
                agent=intent["agent"],
                session_id=intent["session_id"],
                checkpoint=checkpoint,
                checkpoint_path=checkpoint_path,
                agent_written=True,
                reason=intent["reason"] or "",
                requested_at=intent["requested_at"],
            )
        conn.execute(
            "UPDATE restart_resumes SET state = 'requeued', updated_at = ?"
            " WHERE message_id = ? AND state IN ('pending', 'notified', 'checkpointed')",
            (_now(), intent["message_id"]),
        )
        current = get_intent(conn, intent["message_id"]) or dict(intent)
        item = {
            "message_id": intent["message_id"],
            "run_id": intent["run_id"],
            "agent": intent["agent"],
            "session_id": current.get("session_id") or message["session_id"],
            "checkpoint_path": current.get("checkpoint_path"),
            "checkpointed": intent["state"] == "checkpointed"
            or bool(current.get("checkpoint_path")),
            "reason": intent["reason"],
        }
        db.audit(conn, "supervisor", "restart.resume_ready", intent["run_id"] or message["id"], item)
        ready.append(item)
    return ready
