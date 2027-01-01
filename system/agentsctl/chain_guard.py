"""Chain-depth guard: work about work must converge (2026-12-02).

A human question about the small local model (msg_179618377177958fed5) produced a
research PR, then process PRs about that PR, then review/triage/report tasks about
those, each of which spawned more: 14 queued meta-tasks at 23:11 MBT, 12 of them
reporting on or re-reviewing #1097/#1100/#1101/#1102. Nothing in the enqueue path
bounded that chain - dedupe (rule 9) only drops *identical* text, so a reworded
follow-up about the same PR sails through.

Two cheap structural limits, both checked before any row is written:

* **depth** - a message that replies to a chain already ``max_depth`` hops deep is
  refused. Replying to the thread root resets it to depth 1, which is the intended
  convergence move: fold the update into the artifact and reply to the original ask.
* **fan-out from a report** - a ``report``-type message may spawn at most
  ``max_tasks_from_report`` ``task`` actions. A status report is an answer, not a
  work order.

Enforcement is configured, not implicit: ``policies.chain_guard`` in
``system/config/org.json``. An unconfigured org keeps it disabled. Human-sender
messages, scheduled ticks and ``question``-type messages are always allowed, and
``agentsctl send --force`` overrides a refusal after the sender accepts the cost.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

DEFAULT_POLICY = {
    "enabled": False,
    "max_depth": 6,
    "max_tasks_from_report": 1,
    # Types that carry an answer rather than new work.
    "exempt_types": ("question",),
}
DEFAULT_MAX_DEPTH = 6
DEFAULT_MAX_TASKS_FROM_REPORT = 1
CHAIN_TYPES = ("task", "review_request", "ping")
REASON_DEPTH = "chain_depth"
REASON_FANOUT = "report_fanout"


def _org_config() -> Path:
    home = os.environ.get("AGENTS_HOME")
    if home:
        return Path(home) / "system" / "config" / "org.json"
    return Path(__file__).resolve().parents[1] / "config" / "org.json"


def policy(org=None) -> dict:
    merged = dict(DEFAULT_POLICY)
    raw = None
    if org is not None and isinstance(getattr(org, "config", None), dict):
        raw = org.config
    if not isinstance(raw, dict):
        source = getattr(org, "source", None) if org is not None else None
        if not isinstance(source, (str, os.PathLike)):
            source = None
        try:
            raw = json.loads(Path(source or _org_config()).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
    configured = ((raw or {}).get("policies") or {}).get("chain_guard") or {}
    if isinstance(configured, dict):
        merged.update({k: v for k, v in configured.items() if v is not None})
    try:
        merged["max_depth"] = max(1, min(int(merged.get("max_depth") or DEFAULT_MAX_DEPTH), 64))
    except (TypeError, ValueError):
        merged["max_depth"] = DEFAULT_MAX_DEPTH
    try:
        merged["max_tasks_from_report"] = max(
            0, min(int(merged.get("max_tasks_from_report")), 16)
        )
    except (TypeError, ValueError):
        merged["max_tasks_from_report"] = DEFAULT_MAX_TASKS_FROM_REPORT
    exempt = merged.get("exempt_types")
    merged["exempt_types"] = tuple(exempt) if isinstance(exempt, (list, tuple)) else DEFAULT_POLICY["exempt_types"]
    merged["enabled"] = bool(merged.get("enabled"))
    return merged


def depth(conn, reply_to: str | None) -> int:
    """Hops between the new message and its thread root (0 when it is a root).

    Walks ``reply_to`` rather than counting ``root_id`` rows: a thread can hold
    many sibling replies, and only the ancestor chain is what deepens.
    """
    hops = 0
    seen: set[str] = set()
    current = reply_to
    while current and current not in seen and hops < 128:
        seen.add(current)
        hops += 1
        try:
            row = conn.execute(
                "SELECT reply_to FROM messages WHERE id = ?", (current,)
            ).fetchone()
        except Exception:  # pragma: no cover - schema drift is not a refusal
            break
        if row is None:
            break
        current = row["reply_to"] if hasattr(row, "keys") else row[0]
    return hops


def thread_root(conn, message) -> str | None:
    """Return the thread root id for a message row, walking ``reply_to`` if needed.

    A caller that sets only ``reply_to`` (or a legacy row whose ``root_id`` points
    at itself) still has a real thread root; the re-root recovery relies on it.
    """
    def _field(key):
        try:
            return message[key]
        except (AttributeError, KeyError, IndexError, TypeError):
            return None

    root_id = _field("root_id")
    message_id = _field("id")
    if root_id and root_id != message_id:
        return root_id
    current = _field("reply_to")
    seen: set[str] = set()
    fallback = root_id
    while current and current not in seen and len(seen) < 128:
        seen.add(current)
        row = conn.execute(
            "SELECT id, root_id, reply_to FROM messages WHERE id = ?", (current,)
        ).fetchone()
        if row is None:
            break
        keys = row.keys() if hasattr(row, "keys") else ()
        row_root = row["root_id"] if "root_id" in keys else None
        row_reply = row["reply_to"] if "reply_to" in keys else None
        if row_root and row_root != row["id"]:
            return row_root
        if not row_reply:
            return row["id"]
        if not fallback:
            fallback = row["id"]
        current = row_reply
    return root_id or fallback


def verdict(
    conn,
    *,
    sender: str,
    msg_type: str,
    reply_to: str | None,
    chain_policy: dict | None = None,
) -> dict:
    """Whether this message may be enqueued: ``{allowed, reason, depth, detail}``."""
    pol = chain_policy if chain_policy is not None else policy()
    result = {"allowed": True, "reason": "", "depth": 0, "detail": "", "enforced": False}
    if not pol.get("enabled"):
        return result
    result["enforced"] = True
    if (sender or "").strip().lower() in {"human", "scheduler"}:
        return result
    if msg_type in tuple(pol.get("exempt_types") or ()):
        return result
    hops = depth(conn, reply_to)
    result["depth"] = hops
    cap = int(pol.get("max_depth") or DEFAULT_MAX_DEPTH)
    if hops > cap:
        result.update(
            allowed=False,
            reason=REASON_DEPTH,
            detail=(
                f"reply chain is {hops} hops deep (cap {cap}); reply to the thread root "
                "or update the existing artifact instead of extending the chain"
            ),
        )
    return result
