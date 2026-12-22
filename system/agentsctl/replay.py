"""Replay an earlier attempt's conversation into a fresh session (SI-037).

A native ``--resume`` carries every turn of the thread. When the supervisor
starts a *fresh* session - the first attempt, ``AGENTS_SESSION_RESUME=never``,
or a ``session.reset`` after a loop kill, a provider thinking-400, a timeout or
a replay rejection - the CLI has no conversation to continue from. The stored
``events`` rows are that conversation, so they are handed to
``prompts.build_prompt(history=...)``, which stubs old tool payloads before
injection. The transcript on disk stays complete: only what is injected is
compacted.
"""

from __future__ import annotations

import json
import sqlite3

#: Events that carry conversation. Stream deltas, model bookkeeping and session
#: lifecycle lines are not replayable context (and are mostly noise).
REPLAY_EVENT_TYPES = (
    "user.message",
    "assistant.message",
    "tool.execution_start",
    "tool.execution_complete",
)

#: Hard cap on replayed events. Compaction stubs old tool payloads but keeps
#: assistant text, so a very long thread still costs bytes; the tail is kept and
#: the thread's first user message is pinned ahead of it.
DEFAULT_MAX_EVENTS = 400


def history_for(
    conn: sqlite3.Connection,
    message_id: str,
    *,
    exclude_run_id: str | None = None,
    max_events: int = DEFAULT_MAX_EVENTS,
) -> list[dict]:
    """Stored conversation of earlier attempts on ``message_id``, oldest first.

    Every prior run counts: a run that resumed the native session added turns to
    the same conversation, which is how a resumed CLI session would see them.
    ``exclude_run_id`` keeps the current attempt out of its own replay (its
    events do not exist yet at prompt-build time, but a rebuild must stay safe).

    Returns ``[]`` when the message has no earlier attempt or the tables are
    missing, so a first run is byte-identical to the unwired runner.
    """
    if not message_id:
        return []
    placeholders = ",".join("?" for _ in REPLAY_EVENT_TYPES)
    try:
        rows = conn.execute(
            f"""
            SELECT e.payload
            FROM events e
            JOIN runs r ON r.id = e.run_id
            WHERE r.message_id = ?
              AND e.type IN ({placeholders})
              AND (? IS NULL OR e.run_id != ?)
            ORDER BY r.started_at, r.id, e.seq
            """,
            (message_id, *REPLAY_EVENT_TYPES, exclude_run_id, exclude_run_id),
        ).fetchall()
    except sqlite3.Error:
        return []

    events: list[dict] = []
    for row in rows:
        payload = row[0] if not isinstance(row, sqlite3.Row) else row["payload"]
        try:
            event = json.loads(payload or "{}")
        except (TypeError, ValueError):
            continue
        if isinstance(event, dict) and event.get("type"):
            events.append(event)
    return _bounded(events, max_events)


def _bounded(events: list[dict], max_events: int) -> list[dict]:
    """Cap the replay to the most recent ``max_events``, pinning the first ask."""
    limit = max(1, int(max_events or 0))
    if len(events) <= limit:
        return events
    first_user = next(
        (
            (index, event)
            for index, event in enumerate(events)
            if event.get("type") == "user.message"
        ),
        None,
    )
    if first_user is None:
        return events[-limit:]
    kept = events[-limit:]
    if first_user[0] >= len(events) - limit:
        return kept
    tail = kept[-(limit - 1) :] if limit > 1 else []
    return [first_user[1], *tail]
