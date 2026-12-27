"""Track 3 phase 6: named shadow expansion profile for tool/memory caps.

The shipped defaults stay untouched: no ``org.json`` key is added and the
profile is only selected by ``AGENTS_EXPANSION_PROFILE``. Unset/``off`` is the
baseline; the profile name (or ``shadow``) raises:

* ``limits.context_max_bytes_per_tool`` 20 KB -> 100 KB;
* ``limits.context_max_bytes_by_verb`` and ``tool_guards.read_cap_bytes``
  4 KB -> 16 KB;
* ``prompt.journal_limit`` 3 -> 6 and ``prompt.memory_values`` 2 -> 4.

Concise output stays an explicit per-verb policy and is not changed here.

The trial is instrumented, keys only: each finished run appends one row to
``runtime/usage/shadow/expansion_profile.jsonl`` (profile, status, USD and
token total, never prompt text or message bodies) and each ``guard merge``
intent carries the profile label. :func:`compare` joins those two sources over
a one-week window and reports completion rate, failures per run and cost per
merge for baseline and expansion runs side by side.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import shadow

PROFILE_NAME = "track3-expansion-2026-12"
ENV_FLAG = "AGENTS_EXPANSION_PROFILE"
BASELINE = "baseline"
STAGE = shadow.STAGE_EXPANSION_PROFILE
SHADOW_FILENAME = "expansion_profile.jsonl"
MERGE_INTENT_FILENAME = "merge-intent.jsonl"
CONTRACT_SECTION = "14"
CONCISE_POLICY = "per-verb (unchanged by the expansion profile)"

# Shipped/default caps and the profile's raised caps. The profile raises a
# positive cap only; a configured 0 (disabled) stays disabled.
BASELINE_CAPS = {
    "per_tool_max_bytes": 20_000,
    "read_cap_bytes": 4_000,
    "verb_read_cap_bytes": 4_000,
    "journal_limit": 3,
    "memory_values": 2,
}
CAPS = {
    "per_tool_max_bytes": 100_000,
    "read_cap_bytes": 16_000,
    "verb_read_cap_bytes": 16_000,
    "journal_limit": 6,
    "memory_values": 4,
}

_ACTIVE_VALUES = frozenset({PROFILE_NAME, "shadow", "on", "1", "true", "yes"})
_OFF_VALUES = frozenset({"", "off", "false", "0", "no", "baseline"})


def flag_mode(env: dict | None = None) -> str:
    """Return the profile name when selected, else ``baseline``.

    Unknown values fall back to baseline: the profile is never a default.
    """
    source = env if env is not None else os.environ
    raw = str(source.get(ENV_FLAG) or "").strip().lower()
    if raw in _OFF_VALUES:
        return BASELINE
    if raw in _ACTIVE_VALUES:
        return PROFILE_NAME
    return BASELINE


def active(env: dict | None = None) -> bool:
    return flag_mode(env) == PROFILE_NAME


def label(env: dict | None = None) -> str:
    return flag_mode(env)


def _int(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _raise_cap(value, target: int) -> int:
    current = _int(value, 0)
    if current <= 0:
        return current
    return max(current, target)


def effective_per_tool(value, env: dict | None = None) -> int:
    current = _int(value, BASELINE_CAPS["per_tool_max_bytes"])
    if not active(env) or current <= 0:
        return current
    return max(current, CAPS["per_tool_max_bytes"])


def effective_verb_cap(value, env: dict | None = None) -> int:
    current = _int(value, BASELINE_CAPS["verb_read_cap_bytes"])
    if not active(env) or current <= 0:
        return current
    return max(current, CAPS["verb_read_cap_bytes"])


def effective_verb_limits(verb_limits: dict | None, env: dict | None = None) -> dict:
    result = {
        str(key): max(0, _int(value, 0))
        for key, value in (verb_limits or {}).items()
        if isinstance(key, str) and key.strip()
    }
    if not active(env):
        return result
    return {key: _raise_cap(value, CAPS["verb_read_cap_bytes"]) for key, value in result.items()}


def effective_limits(limits: dict | None, env: dict | None = None) -> dict:
    """Copy of org ``limits`` with the profile's positive caps raised."""
    result = dict(limits) if isinstance(limits, dict) else {}
    if not active(env):
        return result
    current = result.get("context_max_bytes_per_tool")
    if current is not None:
        result["context_max_bytes_per_tool"] = effective_per_tool(current, env)
    else:
        result["context_max_bytes_per_tool"] = CAPS["per_tool_max_bytes"]
    verbs = result.get("context_max_bytes_by_verb")
    if isinstance(verbs, dict):
        result["context_max_bytes_by_verb"] = effective_verb_limits(verbs, env)
    return result


def effective_journal_limit(value, env: dict | None = None) -> int:
    current = max(0, _int(value, BASELINE_CAPS["journal_limit"]))
    if not active(env) or current <= 0:
        return current
    return max(current, CAPS["journal_limit"])


def effective_memory_values(value, env: dict | None = None) -> int:
    current = max(0, min(10, _int(value, BASELINE_CAPS["memory_values"])))
    if not active(env) or current <= 0:
        return current
    return max(current, CAPS["memory_values"])


def effective_tool_guards(rules: dict | None, env: dict | None = None) -> dict:
    """Copy of guard rules with the profile's read caps raised."""
    result = dict(rules) if isinstance(rules, dict) else {}
    if not active(env):
        return result
    result["read_cap_bytes"] = effective_verb_cap(
        result.get("read_cap_bytes", BASELINE_CAPS["read_cap_bytes"]), env
    )
    caps = result.get("verb_caps")
    if isinstance(caps, dict):
        result["verb_caps"] = effective_verb_limits(caps, env)
    return result


def _now_iso(now: datetime | None = None) -> str:
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _tokens_total(tokens: dict | None) -> int:
    tokens = tokens if isinstance(tokens, dict) else {}
    total = 0
    for key in ("inputTokens", "outputTokens", "reasoningTokens"):
        value = tokens.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            total += max(0, int(value))
    return total


def record_run(
    home: Path | str | None,
    *,
    run_id: str,
    agent: str,
    status: str,
    usd: float = 0.0,
    tokens: dict | None = None,
    env: dict | None = None,
    now: datetime | None = None,
) -> bool:
    """Append one keys-only baseline/shadow run row (best effort)."""
    if home is None:
        return False
    status = str(status or "")
    record = {
        "profile": label(env),
        "run_id": str(run_id or ""),
        "agent": str(agent or ""),
        "status": status,
        "completed": status == "completed",
        "failed": status == "failed",
        "usd": round(float(usd or 0.0), 6),
        "tokens_total": _tokens_total(tokens),
        "ts": _now_iso(now),
    }
    return shadow.write_record(Path(home), STAGE, record)


def read_run_records(home: Path | str | None) -> list[dict]:
    if home is None:
        return []
    return shadow.read_records(Path(home), STAGE)


def _merge_profile(record: dict) -> str:
    value = str(record.get("expansion_profile") or "").strip()
    return value or BASELINE


def merge_count(
    home: Path | str | None,
    *,
    profile: str,
    since: str,
    until: str,
) -> int:
    """Merged PRs in the window for one profile, from merge-intent lines."""
    if home is None:
        return 0
    root = Path(home) / "runtime" / "out"
    files = list(root.glob(f"*/{MERGE_INTENT_FILENAME}"))
    files += list(root.glob(f"_merge-intent/*.jsonl"))
    seen: set[tuple] = set()
    for path in files:
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                record = json.loads(line)
            except (TypeError, ValueError):
                continue
            if not isinstance(record, dict):
                continue
            stamp = str(record.get("ts") or "")
            if not stamp or stamp < since or stamp > until:
                continue
            if _merge_profile(record) != profile:
                continue
            seen.add(
                (
                    stamp,
                    record.get("repo"),
                    record.get("pr"),
                    record.get("head"),
                )
            )
    return len(seen)


def summary(
    home: Path | str | None,
    *,
    profile: str,
    since: str,
    until: str,
) -> dict:
    """Completion rate, failures per run and cost per merge for one profile."""
    records = [
        record
        for record in read_run_records(home)
        if str(record.get("profile") or "") == profile
        and since <= str(record.get("ts") or "") <= until
    ]
    runs = len(records)
    completed = sum(
        1
        for record in records
        if record.get("completed") or record.get("status") == "completed"
    )
    failed = sum(
        1
        for record in records
        if record.get("failed") or record.get("status") == "failed"
    )
    usd = round(
        sum(
            float(record.get("usd") or 0.0)
            for record in records
            if isinstance(record.get("usd"), (int, float))
            and not isinstance(record.get("usd"), bool)
        ),
        4,
    )
    merges = merge_count(home, profile=profile, since=since, until=until)
    return {
        "profile": profile,
        "runs": runs,
        "completed": completed,
        "failed": failed,
        "completion_rate": round(completed / runs, 4) if runs else None,
        "failures_per_run": round(failed / runs, 4) if runs else None,
        "usd": usd,
        "merges": merges,
        "cost_per_merge": round(usd / merges, 4) if merges else None,
    }


def compare(
    home: Path | str | None,
    *,
    since: str | None = None,
    until: str | None = None,
    now: datetime | None = None,
    days: int = 7,
) -> dict:
    """One-week baseline vs expansion comparison from the shadow records."""
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    days = max(1, int(days))
    until = until or _iso(moment)
    since = since or _iso(moment - timedelta(days=days))
    return {
        "since": since,
        "until": until,
        "days": days,
        "profile": PROFILE_NAME,
        "caps": {"baseline": dict(BASELINE_CAPS), "expansion": dict(CAPS)},
        "concise_policy": CONCISE_POLICY,
        "baseline": summary(home, profile=BASELINE, since=since, until=until),
        "expansion": summary(home, profile=PROFILE_NAME, since=since, until=until),
    }
