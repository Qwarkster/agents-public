#!/usr/bin/env python3
"""Settle a ``needs_input`` parent when an inbound reply answers it (SI-022).

Wired as a ``run.end`` lifecycle hook in ``system/config/org.json``. The hook
receives one JSON event on stdin (``{event, ts, run_id, message_id, ...}``) and
only acts when the run ended ``done`` and the answering message has
``reply_to`` set and a non-empty summary.

Guards, in order:

* A ``needs_input`` row is a human decision channel, so only a human answer may
  close it when the parent run put questions there (``result.json``
  ``questions`` non-empty). An agent reply that merely shares words with the
  ask -- the asker's peer reporting progress, for example -- never settles it.
  This is what keeps a rule-6/grant gate from showing closed without a human:
  2026-12-04, ``msg_1796408982222523a01`` was settled by ``main``'s own report
  to ``pm`` 22s before the human merged, and 66 of the 79 settlements before
  that guard were agent replies to parents that carried questions.
* "Human" is not the sender string: ``sender`` is metadata any agent shell can
  write (``agentsctl send --from`` used to default to it). The answer must carry
  ``refs.operator`` (stamped only by the panel answer endpoint or
  ``agentsctl send --from human --operator``) or a trusted email provenance
  marker (an allowlisted, non-peer address). Human mail from a peer site is
  untrusted by design and cannot close this site's gate.
* The asker's own Q&A (a parent run with no ``questions``) may be settled by an
  agent reply, but only when the parent and reply bodies share at least one
  significant token (lowercased, 4+ characters, trailing ``s`` normalised,
  stopwords removed).
* A human answer closes the parent without the token test: "yes" is a valid
  grant.
* A parent whose latest run result cannot be read -- including a newest run
  that is still running or crashed, so its result is NULL -- is not settled by
  an agent reply: the hook fails closed on gate evidence it cannot see rather
  than letting an older clean run answer for it.

Every non-settlement records a ``message.parent_settle_skip`` audit row with the
reason; a settlement records ``message.parent_settled``.

Failures are swallowed: a hook must never abort the run that fired it.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT / "system") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "system"))

ACTOR = "hook:settle-parent"
MIN_TOKEN_LENGTH = 4
STOPWORDS = frozenset(
    {
        "about", "after", "again", "agent", "agents", "also", "another", "been",
        "before", "being", "both", "could", "would", "should", "does", "doing",
        "done", "each", "from", "have", "here", "into", "just", "like", "made",
        "make", "many", "more", "most", "much", "must", "need", "needs", "only",
        "other", "over", "please", "same", "some", "still", "such", "than",
        "that", "their", "them", "then", "there", "these", "they", "this",
        "those", "through", "under", "until", "very", "want", "well", "what",
        "when", "where", "which", "while", "with", "your", "yours", "sent",
        "reply", "thank", "thanks", "regards", "wrote",
    }
)


def _tokens(text: object) -> set[str]:
    words = set()
    for word in re.findall(r"[a-z0-9]+", str(text or "").lower()):
        if len(word) < MIN_TOKEN_LENGTH or word in STOPWORDS:
            continue
        # "option" and "options" should agree without a real stemmer.
        if len(word) > MIN_TOKEN_LENGTH and word.endswith("s"):
            word = word[:-1]
        words.add(word)
    return words


def _refs(raw: object) -> dict:
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}


def _is_human_answer(reply) -> bool:
    """True when the answering message was written by the human, not an agent.

    ``sender`` is unchecked metadata: ``agentsctl send --from human`` can be run
    by any agent shell, so the string alone is never enough. The panel answer
    endpoint and ``agentsctl send --operator`` stamp ``refs.operator``; email
    intake stamps provenance, and only an allowlisted, authenticated, non-peer
    address is trusted. Peer and external mail cannot close a gate.
    """
    from agentsctl import untrusted

    refs = _refs(reply["refs_json"])
    if untrusted.is_operator(refs):
        return True
    marker = untrusted.from_refs(refs)
    return bool(marker) and marker.get("trusted") is True


def _parent_questions(conn, parent_id: str) -> list[str] | None:
    """The human questions the parent's latest run recorded.

    The newest run may still be running or may have crashed, so its
    ``result_json`` is NULL: that is "unknown", not "no question asked".
    Returns ``None`` when the result is missing or unreadable, so the caller
    can fail closed instead of letting an older readable run answer for it.
    """
    row = conn.execute(
        """
        SELECT result_json FROM runs
        WHERE message_id = ?
        ORDER BY started_at DESC, id DESC LIMIT 1
        """,
        (parent_id,),
    ).fetchone()
    if row is None or row["result_json"] is None:
        return None
    try:
        payload = json.loads(row["result_json"])
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    questions = payload.get("questions")
    if not isinstance(questions, list):
        return None
    return [str(question) for question in questions if str(question).strip()]


def _settle(payload: dict) -> dict:
    """Run the settle logic once. Returns an audit-shaped outcome dict."""
    message_id = str(payload.get("message_id") or "")
    run_id = str(payload.get("run_id") or "")
    if not message_id:
        return {"action": "noop", "reason": "missing message id"}

    from agentsctl import db, inbox
    from agentsctl.config import Settings

    settings = Settings.load()
    conn = db.connect(settings.db_path)
    try:
        db.init_db(conn, fast=True)
        reply = conn.execute(
            "SELECT id, reply_to, body, sender, refs_json FROM messages WHERE id = ?",
            (message_id,),
        ).fetchone()
        if reply is None or not reply["reply_to"]:
            return {"action": "noop", "reason": "reply not found or no reply_to"}
        parent = conn.execute(
            "SELECT id, state, subject, body FROM messages WHERE id = ?", (reply["reply_to"],)
        ).fetchone()
        if parent is None:
            return {"action": "noop", "reason": "parent missing"}
        if parent["state"] != "needs_input":
            return {"action": "noop", "reason": f"parent is {parent['state']}"}

        human_answer = _is_human_answer(reply)
        questions = _parent_questions(conn, parent["id"])
        if not human_answer:
            if questions is None:
                detail = {
                    "answered_by": message_id,
                    "run_id": run_id,
                    "reason": "parent result is unavailable; an agent reply cannot close it",
                }
                db.audit(conn, ACTOR, "message.parent_settle_skip", parent["id"], detail)
                return {"action": "skip", "reason": detail["reason"]}
            if questions:
                detail = {
                    "answered_by": message_id,
                    "run_id": run_id,
                    "questions": len(questions),
                    "reason": "parent asks a human question; an agent reply cannot close it",
                }
                db.audit(conn, ACTOR, "message.parent_settle_skip", parent["id"], detail)
                return {"action": "skip", "reason": detail["reason"]}

        shared = _tokens(parent["body"]) & _tokens(reply["body"])
        if not human_answer and not shared:
            detail = {
                "answered_by": message_id,
                "run_id": run_id,
                "reason": "reply body does not reference the question",
            }
            db.audit(conn, ACTOR, "message.parent_settle_skip", parent["id"], detail)
            return {"action": "skip", "reason": detail["reason"]}

        db.audit(
            conn,
            ACTOR,
            "message.parent_settled",
            parent["id"],
            {
                "answered_by": message_id,
                "run_id": run_id,
                "answerer": "human" if human_answer else "agent",
                "shared_tokens": sorted(shared)[:10],
            },
        )
        inbox.set_state(
            conn,
            parent["id"],
            "done",
            reason=f"answered by {message_id}",
            mailbox=inbox.Mailbox(settings.mail_dir),
            actor=ACTOR,
        )
        return {"action": "settled", "parent": parent["id"]}
    finally:
        conn.close()


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except (json.JSONDecodeError, OSError) as exc:
        print(f"settle-parent: unreadable payload: {exc}", file=sys.stderr)
        return 0
    if payload.get("event") != "run.end":
        return 0
    if payload.get("status") != "done":
        return 0
    if not str(payload.get("summary") or "").strip():
        print("settle-parent: empty summary, not settling", file=sys.stderr)
        return 0
    try:
        outcome = _settle(payload)
    except Exception as exc:  # a hook must never abort the run that fired it
        print(f"settle-parent: {exc}", file=sys.stderr)
        return 0
    print(json.dumps(outcome))
    return 0


if __name__ == "__main__":
    sys.exit(main())
