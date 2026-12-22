"""Intent-fingerprint claim registry (SI-049).

SI-041 coalesces replays that share a ``root_id``. The same ask often arrives
again in a different thread (a forwarded ticket, a peer reminder, a scheduler
tick with a fresh message), which that check cannot see. This module records a
claim per normalized intent at enqueue time and reports a second live claim from
a *different* root, so the org does not pay twice for the same work.

Advisory first (``AGENTSCTL_CLAIM_MODE=advisory``, the default): record both
messages and log ``claim_conflict`` without dropping work. ``enforce`` cancels
the later message with ``code=duplicate`` citing the claim. ``off`` disables the
check but still records claims for visibility.

False-positive guard (<=2% budget): identity is an exact hash of a deliberately
conservative normalization -- lowercased, whitespace-collapsed body with message
and run ids, absolute paths, timestamps, bare PR numbers and commit hashes
replaced by placeholders, plus recipient, project and an explicit work target
(branch or ``repo#PR``) when the message names one. A paraphrase that changes a
verb or noun does not match, so only asks that are identical after normalization
collide. Run advisory for at least 7 days and measure the ratio of
``claim_conflict`` rows to live claims before switching to enforce; the audit
rows are the evidence, and ``agentsctl claims --json`` shows the same set.
"""

from __future__ import annotations

import hashlib
import json
import os
import re

from . import db

CLAIM_MODE_ENV = "AGENTSCTL_CLAIM_MODE"
CLAIM_MODES = ("off", "advisory", "enforce")
DEFAULT_CLAIM_MODE = "advisory"
LIVE_STATES = ("queued", "claimed", "running")

_MSG_ID_RE = re.compile(r"\b(?:msg|run|out|d|sched|evt)_[0-9a-zA-Z]+\b")
_ABS_PATH_RE = re.compile(r"(?<![\w.])/(?:[\w.+-]+/)+[\w.+-]*")
_ISO_RE = re.compile(r"\d{4}-\d{2}-\d{2}(?:[t ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?z?)?")
_SHA_RE = re.compile(r"\b[0-9a-f]{7,40}\b")
_PR_RE = re.compile(r"(?<![\w/&])#\d+\b")
_WS_RE = re.compile(r"\s+")


def claim_mode(value: str | None = None) -> str:
    """Current mode; invalid or unknown values fall back to advisory."""
    raw = (value or os.environ.get(CLAIM_MODE_ENV) or DEFAULT_CLAIM_MODE).strip().lower()
    return raw if raw in CLAIM_MODES else DEFAULT_CLAIM_MODE


def normalize_text(text: str) -> str:
    """Body text with volatile fields replaced, lowercased and collapsed."""
    out = str(text or "").lower()
    out = _ISO_RE.sub("<ts>", out)
    out = _MSG_ID_RE.sub("<id>", out)
    out = _ABS_PATH_RE.sub("<path>", out)
    out = _SHA_RE.sub("<sha>", out)
    out = _PR_RE.sub("<pr>", out)
    return _WS_RE.sub(" ", out).strip()


def intent_fingerprint(
    recipient: str,
    subject: str,
    body: str,
    project: str | None = None,
    target: dict | None = None,
) -> str:
    """Stable hash of one normalized intent.

    ``target`` is the explicit work item (branch or ``repo#PR``) when the
    message names one; it is kept verbatim so two different PRs with identical
    wording stay distinct.
    """
    payload = json.dumps(
        {
            "to": str(recipient or ""),
            "project": str(project or "").lower(),
            "subject": normalize_text(subject),
            "body": normalize_text(body),
            "target": target or None,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def envelope_fingerprint(envelope) -> tuple[str, dict | None]:
    """Fingerprint for an :class:`~agentsctl.models.Envelope` plus its target."""
    from . import inbox

    target = inbox.work_target(envelope.subject, envelope.body)
    return (
        intent_fingerprint(
            envelope.to, envelope.subject, envelope.body, envelope.project, target
        ),
        target,
    )


def record(conn, envelope, fingerprint: str, target: dict | None = None) -> str:
    """Store the claim for ``envelope`` and return its id."""
    claim_id = db.new_id("claim")
    conn.execute(
        """
        INSERT INTO intent_claims(
            id, fingerprint, message_id, root_id, recipient, project, target_json, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            claim_id,
            fingerprint,
            envelope.id,
            envelope.root_id,
            envelope.to,
            envelope.project,
            db.dumps(target or {}),
            db.iso(),
        ),
    )
    return claim_id


def live_peer(conn, fingerprint: str, envelope) -> dict | None:
    """Another live claim for the same fingerprint from a different root."""
    row = conn.execute(
        """
        SELECT c.id AS claim_id, c.fingerprint, c.message_id, c.root_id,
               c.recipient, c.created_at, m.state, m.subject
        FROM intent_claims c
        JOIN messages m ON m.id = c.message_id
        WHERE c.fingerprint = ?
          AND c.message_id <> ?
          AND c.root_id <> ?
          AND m.state IN (?, ?, ?)
        ORDER BY c.created_at ASC
        LIMIT 1
        """,
        (fingerprint, envelope.id, envelope.root_id, *LIVE_STATES),
    ).fetchone()
    return db.row_to_dict(row) if row is not None else None


def recent(conn, live_only: bool = True, limit: int = 100) -> list[dict]:
    """Claims with their message and run, newest first."""
    where = "WHERE m.state IN (?, ?, ?)" if live_only else ""
    params = list(LIVE_STATES) if live_only else []
    rows = conn.execute(
        f"""
        SELECT c.id AS claim_id, c.fingerprint, c.message_id, c.root_id,
               c.recipient, c.project, c.target_json, c.created_at,
               m.state, m.subject, m.cancel_detail
        FROM intent_claims c
        JOIN messages m ON m.id = c.message_id
        {where}
        ORDER BY c.created_at DESC
        LIMIT ?
        """,
        (*params, int(limit)),
    ).fetchall()
    items = []
    for row in rows:
        item = db.row_to_dict(row)
        item["target"] = db.loads(item.pop("target_json", "{}"), {}) or {}
        item["runs"] = [
            db.row_to_dict(run)
            for run in conn.execute(
                "SELECT id, status, started_at FROM runs WHERE message_id = ? ORDER BY started_at DESC",
                (item["message_id"],),
            ).fetchall()
        ]
        item["cancel_detail"] = db.loads(item.get("cancel_detail"), {}) or {}
        items.append(item)
    return items


def apply(conn, envelope, mode: str | None = None) -> dict:
    """Record a claim and (in enforce mode) cancel a duplicate.

    Called from ``inbox.enqueue`` inside its transaction. Returns a small
    summary so callers and tests can assert what happened without re-reading
    the audit table.
    """
    from . import inbox

    fingerprint, target = envelope_fingerprint(envelope)
    claim_id = record(conn, envelope, fingerprint, target)
    mode = claim_mode(mode)
    peer = live_peer(conn, fingerprint, envelope) if mode != "off" else None
    if peer is None:
        return {"claim": claim_id, "fingerprint": fingerprint, "conflict": None}

    db.audit(
        conn,
        "supervisor",
        "claim_conflict",
        envelope.id,
        {
            "claim": claim_id,
            "of_claim": peer["claim_id"],
            "of_message": peer["message_id"],
            "root_id": envelope.root_id,
            "other_root_id": peer["root_id"],
            "fingerprint": fingerprint,
            "mode": mode,
        },
    )
    detail = {"claim": claim_id, "of": peer["message_id"], "of_claim": peer["claim_id"]}
    if mode == "enforce":
        inbox.set_state(
            conn,
            envelope.id,
            "cancelled",
            reason=f"duplicate of {peer['message_id']} by intent claim",
            code="duplicate",
            actor="supervisor",
        )
        conn.execute(
            "UPDATE messages SET cancel_detail = ? WHERE id = ?",
            (db.dumps(detail), envelope.id),
        )
    return {"claim": claim_id, "fingerprint": fingerprint, "conflict": peer, "detail": detail}
