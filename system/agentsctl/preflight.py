"""Deterministic preflight for agent-dispatched mail.

Answers one question: would sending this message create redundant work?
The check is read-only for the inbox; the caller may audit a rejection, but
this module never enqueues messages or runs.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sqlite3
from datetime import datetime, timedelta, timezone

from . import db
from . import subject as subject_store
from .inbox import TERMINAL_STATES

DUPLICATE_WINDOW_SECONDS = 30 * 60

# A body-only duplicate needs a body substantial enough that an identical copy
# is a re-submission rather than boilerplate ("please", "go ahead").
MIN_DUPLICATE_BODY_CHARS = 40

# Test/diagnostic hook: pin the clock used by the duplicate window. Unset in
# normal operation, where ``db.utcnow()`` applies.
NOW_ENV = "AGENTS_PREFLIGHT_NOW"

# S6 dispatch claim guard. Off unless ``sendwork.review_claim`` (or this env
# override) says on: the merge plan flips it with a one-line config commit, so
# every behaviour change below is inert until then.
REVIEW_CLAIM_ENV = "AGENTSCTL_REVIEW_CLAIM"

# Review-targeting policy (decision.review-targeting-2026-12-08, interim option
# A): a review dispatch must cite its trigger, and routine slice merges ship on
# the PR body's test evidence. Off unless ``sendwork.review_trigger`` (or this
# env override) says on, matching the ``review_claim`` convention.
REVIEW_TRIGGER_ENV = "AGENTSCTL_REVIEW_TRIGGER"

# The risk classes a review dispatch may cite. ``irreversible`` is the catch-all
# for force-push, history rewrite and destroy/overwrite paths.
REVIEW_RISK_CLASSES = (
    "schema-migration",
    "data-migration",
    "auth-security",
    "cutover",
    "cross-project",
    "irreversible",
)

_TRIGGER_KEYS = ("trigger", "risk", "risk_class", "review_trigger")
_TRIGGER_LINE = re.compile(
    r"^\s*(?:review\s+)?trigger\s*[::]\s*(.+)$", re.IGNORECASE | re.MULTILINE
)

_TRIGGER_ALIASES = {
    "schema": "schema-migration",
    "schema migration": "schema-migration",
    "schema-migration": "schema-migration",
    "migration": "schema-migration",
    "data migration": "data-migration",
    "data-migration": "data-migration",
    "auth": "auth-security",
    "authentication": "auth-security",
    "authorization": "auth-security",
    "security": "auth-security",
    "auth-security": "auth-security",
    "cutover": "cutover",
    "cut-over": "cutover",
    "cut over": "cutover",
    "cross-project": "cross-project",
    "cross project": "cross-project",
    "irreversible": "irreversible",
    "destructive": "irreversible",
    "history rewrite": "irreversible",
    "force-push": "irreversible",
    "force push": "irreversible",
    "human": "human-request",
    "human request": "human-request",
    "human-request": "human-request",
    "deviation": "deviation",
}

# Prose fallback: naming the risky surface is its own trigger ("review the auth
# migration"). Deliberately narrower than the explicit trigger line so a routine
# slice merge does not match by accident.
_RISK_PHRASES = (
    "schema migration",
    "data migration",
    "database migration",
    "auth migration",
    "auth change",
    "authentication",
    "authorization",
    "permission change",
    "security",
    "credential",
    "secret rotation",
    "cutover",
    "cut-over",
    "cut over",
    "cross-project",
    "cross project",
    "history rewrite",
    "force-push",
    "force push",
    "data loss",
    "irreversible",
)

_HUMAN_REQUEST_PHRASES = (
    "human request",
    "human asked",
    "human instruction",
    "human directed",
    "human asked for a review",
)

# ``claimed`` is included: a claimed message is already with its recipient.
IN_FLIGHT_STATES = ("queued", "claimed", "running")

# Placeholder lists must track the state tuples: adding a terminal state must
# not require editing every query that filters on TERMINAL_STATES.
_IN_FLIGHT_PLACEHOLDERS = ",".join("?" * len(IN_FLIGHT_STATES))
_TERMINAL_PLACEHOLDERS = ",".join("?" * len(TERMINAL_STATES))

_CLOSED_PR_STATES = ("MERGED", "CLOSED")

# Action classes used by the R2 equivalence key. A task is equivalent only when
# the target (project, PR, head sha) and the action class both match.
ACTION_CLASSES = ("review", "verdict", "merge", "rebase", "fix")
_ACTION_KEYWORDS = (
    ("rebase", ("rebase",)),
    ("merge", ("merge", "land it", "ship it")),
    ("verdict", ("verdict",)),
    ("review", ("review",)),
    ("fix", ("fix", "repair", "hotfix")),
)

_PR_RE = re.compile(r"#(\d{1,7})\b")
_SHA_RE = re.compile(r"\b([0-9a-f]{7,40})\b", re.IGNORECASE)

# State words that make a report carry a delta; absence of every one of these
# (and of a new sha) marks a reply as a plain acknowledgement.
STATE_TOKENS = (
    "merged", "closed", "stale", "queued", "running", "done", "failed",
    "cancelled", "verdict", "approved", "rebase", "fixed", "open",
)


def extract_pr(subject: str | None, refs: dict | None = None) -> int | None:
    """PR number from refs first, then a ``#NNN`` token in the subject."""
    refs = refs or {}
    for key in ("pr", "pr_number", "pull_request", "pull"):
        value = refs.get(key)
        if isinstance(value, int):
            return value
        if isinstance(value, str) and value.isdigit():
            return int(value)
    for value in (subject or "", refs.get("subject") or ""):
        match = _PR_RE.search(str(value))
        if match:
            return int(match.group(1))
    return None


def extract_sha(subject: str | None, refs: dict | None = None, body: str | None = None) -> str | None:
    """Head SHA from refs first, then a 7-40 char hex token in subject/body."""
    refs = refs or {}
    for key in ("head_sha", "sha", "head", "commit"):
        value = refs.get(key)
        if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{7,40}", value, re.IGNORECASE):
            return value.lower()
    for text in (subject or "", body or ""):
        match = _SHA_RE.search(str(text))
        if match:
            return match.group(1).lower()
    return None


def action_class(subject: str | None, refs: dict | None = None, body: str | None = None) -> str:
    """Coarse action class; explicit refs win over subject/body keywords."""
    refs = refs or {}
    explicit = refs.get("action") or refs.get("action_class")
    if isinstance(explicit, str) and explicit.lower() in ACTION_CLASSES:
        return explicit.lower()
    haystack = f"{subject or ''} {body or ''}".casefold()
    for name, words in _ACTION_KEYWORDS:
        if any(word in haystack for word in words):
            return name
    return "review"


def _same_sha(left: str | None, right: str | None) -> bool:
    if not left or not right:
        return False
    left, right = left.lower(), right.lower()
    return left == right or left.startswith(right) or right.startswith(left)


def equivalence_key(subject: str, refs: dict | None, project: str | None, body: str | None = None) -> dict | None:
    """(project, PR, sha, action) for a message, or None when it names no PR."""
    pr = extract_pr(subject, refs)
    if pr is None:
        return None
    return {
        "project": project,
        "pr": pr,
        "sha": extract_sha(subject, refs, body),
        "action": action_class(subject, refs, body),
    }


def find_duplicate_open(
    conn: sqlite3.Connection,
    key: dict,
    exclude_id: str | None = None,
) -> str | None:
    """Id of an open (queued/running) message with the same equivalence key."""
    rows = conn.execute(
        """
        SELECT id, project, subject, body, refs_json, state
        FROM messages
        WHERE state IN (%s)
        ORDER BY created_at, id
        """ % _IN_FLIGHT_PLACEHOLDERS,
        tuple(IN_FLIGHT_STATES),
    ).fetchall()
    for row in rows:
        if exclude_id and row["id"] == exclude_id:
            continue
        refs = db.loads(row["refs_json"], {})
        existing = equivalence_key(row["subject"], refs if isinstance(refs, dict) else {}, row["project"], row["body"])
        if existing is None:
            continue
        if existing["pr"] != key["pr"] or existing["action"] != key["action"]:
            continue
        if (existing["project"] or None) != (key["project"] or None):
            continue
        if key["sha"] and existing["sha"] and not _same_sha(key["sha"], existing["sha"]):
            continue
        return row["id"]
    return None


def _gh_pr_view(pr: int, repo: str | None, fields: str) -> tuple[dict | None, str | None]:
    """Live PR payload for ``fields``, or (None, why ``gh`` could not answer)."""
    command = ["gh", "pr", "view", str(pr), "--json", fields]
    if repo:
        command[3:3] = ["--repo", repo]
    try:
        completed = subprocess.run(command, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        return None, str(exc)
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip().splitlines()
        return None, detail[0] if detail else f"gh exited {completed.returncode}"
    try:
        payload = json.loads(completed.stdout or "{}")
    except (TypeError, json.JSONDecodeError):
        return None, "unparseable gh output"
    if not isinstance(payload, dict):
        return None, "unparseable gh output"
    return payload, None


def pr_guard(pr: int, repo: str | None = None, sha: str | None = None) -> dict:
    """Read live PR state for the R3 stale guard.

    ``available=False`` means ``gh`` could not answer; callers must warn and
    carry on rather than refuse. ``stale`` is true for a merged/closed PR or a
    head that no longer matches ``sha``.
    """
    payload, error = _gh_pr_view(pr, repo, "state,mergedAt,headRefOid")
    if payload is None:
        return {"available": False, "pr": pr, "sha": sha, "stale": False, "warning": error}
    state = str(payload.get("state") or "").upper()
    head = (payload.get("headRefOid") or "").lower() or None
    merged_at = payload.get("mergedAt")
    merged = bool(merged_at) or state == "MERGED"
    mismatch = bool(sha and head and not _same_sha(sha, head))
    return {
        "available": True,
        "pr": pr,
        "sha": sha,
        "state": state or None,
        "merged": merged,
        "merged_at": merged_at,
        "head_sha": head,
        "head_mismatch": mismatch,
        "stale": merged or state in _CLOSED_PR_STATES or mismatch,
    }


def review_claim_enabled(org=None) -> bool:
    """Feature gate for the S6 dispatch claim guard.

    Off unless ``sendwork.review_claim`` (or ``AGENTSCTL_REVIEW_CLAIM``) says
    on, matching the ``low_power`` convention: one config commit flips it and
    the code path below stays inert until then.
    """
    raw = getattr(org, "sendwork", None) if org is not None else None
    if isinstance(raw, dict):
        claim = raw.get("review_claim")
        if isinstance(claim, bool) and claim:
            return True
        if isinstance(claim, dict) and claim.get("enabled") is True:
            return True
    return (os.environ.get(REVIEW_CLAIM_ENV) or "").strip().lower() in {"1", "true", "yes", "on"}


def review_trigger_enabled(org=None) -> bool:
    """Feature gate for the review-targeting trigger rule.

    Off unless ``sendwork.review_trigger`` (or ``AGENTSCTL_REVIEW_TRIGGER``)
    says on. Interim option A of decision.review-targeting-2026-12-08: a
    reviewer run needs a stated trigger, and a routine slice merge does not get
    one.
    """
    raw = getattr(org, "sendwork", None) if org is not None else None
    if isinstance(raw, dict):
        value = raw.get("review_trigger")
        if isinstance(value, bool) and value:
            return True
        if isinstance(value, dict) and value.get("enabled") is True:
            return True
    return (os.environ.get(REVIEW_TRIGGER_ENV) or "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _normalize_trigger(value: str) -> str:
    """Canonical trigger class for a stated value, or '' when unrecognised."""
    text = " ".join(str(value or "").strip().strip("*_`.:;").lower().split())
    if not text:
        return ""
    if text in _TRIGGER_ALIASES:
        return _TRIGGER_ALIASES[text]
    # ``risk:<class>`` and ``<class> (why)`` forms.
    if text.startswith("risk:") or text.startswith("risk "):
        text = text[5:].strip()
    head = re.split(r"[(:]", text, maxsplit=1)[0].strip()
    return _TRIGGER_ALIASES.get(head, "")


def review_trigger(text: str, refs=None) -> str:
    """The trigger a review dispatch cites, or '' when it cites none.

    A dispatch names its trigger on a line (``Trigger: risk:data-migration`` or
    ``Trigger: human request``); a supervisor-flagged deviation review carries
    ``refs.deviation`` and is always triggered. Without a trigger line the
    risky surface itself counts only when it is named in the prose
    (``_RISK_PHRASES``): a routine slice merge mentions none of them.
    """
    data = refs if isinstance(refs, dict) else {}
    if str(data.get("deviation") or "").strip():
        return "deviation"
    for key in _TRIGGER_KEYS:
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            # Machine-authored citation: a dispatcher that sets the ref has
            # cited its trigger even when it is not a prose risk class.
            return _normalize_trigger(value) or value.strip()

    body = str(text or "")
    for match in _TRIGGER_LINE.finditer(body):
        stated = _normalize_trigger(match.group(1))
        if stated:
            return stated

    lowered = " ".join(body.lower().split())
    for phrase in _HUMAN_REQUEST_PHRASES:
        if phrase in lowered:
            return "human-request"
    for phrase in _RISK_PHRASES:
        if phrase in lowered:
            return _TRIGGER_ALIASES.get(phrase) or f"risk:{phrase}"
    return ""


def review_claim_guard(pr: int, repo: str | None = None, sha: str | None = None) -> dict:
    """Claim a review dispatch: reject when the head already has a verdict.

    The claim key is (PR, live ``headRefOid``), so a moved head always passes
    even when an older verdict exists. ``claimed`` is true when a live verdict
    is bound to the current head, and also when the PR is already MERGED or
    CLOSED: reviewing merged code cannot change an outcome, so the dispatch is
    the same wasted run as a re-review at a verdicted head (human directive
    2026-12-04). ``available=False`` means ``gh`` could not answer: the caller
    must warn and allow, the same contract as :func:`pr_guard`.
    """
    payload, error = _gh_pr_view(pr, repo, "state,mergedAt,headRefOid,reviews")
    if payload is None:
        return {
            "available": False,
            "pr": pr,
            "repo": repo,
            "sha": sha,
            "claimed": False,
            "allowed": True,
            "warning": error,
        }
    from . import review_verdict

    state = str(payload.get("state") or "").upper()
    merged_at = payload.get("mergedAt")
    merged = bool(merged_at) or state == "MERGED"
    head = str(payload.get("headRefOid") or "").strip().lower() or None
    verdict, verdict_sha = review_verdict.review_verdict_detail(payload)
    head_state = review_verdict.verdict_head_state(payload)
    if merged:
        refusal = "merged"
    elif state == "CLOSED":
        refusal = "closed"
    elif head_state == "current":
        refusal = "verdicted"
    else:
        refusal = None
    claimed = refusal is not None
    return {
        "available": True,
        "pr": pr,
        "repo": repo,
        "sha": sha,
        "state": state or None,
        "merged": merged,
        "merged_at": merged_at,
        "head_sha": head,
        "verdict": verdict,
        "verdict_sha": verdict_sha or None,
        "verdict_head": head_state,
        "claimed": claimed,
        "allowed": not claimed,
        "refusal": refusal,
    }


def _reply_adds_state(parent_body: str, body: str, parent_refs: dict, refs: dict) -> bool:
    """True when a report carries a new sha or a state token absent upstream."""
    new_sha = extract_sha(None, refs) or None
    old_sha = extract_sha(None, parent_refs) or None
    if new_sha and new_sha != old_sha:
        return True
    old_tokens = {token for token in STATE_TOKENS if re.search(rf"\b{token}\b", parent_body.casefold())}
    for token in STATE_TOKENS:
        if re.search(rf"\b{token}\b", body.casefold()) and token not in old_tokens:
            return True
    return False


def ack_warning(
    conn: sqlite3.Connection,
    reply_to: str | None,
    body: str,
    refs: dict | None = None,
) -> str | None:
    """R7c: warning text for a report with no state delta vs its parent."""
    if not reply_to:
        return None
    parent = conn.execute(
        "SELECT body, refs_json FROM messages WHERE id = ?", (reply_to,)
    ).fetchone()
    if parent is None:
        return None
    parent_refs = db.loads(parent["refs_json"], {})
    if _reply_adds_state(parent["body"], body, parent_refs if isinstance(parent_refs, dict) else {}, refs or {}):
        return None
    return (
        f"report has no state delta over {reply_to} "
        "(no new head sha, no new state token); pass --allow-ack to silence"
    )


def normalize_subject(value: str | None) -> str:
    """Case-folded human title: no reply/tag/ticket prefixes, one-line."""
    stripped = subject_store.strip_subject_prefixes(value or "")
    return " ".join(stripped.split()).casefold()


def normalize_body(value: str | None) -> str:
    """One-line body used for exact comparison; case is preserved."""
    return " ".join(str(value or "").split())


def body_hash(value: str | None) -> str:
    """sha256 of the normalized body. Computed per check; never stored."""
    return hashlib.sha256(normalize_body(value).encode("utf-8")).hexdigest()


def _same_body_other_subject(row, wanted_subject: str, wanted_body_hash: str) -> bool:
    """True when the row repeats the body under a different subject."""
    if normalize_subject(row["subject"]) == wanted_subject:
        return False
    normalized = normalize_body(row["body"])
    if len(normalized) < MIN_DUPLICATE_BODY_CHARS:
        return False
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest() == wanted_body_hash


def _times(now: str | datetime | None) -> tuple[str, str]:
    """Return (now_iso, cutoff_iso) for the duplicate window.

    ``now`` wins; otherwise ``AGENTS_PREFLIGHT_NOW`` pins the clock for tests,
    and normal operation falls back to the real UTC clock.
    """
    if now is None:
        now = os.environ.get(NOW_ENV) or None
    if now is None:
        moment = db.utcnow()
    elif isinstance(now, datetime):
        moment = now.astimezone(timezone.utc)
    else:
        moment = db.parse_iso(now)
    cutoff = moment - timedelta(seconds=DUPLICATE_WINDOW_SECONDS)
    return db.iso(moment), db.iso(cutoff)


def _pr_state(pr: int, repo: str) -> str | None:
    """GitHub PR state, or None when it cannot be read (fail open)."""
    try:
        completed = subprocess.run(
            ["gh", "pr", "view", str(pr), "--repo", repo, "--json", "state,mergedAt"],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    try:
        payload = json.loads(completed.stdout or "{}")
    except (TypeError, json.JSONDecodeError):
        return None
    return str(payload.get("state") or "").upper() or None


def check(
    conn: sqlite3.Connection,
    to: str,
    subject: str,
    body: str,
    root_id: str | None = None,
    pr: int | None = None,
    repo: str | None = None,
    now: str | datetime | None = None,
    project: str | None = None,
    refs: dict | None = None,
    action: str | None = None,
) -> dict | None:
    """Return a rejection ``{"reason", "detail"}`` or None for new work.

    Checks run in a fixed order so the reason code is deterministic:
    already_running, duplicate_body (in flight), duplicate_open,
    duplicate_subject, duplicate_body (finished), superseded, done_pr. Only
    done_pr touches the network, and only when both ``pr`` and ``repo`` are given.
    """
    if not to:
        raise ValueError("recipient is required")
    if not subject:
        raise ValueError("subject is required")

    wanted_subject = normalize_subject(subject)

    in_flight = conn.execute(
        """
        SELECT id, state, subject, body, root_id
        FROM messages
        WHERE recipient = ? AND state IN (%s)
        ORDER BY created_at DESC, id DESC
        """ % _IN_FLIGHT_PLACEHOLDERS,
        (to, *IN_FLIGHT_STATES),
    ).fetchall()
    for row in in_flight:
        if normalize_subject(row["subject"]) != wanted_subject:
            continue
        if root_id and row["root_id"] and row["root_id"] != root_id:
            continue
        return {
            "reason": "already_running",
            "detail": f"{row['id']} is {row['state']} for {to}",
            "conflict": row["id"],
        }

    wanted_body_hash = body_hash(body)
    for row in in_flight:
        if root_id and row["root_id"] and row["root_id"] != root_id:
            continue
        if not _same_body_other_subject(row, wanted_subject, wanted_body_hash):
            continue
        return {
            "reason": "duplicate_body",
            "detail": (
                f"{row['id']} is {row['state']} for {to} with the same body"
            ),
            "conflict": row["id"],
        }

    refs = dict(refs or {})
    if pr is not None:
        refs.setdefault("pr", pr)
    if action:
        refs["action"] = action
    key = equivalence_key(subject, refs, project, body)
    if key is not None:
        duplicate = find_duplicate_open(conn, key)
        if duplicate is not None:
            return {
                "reason": "duplicate_open",
                "detail": (
                    f"{duplicate} is open for {key['project'] or 'no project'} "
                    f"#{key['pr']} @ {key['sha'] or 'head'} ({key['action']})"
                ),
                "conflict": duplicate,
            }

    _, cutoff = _times(now)
    wanted_body = normalize_body(body)
    finished = conn.execute(
        """
        SELECT id, state, subject, body, completed_at, updated_at
        FROM messages
        WHERE recipient = ? AND state IN (%s)
        ORDER BY created_at DESC, id DESC
        """ % _TERMINAL_PLACEHOLDERS,
        (to, *TERMINAL_STATES),
    ).fetchall()
    for row in finished:
        stamp = row["completed_at"] or row["updated_at"]
        if not stamp or stamp < cutoff:
            continue
        if normalize_subject(row["subject"]) != wanted_subject:
            continue
        if normalize_body(row["body"]) != wanted_body:
            continue
        return {
            "reason": "duplicate_subject",
            "detail": f"{row['id']} finished at {stamp} for {to}",
            "conflict": row["id"],
        }

    for row in finished:
        stamp = row["completed_at"] or row["updated_at"]
        if not stamp or stamp < cutoff:
            continue
        if not _same_body_other_subject(row, wanted_subject, wanted_body_hash):
            continue
        return {
            "reason": "duplicate_body",
            "detail": f"{row['id']} finished at {stamp} for {to} with the same body",
            "conflict": row["id"],
        }

    if root_id:
        root = conn.execute(
            "SELECT id, root_id, state, created_at FROM messages WHERE id = ?",
            (root_id,),
        ).fetchone()
        if root is not None and root["state"] in ("done", "cancelled"):
            thread_id = root["root_id"] or root["id"]
            newer = conn.execute(
                """
                SELECT id, state
                FROM messages
                WHERE root_id = ?
                  AND state NOT IN (%s)
                  AND (created_at > ? OR (created_at = ? AND id > ?))
                ORDER BY created_at, id
                LIMIT 1
                """ % _TERMINAL_PLACEHOLDERS,
                (thread_id, *TERMINAL_STATES, root["created_at"], root["created_at"], root["id"]),
            ).fetchone()
            if newer is not None:
                return {
                    "reason": "superseded",
                    "detail": f"{root_id} is {root['state']}; {newer['id']} is {newer['state']}",
                }

    if pr is not None and repo:
        state = _pr_state(pr, repo)
        if state in _CLOSED_PR_STATES:
            return {
                "reason": "done_pr",
                "detail": f"{repo}#{pr} is {state}",
            }

    return None
