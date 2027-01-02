"""Run-contract deviations the supervisor must never accept silently.

A run can end without an error and still be wrong. When a result contradicts the
contract of its inbound message -- work that should be delegated is enqueued
nowhere, a ``handoff`` carries nothing, a deliverable has no evidence, a stop has
no question, a cited output does not exist -- the supervisor records a
**deviation** and opens a **defect review** automatically
(``org/WORKFLOWS.md``, "Deviation review: an unexpected outcome is a defect
until cleared").

Triggers (see :data:`TRIGGERS`):

===========  ==============================================================
``D1``       terminal ``done`` with ``next_actions: []`` on work that expects
             delegation -- explicit refs, or an implicit delegating shape --
             and (for the implicit shape only) no completion evidence
``D2``       ``handoff`` with ``next_actions: []`` (the supervisor ignores it)
``D3``       ``done`` naming a deliverable with no artifact, branch/PR URL,
             handoff, cited memory key or verified no-work assertion
``D4``       ``needs_input``/``blocked`` with no question, no named unblock and
             no ``next_actions`` handoff to a configured recipient (an applied
             ``run.handoff`` counts too)
``D5``       a cited output (file, ``out_``/``run_`` id, commit, PR) that does
             not exist
``D6``       a ``done`` result citing a PR whose state is not OPEN/MERGED
             (unless the result truthfully reports that closure for *that* PR:
             the artifact description says CLOSED, or the summary reports the
             closure attributed to the nearest PR reference in the claim's own
             sentence, and the summary claims no open/merged/ready-to-merge
             state for it), or whose
             summary claims green while the check rollup has an explicit
             FAILURE/ERROR check - ``conclusion`` on a CheckRun or ``state`` on
             a StatusContext - or a PENDING status (absent checks are neutral,
             never a deviation: CI is advisory in this org)
``D0``       the guard itself failed to evaluate (the review still opens)
===========  ==============================================================

Rules the guard keeps:

* evaluate once at run finalization, before the result is accepted or its
  handoff enqueued;
* never rewrite the result and never retry the run -- the declared status stays
  in the run log and ``result.json`` is untouched;
* idempotent per ``run_id`` and trigger, so a re-emit never duplicates the item,
  the row or the shared-memory fact.
"""

from __future__ import annotations

import json
import re
import sqlite3
import subprocess
import traceback
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping

from . import db, inbox, memory
from .models import PRIORITIES, Envelope, ValidationError

# Kept for the pre-D0..D5 vocabulary still used by the audit trail and status.
EMPTY_NEXT_ACTIONS = "empty_next_actions"
AUDIT_ACTION = "run.deviation"
REVIEW_AUDIT_ACTION = "run.deviation.review_queued"

TRIGGERS: dict[str, str] = {
    "D0": "guard-evaluation error",
    "D1": "done with empty next_actions on a message that expects delegation and cites no completion evidence",
    "D2": "handoff with empty next_actions (the supervisor ignores it)",
    "D3": "done naming a deliverable with no artifact, branch/PR URL, handoff or cited memory key",
    "D4": "needs_input/blocked with no question, no named unblock and no handoff to a configured recipient",
    "D5": "cited output does not exist",
    "D6": "cited PR is not open/merged or claims green on a failed check rollup",
}

SUSPECTED_CLASSES = ("control-plane", "agent", "contract")
ESCALATE_AFTER_MINUTES = 60
ESCALATE_AFTER_TICKS = 3
BODY_LABELS = (
    "run",
    "message",
    "agent",
    "declared_status",
    "trigger",
    "expected",
    "observed",
    "evidence",
    "suspected_class",
)
OPEN_STATE = "open"
CLOSED_STATE = "closed"

# Per-case repair cap (P4). The 4th review item for the same deviated message is
# not dispatched: it escalates to ``main`` as needs_input so a reviewer<->fix
# loop cannot run forever on one case (org/deviation.max_reopens overrides).
DEFAULT_MAX_REOPENS = 3

# Types whose contract can ask for a deliverable. A ``report``/``info``/
# ``question``/``ack`` never does, so D3 must not read one as a request just
# because it mentions a PR, branch or file.
DELIVERABLE_TYPES = frozenset({"task", "project", "steer"})
# Types whose contract can ask for delegation. A ``report``/``info``/
# ``question``/``ack`` never does, so a delegating agent answering one must not
# trip D1 just because its roster entry says ``delegates: true`` (deviation
# run_17957117237649de91c, 2026-11-26).
DELEGATION_TYPES = frozenset({"task", "project", "steer"})
# Nouns that denote a durable deliverable. 'report' and 'file' are excluded: a
# scheduler subject such as "Standup: review org state and report" uses 'report'
# as a verb, and a standup body's "Do not create worktrees, edit files" matched
# the request form, so every read-only tick opened D3 (deviation
# dev_1795668407192daa36a). A deliverable-less task can still opt in with
# ``refs.deliverable``.
DELIVERABLE_NOUNS = (
    r"pr|pull request|branch|commit|patch|diff|screenshot|deliverable|"
    r"artifact|merge"
)
DELIVERABLE_HINT = re.compile(rf"\b(?:{DELIVERABLE_NOUNS})\b", re.IGNORECASE)
# A hint only counts when the message *asks for* the thing. A task that merely
# mentions a foreign PR as context ("PR #678 already landed") asks for no
# artifact, so a bare hint match must not open D3.
DELIVERABLE_REQUEST = re.compile(
    r"\b(?:open(?:ed)?|creat(?:e|ed)|writ(?:e|ten)|add(?:ed)?|post(?:ed)?|sen[dt]|"
    r"produc(?:e|ed)|publish(?:ed)?|land(?:ed)?|submit(?:ted)?|attach(?:ed)?|"
    r"provid(?:e|ed)|updat(?:e|ed)|draft(?:ed)?|prepar(?:e|ed)|deliver(?:ed)?|"
    r"push(?:ed)?|rais(?:e|ed)|fix(?:ed)?|implement(?:ed)?)\b"
    r"[^.;\n]{0,50}?"
    rf"\b(?:{DELIVERABLE_NOUNS})\b",
    re.IGNORECASE,
)
# A prohibition is not a request: "never push, merge or reset" and "Do not open
# PRs" appear in the body of the self-update tick, and the verb+noun pair inside
# them opened D3 on every up-to-date run (deviation
# dev_1796616063880ee73d4, run_1796616024018c0ffee, 2026-12-07). The check looks
# just behind the verb, so a negated clause elsewhere in the body does not
# suppress an unrelated real request.
REQUEST_NEGATION = re.compile(
    r"\b(?:never|not|without|avoid)\b",
    re.IGNORECASE,
)
REQUEST_NEGATION_LOOKBACK = 24
# A prohibition can also sit between the verb and its noun: "Fix in the shared
# checkout (no commit, no branch)" asks for no commit (run_17973783819433ea64c,
# 2026-12-15). Check the short window before the matched noun, bounded by the
# match itself, so a negation elsewhere in the body does not suppress a real request.
REQUEST_NOUN_NEGATION = re.compile(
    r"\b(?:no|not|never|without|avoid)\b",
    re.IGNORECASE,
)
REQUEST_NOUN_NEGATION_LOOKBACK = 24
# A triage tick can legitimately finish ``done`` with nothing to cite when it
# verified that no work exists. D3 accepts that only when the result says so
# explicitly *and* names the check that produced it, so a reviewer can re-run
# the same command (deviation run_179566903049887de4f, 2026-11-26).
NO_WORK_ASSERTION = re.compile(
    r"\b(?:no|zero|0)\s+(?:open\s+)?(?:work|prs?|pull requests?)\b|"
    r"\bno work (?:needed|required|found|pending|to do)\b|"
    r"\bnothing (?:to do|queued|open|actionable|pending)\b|"
    r"\bno (?:actionable|queued|pending) (?:work|items?|prs?)\b|"
    r"\bidle tick\b",
    re.IGNORECASE,
)
# Command forms only: bare "PR status"/"has-work" appear in ordinary prose and
# would let a narrative clear D3 without naming a re-runnable check. The
# read-only commands a triage/audit tick actually runs are included too, so an
# honest empty tick that cites ``agentsctl ls``/``status`` or ``gh pr view`` is
# not forced into a bad shape (human directive 2026-12-04: relax the protocol,
# keep the real check). The assertion is still required, so "no work" alone
# never clears D3.
NO_WORK_CHECK = re.compile(
    r"\bagentsctl\s+pr\s+(?:has-work|status)\b|"
    r"\bagentsctl\s+(?:ls|status|show|runs|inbox|metrics)\b|"
    r"\bpr\s+has-work\b|"
    r"\bgh\s+(?:pr\s+(?:list|view)|issue\s+list)\b|"
    r"\bgit\s+log\b",
    re.IGNORECASE,
)
# The scheduled ``sched_self_update`` tick is an idempotent no-op on an
# up-to-date checkout: it runs one command and reports its JSON. Its assertion
# forms are the command's own output (``changed=0``, ``update_available=false``,
# "no-op") and the check is that command -- paired here so ordinary "no-op"
# prose cannot clear D3 unless it also cites ``agentsctl update`` (deviation
# dev_1796616063880ee73d4, run_1796616024018c0ffee, 2026-12-07).
SELF_UPDATE_ASSERTION = re.compile(
    r"\bno[- ]op\b|"
    r"\bup[- ]to[- ]date\b|"
    r"\bchanged\s*[=:]\s*0\b|"
    r"\bupdate_available[\"']?\s*[:=]\s*(?:false|no)\b",
    re.IGNORECASE,
)
SELF_UPDATE_CHECK = re.compile(r"\bagentsctl\s+update\b", re.IGNORECASE)
# A decision recorded in shared memory is the deliverable of a review or
# resources tick: "No code, branch or PR was created; I only recorded the
# decision in shared memory under deviation.d3-applied-handoff-no-reason"
# (run_1795674353105869c0d, 2026-11-26). D3 must accept the memory key as
# citable evidence, from ``result.memories[].key`` or a ``note`` artifact
# description. Segments allow ``_`` because real keys carry run ids
# (``deviation.run_1795674353105869c0d.verdict``); a final segment that is all
# digits is a version (``v1.2.3``) or a bare number, not a key.
MEMORY_KEY = re.compile(
    r"\b[a-z][a-z0-9_-]*(?:\.[a-z0-9][a-z0-9_-]*)+\b"
)
MEMORY_KEY_SEGMENT_LETTER = re.compile(r"[a-z]", re.IGNORECASE)
# A ``note`` description only cites the run's own memory write when it says so:
# "decision in shared memory key org.roles.foo" or "recorded the verdict under
# deviation.x.verdict". Merely naming a key in passing does not count -- a
# report about ``pm.citation-form`` that discusses "the shared-memory citation
# convention" never recorded that key, and reading it as evidence suppressed
# D3 on the exact citation-only shape it exists to catch (#726, review of #718).
MEMORY_KEY_ASSERTION = re.compile(
    r"\b(?:shared[- ]memory\s+|memory\s+)?key\s+"
    r"([a-z][a-z0-9_-]*(?:\.[a-z0-9][a-z0-9_-]*)+)"
    r"|\b(?:recorded|stored|wrote|logged|saved|persisted)\b[^.;]{0,80}?"
    r"\b(?:under|in|as|to)\s+(?:the\s+)?(?:shared[- ]memory\s+)?"
    r"(?:key\s+)?([a-z][a-z0-9_-]*(?:\.[a-z0-9][a-z0-9_-]*)+)",
    re.IGNORECASE,
)
# A note may cite the key as the memory *location* without a write verb or the
# word "key": "decision in shared memory under org.roles.foo", "stored the
# verdict in shared memory: deviation.x.verdict". This frame is what makes the
# key the artifact's subject; a passing mention ("pm.citation-form -- pm
# recorded the shared-memory citation convention") has no such frame and stays
# a bare mention (ruling msg_1795677477685fa8054, 2026-11-26).
MEMORY_CITED = re.compile(
    r"\b(?:memor(?:y|ies)|shared[- ]memory)\b\s*:?\s+"
    r"(?:keys?|entr(?:y|ies)|facts?|rows?)?\s*"
    r"(?:under|at|as|in|is|:)?\s*"
    r"(" + MEMORY_KEY.pattern + r")",
    re.IGNORECASE,
)
# A request for one of these needs the code artifact itself: a recorded memory
# key must not clear a task whose ``refs.deliverable`` is "pr".
CODE_DELIVERABLE = re.compile(
    r"\b(?:pr|pull requests?|branch|commit|patch|diff|merge|screenshot)\b",
    re.IGNORECASE,
)
# File-ish suffixes that look like a key but are paths, not shared-memory keys.
MEMORY_KEY_SUFFIXES = frozenset(
    {"py", "md", "json", "txt", "yml", "yaml", "toml", "cfg", "ini", "lock",
     "log", "csv", "html", "js", "ts", "sh", "sql", "gz", "zip"}
)
UNBLOCK_HINT = re.compile(
    r"unblock|what i need|to proceed i need|requires? (access|credentials?|a grant|"
    r"permission)|blocked (on|by) |cannot run (?:it )?here|can'?t run (?:it )?here|"
    r"no (?:shell|write) (?:or (?:shell|write) )?(?:access|permission)|"
    r"(?:has|have) no shell or write permission|"
    r"hand(?:ing|ed|s)? (?:it|this|the [\w.-]+) to \w+|"
    r"blocked until |"
    r"until [^.;]{0,60}\b(?:fixed|available|loading|appears|restored|installed)\b|"
    r"(?:already )?(?:owns|has) the fix|"
    r"(?:owner|human) decision recorded",
    re.IGNORECASE,
)
PR_URL = re.compile(r"https?://github\.com/[\w.-]+/[\w.-]+/pull/\d+")
PR_URL_PARTS = re.compile(r"https?://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)")
# A summary that claims a green head, e.g. "PR green", "all checks passed".
PR_GREEN_CLAIM = re.compile(
    r"\b(?:pr|pull request|ci|checks?)\s+(?:is\s+|are\s+|now\s+|all\s+)?green\b"
    r"|\ball (?:checks|tests) (?:pass|passed|are green)\b"
    r"|\bchecks (?:are )?green\b",
    re.IGNORECASE,
)
# An artifact description that reports the cited PR closed or superseded, e.g.
# "CLOSED at 2026-11-30T00:40:39Z", "closed unmerged", "closed by pm",
# "never merged", "superseded", "supersession by merged PR #M", "Retired red
# public mirror PR". Retirement is the public-sync closure verb
# (public_sync.retire_pending closes the PR as "Retired by public-sync
# operator"), so it is closure wording rather than an open/merged claim. Only
# passive/noun forms, plus active "retire #N"/URL with the PR as its object:
# active-voice "supersedes #218" names the replacement, not the cited PR's
# closure.
PR_CLOSED_DECLARATION = re.compile(
    r"\bclosed\b|\bnever merged\b"
    r"|\bsuperseded\b|\bsupersess(?:ion|ions)\b"
    r"|\bretir(?:ed|ing|ement)\b"
    r"|\bretire\s+(?:#\d+\b|https?://github\.com/[\w.-]+/[\w.-]+/pull/\d+\b)",
    re.IGNORECASE,
)
# The narrower summary-side closure report: "closed at <ts>", "closed unmerged",
# "closing #N as superseded", "never merged", imperative "should close #N" /
# "close #N", supersession "superseded" / "supersession", and retirement
# "was retired through <sha>" / "retiring #N" / "retire #N", but not "closed
# the loop" / "close the loop" / "close a gap" / "retired the cap" (a closure
# needs a PR object, not an arbitrary one). Attributable to the nearest PR
# reference in the claim's own sentence.
PR_SUMMARY_CLOSED_DECLARATION = re.compile(
    r"\bnever merged\b"
    r"|\bclos(?:ed|ing)\b(?!\s+(?:the|a|an|its|our|this|that|these|those|out|off)\b)"
    r"|\b(?:should|must|please|will)\s+close\s+"
    r"(?:#\d+\b|https?://github\.com/[\w.-]+/[\w.-]+/pull/\d+\b)"
    r"|(?<!can )(?<!cannot )(?<!could )(?<!may )(?<!might )(?<!would )(?<!to )"
    r"\bclose\s+(?:#\d+\b|https?://github\.com/[\w.-]+/[\w.-]+/pull/\d+\b)"
    r"|\b(?:is|was|are|were)\s+(?:now\s+)?(?:[\w-]+\s+and\s+)?superseded\b"
    r"|\bsuperseded\b"
    r"|\bsupersess(?:ion|ions)\b"
    r"|\bretir(?:ed|ing|ement)\b(?!\s+(?:the|a|an|its|our|this|that|these|those|out|off)\b)"
    r"|\b(?:should|must|please|will)\s+retire\s+"
    r"(?:#\d+\b|https?://github\.com/[\w.-]+/[\w.-]+/pull/\d+\b)"
    r"|(?<!can )(?<!cannot )(?<!could )(?<!may )(?<!might )(?<!would )(?<!to )"
    r"\bretire\s+(?:#\d+\b|https?://github\.com/[\w.-]+/[\w.-]+/pull/\d+\b)",
    re.IGNORECASE,
)
# A positive claim that a PR is open or merged. Attributed to the nearest PR
# reference in the claim's own sentence, and read only when not negated
# ("never merged", "not merged"). "merged" must be a predicate of the PR's own
# state ("was merged", "is now MERGED at 055d8eab", "merged as 2a5c190", "Merged
# #20"), never a bare attributive or relative-clause token: "the merged note's
# line 788" and "who merged out of band" describe other objects and actors, and
# matching them re-fires D6 against a truthfully reported CLOSED PR (#1201,
# run_1796994074938928c3f).
PR_OPEN_MERGED_CLAIM = re.compile(
    r"\b(?:is|was|were|are|has|have|had|got|gets?|now|already|still|remains?)\s+"
    r"(?:(?:now|already|finally|fully|also|successfully|been)\s+)?"
    r"(?:[\w]+-)?merged\b"
    r"|(?<!who\s)\b(?:[\w]+-)?merged\s+(?:as|at|into|by|via|to)\b"
    r"|(?<!who\s)\b(?:[\w]+-)?merged\s+#\d+"
    r"|\bready[- ]to[- ]merge\b|\bready for merge\b"
    r"|\b(?:is|now|already|still|remains?)\s+open\b"
    r"|\bopen and ready\b",
    re.IGNORECASE,
)
PR_CLAIM_NEGATION = re.compile(
    r"\b(?:not|never|nor|no longer|wasn't|isn't)\b(?:\s+\w+){0,2}\s+$",
    re.IGNORECASE,
)
PR_NUMBER_REF = re.compile(r"#(\d+)\b")
# A run of terminators (an ellipsis too) ends a sentence when whitespace or the
# end of the text follows it. Attribution never crosses one.
PR_SENTENCE_BOUNDARY = re.compile(r"[.!?]+(?=\s|$)")
PR_FAILURE_CONCLUSIONS = frozenset({"FAILURE", "ERROR"})
PR_PENDING_CONCLUSIONS = frozenset({"PENDING"})
PR_VIEW_TIMEOUT = 20
MESSAGE_ID = re.compile(r"\bmsg_[0-9a-f]{8,}\b")
# A citation may name a whole message id rather than a mail path (SI-128).
MESSAGE_ID_CITATION = re.compile(r"msg_[0-9A-Za-z]{6,}")
# Branch citation shape; a full URL is never a branch name.
BRANCH_CITATION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
MEMORY_KEY_CITATION = re.compile(r"^[A-Za-z0-9][\w.-]*\.[\w.-]+$")
CASE_REF = re.compile(r"\b(?:run_|dev_)[0-9A-Za-z_]{6,}\b")
# States a read-back must show before a note artifact counts as a mutation.
MUTATED_STATES = frozenset({"cancelled"})
COMMIT_URL = re.compile(r"https?://github\.com/([\w.-]+/[\w.-]+)/commit/([0-9a-f]{7,40})")
COMMIT_SHA = re.compile(r"^[0-9a-f]{7,40}$")
REPO_REF = re.compile(r"^[\w.-]+/[\w.-]+$")
GITHUB_REMOTE = re.compile(
    r"github\.com[/:]([\w.-]+/[\w.-]+?)(?:\.git)?/?$", re.IGNORECASE
)
# Boxes a delivered envelope can occupy under ``runtime/mail/<agent>/``.
MAIL_BOXES = ("inbox", "processed", "dead", "claimed")
MAIL_MESSAGE_FILE = re.compile(r"(msg_[0-9A-Za-z]+)\.json")

# The 2026-11-26 triage case the human classified as an incident. Opened once by
# the sweep, idempotently, so the policy also covers the run that predates it.
RETROACTIVE_CASES: tuple[dict[str, str], ...] = (
    {
        "run": "run_1795657696643cc7ccb",
        "message": "msg_1795658670010e0dba6",
        "agent": "triage",
        "declared_status": "done",
        "trigger": "D1",
        "expected": "a triage task enqueues the planned waves in next_actions",
        "observed": "done with next_actions: [] -- the planned work was enqueued nowhere",
        "evidence": "human directive msg_1795658670010e0dba6 (2026-11-26) classified this as an incident",
        "suspected_class": "agent",
    },
)


@dataclass
class Finding:
    """One contract mismatch, in the vocabulary of the inbox item body."""

    trigger: str
    expected: str
    observed: str
    evidence: str = ""
    suspected_class: str = "agent"

    def as_dict(self) -> dict[str, str]:
        return {
            "trigger": self.trigger,
            "expected": self.expected,
            "observed": self.observed,
            "evidence": self.evidence,
            "suspected_class": self.suspected_class,
        }


SCHEMA = """
CREATE TABLE IF NOT EXISTS deviations (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    message_id TEXT NOT NULL,
    agent TEXT NOT NULL,
    declared_status TEXT NOT NULL,
    trigger TEXT NOT NULL,
    expected TEXT NOT NULL DEFAULT '',
    observed TEXT NOT NULL DEFAULT '',
    evidence TEXT NOT NULL DEFAULT '',
    suspected_class TEXT NOT NULL DEFAULT 'agent',
    item_id TEXT,
    state TEXT NOT NULL DEFAULT 'open',
    verdict TEXT,
    ticks INTEGER NOT NULL DEFAULT 0,
    escalated_at TEXT,
    urgent_at TEXT,
    idle_ticks INTEGER NOT NULL DEFAULT 0,
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(run_id, trigger)
)
"""


# Columns added after the original table shipped; CREATE TABLE IF NOT EXISTS
# never rewrites an existing database, so they are added in place.
_ADDED_COLUMNS = (
    ("urgent_at", "TEXT"),
    ("idle_ticks", "INTEGER NOT NULL DEFAULT 0"),
    ("note", "TEXT NOT NULL DEFAULT ''"),
)


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(SCHEMA)
    present = {row[1] for row in conn.execute("PRAGMA table_info(deviations)")}
    for name, ddl in _ADDED_COLUMNS:
        if name not in present:
            conn.execute(f"ALTER TABLE deviations ADD COLUMN {name} {ddl}")


def _now() -> str:
    return db.iso()


def _get(message: Any, key: str, default: Any = None) -> Any:
    try:
        value = message[key]
    except (KeyError, IndexError, TypeError):
        return default
    return default if value is None else value


def _refs(message: Any) -> dict:
    raw = _get(message, "refs_json")
    if isinstance(raw, dict):
        return raw
    return db.loads(raw, {}) or {}


# A worker-dispatched deviation re-verify carries no ``refs.deviation`` marker
# (the supervisor stamps that on its own items), but it names the deviated run
# or replies inside the deviation thread. These patterns pick identifiers out
# of prose; a match exempts the review-trigger guard only when it resolves to
# an *open* ledger row, so a stale or routine mention changes nothing.
_DEVIATION_RUN = re.compile(r"\brun_[0-9a-z]{8,}\b", re.IGNORECASE)
_DEVIATION_CASE = re.compile(r"\bdev_[0-9a-z]{8,}\b", re.IGNORECASE)
_GATED_ON_PR = re.compile(r"\bgated?\s+on\s+pr:", re.IGNORECASE)


def _open_case(conn: sqlite3.Connection, column: str, value: Any) -> bool:
    """Whether ``value`` names an OPEN deviation case in ``column``."""
    if column not in {"id", "run_id", "item_id", "message_id"}:
        return False
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        row = conn.execute(
            f"SELECT 1 FROM deviations WHERE state = ? AND {column} = ? LIMIT 1",
            (OPEN_STATE, value.strip()),
        ).fetchone()
    except sqlite3.OperationalError:
        # A home that never opened the ledger has no deviation dispatches.
        return False
    return row is not None


def _refs_resolve_open_case(conn: sqlite3.Connection, refs: Any) -> bool:
    """True when any deviation identifier in ``refs`` is an open case."""
    if not isinstance(refs, Mapping):
        return False
    for key in ("run", "deviation_run", "run_id"):
        if _open_case(conn, "run_id", refs.get(key)):
            return True
    for key in ("deviation_id", "deviation"):
        if _open_case(conn, "id", refs.get(key)):
            return True
    for key in ("root_message", "message", "message_id"):
        value = refs.get(key)
        if _open_case(conn, "item_id", value) or _open_case(conn, "message_id", value):
            return True
    return False


def open_case_for_thread(
    conn: sqlite3.Connection,
    refs: Any = None,
    reply_to: str | None = None,
    *,
    depth: int = 12,
) -> bool:
    """True when ``refs`` or the reply chain reaches an OPEN deviation case.

    A worker's re-verify is usually a reply to the reviewer's report from the
    deviation thread, whose ``root_message`` is the supervisor's deviation
    item. Walk ``reply_to`` upward and check each row's identifiers against the
    open ledger rows.
    """
    if _refs_resolve_open_case(conn, refs):
        return True
    seen: set[str] = set()
    pending: list[str] = []

    def push(value: Any) -> None:
        if isinstance(value, str):
            value = value.strip()
            if value and value not in seen and value not in pending:
                pending.append(value)

    push(reply_to)
    if isinstance(refs, Mapping):
        for key in ("root_message", "message", "message_id"):
            push(refs.get(key))
    steps = 0
    while pending and steps < depth:
        current = pending.pop(0)
        seen.add(current)
        steps += 1
        try:
            row = conn.execute(
                "SELECT id, refs_json, reply_to FROM messages WHERE id = ?",
                (current,),
            ).fetchone()
        except sqlite3.OperationalError:
            return False
        if row is None:
            continue
        if _open_case(conn, "item_id", row["id"]) or _open_case(
            conn, "message_id", row["id"]
        ):
            return True
        row_refs = _refs(row)
        if _refs_resolve_open_case(conn, row_refs):
            return True
        push(row["reply_to"])
        push(row_refs.get("root_message"))
    return False


def _has_pr_gate(refs: Any, text: str) -> bool:
    """True when the dispatch declares a ``pr:`` gate, by refs or in prose."""
    if isinstance(refs, Mapping):
        deps = refs.get("depends_on")
        if isinstance(deps, str):
            deps = [deps]
        if isinstance(deps, (list, tuple)) and any(
            str(dep).strip().lower().startswith("pr:") for dep in deps
        ):
            return True
    return bool(_GATED_ON_PR.search(text or ""))


def review_exempt_for_open_deviation(
    conn: sqlite3.Connection,
    refs: Any = None,
    reply_to: str | None = None,
    subject: str | None = "",
    body: str | None = "",
) -> bool:
    """True when a worker's review dispatch is a deviation re-verify.

    The supervisor's deviation items pass the review-trigger guard through
    ``refs.deviation``; a worker dispatching the follow-up re-verify has no
    such marker. Exempt that dispatch only when the reply thread or the run id
    it cites resolves to an OPEN ledger row, and it gates on the fix PR. A
    routine PR review cites neither and is still refused.
    """
    if open_case_for_thread(conn, refs, reply_to):
        return True
    text = f"{subject or ''}\n{body or ''}"
    if not _has_pr_gate(refs, text):
        return False
    for pattern, column in (
        (_DEVIATION_RUN, "run_id"),
        (_DEVIATION_CASE, "id"),
    ):
        for match in pattern.finditer(text):
            if _open_case(conn, column, match.group(0)):
                return True
    return False


# --------------------------------------------------------------------------
# evaluation


def is_delegating(agent) -> bool:
    """True when the agent's contract promises follow-up delegations."""
    if getattr(agent, "delegates", False):
        return True
    return "decompos" in str(getattr(agent, "role", "") or "").lower()


def explicit_delegation(message: Any) -> bool:
    """True when the sender's refs demand a delegation.

    ``refs.expects_delegation: true`` or ``refs.delegate: "required"`` is an
    instruction, not a hint, so D1 keeps it even when the result cites
    completion evidence (#779).
    """
    refs = _refs(message)
    return refs.get("expects_delegation") is True or refs.get("delegate") == "required"


def expects_delegation(message: Any, agent=None) -> bool:
    """True when the inbound contract expects the run to enqueue work.

    Explicit refs win both ways: the sender either opted in
    (``refs.expects_delegation: true``) or opted out
    (``refs.expects_delegation: false``) for this message. A delegating agent
    contract only counts for a ``task``/``project``/``steer``: a
    ``report``/``info``/``question``/``ack`` answers or closes work, so it never
    expects a follow-up delegation (deviation run_17957117237649de91c). With no
    agent supplied, a ``task``/``steer`` tied to a project dispatches its work
    rather than doing it in place.

    Everything but the explicit refs is only an *implicit* hint: D1 pairs it
    with the completion-evidence gate, so a run that did the work in place is
    conforming (``org/WORKFLOWS.md``, #779). Supervisor control-plane envelopes
    (deviation reviews) opt out explicitly so a verdict-shaped answer does not
    read as dropped project work (dev_1795712568005c67fb8).
    """
    refs = _refs(message)
    if refs.get("expects_delegation") is False:
        return False
    if explicit_delegation(message):
        return True
    kind = str(_get(message, "type", "")).strip().lower()
    if agent is not None:
        # An explicit contract wins both ways. A project-scoped task is only a
        # delegation hint when the recipient might dispatch; for an agent whose
        # contract says it does not delegate (``agent_delegates=False``) the hint
        # is wrong and D1 must not fire (dev_1795712126322fe04fa, 2026-11-26).
        # The type gate comes first so a delegating agent's report/info/ack does
        # not read as an assignment (run_17957117237649de91c, 2026-11-26).
        if kind not in DELEGATION_TYPES:
            return False
        return is_delegating(agent)
    if kind not in {"task", "steer"}:
        return False
    return bool(refs.get("project") or _get(message, "project"))


def _closed_deviation_verdict(conn, result: Any) -> str | None:
    """Return the case id when the result closes a deviation with a verdict.

    A deviation review's deliverable is the adjudication itself, so
    ``next_actions: []`` on a no-defect verdict is conforming. Replay the case
    ids cited in the summary against the ``deviations`` table and accept only a
    closed row carrying a verdict (dev_1795712126322fe04fa, 2026-11-26).
    """
    if conn is None:
        return None
    summary = str(getattr(result, "summary", "") or "")
    for identifier in dict.fromkeys(CASE_REF.findall(summary)):
        try:
            row = conn.execute(
                "SELECT state, verdict FROM deviations WHERE run_id = ? OR id = ?"
                " OR message_id = ?",
                (identifier, identifier, identifier),
            ).fetchone()
        except sqlite3.Error:
            return None
        if row is None:
            continue
        state = str(row[0] or "").strip().lower()
        if state and state != OPEN_STATE and str(row[1] or "").strip():
            return identifier
    return None


def _artifact_urls(result: Any) -> list[str]:
    urls: list[str] = []
    for artifact in getattr(result, "artifacts", None) or []:
        if not isinstance(artifact, Mapping):
            continue
        for key in ("url", "path", "branch"):
            value = artifact.get(key)
            if isinstance(value, str) and value.strip():
                urls.append(value.strip())
    return urls


def _verified_state_mutation(conn, result: Any) -> str | None:
    """Return the identifier when the summary names a verified state mutation.

    A dismissal-shaped run's only deliverable is ``agentsctl dismiss``: its
    artifacts are ``note`` entries with no ``url``. Instead of trusting the
    note, replay the ``agentsctl show`` read-back against the runtime DB and
    accept the identifier only when the message is ``cancelled`` with a recorded
    reason (deviation run_1795666833330cb81d8, 2026-11-26).
    """
    if conn is None:
        return None
    summary = str(getattr(result, "summary", "") or "")
    for identifier in dict.fromkeys(MESSAGE_ID.findall(summary)):
        try:
            row = conn.execute(
                "SELECT state, cancel_detail, cancel_reason FROM messages WHERE id = ?",
                (identifier,),
            ).fetchone()
        except sqlite3.Error:
            return None
        if row is None:
            continue
        state = str(row[0] or "").strip().lower()
        # cancel_detail is the structured record; cancel_reason is the plain
        # text fallback the dismiss path always writes (db.py:249-252).
        detail = " ".join(
            str(value or "").strip() for value in (row[1], row[2])
        ).strip()
        if state in MUTATED_STATES and detail:
            return identifier
    return None


OPEN_MESSAGE_STATES = frozenset({"queued", "pending", "claimed", "running", "paused"})


def _cited_open_message(conn, result: Any) -> str | None:
    """Return the open in-flight message a blocked summary cites.

    A stop can name its unblock by pointing at the message that already carries
    the work ("ops already owns the fix from msg_..."): enqueuing a duplicate
    handoff would be wrong, but the wait is still named. Only a message whose
    state is still open counts; citing a closed or cancelled message names
    nothing to wait for. Without a DB handle the citation is accepted as-is.
    """
    summary = str(getattr(result, "summary", "") or "")
    for identifier in dict.fromkeys(MESSAGE_ID.findall(summary)):
        if conn is None:
            return identifier
        try:
            row = conn.execute(
                "SELECT state FROM messages WHERE id = ?", (identifier,)
            ).fetchone()
        except sqlite3.Error:
            return None
        if row is not None and str(row[0] or "").strip().lower() in OPEN_MESSAGE_STATES:
            return identifier
    return None


def _deliverable_requested(message: Any) -> bool:
    """True when the inbound message is allowed to ask for a deliverable.

    Only a ``task``/``project``/``steer`` can; a ``report``/``info``/
    ``question``/``ack`` never does, however many PRs it names (deviation
    run_1795666607758abc9dd, 2026-11-26). A verdict/context reply (``reply_to``
    set) to an already-closed case stays in that class: it answers, it does not
    produce (run_1795670321593a7172b, 2026-11-26).
    """
    return str(_get(message, "type", "")).strip().lower() in DELIVERABLE_TYPES


def _deliverable_request_match(text: str) -> re.Match[str] | None:
    """Return the first request whose verb and noun are not negated.

    ``never push, merge or reset`` and ``Do not open PRs`` are prohibitions in a
    read-only tick's body, not assignments; counting them opened D3 on every
    up-to-date self-update run (deviation dev_1796616063880ee73d4). A
    prohibition between the verb and its noun reads the same way:
    ``Fix in the shared checkout (no commit, no branch)`` asks for no commit.
    """
    for match in DELIVERABLE_REQUEST.finditer(text):
        prefix = text[max(0, match.start() - REQUEST_NEGATION_LOOKBACK) : match.start()]
        if REQUEST_NEGATION.search(prefix):
            continue
        matched = text[match.start() : match.end()]
        hints = list(DELIVERABLE_HINT.finditer(matched))
        if hints:
            noun_start = match.start() + hints[-1].start()
            noun_prefix = text[
                max(match.start(), noun_start - REQUEST_NOUN_NEGATION_LOOKBACK) : noun_start
            ]
            if REQUEST_NOUN_NEGATION.search(noun_prefix):
                continue
        return match
    return None


def _names_deliverable(message: Any, result: Any) -> bool:
    """True when the message asks this run to produce a deliverable.

    The hint is scoped to the message: a run's own summary routinely names a
    foreign PR or report as context, and matching there turned state mutations,
    dismissals, verifications and acknowledgements into D3 false positives
    (deviation run_1795666833330cb81d8). The summary is only consulted when the
    message says nothing about a deliverable at all, and then only for an
    explicit request.
    """
    refs = _refs(message)
    if refs.get("deliverable"):
        return True
    if not _deliverable_requested(message):
        return False
    subject = str(_get(message, "subject") or "")
    text = " ".join((subject, str(_get(message, "body") or ""), str(refs.get("deliverable") or "")))
    if _deliverable_request_match(text):
        return True
    # The subject is the assignment, so a bare hint there still counts; the body
    # is mostly context, quotes and acceptance commands ("PR #678 already
    # landed", "do not retry the resource report") and needs the request form.
    if DELIVERABLE_HINT.search(subject):
        return True
    if DELIVERABLE_HINT.search(text):
        return False
    return bool(_deliverable_request_match(str(getattr(result, "summary", "") or "")))


def _artifact_evidence(result: Any) -> str:
    """Describe the artifacts the result actually carried, never a fixed string."""
    raw = list(getattr(result, "artifacts", None) or [])
    if not raw:
        return "artifacts: []"
    keys = sorted(
        {
            str(key)
            for artifact in raw
            if isinstance(artifact, Mapping)
            for key in artifact.keys()
        }
    )
    detail = f" ({', '.join(keys)})" if keys else ""
    noun = "artifact" if len(raw) == 1 else "artifacts"
    return f"{len(raw)} {noun}{detail}, none with a non-empty url, path or branch"


def _has_actions(result: Any) -> bool:
    return bool(getattr(result, "next_actions", None))


def _named_handoff(
    result: Any, known_agents: Iterable[str] | None = None
) -> list[str]:
    """Return the recipients of the actions a run actually enqueued.

    D4 asks a stop to name its unblocking action. A run that names a specific
    owner in ``next_actions`` did exactly that, even when the summary prose does
    not use the word "unblock" (deviation run_1795790152380f68b3a). The
    supervisor drops actions without a recipient, so those do not count.

    ``known_agents`` is the configured roster (``org.agents``). The supervisor
    also drops actions addressed to an unregistered recipient
    (``runner._enqueue_actions``), so a typo'd ``to`` must not count as a named
    unblock either: that would silence D4 without enqueuing real work.
    """
    known = {str(name) for name in known_agents} if known_agents is not None else None
    recipients: list[str] = []
    for item in getattr(result, "next_actions", None) or []:
        if not isinstance(item, Mapping):
            continue
        recipient = str(item.get("to") or "").strip()
        if recipient and (known is None or recipient in known):
            recipients.append(recipient)
    return recipients


def _memory_evidence(result: Any) -> list[str]:
    """Return the shared-memory keys a result cites as its deliverable.

    A review, resources or triage run can legitimately finish ``done`` with no
    file, branch or PR: the decision it wrote to shared memory *is* the
    artifact (run_1795674353105869c0d, 2026-11-26). Keys come from
    ``result.memories[].key`` -- the run recorded those -- and from ``note``
    artifact descriptions that assert the run stored a key there ("decision in
    shared memory key org.roles.foo", "recorded the verdict under
    deviation.x.verdict") or cite the key as the memory location ("decision in
    shared memory under org.roles.foo"). A bare key mention is the note's topic,
    not a memory write (#726).
    """
    keys: list[str] = []
    for item in getattr(result, "memories", None) or []:
        if not isinstance(item, Mapping):
            continue
        key = str(item.get("key") or "").strip()
        if key and key not in keys:
            keys.append(key)
    for artifact in getattr(result, "artifacts", None) or []:
        if not isinstance(artifact, Mapping):
            continue
        if str(artifact.get("type") or "").strip().lower() != "note":
            continue
        description = str(artifact.get("description") or "")
        cited = [
            next((group for group in match.groups() if group), "")
            for match in MEMORY_KEY_ASSERTION.finditer(description)
        ]
        cited.extend(MEMORY_CITED.findall(description))
        for key in cited:
            if not _memory_key_shaped(key):
                continue
            if key not in keys:
                keys.append(key)
    return keys


def _memory_key_shaped(key: str) -> bool:
    """True when ``key`` is a dotted memory key, not a version or a path."""
    if not key or not MEMORY_KEY.fullmatch(key):
        return False
    final = key.rsplit(".", 1)[-1]
    if final.lower() in MEMORY_KEY_SUFFIXES:
        return False
    return bool(MEMORY_KEY_SEGMENT_LETTER.search(final))


def _code_deliverable_requested(message: Any) -> bool:
    """True when ``refs.deliverable`` asks for a code artifact, not a decision.

    A memory key is the deliverable of a review, resources or triage decision
    tick, but it is no substitute for a requested PR, branch, commit or patch
    (review of #718, 2026-11-26). Only the explicit ``refs.deliverable`` opt-in
    is read: inferring from subject/body nouns would re-open the D3 false
    positives this PR set out to fix, so body context stays permissive.
    """
    declared = str(_refs(message).get("deliverable") or "").strip()
    return bool(declared and CODE_DELIVERABLE.search(declared))


def _memory_evidence_note(result: Any) -> str:
    keys = _memory_evidence(result)
    return f"cites memory keys: {', '.join(keys)}" if keys else "cites no memory key"


def _no_work_evidence(result: Any) -> str | None:
    """Return the cited check when a done result declares a verified empty tick.

    A no-work triage tick has no artifact to cite, so the assertion itself is the
    evidence -- but only when it names how it was verified (``agentsctl pr
    status``, ``agentsctl pr has-work``/``pr has-work``, ``gh pr list``) and the
    reviewer can re-run that check. A bare "no work" is not evidence, and prose
    like "checked PR status" names no command.

    A result that cites a shared-memory key did work: recording a decision is
    not a no-work declaration, so the memory citation is its evidence and this
    path stays silent (deviation run_1795674353105869c0d).
    """
    if _memory_evidence(result):
        return None
    texts = [str(getattr(result, "summary", "") or "")]
    for artifact in getattr(result, "artifacts", None) or []:
        if not isinstance(artifact, Mapping):
            continue
        texts.extend(
            str(artifact.get(key) or "") for key in ("description", "title", "url")
        )
    text = " ".join(part for part in texts if part)
    assertion = NO_WORK_ASSERTION.search(text)
    check = NO_WORK_CHECK.search(text)
    if assertion and check:
        return f"'{assertion.group(0)}' checked via '{check.group(0)}'"
    assertion = SELF_UPDATE_ASSERTION.search(text)
    check = SELF_UPDATE_CHECK.search(text)
    if assertion and check:
        return f"'{assertion.group(0)}' checked via '{check.group(0)}'"
    return None


def _completion_evidence(conn, result: Any) -> list[str]:
    """Return the accepted completion evidence a ``done`` result carries.

    D1 is about dropped work, not about a close-out that did the work in place.
    A run that produced an artifact, verified a state mutation, cited a memory
    key or declared a checked no-work tick completed its contract even without
    ``next_actions``, so the implicit delegating hint is satisfied
    (``org/WORKFLOWS.md``, #779). An applied mid-run handoff is separate audit
    evidence (``_applied_handoff``), and explicit refs stay authoritative.
    """
    evidence: list[str] = []
    if _artifact_urls(result):
        evidence.append("artifact")
    mutation = _verified_state_mutation(conn, result)
    if mutation:
        evidence.append(f"verified state mutation {mutation}")
    keys = _memory_evidence(result)
    if keys:
        evidence.append(f"memory key {', '.join(keys)}")
    no_work = _no_work_evidence(result)
    if no_work:
        evidence.append(f"checked no-work assertion {no_work}")
    return evidence


def _applied_handoff(conn, run_id: str, message_id: str) -> bool:
    """True when this run already handed work off and the supervisor enqueued it.

    A dispatch-only run legitimately finishes ``done`` with nothing but a
    ``note`` artifact: its deliverable is the earlier ``handoff`` write, not a
    file or PR. The runner audits each applied handoff as ``run.handoff`` with
    the created action ids, so that row is the evidence D3 must accept.
    """
    try:
        rows = conn.execute(
            "SELECT detail_json FROM audit WHERE action = ? AND target = ? ORDER BY rowid DESC LIMIT 20",
            ("run.handoff", message_id),
        ).fetchall()
    except sqlite3.Error:
        return False
    for (detail_json,) in rows:
        try:
            detail = json.loads(detail_json or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(detail, Mapping):
            continue
        if str(detail.get("run") or "") != run_id:
            continue
        if detail.get("actions"):
            return True
    return False


_FETCH_ATTEMPTS: set[str] = set()


def _git_root(repo: Path | None = None) -> Path | None:
    """Return the work-tree root for ``repo``, or ``None`` when it is no repo."""
    try:
        completed = subprocess.run(
            ["git", "-C", str(repo or Path.cwd()), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    root = str(completed.stdout or "").strip() if completed.returncode == 0 else ""
    return Path(root) if root else None


def _commit_exists(sha: str, repo: Path | None = None) -> bool | None:
    """Local fast path: is ``sha`` a commit object in ``repo`` (cwd by default)?

    ``None`` means unverifiable -- ``repo`` is not a git repository, git is
    missing or it timed out. ``git cat-file`` exits 128 both for a bad object and
    for a non-repository, so the repo check comes first: a non-repo cwd must
    never become evidence that a commit is missing (run_1795675995282b88949).

    ``False`` only proves the object is absent from *this* checkout, so callers
    fetch and confirm against the remote before reporting it missing.
    """
    root = _git_root(repo)
    if root is None:
        return None
    try:
        completed = subprocess.run(
            ["git", "-C", str(root), "cat-file", "-e", f"{sha}^{{commit}}"],
            capture_output=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode == 0:
        return True
    return False if completed.returncode in (1, 128) else None


def _commit_resolves(
    sha: str,
    slug: str | None,
    repo: Path,
    commit_checker=None,
) -> bool | None:
    """Whether ``sha`` resolves as a commit locally, after a fetch, or on GitHub.

    Shared by commit-URL citations and the SHA-shaped ``type: branch`` fallback:
    ``None`` means unverifiable and must never be read as a miss.
    """
    exists = _commit_exists(sha, repo)
    if exists is False:
        _fetch_main_once(repo)
        exists = _commit_exists(sha, repo)
    if exists is True:
        return True
    if not slug:
        return exists
    verifier = commit_checker or _remote_commit_exists
    return verifier(slug, sha)


def _fetch_main_once(repo: Path | None = None) -> None:
    """Fetch ``origin``'s ``main`` once per process so a fresh merge is visible.

    The shared checkout only advances when someone fetches or pulls, so a commit
    merged minutes ago was invisible to the local object store and got reported
    missing (run_1795675995282b88949: commit absent locally, ancestor of
    ``origin/main`` on GitHub). Best effort -- a failed fetch leaves the
    citation unverified, which the caller treats as unknown, not missing.
    """
    root = _git_root(repo)
    if root is None:
        return
    key = str(root.resolve())
    if key in _FETCH_ATTEMPTS:
        return
    _FETCH_ATTEMPTS.add(key)
    try:
        listed = subprocess.run(
            ["git", "-C", str(root), "remote"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        names = str(listed.stdout or "").split() if listed.returncode == 0 else []
    except (OSError, subprocess.SubprocessError):
        return
    remote = "origin" if "origin" in names else (names[0] if names else "")
    if not remote:
        return
    try:
        subprocess.run(
            ["git", "-C", str(root), "fetch", "--quiet", remote, "main"],
            capture_output=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return


def _gh_repo_readable(slug: str) -> bool:
    """True when the current ``gh`` credentials can read ``slug``.

    GitHub answers 404 on a private repo both for a missing object and for a
    caller who is anonymous or not entitled to the repo. An empty/expired token
    makes ``gh`` run anonymously, so a 404 on an existing PR or commit is
    ambiguous, not a miss (D5 false-positive storm, 2026-12-24). Probing the
    repo itself proves the caller can see it; any other outcome stays unknown.
    """
    if not REPO_REF.fullmatch(slug):
        return False
    try:
        probe = subprocess.run(
            ["gh", "api", f"repos/{slug}", "--jq", ".full_name"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return probe.returncode == 0 and bool(str(probe.stdout or "").strip())


def _remote_commit_exists(slug: str, sha: str) -> bool | None:
    """Ask GitHub whether ``slug`` (owner/repo) has ``sha``; ``None`` when unknown.

    The local object store lags the remote and is the wrong repo for a
    cross-repo citation, so a squash-merge made after the last fetch looked
    missing (deviation run_1795673050176977f66). Only an authenticated caller's
    404 is a miss; transport, auth, unentitled and rate-limit failures stay
    unknown so an unverifiable citation is never reported as missing.
    """
    try:
        completed = subprocess.run(
            ["gh", "api", f"repos/{slug}/commits/{sha}", "--jq", ".sha"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        detail = str(completed.stderr or "").lower()
        if (
            ("404" in detail or "not found" in detail or "no commit found" in detail)
            and _gh_repo_readable(slug)
        ):
            return False
        return None
    return True if str(completed.stdout or "").strip() else None


def _origin_main_has(path: Path, repo: Path) -> bool:
    """True when ``path`` is tracked on ``origin/main`` but absent from disk.

    The org checkout only advances when someone pulls it, so a run can cite a
    file that is correctly merged to ``origin/main`` yet still missing from the
    working tree. Resolving the citation against ``origin/main`` first keeps that
    timing gap from being reported as a missing output (D5).
    """
    try:
        top = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if top.returncode != 0:
            return False
        root = Path(top.stdout.strip()).resolve()
        rel = path.resolve().relative_to(root)
        listed = subprocess.run(
            ["git", "-C", str(root), "ls-tree", "--name-only", "origin/main", "--", str(rel)],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    return listed.returncode == 0 and bool(listed.stdout.strip())


def _worktree_citation_hint(path: Path, repo: Path) -> Path | None:
    """Name a same-relative-path copy under an agent worktree, if one exists.

    A file added by an unmerged PR resolves only from the PR head or the private
    worktree that built it, so citing the org-root path alone is still a D5 miss.
    Naming a copy that does exist tells the agent what to re-cite instead, without
    accepting the citation: worktrees are removable and are not durable.
    """
    try:
        rel = path.resolve().relative_to(Path(repo).resolve())
    except (OSError, ValueError):
        return None
    if not rel.parts:
        return None
    bases = list(Path(repo).glob("agents/*/worktrees/*"))
    bases.extend(Path(repo).glob("agents.worktrees/*"))
    for base in sorted(bases):
        candidate = base / rel
        if candidate.is_file():
            return candidate
    return None


def _memory_key_citation(path: Path, repo: Path, conn=None) -> bool:
    """True when ``path`` names an existing memory key rather than a real file.

    Memory is DB/append-only ``facts.md`` backed, so ``shared/memory/<key>`` and
    ``agents/<agent>/memory/<key>`` never exist as files even though the key
    resolves. Only those two shapes count, and the key must be in the store, so a
    bogus key still reports as missing.
    """
    try:
        parts = path.resolve().relative_to(Path(repo).resolve()).parts
    except (OSError, ValueError):
        return False
    if len(parts) == 3 and parts[0] == "shared" and parts[1] == "memory":
        scope, owner, key = "shared", "shared", parts[2]
    elif len(parts) == 4 and parts[0] == "agents" and parts[2] == "memory":
        scope, owner, key = "agent", parts[1], parts[3]
    else:
        return False
    closed = False
    try:
        if conn is None:
            db_file = Path(repo).resolve() / "runtime" / "db" / "agents.sqlite"
            if not db_file.is_file():
                return False
            conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True)
            closed = True
        return (
            conn.execute(
                "SELECT 1 FROM memories WHERE scope=? AND agent=? AND key=?",
                (scope, owner, key),
            ).fetchone()
            is not None
        )
    except sqlite3.Error:
        return False
    finally:
        if closed:
            conn.close()


def _outbox_id_citation(out_id: str, repo: Path, conn=None) -> bool | None:
    """True when ``out_id`` names an outbox row; None when it cannot be checked.

    Outbox emails are cited by their ``out_<ts>`` row id in
    ``runtime/db/agents.sqlite``, never by a directory under ``runtime/out``, so a
    correct citation does not resolve on disk. Any row status counts. A missing DB
    or table stays unknown and is never reported as missing, matching the commit
    checker's "unverifiable is not missing" rule.
    """
    closed = False
    try:
        if conn is None:
            db_file = Path(repo).resolve() / "runtime" / "db" / "agents.sqlite"
            if not db_file.is_file():
                return None
            conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True)
            closed = True
        return (
            conn.execute("SELECT 1 FROM outbox WHERE id=?", (out_id,)).fetchone()
            is not None
        )
    except sqlite3.Error:
        return None
    finally:
        if closed:
            conn.close()


def _mail_state_citation(path: Path, repo: Path, conn=None) -> bool | None:
    """True when ``path`` names a real message that moved between mail boxes.

    A delivered envelope is cited as ``runtime/mail/<agent>/<box>/<msg_id>.json``,
    but the file moves from ``inbox`` to ``processed`` (or ``dead``) as the
    recipient claims and finishes the message, so the literal inbox path stops
    resolving while the message is real (deviation run_17966185416258e6ca0).
    Resolve the same file name in any state dir for that agent, else the
    ``messages`` row, whose recipient must be the agent named in the path so a
    different agent's path still reports missing. ``None`` means the DB could
    not be read: unknown, never reported as missing. A path outside
    ``runtime/mail`` is not this citation and returns False.
    """
    try:
        parts = path.resolve().relative_to(Path(repo).resolve()).parts
    except (OSError, ValueError):
        return False
    if (
        len(parts) != 5
        or parts[0] != "runtime"
        or parts[1] != "mail"
        or parts[3] not in MAIL_BOXES
    ):
        return False
    match = MAIL_MESSAGE_FILE.fullmatch(parts[4])
    if match is None:
        return False
    agent, message_id = parts[2], match.group(1)
    mail_root = Path(repo).resolve() / "runtime" / "mail" / agent
    if any((mail_root / box / parts[4]).is_file() for box in MAIL_BOXES):
        return True
    closed = False
    try:
        if conn is None:
            db_file = Path(repo).resolve() / "runtime" / "db" / "agents.sqlite"
            if not db_file.is_file():
                return None
            conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True)
            closed = True
        row = conn.execute(
            "SELECT recipient FROM messages WHERE id=?", (message_id,)
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        if closed:
            conn.close()
    return row is not None and str(row[0]) == agent


def _message_id_citation(message_id: str, repo: Path, conn=None) -> bool | None:
    """True when a bare ``msg_`` citation names a real message.

    A message is cited by id in summaries, notes and artifacts, and a fixed run
    can replay it after the row moved or the spool archive is gone. Resolve the
    id against the mail spool first (any box for any agent) and then the
    ``messages`` table, which keeps a finished message citable in every state.
    ``None`` means neither store could be read: unknown, never missing.
    """
    mail_root = Path(repo).resolve() / "runtime" / "mail"
    if mail_root.is_dir():
        for path in mail_root.glob(f"*/*/{message_id}.json"):
            if path.is_file():
                return True
    closed = False
    try:
        if conn is None:
            db_file = Path(repo).resolve() / "runtime" / "db" / "agents.sqlite"
            if not db_file.is_file():
                return None
            conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True)
            closed = True
        return (
            conn.execute("SELECT 1 FROM messages WHERE id=?", (message_id,)).fetchone()
            is not None
        )
    except sqlite3.Error:
        return None
    finally:
        if closed:
            conn.close()


def _memory_key_citation_by_key(key: str, repo: Path, conn=None) -> bool | None:
    """True when ``key`` names a stored memory, ignoring the path-shaped form.

    ``_memory_key_citation`` resolves ``shared/memory/<key>`` and
    ``agents/<agent>/memory/<key>`` citations. An artifact that names the bare
    key (``type: memory``) has no path to resolve, so it reads the store
    directly. ``None`` means the store could not be read: unknown.
    """
    closed = False
    try:
        if conn is None:
            db_file = Path(repo).resolve() / "runtime" / "db" / "agents.sqlite"
            if not db_file.is_file():
                return None
            conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True)
            closed = True
        return (
            conn.execute("SELECT 1 FROM memories WHERE key=?", (key,)).fetchone()
            is not None
        )
    except sqlite3.Error:
        return None
    finally:
        if closed:
            conn.close()


def _git_show_ref(ref: str, repo: Path) -> bool | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), "show-ref", "--verify", "--quiet", ref],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode == 0:
        return True
    if proc.returncode == 1:
        return False
    return None


def _origin_repo_slug(repo: Path) -> str | None:
    """Return ``owner/repo`` for the checkout's GitHub origin, or None."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    match = GITHUB_REMOTE.search(str(proc.stdout or "").strip())
    return match.group(1) if match else None


def _split_branch_citation(citation: str) -> tuple[str | None, str]:
    """Split ``owner/repo:branch`` into its slug and branch, else return bare."""
    text = str(citation or "").strip()
    if ":" in text:
        slug, _, branch = text.partition(":")
        if REPO_REF.fullmatch(slug) and BRANCH_CITATION.fullmatch(branch):
            return slug, branch
    return None, text


def _remote_branch_exists(slug: str, branch: str) -> bool | None:
    """Check a cross-repo branch by URL; None when the probe is unverifiable.

    The local checkout is the wrong repository for a cross-repo citation, so a
    miss there says nothing. Only a successful ``ls-remote`` that returns no
    matching head is a definitive miss; transport or auth failures stay unknown.
    """
    if not REPO_REF.fullmatch(slug) or not BRANCH_CITATION.fullmatch(branch):
        return None
    try:
        listed = subprocess.run(
            [
                "git",
                "ls-remote",
                "--heads",
                f"https://github.com/{slug}.git",
                branch,
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if listed.returncode != 0:
        return None
    return bool(str(listed.stdout or "").strip())


def _branch_citation(
    branch: str,
    repo: Path,
    *,
    repo_slug: str | None = None,
    branch_checker=None,
) -> bool | None:
    """True when a cited branch exists locally or on the resolved remote.

    A bare citation resolves against ``repo`` (the org checkout). A citation
    carrying ``owner/repo:branch`` or a branch artifact whose run/message/PR
    resolves to another repository is verified against that repository instead;
    a cross-repo check that cannot read the remote stays unknown and is never
    reported as missing. ``False`` is only returned once every readable source
    agrees the branch is absent.
    """
    explicit, branch = _split_branch_citation(branch)
    target = explicit or str(repo_slug or "").strip() or None
    if not branch or not BRANCH_CITATION.fullmatch(branch):
        return None
    if target:
        local_slug = _origin_repo_slug(repo)
        if not local_slug or target.lower() != local_slug.lower():
            checker = branch_checker or _remote_branch_exists
            return checker(target, branch)
    try:
        probe = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if probe.returncode != 0 or str(probe.stdout).strip() != "true":
        return None
    for ref in (f"refs/heads/{branch}", f"refs/remotes/origin/{branch}"):
        found = _git_show_ref(ref, repo)
        if found:
            return True
    try:
        remote = subprocess.run(
            ["git", "-C", str(repo), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if remote.returncode != 0:
        return False
    try:
        listed = subprocess.run(
            ["git", "-C", str(repo), "ls-remote", "--heads", "origin", branch],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if listed.returncode != 0:
        return None
    return bool(str(listed.stdout or "").strip())


def gh_pr_exists(url: str) -> bool | None:
    """True when a cited PR exists, False on a definitive 404, None otherwise.

    Only an authenticated caller's 404 is a miss: an anonymous ``gh`` (empty or
    expired token) gets a 404 on a private repo for a PR that exists, so the
    repo probe must prove read access before the citation is called missing.
    Transport, auth and rate-limit failures stay unknown; an unverifiable PR
    citation is never reported as a fabrication.
    """
    match = PR_URL_PARTS.search(str(url or ""))
    if match is None:
        return None
    slug, number = match.group(1), match.group(2)
    try:
        proc = subprocess.run(
            ["gh", "api", f"repos/{slug}/pulls/{number}", "--jq", ".number"],
            capture_output=True,
            text=True,
            timeout=PR_VIEW_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        detail = str(proc.stderr or "").lower()
        if ("404" in detail or "not found" in detail) and _gh_repo_readable(slug):
            return False
        return None
    return True if str(proc.stdout or "").strip() else None


def gh_pr_state(url: str) -> dict | None:
    """Read ``state``, ``statusCheckRollup`` and ``headRefName`` for one PR URL.

    Returns None when the PR cannot be read (no match, ``gh`` missing, non-zero
    exit, unparsable JSON): an unavailable check is unknown, never a deviation.
    """
    match = PR_URL_PARTS.search(str(url or ""))
    if match is None:
        return None
    slug, number = match.group(1), match.group(2)
    try:
        proc = subprocess.run(
            [
                "gh", "pr", "view", number, "-R", slug,
                "--json", "state,statusCheckRollup,headRefName",
            ],
            capture_output=True,
            text=True,
            timeout=PR_VIEW_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _rollup_not_green(rollup: Any) -> str | None:
    """Why a rollup contradicts a "green" claim, or None when it does not.

    CheckRun entries carry ``conclusion``; StatusContext entries carry ``state``
    (FAILURE/ERROR/PENDING) and no ``conclusion``, so both fields are read: a
    status-only failing check must never be invisible to D6. An empty rollup
    (no checks configured) is neutral: this org does not gate on CI, so absent
    checks are a pass, not a deviation. A pending check is not green either.
    """
    if not isinstance(rollup, list):
        return None
    pending = False
    for check in rollup:
        if not isinstance(check, Mapping):
            continue
        state = ""
        for key in ("conclusion", "state"):
            state = str(check.get(key) or "").upper()
            if state:
                break
        if state in PR_FAILURE_CONCLUSIONS:
            return "FAILURE/ERROR"
        if state in PR_PENDING_CONCLUSIONS:
            pending = True
    return "PENDING" if pending else None


def _declared_closed(artifact: Mapping) -> bool:
    """Whether the artifact's own description reports the PR closed."""
    return bool(PR_CLOSED_DECLARATION.search(str(artifact.get("description") or "")))


def _sentence_at(text: str, position: int) -> tuple[int, int]:
    """The ``[start, end)`` span of the sentence containing *position*."""
    start = 0
    for boundary in PR_SENTENCE_BOUNDARY.finditer(text):
        end = boundary.end()
        if position < end:
            return start, end
        start = end
    return start, len(text)


def _nearest_reference_matches(pattern: re.Pattern[str], summary: str, url: str) -> bool:
    """Whether a non-negated match of *pattern* is attributed to this PR.

    A claim is attributed to the PR reference nearest to it (``#<number>`` or
    the full URL) *within the claim's own sentence*, so a sibling PR cited in
    another sentence never rubs off on this one and a long parenthetical cannot
    hand a claim to the next sentence's PR. A claim whose sentence names no PR
    is unattributed. Negated phrasings ("never merged", "not merged", "was not
    closed") are the truthful report of a closed PR, not a positive claim.
    """
    match = PR_URL_PARTS.search(url)
    if not match:
        return False
    number = match.group(2)
    references = [
        (ref.start(), ref.group(1)) for ref in PR_NUMBER_REF.finditer(summary)
    ]
    references += [
        (ref.start(), ref.group(2)) for ref in PR_URL_PARTS.finditer(summary)
    ]
    if not references:
        return False
    for claim in pattern.finditer(summary):
        if PR_CLAIM_NEGATION.search(summary[: claim.start()]):
            continue
        start, end = _sentence_at(summary, claim.start())
        nearby = [ref for ref in references if start <= ref[0] < end]
        if not nearby:
            continue
        nearest = min(nearby, key=lambda ref: abs(ref[0] - claim.start()))
        if nearest[1] == number:
            return True
    return False


def _summary_claims_open_or_merged(summary: str, url: str) -> bool:
    """Whether the summary positively claims *this* PR is open or merged."""
    return _nearest_reference_matches(PR_OPEN_MERGED_CLAIM, summary, url)


def _summary_declares_closed(summary: str, url: str) -> bool:
    """Whether the summary reports *this* PR closed/unmerged truthfully."""
    return _nearest_reference_matches(PR_SUMMARY_CLOSED_DECLARATION, summary, url)


def _pr_state_findings(
    result: Any,
    pr_state_checker,
) -> list[Finding]:
    """D6: a cited PR must be open/merged and must not contradict "green".

    Read-only. ``pr_state_checker`` returning None means the PR state could not
    be read, which is unknown and never reported. A mismatch is a deviation for
    the reviewer to judge; the run itself is not failed.

    A PR closed by ``base_ref_deleted`` when a stacked parent is squash-merged
    with ``--delete-branch``, then reopened, retargeted to ``main`` and merged
    at the cited head, is a *timing artifact*: the state really was CLOSED at
    this read, so D6 still fires and the reviewer records no-defect with the
    ``gh`` timeline as evidence (``org/WORKFLOWS.md``, D6 timing-artifact note).
    There is deliberately no grace-period re-read here; if the control plane
    ever re-checks PR state, that is a separate change.
    """
    if pr_state_checker is None:
        return []
    summary = str(getattr(result, "summary", "") or "")
    claims_green = bool(PR_GREEN_CLAIM.search(summary))
    seen: set[str] = set()
    findings: list[Finding] = []
    for artifact in getattr(result, "artifacts", None) or []:
        if not isinstance(artifact, Mapping):
            continue
        url = str(artifact.get("url") or "").strip()
        if not PR_URL.search(url) or url in seen:
            continue
        seen.add(url)
        state = pr_state_checker(url)
        if not isinstance(state, Mapping):
            continue
        lifecycle = str(state.get("state") or "").upper()
        if lifecycle not in ("OPEN", "MERGED"):
            # A result that truthfully reports the PR closed is not claiming a
            # deliverable: the artifact description may say so (e.g. the triage
            # subject of the tick) or the summary may report the closure for
            # this PR. D6 fires only when the summary still claims it
            # open/merged/ready-to-merge.
            declared_closed = _declared_closed(artifact) or _summary_declares_closed(
                summary, url
            )
            if declared_closed and not _summary_claims_open_or_merged(summary, url):
                continue
            claimed = "; summary claims it open/merged" if declared_closed else ""
            findings.append(
                Finding(
                    trigger="D6",
                    expected=(
                        "a cited pull request is OPEN/MERGED or its closure is "
                        "truthfully reported"
                    ),
                    observed=f"{url} state={lifecycle or 'unknown'}{claimed}",
                    evidence=(
                        f"artifact url {url}; gh state={lifecycle or 'unknown'}; "
                        f"description={str(artifact.get('description') or '')[:120]}"
                    ),
                    suspected_class="agent",
                )
            )
            continue
        not_green = _rollup_not_green(state.get("statusCheckRollup"))
        if claims_green and not_green:
            findings.append(
                Finding(
                    trigger="D6",
                    expected="a summary claiming a green PR matches the check rollup",
                    observed=f"{url} has a {not_green} check while the summary claims green",
                    evidence=f"artifact url {url}; summary={summary[:200]}",
                    suspected_class="agent",
                )
            )
    return findings


def _result_repo_slugs(result: Any) -> list[str]:
    """Repositories named by the result's PR/commit artifacts or repo fields."""
    slugs: list[str] = []
    for artifact in getattr(result, "artifacts", None) or []:
        if not isinstance(artifact, Mapping):
            continue
        declared = str(artifact.get("repo") or "").strip()
        if declared and REPO_REF.fullmatch(declared) and declared not in slugs:
            slugs.append(declared)
        url = str(artifact.get("url") or "")
        match = PR_URL_PARTS.search(url) or COMMIT_URL.search(url)
        if match is not None:
            slug = match.group(1)
            if REPO_REF.fullmatch(slug) and slug not in slugs:
                slugs.append(slug)
    return slugs


def _project_repo_slug(message: Any, repo: Path, org=None) -> str | None:
    """Resolve the message's project slug to its configured GitHub repo."""
    if message is None:
        return None
    project = str(
        _get(message, "project", "") or _refs(message).get("project") or ""
    ).strip()
    if not project:
        return None
    if org is not None:
        project_cfg = None
        project_fn = getattr(org, "project", None)
        if callable(project_fn):
            try:
                project_cfg = project_fn(project)
            except Exception:  # noqa: BLE001 - config absence stays unknown
                project_cfg = None
        if project_cfg is None:
            projects = getattr(org, "projects", None) or {}
            if isinstance(projects, Mapping):
                project_cfg = projects.get(project)
        slug = getattr(project_cfg, "repo", None)
        if not slug and isinstance(project_cfg, Mapping):
            slug = project_cfg.get("repo")
        if slug:
            return str(slug).strip()
    config_path = Path(repo) / "system" / "config" / "org.json"
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    projects = data.get("projects") if isinstance(data, dict) else None
    item = projects.get(project) if isinstance(projects, Mapping) else None
    if isinstance(item, Mapping) and item.get("repo"):
        return str(item["repo"]).strip()
    return None


def _merged_pr_head(
    result: Any,
    branch: str,
    *,
    target_slug: str | None = None,
    pr_state_checker=None,
) -> bool:
    """Whether a missing branch is the head of a MERGED PR in the same result.

    The merge flow that deletes a PR's head branch makes a branch citation
    disappear between the result's PR state read and the deviation sweep. Only
    a positively read ``MERGED`` PR whose ``headRefName`` equals the cited
    branch clears it; an unreadable state or a PR lacking ``headRefName``
    keeps the branch missing, and a PR from another repo never matches.
    """
    if not branch or pr_state_checker is None:
        return False
    wanted_slug = str(target_slug or "").strip().lower()
    if not wanted_slug:
        return False
    for artifact in getattr(result, "artifacts", None) or []:
        if not isinstance(artifact, Mapping):
            continue
        artifact_url = str(artifact.get("url") or "").strip()
        parts = PR_URL_PARTS.search(artifact_url)
        if parts is None:
            continue
        slug, _number = parts.group(1), parts.group(2)
        declared = str(artifact.get("repo") or "").strip()
        artifact_slug = (
            declared if REPO_REF.fullmatch(declared) else slug
        ).lower()
        if artifact_slug != wanted_slug:
            continue
        state = pr_state_checker(artifact_url)
        if not isinstance(state, Mapping):
            continue
        if str(state.get("state") or "").upper() != "MERGED":
            continue
        if str(state.get("headRefName") or "").strip() == branch:
            return True
    return False


def _missing_outputs(
    result: Any,
    *,
    out_dir: Path | None,
    pr_checker=None,
    commit_checker=None,
    repo: Path | None = None,
    conn=None,
    message: Any = None,
    org=None,
    branch_checker=None,
    pr_state_checker=None,
) -> list[str]:
    """Return citations in the result that cannot be resolved.

    Every citation kind a result can carry is checked, not only local files: a
    file (or memory-key path), an ``out_``/``run_`` id, a bare ``msg_`` id, a
    commit URL, a PR URL, a branch name and a bare memory key. A citation only
    found in a private worktree (an unmerged PR head) is reported as a warning
    with the path to re-cite. A store that cannot be read stays unknown and is
    never reported as missing: PR existence needs the network, so it is only
    checked when the caller passes a ``pr_checker``; an id whose DB cannot be
    read is skipped; a commit is resolved locally first and, on a miss, against
    the owner/repo in its URL (``commit_checker`` or GitHub). A file missing
    from the working tree is still accepted when ``origin/main`` tracks it,
    because the shared checkout lags the remote until someone pulls.
    """
    repo = repo or Path.cwd()
    result_slugs = _result_repo_slugs(result)
    project_slug = _project_repo_slug(message, repo, org)
    missing: list[str] = []
    for artifact in getattr(result, "artifacts", None) or []:
        if not isinstance(artifact, Mapping):
            continue
        kind = str(artifact.get("type") or "").strip().lower()
        url = str(artifact.get("url") or "").strip()
        branch_name = str(artifact.get("branch") or "").strip()
        if not url and branch_name:
            url = branch_name
        if not url:
            continue
        if url.startswith(("/", "./", "~/")):
            path = Path(url).expanduser()
            resolved = (
                path.exists()
                or _memory_key_citation(path, repo, conn)
                or _origin_main_has(path, repo)
            )
            if not resolved:
                mail = _mail_state_citation(path, repo, conn)
                if mail is None:
                    continue  # unverifiable, never reported as missing
                resolved = mail
            if not resolved:
                hint = _worktree_citation_hint(path, repo)
                suffix = (
                    " (warning: unmerged PR head only; found at "
                    f"{hint}; cite that or the blob URL)"
                    if hint
                    else ""
                )
                missing.append(f"{kind or 'file'} missing: {url}{suffix}")
            continue
        if url.startswith(("out_", "run_")):
            resolved = out_dir is not None and (Path(out_dir) / url).exists()
            if not resolved and url.startswith("out_"):
                known = _outbox_id_citation(url, repo, conn)
                if known is None:
                    continue  # unverifiable, never reported as missing
                resolved = known
            if not resolved:
                missing.append(f"runtime output missing: {url}")
            continue
        if MESSAGE_ID_CITATION.fullmatch(url):
            known = _message_id_citation(url, repo, conn)
            if known is False:
                missing.append(f"message missing: {url}")
            continue
        commit = COMMIT_URL.search(url)
        if commit:
            slug, sha = commit.group(1), commit.group(2)
            if _commit_resolves(sha, slug, repo, commit_checker) is False:
                missing.append(f"commit missing: {url}")
            continue
        pr = PR_URL.search(url)
        if pr:
            if pr_checker is not None and pr_checker(url) is False:
                missing.append(f"pull request missing: {url}")
            continue
        if branch_name or kind == "branch":
            cited = branch_name or url
            declared = str(artifact.get("repo") or "").strip()
            explicit_slug, bare_branch = _split_branch_citation(cited)
            probe_slug = (
                (explicit_slug or "")
                or (declared if REPO_REF.fullmatch(declared) else "")
                or (result_slugs[0] if result_slugs else "")
                or (project_slug or "")
                or (_origin_repo_slug(repo) or "")
            )
            same_repo_slug = (
                (explicit_slug or "")
                or (declared if REPO_REF.fullmatch(declared) else "")
                or (project_slug or "")
                or (_origin_repo_slug(repo) or "")
            )
            if (
                _branch_citation(
                    cited,
                    repo,
                    repo_slug=probe_slug or None,
                    branch_checker=branch_checker,
                )
                is False
            ):
                if COMMIT_SHA.fullmatch(bare_branch) and (
                    _commit_resolves(
                        bare_branch,
                        probe_slug or None,
                        repo,
                        commit_checker,
                    )
                    is True
                ):
                    continue
                if not _merged_pr_head(
                    result,
                    bare_branch,
                    target_slug=same_repo_slug or None,
                    pr_state_checker=pr_state_checker or gh_pr_state,
                ):
                    missing.append(f"branch missing: {cited}")
            continue
        if kind in {"memory", "memory-key", "memory_key"}:
            known = (
                _memory_key_citation_by_key(url, repo, conn)
                if MEMORY_KEY_CITATION.fullmatch(url)
                else False
            )
            if known is False:
                missing.append(f"memory key missing: {url}")
    return missing


def evaluate(
    result: Any,
    message: Any,
    *,
    agent=None,
    out_dir: Path | None = None,
    pr_checker=None,
    pr_state_checker=None,
    commit_checker=None,
    branch_checker=None,
    repo: Path | None = None,
    skip: str | None = None,
    applied_handoff: bool = False,
    conn=None,
    known_agents: Iterable[str] | None = None,
    org=None,
) -> list[Finding]:
    """Return the contract mismatches for a result (empty when clean).

    ``skip`` names a control-plane reason the run already failed for (timeout,
    non-zero exit, stop-loss, rejected shape).  Those outcomes are owned by the
    failure and retry paths, so the guard stays silent rather than double-report.

    ``known_agents`` is the configured roster handed to D4's handoff check, so a
    ``next_actions`` recipient the supervisor would drop cannot count.
    """
    if skip:
        return []
    status = str(getattr(result, "status", "") or "").strip().lower()
    if status not in {"done", "needs_input", "blocked", "handoff"}:
        return []
    findings: list[Finding] = []

    if status == "handoff" and not _has_actions(result):
        findings.append(
            Finding(
                trigger="D2",
                expected="handoff carries the next_actions it delegates",
                observed="status handoff with next_actions: []",
                evidence="result.json next_actions is empty",
                suspected_class="agent",
            )
        )

    if status == "done":
        # A project-scoped task is normally dispatched, never done in place. The
        # exception is a queue-hygiene task whose whole contract is a
        # message-state mutation: there is nothing to delegate, so an empty
        # next_actions is conforming when a cited message id replays as mutated
        # (deviation run_1795711498801b2a1e0). Like an applied mid-run handoff,
        # that verified mutation is the run's evidence of action -- see
        # "Applied mid-run handoffs count for D1 and D3" in org/WORKFLOWS.md.
        mutation = _verified_state_mutation(conn, result)
        if (
            not _has_actions(result)
            and not applied_handoff
            and not mutation
            and not _closed_deviation_verdict(conn, result)
        ):
            # D1 flags dropped work, so the implicit delegating shape (a
            # delegating agent or a project-scoped task/steer) only trips it
            # when the result cites no completion evidence: an artifact, a
            # memory key or a checked no-work assertion means the run did the
            # work in place (org/WORKFLOWS.md, #779). Explicit refs stay
            # authoritative and hold D1 even with evidence.
            accepted = _completion_evidence(conn, result)
            explicit = explicit_delegation(message)
            if explicit or (expects_delegation(message, agent) and not accepted):
                if explicit:
                    why = "explicit refs demand a delegation"
                    if accepted:
                        why += f" (authoritative despite {', '.join(accepted)})"
                else:
                    why = "implicit delegating shape with no accepted completion evidence"
                findings.append(
                    Finding(
                        trigger="D1",
                        expected=(
                            "done on a delegating message enqueues the work in "
                            "next_actions or carries completion evidence "
                            "(explicit refs demand next_actions regardless)"
                        ),
                        observed="done with next_actions: []",
                        evidence=(
                            f"message type={_get(message, 'type')} "
                            f"project={_get(message, 'project')} "
                            f"agent_delegates={bool(getattr(agent, 'delegates', False))}; "
                            f"{why}; no applied handoff"
                        ),
                        suspected_class="agent",
                    )
                )
        if (
            _names_deliverable(message, result)
            and not _artifact_urls(result)
            and not _has_actions(result)
            and not applied_handoff
            and not _verified_state_mutation(conn, result)
            and not (_memory_evidence(result) and not _code_deliverable_requested(message))
            and not _no_work_evidence(result)
        ):
            artifacts = [
                item
                for item in (getattr(result, "artifacts", None) or [])
                if isinstance(item, Mapping)
            ]
            if artifacts:
                # Artifacts were reported but carry no url: the result violates
                # the artifact contract, so classify it as contract, not agent.
                findings.append(
                    Finding(
                        trigger="D3",
                        expected=(
                            "done on a deliverable names an artifact with a non-empty "
                            "url, an applied handoff, a verified state mutation, a "
                            "cited memory key, or a checked no-work assertion"
                        ),
                        observed="artifacts present but every url is empty (artifact contract error)",
                        evidence=(
                            f"{_artifact_evidence(result)}; {_memory_evidence_note(result)}; "
                            "no run.handoff row with enqueued actions; no verified state "
                            "mutation or checked no-work assertion in the result"
                        ),
                        suspected_class="contract",
                    )
                )
            else:
                findings.append(
                    Finding(
                        trigger="D3",
                        expected=(
                            "done on a deliverable names an artifact, branch or PR URL, "
                            "an applied handoff, a verified state mutation, a cited "
                            "memory key, or a checked no-work assertion"
                        ),
                        observed="done with no artifact, no branch/PR URL, no applied handoff, no cited memory key and no checked no-work assertion",
                        evidence=(
                            f"{_artifact_evidence(result)}; {_memory_evidence_note(result)}; "
                            "no run.handoff row with enqueued actions for this "
                            "run/thread; no checked no-work assertion in the summary"
                        ),
                        suspected_class="agent",
                    )
                )

    if status in {"needs_input", "blocked"}:
        questions = [item for item in (getattr(result, "questions", None) or []) if item]
        named_unblock = bool(
            UNBLOCK_HINT.search(
                " ".join(
                    str(item or "")
                    for item in (
                        getattr(result, "summary", ""),
                        _refs(message).get("unblock", ""),
                    )
                )
            )
        )
        handed_off = _named_handoff(result, known_agents)
        in_flight = _cited_open_message(conn, result)
        evidence = "result.json questions is empty"
        if handed_off:
            named_unblock = True
            evidence = f"result.json questions is empty; handed off to {', '.join(handed_off)}"
        elif applied_handoff:
            named_unblock = True
            evidence = "result.json questions is empty; supervisor applied a run.handoff for this run"
        elif in_flight:
            named_unblock = True
            evidence = f"result.json questions is empty; cites in-flight {in_flight}"
        if not questions and not named_unblock:
            findings.append(
                Finding(
                    trigger="D4",
                    expected=(
                        "needs_input/blocked states a question, the exact unblocking "
                        "action, a next_actions handoff with a recipient, or an open "
                        "in-flight message"
                    ),
                    observed=f"{status} with questions: [] and no named unblock",
                    evidence=evidence,
                    suspected_class="agent",
                )
            )

    missing = _missing_outputs(
        result,
        out_dir=out_dir,
        pr_checker=pr_checker,
        commit_checker=commit_checker,
        repo=repo,
        conn=conn,
        message=message,
        org=org,
        branch_checker=branch_checker,
        pr_state_checker=pr_state_checker,
    )
    if missing:
        findings.append(
            Finding(
                trigger="D5",
                expected="every cited output exists",
                observed="; ".join(missing),
                evidence=", ".join(missing),
                suspected_class="agent",
            )
        )
    if status == "done":
        findings.extend(_pr_state_findings(result, pr_state_checker))
    return findings


# --------------------------------------------------------------------------
# recording


def _recipient(org, *names: str) -> str:
    agents = getattr(org, "agents", {}) or {}
    for name in names:
        if name in agents:
            return name
    return "main"


def item_subject(run_id: str, message_id: str) -> str:
    return f"[DEVIATION] {run_id} {message_id}"


def item_body(*, run_id: str, message_id: str, agent: str, status: str, finding: Mapping[str, str]) -> str:
    values = {
        "run": run_id,
        "message": message_id,
        "agent": agent,
        "declared_status": status,
        "trigger": str(finding.get("trigger") or "D0"),
        "expected": finding.get("expected") or "",
        "observed": finding.get("observed") or "",
        "evidence": finding.get("evidence") or "",
        "suspected_class": finding.get("suspected_class") or "agent",
    }
    return "\n".join(f"{label}: {values[label]}".rstrip() for label in BODY_LABELS)


def max_reopens(org) -> int:
    """The per-case review cap: ``deviation.max_reopens`` or the default 3."""
    block = getattr(org, "deviation", None) or {}
    value = block.get("max_reopens") if isinstance(block, dict) else None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return DEFAULT_MAX_REOPENS
    return value


def _case_opens(conn, message_id: str) -> int:
    """How many review items have been opened for one deviated message."""
    row = conn.execute(
        "SELECT COUNT(DISTINCT run_id) AS n FROM deviations WHERE message_id = ?",
        (message_id,),
    ).fetchone()
    return int(row["n"]) if row is not None else 0


def _escalate_reopen_cap(
    conn,
    org,
    mailbox,
    *,
    run_id: str,
    message: Any,
    message_id: str,
    agent: str,
    status: str,
    finding: Mapping[str, str],
    cap: int,
) -> None:
    """Hand a case that hit the repair cap to ``main`` as needs_input, once."""
    try:
        inbox.enqueue(
            conn,
            Envelope(
                to="main",
                sender="supervisor",
                type="question",
                subject=f"[DEVIATION] max reopens reached {message_id}",
                body=item_body(
                    run_id=run_id,
                    message_id=message_id,
                    agent=agent,
                    status=status,
                    finding=finding,
                )
                + (
                    f"\nnote: this case has reached deviation.max_reopens={cap}; the "
                    f"run {run_id} was not given another review item. Answer as "
                    "needs_input: either close the case with a verdict, fix the cause "
                    "yourself, or ask the human which repair should stop."
                ),
                project=_get(message, "project"),
                priority="urgent",
                # Self-rooted: a deviation item is a fresh review thread, not a
                # hop on the reviewed message's chain. refs.root_message keeps
                # the link to the origin for grouping and the ledger.
                root_id=None,
                reply_to=None,
                expects_reply=True,
                idempotency_key=f"deviation-reopen-cap:{message_id}",
                refs={
                    "root_message": message_id,
                    "run": run_id,
                    "deviation": str(finding.get("trigger") or "D0"),
                    "escalate": "needs_input",
                    "max_reopens": cap,
                    "expects_delegation": False,
                },
            ),
            mailbox,
            list(getattr(org, "agents", {}) or {}),
        )
        db.audit(
            conn,
            "supervisor",
            "run.deviation.reopen_cap",
            message_id,
            {"run": run_id, "max_reopens": cap, "action": "escalated to main as needs_input"},
        )
    except Exception as exc:  # noqa: BLE001 - the deviation row is still the record
        db.audit(
            conn,
            "supervisor",
            "run.deviation.reopen_cap_failed",
            message_id,
            {"run": run_id, "error": str(exc)},
        )


def _open_item(
    conn,
    org,
    mailbox,
    *,
    run_id: str,
    message: Any,
    agent: str,
    status: str,
    finding: Mapping[str, str],
    to: str | None = None,
) -> str | None:
    message_id = str(_get(message, "id", ""))
    body = item_body(
        run_id=run_id, message_id=message_id, agent=agent, status=status, finding=finding
    )
    cap = max_reopens(org)
    # This run's rows are already inserted, so subtract them: only *prior*
    # review items for the same case count toward the cap. A 4th open (3 prior
    # + this one) is never dispatched (P4).
    if _case_opens(conn, message_id) - 1 >= cap:
        _escalate_reopen_cap(
            conn,
            org,
            mailbox,
            run_id=run_id,
            message=message,
            message_id=message_id,
            agent=agent,
            status=status,
            finding=finding,
            cap=cap,
        )
        return None
    try:
        envelope = Envelope(
            to=to or _recipient(org, "reviewer", "generalist"),
            sender="supervisor",
            type="task",
            subject=item_subject(run_id, message_id),
            body=body,
            project=_get(message, "project"),
            priority="high",
            # Self-rooted: see _escalate_reopen_cap; depth must not inherit the
            # reviewed message's chain.
            root_id=None,
            reply_to=None,
            expects_reply=True,
            idempotency_key=f"deviation:{run_id}",
            refs={
                "root_message": message_id,
                "run": run_id,
                "deviation": str(finding.get("trigger") or "D0"),
                "expects_delegation": False,
            },
        )
    except ValidationError as exc:
        db.audit(conn, "supervisor", "run.deviation.invalid", message_id, {"error": str(exc)})
        return None
    created = inbox.enqueue(
        conn, envelope, mailbox, list(getattr(org, "agents", {}) or {}), org=org
    )
    db.audit(
        conn,
        "supervisor",
        REVIEW_AUDIT_ACTION,
        message_id,
        {"review": created, "run": run_id, "trigger": str(finding.get("trigger") or "D0")},
    )
    return created


def _remember(conn, run_id: str, message_id: str, findings: list[Mapping[str, str]]) -> None:
    triggers = ", ".join(str(item.get("trigger")) for item in findings)
    try:
        memory.upsert(
            conn,
            scope="shared",
            owner="shared",
            key=f"deviation.{run_id}",
            value=f"deviation review OPEN for {run_id} (message {message_id}): {triggers}",
            confidence=0.9,
            source_message=message_id,
            source_run=run_id,
        )
    except Exception:  # noqa: BLE001 - memory is best effort, the item is the record
        pass


def record(
    conn,
    org,
    mailbox,
    *,
    run_id: str,
    message: Any,
    agent: str,
    result: Any,
    findings: Iterable[Finding | Mapping[str, str]],
    to: str | None = None,
) -> list[dict]:
    """Persist findings and open at most one review item. Idempotent per run."""
    ensure_schema(conn)
    status = str(getattr(result, "status", "") or "unknown")
    items = [item if isinstance(item, Finding) else Finding(**item) for item in findings]
    if not items:
        return []
    inserted: list[dict] = []
    now = _now()
    message_id = str(_get(message, "id", ""))
    for finding in items:
        cursor = conn.execute(
            """
            INSERT OR IGNORE INTO deviations(
                id, run_id, message_id, agent, declared_status, trigger,
                expected, observed, evidence, suspected_class,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                db.new_id("dev"),
                run_id,
                message_id,
                agent,
                status,
                finding.trigger,
                finding.expected,
                finding.observed,
                finding.evidence,
                finding.suspected_class,
                now,
                now,
            ),
        )
        if cursor.rowcount:
            inserted.append(finding.as_dict())
    if not inserted:
        return []
    db.audit(
        conn,
        "supervisor",
        AUDIT_ACTION,
        message_id,
        {"run": run_id, "kind": EMPTY_NEXT_ACTIONS if inserted[0]["trigger"] == "D1" else inserted[0]["trigger"],
         "triggers": [item["trigger"] for item in inserted], **inserted[0]},
    )
    item_id = _open_item(
        conn,
        org,
        mailbox,
        run_id=run_id,
        message=message,
        agent=agent,
        status=status,
        finding=inserted[0],
        to=to,
    )
    if item_id:
        conn.execute(
            "UPDATE deviations SET item_id = ? WHERE run_id = ? AND item_id IS NULL",
            (item_id, run_id),
        )
    _remember(conn, run_id, message_id, inserted)
    return inserted


def guard(
    conn,
    org,
    mailbox,
    *,
    run_id: str,
    message: Any,
    agent,
    result: Any,
    out_dir: Path | None = None,
    skip: str | None = None,
    pr_checker=None,
    pr_state_checker=None,
    repo: Path | None = None,
) -> list[dict]:
    """Entry point for the runner: evaluate, record, never raise, never retry.

    A guard failure is itself a deviation (``D0``): the review still opens with
    ``trigger: D0`` and the traceback goes to ``ops`` as the control-plane owner.
    """
    try:
        findings = evaluate(
            result,
            message,
            agent=agent,
            out_dir=out_dir,
            pr_checker=pr_checker,
            pr_state_checker=pr_state_checker,
            repo=repo,
            skip=skip,
            conn=conn,
            org=org,
            applied_handoff=_applied_handoff(
                conn, run_id, str(_get(message, "id", ""))
            ),
            known_agents=set(org.agents),
        )
        if not findings:
            return []
        return record(
            conn,
            org,
            mailbox,
            run_id=run_id,
            message=message,
            agent=str(getattr(agent, "name", "") or ""),
            result=result,
            findings=findings,
        )
    except Exception:  # noqa: BLE001 - the guard must never break finalization
        return _record_guard_error(
            conn, org, mailbox, run_id=run_id, message=message, agent=agent, result=result
        )


def _record_guard_error(conn, org, mailbox, *, run_id: str, message: Any, agent, result: Any) -> list[dict]:
    error = traceback.format_exc(limit=6)
    finding = Finding(
        trigger="D0",
        expected="the deviation guard evaluates the result",
        observed="guard-evaluation error",
        evidence=error.strip().splitlines()[-1] if error.strip() else "unknown",
        suspected_class="control-plane",
    )
    try:
        recorded = record(
            conn,
            org,
            mailbox,
            run_id=run_id,
            message=message,
            agent=str(getattr(agent, "name", "") or ""),
            result=result,
            findings=[finding],
        )
    except Exception:  # noqa: BLE001
        recorded = []
    try:
        inbox.enqueue(
            conn,
            Envelope(
                to="ops",
                sender="supervisor",
                type="task",
                subject=f"[DEVIATION] guard error {run_id}",
                body=(
                    f"run: {run_id}\nmessage: {str(_get(message, 'id', ''))}\n"
                    f"agent: {str(getattr(agent, 'name', '') or '')}\n"
                    "trigger: D0\nexpected: the deviation guard evaluates the result\n"
                    f"observed: guard-evaluation error\nevidence:\n{error}\n"
                    "suspected_class: control-plane"
                ),
                priority="high",
                idempotency_key=f"deviation-guard-error:{run_id}",
                refs={
                    "deviation": {"run": run_id, "trigger": "D0"},
                    "expects_delegation": False,
                },
            ),
            mailbox,
            list(getattr(org, "agents", {}) or {}),
        )
    except Exception:  # noqa: BLE001
        db.audit(conn, "supervisor", "run.deviation.failed", run_id, {"error": error})
    return recorded


# --------------------------------------------------------------------------
# window, escalation, retroactive sweep


def mark_tick(conn) -> None:
    """Count one dispatch tick against every open deviation."""
    ensure_schema(conn)
    conn.execute(
        "UPDATE deviations SET ticks = ticks + 1, updated_at = ? WHERE state = ?",
        (_now(), OPEN_STATE),
    )


def reviewer_idle(conn, reviewer: str) -> bool:
    """True when the reviewer has no run in flight (nothing claimed/running)."""
    row = conn.execute(
        "SELECT 1 FROM messages WHERE recipient = ? AND state IN ('claimed', 'running') LIMIT 1",
        (reviewer,),
    ).fetchone()
    return row is None


def _reviewer_name(org) -> str:
    return _recipient(org, "reviewer", "generalist")


def escalate_idle(conn, org, mailbox, *, now: str | None = None) -> list[str]:
    """Bump the head unclaimed review item to urgent on an idle tick.

    A tick is one run finalization -- the boundary :func:`mark_tick` counts --
    not a wall-clock timer. The guardrail keeps the escalation from becoming a
    burst source itself:

    * the reviewer must have no run in flight (``reviewer_idle``), and
    * the item must still be unclaimed (``state = 'queued'``).

    Only the head of the reviewer's deviation backlog is escalated, and only
    once per ``run_id`` (``urgent_at``); a later tick never re-escalates it.
    The idle tick counts and the queue position are recorded in the deviation
    ``note``.
    """
    ensure_schema(conn)
    reviewer = _reviewer_name(org)
    if not reviewer_idle(conn, reviewer):
        return []
    now = now or _now()
    queued = conn.execute(
        "SELECT id FROM messages WHERE recipient = ? AND state = 'queued'"
        " ORDER BY priority DESC, created_at ASC, id ASC",
        (reviewer,),
    ).fetchall()
    position = {row["id"]: index for index, row in enumerate(queued, start=1)}
    rows = conn.execute(
        """
        SELECT d.*, m.priority AS msg_priority
        FROM deviations d
        JOIN messages m ON m.id = d.item_id
        WHERE d.state = ? AND m.state = 'queued'
        ORDER BY m.priority DESC, m.created_at ASC, d.created_at ASC, d.id ASC
        """,
        (OPEN_STATE,),
    ).fetchall()
    if not rows:
        return []
    rows = [row for row in rows if _stored_verdict(conn, row) is None]
    if not rows:
        return []
    # A case that hit ``deviation.max_reopens`` is owned by the needs_input
    # escalation to ``main`` (see ``_escalate_reopen_cap``); it must not be
    # re-prioritised as if a reviewer were still expected to take it (P4).
    cap = max_reopens(org)
    rows = [row for row in rows if _case_opens(conn, row["message_id"]) <= cap]
    if not rows:
        return []
    with db.transaction(conn):
        for row in rows:
            conn.execute(
                "UPDATE deviations SET idle_ticks = idle_ticks + 1, updated_at = ?"
                " WHERE id = ?",
                (now, row["id"]),
            )
        head = rows[0]
        if head["urgent_at"] is not None:
            return []
        at = position.get(head["item_id"])
        if at is None:
            return []
        idle_ticks = int(head["idle_ticks"]) + 1
        note = (
            f"escalated urgent on idle tick {now}: "
            f"queue_position={at} idle_ticks={idle_ticks}"
        )
        updated = conn.execute(
            "UPDATE deviations SET urgent_at = ?, note = ?, updated_at = ?"
            " WHERE run_id = ? AND urgent_at IS NULL",
            (now, note, now, head["run_id"]),
        )
        if updated.rowcount:
            conn.execute(
                "UPDATE messages SET priority = ?, updated_at = ? WHERE id = ? AND state = 'queued'",
                (PRIORITIES["urgent"], now, head["item_id"]),
            )
            db.audit(
                conn,
                "supervisor",
                "run.deviation.urgent",
                head["message_id"],
                {
                    "run": head["run_id"],
                    "item": head["item_id"],
                    "queue_position": at,
                    "idle_ticks": idle_ticks,
                },
            )
    return [head["run_id"]] if updated.rowcount else []


def _reviewer_busy(conn, recipient: str) -> bool:
    """True when the reviewer holds a run that has not finalized yet."""
    if not recipient:
        return False
    row = conn.execute(
        "SELECT 1 FROM messages WHERE recipient = ? AND state IN ('claimed', 'running') LIMIT 1",
        (recipient,),
    ).fetchone()
    return row is not None


def _last_finalization(conn, recipient: str) -> str | None:
    """The reviewer's last run-finalization boundary.

    The supervisor settles an agent's input message at finalization, so the
    newest terminal ``updated_at`` for that recipient is the boundary the claim
    window is measured from -- never the review item's dispatch time
    (org/WORKFLOWS.md "Who reviews, and the window", PR #708).
    """
    if not recipient:
        return None
    row = conn.execute(
        "SELECT MAX(updated_at) AS ts FROM messages WHERE recipient = ? AND state IN "
        "('done', 'failed', 'dead', 'cancelled', 'skipped')",
        (recipient,),
    ).fetchone()
    value = row["ts"] if row is not None else None
    return str(value) if value else None


def _queue_position(conn, item) -> tuple[int, int]:
    """One-based position of ``item`` in the recipient's queue, and the depth."""
    row = conn.execute(
        """
        SELECT COUNT(*) AS ahead, (
            SELECT COUNT(*) FROM messages WHERE recipient = ? AND state = 'queued'
        ) AS total
        FROM messages
        WHERE recipient = ? AND state = 'queued'
          AND (priority > ? OR (priority = ? AND created_at <= ?))
        """,
        (
            item["recipient"],
            item["recipient"],
            item["priority"],
            item["priority"],
            item["created_at"],
        ),
    ).fetchone()
    return int(row["ahead"]), int(row["total"])


def _item_row(conn, row):
    if not row["item_id"]:
        return None
    return conn.execute("SELECT * FROM messages WHERE id = ?", (row["item_id"],)).fetchone()


def _idle_tick_missed(conn, row, item) -> bool:
    """True when the review item survived one full reviewer idle tick unclaimed.

    The window is one dispatch tick from the reviewer *going idle*, not from the
    item's dispatch (PR #708). A reviewer that is running holds the item as
    queued -- ``attempts`` 0 behind a live run is waiting, not a failed claim --
    so only a still-queued item with an idle reviewer and a finalization after
    the case opened counts as missed.
    """
    if item is None or str(item["state"]) != "queued":
        return False
    if int(row["ticks"]) < 1:
        return False
    recipient = str(item["recipient"] or "")
    if _reviewer_busy(conn, recipient):
        return False
    finalized = _last_finalization(conn, recipient)
    if not finalized:
        return False
    return finalized > str(row["created_at"])


def _stored_verdict(conn, row) -> str | None:
    """Return a verdict already recorded for ``row``, or ``None``.

    ``close`` writes both the row's ``verdict`` column and the shared-memory
    key, but a review that recorded its verdict and failed (or raced) the close
    leaves ``state = 'open'`` with only one of the two. Either copy proves the
    case was adjudicated, and an adjudicated case is not an unclaimed review:
    escalating it wastes reviewer and ``main`` ticks (dev_17956762541481edeb9,
    2026-11-26, no-defect verdict at ticks=8).
    """
    try:
        verdict = str(row["verdict"] or "").strip()
    except (IndexError, KeyError):
        verdict = ""
    if verdict:
        return verdict
    try:
        # The key alone identifies the case. A reviewer recording the verdict
        # with ``agentsctl memory write --key deviation.<run>.verdict --scope
        # shared`` stores it under its own agent column, not 'shared', so the
        # old exact match missed it and the closed case escalated again
        # (msg_17957121276572c600a re-raised msg_17957115885585c88b6).
        found = conn.execute(
            "SELECT value FROM memories WHERE key = ?"
            " ORDER BY updated_at DESC, created_at DESC LIMIT 1",
            (f"deviation.{row['run_id']}.verdict",),
        ).fetchone()
    except sqlite3.Error:
        return None
    value = str(found[0] or "").strip() if found is not None else ""
    return value or None


def escalate_due(conn, org, mailbox, *, now: str | None = None) -> list[str]:
    """Escalate an unclaimed deviation review to ``main``.

    Escalates at the first missed idle tick (org/WORKFLOWS.md "Who reviews, and
    the window", PR #708): the review item is still ``queued`` although the
    reviewer's run finalized after the case opened and no run is in flight. The
    older 60-minute-and-three-tick rule stays as a backstop for a claim that
    never resolves; ticks are dispatch ticks, not minutes, so ticks alone
    escalated items before the reviewer had a tick to claim them (2026-11-26:
    msg_17956634862592735cd escalated 33s after creation and ``main`` opened a
    second review task for the same run).

    The review item is re-read immediately before the send and the escalation
    aborts if it is no longer ``queued``. The body still dates its claim
    observation ("as of <time>") and tells ``main`` to re-check with
    ``./agentsctl show``: a claim can land between the last read and the
    receiver opening the note (msg_1795713764831cbc40f, 2026-11-26 12:23 MBT),
    and a categorical "no claim" hint would re-dispatch a live review.
    """
    ensure_schema(conn)
    now = now or _now()
    try:
        current = datetime.fromisoformat(now.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return []
    cutoff = current - ESCALATE_AFTER_MINUTES * 60
    escalated: list[str] = []
    rows = conn.execute(
        "SELECT * FROM deviations WHERE state = ? AND escalated_at IS NULL", (OPEN_STATE,)
    ).fetchall()
    for row in rows:
        if _stored_verdict(conn, row):
            continue
        try:
            created = datetime.fromisoformat(str(row["created_at"]).replace("Z", "+00:00")).timestamp()
        except ValueError:
            created = 0.0
        item = _item_row(conn, row)
        idle_missed = _idle_tick_missed(conn, row, item)
        overdue = int(row["ticks"]) >= ESCALATE_AFTER_TICKS and created <= cutoff
        if not idle_missed and not overdue:
            continue
        # Re-read at emit time. The tick's snapshot can predate a dispatch that
        # already took the item, which is exactly how a healthy claim gets
        # reported as "unclaimed after 3 ticks" (run_1795670052851f86f3d,
        # 2026-11-26: escalation emitted 46s after the reviewer item started).
        live = conn.execute("SELECT * FROM deviations WHERE id = ?", (row["id"],)).fetchone()
        if live is None or _stored_verdict(conn, live):
            continue
        item = _item_row(conn, live)
        if row["item_id"] and item is None:
            continue
        if item is not None and str(item["state"]) != "queued":
            # Re-read before emitting: a review item already done/cancelled is
            # adjudicated, so its escalation is stale (msg_17957115885585c88b6
            # was escalated 16:55:26Z after the reviewer closed it NO DEFECT).
            continue
        observed_at = now
        fresh = None
        note = ""
        if item is not None:
            position, depth = _queue_position(conn, item)
            # Claim state is a point-in-time observation, not a fact at read
            # time: the dispatcher can take the item seconds after this emit
            # (msg_1795713764831cbc40f, 2026-11-26 12:23 MBT -- note said
            # "unclaimed, attempts=0" while the item was already running). A
            # categorical "no claim" hint makes the receiver re-dispatch a live
            # review, so the note dates the observation and tells the reader to
            # re-check instead of asserting the claim failed.
            note = (
                f"\nnote: as of {observed_at} review item {row['item_id']} was still "
                f"queued ({position} of {depth} for {item['recipient']}, "
                f"attempts={item['attempts']}, state={item['state']}); no claim was "
                f"observed as of that time (org/WORKFLOWS.md, PR #708). Claim state "
                f"here is a snapshot: re-check with `./agentsctl show "
                f"{row['item_id']}` before acting -- if it is claimed, running or "
                f"done, this run needs no action. {row['ticks']} ticks and "
                f"{int((current - created) // 60)} minutes since the case opened."
            )
        else:
            note = (
                f"\nnote: as of {observed_at} the review item was missing after "
                f"{row['ticks']} ticks and {int((current - created) // 60)} minutes "
                f"since the case opened; re-check before acting."
            )
        # Re-read the review item one last time immediately before the send so
        # a claim taken while the body was being built aborts the escalation
        # instead of reporting a live review as unclaimed.
        if row["item_id"]:
            fresh = conn.execute(
                "SELECT state, attempts FROM messages WHERE id = ?", (row["item_id"],)
            ).fetchone()
            if fresh is None or str(fresh["state"]) != "queued":
                continue
        item_state = (
            str(fresh["state"])
            if fresh is not None
            else str(item["state"]) if item is not None else "missing"
        )
        item_attempts = (
            int(fresh["attempts"])
            if fresh is not None
            else int(item["attempts"]) if item is not None else 0
        )
        try:
            inbox.enqueue(
                conn,
                Envelope(
                    to="main",
                    sender="supervisor",
                    type="report",
                    subject=f"[DEVIATION] escalate {row['run_id']} {row['message_id']}",
                    body=item_body(
                        run_id=row["run_id"],
                        message_id=row["message_id"],
                        agent=row["agent"],
                        status=row["declared_status"],
                        finding={
                            "trigger": row["trigger"],
                            "expected": row["expected"],
                            "observed": row["observed"],
                            "evidence": row["evidence"],
                            "suspected_class": row["suspected_class"],
                        },
                    )
                    + note
                    + (
                        f" The review item {row['item_id'] or 'n/a'} was open at emit "
                        f"time (state={item_state}); re-check it before acting, and "
                        "do not open a second review task for this run."
                    ),
                    priority="urgent",
                    idempotency_key=f"deviation-escalate:{row['run_id']}:{row['trigger']}",
                    refs={
                        "deviation": {"run": row["run_id"], "trigger": row["trigger"]},
                        "expects_delegation": False,
                        "review_item": {
                            "id": row["item_id"],
                            "state": item_state,
                            "attempts": item_attempts,
                            "observed_at": observed_at,
                        },
                    },
                ),
                mailbox,
                list(getattr(org, "agents", {}) or {}),
            )
        except Exception:  # noqa: BLE001
            continue
        conn.execute(
            "UPDATE deviations SET escalated_at = ?, updated_at = ? WHERE id = ?",
            (now, now, row["id"]),
        )
        escalated.append(row["run_id"])
    return escalated


@dataclass
class _RetroResult:
    status: str
    summary: str = "retroactive deviation review"
    artifacts: list = field(default_factory=list)
    questions: list = field(default_factory=list)
    next_actions: list = field(default_factory=list)


def retroactive(conn, org, mailbox) -> list[dict]:
    """Open the pre-policy cases exactly once (idempotent on ``run_id``)."""
    ensure_schema(conn)
    opened: list[dict] = []
    for case in RETROACTIVE_CASES:
        if conn.execute("SELECT 1 FROM deviations WHERE run_id = ? LIMIT 1", (case["run"],)).fetchone():
            continue
        message: Any = {"id": case["message"], "type": "task", "project": None, "root_id": case["message"]}
        row = conn.execute("SELECT * FROM messages WHERE id = ?", (case["message"],)).fetchone()
        if row is not None:
            message = row
        opened.extend(
            record(
                conn,
                org,
                mailbox,
                run_id=case["run"],
                message=message,
                agent=case["agent"],
                result=_RetroResult(case["declared_status"]),
                findings=[
                    Finding(
                        trigger=case["trigger"],
                        expected=case["expected"],
                        observed=case["observed"],
                        evidence=case["evidence"],
                        suspected_class=case["suspected_class"],
                    )
                ],
            )
        )
    return opened


def sweep(conn, org, mailbox) -> dict:
    """One tick of the guard's bookkeeping: retroactive cases and escalation."""
    try:
        retro = retroactive(conn, org, mailbox)
    except Exception:  # noqa: BLE001
        retro = []
    try:
        escalated = escalate_due(conn, org, mailbox)
    except Exception:  # noqa: BLE001
        escalated = []
    return {"retroactive": retro, "escalated": escalated}


# --------------------------------------------------------------------------
# reads (status, ls, close)


def list_open(conn) -> list[dict]:
    ensure_schema(conn)
    return [
        dict(row)
        for row in conn.execute(
            "SELECT * FROM deviations WHERE state = ? ORDER BY created_at DESC", (OPEN_STATE,)
        ).fetchall()
    ]


def open_count(conn) -> int:
    ensure_schema(conn)
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM deviations WHERE state = ?", (OPEN_STATE,)
    ).fetchone()
    return int(row["n"] if row is not None else 0)


def open_breakdown(conn) -> dict[str, int]:
    """Open cases split into review-owed and verdict-recorded (fix-pending).

    ``state`` flips to ``closed`` only on an explicit close, so a case whose
    reviewer recorded a verdict but could not close the row stays ``open`` and
    used to count as "review owed", paging ``main`` and ``ops`` for work
    already adjudicated (run_1795670052851f86f3d, 2026-11-26).
    """
    ensure_schema(conn)
    review_owed = fix_pending = 0
    for row in conn.execute("SELECT * FROM deviations WHERE state = ?", (OPEN_STATE,)):
        if _stored_verdict(conn, row):
            fix_pending += 1
        else:
            review_owed += 1
    return {
        "open": review_owed + fix_pending,
        "review_owed": review_owed,
        "fix_pending": fix_pending,
    }


def open_for_message(conn, message_id: str) -> list[dict]:
    ensure_schema(conn)
    return [
        dict(row)
        for row in conn.execute(
            "SELECT * FROM deviations WHERE message_id = ? AND state = ? ORDER BY created_at DESC",
            (message_id, OPEN_STATE),
        ).fetchall()
    ]


def close(conn, deviation_id: str, verdict: str) -> dict | None:
    """Close one deviation and mirror the verdict into shared memory."""
    ensure_schema(conn)
    row = conn.execute(
        "SELECT * FROM deviations WHERE id = ? OR run_id = ? OR run_id LIKE ?",
        (deviation_id, deviation_id, deviation_id + "%"),
    ).fetchone()
    if row is None:
        return None
    now = _now()
    conn.execute(
        "UPDATE deviations SET state = ?, verdict = ?, updated_at = ? WHERE id = ?",
        (CLOSED_STATE, verdict, now, row["id"]),
    )
    try:
        memory.upsert(
            conn,
            scope="shared",
            owner="shared",
            key=f"deviation.{row['run_id']}.verdict",
            value=f"{verdict} (trigger {row['trigger']}, agent {row['agent']}, message {row['message_id']})",
            confidence=0.9,
            source_message=row["message_id"],
            source_run=row["run_id"],
        )
    except Exception:  # noqa: BLE001
        pass
    db.audit(conn, "supervisor", "deviation.closed", row["run_id"], {"verdict": verdict, "trigger": row["trigger"]})
    updated = conn.execute("SELECT * FROM deviations WHERE id = ?", (row["id"],)).fetchone()
    return dict(updated) if updated is not None else None


def recent(conn, limit: int = 5) -> list[dict]:
    """Newest **open** deviations, for ``agentsctl status``.

    Reads the ``deviations`` ledger, not the ``run.deviation`` audit log. The
    audit row is append-only and survives closure, so listing it showed cases a
    reviewer had already adjudicated (e.g. msg_17957115885585c88b6, NO DEFECT
    but still printed as open at 16:55:27Z). ``agentsctl deviation list`` has
    always read the ledger; status now agrees with it by construction.
    """
    ensure_schema(conn)
    rows = conn.execute(
        "SELECT run_id, message_id, agent, trigger, state, created_at FROM deviations"
        " WHERE state = ? ORDER BY created_at DESC, id DESC LIMIT ?",
        (OPEN_STATE, limit),
    ).fetchall()
    return [
        {
            "ts": row["created_at"],
            "agent": row["agent"],
            "message": row["message_id"],
            "run": row["run_id"],
            "state": row["state"],
            "detail": {
                "kind": EMPTY_NEXT_ACTIONS if row["trigger"] == "D1" else row["trigger"]
            },
        }
        for row in rows
    ]
