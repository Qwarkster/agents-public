"""Governing review verdict for a PR payload.

Shared by ``pr status`` (merge readiness) and the S6 dispatch claim guard, so a
reviewer dispatch and the merge gate agree on what "this head already has a
verdict" means. The payload is the ``gh pr view --json ...,reviews`` object.
"""

from __future__ import annotations

import re

# Reviewers on this host authenticate as the same account that authors agent PRs,
# so GitHub rejects a formal REQUEST_CHANGES event (HTTP 422) and the verdict
# arrives as a COMMENTED review whose body carries a stable marker instead.
# Both ``**Review: changes requested**`` and ``**Verdict: request changes**`` are
# accepted: reviewers write the latter just as often, and a missed marker would
# hide a blocking review from the merge gate.
_VERDICT_LABEL = r"(?:review|verdict)[\*_]{0,2}[ \t]*:[ \t]*[\*_]{0,2}[ \t]*"
VERDICT_MARKERS = (
    (
        re.compile(_VERDICT_LABEL + r"(?:changes requested|request changes)\b", re.I),
        "CHANGES_REQUESTED",
    ),
    (re.compile(_VERDICT_LABEL + r"approve(?:d)?\b", re.I), "APPROVED"),
)


# The sha a verdict was given for sits right after the marker on the same line
# (``**Verdict: approve e9bff8192...**``). Only separators are skipped, so a sha
# named later in the body cannot bind the verdict.
_VERDICT_SHA = re.compile(r"[ \t*_:()\[\]\-\u2013\u2014]*([0-9a-fA-F]{7,40})(?![0-9a-zA-Z])")
_VERDICT_SHA_MIN = 7


def _verdict_match(body) -> tuple[str, re.Match | None]:
    """(verdict, earliest matching marker) for a COMMENTED review body.

    Reviewers sometimes quote an older verdict marker in prose (for example
    ``(`Verdict: request changes <old sha>`)``) while their own verdict leads
    the body. Searching one pattern across the whole body first let the quoted
    marker win, so pick the earliest-position match across both patterns.
    """
    if not isinstance(body, str):
        return "", None
    best: tuple[str, re.Match | None] = ("", None)
    for pattern, verdict in VERDICT_MARKERS:
        match = pattern.search(body)
        if match and (best[1] is None or match.start() < best[1].start()):
            best = (verdict, match)
    return best


def comment_verdict(body) -> str:
    """Verdict marker carried by a COMMENTED review body, or '' when unmarked."""
    return _verdict_match(body)[0]


def verdict_head_sha(body) -> str:
    """Commit sha named by a verdict marker in ``body``, lowercased, or ''.

    An abbreviated sha counts: reviewers post ``Verdict: approve 8884fd5`` as
    often as the full 40 hex chars. A marker with no sha is not head-bound.
    """
    verdict, match = _verdict_match(body)
    if not verdict or match is None:
        return ""
    found = _VERDICT_SHA.match(body, match.end())
    return found.group(1).lower() if found else ""


def _sha_matches(named: str, head: str) -> bool:
    """True when ``named`` identifies ``head``; abbreviated shas match by prefix."""
    named, head = named.strip().lower(), head.strip().lower()
    if not named or not head:
        return False
    short, long = (named, head) if len(named) <= len(head) else (head, named)
    return len(short) >= _VERDICT_SHA_MIN and long.startswith(short)


def _verdict_scan(pr: dict) -> tuple[str, str]:
    """Governing (verdict, sha), with head-mismatched verdicts treated as void.

    GitHub's ``reviewDecision`` is empty whenever a self-authored PR's reviewer
    could only leave a COMMENTED review, so the newest explicit verdict wins:
    formal APPROVED/CHANGES_REQUESTED states first, then the marker carried by a
    COMMENTED body (``**Review: changes requested (blocking)**`` or
    ``**Verdict: request changes**``). A formal DISMISSED review clears the
    verdict. A formal review is bound to the commit GitHub recorded for it; a
    COMMENTED marker is bound to the sha written after it, if any.

    Latest-verdict-wins applies among head-matching (or sha-less) verdicts only:
    a verdict naming a different sha is void, so a stale approve cannot clear a
    changes-requested given for the current head. When every verdict is void the
    newest one is still returned so the caller can report why the head is not
    ready (``approval is for an older head <sha>``).
    """
    head = str(pr.get("headRefOid") or "").strip().lower()
    verdicts: list[tuple[str, str]] = []
    reviews = [r for r in pr.get("reviews") or [] if isinstance(r, dict)]
    for review in sorted(reviews, key=lambda r: str(r.get("submittedAt") or "")):
        state = str(review.get("state") or "").upper()
        if state == "DISMISSED":
            verdicts = []
        elif state in ("APPROVED", "CHANGES_REQUESTED"):
            commit = review.get("commit") or {}
            oid = commit.get("oid") if isinstance(commit, dict) else ""
            verdicts.append((state, str(oid or "").strip().lower()))
        elif state == "COMMENTED":
            marked = comment_verdict(review.get("body"))
            if marked:
                verdicts.append((marked, verdict_head_sha(review.get("body"))))
    if not verdicts:
        decision = str(pr.get("reviewDecision") or "").upper()
        if decision in ("APPROVED", "CHANGES_REQUESTED"):
            return decision, ""

    def head_bound(entry: tuple[str, str]) -> bool:
        sha = entry[1]
        return not sha or not head or _sha_matches(sha, head)

    live = [entry for entry in verdicts if head_bound(entry)]
    if live:
        return live[-1]
    void = [entry for entry in verdicts if not head_bound(entry)]
    return void[-1] if void else ("NONE", "")


def review_verdict_detail(pr: dict) -> tuple[str, str]:
    """(verdict, sha the governing review was given for or '')."""
    return _verdict_scan(pr)


def review_verdict(pr: dict) -> str:
    """Effective review verdict: APPROVED, CHANGES_REQUESTED or NONE."""
    return review_verdict_detail(pr)[0]


def verdict_head_state(pr: dict) -> str:
    """Relation of the governing verdict's sha to the PR head oid.

    ``none`` (no verdict), ``unbound`` (verdict names no sha, so it applies to
    any head), ``current`` (sha matches the head), ``older`` (sha differs) or
    ``unknown`` (verdict names a sha but the PR head oid is missing).
    """
    verdict, sha = review_verdict_detail(pr)
    if verdict == "NONE":
        return "none"
    if not sha:
        return "unbound"
    head = str(pr.get("headRefOid") or "").strip().lower()
    if not head:
        return "unknown"
    return "current" if _sha_matches(sha, head) else "older"
