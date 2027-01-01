"""Shared metrics helpers, constants and Prometheus rendering.

Split out of :mod:`agentsctl.metrics` (Track 4 pre-retirement Step 1c) so the
legacy snapshot and :mod:`agentsctl.metrics_v2` both import one copy. The
behaviour is unchanged: every name here was moved verbatim from
``metrics.py`` and is re-exported there for existing callers.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from . import db, mbt

TOKEN_KEYS = {
    "input": "inputTokens",
    "output": "outputTokens",
    "cache_read": "cacheReadTokens",
    "cache_write": "cacheWriteTokens",
    "reasoning": "reasoningTokens",
}

# ``inputTokens`` is the provider's TOTAL prompt count and already includes
# ``cacheReadTokens`` and ``cacheWriteTokens``, so the cache fields are slices
# of ``input`` for display, never extra tokens. ``total`` therefore counts each
# token once: cached + non-cached input (= input) + output + reasoning.
TOKEN_ROLLUP_KEYS = (*TOKEN_KEYS, "input_cache_miss", "total")

# Runs whose usage file carries no ``models`` dict cannot be split by model.
# Their tokens still belong to the headline, so they get this explicit row
# instead of silently shrinking ``models[]`` (see snapshot()).
UNATTRIBUTED_MODEL = "(unattributed)"
# SI-139: project-less work is not a pseudo-project. Tasks with no project
# (or a whitespace-only one) bucket under this label and report in the
# top-level ``untagged`` block instead of a ``projects[]`` row.
UNTAGGED_PROJECT = "untagged"
# SI-094: failed tool calls whose start event is missing or truncated.
UNATTRIBUTED_TOOL = "(unattributed)"
# SI-099: denials written before the guard emitted a ``rule`` field. They are
# mapped from the reason prefix so a 7d window still groups across the change.
UNATTRIBUTED_RULE = "(unattributed)"
LEGACY_DENIAL_RULES = (
    ("force-push is forbidden", "deny_force_push"),
    ("is forbidden in the org root", "deny_git_in_org_root"),
)
# SI-147: the CLI emits ``session.skills_loaded`` when a session's skills are
# known; a failed body load emits the sibling ``session.skill_load_fail`` with
# the skill name and reason, so a failure is not mistaken for "not needed".
SKILLS_LOADED_EVENT = "session.skills_loaded"
SKILL_LOAD_FAIL_EVENT = "session.skill_load_fail"
# SI-150: skill adoption. ``tokens_json.prompt`` records what each assembly
# offered (``skills_index_items``), how many bodies it actually read
# (``skill_loads``) and when the run started, so a skill that is indexed but
# never read is visible per agent.
SKILL_ADOPTION_WARNING = (
    "a repo task read no skill body; read the skill when its trigger applies"
)


def token_split(usage: dict | None) -> dict:
    """Canonical per-usage token split, cache counted once inside ``input``.

    Mirrors the provider usage record (runner.py stores ``inputTokens`` from
    the provider total and ``cacheReadTokens`` from its cache-read counter):
    cache hits are a subset of input, so ``total`` is ``input + output +
    reasoning`` and ``input_cache_miss`` is the non-cached remainder.
    """
    usage = usage if isinstance(usage, dict) else {}

    def number(key: str) -> int:
        value = usage.get(key)
        return max(0, int(value)) if isinstance(value, (int, float)) else 0

    input_tokens = number("inputTokens")
    cache_read = number("cacheReadTokens")
    cache_write = number("cacheWriteTokens")
    output_tokens = number("outputTokens")
    reasoning_tokens = number("reasoningTokens")
    return {
        "input": input_tokens,
        "output": output_tokens,
        "cache_read": cache_read,
        "cache_write": cache_write,
        "reasoning": reasoning_tokens,
        "input_cache_miss": max(0, input_tokens - cache_read - cache_write),
        "total": input_tokens + output_tokens + reasoning_tokens,
    }


def blank_token_totals() -> dict:
    return {key: 0 for key in TOKEN_ROLLUP_KEYS}


def subagent_split(tokens: dict | None) -> tuple[dict, dict]:
    """Split one run's usage into the parent's own part and child subagents.

    ``usage.json``'s ``agentMetrics`` keys the parent conversation as ``main``
    and every spawned subagent by name. The parent part is the run total minus
    the child totals, so the parent bucket plus its ``subagents`` buckets still
    reconcile with the run. A record with no ``main`` key (older runs, or a
    single-conversation session) splits nothing and returns the full part.
    """
    part = token_split(tokens)
    agents = tokens.get("agents") if isinstance(tokens, dict) else None
    if not isinstance(agents, dict) or "main" not in agents:
        return part, {}
    children = {
        str(name): token_split(block)
        for name, block in agents.items()
        if name != "main" and isinstance(block, dict)
    }
    if not children:
        return part, {}
    own = dict(part)
    for key in TOKEN_ROLLUP_KEYS:
        own[key] = max(0, own[key] - sum(child[key] for child in children.values()))
    return own, children


def blank_model_bucket(model: str, tier: str) -> dict:
    return {
        "model": model,
        "tier": tier,
        "runs": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read": 0,
        "cache_write": 0,
        "reasoning": 0,
        "input_cache_miss": 0,
        "total": 0,
        "fallbacks": 0,
        "fallback_reasons": [],
    }


def _scale_down(parts: list[dict], keys: tuple[str, ...], limit: int, total: int) -> None:
    """Scale ``keys`` on every part by ``limit / total`` when they overrun it."""
    if total <= limit:
        return
    for part in parts:
        for key in keys:
            part[key] = part[key] * limit // total


def model_token_parts(usage: dict | None) -> dict[str, dict]:
    """Per-model splits that can never add up to more than their own run.

    ``tokens.models`` is written from the provider's session-level counters,
    while a resumed run's top-level row is reduced to that run's delta (see
    ``runner._usage_delta``). An old row can therefore carry model usage from
    the earlier run in the same session; summing those rows would count the
    same tokens twice. Clip every key to the run's own total so the model
    roll-up is a split of the run, never an extra copy of it.
    """
    models = usage.get("models") if isinstance(usage, dict) else None
    if not isinstance(models, dict):
        return {}
    parts = {
        str(name): token_split(item)
        for name, item in models.items()
        if isinstance(item, dict)
    }
    if not parts:
        return {}
    row = token_split(usage)
    rows = list(parts.values())
    _scale_down(
        rows,
        ("input", "cache_read", "cache_write"),
        row["input"],
        sum(part["input"] for part in rows),
    )
    _scale_down(rows, ("output",), row["output"], sum(part["output"] for part in rows))
    _scale_down(rows, ("reasoning",), row["reasoning"], sum(part["reasoning"] for part in rows))
    for part in rows:
        part["cache_read"] = min(part["cache_read"], part["input"])
        part["cache_write"] = min(part["cache_write"], part["input"] - part["cache_read"])
        part["input_cache_miss"] = max(
            0, part["input"] - part["cache_read"] - part["cache_write"]
        )
        part["total"] = part["input"] + part["output"] + part["reasoning"]
    return parts

# deepseek-flash is the org's only model; do not add deepseek-v4-pro rates.
# Source: https://api-docs.deepseek.com/quick_start/pricing/ (fetched 2026-11-22).
# USD per 1M tokens. Off-peak is exactly half of peak. This table is the only
# place rates live: no per-call network fetches, and the figures are an
# estimate for display, never the budget unit (tokens stay primary).
FLASH_MODEL = "deepseek-flash"
FLASH_PRICING = {
    "model": FLASH_MODEL,
    "version": "DeepSeek-V4.1-Flash-1017",
    "currency": "USD",
    "unit_tokens": 1_000_000,
    "source": "https://api-docs.deepseek.com/quick_start/pricing/",
    "fetched": "2026-11-22",
    "context_tokens": 1_000_000,
    "max_output_tokens": 384_000,
    "rates": {
        "off_peak": {"input_cache_hit": 0.003, "input_cache_miss": 0.15, "output": 0.60},
        "peak": {"input_cache_hit": 0.006, "input_cache_miss": 0.30, "output": 1.20},
    },
}

# Peak is 01:00-04:00 and 06:00-10:00 UTC, Mon-Fri, excluding Chinese public
# holidays; every other hour (including all weekend) is off-peak. No holiday
# calendar is bundled because it changes yearly and this module never fetches
# at call time: dates listed here are treated as off-peak, and an unlisted
# holiday is billed at peak (the upper bound).
FLASH_PEAK_HOURS_UTC = ((1, 4), (6, 10))
FLASH_PEAK_EXCLUDED_HOLIDAYS: frozenset[str] = frozenset()
# The authoritative window comes from ``spend.peak_window`` in org.json; the
# constants above are only the fallback for configs/tests that do not set it.
_PEAK_WINDOW = None


def configure_peak_window(window) -> None:
    """Use the org.json spend window for cost basis and peak accounting."""
    global _PEAK_WINDOW
    _PEAK_WINDOW = window


def peak_window():
    return _PEAK_WINDOW


def peak_relevant() -> bool:
    """False when the org says peak rates are not relevant (no peak premium).

    ``spend.peak_window.relevant`` is the only writer. An unconfigured window
    keeps the historical DeepSeek peak rates, so the default is true.
    """
    window = _PEAK_WINDOW
    if window is None:
        return True
    return bool(getattr(window, "relevant", True))


def _effective_peak_window():
    """Org.json window, else the fallback constants above (SI-074)."""
    if _PEAK_WINDOW is not None:
        return _PEAK_WINDOW
    from .config import PeakWindow

    return PeakWindow(
        days=(0, 1, 2, 3, 4),
        windows=tuple((start * 60, end * 60) for start, end in FLASH_PEAK_HOURS_UTC),
        tz="UTC",
        holidays=tuple(sorted(FLASH_PEAK_EXCLUDED_HOLIDAYS)),
    )


def current_peak(now: datetime | None = None) -> dict:
    """Machine-readable rate window in force right now.

    The panel badge reads ``cost.current_peak`` instead of parsing the human
    ``peak_hours_utc`` string: ``state`` is the window at ``now`` and
    ``next_change_utc`` is the next boundary (off-peak start when peak, peak
    start otherwise), so the client never has to know the schedule.
    """
    moment = now or db.utcnow()
    window = _effective_peak_window()
    if not peak_relevant():
        # The provider charges no peak rates: the state is neutral and there is
        # no boundary to announce, but the fields stay so the badge still
        # renders (off-peak, no "until"/"peak from" copy).
        return {
            "state": "off_peak",
            "next_change_utc": None,
            "tz": mbt.MBT_LABEL,
            "relevant": False,
        }
    peak = window.is_peak(moment)
    change = window.next_off_peak(moment) if peak else window.next_peak(moment)
    return {
        "state": "peak" if peak else "off_peak",
        "next_change_utc": db.iso(change),
        "tz": mbt.MBT_LABEL,
        "relevant": True,
    }


def peak_window_structure() -> dict:
    """Structural peak window for client-side rendering.

    ``tz`` and the ``HH:MM`` ranges are the stored wall clock in that zone, not
    a human string: the panel converts each range to MBT with ``fmtMBT`` and
    must not parse ``peak_hours_utc``. Holidays and deferral stay in the
    top-level ``peak_window`` block because they are not display ranges.
    """
    described = _effective_peak_window().describe()
    return {
        "tz": described["tz"],
        "days": list(described["days"]),
        "windows": [
            {"start": item["start"], "end": item["end"]}
            for item in described["windows"]
        ],
        # ``relevant: false`` tells the panel the provider charges no peak
        # rates, so it states the window without claiming a premium.
        "relevant": described["relevant"],
    }


def _peak_description() -> str:
    """Peak hours on the human MBT clock (stored window stays in its own tz).

    Each range carries its own weekday list: a start that crosses midnight in
    the shift moves its days back with it (01:00-04:00 UTC Mon-Fri becomes
    Sun-Thu 20:00-23:00 MBT), so one label per range is the only honest form.
    """
    described = _effective_peak_window().describe()
    parts = []
    for item in described["windows"]:
        days = mbt.mbt_day_label(described["days"], item["start"], described["tz"])
        span = (
            f"{mbt.mbt_clock(item['start'], described['tz'])}-"
            f"{mbt.mbt_clock(item['end'], described['tz'])}"
        )
        parts.append(f"{days} {span}" if days else span)
    text = f"{', '.join(parts)} {mbt.MBT_LABEL}"
    if _PEAK_WINDOW is None:
        return f"{text} (Chinese public holidays off-peak)"
    return text


_WEEKDAY_LABELS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _compact_days(indices) -> str:
    """Compact weekday numbers into "Mon-Fri" / "Sun-Thu" / "Tue/Thu"."""
    wanted = set(indices)
    if not wanted:
        return ""
    if len(wanted) == 7:
        return "Mon-Sun"
    first = min(wanted, key=lambda day: (day - 1) % 7 in wanted)
    run = [first]
    while len(run) < 7 and (run[-1] + 1) % 7 in wanted:
        run.append((run[-1] + 1) % 7)
    if len(run) != len(wanted):
        return "/".join(_WEEKDAY_LABELS[day] for day in sorted(wanted))
    if len(run) == 1:
        return _WEEKDAY_LABELS[run[0]]
    return f"{_WEEKDAY_LABELS[run[0]]}-{_WEEKDAY_LABELS[run[-1]]}"


def _peak_description_utc(now: datetime | None = None) -> str:
    """Peak hours on the UTC clock, derived from the configured window.

    ``spend.peak_window`` is stored in its own zone; this converts each range
    to UTC and moves the weekday label with it, so the paid hours are readable
    without the MBT shift. A DST zone is labelled with the offset in force now
    (the schedule's own zone decides the wall clock), which is why the text is
    derived per call rather than cached. ``now`` pins the offset for a frozen
    snapshot clock.
    """
    described = _effective_peak_window().describe()
    index = {label.lower(): number for number, label in enumerate(_WEEKDAY_LABELS)}
    days = [
        index[name.lower()[:3]]
        for name in described["days"]
        if name.lower()[:3] in index
    ]
    anchor_local = (_utc_datetime(now) or db.utcnow()).astimezone(
        ZoneInfo(described["tz"])
    )
    spans: dict[str, list[str]] = {}
    for item in described["windows"]:
        start_h, start_m = (int(part) for part in item["start"].split(":"))
        end_h, end_m = (int(part) for part in item["end"].split(":"))
        start_local = anchor_local.replace(
            hour=start_h, minute=start_m, second=0, microsecond=0
        )
        end_local = start_local.replace(hour=end_h, minute=end_m)
        start_utc = start_local.astimezone(timezone.utc)
        end_utc = end_local.astimezone(timezone.utc)
        shift = (start_utc.date() - start_local.date()).days
        label = _compact_days([(day + shift) % 7 for day in days])
        spans.setdefault(label, []).append(f"{start_utc:%H:%M}-{end_utc:%H:%M}")
    parts = [
        f"{label} {', '.join(ranges)}" if label else ", ".join(ranges)
        for label, ranges in spans.items()
    ]
    text = f"{', '.join(parts)} UTC"
    if _PEAK_WINDOW is None:
        return f"{text} (Chinese public holidays off-peak)"
    return text


FLASH_CACHE_SPLIT_ASSUMPTION = (
    "usage without a cache-hit/miss split is charged as all input at the "
    "cache-miss rate (upper bound); cache writes are assumed to be included "
    "in that same input count, since the sheet has no separate write rate"
)

# Per-segment prompt attribution (SI-038). A run's prompt bytes are split on the
# stable section headings the builder emits, so the single cache-read aggregate
# can be read per segment. ``agent_prompt`` carries the role instructions the
# CLI injects ahead of the prompt (recorded by the builder as
# ``agent_prompt_bytes``) and those bytes are taken out of ``system`` so the
# totals still sum to the prompt length (SI-121); ``tool_results`` are
# context-budget bytes sent outside the prompt. A run with no segment record
# reports zeros instead of failing.
PROMPT_SEGMENTS = ("system", "agent_prompt", "history", "memory", "tool_results")
CACHE_BREAKPOINT = "<!-- agents:prompt-cache-breakpoint -->"
MEMORY_HEADING = "\n# Memory"
OUTPUT_HEADING = "\n# Output path"

# SI-185: per-segment fresh/cache cost ledger. The provider reports only the
# run-level usage split, so every per-segment fresh figure is an estimate. The
# house convention is 4 bytes per token (docs/reports/memory-system-context-cost-
# 2026-11-29.md section 2); cache_read keeps the SI-038 byte-pro-rata allocation.
SEGMENT_BYTES_PER_TOKEN = 4
SEGMENT_CACHE_READ_ALLOCATION = (
    "cache_read is the SI-038 byte-pro-rata allocation of the run's provider "
    "cache-read tokens with the rounding remainder given to the largest segment"
)
SEGMENT_FRESH_ALLOCATION = (
    "fresh_tokens_est is an estimate: tool_results fresh tokens are "
    f"tool_result_bytes / {SEGMENT_BYTES_PER_TOKEN} (house 4 bytes/token "
    "convention), capped at the run's cache-miss input (inputTokens minus "
    "cacheReadTokens); the remaining cache-miss input tokens are distributed "
    "across the prompt segments in proportion to bytes, with the rounding "
    "remainder given to the largest prompt segment"
)
SEGMENT_COST_NOTE = (
    "fresh_tokens_est and est_usd are estimates; output tokens have no prompt "
    "segment and are excluded, so per-segment est_usd sums to the run's "
    "input-side estimated USD (cache_read at the cache-hit rate + "
    "fresh_tokens_est at the cache-miss rate)"
)


#: SI-184: tool-result buckets used when a run predates per-tool telemetry.
UNATTRIBUTED_TOOL = "(unattributed)"
TOOL_OUTPUT_FIELDS = (
    "calls",
    "bytes",
    "seen_bytes",
    "truncations",
    "deduped_bytes",
    "json_bytes",
    "json_calls",
    "evicted_bytes",
    "evicted_calls",
)


def _blank_tool_output_bucket() -> dict:
    return {field: 0 for field in TOOL_OUTPUT_FIELDS}


def _finish_tool_output_bucket(bucket: dict) -> dict:
    result = {field: int(bucket.get(field, 0) or 0) for field in TOOL_OUTPUT_FIELDS}
    result["dup_bytes"] = result["deduped_bytes"]
    result["json_share"] = (
        round(result["json_bytes"] / result["bytes"], 4) if result["bytes"] else 0.0
    )
    return result


def normalise_tool_output(raw: object) -> dict[str, dict]:
    """Coerce stored ``context.by_tool``/``by_verb`` maps to the canonical shape."""
    result: dict[str, dict] = {}
    if not isinstance(raw, dict):
        return result
    for name, item in raw.items():
        if not isinstance(item, dict):
            continue
        bucket = result.setdefault(str(name), _blank_tool_output_bucket())
        for field in TOOL_OUTPUT_FIELDS:
            value = item.get(field, 0)
            if field == "deduped_bytes" and not value:
                value = item.get("dup_bytes", 0)
            try:
                bucket[field] += max(0, int(value or 0))
            except (TypeError, ValueError):
                pass
    return result


def merge_tool_output(
    target: dict[str, dict], raw: object, *, fallback_bytes: int = 0
) -> None:
    """Add one run's per-tool/per-verb buckets into an aggregate.

    A run with no stored buckets still contributes its kept bytes under
    ``(unattributed)``, so ``tool_output.by_tool`` reconciles with
    ``tool_output.kept_bytes`` instead of silently dropping old runs.
    """
    source = normalise_tool_output(raw)
    for name, item in source.items():
        bucket = target.setdefault(name, _blank_tool_output_bucket())
        for field in TOOL_OUTPUT_FIELDS:
            bucket[field] += item[field]
    attributed = sum(item["bytes"] for item in source.values())
    residual = max(0, int(fallback_bytes or 0) - attributed)
    if residual:
        bucket = target.setdefault(UNATTRIBUTED_TOOL, _blank_tool_output_bucket())
        bucket["bytes"] += residual


def finish_tool_output(raw: dict[str, dict]) -> dict[str, dict]:
    return {
        name: _finish_tool_output_bucket(bucket)
        for name, bucket in sorted(raw.items())
    }


def _blank_segments() -> dict:
    return {
        name: {
            "bytes": 0,
            "cache_read": 0,
            "fresh_tokens_est": 0,
            "est_usd": 0.0,
        }
        for name in PROMPT_SEGMENTS
    }


def normalise_segments(raw: object) -> dict:
    """Coerce a stored segment record to the canonical shape, never raising."""
    result = _blank_segments()
    if not isinstance(raw, dict):
        return result
    for name in PROMPT_SEGMENTS:
        item = raw.get(name)
        if isinstance(item, dict):
            result[name]["bytes"] = max(0, int(item.get("bytes", 0) or 0))
            result[name]["cache_read"] = max(0, int(item.get("cache_read", 0) or 0))
            result[name]["fresh_tokens_est"] = max(
                0, int(item.get("fresh_tokens_est", 0) or 0)
            )
            try:
                result[name]["est_usd"] = max(
                    0.0, float(item.get("est_usd", 0.0) or 0.0)
                )
            except (TypeError, ValueError):
                result[name]["est_usd"] = 0.0
        elif isinstance(item, (int, float)) and not isinstance(item, bool):
            result[name]["bytes"] = max(0, int(item))
    return result


def prompt_segments(
    prompt: str,
    *,
    meta: dict | None = None,
    cache_read_tokens: int = 0,
    fresh_tokens: int = 0,
    tool_result_bytes: int = 0,
    basis: str = "off_peak",
) -> dict:
    """Split one assembled prompt into per-segment byte and cost figures.

    Existing SI-038 keys stay in place: ``cache_read`` is allocated across
    segments in proportion to bytes with the rounding remainder given to the
    largest segment, so it always reconciles with the run's ``cacheReadTokens``.
    SI-185 adds ``fresh_tokens_est`` and ``est_usd``: ``fresh_tokens`` is the
    run's cache-miss input (``inputTokens - cacheReadTokens``); the
    ``tool_results`` share is estimated as ``tool_result_bytes / 4`` capped at
    that total, and the remainder is distributed across the prompt segments by
    bytes so per-segment fresh tokens also reconcile with the run. Every fresh
    figure and USD value is an estimate (see ``SEGMENT_FRESH_ALLOCATION`` and
    ``SEGMENT_COST_NOTE``).
    """
    segments = _blank_segments()
    text = prompt or ""
    head, sep, tail = text.partition(CACHE_BREAKPOINT)
    system_bytes = len((head + sep).encode("utf-8"))
    # The CLI injects the role instructions ahead of this prompt, so their
    # bytes are part of the model input but not of ``prompt``. Attribute them
    # to ``agent_prompt`` and take them out of ``system`` so the segment totals
    # still sum to the prompt length (SI-121).
    agent_bytes = min(
        system_bytes, max(0, int((meta or {}).get("agent_prompt_bytes", 0) or 0))
    )
    segments["system"]["bytes"] = system_bytes - agent_bytes
    segments["agent_prompt"]["bytes"] = agent_bytes

    memory_start = tail.find(MEMORY_HEADING)
    output_start = tail.find(OUTPUT_HEADING, memory_start + 1) if memory_start >= 0 else -1
    if memory_start >= 0:
        history = tail[:memory_start]
        memory = tail[memory_start:output_start] if output_start >= 0 else tail[memory_start:]
        if output_start >= 0:
            history += tail[output_start:]
    else:
        history = tail
        memory = ""
    segments["history"]["bytes"] = len(history.encode("utf-8"))
    segments["memory"]["bytes"] = len(memory.encode("utf-8"))
    segments["tool_results"]["bytes"] = max(0, int(tool_result_bytes or 0))

    total_bytes = sum(item["bytes"] for item in segments.values())
    total_cache = max(0, int(cache_read_tokens or 0))
    if total_bytes and total_cache:
        allocated = 0
        largest = PROMPT_SEGMENTS[0]
        for name in PROMPT_SEGMENTS:
            share = total_cache * segments[name]["bytes"] // total_bytes
            segments[name]["cache_read"] = share
            allocated += share
            if segments[name]["bytes"] > segments[largest]["bytes"]:
                largest = name
        segments[largest]["cache_read"] += total_cache - allocated

    # SI-185: split the run's cache-miss input across segments. tool_results
    # gets a byte-derived estimate; the rest of the miss is distributed over
    # the prompt segments by bytes so the fresh column reconciles to the run.
    total_fresh = max(0, int(fresh_tokens or 0))
    if total_fresh:
        tool_estimate = segments["tool_results"]["bytes"] // SEGMENT_BYTES_PER_TOKEN
        tool_fresh = min(total_fresh, tool_estimate)
        segments["tool_results"]["fresh_tokens_est"] = tool_fresh
        remaining = total_fresh - tool_fresh
        prompt_names = ("system", "agent_prompt", "history", "memory")
        prompt_bytes = sum(segments[name]["bytes"] for name in prompt_names)
        if prompt_bytes and remaining:
            allocated = 0
            largest = prompt_names[0]
            for name in prompt_names:
                share = remaining * segments[name]["bytes"] // prompt_bytes
                segments[name]["fresh_tokens_est"] = share
                allocated += share
                if segments[name]["bytes"] > segments[largest]["bytes"]:
                    largest = name
            segments[largest]["fresh_tokens_est"] += remaining - allocated
        elif remaining:
            segments["tool_results"]["fresh_tokens_est"] += remaining

    _, rates = _segment_rates(basis)
    unit = FLASH_PRICING["unit_tokens"]
    for item in segments.values():
        usd = (
            item["cache_read"] * rates["input_cache_hit"]
            + item["fresh_tokens_est"] * rates["input_cache_miss"]
        ) / unit
        item["est_usd"] = round(usd, 6)
    return segments

# Default for the schedule spend guard. The self-improvement loop measured
# ~2.09M input+output tokens in the trailing 7d on 2026-11-19 (~0.70M per
# tick); the human doubled the cap to 10M on 2026-11-22 so the loop keeps
# running (~14 ticks per week). The effective cap belongs in the schedule's
# ``guard`` command in org.json (``--max-tokens``), which wins over this
# default; see system/GUARDS.md for the override and escalation contract.
# Per-task token attribution is bounded: a 7d window can hold thousands of
# runs, and /api/metrics is polled by the panel. The list is sorted by spend so
# the cap keeps the tasks that matter; ``tasks_total`` reports the full count.
TASK_ROLLUP_LIMIT = 200


FETCH_AGENTS = frozenset({"main", "triage", "scout", "resources", "researcher", "clerk", "upstream_search"})
VERIFY_AGENTS = frozenset({"reviewer", "pm"})


def _project_name(message_project, run_project) -> str:
    """SI-139: the message project wins; trim whitespace before fallback."""
    for value in (message_project, run_project):
        name = str(value or "").strip()
        if name:
            return name
    return UNTAGGED_PROJECT


def project_filter(project: str | None) -> str | None:
    """SI-140: normalise a ``--project`` selector; ``untagged`` is a bucket."""
    if project is None:
        return None
    name = str(project).strip()
    if not name:
        return None
    if name.lower() == UNTAGGED_PROJECT:
        return UNTAGGED_PROJECT
    return name


def task_stage(agent: str | None) -> str:
    """Classify one run's agent into its task stage (fetch/implement/verify)."""
    name = str(agent or "").strip().lower()
    if name in VERIFY_AGENTS:
        return "verify"
    if name in FETCH_AGENTS:
        return "fetch"
    return "implement"


DEFAULT_BUDGET_DAYS = 7
# At this fraction of the cap the guard reports a warning band: the tick still
# runs, but an escalation is queued so a human can grant an override before the
# loop reaches the cap instead of being halted without notice.
DEFAULT_BUDGET_WARN_AT = 0.8


# Fixed taxonomy for failed runs (SI-026). ``runs.error`` carries free text, so
# triage needs a small closed set: a batch of failures is judged by class counts
# instead of reading every message. Order matters -- the first matching pattern
# wins, so specific causes (a loop kill that also mentions an exit code) are
# checked before the generic exit/signal bucket.
ERROR_CLASSES = (
    "binary_missing",
    "thinking_400",
    "session_in_use",
    "loop_guard",
    "budget_exhausted",
    "turn_budget",
    "task_budget",
    "result_missing",
    "worker_lost",
    "abandoned",
    "create_exists",
    "kill_pid",
    "agent_load",
    "external_sigterm",
    "provider",
    "exit_timeout",
    "exit_nonzero",
    "exit_signal",
    "unknown",
)

_ERROR_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    # SI-114: the launcher was not on PATH or the install lacks the native
    # package for this platform. Both are typed before a spawn is attempted.
    ("binary_missing", re.compile(
        r"binary_missing|copilot binary not found|no platform package found|"
        r"platform package",
        re.I,
    )),
    # SI-117: the provider rejected replayed thinking blocks. The marker must
    # beat ``provider`` because the provider message also names the API.
    ("thinking_400", re.compile(
        r"content\[\]\.thinking|must be passed back|"
        r"\bthinking\b.{0,40}\b400\b|\b400\b.{0,40}\bthinking\b",
        re.I,
    )),
    # SI-115: a resume named a session another process still owns.
    ("session_in_use", re.compile(
        r"sessioninusee|session\b[^\n]{0,60}\b(?:is\s+)?(?:already\s+)?in\s+use",
        re.I,
    )),
    ("loop_guard", re.compile(r"tool call loop|loop guard|loop kill", re.I)),
    # SI-060 phase 2 emits this when an enforcing stop-loss fails a run
    # (``stop_loss.py`` writes "run stop-loss: budget_exhausted ..."). Phase 1
    # only measured, so this class had no emitter until then.
    ("budget_exhausted", re.compile(
        r"budget exhausted|stop[- ]loss|fresh input budget|run budget (?:exceeded|exhausted)",
        re.I,
    )),
    # SI-088's turn cap writes "turn budget reached (N turns, limit N)"; it is
    # a deliberate cap, not an unknown death.
    ("turn_budget", re.compile(r"turn budget (?:reached|exceeded)", re.I)),
    ("task_budget", re.compile(r"task budget (?:reached|exceeded|exhausted)", re.I)),
    # The checkpoint recovery message does not name result.json, so match both.
    ("result_missing", re.compile(
        r"result\.json|supervisor checkpoint|recovered from final message", re.I
    )),
    ("worker_lost", re.compile(
        r"worker lost|worker disappeared|process lost|supervisor restart|\bstale\b", re.I
    )),
    # ``run.reap_stale_runs`` closes an orphan with "abandoned: ...".
    ("abandoned", re.compile(r"^abandoned:", re.I)),
    # SI-132's frozen corpus also mandates these two tool-failure shapes.
    ("create_exists", re.compile(
        r"already exists as a (?:file|directory)|\bfile exists\b|\bEEXIST\b", re.I
    )),
    ("kill_pid", re.compile(
        r"'kill' command must specify at least one numeric PID", re.I
    )),
    ("agent_load", re.compile(
        r"failed to load|malformed|custom agent|frontmatter|\.agent\.md", re.I
    )),
    # SI-116/SI-117: a SIGTERM death is its own retry decision, so it must not
    # fall through to the generic exit bucket. 143 is the shell form of 128+15.
    ("external_sigterm", re.compile(
        r"external_sigterm|sigterm|signal 15\b|exited with (?:code )?(?:-15|143)\b", re.I
    )),
    ("provider", re.compile(
        r"provider|\bapi\b|rate limit|overloaded|quota|"
        r"connection (?:reset|refused|error)|(?:http|status)\s*(?:401|403|429|5\d\d)",
        re.I,
    )),
    ("exit_timeout", re.compile(r"timed? ?out|timeout|deadline exceeded", re.I)),
    # A plain non-zero agent exit whose tail is opaque. It is a known shape, so
    # it must not be counted as ``unknown`` even when the cause is unreadable.
    ("exit_nonzero", re.compile(r"copilot exited with code \d+", re.I)),
    ("exit_signal", re.compile(r"exited with code -\d+|\bsignal\b|killed|sigterm|sigkill", re.I)),
)


def classify_error(text: str | None) -> str:
    """Map one ``runs.error`` string to the fixed failure taxonomy.

    Always returns one of ``ERROR_CLASSES``; unrecognised text is ``unknown`` so
    the per-class counts keep summing to the failed-run total.
    """
    raw = (text or "").strip()
    if not raw:
        return "unknown"
    for name, pattern in _ERROR_PATTERNS:
        if pattern.search(raw):
            return name
    return "unknown"


# Tool-error taxonomy (SI-111). A failed tool call is a separate unit from a
# failed run: the run often recovers, and its message vocabulary names the
# provider or shell layer instead of the run lifecycle. These classes are
# deliberately not folded into ``ERROR_CLASSES``; ``classify_error`` keeps
# owning ``runs.error`` and ``classify_tool_error`` owns tool completions.
TOOL_ERROR_CLASSES = (
    "already_exists",
    "result_checkpoint",
    "missing_path",
    "invalid_args",
    "denied",
    "timeout",
    "network",
    "exit_code",
    "unknown",
)

# First match wins. Specific causes come before the generic shell/network
# buckets: a timeout that also reports exit 124 is a timeout, not exit_code.
_TOOL_ERROR_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    # SI-197: the run's own supervisor checkpoint is a separate cause from an
    # ordinary create clash, so already_exists counts ordinary files only.
    ("result_checkpoint", re.compile(
        r"result\.json\b[^\n]{0,240}(?:checkpoint|already exists)|"
        r"checkpoint[^\n]{0,240}result\.json\b", re.I
    )),
    ("already_exists", re.compile(
        r"already exists|file exists|\bEEXIST\b|path\b[^\n]{0,80}\bexists\b", re.I
    )),
    ("missing_path", re.compile(
        r"no such file or directory|\bENOENT\b|parent directory does not exist|"
        r"path\b[^\n]{0,80}\b(?:not found|does not exist)\b|"
        r"shell ?id\b[^\n]{0,40}\bnot found\b|unknown shell id|"
        r"cannot find (?:the )?(?:file|path|directory)|\bENOTDIR\b", re.I
    )),
    ("invalid_args", re.compile(
        r"invalid (?:argument|option|parameter|value|view_range)|"
        r"unrecognized (?:argument|option)|unknown (?:option|argument)|"
        r"must specify at least one numeric PID|\bEINVAL\b|"
        r"no match found|multiple matches found|\brequired\s*$|"
        r"usage:\s|\bmissing required\b", re.I
    )),
    ("denied", re.compile(
        r"permission denied|operation not permitted|\bEACCES\b|\bEPERM\b|"
        r"not allowed|denied|blocked|guard rule|policy", re.I
    )),
    ("timeout", re.compile(
        r"timed? ?out|timeout|deadline exceeded|\bETIMEDOUT\b", re.I
    )),
    ("network", re.compile(
        r"connection (?:reset|refused|closed|error|failed)|could not resolve|"
        r"name resolution|network is unreachable|no route to host|"
        r"\bECONNRESET\b|\bECONNREFUSED\b|\bENETUNREACH\b|\bEHOSTUNREACH\b|"
        r"getaddrinfo|\bdns\b|tls handshake|socket (?:error|hang up)|"
        r"failed to fetch|stream (?:error|closed)|rate limit|overloaded|quota|"
        r"(?:http|status)(?: code)?\s*(?:429|5\d\d)", re.I
    )),
    ("exit_code", re.compile(
        r"exit (?:status|code) -?\d+|exited with (?:code )?-?\d+|"
        r"command failed with exit code|non-zero exit", re.I
    )),
)

# Stored classes only name the run taxonomy for rows written before SI-111.
# Normalise them when the message itself is no longer retained.
_TOOL_CLASS_ALIASES = {
    "is_error": "unknown",
    "exit_timeout": "timeout",
    "provider": "network",
    "exit_signal": "exit_code",
    "exit_nonzero": "exit_code",
    # SI-117's frozen-corpus names map onto the tool vocabulary (SI-132).
    "create_exists": "already_exists",
    "kill_pid": "invalid_args",
}


def tool_exit_code(data: dict) -> int | None:
    """The shell exit code a failed completion carries, when it has one."""
    shell = data.get("shellExecution")
    if isinstance(shell, dict):
        value = shell.get("exitCode")
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    for key in ("exitCode", "exit_code"):
        value = data.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


def tool_error(data: dict) -> tuple[str, str]:
    """``(code, message)`` for a failed tool completion; message may be empty."""
    error = data.get("error")
    code, message = "", ""
    if isinstance(error, dict):
        code = str(error.get("code") or "")
        message = str(error.get("message") or error.get("detail") or "")
    elif isinstance(error, str):
        message = error
    elif error not in (None, ""):
        message = str(error)
    if not message:
        result = data.get("result")
        holder = result if isinstance(result, dict) else data
        content = holder.get("content")
        if isinstance(content, str):
            message = content
    return code, message


def classify_tool_error(
    text: str | None, *, code: str = "", exit_code: int | None = None
) -> str:
    """Map one failed-tool message to the fixed tool-error taxonomy.

    Always returns one of ``TOOL_ERROR_CLASSES``; unrecognised text is
    ``unknown`` so ``by_class`` keeps summing to ``tool_total``. A provider
    error code wins over the message, then message patterns, then a non-zero
    shell exit code.
    """
    code_name = str(code or "").strip()
    if code_name in TOOL_ERROR_CLASSES and code_name != "unknown":
        return code_name
    raw = (text or "").strip()
    if raw:
        for name, pattern in _TOOL_ERROR_PATTERNS:
            if pattern.search(raw):
                return name
    if exit_code not in (None, 0):
        return "exit_code"
    return "unknown"


def normalise_tool_class(value: str | None) -> str:
    """Coerce a stored error class into ``TOOL_ERROR_CLASSES``."""
    name = str(value or "").strip()
    if name in TOOL_ERROR_CLASSES:
        return name
    return _TOOL_CLASS_ALIASES.get(name, "unknown")


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    """True when ``table`` exists; fixtures and partial DBs may omit core tables."""
    try:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type IN ('table', 'view') AND name = ?",
            (table,),
        ).fetchone() is not None
    except sqlite3.OperationalError:
        return False


def failure_classes(rows: list[sqlite3.Row]) -> dict:
    """Count failed run rows per class, in fixed enum order."""
    by_class = {name: 0 for name in ERROR_CLASSES}
    for row in rows:
        by_class[classify_error(row["error"])] += 1
    return {"total": len(rows), "by_class": by_class}


_TOOL_FAIL_ACTION = "hook.tool.fail"
_LEGACY_TOOL_RE = re.compile(r"\btool=(\S+)")
_LEGACY_CLASS_RE = re.compile(r"\bclass=([\w-]+)")


def _ledger_key(run_id, call_id, seq=None) -> tuple[str, str]:
    """Identity of one failed call: the call id when present, else its event seq."""
    if call_id:
        return (str(run_id), str(call_id))
    return (str(run_id), f"#{seq}" if seq is not None else "")


def _db_failed_calls(
    conn: sqlite3.Connection, since: str, *, run_ids: set[str] | None = None
) -> dict:
    """DB-paired failed calls since ``since``: key -> tool plus tool-error class.

    Completion events carry only the call id, so each failed call is paired with
    its ``tool.execution_start`` row for the tool name. Ties are dropped by call
    identity, so a duplicated completion event counts once. A completion with no
    call id is kept under its per-run event sequence rather than collapsed.
    The class is recomputed from the stored message (SI-111), so a row written
    before the taxonomy existed is reclassified on every read.
    """
    pairs: dict[tuple[str, str], dict] = {}
    if not (_table_exists(conn, "events") and _table_exists(conn, "runs")):
        return pairs
    failed_rows = conn.execute(
        "SELECT events.run_id AS run_id, events.seq AS seq, events.payload AS payload"
        " FROM events JOIN runs ON runs.id = events.run_id"
        " WHERE runs.started_at >= ? AND events.type = 'tool.execution_complete'"
        " AND events.payload LIKE ?",
        # Cheap prefilter over the stored JSON (all writers use json.dumps
        # defaults, so the separator is ": "); the parsed check below decides.
        (since, '%"success": false%'),
    ).fetchall()
    calls: list[tuple[tuple[str, str], str | None]] = []
    classes: dict[tuple[str, str], str] = {}
    seen: set[tuple[str, str]] = set()
    for row in failed_rows:
        if run_ids is not None and str(row["run_id"]) not in run_ids:
            continue
        payload = db.loads(row["payload"], {}) or {}
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict) or data.get("success") is not False:
            continue
        call_id = data.get("toolCallId") or data.get("tool_call_id")
        key = _ledger_key(row["run_id"], call_id, row["seq"])
        if key in seen:
            continue
        seen.add(key)
        code, message = tool_error(data)
        classes[key] = classify_tool_error(
            message, code=code, exit_code=tool_exit_code(data)
        )
        calls.append((key, str(call_id) if call_id else None))
    if not calls:
        return pairs
    names: dict[tuple[str, str], str] = {}
    run_ids = sorted({key[0] for key, _ in calls})
    # Stay well under SQLite's bound-variable ceiling on older builds.
    for start in range(0, len(run_ids), 400):
        chunk = run_ids[start : start + 400]
        placeholders = ",".join("?" * len(chunk))
        for row in conn.execute(
            "SELECT run_id, payload FROM events"
            f" WHERE run_id IN ({placeholders}) AND type = 'tool.execution_start'",
            chunk,
        ):
            payload = db.loads(row["payload"], {}) or {}
            data = payload.get("data") if isinstance(payload, dict) else None
            if not isinstance(data, dict):
                continue
            call_id = data.get("toolCallId") or data.get("tool_call_id")
            tool = data.get("toolName") or data.get("name")
            if call_id and tool:
                names[(str(row["run_id"]), str(call_id))] = str(tool)
    for key, call_id in calls:
        tool = names.get(key) if call_id else None
        pairs[key] = {
            "tool": tool or UNATTRIBUTED_TOOL,
            "error_class": classes.get(key, "unknown"),
        }
    return pairs


def _hook_failed_calls(
    conn: sqlite3.Connection, since: str, *, run_ids: set[str] | None = None
) -> dict:
    """``tool.fail`` hook rows: the durable failed-call ledger.

    Rows written since SI-106 carry ``tool`` and ``call_id`` in their audit
    detail, so they pair exactly with ``_db_failed_calls``. Rows written since
    SI-111 also carry ``error_class``, so the class survives after the event
    window. Older rows carry only the hook's stdout, from which ``tool=`` and
    ``class=`` are recovered; they stay unpaired and are balanced per run by
    ``_ledger_counts``. Audit retention is longer than the 7-day event window,
    so this ledger still covers calls whose ``tool.execution_complete`` rows
    were pruned.
    """
    ledger = {"paired": {}, "legacy": {}, "rows": 0}
    if not _table_exists(conn, "audit"):
        return ledger
    join_runs = _table_exists(conn, "runs")
    sql = (
        "SELECT audit.target AS target, audit.detail_json AS detail"
        + (", runs.started_at AS started_at" if join_runs else ", NULL AS started_at")
        + " FROM audit"
        + (" LEFT JOIN runs ON runs.id = audit.target" if join_runs else "")
        + " WHERE audit.action = ? AND audit.ts >= ?"
    )
    for row in conn.execute(sql, (_TOOL_FAIL_ACTION, since)):
        run_id = str(row["target"] or "")
        if run_ids is not None and run_id not in run_ids:
            continue
        started = row["started_at"]
        if started and started < since:
            continue
        detail = db.loads(row["detail"], {}) or {}
        if not isinstance(detail, dict):
            detail = {}
        stdout = str(detail.get("stdout") or "")
        tool = str(detail.get("tool") or "").strip()
        if not tool:
            match = _LEGACY_TOOL_RE.search(stdout)
            tool = match.group(1) if match else UNATTRIBUTED_TOOL
        stored_class = detail.get("error_class")
        if not stored_class:
            match = _LEGACY_CLASS_RE.search(stdout)
            stored_class = match.group(1) if match else None
        entry = {
            "tool": tool,
            "error_class": normalise_tool_class(stored_class),
        }
        ledger["rows"] += 1
        call_id = detail.get("call_id") or detail.get("tool_call_id")
        if call_id:
            ledger["paired"][(run_id, str(call_id))] = entry
        else:
            ledger["legacy"].setdefault(run_id, []).append(entry)
    return ledger


def _ledger_counts(db_pairs: dict, hook_ledger: dict) -> dict:
    """One count per failed call from the two views, by tool and by class.

    Calls with a call id are unioned on ``(run_id, call_id)`` so the DB pairing
    and a hook row for the same call contribute once; a hook row can still name
    a tool the DB pairing could not. A pre-SI-106 hook row has no call id, so it
    cannot be paired: per run, the larger of the two views is taken instead of
    summing them, which keeps a legacy row from double counting a DB pair.
    The DB view's class is the one reclassified from the stored message; a
    hook-only or legacy row falls back to the class recorded when it was
    written.
    """
    by_run_db: dict[str, dict] = {}
    for key, entry in db_pairs.items():
        by_run_db.setdefault(key[0], {})[key] = entry
    by_run_hook: dict[str, dict] = {}
    for key, entry in hook_ledger["paired"].items():
        by_run_hook.setdefault(key[0], {})[key] = entry
    legacy = hook_ledger["legacy"]
    by_tool: dict[str, int] = {}
    by_class = {name: 0 for name in TOOL_ERROR_CLASSES}
    for run_id in set(by_run_db) | set(by_run_hook) | set(legacy):
        union = dict(by_run_db.get(run_id, {}))
        for key, entry in by_run_hook.get(run_id, {}).items():
            current = union.get(key)
            if current is None or current.get("tool") in (None, UNATTRIBUTED_TOOL):
                union[key] = entry
        entries = list(union.values())
        legacy_entries = legacy.get(run_id, [])
        if len(legacy_entries) > len(entries):
            entries = list(legacy_entries)
        for entry in entries:
            label = entry.get("tool") or UNATTRIBUTED_TOOL
            by_tool[label] = by_tool.get(label, 0) + 1
            klass = normalise_tool_class(entry.get("error_class"))
            by_class[klass] += 1
    ordered = dict(sorted(by_tool.items(), key=lambda item: (-item[1], item[0])))
    return {
        "tool_total": sum(ordered.values()),
        "by_tool": ordered,
        "by_class": by_class,
    }


def tool_failure_counts(
    conn: sqlite3.Connection, since: str, *, run_ids: set[str] | None = None
) -> dict:
    """Failed tool calls by tool and by class for runs started since ``since``.

    One unit: a failed call is counted once whether the evidence is a DB pair
    (``tool.execution_complete`` joined to ``tool.execution_start``) or a
    ``tool.fail`` hook row. The two sources are unioned by call id, so a call
    seen by both contributes once, and hook rows still count calls whose event
    rows aged out of the 7-day retention window. The window matches
    ``failure_classes``, but the totals differ by unit: one failed run can
    contain several failed calls, and a run that recovers still records them.
    ``tool_total`` therefore reconciles with ``by_tool`` and ``by_class``, not
    with ``total``. ``by_class`` uses the SI-111 tool-error taxonomy; it never
    mixes in the run-level classes from ``failure_classes``.
    """
    if not (_table_exists(conn, "events") or _table_exists(conn, "audit")):
        return {
            "tool_total": 0,
            "by_tool": {},
            "by_class": {name: 0 for name in TOOL_ERROR_CLASSES},
        }
    return _ledger_counts(
        _db_failed_calls(conn, since, run_ids=run_ids),
        _hook_failed_calls(conn, since, run_ids=run_ids),
    )


def concise_counts(conn: sqlite3.Connection, since: str) -> dict:
    """SI-176: agent-invoked read-verb concise adoption and bytes saved."""
    result = {
        "calls": 0,
        "concise_calls": 0,
        "adoption": 0.0,
        "detailed_bytes": 0,
        "concise_bytes": 0,
        "bytes_saved": 0,
        "by_verb": [],
    }
    if not _table_exists(conn, "audit"):
        return result
    try:
        rows = conn.execute(
            "SELECT target, detail_json FROM audit WHERE action = ? AND ts >= ?",
            ("cli.read", since),
        ).fetchall()
    except sqlite3.Error:
        return result
    by_verb: dict[str, dict] = {}
    for row in rows:
        detail = db.loads(row["detail_json"], {}) or {}
        if not isinstance(detail, dict):
            continue
        verb = str(row["target"] or detail.get("verb") or "unknown")
        concise_used = bool(detail.get("concise"))
        detailed = max(0, int(detail.get("detailed_bytes", 0) or 0))
        compact = max(0, int(detail.get("concise_bytes", 0) or 0))
        saved = max(0, int(detail.get("bytes_saved", 0) or 0))
        result["calls"] += 1
        result["concise_calls"] += 1 if concise_used else 0
        result["detailed_bytes"] += detailed
        result["concise_bytes"] += compact
        result["bytes_saved"] += saved
        bucket = by_verb.setdefault(
            verb,
            {
                "verb": verb,
                "calls": 0,
                "concise_calls": 0,
                "detailed_bytes": 0,
                "concise_bytes": 0,
                "bytes_saved": 0,
            },
        )
        bucket["calls"] += 1
        bucket["concise_calls"] += 1 if concise_used else 0
        bucket["detailed_bytes"] += detailed
        bucket["concise_bytes"] += compact
        bucket["bytes_saved"] += saved
    result["adoption"] = (
        round(result["concise_calls"] / result["calls"], 4)
        if result["calls"]
        else 0.0
    )
    result["by_verb"] = [by_verb[name] for name in sorted(by_verb)]
    return result


def _legacy_denial_rule(reason: str) -> str:
    """Rule id for a ``tool.denied`` row written before SI-099.

    Those rows carry only the human reason. The guard's two recurring reasons
    are mapped back to their rule so a window that straddles the change does
    not split one rule across two labels; anything else is unattributed.
    """
    for prefix, rule in LEGACY_DENIAL_RULES:
        if prefix in reason:
            return rule
    return UNATTRIBUTED_RULE


def denial_counts(
    conn: sqlite3.Connection, since: str, *, run_ids: set[str] | None = None
) -> dict:
    """Denied tool calls by guard rule for runs started since ``since`` (SI-099).

    ``tool.denied`` rows are grouped by the stable ``data.rule`` the guard emits.
    Only rules that denied in the window appear, so an absent rule reads as
    zero rather than as a long list of zeroes. Rows from before the rule field
    existed fall back to their reason (see ``_legacy_denial_rule``). The window
    and the run join match ``tool_failure_counts``, but the unit is a denial,
    not a failed call.
    """
    blank = {"total": 0, "by_rule": {}}
    if not (_table_exists(conn, "events") and _table_exists(conn, "runs")):
        return blank
    rows = conn.execute(
        "SELECT events.run_id AS run_id, events.payload FROM events"
        " JOIN runs ON runs.id = events.run_id"
        " WHERE runs.started_at >= ? AND events.type = 'tool.denied'",
        (since,),
    ).fetchall()
    by_rule: dict[str, int] = {}
    for row in rows:
        if run_ids is not None and str(row["run_id"]) not in run_ids:
            continue
        payload = db.loads(row["payload"], {}) or {}
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            continue
        rule = str(data.get("rule") or "").strip()
        rule = rule or _legacy_denial_rule(str(data.get("reason") or ""))
        by_rule[rule] = by_rule.get(rule, 0) + 1
    ordered = dict(sorted(by_rule.items(), key=lambda item: (-item[1], item[0])))
    return {"total": sum(ordered.values()), "by_rule": ordered}


def turn_retry_counts(
    conn: sqlite3.Connection, since: str, *, run_ids: set[str] | None = None
) -> dict:
    """Provider turn retries from ``assistant.turn_retry`` events (SI-195).

    Retry events carry ``"ephemeral": true`` in their payload, but
    :func:`db.is_ephemeral_event` filters by event type, so the rows persist in
    ``events`` and are counted here after the run. ``total`` and ``by_reason``
    count retry events; ``affected_runs`` counts each retrying run once;
    ``by_agent`` counts retry events per run agent and ``runs_by_status``
    counts distinct affected runs per run status. The window and run join match
    :func:`denial_counts`.
    """
    blank = {
        "total": 0,
        "by_reason": {},
        "affected_runs": 0,
        "by_agent": {},
        "runs_by_status": {},
    }
    if not (_table_exists(conn, "events") and _table_exists(conn, "runs")):
        return blank
    rows = conn.execute(
        "SELECT events.run_id AS run_id, events.payload AS payload,"
        " runs.agent AS agent, runs.status AS status FROM events"
        " JOIN runs ON runs.id = events.run_id"
        " WHERE runs.started_at >= ? AND events.type = 'assistant.turn_retry'",
        (since,),
    ).fetchall()
    by_reason: dict[str, int] = {}
    by_agent: dict[str, int] = {}
    affected: dict[str, str] = {}
    for row in rows:
        run_id = str(row["run_id"])
        if run_ids is not None and run_id not in run_ids:
            continue
        payload = db.loads(row["payload"], {}) or {}
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            continue
        reason = str(data.get("reason") or "").strip() or "unknown"
        by_reason[reason] = by_reason.get(reason, 0) + 1
        agent = str(row["agent"] or "").strip() or "unknown"
        by_agent[agent] = by_agent.get(agent, 0) + 1
        affected.setdefault(run_id, str(row["status"] or "").strip() or "unknown")
    runs_by_status: dict[str, int] = {}
    for status in affected.values():
        runs_by_status[status] = runs_by_status.get(status, 0) + 1
    return {
        "total": sum(by_reason.values()),
        "by_reason": dict(
            sorted(by_reason.items(), key=lambda item: (-item[1], item[0]))
        ),
        "affected_runs": len(affected),
        "by_agent": dict(
            sorted(by_agent.items(), key=lambda item: (-item[1], item[0]))
        ),
        "runs_by_status": dict(
            sorted(runs_by_status.items(), key=lambda item: (-item[1], item[0]))
        ),
    }


def guard_routed_counts(
    conn: sqlite3.Connection, since: str, *, run_ids: set[str] | None = None
) -> dict:
    """Capped bash-read routes by guard rule for runs since ``since`` (SI-186).

    ``guard.routed`` rows are grouped by their stable ``data.rule`` (normally
    ``guard_routed``). They are deliberately separate from
    :func:`denial_counts`: a routed call ran under the SI-171 per-verb cap and
    was not a ``tool.denied`` denial.
    """
    blank = {"total": 0, "by_rule": {}}
    if not (_table_exists(conn, "events") and _table_exists(conn, "runs")):
        return blank
    rows = conn.execute(
        "SELECT events.run_id AS run_id, events.payload FROM events"
        " JOIN runs ON runs.id = events.run_id"
        " WHERE runs.started_at >= ? AND events.type = 'guard.routed'",
        (since,),
    ).fetchall()
    by_rule: dict[str, int] = {}
    for row in rows:
        if run_ids is not None and str(row["run_id"]) not in run_ids:
            continue
        payload = db.loads(row["payload"], {}) or {}
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            continue
        rule = str(data.get("rule") or "").strip() or "guard_routed"
        by_rule[rule] = by_rule.get(rule, 0) + 1
    ordered = dict(sorted(by_rule.items(), key=lambda item: (-item[1], item[0])))
    return {"total": sum(ordered.values()), "by_rule": ordered}


def _skill_event_data(payload) -> dict:
    payload = payload
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            return {}
    if not isinstance(payload, dict):
        return {}
    data = payload.get("data")
    return data if isinstance(data, dict) else payload


def skill_load_counts(
    conn: sqlite3.Connection, since: str, *, run_ids: set[str] | None = None
) -> dict:
    """Skill load events and failures for runs started since ``since`` (SI-147).

    ``loaded`` counts ``session.skills_loaded`` events and ``failed`` counts
    ``session.skill_load_fail`` events once per failed call: a duplicated
    completion with the same call id still counts once. ``by_skill`` joins the
    loaded skills named by ``session.skills_loaded`` to the failed loads, so a
    failure shows beside the load count it belongs to. A run with no failed
    load reports ``failed=0`` and an empty failure map; a missing events table
    never errors.
    """
    result = {
        "loaded": 0,
        "failed": 0,
        "loaded_by_skill": {},
        "failed_by_skill": {},
        "failed_by_reason": {},
        "by_skill": [],
    }
    if not _table_exists(conn, "events"):
        return result
    if run_ids is not None and not run_ids:
        return result
    has_runs = _table_exists(conn, "runs")
    if has_runs:
        query = (
            "SELECT events.run_id AS run_id, events.seq AS seq,"
            " events.type AS type, events.payload AS payload"
            " FROM events JOIN runs ON runs.id = events.run_id"
            " WHERE runs.started_at >= ? AND events.type IN (?, ?)"
        )
        params: list = [since, SKILLS_LOADED_EVENT, SKILL_LOAD_FAIL_EVENT]
    else:
        query = (
            "SELECT events.run_id AS run_id, events.seq AS seq,"
            " events.type AS type, events.payload AS payload"
            " FROM events"
            " WHERE events.ts >= ? AND events.type IN (?, ?)"
        )
        params = [since, SKILLS_LOADED_EVENT, SKILL_LOAD_FAIL_EVENT]
    if run_ids is not None:
        placeholders = ",".join("?" for _ in sorted(run_ids))
        query += f" AND events.run_id IN ({placeholders})"
        params.extend(sorted(run_ids))
    try:
        rows = conn.execute(query, params).fetchall()
    except sqlite3.Error:
        return result
    loaded_by_skill: dict[str, int] = {}
    failed_by_skill: dict[str, int] = {}
    failed_by_reason: dict[str, int] = {}
    loaded_events = 0
    seen_failed: set[tuple[str, str]] = set()
    for row in rows:
        event_type = str(row["type"] or "")
        data = _skill_event_data(row["payload"])
        if event_type == SKILLS_LOADED_EVENT:
            loaded_events += 1
            skills = data.get("skills")
            if isinstance(skills, list):
                for item in skills:
                    name = item.get("name") if isinstance(item, dict) else item
                    if isinstance(name, str) and name.strip():
                        clean = name.strip()
                        loaded_by_skill[clean] = loaded_by_skill.get(clean, 0) + 1
            continue
        call_id = (
            data.get("call_id")
            or data.get("toolCallId")
            or data.get("tool_call_id")
        )
        key = (
            (str(row["run_id"]), str(call_id))
            if call_id
            else (str(row["run_id"]), f"#{row['seq']}")
        )
        if key in seen_failed:
            continue
        seen_failed.add(key)
        skill = str(data.get("skill") or data.get("name") or "").strip()
        skill = skill or "(unknown)"
        reason = str(
            data.get("reason") or data.get("error") or ""
        ).strip() or "(unrecorded)"
        failed_by_skill[skill] = failed_by_skill.get(skill, 0) + 1
        failed_by_reason[reason] = failed_by_reason.get(reason, 0) + 1
    ordered_loaded = dict(
        sorted(loaded_by_skill.items(), key=lambda item: (-item[1], item[0]))
    )
    ordered_failed = dict(
        sorted(failed_by_skill.items(), key=lambda item: (-item[1], item[0]))
    )
    ordered_reasons = dict(
        sorted(failed_by_reason.items(), key=lambda item: (-item[1], item[0]))
    )
    names = sorted(set(ordered_loaded) | set(ordered_failed))
    result.update(
        {
            "loaded": loaded_events,
            "failed": len(seen_failed),
            "loaded_by_skill": ordered_loaded,
            "failed_by_skill": ordered_failed,
            "failed_by_reason": ordered_reasons,
            "by_skill": [
                {
                    "skill": name,
                    "loaded": ordered_loaded.get(name, 0),
                    "failed": ordered_failed.get(name, 0),
                }
                for name in names
            ],
        }
    )
    return result


def _seconds_since(value: str | None, *, now: datetime | None = None) -> int | None:
    if not value:
        return None
    try:
        current = _utc_datetime(now) or db.utcnow()
        return max(0, int((current - db.parse_iso(value)).total_seconds()))
    except ValueError:
        return None


def _utc_datetime(value) -> datetime | None:
    """Parse a stored timestamp into an aware UTC datetime, or ``None``."""
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value or "").strip()
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def cost_basis(at=None, *, holidays=None) -> str:
    """``peak`` or ``off_peak`` for a run start time (UTC); unknown -> off_peak."""
    moment = _utc_datetime(at)
    if moment is None:
        return "off_peak"
    if not peak_relevant():
        return "off_peak"
    if _PEAK_WINDOW is not None:
        return "peak" if _PEAK_WINDOW.is_peak(moment) else "off_peak"
    if moment.weekday() >= 5:
        return "off_peak"
    excluded = FLASH_PEAK_EXCLUDED_HOLIDAYS if holidays is None else holidays
    if moment.date().isoformat() in excluded:
        return "off_peak"
    for start, end in FLASH_PEAK_HOURS_UTC:
        if start <= moment.hour < end:
            return "peak"
    return "off_peak"


def _segment_rates(basis: str = "off_peak") -> tuple[str, dict]:
    """Resolve ``basis`` to the effective Flash rate card (SI-185)."""
    if basis == "peak" and not peak_relevant():
        basis = "off_peak"
    rates = FLASH_PRICING["rates"].get(basis) or FLASH_PRICING["rates"]["off_peak"]
    resolved = "peak" if rates is FLASH_PRICING["rates"]["peak"] else "off_peak"
    return resolved, rates


def run_fresh_tokens(usage: dict | None) -> int:
    """Cache-miss input tokens priced at the miss rate (``input - cacheRead``)."""
    usage = usage if isinstance(usage, dict) else {}
    input_tokens = max(0, int(usage.get("inputTokens", 0) or 0))
    cache_read = max(0, int(usage.get("cacheReadTokens", 0) or 0))
    return max(0, input_tokens - cache_read)


def usage_cost(usage: dict | None, *, basis: str = "off_peak") -> dict:
    """Estimate Flash USD for one usage row at ``basis`` (``peak``/``off_peak``).

    ``inputTokens`` is treated as total input with ``cacheReadTokens`` as the
    cache-hit portion. A row with no ``cacheReadTokens`` field is charged as all
    cache-miss input and flags ``cache_split_assumed``, so the display can state
    the assumption instead of failing. When peak rates are not relevant every
    basis is charged off-peak, so a caller asking for ``peak`` never pays the
    uplift the provider does not charge.
    """
    basis, rates = _segment_rates(basis)
    usage = usage if isinstance(usage, dict) else {}
    input_tokens = max(0, int(usage.get("inputTokens", 0) or 0))
    output_tokens = max(0, int(usage.get("outputTokens", 0) or 0))
    raw_hit = usage.get("cacheReadTokens")
    assumed = raw_hit is None and input_tokens > 0
    hit = min(max(0, int(raw_hit or 0)), input_tokens) if raw_hit is not None else 0
    miss = input_tokens - hit
    usd = (
        hit * rates["input_cache_hit"]
        + miss * rates["input_cache_miss"]
        + output_tokens * rates["output"]
    ) / FLASH_PRICING["unit_tokens"]
    return {
        "basis": basis,
        "usd": usd,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_hit_tokens": hit,
        "cache_miss_tokens": miss,
        "cache_split_assumed": assumed,
    }


def cost_summary(usd: float, usd_off_peak: float, usd_peak: float, *,
                 peak_runs: int, off_peak_runs: int, assumed_runs: int,
                 now: datetime | None = None) -> dict:
    """Shape the est.-USD block printed by ``metrics`` and scraped by Prometheus.

    ``est_usd_peak`` is the pre-existing 50% uplift: it is only reported when
    peak rates are relevant, otherwise it equals ``est_usd_off_peak`` so a
    reader cannot see a premium the provider does not charge.
    """
    if not peak_relevant():
        usd_peak = usd_off_peak
    if peak_runs and off_peak_runs:
        basis = "mixed"
    elif peak_runs:
        basis = "peak"
    else:
        basis = "off_peak"
    return {
        "model": FLASH_MODEL,
        "currency": FLASH_PRICING["currency"],
        "est_usd": round(usd, 4),
        "basis": basis,
        "est_usd_off_peak": round(usd_off_peak, 4),
        "est_usd_peak": round(usd_peak, 4),
        "peak_runs": peak_runs,
        "off_peak_runs": off_peak_runs,
        "assumed_cache_miss_runs": assumed_runs,
        # Machine-readable window in force now; the panel badge reads this.
        "current_peak": current_peak(now),
        "assumption": FLASH_CACHE_SPLIT_ASSUMPTION,
        "rates_usd_per_million": FLASH_PRICING["rates"],
        # Same window on two clocks: the UTC string is what the schedule is
        # configured in, the MBT string is the human wall clock. Neither is a
        # contract; machine consumers read ``peak_window`` below. The UTC
        # label shares the frozen clock with ``current_peak`` above.
        "peak_hours_utc": _peak_description_utc(now),
        "peak_hours_mbt": _peak_description(),
        # Same window as peak_hours_utc, but machine-readable so the panel can
        # render the ranges itself instead of echoing this policy string.
        "peak_window": peak_window_structure(),
        "source": FLASH_PRICING["source"],
        "fetched": FLASH_PRICING["fetched"],
    }



def segment_cost_assumption() -> dict:
    """Machine-readable SI-185 assumptions behind ``context.segments`` costs."""
    return {
        "estimate": True,
        "fresh_split_estimate": True,
        "bytes_per_token": SEGMENT_BYTES_PER_TOKEN,
        "cache_read_allocation": SEGMENT_CACHE_READ_ALLOCATION,
        "fresh_allocation": SEGMENT_FRESH_ALLOCATION,
        "note": SEGMENT_COST_NOTE,
        "unit_tokens": FLASH_PRICING["unit_tokens"],
        "pricing_model": FLASH_MODEL,
        "pricing_version": FLASH_PRICING["version"],
        "pricing_currency": FLASH_PRICING["currency"],
        "pricing_rates_usd_per_million": FLASH_PRICING["rates"],
        "pricing_source": FLASH_PRICING["source"],
        "pricing_fetched": FLASH_PRICING["fetched"],
        "cache_split_assumption": FLASH_CACHE_SPLIT_ASSUMPTION,
    }

def series_spec(days: int) -> tuple[timedelta, int]:
    """Bucket width and count for the token series.

    1d is hourly (24 buckets) and 3d is 4-hourly (18 buckets) so the panel can
    plot intraday shape; 7d and longer stay daily, matching ``daily``. The count
    always covers at least the requested window, and buckets are anchored to the
    width so a run at 00:59 and one at 01:00 never share an hourly bucket.
    """
    days = max(1, min(int(days), 365))
    if days <= 1:
        width = timedelta(hours=1)
    elif days <= 3:
        width = timedelta(hours=4)
    else:
        width = timedelta(days=1)
    width_hours = int(width.total_seconds() // 3600)
    return width, (days * 24 + width_hours - 1) // width_hours


def _series_buckets(days: int, now) -> tuple[list[dict], int, int]:
    """Zero-filled, gap-free, ascending token buckets plus (anchor, width_s).

    Buckets end with the one containing ``now`` (the panel's "current" point),
    so starts stay aligned to the width (hour, 4 hours or UTC midnight). The
    snapshot queries runs from the first bucket's start, so no run falls before
    it and each bar covers exactly one bucket width (a whole UTC day for 7d+).
    The clamp below only catches odd future-dated rows.
    """
    width, count = series_spec(days)
    width_seconds = int(width.total_seconds())
    current = _utc_datetime(now) or db.utcnow()
    anchor = int(current.timestamp()) // width_seconds * width_seconds - (count - 1) * width_seconds
    buckets = [
        {
            "start": db.iso(datetime.fromtimestamp(anchor + index * width_seconds, timezone.utc)),
            "input": 0,
            "output": 0,
            "cache_read": 0,
            "cache_write": 0,
            "reasoning": 0,
            "input_cache_miss": 0,
            "total": 0,
            "runs": 0,
            # Estimated USD for this bucket only, split by the basis each run
            # actually started in. Computed here so the panel never re-prices.
            "est_usd": 0.0,
            "est_usd_off_peak": 0.0,
            "est_usd_peak": 0.0,
            "peak_runs": 0,
            "off_peak_runs": 0,
        }
        for index in range(count)
    ]
    return buckets, anchor, width_seconds


MERGE_INTENT_FILENAME = "merge-intent.jsonl"


def _merge_intent_count(home: Path, since: str, until: str) -> int:
    """Merged PRs in the window, from the ``guard merge`` intent records.

    ``guard merge`` appends one JSONL line before every merge it allows; the
    line lands in the live run's out dir or in ``runtime/out/_merge-intent``
    when no run row is live. A merge is the deliverable for cost attribution,
    so a failed read counts zero rather than failing the whole snapshot.
    """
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
            stamp = str(record.get("ts") or "")
            if not stamp or stamp < since or stamp > until:
                continue
            key = (stamp, record.get("repo"), record.get("pr"), record.get("head"))
            seen.add(key)
    return len(seen)


def _artifact_count(home: Path, since: str, until: str) -> int:
    """Artifacts stored in the window, from their ``meta.json`` records."""
    root = Path(home) / "shared" / "artifacts"
    seen: set[str] = set()
    for path in root.glob("**/meta.json"):
        try:
            meta = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, TypeError, ValueError):
            continue
        if not isinstance(meta, dict):
            continue
        stamp = str(meta.get("created_at") or "")
        if not stamp or stamp < since or stamp > until:
            continue
        seen.add(str(meta.get("id") or path.parent.name))
    return len(seen)


def deliverables_inputs(
    home: Path | None, *, since: str, until: str
) -> dict:
    """Read the filesystem-derived deliverable counts once for a window.

    Merged PRs and artifact metadata live outside SQLite, so they are not
    covered by the snapshot's read transaction: a merge or artifact landing
    between two reads (legacy and v2 in the shadow canary) changed only the
    second snapshot's counts (2026-12-28T05:00:25Z ``deliverables`` /
    ``cost_per_merge`` mismatch). Freeze the inputs once per snapshot pair and
    pass the same dict to both snapshot implementations.
    """
    return {
        "merges": _merge_intent_count(home, since, until) if home is not None else 0,
        "artifacts": _artifact_count(home, since, until) if home is not None else 0,
    }


def freeze_deliverables(home: Path | None, *, days: int, now=None) -> dict:
    """Freeze deliverables inputs over the snapshot window starting at series[0]."""
    current = _utc_datetime(now) or db.utcnow()
    series, _, _ = _series_buckets(days, current)
    return deliverables_inputs(home, since=series[0]["start"], until=db.iso(current))


def deliverables(
    home: Path | None,
    *,
    since: str,
    until: str,
    usd: float,
    inputs: dict | None = None,
) -> dict:
    """Cost per deliverable for the window (SI-123).

    The denominator is the durable deliverable count, not a run count: merged
    PRs come from ``guard merge`` intent lines and artifacts from the artifact
    store. A window with no deliverable reports ``None`` ratios instead of
    pretending the spend bought nothing measurable. ``inputs`` carries a
    frozen :func:`deliverables_inputs` dict so a dual read (legacy + v2) sees
    identical filesystem data.
    """
    if inputs is None:
        inputs = deliverables_inputs(home, since=since, until=until)
    merges = int(inputs.get("merges", 0))
    artifacts = int(inputs.get("artifacts", 0))
    cost = round(float(usd), 4)
    return {
        "window_usd": cost,
        "merges": merges,
        "artifacts": artifacts,
        "cost_per_merge": round(cost / merges, 4) if merges else None,
        "cost_per_artifact": round(cost / artifacts, 4) if artifacts else None,
        "source": "guard-merge-intent+artifact-meta",
    }


_CANCEL_UNRECORDED_EXPLANATION = (
    "Rows cancelled before cancel_reason/cancel_detail were written have no "
    "recoverable reason and stay 'unrecorded' rather than guessed. Every cancel "
    "from SI-131 defaults a missing code to a named code, so new rows always "
    "report one."
)


def _cancel_coverage(total: int, reason_unrecorded: int, code_unrecorded: int) -> dict:
    """How many cancellations carry a recorded reason and a named code.

    ``unrecorded`` rows predate the ``cancel_reason``/``cancel_detail`` columns;
    their reason is not recoverable from the row, so they are counted and
    explained rather than silently dropped or guessed (SI-131).
    """
    reason_recorded = max(0, total - reason_unrecorded)
    code_recorded = max(0, total - code_unrecorded)

    def ratio(part: int) -> float:
        return round(part / total, 4) if total else 1.0

    coverage = {
        "total": total,
        "reason_recorded": reason_recorded,
        "reason_unrecorded": reason_unrecorded,
        "reason_ratio": ratio(reason_recorded),
        "code_recorded": code_recorded,
        "code_unrecorded": code_unrecorded,
        "code_ratio": ratio(code_recorded),
    }
    if reason_unrecorded or code_unrecorded:
        coverage["explanation"] = _CANCEL_UNRECORDED_EXPLANATION
    return coverage


def _cancel_lifetime(conn: sqlite3.Connection) -> dict:
    """All-time cancel coverage, so pre-window legacy rows stay accounted for.

    A windowed read can hide the historical rows that predate the reason/code
    columns. Counting them all time and explaining the residue keeps the 108 of
    895 backlog evidence visible instead of silently falling out of a 14d view.
    """
    lifetime = {"total": 0, "reason_unrecorded": 0, "code_unrecorded": 0}
    if not _table_exists(conn, "messages"):
        return lifetime
    try:
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(messages)")}
        rows = conn.execute(
            "SELECT * FROM messages WHERE state = 'cancelled'"
        ).fetchall()
    except sqlite3.Error:
        return lifetime
    reason_missing = 0
    code_missing = 0
    for row in rows:
        if "cancel_reason" not in columns or not str(row["cancel_reason"] or "").strip():
            reason_missing += 1
        raw = row["cancel_detail"] if "cancel_detail" in columns else None
        detail = db.loads(raw, {}) if raw else {}
        code = (
            str((detail or {}).get("code") or "").strip()
            if isinstance(detail, dict)
            else ""
        )
        if not code:
            code_missing += 1
    lifetime.update(
        total=len(rows),
        reason_unrecorded=reason_missing,
        code_unrecorded=code_missing,
    )
    if reason_missing or code_missing:
        lifetime["explanation"] = _CANCEL_UNRECORDED_EXPLANATION
    return lifetime


def cancellations(
    conn: sqlite3.Connection, *, days: int = 7, now: datetime | None = None
) -> dict:
    """Cancelled messages in the window, broken down by recorded reason and code.

    ``cancel_reason`` is written on every cancel and ``set_state`` defaults a
    missing code to a named one (SI-131); rows cancelled before those columns
    existed report ``unrecorded`` so the total still reconciles. ``coverage``
    reports both recorded ratios and explains the unrecorded residue. ``now``
    pins the window edge so a dual read sees one clock.
    """
    days = max(1, min(int(days), 365))
    since = db.iso((_utc_datetime(now) or db.utcnow()) - timedelta(days=days))
    empty = {
        "total": 0,
        "by_reason": {},
        "by_code": {},
        "by_agent": {},
        "by_schedule": {},
        "coverage": _cancel_coverage(0, 0, 0),
        "lifetime": _cancel_lifetime(conn),
    }
    if not _table_exists(conn, "messages"):
        return empty
    known_schedules = (
        {row["id"] for row in conn.execute("SELECT id FROM schedules")}
        if _table_exists(conn, "schedules")
        else set()
    )
    by_reason: dict[str, int] = {}
    by_code: dict[str, int] = {}
    by_agent: dict[str, int] = {}
    by_schedule: dict[str, int] = {}
    total = 0
    rows = conn.execute(
        "SELECT * FROM messages "
        "WHERE state = 'cancelled' AND COALESCE(completed_at, updated_at) >= ?",
        (since,),
    ).fetchall()
    for row in rows:
        reason = (row["cancel_reason"] or "").strip() or "unrecorded"
        agent = row["recipient"] or "unknown"
        key = row["idempotency_key"] or ""
        schedule = key.split(":", 1)[0] if ":" in key else ""
        schedule = schedule if schedule in known_schedules else "unscheduled"
        raw_detail = row["cancel_detail"] if "cancel_detail" in row.keys() else None
        detail = db.loads(raw_detail, {}) if raw_detail else {}
        code = str((detail or {}).get("code") or "").strip() if isinstance(detail, dict) else ""
        code = code or "unrecorded"
        by_reason[reason] = by_reason.get(reason, 0) + 1
        by_code[code] = by_code.get(code, 0) + 1
        by_agent[agent] = by_agent.get(agent, 0) + 1
        by_schedule[schedule] = by_schedule.get(schedule, 0) + 1
        total += 1
    return {
        "total": total,
        "by_reason": dict(sorted(by_reason.items(), key=lambda item: (-item[1], item[0]))),
        "by_code": dict(sorted(by_code.items(), key=lambda item: (-item[1], item[0]))),
        "by_agent": dict(sorted(by_agent.items())),
        "by_schedule": dict(sorted(by_schedule.items())),
        "coverage": _cancel_coverage(
            total,
            by_reason.get("unrecorded", 0),
            by_code.get("unrecorded", 0),
        ),
        "lifetime": _cancel_lifetime(conn),
    }


def deferred_by_window(
    conn: sqlite3.Connection, *, days: int = 7, now: datetime | None = None
) -> dict:
    """Scheduled runs that SI-074 moved out of the peak window.

    The scheduler stamps ``deferred_by_window`` on the message refs it enqueues
    at the nudged slot, so this reads existing run/message metadata instead of a
    second ledger. ``now`` pins the window edge for a frozen clock.
    """
    days = max(1, min(int(days), 365))
    since = db.iso((_utc_datetime(now) or db.utcnow()) - timedelta(days=days))
    data: dict = {"runs": 0, "by_schedule": {}}
    if not (_table_exists(conn, "messages") and _table_exists(conn, "runs")):
        return data
    message_columns = {row["name"] for row in conn.execute("PRAGMA table_info(messages)")}
    run_columns = {row["name"] for row in conn.execute("PRAGMA table_info(runs)")}
    if "refs_json" not in message_columns or not {"message_id", "started_at"} <= run_columns:
        return data
    rows = conn.execute(
        "SELECT m.idempotency_key AS key, m.refs_json AS refs "
        "FROM messages m JOIN runs r ON r.message_id = m.id "
        "WHERE r.started_at >= ?",
        (since,),
    ).fetchall()
    by_schedule: dict[str, int] = {}
    for row in rows:
        refs = db.loads(row["refs"], {}) or {}
        if not isinstance(refs, dict) or not refs.get("deferred_by_window"):
            continue
        key = row["key"] or ""
        schedule = key.split(":", 1)[0] if ":" in key else "unscheduled"
        by_schedule[schedule] = by_schedule.get(schedule, 0) + 1
        data["runs"] += 1
    data["by_schedule"] = dict(sorted(by_schedule.items()))
    return data


def schedule_costs(
    conn: sqlite3.Connection, *, days: int = 7, now: datetime | None = None
) -> list[dict]:
    """Per-schedule run cost, attributed via the scheduler's idempotency key.

    Scheduled messages carry ``<schedule-id>:<slot>`` as their idempotency key.
    The schedule id is whatever ``org.json`` declares (``seed`` accepts any
    explicit id), so attribution asks the ``schedules`` table which ids exist
    instead of assuming a ``sched_`` prefix. ``ticks`` counts runs that actually
    started, not slots skipped by a guard. ``now`` pins the window edge for a
    frozen clock.
    """
    days = max(1, min(int(days), 365))
    since = db.iso((_utc_datetime(now) or db.utcnow()) - timedelta(days=days))
    if not _table_exists(conn, "messages") or not _table_exists(conn, "schedules"):
        return []
    buckets: dict[str, dict] = {}
    rows = conn.execute(
        "SELECT m.idempotency_key AS key, m.refs_json AS refs, "
        "r.status, r.credits, r.tokens_json, r.started_at "
        "FROM messages m JOIN runs r ON r.message_id = m.id "
        "WHERE instr(m.idempotency_key, ':') > 0 "
        "AND substr(m.idempotency_key, 1, instr(m.idempotency_key, ':') - 1) "
        "IN (SELECT id FROM schedules) "
        "AND r.started_at >= ?",
        (since,),
    ).fetchall()
    for row in rows:
        schedule = (row["key"] or "").split(":", 1)[0]
        if not schedule:
            continue
        bucket = buckets.setdefault(
            schedule,
            {
                "schedule": schedule,
                "ticks": 0,
                "completed": 0,
                "failed": 0,
                "nano_aiu": 0.0,
                "credits_per_tick": 0.0,
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_read": 0,
                "cache_write": 0,
                "reasoning": 0,
                "input_cache_miss": 0,
                "total": 0,
                "est_usd": 0.0,
                "peak_ticks": 0,
                "off_peak_ticks": 0,
                "assumed_split_ticks": 0,
                "deferred_by_window": 0,
                "last_tick_at": None,
            },
        )
        status = row["status"] or "unknown"
        tokens = db.loads(row["tokens_json"], {}) or {}
        bucket["ticks"] += 1
        if status == "completed":
            bucket["completed"] += 1
        elif status == "failed":
            bucket["failed"] += 1
        bucket["nano_aiu"] += float(row["credits"] or 0)
        part = token_split(tokens)
        bucket["input_tokens"] += part["input"]
        bucket["output_tokens"] += part["output"]
        for key in ("cache_read", "cache_write", "reasoning", "input_cache_miss", "total"):
            bucket[key] += part[key]
        cost = usage_cost(tokens, basis=cost_basis(row["started_at"]))
        bucket["est_usd"] += cost["usd"]
        bucket["peak_ticks"] += 1 if cost["basis"] == "peak" else 0
        bucket["off_peak_ticks"] += 1 if cost["basis"] == "off_peak" else 0
        bucket["assumed_split_ticks"] += 1 if cost["cache_split_assumed"] else 0
        refs = db.loads(row["refs"], {}) or {}
        if isinstance(refs, dict) and refs.get("deferred_by_window"):
            bucket["deferred_by_window"] += 1
        bucket["last_tick_at"] = max(bucket["last_tick_at"] or "", row["started_at"])
    for bucket in buckets.values():
        if bucket["ticks"]:
            bucket["credits_per_tick"] = round(bucket["nano_aiu"] / bucket["ticks"], 2)
        bucket["nano_aiu"] = round(bucket["nano_aiu"], 2)
        bucket["est_usd"] = round(bucket["est_usd"], 4)
    return [buckets[key] for key in sorted(buckets)]


def agent_costs(
    conn: sqlite3.Connection, *, days: int = 7, now: datetime | None = None
) -> list[dict]:
    """Per-agent run cost over the window, straight from the ``runs`` table.

    Every run row carries the agent that executed it, so no idempotency key or
    schedule row is needed. The bucket shape matches ``schedule_costs`` (with
    ``agent`` in place of ``schedule``) so both scopes report the same numbers.
    ``now`` pins the window edge for a frozen clock.
    """
    days = max(1, min(int(days), 365))
    since = db.iso((_utc_datetime(now) or db.utcnow()) - timedelta(days=days))
    buckets: dict[str, dict] = {}
    rows = conn.execute(
        "SELECT agent, status, credits, tokens_json, started_at FROM runs "
        "WHERE started_at >= ?",
        (since,),
    ).fetchall()
    for row in rows:
        agent = row["agent"] or "unknown"
        bucket = buckets.setdefault(
            agent,
            {
                "agent": agent,
                "ticks": 0,
                "completed": 0,
                "failed": 0,
                "nano_aiu": 0.0,
                "credits_per_tick": 0.0,
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_read": 0,
                "cache_write": 0,
                "reasoning": 0,
                "input_cache_miss": 0,
                "total": 0,
                "est_usd": 0.0,
                "peak_ticks": 0,
                "off_peak_ticks": 0,
                "assumed_split_ticks": 0,
                "last_tick_at": None,
            },
        )
        status = row["status"] or "unknown"
        tokens = db.loads(row["tokens_json"], {}) or {}
        bucket["ticks"] += 1
        if status == "completed":
            bucket["completed"] += 1
        elif status == "failed":
            bucket["failed"] += 1
        bucket["nano_aiu"] += float(row["credits"] or 0)
        part = token_split(tokens)
        bucket["input_tokens"] += part["input"]
        bucket["output_tokens"] += part["output"]
        for key in ("cache_read", "cache_write", "reasoning", "input_cache_miss", "total"):
            bucket[key] += part[key]
        cost = usage_cost(tokens, basis=cost_basis(row["started_at"]))
        bucket["est_usd"] += cost["usd"]
        bucket["peak_ticks"] += 1 if cost["basis"] == "peak" else 0
        bucket["off_peak_ticks"] += 1 if cost["basis"] == "off_peak" else 0
        bucket["assumed_split_ticks"] += 1 if cost["cache_split_assumed"] else 0
        bucket["last_tick_at"] = max(bucket["last_tick_at"] or "", row["started_at"])
    for bucket in buckets.values():
        if bucket["ticks"]:
            bucket["credits_per_tick"] = round(bucket["nano_aiu"] / bucket["ticks"], 2)
        bucket["nano_aiu"] = round(bucket["nano_aiu"], 2)
        bucket["est_usd"] = round(bucket["est_usd"], 4)
    return [buckets[key] for key in sorted(buckets)]


def format_tokens(value: int) -> str:
    """Human-scaled token count for one-line guard reasons (``1.72M``)."""
    value = int(value)
    if value >= 1_000_000:
        return f"{value / 1_000_000:.2f}M"
    if value >= 1_000:
        return f"{value / 1_000:.1f}K"
    return str(value)


def budget_headroom(
    measured: int, max_tokens: int, override_tokens: int | None = None
) -> dict:
    """Headroom fields shared by both budget scopes.

    ``override_cap`` is the escalation ceiling named in the guard (default 2x
    the cap) and is never below the cap in force.
    """
    cap = max(1, int(max_tokens))
    used = max(0, int(measured))
    override = int(override_tokens) if override_tokens else cap * 2
    return {
        "used": used,
        "cap": cap,
        "remaining": max(0, cap - used),
        "override_cap": max(cap, override),
        "pct": round(used * 100.0 / cap, 1),
    }


def _budget_run_tokens(
    conn: sqlite3.Connection,
    *,
    schedule: str | None = None,
    agent: str | None = None,
    days: int = DEFAULT_BUDGET_DAYS,
    now: datetime | None = None,
) -> list[tuple[str, int]]:
    """``(started_at, input+output tokens)`` for runs still inside the window."""
    if not _table_exists(conn, "runs"):
        return []
    since = db.iso(
        (_utc_datetime(now) or db.utcnow()) - timedelta(days=max(1, int(days)))
    )
    if agent is not None:
        rows = conn.execute(
            "SELECT started_at, tokens_json FROM runs "
            "WHERE agent = ? AND started_at >= ?",
            (agent, since),
        ).fetchall()
    else:
        if not _table_exists(conn, "messages") or not _table_exists(conn, "schedules"):
            return []
        rows = conn.execute(
            "SELECT r.started_at AS started_at, r.tokens_json AS tokens_json "
            "FROM messages m JOIN runs r ON r.message_id = m.id "
            "WHERE instr(m.idempotency_key, ':') > 0 "
            "AND substr(m.idempotency_key, 1, instr(m.idempotency_key, ':') - 1) = ? "
            "AND r.started_at >= ?",
            (schedule, since),
        ).fetchall()
    out = []
    for row in rows:
        part = token_split(db.loads(row["tokens_json"], {}) or {})
        out.append((row["started_at"] or "", int(part["input"]) + int(part["output"])))
    out.sort(key=lambda item: item[0])
    return out


def budget_reset_at(
    conn: sqlite3.Connection,
    *,
    schedule: str | None = None,
    agent: str | None = None,
    cap: int,
    days: int = DEFAULT_BUDGET_DAYS,
) -> str | None:
    """First instant the trailing window's spend drops to or below ``cap``.

    A trailing window never resets wholesale: spend ages out run by run. The
    returned UTC timestamp is the earliest run expiry (``started_at + days``)
    after which the remaining spend fits the cap, so a blocked tick knows when
    it can retry. ``None`` when the window has no spend.
    """
    rows = _budget_run_tokens(conn, schedule=schedule, agent=agent, days=days)
    if not rows:
        return None
    target = max(0, sum(tokens for _, tokens in rows) - max(0, int(cap)))
    removed = 0
    for started_at, tokens in rows:
        removed += tokens
        if removed >= target:
            try:
                moment = db.parse_iso(started_at)
            except (TypeError, ValueError):
                return None
            return db.iso(moment + timedelta(days=max(1, int(days))))
    return None


def _headroom_suffix(result: dict) -> str:
    """One-line headroom tail appended to every ``budget_check`` reason."""
    suffix = (
        f"; headroom: used {format_tokens(result['used'])} / cap "
        f"{format_tokens(result['cap'])} ({result['pct']:.1f}%), remaining "
        f"{format_tokens(result['remaining'])}, override cap "
        f"{format_tokens(result['override_cap'])}"
    )
    if result.get("reset_at"):
        suffix += f", next window relief {result['reset_at']}"
    return suffix


def budget_band(measured: int, max_tokens: int, warn_at: float = DEFAULT_BUDGET_WARN_AT) -> str:
    """Classify spend as ``under``, ``warning`` or ``over`` the cap.

    ``warning`` is inclusive of the threshold and still lets the tick run; only
    ``over`` skips it. A non-positive cap is treated as ``over`` so a typo
    cannot silently disable the guard.
    """
    max_tokens = int(max_tokens)
    if max_tokens <= 0 or int(measured) > max_tokens:
        return "over"
    if int(measured) >= max_tokens * max(0.0, min(float(warn_at), 1.0)):
        return "warning"
    return "under"


def budget_check(
    conn: sqlite3.Connection,
    *,
    schedule: str | None = None,
    agent: str | None = None,
    max_tokens: int,
    days: int = DEFAULT_BUDGET_DAYS,
    warn_at: float = DEFAULT_BUDGET_WARN_AT,
    known_agents: set[str] | None = None,
    override_tokens: int | None = None,
) -> dict:
    """Decide whether a schedule's or agent's token spend in the window is within budget.

    The cap is measured in tokens because runners do not report nano-AIU yet,
    so a credits cap would silently pass at zero. ``measured_tokens`` is input
    plus output tokens from ``schedule_costs`` (or ``agent_costs``) -- the same
    numbers ``metrics --schedules`` prints. Reported credits are carried through
    as a secondary signal but never decide the outcome. An unknown schedule id
    or agent name is a configuration error (``error`` set, ``over_budget``
    false); the caller turns it into a nonzero exit so a typo cannot quietly
    disable the guard. Exactly one of ``schedule`` or ``agent`` is required.
    """
    if (schedule is None) == (agent is None):
        raise ValueError("budget_check needs exactly one of schedule= or agent=")
    if agent is not None:
        return _agent_budget_check(
            conn,
            agent=agent,
            max_tokens=max_tokens,
            days=days,
            warn_at=warn_at,
            known_agents=known_agents,
            override_tokens=override_tokens,
        )
    days = max(1, min(int(days), 365))
    max_tokens = max(1, int(max_tokens))
    warn_at = max(0.0, min(float(warn_at), 1.0))
    known = conn.execute("SELECT 1 FROM schedules WHERE id = ? LIMIT 1", (schedule,)).fetchone()
    bucket = next(
        (item for item in schedule_costs(conn, days=days) if item["schedule"] == schedule), None
    )
    measured = int(bucket["input_tokens"]) + int(bucket["output_tokens"]) if bucket else 0
    credits = float(bucket["nano_aiu"]) if bucket else 0.0
    ticks = int(bucket["ticks"]) if bucket else 0
    band = budget_band(measured, max_tokens, warn_at)
    result = {
        "schedule": schedule,
        "days": days,
        "max_tokens": max_tokens,
        "warn_at": warn_at,
        "warn_tokens": int(max_tokens * warn_at),
        "band": band,
        "warning": band == "warning",
        "measured_tokens": measured,
        "input_tokens": int(bucket["input_tokens"]) if bucket else 0,
        "output_tokens": int(bucket["output_tokens"]) if bucket else 0,
        "ticks": ticks,
        "credits": round(credits, 2),
        # Informational estimate; ``measured_tokens`` still decides the band.
        "est_usd": float(bucket["est_usd"]) if bucket else 0.0,
        "cost_basis": (
            "mixed" if bucket and bucket["peak_ticks"] and bucket["off_peak_ticks"]
            else "peak" if bucket and bucket["peak_ticks"]
            else "off_peak"
        ),
        "cost_model": FLASH_MODEL,
        "cost_assumption": FLASH_CACHE_SPLIT_ASSUMPTION,
        "over_budget": band == "over" and bool(known),
        "reason": "",
    }
    result.update(budget_headroom(measured, max_tokens, override_tokens))
    result["reset_at"] = (
        budget_reset_at(conn, schedule=schedule, cap=max_tokens, days=days) if known else None
    )
    if not known:
        result["error"] = f"unknown schedule: {schedule}"
        result["reason"] = result["error"]
    elif not ticks:
        result["reason"] = (
            f"no ticks: {schedule} has no runs in {days}d "
            f"(cap {format_tokens(max_tokens)}); not over budget"
        )
    elif result["over_budget"]:
        result["reason"] = (
            f"over budget: {format_tokens(measured)} tokens in {days}d > "
            f"{format_tokens(max_tokens)} (schedule {schedule}, credits {credits:.2f}); skipping tick"
        )
    elif band == "warning":
        result["reason"] = (
            f"warning: {format_tokens(measured)} tokens in {days}d >= "
            f"{format_tokens(int(max_tokens * warn_at))} ({int(warn_at * 100)}% of cap "
            f"{format_tokens(max_tokens)}; schedule {schedule}); running tick, escalate for override"
        )
    else:
        result["reason"] = (
            f"within budget: {format_tokens(measured)} tokens in {days}d <= "
            f"{format_tokens(max_tokens)} (schedule {schedule}, credits {credits:.2f})"
        )
    result["reason"] += _headroom_suffix(result)
    return result


def _agent_budget_check(
    conn: sqlite3.Connection,
    *,
    agent: str,
    max_tokens: int,
    days: int = DEFAULT_BUDGET_DAYS,
    warn_at: float = DEFAULT_BUDGET_WARN_AT,
    known_agents: set[str] | None = None,
    override_tokens: int | None = None,
) -> dict:
    """Agent-scoped counterpart of ``budget_check``; same cap semantics."""
    days = max(1, min(int(days), 365))
    max_tokens = max(1, int(max_tokens))
    warn_at = max(0.0, min(float(warn_at), 1.0))
    if known_agents is None:
        known = conn.execute("SELECT 1 FROM agents WHERE name = ? LIMIT 1", (agent,)).fetchone()
    else:
        known = agent in known_agents
    bucket = next((item for item in agent_costs(conn, days=days) if item["agent"] == agent), None)
    measured = int(bucket["input_tokens"]) + int(bucket["output_tokens"]) if bucket else 0
    credits = float(bucket["nano_aiu"]) if bucket else 0.0
    ticks = int(bucket["ticks"]) if bucket else 0
    band = budget_band(measured, max_tokens, warn_at)
    result = {
        "agent": agent,
        "scope": "agent",
        "days": days,
        "max_tokens": max_tokens,
        "warn_at": warn_at,
        "warn_tokens": int(max_tokens * warn_at),
        "band": band,
        "warning": band == "warning",
        "measured_tokens": measured,
        "input_tokens": int(bucket["input_tokens"]) if bucket else 0,
        "output_tokens": int(bucket["output_tokens"]) if bucket else 0,
        "ticks": ticks,
        "credits": round(credits, 2),
        # Informational estimate; ``measured_tokens`` still decides the band.
        "est_usd": float(bucket["est_usd"]) if bucket else 0.0,
        "cost_basis": (
            "mixed" if bucket and bucket["peak_ticks"] and bucket["off_peak_ticks"]
            else "peak" if bucket and bucket["peak_ticks"]
            else "off_peak"
        ),
        "cost_model": FLASH_MODEL,
        "cost_assumption": FLASH_CACHE_SPLIT_ASSUMPTION,
        "over_budget": band == "over" and bool(known),
        "reason": "",
    }
    result.update(budget_headroom(measured, max_tokens, override_tokens))
    result["reset_at"] = (
        budget_reset_at(conn, agent=agent, cap=max_tokens, days=days) if known else None
    )
    if not known:
        result["error"] = f"unknown agent: {agent}"
        result["reason"] = result["error"]
    elif not ticks:
        result["reason"] = (
            f"no ticks: agent {agent} has no runs in {days}d "
            f"(cap {format_tokens(max_tokens)}); not over budget"
        )
    elif result["over_budget"]:
        result["reason"] = (
            f"over budget: {format_tokens(measured)} tokens in {days}d > "
            f"{format_tokens(max_tokens)} (agent {agent}, credits {credits:.2f}); skipping tick"
        )
    elif band == "warning":
        result["reason"] = (
            f"warning: {format_tokens(measured)} tokens in {days}d >= "
            f"{format_tokens(int(max_tokens * warn_at))} ({int(warn_at * 100)}% of cap "
            f"{format_tokens(max_tokens)}; agent {agent}); running tick, escalate for override"
        )
    else:
        result["reason"] = (
            f"within budget: {format_tokens(measured)} tokens in {days}d <= "
            f"{format_tokens(max_tokens)} (agent {agent}, credits {credits:.2f})"
        )
    result["reason"] += _headroom_suffix(result)
    return result


def _escape(value: str) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _window_line(data: dict) -> str:
    """Describe the window by the bucket dates it covers, not just "since"."""
    days = data.get("window_days")
    series = data.get("series") or []
    since = data.get("since")
    if len(series) < 2:
        return f"window: {days}d since {since}"
    first, last = series[0], series[-1]
    start, end = _parse_ts(first["start"]), _parse_ts(last["start"])
    step = (end - start).total_seconds() / (len(series) - 1) if start and end else 0
    if step >= 86400:
        first_day, last_day = first["start"][:10], last["start"][:10]
        return (
            f"window: last {days} whole UTC days {first_day}..{last_day}"
            f" (since {since}; {last_day} partial)"
        )
    return (
        f"window: {days}d {first['start']}..{last['start']}"
        f" ({len(series)} buckets of {int(step // 3600)}h; since {since})"
    )


def render_prometheus(data: dict) -> str:
    lines = [
        f"# {_window_line(data)}",
        "# HELP agents_messages Current messages by state.",
        "# TYPE agents_messages gauge",
    ]
    for state, count in sorted(data["messages"].items()):
        lines.append(f'agents_messages{{state="{_escape(state)}"}} {count}')
    lines += [
        "# HELP agents_active_runs Runs currently marked running.",
        "# TYPE agents_active_runs gauge",
        f"agents_active_runs {data['running']}",
        "# HELP agents_oldest_queued_seconds Age of the oldest queued message.",
        "# TYPE agents_oldest_queued_seconds gauge",
        f"agents_oldest_queued_seconds {data['oldest_queued_seconds'] or 0}",
        "# HELP agents_runs_total Runs in the window.",
        "# TYPE agents_runs_total gauge",
        f"agents_runs_total {data['runs']['total']}",
    ]
    for status, count in sorted(data["runs"]["by_status"].items()):
        lines.append(f'agents_runs{{status="{_escape(status)}"}} {count}')
    concise_data = data.get("concise") or {}
    lines += [
        "# HELP agents_concise_calls Read-verb invocations recorded in the window.",
        "# TYPE agents_concise_calls gauge",
        f"agents_concise_calls {int(concise_data.get('calls', 0) or 0)}",
        "# HELP agents_concise_adoption Share of read-verb calls using concise output.",
        "# TYPE agents_concise_adoption gauge",
        f"agents_concise_adoption {float(concise_data.get('adoption', 0.0) or 0.0)}",
        "# HELP agents_concise_bytes_saved Bytes saved by concise output.",
        "# TYPE agents_concise_bytes_saved gauge",
        f"agents_concise_bytes_saved {int(concise_data.get('bytes_saved', 0) or 0)}",
    ]
    lines += [
        "# HELP agents_tokens_total Tokens in the window.",
        "# TYPE agents_tokens_total gauge",
    ]
    for kind, count in sorted(data["tokens"].items()):
        lines.append(f'agents_tokens_total{{kind="{_escape(kind)}"}} {count}')
    lines += [
        "# HELP agents_context_bytes Tool-output bytes kept in the window.",
        "# TYPE agents_context_bytes gauge",
        f"agents_context_bytes {data['context']['bytes']}",
        "# HELP agents_context_omitted_bytes Tool-output bytes omitted by the ceiling.",
        "# TYPE agents_context_omitted_bytes gauge",
        f"agents_context_omitted_bytes {data['context']['omitted_bytes']}",
        "# HELP agents_context_bytes_truncated Tool-output bytes omitted by the ceiling.",
        "# TYPE agents_context_bytes_truncated gauge",
        f"agents_context_bytes_truncated {data['context']['truncated_bytes']}",
        "# HELP agents_nano_aiu_total Nano AIU reported in the window.",
        "# TYPE agents_nano_aiu_total gauge",
        f"agents_nano_aiu_total {data['nano_aiu']}",
    ]
    skills = data.get("skills") or {}
    lines += [
        "# HELP agents_skill_loads_total session.skills_loaded events in the window.",
        "# TYPE agents_skill_loads_total gauge",
        f"agents_skill_loads_total {int(skills.get('loaded', 0) or 0)}",
        "# HELP agents_skill_load_failures_total session.skill_load_fail events in the window.",
        "# TYPE agents_skill_load_failures_total gauge",
        f"agents_skill_load_failures_total {int(skills.get('failed', 0) or 0)}",
    ]
    for skill, count in (skills.get("failed_by_skill") or {}).items():
        lines.append(
            f'agents_skill_load_failures{{skill="{_escape(skill)}"}} {count}'
        )
    for row in skills.get("agents") or []:
        agent_name = _escape(str(row.get("agent") or ""))
        lines.append(
            f'agents_skill_index_items{{agent="{agent_name}"}}'
            f' {int(row.get("skills_index_items", 0) or 0)}'
        )
        lines.append(
            f'agents_skill_body_reads{{agent="{agent_name}"}}'
            f' {int(row.get("skill_body_reads", 0) or 0)}'
        )
    cost = data.get("cost") or {}
    lines += [
        "# HELP agents_est_usd_total Estimated USD from the deepseek-flash price table.",
        "# TYPE agents_est_usd_total gauge",
        f'agents_est_usd_total{{basis="time_of_day"}} {float(cost.get("est_usd", 0.0))}',
        f'agents_est_usd_total{{basis="off_peak"}} {float(cost.get("est_usd_off_peak", 0.0))}',
        f'agents_est_usd_total{{basis="peak"}} {float(cost.get("est_usd_peak", 0.0))}',
    ]
    deferred = data.get("deferred_by_window") or {}
    lines += [
        "# HELP agents_deferred_by_window_total Scheduled runs moved out of the peak window.",
        "# TYPE agents_deferred_by_window_total gauge",
        f"agents_deferred_by_window_total {int(deferred.get('runs', 0))}",
    ]
    for schedule_id, count in sorted((deferred.get("by_schedule") or {}).items()):
        lines.append(
            f'agents_deferred_by_window{{schedule="{_escape(schedule_id)}"}} {count}'
        )
    failures = data.get("failures") or {}
    by_tool = failures.get("by_tool") or {}
    lines += [
        "# HELP agents_tool_failures_total Failed tool calls in the window, by tool.",
        "# TYPE agents_tool_failures_total gauge",
    ]
    for tool, count in sorted(by_tool.items()):
        lines.append(f'agents_tool_failures_total{{tool="{_escape(tool)}"}} {count}')
    lines += [
        "# HELP agents_cancelled_total Messages cancelled in the window.",
        "# TYPE agents_cancelled_total gauge",
        f"agents_cancelled_total {data['cancellations']['total']}",
    ]
    # ``reason`` carries free text and is kept for existing dashboards.
    # Deprecated by SI-025: prefer agents_cancelled_total{code="..."}.
    for reason, count in sorted(data["cancellations"]["by_reason"].items()):
        lines.append(f'agents_cancelled{{reason="{_escape(reason)}"}} {count}')
    for code, count in sorted(data["cancellations"]["by_code"].items()):
        lines.append(f'agents_cancelled_total{{code="{_escape(code)}"}} {count}')
    for agent in data["agents"]:
        name = _escape(agent["name"])
        lines.append(f'agents_agent_runs{{agent="{name}"}} {agent["runs"]}')
        for kind in ("input", "input_cache_miss", "cache_read", "cache_write",
                     "output", "reasoning", "total"):
            value = agent["input_tokens"] if kind == "input" else (
                agent["output_tokens"] if kind == "output" else agent.get(kind, 0))
            lines.append(f'agents_agent_tokens{{agent="{name}",kind="{kind}"}} {value}')
    if data.get("models"):
        lines += [
            "# HELP agents_model_runs Runs per model in the window.",
            "# TYPE agents_model_runs gauge",
        ]
        for model in data["models"]:
            name = _escape(model["model"])
            lines.append(
                f'agents_model_runs{{model="{name}",tier="{_escape(model["tier"])}"}} {model["runs"]}'
            )
            lines.append(
                f'agents_model_fallbacks{{model="{name}",tier="{_escape(model["tier"])}"}} {model["fallbacks"]}'
            )
            for kind in ("input", "input_cache_miss", "cache_read", "cache_write",
                         "output", "reasoning", "total"):
                value = model["input_tokens"] if kind == "input" else (
                    model["output_tokens"] if kind == "output" else model.get(kind, 0))
                lines.append(
                    f'agents_model_tokens{{model="{name}",kind="{kind}"}} {value}'
                )
    coverage = data.get("models_coverage") or {}
    if coverage:
        lines += [
            "# HELP agents_model_tokens_unattributed Headline tokens whose run had no per-model usage.",
            "# TYPE agents_model_tokens_unattributed gauge",
            f'agents_model_tokens_unattributed {coverage.get("unattributed_total", 0)}',
        ]
    return "\n".join(lines) + "\n"


def _parse_ts(value) -> object:
    from datetime import datetime, timezone

    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round(fraction * (len(ordered) - 1)))))
    return round(ordered[index], 3)


def _run_seconds(started_at, ended_at) -> float | None:
    """Wall-clock seconds for a finished run; None when unusable or negative."""
    start, end = _parse_ts(started_at), _parse_ts(ended_at)
    if start is None or end is None:
        return None
    seconds = (end - start).total_seconds()
    return seconds if seconds >= 0 else None


def _duration_stats(seconds: list[float]) -> dict:
    return {
        "runs": len(seconds),
        "p50_seconds": _percentile(seconds, 0.5),
        "p90_seconds": _percentile(seconds, 0.9),
    }
