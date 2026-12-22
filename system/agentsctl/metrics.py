"""Operational metrics from the DB, for the CLI, web API and scrapers.

Everything is derived from durable rows, so a restarted supervisor reports the
same numbers. The window applies to runs and message counts; queue depth gauges
stay current.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from . import db, mbt, shadow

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


def _peak_description_utc() -> str:
    """Peak hours on the UTC clock, derived from the configured window.

    ``spend.peak_window`` is stored in its own zone; this converts each range
    to UTC and moves the weekday label with it, so the paid hours are readable
    without the MBT shift. A DST zone is labelled with the offset in force now
    (the schedule's own zone decides the wall clock), which is why the text is
    derived per call rather than cached.
    """
    described = _effective_peak_window().describe()
    index = {label.lower(): number for number, label in enumerate(_WEEKDAY_LABELS)}
    days = [
        index[name.lower()[:3]]
        for name in described["days"]
        if name.lower()[:3] in index
    ]
    anchor_local = db.utcnow().astimezone(ZoneInfo(described["tz"]))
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

# SI-141: a task's runs fall into three stages so a retry that front-loads
# input tokens is visible on the task row. Advisory/recon roles fetch context,
# implementation roles change code, and review/lead roles verify and merge.
TASK_STAGES = ("fetch", "implement", "verify")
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

DEFAULT_BUDGET_TOKENS = 10_000_000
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


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    """Column names for a table, empty when it does not exist (minimal fixtures)."""
    try:
        return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    except sqlite3.OperationalError:
        return set()


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    """True when ``table`` exists; fixtures and partial DBs may omit core tables."""
    try:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type IN ('table', 'view') AND name = ?",
            (table,),
        ).fetchone() is not None
    except sqlite3.OperationalError:
        return False


def _runs_has_error_column(conn: sqlite3.Connection) -> bool:
    """True when ``runs`` carries the SI-026 ``error`` column.

    Fixtures and pre-migration DBs build a minimal ``runs`` table, so the
    metrics query must not assume the column exists.
    """
    try:
        return any(row[1] == "error" for row in conn.execute("PRAGMA table_info(runs)"))
    except sqlite3.OperationalError:
        return False


def _window_run_rows(conn: sqlite3.Connection, since: str) -> list[sqlite3.Row]:
    """Run rows started since ``since`` with optional schema columns as NULL."""
    has_messages = _table_exists(conn, "messages")
    run_columns = _table_columns(conn, "runs")
    message_columns = _table_columns(conn, "messages")
    error_select = "error" if _runs_has_error_column(conn) else "'' AS error"
    ended_select = "runs.ended_at" if "ended_at" in run_columns else "NULL AS ended_at"
    project_select = "runs.project" if "project" in run_columns else "NULL AS project"
    has_message_id = "message_id" in run_columns
    message_id_select = "runs.message_id" if has_message_id else "NULL AS message_id"
    join_messages = (
        " LEFT JOIN messages ON messages.id = runs.message_id"
        if has_message_id and has_messages
        else ""
    )
    message_project = (
        "messages.project AS message_project"
        if has_messages and has_message_id and "project" in message_columns
        else "NULL AS message_project"
    )
    message_subject = (
        "messages.subject AS message_subject"
        if has_messages and has_message_id and "subject" in message_columns
        else "NULL AS message_subject"
    )
    return conn.execute(
        "SELECT runs.id AS run_id, runs.agent, runs.status, runs.tokens_json,"
        f" runs.credits, runs.started_at, {ended_select}, {project_select}, {message_id_select},"
        f" {message_project}, {message_subject},"
        f" {error_select} FROM runs{join_messages}"
        " WHERE runs.started_at >= ?",
        (since,),
    ).fetchall()


def scoped_run_ids(
    conn: sqlite3.Connection, since: str, project: str | None
) -> set[str] | None:
    """Run ids for one project's window (SI-154); ``None`` when unscoped."""
    selected = project_filter(project)
    if selected is None:
        return None
    return {
        str(row["run_id"])
        for row in _window_run_rows(conn, since)
        if _project_name(row["message_project"], row["project"]) == selected
    }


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


def tool_failure_reconciliation(
    conn: sqlite3.Connection, since: str, *, run_ids: set[str] | None = None
) -> dict:
    """Both failed-call counts side by side for a window (SI-106).

    ``hook_rows`` is the durable ``tool.fail`` ledger; ``db_paired`` is the
    event pairing, which only reaches back to the oldest retained completion
    event (``events_since``). ``counted`` is the single unit used by
    ``tool_failure_counts``. In a fixture with one failed call all three are 1;
    on a live 14-day window ``hook_rows`` is expected to exceed ``db_paired``
    once events older than the retention window have been pruned.
    """
    db_pairs = _db_failed_calls(conn, since, run_ids=run_ids)
    hook_ledger = _hook_failed_calls(conn, since, run_ids=run_ids)
    counts = _ledger_counts(db_pairs, hook_ledger)
    events_since = None
    if _table_exists(conn, "events"):
        row = conn.execute(
            "SELECT MIN(ts) FROM events WHERE type = 'tool.execution_complete'"
        ).fetchone()
        events_since = row[0] if row else None
    return {
        "since": since,
        "hook_rows": hook_ledger["rows"],
        "hook_rows_paired": len(hook_ledger["paired"]),
        "db_paired": len(db_pairs),
        "overlap": len(set(db_pairs) & set(hook_ledger["paired"])),
        "counted": counts["tool_total"],
        "by_tool": counts["by_tool"],
        "events_since": events_since,
    }


def render_tool_failure_reconciliation(report: dict) -> str:
    """Text block printing both failed-call counts and the counted unit."""
    events_since = report.get("events_since")
    db_line = f"  db paired calls:     {report.get('db_paired', 0)}"
    if events_since:
        db_line += f"  (events retained from {events_since})"
    return "\n".join(
        [
            f"tool-failure reconciliation (since {report.get('since')}):",
            f"  tool.fail hook rows: {report.get('hook_rows', 0)}"
            f"  (paired={report.get('hook_rows_paired', 0)})",
            db_line,
            f"  overlap dropped:     {report.get('overlap', 0)}",
            f"  counted once:        {report.get('counted', 0)}",
        ]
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


def _seconds_since(value: str | None) -> int | None:
    if not value:
        return None
    try:
        return max(0, int((db.utcnow() - db.parse_iso(value)).total_seconds()))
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
        # contract; machine consumers read ``peak_window`` below.
        "peak_hours_utc": _peak_description_utc(),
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


def deliverables(
    home: Path | None, *, since: str, until: str, usd: float
) -> dict:
    """Cost per deliverable for the window (SI-123).

    The denominator is the durable deliverable count, not a run count: merged
    PRs come from ``guard merge`` intent lines and artifacts from the artifact
    store. A window with no deliverable reports ``None`` ratios instead of
    pretending the spend bought nothing measurable.
    """
    merges = _merge_intent_count(home, since, until) if home is not None else 0
    artifacts = _artifact_count(home, since, until) if home is not None else 0
    cost = round(float(usd), 4)
    return {
        "window_usd": cost,
        "merges": merges,
        "artifacts": artifacts,
        "cost_per_merge": round(cost / merges, 4) if merges else None,
        "cost_per_artifact": round(cost / artifacts, 4) if artifacts else None,
        "source": "guard-merge-intent+artifact-meta",
    }


def snapshot(
    conn: sqlite3.Connection,
    *,
    days: int = 7,
    schedules: bool = False,
    home: Path | None = None,
    now: datetime | None = None,
    project: str | None = None,
) -> dict:
    days = max(1, min(int(days), 365))
    selected_project = project_filter(project)
    # ``rate_now`` is only a test seam for the rate window; the run window
    # still starts from the live clock below.
    rate_now = now
    now = db.utcnow()
    # Start the run window at the first bucket rather than ``now - days``.
    # Buckets are anchored to UTC midnight (daily) or the bucket width, so a
    # window measured back from "now" leaves part of a leading bucket before
    # the first one; those runs folded into the first bar and made a daily bar
    # ~2x a real day. Aligning the query to the anchor gives every daily bar
    # exactly one whole UTC day and keeps sum(series) == sum(daily).
    series, series_anchor, series_width = _series_buckets(days, now)
    since = series[0]["start"]

    # A partial DB can carry runs.message_id without a messages table; count
    # nothing rather than failing the whole snapshot on the missing table.
    has_messages = _table_exists(conn, "messages")
    message_counts = {}
    queue_counts = {}
    if has_messages:
        # SI-105: the messages block shares the run window, so a 7d read and a
        # 14d read report different totals. The old query grouped every row,
        # which made the block a lifetime count under any --days value.
        # SI-135: ``since`` is the first series bucket's ``start``, so the block
        # shares its edges with the bars instead of ``now - days``.
        message_counts = {
            row["state"]: int(row["n"])
            for row in conn.execute(
                "SELECT state, COUNT(*) AS n FROM messages"
                " WHERE created_at >= ? GROUP BY state",
                (since,),
            )
        }
        # Queue depth is a current gauge, not a window: a queued message older
        # than the window still needs a worker, so it keeps counting in
        # ``queued``/``running`` even when it falls out of ``messages``.
        queue_counts = {
            row["state"]: int(row["n"])
            for row in conn.execute("SELECT state, COUNT(*) AS n FROM messages GROUP BY state")
        }
    oldest = (
        conn.execute(
            "SELECT created_at FROM messages WHERE state = 'queued' ORDER BY created_at LIMIT 1"
        ).fetchone()
        if has_messages
        else None
    )
    queued = queue_counts.get("queued", 0)
    running = queue_counts.get("running", 0) + queue_counts.get("claimed", 0)

    agents: dict[str, dict] = {}
    for row in (
        conn.execute("SELECT name, role, state FROM agents ORDER BY name")
        if _table_exists(conn, "agents")
        else []
    ):
        agents[row["name"]] = {
            "name": row["name"],
            "role": row["role"],
            "state": row["state"],
            "messages": {},
            "runs": 0,
            "completed": 0,
            "failed": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read": 0,
            "cache_write": 0,
            "reasoning": 0,
            "input_cache_miss": 0,
            "total": 0,
            "context_bytes": 0,
            "nano_aiu": 0.0,
            "last_run_at": None,
            "subagents": {},
        }
    if has_messages:
        for row in conn.execute(
            "SELECT recipient, state, COUNT(*) AS n FROM messages"
            " WHERE created_at >= ? GROUP BY recipient, state",
            (since,),
        ):
            agent = agents.setdefault(
                row["recipient"],
                {
                    "name": row["recipient"],
                    "role": "",
                    "state": "unknown",
                    "messages": {},
                    "runs": 0,
                    "completed": 0,
                    "failed": 0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cache_read": 0,
                    "cache_write": 0,
                    "reasoning": 0,
                    "input_cache_miss": 0,
                    "total": 0,
                    "context_bytes": 0,
                    "nano_aiu": 0.0,
                    "last_run_at": None,
                    "subagents": {},
                },
            )
            agent["messages"][row["state"]] = int(row["n"])

    runs_by_status: dict[str, int] = {}
    daily: dict[str, dict] = {}
    token_totals = blank_token_totals()
    cost_totals = {
        "usd": 0.0,
        "usd_off_peak": 0.0,
        "usd_peak": 0.0,
        "peak_runs": 0,
        "off_peak_runs": 0,
        "assumed_runs": 0,
    }
    context_totals = {
        "bytes": 0,
        "kept_bytes": 0,
        "seen_bytes": 0,
        "omitted_bytes": 0,
        "deduped_bytes": 0,
        "delta_repeats": 0,
        "delta_saved_bytes": 0,
        "truncated_bytes": 0,
        "truncations": 0,
        "prompt_bytes": 0,
        "prompt_runs": 0,
        "segment_runs": 0,
        "segments": _blank_segments(),
        # SI-037: replay/compaction totals from each run's prompt meta. A run
        # with no replayed history contributes nothing, so a fresh install
        # reports zeros.
        "replay_runs": 0,
        "compactions": 0,
        "compaction_saved_bytes": 0,
        "compaction_compacted_bytes": 0,
        # SI-181: history compaction savings split by tool class (read/edit/
        # test/other), exposed as history_saved_bytes.by_class.
        "history_saved_bytes": {"total": 0, "by_class": {}},
        # SI-119: bytes dropped from the run's kept tool output (live budget
        # and replayed history) and any spill file the report cannot resolve.
        "evicted_bytes": 0,
        "evicted_calls": 0,
        "unresolved_spills": 0,
        # SI-144: bytes freed by deleting a finished run's unreferenced spills.
        "spills_reclaimed_bytes": 0,
        # SI-145: memory segment bytes attributed to injected keys (and the
        # framing remainder that is not a key line).
        "memory_key_bytes": 0,
        "memory_framing_bytes": 0,
        # SI-184: per-tool/per-verb calls, kept bytes, truncations, dedupe
        # savings and JSON share. Sums reconcile with kept_bytes above.
        "path_omitted_bytes": 0,
        # SI-183: bytes added by the spill digest lines attached to elisions.
        "spill_digest_bytes": 0,
        "by_tool": {},
        "by_verb": {},
    }
    memory_key_totals: dict[tuple[str, str], dict] = {}
    nano_aiu_total = 0.0
    model_attributed_total = 0
    models_totals: dict[str, dict] = {}
    failed_rows: list[sqlite3.Row] = []
    projects_totals: dict[str, dict] = {}
    tasks_totals: dict[str, dict] = {}
    prompt_rows: list[dict] = []
    skill_agents: dict[str, dict] = {}
    agent_seconds: dict[str, list[float]] = {}
    project_seconds: dict[str, list[float]] = {}
    all_seconds: list[float] = []
    # Fixtures and pre-migration DBs can lag the current schema, so optional
    # columns are projected as NULL rather than making the whole snapshot fail.
    run_rows = _window_run_rows(conn, since)
    if selected_project is not None:
        # SI-154: scope every run-derived block (runs, tokens, cost, failures,
        # agents, daily, series, models) to the selected project. Attribution
        # matches the unscoped per-project rows: message project wins over run.
        run_rows = [
            row
            for row in run_rows
            if _project_name(row["message_project"], row["project"]) == selected_project
        ]
    selected_run_ids = (
        {str(row["run_id"]) for row in run_rows}
        if selected_project is not None
        else None
    )
    for row in run_rows:
        agent = agents.setdefault(
            row["agent"],
            {
                "name": row["agent"],
                "role": "",
                "state": "unknown",
                "messages": {},
                "runs": 0,
                "completed": 0,
                "failed": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_read": 0,
                "cache_write": 0,
                "reasoning": 0,
                "input_cache_miss": 0,
                "total": 0,
                "context_bytes": 0,
                "nano_aiu": 0.0,
                "last_run_at": None,
            },
        )
        status = row["status"] or "unknown"
        runs_by_status[status] = runs_by_status.get(status, 0) + 1
        tokens = db.loads(row["tokens_json"], {}) or {}
        part = token_split(tokens)
        own_part, run_subagents = subagent_split(tokens)
        credits = float(row["credits"] or 0)
        cost = usage_cost(tokens, basis=cost_basis(row["started_at"]))
        cost_off_peak = usage_cost(tokens, basis="off_peak")["usd"]
        cost_peak = usage_cost(tokens, basis="peak")["usd"]
        cost_totals["usd"] += cost["usd"]
        cost_totals["usd_off_peak"] += cost_off_peak
        cost_totals["usd_peak"] += cost_peak
        if cost["basis"] == "peak":
            cost_totals["peak_runs"] += 1
        else:
            cost_totals["off_peak_runs"] += 1
        if cost["cache_split_assumed"]:
            cost_totals["assumed_runs"] += 1
        # Attribution uses the message's project (the authoritative row); the
        # run's own column is only a fallback for older/foreign rows. SI-139:
        # trim whitespace and bucket project-less work as ``untagged``.
        project = _project_name(row["message_project"], row["project"])
        project_bucket = projects_totals.setdefault(
            project,
            {
                "project": project,
                "runs": 0,
                "completed": 0,
                "failed": 0,
                "tasks": 0,
                "tokens": blank_token_totals(),
                "est_usd": 0.0,
            },
        )
        project_bucket["runs"] += 1
        project_bucket["est_usd"] += cost["usd"]
        message_id = str(row["message_id"] or "").strip() or "(untagged task)"
        subject = str(row["message_subject"] or "").strip() or message_id
        task_agent = str(row["agent"] or "").strip() or "unknown"
        task_bucket = tasks_totals.setdefault(
            message_id,
            {
                "message_id": message_id,
                "project": project,
                "subject": subject,
                "agent": task_agent,
                "runs": 0,
                "completed": 0,
                "failed": 0,
                "tokens": blank_token_totals(),
                "est_usd": 0.0,
                "est_usd_off_peak": 0.0,
                "est_usd_peak": 0.0,
                "stages": {},
                "duration_seconds": [],
                "run_inputs": [],
            },
        )
        task_bucket["runs"] += 1
        task_bucket["est_usd"] += cost["usd"]
        task_bucket["est_usd_off_peak"] += cost_off_peak
        task_bucket["est_usd_peak"] += cost_peak
        stage_name = task_stage(row["agent"])
        stage = task_bucket["stages"].setdefault(
            stage_name, {"runs": 0, "input_tokens": 0}
        )
        stage["runs"] += 1
        stage["input_tokens"] += part["input"]
        task_bucket["run_inputs"].append(
            (row["started_at"] or "", str(row["run_id"] or ""), part["input"])
        )
        if status == "completed":
            project_bucket["completed"] += 1
            task_bucket["completed"] += 1
        elif status == "failed":
            project_bucket["failed"] += 1
            task_bucket["failed"] += 1
        for key in TOKEN_ROLLUP_KEYS:
            value = part[key]
            project_bucket["tokens"][key] += value
            task_bucket["tokens"][key] += value
        seconds = _run_seconds(row["started_at"], row["ended_at"])
        if seconds is not None:
            all_seconds.append(seconds)
            agent_seconds.setdefault(row["agent"], []).append(seconds)
            project_seconds.setdefault(project, []).append(seconds)
            task_bucket["duration_seconds"].append(seconds)
        context = tokens.get("context") if isinstance(tokens.get("context"), dict) else {}
        kept_context = int(context.get("kept_bytes", 0) or 0)
        context_totals["bytes"] += kept_context
        context_totals["kept_bytes"] += kept_context
        context_totals["seen_bytes"] += int(context.get("seen_bytes", 0) or 0)
        context_totals["deduped_bytes"] += int(context.get("deduped_bytes", 0) or 0)
        context_totals["delta_repeats"] += int(context.get("delta_repeats", 0) or 0)
        context_totals["delta_saved_bytes"] += int(
            context.get("delta_saved_bytes", 0) or 0
        )
        context_totals["path_omitted_bytes"] += int(
            context.get("path_omitted_bytes", 0) or 0
        )
        context_totals["spill_digest_bytes"] += int(
            context.get("spill_digest_bytes", 0) or 0
        )
        omitted_context = int(context.get("omitted_bytes", 0) or 0)
        context_totals["omitted_bytes"] += omitted_context
        context_totals["truncated_bytes"] += omitted_context
        context_totals["truncations"] += int(context.get("truncations", 0) or 0)
        prompt = tokens.get("prompt") if isinstance(tokens.get("prompt"), dict) else {}
        if prompt:
            # SI-136: keep each assembly's prompt-economy counters visible in
            # metrics --json next to skills_index_items, so an inert journal or
            # project-notes knob can be seen without a selfcheck liveness run.
            prompt_rows.append(
                {
                    "run_id": str(row["run_id"] or ""),
                    "agent": str(row["agent"] or ""),
                    "started_at": row["started_at"],
                    "journal_injected": int(prompt.get("journal_injected", 0) or 0),
                    "project_notes_bytes": int(
                        prompt.get("project_notes_bytes", 0) or 0
                    ),
                    "skills_index_items": int(
                        prompt.get("skills_index_items", 0) or 0
                    ),
                }
            )
            index_items = int(prompt.get("skills_index_items", 0) or 0)
            body_reads = int(prompt.get("skill_loads", 0) or 0)
            # SI-150: a run without skills dir records both zeros, so the agent
            # is omitted instead of reporting a phantom row.
            if index_items > 0 or body_reads > 0:
                agent_name = str(row["agent"] or "").strip() or "unknown"
                bucket = skill_agents.setdefault(
                    agent_name,
                    {
                        "agent": agent_name,
                        "skills_index_items": 0,
                        "skill_body_reads": 0,
                        "last_read": None,
                    },
                )
                bucket["skills_index_items"] = max(
                    bucket["skills_index_items"], index_items
                )
                bucket["skill_body_reads"] += body_reads
                if body_reads > 0 and row["started_at"]:
                    last = bucket["last_read"]
                    if last is None or str(row["started_at"]) > str(last):
                        bucket["last_read"] = row["started_at"]
        memory_keys = prompt.get("memory_keys")
        if isinstance(memory_keys, list):
            for entry in memory_keys:
                if not isinstance(entry, dict):
                    continue
                entry_bytes = max(0, int(entry.get("bytes", 0) or 0))
                if str(entry.get("kind") or "key") == "framing":
                    context_totals["memory_framing_bytes"] += entry_bytes
                    continue
                scope = str(entry.get("scope") or "")
                key = str(entry.get("key") or "(no key)")
                bucket = memory_key_totals.setdefault(
                    (scope, key),
                    {"scope": scope, "key": key, "bytes": 0, "runs": 0},
                )
                bucket["bytes"] += entry_bytes
                bucket["runs"] += 1
                context_totals["memory_key_bytes"] += entry_bytes
        prompt_bytes = int(prompt.get("bytes", 0) or 0)
        context_totals["prompt_bytes"] += prompt_bytes
        if prompt_bytes:
            context_totals["prompt_runs"] += 1
        if int(prompt.get("history_turns", 0) or 0):
            context_totals["replay_runs"] += 1
        compacted = int(prompt.get("history_compacted", 0) or 0)
        if compacted:
            context_totals["compactions"] += compacted
            context_totals["compaction_saved_bytes"] += int(
                prompt.get("history_saved_bytes", 0) or 0
            )
            context_totals["compaction_compacted_bytes"] += int(
                prompt.get("history_compacted_bytes", 0) or 0
            )
            # SI-181: per-class breakdown of the bytes history compaction saved.
            saved_by_class = prompt.get("history_saved_bytes_by_class")
            history_bucket = context_totals["history_saved_bytes"]
            if isinstance(saved_by_class, dict) and saved_by_class:
                for cls_name, saved_value in saved_by_class.items():
                    value = max(0, int(saved_value or 0))
                    if not value:
                        continue
                    key = str(cls_name)
                    history_bucket["by_class"][key] = (
                        history_bucket["by_class"].get(key, 0) + value
                    )
                    history_bucket["total"] += value
            else:
                value = max(0, int(prompt.get("history_saved_bytes", 0) or 0))
                if value:
                    history_bucket["by_class"]["unclassified"] = (
                        history_bucket["by_class"].get("unclassified", 0) + value
                    )
                    history_bucket["total"] += value
        # SI-119: live eviction (context) and replayed-history eviction (prompt).
        context_totals["evicted_bytes"] += int(context.get("evicted_bytes", 0) or 0)
        context_totals["evicted_calls"] += int(context.get("evicted_calls", 0) or 0)
        context_totals["evicted_bytes"] += int(
            prompt.get("history_evicted_bytes", 0) or 0
        )
        context_totals["evicted_calls"] += int(prompt.get("history_evicted", 0) or 0)
        context_totals["unresolved_spills"] += int(
            prompt.get("history_unresolved_spills", 0) or 0
        )
        context_totals["spills_reclaimed_bytes"] += int(
            context.get("spills_reclaimed_bytes", 0) or 0
        )
        merge_tool_output(
            context_totals["by_tool"], context.get("by_tool"), fallback_bytes=kept_context
        )
        merge_tool_output(
            context_totals["by_verb"], context.get("by_verb"), fallback_bytes=kept_context
        )
        stored_segments = prompt.get("segments")
        if stored_segments:
            context_totals["segment_runs"] += 1
            for name, item in normalise_segments(stored_segments).items():
                bucket = context_totals["segments"][name]
                bucket["bytes"] += item["bytes"]
                bucket["cache_read"] += item["cache_read"]
                bucket["fresh_tokens_est"] += item["fresh_tokens_est"]
                bucket["est_usd"] += item["est_usd"]
        agent["context_bytes"] += kept_context
        agent["runs"] += 1
        if status == "completed":
            agent["completed"] += 1
        elif status == "failed":
            agent["failed"] += 1
            failed_rows.append(row)
        agent["input_tokens"] += own_part["input"]
        agent["output_tokens"] += own_part["output"]
        for key in ("cache_read", "cache_write", "reasoning", "input_cache_miss", "total"):
            agent[key] = agent.get(key, 0) + own_part[key]
        for name, child in run_subagents.items():
            bucket = agent["subagents"].setdefault(
                name,
                {
                    "name": name,
                    "runs": 0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cache_read": 0,
                    "cache_write": 0,
                    "reasoning": 0,
                    "input_cache_miss": 0,
                    "total": 0,
                },
            )
            bucket["runs"] += 1
            bucket["input_tokens"] += child["input"]
            bucket["output_tokens"] += child["output"]
            for key in ("cache_read", "cache_write", "reasoning", "input_cache_miss", "total"):
                bucket[key] = bucket.get(key, 0) + child[key]
        agent["nano_aiu"] += credits
        agent["last_run_at"] = max(agent["last_run_at"] or "", row["started_at"])

        moment = _utc_datetime(row["started_at"])
        if moment is not None:
            index = (int(moment.timestamp()) - series_anchor) // series_width
            point = series[min(max(index, 0), len(series) - 1)]
            point["runs"] += 1
            for key in TOKEN_ROLLUP_KEYS:
                point[key] = point.get(key, 0) + part[key]
            point["est_usd"] += cost["usd"]
            point["est_usd_off_peak"] += cost_off_peak
            point["est_usd_peak"] += cost_peak
            if cost["basis"] == "peak":
                point["peak_runs"] += 1
            else:
                point["off_peak_runs"] += 1

        day = (row["started_at"] or "")[:10]
        if day:
            bucket = daily.setdefault(
                day,
                {
                    "date": day,
                    "runs": 0,
                    "completed": 0,
                    "failed": 0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cache_read": 0,
                    "cache_write": 0,
                    "reasoning": 0,
                    "input_cache_miss": 0,
                    "total": 0,
                    "nano_aiu": 0.0,
                    "est_usd": 0.0,
                    "est_usd_off_peak": 0.0,
                    "est_usd_peak": 0.0,
                    "peak_runs": 0,
                    "off_peak_runs": 0,
                },
            )
            bucket["runs"] += 1
            if status == "completed":
                bucket["completed"] += 1
            elif status == "failed":
                bucket["failed"] += 1
            bucket["input_tokens"] += part["input"]
            bucket["output_tokens"] += part["output"]
            for key in ("cache_read", "cache_write", "reasoning", "input_cache_miss", "total"):
                bucket[key] += part[key]
            bucket["nano_aiu"] += credits
            bucket["est_usd"] += cost["usd"]
            bucket["est_usd_off_peak"] += cost_off_peak
            bucket["est_usd_peak"] += cost_peak
            if cost["basis"] == "peak":
                bucket["peak_runs"] += 1
            else:
                bucket["off_peak_runs"] += 1

        for key in TOKEN_ROLLUP_KEYS:
            token_totals[key] += part[key]
        per_model = tokens.get("models") if isinstance(tokens.get("models"), dict) else {}
        model_parts = model_token_parts(tokens)
        model_covered = blank_token_totals()
        for model_name, usage in per_model.items():
            if not isinstance(usage, dict):
                continue
            tier = str(usage.get("tier") or "default")
            bucket = models_totals.setdefault(
                (str(model_name), tier),
                blank_model_bucket(str(model_name), tier),
            )
            bucket["runs"] += 1
            # Clipped to this run's own totals: a resumed session's cumulative
            # model counters must not re-count the previous run (see
            # model_token_parts).
            model_part = model_parts.get(str(model_name)) or token_split(usage)
            bucket["input_tokens"] += model_part["input"]
            bucket["output_tokens"] += model_part["output"]
            for key in ("cache_read", "cache_write", "reasoning", "input_cache_miss", "total"):
                bucket[key] += model_part[key]
            for key in TOKEN_ROLLUP_KEYS:
                model_covered[key] += model_part[key]
        # A run whose usage file has no ``models`` dict, or whose per-model
        # counters cover only part of the row, still contributes to the
        # headline. Attribute the remainder to an explicit row so ``models[]``
        # adds up to ``tokens.total`` and can never be read as a silent
        # complete breakdown. Clipping means every remainder is non-negative.
        residual = {
            "input": max(0, part["input"] - model_covered["input"]),
            "output": max(0, part["output"] - model_covered["output"]),
            "cache_read": max(0, part["cache_read"] - model_covered["cache_read"]),
            "cache_write": max(0, part["cache_write"] - model_covered["cache_write"]),
            "reasoning": max(0, part["reasoning"] - model_covered["reasoning"]),
        }
        residual["input_cache_miss"] = max(
            0, residual["input"] - residual["cache_read"] - residual["cache_write"]
        )
        residual["total"] = residual["input"] + residual["output"] + residual["reasoning"]
        if residual["total"]:
            bucket = models_totals.setdefault(
                (UNATTRIBUTED_MODEL, ""),
                blank_model_bucket(UNATTRIBUTED_MODEL, ""),
            )
            bucket["runs"] += 1
            bucket["input_tokens"] += residual["input"]
            bucket["output_tokens"] += residual["output"]
            for key in ("cache_read", "cache_write", "reasoning", "input_cache_miss", "total"):
                bucket[key] += residual[key]
        model_attributed_total += model_covered["total"]
        fallback = tokens.get("tier_fallback") if isinstance(tokens.get("tier_fallback"), dict) else None
        if fallback:
            # A cheap attempt that was abandoned for the default tier is its own
            # models row even when it produced no usage file, so the fallback
            # (model used, tier, reason) is always visible.
            model_name = str(fallback.get("model") or "default")
            tier = str(fallback.get("to") or "default")
            bucket = models_totals.setdefault(
                (model_name, tier),
                blank_model_bucket(model_name, tier),
            )
            bucket["fallbacks"] += 1
            reason = str(fallback.get("reason") or "")
            if reason:
                bucket["fallback_reasons"].append(reason)
        nano_aiu_total += credits

    for name, seconds in agent_seconds.items():
        agents[name]["duration"] = _duration_stats(seconds)
    for name in agents:
        agents[name].setdefault("duration", _duration_stats([]))
    for name, bucket in projects_totals.items():
        bucket["duration"] = _duration_stats(project_seconds.get(name, []))
        bucket["tasks"] = sum(1 for task in tasks_totals.values() if task["project"] == name)
        bucket["est_usd"] = round(bucket["est_usd"], 4)
    # SI-140: ``--project untagged`` (or a project slug) selects the task
    # rows for that project, so a reader sees which task is untagged without
    # a DB query. The row keeps its subject and agent; the selected view is
    # not clipped by the global top-N cap.
    tasks: list[dict] = []
    for bucket in tasks_totals.values():
        if selected_project is not None and bucket["project"] != selected_project:
            continue
        bucket["duration"] = _duration_stats(bucket.pop("duration_seconds"))
        # SI-142: compare the first two runs chronologically. A retry that
        # costs more input tokens than the run before it is amplification.
        inputs = [item[2] for item in sorted(bucket.pop("run_inputs"))]
        bucket["first_run_input_tokens"] = inputs[0] if inputs else 0
        bucket["second_run_input_tokens"] = inputs[1] if len(inputs) > 1 else None
        bucket["retry_amplified"] = len(inputs) > 1 and inputs[1] > inputs[0]
        # SI-199: per-task USD (run-basis total plus both fixed bases) and
        # cache breakdown, so a task can be ranked by dollars and cache use.
        bucket["est_usd"] = round(bucket["est_usd"], 6)
        bucket["est_usd_off_peak"] = round(bucket["est_usd_off_peak"], 6)
        bucket["est_usd_peak"] = round(bucket["est_usd_peak"], 6)
        bucket["cache_read"] = bucket["tokens"]["cache_read"]
        bucket["input_cache_miss"] = bucket["tokens"]["input_cache_miss"]
        bucket["cache_hit_pct"] = (
            round(
                100.0 * bucket["tokens"]["cache_read"] / bucket["tokens"]["input"],
                2,
            )
            if bucket["tokens"]["input"]
            else None
        )
        tasks.append(bucket)
    tasks.sort(
        key=lambda item: (
            -(item["tokens"]["total"]),
            item["message_id"],
        )
    )
    tasks_total = len(tasks)
    if selected_project is None:
        tasks = tasks[:TASK_ROLLUP_LIMIT]
    durations = {
        "overall": _duration_stats(all_seconds),
        "by_agent": {name: agents[name]["duration"] for name in agents},
        "by_project": {
            name: projects_totals[name]["duration"] for name in projects_totals
        },
    }
    # SI-139: ``projects[]`` carries tagged projects only. The project-less
    # aggregate moves to one explicit top-level ``untagged`` block so tagged
    # plus untagged still covers every task, run and token in the window.
    untagged = projects_totals.pop(UNTAGGED_PROJECT, None)
    if untagged is None:
        untagged = {
            "project": UNTAGGED_PROJECT,
            "runs": 0,
            "completed": 0,
            "failed": 0,
            "tasks": 0,
            "tokens": blank_token_totals(),
            "est_usd": 0.0,
            "duration": _duration_stats([]),
        }

    # ``models[]`` always covers the headline: the unattributed row carries any
    # tokens whose run had no ``models`` dict. The block below states the split
    # explicitly so a consumer that filters rows still sees the gap.
    unattributed_total = max(0, token_totals["total"] - model_attributed_total)
    models_coverage = {
        "headline_total": token_totals["total"],
        "attributed_total": model_attributed_total,
        "unattributed_total": unattributed_total,
        "attributed_percent": (
            round(100.0 * model_attributed_total / token_totals["total"], 2)
            if token_totals["total"]
            else 100.0
        ),
        "complete": unattributed_total == 0,
    }

    tool_counts = tool_failure_counts(conn, since, run_ids=selected_run_ids)
    context_totals["by_tool"] = finish_tool_output(context_totals["by_tool"])
    context_totals["by_verb"] = finish_tool_output(context_totals["by_verb"])
    for bucket in context_totals["segments"].values():
        bucket["est_usd"] = round(bucket["est_usd"], 6)
    context_totals["segment_cost"] = segment_cost_assumption()
    deliverable_block = deliverables(
        home, since=since, until=db.iso(now), usd=cost_totals["usd"]
    )

    data = {
        "generated_at": db.iso(),
        "window_days": days,
        "since": since,
        "messages": message_counts,
        "queued": queued,
        "running": running,
        "oldest_queued_seconds": _seconds_since(oldest["created_at"] if oldest else None),
        "runs": {
            "total": len(run_rows),
            "by_status": runs_by_status,
        },
        # SI-026: failed runs grouped by a fixed error class, so a spike is
        # triaged from `metrics` without opening each log.
        # SI-094: failed tool calls by tool, same window; ``tool_total`` is its
        # own unit and is not expected to equal the failed-run total.
        # SI-111: tool errors also carry their own class block (``tool_by_class``)
        # so it cannot overwrite the run-level ``by_class``.
        "failures": {
            **failure_classes(failed_rows),
            "tool_total": tool_counts["tool_total"],
            "by_tool": tool_counts["by_tool"],
            "tool_by_class": tool_counts["by_class"],
        },
        # SI-099: guard denials by rule over the same window, so a recurring
        # block becomes a tunable instruction fix instead of a lost turn.
        "denials": denial_counts(conn, since, run_ids=selected_run_ids),
        # SI-195: provider turn retries over the same window; retry events
        # carry ephemeral: true in their payload but persist and are counted.
        "turn_retries": turn_retry_counts(
            conn, since, run_ids=selected_run_ids
        ),
        # SI-186: capped bash-read routes, kept apart from denials because the
        # call ran bounded instead of being blocked.
        "guard_routed": guard_routed_counts(
            conn, since, run_ids=selected_run_ids
        ),
        # SI-147: session.skill_load_fail joined to session.skills_loaded, so
        # a failed load is distinguishable from a skill that was not needed.
        # SI-150: per-agent index items, body reads and last read timestamp.
        "skills": {
            **skill_load_counts(conn, since, run_ids=selected_run_ids),
            "agents": [skill_agents[name] for name in sorted(skill_agents)],
        },
        "tokens": token_totals,
        # Informational only: tokens remain the budget unit for `metrics budget`.
        # A 'peak' split is only reported when peak rates are relevant; on a
        # flat table those runs were charged off-peak, so they count there.
        "cost": cost_summary(
            cost_totals["usd"],
            cost_totals["usd_off_peak"],
            cost_totals["usd_peak"],
            peak_runs=cost_totals["peak_runs"] if peak_relevant() else 0,
            off_peak_runs=cost_totals["off_peak_runs"]
            + (0 if peak_relevant() else cost_totals["peak_runs"]),
            assumed_runs=cost_totals["assumed_runs"],
            now=rate_now,
        ),
        # The window in force, described from config, so the panel can derive
        # the state even if a payload ever lacks cost.current_peak.
        "peak_window": _effective_peak_window().describe(),
        # SI-074: scheduled ticks moved out of the paid peak window.
        "deferred_by_window": deferred_by_window(conn, days=days),
        "models": [models_totals[key] for key in sorted(models_totals)],
        "models_coverage": models_coverage,
        "context": context_totals,
        # SI-176: agent-invoked read verbs default-on concise adoption.
        "concise": concise_counts(conn, since),
        # SI-136: per-assembly prompt-economy counters from tokens.prompt,
        # including journal_injected and project_notes_bytes next to
        # skills_index_items so an inert knob is visible in metrics --json.
        "prompts": sorted(
            prompt_rows,
            key=lambda item: (str(item["started_at"] or ""), item["run_id"]),
        ),
        # SI-145: top-10 memory keys by bytes injected in the window.
        "memory_keys": sorted(
            memory_key_totals.values(),
            key=lambda item: (-item["bytes"], -item["runs"], item["scope"], item["key"]),
        )[:10],
        # SI-030/SI-036: the tool-output figures under their gate path
        # (metrics.tool_output.*), same numbers as "context".
        "tool_output": context_totals,
        "nano_aiu": nano_aiu_total,
        "cancellations": cancellations(conn, days=days),
        "agents": [agents[name] for name in sorted(agents)],
        "daily": [daily[day] for day in sorted(daily)],
        # Intraday token series for the panel: 1h buckets for 1d, 4h for 3d,
        # daily for longer windows. Same window and attribution as `daily`.
        "series": series,
        # Project/task token attribution (runs -> messages.project) and
        # wall-clock percentiles, all additive to the keys above.
        "projects": [projects_totals[name] for name in sorted(projects_totals)],
        "untagged": untagged,
        "tasks": tasks,
        "tasks_total": tasks_total,
        "durations": durations,
        # SI-123: outcome denominators for the spend block.
        "deliverables": deliverable_block,
        "cost_per_merge": deliverable_block["cost_per_merge"],
        "cost_per_artifact": deliverable_block["cost_per_artifact"],
    }
    if schedules:
        data["schedules"] = schedule_costs(conn, days=days)
    return data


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


def cancellations(conn: sqlite3.Connection, *, days: int = 7) -> dict:
    """Cancelled messages in the window, broken down by recorded reason and code.

    ``cancel_reason`` is written on every cancel and ``set_state`` defaults a
    missing code to a named one (SI-131); rows cancelled before those columns
    existed report ``unrecorded`` so the total still reconciles. ``coverage``
    reports both recorded ratios and explains the unrecorded residue.
    """
    days = max(1, min(int(days), 365))
    since = db.iso(db.utcnow() - timedelta(days=days))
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


def deferred_by_window(conn: sqlite3.Connection, *, days: int = 7) -> dict:
    """Scheduled runs that SI-074 moved out of the peak window.

    The scheduler stamps ``deferred_by_window`` on the message refs it enqueues
    at the nudged slot, so this reads existing run/message metadata instead of a
    second ledger.
    """
    days = max(1, min(int(days), 365))
    since = db.iso(db.utcnow() - timedelta(days=days))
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


def schedule_costs(conn: sqlite3.Connection, *, days: int = 7) -> list[dict]:
    """Per-schedule run cost, attributed via the scheduler's idempotency key.

    Scheduled messages carry ``<schedule-id>:<slot>`` as their idempotency key.
    The schedule id is whatever ``org.json`` declares (``seed`` accepts any
    explicit id), so attribution asks the ``schedules`` table which ids exist
    instead of assuming a ``sched_`` prefix. ``ticks`` counts runs that actually
    started, not slots skipped by a guard.
    """
    days = max(1, min(int(days), 365))
    since = db.iso(db.utcnow() - timedelta(days=days))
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


def agent_costs(conn: sqlite3.Connection, *, days: int = 7) -> list[dict]:
    """Per-agent run cost over the window, straight from the ``runs`` table.

    Every run row carries the agent that executed it, so no idempotency key or
    schedule row is needed. The bucket shape matches ``schedule_costs`` (with
    ``agent`` in place of ``schedule``) so both scopes report the same numbers.
    """
    days = max(1, min(int(days), 365))
    since = db.iso(db.utcnow() - timedelta(days=days))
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


DEFAULT_CACHE_HIT_WARN_DELTA_PP = 5.0
DEFAULT_CACHE_TOP_RUNS = 10
UNLISTED_SCHEDULE = "unlisted"
#: Cause bucket for a run that paid miss tokens without a recorded prefix
#: change or tool output: flat per-request misses or events older than the window.
NO_PREFIX_CHANGE_CAUSE = "no_prefix_change"
#: Cause used when a ``prompt_cache_prefix_change`` event has no parseable
#: ``changes`` list (an overloaded event is stored compacted).
UNSPECIFIED_PREFIX_CHANGE_CAUSE = "prefix_change_unspecified"
#: SI-164: cause for a run whose static prefix did not change but whose prompt
#: grew with tool output (the run has a tool completion and no prefix-change
#: event). It used to be folded into ``no_prefix_change``.
TOOL_OUTPUT_UNCHANGED_CAUSE = "tool_output_unchanged"
TOOL_OUTPUT_EVENT_TYPE = "tool.execution_complete"


def _cache_bucket(field: str, key: str) -> dict:
    return {
        field: key,
        "runs": 0,
        "input_tokens": 0,
        "cache_read": 0,
        "cache_miss": 0,
        "est_miss_usd": 0.0,
        "assumed_runs": 0,
        "hit_ratio": None,
        "warn": False,
    }


def _cache_rows(conn: sqlite3.Connection, since: str) -> list[sqlite3.Row]:
    """Runs in the window with their message idempotency key (schedule attribution).

    The join is optional because old/partial DBs may lack ``messages``; a run
    without a key then falls into the unlisted bucket instead of disappearing.
    """
    if _table_exists(conn, "messages"):
        return conn.execute(
            "SELECT r.id, r.agent, r.started_at, r.tokens_json, "
            "m.idempotency_key AS key "
            "FROM runs r LEFT JOIN messages m ON m.id = r.message_id "
            "WHERE r.started_at >= ?",
            (since,),
        ).fetchall()
    return conn.execute(
        "SELECT id, agent, started_at, tokens_json, NULL AS key FROM runs "
        "WHERE started_at >= ?",
        (since,),
    ).fetchall()


def _finish_cache_bucket(bucket: dict) -> None:
    if bucket["input_tokens"]:
        bucket["hit_ratio"] = round(bucket["cache_read"] / bucket["input_tokens"], 4)
    bucket["est_miss_usd"] = round(bucket["est_miss_usd"], 4)


def _cache_sort_key(field: str):
    def key(bucket: dict):
        ratio = bucket["hit_ratio"]
        return (ratio is None, ratio if ratio is not None else 0.0, bucket[field])

    return key


def _miss_causes_by_run(conn: sqlite3.Connection, since: str) -> dict[str, list[str]]:
    """Run id -> unique causes observed in its events.

    A ``prompt_cache_prefix_change`` event names the static-prefix contributions
    whose bytes changed (``data.changes[].contribution``); those names stay the
    run's cause and win over tool output in the same run. A run without a
    prefix-change event but with a ``tool.execution_complete`` event changed only
    through tool output, so it is bucketed as ``tool_output_unchanged`` (SI-164)
    instead of ``no_prefix_change``. A missing events table (minimal fixtures or
    pre-event DBs) means no cause was observed, never an error.
    """
    if not _table_exists(conn, "events"):
        return {}
    try:
        rows = conn.execute(
            "SELECT run_id, type, payload FROM events"
            " WHERE type IN ('prompt_cache_prefix_change', ?)"
            " AND substr(ts, 1, 19) >= ?",
            (TOOL_OUTPUT_EVENT_TYPE, since[:19]),
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    causes: dict[str, list[str]] = {}
    tool_output_runs: set[str] = set()
    for row in rows:
        run_id = str(row["run_id"])
        if row["type"] == TOOL_OUTPUT_EVENT_TYPE:
            tool_output_runs.add(run_id)
            continue
        payload = db.loads(row["payload"], {}) or {}
        data = payload.get("data") if isinstance(payload, dict) else None
        changes = data.get("changes") if isinstance(data, dict) else None
        names: list[str] = []
        if isinstance(changes, list):
            for change in changes:
                if not isinstance(change, dict):
                    continue
                name = str(change.get("contribution") or "").strip()
                if name and name not in names:
                    names.append(name)
        if not names:
            names = [UNSPECIFIED_PREFIX_CHANGE_CAUSE]
        bucket = causes.setdefault(run_id, [])
        for name in names:
            if name not in bucket:
                bucket.append(name)
    for run_id in tool_output_runs:
        if run_id not in causes:
            causes[run_id] = [TOOL_OUTPUT_UNCHANGED_CAUSE]
    return causes


def _assign_cause_shares(causes: list[dict], window_miss: int) -> None:
    """Set cause shares in basis points so they sum to exactly 100% (SI-164).

    Flooring every exact share and giving the leftover basis points to the
    largest fractional remainders keeps the printed percentages at 100.00%
    instead of drifting by per-bucket rounding.
    """
    if not window_miss:
        for bucket in causes:
            bucket["share"] = 0.0
        return
    total_bps = 10000
    raw = [int(bucket["cache_miss"]) * total_bps for bucket in causes]
    shares = [value // window_miss for value in raw]
    leftover = max(0, total_bps - sum(shares))
    order = sorted(
        range(len(causes)),
        key=lambda index: (-(raw[index] % window_miss), index),
    )
    for index in order[:leftover]:
        shares[index] += 1
    for bucket, bps in zip(causes, shares):
        bucket["share"] = round(bps / total_bps, 4)


def _miss_cause_report(
    conn: sqlite3.Connection,
    since: str,
    runs: list[dict],
    top_runs: list[dict],
    totals: dict,
) -> dict:
    """Join every run to its prefix-change contributions and share the misses.

    Each run is charged to exactly one cause bucket so the shares add up to the
    window miss total: a run that changed two contributions is labelled with both
    (``a+b``) instead of being double-counted. ``misses`` counts the runs that
    actually paid miss tokens, which is the "one change, one miss" case.
    """
    causes_by_run = _miss_causes_by_run(conn, since)
    buckets: dict[str, dict] = {}
    for run in runs:
        names = causes_by_run.get(str(run["run"])) or [NO_PREFIX_CHANGE_CAUSE]
        run["causes"] = names
        run["cause"] = names[0] if len(names) == 1 else "+".join(names)
        bucket = buckets.setdefault(
            run["cause"],
            {
                "contribution": run["cause"],
                "runs": 0,
                "misses": 0,
                "cache_miss": 0,
                "share": 0.0,
            },
        )
        bucket["runs"] += 1
        bucket["cache_miss"] += run["cache_miss"]
        bucket["misses"] += 1 if run["cache_miss"] > 0 else 0
    window_miss = int(totals.get("input_cache_miss") or 0)
    ordered = sorted(
        buckets.values(), key=lambda item: (-item["cache_miss"], item["contribution"])
    )
    _assign_cause_shares(ordered, window_miss)
    attributed = [
        bucket
        for bucket in ordered
        if bucket["contribution"]
        not in (NO_PREFIX_CHANGE_CAUSE, TOOL_OUTPUT_UNCHANGED_CAUSE)
    ]
    attributed_miss = sum(bucket["cache_miss"] for bucket in attributed)
    return {
        "enabled": True,
        "window_miss_tokens": window_miss,
        "attributed_runs": sum(bucket["runs"] for bucket in attributed),
        "attributed_misses": sum(bucket["misses"] for bucket in attributed),
        "attributed_miss_tokens": attributed_miss,
        "attributed_share": (
            round(attributed_miss / window_miss, 4) if window_miss else None
        ),
        "causes": ordered,
        "top_runs": top_runs,
        "events_table": _table_exists(conn, "events"),
    }


def cache_attribution(
    conn: sqlite3.Connection,
    *,
    days: int = 7,
    top: int = DEFAULT_CACHE_TOP_RUNS,
    warn_delta_pp: float | None = None,
    miss_report: bool = False,
) -> dict:
    """Cache hit ratio per schedule and agent plus the worst individual runs.

    Reuses the scheduler's ``<schedule-id>:<slot>`` idempotency key for schedule
    attribution (the same mapping as ``schedule_costs``); runs whose key is not a
    known schedule are bucketed as ``unlisted``. A run with no ``cacheReadTokens``
    field is counted as all-miss and reported as ``assumed``, never as a hit.

    ``miss_report=True`` additionally joins each run to its
    ``prompt_cache_prefix_change`` contributions and tool output events and
    reports the share of window miss tokens per cause (SI-125, SI-164).
    """
    days = max(1, min(int(days), 365))
    top = max(1, min(int(top), 100))
    since = db.iso(db.utcnow() - timedelta(days=days))
    schedule_ids: set[str] = set()
    if _table_exists(conn, "schedules"):
        schedule_ids = {row[0] for row in conn.execute("SELECT id FROM schedules")}

    totals = blank_token_totals()
    total_miss_usd = 0.0
    assumed_runs = 0
    schedules: dict[str, dict] = {}
    agents: dict[str, dict] = {}
    runs: list[dict] = []
    for row in _cache_rows(conn, since):
        key = row["key"] or ""
        schedule = key.split(":", 1)[0] if ":" in key else ""
        if schedule not in schedule_ids:
            schedule = UNLISTED_SCHEDULE
        agent = row["agent"] or "unknown"
        tokens = db.loads(row["tokens_json"], {}) or {}
        if not isinstance(tokens, dict):
            tokens = {}
        part = token_split(tokens)
        assumed = tokens.get("cacheReadTokens") is None and part["input"] > 0
        rates = FLASH_PRICING["rates"].get(cost_basis(row["started_at"])) \
            or FLASH_PRICING["rates"]["off_peak"]
        miss_usd = part["input_cache_miss"] * rates["input_cache_miss"] / FLASH_PRICING["unit_tokens"]

        totals["input"] += part["input"]
        totals["cache_read"] += part["cache_read"]
        totals["input_cache_miss"] += part["input_cache_miss"]
        totals["output"] += part["output"]
        totals["total"] += part["total"]
        total_miss_usd += miss_usd
        assumed_runs += 1 if assumed else 0

        for table, field, name in (
            (schedules, "schedule", schedule),
            (agents, "agent", agent),
        ):
            bucket = table.setdefault(name, _cache_bucket(field, name))
            bucket["runs"] += 1
            bucket["input_tokens"] += part["input"]
            bucket["cache_read"] += part["cache_read"]
            bucket["cache_miss"] += part["input_cache_miss"]
            bucket["est_miss_usd"] += miss_usd
            bucket["assumed_runs"] += 1 if assumed else 0

        runs.append(
            {
                "run": row["id"],
                "agent": agent,
                "schedule": schedule,
                "started_at": row["started_at"],
                "input_tokens": part["input"],
                "cache_read": part["cache_read"],
                "cache_miss": part["input_cache_miss"],
                "est_miss_usd": round(miss_usd, 4),
                "assumed": assumed,
            }
        )

    window_ratio = (
        round(totals["cache_read"] / totals["input"], 4) if totals["input"] else None
    )
    delta_pp = DEFAULT_CACHE_HIT_WARN_DELTA_PP if warn_delta_pp is None else max(0.0, float(warn_delta_pp))
    threshold = None if window_ratio is None else max(0.0, window_ratio - delta_pp / 100.0)
    for table, field in ((schedules, "schedule"), (agents, "agent")):
        for bucket in table.values():
            _finish_cache_bucket(bucket)
            if threshold is not None and bucket["hit_ratio"] is not None:
                bucket["warn"] = bucket["hit_ratio"] < threshold
    ordered_schedules = sorted(schedules.values(), key=_cache_sort_key("schedule"))
    ordered_agents = sorted(agents.values(), key=_cache_sort_key("agent"))
    top_runs = sorted(runs, key=lambda item: (-item["cache_miss"], item["run"]))[:top]
    miss_causes = (
        _miss_cause_report(conn, since, runs, top_runs, totals) if miss_report else None
    )

    return {
        "window_days": days,
        "since": since,
        "top": top,
        "totals": {
            **totals,
            "cache_miss": totals["input_cache_miss"],
            "est_miss_usd": round(total_miss_usd, 4),
        },
        "window_hit_ratio": window_ratio,
        "warn": {
            "delta_pp": round(delta_pp, 2),
            "threshold_ratio": round(threshold, 4) if threshold is not None else None,
            "warned_schedules": [b["schedule"] for b in ordered_schedules if b["warn"]],
            "warned_agents": [b["agent"] for b in ordered_agents if b["warn"]],
            "warn_only": True,
        },
        "schedules": ordered_schedules,
        "agents": ordered_agents,
        "top_runs": top_runs,
        "unlisted": next(
            (b for b in ordered_schedules if b["schedule"] == UNLISTED_SCHEDULE), None
        ),
        "assumed_runs": assumed_runs,
        "assumption": FLASH_CACHE_SPLIT_ASSUMPTION,
        "rates_usd_per_million": FLASH_PRICING["rates"],
        **({"miss_report": miss_causes} if miss_causes is not None else {}),
    }


def _ratio_text(value: float | None) -> str:
    return "n/a" if value is None else f"{value * 100:.2f}%"


def render_cache_report(data: dict) -> str:
    """Plain-text cache attribution for `metrics cache`."""
    totals = data["totals"]
    warn = data["warn"]
    threshold = warn["threshold_ratio"]
    lines = [
        f"window: {data['window_days']}d since {data['since']}",
        "cache: input={input} cache_hit={hit} cache_miss={miss} hit_ratio={ratio}"
        " out={output} est_miss_usd=${usd:.4f}".format(
            input=format_tokens(totals["input"]),
            hit=format_tokens(totals["cache_read"]),
            miss=format_tokens(totals["cache_miss"]),
            ratio=_ratio_text(data["window_hit_ratio"]),
            output=format_tokens(totals["output"]),
            usd=float(totals["est_miss_usd"]),
        ),
    ]
    if threshold is None:
        lines.append("warn: no runs in window (warn-only)")
    else:
        lines.append(
            "warn: hit ratio below {thr} (window {avg} - {delta:.1f} points);"
            " warn-only".format(
                thr=_ratio_text(threshold),
                avg=_ratio_text(data["window_hit_ratio"]),
                delta=warn["delta_pp"],
            )
        )
    for title, field, items in (
        ("schedules", "schedule", data["schedules"]),
        ("agents", "agent", data["agents"]),
    ):
        lines.append(f"{title} (worst first):")
        if not items:
            lines.append("  (none)")
        for item in items:
            lines.append(
                "  {name} runs={runs} input={input} hit={hit} ratio={ratio}"
                " miss={miss} est_miss_usd=${usd:.4f}{flag}".format(
                    name=item[field],
                    runs=item["runs"],
                    input=format_tokens(item["input_tokens"]),
                    hit=format_tokens(item["cache_read"]),
                    ratio=_ratio_text(item["hit_ratio"]),
                    miss=format_tokens(item["cache_miss"]),
                    usd=float(item["est_miss_usd"]),
                    flag=" WARN" if item["warn"] else "",
                )
            )
    lines.append(f"top {data['top']} runs by cache-miss tokens:")
    if not data["top_runs"]:
        lines.append("  (none)")
    show_cause = bool(data.get("miss_report"))
    for item in data["top_runs"]:
        lines.append(
            "  {run} agent={agent} schedule={schedule} miss={miss}"
            " est_miss_usd=${usd:.4f} started={started}{cause}{flag}".format(
                run=item["run"],
                agent=item["agent"],
                schedule=item["schedule"],
                miss=format_tokens(item["cache_miss"]),
                usd=float(item["est_miss_usd"]),
                started=item["started_at"],
                cause=f" cause={item['cause']}" if show_cause else "",
                flag=" (assumed all-miss)" if item["assumed"] else "",
            )
        )
    miss_report = data.get("miss_report")
    if miss_report:
        lines.append("cache-miss causes (prefix-change contributions and tool output):")
        if not miss_report["causes"]:
            lines.append("  (none)")
        for item in miss_report["causes"]:
            lines.append(
                "  {name} runs={runs} misses={misses} miss={miss}"
                " share={share}".format(
                    name=item["contribution"],
                    runs=item["runs"],
                    misses=item["misses"],
                    miss=format_tokens(item["cache_miss"]),
                    share=f"{item['share'] * 100:.2f}%",
                )
            )
        if not miss_report["events_table"]:
            lines.append(
                "note: no events table; every run is bucketed as"
                " '{bucket}'".format(bucket=NO_PREFIX_CHANGE_CAUSE)
            )
        else:
            lines.append(
                "attributed: {runs} run(s) with a prefix-change event ({misses} with"
                " miss tokens); {miss} of {total} window miss tokens ({share})".format(
                    runs=miss_report["attributed_runs"],
                    misses=miss_report["attributed_misses"],
                    miss=format_tokens(miss_report["attributed_miss_tokens"]),
                    total=format_tokens(miss_report["window_miss_tokens"]),
                    share=_ratio_text(miss_report["attributed_share"]),
                )
            )
    if data.get("unlisted"):
        unlisted = data["unlisted"]
        lines.append(
            "note: {runs} run(s) had no schedule attribution; bucketed as"
            " '{bucket}' ({miss} cache-miss tokens)".format(
                runs=unlisted["runs"],
                bucket=UNLISTED_SCHEDULE,
                miss=format_tokens(unlisted["cache_miss"]),
            )
        )
    if data["assumed_runs"]:
        lines.append(
            f"assumed: {data['assumed_runs']} run(s) had no cache-hit split and are charged"
            " as all-miss (upper bound)"
        )
    return "\n".join(lines)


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
) -> list[tuple[str, int]]:
    """``(started_at, input+output tokens)`` for runs still inside the window."""
    if not _table_exists(conn, "runs"):
        return []
    since = db.iso(db.utcnow() - timedelta(days=max(1, int(days))))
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


def budget_escalation(result: dict, *, override_tokens: int) -> tuple[str, str]:
    """Build the ``needs_input`` subject and body for a budget escalation.

    The body carries the measured tokens, the window, the cap and a recommended
    override so the human can approve a new cap without inspecting the host.
    """
    scope = result.get("schedule") or result.get("agent") or "unknown"
    days = int(result.get("days", DEFAULT_BUDGET_DAYS))
    measured = int(result.get("measured_tokens", 0))
    cap = int(result.get("max_tokens", DEFAULT_BUDGET_TOKENS))
    band = result.get("band") or budget_band(measured, cap)
    label = "at/over the cap" if band == "over" else "in the warning band"
    subject = f"[BUDGET] {scope} {label}: {format_tokens(measured)} tokens in {days}d (cap {format_tokens(cap)})"
    body = "\n".join(
        [
            f"The scheduled work `{scope}` is {label} for its {days}-day token budget.",
            "",
            f"- measured: {measured:,} tokens (input+output) in the trailing {days}d",
            f"- cap: {cap:,} tokens",
            f"- warning band: {int(float(result.get('warn_at', DEFAULT_BUDGET_WARN_AT)) * 100)}% ({int(cap * float(result.get('warn_at', DEFAULT_BUDGET_WARN_AT))):,} tokens)",
            f"- ticks measured: {int(result.get('ticks', 0))}",
            "",
            (
                "The tick was skipped while the cap is exceeded; the schedule resumes as soon as "
                "the cap is raised or the window rolls over."
                if band == "over"
                else "The tick still runs at this level; the loop stops only once it is over the cap."
            ),
            (
                f"Recommended override: `--max-tokens {int(override_tokens):,}` "
                f"({format_tokens(int(override_tokens))}) in the guard for `{scope}`."
            ),
            "",
            "Reply with the approved cap to continue, or change the `--max-tokens` value in "
            "system/config/org.json (schedule `guard`). See system/GUARDS.md.",
        ]
    )
    return subject, body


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


def _skill_load_line(skills: dict) -> str:
    """One table line joining skill load failures to session.skills_loaded."""
    loaded = int(skills.get("loaded", 0) or 0)
    failed = int(skills.get("failed", 0) or 0)
    if not failed:
        line = f"skills: loaded={loaded}  failed=0  (none)"
    else:
        parts = [f"loaded={loaded}", f"failed={failed}"]
        by_skill = skills.get("failed_by_skill") or {}
        if by_skill:
            parts.append(
                "by skill: "
                + "  ".join(f"{name}={count}" for name, count in by_skill.items())
            )
        by_reason = skills.get("failed_by_reason") or {}
        if by_reason:
            parts.append(
                "by reason: "
                + "  ".join(f"{name}={count}" for name, count in by_reason.items())
            )
        line = "skills: " + "  ".join(parts)
    agents = skills.get("agents") or []
    if agents:
        adoption = "  ".join(
            f"{row.get('agent')}:index={int(row.get('skills_index_items', 0) or 0)}"
            f",reads={int(row.get('skill_body_reads', 0) or 0)}"
            f",last={row.get('last_read') or '-'}"
            for row in agents
        )
        line += "  adoption: " + adoption
    return line


def _guard_routed_line(routed: dict) -> str:
    text = "  ".join(
        f"{name}={count}"
        for name, count in sorted(
            (routed.get("by_rule") or {}).items(),
            key=lambda item: (-item[1], item[0]),
        )
    )
    return f"guard routed: {text or '0'}  (total={routed.get('total', 0)})"


def _turn_retry_line(retries: dict) -> str:
    reasons = "  ".join(
        f"{name}={count}"
        for name, count in sorted(
            (retries.get("by_reason") or {}).items(),
            key=lambda item: (-item[1], item[0]),
        )
    )
    agents = "  ".join(
        f"{name}={count}"
        for name, count in sorted(
            (retries.get("by_agent") or {}).items(),
            key=lambda item: (-item[1], item[0]),
        )
    )
    return (
        f"turn retries: {reasons or '0'}"
        f"  (total={retries.get('total', 0)},"
        f" affected_runs={retries.get('affected_runs', 0)})"
        f"  agents: {agents or '0'}"
    )


def render_table(data: dict) -> str:
    """Plain-text summary for `metrics --format table`."""
    failures = data.get("failures") or {}
    tools = failures.get("by_tool") or {}
    tool_text = "  ".join(
        f"{name}={count}"
        for name, count in sorted(tools.items(), key=lambda item: (-item[1], item[0]))
    )
    tool_classes = failures.get("tool_by_class") or {}
    tool_class_text = "  ".join(
        f"{name}={count}"
        for name, count in tool_classes.items()
        if count
    )
    denials = data.get("denials") or {}
    denial_text = "  ".join(
        f"{name}={count}"
        for name, count in sorted(
            (denials.get("by_rule") or {}).items(), key=lambda item: (-item[1], item[0])
        )
    )
    lines = [
        _window_line(data),
        f"messages: " + "  ".join(f"{k}={v}" for k, v in sorted(data["messages"].items())),
        f"queued: {data['queued']}  running: {data['running']}",
        f"runs: {data['runs']['total']}  " + "  ".join(
            f"{k}={v}" for k, v in sorted(data["runs"]["by_status"].items())
        ),
        "failures: " + (
            "  ".join(
                f"{k}={v}"
                for k, v in data["failures"]["by_class"].items()
                if v
            )
            or "0"
        )
        + f"  (total={data['failures']['total']})",
        f"tool failures: {tool_text or '0'}  (total={failures.get('tool_total', 0)})",
        f"tool failure classes: {tool_class_text or '0'}"
        f"  (total={failures.get('tool_total', 0)})",
        f"denials: {denial_text or '0'}  (total={denials.get('total', 0)})",
        _turn_retry_line(data.get("turn_retries") or {}),
        _guard_routed_line(data.get("guard_routed") or {}),
        "concise: calls={calls} concise_calls={concise_calls} adoption={adoption:.0%}"
        " bytes_saved={bytes_saved}".format(
            calls=(data.get("concise") or {}).get("calls", 0),
            concise_calls=(data.get("concise") or {}).get("concise_calls", 0),
            adoption=float((data.get("concise") or {}).get("adoption", 0.0) or 0.0),
            bytes_saved=(data.get("concise") or {}).get("bytes_saved", 0),
        ),
        _skill_load_line(data.get("skills") or {}),
        f"cancellations: {data['cancellations']['total']}",
    ]
    cost = data.get("cost") or {}
    tokens = data.get("tokens") or {}
    lines += [
        "tokens: total={total} in={input} (cache_hit={cache_read} cache_miss={cache_miss}"
        " cache_write={cache_write}) out={output} reasoning={reasoning}".format(
            total=tokens.get("total", 0),
            input=tokens.get("input", 0),
            cache_read=tokens.get("cache_read", 0),
            cache_miss=tokens.get("input_cache_miss", 0),
            cache_write=tokens.get("cache_write", 0),
            output=tokens.get("output", 0),
            reasoning=tokens.get("reasoning", 0),
        ),
        "cost: est. USD ${usd:.4f} ({model} {basis} basis; off-peak ${off:.4f}, peak ${peak:.4f}; "
        "{assumed} run(s) assumed all-cache-miss)".format(
            usd=float(cost.get("est_usd", 0.0)),
            model=cost.get("model", FLASH_MODEL),
            basis=cost.get("basis", "off_peak"),
            off=float(cost.get("est_usd_off_peak", 0.0)),
            peak=float(cost.get("est_usd_peak", 0.0)),
            assumed=int(cost.get("assumed_cache_miss_runs", 0)),
        ),
    ]
    deliverable_block = data.get("deliverables") or {}
    per_merge = deliverable_block.get("cost_per_merge")
    per_artifact = deliverable_block.get("cost_per_artifact")
    lines.append(
        "deliverables: {merges} merged PR(s), {artifacts} artifact(s); "
        "USD per merge={merge}, per artifact={artifact}".format(
            merges=int(deliverable_block.get("merges", 0)),
            artifacts=int(deliverable_block.get("artifacts", 0)),
            merge=f"${per_merge:.4f}" if per_merge is not None else "n/a",
            artifact=f"${per_artifact:.4f}" if per_artifact is not None else "n/a",
        )
    )
    lines += [
        "context: {kept} bytes kept, {omitted} omitted ({n} run(s) truncated),"
        " prompt {prompt} bytes/run over {runs} run(s)".format(
            kept=data["context"]["bytes"],
            omitted=data["context"]["omitted_bytes"],
            n=data["context"]["truncations"],
            prompt=(data["context"]["prompt_bytes"] // data["context"]["prompt_runs"])
            if data["context"]["prompt_runs"]
            else 0,
            runs=data["context"]["prompt_runs"],
        ),
        " history replay: {runs} run(s), {compacted} stubbed payload(s),"
        " {saved} bytes saved".format(
            runs=data["context"].get("replay_runs", 0),
            compacted=data["context"].get("compactions", 0),
            saved=data["context"].get("compaction_saved_bytes", 0),
        ),
    ]
    for name, item in data["context"].get("segments", {}).items():
        lines.append(
            f"  segment {name}: {item['bytes']} bytes, cache_read={item['cache_read']},"
            f" fresh_est={item.get('fresh_tokens_est', 0)},"
            f" est_usd={float(item.get('est_usd', 0.0)):.6f}"
        )
    memory_keys = data.get("memory_keys") or []
    if memory_keys:
        lines.append("memory keys (top 10 by injected bytes):")
        for item in memory_keys:
            lines.append(
                f"  [{item.get('scope') or '?'}] {item.get('key')}:"
                f" {item.get('bytes', 0)} bytes over {item.get('runs', 0)} run(s)"
            )
    width = max([len(reason) for reason in data["cancellations"]["by_reason"]] + [6])
    for reason, count in data["cancellations"]["by_reason"].items():
        lines.append(f"  {reason.ljust(width)}  {count}")
    if not data["cancellations"]["by_reason"]:
        lines.append("  (none)")
    if data["cancellations"]["by_code"]:
        lines.append("  by code:")
        width = max([len(code) for code in data["cancellations"]["by_code"]] + [6])
        for code, count in data["cancellations"]["by_code"].items():
            lines.append(f"  {code.ljust(width)}  {count}")
    coverage = data["cancellations"].get("coverage") or {}
    if coverage:
        lines.append(
            "  coverage: reason {reason}/{total} ({reason_pct:.1f}%), "
            "code {code}/{total} ({code_pct:.1f}%)".format(
                reason=coverage.get("reason_recorded", 0),
                code=coverage.get("code_recorded", 0),
                total=coverage.get("total", 0),
                reason_pct=100.0 * coverage.get("reason_ratio", 0.0),
                code_pct=100.0 * coverage.get("code_ratio", 0.0),
            )
        )
    lifetime = data["cancellations"].get("lifetime") or {}
    if lifetime.get("total"):
        lines.append(
            "  lifetime: {total} cancelled; reason unrecorded={reason},"
            " code unrecorded={code} (pre-column rows are not recoverable)".format(
                total=lifetime.get("total", 0),
                reason=lifetime.get("reason_unrecorded", 0),
                code=lifetime.get("code_unrecorded", 0),
            )
        )
    if data.get("models"):
        lines.append("models:")
        for model in data["models"]:
            lines.append(
                "  {model} [{tier}]: runs={runs} in={input_tokens}"
                " (cache_hit={cache_read} cache_miss={input_cache_miss}) out={output_tokens}"
                " total={total} fallbacks={fallbacks}".format(
                    **model
                )
            )
            for reason in model["fallback_reasons"]:
                lines.append(f"    fallback: {reason}")
        coverage = data.get("models_coverage") or {}
        if coverage:
            lines.append(
                "models coverage: {attributed} of {headline} tokens"
                " ({percent}%) attributed; unattributed={unattributed}".format(
                    attributed=coverage.get("attributed_total", 0),
                    headline=coverage.get("headline_total", 0),
                    percent=coverage.get("attributed_percent", 0),
                    unattributed=coverage.get("unattributed_total", 0),
                )
            )
    else:
        lines.append("models: (none recorded)")
    subagent_lines = []
    for agent in data.get("agents") or []:
        for name, sub in sorted((agent.get("subagents") or {}).items()):
            subagent_lines.append(
                "  {parent}->{child}: runs={runs} in={input} out={output} total={total}".format(
                    parent=agent["name"],
                    child=name,
                    runs=sub.get("runs", 0),
                    input=sub.get("input_tokens", 0),
                    output=sub.get("output_tokens", 0),
                    total=sub.get("total", 0),
                )
            )
    if subagent_lines:
        lines.append("subagents (split from the parent run):")
        lines.extend(subagent_lines)
    overall = data.get("durations", {}).get("overall") or {}
    if overall.get("runs"):
        lines.append(
            "duration: p50={p50}s p90={p90}s over {runs} run(s)".format(
                p50=overall["p50_seconds"], p90=overall["p90_seconds"], runs=overall["runs"]
            )
        )
    untagged = data.get("untagged") or {}
    if data.get("projects") or untagged.get("runs"):
        lines.append("projects:")
        for item in [*(data.get("projects") or []), *(
            [untagged] if untagged.get("runs") else []
        )]:
            tokens = item["tokens"]
            lines.append(
                "  {project}: runs={runs} total={total} in={input}"
                " (cache_hit={cache_read}) out={output} p50={p50}s".format(
                    project=item["project"],
                    runs=item["runs"],
                    total=tokens["total"],
                    input=tokens["input"],
                    cache_read=tokens["cache_read"],
                    output=tokens["output"],
                    p50=item["duration"]["p50_seconds"],
                )
            )
    return "\n".join(lines)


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


def context_report(conn, last: int = 20, by_tool: bool = False) -> dict:
    """SI-030/SI-184: recent capped runs plus per-tool/per-verb result telemetry."""
    last = max(1, int(last))
    try:
        rows = conn.execute(
            "SELECT run_id, MAX(ts) AS ts FROM ("
            " SELECT run_id, ts FROM events WHERE type = 'context.truncated'"
            " UNION ALL"
            " SELECT id AS run_id, COALESCE(started_at, '') AS ts FROM runs"
            " WHERE tokens_json LIKE '%\"by_tool\"%'"
            ") GROUP BY run_id ORDER BY ts DESC LIMIT ?",
            (last,),
        ).fetchall()
    except sqlite3.OperationalError:
        rows = conn.execute(
            "SELECT run_id, MAX(ts) AS ts FROM events"
            " WHERE type = 'context.truncated' GROUP BY run_id ORDER BY ts DESC LIMIT ?",
            (last,),
        ).fetchall()
    runs: list[dict] = []
    global_by_tool: dict[str, dict] = {}
    global_by_verb: dict[str, dict] = {}
    totals = {
        "truncations": 0,
        "duplicates": 0,
        "omitted_bytes": 0,
        "seen_bytes": 0,
        "deduped_bytes": 0,
        "delta_repeats": 0,
        "delta_saved_bytes": 0,
        "evicted_bytes": 0,
        "evicted_calls": 0,
        "normalized_bytes": 0,
        "turn_omitted_bytes": 0,
        "path_omitted_bytes": 0,
        "spill_paths": 0,
        "unresolved_spills": 0,
        "spills_reclaimed_bytes": 0,
        "spill_digest_bytes": 0,
        "history_saved_bytes": {"total": 0, "by_class": {}},
    }
    for row in rows:
        run = conn.execute(
            "SELECT agent, status, started_at, tokens_json FROM runs WHERE id = ?", (row["run_id"],)
        ).fetchone()
        tokens = db.loads(run["tokens_json"], {}) if run is not None else {}
        context = tokens.get("context") if isinstance(tokens.get("context"), dict) else {}
        prompt = tokens.get("prompt") if isinstance(tokens.get("prompt"), dict) else {}
        events = []
        spill_paths: list[str] = list(prompt.get("history_spill_paths") or [])
        for event in conn.execute(
            "SELECT payload FROM events WHERE run_id = ? AND type = 'context.truncated' ORDER BY seq",
            (row["run_id"],),
        ).fetchall():
            data = db.loads(event["payload"], {}) or {}
            data = data.get("data", data) if isinstance(data, dict) else {}
            event_spills = [str(path) for path in (data.get("spill_paths") or []) if path]
            for evicted in data.get("evicted") or []:
                path = (evicted or {}).get("spill_path")
                if path:
                    event_spills.append(str(path))
            spill_paths.extend(event_spills)
            events.append(
                {
                    "tool": data.get("tool"),
                    "verb": data.get("verb"),
                    "verb_limit": int(data.get("verb_limit", 0) or 0),
                    "bytes": int(data.get("bytes", 0) or 0),
                    "kept_bytes": int(data.get("kept_this_call", data.get("kept_bytes", 0)) or 0),
                    "omitted_bytes": int(data.get("omitted_bytes", 0) or 0),
                    "evicted_bytes": int(data.get("evicted_bytes", 0) or 0),
                    "deduped": bool(data.get("deduped")),
                    "normalized_bytes": int(data.get("normalized_bytes", 0) or 0),
                    "spill_digest_bytes": int(
                        data.get("spill_digest_bytes", 0) or 0
                    ),
                    "path": data.get("path"),
                    "path_omitted_bytes": int(data.get("path_omitted_bytes", 0) or 0),
                    "delta_repeat": bool(data.get("delta_repeat")),
                    "delta_saved_bytes": int(data.get("delta_saved_bytes", 0) or 0),
                    "spill_paths": event_spills,
                }
            )
        spill_paths = list(dict.fromkeys(spill_paths))
        reclaimed_paths = {
            str(path)
            for path in (context.get("spills_reclaimed_paths") or [])
            if path
        }
        # SI-144: a spill the supervisor deliberately deleted at run end is
        # reclaimed, not unresolved; unresolved keeps meaning a named spill
        # file that is missing without a reclaim record.
        unresolved = sum(
            1
            for path in spill_paths
            if not Path(path).is_file() and path not in reclaimed_paths
        )
        run_by_tool = normalise_tool_output(context.get("by_tool"))
        run_by_verb = normalise_tool_output(context.get("by_verb"))
        merge_tool_output(global_by_tool, context.get("by_tool"))
        merge_tool_output(global_by_verb, context.get("by_verb"))
        saved_by_class = prompt.get("history_saved_bytes_by_class")
        if not isinstance(saved_by_class, dict):
            saved_by_class = {}
        run_history_saved = {
            str(name): max(0, int(value or 0))
            for name, value in saved_by_class.items()
            if int(value or 0)
        }
        item = {
            "run_id": row["run_id"],
            "agent": (run["agent"] if run is not None else None),
            "status": (run["status"] if run is not None else None),
            "started_at": (run["started_at"] if run is not None else None),
            "truncations": int(context.get("truncations", 0) or 0),
            "duplicates": int(context.get("duplicates", 0) or 0),
            "omitted_bytes": int(context.get("omitted_bytes", 0) or 0),
            "seen_bytes": int(context.get("seen_bytes", 0) or 0),
            "deduped_bytes": int(context.get("deduped_bytes", 0) or 0),
            "delta_repeats": int(context.get("delta_repeats", 0) or 0),
            "delta_saved_bytes": int(context.get("delta_saved_bytes", 0) or 0),
            "evicted_bytes": int(context.get("evicted_bytes", 0) or 0)
            + int(prompt.get("history_evicted_bytes", 0) or 0),
            "evicted_calls": int(context.get("evicted_calls", 0) or 0)
            + int(prompt.get("history_evicted", 0) or 0),
            "normalized_bytes": int(context.get("normalized_bytes", 0) or 0),
            "turn_omitted_bytes": int(context.get("turn_omitted_bytes", 0) or 0),
            "path_omitted_bytes": int(
                context.get("path_omitted_bytes", 0) or 0
            ),
            "spill_paths": len(spill_paths),
            "unresolved_spills": unresolved,
            "spills_reclaimed_bytes": int(
                context.get("spills_reclaimed_bytes", 0) or 0
            ),
            "spill_digest_bytes": int(
                context.get("spill_digest_bytes", 0) or 0
            ),
            "history_saved_bytes": {
                "total": sum(run_history_saved.values()),
                "by_class": run_history_saved,
            },
            "by_tool": finish_tool_output(run_by_tool),
            "by_verb": finish_tool_output(run_by_verb),
            "events": events,
        }
        for key in totals:
            if isinstance(totals[key], dict):
                for cls_name, value in item[key]["by_class"].items():
                    totals[key]["by_class"][cls_name] = (
                        totals[key]["by_class"].get(cls_name, 0) + value
                    )
                    totals[key]["total"] += value
            else:
                totals[key] += item[key]
        runs.append(item)
    by_tool_rows = [
        {"tool": name, **bucket}
        for name, bucket in finish_tool_output(global_by_tool).items()
    ]
    by_tool_rows.sort(key=lambda item: (-item["bytes"], item["tool"]))
    by_verb_rows = [
        {"verb": name, **bucket}
        for name, bucket in finish_tool_output(global_by_verb).items()
    ]
    by_verb_rows.sort(key=lambda item: (-item["bytes"], item["verb"]))
    return {
        "last": last,
        "runs": runs,
        "totals": totals,
        "by_tool": by_tool_rows[:10],
        "by_verb": by_verb_rows[:10],
        "by_tool_requested": bool(by_tool),
    }


def render_context_report(data: dict) -> str:
    lines = [
        f"context report: last {data['last']} run(s) with capped tool output"
        f" (truncations={data['totals']['truncations']},"
        f" duplicates={data['totals']['duplicates']},"
        f" omitted={data['totals']['omitted_bytes']}/{data['totals']['seen_bytes']} bytes,"
        f" deduped_bytes={data['totals']['deduped_bytes']},"
        f" delta_repeats={data['totals']['delta_repeats']},"
        f" delta_saved_bytes={data['totals']['delta_saved_bytes']},"
        f" evicted={data['totals']['evicted_bytes']} bytes"
        f" in {data['totals']['evicted_calls']} result(s),"
        f" normalized_bytes={data['totals']['normalized_bytes']},"
        f" turn_omitted_bytes={data['totals']['turn_omitted_bytes']},"
        f" path_omitted_bytes={data['totals']['path_omitted_bytes']},"
        f" spills={data['totals']['spill_paths']}"
        f" unresolved={data['totals']['unresolved_spills']}"
        f" spills_reclaimed_bytes={data['totals']['spills_reclaimed_bytes']}"
        f" spill_digest_bytes={data['totals']['spill_digest_bytes']})"
    ]
    if not data["runs"]:
        lines.append("  (none)")
    for run in data["runs"]:
        lines.append(
            f"{run['run_id']}  {run['agent']}  {run['status']}  {run['started_at']}"
            f"  truncations={run['truncations']} duplicates={run['duplicates']}"
            f" deduped_bytes={run['deduped_bytes']}"
            f" delta_repeats={run['delta_repeats']}"
            f" delta_saved_bytes={run['delta_saved_bytes']}"
            f" omitted={run['omitted_bytes']}/{run['seen_bytes']}"
            f" evicted_bytes={run['evicted_bytes']}"
            f" normalized_bytes={run['normalized_bytes']}"
            f" turn_omitted_bytes={run['turn_omitted_bytes']}"
            f" path_omitted_bytes={run['path_omitted_bytes']}"
            f" spills={run['spill_paths']} unresolved={run['unresolved_spills']}"
            f" spills_reclaimed_bytes={run['spills_reclaimed_bytes']}"
            f" spill_digest_bytes={run['spill_digest_bytes']}"
        )
        for event in run["events"]:
            if event.get("delta_repeat"):
                kind = "delta"
            elif event["deduped"]:
                kind = "duplicate"
            else:
                kind = "kept"
            evicted = (
                f" ({event['evicted_bytes']} evicted)" if event["evicted_bytes"] else ""
            )
            verb = event.get("verb") or event.get("tool") or "tool"
            delta_note = (
                f" delta_saved={event['delta_saved_bytes']}"
                if event.get("delta_repeat")
                else ""
            )
            normalized_note = (
                f" normalized={event['normalized_bytes']}"
                if event.get("normalized_bytes")
                else ""
            )
            path_note = (
                f" path_omitted={event['path_omitted_bytes']}"
                if event.get("path_omitted_bytes")
                else ""
            )
            lines.append(
                f"  {verb}: {kind} {event['kept_bytes']}/{event['bytes']} bytes"
                f" ({event['omitted_bytes']} omitted){evicted}"
                f"{normalized_note}{delta_note}{path_note}"
                f" limit={event.get('verb_limit', 0)}"
            )
    history_saved = data["totals"].get("history_saved_bytes") or {}
    if history_saved.get("by_class") or history_saved.get("total"):
        parts = ", ".join(
            f"{name}={value}"
            for name, value in sorted(history_saved["by_class"].items())
        )
        lines.append(
            f"  history_saved_bytes.by_class: total={history_saved.get('total', 0)}"
            + (f" ({parts})" if parts else "")
        )
    if data.get("by_tool_requested"):
        lines.append(f"  by_tool (top {len(data.get('by_tool') or [])} by bytes):")
        for item in data.get("by_tool") or []:
            lines.append(
                f"    {item['tool']}: calls={item['calls']} bytes={item['bytes']}"
                f" truncations={item['truncations']}"
                f" deduped_bytes={item['deduped_bytes']}"
                f" json_share={item['json_share']}"
            )
        if not data.get("by_tool"):
            lines.append("    (none)")
        lines.append(f"  by_verb (top {len(data.get('by_verb') or [])} by bytes):")
        for item in data.get("by_verb") or []:
            lines.append(
                f"    {item['verb']}: calls={item['calls']} bytes={item['bytes']}"
                f" truncations={item['truncations']}"
                f" deduped_bytes={item['deduped_bytes']}"
                f" json_share={item['json_share']}"
            )
        if not data.get("by_verb"):
            lines.append("    (none)")
    return "\n".join(lines)


# --- test-blocking acceptance metrics (2026-11-28 review) -------------------
#
# Read-only: every number is derived from rows the supervisor already writes.
# Sources and caveats are returned in the report itself so a reader can judge
# the baseline without reading this file.

TEST_COMMAND_RE = re.compile(
    r"(?:python3?\s+-m\s+(?:unittest|pytest)\b)"
    r"|(?:\bunittest\s+(?:discover|system\.tests))"
    r"|(?:\./agentsctl\s+pr\s+tests\b)"
    r"|(?:\bnpm\s+(?:run\s+)?test\b)"
    r"|(?:\bpytest\b(?=\s|$))"
)
FULL_SUITE_RE = re.compile(r"discover\s+-s\s+system/tests")
SCOPED_UNITTEST_RE = re.compile(r"(?:python3?\s+-m\s+)?unittest\s+system\.tests\.[\w.]+")
ENDED_STATES = {"done", "cancelled", "dead", "failed", "user_review"}


def test_command_kind(command: str | None) -> str | None:
    """Classify a shell command or PR test plan: full suite, scoped, or not a test.

    ``pr tests`` itself emits a scoped ``unittest system.tests.test_core.X``
    command, and CI keeps a full ``discover -s system/tests`` run, so both may
    appear in one body. A full-suite mention alone is "full"; any scoped
    selector wins when both are present because that is what the worker ran.
    """
    text = str(command or "")
    if not TEST_COMMAND_RE.search(text):
        return None
    if SCOPED_UNITTEST_RE.search(text) or re.search(r"\bpr\s+tests\b", text):
        return "scoped"
    if FULL_SUITE_RE.search(text):
        return "full"
    return "other"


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


def test_block_time(conn) -> dict:
    """Wall-clock each run/turn spent inside test commands, from tool events.

    Pairs ``tool.execution_start`` with ``tool.execution_complete`` on
    (run_id, toolCallId). Only bash calls whose command matches a test runner
    count. A start without a complete (run killed mid-command) is reported as
    unmatched rather than silently dropped.
    """
    events = conn.execute(
        "SELECT run_id, ts, type, payload FROM events"
        " WHERE type IN ('tool.execution_start', 'tool.execution_complete') ORDER BY run_id, seq"
    ).fetchall()
    runs: dict[str, dict] = {}
    pending: dict[tuple, dict] = {}
    unmatched = 0
    for row in events:
        payload = db.loads(row["payload"], {}) or {}
        data = payload.get("data", payload) if isinstance(payload, dict) else {}
        call_id = data.get("toolCallId")
        if not call_id:
            continue
        key = (row["run_id"], call_id)
        if row["type"] == "tool.execution_start":
            arguments = data.get("arguments") or {}
            command = arguments.get("command") if isinstance(arguments, dict) else None
            pending[key] = {
                "ts": row["ts"],
                "turn": str(data.get("turnId") or ""),
                "kind": test_command_kind(command),
            }
        else:
            start = pending.pop(key, None)
            if start is None or start["kind"] is None:
                continue
            begin, end = _parse_ts(start["ts"]), _parse_ts(row["ts"])
            if begin is None or end is None:
                unmatched += 1
                continue
            seconds = (end - begin).total_seconds()
            if seconds < 0:
                unmatched += 1
                continue
            item = runs.setdefault(
                row["run_id"], {"run_id": row["run_id"], "turns": {}, "calls": 0, "seconds": 0.0}
            )
            turn = item["turns"].setdefault(
                start["turn"], {"turn": start["turn"], "calls": 0, "seconds": 0.0, "kinds": {}}
            )
            turn["calls"] += 1
            turn["seconds"] += seconds
            turn["kinds"][start["kind"]] = turn["kinds"].get(start["kind"], 0) + 1
            item["calls"] += 1
            item["seconds"] += seconds
    unmatched += len([1 for value in pending.values() if value["kind"] is not None])

    meta: dict[str, dict] = {}
    if runs:
        for row in conn.execute(
            "SELECT id, agent, project, message_id, started_at, ended_at, status FROM runs"
        ).fetchall():
            if row["id"] in runs:
                meta[row["id"]] = dict(row)
    out = []
    for run_id, item in runs.items():
        info = meta.get(run_id, {})
        turns = []
        for turn in item["turns"].values():
            turns.append(
                {
                    "turn": turn["turn"],
                    "seconds": round(turn["seconds"], 3),
                    "calls": turn["calls"],
                    "kinds": turn["kinds"],
                }
            )
        turns.sort(key=lambda turn: turn["turn"])
        out.append(
            {
                "run_id": run_id,
                "agent": info.get("agent"),
                "project": info.get("project"),
                "message_id": info.get("message_id"),
                "started_at": info.get("started_at"),
                "status": info.get("status"),
                "seconds": round(item["seconds"], 3),
                "calls": item["calls"],
                "turns": turns,
            }
        )
    out.sort(key=lambda run: run["started_at"] or "")
    all_turns = [turn["seconds"] for run in out for turn in run["turns"]]
    return {
        "runs": out,
        "runs_with_tests": len(out),
        "total_seconds": round(sum(run["seconds"] for run in out), 3),
        "turn_seconds": {
            "count": len(all_turns),
            "median": _percentile(all_turns, 0.5),
            "p90": _percentile(all_turns, 0.9),
            "max": _percentile(all_turns, 1.0),
            "over_120s": sum(1 for value in all_turns if value > 120),
        },
        "unmatched": unmatched,
    }


def queue_depth(conn, *, since: str, until: str, recipient: str = "pm") -> dict:
    """Inbox depth over the window, reconstructed from message timestamps.

    There is no historical queue-depth table, so depth at time t is
    "created at/before t and not yet completed at t". Running messages count as
    queued load; ``requires_answer`` states (needs_input) stay open. One sample
    per minute, so median/max are over minutes, not over events.
    """
    from datetime import datetime, timedelta, timezone

    begin, end = _parse_ts(since), _parse_ts(until)
    if begin is None or end is None or end <= begin:
        return {"recipient": recipient, "samples": 0, "days": [], "error": "invalid window"}
    rows = conn.execute(
        "SELECT created_at, completed_at, updated_at, state FROM messages WHERE recipient = ?", (recipient,)
    ).fetchall()
    starts: list[object] = []
    ends: list[object] = []
    for row in rows:
        created = _parse_ts(row["created_at"])
        if created is None:
            continue
        closed = _parse_ts(row["completed_at"])
        if closed is None and row["state"] in ENDED_STATES:
            closed = _parse_ts(row["updated_at"])
        starts.append(created)
        if closed is not None:
            ends.append(closed)
    starts.sort()
    ends.sort()
    import bisect

    by_day: dict[str, list[int]] = {}
    cursor = begin
    step = timedelta(minutes=1)
    while cursor < end:
        point = cursor.isoformat().replace("+00:00", "Z")
        depth = bisect.bisect_right(starts, cursor) - bisect.bisect_right(ends, cursor)
        by_day.setdefault(point[:10], []).append(depth)
        cursor += step
    days = []
    for day, values in sorted(by_day.items()):
        ordered = sorted(values)
        days.append(
            {
                "day": day,
                "max": max(ordered),
                "median": ordered[len(ordered) // 2],
                "mean": round(sum(ordered) / len(ordered), 2),
                "samples": len(ordered),
            }
        )
    current = bisect.bisect_right(starts, end) - bisect.bisect_right(ends, end)
    return {"recipient": recipient, "samples": sum(day["samples"] for day in days), "days": days, "at_until": current}


def _gh_pr_rows(repo: str, args: list[str]):
    import subprocess

    try:
        completed = subprocess.run(
            ["gh", "pr", "list", "-R", repo, *args], capture_output=True, text=True, timeout=60
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"{type(exc).__name__}: {exc}"
    if completed.returncode != 0:
        return None, (completed.stderr or "").strip()[:300] or f"gh exited {completed.returncode}"
    try:
        rows = json.loads(completed.stdout or "[]")
    except json.JSONDecodeError as exc:
        return None, f"invalid gh JSON: {exc}"
    return (rows if isinstance(rows, list) else []), None


def pr_delivery(projects: list[dict], *, since: str, until: str) -> dict:
    """PR test-plan adoption and merge throughput per configured project.

    Neutral on whether scoped testing is good: it only counts bodies that carry
    a scoped selector versus the full suite, plus merges per day and the
    open->merge time. Needs ``gh`` and a readable token; each project records
    its own error and the rest still report.
    """
    since_date, until_date = since[:10], until[:10]
    items = []
    for project in projects:
        slug, repo = project.get("slug"), project.get("repo")
        if not repo:
            items.append({"project": slug, "repo": None, "error": "no repo configured"})
            continue
        created, created_error = _gh_pr_rows(
            repo,
            [
                "--state",
                "all",
                "--search",
                f"created:>={since_date}",
                "--limit",
                "200",
                "--json",
                "number,title,url,body,createdAt,mergedAt",
            ],
        )
        merged, merged_error = _gh_pr_rows(
            repo,
            [
                "--state",
                "merged",
                "--search",
                f"merged:>={since_date}",
                "--limit",
                "200",
                "--json",
                "number,title,url,createdAt,mergedAt",
            ],
        )
        item = {"project": slug, "repo": repo, "created_prs": 0, "scoped": 0, "full": 0,
                "merged_prs": 0, "merged_by_day": {}, "open_to_merge_hours": []}
        if created_error or merged_error:
            item["error"] = created_error or merged_error
        for pr in created or []:
            item["created_prs"] += 1
            kind = test_command_kind(pr.get("body"))
            if kind == "scoped":
                item["scoped"] += 1
            elif kind == "full":
                item["full"] += 1
            if pr.get("mergedAt") and pr["mergedAt"][:10] >= since_date and pr["mergedAt"][:10] < until_date:
                pass
        for pr in merged or []:
            merged_day = str(pr.get("mergedAt") or "")[:10]
            if not merged_day or merged_day < since_date or merged_day >= until_date:
                continue
            item["merged_prs"] += 1
            item["merged_by_day"][merged_day] = item["merged_by_day"].get(merged_day, 0) + 1
            start, done = _parse_ts(pr.get("createdAt")), _parse_ts(pr.get("mergedAt"))
            if start and done:
                item["open_to_merge_hours"].append(round((done - start).total_seconds() / 3600.0, 2))
        with_command = item["scoped"] + item["full"]
        item["scoped_share"] = round(item["scoped"] / with_command, 3) if with_command else None
        item["open_to_merge_median_hours"] = _percentile(item["open_to_merge_hours"], 0.5)
        item["open_to_merge_max_hours"] = _percentile(item["open_to_merge_hours"], 1.0)
        items.append(item)
    return {"projects": items}


def tests_report(conn, *, since: str, until: str, projects: list[dict] | None = None,
                 use_gh: bool = True) -> dict:
    """The single read-only acceptance report for the 2026-11-28 review."""
    blocked = test_block_time(conn)
    by_day: dict[str, list[float]] = {}
    for run in blocked["runs"]:
        day = str(run["started_at"] or "")[:10]
        for turn in run["turns"]:
            by_day.setdefault(day, []).append(turn["seconds"])
    daily = []
    for day, values in sorted(by_day.items()):
        if day < since[:10] or day >= until[:10]:
            continue
        daily.append(
            {
                "day": day,
                "turns": len(values),
                "total_seconds": round(sum(values), 3),
                "median_seconds": _percentile(values, 0.5),
                "max_seconds": _percentile(values, 1.0),
                "over_120s": sum(1 for value in values if value > 120),
            }
        )
    caveats = [
        "Test time is tool wall-clock, not CPU: it includes command startup and any "
        "sandbox overhead, and a run killed mid-command has no duration (counted as unmatched).",
        "Sandbox runs and host runs look identical here; the run's agent/project is the "
        "only proxy. Treat cross-lane comparisons as indicative.",
        "Queue depth is reconstructed from message created_at/completed_at, sampled once "
        "per minute; it cannot show sub-minute spikes and has no historical table to verify against.",
    ]
    prs = None
    if use_gh:
        prs = pr_delivery(projects or [], since=since, until=until)
        errored = [item for item in prs["projects"] if item.get("error")]
        if errored:
            caveats.append(
                "PR metrics unreadable for: "
                + ", ".join(str(item["project"]) for item in errored)
                + " (gh or token unavailable); those rows are not evidence of zero activity."
            )
    else:
        caveats.append("PR metrics skipped (--no-gh).")
    return {
        "window": {"since": since, "until": until, "until_is_exclusive": True},
        "data_sources": {
            "test_block_time": "runtime DB events: tool.execution_start/complete, paired on toolCallId",
            "queue_depth": "runtime DB messages.created_at/completed_at/updated_at",
            "prs": "gh pr list per project repo (read-only API calls)",
        },
        "test_block_time": blocked,
        "daily": daily,
        "queue": queue_depth(conn, since=since, until=until),
        "prs": prs,
        "caveats": caveats,
    }


def render_tests_report(data: dict) -> str:
    window = data["window"]
    lines = [f"test acceptance metrics {window['since']}..{window['until']} (until exclusive)"]
    block = data["test_block_time"]
    turns = block["turn_seconds"]
    lines.append(
        f"test-blocked turns: {turns['count']} in {block['runs_with_tests']} run(s);"
        f" median={turns['median']}s p90={turns['p90']}s max={turns['max']}s"
        f" over120s={turns['over_120s']} unmatched={block['unmatched']}"
    )
    for day in data["daily"]:
        lines.append(
            f"  {day['day']}  turns={day['turns']} median={day['median_seconds']}s"
            f" max={day['max_seconds']}s total={day['total_seconds']}s over120s={day['over_120s']}"
        )
    queue = data["queue"]
    lines.append(f"{queue['recipient']} queue depth (per minute): at_until={queue['at_until']}")
    for day in queue["days"]:
        lines.append(f"  {day['day']}  max={day['max']} median={day['median']} mean={day['mean']}")
    if data.get("prs"):
        lines.append("PRs:")
        for item in data["prs"]["projects"]:
            if item.get("error"):
                lines.append(f"  {item['project']}: unreadable ({item['error']})")
                continue
            share = item["scoped_share"]
            lines.append(
                f"  {item['project']}: created={item['created_prs']}"
                f" scoped={item['scoped']} full={item['full']}"
                f" scoped_share={'n/a' if share is None else f'{share:.0%}'}"
                f" merged={item['merged_prs']} by_day={item['merged_by_day']}"
                f" open_to_merge_median={item['open_to_merge_median_hours']}h"
            )
    lines.append("caveats:")
    for caveat in data["caveats"]:
        lines.append(f"  - {caveat}")
    return "\n".join(lines)


# SI-113: a provider thinking-block 400 fails the attempt; the supervisor then
# grants the *message* one fresh-session retry, so the failed-run count is a
# per-attempt measure that recovery does not reduce. One unit is one failed run,
# matched on ``runs.error`` or a ``session.error`` payload, so a run that merely
# echoed the provider text in tool output cannot inflate the count.
THINKING_400_DEFAULT_DAYS = 7
THINKING_400_EVENT_TYPE = "session.error"
THINKING_400_RECOVERY_ACTION = "run.thinking_recovery"
THINKING_400_EXHAUSTED_ACTION = "run.thinking_recovery_exhausted"


def thinking_400_report(
    conn, *, days: int = THINKING_400_DEFAULT_DAYS, now: datetime | None = None
) -> dict:
    """Count failed runs the provider rejected for missing thinking blocks.

    The window is exactly ``days * 24h`` back from ``now``, not calendar days: a
    day-aligned 7d window spans 8 UTC days and reads ~20% high (the pre-SI-113
    baseline 84/133 was measured that way; the same rows at 7x24h are 55/111).

    ``messages`` and ``attempts_per_message`` are the SI-113 view: recovery
    requeues the message, so the failing run still counts and only a per-message
    cap shows up here (one recovery, then one exhausted row).
    """
    from .runner import is_thinking_400

    days = max(1, min(int(days), 365))
    until = now or db.utcnow()
    since = until - timedelta(days=days)
    since_iso, until_iso = db.iso(since), db.iso(until)
    error_expr = "error" if "error" in _table_columns(conn, "runs") else "NULL"
    rows = conn.execute(
        f"SELECT id, message_id, agent, {error_expr} AS error FROM runs"
        " WHERE status = 'failed' AND started_at >= ? AND started_at < ?",
        (since_iso, until_iso),
    ).fetchall()
    hit_ids = {row["id"] for row in rows if is_thinking_400(row["error"])}
    if _table_exists(conn, "events"):
        for event in conn.execute(
            "SELECT e.run_id, e.payload FROM events e JOIN runs r ON r.id = e.run_id"
            " WHERE r.status = 'failed' AND r.started_at >= ? AND r.started_at < ?"
            " AND e.type = ? AND e.payload IS NOT NULL",
            (since_iso, until_iso, THINKING_400_EVENT_TYPE),
        ):
            if event["run_id"] not in hit_ids and is_thinking_400(event["payload"]):
                hit_ids.add(event["run_id"])
    by_agent: dict[str, int] = {}
    per_message: dict[str, int] = {}
    for row in rows:
        if row["id"] in hit_ids:
            by_agent[row["agent"]] = by_agent.get(row["agent"], 0) + 1
            per_message[row["message_id"]] = per_message.get(row["message_id"], 0) + 1
    attempts = {
        str(n): sum(1 for v in per_message.values() if v == n)
        for n in sorted(set(per_message.values()))
    }
    recovery = {"granted": 0, "exhausted": 0}
    if _table_exists(conn, "audit"):
        counts = {
            row["action"]: int(row["n"])
            for row in conn.execute(
                "SELECT action, COUNT(*) AS n FROM audit WHERE ts >= ? AND ts < ?"
                " AND action IN (?, ?) GROUP BY action",
                (
                    since_iso,
                    until_iso,
                    THINKING_400_RECOVERY_ACTION,
                    THINKING_400_EXHAUSTED_ACTION,
                ),
            )
        }
        recovery = {
            "granted": counts.get(THINKING_400_RECOVERY_ACTION, 0),
            "exhausted": counts.get(THINKING_400_EXHAUSTED_ACTION, 0),
        }
    total, hits = len(rows), len(hit_ids)
    return {
        "window": {"days": days, "since": since_iso, "until": until_iso, "until_is_exclusive": True},
        "failed_runs": total,
        "thinking_400_failed_runs": hits,
        "thinking_400_share": round(hits / total, 3) if total else None,
        "by_agent": dict(sorted(by_agent.items(), key=lambda item: (-item[1], item[0]))),
        "messages": len(per_message),
        "attempts_per_message": attempts,
        "recovery": recovery,
        "definition": (
            "runs.status='failed' AND started_at in window AND (runs.error or a "
            "session.error event payload carries the provider thinking-block text)"
        ),
        "sources": {
            "failed_runs": "runtime DB runs.status/started_at",
            "thinking_400": "runtime DB runs.error plus events(type='session.error')",
            "recovery": "runtime DB audit run.thinking_recovery / _exhausted (SI-113)",
        },
        "caveats": [
            "One unit is one failed attempt: SI-113 requeues the message, so a recovered "
            "message still contributes its failing run. Read `messages` and "
            "`attempts_per_message` with the audit rows, not the failed-run count alone.",
            "runs.error is a truncated stdout mirror, so the provider text usually lives "
            "only in the session.error event.",
            "The window is now-N*24h, not N calendar days: a day-aligned 7d window covers "
            "8 UTC days and reads about 20% high.",
        ],
    }


def render_thinking_400(data: dict) -> str:
    window = data["window"]
    share = data["thinking_400_share"]
    by_agent = ", ".join(f"{agent} {n}" for agent, n in data["by_agent"].items())
    return "\n".join(
        [
            f"thinking-block 400, last {window['days']}d: {window['since']}..{window['until']}"
            " (until exclusive)",
            f"  failed runs {data['failed_runs']} | with 400"
            f" {data['thinking_400_failed_runs']}"
            f" ({'n/a' if share is None else f'{share:.0%}'})",
            f"  by agent: {by_agent or 'none'}",
            f"  messages: {data['messages']} | attempts per message:"
            f" {', '.join(f'{k}x{v}' for k, v in data['attempts_per_message'].items()) or 'none'}",
            f"  recovery: granted={data['recovery']['granted']}"
            f" exhausted={data['recovery']['exhausted']} (audit run.thinking_recovery*)",
        ]
    )


VERIFY_ACTION = "run.verify"
VERIFY_DEFAULT_DAYS = 7


def verify_failure_report(
    conn, *, days: int = VERIFY_DEFAULT_DAYS, now: datetime | None = None
) -> dict:
    """List runs whose latest recorded verify failed without a feedback retry.

    SI-187 gives a non-zero ``result.verify`` one feedback turn, then reruns it
    and records ``attempts: 2`` plus ``first_exit_code`` in both result.json and
    the second ``run.verify`` audit row. A run whose latest audit row still has
    ``exit_code != 0`` and ``attempts == 1`` therefore never reached the
    feedback path. Read-only: this queries the audit table only.
    """
    days = max(1, min(int(days), 365))
    until = now or db.utcnow()
    since = until - timedelta(days=days)
    since_iso, until_iso = db.iso(since), db.iso(until)
    latest: dict[str, dict] = {}
    if _table_exists(conn, "audit"):
        rows = conn.execute(
            "SELECT id, ts, actor, target, detail_json FROM audit"
            " WHERE action = ? AND ts >= ? AND ts < ? ORDER BY id",
            (VERIFY_ACTION, since_iso, until_iso),
        ).fetchall()
        for row in rows:
            detail = db.loads(row["detail_json"], {}) or {}
            if not isinstance(detail, dict):
                continue
            run_id = str(row["target"] or "")
            if not run_id:
                continue
            try:
                attempts = int(detail.get("attempts", 1) or 1)
            except (TypeError, ValueError):
                attempts = 1
            latest[run_id] = {
                "run_id": run_id,
                "ts": row["ts"],
                "agent": row["actor"],
                "command": detail.get("command"),
                "exit_code": detail.get("exit_code"),
                "attempts": attempts,
                "first_exit_code": detail.get("first_exit_code"),
            }
    failed = [
        row for row in latest.values() if row["exit_code"] not in (0, None)
    ]
    by_attempts: dict[str, int] = {}
    for row in failed:
        key = str(row["attempts"])
        by_attempts[key] = by_attempts.get(key, 0) + 1
    once = sorted(
        (row for row in failed if row["attempts"] == 1),
        key=lambda row: (str(row["ts"] or ""), row["run_id"]),
    )
    return {
        "window": {
            "days": days,
            "since": since_iso,
            "until": until_iso,
            "until_is_exclusive": True,
        },
        "recorded_runs": len(latest),
        "failed_runs": len(failed),
        "attempts_1_runs": len(once),
        "by_attempts": dict(sorted(by_attempts.items(), key=lambda item: int(item[0]))),
        "run_ids": [row["run_id"] for row in once],
        "rows": once,
        "definition": (
            "latest audit run.verify row per run in the window has exit_code != 0 "
            "and attempts == 1"
        ),
        "sources": {"verify": "runtime DB audit action='run.verify' (SI-127/SI-187)"},
    }


def render_verify_failures(data: dict) -> str:
    window = data["window"]
    attempts = ", ".join(f"{k}x{v}" for k, v in data["by_attempts"].items())
    lines = [
        f"verify failures, last {window['days']}d: {window['since']}..{window['until']}"
        " (until exclusive)",
        f"  failed runs {data['failed_runs']} | attempts=1"
        f" {data['attempts_1_runs']} | by attempts: {attempts or 'none'}",
    ]
    if not data["rows"]:
        lines.append("  run ids (attempts=1): none")
    else:
        lines.append("  run ids (attempts=1):")
        for row in data["rows"]:
            lines.append(
                f"  {row['run_id']}  {row['agent']}  exit {row['exit_code']}"
                f"  {row['ts']}  {row['command'] or ''}".rstrip()
            )
    return "\n".join(lines)


SHADOW_DEFAULT_SINCE = shadow.DEFAULT_SINCE
SHADOW_MIN_DAYS = 14
SHADOW_MIN_SESSIONS = 200
SHADOW_MAX_MISS_RATE = 0.01


def _shadow_ids(value) -> list[str]:
    ids: list[str] = []
    for raw in value or []:
        if isinstance(raw, str) and raw.strip():
            ids.append(raw.strip())
        elif isinstance(raw, dict):
            ids.append(shadow.key_id(raw.get("scope"), raw.get("key")))
    return ids


def _shadow_hashes(value) -> list[str]:
    return [
        str(raw).strip()
        for raw in (value or [])
        if isinstance(raw, str) and raw.strip()
    ]


def _shadow_updates(conn, stage: str) -> list[tuple[datetime, str, str, str, str]]:
    if conn is None or not _table_exists(conn, "memories"):
        return []
    columns = _table_columns(conn, "memories")
    if "updated_at" not in columns or "key" not in columns:
        return []
    names = ["scope", "key", "updated_at"]
    if "agent" in columns:
        names.append("agent")
    updates: list[tuple[datetime, str, str, str, str]] = []
    try:
        rows = conn.execute(f"SELECT {', '.join(names)} FROM memories").fetchall()
    except sqlite3.Error:
        return []
    for row in rows:
        moment = _parse_ts(row["updated_at"])
        if moment is None:
            continue
        scope = str(row["scope"] or "shared")
        key = str(row["key"] or "")
        agent = str(row["agent"] or "") if "agent" in columns else ""
        updates.append(
            (moment, agent, scope, key, shadow.key_hash(stage, scope, key))
        )
    return updates


def _shadow_trace_ids(value) -> list[str]:
    ids: list[str] = []
    for raw in value or []:
        if isinstance(raw, str) and raw.strip():
            text = raw.strip()
            ids.append(text if ":" in text else shadow.key_id("shared", text))
        elif isinstance(raw, dict):
            if str(raw.get("kind") or "") == "framing":
                continue
            key = raw.get("key")
            if key in (None, ""):
                continue
            ids.append(shadow.key_id(raw.get("scope"), key))
    return ids


def _shadow_recall_entries(
    home: Path,
    conn,
    stage: str,
    start: datetime,
    until: datetime,
) -> list[tuple[datetime, str, str, str, str]]:
    """Later recall/re-teach from memory_search and next-session traces.

    Returns ``(moment, agent, scope, key, source)`` entries; keys only, never
    values or message text. Sources are the keys-only ``memory_search`` log
    and ``prompt.assembled`` trace lines (SI-145 ``memory_keys``) written by
    later sessions.
    """
    entries: list[tuple[datetime, str, str, str, str]] = []
    for rec in shadow.read_memory_search(home):
        moment = _parse_ts(rec.get("ts"))
        if moment is None or moment < start or moment > until:
            continue
        agent = str(rec.get("agent") or "")
        for uid in _shadow_ids(rec.get("keys")):
            scope, key = shadow.split_id(uid)
            entries.append((moment, agent, scope, key, "memory_search"))
    runtime_dir = Path(home) / "runtime"
    runs_dir = runtime_dir / "runs"
    agent_by_run: dict[str, str] = {}
    if conn is not None:
        try:
            if _table_exists(conn, "runs"):
                columns = _table_columns(conn, "runs")
                if "id" in columns and "agent" in columns:
                    for row in conn.execute(
                        "SELECT id, agent FROM runs"
                    ).fetchall():
                        agent_by_run[str(row["id"] or "")] = str(
                            row["agent"] or ""
                        )
        except sqlite3.Error:
            agent_by_run = {}
    cutoff = start.timestamp()
    try:
        paths = sorted(runs_dir.glob("*/events.jsonl"))
    except OSError:
        paths = []
    for path in paths:
        try:
            if path.stat().st_mtime < cutoff:
                continue
            handle = path.open("r", encoding="utf-8", errors="replace")
        except OSError:
            continue
        with handle:
            for raw in handle:
                if (
                    "prompt.assembled" not in raw
                    and "memory.search" not in raw
                    and "memory_search" not in raw
                ):
                    continue
                try:
                    event = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                step = str(event.get("step") or event.get("type") or "")
                moment = _parse_ts(event.get("ts"))
                if moment is None or moment < start or moment > until:
                    continue
                run_id = str(event.get("run_id") or "")
                agent = str(
                    event.get("agent") or agent_by_run.get(run_id, "")
                )
                if step == "prompt.assembled":
                    ids = _shadow_trace_ids(event.get("memory_keys"))
                elif step in ("memory.search", "memory_search"):
                    ids = _shadow_ids(event.get("keys"))
                else:
                    continue
                for uid in ids:
                    scope, key = shadow.split_id(uid)
                    entries.append((moment, agent, scope, key, "trace"))
    return entries


def _shadow_index(
    records: list[dict],
    updates: list[tuple[datetime, str, str, str, str]],
    stage: str,
    recall_entries: list[tuple[datetime, str, str, str, str]] | None = None,
) -> dict[str, list[tuple[datetime, str, str, str]]]:
    index: dict[str, list[tuple[datetime, str, str, str]]] = {}

    def add(uid: str, moment: datetime, agent: str, scope: str, source: str) -> None:
        index.setdefault(uid, []).append((moment, agent, scope, source))
        _, key = shadow.split_id(uid)
        hashed = "hash:" + shadow.key_hash(stage, scope, key)
        index.setdefault(hashed, []).append((moment, agent, scope, source))

    for rec in records:
        moment = rec.get("_ts")
        if moment is None:
            continue
        agent = str(rec.get("agent") or "")
        ids: set[str] = set()
        for field in ("keys", "proposed_keys", "added"):
            ids.update(_shadow_ids(rec.get(field)))
        for uid in ids:
            scope, _ = shadow.split_id(uid)
            add(uid, moment, agent, scope, "record")
    for moment, agent, scope, key, hashed in updates:
        uid = shadow.key_id(scope, key)
        index.setdefault(uid, []).append((moment, agent, scope, "db"))
        index.setdefault("hash:" + hashed, []).append(
            (moment, agent, scope, "db")
        )
    for moment, agent, scope, key, source in recall_entries or []:
        add(shadow.key_id(scope, key), moment, agent, scope, source)
    return index


def _shadow_seen_later(
    index: dict[str, list[tuple[datetime, str, str, str]]],
    uid: str,
    after: datetime,
    agent: str,
) -> bool:
    for moment, seen_agent, seen_scope, seen_source in index.get(uid, []):
        if moment <= after:
            continue
        if seen_agent == agent or not seen_agent:
            return True
        if seen_source == "db" and seen_scope == "shared":
            return True
    return False


def shadow_report(
    home: Path,
    stage: str,
    *,
    since: str = SHADOW_DEFAULT_SINCE,
    now: datetime | None = None,
    conn=None,
) -> dict:
    """SI-247: would-change and later-recall/re-teach report for one stage.

    Reads keys-only shadow lines under ``runtime/usage/shadow/<stage>.jsonl`` and
    scores a later recall/re-teach of a would-drop key as a miss against a hashed
    5% control sample of proposed-kept keys. Text, values and keys stay out of the
    report; the verdict waits for 14 days, 200 session starts, a control sample
    and at least one outcome before it can pass or fail.
    """
    home = Path(home)
    stage = str(stage or "").strip()
    until = now or db.utcnow()
    try:
        days = shadow.parse_since_days(since, until)
    except ValueError:
        days = 14.0
    start = shadow.window_start(until, days)
    records: list[dict] = []
    for raw in shadow.read_records(home, stage):
        moment = _parse_ts(raw.get("ts"))
        if moment is None:
            continue
        item = dict(raw)
        item["_ts"] = moment
        records.append(item)
    records.sort(key=lambda item: item["_ts"])
    window = [item for item in records if start <= item["_ts"] <= until]
    updates = _shadow_updates(conn, stage)
    recalls = _shadow_recall_entries(home, conn, stage, start, until)
    index = _shadow_index(records, updates, stage, recalls)

    sessions: set[str] = set()
    changed_sessions: set[str] = set()
    changed_rows = 0
    would_add = 0
    would_drop = 0
    dropped_keys = 0
    misses = 0
    control_keys = 0
    control_hits = 0
    for position, rec in enumerate(window):
        session = str(rec.get("session") or rec.get("message_id") or "")
        if not session:
            session = f"record:{position}"
        sessions.add(session)
        agent = str(rec.get("agent") or "")
        changed = bool(rec.get("would_change"))
        dropped = _shadow_ids(rec.get("dropped"))
        added = _shadow_ids(rec.get("added"))
        if changed:
            changed_sessions.add(session)
            changed_rows += 1
        try:
            add_count = int(rec.get("would_add"))
        except (TypeError, ValueError):
            add_count = None
        try:
            drop_count = int(rec.get("would_drop"))
        except (TypeError, ValueError):
            drop_count = None
        would_add += len(added) if add_count is None else add_count
        would_drop += len(dropped) if drop_count is None else drop_count
        dropped_keys += len(dropped)
        moment = rec["_ts"]
        for uid in dropped:
            if _shadow_seen_later(index, uid, moment, agent):
                misses += 1
        controls = _shadow_hashes(rec.get("control_sample"))
        control_keys += len(controls)
        for hashed in controls:
            if _shadow_seen_later(index, "hash:" + hashed, moment, agent):
                control_hits += 1

    miss_rate = round(misses / dropped_keys, 4) if dropped_keys else None
    control_rate = round(control_hits / control_keys, 4) if control_keys else None
    outcomes = misses + control_hits
    observed_days = (
        round((until - records[0]["_ts"]).total_seconds() / 86400, 2)
        if records
        else 0.0
    )
    wait_reasons: list[str] = []
    if days < SHADOW_MIN_DAYS:
        wait_reasons.append(
            f"window {days:g}d < {SHADOW_MIN_DAYS}d"
        )
    if observed_days < SHADOW_MIN_DAYS:
        wait_reasons.append(
            f"observed {observed_days:g}d < {SHADOW_MIN_DAYS}d"
        )
    if len(sessions) < SHADOW_MIN_SESSIONS:
        wait_reasons.append(
            f"sessions {len(sessions)} < {SHADOW_MIN_SESSIONS}"
        )
    if control_keys < 1:
        wait_reasons.append("no control sample")
    if dropped_keys < 1:
        wait_reasons.append("no would-drop key")
    if outcomes < 1:
        wait_reasons.append("no later recall/re-teach outcome")
    if wait_reasons:
        verdict = "wait"
        verdict_reason = "; ".join(wait_reasons)
    elif miss_rate <= SHADOW_MAX_MISS_RATE and (
        control_rate is None or miss_rate <= control_rate
    ):
        verdict = "pass"
        verdict_reason = "miss rate <= 1% and no higher than control"
    else:
        verdict = "fail"
        verdict_reason = "miss rate > 1% or higher than control"
    return {
        "stage": stage,
        "window": {
            "since": db.iso(start),
            "until": db.iso(until),
            "days": round(days, 4),
            "until_is_exclusive": True,
        },
        "rows": len(window),
        "sessions": len(sessions),
        "would_change": len(changed_sessions),
        "would_change_rows": changed_rows,
        "would_add": would_add,
        "would_drop": would_drop,
        "dropped_keys": dropped_keys,
        "misses": misses,
        "miss_rate": miss_rate,
        "control_keys": control_keys,
        "control_hits": control_hits,
        "control_rate": control_rate,
        "outcomes": outcomes,
        "observed_days": observed_days,
        "verdict": verdict,
        "verdict_reason": verdict_reason,
        "wait_reasons": wait_reasons,
        "log_path": str(shadow.shadow_log_path(home, stage)),
        "definition": (
            "would-change: proposed selection differs from the delivered one; "
            "miss: a would-drop key later recalled or re-taught in the same "
            "agent's shadow record, memory_search log, next-session trace or "
            "memory DB; control: a hashed 5% sample of proposed-kept keys "
            "scored the same way"
        ),
        "sources": {
            "shadow": f"runtime/usage/shadow/{stage}.jsonl (keys/counts/hashes only)",
            "re-teach": "runtime DB memories.updated_at when a conn is supplied",
            "recall": (
                "runtime/usage/shadow/memory_search.jsonl (keys only) and "
                "next-session runtime/runs/*/events.jsonl prompt.assembled "
                "memory_keys"
            ),
        },
        "caveats": [
            "Only keys, counts and hashed control samples are logged; fact "
            "values, summaries and prompt text never enter the log or report.",
            "A later recall is observed from later shadow records (same agent), "
            "the memory_search keys-only log, next-session prompt trace lines "
            "or memory DB updates; a reader that cannot see those calls waits.",
            "The verdict requires 14 days, 200 session starts, a control "
            "sample and at least one outcome before it can pass or fail.",
        ],
    }


def render_shadow_report(data: dict) -> str:
    window = data["window"]
    miss = data["miss_rate"]
    control = data["control_rate"]
    lines = [
        f"shadow stage {data['stage']}, last {window['days']:g}d: "
        f"{window['since']}..{window['until']} (until exclusive)",
        f"  sessions {data['sessions']} | rows {data['rows']}"
        f" | would-change {data['would_change']} session(s)"
        f" / {data['would_change_rows']} row(s)",
        f"  would-add {data['would_add']} | would-drop {data['would_drop']}"
        f" (dropped keys {data['dropped_keys']})",
        f"  later recall/re-teach {data['misses']} ("
        f"{'n/a' if miss is None else f'{miss:.1%}'})",
        f"  control {data['control_hits']}/{data['control_keys']} ("
        f"{'n/a' if control is None else f'{control:.1%}'})"
        f" | outcomes {data['outcomes']} | observed {data['observed_days']:g}d",
        f"  verdict: {data['verdict']} ({data['verdict_reason']})",
    ]
    return "\n".join(lines)


def render_concise(data: dict) -> str:
    """Compact metrics record: counts, failures, tokens, cost and context only."""
    from . import concise

    runs = data.get("runs", {})
    failures = data.get("failures", {})
    tokens = data.get("tokens", {})
    cost = data.get("cost", {})
    context = data.get("context", {})
    prompt_runs = context.get("prompt_runs") or 0
    prompt_bytes = (context.get("prompt_bytes", 0) // prompt_runs) if prompt_runs else 0
    by_status = " ".join(f"{k}={v}" for k, v in sorted(runs.get("by_status", {}).items()) if v)
    by_class = " ".join(f"{k}={v}" for k, v in failures.get("by_class", {}).items() if v)
    tool_total = failures.get("tool_total", 0)
    failure_line = f"failures: total={failures.get('total', 0)} {by_class}".rstrip()
    if tool_total:
        failure_line += f" tools={tool_total}"
    lines = [
        concise.record(
            window=f"{data.get('window_days')}d",
            queued=data.get("queued", 0),
            running=data.get("running", 0),
            runs=runs.get("total", 0),
        ),
        f"states: {by_status or 'none'}",
        failure_line,
        concise.record(
            tokens_in=tokens.get("input", 0),
            tokens_out=tokens.get("output", 0),
            cache_read=tokens.get("cache_read", 0),
            usd=f"{float(cost.get('est_usd', 0.0)):.4f}",
        ),
        concise.record(context_prompt_bytes_per_run=prompt_bytes, truncated_runs=context.get("truncations", 0)),
        "concise: calls={calls} concise_calls={concise_calls} adoption={adoption:.0%} bytes_saved={bytes_saved}".format(
            calls=(data.get("concise") or {}).get("calls", 0),
            concise_calls=(data.get("concise") or {}).get("concise_calls", 0),
            adoption=float((data.get("concise") or {}).get("adoption", 0.0) or 0.0),
            bytes_saved=(data.get("concise") or {}).get("bytes_saved", 0),
        ),
        concise.hint("./agentsctl metrics --format table"),
    ]
    return "\n".join(lines)
