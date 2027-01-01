"""External-service task contract v0: envelope, expiry and terminal payload.

Implements the caller-facing parts of the home-side contract (sections 2-5 and
8) that sit on top of the existing inbox:

* ``validate_envelope`` / ``accept_task`` validate an ``envelope_version`` 0
  payload and enqueue it through ``inbox.enqueue`` keyed by ``caller_task_id``.
* ``reap_deadlines`` expires queued/claimed/running/waiting tasks past
  ``deadline_at`` plus a grace window.
* ``terminal_payload`` is the one serializer behind poll, callback and any
  result file, so all three are byte-identical for the same task.

Transport, authentication and callback delivery live elsewhere (WS1/WS3); this
module never sends a callback and never reads a caller secret. Field names are
additive-only for contract v0.x.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from datetime import datetime, timedelta
from typing import Any, Iterable

from . import db, inbox
from .models import PRIORITIES, Envelope, normalize_answer

ENVELOPE_VERSION = "0"
TASK_CLASSES = ("task", "question", "report", "review_request", "escalation")
CALLBACK_MODES = ("webhook", "pull", "none")
WAIT_MODES = ("async", "sync")
CALLBACK_EVENTS = ("accepted", "running", "needs_input", "terminal")

# ``refs`` is caller data, but internal code also reads it: runner.py trusts
# ``refs.tier``/``refs.runner``, inbox.claim trusts ``refs.outside_window`` and
# the payload serializer trusts ``refs.reason``/``refs.failure``. A caller gets
# exactly the contract's keys; anything else is rejected before enqueue.
ALLOWED_REFS_FIELDS = frozenset({"correlation_id", "client_version", "callback", "wait"})
ALLOWED_CALLBACK_FIELDS = frozenset({"mode", "url", "secret_ref", "events"})
ALLOWED_WAIT_FIELDS = frozenset({"mode", "timeout_seconds"})

ENVELOPE_FIELDS = frozenset(
    {
        "envelope_version",
        "caller",
        "caller_task_id",
        "agent",
        "task_class",
        "project",
        "priority",
        "subject",
        "body",
        "refs",
        "deadline_seconds",
        "max_attempts",
        "expects_reply",
        "thread_id",
        "reply_to",
    }
)
# Scope fields a caller may never supply. They are rejected, not ignored, so a
# caller cannot smuggle a wider branch/worktree/tool set into the task.
PRIVILEGED_FIELDS = frozenset(
    {"branch", "worktree", "scope", "tools", "state", "attempts", "session_id", "max_runtime_s"}
)

# Contract rejection codes and their HTTP status. WS1 maps ``Rejection.status``
# straight onto the ingress response; nothing here creates a message row.
REJECTION_STATUS = {
    "envelope_invalid": 400,
    "unauthenticated": 401,
    "agent_not_allowed": 403,
    "idempotency_conflict": 409,
    "project_unknown": 422,
    "rate_limited": 429,
    "not_accepting": 503,
}

DEFAULT_DEADLINE_SECONDS = 3600
MIN_DEADLINE_SECONDS = 60
MAX_DEADLINE_SECONDS = 86400
DEFAULT_MAX_ATTEMPTS = 2
MAX_ATTEMPTS = 3
MAX_REFS_BYTES = 4096
MAX_CALLER_TASK_ID = 128
MAX_SUBJECT = 200

_EXTERNAL_KEY_PREFIX = "external:"
_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_PR_URL_RE = re.compile(r"/pull/(\d+)\b")

# Internal states that are non-terminal and therefore subject to the deadline
# sweep. ``waiting`` is the test-lane park; it has no public name but must not
# outlive its deadline either.
EXPIRING_STATES = ("queued", "claimed", "running", "waiting", "needs_input")
DEADLINE_GRACE_SECONDS = 60
_GRACE_ENV = "AGENTSCTL_DEADLINE_GRACE_SECONDS"


class Rejection(ValueError):
    """A final, structured rejection. No work has been created for it."""

    def __init__(self, code: str, *, field: str | None = None, detail: str = "") -> None:
        if code not in REJECTION_STATUS:
            raise ValueError(f"unknown rejection code {code!r}")
        self.code = code
        self.field = field
        self.detail = detail
        super().__init__(self.message())

    @property
    def status(self) -> int:
        return REJECTION_STATUS[self.code]

    def message(self) -> str:
        if self.field:
            return f"{self.code}: {self.field}: {self.detail}" if self.detail else f"{self.code}: {self.field}"
        return f"{self.code}: {self.detail}" if self.detail else self.code

    def as_dict(self) -> dict:
        return {"error": self.code, "field": self.field, "detail": self.detail}


class UnknownTask(KeyError):
    """No message exists for the requested task id."""


def _field(code: str, field: str, detail: str) -> Rejection:
    return Rejection(code, field=field, detail=detail)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _optional_str(payload: dict, field: str) -> str | None:
    value = payload.get(field)
    if value is None:
        return None
    if not isinstance(value, str):
        raise _field("envelope_invalid", field, "must be a string")
    return value.strip() or None


def body_hash(body: str) -> str:
    """Hash of the caller's body exactly as supplied: the idempotency witness."""
    return hashlib.sha256(str(body).encode("utf-8")).hexdigest()


def external_key(caller_id: str, caller_task_id: str) -> str:
    """Inbox idempotency key for one caller task id.

    Namespaced by caller so two external services can use the same task id
    without colliding with each other or with dispatch keys.
    """
    return f"{_EXTERNAL_KEY_PREFIX}{caller_id}:{caller_task_id}"


def _validate_refs_block(refs: dict) -> None:
    for key in refs:
        if key not in ALLOWED_REFS_FIELDS:
            raise _field(
                "envelope_invalid",
                f"refs.{key}",
                "privileged or unknown refs field may not be supplied by a caller",
            )

    callback = refs.get("callback")
    if callback is not None:
        if not isinstance(callback, dict):
            raise _field("envelope_invalid", "refs.callback", "must be an object")
        if "secret" in callback:
            raise _field(
                "envelope_invalid",
                "refs.callback.secret",
                "secrets may not be supplied in the envelope; use secret_ref",
            )
        unknown = sorted(set(callback) - ALLOWED_CALLBACK_FIELDS)
        if unknown:
            raise _field("envelope_invalid", f"refs.callback.{unknown[0]}", "unknown field")
        mode = callback.get("mode")
        if mode is not None and mode not in CALLBACK_MODES:
            raise _field("envelope_invalid", "refs.callback.mode", f"must be one of {', '.join(CALLBACK_MODES)}")
        url = callback.get("url")
        if url is not None and not (isinstance(url, str) and url.startswith(("http://", "https://"))):
            raise _field("envelope_invalid", "refs.callback.url", "must be an http(s) URL")
        secret_ref = callback.get("secret_ref")
        if secret_ref is not None and not isinstance(secret_ref, str):
            raise _field("envelope_invalid", "refs.callback.secret_ref", "must be a string")
        events = callback.get("events")
        if events is not None and not (
            isinstance(events, list) and all(isinstance(item, str) for item in events)
        ):
            raise _field("envelope_invalid", "refs.callback.events", "must be a list of strings")

    wait = refs.get("wait")
    if wait is not None:
        if not isinstance(wait, dict):
            raise _field("envelope_invalid", "refs.wait", "must be an object")
        unknown = sorted(set(wait) - ALLOWED_WAIT_FIELDS)
        if unknown:
            raise _field("envelope_invalid", f"refs.wait.{unknown[0]}", "unknown field")
        mode = wait.get("mode")
        if mode is not None and mode not in WAIT_MODES:
            raise _field("envelope_invalid", "refs.wait.mode", f"must be one of {', '.join(WAIT_MODES)}")
        timeout = wait.get("timeout_seconds")
        if timeout is not None and not (_is_int(timeout) and 1 <= timeout <= 20):
            raise _field("envelope_invalid", "refs.wait.timeout_seconds", "must be an integer 1..20")


def validate_envelope(
    payload: Any,
    *,
    caller_id: str | None = None,
    allowed_agents: Iterable[str] | None = None,
    projects: Iterable[str] | None = None,
    max_deadline_seconds: int | None = None,
    max_priority: str | None = None,
    now: str | None = None,
) -> dict:
    """Validate one v0 envelope and return the normalised fields.

    ``caller_id`` is the authenticated identity supplied by the transport; when
    given, the envelope's ``caller.id`` must match it. ``allowed_agents`` and
    ``projects`` are the caller's registry allowlists; ``None`` means the
    transport has already checked them (mail/cron callers).
    """
    if not isinstance(payload, dict):
        raise _field("envelope_invalid", "envelope", "must be an object")

    if "envelope_version" not in payload:
        raise _field("envelope_invalid", "envelope_version", "is required")
    version = payload.get("envelope_version")
    if not isinstance(version, str) or version != ENVELOPE_VERSION:
        raise _field("envelope_invalid", "envelope_version", f"must be {ENVELOPE_VERSION!r}")

    unknown = sorted(set(payload) - ENVELOPE_FIELDS)
    if unknown:
        field = unknown[0]
        if field in PRIVILEGED_FIELDS:
            raise _field("envelope_invalid", field, "privileged field may not be supplied by a caller")
        raise _field("envelope_invalid", field, "unknown field")

    caller = payload.get("caller")
    if not isinstance(caller, dict):
        raise _field("envelope_invalid", "caller", "must be an object with id and secret_ref")
    caller_obj_id = caller.get("id")
    if not isinstance(caller_obj_id, str) or not _SLUG_RE.match(caller_obj_id.strip()):
        raise _field("envelope_invalid", "caller.id", "must be a slug")
    caller_obj_id = caller_obj_id.strip()
    if caller_id is not None and caller_obj_id != str(caller_id):
        raise _field("envelope_invalid", "caller.id", "does not match the authenticated caller")
    secret_ref = caller.get("secret_ref")
    if secret_ref is not None and not isinstance(secret_ref, str):
        raise _field("envelope_invalid", "caller.secret_ref", "must be a string")
    extra_caller = sorted(set(caller) - {"id", "secret_ref"})
    if extra_caller:
        raise _field("envelope_invalid", f"caller.{extra_caller[0]}", "unknown field")

    task_id = payload.get("caller_task_id")
    if not isinstance(task_id, str) or not task_id.strip():
        raise _field("envelope_invalid", "caller_task_id", "is required")
    task_id = task_id.strip()
    if len(task_id) > MAX_CALLER_TASK_ID:
        raise _field("envelope_invalid", "caller_task_id", f"must be at most {MAX_CALLER_TASK_ID} chars")

    agent = payload.get("agent")
    if not isinstance(agent, str) or not _SLUG_RE.match(agent.strip()):
        raise _field("envelope_invalid", "agent", "must be an agent slug")
    agent = agent.strip()
    allowed = {str(name) for name in allowed_agents} if allowed_agents is not None else None
    if allowed is not None and agent not in allowed:
        raise _field("agent_not_allowed", "agent", f"{agent!r} is not in this caller's allowlist")

    if "task_class" not in payload:
        raise _field("envelope_invalid", "task_class", "is required")
    task_class = payload.get("task_class")
    if not isinstance(task_class, str) or task_class not in TASK_CLASSES:
        raise _field("envelope_invalid", "task_class", f"must be one of {', '.join(TASK_CLASSES)}")

    project = _optional_str(payload, "project")
    if project is not None:
        if not _SLUG_RE.match(project):
            raise _field("envelope_invalid", "project", "must be a project slug")
        known = {str(slug) for slug in projects} if projects is not None else None
        if known is not None and project not in known:
            raise _field("project_unknown", "project", f"{project!r} is not a registered project")

    priority = str(payload.get("priority", "normal")).strip().lower()
    if priority not in PRIORITIES:
        raise _field("envelope_invalid", "priority", f"must be one of {', '.join(PRIORITIES)}")
    clamps: list[str] = []
    if max_priority in PRIORITIES and PRIORITIES[priority] > PRIORITIES[max_priority]:
        priority = str(max_priority)
        clamps.append("priority")

    subject = payload.get("subject")
    if not isinstance(subject, str) or not subject.strip():
        raise _field("envelope_invalid", "subject", "is required")
    subject = subject.strip()
    if len(subject) > MAX_SUBJECT:
        raise _field("envelope_invalid", "subject", f"must be at most {MAX_SUBJECT} chars")

    body = payload.get("body")
    if not isinstance(body, str) or not body.strip():
        raise _field("envelope_invalid", "body", "is required")

    refs = payload.get("refs", {})
    if refs is None:
        refs = {}
    if not isinstance(refs, dict):
        raise _field("envelope_invalid", "refs", "must be an object")
    encoded = json.dumps(refs, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(encoded) > MAX_REFS_BYTES:
        raise _field("envelope_invalid", "refs", f"must be at most {MAX_REFS_BYTES} bytes")
    _validate_refs_block(refs)

    deadline = payload.get("deadline_seconds", DEFAULT_DEADLINE_SECONDS)
    if not _is_int(deadline) or not (MIN_DEADLINE_SECONDS <= deadline <= MAX_DEADLINE_SECONDS):
        raise _field(
            "envelope_invalid",
            "deadline_seconds",
            f"must be an integer {MIN_DEADLINE_SECONDS}..{MAX_DEADLINE_SECONDS}",
        )
    if max_deadline_seconds is not None:
        caller_max = int(max_deadline_seconds)
        if deadline > caller_max:
            if caller_max < MIN_DEADLINE_SECONDS:
                # A caller maximum below the contract minimum cannot be honoured;
                # clamping up would accept a deadline larger than the caller allows.
                raise _field(
                    "envelope_invalid",
                    "deadline_seconds",
                    f"caller maximum {caller_max}s is below the minimum {MIN_DEADLINE_SECONDS}s",
                )
            deadline = caller_max
            clamps.append("deadline_seconds")

    max_attempts = payload.get("max_attempts", DEFAULT_MAX_ATTEMPTS)
    if not _is_int(max_attempts) or not (1 <= max_attempts <= MAX_ATTEMPTS):
        raise _field("envelope_invalid", "max_attempts", f"must be an integer 1..{MAX_ATTEMPTS}")

    expects_reply = payload.get("expects_reply", False)
    if not isinstance(expects_reply, bool):
        raise _field("envelope_invalid", "expects_reply", "must be a boolean")

    thread_id = _optional_str(payload, "thread_id")
    reply_to = _optional_str(payload, "reply_to")

    accepted_at = now or db.iso()
    deadline_at = db.iso(db.parse_iso(accepted_at) + timedelta(seconds=int(deadline)))

    return {
        "envelope_version": ENVELOPE_VERSION,
        "caller": caller_obj_id,
        "caller_task_id": task_id,
        "agent": agent,
        "task_class": task_class,
        "project": project,
        "priority": priority,
        "subject": subject,
        "body": body,
        "refs": dict(refs),
        # Tolerated, never acted on here: WS3 owns callback delivery and sync wait.
        "callback": dict(refs.get("callback") or {}),
        "wait": dict(refs.get("wait") or {}),
        "deadline_seconds": int(deadline),
        "deadline_at": deadline_at,
        "max_attempts": int(max_attempts),
        "expects_reply": expects_reply,
        "thread_id": thread_id,
        "reply_to": reply_to,
        "accepted_at": accepted_at,
        "body_hash": body_hash(body),
        "clamps": clamps,
    }


def external_meta(row) -> dict:
    refs = db.loads(row["refs_json"], {}) or {}
    meta = refs.get("external") if isinstance(refs, dict) else None
    return meta if isinstance(meta, dict) else {}


def find_task(conn: sqlite3.Connection, key: str) -> sqlite3.Row | None:
    """Find the message a caller task id already created.

    Checks the authoritative idempotency key, the dispatch aliases recorded for
    dispatches whose key was explicit, and the external metadata written by
    ``accept_task``. All three are tolerated because the same task may have been
    written by a different path (mail, dispatch or an older ingress).
    """
    row = conn.execute("SELECT * FROM messages WHERE idempotency_key = ?", (key,)).fetchone()
    if row is not None:
        return row
    row = conn.execute(
        "SELECT m.* FROM messages m JOIN dispatch_aliases a ON a.message_id = m.id WHERE a.key = ?",
        (key,),
    ).fetchone()
    if row is not None:
        return row
    caller, _, caller_task_id = key[len(_EXTERNAL_KEY_PREFIX) :].partition(":")
    if caller and caller_task_id:
        return conn.execute(
            """
            SELECT * FROM messages
            WHERE json_extract(refs_json, '$.external.caller') = ?
              AND json_extract(refs_json, '$.external.caller_task_id') = ?
            ORDER BY created_at DESC LIMIT 1
            """,
            (caller, caller_task_id),
        ).fetchone()
    return None


def _prior_body_hash(row) -> str | None:
    meta = external_meta(row)
    prior = meta.get("body_hash")
    if isinstance(prior, str) and prior:
        return prior
    body = row["body"]
    return body_hash(body) if isinstance(body, str) and body else None


def _accepted_response(row, *, replay: bool) -> dict:
    refs = db.loads(row["refs_json"], {}) or {}
    return {
        "task_id": row["id"],
        "thread_id": row["root_id"],
        "state": public_state(row),
        "deadline_at": refs.get("deadline_at"),
        "idempotent_replay": replay,
        "poll": {"command": f"agentsctl submit status {row['id']}"},
    }


def accept_task(
    conn: sqlite3.Connection,
    payload: Any,
    *,
    caller_id: str | None = None,
    allowed_agents: Iterable[str] | None = None,
    projects: Iterable[str] | None = None,
    max_deadline_seconds: int | None = None,
    max_priority: str | None = None,
    mailbox: inbox.Mailbox | None = None,
    brief_dir=None,
    agents=None,
    org=None,
    now: str | None = None,
) -> dict:
    """Validate ``payload`` and enqueue it, or return the existing task.

    Idempotency is ``(caller, caller_task_id)`` plus the body hash: a replay
    returns the original ``task_id`` with ``idempotent_replay: true``; the same
    key with a different body raises ``409 idempotency_conflict``. No row is
    created for a rejection.
    """
    accepted = validate_envelope(
        payload,
        caller_id=caller_id,
        allowed_agents=allowed_agents,
        projects=projects,
        max_deadline_seconds=max_deadline_seconds,
        max_priority=max_priority,
        now=now,
    )
    key = external_key(accepted["caller"], accepted["caller_task_id"])

    existing = find_task(conn, key)
    if existing is not None:
        prior = _prior_body_hash(existing)
        if prior is not None and prior != accepted["body_hash"]:
            raise _field(
                "idempotency_conflict",
                "caller_task_id",
                "same caller_task_id with a different body",
            )
        return _accepted_response(existing, replay=True)

    refs = dict(accepted["refs"])
    refs["deadline_seconds"] = accepted["deadline_seconds"]
    refs["deadline_at"] = accepted["deadline_at"]
    refs["external"] = {
        "version": ENVELOPE_VERSION,
        "caller": accepted["caller"],
        "caller_task_id": accepted["caller_task_id"],
        "body_hash": accepted["body_hash"],
        "received_at": accepted["accepted_at"],
        "deadline_at": accepted["deadline_at"],
    }
    if accepted["clamps"]:
        refs["external"]["clamps"] = list(accepted["clamps"])
    if accepted["callback"]:
        refs["callback"] = accepted["callback"]
    if accepted["wait"]:
        refs["wait"] = accepted["wait"]

    envelope = Envelope(
        to=accepted["agent"],
        sender=accepted["caller"],
        type=accepted["task_class"],
        subject=accepted["subject"],
        body=accepted["body"],
        project=accepted["project"],
        priority=accepted["priority"],
        refs=refs,
        expects_reply=accepted["expects_reply"],
        max_attempts=accepted["max_attempts"],
        root_id=accepted["thread_id"],
        reply_to=accepted["reply_to"],
        idempotency_key=key,
        created_at=accepted["accepted_at"],
    )
    try:
        message_id = inbox.enqueue(
            conn,
            envelope,
            mailbox=mailbox,
            agents=agents,
            brief_dir=brief_dir,
            org=org,
        )
    except sqlite3.IntegrityError:
        # A concurrent submission won the unique key. Resolve it like a replay.
        raced = find_task(conn, key)
        if raced is None:
            raise
        prior = _prior_body_hash(raced)
        if prior is not None and prior != accepted["body_hash"]:
            raise _field(
                "idempotency_conflict",
                "caller_task_id",
                "same caller_task_id with a different body",
            )
        return _accepted_response(raced, replay=True)

    row = conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
    if row is None:  # pragma: no cover - enqueue always inserts
        raise UnknownTask(message_id)
    response = _accepted_response(row, replay=False)
    # enqueue can cancel the new row as a duplicate of in-flight mail; the task
    # still exists and is resolvable, so report its real state.
    response["state"] = public_state(row)
    return response


# ---------------------------------------------------------------------------
# Deadline expiry
# ---------------------------------------------------------------------------


def deadline_grace(seconds: int | None = None) -> int:
    if seconds is not None:
        return max(0, int(seconds))
    raw = (os.environ.get(_GRACE_ENV) or "").strip()
    if not raw:
        return DEADLINE_GRACE_SECONDS
    try:
        return max(0, int(raw))
    except ValueError:
        return DEADLINE_GRACE_SECONDS


def reap_deadlines(
    conn: sqlite3.Connection,
    *,
    grace_seconds: int | None = None,
    mailbox: inbox.Mailbox | None = None,
    now: str | None = None,
) -> list[dict]:
    """Expire non-terminal tasks past ``deadline_at`` + grace.

    An expired task is internal ``dead`` with ``refs.reason = "expired"``, which
    the payload serializer reports as the public ``expired`` state. Idempotent:
    the row leaves the swept states in the same update that stamps the reason.
    """
    now_ts = now or db.iso()
    now_dt = db.parse_iso(now_ts)
    grace = deadline_grace(grace_seconds)
    rows = conn.execute(
        """
        SELECT * FROM messages
        WHERE state IN (?, ?, ?, ?, ?)
          AND (
            json_extract(refs_json, '$.deadline_at') IS NOT NULL
            OR json_extract(refs_json, '$.external.deadline_at') IS NOT NULL
            OR json_extract(refs_json, '$.deadline_seconds') IS NOT NULL
          )
        """,
        EXPIRING_STATES,
    ).fetchall()
    expired: list[dict] = []
    for row in rows:
        refs = db.loads(row["refs_json"], {}) or {}
        if not isinstance(refs, dict):
            refs = {}
        deadline_at = deadline_at_for(row)
        try:
            deadline_dt = db.parse_iso(str(deadline_at))
        except (TypeError, ValueError):
            # A malformed or absent deadline must not let a task hang forever.
            deadline_dt = None
        if deadline_dt is not None and now_dt < deadline_dt + timedelta(seconds=grace):
            continue
        refs = dict(refs)
        refs["reason"] = "expired"
        refs["expired_at"] = now_ts
        if deadline_at is not None:
            refs["deadline_at"] = deadline_at
        error = f"deadline exceeded: deadline_at {deadline_at} + {grace}s grace"
        with db.transaction(conn):
            updated = conn.execute(
                """
                UPDATE messages SET refs_json = ?, updated_at = ?
                WHERE id = ? AND state IN (?, ?, ?, ?, ?)
                """,
                (db.dumps(refs), now_ts, row["id"], *EXPIRING_STATES),
            )
            if updated.rowcount != 1:
                continue
            if row["state"] == "waiting":
                # A parked parent owns a test child; cancel it so the child
                # cannot run (and later resolve) for an expired task.
                conn.execute(
                    "UPDATE messages SET state = 'cancelled', last_error = ?, updated_at = ?"
                    " WHERE parent_id = ? AND state IN ('queued', 'claimed', 'running', 'paused')",
                    (error, now_ts, row["id"]),
                )
            inbox.set_state(conn, row["id"], "dead", error=error, mailbox=mailbox, actor="supervisor")
        expired.append(
            {
                "id": row["id"],
                "recipient": row["recipient"],
                "state": "dead",
                "public_state": "expired",
                "deadline_at": deadline_at,
            }
        )
    return expired


# ---------------------------------------------------------------------------
# Public state and terminal payload
# ---------------------------------------------------------------------------

PUBLIC_STATES = (
    "queued",
    "running",
    "needs_input",
    "done",
    "failed",
    "dead",
    "expired",
    "cancelled",
)


def _row_refs(row) -> dict:
    refs = db.loads(row["refs_json"], {}) or {}
    return refs if isinstance(refs, dict) else {}


def deadline_at_for(row) -> str | None:
    """Effective deadline for a task row, wherever it was written.

    WS2's ``accept_task`` stores ``refs.deadline_at``. The WS1 ingress stores
    only ``refs.deadline_seconds`` (the envelope's relative deadline), so the
    absolute deadline is derived from the row's ``created_at``. This is the one
    resolution point used by the sweep and the payload, so a task accepted by
    either path expires and reports the same deadline.
    """
    refs = _row_refs(row)
    value = refs.get("deadline_at")
    if isinstance(value, str) and value:
        return value
    meta = refs.get("external")
    if isinstance(meta, dict):
        value = meta.get("deadline_at")
        if isinstance(value, str) and value:
            return value
    seconds = refs.get("deadline_seconds")
    if _is_int(seconds) and seconds > 0:
        try:
            return db.iso(db.parse_iso(str(row["created_at"])) + timedelta(seconds=int(seconds)))
        except (TypeError, ValueError):
            return None
    return None


def public_state(row) -> str:
    """Map an internal message state to the caller-facing v0 state.

    ``user_review``/``user_answer`` are a successful ``done`` carrying the
    human-attention flag; ``dead`` with ``refs.reason == "expired"`` is
    ``expired``; ``claimed``/``running``/``waiting`` are all in-progress
    ``running``.
    """
    state = row["state"]
    if state in {"user_review", "user_answer"}:
        return "done"
    if state == "dead" and _row_refs(row).get("reason") == "expired":
        return "expired"
    if state in ("claimed", "running", "waiting"):
        return "running"
    if state in ("queued", "needs_input", "done", "failed", "dead", "cancelled"):
        return state
    return state


def latest_run(conn: sqlite3.Connection, task_id: str) -> sqlite3.Row | None:
    """The run that decides this task's result: newest by start time, then id."""
    return conn.execute(
        "SELECT * FROM runs WHERE message_id = ? ORDER BY started_at DESC, id DESC LIMIT 1",
        (task_id,),
    ).fetchone()


def _artifact_list(value: Any) -> list[dict]:
    items = value if isinstance(value, list) else []
    out: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        artifact = {
            "type": str(item.get("type") or "note"),
            "url": str(item.get("url") or item.get("path") or ""),
            "description": str(item.get("description") or ""),
        }
        if artifact["url"] or artifact["description"]:
            out.append(artifact)
    return out


def _question_list(value: Any) -> list[str]:
    items = value if isinstance(value, list) else []
    return [str(item) for item in items if str(item).strip()]


def _pr_number(payload: dict, artifacts: list[dict]) -> int | None:
    value = payload.get("pr")
    if _is_int(value):
        return int(value)
    for artifact in artifacts:
        if artifact["type"] != "pr":
            continue
        match = _PR_URL_RE.search(artifact["url"])
        if match:
            return int(match.group(1))
    return None


def _failure_block(state: str, refs: dict, detail: str) -> dict | None:
    if state == "done":
        return None
    stored = refs.get("failure") if isinstance(refs.get("failure"), dict) else {}
    if state == "needs_input":
        return {
            "category": str(stored.get("category") or "needs_input"),
            "retryable": True,
            "detail": detail[:500] or "agent requested input",
        }
    if state not in ("failed", "dead", "expired", "cancelled"):
        return None
    category = str(stored.get("category") or "")
    if not category:
        if state == "expired":
            category = "expired"
        elif state == "dead":
            category = "retry_exhausted"
        elif state == "cancelled":
            category = "cancelled"
        else:
            category = "timeout" if "timeout" in detail.lower() else "agent_error"
    return {
        "category": category,
        "retryable": bool(stored.get("retryable", False)),
        "detail": detail[:500],
    }


def terminal_payload(conn: sqlite3.Connection, task_id: str) -> dict:
    """The one caller-facing payload for a task, terminal or in progress.

    Deterministic for a given database state: every timestamp comes from a
    stored row, never from "now", so a poll and a callback serialize to the same
    bytes. Run ``result_json`` supplies status/summary/artifacts/questions and
    the optional recommendation.
    """
    row = conn.execute("SELECT * FROM messages WHERE id = ?", (task_id,)).fetchone()
    if row is None:
        raise UnknownTask(task_id)
    state = public_state(row)
    refs = _row_refs(row)
    terminal = row["state"] in inbox.TERMINAL_STATES
    run = latest_run(conn, task_id)
    run_payload = db.loads(run["result_json"], {}) if run is not None and run["result_json"] else {}
    if not isinstance(run_payload, dict):
        run_payload = {}

    summary = str(run_payload.get("summary") or "").strip()
    artifacts = _artifact_list(run_payload.get("artifacts"))
    questions = _question_list(run_payload.get("questions"))
    recommendation = str(run_payload.get("recommendation") or "").strip()
    answer, _answer_warnings = normalize_answer(run_payload.get("answer"))
    detail = str(row["last_error"] or "").strip()
    if row["state"] == "cancelled":
        detail = detail or str(row["cancel_reason"] or "")

    stored_question = refs.get("question")
    if isinstance(stored_question, str) and stored_question.strip():
        question_text = stored_question.strip()
    else:
        question_text = "\n".join(questions).strip() or detail

    if state == "done":
        status = "done"
    elif state == "needs_input":
        status = "needs_input"
    elif state in ("failed", "dead", "expired", "cancelled"):
        status = "failed"
    else:
        status = state

    result_block = None
    if state in ("done", "needs_input") or run_payload:
        result_block = {
            "summary": summary,
            "artifacts": artifacts,
            "questions": questions,
            "branch": row["branch"] or run_payload.get("branch"),
            "pr": _pr_number(run_payload, artifacts),
        }
        if recommendation:
            result_block["recommendation"] = recommendation
        if answer:
            result_block["answer"] = answer

    failure = _failure_block(state, refs, detail)
    question = None
    if state == "needs_input":
        question = {"text": question_text or "agent requested input", "resume": {"thread_id": row["root_id"]}}

    requires_review = row["state"] in {"user_review", "user_answer"} or bool(
        run_payload.get("requires_human_review")
    )

    return {
        "task_id": row["id"],
        "thread_id": row["root_id"],
        "run_id": run["id"] if run is not None else None,
        "state": state,
        "status": status,
        "attempts": int(row["attempts"]),
        "max_attempts": int(row["max_attempts"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "started_at": run["started_at"] if run is not None else None,
        "finished_at": row["completed_at"] if terminal else None,
        "deadline_at": deadline_at_for(row),
        "summary": summary,
        "artifacts": artifacts,
        "questions": questions,
        **({"recommendation": recommendation} if recommendation else {}),
        "result": result_block,
        "failure": failure,
        "question": question,
        "requires_human_review": bool(requires_review),
    }


def payload_bytes(conn: sqlite3.Connection, task_id: str) -> bytes:
    """Canonical payload bytes: poll and callback both use these exact bytes."""
    payload = terminal_payload(conn, task_id)
    return (
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n"
    ).encode("utf-8")


def callback_payload(conn: sqlite3.Connection, task_id: str) -> bytes:
    """Callback body. Delivery and signatures are WS3; the body is shared."""
    return payload_bytes(conn, task_id)


def write_terminal_payload(conn: sqlite3.Connection, task_id: str, path) -> str:
    """Write the canonical payload to ``path`` (the result.json data path)."""
    path = str(path)
    with open(path, "wb") as handle:
        handle.write(payload_bytes(conn, task_id))
    return path


def resolve_status(conn: sqlite3.Connection, task_id: str) -> dict:
    """Deterministic status for one task id: run id, state and result payload."""
    payload = terminal_payload(conn, task_id)
    run = latest_run(conn, task_id)
    return {
        "task_id": payload["task_id"],
        "thread_id": payload["thread_id"],
        "run_id": payload["run_id"],
        "state": payload["state"],
        "terminal": payload["state"] in ("done", "needs_input", "failed", "dead", "expired", "cancelled"),
        "run_status": run["status"] if run is not None else None,
        "result": payload["result"],
        "payload": payload,
    }
