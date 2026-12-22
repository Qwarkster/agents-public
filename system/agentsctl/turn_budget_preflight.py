"""Turn-budget decomposition preflight (SI-134).

SI-088 stops a run when it reaches the model-turn cap, but by then the run has
already spent its whole budget and produced nothing. This preflight refuses a
``task`` whose **stated** scope is larger than the run's turn budget at enqueue
time, so the sender splits it into batches instead of discovering the overrun a
hundred and twenty turns later (wave-4 batch 1/5 burned 2/2 attempts on two
items that way).

Stated scope is explicit, not guessed from body length: the author writes an
estimate ("~120 turns", "requires 140 turns", "120-turn scope") or sets a
structured ref (``scope_turns``). Mentions of the budget itself ("80-turn
budget", "hit 80 turns", "by turn 78") are never read as scope, so a normal
task is unchanged.

The guard rejects rather than auto-splits. A naive mechanical split would have
to guess where one item ends and the next begins and could silently drop a
detail; the rejection names the number of batches the work needs so the author
can split it deliberately. This is one branch of the SI-134 acceptance
("split into two messages at enqueue or rejected with a reason").

Enforcement is on by default because the live org states a 120-turn budget in
``stop_policy.turn_budget``. ``policies.turn_budget_preflight.enabled = false``
turns it off, and a configured ``stop_policy.turn_budget`` of 0 disables it the
same way the runner's budget disables itself.
"""

from __future__ import annotations

import json
import math
import os
import re
from pathlib import Path

DEFAULT_TURN_LIMIT = 80
REASON_SCOPE = "turn_budget"
#: Structured refs an author may use instead of prose.
SCOPE_REF_KEYS = ("scope_turns", "estimated_turns", "turns")

_MAX_TURNS = 100000
_NUMBER = r"(\d{1,5})\s*\+?\s*(?:model\s+)?turns?\b"
_SCOPE_PATTERNS = (
    # "estimated 120 turns", "requires about 120 turns", "will take ~120 turns"
    re.compile(
        r"\b(?:estimat(?:e|ed|es)|approx(?:imately)?|about|around|roughly|"
        r"needs?|requires?|expect(?:s|ed)?|will\s+take|should\s+take|"
        r"up\s+to|at\s+least|minimum\s+of|over|above|beyond|exceeds?)\s+"
        r"(?:an?\s+)?(?:of\s+)?(?:(?:about|around|roughly|approximately|approx\.?)\s+)?"
        r"(?:~\s*)?" + _NUMBER,
        re.IGNORECASE,
    ),
    # "~120 turns", "approx. 120 turns"
    re.compile(r"(?:~|\bapprox\.?)\s*" + _NUMBER, re.IGNORECASE),
    # "120 turns of work", "120 turns total", "120 turns needed"
    re.compile(
        r"\b" + _NUMBER + r"\s+"
        r"(?:of\s+(?:work|scope|effort)|total|needed|required|expected|minimum|min\.?)\b",
        re.IGNORECASE,
    ),
    # "120-turn scope", "120-turn task/job/work/effort"
    re.compile(
        r"\b(\d{1,5})\s*[- ]turn(?:s)?\s+(?:scope|task|job|work|effort)\b",
        re.IGNORECASE,
    ),
    # "scope: 120 turns", "scope of 120 turns", "effort: 120 turns"
    re.compile(
        r"\b(?:scope|effort|work)\s*(?::|=|\s+of)?\s*"
        r"(?:about\s+|around\s+|roughly\s+|~\s*)?" + _NUMBER,
        re.IGNORECASE,
    ),
    # "turns: 120"
    re.compile(r"\bturns?\s*[:=]\s*(\d{1,5})\b", re.IGNORECASE),
)


def _config_path(org=None) -> Path:
    source = getattr(org, "source", None)
    if source:
        return Path(source)
    home = os.environ.get("AGENTS_HOME")
    if home:
        return Path(home) / "system" / "config" / "org.json"
    return Path(__file__).resolve().parents[1] / "config" / "org.json"


def _read_config(org=None) -> dict:
    try:
        data = json.loads(_config_path(org).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _int_in(value: object, *, allow_zero: bool = False) -> int | None:
    """First integer in ``value`` in ``[1, _MAX_TURNS]``; 0 only if allowed."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = int(value)
    else:
        match = re.search(r"\d{1,5}", str(value))
        if match is None:
            return None
        number = int(match.group())
    if number == 0 and allow_zero:
        return 0
    return number if 0 < number <= _MAX_TURNS else None


def _truthy(value: object) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def policy(org=None) -> dict:
    """Resolve ``{"enabled", "limit"}`` for the turn-scope preflight.

    Precedence for the limit: ``policies.turn_budget_preflight.limit``, then
    ``stop_policy.turn_budget``, then ``AGENTS_TURN_BUDGET``, then
    :data:`DEFAULT_TURN_LIMIT`. A resolved limit of 0 disables the check, the
    same way the runner's budget treats 0 as "off".
    """
    config = _read_config(org)
    block = ((config.get("policies") or {}).get("turn_budget_preflight") or {})
    block = block if isinstance(block, dict) else {}
    stop = config.get("stop_policy") if isinstance(config.get("stop_policy"), dict) else {}

    enabled = True
    if "enabled" in block:
        enabled = _truthy(block.get("enabled"))

    limit = _int_in(block.get("limit"), allow_zero=True)
    if limit is None:
        if "turn_budget" in stop:
            limit = _int_in(stop.get("turn_budget"), allow_zero=True)
        else:
            limit = _int_in(os.environ.get("AGENTS_TURN_BUDGET"), allow_zero=True)
    if limit is None:
        limit = DEFAULT_TURN_LIMIT
    if limit <= 0:
        enabled = False
    return {"enabled": enabled, "limit": max(0, limit)}


def stated_scope_turns(subject: str = "", body: str = "", refs=None) -> int | None:
    """Largest turn count the message *states* as its scope, or None.

    Structured refs win over prose; among prose matches the largest count wins,
    so a body that states both a single-item estimate and the total is read as
    the total.
    """
    candidates: list[int] = []
    if isinstance(refs, dict):
        for key in SCOPE_REF_KEYS:
            number = _int_in(refs.get(key))
            if number is not None:
                candidates.append(number)
    text = f"{subject or ''}\n{body or ''}"
    for pattern in _SCOPE_PATTERNS:
        for match in pattern.finditer(text):
            number = _int_in(match.group(1))
            if number is not None:
                candidates.append(number)
    return max(candidates) if candidates else None


def verdict(
    subject: str = "",
    body: str = "",
    refs=None,
    *,
    msg_type: str = "task",
    org=None,
    limit: int | None = None,
    enabled: bool | None = None,
) -> dict:
    """Allow or refuse one message's stated turn scope before dispatch."""
    cfg = policy(org)
    if limit is not None:
        resolved = _int_in(limit, allow_zero=True)
        cfg["limit"] = resolved if resolved is not None else 0
        if enabled is None:
            enabled = cfg["limit"] > 0
    if enabled is not None:
        cfg["enabled"] = bool(enabled) and cfg["limit"] > 0

    scope = stated_scope_turns(subject, body, refs)
    result = {
        "allowed": True,
        "reason": "",
        "enforced": bool(cfg["enabled"]),
        "scope_turns": scope,
        "limit": cfg["limit"],
        "batches": 1,
        "detail": "",
    }
    if not cfg["enabled"]:
        result["detail"] = "turn-budget preflight is disabled"
        return result
    if str(msg_type or "task").strip().lower() != "task":
        result["detail"] = f"{msg_type or 'message'} is not a task dispatch"
        return result
    if scope is None:
        result["detail"] = "no stated turn scope"
        return result
    if scope <= cfg["limit"]:
        result["detail"] = f"stated scope {scope} turns is within the {cfg['limit']}-turn budget"
        return result

    batches = math.ceil(scope / cfg["limit"])
    result.update(
        allowed=False,
        reason=REASON_SCOPE,
        batches=batches,
        detail=(
            f"stated scope {scope} turns exceeds the {cfg['limit']}-turn budget; "
            f"split into {batches} messages of at most {cfg['limit']} turns each"
        ),
    )
    return result
