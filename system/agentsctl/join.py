"""Fan-in / join primitive (P6).

A decomposed request has no completion barrier: the parent dispatches children
and exits, and nothing rolls their outcomes up. When a message belongs to a join
group (`refs.join: "required"` on the child or on its parent) and every child of
that parent is terminal, the supervisor enqueues **exactly one** `report` to the
parent's recipient with each child's state and artifact pointers.

The roll-up is idempotent per parent (`join:<parent_id>`), so whichever actor
notices the group is complete (the last child's finalization or the supervisor
sweep) creates it, and a retry, re-finalization or `agentsctl work join
--parent` never duplicates it.
"""

from __future__ import annotations

import json
from typing import Any, Mapping

from . import db, inbox
from .models import Envelope, ValidationError

TERMINAL = frozenset(inbox.TERMINAL_STATES)
JOIN_KEYS = ("join",)
MAX_ARTIFACTS_PER_CHILD = 3


def _refs(row: Any) -> dict:
    if row is None:
        return {}
    try:
        value = json.loads(row["refs_json"] or "{}")
    except (KeyError, TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _child_rows(conn, parent_id: str) -> list[Any]:
    return conn.execute(
        "SELECT * FROM messages WHERE parent_id = ? ORDER BY created_at ASC, id ASC",
        (parent_id,),
    ).fetchall()


def _latest_result(conn, message_id: str) -> dict:
    row = conn.execute(
        "SELECT result_json FROM runs WHERE message_id = ? ORDER BY started_at DESC, id DESC LIMIT 1",
        (message_id,),
    ).fetchone()
    if row is None or not row["result_json"]:
        return {}
    try:
        data = json.loads(row["result_json"])
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _artifact_urls(result: Mapping[str, Any]) -> list[str]:
    urls: list[str] = []
    for item in result.get("artifacts") or []:
        if not isinstance(item, Mapping):
            continue
        url = str(item.get("url") or "").strip()
        if url:
            urls.append(url)
        if len(urls) >= MAX_ARTIFACTS_PER_CHILD:
            break
    return urls


def join_kind(*refs_sets: Mapping[str, Any]) -> str:
    """`required` when any refs set declares it, else `optional` or `none`."""
    kind = "none"
    for refs in refs_sets:
        value = str((refs or {}).get("join") or "").strip().lower()
        if value == "required":
            return "required"
        if value:
            kind = value
    return kind


def status(conn, parent_id: str) -> dict | None:
    """Read-only join state for one parent (what `work join --parent` prints)."""
    parent = conn.execute("SELECT * FROM messages WHERE id = ?", (parent_id,)).fetchone()
    if parent is None:
        return None
    child_rows = _child_rows(conn, parent_id)
    children = []
    for row in child_rows:
        result = _latest_result(conn, row["id"])
        children.append(
            {
                "id": row["id"],
                "recipient": row["recipient"],
                "subject": row["subject"],
                "state": row["state"],
                "artifacts": _artifact_urls(result),
            }
        )
    complete = bool(children) and all(item["state"] in TERMINAL for item in children)
    existing = conn.execute(
        "SELECT id FROM messages WHERE idempotency_key = ?", (f"join:{parent_id}",)
    ).fetchone()
    return {
        "parent": parent_id,
        "recipient": parent["recipient"],
        "join": join_kind(_refs(parent), *[_refs(row) for row in child_rows]),
        "complete": complete,
        "children": children,
        "rollup": existing["id"] if existing is not None else None,
    }


def _body(info: Mapping[str, Any]) -> str:
    lines = [f"parent: {info['parent']}", "children:"]
    for child in info["children"]:
        artifacts = ", ".join(child["artifacts"]) or "(none)"
        lines.append(
            f"- {child['id']} {child['recipient']} state={child['state']} "
            f"subject={child['subject']!r} artifacts: {artifacts}"
        )
    counts: dict[str, int] = {}
    for child in info["children"]:
        counts[child["state"]] = counts.get(child["state"], 0) + 1
    summary = ", ".join(f"{state}={count}" for state, count in sorted(counts.items()))
    lines.append(f"states: {summary}")
    return "\n".join(lines)


def rollup(conn, org, mailbox, parent_id: str) -> str | None:
    """Enqueue the one join report for ``parent_id`` when the group is done.

    Returns the created (or already existing) message id, or None when the
    parent is unknown, the group is not a `required` join, or children are still
    in flight.
    """
    info = status(conn, parent_id)
    if info is None or info["join"] != "required" or not info["complete"]:
        return None
    if info["rollup"]:
        return info["rollup"]
    try:
        created = inbox.enqueue(
            conn,
            Envelope(
                to=info["recipient"],
                sender="supervisor",
                type="report",
                subject=f"[JOIN] {parent_id} children complete",
                body=_body(info),
                project=None,
                priority="normal",
                root_id=parent_id,
                reply_to=parent_id,
                expects_reply=False,
                idempotency_key=f"join:{parent_id}",
                refs={
                    "join": "rollup",
                    "parent": parent_id,
                    "children": [child["id"] for child in info["children"]],
                },
            ),
            mailbox,
            list(getattr(org, "agents", {}) or {}),
            org=org,
        )
    except (ValidationError, ValueError) as exc:  # noqa: BLE001 - never break a run
        db.audit(conn, "supervisor", "join.failed", parent_id, {"error": str(exc)})
        return None
    db.audit(
        conn,
        "supervisor",
        "join.rollup",
        parent_id,
        {"rollup": created, "children": [child["id"] for child in info["children"]]},
    )
    return created


def maybe_rollup(conn, org, mailbox, message: Any) -> str | None:
    """Trigger for one finalized message: roll up its parent when it is a join.

    The join marker may sit on any child (`refs.join: required`) or on the
    parent; `rollup()` decides from the whole group, so a marker on a child
    that is not the last to finish still triggers when the group completes.
    """
    try:
        parent_id = message["parent_id"]
    except (KeyError, IndexError, TypeError):
        return None
    if not parent_id:
        return None
    return rollup(conn, org, mailbox, str(parent_id))


_JOIN_REFS_SQL = """refs_json LIKE '%"join"%'"""


def sweep(conn, org, mailbox) -> list[str]:
    """Roll up every complete required group the per-child hook missed.

    Cancel and reap move a child straight to a terminal state without the
    runner's finalization hook, so the supervisor sweeps candidates each tick.
    Idempotent: `rollup()` returns None once the group already has its report.
    """
    candidates = conn.execute(
        f"""
        SELECT DISTINCT c.parent_id AS parent_id
          FROM messages c
         WHERE c.parent_id IS NOT NULL AND {_JOIN_REFS_SQL}
        UNION
        SELECT p.id AS parent_id
          FROM messages p
         WHERE {_JOIN_REFS_SQL}
           AND EXISTS (SELECT 1 FROM messages c WHERE c.parent_id = p.id)
        """
    ).fetchall()
    created: list[str] = []
    for row in candidates:
        parent_id = row["parent_id"]
        info = status(conn, parent_id)
        if (
            info is None
            or info["join"] != "required"
            or not info["complete"]
            or info["rollup"]
        ):
            continue
        message_id = rollup(conn, org, mailbox, parent_id)
        if message_id:
            created.append(message_id)
    if created:
        db.audit(conn, "supervisor", "join.sweep", None, {"rollups": created})
    return created
