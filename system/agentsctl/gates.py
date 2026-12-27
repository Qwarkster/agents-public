"""Prerequisite gating for queued messages (design: ``docs/gating.md``).

A message declares ``refs.depends_on``: a list of precondition strings. While
any precondition is unmet the row stays ``queued`` but is not claimable, and
``status``/``ls``/``show`` name the blocker. ``inbox.claim`` sweeps gates before
it selects a row, so a dependent is released by the same tick that observes its
last prerequisite done - exactly once - and a dependent still blocked at its
deadline becomes ``needs_input`` instead of hanging. A ``msg:`` prerequisite
that ended ``cancelled`` can never reach ``done``, so its dependent escalates
immediately (next claim sweep) instead of waiting out its deadline.

Precondition kinds::

    msg_<id> | msg:<id>          that message ended ``done``
    pr:<n> | pr:<owner/repo>#<n> the pull request is merged
    repo:<owner/name>            the repository exists
    approval:<key>               shared memory ``gate.approval.<key>`` says approved

Anything else, and every evaluation error (no ``gh`` binary, network failure,
unreadable row), is *unevaluable* and fails closed: the dependent stays gated.

The declaration lives in ``refs_json``, so a message without ``depends_on`` is
byte-identical to the pre-gating behaviour and no schema migration is needed.

``refs.gate_deadline`` is an absolute ISO time or ``auto:+48h``. An ``auto``
deadline has no clock until its gate starts resolving: the claim sweep anchors
it to that moment (release, or a failed prerequisite) before evaluating the
dependent, so a successor created today cannot escalate before an upstream link
that takes two days.
"""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
import subprocess
import time
from datetime import datetime, timedelta

from . import db

DEFAULT_DEADLINE_HOURS = 24
DEFAULT_REPO = "Qwarkster/agents"
DEPS_KEY = "depends_on"
DEADLINE_KEY = "gate_deadline"
#: Set while ``agentsctl chain apply`` is still creating the links (see cli.py).
#: A row carrying it is gated, so no link of a half-built chain can be claimed.
CHAIN_APPLY_KEY = "chain_apply"
RELEASED_KEY = "gate_released_at"
OVERRIDE_KEY = "gate_overridden_by"
OVERRIDE_REASON_KEY = "gate_override_reason"
APPROVAL_PREFIX = "gate.approval."
GH_TIMEOUT_SECONDS = 10
GH_CACHE_SECONDS = 60

FAILED_STATES = {"failed", "dead", "cancelled"}
PR_RE = re.compile(r"^pr:(?:(?P<repo>[\w.-]+/[\w.-]+)#)?(?P<number>\d+)$")
REPO_RE = re.compile(r"^repo:(?P<repo>[\w.-]+/[\w.-]+)$")
APPROVAL_RE = re.compile(r"^approval:(?P<key>\S.+)$")
#: A clause that names a merge verb *and* a ``#<n>`` reference describes a
#: message whose own job is to merge PR #n; see ``self_referential_pr_deps``.
MERGE_VERB_RE = re.compile(r"\bmerg(?:e|es|ed|ing)\b", re.IGNORECASE)
CLAUSE_RE = re.compile(r"[^.;!?,\n]+")
#: A temporal/conditional or negated merge mention describes the merge instead
#: of ordering it ("check the site after #52 merges", "do not merge #52").
DESCRIPTIVE_PREFIX_RE = re.compile(
    r"\b(?:after|before|until|once|when|whenever|if|unless|pending|awaiting|await|post|"
    r"following|do\s+not|don'?t|never|not|without)\b",
    re.IGNORECASE,
)
#: A determiner or passive auxiliary before the verb makes it a noun or a
#: statement: "the merge of #52", "#52 was merged".
NOMINAL_MERGE_RE = re.compile(
    r"\b(?:the|a|an|this|that|its|their|our|my|your|any|no|every|is|are|was|were|be|been|"
    r"being|gets?|got|has|have|had)\s+$",
    re.IGNORECASE,
)
PR_REF_RE = re.compile(r"#(?P<number>\d+)\b")
#: ``auto:+48h`` anchors the deadline to the gate's release instead of enqueue.
AUTO_RE = re.compile(r"^auto:\+?(?P<amount>\d+(?:\.\d+)?)(?P<unit>[hdm])$")
SLACK_RE = re.compile(r"^\+?(?P<amount>\d+(?:\.\d+)?)(?P<unit>[hdm])$")
SLACK_UNITS = {"h": 3600, "d": 86400, "m": 60}

# ``gh`` answers are cached briefly so a queued dependent does not shell out on
# every dispatch pass. Failures are cached too, so an absent ``gh`` stays cheap.
_GH_CACHE: dict[str, tuple[float, int, str, str]] = {}


def normalize_deps(value) -> list[str]:
    """Canonical list form of a dependency declaration; empty means no gate."""
    if value is None:
        return []
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        return []
    deps: list[str] = []
    for item in items:
        if not isinstance(item, str):
            continue
        dep = item.strip()
        if dep and dep not in deps:
            deps.append(dep)
    return deps


def refs_of(row) -> dict:
    if isinstance(row, dict):
        raw = row.get("refs_json", row.get("refs"))
    else:
        raw = row["refs_json"]
    if isinstance(raw, dict):
        return raw
    loaded = db.loads(raw, {})
    return loaded if isinstance(loaded, dict) else {}


def project_of(row) -> str | None:
    """The message's project slug, or None when it is untagged."""
    if isinstance(row, dict):
        value = row.get("project")
    else:
        try:
            value = row["project"]
        except (IndexError, KeyError):
            value = None
    text = str(value or "").strip()
    return None if text in {"", "-"} else text


def deps_for(row) -> list[str]:
    return normalize_deps(refs_of(row).get(DEPS_KEY))


def is_released(row) -> bool:
    return bool(refs_of(row).get(RELEASED_KEY))


def slack_for_value(value) -> timedelta | None:
    """Slack of an ``auto:`` deadline, else None. Raises ValueError if malformed."""
    if not isinstance(value, str):
        return None
    match = AUTO_RE.match(value.strip())
    if match is None:
        if value.strip().lower().startswith("auto:"):
            raise ValueError(
                f"gate_deadline must be auto:+<n><h|d|m> or ISO UTC: {value}"
            )
        return None
    return timedelta(
        seconds=float(match.group("amount")) * SLACK_UNITS[match.group("unit")]
    )


def slack_deadline(value) -> str:
    """Canonical ``auto:+Nh`` declaration for ``--gate-slack`` input."""
    text = str(value or "").strip()
    match = SLACK_RE.match(text)
    if match is None:
        raise ValueError(f"gate slack must look like 48h, +48h or 2d: {value!r}")
    amount = float(match.group("amount"))
    canonical = f"{amount:g}"
    return f"auto:+{canonical}{match.group('unit')}"


def validate_deadline(value) -> str:
    """Normalize an absolute ISO deadline or validate an ``auto:+48h`` one."""
    text = str(value or "").strip()
    if not text:
        raise ValueError("gate_deadline must not be empty")
    if text.lower().startswith("auto:"):
        slack_for_value(text)
        match = AUTO_RE.match(text)
        return f"auto:+{float(match.group('amount')):g}{match.group('unit')}"
    return db.iso(db.parse_iso(text))


def auto_slack(row) -> timedelta | None:
    """The release-anchored slack a row declares, or None for a fixed deadline."""
    refs = refs_of(row)
    try:
        return slack_for_value(refs.get(DEADLINE_KEY))
    except ValueError:
        return None


def deadline_for(row) -> datetime | None:
    """Explicit absolute ``refs.gate_deadline``, else ``created_at`` + the window.

    An ``auto:`` deadline has no absolute value until the gate is anchored to a
    release (or a failed predecessor), so it returns None and ``verdict`` keeps
    the row gated: escalating before the upstream link finishes is the defect
    this form exists to prevent.
    """
    refs = refs_of(row)
    value = refs.get(DEADLINE_KEY)
    if isinstance(value, str) and value:
        if value.strip().lower().startswith("auto:"):
            # Anchored deadlines are rewritten to ISO by the sweep; an
            # unanchored (or malformed) auto declaration has no clock yet.
            return None
        try:
            return db.parse_iso(value)
        except ValueError:
            pass
    try:
        base = db.parse_iso(str(row["created_at"]))
    except (ValueError, TypeError, IndexError):
        base = db.utcnow()
    return base + timedelta(hours=DEFAULT_DEADLINE_HOURS)


def deadline_label(row) -> str:
    """Deadline for display: the absolute time or the still-unanchored auto form."""
    deadline = deadline_for(row)
    if deadline is not None:
        return db.iso(deadline)
    refs = refs_of(row)
    value = refs.get(DEADLINE_KEY)
    return str(value) if isinstance(value, str) and value else "none"


def anchor_deadline(
    conn: sqlite3.Connection, row, anchor: datetime | None = None, *, reason: str = "release"
) -> str | None:
    """Set an unanchored ``auto:`` deadline to ``anchor + slack``, once.

    The UPDATE is conditional on the same ``auto:`` string still being stored,
    so a concurrent or repeated sweep cannot move an anchored deadline.
    """
    refs = refs_of(row)
    value = refs.get(DEADLINE_KEY)
    slack = slack_for_value(value) if isinstance(value, str) else None
    if slack is None:
        return None
    moment = anchor or db.utcnow()
    deadline = db.iso(moment + slack)
    updated = conn.execute(
        "UPDATE messages SET refs_json = json_set(refs_json, '$.gate_deadline', ?),"
        " updated_at = ? WHERE id = ? AND state = 'queued'"
        " AND json_extract(refs_json, '$.gate_deadline') = ?",
        (deadline, db.iso(moment), row["id"], value),
    )
    if updated.rowcount != 1:
        return None
    db.audit(
        conn,
        "supervisor",
        "message.gate_deadline_anchored",
        row["id"],
        {"declared": value, "anchor": db.iso(moment), "deadline": deadline, "reason": reason},
    )
    return deadline


def anchor_auto_deadlines(
    conn: sqlite3.Connection, now: datetime | None = None
) -> list[dict]:
    """Anchor every auto deadline whose gate has started resolving.

    A predecessor that ended ``done`` released the gate; one that ended
    ``failed``/``dead``/``cancelled`` broke it. Either way the dependent's clock
    starts now, so a chain's deadlines track the chain rather than its enqueue
    time. Runs in the claim sweep, so it costs one small scan of gated rows.
    """
    rows = conn.execute(
        "SELECT * FROM messages WHERE state = 'queued'"
        " AND COALESCE(json_array_length(refs_json, '$.depends_on'), 0) > 0"
        " AND json_extract(refs_json, '$.gate_released_at') IS NULL"
        " LIMIT 200"
    ).fetchall()
    anchored: list[dict] = []
    for row in rows:
        if auto_slack(row) is None:
            continue
        # The clock starts when the whole gate has resolved, never on the first
        # predecessor: with deps [A done, B pending] the dependent is still
        # blocked, and anchoring there would escalate it while B is live. One
        # evaluate per dep, then release = all done, broken = any failed.
        project = project_of(row)
        results = [evaluate(conn, dep, project) for dep in deps_for(row)]
        if not results:
            continue
        released = all(result == "done" for result in results)
        broken = any(result == "failed" for result in results)
        if not released and not broken:
            continue
        deadline = anchor_deadline(conn, row, now, reason="predecessor resolved")
        if deadline is not None:
            anchored.append({"id": row["id"], "deadline": deadline})
    return anchored


def _message_dep_id(dep: str) -> str:
    """Message id named by a ``msg:<id>`` or bare ``msg_<id>`` dependency.

    Only the ``msg:`` prefix is removed: the message id itself starts with
    ``msg_``, so slicing a fixed four characters off a bare dependency dropped
    the prefix and made a live blocker look missing.
    """
    return dep[len("msg:"):] if dep.startswith("msg:") else dep


def cancelled_msg_blockers(conn: sqlite3.Connection, row) -> list[str]:
    """Direct ``msg:`` dependencies whose message ended ``cancelled``.

    A cancelled prerequisite can never reach ``done``, so a gate on it has no
    release path. The caller escalates the dependent immediately rather than
    hiding that stall until ``gate_deadline``.
    """
    refs = refs_of(row)
    deps = normalize_deps(refs.get(DEPS_KEY))
    if not deps or refs.get(RELEASED_KEY):
        return []
    cancelled: list[str] = []
    for dep in deps:
        if not (dep.startswith("msg:") or dep.startswith("msg_")):
            continue
        try:
            peer = conn.execute(
                "SELECT state FROM messages WHERE id = ?", (_message_dep_id(dep),)
            ).fetchone()
        except sqlite3.Error:
            continue
        if peer is not None and peer["state"] == "cancelled":
            cancelled.append(dep)
    return cancelled


def _message_dep_state(conn: sqlite3.Connection, dep: str) -> str:
    message_id = _message_dep_id(dep)
    try:
        row = conn.execute("SELECT state FROM messages WHERE id = ?", (message_id,)).fetchone()
    except sqlite3.Error:
        return "unknown"
    if row is None:
        return "unknown"
    state = row["state"]
    if state == "done":
        return "done"
    if state in FAILED_STATES:
        return "failed"
    return "pending"


def _gh(args: list[str], key: str) -> tuple[int, str, str] | None:
    now = time.monotonic()
    cached = _GH_CACHE.get(key)
    if cached is not None and now - cached[0] < GH_CACHE_SECONDS:
        return cached[1], cached[2], cached[3]
    exe = shutil.which("gh")
    if exe is None:
        # Not cached: a later pass may find gh on PATH.
        return None
    try:
        completed = subprocess.run(
            [exe, *args],
            capture_output=True,
            text=True,
            timeout=GH_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    _GH_CACHE[key] = (now, completed.returncode, completed.stdout or "", completed.stderr or "")
    return _GH_CACHE[key][1], _GH_CACHE[key][2], _GH_CACHE[key][3]


def _project_slug(project: str | None) -> str:
    text = str(project or "").strip()
    return "" if text == "-" else text


def resolved_repos(deps: list[str], project: str | None = None) -> dict[str, str]:
    """Repository each ``pr:`` dependency resolves to, for the audit trail."""
    resolved: dict[str, str] = {}
    for dep in deps:
        match = PR_RE.match(dep)
        if match is None:
            continue
        repo = match.group("repo")
        if repo is None:
            if _project_slug(project):
                continue
            repo = DEFAULT_REPO
        resolved[dep] = repo
    return resolved


def _evaluate_pr(dep: str, project: str | None = None) -> str:
    match = PR_RE.match(dep)
    if match is None:
        return "unknown"
    repo = match.group("repo")
    if repo is None:
        # A bare pr:<n> means the default repo. A project message must not
        # guess: fail closed (unknown) until its deadline escalates it.
        if _project_slug(project):
            return "unknown"
        repo = DEFAULT_REPO
    number = match.group("number")
    key = f"pr:{repo}#{number}"
    result = _gh(["pr", "view", number, "--repo", repo, "--json", "state"], key)
    if result is None:
        return "unknown"
    returncode, stdout, _stderr = result
    if returncode != 0:
        return "unknown"
    try:
        state = str(json.loads(stdout or "{}").get("state") or "").upper()
    except (TypeError, ValueError):
        return "unknown"
    if state == "MERGED":
        return "done"
    if state == "CLOSED":
        return "failed"
    if state == "OPEN":
        return "pending"
    return "unknown"


def _evaluate_repo(repo: str) -> str:
    key = f"repo:{repo}"
    result = _gh(["repo", "view", repo, "--json", "nameWithOwner"], key)
    if result is None:
        return "unknown"
    returncode, _stdout, stderr = result
    if returncode == 0:
        return "done"
    if re.search(r"not found|could not resolve", stderr or "", re.IGNORECASE):
        return "failed"
    return "unknown"


def _evaluate_approval(conn: sqlite3.Connection, key: str) -> str:
    try:
        row = conn.execute(
            "SELECT value FROM memories WHERE scope = 'shared' AND key = ?"
            " ORDER BY updated_at DESC LIMIT 1",
            (APPROVAL_PREFIX + key,),
        ).fetchone()
    except sqlite3.Error:
        return "unknown"
    if row is None:
        return "pending"
    value = str(row["value"] or "").strip().lower()
    return "done" if value.startswith("approved") else "pending"


def evaluate(
    conn: sqlite3.Connection, dep: str, project: str | None = None
) -> str:
    """``done`` | ``failed`` | ``pending`` | ``unknown`` for one precondition.

    ``project`` is the gating message's project; a bare ``pr:<n>`` on a project
    message evaluates ``unknown`` (fail closed) instead of guessing the default repo.
    """
    if dep.startswith("msg:") or dep.startswith("msg_"):
        return _message_dep_state(conn, dep)
    if PR_RE.match(dep):
        return _evaluate_pr(dep, project)
    match = REPO_RE.match(dep)
    if match:
        return _evaluate_repo(match.group("repo"))
    match = APPROVAL_RE.match(dep)
    if match:
        return _evaluate_approval(conn, match.group("key"))
    return "unknown"


def verdict(conn: sqlite3.Connection, row, now: str | None = None) -> dict:
    """Evaluate one message's gate.

    ``state`` is ``none`` (no declaration), ``released`` (already auto-released
    or overridden), ``ready`` (every prerequisite met, release owed), ``gated``
    (blocked, before the deadline) or ``escalate`` (blocked past the deadline).
    """
    refs = refs_of(row)
    deps = normalize_deps(refs.get(DEPS_KEY))
    deadline = deadline_for(row)
    base = {
        "deps": deps,
        "deadline": db.iso(deadline) if deadline is not None else deadline_label(row),
        "released_at": refs.get(RELEASED_KEY),
        "overridden_by": refs.get(OVERRIDE_KEY),
    }
    in_flight = refs.get(CHAIN_APPLY_KEY)
    if isinstance(in_flight, str) and in_flight.strip():
        # A chain apply stamps every link before it exists and clears the stamp
        # once all links do. Until then the row stays unclaimable, so a chain
        # cannot start running before its tail exists; a crashed apply fails
        # closed and escalates at the ordinary deadline instead of hanging.
        blocker = f"chain:{in_flight.strip()}"
        try:
            now_dt = db.parse_iso(now) if isinstance(now, str) else (now or db.utcnow())
        except ValueError:
            now_dt = db.utcnow()
        state = (
            "escalate"
            if deadline is not None and now_dt >= deadline
            else "gated"
        )
        return {
            "state": state,
            "blockers": [blocker],
            "results": {blocker: "pending"},
            **base,
        }
    if not deps:
        return {"state": "none", "blockers": [], "results": {}, **base}
    if refs.get(RELEASED_KEY):
        return {"state": "released", "blockers": [], "results": {}, **base}
    project = project_of(row)
    results = {dep: evaluate(conn, dep, project) for dep in deps}
    blockers = [dep for dep, result in results.items() if result != "done"]
    if not blockers:
        return {"state": "ready", "blockers": [], "results": results, **base}
    cancelled = [dep for dep in deps if results.get(dep) == "failed"
                 and dep in cancelled_msg_blockers(conn, row)]
    if cancelled:
        # A cancelled prerequisite never reaches ``done``: escalate promptly
        # instead of holding the dependent until its gate deadline.
        return {
            "state": "escalate",
            "blockers": blockers,
            "results": results,
            "cancelled": cancelled,
            **base,
        }
    try:
        now_dt = db.parse_iso(now) if isinstance(now, str) else (now or db.utcnow())
    except ValueError:
        now_dt = db.utcnow()
    # An unanchored auto deadline has no clock yet: the upstream link has not
    # released, so escalating here would be the early-escalation defect.
    state = (
        "escalate"
        if deadline is not None and now_dt >= deadline
        else "gated"
    )
    return {"state": state, "blockers": blockers, "results": results, **base}


def describe(verdict_result: dict) -> str:
    """Human-readable ``gated on ...`` fragment, naming every blocker."""
    results = verdict_result.get("results") or {}
    parts = []
    for dep in verdict_result.get("blockers", []):
        detail = results.get(dep, "unknown")
        parts.append(dep if detail == "done" else f"{dep} ({detail})")
    return ", ".join(parts)


def escalation_reason(verdict_result: dict) -> str:
    cancelled = verdict_result.get("cancelled") or []
    if cancelled:
        return (
            f"gated on {describe(verdict_result)}: prerequisite "
            f"{', '.join(cancelled)} was cancelled and can never reach done; "
            "a human must re-dispatch, ungate or cancel"
        )
    return (
        f"gated on {describe(verdict_result)}: prerequisite not met by deadline "
        f"{verdict_result.get('deadline')}; a human must ungate, fix or cancel"
    )


#: Message states from which a dependent's gate can never release. The row is
#: finished and will never reach ``done``, so a ``msg:`` dependency on it has no
#: path forward. It stays queued until its deadline escalates it, which hides a
#: stalled chain from every standup that only reads queue counts.
TERMINAL_MESSAGE_STATES = ("failed", "dead", "cancelled")


def terminal_blockers(
    conn: sqlite3.Connection, row, evaluate_remote: bool = False
) -> list[dict]:
    """Blockers of ``row`` that can never release, each with its id and state.

    A ``msg:`` peer that is failed/dead/cancelled (or no longer exists), a
    ``pr:``/``repo:`` dependency that resolved ``failed`` (PR closed, repo
    missing) and an unknown precondition kind all have no path to ``done``.

    Message blockers are read from the database, so the default is cheap enough
    for a schedule guard. ``evaluate_remote`` additionally asks ``gh`` about
    ``pr:``/``repo:`` dependencies; ``unknown`` from a transient ``gh`` failure
    is not terminal, since a later sweep may resolve it.
    """
    refs = refs_of(row)
    deps = normalize_deps(refs.get(DEPS_KEY))
    if not deps or refs.get(RELEASED_KEY):
        return []
    project = project_of(row)
    found: list[dict] = []
    for dep in deps:
        message_id = None
        peer_state = None
        evaluated = "pending"
        reason = None
        if dep.startswith("msg:") or dep.startswith("msg_"):
            message_id = _message_dep_id(dep)
            try:
                peer = conn.execute(
                    "SELECT state FROM messages WHERE id = ?", (message_id,)
                ).fetchone()
            except sqlite3.Error:
                continue
            peer_state = peer["state"] if peer is not None else None
            if peer is None:
                evaluated = "unknown"
                reason = f"blocker {message_id} no longer exists"
            elif peer_state == "done":
                continue
            elif peer_state in TERMINAL_MESSAGE_STATES:
                evaluated = "failed"
                reason = f"blocker {message_id} is {peer_state}"
        elif PR_RE.match(dep) or REPO_RE.match(dep) or APPROVAL_RE.match(dep):
            if not evaluate_remote:
                continue
            evaluated = evaluate(conn, dep, project)
            if evaluated == "failed":
                reason = f"blocker {dep} resolved failed"
        else:
            evaluated = "unknown"
            reason = f"blocker {dep} has an unknown precondition kind"
        if reason:
            found.append(
                {
                    "blocker": dep,
                    "message": message_id,
                    "state": peer_state,
                    "result": evaluated,
                    "reason": reason,
                }
            )
    return found


MAX_DEADLOCK_DEPTH = 64


def _walk_terminal_blockers(
    conn: sqlite3.Connection,
    row,
    *,
    evaluate_remote: bool,
    max_depth: int,
    seen: frozenset[str],
    depth: int,
) -> list[dict]:
    """Recursively collect terminal blockers reachable through queued deps."""
    refs = refs_of(row)
    deps = normalize_deps(refs.get(DEPS_KEY))
    if not deps or refs.get(RELEASED_KEY):
        return []
    project = project_of(row)
    found: list[dict] = []
    for dep in deps:
        message_id = None
        peer_state = None
        evaluated = "pending"
        reason = None
        root = None
        root_state = None
        root_reason = None
        chain: list[str] = []
        if dep.startswith("msg:") or dep.startswith("msg_"):
            message_id = _message_dep_id(dep)
            try:
                peer = conn.execute(
                    "SELECT id, state, refs_json FROM messages WHERE id = ?",
                    (message_id,),
                ).fetchone()
            except sqlite3.Error:
                continue
            peer_state = peer["state"] if peer is not None else None
            if peer is None:
                evaluated = "unknown"
                reason = f"blocker {message_id} no longer exists"
                root, root_state, root_reason = message_id, "missing", reason
                chain = [message_id]
            elif peer_state == "done":
                continue
            elif peer_state in TERMINAL_MESSAGE_STATES:
                evaluated = "failed"
                reason = f"blocker {message_id} is {peer_state}"
                root, root_state, root_reason = message_id, peer_state, reason
                chain = [message_id]
            elif peer_state == "queued":
                if message_id in seen or depth >= max_depth:
                    continue
                nested = _walk_terminal_blockers(
                    conn,
                    peer,
                    evaluate_remote=evaluate_remote,
                    max_depth=max_depth,
                    seen=seen | {message_id},
                    depth=depth + 1,
                )
                for item in nested:
                    found.append(
                        {
                            "blocker": dep,
                            "message": message_id,
                            "state": peer_state,
                            "result": "failed",
                            "reason": (
                                f"blocker {message_id} is queued; "
                                f"{item.get('root_reason') or item.get('reason')}"
                            ),
                            "root": item.get("root"),
                            "root_state": item.get("root_state"),
                            "root_reason": item.get("root_reason") or item.get("reason"),
                            "chain": [message_id, *list(item.get("chain") or [])],
                            "depth": int(item.get("depth") or 1) + 1,
                        }
                    )
                continue
        elif PR_RE.match(dep) or REPO_RE.match(dep) or APPROVAL_RE.match(dep):
            if not evaluate_remote:
                continue
            evaluated = evaluate(conn, dep, project)
            if evaluated == "failed":
                reason = f"blocker {dep} resolved failed"
                root, root_state, root_reason = dep, "failed", reason
                chain = [dep]
        else:
            evaluated = "unknown"
            reason = f"blocker {dep} has an unknown precondition kind"
            root, root_state, root_reason = dep, "unknown", reason
            chain = [dep]
        if reason:
            found.append(
                {
                    "blocker": dep,
                    "message": message_id,
                    "state": peer_state,
                    "result": evaluated,
                    "reason": reason,
                    "root": root,
                    "root_state": root_state,
                    "root_reason": root_reason,
                    "chain": chain,
                    "depth": 1,
                }
            )
    return found


def deadlocked(
    conn: sqlite3.Connection,
    evaluate_remote: bool = False,
    max_depth: int = MAX_DEADLOCK_DEPTH,
) -> list[dict]:
    """Queued messages whose gate can never release.

    The walk follows queued ``msg:`` blockers recursively, with a visited set
    and ``max_depth`` bound so a cycle or deep chain cannot loop or recurse
    forever. Each entry is ``{"id", "recipient", "subject", "blockers",
    "root", "root_state", "root_reason", "chain"}``: ``blockers`` names the
    immediate blockers (a queued peer reports the terminal reason of its root),
    and the root fields name the terminal message or precondition.
    ``work has-work`` and ``work doctor`` report these separately: they are
    queued rows that will never run on their own, not ordinary pending work.
    """
    if max_depth < 0:
        max_depth = 0
    rows = conn.execute(
        """
        SELECT id, recipient, subject, state, refs_json, created_at
        FROM messages
        WHERE state = 'queued'
          AND COALESCE(json_array_length(refs_json, '$.depends_on'), 0) > 0
        ORDER BY created_at ASC, rowid ASC
        """
    ).fetchall()
    stranded: list[dict] = []
    for row in rows:
        blockers = _walk_terminal_blockers(
            conn,
            row,
            evaluate_remote=evaluate_remote,
            max_depth=max_depth,
            seen=frozenset({row["id"]}),
            depth=0,
        )
        if not blockers:
            continue
        primary = blockers[0]
        roots: list[str] = []
        for blocker in blockers:
            key = blocker.get("root") or blocker.get("blocker")
            if key and key not in roots:
                roots.append(key)
        chain = [row["id"], *list(primary.get("chain") or [primary.get("blocker")])]
        stranded.append(
            {
                "id": row["id"],
                "recipient": row["recipient"],
                "subject": row["subject"],
                "blockers": blockers,
                "blocker_ids": [item["blocker"] for item in blockers],
                "root": primary.get("root"),
                "root_state": primary.get("root_state"),
                "root_reason": primary.get("root_reason") or primary.get("reason"),
                "roots": roots,
                "depth": max(int(item.get("depth") or 1) for item in blockers),
                "chain": chain,
            }
        )
    return stranded


def deadlocked_chains(
    conn: sqlite3.Connection,
    evaluate_remote: bool = False,
    max_depth: int = MAX_DEADLOCK_DEPTH,
    stranded: list[dict] | None = None,
) -> list[dict]:
    """Group :func:`deadlocked` rows by their terminal root.

    Each chain reports ``root``, ``root_state``, ``root_reason``, the queued
    descendant ids and their count, and ``rows`` (every row in the chain,
    including a terminal root that still has a messages row) for reporting.
    """
    if stranded is None:
        stranded = deadlocked(conn, evaluate_remote=evaluate_remote, max_depth=max_depth)
    chains: dict[str, dict] = {}
    order: list[str] = []
    for item in stranded:
        for blocker in item["blockers"]:
            root = blocker.get("root") or blocker.get("blocker")
            if root not in chains:
                chains[root] = {
                    "root": root,
                    "root_state": blocker.get("root_state"),
                    "root_reason": blocker.get("root_reason") or blocker.get("reason"),
                    "descendants": [],
                    "descendant_count": 0,
                    "max_depth": 0,
                    "rows": [],
                    "_reasons": {},
                }
                order.append(root)
            chain = chains[root]
            if item["id"] not in chain["descendants"]:
                chain["descendants"].append(item["id"])
            chain["descendant_count"] = len(chain["descendants"])
            chain["max_depth"] = max(chain["max_depth"], int(item.get("depth") or 1))
            path = item.get("chain") or [item["id"]]
            for path_id in path:
                if path_id not in chain["_reasons"]:
                    chain["_reasons"][path_id] = blocker.get("reason")
            chain["_reasons"][item["id"]] = blocker.get("reason") or chain["_reasons"].get(item["id"])
            for path_id in path:
                if path_id not in chain["_reasons"]:
                    chain["_reasons"][path_id] = chain["root_reason"]
    result: list[dict] = []
    for root in order:
        chain = chains[root]
        reasons = chain.pop("_reasons")
        # Preserve each stranded row's path order (a, b, c) rather than
        # root-first, so readers see head -> ... -> terminal root.
        ids: list[str] = []
        for item in stranded:
            if item["id"] not in chain["descendants"]:
                continue
            for path_id in item.get("chain") or [item["id"]]:
                if path_id not in ids:
                    ids.append(path_id)
        if root not in ids:
            ids.append(root)
        rows: list[dict] = []
        for message_id in ids:
            try:
                row = conn.execute(
                    "SELECT id, state, recipient, subject FROM messages WHERE id = ?",
                    (message_id,),
                ).fetchone()
            except sqlite3.Error:
                row = None
            is_root = message_id == root
            state = row["state"] if row is not None else "missing"
            if is_root and chain["root_state"]:
                state = chain["root_state"]
            rows.append(
                {
                    "id": message_id,
                    "state": state,
                    "recipient": row["recipient"] if row is not None else None,
                    "subject": row["subject"] if row is not None else None,
                    "root": root,
                    "reason": chain["root_reason"] if is_root else reasons.get(message_id),
                }
            )
        chain["rows"] = rows
        result.append(chain)
    return result


def _orders_a_merge(clause: str) -> bool:
    for match in MERGE_VERB_RE.finditer(clause):
        prefix = clause[: match.start()]
        if DESCRIPTIVE_PREFIX_RE.search(prefix) or NOMINAL_MERGE_RE.search(prefix):
            continue
        return True
    return False


def self_referential_pr_deps(deps: list[str], subject: str = "", body: str = "") -> list[str]:
    """``pr:`` deps naming the very PR this message's own text says to merge.

    ``pr:<repo>#<n>`` is satisfied only when that PR is ``MERGED``, so a merge
    task gated on its own PR waits for the merge it must perform and hangs
    until its deadline escalates it as ``needs_input`` (showcase#52,
    2026-12-11). The check is deliberately textual and narrow: a clause must
    carry both an unnegated merge verb and the ``#<n>`` reference, so
    "countdown after #52 merges" and "verify after the merge of #52" stay
    gateable. Returns the offending deps in declaration order.
    """
    numbers: dict[str, list[str]] = {}
    for dep in deps:
        match = PR_RE.match(dep)
        if match is not None:
            numbers.setdefault(match.group("number"), []).append(dep)
    if not numbers:
        return []
    found: list[str] = []
    for clause in CLAUSE_RE.findall(f"{subject or ''}\n{body or ''}"):
        referenced = {match.group("number") for match in PR_REF_RE.finditer(clause)}
        if not referenced.intersection(numbers) or not _orders_a_merge(clause):
            continue
        for number in referenced:
            found.extend(numbers.get(number, []))
    return list(dict.fromkeys(found))


def validate_deps(
    conn: sqlite3.Connection,
    deps: list[str],
    *,
    subject: str = "",
    body: str = "",
    project: str | None = None,
) -> list[str]:
    """Reject a gate that would otherwise wait until the deadline.

    Message ids must already exist, so a typo fails at the sender. A cycle is not
    rejected here: any cycle simply stays gated and escalates at its deadline (fail
    closed), which is the same path an unevaluable precondition takes. Named
    preconditions are accepted and fail closed when unevaluable, by design.

    One exception is refused at the sender because it can never release: a message
    whose own subject or body orders the merge of PR ``#n`` must not depend on
    ``pr:…#n`` (docs/gating.md).
    """
    self_gated = self_referential_pr_deps(deps, subject, body)
    if self_gated:
        raise ValueError(
            f"depends_on names {self_gated[0]}, the PR this message itself is asked to "
            "merge: a pr: gate is satisfied only when that PR is MERGED, so the merge "
            "task would wait on itself until its deadline escalated it (showcase#52, "
            "2026-12-11). Drop that dep; if the merge must wait for a review verdict, "
            "gate on the reviewer message (msg:<id>) and read the verdict in the merge "
            "run"
        )
    project_slug = _project_slug(project)
    for dep in deps:
        if dep.startswith("msg:") or dep.startswith("msg_"):
            message_id = _message_dep_id(dep)
            row = conn.execute("SELECT id FROM messages WHERE id = ?", (message_id,)).fetchone()
            if row is None:
                raise ValueError(f"depends_on names an unknown message: {dep}")
        else:
            match = PR_RE.match(dep)
            if match is not None:
                if project_slug and not match.group("repo"):
                    raise ValueError(
                        f"depends_on names {dep} on a {project_slug} message: a bare "
                        "pr:<n> resolves to the default repo Qwarkster/agents, not the "
                        f"message's project. Use pr:<owner/repo>#{match.group('number')} "
                        "(for example pr:Qwarkster/OT-Python#261)"
                    )
            elif not (REPO_RE.match(dep) or APPROVAL_RE.match(dep)):
                raise ValueError(
                    f"depends_on has an unknown precondition kind: {dep} "
                    "(use msg:<id>, pr:<owner/repo>#<n>, repo:<owner/name> or approval:<key>)"
                )
    return deps


def override(conn: sqlite3.Connection, message_id: str, actor: str, reason: str) -> dict:
    """Release one gated message by hand; the audit row names the actor."""
    row = conn.execute(
        "SELECT * FROM messages WHERE id = ? OR id LIKE ?", (message_id, message_id + "%")
    ).fetchone()
    if row is None:
        raise ValueError(f"message not found: {message_id}")
    if row["state"] != "queued":
        raise ValueError(f"only a queued message can be ungated (state={row['state']})")
    refs = refs_of(row)
    deps = normalize_deps(refs.get(DEPS_KEY))
    if not deps:
        raise ValueError("message declares no depends_on")
    released_at = db.iso()
    refs = {
        **refs,
        RELEASED_KEY: released_at,
        OVERRIDE_KEY: actor,
        OVERRIDE_REASON_KEY: reason,
    }
    updated = conn.execute(
        "UPDATE messages SET refs_json = ?, updated_at = ?"
        " WHERE id = ? AND state = 'queued'"
        " AND json_extract(refs_json, '$.gate_released_at') IS NULL",
        (db.dumps(refs), released_at, row["id"]),
    )
    if updated.rowcount != 1:
        raise ValueError(f"message {row['id']} was released concurrently")
    db.audit(
        conn,
        actor,
        "message.gate_override",
        row["id"],
        {
            "reason": reason,
            "deps": deps,
            "resolved": resolved_repos(deps, project_of(row)),
        },
    )
    return {"id": row["id"], "released_at": released_at, "actor": actor, "deps": deps}
