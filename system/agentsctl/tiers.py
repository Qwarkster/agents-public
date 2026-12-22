"""Model/effort tiers (SI-031).

A tier groups the model and reasoning-effort choices an agent runs with and,
for the cheap tier, the tool permissions it must not have. The only source of
truth is ``org.json`` (``agents.<name>.tier``); an unknown or missing value
falls back to the default tier instead of failing the run.

The deny rules are passed to the Copilot CLI as ``--deny-tool`` flags, so the
refusal happens inside the tool runtime rather than only in a prompt. They are
also exposed as ``blocks``/``check`` so the guard is directly testable.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

# ``default`` is the strong tier. ``strong`` is accepted as an alias on input so
# a per-task override can say "strong" without knowing the historical name.
DEFAULT_TIER = "default"
STRONG_TIER = DEFAULT_TIER
MID_TIER = "mid"
CHEAP_TIER = "cheap"
TIERS = frozenset({DEFAULT_TIER, MID_TIER, CHEAP_TIER})
ALIASES = {"strong": DEFAULT_TIER}

# Default effort per tier. ``model`` stays None so the host's configured
# default model applies; an org.json agent entry may pin one explicitly.
TIER_PROFILES = {
    DEFAULT_TIER: {"model": None, "reasoning_effort": "medium"},
    MID_TIER: {"model": None, "reasoning_effort": "low"},
    CHEAP_TIER: {"model": None, "reasoning_effort": "low"},
}

# Actions a cheap-tier agent must never take: it classifies and routes, it does
# not open pull requests or rewrite org configuration. The syntax matches the
# CLI's --allow-tool/--deny-tool rules.
CHEAP_DENY = (
    "shell(gh pr create)",
    "shell(git push)",
    "shell(gh pr merge)",
    "write(system/config/org.json)",
    "write(copilot.env)",
)

# The mid tier is for decision roles (resources, reviewer, triage). It may
# comment, inspect and publish its own ``agent/<agent>/<task>`` branch, but it
# does not open or merge pull requests and does not rewrite org config; merge
# decisions stay on the strong tier through a per-task ``refs.tier: "strong"``
# override.
#
# ``shell(git push)`` is deliberately absent so resources can push its own
# branches (human decision 2026-11-23). The CLI matches shell rules on the
# command plus first-level subcommand only, so branch scope and ``--force``
# cannot be expressed as rules: pushes are scoped by the ``agent/<agent>/``
# convention, and protected ``main`` refuses force-pushes and deletions.
# Roles that must not push at all keep an explicit ``shell(git push)`` deny in
# ``org.json`` (reviewer).
MID_DENY = (
    "shell(gh pr create)",
    "shell(gh pr merge)",
    "write(system/config/org.json)",
    "write(copilot.env)",
)


def normalize(raw: object) -> tuple[str, str | None]:
    """Return ``(tier, reason)`` for a configured value.

    ``reason`` is None when the value is a known tier; otherwise it names why
    the default tier was substituted (``unset`` or ``unknown:<value>``), so the
    caller can leave one audit row without ever failing the run.
    """
    if raw is None:
        return DEFAULT_TIER, "unset"
    text = str(raw).strip().lower()
    if not text:
        return DEFAULT_TIER, "unset"
    text = ALIASES.get(text, text)
    if text in TIERS:
        return text, None
    return DEFAULT_TIER, f"unknown:{text}"


def profile(tier: str) -> dict:
    """Model/effort defaults for a tier (never raises on an unknown value)."""
    return dict(TIER_PROFILES[normalize(tier)[0]])


def override(agent: Any, raw: object) -> tuple[Any, str | None]:
    """Apply a per-task ``refs.tier`` override to ``agent``.

    Returns the effective agent and a fallback reason (None when the requested
    tier is known). The tier profile replaces model/effort for the lifetime of
    this run only; the configured agent object is never mutated.
    """
    if raw is None or not str(raw).strip():
        return agent, None
    tier, reason = normalize(raw)
    defaults = TIER_PROFILES[tier]
    updated = replace(
        agent,
        tier=tier,
        tier_requested=str(raw),
        tier_fallback=bool(reason),
        tier_fallback_reason=reason,
        model=defaults["model"] or agent.model,
        reasoning_effort=defaults["reasoning_effort"] or agent.reasoning_effort,
    )
    return updated, reason


def deny_rules(tier: str) -> list[str]:
    """Extra deny rules implied by the tier (empty for the strong tier)."""
    normalized = normalize(tier)[0]
    if normalized == CHEAP_TIER:
        return list(CHEAP_DENY)
    if normalized == MID_TIER:
        return list(MID_DENY)
    return []


def blocks(tier: str, rule: str) -> bool:
    """True when the tier refuses the given tool rule."""
    return rule in deny_rules(tier)


def check(tier: str, request: str) -> dict:
    """Allow/deny one requested tool rule.

    ``request`` uses the same ``shell(...)``/``write(...)`` shape as org.json.
    Returns ``{"allowed": bool, "tier": str, "request": str}``.
    """
    allowed = not blocks(tier, request)
    return {"allowed": allowed, "tier": normalize(tier)[0], "request": request}
