"""Delegation cost estimate and over-budget reject in the enqueue path (SI-055).

A child run is estimated from the recipient's tier, the body bytes and the
recipient's per-run medians over the last 7 days. At enqueue the estimate is
compared with the org cap (SI-007/SI-012) and the parent agent's remaining
window budget; an over-budget action is refused with ``reason=budget`` *before*
any message or run row is written, and the refusal is reported to the parent.

Enforcement is configured, not implicit: ``policies.delegation_budget.enabled``
in ``system/config/org.json``. An unconfigured org keeps the estimate advisory
(carried on the message refs and in the run audit) and never rejects.
"""

from __future__ import annotations

import json
import math
import os
import sqlite3
import statistics
from datetime import datetime, timedelta, timezone
from pathlib import Path

CHARS_PER_TOKEN = 4
DEFAULT_WINDOW_DAYS = 7
DEFAULT_POLICY = {
    "enabled": False,
    "window_days": DEFAULT_WINDOW_DAYS,
    "max_tokens_per_window": 0,
    "max_child_tokens": 0,
    "tier_factors": {"cheap": 0.6, "default": 1.0, "strong": 1.3},
}
REASON_BUDGET = "budget"


def _org_config() -> Path:
    home = os.environ.get("AGENTS_HOME")
    if home:
        return Path(home) / "system" / "config" / "org.json"
    return Path(__file__).resolve().parents[1] / "config" / "org.json"


def policy(org=None) -> dict:
    merged = dict(DEFAULT_POLICY)
    merged["tier_factors"] = dict(DEFAULT_POLICY["tier_factors"])
    raw = None
    if org is not None and hasattr(org, "config"):
        raw = getattr(org, "config", None)
    if not isinstance(raw, dict):
        try:
            raw = json.loads(_org_config().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
    configured = ((raw or {}).get("policies") or {}).get("delegation_budget") or {}
    if isinstance(configured, dict):
        merged.update({k: v for k, v in configured.items() if k != "tier_factors"})
        if isinstance(configured.get("tier_factors"), dict):
            merged["tier_factors"].update(configured["tier_factors"])
    merged["window_days"] = max(1, min(int(merged.get("window_days") or DEFAULT_WINDOW_DAYS), 365))
    for field in ("max_tokens_per_window", "max_child_tokens"):
        merged[field] = max(0, int(merged.get(field) or 0))
    merged["enabled"] = bool(merged.get("enabled"))
    return merged


def _cutoff(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _per_run_totals(conn, agent: str, days: int) -> list[int]:
    try:
        rows = conn.execute(
            "SELECT COALESCE(input_tokens, 0), COALESCE(output_tokens, 0) FROM runs "
            "WHERE agent = ? AND started_at >= ?",
            (agent, _cutoff(days)),
        ).fetchall()
    except sqlite3.Error:
        return []
    return [int(row[0] or 0) + int(row[1] or 0) for row in rows]


def estimate(conn, agent: str, body: str, *, tier: str | None = None, days: int = DEFAULT_WINDOW_DAYS, cfg: dict | None = None) -> dict:
    """Estimated tokens for one child run of ``agent`` with ``body``."""
    cfg = cfg or policy()
    totals = [value for value in _per_run_totals(conn, agent, days) if value > 0]
    median = int(statistics.median(totals)) if totals else 0
    prompt = int(math.ceil(len(body.encode("utf-8")) / CHARS_PER_TOKEN))
    factor = float((cfg.get("tier_factors") or {}).get(tier or "default", 1.0))
    tokens = int(round((median + prompt) * factor))
    return {
        "agent": agent,
        "tokens": max(tokens, prompt),
        "prompt_tokens": prompt,
        "median_tokens": median,
        "samples": len(totals),
        "tier": tier or "default",
        "days": days,
        "basis": "tier factor * (7d per-run median + body bytes/4)",
    }


def spend(conn, agent: str, days: int = DEFAULT_WINDOW_DAYS) -> int:
    return sum(_per_run_totals(conn, agent, days))


def verdict(conn, parent_agent: str, est: dict, cfg: dict | None = None) -> dict:
    """Allow or refuse one delegation; ``reason`` is machine-readable."""
    cfg = cfg or policy()
    window = int(cfg["window_days"])
    used = spend(conn, parent_agent, window)
    cap = int(cfg["max_tokens_per_window"])
    remaining = max(0, cap - used) if cap else None
    child_cap = int(cfg["max_child_tokens"])
    result = {
        "allowed": True,
        "reason": "",
        "enforced": bool(cfg["enabled"]),
        "estimate": est,
        "parent_agent": parent_agent,
        "window_days": window,
        "parent_spend_tokens": used,
        "parent_remaining_tokens": remaining,
        "org_cap_tokens": cap or None,
        "max_child_tokens": child_cap or None,
        "detail": "",
    }
    if not cfg["enabled"]:
        result["detail"] = "advisory only (policies.delegation_budget.enabled is false)"
        return result
    if child_cap and est["tokens"] > child_cap:
        result.update(
            allowed=False,
            reason=REASON_BUDGET,
            detail=f"estimate {est['tokens']} tokens > max_child_tokens {child_cap}",
        )
    elif remaining is not None and est["tokens"] > remaining:
        result.update(
            allowed=False,
            reason=REASON_BUDGET,
            detail=(
                f"estimate {est['tokens']} tokens > parent remaining {remaining} "
                f"({used}/{cap} in {window}d)"
            ),
        )
    else:
        result["detail"] = f"within budget (estimate {est['tokens']} tokens)"
    return result
