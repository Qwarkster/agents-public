"""Machine-checkable owner routing (P5, warn-only for this release).

`org/ROLES.md` states who owns which kind of work in prose (rules 1-16). This
module reads `system/config/routing.json` (recipient -> allowed task categories,
plus `execute: false` for roles that never implement) and classifies one
`next_actions` entry from an explicit `category`, its type, then its
subject/body. A mismatch is a **warning**: the supervisor records
`reason=routing` in the run summary and audit log and still dispatches the
action. Nothing here blocks real work in this release.

An explicit `category` in the action wins when it names a known category, so a
dispatcher can state the intent directly. Self-improvement review-pass
dispatches and docs-only merge dispatches are classified into a category the
recipient owns (research/implement/... for a review pass, review for a docs-only
merge) instead of matching the "review"/"implement" keywords in their prose.

An unknown recipient is not this module's business: `_enqueue_actions` already
drops it with `action.unknown_agent`, and that must not regress. A recipient
absent from the table is likewise unchecked.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Mapping

ROUTING_FILENAME = "routing.json"

# Ordered: the first match wins. Review/triage/roles/research/deploy are
# checked before the broad implement pattern so "review the PR fix" is a review.
CATEGORY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "roles",
        re.compile(
            r"\b(role|roles|roster|staffing|capacity|catalog|capabilit(?:y|ies)|"
            r"agent\s+definition)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "review",
        re.compile(
            r"\b(review|verdict|approve|approval|changes\s+requested|pre-?merge|"
            r"sign[\s-]?off|look\s+over\s+the\s+(?:diff|pr))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "deploy",
        re.compile(
            r"\b(deploy|deployment|release|rollback|restart\s+(?:the\s+)?(?:supervisor|panel|web)|"
            r"service\s+unit|systemd)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "scout",
        re.compile(
            r"\b(scout|bounded\s+recon\w*|where\s+is\s+\w+\s+defined|"
            r"which\s+files\s+reference)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "research",
        re.compile(
            r"\b(research|investigate|survey|compar(?:e|ison)|options\s+analysis|"
            r"external\s+evidence|source\s+verification|brief)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "triage",
        re.compile(
            r"\b(triage|decompos\w*|break\s+(?:it\s+)?down|scope\s+the|plan\s+the|"
            r"work\s+decomposition)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "test",
        re.compile(
            r"\b(run\s+(?:the\s+)?(?:test|suite|tests)|test\s+run|qa\s+run|"
            r"verification\s+run|pytest\s+run)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "implement",
        re.compile(
            r"\b(implement|fix|bug|patch|refactor|write\s+(?:the\s+)?code|code\s+the|"
            r"commit|branch|pull\s+request|open\s+a\s+pr|add\s+(?:a\s+)?(?:feature|test|endpoint)|"
            r"build|migrate|port\s+the|change\s+the\s+code|edit\s+the\s+code)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "report",
        re.compile(
            r"\b(report|standup|summary|summari[sz]e|status\s+update|metrics|"
            r"account\s+for)\b",
            re.IGNORECASE,
        ),
    ),
)

EXECUTION_CATEGORIES = frozenset({"implement", "test", "deploy"})
KNOWN_CATEGORIES = frozenset(
    {
        "implement",
        "review",
        "research",
        "report",
        "triage",
        "roles",
        "deploy",
        "scout",
        "info",
        "test",
        "other",
    }
)
REVIEW_PASS_CATEGORIES = ("research", "implement", "triage", "report", "other")
REVIEW_PASS_RE = re.compile(r"\breview[\s-]pass\b", re.IGNORECASE)
DOCS_ONLY_RE = re.compile(r"\bdocs[\s-]only\b", re.IGNORECASE)
MERGE_RE = re.compile(r"\bmerge\b", re.IGNORECASE)


def table_path(org_source: Any) -> Path | None:
    """`routing.json` next to the org config, or None when unavailable."""
    if org_source is None:
        return None
    try:
        return Path(org_source).with_name(ROUTING_FILENAME)
    except (TypeError, ValueError):
        return None


def load_table(org_source: Any) -> dict | None:
    """Parse the routing table; None when the file is missing or malformed."""
    path = table_path(org_source)
    if path is None:
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("recipients"), dict):
        return None
    return data


def allowed_for(table: Mapping[str, Any] | None, recipient: str) -> set[str]:
    """Categories a recipient may own in ``table`` (empty when unchecked)."""
    if not table:
        return set()
    entry = (table.get("recipients") or {}).get(recipient)
    if not isinstance(entry, Mapping):
        return set()
    allowed = entry.get("allowed")
    return {str(item) for item in allowed} if isinstance(allowed, list) else set()


def _explicit_category(action: Mapping[str, Any]) -> str | None:
    raw = action.get("category")
    if not isinstance(raw, str):
        return None
    category = raw.strip().lower()
    return category if category in KNOWN_CATEGORIES else None


def _is_review_pass(action: Mapping[str, Any]) -> bool:
    subject = str(action.get("subject") or "")
    if REVIEW_PASS_RE.search(subject):
        return True
    body = str(action.get("body") or "")[:500]
    return bool(
        REVIEW_PASS_RE.search(body)
        and "self-improvement" in f"{subject} {body}".lower()
    )


def _is_docs_only_merge(action: Mapping[str, Any]) -> bool:
    subject = str(action.get("subject") or "")
    return bool(DOCS_ONLY_RE.search(subject) and MERGE_RE.search(subject))


def _review_pass_category(allowed: set[str] | None) -> str:
    """The recipient-owned category for a self-improvement review-pass dispatch."""
    if not allowed:
        return "report"
    if "any" in allowed:
        return REVIEW_PASS_CATEGORIES[0]
    for candidate in REVIEW_PASS_CATEGORIES:
        if candidate in allowed:
            return candidate
    return "other"


def category_for(action: Mapping[str, Any], *, allowed: set[str] | None = None) -> str:
    """Best-effort category for one ``next_actions`` entry.

    An explicit known ``category`` wins. A self-improvement review-pass dispatch
    is classified into the recipient's owned category (or ``report`` without a
    recipient), and a docs-only merge dispatch is a policy review rather than
    implement work. Otherwise the declared message type wins for the
    unambiguous kinds; the subject is matched first (it states the intent),
    then the body's first 500 characters so a long paste cannot dominate the
    classification.
    """
    explicit = _explicit_category(action)
    if explicit is not None:
        return explicit
    kind = str(action.get("type") or "").lower()
    if kind == "review_request":
        return "review"
    if kind in {"report", "info", "ack"}:
        return "report"
    if _is_review_pass(action):
        return _review_pass_category(allowed)
    if _is_docs_only_merge(action):
        return "review"
    subject = str(action.get("subject") or "")
    body = str(action.get("body") or "")[:500]
    for category, pattern in CATEGORY_PATTERNS:
        if pattern.search(subject):
            return category
    for category, pattern in CATEGORY_PATTERNS:
        if pattern.search(body):
            return category
    return "other"


def violation(table: Mapping[str, Any] | None, recipient: str, action: Mapping[str, Any]) -> str | None:
    """Return a one-line routing reason, or None when the action fits."""
    if not table:
        return None
    entry = (table.get("recipients") or {}).get(recipient)
    if not isinstance(entry, Mapping):
        return None
    allowed = allowed_for(table, recipient)
    category = category_for(action, allowed=allowed)
    if entry.get("execute") is False and category in EXECUTION_CATEGORIES:
        return f"{recipient} may not execute {category} work (execute: false)"
    if "any" not in allowed and category not in allowed:
        return f"{recipient} does not own {category} work"
    return None
