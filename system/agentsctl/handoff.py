"""Pre-compaction handoff (SI-097).

:func:`context_budget.compact_history` (SI-037) replaces tool payloads older
than the replay window with one-line stubs. That keeps the prompt small, but the
evidence an agent derived its plan from is what gets dropped, so a long run can
lose the thread right when its transcript is trimmed. This module is the
companion: just before a compaction rewrites anything, it distils the transcript
into a short handoff (goal, decisions, next step, files touched) and writes it
under ``runtime/handoff``; the next prompt build for the same thread injects
that text ahead of the replayed history.

``compact.pre`` is a lifecycle event (see :mod:`agentsctl.hooks`): it fires once
per compaction, carries the composed text in its payload, and a hook that prints
non-empty stdout overrides what gets written. Everything here is best effort —
a handoff problem is recorded in the prompt metadata and never fails a build.

Distinct from SI-047 (journal digests, durable memory) and SI-070 (partial
results on stop): the handoff is prompt context for a live run only.
"""

from __future__ import annotations

import re
from pathlib import Path

# Prompt bytes the handoff may add. 0 disables composition, injection and the
# compact.pre hook, which is the reversible off switch.
DEFAULT_HANDOFF_BYTES = 1200
MAX_FILES = 8
INJECT_HEADING = "# Handoff from earlier compaction"

# Tools whose arguments name a file the agent touched.
EDIT_TOOL_NAMES = frozenset(
    {
        "edit",
        "write",
        "create",
        "apply_patch",
        "edit_file",
        "write_file",
        "str_replace",
        "multi_edit",
        "notebook_edit",
    }
)
PATH_KEYS = ("path", "file_path", "filePath", "notebook_path", "filename", "file")


def max_bytes(settings=None, limits: dict | None = None) -> int:
    """Handoff budget: org.json ``limits`` first, then the settings default."""
    org_limit = (limits or {}).get("context_handoff_bytes")
    if org_limit is None:
        org_limit = getattr(settings, "context_handoff_bytes", DEFAULT_HANDOFF_BYTES)
    try:
        return max(0, int(org_limit))
    except (TypeError, ValueError):
        return DEFAULT_HANDOFF_BYTES


def path_for(home, agent_name: str, root_id: str | None) -> Path:
    """Stable per-thread handoff path: ``runtime/handoff/<agent>--<root>.md``.

    The thread root is stable across a follow-up run, which is what lets the
    next prompt build find the text the previous one wrote.
    """
    stem = _slug(f"{agent_name}--{root_id or 'thread'}")
    return Path(home) / "runtime" / "handoff" / f"{stem}.md"


def _slug(text: object) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", str(text or "")).strip("-")
    return cleaned or "thread"


def _content(event: dict) -> str:
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    content = data.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = [
            block.get("text")
            for block in content
            if isinstance(block, dict) and isinstance(block.get("text"), str)
        ]
        return " ".join(parts).strip()
    if isinstance(content, dict):
        text = content.get("text") or content.get("content")
        return text.strip() if isinstance(text, str) else ""
    return ""


def _one_line(text: str, limit: int) -> str:
    collapsed = " ".join(str(text or "").split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: max(0, limit - 1)].rstrip() + "…"


def files_touched(events: list[dict], limit: int = MAX_FILES) -> list[str]:
    """Paths named by the most recent edit/write tool calls, deduped, oldest first."""
    seen: list[str] = []
    for event in events or []:
        if event.get("type") not in ("tool.execution_start", "tool.execution_complete"):
            continue
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        tool = str(data.get("toolName") or data.get("name") or "").lower()
        if tool not in EDIT_TOOL_NAMES:
            continue
        arguments = data.get("arguments")
        holder = arguments if isinstance(arguments, dict) else data
        for key in PATH_KEYS:
            value = holder.get(key)
            if isinstance(value, str) and value.strip():
                if value.strip() not in seen:
                    seen.append(value.strip())
                break
    return seen[-limit:] if limit > 0 else []


def compose(events: list[dict], *, limit: int = DEFAULT_HANDOFF_BYTES) -> str:
    """Four-line handoff derived from the transcript. Deterministic, no model.

    Goal comes from the first user message; decisions and next step from the
    last two assistant messages (older then newer); files touched from the
    edit/write calls the run made. Missing pieces are labelled, never invented.
    """
    if limit <= 0:
        return ""
    replies = [
        _content(event)
        for event in events or []
        if event.get("type") == "assistant.message"
    ]
    replies = [text for text in replies if text]
    goal = next(
        (
            _content(event)
            for event in events or []
            if event.get("type") == "user.message" and _content(event)
        ),
        "",
    )
    decisions = replies[-2] if len(replies) > 1 else ""
    next_step = replies[-1] if replies else ""
    files = files_touched(events)
    body = "\n".join(
        [
            f"Goal: {_one_line(goal, 300) or '(not captured)'}",
            f"Decisions: {_one_line(decisions, 300) or '(not captured)'}",
            f"Next step: {_one_line(next_step, 300) or '(not captured)'}",
            f"Files touched: {', '.join(files) or '(none recorded)'}",
        ]
    )
    if len(body) <= limit:
        return body
    return body[: max(0, limit - 1)].rstrip() + "…"


def block(text: str) -> str:
    """The prompt section re-injecting a stored handoff."""
    body = str(text or "").strip()
    if not body:
        return ""
    return f"\n{INJECT_HEADING}\n\n{body}\n"


def write(path: Path | None, text: str) -> int:
    """Persist the handoff atomically; returns bytes written (0 on skip/failure)."""
    body = str(text or "").strip()
    if path is None or not body:
        return 0
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(body + "\n", encoding="utf-8")
        tmp.replace(path)
        return len(body.encode("utf-8"))
    except OSError:
        return 0


def read(path: Path | None, *, consume: bool = True, limit: int = DEFAULT_HANDOFF_BYTES) -> str:
    """Read a stored handoff; by default it is consumed so it injects once."""
    if path is None:
        return ""
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    if consume:
        try:
            path.unlink()
        except OSError:
            pass
    if limit > 0 and len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text
