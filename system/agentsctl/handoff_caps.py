"""Cap handoff payloads at the supervisor boundary (SI-044).

A child may write a multi-kilobyte summary or delegation body; the receiving
agent pays for every byte of it when the message is injected into its prompt.
Cap those two fields where the supervisor accepts the result, spill the full
text to a run artifact, and leave a marker so the receiver can still retrieve
it. ``questions`` is the decision channel and is never capped.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

SUMMARY_LIMIT = 1200
BODY_LIMIT = 4000

_MARKER_RE = re.compile(r"\[truncated: \d+ chars; full text at .+\]$")


def _spill(text: str, limit: int, path: Path) -> tuple[str, int]:
    """Write ``text`` to ``path`` and return the capped text plus its length."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    marker = f"[truncated: {len(text)} chars; full text at {path.resolve()}]"
    head_len = max(0, limit - len(marker) - 1)
    head = text[:head_len].rstrip()
    capped = f"{head}\n{marker}" if head else marker
    # A pathological path can make the marker longer than the limit; never
    # return more than the limit even then.
    return capped[:limit], len(text)


def cap_result(result: Any, out_dir: str | Path) -> list[dict]:
    """Cap ``summary`` and ``next_actions[].body`` in place on ``result``.

    Returns one record per capped field with the original/delivered lengths and
    the artifact path. Records are empty when the payload already fits, so a
    second pass over the same result is a no-op.
    """
    spill_dir = Path(out_dir) / "handoff"
    records: list[dict] = []

    summary = result.summary or ""
    if len(summary) > SUMMARY_LIMIT:
        path = spill_dir / "summary.txt"
        capped, original = _spill(summary, SUMMARY_LIMIT, path)
        result.summary = capped
        result.artifacts.append(
            {
                "type": "file",
                "url": str(path.resolve()),
                "description": (
                    f"Full untruncated summary ({original} chars); "
                    f"delivered capped at {SUMMARY_LIMIT} chars (SI-044)"
                ),
            }
        )
        records.append(
            {
                "field": "summary",
                "original_chars": original,
                "delivered_chars": len(capped),
                "path": str(path.resolve()),
            }
        )

    for index, action in enumerate(result.next_actions):
        body = action.get("body") or ""
        if len(body) <= BODY_LIMIT or _MARKER_RE.search(body):
            continue
        path = spill_dir / f"action-{index}.txt"
        capped, original = _spill(body, BODY_LIMIT, path)
        action["body"] = capped
        result.artifacts.append(
            {
                "type": "file",
                "url": str(path.resolve()),
                "description": (
                    f"Full untruncated next_actions[{index}].body ({original} chars) "
                    f"for {action.get('to')}: {action.get('subject')}; "
                    f"delivered capped at {BODY_LIMIT} chars (SI-044)"
                ),
            }
        )
        records.append(
            {
                "field": f"next_actions[{index}].body",
                "to": action.get("to"),
                "original_chars": original,
                "delivered_chars": len(capped),
                "path": str(path.resolve()),
            }
        )

    return records
