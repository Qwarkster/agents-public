"""Subject hygiene for agent email.

Replies carry a protocol tag and the ticket id of the hop that produced them.
Nothing else from an inbound subject's tag/id prefix may survive, or each
round-trip prepends another id and the subject grows without bound.
"""

from __future__ import annotations

import re

TITLE_LIMIT = 80
ELLIPSIS = "..."

_REPLY_PREFIX_RE = re.compile(r"^\s*((re|fw|fwd)\s*:\s*)+", re.IGNORECASE)
_AGENTS_PREFIX_RE = re.compile(r"^\s*\[agents\]\s*", re.IGNORECASE)
_TAG_TOKEN_RE = re.compile(r"^\[\s*[A-Za-z0-9_-]+\s*\]$")
_TICKET_TOKEN_RE = re.compile(
    r"^(?:msg[_-][A-Za-z0-9]+|ticket[_-][A-Za-z0-9]+|task[_-][A-Za-z0-9]+)$",
    re.IGNORECASE,
)


def strip_subject_prefixes(subject: str) -> str:
    """Drop leading Re:/Fwd:, [agents], [TAG]s and ticket-id tokens."""
    value = _REPLY_PREFIX_RE.sub("", subject or "")
    value = _AGENTS_PREFIX_RE.sub("", value)
    tokens = value.split()
    while tokens and (_TAG_TOKEN_RE.match(tokens[0]) or _TICKET_TOKEN_RE.match(tokens[0])):
        tokens.pop(0)
    return " ".join(tokens).strip()


def cap_title(title: str, limit: int = TITLE_LIMIT) -> str:
    """Bound a human title, marking truncation with an ellipsis."""
    value = (title or "").strip() or "(no subject)"
    if len(value) <= limit:
        return value
    if limit <= len(ELLIPSIS):
        return value[:limit]
    return value[: limit - len(ELLIPSIS)].rstrip() + ELLIPSIS


def subject_title(subject: str, limit: int = TITLE_LIMIT) -> str:
    """The human part of an inbound subject: no tags, no ticket ids, bounded."""
    return cap_title(strip_subject_prefixes(subject), limit)


def reply_subject(tag: str, ticket_id: str | None, subject: str) -> str:
    """One tag, this hop's ticket id and the bounded human title."""
    parts = [f"[{tag}]"]
    if ticket_id:
        parts.append(ticket_id)
    parts.append(subject_title(subject))
    return " ".join(parts)


def digest_subject(tag: str, count: int, title: str = "") -> str:
    """A digest subject that counts tickets instead of listing their ids."""
    parts = [f"[{tag}]", f"{max(int(count), 0)} tickets"]
    if title:
        parts.append(subject_title(title))
    return " ".join(parts)
