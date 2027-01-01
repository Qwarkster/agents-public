"""Pause and resume of a running agent run.

A pause request is stored as a ``kind='pause'`` row in ``restart_resumes``,
reusing the same session/checkpoint resume machinery that carries a task across
a supervisor restart. The difference: the message parks in ``paused`` (not
``queued``) until an operator explicitly resumes it.

State machine::

    running run + pause requested -> runner parks -> message paused, run paused
    paused message + resume -> message queued, checkpoint kept for the next run

A paused message is neither dispatched nor reaped (dispatch claims only
``queued``; ``inbox.reap_expired`` reaps only ``claimed``/``running``), so it
holds no slot and can stay paused across a supervisor restart. The agent session
id and the checkpoint stay attached to the message; resuming runs the task in
the same native session with the checkpoint injected into the prompt.
"""

from __future__ import annotations

import json

from . import db, inbox, restart_resume
from .models import AgentResult

PAUSE_REASON = "operator pause"
ACTIVE_INTENT_STATES = ("pending", "notified", "checkpointed")
RESUME_DEFAULT_TEXT = (
    "run paused by the operator; resume and continue from the transcript"
)


def is_pause(intent: dict | None) -> bool:
    return bool(intent) and str(intent.get("kind") or "restart") == "pause"


def requested_intent(conn, message_id: str) -> dict | None:
    """The active pause request for ``message_id``, or None."""
    intent = restart_resume.get_intent(conn, message_id)
    if is_pause(intent) and intent.get("state") in ACTIVE_INTENT_STATES:
        return intent
    return None


def _resolve(conn, intent: dict, *, action: str, detail: dict | None = None) -> None:
    now = db.iso()
    conn.execute(
        "UPDATE restart_resumes SET state = 'resumed', resumed_at = ?, updated_at = ?"
        " WHERE message_id = ?",
        (now, now, intent["message_id"]),
    )
    db.audit(
        conn,
        "supervisor",
        action,
        intent.get("run_id") or intent["message_id"],
        {"message_id": intent["message_id"], **(detail or {})},
    )


def supersede(conn, *, message_id: str, run_id: str | None = None, reason: str = "") -> bool:
    """Drop a pause request because the run finished before it took effect."""
    intent = restart_resume.get_intent(conn, message_id)
    if not is_pause(intent) or intent.get("state") not in (*ACTIVE_INTENT_STATES, "requeued"):
        return False
    _resolve(
        conn,
        intent,
        action="pause.superseded",
        detail={"run_id": run_id, "reason": reason},
    )
    return True


def resolve_if_terminal(conn, message_id: str) -> bool:
    """Resolve a leftover pause intent once its message reached a terminal state."""
    row = conn.execute(
        "SELECT state FROM messages WHERE id = ?", (message_id,)
    ).fetchone()
    if row is None or row["state"] not in inbox.TERMINAL_STATES:
        return False
    return supersede(
        conn,
        message_id=message_id,
        reason=f"run finished before pause took effect ({row['state']})",
    )


def request(
    conn,
    *,
    run_id: str,
    reason: str = PAUSE_REASON,
    actor: str = "web",
) -> dict:
    """Record a pause request for a running run (idempotent while running/paused)."""
    reason = " ".join(str(reason or PAUSE_REASON).split())[:200] or PAUSE_REASON
    with db.transaction(conn):
        run = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        if run is None:
            raise LookupError(f"run not found: {run_id}")
        message = conn.execute(
            "SELECT * FROM messages WHERE id = ?", (run["message_id"],)
        ).fetchone()
        if message is None:
            raise LookupError(f"message not found for run: {run_id}")
        if run["status"] == "paused":
            if message["state"] == "paused":
                intent = restart_resume.get_intent(conn, message["id"])
                return {
                    "id": run_id,
                    "run_id": run_id,
                    "message_id": message["id"],
                    "agent": run["agent"],
                    "state": "paused",
                    "message_state": message["state"],
                    "paused": True,
                    "pausing": False,
                    "already": True,
                    "paused_at": run["paused_at"] or run["ended_at"],
                    "reason": (intent or {}).get("reason") or reason,
                }
            raise RuntimeError(
                f"run {run_id} is paused but its message is {message['state']} (already resumed)"
            )
        if run["status"] != "running":
            raise RuntimeError(f"run is {run['status']}, not running")
        if message["state"] not in ("claimed", "running"):
            raise RuntimeError(
                f"message {message['id']} is {message['state']}, not running"
            )
        now = db.iso()
        session_id = message["session_id"] or run["session_id"]
        existing = restart_resume.get_intent(conn, message["id"])
        if (
            is_pause(existing)
            and existing.get("state") in ACTIVE_INTENT_STATES
            and existing.get("run_id") == run_id
        ):
            return {
                "id": run_id,
                "run_id": run_id,
                "message_id": message["id"],
                "agent": run["agent"],
                "state": "pausing",
                "message_state": message["state"],
                "paused": False,
                "pausing": True,
                "already": True,
                "paused_at": None,
                "reason": existing.get("reason") or reason,
            }
        if existing is None:
            conn.execute(
                "INSERT INTO restart_resumes(message_id, run_id, agent, session_id,"
                " checkpoint_path, checkpoint_json, state, reason, requested_at,"
                " created_at, updated_at, resumed_at, kind)"
                " VALUES (?, ?, ?, ?, NULL, NULL, 'pending', ?, ?, ?, ?, NULL, 'pause')",
                (message["id"], run_id, run["agent"], session_id, reason, now, now, now),
            )
        else:
            conn.execute(
                "UPDATE restart_resumes SET kind = 'pause', run_id = ?, agent = ?,"
                " session_id = COALESCE(?, session_id), checkpoint_path = NULL,"
                " checkpoint_json = NULL, state = 'pending', reason = ?,"
                " requested_at = ?, updated_at = ?, resumed_at = NULL"
                " WHERE message_id = ?",
                (
                    run_id,
                    run["agent"],
                    session_id,
                    reason,
                    now,
                    now,
                    message["id"],
                ),
            )
        db.audit(
            conn,
            actor,
            "run.pause_requested",
            run_id,
            {
                "message_id": message["id"],
                "agent": run["agent"],
                "session_id": session_id,
                "reason": reason,
            },
        )
        return {
            "id": run_id,
            "run_id": run_id,
            "message_id": message["id"],
            "agent": run["agent"],
            "state": "pausing",
            "message_state": message["state"],
            "paused": False,
            "pausing": True,
            "already": False,
            "paused_at": None,
            "reason": reason,
        }


def park(
    conn,
    *,
    message_id: str,
    run_id: str,
    agent: str,
    session_id: str | None,
    checkpoint: dict,
    checkpoint_path: str | None,
    reason: str = "",
    requested_at: str | None = None,
    summary: str = "",
    tokens: dict | None = None,
    exit_code: int | None = None,
    credits=None,
) -> dict | None:
    """Transition one paused run/message atomically; None when no longer parkable.

    The runner is the only caller. It captures the checkpoint first, then this
    transaction re-checks the pause request, so a cancel or a completed run that
    raced the request is not overwritten.
    """
    now = db.iso()
    with db.transaction(conn):
        intent = requested_intent(conn, message_id)
        if intent is None:
            return None
        run = conn.execute("SELECT status FROM runs WHERE id = ?", (run_id,)).fetchone()
        if run is None or run["status"] != "running":
            return None
        row = conn.execute(
            "SELECT * FROM messages WHERE id = ?", (message_id,)
        ).fetchone()
        if row is None or row["state"] in inbox.TERMINAL_STATES:
            _resolve(conn, intent, action="pause.superseded", detail={"run_id": run_id,
                     "state": row["state"] if row is not None else "missing"})
            return None
        if row["state"] not in ("claimed", "running", "paused"):
            _resolve(conn, intent, action="pause.superseded", detail={"run_id": run_id,
                     "state": row["state"]})
            return None
        restart_resume.record_checkpoint(
            conn,
            message_id=message_id,
            run_id=run_id,
            agent=agent,
            session_id=session_id,
            checkpoint=checkpoint,
            checkpoint_path=checkpoint_path,
            agent_written=True,
            reason=reason or PAUSE_REASON,
            requested_at=requested_at,
        )
        conn.execute(
            "UPDATE restart_resumes SET kind = 'pause', state = 'requeued',"
            " session_id = COALESCE(?, session_id), updated_at = ? WHERE message_id = ?",
            (session_id, now, message_id),
        )
        if row["state"] in ("claimed", "running"):
            conn.execute(
                "UPDATE messages SET state = 'paused', lease_until = NULL,"
                " claimed_at = NULL, not_before = NULL, completed_at = NULL,"
                " attempts = MAX(0, attempts - 1),"
                " session_id = COALESCE(session_id, ?), updated_at = ? WHERE id = ?",
                (session_id, now, message_id),
            )
        else:
            conn.execute(
                "UPDATE messages SET session_id = COALESCE(session_id, ?), updated_at = ?"
                " WHERE id = ?",
                (session_id, now, message_id),
            )
        result = AgentResult(status="handoff", summary=summary or "paused").to_dict()
        conn.execute(
            "UPDATE runs SET status = 'paused', paused_at = ?, exit_code = ?,"
            " credits = ?, tokens_json = ?, result_json = ?, error = NULL,"
            " stop_cause = NULL, ended_at = ?, heartbeat_at = ?"
            " WHERE id = ? AND status = 'running'",
            (
                now,
                exit_code,
                credits,
                db.dumps(tokens or {}),
                db.dumps(result),
                now,
                now,
                run_id,
            ),
        )
        conn.execute(
            "UPDATE agents SET state = 'idle', last_seen_at = ? WHERE name = ?",
            (now, agent),
        )
        conn.execute(
            "UPDATE steering SET state = 'dropped' WHERE run_id = ?"
            " AND state IN ('pending', 'delivering')",
            (run_id,),
        )
        detail = {
            "message_id": message_id,
            "agent": agent,
            "session_id": session_id,
            "checkpoint_path": checkpoint_path,
            "reason": reason or PAUSE_REASON,
            "exit_code": exit_code,
        }
        db.audit(conn, "supervisor", "run.paused", run_id, detail)
        db.audit(conn, "supervisor", "message.paused", message_id, detail)
        return {"paused_at": now, **detail}


def resume(
    conn,
    settings,
    *,
    run_id: str,
    actor: str = "web",
    reason: str = "",
) -> dict:
    """Re-queue a paused run's message (idempotent, race-safe)."""
    reason = " ".join(str(reason or "").split())[:200]
    now = db.iso()
    with db.transaction(conn):
        run = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        if run is None:
            raise LookupError(f"run not found: {run_id}")
        message = conn.execute(
            "SELECT * FROM messages WHERE id = ?", (run["message_id"],)
        ).fetchone()
        if message is None:
            raise LookupError(f"message not found for run: {run_id}")
        intent = restart_resume.get_intent(conn, message["id"])
        pause_intent = intent if is_pause(intent) else None
        latest = conn.execute(
            "SELECT id, status FROM runs WHERE message_id = ?"
            " ORDER BY COALESCE(started_at, '') DESC, id DESC LIMIT 1",
            (message["id"],),
        ).fetchone()
        state = message["state"]
        base = {
            "id": run_id,
            "run_id": run_id,
            "message_id": message["id"],
            "agent": run["agent"],
            "paused": False,
            "pausing": False,
        }
        if run["status"] == "running":
            if state not in ("claimed", "running"):
                raise RuntimeError(f"message {message['id']} is {state}, not running")
            active_pause = bool(
                pause_intent and pause_intent.get("state") in ACTIVE_INTENT_STATES
            )
            if active_pause:
                conn.execute(
                    "UPDATE restart_resumes SET state = 'resumed', resumed_at = ?,"
                    " updated_at = ? WHERE message_id = ?",
                    (now, now, message["id"]),
                )
                db.audit(
                    conn,
                    actor,
                    "run.pause_cancelled",
                    run_id,
                    {"message_id": message["id"], "reason": reason or "resume before pause"},
                )
            return {
                **base,
                "state": "running",
                "message_state": state,
                "resumed": True,
                "already": not active_pause,
                "pause_cancelled": active_pause,
                "active_run_id": run_id,
                "session_id": message["session_id"],
            }
        if run["status"] == "paused":
            if state == "paused":
                session_id = (
                    message["session_id"]
                    or (pause_intent or {}).get("session_id")
                    or run["session_id"]
                )
                if pause_intent is None or not pause_intent.get("checkpoint_json"):
                    out_dir = settings.out_dir / run_id
                    checkpoint, _agent_written, checkpoint_path = (
                        restart_resume.capture_checkpoint(
                            settings,
                            result_path=out_dir / "result.json",
                            out_dir=out_dir,
                            run_id=run_id,
                            session_id=session_id,
                            fallback_text=RESUME_DEFAULT_TEXT,
                        )
                    )
                    if pause_intent is None:
                        conn.execute(
                            "INSERT INTO restart_resumes(message_id, run_id, agent,"
                            " session_id, checkpoint_path, checkpoint_json, state,"
                            " reason, requested_at, created_at, updated_at,"
                            " resumed_at, kind)"
                            " VALUES (?, ?, ?, ?, ?, ?, 'requeued', ?, ?, ?, ?, NULL, 'pause')",
                            (
                                message["id"],
                                run_id,
                                run["agent"],
                                session_id,
                                checkpoint_path,
                                json.dumps(checkpoint, ensure_ascii=False, sort_keys=True),
                                reason or PAUSE_REASON,
                                run["paused_at"] or now,
                                now,
                                now,
                            ),
                        )
                    else:
                        restart_resume.record_checkpoint(
                            conn,
                            message_id=message["id"],
                            run_id=run_id,
                            agent=run["agent"],
                            session_id=session_id,
                            checkpoint=checkpoint,
                            checkpoint_path=checkpoint_path,
                            agent_written=True,
                            reason=pause_intent.get("reason") or PAUSE_REASON,
                            requested_at=pause_intent.get("requested_at"),
                        )
                conn.execute(
                    "UPDATE restart_resumes SET kind = 'pause', state = 'requeued',"
                    " run_id = ?, session_id = COALESCE(session_id, ?), updated_at = ?"
                    " WHERE message_id = ?",
                    (run_id, session_id, now, message["id"]),
                )
                updated = conn.execute(
                    "UPDATE messages SET state = 'queued', lease_until = NULL,"
                    " claimed_at = NULL, not_before = NULL, completed_at = NULL,"
                    " last_error = NULL, updated_at = ? WHERE id = ? AND state = 'paused'",
                    (now, message["id"]),
                )
                if not updated.rowcount:
                    raise RuntimeError(f"message {message['id']} changed while resuming")
                db.audit(
                    conn,
                    actor,
                    "run.resume_requested",
                    run_id,
                    {
                        "message_id": message["id"],
                        "agent": run["agent"],
                        "session_id": session_id,
                        "reason": reason or "operator resume",
                    },
                )
                return {
                    **base,
                    "state": "queued",
                    "message_state": "queued",
                    "resumed": True,
                    "already": False,
                    "pause_cancelled": False,
                    "active_run_id": None,
                    "session_id": session_id,
                }
            if state == "queued":
                conn.execute(
                    "UPDATE restart_resumes SET state = 'requeued', updated_at = ?"
                    " WHERE message_id = ? AND kind = 'pause' AND state != 'requeued'",
                    (now, message["id"]),
                )
                return {
                    **base,
                    "state": "queued",
                    "message_state": "queued",
                    "resumed": True,
                    "already": True,
                    "pause_cancelled": False,
                    "active_run_id": None,
                    "session_id": message["session_id"],
                }
            if state in ("claimed", "running"):
                return {
                    **base,
                    "state": "running",
                    "message_state": state,
                    "resumed": True,
                    "already": True,
                    "pause_cancelled": False,
                    "active_run_id": latest["id"] if latest is not None else None,
                    "session_id": message["session_id"],
                }
            raise RuntimeError(f"message {message['id']} is {state}, not paused")
        raise RuntimeError(f"run is {run['status']}, not paused")


def reconcile_on_boot(conn, settings, intent: dict) -> bool:
    """Keep/complete a pause intent across a supervisor restart.

    Returns True when the intent is still a pause (the message is not
    terminal); restart_resume's generic restart reconciliation then leaves it
    alone. A pause request interrupted before the runner parked is turned into
    a paused message here with the same session and checkpoint.
    """
    message = conn.execute(
        "SELECT * FROM messages WHERE id = ?", (intent["message_id"],)
    ).fetchone()
    if message is None or message["state"] in inbox.TERMINAL_STATES:
        return False
    now = db.iso()
    changed = False
    session_id = message["session_id"] or intent["session_id"]
    if message["state"] in ("claimed", "running"):
        if intent["run_id"]:
            run = conn.execute(
                "SELECT status FROM runs WHERE id = ?", (intent["run_id"],)
            ).fetchone()
            if run is not None and run["status"] in ("running", "failed"):
                conn.execute(
                    "UPDATE runs SET status = 'paused', paused_at = ?, error = NULL,"
                    " stop_cause = NULL, ended_at = COALESCE(ended_at, ?),"
                    " heartbeat_at = COALESCE(heartbeat_at, ?)"
                    " WHERE id = ? AND status IN ('running', 'failed')",
                    (now, now, now, intent["run_id"]),
                )
            conn.execute(
                "UPDATE agents SET state = 'idle', last_seen_at = ? WHERE name = ?",
                (now, intent["agent"] or message["recipient"]),
            )
        conn.execute(
            "UPDATE messages SET state = 'paused', lease_until = NULL, claimed_at = NULL,"
            " not_before = NULL, completed_at = NULL, attempts = MAX(0, attempts - 1),"
            " updated_at = ? WHERE id = ?",
            (now, intent["message_id"]),
        )
        changed = True
    if message["session_id"] is None and session_id:
        conn.execute(
            "UPDATE messages SET session_id = ?, updated_at = ? WHERE id = ?",
            (session_id, now, intent["message_id"]),
        )
        changed = True
    if not intent["checkpoint_json"] and intent["run_id"]:
        out_dir = settings.out_dir / intent["run_id"]
        checkpoint, _agent_written, checkpoint_path = restart_resume.capture_checkpoint(
            settings,
            result_path=out_dir / "result.json",
            out_dir=out_dir,
            run_id=intent["run_id"],
            session_id=session_id,
            fallback_text=RESUME_DEFAULT_TEXT,
        )
        restart_resume.record_checkpoint(
            conn,
            message_id=intent["message_id"],
            run_id=intent["run_id"],
            agent=intent["agent"],
            session_id=session_id,
            checkpoint=checkpoint,
            checkpoint_path=checkpoint_path,
            agent_written=True,
            reason=intent["reason"] or PAUSE_REASON,
            requested_at=intent["requested_at"],
        )
        changed = True
    if intent["state"] in ACTIVE_INTENT_STATES:
        conn.execute(
            "UPDATE restart_resumes SET kind = 'pause', state = 'requeued',"
            " updated_at = ? WHERE message_id = ?",
            (now, intent["message_id"]),
        )
        changed = True
    if changed:
        db.audit(
            conn,
            "supervisor",
            "pause.reconciled_on_boot",
            intent["run_id"] or intent["message_id"],
            {
                "message_id": intent["message_id"],
                "run_id": intent["run_id"],
                "session_id": session_id,
            },
        )
    return True
