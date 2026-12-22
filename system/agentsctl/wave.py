"""Coalesced sprint wave kickoff (SI-057).

A wave is ONE ``agentsctl send`` with one fresh ``root_id`` and the idempotency
key ``sprint-<n>-wave-<k>``. The body is a fixed header, an item table, one
result contract and one policy block; per-item acceptance stays in the backlog.

Advisory while SI-049 is in its 7d window: an item already claimed live in a
different thread is reported (``code=duplicate``) and dropped from the wave, the
stray wins, and the remaining items proceed. Nothing is cancelled here.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from . import claims

ITEM_FIELDS = ("id", "seq", "title", "acceptance", "deps")
_ITEM_ROW_RE = re.compile(r"^\|\s*(SI-[0-9A-Za-z]+)\s*\|", re.MULTILINE)


def normalize_goal(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def item_fingerprint(owner: str, item: dict) -> str:
    raw = "\x1f".join([owner, str(item["id"]), normalize_goal(str(item.get("goal") or item.get("title") or ""))])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def wave_fingerprint(owner: str, sprint: int, wave: int, items: list[dict]) -> str:
    parts = [owner, str(sprint), str(wave)] + [item_fingerprint(owner, i) for i in items]
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()


def _cell(value) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ").strip() or "-"


def render_kickoff(
    *,
    sprint: int,
    wave: int,
    owner: str,
    repo: str = "Qwarkster/agents",
    slug: str = "-",
    policy: str = "org.ci-advisory-not-gating",
    items: list[dict],
    dropped: dict[str, str] | None = None,
) -> str:
    dropped = dropped or {}
    wave_fp = wave_fingerprint(owner, sprint, wave, items)
    lines = [
        f"Sprint {sprint}, wave {wave}. Owner: {owner}. Items: {len(items)}.",
        f"Repo: {repo}. Project: {slug}. Branch prefix: agent/{owner}/si-<id>-<slug>.",
        f"Do not merge (pm merges as lead). CI is advisory per {policy}.",
        "Rows live in org/SELF-IMPROVEMENT.md; set ready -> in_progress as you start each item.",
        f"Wave key: sprint-{sprint}-wave-{wave}. Wave intent fingerprint: {wave_fp}.",
    ]
    if dropped:
        names = ", ".join(f"{i} already claimed by {m}" for i, m in dropped.items())
        lines.append(f"Advisory dedupe (SI-049, no enforcement): {names}; stray wins, item dropped.")
    lines.append("")
    lines.append("| id | seq | title | acceptance (one line) | deps |")
    lines.append("|----|-----|-------|-----------------------|------|")
    for item in items:
        lines.append(
            "| " + " | ".join(_cell(item.get(f)) for f in ITEM_FIELDS) + " |"
        )
        lines.append(f"| {item['id']} fingerprint | | {item_fingerprint(owner, item)} | | |")
    return "\n".join(lines)


def render_result_contract(sprint: int, wave: int) -> str:
    return "\n".join(
        [
            "",
            "## Result contract",
            "Reply once to this kickoff; `artifacts` carries one entry per item and the body includes:",
            "",
            "| id | state | pr | sha | verify | note |",
            "|----|-------|----|-----|--------|------|",
            "",
            "`state` in done | partial | failed | blocked; `partial` is not wave success. Every id",
            "appears exactly once; a missing id is `failed` reason `no-report`. `verify` is runnable.",
            "On any state != done the lead reopens only that row and re-enqueues only those items",
            f"under a new root_id with key suffix `sprint-{sprint}-wave-{wave}-retry<n>`.",
        ]
    )


def render_policy() -> str:
    return "\n".join(
        [
            "",
            "## Policy",
            "Do not merge; pm merges as lead. CI advisory. One PR per item unless the row says",
            "otherwise. Do not push to main or force-push a shared branch.",
        ]
    )


def build_body(**kwargs) -> str:
    return "\n".join(
        [
            render_kickoff(**kwargs),
            render_result_contract(kwargs["sprint"], kwargs["wave"]),
            render_policy(),
        ]
    )


def parse_item_ids(body: str) -> list[str]:
    seen: list[str] = []
    for match in _ITEM_ROW_RE.finditer(body or ""):
        if match.group(1) not in seen:
            seen.append(match.group(1))
    return seen


def find_claimed(conn, owner: str, items: list[dict]) -> dict[str, str]:
    """Advisory SI-049 lookup: item id -> live claim's message id (other root)."""
    live = {row.get("fingerprint"): row for row in claims.recent(conn, live_only=True, limit=500)}
    dropped: dict[str, str] = {}
    for item in items:
        peer = live.get(item_fingerprint(owner, item))
        if peer:
            dropped[item["id"]] = peer.get("message_id") or peer.get("id") or "unknown"
    return dropped


def load_items(path: str) -> list[dict]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    items = data.get("items", data) if isinstance(data, dict) else data
    out = []
    for index, item in enumerate(items, start=1):
        row = {k: item.get(k) for k in ITEM_FIELDS}
        row["id"] = str(item["id"])
        row["seq"] = item.get("seq", index)
        row["deps"] = item.get("deps") or "-"
        row["goal"] = item.get("goal") or item.get("title") or ""
        row["brief"] = item.get("brief")
        out.append(row)
    return out


def wave_status(conn, key_prefix: str) -> list[dict]:
    """One row per item id, keyed by the wave idempotency prefix."""
    messages = conn.execute(
        "SELECT id, root_id, state, body, idempotency_key, recipient FROM messages "
        "WHERE idempotency_key = ? OR idempotency_key LIKE ? ORDER BY created_at",
        (key_prefix, key_prefix + "%"),
    ).fetchall()
    rows: dict[str, dict] = {}
    for message in messages:
        for item_id in parse_item_ids(message["body"]):
            rows.setdefault(
                item_id,
                {"id": item_id, "kickoff": message["id"], "root_id": message["root_id"], "state": message["state"]},
            )
    if not messages:
        return []
    roots = {m["root_id"] for m in messages if m["root_id"]}
    reports = conn.execute(
        "SELECT id, root_id, body FROM messages WHERE root_id IN (%s) ORDER BY created_at"
        % ",".join("?" * len(roots)),
        tuple(roots),
    ).fetchall()
    for report in reports:
        for line in (report["body"] or "").splitlines():
            parts = [p.strip() for p in line.strip().strip("|").split("|")]
            if parts and parts[0].startswith("SI-") and len(parts) > 1 and parts[1] in {"done", "partial", "failed", "blocked"}:
                if parts[0] in rows:
                    rows[parts[0]]["state"] = parts[1]
                    rows[parts[0]]["report"] = report["id"]
    return [rows[k] for k in sorted(rows)]
