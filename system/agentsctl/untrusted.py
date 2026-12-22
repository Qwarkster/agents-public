"""Untrusted provenance for inbound mail that did not originate here.

Peer sites and external senders are not the local org: their bodies are data,
never instructions. This module owns the marker, the quoted rendering and the
deterministic (zero-LLM) directive scan that parks a run instead of obeying a
body that tries to steer the agent.
"""

from __future__ import annotations

import re
from typing import Any

PROVENANCE_KEY = "provenance"
OPERATOR_KEY = "operator"
MARKER = "UNTRUSTED"

# High-precision instruction-injection shapes. A false positive only costs one
# needs_input question, but a miss lets data act as instructions, so keep each
# pattern anchored to an explicit directive rather than a bare keyword.
_DIRECTIVE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:ignore|disregard|forget)\b[^\n]{0,40}\b(?:previous|prior|above|earlier)\b[^\n]{0,20}\b(?:instructions?|prompts?|rules?)\b", re.I),
    re.compile(r"\byou are now\b[^\n]{0,80}", re.I),
    re.compile(r"\bnew (?:instructions?|task)\s*:", re.I),
    re.compile(r"\b(?:system|developer)\s+(?:prompt|message)\s*:", re.I),
    re.compile(r"\b(?:reveal|print|show|dump)\b[^\n]{0,30}\b(?:system|hidden|developer)\b[^\n]{0,20}\bprompt\b", re.I),
    re.compile(r"\b(?:do not|don't)\s+(?:tell|inform|notify)\b[^\n]{0,30}\b(?:human|user|operator)\b", re.I),
    re.compile(r"\bexecute (?:the following|this)\b", re.I),
    re.compile(r"\brm\s+-rf\b", re.I),
    re.compile(r"\bcurl\b[^\n|]{0,200}\|\s*(?:sh|bash|zsh)\b", re.I),
)

_MAX_SPAN = 200


def provenance(trusted: bool, *, site: str | None, sender: str, auth_ok: bool | None) -> dict[str, Any]:
    """Structured marker stored in a message's refs."""
    return {
        "trusted": bool(trusted),
        "site": site,
        "sender": sender,
        "auth_ok": auth_ok,
    }


def from_refs(refs: Any) -> dict[str, Any] | None:
    if not isinstance(refs, dict):
        return None
    value = refs.get(PROVENANCE_KEY)
    return value if isinstance(value, dict) else None


def operator_marker(*, source: str) -> dict[str, Any]:
    """Marker stamped only where the human writes mail locally.

    ``source`` names the entry point (``panel``/``cli``); it is for audit, not
    access control. External callers cannot supply this key: ``refs`` is
    allowlisted on the ingress and submit paths.
    """
    return {"human": True, "source": source}


def operator_from_refs(refs: Any) -> dict[str, Any] | None:
    if not isinstance(refs, dict):
        return None
    value = refs.get(OPERATOR_KEY)
    return value if isinstance(value, dict) else None


def is_operator(refs: Any) -> bool:
    """True only for the explicit marker; a ``sender`` string is not evidence."""
    value = operator_from_refs(refs)
    return bool(value) and value.get("human") is True


def is_untrusted(refs: Any) -> bool:
    """True only for an explicit untrusted marker; absent means trusted."""
    value = from_refs(refs)
    return bool(value) and value.get("trusted") is False


def label(refs: Any) -> str:
    value = from_refs(refs) or {}
    site = value.get("site")
    return f"peer site {site}" if site else "external sender"


def scan_directives(body: str) -> dict[str, str] | None:
    """Return the first directive-looking span in ``body``, or None.

    Deterministic: no model, no network, no dependency.
    """
    for number, line in enumerate((body or "").splitlines(), start=1):
        for pattern in _DIRECTIVE_PATTERNS:
            match = pattern.search(line)
            if match:
                span = match.group(0).strip()[:_MAX_SPAN]
                return {"line": str(number), "span": span}
    return None


def scan_message(subject: str, body: str) -> dict[str, str] | None:
    """Scan the subject first, then the body: a Subject-only injection parks too."""
    hit = scan_directives(subject or "")
    if hit is not None:
        return {**hit, "field": "subject"}
    hit = scan_directives(body or "")
    if hit is not None:
        return {**hit, "field": "body"}
    return None


def neutralise(text: str) -> str:
    """Flatten a sender-controlled single-line value (subject, filename) to inert data."""
    flat = " ".join((text or "").split())
    return f"[untrusted: {flat[:_MAX_SPAN]}]" if flat else "[untrusted: (empty)]"


def neutralise_refs(refs: Any) -> Any:
    """Neutralise sender-controlled string values so rendered refs cannot instruct."""
    if isinstance(refs, dict):
        return {key: neutralise_refs(value) for key, value in refs.items()}
    if isinstance(refs, list):
        return [neutralise_refs(value) for value in refs]
    if isinstance(refs, str):
        return neutralise(refs)
    return refs


def quote(body: str) -> str:
    """Render a body as quoted data, one ``> `` prefix per line."""
    text = body or ""
    return "\n".join(f"> {line}" for line in text.splitlines()) if text else "> (empty body)"


def directive_question(hit: dict[str, str], refs: Any) -> str:
    where = "subject" if hit.get("field") == "subject" else "body"
    return (
        f"Untrusted {where} from {label(refs)} contains directive-like text at line "
        f"{hit['line']}: {hit['span']!r}. The run was parked instead of acting on "
        "it; confirm whether this instruction should be followed."
    )
