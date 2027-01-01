"""Inbox: durable delivery, leasing, retries and the dead-letter queue.

Delivery is at-least-once. ``idempotency_key`` makes it effectively-once for
callers that supply one (schedules and delegated actions always do). Two
enqueue-time rules dismiss a repeat instead of running it twice:

* a replayed inbound message with the same thread root and identical
  subject/body is coalesced (SI-041: only the first copy runs);
* a send from an agent or system sender whose recipient, subject and body
  match a message still in flight, or one finished inside the dispatch dedupe
  window, is dismissed with the ``duplicate`` code (W9). ``scheduler`` and
  ``human`` are exempt: a recurring tick is cadence, and a person's repeat
  send is theirs to make.
* a dispatch from the same agent, to the same recipient, from the same source
  message whose subject was reworded between the mid-run handoff and the final
  result is folded into the stored task (``find_reworded_dispatch_duplicate``):
  exact-subject keys cannot see a wording change, and the work-item scope plus a
  significant-token overlap distinguishes it from a genuinely different ask.
* a review dispatch (recipient ``reviewer``, or a review task class) whose PR
  head already carries a verdict, or whose PR is already merged or closed, is
  dismissed with the ``review_claim`` code when ``sendwork.review_claim`` is
  enabled (S6). The claim key is (PR, live head sha) plus the PR lifecycle, so
  a moved head on an open PR always passes; with ``gh`` unavailable the guard
  warns and lets the dispatch through. ``scheduler`` and ``human`` are exempt,
  as for the content duplicate above, and so is a trusted email sender (the
  person's address, which intake stamps in provenance). An answer, question or
  report addressed to ``reviewer`` is a reply, not a dispatch.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
from datetime import timedelta
from pathlib import Path

from . import attribution, briefs, claims, db, gates, mbt, project_scope, turn_budget_preflight, untrusted
from .models import PRIORITIES, Envelope

# Inbox categories. ``state`` says where a message is in its lifecycle; the
# category says what kind of work it is, which is what a human triages by.
CATEGORIES = ("human", "standup", "triage", "work", "report", "other")
CATEGORY_LABELS = {
    "human": "From you",
    "standup": "Standups",
    "triage": "Triage",
    "work": "Work",
    "report": "Reports",
    "other": "Other",
}
_STANDUP_PREFIXES = ("standup", "daily standup", "weekly standup")
_TRIAGE_PREFIXES = ("pr triage", "triage tick", "triage:")

# SI-025: cancellation reasons are a controlled vocabulary plus optional free
# text. ``code`` is what reports group on; ``reason`` stays human-readable.
CANCEL_CODES = (
    "superseded",
    "duplicate",
    "review_claim",
    "review_trigger",
    "turn_budget",
    "stale",
    "obsolete",
    "answered",
    "operator",
    "test",
    "unspecified",
)
# SI-131: a cancel must carry a code. Call sites that cannot name a better one
# get this named default, so every new cancellation is attributable.
DEFAULT_CANCEL_CODE = "unspecified"


def validate_cancel_code(code: str | None) -> str:
    """Return ``code`` normalised, or raise ValueError listing the vocabulary."""
    value = str(code or "").strip()
    if value not in CANCEL_CODES:
        raise ValueError(
            f"invalid cancellation code {code!r}; choose one of: {', '.join(CANCEL_CODES)}"
        )
    return value


_SYSTEM_SENDERS = {"scheduler", "supervisor", "system", "web", "cli"}

# Agent-dispatched mail (``next_actions``) gets an idempotency key scoped to the
# dispatching agent, the source message, the recipient and the normalised
# subject (never the body: a rephrased rewrite of the same delegation must still
# collapse). Whatever survives is then checked against the legacy content key
# and against the source-message-independent intent key (recipient + normalised
# subject), so a scheduler tick with a fresh message id and a reworded body
# still collapses into the in-flight task.
# In-flight work is always reused; finished work only for this long, so a
# genuinely new request after the window is delivered. Override with
# AGENTSCTL_DISPATCH_DEDUPE_WINDOW_SECONDS.
DISPATCH_DEDUPE_WINDOW_SECONDS = 3600
_DISPATCH_WINDOW_ENV = "AGENTSCTL_DISPATCH_DEDUPE_WINDOW_SECONDS"
_DISPATCH_KEY_PREFIX = "dispatch:"
_IN_FLIGHT_STATES = ("queued", "claimed", "running", "paused")


def dispatch_dedupe_window(seconds: int | None = None) -> int:
    """Seconds a finished dispatched action blocks an identical repeat."""
    if seconds is not None:
        return max(0, int(seconds))
    raw = (os.environ.get(_DISPATCH_WINDOW_ENV) or "").strip()
    if not raw:
        return DISPATCH_DEDUPE_WINDOW_SECONDS
    try:
        return max(0, int(raw))
    except ValueError:
        return DISPATCH_DEDUPE_WINDOW_SECONDS


def dispatch_idempotency_key(recipient: str, subject: str, body: str, root_id: str) -> str:
    """Content-derived key for supervisor-dispatched mail.

    Deliberately excludes the parent message and run id: the same work sent
    twice in one thread should collapse even when it comes from a different
    run or a different dispatching turn.
    """
    payload = json.dumps(
        [str(recipient), str(subject), str(body), str(root_id)],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return _DISPATCH_KEY_PREFIX + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def normalize_subject(subject: str) -> str:
    """Subject compared for dispatch dedupe: whitespace- and case-insensitive."""
    return " ".join(str(subject or "").split()).lower()


def dispatch_scope_key(agent: str, source_id: str, recipient: str, subject: str) -> str:
    """Identity of "this agent already delegated this subject to this recipient".

    Scoped to the source message, not the thread root and not the body: the
    mid-run handoff and the final result of one run are two writes of the same
    delegation, and an agent that rewords the body between them must not create
    a second task. A different parent message or recipient is new work.
    """
    payload = json.dumps(
        ["scope", str(agent), str(source_id), str(recipient), normalize_subject(subject)],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return _DISPATCH_KEY_PREFIX + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def dispatch_intent_key(recipient: str, subject: str) -> str:
    """Source-message-independent identity of a delegation: who gets what.

    A scheduler tick arrives as a new message id every run, so any key that
    includes the source message can never collapse recurring ticks (2026-11-21:
    four identical tasks queued 14s apart). Identity is therefore only the
    recipient and the normalised subject: no body (a reworded tick is still the
    same intent) and no source message. The key is stored as a prefix of the
    message's idempotency key, so ``find_dispatch_duplicate`` reuses it with the
    usual in-flight-always / finished-within-window semantics.
    """
    payload = json.dumps(
        ["intent", str(recipient), normalize_subject(subject)],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return _DISPATCH_KEY_PREFIX + "intent:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def dispatch_source_key(agent: str, source_id: str, recipient: str) -> str:
    """Identity of "this agent already delegated something to this recipient
    from this source message", with no subject in it.

    The exact-subject scope key cannot see a delegation whose subject was
    reworded between the mid-run handoff and the final result of one run. This
    key is the candidate set for that case: the subject is compared separately
    by :func:`find_reworded_dispatch_duplicate`, so it must never be used as a
    dedupe key on its own (it would collapse two genuinely distinct asks).
    """
    payload = json.dumps(
        ["source", str(agent), str(source_id), str(recipient)],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return _DISPATCH_KEY_PREFIX + "source:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


# A dispatch whose subject was reworded is still one delegation when the task
# scope overlaps closely: 2026-12-03, main's handoff said "Add Panel dropdown:
# move Send work icon inside the menu" and its final result said "Add Panel
# menu: move hidden Send work chip inside the dropdown, drop #dock-hidden
# strip", and the exact-subject keys saw two tasks, so frontend almost opened a
# competing branch for work PR #1113 had already done.
REWORD_SIMILARITY = 0.5
_REWORD_ENV = "AGENTSCTL_DISPATCH_REWORD_SIMILARITY"
#: Types where a reworded subject is the same obligation. Reports, answers and
#: escalations are deliberately absent: their wording is their content.
_REWORD_TYPES = ("task", "review_request")
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_STOPWORDS = frozenset(
    """
    a an and are as at be been but by can could do does each for from had has
    have here how i if in into is it its just may must not now of on only or
    our out over per please should so some than that the their them then there
    these they this those to under up us was we were what when where which
    while who why will with would you your
    """.split()
)


def reword_similarity_threshold(value=None) -> float:
    """Minimum subject-token Jaccard for a reworded dispatch to collapse."""
    if value is not None:
        try:
            return max(0.0, min(float(value), 1.0))
        except (TypeError, ValueError):
            return REWORD_SIMILARITY
    raw = (os.environ.get(_REWORD_ENV) or "").strip()
    if not raw:
        return REWORD_SIMILARITY
    try:
        return max(0.0, min(float(raw), 1.0))
    except ValueError:
        return REWORD_SIMILARITY


def significant_tokens(text: str) -> frozenset[str]:
    """Words of a subject that carry the task, for wording-insensitive compare.

    Single-character tokens stay: they are how test/incident subjects tell
    "review X" from "review Y", and the stopword list already drops the
    function words ("a", "i") that would otherwise dominate the overlap.
    """
    tokens = _TOKEN_RE.findall(str(text or "").lower())
    return frozenset(tok for tok in tokens if tok not in _STOPWORDS)


def subject_similarity(a: str, b: str) -> float:
    """Jaccard overlap of two subjects' significant tokens, 0.0 when empty."""
    left, right = significant_tokens(a), significant_tokens(b)
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


def _same_task_scope(incoming: dict | None, peer: dict | None) -> bool:
    """True when the two dispatches name the same work item, or no work item."""
    if incoming is None and peer is None:
        return True
    if incoming is None or peer is None:
        return False
    if target_key(incoming) != target_key(peer):
        return False
    # Same PR/branch but different verbs (review vs merge) are distinct asks.
    return incoming["intent"] == peer["intent"]


def find_reworded_dispatch_duplicate(
    conn: sqlite3.Connection,
    agent: str,
    source_id: str,
    recipient: str,
    subject: str,
    body: str,
    message_type: str = "task",
    window_seconds: int | None = None,
    now: str | None = None,
):
    """Return the same-source dispatch ``subject`` rewords, or None.

    Candidates come from :func:`dispatch_source_key` (same dispatching agent,
    same source message, same recipient), so nothing outside one delegation
    slot is compared. A candidate must share the work-item scope (or name no work
    target at all), have a subject whose significant-token Jaccard reaches
    :func:`reword_similarity_threshold`, and be in flight or finished inside the
    dispatch dedupe window. A cancelled row never anchors, as elsewhere.
    """
    if not source_id or message_type not in _REWORD_TYPES:
        return None
    threshold = reword_similarity_threshold()
    if threshold <= 0:
        return None
    key = dispatch_source_key(agent, source_id, recipient)
    window = dispatch_dedupe_window(window_seconds)
    now_ts = now or db.iso()
    cutoff = db.iso(db.parse_iso(now_ts) - timedelta(seconds=window))
    rows = conn.execute(
        """
        SELECT m.id, m.state, m.type, m.subject, m.body, m.created_at,
               m.completed_at, m.updated_at
        FROM messages m
        WHERE m.sender = ? AND m.recipient = ? AND m.reply_to = ?
        UNION
        SELECT m.id, m.state, m.type, m.subject, m.body, m.created_at,
               m.completed_at, m.updated_at
        FROM messages m
        JOIN dispatch_aliases a ON a.message_id = m.id
        WHERE a.key = ? AND m.recipient = ? AND m.sender = ?
        ORDER BY created_at DESC
        """,
        (agent, recipient, source_id, key, recipient, agent),
    ).fetchall()
    incoming_work = work_target(subject, body)
    for row in rows:
        if row["state"] == "cancelled" or str(row["type"]) != str(message_type):
            continue
        if row["state"] not in _IN_FLIGHT_STATES:
            finished = row["completed_at"] or row["updated_at"]
            if not finished or finished < cutoff:
                continue
        # _row_work_target is task-only by design (target coalescing); a
        # review_request row still carries a PR scope to compare.
        peer_work = work_target(row["subject"], row["body"])
        if not _same_task_scope(incoming_work, peer_work):
            continue
        if subject_similarity(subject, row["subject"]) < threshold:
            continue
        return row
    return None


def record_dispatch_keys(conn: sqlite3.Connection, message_id: str, keys) -> None:
    """Make a message discoverable by all of its dispatch identity keys.

    ``messages.idempotency_key`` can hold only one key, and an explicit key from
    the caller must stay authoritative and unchanged. Recording the scope,
    content and intent keys here lets a later dispatch written without the
    explicit key find the earlier row (and vice versa).
    """
    created_at = db.iso()
    seen: set[str] = set()
    for key in keys:
        key = str(key or "").strip()
        if not key or key in seen:
            continue
        seen.add(key)
        conn.execute(
            "INSERT OR IGNORE INTO dispatch_aliases(key, message_id, created_at) VALUES (?, ?, ?)",
            (key, message_id, created_at),
        )


#: Senders W9 does not police. A scheduled tick fires because the clock says
#: so, and a person may repeat themselves: SI-024 deliberately left human mail
#: untouched, and dropping a human's second send silently would look like a
#: lost task. Every agent and system sender is checked.
EXEMPT_SENDERS = ("scheduler", "human")


def find_content_duplicate(
    conn: sqlite3.Connection,
    envelope: Envelope,
    window_seconds: int | None = None,
    now: str | None = None,
):
    """Return the message a byte-identical send repeats, or None (W9).

    Identity is recipient + normalised subject + exact body. The thread root is
    deliberately not part of it: a duplicate sent under a new thread root (a
    fresh email envelope, a new source message) is still the same request. An in-flight row
    always matches; a finished row only inside the dispatch dedupe window, so a
    genuine repeat after the window is new work. A ``cancelled`` row never
    anchors: it did no work, and letting it do so would let a chain of rejected
    copies extend the window past the last real send. The earliest qualifying
    row wins, so the audit points at the copy that ran.
    """
    if str(envelope.sender or "") in EXEMPT_SENDERS:
        return None
    window = dispatch_dedupe_window(window_seconds)
    now_ts = now or db.iso()
    cutoff = db.iso(db.parse_iso(now_ts) - timedelta(seconds=window))
    subject = normalize_subject(envelope.subject)
    body = str(envelope.body or "")
    rows = conn.execute(
        """
        SELECT id, state, subject, body, created_at, completed_at, updated_at
        FROM messages
        WHERE recipient = ?
          AND (state IN ('queued', 'claimed', 'running', 'paused') OR created_at >= ?)
        ORDER BY created_at ASC
        """,
        (envelope.to, cutoff),
    )
    for row in rows:
        if str(row["body"] or "") != body or normalize_subject(row["subject"]) != subject:
            continue
        if row["state"] == "cancelled":
            continue
        if row["state"] in _IN_FLIGHT_STATES:
            return row
        finished = row["completed_at"] or row["updated_at"]
        if row["state"] in TERMINAL_STATES and finished and finished >= cutoff:
            return row
    return None


def find_dispatch_duplicate(conn: sqlite3.Connection, key: str, window_seconds: int | None = None, now: str | None = None):
    """Return the message row a dispatch should reuse, or None.

    Matches both the stored idempotency key and the aliases recorded for
    dispatches whose authoritative key was an explicit one. Queued/running rows
    always win (the work is still in flight). Finished rows only inside the
    dedupe window: outside it the request is new again.
    """
    window = dispatch_dedupe_window(window_seconds)
    now_ts = now or db.iso()
    cutoff = db.iso(db.parse_iso(now_ts) - timedelta(seconds=window))
    rows = conn.execute(
        """
        SELECT id, state, completed_at, updated_at, created_at
        FROM (
            SELECT m.id, m.state, m.completed_at, m.updated_at, m.created_at
            FROM messages m
            WHERE m.idempotency_key = ? OR m.idempotency_key LIKE ?
            UNION
            SELECT m.id, m.state, m.completed_at, m.updated_at, m.created_at
            FROM messages m
            JOIN dispatch_aliases a ON a.message_id = m.id
            WHERE a.key = ? OR a.key LIKE ?
        )
        ORDER BY created_at DESC
        """,
        (key, key + ":%", key, key + ":%"),
    ).fetchall()
    for row in rows:
        if row["state"] in _IN_FLIGHT_STATES:
            return row
        # A row cancelled as a duplicate is never the copy to reuse: the work
        # it repeated lives in an earlier row.
        if row["state"] == "cancelled":
            continue
        finished = row["completed_at"] or row["updated_at"]
        if row["state"] in TERMINAL_STATES and finished and finished >= cutoff:
            return row
    return None


# ---------------------------------------------------------------------------
# Inbound replay coalescing
# ---------------------------------------------------------------------------
# The same thread root carrying the same subject and body is a replayed
# delivery, not new work: only the first copy may spend a run. Identity is the
# SI-024 content hash (recipient + subject + body + root), so a different
# thread (different root id) or any wording change is deliberately new work.
def inbound_content_key(recipient: str, root_id: str, subject: str, body: str) -> str:
    """SI-024 content hash as used to coalesce inbound replays."""
    return dispatch_idempotency_key(recipient, subject, body, root_id)


def find_inbound_duplicate(
    conn: sqlite3.Connection, envelope: Envelope
) -> sqlite3.Row | None:
    """Return the in-flight message ``envelope`` replays, or None.

    Only queued/claimed/running rows are considered: once the first copy has
    finished, the same content may be a legitimate repeat request. Distinct
    root ids are never compared, so unrelated threads cannot collapse.
    """
    if not envelope.root_id:
        return None
    key = inbound_content_key(envelope.to, envelope.root_id, envelope.subject, envelope.body)
    rows = conn.execute(
        f"""
        SELECT id, recipient, root_id, subject, body, state, created_at
        FROM messages
        WHERE recipient = ? AND root_id = ? AND state IN ({','.join('?' for _ in _IN_FLIGHT_STATES)})
        ORDER BY created_at ASC, id ASC
        """,
        (envelope.to, envelope.root_id, *_IN_FLIGHT_STATES),
    ).fetchall()
    for row in rows:
        peer = inbound_content_key(
            row["recipient"], row["root_id"], row["subject"], row["body"]
        )
        if peer == key:
            return row
    return None


# ---------------------------------------------------------------------------
# Deployment-target coalescing
# ---------------------------------------------------------------------------
# A merge to main produces N near-identical restart/deploy tasks, one per
# observer, each with its own sender, subject and source message, so the
# dispatch keys above cannot see them as one unit. Identity here is the work
# target: recipient + deploy verb class + site + commit. Only ``task``
# messages whose body names a site and a commit are coalesced; everything
# else keeps the existing behaviour.
TARGET_COALESCE_WINDOW_SECONDS = 3600
_TARGET_WINDOW_ENV = "AGENTSCTL_TARGET_COALESCE_WINDOW_SECONDS"
_TARGET_VERBS = ("restart", "deploy", "fast-forward", "fast forward", "serve")
_TARGET_SHA_RE = re.compile(r"(?<![0-9a-f-])[a-f0-9]{7,40}(?![0-9a-f-])")
_TARGET_SITE_RE = re.compile(r"(?::|port\s)(\d{4,5})\b", re.IGNORECASE)
_COALESCE_TYPES = ("task",)

# A PR/branch work item is dispatched with a different subject every time
# ("Rebase PR #298...", "Resolve conflicts on agents#298..."), and often by two
# senders (pm and main). Subject-wording keys tie those apart, so identity here
# is the work target named in the subject or body: the branch, or repo#PR,
# plus a coarse intent class. Only in-flight tasks are collapsed: a finished
# rebase must not swallow a later, genuinely new request for the same branch.
_WORK_TARGET_TYPES = ("task",)
_WORK_BRANCH_RE = re.compile(
    r"\bbranch[:\s]+[`'\"]?([A-Za-z0-9_.-]+/[A-Za-z0-9._/-]+)", re.IGNORECASE
)
_WORK_PR_URL_RE = re.compile(
    r"github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/(\d+)", re.IGNORECASE
)
# API-form reference, e.g. ``repos/Qwarkster/agents/pulls/501``.
_WORK_PR_API_RE = re.compile(
    r"repos/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pulls/(\d+)", re.IGNORECASE
)
_WORK_REPO_PR_RE = re.compile(
    r"(?<![\w./-])(?:([A-Za-z0-9_.-]+)/)?([A-Za-z0-9_.-]+)#(\d+)\b"
)
# Org branch convention (``agent/<role>/<task>``) also names the work item when
# a dispatch omits the word "branch" ("(agent/frontend/project-browser-panel)").
_WORK_BRANCH_TOKEN_RE = re.compile(
    r"(?<![\w/.-])(agent/[A-Za-z0-9_.-]+/[A-Za-z0-9._/-]+)"
)
# Headline item ids (``SI-128``) name the work even when the body only states a
# branch *pattern*. Two batches that share ``agent/ops/si-<id>-<slug>`` are
# disjoint work; their ids are what tells them apart (2026-12-12 incident).
_WORK_ITEM_ID_RE = re.compile(r"\b(SI)-(\d+)\b", re.IGNORECASE)
# Order matters: "resolve conflicts"/"merge origin/main" are rebase work, and a
# review of a merge is a review, not a merge.
_WORK_INTENT_HINTS = (
    ("rebase", ("rebase", "conflict", "merge origin/main", "dirty")),
    ("review", ("review", "approve")),
    ("merge", ("merge", "squash", "land ")),
    ("deploy", ("deploy", "restart", "serve")),
)


def target_coalesce_window(seconds: int | None = None) -> int:
    """Seconds within which a repeated target collapses into one task."""
    if seconds is not None:
        return max(0, int(seconds))
    raw = (os.environ.get(_TARGET_WINDOW_ENV) or "").strip()
    if not raw:
        return TARGET_COALESCE_WINDOW_SECONDS
    try:
        return max(0, int(raw))
    except ValueError:
        return TARGET_COALESCE_WINDOW_SECONDS


def restart_target(body: str, project: str | None = None) -> dict | None:
    """Deployment target named by a task body, or None when there is none.

    ``{"project", "site", "sha"}``: one panel on one site at one commit. The
    project is only used to keep unrelated projects on the same port apart.
    """
    text = " ".join(str(body or "").split()).lower()
    if not any(verb in text for verb in _TARGET_VERBS):
        return None
    site = _TARGET_SITE_RE.search(text)
    shas = _TARGET_SHA_RE.findall(text)
    if site is None or not shas:
        return None
    return {
        "project": " ".join(str(project or "").split()).lower(),
        "site": site.group(1),
        "sha": shas[0],
    }


def _first_pr_ref(text: str) -> str | None:
    """First repo-qualified PR reference in ``text`` as ``repo#N``, or None."""
    best: tuple[int, str] | None = None
    for match in _WORK_REPO_PR_RE.finditer(text):
        ref = f"{match.group(2).lower()}#{match.group(3)}"
        if best is None or match.start() < best[0]:
            best = (match.start(), ref)
    for pattern in (_WORK_PR_URL_RE, _WORK_PR_API_RE):
        for match in pattern.finditer(text):
            ref = f"{match.group(2).lower()}#{match.group(3)}"
            if best is None or match.start() < best[0]:
                best = (match.start(), ref)
    return best[1] if best is not None else None


def work_target(subject: str, body: str) -> dict | None:
    """PR/branch work item named by a task, or None when there is none.

    ``{"kind", "ref", "intent", "items"}``: one repo#PR, else one branch when
    no PR is named, plus a coarse intent class kept for descriptions/audit
    only. ``items`` holds the headline item ids named in the subject. Identity
    is the PR ref, so a rebase, a review and a test-evidence request for the
    same PR collapse while one is in flight (2026-11-23 dispatcher coalescing).
    A branch is only the fallback when the text names no PR: one message naming
    the branch and another naming the PR are the same work.

    A subject that names item ids and no literal branch (``agent/ops/si-<id>``
    is a pattern, not a branch) is still a work target, keyed on those ids.
    """
    text = f"{subject or ''}\n{body or ''}"
    lowered = " ".join(text.split()).lower()
    items = _work_item_ids(subject or "")
    ref = _first_pr_ref(subject or "") or _first_pr_ref(body or "")
    kind = "pr" if ref is not None else None
    if ref is None:
        for match in _WORK_BRANCH_RE.finditer(text):
            name = match.group(1).rstrip(".,;:")
            if "/" in name and not _elided_branch(name):
                kind, ref = "branch", name.lower()
                break
    if ref is None:
        for token in _WORK_BRANCH_TOKEN_RE.finditer(text):
            name = token.group(1).rstrip(".,;:")
            if not _elided_branch(name):
                kind, ref = "branch", name.lower()
                break
    if ref is None:
        if not items:
            return None
        kind, ref = "items", ",".join(items)
    return {"kind": kind, "ref": ref, "intent": _work_intent(lowered), "items": items}


def _work_item_ids(subject: str) -> tuple[str, ...]:
    """Headline item ids (``SI-128``) named in a subject, sorted.

    Only the subject is read: the body of a batch often lists the ids of other
    batches as out of scope, which would otherwise look like overlapping work.
    """
    found = {
        f"{match.group(1).upper()}-{match.group(2)}"
        for match in _WORK_ITEM_ID_RE.finditer(subject or "")
    }
    return tuple(sorted(found))


def _elided_branch(name: str) -> bool:
    """True for an abbreviated ref such as ``agent/ops/...`` or ``agent/ops/si-``.

    Message bodies elide the task segment of an org branch; the token regex
    happily matches the dots, which would make every such task look like work
    on the literal branch ``agent/ops/``. A final segment that is empty, all
    dots, or truncated at a placeholder marker (trailing ``-``/``_``/
    ``<...>``) names no branch, so it is not a work target. Treating
    ``agent/ops/si-`` as a branch made two disjoint wave batches coalesce
    (2026-12-12).
    """
    final = name.rsplit("/", 1)[-1].strip(".")
    return not final or final.endswith(("-", "_", "<", ">"))


def _work_intent(text: str) -> str:
    for intent, hints in _WORK_INTENT_HINTS:
        if any(hint in text for hint in hints):
            return intent
    return "general"


def target_key(target: dict) -> str:
    if "kind" in target:
        # Intent is deliberately not part of identity: a queued rebase and a
        # follow-up evidence request for the same PR are one piece of work.
        # Headline item ids are: two batches naming disjoint ids are distinct
        # work even when they share a branch *pattern*.
        key = f"target:work:{target['kind']}:{target['ref']}"
        items = target.get("items") or ()
        if items and target["kind"] != "items":
            return f"{key}:items:{','.join(items)}"
        return key
    return f"target:{target['project']}|{target['site']}"


def describe_target(target: dict) -> str:
    if "kind" in target:
        items = target.get("items") or ()
        suffix = f"; items {', '.join(items)}" if items else ""
        return f"{target['kind']} {target['ref']} ({target['intent']}){suffix}"
    return f"{target['project'] or 'project'} :{target['site']} at {target['sha']}"


def _row_target(row) -> dict | None:
    if row["type"] not in _COALESCE_TYPES:
        return None
    return restart_target(row["body"], row["project"])


def _row_work_target(row) -> dict | None:
    if row["type"] not in _WORK_TARGET_TYPES:
        return None
    return work_target(row["subject"], row["body"])


# A coalesced request is folded into the pending message rather than run: its
# body becomes an appended note (bounded) and the counter always increments, so
# the receiver sees how many duplicate asks were absorbed.
MAX_COALESCE_NOTES = 5
MAX_COALESCE_NOTE_CHARS = 2000


def merge_coalesced_note(
    conn: sqlite3.Connection, envelope: Envelope, peer_id: str, target: dict
) -> int:
    """Append ``envelope``'s body as a note on the in-flight message.

    Returns the running coalesced count. Notes are capped to keep one queue
    item readable; the count is exact either way.
    """
    row = conn.execute(
        "SELECT body, refs_json FROM messages WHERE id = ?", (peer_id,)
    ).fetchone()
    if row is None:
        return 0
    refs = db.loads(row["refs_json"], {})
    refs = refs if isinstance(refs, dict) else {}
    count = int(refs.get("coalesced_count") or 0) + 1
    notes = refs.get("coalesced")
    notes = notes if isinstance(notes, list) else []
    text = " ".join(str(envelope.body or "").split())[:MAX_COALESCE_NOTE_CHARS]
    note = f"[coalesced {envelope.id} from {envelope.sender}]\n{text}"
    appended = len(notes) < MAX_COALESCE_NOTES
    if appended:
        notes.append(note)
    refs["coalesced_count"] = count
    refs["coalesced"] = notes
    body = row["body"] or ""
    if appended:
        body = f"{body}\n\n---\n{note}"
    conn.execute(
        "UPDATE messages SET body = ?, refs_json = ?, updated_at = ? WHERE id = ?",
        (body, db.dumps(refs), db.iso(), peer_id),
    )
    db.audit(
        conn,
        "supervisor",
        "message.coalesced_note",
        peer_id,
        {"from": envelope.id, "sender": envelope.sender, "count": count,
         "target": describe_target(target)},
    )
    return count


def _gated_refs(refs) -> bool:
    """True when ``refs`` marks a gate: non-empty ``depends_on`` or a chain link.

    A gated task is a chain step whose own ordering matters, so it must neither
    be coalesced away nor absorb an ungated sibling. ``chain_apply`` is the
    transient marker a chain link carries at enqueue, before its real
    ``depends_on`` is stamped (2027-01-01 Lantern G1 incident).
    """
    if not isinstance(refs, dict):
        return False
    deps = refs.get("depends_on")
    if isinstance(deps, (list, tuple)):
        if any(str(dep).strip() for dep in deps):
            return True
    elif isinstance(deps, str) and deps.strip():
        return True
    return bool(refs.get("chain_apply"))


def coalesce_target(
    conn: sqlite3.Connection,
    envelope: Envelope,
    window_seconds: int | None = None,
    now: str | None = None,
) -> dict | None:
    """Collapse ``envelope`` into an in-flight task for the same target.

    Returns ``{"action", "message", "target"}``:
      * ``duplicate`` — same sender's work target (repo#PR or branch) is
        already queued/running; the caller merges the new body in as a note and
        cancels the new message, so it spends no run. For deployment targets the
        same project+site+sha means the new message is only cancelled. A
        different sender is never coalesced: its subject and acceptance
        criteria would survive only as a trailing note with no owner.
      * ``supersede`` — same project+site at a newer commit; the older task is
        cancelled as superseded and the new one proceeds.
    Gated tasks (``refs.depends_on`` or a ``chain_apply`` link) are never
    coalesced, as incoming or as the peer row: folding a chain step drops its
    own predecessor ordering (2027-01-01 Lantern Phase 1 chain).
    Returns None when the message names no target or nothing collides.
    """
    if _gated_refs(envelope.refs):
        return None
    target = restart_target(envelope.body, envelope.project)
    work = None
    if target is None and envelope.type in _WORK_TARGET_TYPES:
        work = work_target(envelope.subject, envelope.body)
    if target is None and work is None:
        return None
    window = target_coalesce_window(window_seconds)
    now_ts = now or db.iso()
    cutoff = db.iso(db.parse_iso(now_ts) - timedelta(seconds=window))
    rows = conn.execute(
        f"""
        SELECT id, type, project, subject, body, state, sender, created_at, refs_json
        FROM messages
        WHERE recipient = ? AND state IN ({','.join('?' for _ in _IN_FLIGHT_STATES)})
          AND created_at >= ?
        ORDER BY created_at ASC, id ASC
        """,
        (envelope.to, *_IN_FLIGHT_STATES, cutoff),
    ).fetchall()
    key = target_key(work if work is not None else target)
    for row in rows:
        # A gated peer is a chain step with its own predecessor: never fold
        # another task into it.
        if _gated_refs(db.loads(row["refs_json"], {})):
            continue
        if row["sender"] != envelope.sender:
            # Another sender's request is a separate obligation with its own
            # framing and completion check; queue ours instead of absorbing it.
            continue
        # The window may have started before the peer finished: re-read its
        # state and never fold this task into a terminal row. A coalesce into
        # a done/cancelled peer silently drops the work (2026-12-12).
        current = conn.execute(
            "SELECT state FROM messages WHERE id = ?", (row["id"],)
        ).fetchone()
        if current is None or current["state"] not in _IN_FLIGHT_STATES:
            continue
        if work is not None:
            peer_work = _row_work_target(row)
            if peer_work is None or target_key(peer_work) != key:
                continue
            return {"action": "duplicate", "message": row, "target": work}
        peer = _row_target(row)
        if peer is None or target_key(peer) != key:
            continue
        if peer["sha"] == target["sha"]:
            return {"action": "duplicate", "message": row, "target": target}
        set_state(
            conn,
            row["id"],
            "cancelled",
            reason=f"superseded by {target['sha']}:{envelope.id}",
            code="superseded",
            actor="supervisor",
        )
        db.audit(
            conn,
            "supervisor",
            "message.target_superseded",
            row["id"],
            {"by": envelope.id, "target": target, "site": target["site"]},
        )
        return {"action": "supersede", "message": row, "target": target}
    return None


def new_dispatch_key(key: str) -> str:
    """Unique key for a dispatch that must not collide with an older one.

    The base content key stays a prefix, so later lookups still see this row.
    """
    return f"{key}:{db.new_id('d')}"


def categorize(sender: str, subject: str, message_type: str, agents=None) -> str:
    """Classify a message for the inbox UI. Deterministic and cheap.

    ``agents`` is the set of configured agent names; when it is omitted only
    the built-in system senders are treated as non-human.
    """
    who = str(sender or "").strip().lower()
    text = str(subject or "").strip().lower()
    known = {str(name).lower() for name in (agents or ())}
    if who and who not in known and who not in _SYSTEM_SENDERS and who != "human":
        # An unknown sender is a person unless the message is clearly org
        # automation (standups, triage ticks and agent reports).
        automated = text.startswith(_STANDUP_PREFIXES + _TRIAGE_PREFIXES) or message_type in {
            "report",
            "escalation",
        }
        if not automated:
            return "human"
    if text.startswith(_STANDUP_PREFIXES):
        return "standup"
    if text.startswith(_TRIAGE_PREFIXES):
        return "triage"
    if message_type in {"report", "escalation"}:
        return "report"
    if message_type in {"task", "question", "review_request"}:
        return "work"
    return "other"


class Mailbox:
    """File mirror of the DB inbox, so the spool is inspectable with `ls`."""

    def __init__(self, root: Path):
        self.root = Path(root)

    def file(self, agent: str, box: str, message_id: str) -> Path:
        return self.root / agent / box / f"{message_id}.json"

    def deliver(self, envelope: Envelope) -> None:
        path = self.file(envelope.to, "inbox", envelope.id)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = envelope.to_dict()
        payload["state"] = "queued"
        path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

    def archive(self, agent: str, message_id: str, box: str) -> None:
        source = self.file(agent, "inbox", message_id)
        if not source.is_file():
            return
        destination = self.file(agent, box, message_id)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(source), str(destination))


def _agent_name(value) -> str:
    return getattr(value, "name", None) or str(value)


def _human_origin_row(row, agent_names) -> bool:
    """True when a stored message is human/web ingress, not agent churn."""
    refs = db.loads(row["refs_json"], {})
    if untrusted.is_operator(refs):
        return True
    if untrusted.is_untrusted(refs):
        return False
    sender = str(row["sender"] or "").strip().lower()
    if sender in {"web", "human"}:
        return True
    if sender in agent_names:
        return False
    return str(row["category"] or "").strip().lower() == "human"


def human_origin_row(row, agent_names=None) -> bool:
    """True when a stored message row is human/web ingress (see ``_human_origin_row``)."""
    names = {str(_agent_name(name)).strip().lower() for name in (agent_names or ())}
    return _human_origin_row(row, names)


def human_thread_origin(conn: sqlite3.Connection, envelope: Envelope, agents=None) -> bool:
    """True when the envelope's thread originates from human/web ingress.

    Walks ``root_id`` (falling back to ``reply_to``) to the thread root so a
    human request routed by main/another agent keeps its human origin, while
    ordinary agent-rooted handoffs stay eligible for the off-peak hold.
    """
    refs = envelope.refs if isinstance(envelope.refs, dict) else {}
    if untrusted.is_operator(refs):
        return True
    agent_names = {
        str(_agent_name(agent)).strip().lower() for agent in (agents or [])
    }
    anchor = envelope.root_id or envelope.reply_to
    seen: set[str] = set()
    while anchor and anchor not in seen:
        seen.add(anchor)
        row = conn.execute(
            "SELECT sender, category, refs_json, root_id, reply_to FROM messages WHERE id = ?",
            (anchor,),
        ).fetchone()
        if row is None:
            break
        if _human_origin_row(row, agent_names):
            return True
        nxt = row["root_id"] if row["root_id"] and row["root_id"] != anchor else row["reply_to"]
        if not nxt or nxt == anchor:
            break
        anchor = nxt
    return False


def offpeak_not_before(
    envelope: Envelope, agents, org, conn: sqlite3.Connection | None = None
) -> str | None:
    """Off-peak edge for a non-urgent agent-to-agent handoff, else ``None``.

    SI-122: a normal or low priority ``task`` sent by one configured agent to
    another is held at enqueue time until the peak window closes, so cheap
    handoff work does not pay the 2x rate. Urgent/high mail, human mail and
    non-task messages keep their immediate delivery; scheduled ticks are
    already nudged by :func:`scheduler.defer_for_peak`. A handoff whose thread
    originates from human/web ingress is also exempt: a human request must not
    sit queued for hours just because main forwarded it inside the peak window.
    A window switched off (``relevant: false``) holds nothing at all.
    """
    if envelope.priority not in ("normal", "low") or envelope.type != "task":
        return None
    window = getattr(org, "peak_window", None)
    if window is None:
        return None
    if not getattr(window, "relevant", True):
        return None
    names = {_agent_name(agent) for agent in (agents or [])}
    if not names or envelope.sender not in names or envelope.to not in names:
        return None
    if conn is not None and human_thread_origin(conn, envelope, agents):
        return None
    try:
        moment = db.parse_iso(envelope.created_at) if envelope.created_at else db.utcnow()
        if not window.is_peak(moment):
            return None
        edge = window.next_off_peak(moment)
    except Exception:
        return None
    if edge <= moment:
        return None
    return db.iso(edge)


def _insert(
    conn: sqlite3.Connection,
    envelope: Envelope,
    agents=None,
    *,
    not_before: str | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO messages(
            id, root_id, reply_to, sender, recipient, cc_json, type, project, priority,
            state, subject, body, refs_json, idempotency_key, expects_reply, session_id,
            notify_email, lane, parent_id, attempts, max_attempts, not_before,
            created_at, updated_at, category
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?)
        """,
        (
            envelope.id,
            envelope.root_id,
            envelope.reply_to,
            envelope.sender,
            envelope.to,
            db.dumps(envelope.cc),
            envelope.type,
            envelope.project,
            PRIORITIES[envelope.priority],
            envelope.subject,
            envelope.body,
            db.dumps(envelope.refs),
            envelope.idempotency_key,
            1 if envelope.expects_reply else 0,
            envelope.session_id,
            envelope.notify_email,
            envelope.lane,
            envelope.parent_id,
            envelope.max_attempts,
            not_before,
            envelope.created_at,
            db.iso(),
            categorize(envelope.sender, envelope.subject, envelope.type, agents),
        ),
    )


_REVIEW_DISPATCH_TYPES = ("review", "review_request")

# Replies that discuss a review but are not a new dispatch. A message to
# ``reviewer`` with one of these types is a conversation, not a re-review.
_REVIEW_REPLY_TYPES = ("answer", "question", "report")


def _is_review_dispatch(envelope: Envelope) -> bool:
    """True when the message asks for a review, by task class or recipient.

    An explicit ``refs.action``/``task_class`` of ``review`` always counts: the
    sender stated the intent. A bare recipient match (``to: reviewer``) needs a
    task-shaped type; an answer, question or report addressed to the reviewer is
    a reply about a review, and cancelling it as a duplicate dispatch would drop
    the conversation (join rollups and verdict questions both do this).
    """
    kind = str(envelope.type or "").strip().lower()
    refs = envelope.refs if isinstance(envelope.refs, dict) else {}
    for key in ("action", "action_class", "task_class"):
        if str(refs.get(key) or "").strip().lower() in _REVIEW_DISPATCH_TYPES:
            return True
    if str(envelope.to or "").strip().lower() == "reviewer":
        return kind not in _REVIEW_REPLY_TYPES
    return kind in _REVIEW_DISPATCH_TYPES


def _review_claim_repo(
    envelope: Envelope, refs: dict, work_ref: str | None, org
) -> tuple[str | None, bool]:
    """(``OWNER/REPO``, whether a repo was named) for a review dispatch.

    ``gh pr view --repo`` only accepts ``[HOST/]OWNER/REPO``, so a bare repo
    token from the text (``agents#1065``) or from ``refs.repo`` must be mapped
    through the project registry. The second element tells the caller whether
    the message named a repo at all: a named repo that cannot be resolved is
    *not* the default project's repo, so the caller must fail open rather than
    run ``gh`` against the checkout in the cwd (where ``retro-weather#12`` would
    otherwise be claimed as ``agents#12``).
    """
    repo = refs.get("repo") or refs.get("repository")
    named = repo.strip() if isinstance(repo, str) and repo.strip() else ""
    if "/" in named:
        return named, True
    work_name = str(work_ref or "").rpartition("#")[0].strip()
    if not named:
        named = work_name
    projects = (getattr(org, "projects", None) or {}) if org is not None else {}
    if named:
        name = named.lower()
        for key, config in projects.items():
            candidate = getattr(config, "repo", None)
            if not isinstance(candidate, str) or "/" not in candidate:
                continue
            if key.lower() == name or candidate.rsplit("/", 1)[-1].lower() == name:
                return candidate, True
        # Named but unmapped: there is no safe repo to query.
        return None, True
    if envelope.project:
        # The message names a project, so an unresolvable one is a named repo
        # we must not silently swap for the default.
        config = projects.get(envelope.project)
        candidate = getattr(config, "repo", None) if config is not None else None
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip(), True
        return None, True
    config = projects.get("agents")
    candidate = getattr(config, "repo", None) if config is not None else None
    if isinstance(candidate, str) and candidate.strip():
        return candidate, True
    # No repo and no project named: `gh` resolves against the cwd, as it did
    # before this guard.
    return None, False


def _review_claim_target(envelope: Envelope, org) -> tuple[int, str | None] | None:
    """(PR, repo) a review dispatch names, or None when it cannot be checked."""
    from . import preflight

    refs = envelope.refs if isinstance(envelope.refs, dict) else {}
    work = work_target(envelope.subject, envelope.body)
    pr = preflight.extract_pr(envelope.subject, refs)
    if pr is None:
        pr = preflight.extract_pr(envelope.body, refs)
    if pr is None:
        if work is None or work.get("kind") != "pr":
            return None
        _, _, number = str(work.get("ref") or "").rpartition("#")
        if not number.isdigit():
            return None
        pr = int(number)
    work_ref = work.get("ref") if work is not None and work.get("kind") == "pr" else None
    repo, named = _review_claim_repo(envelope, refs, work_ref, org)
    if repo is None and named:
        # Fail open: a named repo we cannot map must not fall through to the
        # cwd, where `gh pr view <n>` could claim a same-numbered PR in an
        # unrelated project.
        return None
    return pr, repo


def _review_claim_exempt(envelope: Envelope) -> bool:
    """True when the sender is a person or the scheduler, not a dispatch.

    ``human`` and ``scheduler`` are exempt, as for the W9 content duplicate: a
    person's explicit review request is theirs to make, and a cadence tick is
    not a duplicate dispatch. Email intake stamps the sender as the person's
    address rather than ``human``, so the provenance marker decides: a trusted
    (allowlisted, non-peer, authenticated) address is that person. Peer and
    external mail stays untrusted and guarded.
    """
    if str(envelope.sender or "") in EXEMPT_SENDERS:
        return True
    marker = untrusted.from_refs(envelope.refs)
    return bool(marker) and marker.get("trusted") is True


def _review_trigger(envelope: Envelope, org, conn=None) -> dict | None:
    """Review-targeting rule: a review dispatch must cite its trigger.

    Interim option A of decision.review-targeting-2026-12-08: risky or
    irreversible diffs get a reviewer, routine slice merges ship on the PR
    body's test evidence. A person's explicit request is its own trigger, and a
    supervisor-flagged deviation review always passes (``refs.deviation``). A
    worker-dispatched deviation re-verify passes too when its thread or cited
    run resolves to an open ledger row and it gates on the fix PR
    (:func:`deviation.review_exempt_for_open_deviation`); a routine review
    names neither and is still refused. Returns the cancellation detail when
    the dispatch cites nothing, else None.
    """
    from . import preflight

    if not preflight.review_trigger_enabled(org) or not _is_review_dispatch(envelope):
        return None
    if str(envelope.sender or "") == "human":
        return None
    marker = untrusted.from_refs(envelope.refs)
    if bool(marker) and marker.get("trusted") is True:
        return None
    if conn is not None:
        from . import deviation

        if deviation.review_exempt_for_open_deviation(
            conn,
            envelope.refs,
            envelope.reply_to,
            envelope.subject,
            envelope.body,
        ):
            return None
    text = f"{envelope.subject or ''}\n{envelope.body or ''}"
    stated = preflight.review_trigger(text, envelope.refs)
    if stated:
        return None
    return {
        "code": "review_trigger",
        "risks": list(preflight.REVIEW_RISK_CLASSES),
    }


def _review_claim(conn: sqlite3.Connection, envelope: Envelope, org) -> dict | None:
    """S6: reject a review dispatch that is already settled.

    A live verdict bound to the current head claims the dispatch, and so does a
    PR that is already MERGED or CLOSED: a review of merged code spends a full
    run to change nothing (human directive 2026-12-04; see
    :func:`preflight.review_claim_guard`). A re-review is allowed when the head
    moved on an open PR. A human or scheduler sender can still ask explicitly
    (see :func:`_review_claim_exempt`).
    """
    from . import preflight

    if _review_claim_exempt(envelope):
        return None
    if not preflight.review_claim_enabled(org) or not _is_review_dispatch(envelope):
        return None
    target = _review_claim_target(envelope, org)
    if target is None:
        return None
    # An idempotent replay or a visible duplicate is resolved by the cheaper
    # codes regardless of any verdict, so skip the subprocess for it.
    if envelope.idempotency_key and conn.execute(
        "SELECT id FROM messages WHERE idempotency_key = ?", (envelope.idempotency_key,)
    ).fetchone():
        return None
    if find_inbound_duplicate(conn, envelope) is not None:
        return None
    if find_content_duplicate(conn, envelope) is not None:
        return None
    pr, repo = target
    return preflight.review_claim_guard(pr, repo)


def enqueue(
    conn: sqlite3.Connection,
    envelope: Envelope,
    mailbox: Mailbox | None = None,
    agents=None,
    brief_dir: Path | None = None,
    org=None,
    cancelled: dict | None = None,
) -> str:
    envelope.finalize()
    envelope.validate()
    # Dispatch guard: project-repo work must not be enqueued untagged. When the
    # request names exactly one registered repository or checkout, tag it so the
    # runner creates/reuses that project's worktree instead of the org root.
    # The org repo is inferable from explicit repo/path signals too; the runner
    # still treats an inferred org-repo tag as a hint, never a checkout gate.
    if not envelope.project and envelope.type == "task" and org is not None:
        inferred = project_scope.infer_project(
            org, envelope.subject, envelope.body, envelope.refs
        )
        if inferred:
            envelope.project = inferred
            envelope.refs = {**envelope.refs, "project_source": "inferred"}
    # SI-134: a task whose stated scope exceeds the run's turn budget is
    # refused before it can be claimed. The row is written and cancelled so the
    # rejection is durable and attributable; the sender splits the work.
    turn_scope = turn_budget_preflight.verdict(
        envelope.subject,
        envelope.body,
        envelope.refs,
        msg_type=envelope.type,
        org=org,
    )
    deferred_until = offpeak_not_before(envelope, agents, org, conn)
    # SI-053: a verbatim copy of a known org brief becomes ``[brief: key]``.
    # Lossless (the block is checked in) and skipped for questions, so a
    # receiver resolves the text once instead of every dispatch inlining it.
    if envelope.body:
        envelope.body, brief_keys = briefs.apply(
            envelope.body, brief_dir, envelope.type
        )
        if brief_keys:
            envelope.refs = dict(envelope.refs)
            envelope.refs["briefs"] = brief_keys
    # A reply without an explicit choice inherits the thread's mode, so
    # notify_email='all' survives the whole conversation.
    if envelope.notify_email == "inherited" and envelope.reply_to:
        parent = conn.execute(
            "SELECT notify_email FROM messages WHERE id = ?", (envelope.reply_to,)
        ).fetchone()
        if parent is not None and parent["notify_email"]:
            envelope.notify_email = parent["notify_email"]

    # S6: resolve the review claim before taking the write lock. The guard
    # shells out to `gh` (60s timeout) and `db.transaction` opens BEGIN
    # IMMEDIATE (db.py), so a claim inside it would block every other writer
    # for the duration of the subprocess. A dispatch with no stated trigger is
    # settled first: it must not run, so there is nothing to claim.
    untriggered = _review_trigger(envelope, org, conn)
    review = None if untriggered else _review_claim(conn, envelope, org)

    # The keys a dispatched action derives for this same delegation: the
    # content key and the source-independent intent key (recipient +
    # normalised subject). An explicit caller key stays the stored, authoritative
    # idempotency key, but the row must also be discoverable by these aliases.
    # Otherwise a message that arrives with its own key is invisible to the
    # intent lookup a later dispatch performs (2026-12-01: an explicit-key
    # handoff and the supervisor's dispatch of the same work both queued).
    # Replays of an explicit key backfill from the stored row instead, below.
    dispatch_keys = [
        dispatch_idempotency_key(envelope.to, envelope.subject, envelope.body, envelope.root_id),
        dispatch_intent_key(envelope.to, envelope.subject),
    ]
    if envelope.reply_to:
        # Candidate set for the reworded-subject check a later dispatch of the
        # same delegation runs (see find_reworded_dispatch_duplicate).
        dispatch_keys.append(
            dispatch_source_key(envelope.sender, envelope.reply_to, envelope.to)
        )

    with db.transaction(conn):
        if envelope.idempotency_key:
            existing = conn.execute(
                "SELECT id, recipient, subject, body, root_id FROM messages"
                " WHERE idempotency_key = ?",
                (envelope.idempotency_key,),
            ).fetchone()
            if existing:
                # Backfill the aliases: the first write may predate this rule
                # or have been made by a path that only stored the explicit key.
                # Derive them from the stored row, never from this envelope: an
                # explicit key replayed with different content is misuse, and
                # recording the new envelope's aliases would let a later
                # dispatch of that other work collapse into a row that never
                # carried it (2026-12-01 review 6140730287).
                record_dispatch_keys(
                    conn,
                    existing["id"],
                    [
                        dispatch_idempotency_key(
                            existing["recipient"],
                            existing["subject"],
                            existing["body"],
                            existing["root_id"],
                        ),
                        dispatch_intent_key(existing["recipient"], existing["subject"]),
                    ],
                )
                return existing["id"]
        replay = find_inbound_duplicate(conn, envelope)
        content = None if replay is not None else find_content_duplicate(conn, envelope)
        if replay is not None or content is not None:
            # The duplicate codes win; drop the pre-computed claim with them.
            review = None
        claimed = bool(review and review.get("claimed"))
        coalesced = (
            None
            if replay is not None
            or content is not None
            or claimed
            or untriggered
            or not turn_scope["allowed"]
            else coalesce_target(conn, envelope)
        )
        _insert(conn, envelope, agents, not_before=deferred_until)
        if (
            replay is None
            and content is None
            and not claimed
            and not untriggered
            and turn_scope["allowed"]
        ):
            claims.apply(conn, envelope)
        if replay is not None:
            set_state(
                conn,
                envelope.id,
                "cancelled",
                reason=f"duplicate of {replay['id']} (same thread root and content)",
                code="duplicate",
                actor="supervisor",
            )
            db.audit(
                conn,
                "supervisor",
                "message.inbound_duplicate",
                envelope.id,
                {"of": replay["id"], "root_id": envelope.root_id},
            )
        elif content is not None:
            set_state(
                conn,
                envelope.id,
                "cancelled",
                reason=(
                    f"duplicate of {content['id']} (same recipient, subject and body "
                    f"inside the {dispatch_dedupe_window()}s dedupe window)"
                ),
                code="duplicate",
                detail={"of": content["id"], "of_state": content["state"]},
                actor="supervisor",
            )
            db.audit(
                conn,
                "supervisor",
                "message.content_duplicate",
                envelope.id,
                {
                    "of": content["id"],
                    "sender": envelope.sender,
                    "state": content["state"],
                    "window_seconds": dispatch_dedupe_window(),
                },
            )
        elif not turn_scope["allowed"]:
            set_state(
                conn,
                envelope.id,
                "cancelled",
                reason=turn_scope["detail"],
                code=turn_budget_preflight.REASON_SCOPE,
                detail={
                    "scope_turns": turn_scope["scope_turns"],
                    "limit": turn_scope["limit"],
                    "batches": turn_scope["batches"],
                },
                actor="preflight",
            )
            db.audit(
                conn,
                "preflight",
                "message.rejected_turn_scope",
                envelope.id,
                {
                    "to": envelope.to,
                    "type": envelope.type,
                    "scope_turns": turn_scope["scope_turns"],
                    "limit": turn_scope["limit"],
                    "batches": turn_scope["batches"],
                    "sender": envelope.sender,
                },
            )
        elif untriggered:
            risks = ", ".join(untriggered["risks"])
            cancel_reason = (
                "review dispatch cites no trigger; state a risk class "
                f"({risks}) or a human request, or merge on the PR body's "
                "test evidence (routine slice merges take no reviewer)"
            )
            set_state(
                conn,
                envelope.id,
                "cancelled",
                reason=cancel_reason,
                code="review_trigger",
                detail={"risks": untriggered["risks"], "sender": envelope.sender},
                actor="supervisor",
            )
            db.audit(
                conn,
                "supervisor",
                "message.review_trigger",
                envelope.id,
                {"sender": envelope.sender, "risks": untriggered["risks"]},
            )
            if cancelled is not None:
                cancelled.update(
                    {
                        "code": "review_trigger",
                        "reason": cancel_reason,
                        "risks": list(untriggered["risks"]),
                    }
                )
        elif claimed:
            head = review.get("head_sha") or "unknown"
            repo = review.get("repo") or "this repo"
            if review.get("refusal") in ("merged", "closed"):
                reason = (
                    f"{repo}#{review['pr']} is {review['refusal']} at {head}; "
                    "a review of settled code is not dispatched "
                    "(claim key is PR lifecycle)"
                )
            else:
                reason = (
                    f"{repo}#{review['pr']} @ {head} already has a verdict "
                    f"({review.get('verdict')}; claim key is PR, sha)"
                )
            set_state(
                conn,
                envelope.id,
                "cancelled",
                reason=reason,
                code="review_claim",
                detail={
                    "pr": review["pr"],
                    "repo": review.get("repo"),
                    "sha": head,
                    "state": review.get("state"),
                    "refusal": review.get("refusal"),
                    "verdict": review.get("verdict"),
                    "verdict_sha": review.get("verdict_sha"),
                },
                actor="supervisor",
            )
            db.audit(
                conn,
                "supervisor",
                "message.review_claim",
                envelope.id,
                {
                    "pr": review["pr"],
                    "repo": review.get("repo"),
                    "sha": head,
                    "state": review.get("state"),
                    "refusal": review.get("refusal"),
                    "verdict": review.get("verdict"),
                    "verdict_sha": review.get("verdict_sha"),
                    "sender": envelope.sender,
                },
            )
        elif coalesced and coalesced["action"] == "duplicate":
            peer = coalesced["message"]
            target = coalesced["target"]
            note = ""
            if "kind" in target:
                count = merge_coalesced_note(conn, envelope, peer["id"], target)
                note = f"; merged as note, {count} coalesced"
            set_state(
                conn,
                envelope.id,
                "cancelled",
                reason=(
                    f"coalesced into {peer['id']} for {describe_target(target)}{note}"
                    if "kind" in target
                    else f"duplicate of {peer['id']} for {describe_target(target)}"
                ),
                code="duplicate",
                actor="supervisor",
            )
            db.audit(
                conn,
                "supervisor",
                "message.target_duplicate",
                envelope.id,
                {"of": peer["id"], "target": coalesced["target"]},
            )
        if (
            replay is None
            and content is None
            and not claimed
            and not untriggered
            and turn_scope["allowed"]
            and not (coalesced and coalesced["action"] == "duplicate")
        ):
            record_dispatch_keys(conn, envelope.id, dispatch_keys)

    if review is not None and not review.get("available"):
        print(
            f"warn (offline): review claim guard could not read "
            f"{review.get('repo') or 'this repo'}#{review.get('pr')}: "
            f"{review.get('warning') or 'gh unavailable'}",
            file=sys.stderr,
        )
    if mailbox is not None:
        mailbox.deliver(envelope)
    db.audit(
        conn,
        envelope.sender,
        "message.enqueued",
        envelope.id,
        {"to": envelope.to, "type": envelope.type, "root_id": envelope.root_id},
    )
    return envelope.id


def sweep_gates(conn: sqlite3.Connection, now: str | None = None) -> dict:
    """Release or escalate queued messages whose gate has resolved.

    Runs inside the claim transaction, so the dependent is released by the same
    pass that observes its prerequisite done and exactly one row transition is
    possible: the release UPDATE is conditional on ``gate_released_at`` being
    absent and only a ``rowcount == 1`` write audits ``message.gate_released``.

    Release-anchored (``auto:``) deadlines are fixed to the moment their
    predecessor resolves, in this same pass and before the verdict, so a chain
    link's deadline tracks the chain instead of its enqueue time.
    """
    try:
        now_dt = db.parse_iso(now) if isinstance(now, str) else db.utcnow()
    except ValueError:
        now_dt = db.utcnow()
    anchored = gates.anchor_auto_deadlines(conn, now_dt)
    gated_sql = (
        "state = 'queued'"
        " AND COALESCE(json_array_length(refs_json, '$.depends_on'), 0) > 0"
        " AND json_extract(refs_json, '$.gate_released_at') IS NULL"
    )
    rows = conn.execute(f"SELECT * FROM messages WHERE {gated_sql} LIMIT 200").fetchall()
    outcome = {"released": [], "escalated": [], "anchored": anchored}
    for row in rows:
        result = gates.verdict(conn, row, now=now)
        resolved = gates.resolved_repos(result["deps"], gates.project_of(row))
        if result["state"] == "ready":
            released_at = now or db.iso()
            updated = conn.execute(
                "UPDATE messages SET refs_json = json_set(refs_json, '$.gate_released_at', ?),"
                " updated_at = ? WHERE id = ? AND state = 'queued'"
                " AND json_extract(refs_json, '$.gate_released_at') IS NULL",
                (released_at, released_at, row["id"]),
            )
            if updated.rowcount == 1:
                db.audit(
                    conn,
                    "supervisor",
                    "message.gate_released",
                    row["id"],
                    {"deps": result["deps"], "resolved": resolved},
                )
                outcome["released"].append(row["id"])
        elif result["state"] == "escalate":
            set_state(conn, row["id"], "needs_input", error=gates.escalation_reason(result))
            db.audit(
                conn,
                "supervisor",
                "message.gate_escalated",
                row["id"],
                {
                    "deps": result["deps"],
                    "resolved": resolved,
                    "results": result["results"],
                    "deadline": result["deadline"],
                    "cancelled": result.get("cancelled") or [],
                },
            )
            outcome["escalated"].append(row["id"])
    return outcome


def claim(
    conn: sqlite3.Connection,
    agent: str,
    lease_seconds: int,
    now: str | None = None,
    park_from: set[str] | None = None,
):
    """Atomically take the highest-priority claimable queued message for ``agent``.

    ``park_from`` names senders whose messages stay queued (e.g. periodic
    ``scheduler`` ticks while a site is asleep). A message that carries
    ``refs.outside_window`` is exempt: that is how the pre-workday catch-up
    drains a sleeping location.

    A message with ``refs.depends_on`` is skipped until every precondition is
    met; :func:`sweep_gates` releases or escalates it first, in this same
    transaction. A message stamped ``refs.chain_apply`` is skipped too: its
    chain is still being created, and only the apply's final commit makes it
    eligible.
    """
    now_ts = now or db.iso()
    lease_until = db.iso(db.parse_iso(now_ts) + timedelta(seconds=lease_seconds))
    parked = sorted(park_from or ())
    park_sql = ""
    params: list = [agent, now_ts]
    if parked:
        placeholders = ", ".join("?" for _ in parked)
        park_sql = (
            f" AND NOT (sender IN ({placeholders})"
            " AND COALESCE(json_extract(refs_json, '$.outside_window'), 0) != 1)"
        )
        params.extend(parked)
    with db.transaction(conn):
        sweep_gates(conn, now=now_ts)
        row = conn.execute(
            f"""
            SELECT * FROM messages
            WHERE recipient = ? AND state = 'queued'
              AND (not_before IS NULL OR not_before <= ?)
              AND (
                    COALESCE(json_array_length(refs_json, '$.depends_on'), 0) = 0
                    OR json_extract(refs_json, '$.gate_released_at') IS NOT NULL
                  )
              AND json_extract(refs_json, '$.chain_apply') IS NULL
              {park_sql}
            ORDER BY priority DESC, created_at ASC
            LIMIT 1
            """,
            tuple(params),
        ).fetchone()
        if row is None:
            return None
        updated = conn.execute(
            """
            UPDATE messages
            SET state = 'claimed', attempts = attempts + 1, claimed_at = ?,
                lease_until = ?, updated_at = ?
            WHERE id = ? AND state = 'queued'
            """,
            (now_ts, lease_until, now_ts, row["id"]),
        )
        if updated.rowcount != 1:
            return None
        return conn.execute("SELECT * FROM messages WHERE id = ?", (row["id"],)).fetchone()


def renew(conn: sqlite3.Connection, message_id: str, lease_seconds: int) -> None:
    lease_until = db.iso_shift(lease_seconds)
    conn.execute(
        "UPDATE messages SET lease_until = ?, updated_at = ? WHERE id = ? AND state IN ('claimed', 'running')",
        (lease_until, db.iso(), message_id),
    )


def set_session(conn: sqlite3.Connection, message_id: str, session_id: str) -> None:
    conn.execute(
        "UPDATE messages SET session_id = ?, updated_at = ? WHERE id = ?",
        (session_id, db.iso(), message_id),
    )


def set_state(
    conn: sqlite3.Connection,
    message_id: str,
    state: str,
    *,
    error: str | None = None,
    reason: str | None = None,
    code: str | None = None,
    detail: dict | None = None,
    mailbox: Mailbox | None = None,
    actor: str = "supervisor",
) -> None:
    now_ts = db.iso()
    completed = now_ts if state in {"done", "user_review", "user_answer", "needs_input", "failed", "dead", "cancelled"} else None
    if state == "done":
        # Acknowledging a user_review report or reading a user_answer closes it
        # without changing when the work actually finished: keep the completion
        # stamp recorded on entry so a bulk clear leaves each row on its own
        # timeline.
        current = conn.execute(
            "SELECT state, completed_at FROM messages WHERE id = ?", (message_id,)
        ).fetchone()
        if current is not None and current["state"] in {"user_review", "user_answer"}:
            completed = current["completed_at"] or now_ts
    if code is not None:
        code = validate_cancel_code(code)
    # Never clobber a reason/code recorded by whichever actor cancelled the
    # message: the runner closes an already-cancelled message again when the
    # run ends, usually with neither.
    cancel_reason = (reason or "").strip() if state == "cancelled" else ""
    cancel_detail = None
    if state == "cancelled":
        current = conn.execute(
            "SELECT cancel_detail FROM messages WHERE id = ?", (message_id,)
        ).fetchone()
        stored = db.loads(current["cancel_detail"], {}) if current is not None else {}
        stored = dict(stored) if isinstance(stored, dict) else {}
        if isinstance(detail, dict):
            stored.update({key: value for key, value in detail.items() if value is not None})
        if code:
            stored["code"] = code
        elif not stored.get("code"):
            stored["code"] = DEFAULT_CANCEL_CODE
        if cancel_reason:
            stored["text"] = cancel_reason
        cancel_detail = db.dumps(stored) if stored else None
    conn.execute(
        """
        UPDATE messages
        SET state = ?, lease_until = NULL, claimed_at = NULL, updated_at = ?,
            completed_at = COALESCE(?, completed_at), last_error = COALESCE(?, last_error),
            cancel_reason = CASE WHEN ? = 'cancelled'
                THEN COALESCE(NULLIF(?, ''), cancel_reason, 'unspecified')
                ELSE cancel_reason END,
            cancel_detail = CASE WHEN ? = 'cancelled'
                THEN COALESCE(?, cancel_detail)
                ELSE cancel_detail END
        WHERE id = ?
        """,
        (state, now_ts, completed, error, state, cancel_reason, state, cancel_detail, message_id),
    )
    audit = {key: value for key, value in (("error", error), ("reason", reason), ("code", code)) if value}
    db.audit(conn, actor, f"message.{state}", message_id, audit or None)
    if mailbox is not None:
        row = conn.execute("SELECT recipient FROM messages WHERE id = ?", (message_id,)).fetchone()
        if row is not None:
            box = "dead" if state in {"dead", "failed"} else "processed"
            if state in {"queued"}:
                return
            mailbox.archive(row["recipient"], message_id, box)


def backfill_categories(conn: sqlite3.Connection, agents=None) -> int:
    """Classify messages created before the category column existed."""
    rows = conn.execute("SELECT id, sender, subject, type FROM messages WHERE category IS NULL").fetchall()
    for row in rows:
        conn.execute(
            "UPDATE messages SET category = ? WHERE id = ?",
            (categorize(row["sender"], row["subject"], row["type"], agents), row["id"]),
        )
    if rows:
        conn.commit()
    return len(rows)


def fail(
    conn: sqlite3.Connection,
    message,
    error: str,
    *,
    mailbox: Mailbox | None = None,
    max_attempts: int | None = None,
    backoff_seconds: int = 30,
) -> str:
    """Record a failed attempt; requeue or dead-letter. Returns the new state."""
    row = conn.execute("SELECT * FROM messages WHERE id = ?", (message["id"],)).fetchone() if isinstance(message, str) else message
    if row is None:
        return "missing"
    limit = max_attempts or row["max_attempts"] or 1
    state = "dead" if row["attempts"] >= limit else "queued"
    set_state(conn, row["id"], state, error=error, mailbox=mailbox, actor="supervisor")
    if state == "queued":
        delay = min(max(backoff_seconds, 1) * max(1, int(row["attempts"])), 3600)
        conn.execute(
            "UPDATE messages SET not_before = ?, updated_at = ? WHERE id = ?",
            (db.iso_shift(delay), db.iso(), row["id"]),
        )
    return state


def requeue(conn: sqlite3.Connection, message_id: str, *, fresh_session: bool = False) -> bool:
    row = conn.execute("SELECT id FROM messages WHERE id = ?", (message_id,)).fetchone()
    if row is None:
        return False
    conn.execute(
        """
        UPDATE messages
        SET state = 'queued', attempts = 0, lease_until = NULL, claimed_at = NULL,
            last_error = NULL, not_before = NULL, completed_at = NULL, updated_at = ?,
            session_id = CASE WHEN ? THEN NULL ELSE session_id END
        WHERE id = ?
        """,
        (db.iso(), 1 if fresh_session else 0, message_id),
    )
    db.audit(conn, "human", "message.requeued", message_id, {"fresh_session": fresh_session})
    return True


def reap_expired(
    conn: sqlite3.Connection,
    *,
    mailbox: Mailbox | None = None,
    now: str | None = None,
    lease_seconds: int | None = None,
) -> list[dict]:
    now_ts = now or db.iso()
    rows = conn.execute(
        """
        SELECT * FROM messages
        WHERE state IN ('claimed', 'running') AND lease_until IS NOT NULL AND lease_until < ?
        """,
        (now_ts,),
    ).fetchall()
    fresh_cutoff = None
    if lease_seconds is not None and lease_seconds > 0:
        try:
            fresh_cutoff = db.iso(
                db.parse_iso(now_ts) - timedelta(seconds=lease_seconds)
            )
        except ValueError:
            fresh_cutoff = None
    reaped: list[dict] = []
    for row in rows:
        # A live run (e.g. still in acceptance verify) keeps its heartbeat
        # fresh even if the message lease lapsed: never reap it as dead.
        if fresh_cutoff is not None:
            live = conn.execute(
                "SELECT 1 FROM runs WHERE message_id = ? AND status = 'running'"
                " AND heartbeat_at IS NOT NULL AND heartbeat_at >= ? LIMIT 1",
                (row["id"], fresh_cutoff),
            ).fetchone()
            if live is not None:
                continue
        state = fail(conn, row, "lease expired: worker presumed dead", mailbox=mailbox)
        reaped.append({"id": row["id"], "recipient": row["recipient"], "state": state})
    return reaped


TERMINAL_STATES = ("done", "user_review", "user_answer", "needs_input", "failed", "dead", "cancelled")


def queue_test_request(
    conn: sqlite3.Connection,
    *,
    parent_id: str,
    to: str,
    sender: str,
    subject: str,
    body: str,
    project: str | None = None,
    refs: dict | None = None,
    mailbox: Mailbox | None = None,
    agents=None,
) -> str:
    """Enqueue a lane='test' child for ``parent_id`` and park the parent.

    ``waiting`` holds no lease and dispatch claims only ``queued``, so the
    parent's worker slot is released immediately. Both writes share one
    transaction: a crash cannot leave a child with a claimable parent.
    """
    parent = conn.execute("SELECT * FROM messages WHERE id = ?", (parent_id,)).fetchone()
    if parent is None:
        raise ValueError(f"unknown parent message: {parent_id}")
    if parent["state"] in TERMINAL_STATES:
        raise ValueError(
            f"parent {parent_id} is {parent['state']}; retry it before requesting a test run"
        )
    priority = {v: k for k, v in PRIORITIES.items()}.get(int(parent["priority"]), "normal")
    with db.transaction(conn):
        # Reuse a child that is still in flight so a double request parks once,
        # but never an old terminal child: a retried parent must get a new run.
        existing = conn.execute(
            "SELECT id FROM messages WHERE parent_id = ? AND lane = 'test' AND state NOT IN (%s)"
            " ORDER BY created_at DESC LIMIT 1" % ",".join("?" * len(TERMINAL_STATES)),
            (parent["id"], *TERMINAL_STATES),
        ).fetchone()
        if existing is not None:
            return existing["id"]
        attempt = (
            conn.execute(
                "SELECT COUNT(*) FROM messages WHERE parent_id = ? AND lane = 'test'",
                (parent["id"],),
            ).fetchone()[0]
            + 1
        )
        child = Envelope(
            to=to,
            sender=sender or parent["recipient"],
            type="task",
            subject=subject,
            body=body,
            root_id=parent["root_id"],
            project=project or parent["project"],
            priority=priority,
            refs=dict(refs or {}),
            expects_reply=True,
            lane="test",
            parent_id=parent["id"],
            # Per attempt: a cancelled child must not shadow the next request.
            idempotency_key=f"{parent['id']}:test:{attempt}",
        ).finalize()
        child.validate()
        _insert(conn, child, agents)
        # Bind the wait to this attempt's child. Without it an older terminal
        # child from a previous attempt resolves (or masks) the new wait.
        parent_refs = db.loads(parent["refs_json"], {}) or {}
        parent_refs["test_child"] = child.id
        conn.execute(
            "UPDATE messages SET state = 'waiting', lease_until = NULL, claimed_at = NULL,"
            " refs_json = ?, updated_at = ? WHERE id = ?",
            (db.dumps(parent_refs), db.iso(), parent["id"]),
        )
        db.audit(conn, sender or "cli", "message.waiting", parent["id"], {"child": child.id, "lane": "test"})
    if mailbox is not None:
        mailbox.deliver(child)
    return child.id


def cancel_wait(conn: sqlite3.Connection, parent_id: str, *, reason: str = "wait cleared") -> int:
    """Cancel outstanding children of a parked parent before requeueing it."""
    now_ts = db.iso()
    rows = conn.execute(
        "SELECT id FROM messages WHERE parent_id = ? AND state IN ('queued', 'claimed', 'running', 'paused')",
        (parent_id,),
    ).fetchall()
    for row in rows:
        set_state(conn, row["id"], "cancelled", reason=reason, code="superseded", actor="supervisor")
    conn.execute("UPDATE messages SET lane = NULL, updated_at = ? WHERE id = ?", (now_ts, parent_id))
    db.audit(conn, "supervisor", "message.wait_cleared", parent_id, {"reason": reason, "children": [r["id"] for r in rows]})
    return len(rows)


def _current_test_child(conn: sqlite3.Connection, parent: sqlite3.Row) -> sqlite3.Row | None:
    """The child belonging to the parent's current park.

    ``refs["test_child"]`` is written when the parent parks, so a terminal child
    from an earlier attempt can never resolve — or mask — the current wait.
    Rows parked before that binding carry no key: every request inserts a new
    child, so the newest one is their current attempt.
    """
    refs = db.loads(parent["refs_json"], {}) or {}
    child_id = refs.get("test_child")
    if child_id:
        return conn.execute(
            "SELECT * FROM messages WHERE id = ? AND parent_id = ?", (child_id, parent["id"])
        ).fetchone()
    return conn.execute(
        "SELECT * FROM messages WHERE parent_id = ? ORDER BY created_at DESC, id DESC LIMIT 1",
        (parent["id"],),
    ).fetchone()


TEST_VERDICTS = {
    "done": "pass",
    "user_review": "pass",
    "user_answer": "pass",
    "failed": "fail",
    "dead": "fail",
}


def _log_evidence(log_path: str | None) -> tuple[bool, int]:
    """Whether a lane run left usable log output, and its size in bytes.

    A 0-byte or missing log means the run captured nothing, so it cannot be
    cited as pass evidence even when the run itself ended green.
    """
    if not log_path:
        return False, 0
    try:
        size = Path(log_path).stat().st_size
    except OSError:
        return False, 0
    return size > 0, size


def _test_outcome(conn: sqlite3.Connection, child: sqlite3.Row) -> dict:
    """What the requester needs to act on a lane run without asking again.

    ``verdict`` answers pass/fail from the child's terminal state; the child's
    own run supplies the summary and ``log_path`` so the requester can read the
    failure without a follow-up message. A pass with no log output is downgraded
    to ``fail``: an empty log cannot verify what the lane claims to have run.
    """
    outcome = {
        "child_id": child["id"],
        "state": child["state"],
        "verdict": TEST_VERDICTS.get(child["state"], child["state"]),
        "subject": child["subject"],
        "summary": child["last_error"] or "",
    }
    run = conn.execute(
        "SELECT result_json, log_path FROM runs WHERE message_id = ?"
        " ORDER BY started_at DESC LIMIT 1",
        (child["id"],),
    ).fetchone()
    if run is not None:
        if run["log_path"]:
            outcome["log_path"] = run["log_path"]
        payload = db.loads(run["result_json"], {})
        summary = str((payload or {}).get("summary") or "").strip()
        if summary and not outcome["summary"]:
            outcome["summary"] = summary[:600]
    has_log, log_bytes = _log_evidence(run["log_path"] if run is not None else None)
    outcome["log_bytes"] = log_bytes
    if outcome["verdict"] == "pass" and not has_log:
        outcome["verdict"] = "fail"
        outcome["log_empty"] = True
        note = "lane run left a 0-byte log: not usable as pass evidence, re-run it"
        outcome["summary"] = f"{outcome['summary']} — {note}" if outcome["summary"] else note
    return outcome


def resolve_waiting(conn: sqlite3.Connection, *, mailbox: Mailbox | None = None) -> list[dict]:
    """Requeue parked parents once their test child reaches a terminal state.

    Idempotent: the parent leaves ``waiting`` in the same transaction that
    records the outcome, so a second sweep cannot double-requeue it.
    """
    parents = conn.execute("SELECT * FROM messages WHERE state = 'waiting'").fetchall()
    resolved: list[dict] = []
    for parent in parents:
        child = _current_test_child(conn, parent)
        if child is None or child["state"] not in TERMINAL_STATES:
            continue
        outcome = _test_outcome(conn, child)
        refs = db.loads(parent["refs_json"], {}) or {}
        refs["test_result"] = outcome
        with db.transaction(conn):
            updated = conn.execute(
                "UPDATE messages SET state = 'queued', attempts = 0, lease_until = NULL,"
                " claimed_at = NULL, not_before = NULL, completed_at = NULL, last_error = NULL,"
                " refs_json = ?, updated_at = ? WHERE id = ? AND state = 'waiting'",
                (db.dumps(refs), db.iso(), parent["id"]),
            )
            if updated.rowcount != 1:
                continue
            db.audit(conn, "supervisor", "message.unwaited", parent["id"], outcome)
        resolved.append({"id": parent["id"], "child": child["id"], "child_state": child["state"]})
    return resolved


def reap_waiting(
    conn: sqlite3.Connection,
    deadline_seconds: int,
    *,
    mailbox: Mailbox | None = None,
    now: str | None = None,
) -> list[dict]:
    """Dead-letter parents parked in ``waiting`` past the deadline.

    Safety net for a lost child result: a wedged wait can never park a parent
    forever. Expired children are cancelled so a late return is ignored.
    """
    if deadline_seconds <= 0:
        return []
    now_ts = now or db.iso()
    cutoff = db.iso(db.parse_iso(now_ts) - timedelta(seconds=deadline_seconds))
    rows = conn.execute(
        "SELECT * FROM messages WHERE state = 'waiting' AND updated_at < ?", (cutoff,)
    ).fetchall()
    expired: list[dict] = []
    for row in rows:
        # A completed child is a result, not a wedge. resolve_waiting normally
        # handles this first; skip it either way so the sweep cannot discard it.
        current = _current_test_child(conn, row)
        if current is not None and current["state"] in TERMINAL_STATES:
            continue
        error = f"test lane deadline exceeded ({deadline_seconds}s): no child result"
        # Parent and child move together: a crash between the two writes would
        # leave a runnable child whose parent is already dead.
        with db.transaction(conn):
            set_state(conn, row["id"], "dead", error=error, mailbox=mailbox, actor="supervisor")
            conn.execute(
                "UPDATE messages SET state = 'cancelled', last_error = ?, updated_at = ?"
                " WHERE parent_id = ? AND state IN ('queued', 'claimed', 'running', 'paused')",
                (error, db.iso(), row["id"]),
            )
        expired.append({"id": row["id"], "state": "dead", "error": error})
    return expired


def pending(conn: sqlite3.Connection, agent: str | None = None) -> int:
    if agent:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM messages WHERE recipient = ? AND state = 'queued'", (agent,)
        ).fetchone()
    else:
        row = conn.execute("SELECT COUNT(*) AS n FROM messages WHERE state = 'queued'").fetchone()
    return int(row["n"])


def defer_reason(refs, default: str = "offpeak") -> str:
    """Short reason for a deferred message: explicit defer note or the offpeak hold."""
    defer = refs.get("defer") if isinstance(refs, dict) else None
    reason = defer.get("reason") if isinstance(defer, dict) else None
    return str(reason) if reason else default


def deferred_queued(conn: sqlite3.Connection, now: str | None = None) -> list[dict]:
    """Queued messages held behind a future ``not_before``, soonest wake first."""
    moment = now or db.iso()
    rows = conn.execute(
        "SELECT id, recipient, subject, priority, not_before, created_at, refs_json"
        " FROM messages WHERE state = 'queued' AND not_before IS NOT NULL AND not_before > ?"
        " ORDER BY not_before ASC, created_at ASC",
        (moment,),
    ).fetchall()
    return [
        {
            "id": row["id"],
            "agent": row["recipient"],
            "subject": row["subject"],
            "priority": row["priority"],
            "deferred_until": row["not_before"],
            "defer_reason": defer_reason(db.loads(row["refs_json"], {})),
            "created_at": row["created_at"],
        }
        for row in rows
    ]


def counts(conn: sqlite3.Connection) -> dict[str, int]:
    rows = conn.execute("SELECT state, COUNT(*) AS n FROM messages GROUP BY state").fetchall()
    return {row["state"]: int(row["n"]) for row in rows}


def render_messages(rows, concise_mode: bool = False) -> str:
    """Render a message listing; concise keeps state, owner and subject only."""
    from . import concise

    if concise_mode:
        if not rows:
            return "(empty)"
        lines = []
        for row in rows:
            lines.append(
                concise.line(
                    [
                        row["id"],
                        row["state"],
                        row["recipient"],
                        row["type"],
                        concise.short(row["subject"], 50),
                    ]
                )
            )
        lines.append(concise.hint(f"./agentsctl show {rows[0]['id']}"))
        return "\n".join(lines)
    table = []
    for row in rows:
        project = row["project"] if "project" in row.keys() else None
        refs = db.loads(row["refs_json"], {}) if "refs_json" in row.keys() else {}
        table.append(
            [
                row["id"],
                row["state"],
                row["category"] or "",
                project or "-",
                attribution.source_of(project, refs) or "-",
                row["recipient"],
                row["type"],
                str(row["attempts"]),
                concise.short(row["subject"], 50),
                mbt.mbt_stamp(row["created_at"]) or "-",
            ]
        )
    return concise.table(
        table,
        [
            "id",
            "state",
            "category",
            "project",
            "source",
            "to",
            "type",
            "att",
            "subject",
            "created (MBT)",
        ],
    )


def delegation_failure_lines(result) -> list[str]:
    """One-line renderings of supervisor-recorded dropped next_actions."""
    if not isinstance(result, dict):
        return []
    failures = result.get("delegation_failures")
    if not isinstance(failures, list):
        return []
    lines: list[str] = []
    for item in failures:
        if not isinstance(item, dict):
            continue
        line = f"{item.get('to', '?')}: {item.get('subject', '?')} ({item.get('error', 'error')}"
        if item.get("reason"):
            line += f", reason={item['reason']}"
        if item.get("risks"):
            line += f", risks={','.join(str(risk) for risk in item['risks'])}"
        lines.append(line + ")")
    return lines


def render_show(
    payload: dict,
    runs: list[dict],
    event_count: int,
    concise_mode: bool = False,
    body_text: str | None = None,
    body_label: str = "body",
) -> str:
    from . import concise
    """Render one message. Concise drops thread/session ids, timestamps and paths."""
    if concise_mode:
        lines = [
            f"{payload['id']}|{payload['state']}|{payload['recipient']}|{payload['type']}",
            f"subject: {payload['subject']}",
        ]
        if payload.get("project"):
            lines.append(f"project: {payload['project']}")
        if payload.get("last_error"):
            lines.append(f"error: {payload['last_error']}")
        text = (payload.get("body") or "").strip()
        if text:
            lines.append("body: " + concise.short(text, 4000))
        if runs:
            last = runs[-1]
            lines.append(
                concise.record(
                    run=last["id"],
                    status=last["status"],
                    exit=last["exit_code"],
                    tokens=f"{last['tokens'].get('inputTokens', 0)}/{last['tokens'].get('outputTokens', 0)}",
                )
            )
            if last.get("result"):
                lines.append("result: " + json.dumps(last["result"], ensure_ascii=False))
                failure_lines = delegation_failure_lines(last["result"])
                if failure_lines:
                    lines.append(
                        "delegation failures (not enqueued): " + "; ".join(failure_lines)
                    )
        lines.append(concise.hint(f"./agentsctl retry {payload['id']}" if payload["state"] in {"dead", "failed"} else f"./agentsctl status"))
        return "\n".join(lines)
    lines = [f"{payload['id']}  [{payload['state']}]  {payload['type']} -> {payload['recipient']}"]
    lines.append(
        f"from: {payload['sender']}  project: {payload['project'] or '-'}  priority: {payload['priority']}"
    )
    lines.append(f"subject: {payload['subject']}")
    lines.append(f"thread: {payload['root_id']}  reply_to: {payload['reply_to'] or '-'}")
    lines.append(
        f"attempts: {payload['attempts']}/{payload['max_attempts']}  session: {payload['session_id'] or '-'}"
    )
    if payload["last_error"]:
        lines.append(f"last error: {payload['last_error']}")
    stored_body = payload["body"] or ""
    rendered_body = stored_body if body_text is None else body_text
    lines.append(f"\n{body_label}:\n" + (rendered_body or "(empty)"))
    if runs:
        lines.append("\nruns:")
        table = []
        for run in runs:
            tokens = run["tokens"] or {}
            table.append(
                [
                    run["id"],
                    run["status"],
                    str(run["exit_code"]),
                    f"{tokens.get('inputTokens', 0)}/{tokens.get('outputTokens', 0)}",
                    mbt.mbt_stamp(run["started_at"]) or "-",
                    run["error"] or "",
                ]
            )
        lines.append(concise.table(table, ["run", "status", "exit", "in/out", "started (MBT)", "error"]))
        last = runs[-1]
        if last["result"]:
            failure_lines = delegation_failure_lines(last["result"])
            if failure_lines:
                lines.append("\ndelegation failures (not enqueued):")
                lines.extend(f"  {line}" for line in failure_lines)
            lines.append("\nresult:")
            lines.append(json.dumps(last["result"], indent=2, ensure_ascii=False))
        if last.get("transcript_path"):
            lines.append(f"\ntranscript: {last['transcript_path']}")
    lines.append(f"\nevents: {event_count}")
    return "\n".join(lines)


def unknown_message(message_id: str) -> str:
    return f"unknown message {message_id}; run ./agentsctl ls to list ids"
