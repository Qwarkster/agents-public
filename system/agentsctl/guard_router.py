"""Default-off router flag for the guard engine v2 switch (Track 3 phase 2).

``AGENTS_GUARD_ENGINE_V2`` selects which guard answers a ``tool.pre`` call:

* unset/``off`` (default): the current guard in ``system/hooks/guard-tool.py``
  decides; the new engine is not imported or called.
* ``shadow``: both decide, the legacy decision is returned unchanged, and one
  keys-only comparison line is appended to
  ``runtime/usage/shadow/guard_engine_v2.jsonl`` (tool name, rule ids, deny
  flags, matched bool - never arguments, reasons or file contents), so a
  host-day shadow comparison can run without flipping behaviour.
* ``on``: the new rule engine ``system/agentsctl/guard_rules.py`` decides; a
  v2 exception returns the legacy decision and appends one bounded
  ``router_fallback`` line to ``runtime/usage/shadow/router_fallback.jsonl``
  (router, exception class, agent only).

The router is the only place the flag is read; no ``org.json`` key is added and
the old guard stays in the tree until a later retire PR. The engine's
:func:`guard_rules.evaluate` is side-effect-free; the host guard keeps pending
approval writes and one-shot token consumption.
"""

from __future__ import annotations

import os
from pathlib import Path

from . import guard_rules, shadow

ENV_FLAG = "AGENTS_GUARD_ENGINE_V2"
MODE_OFF = "off"
MODE_SHADOW = "shadow"
MODE_ON = "on"
STAGE = shadow.STAGE_GUARD_ENGINE_V2
_OFF_VALUES = frozenset({"", "off", "false", "0", "no"})
_SHADOW_VALUES = frozenset({"shadow", "audit", "warn", "warning"})
_ON_VALUES = frozenset({"on", "true", "1", "yes", "enforce"})


def flag_mode(env: dict | None = None) -> str:
    """Normalized router mode; unknown or unset values default to off."""
    source = os.environ if env is None else env
    raw = str(source.get(ENV_FLAG) or "").strip().lower()
    if raw in _OFF_VALUES:
        return MODE_OFF
    if raw in _SHADOW_VALUES:
        return MODE_SHADOW
    if raw in _ON_VALUES:
        return MODE_ON
    return MODE_OFF


def _rule_of(decision: dict | None) -> str | None:
    if decision is None:
        return None
    if decision.get("routed"):
        return "guard_routed"
    return decision.get("rule")


def _rules_for(rules: dict | None, config: dict | None) -> dict:
    if rules is not None:
        return rules
    if config is not None:
        return guard_rules.rules_from_config(config)
    return guard_rules._load_rules()


def _home(rules: dict, home: Path | str | None) -> Path | None:
    if home is not None:
        return Path(home)
    root = guard_rules._org_root(rules)
    return Path(root) if root else None


def decide(
    event: dict,
    legacy,
    *,
    rules: dict | None = None,
    config: dict | None = None,
    env: dict | None = None,
    home: Path | str | None = None,
) -> dict | None:
    """Route one ``tool.pre`` event according to the default-off flag."""
    mode = flag_mode(env)
    if mode == MODE_OFF:
        return legacy(event)
    rules = _rules_for(rules, config)
    root = _home(rules, home)
    if mode == MODE_ON:
        try:
            return guard_rules.evaluate(event, rules)
        except Exception as exc:
            shadow.record_router_fallback(
                root,
                router="guard",
                shadow_stage=STAGE,
                error=type(exc).__name__,
                agent=str(event.get("agent") or ""),
            )
            return legacy(event)
    legacy_decision = legacy(event)
    error = ""
    try:
        engine_decision = guard_rules.evaluate(event, rules)
    except Exception as exc:  # shadow never changes the delivered decision
        engine_decision = None
        error = type(exc).__name__
    record = {
        "tool": str(event.get("tool") or ""),
        "legacy_rule": _rule_of(legacy_decision),
        "engine_rule": _rule_of(engine_decision),
        "legacy_deny": bool((legacy_decision or {}).get("deny")),
        "engine_deny": bool((engine_decision or {}).get("deny")),
        "matched": not error and legacy_decision == engine_decision,
    }
    if error:
        record["error"] = error
    if root is not None:
        shadow.write_record(root, STAGE, record)
    return legacy_decision
