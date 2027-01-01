"""Metrics v2: read-only queries over SQL views on the event store.

Track 3 phase 5 keeps the metric payload and CLI/web outputs byte-for-byte
compatible with :mod:`agentsctl.metrics` while reading the event-store rows
through :mod:`agentsctl.metrics_views`. ``metrics_views.install(conn)`` creates
temporary views over the existing tables (no schema change); the snapshot below
queries those views, and the secondary report helpers called here also resolve
through the same temporary views because their base table names are shadowed by
read-only views on this connection.

The legacy :func:`agentsctl.metrics.snapshot` stays the default until the
default-off ``AGENTS_METRICS_V2`` flag has been on for a week.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

from . import db, metrics_views
from .metrics_shared import (
    TASK_ROLLUP_LIMIT,
    TOKEN_ROLLUP_KEYS,
    UNATTRIBUTED_MODEL,
    UNTAGGED_PROJECT,
    _blank_segments,
    _duration_stats,
    _effective_peak_window,
    _project_name,
    _run_seconds,
    _seconds_since,
    _series_buckets,
    _table_exists,
    _utc_datetime,
    blank_model_bucket,
    blank_token_totals,
    cancellations,
    concise_counts,
    cost_basis,
    cost_summary,
    deferred_by_window,
    deliverables,
    denial_counts,
    failure_classes,
    finish_tool_output,
    guard_routed_counts,
    merge_tool_output,
    model_token_parts,
    normalise_segments,
    peak_relevant,
    project_filter,
    schedule_costs,
    segment_cost_assumption,
    skill_load_counts,
    subagent_split,
    task_stage,
    token_split,
    tool_failure_counts,
    turn_retry_counts,
    usage_cost,
)


def snapshot(
    conn: sqlite3.Connection,
    *,
    days: int = 7,
    schedules: bool = False,
    home: Path | None = None,
    now: datetime | None = None,
    project: str | None = None,
    deliverables_frozen: dict | None = None,
    frozen_now: datetime | None = None,
) -> dict:
    days = max(1, min(int(days), 365))
    metrics_views.install(conn)
    selected_project = project_filter(project)
    # ``rate_now`` is only a test seam for the rate window; the run window
    # still starts from the live clock below.
    rate_now = now
    # A dual read (legacy + v2 shadow) passes one frozen clock so both
    # snapshots share every window edge; public callers keep the live clock.
    now = _utc_datetime(frozen_now) or db.utcnow()
    if rate_now is None and frozen_now is not None:
        rate_now = now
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
        # SI-105/SI-135: the messages block and queue gauges read the
        # ``metrics_messages`` SQL view, keeping the same window and edges.
        message_counts = metrics_views.message_counts(conn, since)
        queue_counts = metrics_views.queue_counts(conn)
    oldest = metrics_views.oldest_queued(conn, now=now) if has_messages else None
    queued = queue_counts.get("queued", 0)
    running = queue_counts.get("running", 0) + queue_counts.get("claimed", 0)

    agents: dict[str, dict] = {}
    for row in metrics_views.agent_rows(conn):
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
        for row in metrics_views.agent_message_counts(conn, since):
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
    run_rows = metrics_views.window_run_rows(conn, since)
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
        home,
        since=since,
        until=db.iso(now),
        usd=cost_totals["usd"],
        inputs=deliverables_frozen,
    )

    data = {
        "generated_at": db.iso(),
        "window_days": days,
        "since": since,
        "messages": message_counts,
        "queued": queued,
        "running": running,
        "oldest_queued_seconds": _seconds_since(oldest["created_at"] if oldest else None, now=now),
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
        "deferred_by_window": deferred_by_window(conn, days=days, now=now),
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
        "cancellations": cancellations(conn, days=days, now=now),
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
        data["schedules"] = schedule_costs(conn, days=days, now=now)
    return data
