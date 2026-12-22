"""Trim quoted thread history and run-context boilerplate from a message body.

SI-039: inbox bodies re-send long quoted prior-thread blocks and, when an agent
echoes its own run context, the same preamble on every run. The prompt gets a
trimmed copy; the stored message row is never modified. The full body stays one
``agentsctl show <msg> --full-body`` away.

Trimming is conservative: a short body, or a body whose visible content would
mostly disappear, is injected unchanged. Nothing here raises.
"""

from __future__ import annotations

import re

MIN_TRIM_BYTES = 400
MIN_ACTIONABLE_CHARS = 120
MIN_ACTIONABLE_RATIO = 0.20
MIN_SAVED_BYTES = 48

# Headings the supervisor writes into every prompt. A body that repeats them is
# quoting the run preamble, not asking for something new.
PREAMBLE_HEADINGS = {
    "Run context",
    "Checkout rules",
    "Org context",
    "Org tooling",
    "Output contract (required)",
    "Memory",
    "Output path",
}

_QUOTE = re.compile(r"^\s*>")
_ON_WROTE = re.compile(r"(?i)^On\b.{0,200}\bwrote:\s*$")
_SEPARATOR = re.compile(
    r"^(?:-{3,}\s*(?:Original Message|Forwarded message)\s*-*|_{10,}|Begin forwarded message:)\s*$",
    re.I,
)
_HEADING = re.compile(r"^(#{1,3})\s+(.+?)\s*$")


def _is_quote(line: str) -> bool:
    return bool(_QUOTE.match(line))


def _quote_run(lines: list[str], start: int) -> tuple[int, int]:
    """Return ``(end, quoted_lines)`` for the quote block starting at ``start``."""
    index = start
    quoted = 0
    while index < len(lines):
        if _is_quote(lines[index]):
            quoted += 1
            index += 1
            continue
        # A blank line inside a still-quoted block belongs to the quote.
        if not lines[index].strip() and index + 1 < len(lines) and _is_quote(lines[index + 1]):
            index += 1
            continue
        break
    return index, quoted


def _block_end(lines: list[str], start: int, level: int) -> int:
    """End of a preamble block: next heading at or above ``level``."""
    index = start + 1
    while index < len(lines):
        heading = _HEADING.match(lines[index])
        if heading and len(heading.group(1)) <= level and heading.group(2) not in PREAMBLE_HEADINGS:
            return index
        index += 1
    return len(lines)


def _actionable_chars(lines: list[str]) -> int:
    return sum(
        len(line.strip())
        for line in lines
        if line.strip() and not line.strip().startswith("[quoted prior thread trimmed")
        and not line.strip().startswith("[run-context boilerplate trimmed")
    )


def _marker(kind: str, lines: int, message_id: str | None) -> str:
    suffix = f"; full body: agentsctl show {message_id} --full-body" if message_id else ""
    return f"[{kind} trimmed: {lines} lines{suffix}]"


def trim_body(body: str, *, message_id: str | None = None) -> tuple[str, dict]:
    """Return ``(injected_body, stats)`` for one stored body.

    ``stats`` always carries ``message_original_bytes``, ``message_bytes`` and
    ``message_stripped_bytes`` so the caller can record the delta.
    """
    original = body or ""
    original_bytes = len(original.encode("utf-8"))
    stats = {
        "message_original_bytes": original_bytes,
        "message_bytes": original_bytes,
        "message_stripped_bytes": 0,
        "message_trimmed": False,
        "message_quoted_blocks": 0,
        "message_boilerplate_blocks": 0,
    }
    if original_bytes < MIN_TRIM_BYTES:
        return original, stats

    lines = original.splitlines()
    kept: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        stripped = line.strip()

        if _ON_WROTE.match(stripped):
            end, quoted = _quote_run(lines, index + 1)
            if quoted:
                kept.append(_marker("quoted prior thread", quoted, message_id))
                stats["message_quoted_blocks"] += 1
                index = end
                continue
            index += 1
            continue

        if _SEPARATOR.match(stripped):
            end, quoted = _quote_run(lines, index + 1)
            if quoted:
                kept.append(_marker("quoted prior thread", quoted, message_id))
                stats["message_quoted_blocks"] += 1
                index = end
                continue
            index += 1
            continue

        if _is_quote(line):
            end, quoted = _quote_run(lines, index)
            kept.append(_marker("quoted prior thread", quoted, message_id))
            stats["message_quoted_blocks"] += 1
            index = end
            continue

        heading = _HEADING.match(line)
        if heading and heading.group(2) in PREAMBLE_HEADINGS:
            end = _block_end(lines, index, len(heading.group(1)))
            removed = [entry for entry in lines[index:end] if entry.strip()]
            kept.append(_marker("run-context boilerplate", len(removed), message_id))
            stats["message_boilerplate_blocks"] += 1
            index = end
            continue

        kept.append(line)
        index += 1

    trimmed = "\n".join(kept)
    if trimmed == original:
        return original, stats

    # Never trade the request away: keep the original when the visible content
    # falls below a floor or most of what was there is gone.
    before = _actionable_chars(lines)
    after = _actionable_chars(kept)
    if after < MIN_ACTIONABLE_CHARS or after < before * MIN_ACTIONABLE_RATIO:
        return original, stats

    trimmed_bytes = len(trimmed.encode("utf-8"))
    if trimmed_bytes >= original_bytes or original_bytes - trimmed_bytes < MIN_SAVED_BYTES:
        return original, stats
    stats.update(
        {
            "message_bytes": trimmed_bytes,
            "message_stripped_bytes": original_bytes - trimmed_bytes,
            "message_trimmed": True,
        }
    )
    return trimmed, stats
